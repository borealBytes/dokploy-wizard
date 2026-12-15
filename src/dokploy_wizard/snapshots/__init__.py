"""Provider-swappable VPS snapshot backups (ADR 0034).

``base`` holds the provider protocol, the GFS pruning rule, and the
env-driven factory; ``contabo`` implements the lane with the pinned
first-party ``cntb`` CLI and renders the systemd pair that drives the daily
pass. The CLI's ``snapshot`` command consumes these names — the lane stays
off (``resolve_provider`` answers ``None``) until an operator opts in.
"""

from dokploy_wizard.snapshots.base import (
    CONTABO_ENV_KEYS,
    SNAPSHOT_PROVIDER_ENV_KEY,
    SUPPORTED_PROVIDERS,
    PruningPlan,
    SnapshotInfo,
    SnapshotProvider,
    SnapshotProviderError,
    plan_pruning,
    resolve_provider,
    snapshot_name,
)
from dokploy_wizard.snapshots.contabo import (
    CNTB_PATH,
    CNTB_SHA256_LINUX_AMD64,
    CNTB_URL,
    CNTB_VERSION,
    CntbProvider,
    SnapshotPassReceipt,
    install_cntb,
    render_snapshot_units,
    run_snapshot_pass,
)

__all__ = [
    "CNTB_PATH",
    "CNTB_SHA256_LINUX_AMD64",
    "CNTB_URL",
    "CNTB_VERSION",
    "CONTABO_ENV_KEYS",
    "SNAPSHOT_PROVIDER_ENV_KEY",
    "SUPPORTED_PROVIDERS",
    "CntbProvider",
    "PruningPlan",
    "SnapshotInfo",
    "SnapshotPassReceipt",
    "SnapshotProvider",
    "SnapshotProviderError",
    "install_cntb",
    "plan_pruning",
    "render_snapshot_units",
    "resolve_provider",
    "run_snapshot_pass",
    "snapshot_name",
]
