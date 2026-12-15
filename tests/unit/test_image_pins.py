"""ADR 0032 engine tests: no network, no sleeps, one fixed UTC clock."""

from __future__ import annotations

import json
import stat
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dokploy_wizard.image_pins import (
    ERROR_REGISTRY_UNREACHABLE,
    PinRefreshOutcome,
    PinTarget,
    active_pinned_ref,
    default_targets,
    describe_pins,
    pinned_ref,
    refresh_pins,
    set_active_pins,
)
from dokploy_wizard.state.models import (
    STATE_FORMAT_VERSION,
    ImagePinEntry,
    ImagePins,
    PinObservation,
    PinStatus,
)
from dokploy_wizard.state.store import IMAGE_PINS_FILE, load_image_pins, write_image_pins
from dokploy_wizard.upgrade import ImageRef

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)

TARGET = PinTarget("postfix", "boky/postfix", "v5.2.1-debian")
# parse_image_ref normalizes docker images to registry-1.docker.io/<repo>.
POSTFIX_KEY = "boky/postfix:v5.2.1-debian"

D_OLD = "sha256:" + "c3" * 32
D_RUN = "sha256:" + "a1" * 32
D_REG = "sha256:" + "b2" * 32
D_THIRD = "sha256:" + "d4" * 32


class FakeRegistry:
    """Canned digests keyed by ``repository:tag``; None means no answer."""

    def __init__(self, digests: Mapping[str, str | None]) -> None:
        self._digests = digests
        self.probed: list[str] = []

    def manifest_digest(self, ref: ImageRef) -> str | None:
        self.probed.append(f"{ref.repository}:{ref.tag}")
        return self._digests.get(f"{ref.repository}:{ref.tag}")


@pytest.fixture(autouse=True)
def _reset_active_pins() -> Iterator[None]:
    yield
    set_active_pins(None)


def _refresh(
    pins: ImagePins,
    registry: FakeRegistry,
    *,
    now: datetime = NOW,
    running: Mapping[str, str] = {},
    quiet_days: int = 3,
) -> PinRefreshOutcome:
    return refresh_pins(
        pins=pins,
        registry=registry,
        targets=(TARGET,),
        running_digests=running,
        now=now,
        quiet_days=quiet_days,
    )


def _pinned(digest: str) -> ImagePins:
    return ImagePins(
        format_version=STATE_FORMAT_VERSION,
        pins={"postfix": ImagePinEntry(TARGET.image, TARGET.tag, digest, NOW.isoformat())},
    )


def test_first_pin_adopts_running_digest_over_registry_digest() -> None:
    # (a) The bytes running today are the bytes we tested today.
    pins = ImagePins(format_version=STATE_FORMAT_VERSION)
    outcome = _refresh(pins, FakeRegistry({POSTFIX_KEY: D_REG}), running={"postfix": D_RUN})

    assert outcome.adopted == [("postfix", "", D_RUN)]
    assert outcome.errors == []
    entry = pins.pins["postfix"]
    assert entry.digest == D_RUN
    assert entry.pinned_at == NOW.isoformat()
    # The status row still reports what the registry serves (a probe win).
    assert pins.status["postfix"] == PinStatus(D_REG, NOW.isoformat(), "")


def test_first_pin_falls_back_to_registry_digest_without_running() -> None:
    # (b) Fresh box, nothing running yet: the probe digest is the source.
    pins = ImagePins(format_version=STATE_FORMAT_VERSION)
    outcome = _refresh(pins, FakeRegistry({POSTFIX_KEY: D_REG}))

    assert outcome.adopted == [("postfix", "", D_REG)]
    assert pins.pins["postfix"].digest == D_REG
    assert pins.status["postfix"] == PinStatus(D_REG, NOW.isoformat(), "")


def test_first_pin_without_any_digest_source_records_error() -> None:
    pins = ImagePins(format_version=STATE_FORMAT_VERSION)
    outcome = _refresh(pins, FakeRegistry({POSTFIX_KEY: None}))

    assert outcome.adopted == []
    assert outcome.errors == [("postfix", "no-digest-source")]
    assert pins.pins == {}


def test_equal_digest_is_unchanged_and_clears_observation() -> None:
    # (c) A healed tag heals its own drift record.
    pins = _pinned(D_REG)
    pins.observations["postfix"] = PinObservation(D_THIRD, NOW.isoformat(), NOW.isoformat(), 1)
    outcome = _refresh(pins, FakeRegistry({POSTFIX_KEY: D_REG}))

    assert outcome.unchanged == 1
    assert outcome.adopted == []
    assert pins.observations == {}
    assert pins.status["postfix"] == PinStatus(D_REG, NOW.isoformat(), "")


def test_drift_younger_than_quiet_period_only_observes() -> None:
    # (d) The pin holds; the candidate waits; days_waiting counts floor days.
    pins = _pinned(D_OLD)
    registry = FakeRegistry({POSTFIX_KEY: D_REG})

    outcome = _refresh(pins, registry)
    assert outcome.observed == [("postfix", D_REG, 0)]
    assert outcome.unchanged == 0
    assert pins.pins["postfix"].digest == D_OLD
    assert pins.observations["postfix"] == PinObservation(
        D_REG, NOW.isoformat(), NOW.isoformat(), 1
    )

    # A second pass one day later extends the same observation.
    outcome = _refresh(pins, registry, now=NOW + DAY)
    assert outcome.observed == [("postfix", D_REG, 1)]
    observation = pins.observations["postfix"]
    assert observation.first_seen_at == NOW.isoformat()
    assert observation.last_seen_at == (NOW + DAY).isoformat()
    assert observation.seen_count == 2


def test_drift_that_crossed_quiet_days_is_adopted() -> None:
    # (e) Boundary inclusive: exactly quiet_days of age is enough.
    pins = _pinned(D_OLD)
    pins.observations["postfix"] = PinObservation(
        D_REG, (NOW - 3 * DAY).isoformat(), (NOW - 3 * DAY).isoformat(), 5
    )
    outcome = _refresh(pins, FakeRegistry({POSTFIX_KEY: D_REG}))

    assert outcome.adopted == [("postfix", D_OLD, D_REG)]
    assert outcome.observed == []
    assert pins.pins["postfix"] == ImagePinEntry(
        TARGET.image, TARGET.tag, D_REG, NOW.isoformat()
    )
    assert pins.observations == {}


def test_third_digest_mid_window_resets_the_quiet_clock() -> None:
    # (f) The second candidate proved unstable: restart, do not extend.
    pins = _pinned(D_OLD)
    pins.observations["postfix"] = PinObservation(
        D_REG, (NOW - DAY).isoformat(), (NOW - DAY).isoformat(), 2
    )
    outcome = _refresh(pins, FakeRegistry({POSTFIX_KEY: D_THIRD}))

    assert outcome.adopted == []
    assert outcome.observed == [("postfix", D_THIRD, 0)]
    assert pins.pins["postfix"].digest == D_OLD
    assert pins.observations["postfix"] == PinObservation(
        D_THIRD, NOW.isoformat(), NOW.isoformat(), 1
    )


def test_unreachable_registry_records_error_and_keeps_everything() -> None:
    # (g) No verdict this pass: pin AND observation wait for the next one.
    pins = _pinned(D_OLD)
    seeded = PinObservation(D_REG, (NOW - DAY).isoformat(), (NOW - DAY).isoformat(), 2)
    pins.observations["postfix"] = seeded
    outcome = _refresh(pins, FakeRegistry({POSTFIX_KEY: None}))

    assert outcome.errors == [("postfix", ERROR_REGISTRY_UNREACHABLE)]
    assert outcome.unchanged == 0
    assert outcome.adopted == []
    assert outcome.observed == []
    assert pins.pins["postfix"].digest == D_OLD
    assert pins.observations["postfix"] == seeded
    assert pins.status["postfix"] == PinStatus(
        "", NOW.isoformat(), ERROR_REGISTRY_UNREACHABLE
    )


def test_pinned_ref_appends_digest_only_for_a_matching_entry() -> None:
    # (h) Render formatting; a stale entry (moved image/tag) degrades to plain.
    pins = ImagePins(
        format_version=STATE_FORMAT_VERSION,
        pins={"postfix": ImagePinEntry(TARGET.image, TARGET.tag, D_OLD, NOW.isoformat())},
    )
    plain = f"{TARGET.image}:{TARGET.tag}"

    assert pinned_ref("postfix", TARGET.image, TARGET.tag, pins) == f"{plain}@{D_OLD}"
    assert pinned_ref("postfix", "someone/postfix", TARGET.tag, pins) == (
        f"someone/postfix:{TARGET.tag}"
    )
    assert pinned_ref("postfix", TARGET.image, "v6.0.0", pins) == f"{TARGET.image}:v6.0.0"
    assert pinned_ref("docuseal", TARGET.image, TARGET.tag, pins) == plain
    assert pinned_ref("postfix", TARGET.image, TARGET.tag, None) == plain


def test_active_store_singleton_drives_render_lane() -> None:
    # (i) Compose render sites speak through the module-level active pins.
    plain = f"{TARGET.image}:{TARGET.tag}"
    assert active_pinned_ref("postfix", TARGET.image, TARGET.tag) == plain

    set_active_pins(
        ImagePins(
            format_version=STATE_FORMAT_VERSION,
            pins={"postfix": ImagePinEntry(TARGET.image, TARGET.tag, D_OLD, NOW.isoformat())},
        )
    )
    assert active_pinned_ref("postfix", TARGET.image, TARGET.tag) == f"{plain}@{D_OLD}"

    set_active_pins(None)
    assert active_pinned_ref("postfix", TARGET.image, TARGET.tag) == plain


def test_image_pins_store_roundtrip_and_file_mode(tmp_path: Path) -> None:
    # (j) The document survives write/load exactly, and stays 0600.
    state_dir = tmp_path / "state"
    assert load_image_pins(state_dir) is None

    pins = ImagePins(
        format_version=STATE_FORMAT_VERSION,
        pins={"postfix": ImagePinEntry(TARGET.image, TARGET.tag, D_OLD, NOW.isoformat())},
        observations={"gitea": PinObservation(D_REG, NOW.isoformat(), NOW.isoformat(), 2)},
        status={"filex": PinStatus(D_THIRD, NOW.isoformat(), "")},
    )
    write_image_pins(state_dir, pins)

    path = state_dir / IMAGE_PINS_FILE
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_image_pins(state_dir) == pins

    # Sections are optional on load: a hand-seeded doc reads as empty ones.
    path.write_text(json.dumps({"format_version": STATE_FORMAT_VERSION}), encoding="utf-8")
    assert load_image_pins(state_dir) == ImagePins(format_version=STATE_FORMAT_VERSION)


def test_describe_pins_rows() -> None:
    # (k) The shape upgrade --check / security prints; formatting lives here.
    pins = ImagePins(
        format_version=STATE_FORMAT_VERSION,
        pins={
            "postfix": ImagePinEntry(TARGET.image, TARGET.tag, D_OLD, NOW.isoformat()),
            "gitea": ImagePinEntry(
                "gitea/gitea", "28.4.0-rootless", D_REG, NOW.isoformat()
            ),
        },
        observations={
            "gitea": PinObservation(D_THIRD, (NOW - DAY).isoformat(), NOW.isoformat(), 1)
        },
        status={"redis": PinStatus("", NOW.isoformat(), "no-digest-source")},
    )

    rows = describe_pins(pins, now=NOW)

    assert rows["postfix"] == {
        "state": "pinned",
        "tag": TARGET.tag,
        "digest": D_OLD[:19],
        "drift": "",
        "error": "",
    }
    assert rows["gitea"]["drift"] == "quiet 1d"
    assert rows["gitea"]["state"] == "pinned"
    assert rows["redis"] == {
        "state": "unpinned",
        "tag": "",
        "digest": "",
        "drift": "",
        "error": "no-digest-source",
    }
    assert describe_pins(None, now=NOW) == {}


def test_default_targets_catalog_matches_render_sites() -> None:
    import inspect

    from dokploy_wizard.dokploy import docuseal as docuseal_mod
    from dokploy_wizard.dokploy import headscale as headscale_mod
    from dokploy_wizard.dokploy import matrix as matrix_mod
    from dokploy_wizard.dokploy import moodle as moodle_mod
    from dokploy_wizard.dokploy import seaweedfs as seaweedfs_mod
    from dokploy_wizard.dokploy import shared_core as shared_core_mod
    from dokploy_wizard.dokploy.docuseal import _DEFAULT_DOCUSEAL_IMAGE

    targets = {target.name: target for target in default_targets()}
    assert set(targets) == {
        "docuseal",
        "seaweedfs",
        "postfix",
        "synapse",
        "headscale",
        "moodle",
        "redis",
        "pgvector",
    }
    # Catalog entries must match what the render sites actually render today:
    # the digest lane wraps each site in active_pinned_ref(name, image, tag).
    assert targets["docuseal"].tag_ref in _DEFAULT_DOCUSEAL_IMAGE
    assert "split_repo_tag(_DEFAULT_DOCUSEAL_IMAGE)" in inspect.getsource(docuseal_mod)

    def _renders(source: str, name: str, image: str, tag: str) -> bool:
        return f"active_pinned_ref('{name}', '{image}', '{tag}')" in source

    core_source = inspect.getsource(shared_core_mod)
    assert _renders(
        inspect.getsource(seaweedfs_mod), "seaweedfs", "chrislusf/seaweedfs", "4.57"
    )
    assert _renders(
        inspect.getsource(matrix_mod), "synapse", "matrixdotorg/synapse", "v1.167.0"
    )
    assert _renders(
        inspect.getsource(headscale_mod), "headscale", "headscale/headscale", "v0.29.8"
    )
    assert _renders(
        inspect.getsource(moodle_mod),
        "moodle",
        "moodlehq/moodle-php-apache",
        "8.4-bullseye",
    )
    assert _renders(core_source, "redis", "redis", "7-alpine")
    assert _renders(core_source, "pgvector", "pgvector/pgvector", "pg16")
    assert targets["postfix"].tag_ref == (
        f"{shared_core_mod.DEFAULT_POSTFIX_IMAGE}:{shared_core_mod.DEFAULT_POSTFIX_IMAGE_TAG}"
    )
    assert (
        "active_pinned_ref('postfix', DEFAULT_POSTFIX_IMAGE, DEFAULT_POSTFIX_IMAGE_TAG)"
        in core_source
    )


def test_manual_digest_pins_stay_manual() -> None:
    """The ADR 0032 scope boundary: gitea/filex/onlyoffice ship source-pinned
    digests and are NOT in the auto lane — the guard fails if either half
    drifts (a constant loses its digest, or a target sneaks back in)."""
    from dokploy_wizard.dokploy.filex import _DEFAULT_FILEX_IMAGE, _DEFAULT_OFFICE_IMAGE
    from dokploy_wizard.dokploy.gitea import _DEFAULT_GITEA_IMAGE

    targets = {target.name for target in default_targets()}
    assert {"gitea", "filex", "onlyoffice"}.isdisjoint(targets)
    for ref in (_DEFAULT_GITEA_IMAGE, _DEFAULT_FILEX_IMAGE, _DEFAULT_OFFICE_IMAGE):
        assert "@sha256:" in ref


def test_adopt_false_records_observation_but_never_flips_the_pin() -> None:
    pins = ImagePins(
        format_version=1,
        pins={
            "postfix": ImagePinEntry(
                "boky/postfix", "v5.2.1-debian", D_OLD, (NOW - timedelta(days=30)).isoformat()
            )
        },
        observations={
            "postfix": PinObservation(
                D_REG, (NOW - timedelta(days=10)).isoformat(), NOW.isoformat(), 9
            )
        },
        status={},
    )
    outcome = refresh_pins(
        pins=pins,
        registry=FakeRegistry({POSTFIX_KEY: D_REG}),
        targets=[TARGET],
        running_digests={},
        now=NOW,
        quiet_days=3,
        adopt=False,
    )
    assert outcome.adopted == []
    assert pins.pins["postfix"].digest == D_OLD
    assert outcome.observed and outcome.observed[0][2] == 10  # days waiting keep counting
