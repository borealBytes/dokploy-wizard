"""Provider-independent VPS snapshot lane (ADR 0034).

The wizard keeps a rolling set of provider snapshots of the box so a broken
modify pass or a bad pack change can be rolled back to a known-good state.
This module owns the provider protocol, the GFS pruning rule, and the
env-driven factory the CLI calls; the Contabo implementation (``cntb`` CLI)
lives in ``contabo.py``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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

    keep = tuple(snap for snap in ordered if snap.id in protected_ids)
    delete = tuple(snap for snap in ordered if snap.id not in protected_ids)
    return PruningPlan(keep=keep, delete=delete)


SNAPSHOT_PROVIDER_ENV_KEY = "SNAPSHOT_PROVIDER"

SUPPORTED_PROVIDERS: tuple[str, ...] = ("contabo",)

# All six env keys must carry non-blank values for the Contabo lane.
CONTABO_ENV_KEYS: tuple[str, ...] = (
    "CONTABO_API_CLIENT_ID",
    "CONTABO_API_CLIENT_SECRET",
    "CONTABO_API_USERNAME",
    "CONTABO_API_PASSWORD",
    "CONTABO_INSTANCE_ID",
)


def resolve_provider(values: Mapping[str, str]) -> SnapshotProvider | None:
    """Build the configured provider from wizard env values.

    ``SNAPSHOT_PROVIDER`` unset or blank returns ``None`` — the lane is off
    and the caller keeps no snapshot behaviour at all. An unknown non-empty
    value is an operator error and raises. The Contabo class is imported
    lazily: ``contabo`` depends on this module, never the other way around.
    """
    name = values.get(SNAPSHOT_PROVIDER_ENV_KEY, "").strip().lower()
    if not name:
        return None
    if name not in SUPPORTED_PROVIDERS:
        supported = ", ".join(SUPPORTED_PROVIDERS)
        msg = f"{SNAPSHOT_PROVIDER_ENV_KEY}='{name}' is not supported (supported: {supported})"
        raise ValueError(msg)
    missing = [key for key in CONTABO_ENV_KEYS if not values.get(key, "").strip()]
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
        instance_id=values["CONTABO_INSTANCE_ID"].strip(),
    )
