"""ADR 0032: pinned but never stuck — digest pins for every catalog image.

Floating tags lie: a rerun can swap the binary under a healthy stack without
any state moving, and a yank can strand every host that has not pulled yet.
This module keeps one document (``image-pins.json``) with the exact digest
each rendered ``image:tag`` resolves to, plus the ladder that moves a pin:

- First sight pins the RUNNING bytes when the box has them, else the digest
  the probe just measured on the registry.
- A tag whose registry digest moved keeps the OLD digest until the new one
  sits unyanked for ``quiet_days`` — the yank-a-malicious-push window.
- A registry that answers nothing changes nothing: pin, observation, and
  render all stay put; the probe failure rides ``status``.

Render sites call :func:`active_pinned_ref` after loading the document with
:func:`set_active_pins`; a pass without a store renders plain ``image:tag``,
exactly the pre-ADR shape.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from dokploy_wizard.state.models import (
    ImagePinEntry,
    ImagePins,
    PinObservation,
    PinStatus,
)

if TYPE_CHECKING:
    # `upgrade` imports shared_core constants and shared_core's renderers
    # import THIS module — a runtime import would close the cycle onto a
    # half-initialized module. The annotation is lazy (PEP 563); the one
    # runtime use (parse_image_ref) imports at call time inside refresh_pins.
    from dokploy_wizard.upgrade import ImageRef

ERROR_REGISTRY_UNREACHABLE = "registry-unreachable"
ERROR_NO_DIGEST_SOURCE = "no-digest-source"
ERROR_MALFORMED_REF = "malformed-ref"

_SECONDS_PER_DAY = 86_400


class PinRegistry(Protocol):
    """The registry surface a refresh pass needs; HttpImageRegistry satisfies it."""

    def manifest_digest(self, ref: ImageRef) -> str | None: ...


@dataclass(frozen=True)
class PinTarget:
    """One catalog image the pin document tracks (name keys every section)."""

    name: str
    image: str
    tag: str

    @property
    def tag_ref(self) -> str:
        return f"{self.image}:{self.tag}"


def default_targets() -> tuple[PinTarget, ...]:
    """The catalog: wizard-rendered images that ride the auto lane.

    Scope (deliberately): every compose image rendered WITHOUT a digest
    today. Gitea/FileX/ONLYOFFICE already carry source-pinned digests
    (`_DEFAULT_*_IMAGE` constants with @sha256) — they stay manual: the
    existing ``upgrade --check`` digest sections already report their drift,
    and folding them in would fight the constants. LiteLLM and Casdoor are
    added dynamically by the refresh lane (their TAG governance is the state
    pin / gated upgrade lane; this engine only pins the digest of whichever
    tag won that lane). Values mirror the render sites as of this writing
    (the comments name the constants); tags move with a code change, digests
    move with a refresh pass, so a bump here never needs a pin edit.
    """

    return (
        # docuseal.py:_DEFAULT_DOCUSEAL_IMAGE (was :latest; digest-matched to
        # 3.4.3 on the reference box at pin time).
        PinTarget("docuseal", "docuseal/docuseal", "3.4.3"),
        # seaweedfs.py (was :latest -> 4.57, digest-matched at pin time).
        PinTarget("seaweedfs", "chrislusf/seaweedfs", "4.57"),
        # shared_core.py mail relay (was :latest -> v5.2.1-debian).
        PinTarget("postfix", "boky/postfix", "v5.2.1-debian"),
        # matrix.py
        PinTarget("synapse", "matrixdotorg/synapse", "v1.167.0"),
        # headscale.py
        PinTarget("headscale", "headscale/headscale", "v0.29.8"),
        # moodle.py — rolling Debian-flavored tag: exactly what pinning is for.
        PinTarget("moodle", "moodlehq/moodle-php-apache", "8.4-bullseye"),
        # shared_core.py postgres + redis (major/minor tags still float).
        PinTarget("redis", "redis", "7-alpine"),
        PinTarget("pgvector", "pgvector/pgvector", "pg16"),
    )


def pinned_ref(name: str, image: str, tag: str, pins: ImagePins | None) -> str:
    """Compose text for one image: an ``image:tag@digest`` when the pin matches.

    The entry must agree on image AND tag — an entry left behind by an older
    render (tag bumped, catalog moved) degrades to the plain ref, never to a
    digest that names different bytes than the tag asks for.
    """

    ref = f"{image}:{tag}"
    entry = pins.pins.get(name) if pins is not None else None
    if entry is None or entry.image != image or entry.tag != tag:
        return ref
    return f"{ref}@{entry.digest}"


_ACTIVE: ImagePins | None = None


def set_active_pins(pins: ImagePins | None) -> None:
    """Point the render lane at a loaded document (None = plain tags)."""

    global _ACTIVE
    _ACTIVE = pins


def active_pinned_ref(name: str, image: str, tag: str) -> str:
    """pinned_ref against the store the current pass loaded (None-safe)."""

    return pinned_ref(name, image, tag, _ACTIVE)


def split_repo_tag(ref: str) -> tuple[str, str]:
    """`image:tag` -> (image, tag) for render sites holding one combined
    string. Digest-bearing refs pass through whole (manual pins keep their
    bytes); registry:port refs are not rendered by this project, so the
    rpartition on the LAST colon is the honest parse."""

    if "@" in ref:
        # Already digest-resolved: split so f"{image}:{tag}" REBUILDS the ref
        # byte-for-byte; pinned_ref will never match a pin entry for it (the
        # tag carries the digest tail), so manual pins pass through untouched.
        image, _, tag = ref.rpartition(":")
        return image, tag
    image, _, tag = ref.rpartition(":")
    return image, tag


@dataclass
class PinRefreshOutcome:
    """What one refresh pass did, shaped for report printing (not for state)."""

    adopted: list[tuple[str, str, str]] = field(default_factory=list)
    observed: list[tuple[str, str, int]] = field(default_factory=list)
    unchanged: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)


def refresh_pins(
    *,
    pins: ImagePins,
    registry: PinRegistry,
    targets: Sequence[PinTarget],
    running_digests: Mapping[str, str],
    now: datetime,
    quiet_days: int = 3,
    adopt: bool = True,
) -> PinRefreshOutcome:
    """Probe every target and converge the document — mutates ``pins`` in place.

    Status rows always describe THIS pass's probe (checked_at is always the
    refresh clock, error is "" on a healthy probe), so a recovered registry
    heals its own row without a cleanup step.

    ``adopt=False`` is the observe-only mode (``upgrade --check``, or
    ``IMAGE_PIN_AUTO_ADOPT=false``): first-run pinning still records content
    (that is bookkeeping, not a change — the render sites already run those
    bytes), but quiet-period drift NEVER flips the render; the observation
    just keeps counting days.
    """

    outcome = PinRefreshOutcome()
    checked_at = _render_iso(now)
    from dokploy_wizard.upgrade import parse_image_ref  # cycle guard, see module head

    for target in targets:
        ref = parse_image_ref(target.tag_ref)
        if ref is None or ref.tag is None:
            pins.status[target.name] = PinStatus("", checked_at, ERROR_MALFORMED_REF)
            outcome.errors.append((target.name, ERROR_MALFORMED_REF))
            continue
        registry_digest = registry.manifest_digest(ref)
        entry = pins.pins.get(target.name)
        running = running_digests.get(target.name)

        if entry is None:
            # The bytes running today are the bytes we tested today — the
            # pin records content, not hope. Only when the box runs nothing
            # does the probe digest become the pin source, and when neither
            # exists there is nothing to pin yet.
            digest = running if running is not None else registry_digest
            if digest is None:
                pins.status[target.name] = PinStatus("", checked_at, ERROR_NO_DIGEST_SOURCE)
                outcome.errors.append((target.name, ERROR_NO_DIGEST_SOURCE))
                continue
            pins.pins[target.name] = ImagePinEntry(target.image, target.tag, digest, checked_at)
            pins.observations.pop(target.name, None)
            pins.status[target.name] = PinStatus(
                registry_digest or "",
                checked_at,
                "" if registry_digest is not None else ERROR_REGISTRY_UNREACHABLE,
            )
            outcome.adopted.append((target.name, "", digest))
            if registry_digest is None:
                outcome.errors.append((target.name, ERROR_REGISTRY_UNREACHABLE))
            continue

        if registry_digest is None:
            # No verdict this pass: keep the pin AND the observation waiting.
            pins.status[target.name] = PinStatus("", checked_at, ERROR_REGISTRY_UNREACHABLE)
            outcome.errors.append((target.name, ERROR_REGISTRY_UNREACHABLE))
            continue

        if registry_digest == entry.digest:
            pins.observations.pop(target.name, None)
            pins.status[target.name] = PinStatus(registry_digest, checked_at, "")
            outcome.unchanged += 1
            continue

        # Drift. The old digest stays the render until the new one proves
        # stable across quiet_days — the yank-a-malicious-push window.
        prior = pins.observations.get(target.name)
        first_seen = _parse_iso(prior.first_seen_at) if prior is not None else None
        if prior is None or prior.digest != registry_digest or first_seen is None:
            # A different (or first) candidate restarts the clock: a third
            # digest inside the window proved the second one unstable.
            observation = PinObservation(registry_digest, checked_at, checked_at, 1)
            first_seen = _utc(now)
        else:
            observation = PinObservation(
                registry_digest,
                prior.first_seen_at,
                checked_at,
                prior.seen_count + 1,
            )
        waiting = _utc(now) - first_seen
        if adopt and waiting >= timedelta(days=quiet_days):
            pins.pins[target.name] = ImagePinEntry(
                target.image, target.tag, registry_digest, checked_at
            )
            pins.observations.pop(target.name, None)
            pins.status[target.name] = PinStatus(registry_digest, checked_at, "")
            outcome.adopted.append((target.name, entry.digest, registry_digest))
        else:
            pins.observations[target.name] = observation
            pins.status[target.name] = PinStatus(registry_digest, checked_at, "")
            outcome.observed.append(
                (target.name, registry_digest, int(waiting.total_seconds() // _SECONDS_PER_DAY))
            )
    return outcome


def describe_pins(
    pins: ImagePins | None, *, now: datetime
) -> dict[str, dict[str, str]]:
    """One row per tracked name for `upgrade --check` / the future security cmd.

    Formatting lives here, printing lives wherever the row lands. Targets
    with no pin still appear when a probe left a status row — unpinned with
    its reason is the report an operator needs.
    """

    rows: dict[str, dict[str, str]] = {}
    if pins is None:
        return rows
    names = set(pins.pins) | set(pins.observations) | set(pins.status)
    for name in sorted(names):
        entry = pins.pins.get(name)
        observation = pins.observations.get(name)
        status = pins.status.get(name)
        row = {
            "state": "pinned" if entry is not None else "unpinned",
            "tag": entry.tag if entry is not None else "",
            "digest": _short_digest(entry.digest) if entry is not None else "",
            "drift": "",
            "error": status.error if status is not None else "",
        }
        if observation is not None:
            first_seen = _parse_iso(observation.first_seen_at) or _utc(now)
            days = max(0, int((_utc(now) - first_seen).total_seconds() // _SECONDS_PER_DAY))
            row["drift"] = f"quiet {days}d"
        rows[name] = row
    return rows


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _render_iso(value: datetime) -> str:
    return _utc(value).isoformat()


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return _utc(parsed)


def _short_digest(value: str) -> str:
    return value[:19]
