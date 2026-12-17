"""Provider-swappable VPS snapshot backups (ADR 0034).

``base`` holds the provider protocol, the GFS pruning rule, and the
env-driven factory; ``contabo`` implements the lane with the pinned
first-party ``cntb`` CLI and renders the systemd pair that drives the daily
pass. The CLI's ``snapshot`` command consumes these names — the lane stays
off (``resolve_provider`` answers ``None``) when ``SNAPSHOT_AUTO_BACKUP`` is
false or no provider signal exists; on a box with provider credentials the
lane defaults ON and adapts its shape to the plan's measured slot cap.
"""

from dokploy_wizard.snapshots.base import (
    CONTABO_ENV_KEYS,
    QUOTA_STORE_FILENAME,
    SNAPSHOT_AUTO_BACKUP_ENV_KEY,
    SNAPSHOT_MAX_SLOTS_ENV_KEY,
    SNAPSHOT_PROVIDER_ENV_KEY,
    SUPPORTED_PROVIDERS,
    PruningPlan,
    SnapshotInfo,
    SnapshotProvider,
    SnapshotProviderError,
    auto_backup_enabled,
    derive_shape,
    env_max_slots,
    parse_snapshot_cap,
    plan_pruning,
    resolve_provider,
    snapshot_name,
)
from dokploy_wizard.snapshots.claim import (
    ContaboClaimError,
    ContaboClaimReceipt,
    ensure_operator_cntb,
    missing_credentials,
    run_contabo_claim,
)
from dokploy_wizard.snapshots.contabo import (
    CNTB_PATH,
    CNTB_SHA256_LINUX_AMD64,
    CNTB_URL,
    CNTB_VERSION,
    CntbProvider,
    InstanceInfo,
    SnapshotPassReceipt,
    install_cntb,
    match_instance_by_ip,
    parse_instance_rows,
    render_snapshot_units,
    run_snapshot_pass,
)

__all__ = [
    "CNTB_PATH",
    "CNTB_SHA256_LINUX_AMD64",
    "CNTB_URL",
    "CNTB_VERSION",
    "CONTABO_ENV_KEYS",
    "QUOTA_STORE_FILENAME",
    "SNAPSHOT_AUTO_BACKUP_ENV_KEY",
    "SNAPSHOT_MAX_SLOTS_ENV_KEY",
    "SNAPSHOT_PROVIDER_ENV_KEY",
    "SUPPORTED_PROVIDERS",
    "CntbProvider",
    "ContaboClaimError",
    "ContaboClaimReceipt",
    "InstanceInfo",
    "PruningPlan",
    "SnapshotInfo",
    "SnapshotPassReceipt",
    "SnapshotProvider",
    "SnapshotProviderError",
    "auto_backup_enabled",
    "derive_shape",
    "ensure_operator_cntb",
    "env_max_slots",
    "install_cntb",
    "match_instance_by_ip",
    "missing_credentials",
    "parse_instance_rows",
    "parse_snapshot_cap",
    "plan_pruning",
    "render_snapshot_units",
    "resolve_provider",
    "run_contabo_claim",
    "run_snapshot_pass",
    "snapshot_name",
]
