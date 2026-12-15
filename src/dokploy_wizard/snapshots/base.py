"""Provider-independent VPS snapshot lane (ADR 0034).

The wizard keeps a rolling set of provider snapshots of the box so a broken
modify pass or a bad pack change can be rolled back to a known-good state.
This module owns the provider protocol, the GFS pruning rule, and the
env-driven factory the CLI calls; the Contabo implementation (``cntb`` CLI)
lives in ``contabo.py``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol, runtime_checkable


class SnapshotProviderError(RuntimeError):
    """Raised when a snapshot provider call fails (CLI missing, API error).

    Provider implementations must scrub secret values out of the message
    before raising.
    """


@dataclass(frozen=True)
class SnapshotInfo:
    """One provider-side snapshot, timestamps normalized to UTC."""

    id: str
    name: str
    created_at: datetime

    def __post_init__(self) -> None:
        # Normalize to UTC so pruning age math never mixes naive and aware
        # datetimes; providers emit UTC (Contabo answers ISO 8601), so a
        # naive stamp is treated as UTC.
        if self.created_at.tzinfo is None:
            aware = self.created_at.replace(tzinfo=timezone.utc)
            object.__setattr__(self, "created_at", aware)
        else:
            object.__setattr__(self, "created_at", self.created_at.astimezone(timezone.utc))


@runtime_checkable
class SnapshotProvider(Protocol):
    """The narrow surface a snapshot backend must offer (ADR 0034)."""

    def list_snapshots(self) -> tuple[SnapshotInfo, ...]:
        """All snapshots the wizard's lane may manage, newest first."""
        ...

    def create_snapshot(self, *, name: str, description: str) -> str:
        """Create one snapshot; return its id ("" when the id is unparseable)."""
        ...

    def delete_snapshot(self, snapshot_id: str) -> None:
        """Delete one snapshot by id."""
        ...


@dataclass(frozen=True)
class PruningPlan:
    """What a pruning pass keeps and what it deletes (newest-first tuples)."""

    keep: tuple[SnapshotInfo, ...]
    delete: tuple[SnapshotInfo, ...]


def snapshot_name(now: datetime) -> str:
    """The date-stamped snapshot name: ``dw-YYYY-MM-DD`` (UTC date)."""
    return now.astimezone(timezone.utc).strftime("dw-%Y-%m-%d")


def plan_pruning(
    snapshots: Sequence[SnapshotInfo],
    *,
    now: datetime,
    daily_keep: int = 3,
    weekly_anchor_days: tuple[int, ...] = (7, 14),
    max_snapshots: int | None = None,
) -> PruningPlan:
    """GFS-shaped pruning plan: newest-first, daily slots, then anchor slots.

    GFS rationale: ``daily_keep`` recent snapshots plus a handful of weekly
    anchors gives a reachable restore point ~2.5 weeks back while staying
    inside Contabo's 5-snapshot-per-instance quota. The 3 dailies cover
    "yesterday's pass broke the box"; the ~7d and ~14d anchors cover "the
    regression shipped last week".

    Pure and deterministic:

    1. Sort newest-first (ties broken on id) and de-duplicate on id.
    2. Protect the newest ``daily_keep`` snapshots unconditionally.
    3. For each anchor day ``d`` (ascending, deduped): if no already-protected
       snapshot is at least ``d`` days old, protect the protected-candidate
       closest to the anchor — scanning newest-to-oldest, the first snapshot
       with age >= ``d``. A single protected old snapshot also serves later
       anchors, which is why the check at the top of each iteration can skip
       an anchor entirely instead of adding another row.
    4. Everything else is deleted.
    """
    seen: set[str] = set()
    ordered: list[SnapshotInfo] = []
    for snap in sorted(snapshots, key=lambda s: (s.created_at, s.id), reverse=True):
        if snap.id in seen:
            continue
        seen.add(snap.id)
        ordered.append(snap)

    protected: list[SnapshotInfo] = list(ordered[: max(daily_keep, 0)])
    protected_ids = {snap.id for snap in protected}

    for anchor in sorted({day for day in weekly_anchor_days if day > 0}):
        threshold = timedelta(days=anchor)
        if any(now - snap.created_at >= threshold for snap in protected):
            # An older protected row already covers this anchor (and by
            # extension every later anchor this loop still has to check).
            continue
        for snap in ordered:
            if snap.id in protected_ids:
                continue
            if now - snap.created_at >= threshold:
                protected.append(snap)
                protected_ids.add(snap.id)
                break

    if max_snapshots is not None and max_snapshots >= 0 and len(protected) > max_snapshots:
        # Hard provider cap (box-measured: a Cloud VPS 20 SSD answers HTTP 402
        # at 2 slots): a stale oversized shape must never keep more rows than
        # the plan can store. Oldest protected rows are demoted to delete;
        # the caller's newest-never-deleted guard still applies on top.
        protected_ids = {snap.id for snap in protected[:max_snapshots]}

    keep = tuple(snap for snap in ordered if snap.id in protected_ids)
    delete = tuple(snap for snap in ordered if snap.id not in protected_ids)
    return PruningPlan(keep=keep, delete=delete)


SNAPSHOT_PROVIDER_ENV_KEY = "SNAPSHOT_PROVIDER"
# ADR 0034 opt-out brake (default ON): "false" kills the lane even with an
# explicit provider; anything else (including unset/garbage) leaves the lane
# to resolve by provider name or inference.
SNAPSHOT_AUTO_BACKUP_ENV_KEY = "SNAPSHOT_AUTO_BACKUP"
# Operator-declared hard slot cap; overrides anything the lane learned from
# the provider. The provider's own number is persisted to snapshot-quota.json.
SNAPSHOT_MAX_SLOTS_ENV_KEY = "SNAPSHOT_MAX_SLOTS"
QUOTA_STORE_FILENAME = "snapshot-quota.json"

_OFF_VALUES = frozenset({"false", "0", "no", "off"})

# Provider inference: declared hostnames carrying a vendor domain are the
# precise signal; a partial CONTABO_* credential set is the pragmatic one
# (you do not mint Contabo credentials for a Hetzner box).
_PROVIDER_HOST_SIGNATURES: Mapping[str, str] = {"contaboserver.net": "contabo"}

_SNAPSHOT_CAP_RE = re.compile(r"limit of (\d+) snapshot", re.IGNORECASE)


def auto_backup_enabled(values: Mapping[str, str]) -> bool:
    raw = (values.get(SNAPSHOT_AUTO_BACKUP_ENV_KEY) or "").strip().lower()
    return raw not in _OFF_VALUES


def env_max_slots(values: Mapping[str, str]) -> int | None:
    raw = (values.get(SNAPSHOT_MAX_SLOTS_ENV_KEY) or "").strip()
    if not raw:
        return None
    try:
        cap = int(raw)
    except ValueError:
        return None
    return cap if cap > 0 else None


def parse_snapshot_cap(message: str) -> int | None:
    """The provider's quota words, e.g. the measured Contabo 402 body:
    'Total snapshots exceed the total max limit of 2 snapshots'."""
    match = _SNAPSHOT_CAP_RE.search(message)
    if match is None:
        return None
    cap = int(match.group(1))
    return cap if cap > 0 else None


def derive_shape(max_snapshots: int | None) -> tuple[int, tuple[int, ...]]:
    """The GFS shape budgeted to a hard slot cap.

    The full shape (3 dailies + 7d/14d anchors) needs five slots; cheaper
    plans ship 1-3 (measured ladder: Cloud VPS 4 -> 1, 6 -> 2, 8+ -> 3,
    Plus -> 5). Anchors only earn a slot once the daily tier cannot spend
    the whole budget.
    """
    if max_snapshots is None or max_snapshots >= 5:
        return (3, (7, 14))
    if max_snapshots == 4:
        return (3, (7,))
    return (max(max_snapshots, 1), ())


def read_max_snapshots(path: Path) -> int | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    cap = data.get("max_snapshots") if isinstance(data, dict) else None
    return cap if isinstance(cap, int) and cap > 0 else None


def write_max_snapshots(path: Path, cap: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"max_snapshots": cap}, indent=2, sort_keys=True) + "\n"
    path.write_text(payload, encoding="utf-8")
    path.chmod(0o600)


def _infer_provider_name(values: Mapping[str, str]) -> str:
    host = (values.get("HOST_HOSTNAME") or "").lower()
    for signature, name in _PROVIDER_HOST_SIGNATURES.items():
        if signature in host:
            return name
    if any((values.get(key) or "").strip() for key in CONTABO_ENV_KEYS):
        return "contabo"
    return ""

SUPPORTED_PROVIDERS: tuple[str, ...] = ("contabo",)

# The Contabo lane's required credential set — four keys, no exceptions.
CONTABO_API_ENV_KEYS: tuple[str, ...] = (
    "CONTABO_API_CLIENT_ID",
    "CONTABO_API_CLIENT_SECRET",
    "CONTABO_API_USERNAME",
    "CONTABO_API_PASSWORD",
)
# Optional pin: when unset the provider discovers the box from the account
# inventory by matching VPS_HOST (measured 2026-12-15: `cntb -o json get
# instances` rows carry ipConfig.v4.ip, and the reference account holds TWO
# instances — so the IP, not "the only row", is what picks the right one).
CONTABO_INSTANCE_ENV_KEY = "CONTABO_INSTANCE_ID"
# The full key set the lane watches (inference trigger and ops-lane ignore
# list — every key here stays plan-neutral, present or not).
CONTABO_ENV_KEYS: tuple[str, ...] = (*CONTABO_API_ENV_KEYS, CONTABO_INSTANCE_ENV_KEY)


def resolve_provider(values: Mapping[str, str]) -> SnapshotProvider | None:
    """Build the configured provider from wizard env values (ADR 0034).

    ``SNAPSHOT_AUTO_BACKUP=false`` kills the lane outright — the opt-out
    brake, honored even next to an explicit provider. Otherwise the lane
    DEFAULTS ON: with no explicit ``SNAPSHOT_PROVIDER`` the provider is
    inferred (vendor hostname signature, else a partial CONTABO_* credential
    set), so a Contabo box with credentials just works. An explicit name
    always wins and still validates — unknown names and missing keys raise.
    The Contabo class is imported lazily: ``contabo`` depends on this
    module, never the other way around.
    """
    if not auto_backup_enabled(values):
        return None
    name = values.get(SNAPSHOT_PROVIDER_ENV_KEY, "").strip().lower()
    if not name:
        name = _infer_provider_name(values)
    if not name:
        return None
    if name not in SUPPORTED_PROVIDERS:
        supported = ", ".join(SUPPORTED_PROVIDERS)
        msg = f"{SNAPSHOT_PROVIDER_ENV_KEY}='{name}' is not supported (supported: {supported})"
        raise ValueError(msg)
    missing = [key for key in CONTABO_API_ENV_KEYS if not values.get(key, "").strip()]
    if missing:
        msg = f"{SNAPSHOT_PROVIDER_ENV_KEY}=contabo requires these keys to be set: " + ", ".join(
            missing
        )
        raise ValueError(msg)

    from dokploy_wizard.snapshots.contabo import CntbProvider

    return CntbProvider(
        client_id=values["CONTABO_API_CLIENT_ID"].strip(),
        client_secret=values["CONTABO_API_CLIENT_SECRET"].strip(),
        username=values["CONTABO_API_USERNAME"].strip(),
        password=values["CONTABO_API_PASSWORD"].strip(),
        instance_id=values.get(CONTABO_INSTANCE_ENV_KEY, "").strip(),
        vps_ip=values.get("VPS_HOST", "").strip(),
    )
