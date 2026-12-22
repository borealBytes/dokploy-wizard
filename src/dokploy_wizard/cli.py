# ruff: noqa: E501
# pyright: reportMissingImports=false

"""CLI scaffold for the Dokploy wizard."""

from __future__ import annotations

import argparse
import inspect
import json
import os
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from dokploy_wizard.bootstrap import (
    LOCAL_HEALTH_URL,
    DokployBootstrapBackend,
    DokployBootstrapError,
    ShellDokployBootstrapBackend,
    reconcile_dokploy,
)
from dokploy_wizard.casdoor import CasdoorClient, build_casdoor_seed_config
from dokploy_wizard.casdoor.clients import federated_surface_values
from dokploy_wizard.casdoor.seed import CasdoorRuntimeApi, CasdoorSeedConfig
from dokploy_wizard.core import (
    SharedCoreBackend,
    SharedCoreError,
    ShellSharedCoreBackend,
)
from dokploy_wizard.core.planner import build_pack_env_specs
from dokploy_wizard.dokploy import (
    DokployApiClient,
    DokployApiError,
    DokployBootstrapAuthClient,
    DokployBootstrapAuthError,
    DokployCliApiClient,
    DokployCoderBackend,
    DokployDocuSealBackend,
    DokployFilexBackend,
    DokployGiteaBackend,
    DokployHeadscaleBackend,
    DokployMatrixBackend,
    DokployMoodleBackend,
    DokploySeaweedFsBackend,
    DokploySharedCoreBackend,
    build_litellm_consumer_model_allowlists,
    parse_collaborator_passwords,
    sync_stack_identities,
)
from dokploy_wizard.dokploy.cli_client import make_token_client
from dokploy_wizard.host_prereqs import (
    DOCKER_APT_PACKAGES,
    UbuntuAptHostPrerequisiteBackend,
    assess_host_prerequisites,
    converge_host_cage,
    remediate_host_prerequisites,
)
from dokploy_wizard.host_ssh import (
    converge_host_ssh,
    host_ssh_inspection_section,
    rollback_password_login,
)
from dokploy_wizard.host_swap import converge_host_swap
from dokploy_wizard.lifecycle import (
    LifecycleBackends,
    LifecycleDriftError,
    LifecyclePlan,
    applicable_phases_for,
    classify_install_request,
    classify_modify_request,
    execute_lifecycle_plan,
    force_phase_into_plan,
    validate_preserved_phases,
)
from dokploy_wizard.litellm import LiteLLMAdminClient
from dokploy_wizard.litellm.admin import build_litellm_workspace_key_policy
from dokploy_wizard.networking import (
    CloudflareApiBackend,
    CloudflareError,
    resolve_litellm_admin_hostname,
)
from dokploy_wizard.networking.cf_bootstrap import (
    CfCli,
    destroy_bootstrap_token,
    ensure_cloudflare_bootstrap_token,
    with_cloudflare_state,
)
from dokploy_wizard.operator_keys import OPERATOR_ONLY_ENV_KEYS
from dokploy_wizard.packs.coder import CoderBackend, CoderError, ShellCoderBackend
from dokploy_wizard.packs.docuseal import (
    DocuSealBackend,
    ShellDocuSealBackend,
)
from dokploy_wizard.packs.filex import (
    FilexBackend,
    ShellFilexBackend,
)
from dokploy_wizard.packs.gitea import (
    GiteaBackend,
    ShellGiteaBackend,
)
from dokploy_wizard.packs.headscale import (
    HeadscaleBackend,
    HeadscaleError,
    ShellHeadscaleBackend,
)
from dokploy_wizard.packs.matrix import (
    MatrixBackend,
    MatrixError,
    ShellMatrixBackend,
)
from dokploy_wizard.packs.moodle import MoodleBackend, ShellMoodleBackend
from dokploy_wizard.packs.prompts import (
    apply_prompt_selection,
    prompt_for_initial_install_values,
    prompt_for_pack_selection,
    sanitize_prompt_response,
)
from dokploy_wizard.packs.resolver import has_explicit_pack_selection
from dokploy_wizard.packs.seaweedfs import (
    SeaweedFsBackend,
    SeaweedFsError,
    ShellSeaweedFsBackend,
    internal_s3_hostname,
)
from dokploy_wizard.preflight import (
    REQUIRED_PORTS,
    SUPPORTED_OS_ID,
    PreflightError,
    _is_supported_ubuntu_version,
    collect_host_facts,
    run_preflight,
)
from dokploy_wizard.state import (
    LIFECYCLE_CHECKPOINT_CONTRACT_VERSION,
    AppliedStateCheckpoint,
    DesiredState,
    LiteLLMGeneratedKeys,
    OwnershipLedger,
    RawEnvInput,
    SeaweedFsGeneratedSecrets,
    StateValidationError,
    ensure_litellm_generated_keys,
    ensure_seaweedfs_generated_secrets,
    load_filex_provisioner,
    load_gitea_provisioner,
    load_image_pins,
    load_litellm_generated_keys,
    load_seaweedfs_generated_secrets,
    load_state_dir,
    parse_env_file,
    persist_install_scaffold,
    resolve_coder_image_ref,
    resolve_desired_state,
    validate_existing_state,
    write_applied_checkpoint,
    write_inspection_snapshot,
    write_target_state,
)
from dokploy_wizard.state.inspection import build_live_drift_report
from dokploy_wizard.state.models import LITELLM_WORKSPACE_ISSUER_CONSUMER
from dokploy_wizard.tailscale import (
    ShellNetnsProvisioner,
    ShellTailscaleBackend,
    TailscaleBackend,
    TailscaleError,
)
from dokploy_wizard.uninstall import (
    ShellUninstallBackend,
    UninstallBackend,
    UninstallConfirmationError,
    UninstallExecutionError,
    UninstallPlanningError,
    build_pack_disable_plan,
    build_uninstall_plan,
    collect_confirmation_lines,
    execute_uninstall_plan,
)
from dokploy_wizard.upgrade import (
    DockerCliProbe,
    HttpImageRegistry,
    ImageRegistry,
    RuntimeProbe,
    UpgradeError,
    apply_casdoor_image_pin_to_env,
    apply_casdoor_pin,
    apply_litellm_image_pin_to_env,
    apply_litellm_pin,
    build_upgrade_drift_report,
    capture_upgrade_snapshot,
    confirm_upgrade_apply,
    notify_pin_adoptions,
    resolve_casdoor_bump_plan,
    resolve_litellm_bump_plan,
    run_pins_refresh,
)
from dokploy_wizard.verification import (
    key_is_sensitive,
    redact_data,
    redact_text,
    redacted_env_spec_metadata,
)

if TYPE_CHECKING:
    from dokploy_wizard.dokploy import DokployProjectSummary

_LIVE_RUN_MOCK_CONTAMINATION_PREFIXES = (
    "DOKPLOY_BOOTSTRAP_",
    "DOKPLOY_MOCK_",
    "CLOUDFLARE_MOCK_",
    "TAILSCALE_MOCK_",
    "HEADSCALE_MOCK_",
)

_HOST_PREREQ_RECHECK_ATTEMPTS = 10
_HOST_PREREQ_RECHECK_DELAY_SECONDS = 1.0
_DOCKER_LOGIN_TIMEOUT_SECONDS = 30
_DEFAULT_DOKPLOY_ADMIN_PASSWORD = "ChangeMeSoon"
_PERSISTED_RETRY_KEYS = {
    "DOKPLOY_API_URL",
    "DOKPLOY_API_KEY",
    "SEAWEEDFS_ACCESS_KEY",
    "SEAWEEDFS_SECRET_KEY",
}
_EPHEMERAL_DOCKER_AUTH_KEYS = {"DOCKER_USERNAME", "DOCKER_PAT"}
_EPHEMERAL_REMOTE_HELPER_KEYS = {"VPS_HOST", "VPS_ROOT_PASSWORD"}
# ADR 0037: the Tailscale operator pair rides the env file only; the state
# document must not carry it even on local passes.
_EPHEMERAL_OPERATOR_KEYS = set(OPERATOR_ONLY_ENV_KEYS)
_EPHEMERAL_RAW_ENV_STATE_KEYS = (
    _EPHEMERAL_DOCKER_AUTH_KEYS | _EPHEMERAL_REMOTE_HELPER_KEYS | _EPHEMERAL_OPERATOR_KEYS
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dokploy-wizard",
        description="Provision, modify, or remove a Dokploy business stack.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    install_parser = subparsers.add_parser(
        "install",
        help="install the wizard-managed stack",
        description=(
            "Install the wizard-managed stack. Provide --env-file for reusable env-file mode "
            "with a sensitive install.env operator file, or omit it for a guided first-run "
            "install in an interactive terminal."
        ),
    )
    install_parser.add_argument(
        "--env-file",
        type=Path,
        help=(
            "path to the sensitive reusable install.env operator file "
            "(optional for guided first-run install)"
        ),
    )
    install_parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(".dokploy-wizard-state"),
        help="directory containing persisted wizard state documents",
    )
    install_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show the preflight and bootstrap summary without writing state",
    )
    install_parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="disable interactive pack-selection prompts",
    )
    install_parser.add_argument(
        "--allow-memory-shortfall",
        action="store_true",
        help="allow install to continue when memory is the only preflight shortfall",
    )
    install_parser.add_argument(
        "--no-print-secrets",
        action="store_true",
        help="persist generated secrets without printing them to stdout",
    )
    install_parser.set_defaults(handler=_handle_install)

    modify_parser = subparsers.add_parser("modify", help="modify supported wizard settings")
    modify_parser.add_argument(
        "--env-file",
        type=Path,
        required=True,
        help="path to the reusable env file",
    )
    modify_parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(".dokploy-wizard-state"),
        help="directory containing persisted wizard state documents",
    )
    modify_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show the supported modify plan without writing state",
    )
    modify_parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="disable interactive pack-selection prompts",
    )
    modify_parser.add_argument(
        "--force-phase",
        choices=tuple(
            phase
            for phase in (
                "networking",
                "shared_core",
                "seaweedfs",
                "headscale",
                "tailscale",
                "matrix",
                "moodle",
                "docuseal",
                "filex",
                "gitea",
                "coder",
                "cloudflare_access",
            )
        ),
        help=(
            "re-apply one already-converged phase even when the plan classifies as no-op "
            "(e.g. to refresh the Gitea identity ledger after accounts changed out of band)"
        ),
    )
    modify_parser.set_defaults(handler=_handle_modify)

    host_ssh_parser = subparsers.add_parser(
        "host-ssh",
        help=(
            "root-SSH lane ops (ADR 0030): --rollback restores root password login by "
            "removing the managed sshd drop-in; the remote helper calls it when the "
            "post-install WAN key verification fails"
        ),
    )
    host_ssh_parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path("/root/dokploy-wizard/state"),
        help="directory containing wizard state documents",
    )
    host_ssh_parser.add_argument(
        "--rollback",
        action="store_true",
        help="remove the drop-in, reload ssh, and re-enable password login",
    )
    host_ssh_parser.set_defaults(handler=_handle_host_ssh)

    sync_identities_parser = subparsers.add_parser(
        "sync-identities",
        help=(
            "reconcile FileX/Gitea/LiteLLM accounts against the live Coder roster "
            "(the same lanes the coder phase runs; this is what the host identity timer invokes)"
        ),
    )
    sync_identities_parser.add_argument(
        "--env-file",
        type=Path,
        required=True,
        help="path to the reusable env file",
    )
    sync_identities_parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(".dokploy-wizard-state"),
        help="directory containing persisted wizard state documents",
    )
    sync_identities_parser.set_defaults(handler=_handle_sync_identities)

    uninstall_parser = subparsers.add_parser(
        "uninstall",
        help="remove wizard-managed resources",
    )
    uninstall_mode = uninstall_parser.add_mutually_exclusive_group()
    uninstall_mode.add_argument(
        "--retain-data",
        action="store_true",
        help="delete retain-safe runtime resources and keep data-bearing owned resources",
    )
    uninstall_mode.add_argument(
        "--destroy-data",
        action="store_true",
        help="delete all wizard-owned resources, including data-bearing ones",
    )
    uninstall_parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(".dokploy-wizard-state"),
        help="directory containing persisted wizard state documents",
    )
    uninstall_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show the uninstall plan without mutating state",
    )
    uninstall_parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="disable interactive confirmation prompts",
    )
    uninstall_parser.add_argument(
        "--confirm-file",
        type=Path,
        help="path to a file containing typed uninstall confirmation lines",
    )
    uninstall_parser.set_defaults(handler=_handle_uninstall)

    inspect_state_parser = subparsers.add_parser(
        "inspect-state",
        help="resolve and validate wizard state without running lifecycle actions",
    )
    inspect_state_parser.add_argument(
        "--env-file",
        type=Path,
        required=True,
        help="path to the reusable env file",
    )
    inspect_state_parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(".dokploy-wizard-state"),
        help="directory containing persisted wizard state documents",
    )
    inspect_state_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the resolved desired state without writing files",
    )
    inspect_state_parser.set_defaults(handler=_handle_inspect_state)

    upgrade_parser = subparsers.add_parser(
        "upgrade",
        help="report image drift and apply operator-approved stack upgrades",
        description=(
            "Compare running wizard-managed images against registry digests, and apply "
            "an operator-approved LiteLLM or Casdoor image-pin bump. Apply snapshots "
            "wizard state and dumps the shared-core database first (pg_dumpall is "
            "cluster-wide, so the bump-before-dump already covers the casdoor "
            "database); majors are refused without --allow-major. Non-interactive "
            "apply requires --confirm-file."
        ),
    )
    upgrade_parser.add_argument(
        "--env-file",
        type=Path,
        required=True,
        help="path to the reusable env file",
    )
    upgrade_parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(".dokploy-wizard-state"),
        help="directory containing persisted wizard state documents",
    )
    upgrade_parser.add_argument(
        "--check",
        action="store_true",
        help="print the drift report without snapshot or apply",
    )
    upgrade_parser.add_argument(
        "--litellm",
        metavar="TAG",
        help="apply this LiteLLM image tag as the new state-backed pin",
    )
    upgrade_parser.add_argument(
        "--casdoor",
        metavar="TAG",
        help="apply this Casdoor image tag as the new state-backed pin (ADR 0020)",
    )
    upgrade_parser.add_argument(
        "--allow-major",
        action="store_true",
        help="permit a major-version change for the pinned image (bump or downgrade)",
    )
    upgrade_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate the planned bump and print the report without snapshot or apply",
    )
    upgrade_parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="disable interactive confirmation prompts",
    )
    upgrade_parser.add_argument(
        "--confirm-file",
        type=Path,
        help="path to a file containing the typed 'upgrade' confirmation",
    )
    upgrade_parser.add_argument(
        "--refresh-pins",
        action="store_true",
        help=(
            "digest lane (ADR 0032): probe the catalog, record observations, and "
            "auto-adopt digests that held stable past the quiet period; writes "
            "state/image-pins.json and, on adoptions, snapshots then converges "
            "through the normal modify flow"
        ),
    )
    upgrade_parser.add_argument(
        "--age-days",
        type=int,
        default=3,
        help="quiet period (days) a drifted digest must hold before adoption",
    )
    upgrade_parser.set_defaults(handler=_handle_upgrade)

    verify_jail_parser = subparsers.add_parser(
        "verify-jail",
        help=(
            "prove the edge ban path live (ADR 0033): bind a TEST-NET source "
            "address, fire 401-producing requests through the jail, assert the "
            "ban lands in the jail AND the f2b-traefik jump appears in "
            "DOCKER-USER, then unban and remove the address. Run on the box"
        ),
    )
    verify_jail_parser.add_argument(
        "--env-file",
        type=Path,
        help="env file used to derive the probe URL from ROOT_DOMAIN when --url is not set",
    )
    verify_jail_parser.add_argument(
        "--url",
        help="probe target; must answer with 401/403 unauthenticated (default: the LiteLLM /v1 lane)",
    )
    verify_jail_parser.set_defaults(handler=_handle_verify_jail)

    security_parser = subparsers.add_parser(
        "security",
        help=(
            "print the cage/telemetry posture as text (ADR 0033): jails and ban "
            "counts, cert expiries from the ACME store, disk, pending security "
            "updates, edge log size, pin status, and the report URL. "
            "Read-only; run on the box"
        ),
    )
    security_parser.add_argument(
        "--env-file",
        type=Path,
        help="optional env file (reserved for display context; posture reads live state)",
    )
    security_parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path("/root/dokploy-wizard/state"),
        help="directory containing wizard state documents (the pin store lives here)",
    )
    security_parser.set_defaults(handler=_handle_security)

    snapshot_parser = subparsers.add_parser(
        "snapshot",
        help=(
            "whole-VM snapshot lane (ADR 0034): --now takes one snapshot through "
            "the configured provider with GFS pruning, --status lists what exists "
            "and what the next pass would prune, --automatic is the timer verb "
            "(silent when the lane is off, one alert mail on failure)"
        ),
    )
    snapshot_parser.add_argument(
        "--env-file",
        type=Path,
        required=True,
        help="env file carrying SNAPSHOT_PROVIDER and the provider credentials",
    )
    snapshot_parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path("/root/dokploy-wizard/state"),
        help="wizard state directory (reserved for pass records)",
    )
    verb = snapshot_parser.add_mutually_exclusive_group(required=True)
    verb.add_argument(
        "--now", action="store_true", help="run one snapshot pass immediately (requires root)"
    )
    verb.add_argument(
        "--status", action="store_true", help="list snapshots and the pruning plan (read-only)"
    )
    verb.add_argument(
        "--automatic",
        action="store_true",
        help="timer mode: no-op when the lane is off, mailed failure otherwise",
    )
    snapshot_parser.set_defaults(handler=_handle_snapshot)

    tailscale_claim_parser = subparsers.add_parser(
        "tailscale-claim",
        help=(
            "claim and configure the tailnet: sign in once, the wizard mints its own "
            "least-privilege credential (ADR 0037; optional extra: 'dokploy-wizard[claim]')"
        ),
    )
    tailscale_claim_parser.add_argument(
        "--env-file", type=Path, required=True, help="the operator env file to read and update"
    )
    tailscale_claim_parser.add_argument(
        "--check",
        action="store_true",
        help="verify and repair with the credential already in the env file; never open a browser",
    )
    tailscale_claim_parser.add_argument(
        "--force-mint",
        action="store_true",
        help="replace an existing env credential with a freshly minted client",
    )
    tailscale_claim_parser.add_argument(
        "--rotate-auth-key",
        action="store_true",
        help="mint a fresh reusable (90d) auth key into the env file",
    )
    tailscale_claim_parser.add_argument(
        "--renew",
        action="store_true",
        help=(
            "rotate the auth key only when it has less than --renew-before-days "
            "of life left; headless, cron-shaped (ADR 0037)"
        ),
    )
    from dokploy_wizard.tailscale.claim import RENEW_BEFORE_DAYS_DEFAULT

    tailscale_claim_parser.add_argument(
        "--renew-before-days",
        type=int,
        default=RENEW_BEFORE_DAYS_DEFAULT,
        help="renewal horizon in days (default: 30)",
    )
    tailscale_claim_parser.add_argument(
        "--net-id",
        default="tailscale",
        help="which tailnet row's AUTH_KEY field receives a rotated key (default: tailscale)",
    )
    tailscale_claim_parser.add_argument(
        "--hostname",
        default="",
        help="sweep stale device rows claiming this hostname (blank: derived from the env file)",
    )
    tailscale_claim_parser.add_argument(
        "--tags",
        default="",
        help="csv of tag:… to guarantee in the policy (blank: the env row's advertised tags)",
    )
    tailscale_claim_parser.add_argument(
        "--headless",
        action="store_true",
        help="force a headless browser (only useful when the profile is already signed in)",
    )
    tailscale_claim_parser.set_defaults(handler=_handle_tailscale_claim)

    contabo_claim_parser = subparsers.add_parser(
        "contabo-claim",
        help=(
            "verify the Contabo API credentials and pin CONTABO_INSTANCE_ID "
            "by resolving VPS_HOST against the account inventory (ADR 0034 + 0037)"
        ),
    )
    contabo_claim_parser.add_argument(
        "--env-file", type=Path, required=True, help="the operator env file to read and update"
    )
    contabo_claim_parser.add_argument(
        "--check",
        action="store_true",
        help="verify credentials and the pin, but write nothing to the env file",
    )
    contabo_claim_parser.set_defaults(handler=_handle_contabo_claim)

    claim_gateway_parser = subparsers.add_parser(
        "claim-gateway",
        help=(
            "publish the claim hub over a PIN-gated anonymous tunnel (vendored cf-pin, "
            "ADR 0038): one link per provider, humans fill a small guided form (the "
            "numbered walkthrough says exactly where each value comes from), "
            "the wizard verifies it at the provider and writes the env file"
        ),
    )
    claim_gateway_parser.add_argument(
        "--env-file", type=Path, required=True, help="the operator env file to read and update"
    )
    claim_gateway_parser.add_argument(
        "--email",
        action="append",
        default=[],
        metavar="ADDR",
        help="address allowed through the PIN gate (repeatable); defaults to "
        "CLAIM_GATEWAY_EMAIL, then WIZARD_ALERT_EMAIL, from the env file",
    )
    claim_gateway_parser.add_argument(
        "--provider",
        action="append",
        default=[],
        metavar="SLUG",
        help="provider lane to open (repeatable); default: every wired lane (contabo)",
    )
    claim_gateway_parser.add_argument(
        "--host",
        help="named-tunnel hostname on your own Cloudflare zone (stable link); "
        "default: anonymous quick tunnel",
    )
    claim_gateway_parser.add_argument(
        "--timeout-minutes", type=float, default=30.0, help="how long to wait for the form"
    )
    claim_gateway_parser.add_argument(
        "--check",
        action="store_true",
        help="verify the vendored pin and operator-machine readiness, then exit (no tunnel)",
    )
    claim_gateway_parser.set_defaults(handler=_handle_claim_gateway)

    tui_parser = subparsers.add_parser(
        "tui",
        help=(
            "first-class terminal installer/modifier (ADR 0035; optional extra: "
            "pip install 'dokploy-wizard[tui]')"
        ),
    )
    tui_parser.add_argument(
        "--env-file",
        type=Path,
        help="existing env file to load and edit (the modify fast path)",
    )
    tui_parser.set_defaults(handler=_handle_tui)

    web_parser = subparsers.add_parser(
        "web",
        help=(
            "browser installer over the same option surface as the TUI (ADR 0039): "
            "stdlib-only page on loopback, optionally published through the "
            "PIN-gated cf-pin tunnel from ADR 0038"
        ),
    )
    web_parser.add_argument(
        "--env-file", type=Path, help="existing env file to load, edit, and write back"
    )
    web_parser.add_argument("--port", type=int, default=0, help="loopback port (default: ephemeral)")
    web_parser.add_argument(
        "--bind",
        default="127.0.0.1",
        help="interface to listen on; 0.0.0.0 for the GitHub Codespaces preview lane (ADR 0040)",
    )
    web_parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="HOST",
        help="extra Host header accepted by the rebinding gate (repeatable)",
    )
    web_parser.add_argument(
        "--publish",
        action="store_true",
        help="serve behind the vendored cf-pin quick tunnel (one-time PIN to the allowlisted mailbox)",
    )
    web_parser.add_argument(
        "--email",
        action="append",
        default=[],
        metavar="ADDR",
        help="address allowed through the PIN gate (repeatable); defaults to "
        "CLAIM_GATEWAY_EMAIL, then WIZARD_ALERT_EMAIL, from the env file",
    )
    web_parser.add_argument(
        "--host",
        help="named-tunnel hostname on your own Cloudflare zone (stable link); "
        "default: anonymous quick tunnel",
    )
    web_parser.add_argument(
        "--check",
        action="store_true",
        help="verify the vendored pin and gate addresses, then exit (no server)",
    )
    web_parser.set_defaults(handler=_handle_web)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = cast(Callable[[argparse.Namespace], int], args.handler)
    return handler(args)


def _handle_tui(args: argparse.Namespace) -> int:
    """ADR 0035: the Textual 2E over the existing engine.

    Imported lazily: a wheel without the optional ``tui`` extra prints the
    install hint and exits 2 instead of raising (the box installs the plain
    wheel and never needs this lane).
    """
    try:
        from dokploy_wizard.tui.app import run_tui
    except ImportError:
        print(
            "the tui command needs the optional Textual extra:\n"
            "  uv sync --extra tui                  (this checkout)\n"
            "  pip install 'dokploy-wizard[tui]'    (installed wheel)",
            file=sys.stderr,
        )
        return 2
    env_file = getattr(args, "env_file", None)
    return run_tui(env_file=env_file)


def _handle_web(args: argparse.Namespace) -> int:
    """ADR 0039: the browser front-end over the same plan (page is stdlib-only;
    the ADR 0040 bundle lane rides the core pyzipper dependency)."""
    from dokploy_wizard.claim_gateway import CfPinError
    from dokploy_wizard.webui import WebInstallerError, run_web_installer
    from dokploy_wizard.webui.service import preflight_problems

    if args.check:
        problems = list(preflight_problems(args.env_file, args.email))
        from dokploy_wizard.claim_gateway.vendored import tooling_notes

        for note in tooling_notes():
            print(f"note: {note}")
        if problems:
            for problem in problems:
                print(problem)
            return 1
        print("web installer ready: vendored cf-pin in-pin, gate addresses resolve")
        return 0
    try:
        return run_web_installer(
            env_file=args.env_file,
            port=args.port,
            publish_link=args.publish,
            emails=args.email,
            tunnel_host=args.host,
            bind=args.bind,
            allow_hosts=tuple(args.allow_host),
        )
    except (WebInstallerError, CfPinError) as error:
        print(str(error))
        return 1


def _handle_install(args: argparse.Namespace) -> int:
    try:
        env_file, raw_env, resolved_state_dir, generated_secrets = _resolve_install_input(
            env_file=args.env_file,
            state_dir=args.state_dir,
            non_interactive=args.non_interactive,
            dry_run=args.dry_run,
        )
        summary = run_install_flow(
            env_file=env_file,
            state_dir=resolved_state_dir,
            dry_run=args.dry_run,
            raw_env=raw_env,
            allow_memory_shortfall=getattr(args, "allow_memory_shortfall", False),
            prompt_for_memory_shortfall=not args.non_interactive and _stdin_is_interactive(),
            enforce_live_run_contamination_check=True,
        )
    except (
        OSError,
        StateValidationError,
        PreflightError,
        DokployBootstrapError,
        CloudflareError,
        SharedCoreError,
        TailscaleError,
        HeadscaleError,
        CoderError,
        DokployBootstrapAuthError,
        LifecycleDriftError,
        MatrixError,
        SeaweedFsError,
    ) as error:
        raise SystemExit(_redacted_cli_error(error)) from error

    print(json.dumps(summary, indent=2, sort_keys=True))
    if not getattr(args, "no_print_secrets", False):
        _emit_generated_secrets(generated_secrets, env_file)
    return 0


def _resolve_install_input(
    *,
    env_file: Path | None,
    state_dir: Path,
    non_interactive: bool,
    dry_run: bool,
) -> tuple[Path, RawEnvInput, Path, dict[str, str]]:
    if env_file is not None:
        return (
            env_file,
            _load_install_raw_env(
                env_file,
                non_interactive=non_interactive,
                warn_on_broad_permissions=not dry_run,
            ),
            state_dir,
            {},
        )
    if non_interactive:
        raise StateValidationError(
            "--env-file is required when --non-interactive is set for install."
        )
    if not _stdin_is_interactive():
        raise StateValidationError(
            "Interactive install requires a TTY when --env-file is not provided."
        )
    resolved_state_dir = _prompt_for_guided_state_dir(state_dir)
    raw_env, generated_secrets = _prompt_for_initial_install_raw_env(
        require_dokploy_auth=not dry_run
    )
    guided_env_file = _guided_install_env_file(resolved_state_dir)
    if guided_env_file.exists():
        raw_env, generated_secrets = _reuse_existing_guided_secrets(
            guided_env_file=guided_env_file,
            raw_env=raw_env,
            generated_secrets=generated_secrets,
        )
    _write_reusable_env_file(guided_env_file, raw_env)
    return guided_env_file, raw_env, resolved_state_dir, generated_secrets


def _load_install_raw_env(
    env_file: Path, *, non_interactive: bool, warn_on_broad_permissions: bool = False
) -> RawEnvInput:
    raw_env = parse_env_file(env_file)
    if warn_on_broad_permissions:
        _warn_if_broad_env_file_permissions(env_file)
    if (
        non_interactive
        or has_explicit_pack_selection(raw_env.values)
        or not _stdin_is_interactive()
    ):
        return raw_env
    return apply_prompt_selection(raw_env, prompt_for_pack_selection())


def _stdin_is_interactive() -> bool:
    try:
        return os.isatty(0)
    except OSError:
        return False


def _prompt_for_initial_install_raw_env(
    *, require_dokploy_auth: bool
) -> tuple[RawEnvInput, dict[str, str]]:
    guided_values = prompt_for_initial_install_values(require_dokploy_auth=require_dokploy_auth)
    raw_env = RawEnvInput(
        format_version=1,
        values={
            "STACK_NAME": guided_values.stack_name,
            "ROOT_DOMAIN": guided_values.root_domain,
            "DOKPLOY_SUBDOMAIN": guided_values.dokploy_subdomain,
            "DOKPLOY_ADMIN_EMAIL": guided_values.dokploy_admin_email,
            "ENABLE_HEADSCALE": "true" if guided_values.enable_headscale else "false",
            "CLOUDFLARE_API_TOKEN": guided_values.cloudflare_api_token,
            "CLOUDFLARE_ACCOUNT_ID": guided_values.cloudflare_account_id,
            "ENABLE_TAILSCALE": "true" if guided_values.enable_tailscale else "false",
        },
    )
    if guided_values.dokploy_admin_password is not None:
        raw_env.values["DOKPLOY_ADMIN_PASSWORD"] = guided_values.dokploy_admin_password
    if guided_values.ai_default_api_key is not None:
        raw_env.values["AI_DEFAULT_API_KEY"] = guided_values.ai_default_api_key
    if guided_values.ai_default_base_url is not None:
        raw_env.values["AI_DEFAULT_BASE_URL"] = guided_values.ai_default_base_url
    if guided_values.enable_tailscale:
        assert guided_values.tailscale_auth_key is not None
        assert guided_values.tailscale_hostname is not None
        raw_env.values["TAILSCALE_AUTH_KEY"] = guided_values.tailscale_auth_key
        raw_env.values["TAILSCALE_HOSTNAME"] = guided_values.tailscale_hostname
        raw_env.values["TAILSCALE_ENABLE_SSH"] = (
            "true" if guided_values.tailscale_enable_ssh else "false"
        )
        if guided_values.tailscale_tags:
            raw_env.values["TAILSCALE_TAGS"] = ",".join(guided_values.tailscale_tags)
        if guided_values.tailscale_subnet_routes:
            raw_env.values["TAILSCALE_SUBNET_ROUTES"] = ",".join(
                guided_values.tailscale_subnet_routes
            )
    if guided_values.cloudflare_zone_id is not None:
        raw_env.values["CLOUDFLARE_ZONE_ID"] = guided_values.cloudflare_zone_id
    selection = prompt_for_pack_selection(include_headscale_prompt=False)
    updated_raw_env = apply_prompt_selection(
        raw_env,
        selection,
    )
    return updated_raw_env, selection.generated_secrets


def _prompt_for_guided_state_dir(state_dir: Path) -> Path:
    response = sanitize_prompt_response(
        input(f"Wizard state directory (install.env + state docs only; default: {state_dir}): ")
    ).strip()
    if response == "":
        return state_dir
    return Path(response).expanduser()


def _guided_install_env_file(state_dir: Path) -> Path:
    return state_dir / "install.env"


def _reuse_existing_guided_secrets(
    *,
    guided_env_file: Path,
    raw_env: RawEnvInput,
    generated_secrets: dict[str, str],
) -> tuple[RawEnvInput, dict[str, str]]:
    try:
        existing_raw_env = parse_env_file(guided_env_file)
    except StateValidationError:
        return raw_env, generated_secrets

    values = dict(raw_env.values)
    reused_generated_secrets = dict(generated_secrets)
    for key in ("SEAWEEDFS_ACCESS_KEY", "SEAWEEDFS_SECRET_KEY"):
        existing_value = existing_raw_env.values.get(key)
        if existing_value is None or key not in values:
            continue
        values[key] = existing_value
        reused_generated_secrets.pop(key, None)
    return RawEnvInput(
        format_version=raw_env.format_version, values=values
    ), reused_generated_secrets


def _write_reusable_env_file(path: Path, raw_env: RawEnvInput) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{key}={value}" for key, value in sorted(raw_env.values.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _warn_if_broad_env_file_permissions(path: Path) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077 == 0:
        return
    print(
        (
            f"Warning: {path} permissions are broader than owner-only "
            f"({mode:o}); install.env files may contain secrets, so prefer 0600."
        ),
        file=sys.stderr,
    )


def _emit_generated_secrets(generated_secrets: dict[str, str], env_file: Path) -> None:
    if not generated_secrets:
        return
    print("")
    print(f"Generated credentials (saved to {env_file}):")
    for key, value in sorted(generated_secrets.items()):
        print(f"  {key}={value}")


def _handle_modify(args: argparse.Namespace) -> int:
    try:
        raw_env = _load_install_raw_env(
            args.env_file,
            non_interactive=args.non_interactive,
            warn_on_broad_permissions=not args.dry_run,
        )
        summary = run_modify_flow(
            env_file=args.env_file,
            state_dir=args.state_dir,
            dry_run=args.dry_run,
            raw_env=raw_env,
            enforce_live_run_contamination_check=True,
            force_phase=args.force_phase,
        )
    except (
        OSError,
        StateValidationError,
        PreflightError,
        DokployBootstrapError,
        CloudflareError,
        SharedCoreError,
        TailscaleError,
        HeadscaleError,
        CoderError,
        LifecycleDriftError,
        MatrixError,
        SeaweedFsError,
    ) as error:
        raise SystemExit(_redacted_cli_error(error)) from error

    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def _handle_host_ssh(args: argparse.Namespace) -> int:
    from dokploy_wizard.host_prereqs import UbuntuAptHostPrerequisiteBackend
    from dokploy_wizard.state import RawEnvInput

    if not args.rollback:
        print(json.dumps({"outcome": "noop", "notes": ["pass --rollback to restore password login"]}, indent=2))
        return 0
    backend = UbuntuAptHostPrerequisiteBackend(RawEnvInput(format_version=1, values={}))
    result = rollback_password_login(state_dir=args.state_dir, backend=backend)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _handle_sync_identities(args: argparse.Namespace) -> int:
    try:
        raw_env = _load_install_raw_env(
            args.env_file,
            non_interactive=True,
            warn_on_broad_permissions=True,
        )
        loaded_state = load_state_dir(args.state_dir)
        desired_state = loaded_state.desired_state
    except (OSError, StateValidationError) as error:
        raise SystemExit(_redacted_cli_error(error)) from error
    if desired_state is None:
        raise SystemExit(
            _redacted_cli_error(RuntimeError("No desired state found in the state directory."))
        )
    coder_hostname = desired_state.hostnames.get("coder")
    notes: list[str] = []
    if coder_hostname is None:
        notes = ["Coder is not part of this stack; nothing to sync."]
    else:
        litellm_keys: LiteLLMGeneratedKeys | None = None
        try:
            litellm_keys = ensure_litellm_generated_keys(args.state_dir)
        except (OSError, StateValidationError) as error:
            # Gateway rows are one lane; the command keeps going without them.
            notes = [f"LiteLLM identity sync skipped: {error}"]
        casdoor_identity_inputs = _casdoor_identity_inputs(
            raw_env=raw_env, desired_state=desired_state, state_dir=args.state_dir
        )
        # ADR 0018: the private-folder lane rides the same SeaweedFS backend
        # identity the coder phase's builder resolves — without it the lane
        # stays inert and no Private-<login> row ever converges on a
        # timer-driven pass.
        s3_access_key = desired_state.seaweedfs_access_key
        s3_secret_key = desired_state.seaweedfs_secret_key
        if s3_access_key is None and s3_secret_key is None:
            generated_seaweedfs = ensure_seaweedfs_generated_secrets(args.state_dir)
            s3_access_key = generated_seaweedfs.access_key
            s3_secret_key = generated_seaweedfs.secret_key
        # ADR 0018 checkbox bridge: the gate group named by the folder spec
        # (default `Shared:team` -> `team`) is what the Casdoor group mirror
        # converges on this box.
        from dokploy_wizard.dokploy.filex import parse_shared_folders

        filex_shared_gate_group = parse_shared_folders(
            raw_env.values.get("FILEX_SHARED_FOLDERS")
        )[0][1]
        try:
            notes.extend(
                sync_stack_identities(
                    coder_hostname=coder_hostname,
                    stack_name=desired_state.stack_name,
                    admin_email=raw_env.values.get("DOKPLOY_ADMIN_EMAIL", "admin@example.com"),
                    admin_password=raw_env.values.get(
                        "DOKPLOY_ADMIN_PASSWORD", _DEFAULT_DOKPLOY_ADMIN_PASSWORD
                    ),
                    gitea_hostname=desired_state.hostnames.get("gitea") or "",
                    filex_hostname=desired_state.hostnames.get("filex") or "",
                    state_dir=args.state_dir,
                    casdoor_seed=casdoor_identity_inputs[0],
                    casdoor_api=casdoor_identity_inputs[1],
                    s3_endpoint_url=_seaweedfs_internal_s3_endpoint(desired_state),
                    s3_access_key=s3_access_key or "",
                    s3_secret_key=s3_secret_key or "",
                    filex_shared_gate_group=filex_shared_gate_group,
                    litellm_admin_api=(
                        None
                        if litellm_keys is None
                        else LiteLLMAdminClient(
                            api_url="http://127.0.0.1:4000",
                            master_key=litellm_keys.master_key,
                        )
                    ),
                    # Declared collaborator passwords (ADR 0016) ride the same
                    # env file the timer unit baked into its ExecStart line.
                    collaborator_passwords=parse_collaborator_passwords(raw_env.values),
                )
            )
        except CoderError as error:
            raise SystemExit(_redacted_cli_error(error)) from error
    print(
        json.dumps(
            {
                "mode": "sync-identities",
                "coder": coder_hostname,
                "notes": notes,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _handle_upgrade(args: argparse.Namespace) -> int:
    try:
        summary = run_upgrade_flow(
            env_file=args.env_file,
            state_dir=args.state_dir,
            check=args.check,
            litellm_tag=args.litellm,
            casdoor_tag=args.casdoor,
            allow_major=args.allow_major,
            dry_run=args.dry_run,
            non_interactive=args.non_interactive,
            confirm_file=args.confirm_file,
            refresh_pins=args.refresh_pins,
            age_days=args.age_days,
        )
    except (
        OSError,
        StateValidationError,
        UpgradeError,
        PreflightError,
        DokployBootstrapError,
        CloudflareError,
        SharedCoreError,
        TailscaleError,
        HeadscaleError,
        CoderError,
        LifecycleDriftError,
        MatrixError,
        SeaweedFsError,
    ) as error:
        raise SystemExit(_redacted_cli_error(error)) from error

    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def _handle_verify_jail(args: argparse.Namespace) -> int:
    """ADR 0033 live ban proof — on-box, self-cleaning (see host_cage docs)."""
    from dokploy_wizard.host_cage import prove_traefik_jail

    if os.geteuid() != 0:
        print("verify-jail must run on the box as root (ip addr + fail2ban-client control)")
        return 2
    url = args.url
    if not url:
        if not args.env_file:
            print("pass --url, or --env-file to derive https://litellm.<ROOT_DOMAIN>/v1/chat/completions")
            return 2
        values = parse_env_file(args.env_file).values
        root_domain = (values.get("ROOT_DOMAIN") or "").strip().lower()
        if not root_domain:
            print("ROOT_DOMAIN is missing from the env file")
            return 2
        subdomain = (
            (values.get("LITELLM_ADMIN_SUBDOMAIN") or "").strip().lower() or "litellm"
        )
        url = f"https://{subdomain}.{root_domain}/v1/chat/completions"
    proven, receipts = prove_traefik_jail(url=url)
    for receipt in receipts:
        print(f"- {receipt}")
    if proven:
        print("PASS: the traefik jail banned the proof source and the f2b chain jumped in DOCKER-USER.")
        return 0
    print("FAIL: ban path not proven — see receipts above.")
    return 1


def _security_cert_lines(acme_path: str) -> list[str]:
    import base64
    import datetime
    import os
    import ssl
    import tempfile

    lines: list[str] = []
    try:
        with open(acme_path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return ["  acme store unreadable (no certs yet?)"]

    def leaf_pem(blob: object) -> bytes | None:
        # Box-measured: acme.json's `certificate` is base64(PEM chain); this
        # Dokploy-bundled Traefik carries NO notAfter JSON field, so the leaf
        # is the only source of truth for expiry. Only the first armor block
        # (the leaf) is parsed — the chain's intermediates would confuse it.
        if not isinstance(blob, str):
            return None
        try:
            raw = base64.b64decode(blob, validate=True)
        except Exception:
            return None
        start = raw.find(b"-----BEGIN CERTIFICATE-----")
        stop = raw.find(b"-----END CERTIFICATE-----")
        if start == -1 or stop == -1:
            return None
        return raw[start : stop + len(b"-----END CERTIFICATE-----")]

    def not_after(entry: Mapping[str, Any]) -> str | None:
        after = entry.get("notAfter")
        if isinstance(after, str) and after:
            return after
        pem = leaf_pem(entry.get("certificate"))
        if pem is None:
            return None
        handle = tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False)
        try:
            handle.write(pem)
            handle.close()
            return str(ssl._ssl._test_decode_cert(handle.name).get("notAfter") or "")  # type: ignore[attr-defined]  # noqa: SLF001
        except Exception:
            return None
        finally:
            os.unlink(handle.name)

    def parse(value: str | None) -> datetime.datetime | None:
        if not value:
            return None
        text = value.strip()
        for suffix in (" GMT", " UTC"):
            if text.endswith(suffix):
                text = text[: -len(suffix)]
                break
        try:
            return datetime.datetime.strptime(text, "%b %d %H:%M:%S %Y").replace(
                tzinfo=datetime.timezone.utc
            )
        except ValueError:
            pass
        try:
            return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    limit = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)
    rows: list[tuple[str, datetime.datetime | None]] = []
    resolvers = data.values() if isinstance(data, dict) else ()
    for resolver in resolvers:
        if not isinstance(resolver, dict):
            continue
        entries = resolver.get("Certificates", ())
        for entry in entries if isinstance(entries, list) else ():
            if not isinstance(entry, dict):
                continue
            domain = entry.get("domain")
            domain = domain if isinstance(domain, dict) else {}
            main = str(domain.get("main") or "?")
            rows.append((main, parse(not_after(entry))))
    for main, when in sorted(set(rows)):
        if when is None:
            lines.append(f"  {main}: unparsable notAfter")
            continue
        days = (when - datetime.datetime.now(datetime.timezone.utc)).days
        flag = "  <-- renewing?" if when < limit else ""
        lines.append(f"  {main}: expires {when.date().isoformat()} ({days}d){flag}")
    return lines or ["  (no certificates in the store yet)"]


def _security_capture(argv: list[str]) -> str:
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return "(unavailable)"
    return (completed.stdout or completed.stderr or "").strip() or "(empty)"


def _handle_security(args: argparse.Namespace) -> int:
    """ADR 0033 zero-extra-UI dashboard: the cage posture as text."""
    import shutil

    from dokploy_wizard.host_cage import (
        REPORT_HTTPD_PORT,
        TRAEFIK_ACCESS_LOG_PATH,
        resolve_acme_json_path,
    )

    print("dokploy-wizard security posture (read-only)")

    print("\nfirewall")
    ufw = _security_capture(["ufw", "status", "numbered"])
    ufw_lines = ufw.splitlines()
    for line in ufw_lines[:1] or ["  (unavailable)"]:
        print(f"  {line}")
    for line in ufw_lines[1:]:
        if any(token in line for token in ("ALLOW", "DENY", "LIMIT")):
            print(f"  {line.strip()}")

    print("\nfail2ban")
    jails = _security_capture(["fail2ban-client", "status"])
    active = ""
    for line in jails.splitlines():
        if "Jail list" in line:
            active = line.split(":", 1)[1].strip()
    if not active:
        print("  (no jails — is fail2ban running?)")
    for jail in [name.strip() for name in active.split(",") if name.strip()]:
        status = _security_capture(["fail2ban-client", "status", jail])
        current = lifetime = "?"
        for line in status.splitlines():
            if "Currently banned" in line:
                current = line.split(":", 1)[1].strip()
            elif "Total banned" in line:
                lifetime = line.split(":", 1)[1].strip()
        print(f"  jail {jail}: currently-banned={current} lifetime={lifetime}")

    print("\ncertificates (from the ACME store ground truth)")
    for line in _security_cert_lines(resolve_acme_json_path()):
        print(line)

    print("\nhost")
    total, _used, free = shutil.disk_usage("/")
    used_pct = round((total - free) / total * 100) if total else 0
    print(f"  disk /: {used_pct}% used")
    updates = _security_capture(["sh", "-c", "LANG=C apt-get -s upgrade 2>/dev/null | awk '/^Inst/' | grep -c security"])
    print(f"  pending security updates: {updates}")
    for unit in ("ssh", "fail2ban", "docker", "dokploy-wizard-cage", "dokploy-wizard-report-httpd", "dokploy-wizard-report.timer"):
        print(f"  unit {unit}: {_security_capture(['systemctl', 'is-active', unit])}")

    print("\nedge log")
    try:
        size = os.path.getsize(TRAEFIK_ACCESS_LOG_PATH)
        print(f"  {TRAEFIK_ACCESS_LOG_PATH}: {size / (1024 * 1024):.1f} MB live")
    except OSError:
        print("  access log missing")
    rotated = _security_capture(
        ["sh", "-c", f"ls -1 {TRAEFIK_ACCESS_LOG_PATH}.* 2>/dev/null | wc -l"]
    )
    print(f"  rotated generations on disk: {rotated}")

    print("\nimage pins")
    import datetime as _datetime

    try:
        from dokploy_wizard.image_pins import describe_pins
        from dokploy_wizard.state.store import load_image_pins

        state_dir = getattr(args, "state_dir", None) or Path(".dokploy-wizard-state")
        pins = load_image_pins(Path(state_dir))
        rows = describe_pins(pins, now=_datetime.datetime.now(_datetime.timezone.utc))
        if not rows:
            print("  no pins yet (run `upgrade --refresh-pins`; the daily timer adopts after the quiet period)")
        for name, row in sorted(rows.items()):
            print("  " + " ".join(f"{key}={value}" for key, value in sorted(row.items())))
    except ImportError:
        print("  (pins module unavailable)")

    print("\nreport")
    tailscale_ip = _security_capture(["tailscale", "ip", "-4"])
    if tailscale_ip and "(unavailable)" not in tailscale_ip:
        print(f"  tailnet: http://{tailscale_ip.splitlines()[0]}:{REPORT_HTTPD_PORT}/")
    print(f"  on-box:  http://127.0.0.1:{REPORT_HTTPD_PORT}/")
    print("  (page refreshes hourly via dokploy-wizard-report.timer; force: systemctl start dokploy-wizard-report)")
    return 0


def _handle_tailscale_claim(args: argparse.Namespace) -> int:
    """ADR 0037: claim (or verify-and-reuse) the wizard's tailnet credential."""
    from dokploy_wizard.tailnets import env_field_for, resolve_tailnets
    from dokploy_wizard.tailscale import claim as tailnet_claim

    values = dict(parse_env_file(args.env_file).values)
    net_id = args.net_id.strip().lower() or "tailscale"
    stack_name = (values.get("STACK_NAME") or "").strip()
    try:
        tailnets = resolve_tailnets(values, stack_name=stack_name or "wizard")
    except ValueError as error:
        print(str(error))
        return 2
    net = next((item for item in tailnets if item.net_id == net_id), None)
    if net is None:
        print(f"no tailnet row {net_id!r} in this env file; rows: {[t.net_id for t in tailnets]}")
        return 2
    tags = tuple(
        (tag.strip() for tag in args.tags.split(",") if tag.strip())
        if args.tags
        else (net.tags or ())
    )
    hostname = args.hostname or net.hostname or (f"{stack_name}-box" if stack_name else "")
    session_factory = None
    if not args.check:
        try:
            from dokploy_wizard.tailscale.console_browser import make_session_factory
        except ImportError:  # pragma: no cover - optional extra
            print(
                "the claim flow needs the optional browser extra:\n"
                "  uv sync --extra claim                  (this checkout)\n"
                "  pip install 'dokploy-wizard[claim]'    (installed wheel)\n"
                "then run `playwright install chromium` once.\n"
                "With a credential already in the env file, --check works without it.",
                file=sys.stderr,
            )
            return 2
        session_factory = make_session_factory(
            headless=True if args.headless else None,
        )
    try:
        receipt, oauth = tailnet_claim.run_claim(
            env_values=values,
            tags=tags,
            hostname=hostname,
            session_factory=session_factory,
            on_status=lambda message: print(message, file=sys.stderr),
            mint_auth_key=args.rotate_auth_key,
            renew=args.renew,
            renew_before_seconds=args.renew_before_days * 86_400,
            force_mint=args.force_mint,
        )
    except tailnet_claim.TailscaleClaimError as error:
        print(str(error))
        return 2
    updates: dict[str, str] = {}
    if oauth is not None:
        updates.update(oauth.as_env())
    minted_key = tailnet_claim.take_minted_key(receipt)
    if minted_key:
        key_field = (
            "TAILSCALE_AUTH_KEY"
            if net_id == "tailscale" and not (values.get("TAILNETS") or "").strip()
            else env_field_for(net_id, "AUTH_KEY")
        )
        updates[key_field] = minted_key
    if updates:
        tailnet_claim.upsert_env_keys(args.env_file, updates)
    for line in receipt.redacted_lines():
        print(line)
    if updates:
        print(f"  env: wrote {', '.join(sorted(updates))} to {args.env_file} (0600)")
    return 0


def _handle_contabo_claim(args: argparse.Namespace) -> int:
    """ADR 0034 + 0037: verify the Contabo credential set and pin the instance."""
    from dokploy_wizard.env_io import upsert_env_keys
    from dokploy_wizard.snapshots.base import CONTABO_INSTANCE_ENV_KEY
    from dokploy_wizard.snapshots.claim import (
        ContaboClaimError,
        ensure_operator_cntb,
        missing_credentials,
        run_contabo_claim,
    )

    values = dict(parse_env_file(args.env_file).values)
    missing = missing_credentials(values)
    if missing:
        print(
            f"missing {', '.join(missing)} — mint the API pair in the Contabo panel "
            "(my.contabo.com → API Access; the credentials are panel-only, the API "
            "cannot mint them) and add them to the env file"
        )
        return 2
    try:
        binary, install_receipt = ensure_operator_cntb()
    except ContaboClaimError as error:
        print(str(error))
        return 2
    print(f"cntb: {install_receipt}")
    try:
        receipt = run_contabo_claim(env_values=values, binary=binary)
    except ContaboClaimError as error:
        print(str(error))
        return 2
    for line in receipt.redacted_lines():
        print(line)
    if args.check:
        print("  check only (nothing written)")
        return 0
    if receipt.pinned_preexisting and receipt.verified_pin:
        return 0
    if receipt.pinned_preexisting:  # unverifiable pin — left as-is
        return 0
    upsert_env_keys(args.env_file, {CONTABO_INSTANCE_ENV_KEY: receipt.instance_id})
    print(
        f"  env: wrote {CONTABO_INSTANCE_ENV_KEY} to {args.env_file} (0600); "
        "a remote modify/upload carries the pin to the box"
    )
    return 0


def _handle_claim_gateway(args: argparse.Namespace) -> int:
    """ADR 0038: the PIN-gated browser-login gateway (operator-side)."""
    from dokploy_wizard.claim_gateway import CfPinError, ClaimGatewayError
    from dokploy_wizard.claim_gateway.service import resolve_emails, run_claim_gateway
    from dokploy_wizard.claim_gateway.vendored import verify_vendor_manifest

    values = dict(parse_env_file(args.env_file).values)
    if args.check:
        from dokploy_wizard.claim_gateway.vendored import tooling_notes

        problems = list(verify_vendor_manifest())
        for note in tooling_notes():
            print(f"note: {note}")
        if problems:
            for problem in problems:
                print(problem)
            return 1
        print("vendored cf-pin in-pin (sha256 verified); ready to publish")
        return 0
    emails = resolve_emails(args.email, values)
    if not emails:
        print(
            "no gate addresses: pass --email or set CLAIM_GATEWAY_EMAIL "
            "(WIZARD_ALERT_EMAIL works too) in the env file"
        )
        return 2
    try:
        receipt = run_claim_gateway(
            env_path=args.env_file,
            env_values=values,
            emails=emails,
            providers=args.provider,
            host=args.host,
            timeout_minutes=args.timeout_minutes,
        )
    except (ClaimGatewayError, CfPinError) as error:
        print(str(error))
        return 1
    for line in receipt.redacted_lines():
        print(line)
    return 0 if all(status == "done" for status in receipt.statuses.values()) else 1


def _handle_snapshot(args: argparse.Namespace) -> int:
    """ADR 0034 operator + timer verb for whole-VM snapshots."""
    from dokploy_wizard.snapshots import (
        SnapshotProviderError,
        install_cntb,
        plan_pruning,
        resolve_provider,
        run_snapshot_pass,
    )

    values = dict(parse_env_file(args.env_file).values)
    try:
        provider = resolve_provider(values)
    except ValueError as error:
        print(str(error))
        return 2
    if provider is None:
        detail = (
            "snapshot lane off: SNAPSHOT_AUTO_BACKUP is explicitly off"
            if (values.get("SNAPSHOT_AUTO_BACKUP") or "").strip().lower()
            in {"false", "0", "no", "off"}
            else "snapshot lane off: no provider signal (set SNAPSHOT_PROVIDER or the CONTABO_* credential set)"
        )
        print(detail)
        return 0 if args.automatic else 2
    if args.status:
        try:
            snapshots = provider.list_snapshots()
        except SnapshotProviderError as error:
            print(f"provider read failed: {error}")
            return 1
        from datetime import UTC, datetime

        from dokploy_wizard.snapshots.base import (
            QUOTA_STORE_FILENAME,
            env_max_slots,
            read_max_snapshots,
        )

        status_cap = env_max_slots(values)
        status_state_dir = getattr(args, "state_dir", None)
        if status_cap is None and status_state_dir is not None:
            status_cap = read_max_snapshots(
                Path(status_state_dir) / QUOTA_STORE_FILENAME
            )
        # Mirror the pre-create plan the next automatic pass will run.
        plan = plan_pruning(
            snapshots,
            now=datetime.now(UTC),
            max_snapshots=None if status_cap is None else max(status_cap - 1, 0),
        )
        print(json.dumps({
            "count": len(snapshots),
            "max_snapshots": status_cap,
            "snapshots": [
                {"id": s.id, "name": s.name, "created_at": s.created_at.isoformat()}
                for s in snapshots
            ],
            "next_pass_would_delete": sorted(s.name or s.id for s in plan.delete),
        }, indent=2, sort_keys=True))
        return 0
    if args.now and os.geteuid() != 0:
        print("snapshot --now must run as root (the cntb installer writes /usr/local/bin)")
        return 2
    installed, receipt = install_cntb()
    print(f"cntb: {receipt}")
    if not installed:
        return 1
    from datetime import UTC, datetime

    from dokploy_wizard.snapshots.base import QUOTA_STORE_FILENAME, env_max_slots

    state_dir_arg = getattr(args, "state_dir", None)
    quota_path = (
        Path(state_dir_arg) / QUOTA_STORE_FILENAME if state_dir_arg is not None else None
    )
    try:
        pass_receipt = run_snapshot_pass(
            provider,
            now=datetime.now(UTC),
            max_slots=env_max_slots(values),
            quota_path=quota_path,
        )
    except SnapshotProviderError as error:
        print(f"snapshot pass failed: {error}")
        if args.automatic:
            _snapshot_failure_alert(str(error))
        return 1
    print(json.dumps({
        "created": pass_receipt.created,
        "deleted": list(pass_receipt.deleted),
        "kept": list(pass_receipt.kept),
        "notes": list(pass_receipt.notes),
    }, indent=2, sort_keys=True))
    return 0


def _snapshot_failure_alert(detail: str) -> None:
    """Best-effort ADR 0033 mail; the journal keeps the full failure anyway."""
    from dokploy_wizard.host_cage import send_alert_notice

    send_alert_notice("[ALERT] dokploy-wizard snapshot pass failed", detail)


def _handle_uninstall(args: argparse.Namespace) -> int:
    try:
        summary = run_uninstall_flow(
            state_dir=args.state_dir,
            destroy_data=args.destroy_data,
            dry_run=args.dry_run,
            non_interactive=args.non_interactive,
            confirm_file=args.confirm_file,
        )
    except (
        OSError,
        StateValidationError,
        UninstallConfirmationError,
        UninstallExecutionError,
        UninstallPlanningError,
    ) as error:
        raise SystemExit(_redacted_cli_error(error)) from error

    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def _handle_inspect_state(args: argparse.Namespace) -> int:
    try:
        loaded_state = load_state_dir(args.state_dir)
        raw_env = parse_env_file(args.env_file)
        desired_state = resolve_desired_state(raw_env)
        snapshot = _build_public_inspection_snapshot(
            raw_env=raw_env,
            desired_state=desired_state,
            litellm_generated_keys=load_litellm_generated_keys(args.state_dir),
            seaweedfs_generated_secrets=load_seaweedfs_generated_secrets(args.state_dir),
            federated_pack_env_values=_federated_pack_env_values(
                desired_state=desired_state, state_dir=args.state_dir
            ),
        )
        snapshot["live_drift"] = build_live_drift_report(
            desired_state=desired_state,
            ownership_ledger=loaded_state.ownership_ledger,
        )
        # ADR 0029 B6: the direct-ingress posture — the managed DNS set the
        # networking phase converges, the credential lane that signs for it,
        # and one INFO line per retired tunnel-era key still carried.
        snapshot["cloudflare_direct"] = _build_cloudflare_direct_status(
            raw_env=raw_env,
            desired_state=desired_state,
            state_dir=args.state_dir,
        )
        # ADR 0030: the deploy-key posture from the state document (live
        # sshd truths belong to the pass summaries; inspect-state stays
        # read-only-document-only so it stays honest off-box).
        snapshot["host_ssh"] = host_ssh_inspection_section(args.state_dir)
        snapshot = cast(dict[str, Any], redact_data(snapshot))
        if not args.dry_run:
            write_inspection_snapshot(args.state_dir, _redacted_raw_env_input(raw_env), snapshot)
    except (OSError, StateValidationError) as error:
        raise SystemExit(_redacted_cli_error(error)) from error

    print(json.dumps(snapshot, indent=2, sort_keys=True))
    return 0


def _build_cloudflare_direct_status(
    *, raw_env: RawEnvInput, desired_state: DesiredState, state_dir: Path
) -> dict[str, Any]:
    from dokploy_wizard.networking.cf_bootstrap import inspect_credential_lane
    from dokploy_wizard.networking.cloudflare import CloudflareError
    from dokploy_wizard.networking.planner import managed_dns_specs

    section: dict[str, Any] = {}
    try:
        specs = managed_dns_specs(raw_env=raw_env, desired_state=desired_state)
    except CloudflareError:
        specs = ()
        section["dns_error"] = (
            "managed DNS set unavailable: VPS_HOST must be the box's IPv4 (ADR 0029)."
        )
    section["managed_dns"] = [
        {
            "name": spec.name,
            "record_type": spec.record_type,
            "content": spec.content,
            "optional": spec.optional,
        }
        for spec in specs
    ]
    zone_id = str(raw_env.values.get("CLOUDFLARE_ZONE_ID", "") or "").strip()
    if zone_id:
        section["zone_id"] = zone_id
    section["credential"] = inspect_credential_lane(
        state_dir, env_token_present=bool(raw_env.values.get("CLOUDFLARE_API_TOKEN", "").strip())
    )
    notes: list[str] = []
    for retired_key in sorted(_RETIRED_CLOUDFLARE_ENV_KEYS):
        if retired_key in raw_env.values:
            notes.append(
                f"INFO: {retired_key} is retired (ADR 0029 B6): ignored on every pass, "
                "safe to delete from the env file."
            )
    if notes:
        section["notes"] = notes
    return section


_RETIRED_CLOUDFLARE_ENV_KEYS = frozenset({"CLOUDFLARE_TUNNEL_NAME", "CLOUDFLARE_TUNNEL_TOKEN"})

_INSPECT_REDACTION_VALUE = "<redacted>"
_INSPECT_SECRET_KEYS = (
    "API_KEY",
    "MASTER_KEY",
    "PASSWORD",
    "SALT_KEY",
    "SECRET",
    "TOKEN",
    "AUTH_KEY",
    "ACCESS_KEY",
    "VIRTUAL_KEY",
)


def _build_public_inspection_snapshot(
    *,
    raw_env: RawEnvInput,
    desired_state: DesiredState,
    litellm_generated_keys: LiteLLMGeneratedKeys | None = None,
    seaweedfs_generated_secrets: SeaweedFsGeneratedSecrets | None = None,
    federated_pack_env_values: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    snapshot = desired_state.to_dict()
    for key in ("seaweedfs_access_key", "seaweedfs_secret_key"):
        if snapshot.get(key) is not None:
            snapshot[key] = _INSPECT_REDACTION_VALUE
    if litellm_generated_keys is not None:
        snapshot["litellm"] = {
            "master_key": _INSPECT_REDACTION_VALUE,
            "salt_key": _INSPECT_REDACTION_VALUE,
            "virtual_keys": {
                consumer: _INSPECT_REDACTION_VALUE
                for consumer in sorted(litellm_generated_keys.virtual_keys)
            },
        }
    snapshot["seaweedfs_status"] = _build_seaweedfs_inspection_status(
        desired_state=desired_state,
        generated_secrets=seaweedfs_generated_secrets,
    )
    pack_env_specs = build_pack_env_specs(
        desired_state.stack_name,
        desired_state.enabled_packs,
        # ADR 0020 rung F: the Casdoor-seeded OIDC values are part of the pack
        # env projection even though they never enter the operator env file,
        # so inspect-state shows exactly what the pack lanes apply.
        {**raw_env.values, **(federated_pack_env_values or {})},
    )
    if pack_env_specs:
        snapshot["dokploy_env_specs"] = [
            dict(entry) for entry in redacted_env_spec_metadata(pack_env_specs)
        ]
    return snapshot


def _build_seaweedfs_inspection_status(
    *,
    desired_state: DesiredState,
    generated_secrets: SeaweedFsGeneratedSecrets | None,
) -> dict[str, Any]:
    enabled = "seaweedfs" in desired_state.enabled_packs
    generated_present = generated_secrets is not None
    return {
        "display_name": "SeaweedFS",
        "enabled": enabled,
        "hostname": desired_state.hostnames.get("s3") if enabled else None,
        "credential_source": None
        if not enabled
        else "env"
        if desired_state.seaweedfs_access_key is not None
        else "generated-state",
        "generated_runtime_values": [
            {
                "name": "access_key",
                "present": generated_present,
                "source": "seaweedfs-generated-secrets.json" if generated_present else None,
            },
            {
                "name": "secret_key",
                "present": generated_present,
                "source": "seaweedfs-generated-secrets.json" if generated_present else None,
            },
        ],
    }


def _redacted_raw_env_input(raw_env: RawEnvInput) -> RawEnvInput:
    return RawEnvInput(
        format_version=raw_env.format_version,
        values={
            key: (_INSPECT_REDACTION_VALUE if _raw_env_value_is_sensitive(key) else value)
            for key, value in raw_env.values.items()
        },
    )


def _raw_env_value_is_sensitive(key: str) -> bool:
    normalized = key.upper()
    return any(token in normalized for token in _INSPECT_SECRET_KEYS) or key_is_sensitive(key)


def _state_persistable_raw_env_input(raw_env: RawEnvInput) -> RawEnvInput:
    values = {
        key: value
        for key, value in raw_env.values.items()
        if key not in _EPHEMERAL_RAW_ENV_STATE_KEYS
    }
    return RawEnvInput(format_version=raw_env.format_version, values=values)


def _converge_cloudflare_bootstrap(
    *,
    raw_env: RawEnvInput,
    desired_state: DesiredState,
    state_dir: Path,
    dry_run: bool,
) -> dict[str, Any] | None:
    """ADR 0029 B5: the zone-token guard that runs before the networking phase.

    Verify the state-dir token (rotate-on-stale), or mint one through the cf
    device flow when this box has no credential and the operator opted in on
    an interactive terminal. Returns the outcome dict the summary reports, or
    None when the env-token lane carries on untouched (existing boxes:
    unchanged behavior, zero cf calls). Raises CfBootstrapError — a
    CloudflareError subclass the command handlers already redact — with the
    actionable B5 message when no lane exists.
    """
    env_token = str(raw_env.values.get("CLOUDFLARE_API_TOKEN", "") or "").strip()
    outcome = ensure_cloudflare_bootstrap_token(
        cli=CfCli(api_token=env_token or None),
        state_dir=state_dir,
        stack_name=desired_state.stack_name,
        root_domain=desired_state.root_domain,
        env_values=raw_env.values,
        interactive=_stdin_is_interactive(),
        dry_run=dry_run,
    )
    if outcome.action == "none":
        return None
    payload = outcome.to_dict()
    payload["ledger_changed"] = outcome.ledger_changed
    return payload


def _redacted_cli_error(error: BaseException) -> str:
    return redact_text(str(error))


def _docker_hub_credentials_from_env(raw_env: RawEnvInput) -> tuple[str, str] | None:
    username = raw_env.values.get("DOCKER_USERNAME", "").strip()
    pat = raw_env.values.get("DOCKER_PAT", "").strip()
    if username == "" and pat == "":
        return None
    if username != "" and pat != "":
        return username, pat
    missing = "DOCKER_PAT" if username else "DOCKER_USERNAME"
    raise StateValidationError(
        "Docker Hub authentication requires both DOCKER_USERNAME and DOCKER_PAT when "
        f"either key is set. Missing: {missing}."
    )


def _docker_login_if_configured(credentials: tuple[str, str] | None) -> None:
    if credentials is None:
        return

    username, pat = credentials
    command = ["docker", "login", "--username", username, "--password-stdin"]
    safe_username = _redact_docker_login_text(username, pat)
    try:
        completed = subprocess.run(
            command,
            input=pat,
            text=True,
            capture_output=True,
            check=False,
            timeout=_DOCKER_LOGIN_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as error:
        raise StateValidationError(
            "Docker Hub login could not run because the docker CLI was not found after "
            "host prerequisite checks."
        ) from error
    except subprocess.TimeoutExpired as error:
        raise StateValidationError(
            f"Docker Hub login timed out for username '{safe_username}' after "
            f"{_DOCKER_LOGIN_TIMEOUT_SECONDS} seconds."
        ) from error

    if completed.returncode == 0:
        return

    raise StateValidationError(
        f"Docker Hub login failed for username '{safe_username}' with exit code "
        f"{completed.returncode}.{_docker_login_failure_detail(completed, pat)}"
    )


def _docker_login_failure_detail(
    completed: subprocess.CompletedProcess[str], pat: str
) -> str:
    parts: list[str] = []
    stdout = _redact_docker_login_text(completed.stdout or "", pat).strip()
    stderr = _redact_docker_login_text(completed.stderr or "", pat).strip()
    if stdout:
        parts.append(f" stdout: {_truncate_docker_login_output(stdout)}")
    if stderr:
        parts.append(f" stderr: {_truncate_docker_login_output(stderr)}")
    if not parts:
        return " No output captured."
    return "".join(parts)


def _redact_docker_login_text(value: str, pat: str) -> str:
    redacted = value.replace(pat, "<REDACTED>") if pat else value
    return redact_text(redacted)


def _truncate_docker_login_output(value: str) -> str:
    if len(value) <= 500:
        return value
    return value[:497] + "..."


def run_install_flow(
    *,
    env_file: Path,
    state_dir: Path,
    dry_run: bool,
    raw_env: RawEnvInput | None = None,
    bootstrap_backend: DokployBootstrapBackend | None = None,
    tailscale_backend: TailscaleBackend | None = None,
    networking_backend: Any | None = None,
    shared_core_backend: SharedCoreBackend | None = None,
    headscale_backend: HeadscaleBackend | None = None,
    matrix_backend: MatrixBackend | None = None,
    seaweedfs_backend: SeaweedFsBackend | None = None,
    coder_backend: CoderBackend | None = None,
    allow_memory_shortfall: bool = False,
    prompt_for_memory_shortfall: bool = False,
    enforce_live_run_contamination_check: bool = False,
) -> dict[str, Any]:
    return _run_lifecycle_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=dry_run,
        raw_env=raw_env,
        bootstrap_backend=bootstrap_backend,
        tailscale_backend=tailscale_backend,
        networking_backend=networking_backend,
        shared_core_backend=shared_core_backend,
        headscale_backend=headscale_backend,
        matrix_backend=matrix_backend,
        seaweedfs_backend=seaweedfs_backend,
        coder_backend=coder_backend,
        allow_modify=False,
        remediate_install_host_prereqs=True,
        allow_memory_shortfall=allow_memory_shortfall,
        prompt_for_memory_shortfall=prompt_for_memory_shortfall,
        enforce_live_run_contamination_check=enforce_live_run_contamination_check,
    )


def run_modify_flow(
    *,
    env_file: Path,
    state_dir: Path,
    dry_run: bool,
    raw_env: RawEnvInput | None = None,
    bootstrap_backend: DokployBootstrapBackend | None = None,
    tailscale_backend: TailscaleBackend | None = None,
    networking_backend: Any | None = None,
    shared_core_backend: SharedCoreBackend | None = None,
    headscale_backend: HeadscaleBackend | None = None,
    matrix_backend: MatrixBackend | None = None,
    seaweedfs_backend: SeaweedFsBackend | None = None,
    coder_backend: CoderBackend | None = None,
    enforce_live_run_contamination_check: bool = False,
    force_phase: str | None = None,
    force_phase_reason: str | None = None,
) -> dict[str, Any]:
    if force_phase is not None and force_phase_reason is None:
        force_phase_reason = (
            f"Operator forced one real '{force_phase}' apply pass with --force-phase; "
            "the phase re-runs even though the plan otherwise classifies as no-op."
        )
    return _run_lifecycle_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=dry_run,
        raw_env=raw_env,
        bootstrap_backend=bootstrap_backend,
        tailscale_backend=tailscale_backend,
        networking_backend=networking_backend,
        shared_core_backend=shared_core_backend,
        headscale_backend=headscale_backend,
        matrix_backend=matrix_backend,
        seaweedfs_backend=seaweedfs_backend,
        coder_backend=coder_backend,
        allow_modify=True,
        remediate_install_host_prereqs=False,
        allow_memory_shortfall=False,
        prompt_for_memory_shortfall=False,
        enforce_live_run_contamination_check=enforce_live_run_contamination_check,
        force_phase=force_phase,
        force_phase_reason=force_phase_reason,
    )


def _apply_pins_refresh(
    *,
    report: dict[str, Any],
    env_file: Path,
    state_dir: Path,
    desired_state: DesiredState,
    raw_env_input: RawEnvInput,
    registry: ImageRegistry,
    age_days: int,
    probe: RuntimeProbe,
    modify_runner: Callable[..., dict[str, Any]] | None,
) -> dict[str, Any]:
    """ADR 0032 apply branch: write the pins document, adopt through modify.

    No typed-confirmation gate here: a quiet-period digest adoption re-runs
    the convergence engine over content the tag lane already chose and the
    quiet window already proved stable. The snapshot preserves the rollback,
    modify re-renders the compose digests, and the alert lane mails the one
    receipt. (Tag bumps keep the strict gate — they are human decisions.)
    """

    written = run_pins_refresh(
        desired_state=desired_state,
        env_values=dict(raw_env_input.values),
        state_dir=state_dir,
        registry=registry,
        age_days=age_days,
        check_only=False,
    )
    report["pins"] = written
    report["mode"] = "pins-refresh"
    adopted = [tuple(row.values()) for row in written["adopted"]]
    if not adopted:
        report["detail"] = (
            "Pins observed and written; nothing crossed the quiet period, "
            "so no redeploy was needed."
        )
        return report
    report["snapshot"] = capture_upgrade_snapshot(
        state_dir=state_dir,
        desired_state=desired_state,
        probe=probe,
    )
    report["modify"] = (modify_runner or run_modify_flow)(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        raw_env=raw_env_input,
        enforce_live_run_contamination_check=True,
    )
    report["mail"] = notify_pin_adoptions(adopted)
    report["detail"] = (
        f"Adopted {len(adopted)} digest pin(s) through the health-gated apply; "
        "expect one task restart per affected service (ref string changed, "
        "quiet-period bytes identical or proven)."
    )
    return report


def run_upgrade_flow(
    *,
    env_file: Path,
    state_dir: Path,
    check: bool = False,
    litellm_tag: str | None = None,
    casdoor_tag: str | None = None,
    allow_major: bool = False,
    dry_run: bool = False,
    non_interactive: bool = False,
    confirm_file: Path | None = None,
    refresh_pins: bool = False,
    age_days: int = 3,
    raw_env: RawEnvInput | None = None,
    registry: ImageRegistry | None = None,
    probe: RuntimeProbe | None = None,
    modify_runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    loaded_state = load_state_dir(state_dir)
    if not validate_existing_state(loaded_state):
        raise StateValidationError(
            "upgrade requires an installed wizard stack; run install first."
        )
    raw_env_input = raw_env or _load_install_raw_env(env_file, non_interactive=True)
    desired_state = resolve_desired_state(raw_env_input)
    registry_client = registry or HttpImageRegistry()
    runtime_probe = probe or DockerCliProbe()
    if refresh_pins and (litellm_tag is not None or casdoor_tag is not None):
        raise UpgradeError(
            "One action per invocation: --refresh-pins owns the digest lane, "
            "--litellm/--casdoor own the tag lane."
        )

    report: dict[str, Any] = {
        "command": "upgrade",
        "drift": build_upgrade_drift_report(
            desired_state=desired_state,
            litellm_env=dict(raw_env_input.values),
            state_dir=state_dir,
            registry=registry_client,
            probe=runtime_probe,
        ),
        "mode": "check",
    }
    if litellm_tag is not None and casdoor_tag is not None:
        raise UpgradeError(
            "One upgrade per invocation: pass either --litellm or --casdoor, not both."
        )
    # ADR 0032: every --check observes the pin catalog against an in-memory
    # copy, so --check stays read-only; the apply branch below re-runs the
    # same pass with write + adopt semantics.
    report["pins"] = run_pins_refresh(
        desired_state=desired_state,
        env_values=dict(raw_env_input.values),
        state_dir=state_dir,
        registry=registry_client,
        age_days=age_days,
        check_only=True,
    )
    if check or (litellm_tag is None and casdoor_tag is None and not refresh_pins):
        if litellm_tag is not None or casdoor_tag is not None:
            report["detail"] = "Tag bump ignored because --check was requested."
        return report
    if refresh_pins:
        return _apply_pins_refresh(
            report=report,
            env_file=env_file,
            state_dir=state_dir,
            desired_state=desired_state,
            raw_env_input=raw_env_input,
            registry=registry_client,
            age_days=age_days,
            probe=runtime_probe,
            modify_runner=modify_runner,
        )

    bumped = "litellm" if litellm_tag is not None else "casdoor"
    flag = f"--{bumped}"
    target_tag = litellm_tag if litellm_tag is not None else casdoor_tag
    assert target_tag is not None
    if bumped == "litellm":
        plan = resolve_litellm_bump_plan(
            desired_state=desired_state,
            litellm_env=dict(raw_env_input.values),
            state_dir=state_dir,
            registry=registry_client,
            target_tag=target_tag,
            allow_major=allow_major,
        )
    else:
        plan = resolve_casdoor_bump_plan(
            desired_state=desired_state,
            casdoor_env=dict(raw_env_input.values),
            state_dir=state_dir,
            registry=registry_client,
            target_tag=target_tag,
            allow_major=allow_major,
        )
    report["plan"] = plan
    if dry_run:
        report["mode"] = "dry-run"
        report["detail"] = (
            f"Dry run: validated the {bumped.title()} tag bump; nothing was snapshotted or applied."
        )
        return report

    confirm_upgrade_apply(non_interactive=non_interactive, confirm_file=confirm_file)
    snapshot = capture_upgrade_snapshot(
        state_dir=state_dir,
        desired_state=desired_state,
        probe=runtime_probe,
    )
    if bumped == "litellm":
        apply_litellm_pin(state_dir=state_dir, plan=plan, desired_state=desired_state)
    else:
        apply_casdoor_pin(state_dir=state_dir, plan=plan, desired_state=desired_state)
    report["mode"] = "applied"
    report["snapshot"] = snapshot
    report["rollback"] = {
        "command": f"upgrade --env-file <file> --state-dir <dir> {flag} {plan['previous_tag']}",
        "detail": (
            "Re-running upgrade with the previous tag restores the pin and forces the "
            "same redeploy path; the snapshot keeps the pre-upgrade state copy and the "
            "shared-core SQL dump for manual database rollback."
        ),
    }
    report["modify"] = (modify_runner or run_modify_flow)(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        raw_env=raw_env_input,
        enforce_live_run_contamination_check=True,
        force_phase="shared_core",
        force_phase_reason=(
            "Upgrade repinned shared-core images out of band; forcing one "
            "real shared_core pass so the compose app renders the new pin."
        ),
    )
    return report


def run_uninstall_flow(
    *,
    state_dir: Path,
    destroy_data: bool,
    dry_run: bool,
    non_interactive: bool,
    confirm_file: Path | None,
    uninstall_backend: UninstallBackend | None = None,
) -> dict[str, Any]:
    loaded_state = load_state_dir(state_dir)
    if not validate_existing_state(loaded_state):
        raise StateValidationError(
            "Cannot uninstall before a successful install has created persisted state."
        )

    assert loaded_state.raw_input is not None
    assert loaded_state.desired_state is not None
    assert loaded_state.applied_state is not None
    assert loaded_state.ownership_ledger is not None
    if (
        loaded_state.applied_state.desired_state_fingerprint
        != loaded_state.desired_state.fingerprint()
    ):
        raise StateValidationError(
            "Persisted applied state fingerprint does not match the persisted desired state."
        )

    plan = build_uninstall_plan(
        raw_input=loaded_state.raw_input,
        desired_state=loaded_state.desired_state,
        ownership_ledger=loaded_state.ownership_ledger,
        destroy_data=destroy_data,
    )
    confirmation_lines: tuple[str, ...] = ()
    if not dry_run:
        confirmation_lines = collect_confirmation_lines(
            non_interactive=non_interactive,
            confirm_file=confirm_file,
            mode=plan.mode,
            environment=loaded_state.desired_state.stack_name,
        )

    backend = uninstall_backend or _build_uninstall_backend(
        raw_input=loaded_state.raw_input,
        desired_state=loaded_state.desired_state,
        state_dir=state_dir,
        destroy_data=destroy_data,
    )
    execution = execute_uninstall_plan(
        state_dir=state_dir,
        raw_input=loaded_state.raw_input,
        desired_state=loaded_state.desired_state,
        ownership_ledger=loaded_state.ownership_ledger,
        plan=plan,
        backend=backend,
        dry_run=dry_run,
    )
    payload = {
        "confirmation_lines": list(confirmation_lines),
        "deleted_resources": [item.to_dict() for item in execution.deleted_resources],
        "destroy_data": destroy_data,
        "dry_run": dry_run,
        "environment": loaded_state.desired_state.stack_name,
        "mode": plan.mode,
        "remaining_completed_steps": list(execution.remaining_completed_steps),
        "retained_resources": [resource.to_dict() for resource in plan.retained_resources],
        "state_cleared": execution.state_cleared,
        "state_dir": str(state_dir),
        "warnings": list(plan.warnings),
    }
    if execution.reclaimed_docker_state is not None:
        payload["reclaimed_docker_state"] = execution.reclaimed_docker_state
    if execution.teardown_notes:
        payload["teardown_notes"] = list(execution.teardown_notes)
    return payload


def _build_uninstall_backend(
    *,
    raw_input: RawEnvInput,
    desired_state: DesiredState,
    state_dir: Path,
    destroy_data: bool = False,
) -> ShellUninstallBackend:
    """Compose-deletion-aware uninstall backend (ADR 0006 correction 15).

    The plain shell backend silently passed Dokploy-backed rows through,
    which let an uninstall clear the ledger while the daemon kept every
    container running (measured on the from-zero loop, pass 2). The Dokploy
    lane makes removal physical — token first, session as the fallback
    because the admin pair always outlives a generated key — and the
    executor's quiescence wait makes the claim verifiable.
    """
    values = raw_input.values
    api_url = desired_state.dokploy_api_url or values.get("DOKPLOY_API_URL") or LOCAL_HEALTH_URL
    admin_email, admin_password = _resolve_dokploy_admin_auth(values)
    compose_deleter, probe_cleaner = _build_uninstall_dokploy_lanes(
        api_url=api_url,
        api_key=values.get("DOKPLOY_API_KEY"),
        admin_email=admin_email,
        admin_password=admin_password,
        stack_name=desired_state.stack_name,
    )
    coder_teardown: Callable[[], list[str]] | None = None
    coder_hostname = desired_state.hostnames.get("coder")
    if coder_hostname is not None and "coder" in desired_state.enabled_packs:
        stack_name = desired_state.stack_name
        coder_email, coder_password = admin_email, admin_password

        def coder_teardown() -> list[str]:
            from dokploy_wizard.dokploy.coder import teardown_workspaces_for_uninstall

            return teardown_workspaces_for_uninstall(
                state_dir=state_dir,
                stack_name=stack_name,
                hostname=str(coder_hostname),
                email=coder_email or "",
                password=coder_password or "",
            )

    cloudflare_raw_input = with_cloudflare_state(raw_input, state_dir)
    cloudflare_backend = (
        CloudflareApiBackend(cloudflare_raw_input)
        if cloudflare_raw_input.values.get("CLOUDFLARE_API_TOKEN")
        else None
    )

    def cf_token_teardown(resource: Any) -> str:
        del resource
        return destroy_bootstrap_token(state_dir)

    return ShellUninstallBackend(
        cloudflare_raw_input,
        cloudflare_backend=cloudflare_backend,
        cf_token_teardown=cf_token_teardown,
        compose_deleter=compose_deleter,
        coder_teardown=coder_teardown,
        destroy_data=destroy_data,
        probe_cleaner=probe_cleaner,
    )


def _build_uninstall_dokploy_lanes(
    *,
    api_url: str,
    api_key: str | None,
    admin_email: str | None,
    admin_password: str | None,
    stack_name: str,
) -> tuple[Callable[[str], None] | None, Callable[[], int] | None]:
    """(compose deleter, auth-probe cleaner) over the token+session lanes.

    Pass 4 measured the second lane's necessity: the qualification lane's
    `*-dokploy-wizard-auth-probe` project is deliberately transient — every
    INSTALL gc's prior generations before creating its own — so an uninstall
    left the probe container running, tripped the quiescence wait, and
    polluted the next proof's leftover gate. The same lane class that deletes
    ledger composes deletes the probe's, then the project row.
    """
    token_client = (
        make_token_client(api_url=api_url, api_key=str(api_key), rest_cls=DokployApiClient)
        if api_key
        else None
    )
    session_client = (
        DokployBootstrapAuthClient(base_url=api_url)
        if admin_email and admin_password
        else None
    )
    if token_client is None and session_client is None:
        return None, None

    def _delete(compose_id: str) -> None:
        last_error: Exception | None = None
        for lane in (token_client, session_client):
            if lane is None:
                continue
            try:
                _lane_delete_compose(lane, compose_id, admin_email, admin_password)
                return
            except (DokployApiError, DokployBootstrapAuthError, OSError) as exc:
                if _dokploy_already_gone(str(exc)):
                    # Already gone upstream: an uninstall pass converges. A
                    # 404 cannot distinguish a missing compose from a missing
                    # route, so this is only safe because the route string is
                    # box-proven (compose.DELETE at the pinned Dokploy; a
                    # wrong procedure name would converge silently forever).
                    return
                last_error = exc
        raise DokployApiError(f"Unable to remove Dokploy compose '{compose_id}': {last_error}")

    def _clean_probes() -> int:
        project_name = f"{stack_name}-dokploy-wizard-auth-probe"
        removed = 0
        for lane in (token_client, session_client):
            if lane is None:
                continue
            for project_id, compose_ids in _lane_probe_projects(
                lane, project_name, admin_email, admin_password
            ):
                for compose_id in compose_ids:
                    try:
                        _lane_delete_compose(lane, compose_id, admin_email, admin_password)
                    except (DokployApiError, DokployBootstrapAuthError, OSError):
                        pass  # best effort: the project row and quiescence lanes still catch it
                try:
                    _lane_delete_project(lane, project_id, admin_email, admin_password)
                    removed += 1
                except (DokployApiError, DokployBootstrapAuthError, OSError):
                    pass
        # Row deletes alone leak the sleep-3600 container on some passes
        # (box-measured 2026-12-14): sweep by name prefix so the quiescence
        # wait never trips on a ghost probe and the next proof's leftover
        # gate stays green.
        _gc_auth_probe_containers(stack_name)
        return removed

    return _delete, _clean_probes


def _dokploy_already_gone(text: str) -> bool:
    lowered = text.lower()
    return any(
        needle in lowered
        for needle in (
            "status 404",
            "not found",
            "no such",
            "does not exist",
            "endpoint-unavailable",
        )
    )


def _lane_delete_compose(
    lane: object, compose_id: str, admin_email: str | None, admin_password: str | None
) -> None:
    if isinstance(lane, (DokployApiClient, DokployCliApiClient)):
        lane.delete_compose(compose_id=compose_id)
        return
    # Narrowing cast, not a class-qualified call: the session client's real
    # method must run through the instance (fakes and wrappers override it).
    session_lane = cast(DokployBootstrapAuthClient, lane)
    session_lane.delete_compose(
        admin_email=str(admin_email),
        admin_password=str(admin_password),
        compose_id=compose_id,
    )


def _lane_delete_project(
    lane: object, project_id: str, admin_email: str | None, admin_password: str | None
) -> None:
    if isinstance(lane, (DokployApiClient, DokployCliApiClient)):
        lane.delete_project(project_id=project_id)
        return
    session_lane = cast(DokployBootstrapAuthClient, lane)
    session_lane.delete_project(
        admin_email=str(admin_email),
        admin_password=str(admin_password),
        project_id=project_id,
    )


def _lane_probe_projects(
    lane: object, project_name: str, admin_email: str | None, admin_password: str | None
) -> list[tuple[str, list[str]]]:
    """(project_id, compose_ids) for every probe-named project visible to `lane`."""
    if isinstance(lane, (DokployApiClient, DokployCliApiClient)):
        rows: list[tuple[str, list[str]]] = []
        for project in lane.list_projects():
            if project.name != project_name:
                continue
            rows.append(
                (
                    project.project_id,
                    [
                        compose.compose_id
                        for environment in project.environments
                        for compose in environment.composes
                    ],
                )
            )
        return rows
    raw_rows = cast(DokployBootstrapAuthClient, lane).list_projects(
        admin_email=str(admin_email), admin_password=str(admin_password)
    )
    rows = []
    for row in raw_rows:
        if not isinstance(row, dict) or row.get("name") != project_name:
            continue
        project_id = row.get("projectId")
        if not isinstance(project_id, str) or project_id == "":
            continue
        compose_ids: list[str] = []
        environments = row.get("environments")
        if isinstance(environments, list):
            for environment in environments:
                composes = environment.get("composes") if isinstance(environment, dict) else None
                if not isinstance(composes, list):
                    continue
                compose_ids.extend(
                    str(compose["composeId"])
                    for compose in composes
                    if isinstance(compose, dict) and compose.get("composeId")
                )
        # A row without nested composes still gets the project.remove call:
        # Dokploy's own cascade takes the children, and the probe lane's
        # install-side GC proves the same shape for this API at the pin.
        rows.append((project_id, compose_ids))
    return rows


def _ensure_host_timer_pairs(
    *, env_file: Path, state_dir: Path, values: Mapping[str, str]
) -> list[str]:
    """ADR 0032/0034: install or refresh the quiet-machinery timer pairs.

    The pin-refresh pair always ships (observation is cheap and the adoption
    is the env-gated half). The snapshot pair ships only when a provider is
    configured, so an unconfigured box never runs a dead unit. The unit text
    bakes THIS checkout's src path — on the box that is the bundle the
    remote helper maintains, exactly like the coder identity timer.
    """
    import pathlib as _pathlib

    from dokploy_wizard.host_cage import install_timer_pair, render_pin_refresh_units

    repo_src = _pathlib.Path(__file__).resolve().parents[1]
    resolved_env = env_file.expanduser().resolve()
    resolved_state = state_dir.expanduser().resolve()
    service, timer = render_pin_refresh_units(
        env_file=str(resolved_env), state_dir=str(resolved_state), repo_src=str(repo_src)
    )
    notes, _installed = install_timer_pair(
        name="dokploy-wizard-pins", service_text=service, timer_text=timer
    )
    from dokploy_wizard.snapshots import resolve_provider as _resolve_snapshot_provider

    try:
        snapshot_provider = _resolve_snapshot_provider(values)
    except ValueError as error:
        # A half-configured lane must not break the phase: say so and move on
        # (the snapshot verb stays loud about the same problem).
        notes.append(f"snapshot timer pair not installed: {error}")
        snapshot_provider = None
    if snapshot_provider is not None:
        from dokploy_wizard.snapshots import render_snapshot_units

        snap_service, snap_timer = render_snapshot_units(
            env_file=resolved_env, state_dir=resolved_state, repo_src=repo_src
        )
        snap_notes, _ = install_timer_pair(
            name="dokploy-wizard-snapshot", service_text=snap_service, timer_text=snap_timer
        )
        notes.extend(snap_notes)
    return notes


def _run_lifecycle_flow(
    *,
    env_file: Path,
    state_dir: Path,
    dry_run: bool,
    raw_env: RawEnvInput | None,
    bootstrap_backend: DokployBootstrapBackend | None,
    tailscale_backend: TailscaleBackend | None,
    tailscale_netns_backend: Any | None = None,
    networking_backend: Any | None,
    shared_core_backend: SharedCoreBackend | None,
    headscale_backend: HeadscaleBackend | None,
    matrix_backend: MatrixBackend | None,
    seaweedfs_backend: SeaweedFsBackend | None,
    coder_backend: CoderBackend | None,
    allow_modify: bool,
    remediate_install_host_prereqs: bool,
    allow_memory_shortfall: bool,
    prompt_for_memory_shortfall: bool,
    enforce_live_run_contamination_check: bool,
    force_phase: str | None = None,
    force_phase_reason: str | None = None,
) -> dict[str, Any]:
    loaded_state = load_state_dir(state_dir)
    existing_state = validate_existing_state(loaded_state)
    raw_env = raw_env or parse_env_file(env_file)
    desired_state = resolve_desired_state(raw_env)
    # ADR 0032: every compose render in this pass reads digests from the
    # store on disk; absent store (fresh box) behaves exactly like pre-ADR.
    from dokploy_wizard.image_pins import set_active_pins

    set_active_pins(load_image_pins(state_dir))
    backend = bootstrap_backend or ShellDokployBootstrapBackend(raw_env)
    ownership_ledger = loaded_state.ownership_ledger or OwnershipLedger(
        format_version=desired_state.format_version,
        resources=(),
    )

    disable_plan = None
    disable_execution: dict[str, Any] | None = None
    if allow_modify:
        if not existing_state:
            raise StateValidationError(
                "Cannot modify before a successful install has created state."
            )
        assert loaded_state.raw_input is not None
        assert loaded_state.desired_state is not None
        assert loaded_state.applied_state is not None
        assert loaded_state.ownership_ledger is not None
        lifecycle_plan = classify_modify_request(
            existing_raw=loaded_state.raw_input,
            existing_desired=loaded_state.desired_state,
            existing_applied=loaded_state.applied_state,
            existing_ledger=loaded_state.ownership_ledger,
            requested_raw=raw_env,
            requested_desired=desired_state,
        )
        lifecycle_plan = _fold_deferred_front_door_pass(
            lifecycle_plan,
            desired_state=desired_state,
            state_dir=state_dir,
            raw_env=raw_env,
            ownership_ledger=loaded_state.ownership_ledger,
        )
        if force_phase is not None:
            lifecycle_plan = force_phase_into_plan(
                lifecycle_plan,
                phase=force_phase,
                reason=force_phase_reason
                or (
                    "Upgrade repinned shared-core images out of band; forcing one "
                    "real shared_core pass so the compose app renders the new pin."
                ),
            )
        disable_plan = build_pack_disable_plan(
            existing_desired=loaded_state.desired_state,
            requested_desired=desired_state,
            ownership_ledger=loaded_state.ownership_ledger,
        )
    elif existing_state:
        assert loaded_state.raw_input is not None
        assert loaded_state.desired_state is not None
        assert loaded_state.applied_state is not None
        raw_env = _rehydrate_guided_retry_keys(
            env_file=env_file,
            state_dir=state_dir,
            loaded_state=loaded_state,
            raw_env=raw_env,
            dry_run=dry_run,
        )
        desired_state = resolve_desired_state(raw_env)
        try:
            lifecycle_plan = classify_install_request(
                existing_raw=loaded_state.raw_input,
                existing_desired=loaded_state.desired_state,
                existing_applied=loaded_state.applied_state,
                requested_raw=raw_env,
                requested_desired=desired_state,
            )
        except StateValidationError:
            if _can_restart_incomplete_install(loaded_state):
                lifecycle_plan = _build_restart_install_plan(desired_state)
            else:
                raise
    else:
        lifecycle_plan = LifecyclePlan(
            mode="install",
            reasons=("Fresh install requested against an empty state directory.",),
            applicable_phases=applicable_phases_for(desired_state),
            phases_to_run=applicable_phases_for(desired_state)[1:],
            preserved_phases=(),
            initial_completed_steps=(),
            start_phase="dokploy_bootstrap",
            raw_equivalent=False,
            desired_equivalent=False,
        )

    if allow_modify and existing_state and lifecycle_plan.mode != "noop":
        raw_env = _rehydrate_guided_retry_keys(
            env_file=env_file,
            state_dir=state_dir,
            loaded_state=loaded_state,
            raw_env=raw_env,
            dry_run=dry_run,
        )
        desired_state = resolve_desired_state(raw_env)
        ownership_ledger = loaded_state.ownership_ledger or OwnershipLedger(
            format_version=desired_state.format_version,
            resources=(),
        )

    docker_hub_credentials = _docker_hub_credentials_from_env(raw_env)

    if enforce_live_run_contamination_check:
        _validate_live_run_env_for_mutation(
            raw_env=raw_env,
            lifecycle_plan=lifecycle_plan,
            dry_run=dry_run,
        )
        _validate_live_drift_for_mutation(
            desired_state=desired_state,
            ownership_ledger=ownership_ledger,
            lifecycle_plan=lifecycle_plan,
            dry_run=dry_run,
        )
    host_facts = collect_host_facts(raw_env)
    # ADR 0028: the swap lane runs on EVERY real pass (install, rerun, modify,
    # including the noop ones that still read this far) — percent-of-RAM OOM
    # insurance, plan-neutral by construction, loud but never fatal.
    host_swap_summary = converge_host_swap(
        raw_env=raw_env,
        host_facts=host_facts,
        dry_run=dry_run,
    ).to_dict()
    host_prerequisite_summary: dict[str, Any] | None = None
    if remediate_install_host_prereqs and _host_supports_prerequisite_remediation(host_facts):
        host_facts, host_prerequisite_summary = _prepare_install_host_prerequisites(
            raw_env=raw_env,
            host_facts=host_facts,
            dry_run=dry_run,
        )
    # ADR 0029: the cage converges on every real pass (install included —
    # after the prerequisite remediation it is a no-op re-probe), and the
    # HOST_CAGE_DISABLE brake plus the Ubuntu-support gate both apply.
    host_cage_summary: dict[str, Any] | None = None
    if _host_supports_prerequisite_remediation(host_facts):
        host_cage_summary = converge_host_cage(
            raw_env=raw_env,
            dry_run=dry_run,
            backend_factory=UbuntuAptHostPrerequisiteBackend,
        )
    # ADR 0030: the root-SSH lane converges on every real pass, same gate
    # and same brakes as the cage (HOST_CAGE_DISABLE stops both; the narrower
    # SSH_KEY_DISABLE stops only this lane).
    host_ssh_summary: dict[str, Any] | None = None
    if _host_supports_prerequisite_remediation(host_facts):
        host_ssh_summary = converge_host_ssh(
            state_dir=state_dir,
            backend=UbuntuAptHostPrerequisiteBackend(raw_env),
            dry_run=dry_run,
        )
    # ADR 0032/0034: the quiet machinery (pin refresh; provider snapshots)
    # rides every real pass as an idempotent unit-pair install. Dry runs only
    # report what stands; no systemd writes without a mutation pass.
    host_timer_notes: list[str] = []
    if not dry_run and _host_supports_prerequisite_remediation(host_facts):
        host_timer_notes = _ensure_host_timer_pairs(
            env_file=env_file, state_dir=state_dir, values=raw_env.values
        )
    preflight_report = _run_preflight_report(
        desired_state=desired_state,
        host_facts=host_facts,
        allow_memory_shortfall=not allow_modify,
        lifecycle_plan=lifecycle_plan,
        loaded_state=loaded_state,
        bootstrap_backend=backend,
        existing_state=existing_state,
    )
    if not allow_modify:
        _require_install_memory_shortfall_override(
            preflight_report=preflight_report,
            allow_memory_shortfall=allow_memory_shortfall,
            prompt_for_memory_shortfall=prompt_for_memory_shortfall,
        )
    if not dry_run and lifecycle_plan.mode != "noop" and lifecycle_plan.phases_to_run:
        _docker_login_if_configured(docker_hub_credentials)
    persistable_raw_env = _state_persistable_raw_env_input(raw_env)
    if not dry_run and not existing_state:
        persist_install_scaffold(state_dir, persistable_raw_env, desired_state)
    litellm_generated_keys = load_litellm_generated_keys(state_dir)
    if not dry_run:
        ensure_litellm_generated_keys(state_dir)
        litellm_generated_keys = load_litellm_generated_keys(state_dir)
    require_real_dokploy_auth = _dokploy_api_auth_required(
        desired_state=desired_state,
        shared_core_backend=shared_core_backend,
        headscale_backend=headscale_backend,
        matrix_backend=matrix_backend,
        seaweedfs_backend=seaweedfs_backend,
        coder_backend=coder_backend,
    )
    # Dokploy API auth must be prepared even for noop plans: the phases still
    # execute (ledger validation), and without auth the backends silently
    # downgrade to the offline shell mock, producing bogus naming mismatches.
    raw_env = _ensure_dokploy_api_auth(
        env_file=env_file,
        raw_env=raw_env,
        desired_state=desired_state,
        bootstrap_backend=backend,
        dry_run=dry_run,
        require_real_dokploy_auth=require_real_dokploy_auth,
    )
    desired_state = resolve_desired_state(raw_env)
    # ADR 0029 B5: re-capture the persistable doc AFTER Dokploy auth (the
    # generated key belongs in raw-input.json) but BEFORE any Cloudflare
    # overlay — a state-dir token must never leak into the persisted pair, or
    # every modify would read it as a CLOUDFLARE_API_TOKEN change and fold
    # networking forever (the noop gate on a bootstrap box dies).
    persisted_raw_env = _state_persistable_raw_env_input(raw_env)
    # An injected networking backend is the test seam that replaces the box's
    # whole credential story: with it present the phase runs on the caller's
    # object, so the bootstrap guard (and its no-credential refusal) stays out
    # of the way. Production always runs the guard.
    cloudflare_bootstrap = (
        None
        if networking_backend is not None
        else _converge_cloudflare_bootstrap(
            raw_env=raw_env,
            desired_state=desired_state,
            state_dir=state_dir,
            dry_run=dry_run,
        )
    )
    raw_env = with_cloudflare_state(raw_env, state_dir)
    if cloudflare_bootstrap is not None and cloudflare_bootstrap.get("ledger_changed"):
        ownership_ledger = load_state_dir(state_dir).ownership_ledger or ownership_ledger
    if lifecycle_plan.mode != "noop":
        # Mutation-endpoint qualification only matters when this run mutates;
        # noop plans just re-validate ledger state against the (now real) backends.
        _qualify_dokploy_mutation_auth(
            raw_env=raw_env,
            desired_state=desired_state,
            dry_run=dry_run,
            require_real_dokploy_auth=require_real_dokploy_auth,
        )
    if not dry_run and lifecycle_plan.mode != "noop":
        write_target_state(state_dir, persistable_raw_env, desired_state)
    tailscale_phase_backend = tailscale_backend or ShellTailscaleBackend(raw_env)
    tailscale_netns_phase_backend = tailscale_netns_backend or ShellNetnsProvisioner(
        raw_env.values, state_dir=state_dir
    )
    cloudflare_backend = networking_backend or CloudflareApiBackend(raw_env)
    dokploy_session_client = _build_dokploy_session_client(
        raw_env=raw_env,
        api_url=desired_state.dokploy_api_url or LOCAL_HEALTH_URL,
    )
    shared_core_phase_backend = shared_core_backend or _build_shared_core_backend(
        raw_env=raw_env,
        state_dir=state_dir,
        desired_state=desired_state,
        session_client=dokploy_session_client,
        litellm_generated_keys=litellm_generated_keys,
    )
    headscale_phase_backend = headscale_backend or _build_headscale_backend(
        raw_env=raw_env,
        state_dir=state_dir,
        desired_state=desired_state,
        session_client=dokploy_session_client,
    )
    matrix_phase_backend = matrix_backend or _build_matrix_backend(
        raw_env=raw_env,
        state_dir=state_dir,
        desired_state=desired_state,
        session_client=dokploy_session_client,
    )
    moodle_phase_backend = _build_moodle_backend(
        raw_env=raw_env,
        state_dir=state_dir,
        desired_state=desired_state,
        session_client=dokploy_session_client,
    )
    docuseal_phase_backend = _build_docuseal_backend(
        raw_env=raw_env,
        state_dir=state_dir,
        desired_state=desired_state,
        session_client=dokploy_session_client,
    )
    filex_phase_backend = _build_filex_backend(
        raw_env=raw_env,
        state_dir=state_dir,
        desired_state=desired_state,
        session_client=dokploy_session_client,
    )
    gitea_phase_backend = _build_gitea_backend(
        raw_env=raw_env,
        state_dir=state_dir,
        desired_state=desired_state,
        session_client=dokploy_session_client,
    )
    seaweedfs_phase_backend = seaweedfs_backend or _build_seaweedfs_backend(
        raw_env=raw_env,
        state_dir=state_dir,
        desired_state=desired_state,
        session_client=dokploy_session_client,
    )
    coder_phase_backend = coder_backend or _build_coder_backend(
        raw_env=raw_env,
        state_dir=state_dir,
        desired_state=desired_state,
        session_client=dokploy_session_client,
    )
    # ADR 0029 fix 9: the networking phase's traefik-env lane speaks the
    # token client (same pattern every _build_*_backend uses), never the
    # bootstrap AUTH client — it has no settings procedures at all.
    _dokploy_api_url = desired_state.dokploy_api_url
    _dokploy_api_key = raw_env.values.get("DOKPLOY_API_KEY")
    dokploy_token_client = (
        make_token_client(
            api_url=str(_dokploy_api_url),
            api_key=str(_dokploy_api_key),
            rest_cls=DokployApiClient,
        )
        if _dokploy_api_url and _dokploy_api_key
        else None
    )
    lifecycle_backends = LifecycleBackends(
        bootstrap=backend,
        tailscale=tailscale_phase_backend,
        networking=cloudflare_backend,
        shared_core=shared_core_phase_backend,
        headscale=headscale_phase_backend,
        matrix=matrix_phase_backend,
        moodle=moodle_phase_backend,
        docuseal=docuseal_phase_backend,
        filex=filex_phase_backend,
        gitea=gitea_phase_backend,
        seaweedfs=seaweedfs_phase_backend,
        coder=coder_phase_backend,
        dokploy=dokploy_token_client,
        tailscale_netns=tailscale_netns_phase_backend,
    )

    try:
        validate_preserved_phases(
            raw_env=raw_env,
            desired_state=desired_state,
            ownership_ledger=ownership_ledger,
            preserved_phases=lifecycle_plan.preserved_phases,
            state_dir=state_dir,
            bootstrap_backend=backend,
            tailscale_backend=tailscale_phase_backend,
            networking_backend=cloudflare_backend,
            shared_core_backend=shared_core_phase_backend,
            headscale_backend=headscale_phase_backend,
            matrix_backend=matrix_phase_backend,
            moodle_backend=moodle_phase_backend,
            docuseal_backend=docuseal_phase_backend,
            filex_backend=filex_phase_backend,
            gitea_backend=gitea_phase_backend,
            seaweedfs_backend=seaweedfs_phase_backend,
            coder_backend=coder_phase_backend,
            tailscale_netns_backend=tailscale_netns_phase_backend,
        )
    except LifecycleDriftError as error:
        lifecycle_plan = _resume_plan_from_drift(
            lifecycle_plan=lifecycle_plan,
            drift_error=error,
        )

    if not dry_run:
        if existing_state:
            if loaded_state.applied_state is None or (
                loaded_state.applied_state.completed_steps != lifecycle_plan.initial_completed_steps
                or loaded_state.applied_state.desired_state_fingerprint
                != desired_state.fingerprint()
            ):
                write_applied_checkpoint(
                    state_dir,
                    AppliedStateCheckpoint(
                        format_version=desired_state.format_version,
                        desired_state_fingerprint=desired_state.fingerprint(),
                        completed_steps=lifecycle_plan.initial_completed_steps,
                        compose_artifact_hashes=(
                            {}
                            if loaded_state.applied_state is None
                            else dict(loaded_state.applied_state.compose_artifact_hashes)
                        ),
                        lifecycle_checkpoint_contract_version=(
                            LIFECYCLE_CHECKPOINT_CONTRACT_VERSION
                        ),
                    ),
                )

        if allow_modify and disable_plan is not None and disable_plan.deletions:
            execution = execute_uninstall_plan(
                state_dir=state_dir,
                raw_input=raw_env,
                desired_state=desired_state,
                ownership_ledger=ownership_ledger,
                plan=disable_plan,
                backend=_build_uninstall_backend(
                    raw_input=raw_env, desired_state=desired_state, state_dir=state_dir
                ),
                dry_run=False,
            )
            ownership_ledger = load_state_dir(state_dir).ownership_ledger or OwnershipLedger(
                format_version=desired_state.format_version,
                resources=(),
            )
            disable_execution = {
                "deleted_resources": [item.to_dict() for item in execution.deleted_resources],
                "remaining_completed_steps": list(execution.remaining_completed_steps),
                "retained_resources": [
                    resource.to_dict() for resource in disable_plan.retained_resources
                ],
                "warnings": list(disable_plan.warnings),
            }
            if execution.reclaimed_docker_state is not None:
                disable_execution["reclaimed_docker_state"] = execution.reclaimed_docker_state

    summary = execute_lifecycle_plan(
        state_dir=state_dir,
        dry_run=dry_run,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=ownership_ledger,
        preflight_report=preflight_report,
        lifecycle_plan=lifecycle_plan,
        backends=lifecycle_backends,
    )
    if not dry_run and lifecycle_plan.mode != "noop":
        write_target_state(
            state_dir,
            persisted_raw_env,
            desired_state,
        )
    if allow_modify and disable_plan is not None:
        summary["disable_teardown"] = {
            "planned_deletions": [item.to_dict() for item in disable_plan.deletions],
            "retained_resources": [
                resource.to_dict() for resource in disable_plan.retained_resources
            ],
            "warnings": list(disable_plan.warnings),
        }
        if disable_execution is not None:
            summary["disable_teardown"]["executed"] = disable_execution
    if host_prerequisite_summary is not None:
        summary["host_prerequisites"] = host_prerequisite_summary
    if host_cage_summary is not None:
        summary["host_cage"] = host_cage_summary
    if host_ssh_summary is not None:
        summary["host_ssh"] = host_ssh_summary
    if host_timer_notes:
        summary["host_timers"] = {"notes": host_timer_notes}
    if cloudflare_bootstrap is not None:
        summary["cloudflare_bootstrap"] = cloudflare_bootstrap
    summary["host_swap"] = host_swap_summary
    summary["state_dir"] = str(state_dir)
    return summary


def _resume_plan_from_drift(
    *, lifecycle_plan: LifecyclePlan, drift_error: LifecycleDriftError
) -> LifecyclePlan:
    drifted_entry = next(
        (entry for entry in drift_error.report.entries if entry.status == "drift"),
        None,
    )
    if drifted_entry is None:
        raise drift_error
    phase = drifted_entry.phase
    if phase not in lifecycle_plan.applicable_phases:
        raise drift_error
    first_index = lifecycle_plan.applicable_phases.index(phase)
    if first_index == 0:
        raise drift_error
    phases_to_run = lifecycle_plan.applicable_phases[first_index:]
    preserved_phases = lifecycle_plan.applicable_phases[:first_index]
    initial_completed_steps = lifecycle_plan.applicable_phases[:first_index]
    reasons = tuple(lifecycle_plan.reasons) + (
        f"Preserved phase drift detected at '{phase}'; "
        "resuming from the first unhealthy preserved phase.",
    )
    return LifecyclePlan(
        mode="resume",
        reasons=reasons,
        applicable_phases=lifecycle_plan.applicable_phases,
        phases_to_run=phases_to_run,
        preserved_phases=preserved_phases,
        initial_completed_steps=initial_completed_steps,
        start_phase=phase,
        raw_equivalent=lifecycle_plan.raw_equivalent,
        desired_equivalent=lifecycle_plan.desired_equivalent,
    )


def _prepare_install_host_prerequisites(
    *,
    raw_env: RawEnvInput,
    host_facts: Any,
    dry_run: bool,
) -> tuple[Any, dict[str, Any]]:
    backend = UbuntuAptHostPrerequisiteBackend(raw_env)
    assessment = assess_host_prerequisites(host_facts=host_facts, backend=backend)
    summary: dict[str, Any] = {
        "assessment": assessment.to_dict(),
        "remediation_actions": [],
        "remediation_attempted": False,
    }
    if dry_run:
        return host_facts, summary
    if assessment.outcome != "missing_prerequisites" or not assessment.remediation_eligible:
        return host_facts, summary

    remediation_actions: list[dict[str, Any]] = []
    if assessment.missing_packages:
        remediation_actions.append(
            {
                "action": "apt_install",
                "packages": list(assessment.missing_packages),
            }
        )
    if getattr(assessment, "docker_bootstrap_required", False):
        remediation_actions.append(
            {
                "action": "bootstrap_docker_engine",
                "packages": list(DOCKER_APT_PACKAGES),
                "repository": "official_docker_apt_repository",
            }
        )
    if any(check.name == "docker_daemon" and check.status == "fail" for check in assessment.checks):
        remediation_actions.append({"action": "ensure_docker_daemon"})

    remediate_host_prerequisites(assessment=assessment, backend=backend)
    updated_host_facts = _collect_post_remediation_host_facts(
        raw_env=raw_env,
        assessment=assessment,
    )
    summary["post_remediation_host_facts"] = updated_host_facts.to_dict()
    summary["remediation_actions"] = remediation_actions
    summary["remediation_attempted"] = True
    return updated_host_facts, summary


def _can_treat_required_ports_as_expected(
    loaded_state: Any,
    lifecycle_plan: LifecyclePlan,
    *,
    required_ports: tuple[int, ...],
) -> bool:
    if lifecycle_plan.mode not in {"resume", "noop", "modify"}:
        return False
    applied_state = getattr(loaded_state, "applied_state", None)
    if applied_state is None:
        return False
    # The ports are OURS if the bootstrap already completed, if the plan
    # resumes INTO the bootstrap phase, or if the plan carries the bootstrap
    # phase at all: reconcile_dokploy converges against a healthy stack
    # (outcome already_present, zero writes), so a plan that runs the phase
    # proves it will accept the running services. (B7 burn box, 2026-12-14:
    # an interrupted first pass classifies as mode=resume start_phase=
    # preflight with zero completed steps — the pre-widening predicate
    # rejected the wizard's own half-finished bootstrap as a squatter.)
    if (
        "dokploy_bootstrap" not in applied_state.completed_steps
        and lifecycle_plan.start_phase != "dokploy_bootstrap"
        and "dokploy_bootstrap" not in lifecycle_plan.phases_to_run
    ):
        return False
    return True


def _rehydrate_guided_retry_keys(
    *,
    env_file: Path,
    state_dir: Path,
    loaded_state: Any,
    raw_env: RawEnvInput,
    dry_run: bool,
) -> RawEnvInput:
    if env_file != _guided_install_env_file(state_dir):
        return raw_env
    persisted_raw = getattr(loaded_state, "raw_input", None)
    if persisted_raw is None:
        return raw_env

    values = dict(raw_env.values)
    changed = False
    for key, persisted_value in persisted_raw.values.items():
        if key not in values:
            values[key] = persisted_value
            changed = True
            continue
        if key not in _PERSISTED_RETRY_KEYS:
            continue
        if values.get(key) == persisted_value:
            continue
        values[key] = persisted_value
        changed = True
    if not changed:
        return raw_env

    updated = RawEnvInput(format_version=raw_env.format_version, values=values)
    if not dry_run:
        _write_reusable_env_file(env_file, updated)
    return updated


def _can_restart_incomplete_install(loaded_state: Any) -> bool:
    applied_state = getattr(loaded_state, "applied_state", None)
    ownership_ledger = getattr(loaded_state, "ownership_ledger", None)
    if applied_state is None or ownership_ledger is None:
        return False
    return bool(applied_state.completed_steps == () and ownership_ledger.resources == ())


def _build_restart_install_plan(desired_state: DesiredState) -> LifecyclePlan:
    applicable_phases = applicable_phases_for(desired_state)
    return LifecyclePlan(
        mode="install",
        reasons=(
            "Existing state dir only contains an incomplete scaffold with no owned resources; "
            "restarting install from the requested env file.",
        ),
        applicable_phases=applicable_phases,
        phases_to_run=applicable_phases[1:],
        preserved_phases=(),
        initial_completed_steps=(),
        start_phase="dokploy_bootstrap",
        raw_equivalent=False,
        desired_equivalent=False,
    )


def _collect_post_remediation_host_facts(*, raw_env: RawEnvInput, assessment: Any) -> Any:
    updated_host_facts = collect_host_facts(raw_env)
    if not _requires_post_remediation_docker_wait(assessment):
        return updated_host_facts

    attempts_remaining = _HOST_PREREQ_RECHECK_ATTEMPTS - 1
    while attempts_remaining > 0 and (
        not getattr(updated_host_facts, "docker_installed", False)
        or not getattr(updated_host_facts, "docker_daemon_reachable", False)
    ):
        time.sleep(_HOST_PREREQ_RECHECK_DELAY_SECONDS)
        updated_host_facts = collect_host_facts(raw_env)
        attempts_remaining -= 1
    return updated_host_facts


def _requires_post_remediation_docker_wait(assessment: Any) -> bool:
    if getattr(assessment, "docker_bootstrap_required", False):
        return True
    return any(
        getattr(check, "name", None) == "docker_daemon" and getattr(check, "status", None) == "fail"
        for check in getattr(assessment, "checks", ())
    )


def _host_supports_prerequisite_remediation(host_facts: Any) -> bool:
    distribution_id = getattr(host_facts, "distribution_id", None)
    version_id = getattr(host_facts, "version_id", None)
    return bool(
        distribution_id == SUPPORTED_OS_ID
        and isinstance(version_id, str)
        and _is_supported_ubuntu_version(version_id)
    )


def _run_preflight_report(
    *,
    desired_state: DesiredState,
    host_facts: Any,
    allow_memory_shortfall: bool,
    lifecycle_plan: LifecyclePlan,
    loaded_state: Any,
    bootstrap_backend: Any,
    existing_state: bool,
) -> Any:
    allowed_ports_in_use = _expected_ports_in_use_for_retry(loaded_state, lifecycle_plan)
    if (
        not allowed_ports_in_use
        and (
            not existing_state
            # A first pass that died AFTER the bootstrap raised its ports but
            # BEFORE any step completed tracked nothing: the state dir is an
            # empty scaffold, the healthy bootstrap is ours, and the retry
            # must converge, not sit out. (B7 burn box, 2026-12-14: the
            # interrupted install left applied-state with zero completed
            # steps and an empty ledger, and preflight rejected its own
            # resume as a foreign occupant of 80/443/3000.)
            or _can_restart_incomplete_install(loaded_state)
        )
        and lifecycle_plan.mode == "install"
        and getattr(bootstrap_backend, "is_healthy", lambda: False)()
    ):
        allowed_ports_in_use = REQUIRED_PORTS
    parameters = inspect.signature(run_preflight).parameters
    kwargs: dict[str, Any] = {}
    if "allow_memory_shortfall" in parameters:
        kwargs["allow_memory_shortfall"] = allow_memory_shortfall
    if "allowed_ports_in_use" in parameters:
        kwargs["allowed_ports_in_use"] = allowed_ports_in_use
    if kwargs:
        return run_preflight(desired_state, host_facts, **kwargs)
    return run_preflight(desired_state, host_facts)


def _expected_ports_in_use_for_retry(
    loaded_state: Any, lifecycle_plan: LifecyclePlan
) -> tuple[int, ...]:
    if not _can_treat_required_ports_as_expected(
        loaded_state,
        lifecycle_plan,
        required_ports=REQUIRED_PORTS,
    ):
        return ()
    applied_state = getattr(loaded_state, "applied_state", None)
    if applied_state is None:
        return ()
    expected: list[int] = []
    if (
        "dokploy_bootstrap" in applied_state.completed_steps
        or lifecycle_plan.start_phase == "dokploy_bootstrap"
        or "dokploy_bootstrap" in lifecycle_plan.phases_to_run
    ):
        expected.extend([80, 443, 3000])
    return tuple(sorted(set(expected)))


def _require_install_memory_shortfall_override(
    *,
    preflight_report: Any,
    allow_memory_shortfall: bool,
    prompt_for_memory_shortfall: bool,
) -> None:
    if not hasattr(preflight_report, "has_only_memory_shortfall_warning"):
        return
    if not preflight_report.has_only_memory_shortfall_warning():
        return
    if allow_memory_shortfall:
        return

    warning_detail = "; ".join(
        check.detail for check in preflight_report.warning_checks() if check.name == "memory"
    )
    if prompt_for_memory_shortfall:
        prompt_message = (
            "Memory shortfall warning: "
            + warning_detail
            + ". This host is below the recommended memory target for the selected scope "
            + "and may be unstable or underprovisioned. Proceed anyway? [y/N] "
        )
        response = sanitize_prompt_response(input(prompt_message)).strip().lower()
        if response in {"y", "yes"}:
            return
        raise PreflightError("Preflight failed: " + warning_detail)

    raise PreflightError(
        "Preflight failed: "
        + warning_detail
        + ". Rerun install with --allow-memory-shortfall to continue non-interactively."
    )


def _validate_live_run_env_for_mutation(
    *, raw_env: RawEnvInput, lifecycle_plan: LifecyclePlan, dry_run: bool
) -> None:
    if dry_run or not lifecycle_plan.phases_to_run:
        return
    offending_keys = sorted(
        key for key in raw_env.values if key.startswith(_LIVE_RUN_MOCK_CONTAMINATION_PREFIXES)
    )
    if not offending_keys:
        return
    raise StateValidationError(
        "Mock/test env contamination is not allowed for mutating live/pre-live runs; "
        "live/pre-live runs require real integrations. "
        f"Offending keys: {offending_keys}."
    )


def _validate_live_drift_for_mutation(
    *,
    desired_state: DesiredState,
    ownership_ledger: OwnershipLedger,
    lifecycle_plan: LifecyclePlan,
    dry_run: bool,
) -> None:
    if dry_run or not lifecycle_plan.phases_to_run:
        return
    live_drift = build_live_drift_report(
        desired_state=desired_state,
        ownership_ledger=ownership_ledger,
    )
    blocking_entries = [
        entry
        for entry in live_drift["entries"]
        if _live_drift_entry_blocks_mutation(entry, scheduled_phases=set(lifecycle_plan.phases_to_run))
    ]
    if not blocking_entries:
        return
    details = " ".join(
        f"[{index}] {_live_drift_entry_message(entry)}"
        for index, entry in enumerate(blocking_entries, start=1)
    )
    raise StateValidationError(
        "Live drift is not allowed for mutating live/pre-live runs; refusing to continue "
        "while live artifacts diverge from wizard-managed ownership. "
        f"Blocking drift: {details}"
    )


def _live_drift_entry_blocks_mutation(
    entry: dict[str, Any], *, scheduled_phases: set[str]
) -> bool:
    classification = entry.get("classification")
    if classification in {"manual_collision", "host_local_route"}:
        return True
    if classification != "wizard_managed":
        return False
    if entry.get("pack") in scheduled_phases:
        # This exact modify plan re-runs the pack that owns the unhealthy or
        # unknown runtime — the drift is the thing under repair, so refusing
        # the repair would deadlock it. The phase's own health gate still
        # decides convergence. (Box-measured: a crash-looping managed filex
        # blocked the modify that would have recomposed it healthy.)
        return False
    return entry.get("health") in {"unhealthy", "unknown"}


def _live_drift_entry_message(entry: dict[str, Any]) -> str:
    classification = entry["classification"]
    if classification == "manual_collision":
        pack = entry.get("pack") or "runtime"
        live_kind = entry.get("live_kind") or "resource"
        live_name = entry.get("live_name") or "unknown"
        return (
            f"manual {pack} {live_kind} '{live_name}' collides with wizard-managed state. "
            "Migrate or remove the unowned runtime before install, rerun, or modify can continue."
        )
    if classification == "host_local_route":
        pack = entry.get("pack") or "service"
        path = entry.get("path") or "unknown path"
        return (
            f"host-local {pack} route file '{path}' shadows Dokploy-managed ingress. "
            "Remove the host-local route file so the wizard is the single routing "
            "owner, then rerun."
        )
    pack = entry.get("pack") or "service"
    live_name = entry.get("live_name") or entry.get("expected_service_name") or "unknown"
    health = entry.get("health") or "unhealthy"
    return (
        f"wizard-managed {pack} service '{live_name}' is {health}. "
        "Repair or remove the unhealthy managed runtime until inspect-state "
        "reports clean, then rerun."
    )


def _build_shared_core_backend(
    *,
    raw_env: RawEnvInput,
    state_dir: Path,
    desired_state: DesiredState,
    session_client: DokployBootstrapAuthClient | None = None,
    litellm_generated_keys: LiteLLMGeneratedKeys | None = None,
) -> SharedCoreBackend:
    if raw_env.values.get("DOKPLOY_MOCK_API_MODE") == "true":
        return ShellSharedCoreBackend()
    api_url = desired_state.dokploy_api_url
    api_key = raw_env.values.get("DOKPLOY_API_KEY")
    if api_url and api_key:
        return DokploySharedCoreBackend(
            api_url=api_url,
            api_key=api_key,
            stack_name=desired_state.stack_name,
            plan=desired_state.shared_core,
            # The state-backed pin (written by `upgrade --litellm`) overrides the
            # env value here so every later pass renders the operator-approved tag.
            litellm_env=apply_litellm_image_pin_to_env(
                litellm_env=dict(raw_env.values), state_dir=state_dir
            ),
            # ADR 0020: same ladder for the identity provider pin
            # (`upgrade --casdoor`).
            casdoor_env=apply_casdoor_image_pin_to_env(
                casdoor_env=dict(raw_env.values), state_dir=state_dir
            ),
            # ADR 0020 rung E: the seed lane converges org/clients/providers
            # right after the service deploys, inside the same phase. Input is
            # derived from desired state; the client talks to the loopback URL
            # (same-host doctrine as the LiteLLM admin client).
            casdoor_seed=build_casdoor_seed_config(
                raw_env=raw_env, desired_state=desired_state, state_dir=state_dir
            ),
            casdoor_api=(
                None
                if desired_state.shared_core.casdoor is None
                else CasdoorClient()
            ),
            litellm_generated_keys=litellm_generated_keys,
            litellm_consumer_model_allowlists=build_litellm_consumer_model_allowlists(
                flat_env=dict(raw_env.values),
                plan=desired_state.shared_core,
                # Virtual-key allowlists, so the sidecar's default alias is usable from
                # the first boot rather than only after the sidecar's first cycle.
                include_default_chat_alias=True,
            ),
            # Reconcile-side sweep input: workspace-minted keys are re-scoped
            # when the operator flips the policy, without rebooting workspaces.
            litellm_workspace_key_policy=build_litellm_workspace_key_policy(
                allow_new_users=desired_state.litellm_model_access_allow_new_users,
                allowed_users=desired_state.litellm_model_access_allowed_users,
                admin_email=raw_env.values.get("DOKPLOY_ADMIN_EMAIL", "admin@example.com"),
            ),
            # The admin hostname is the only way in from outside, and Traefik will not
            # route a hostname it has no rule for, so the compose service needs it.
            litellm_admin_hostname=resolve_litellm_admin_hostname(
                raw_env=raw_env, desired_state=desired_state
            ),
            state_dir=state_dir,
            litellm_admin_api=(
                None
                if litellm_generated_keys is None or desired_state.shared_core.litellm is None
                else LiteLLMAdminClient(
                    api_url="http://127.0.0.1:4000",
                    master_key=litellm_generated_keys.master_key,
                )
            ),
            mail_relay_config={
                key: value
                for key, value in raw_env.values.items()
                if key.startswith("OUTBOUND_SMTP_") and value.strip() != ""
            },
            client=_build_dokploy_api_client(
                raw_env=raw_env,
                api_url=api_url,
                api_key=api_key,
                session_client=session_client,
            ),
        )
    return ShellSharedCoreBackend()


def _build_headscale_backend(
    *,
    raw_env: RawEnvInput,
    state_dir: Path,
    desired_state: DesiredState,
    session_client: DokployBootstrapAuthClient | None = None,
) -> HeadscaleBackend:
    if raw_env.values.get("DOKPLOY_MOCK_API_MODE") == "true":
        return ShellHeadscaleBackend(raw_env)
    api_url = desired_state.dokploy_api_url
    api_key = raw_env.values.get("DOKPLOY_API_KEY")
    hostname = desired_state.hostnames.get("headscale")
    if api_url and api_key and hostname is not None:
        from dokploy_wizard.networking.edge_https import acme_staging_enabled

        return DokployHeadscaleBackend(
            api_url=api_url,
            api_key=api_key,
            state_dir=state_dir,
            stack_name=desired_state.stack_name,
            hostname=hostname,
            # ADR 0029: headscale fetches its OIDC discovery at startup, so
            # the staging flip must re-render its compose (trust overlay
            # mount on/off) exactly like coder's.
            acme_staging=acme_staging_enabled(raw_env.values),
            # ADR 0020 rung F (headscale joins the door): same one chokepoint
            # as gitea — empty here is the pre-seed fresh install, and the
            # backend re-reads the document at compose render time.
            oidc_env=_federated_pack_env_values(
                desired_state=desired_state, state_dir=state_dir
            ),
            casdoor_hostname=(
                desired_state.shared_core.casdoor.hostname
                if desired_state.shared_core.casdoor is not None
                else ""
            ),
            casdoor_front_door=desired_state.casdoor_front_door,
            client=_build_dokploy_api_client(
                raw_env=raw_env,
                api_url=api_url,
                api_key=api_key,
                session_client=session_client,
            ),
        )
    return ShellHeadscaleBackend(raw_env)


def _build_matrix_backend(
    *,
    raw_env: RawEnvInput,
    state_dir: Path,
    desired_state: DesiredState,
    session_client: DokployBootstrapAuthClient | None = None,
) -> MatrixBackend:
    if raw_env.values.get("DOKPLOY_MOCK_API_MODE") == "true":
        return ShellMatrixBackend(raw_env)
    api_url = desired_state.dokploy_api_url
    api_key = raw_env.values.get("DOKPLOY_API_KEY")
    if not api_url or not api_key or "matrix" not in desired_state.enabled_packs:
        return ShellMatrixBackend(raw_env)
    hostname = desired_state.hostnames.get("matrix")
    allocation = next(
        (item for item in desired_state.shared_core.allocations if item.pack_name == "matrix"),
        None,
    )
    if (
        hostname is None
        or allocation is None
        or desired_state.shared_core.postgres is None
        or desired_state.shared_core.redis is None
    ):
        return ShellMatrixBackend(raw_env)
    return DokployMatrixBackend(
        api_url=api_url,
        api_key=api_key,
        state_dir=state_dir,
        stack_name=desired_state.stack_name,
        hostname=hostname,
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        # ADR 0020 rung F (matrix joins the door): the Synapse env-override
        # block, same chokepoint as gitea/headscale.
        oidc_env=_federated_pack_env_values(
            desired_state=desired_state, state_dir=state_dir
        ),
        casdoor_hostname=(
            desired_state.shared_core.casdoor.hostname
            if desired_state.shared_core.casdoor is not None
            else ""
        ),
        casdoor_front_door=desired_state.casdoor_front_door,
        secret_refs=(
            f"{desired_state.stack_name}-matrix-registration-shared-secret",
            f"{desired_state.stack_name}-matrix-macaroon-secret-key",
        ),
        client=_build_dokploy_api_client(
            raw_env=raw_env,
            api_url=api_url,
            api_key=api_key,
            session_client=session_client,
        ),
    )


def _build_moodle_backend(
    *,
    raw_env: RawEnvInput,
    state_dir: Path,
    desired_state: DesiredState,
    session_client: DokployBootstrapAuthClient | None = None,
) -> MoodleBackend:
    if raw_env.values.get("DOKPLOY_MOCK_API_MODE") == "true":
        return ShellMoodleBackend()
    api_url = desired_state.dokploy_api_url
    api_key = raw_env.values.get("DOKPLOY_API_KEY")
    if not api_url or not api_key or "moodle" not in desired_state.enabled_packs:
        return ShellMoodleBackend()
    hostname = desired_state.hostnames.get("moodle")
    allocation = next(
        (item for item in desired_state.shared_core.allocations if item.pack_name == "moodle"),
        None,
    )
    if hostname is None or allocation is None or desired_state.shared_core.postgres is None:
        return ShellMoodleBackend()
    if allocation.postgres is None:
        return ShellMoodleBackend()
    mail_relay = desired_state.shared_core.mail_relay
    return DokployMoodleBackend(
        api_url=api_url,
        api_key=api_key,
        state_dir=state_dir,
        stack_name=desired_state.stack_name,
        hostname=hostname,
        admin_email=raw_env.values.get("DOKPLOY_ADMIN_EMAIL", "admin@example.com"),
        admin_password=raw_env.values.get("DOKPLOY_ADMIN_PASSWORD", _DEFAULT_DOKPLOY_ADMIN_PASSWORD),
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        postgres=allocation.postgres,
        smtp_host=None if mail_relay is None else mail_relay.service_name,
        smtp_port=None if mail_relay is None else mail_relay.smtp_port,
        smtp_from_address=None if mail_relay is None else mail_relay.from_address,
        # ADR 0020 rung F (moodle joins the door): the issuer lane reads the
        # seed document itself; these carry the door's public origin and the
        # login-form weld into the SQL.
        casdoor_hostname=(
            desired_state.shared_core.casdoor.hostname
            if desired_state.shared_core.casdoor is not None
            else ""
        ),
        casdoor_front_door=desired_state.casdoor_front_door,
        client=_build_dokploy_api_client(
            raw_env=raw_env,
            api_url=api_url,
            api_key=api_key,
            session_client=session_client,
        ),
    )


def _build_docuseal_backend(
    *,
    raw_env: RawEnvInput,
    state_dir: Path,
    desired_state: DesiredState,
    session_client: DokployBootstrapAuthClient | None = None,
) -> DocuSealBackend:
    if raw_env.values.get("DOKPLOY_MOCK_API_MODE") == "true":
        return ShellDocuSealBackend()
    api_url = desired_state.dokploy_api_url
    api_key = raw_env.values.get("DOKPLOY_API_KEY")
    if not api_url or not api_key or "docuseal" not in desired_state.enabled_packs:
        return ShellDocuSealBackend()
    hostname = desired_state.hostnames.get("docuseal")
    allocation = next(
        (item for item in desired_state.shared_core.allocations if item.pack_name == "docuseal"),
        None,
    )
    if hostname is None or allocation is None or desired_state.shared_core.postgres is None:
        return ShellDocuSealBackend()
    if allocation.postgres is None:
        return ShellDocuSealBackend()
    mail_relay = desired_state.shared_core.mail_relay
    return DokployDocuSealBackend(
        api_url=api_url,
        api_key=api_key,
        state_dir=state_dir,
        stack_name=desired_state.stack_name,
        hostname=hostname,
        admin_email=raw_env.values.get("DOKPLOY_ADMIN_EMAIL", "admin@example.com"),
        admin_password=raw_env.values.get("DOKPLOY_ADMIN_PASSWORD", _DEFAULT_DOKPLOY_ADMIN_PASSWORD),
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        postgres=allocation.postgres,
        smtp_host=None if mail_relay is None else mail_relay.service_name,
        smtp_port=None if mail_relay is None else mail_relay.smtp_port,
        smtp_domain=desired_state.root_domain,
        smtp_from_address=None if mail_relay is None else mail_relay.from_address,
        client=_build_dokploy_api_client(
            raw_env=raw_env,
            api_url=api_url,
            api_key=api_key,
            session_client=session_client,
        ),
    )


def _build_filex_backend(
    *,
    raw_env: RawEnvInput,
    state_dir: Path,
    desired_state: DesiredState,
    session_client: DokployBootstrapAuthClient | None = None,
) -> FilexBackend:
    if raw_env.values.get("DOKPLOY_MOCK_API_MODE") == "true":
        return ShellFilexBackend()
    api_url = desired_state.dokploy_api_url
    api_key = raw_env.values.get("DOKPLOY_API_KEY")
    if not api_url or not api_key or "filex" not in desired_state.enabled_packs:
        return ShellFilexBackend()
    hostname = desired_state.hostnames.get("filex")
    office_hostname = desired_state.hostnames.get("onlyoffice")
    if hostname is None or office_hostname is None or "seaweedfs" not in desired_state.enabled_packs:
        return ShellFilexBackend()
    access_key = desired_state.seaweedfs_access_key
    secret_key = desired_state.seaweedfs_secret_key
    if access_key is None and secret_key is None:
        generated_secrets = ensure_seaweedfs_generated_secrets(state_dir)
        access_key = generated_secrets.access_key
        secret_key = generated_secrets.secret_key
    if access_key is None or secret_key is None:
        return ShellFilexBackend()
    from dokploy_wizard.networking.edge_https import acme_staging_enabled

    return DokployFilexBackend(
        api_url=api_url,
        api_key=api_key,
        # ADR 0029: FileX discovers its OIDC issuer at startup and degrades
        # SILENTLY when that fetch fails x509 — the staging flip must
        # re-render this compose (trust overlay on/off) like coder/headscale.
        acme_staging=acme_staging_enabled(raw_env.values),
        state_dir=state_dir,
        stack_name=desired_state.stack_name,
        hostname=hostname,
        office_hostname=office_hostname,
        admin_email=raw_env.values.get("DOKPLOY_ADMIN_EMAIL", "admin@example.com"),
        admin_password=raw_env.values.get("DOKPLOY_ADMIN_PASSWORD", _DEFAULT_DOKPLOY_ADMIN_PASSWORD),
        s3_endpoint_url=_seaweedfs_internal_s3_endpoint(desired_state),
        s3_internal_host=desired_state.hostnames.get("s3") or internal_s3_hostname(
            desired_state.stack_name
        ),
        s3_access_key=access_key,
        s3_secret_key=secret_key,
        # ADR 0018: team folders and their gate groups, drift-only lane.
        shared_folders=raw_env.values.get("FILEX_SHARED_FOLDERS", ""),
        # ADR 0020 rung F part 3: the Casdoor OIDC block (empty = the
        # pre-seed fresh install; the backend re-reads at compose render).
        oidc_env=_federated_pack_env_values(
            desired_state=desired_state, state_dir=state_dir
        ),
        casdoor_hostname=(
            desired_state.shared_core.casdoor.hostname
            if desired_state.shared_core.casdoor is not None
            else ""
        ),
        casdoor_front_door=desired_state.casdoor_front_door,
        client=_build_dokploy_api_client(
            raw_env=raw_env,
            api_url=api_url,
            api_key=api_key,
            session_client=session_client,
        ),
    )


def _federated_pack_env_values(
    *, desired_state: DesiredState, state_dir: Path
) -> dict[str, str]:
    """Casdoor-seeded pack env values for this box (ADR 0020 rung F).

    The pack-side twin of the casdoor_env pin chokepoint in
    `_build_shared_core_backend`: one place merges the seed-lane credentials
    into the values the pack lanes render with. The casdoor hostname comes
    straight off the shared-core plan (no second derivation), so an opted-out
    box hands the pack backends an empty map and every compose renders
    exactly as it did before the identity provider existed.
    """
    casdoor = desired_state.shared_core.casdoor
    return federated_surface_values(
        state_dir,
        casdoor_planned=casdoor is not None,
        casdoor_hostname=casdoor.hostname if casdoor is not None else "",
        root_domain=desired_state.root_domain,
        enabled_packs=desired_state.enabled_packs,
        filex_hostname=desired_state.hostnames.get("filex") or "",
        front_door=desired_state.casdoor_front_door,
        matrix_hostname=desired_state.hostnames.get("matrix") or "",
        headscale_hostname=desired_state.hostnames.get("headscale") or "",
    )


def _fold_deferred_front_door_pass(
    plan: LifecyclePlan,
    *,
    desired_state: DesiredState,
    state_dir: Path,
    raw_env: RawEnvInput,
    ownership_ledger: OwnershipLedger,
) -> LifecyclePlan:
    """Fold phases into plans that miss a lifted front-door deferral.

    CODER_DISABLE_PASSWORD_AUTH and the LiteLLM GENERIC_* SSO block render
    from state documents, not from env-ledger keys, so the plan never sees
    the drift (box-measured on the conversion pass, 2026-12-10: the first
    modify after the identity timer's watchdog flipped ``owner_login_type``
    to ``oidc`` answered ``phases_to_run: []``, leaving the password form
    welded-eligible but unshipped until ``--force-phase coder``). ADR 0020's
    deferrals promise the pass after each human/seed event ships; this hook
    is what makes those promises true for a plain ``modify``. Each phase
    marks its document once the block actually reaches Dokploy, so every
    fold costs exactly one pass.
    """

    from dokploy_wizard.casdoor.clients import CODER_DISABLE_PASSWORD_AUTH_KEY
    from dokploy_wizard.networking.planner import (
        ACCESS_APPLICATION_RESOURCE_TYPE,
        _access_application_scope,
        resolve_litellm_admin_hostname,
    )
    from dokploy_wizard.state.store import (
        load_casdoor_clients,
        load_coder_wizard_token,
    )

    if "coder" not in plan.phases_to_run and "coder" in plan.applicable_phases:
        values = _federated_pack_env_values(
            desired_state=desired_state, state_dir=state_dir
        )
        if CODER_DISABLE_PASSWORD_AUTH_KEY in values:
            document = load_coder_wizard_token(state_dir)
            if (
                document is not None
                and document.owner_login_type == "oidc"
                and not document.password_door_shipped
            ):
                plan = force_phase_into_plan(
                    plan,
                    phase="coder",
                    reason=(
                        "The Coder owner account converted to OIDC and the wizard token "
                        "exists, so the front-door deferral lifted; running one coder pass "
                        "to render CODER_DISABLE_PASSWORD_AUTH into the compose."
                    ),
                )

    if (
        desired_state.casdoor_front_door
        and desired_state.shared_core.litellm is not None
        and desired_state.shared_core.casdoor is not None
    ):
        clients = load_casdoor_clients(state_dir)
        sso_row = (
            clients
            if clients is not None
            and any(record.surface == "litellm" for record in clients.clients)
            else None
        )
        if sso_row is None or not sso_row.litellm_sso_shipped:
            # Two blindnesses fold here: a door box whose seed predates the
            # row needs one shared_core pass to ISSUE it (the directive makes
            # the row a wanted artifact of the door, and the seed itself is
            # env-invisible until it drifts — the same correction-9 class),
            # and a freshly issued row needs one pass to RENDER it. The seed
            # lane delivers both in a single folded pass (post-seed re-apply).
            if (
                "shared_core" not in plan.phases_to_run
                and "shared_core" in plan.applicable_phases
            ):
                plan = force_phase_into_plan(
                    plan,
                    phase="shared_core",
                    reason=(
                        "The Casdoor door owns the LiteLLM login; running one shared-core "
                        "pass to seed the client row and render the GENERIC_* SSO block "
                        "into the compose."
                        if sso_row is None
                        else (
                            "The Casdoor seed issued the LiteLLM client row; running one "
                            "shared-core pass to render the GENERIC_* SSO block into the compose."
                        )
                    ),
                )
        elif sso_row is not None and sso_row.litellm_sso_shipped:
            # The OTP gate comes out only AFTER the SSO block shipped — the
            # same ordering the Access lane enforces; fold so a plain modify
            # reaches the teardown phase too.
            admin_hostname = resolve_litellm_admin_hostname(
                raw_env=raw_env, desired_state=desired_state
            )
            owned = admin_hostname is not None and any(
                resource.resource_type == ACCESS_APPLICATION_RESOURCE_TYPE
                and resource.scope
                == _access_application_scope(
                    _account_id_for_fold(raw_env, desired_state), admin_hostname
                )
                for resource in ownership_ledger.resources
            )
            if (
                owned
                and "cloudflare_access" not in plan.phases_to_run
                and "cloudflare_access" in plan.applicable_phases
            ):
                plan = force_phase_into_plan(
                    plan,
                    phase="cloudflare_access",
                    reason=(
                        "The LiteLLM SSO block shipped into the compose; running one "
                        "cloudflare_access pass to take the wizard-owned Access gate "
                        "over the admin hostname out (ADR 0020 directive)."
                    ),
                )
    return plan


def _account_id_for_fold(raw_env: RawEnvInput, desired_state: DesiredState) -> str:
    return raw_env.values.get("CLOUDFLARE_ACCOUNT_ID", "")


def _build_gitea_backend(
    *,
    raw_env: RawEnvInput,
    state_dir: Path,
    desired_state: DesiredState,
    session_client: DokployBootstrapAuthClient | None = None,
) -> GiteaBackend:
    if raw_env.values.get("DOKPLOY_MOCK_API_MODE") == "true":
        return ShellGiteaBackend()
    api_url = desired_state.dokploy_api_url
    api_key = raw_env.values.get("DOKPLOY_API_KEY")
    if not api_url or not api_key or "gitea" not in desired_state.enabled_packs:
        return ShellGiteaBackend()
    hostname = desired_state.hostnames.get("gitea")
    allocation = next(
        (item for item in desired_state.shared_core.allocations if item.pack_name == "gitea"),
        None,
    )
    mail_relay = desired_state.shared_core.mail_relay
    if (
        hostname is None
        or allocation is None
        or allocation.postgres is None
        or desired_state.shared_core.postgres is None
        or "seaweedfs" not in desired_state.enabled_packs
    ):
        return ShellGiteaBackend()
    access_key = desired_state.seaweedfs_access_key
    secret_key = desired_state.seaweedfs_secret_key
    if access_key is None and secret_key is None:
        generated_secrets = ensure_seaweedfs_generated_secrets(state_dir)
        access_key = generated_secrets.access_key
        secret_key = generated_secrets.secret_key
    if access_key is None or secret_key is None:
        return ShellGiteaBackend()
    return DokployGiteaBackend(
        api_url=api_url,
        api_key=api_key,
        state_dir=state_dir,
        stack_name=desired_state.stack_name,
        hostname=hostname,
        # ADR 0020 rung F: the Casdoor provider block, from the seed-lane
        # state document through the one pack-side chokepoint. Empty here is
        # the pre-seed fresh install — the backend re-reads the document at
        # compose render time, after shared-core (and with it the seed) has
        # applied in this very process.
        oidc_env=_federated_pack_env_values(
            desired_state=desired_state, state_dir=state_dir
        ),
        casdoor_hostname=(
            desired_state.shared_core.casdoor.hostname
            if desired_state.shared_core.casdoor is not None
            else ""
        ),
        casdoor_front_door=desired_state.casdoor_front_door,
        # The provisioner IS the deployer now: login derived from this email,
        # password is the stack admin password (no bot account anymore).
        admin_email=raw_env.values.get("DOKPLOY_ADMIN_EMAIL", "admin@example.com"),
        admin_password=raw_env.values.get(
            "DOKPLOY_ADMIN_PASSWORD", _DEFAULT_DOKPLOY_ADMIN_PASSWORD
        ),
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        postgres=allocation.postgres,
        s3_endpoint_url=_seaweedfs_internal_s3_endpoint(desired_state),
        s3_internal_host=desired_state.hostnames.get("s3") or internal_s3_hostname(
            desired_state.stack_name
        ),
        s3_access_key=access_key,
        s3_secret_key=secret_key,
        smtp_host=None if mail_relay is None else mail_relay.service_name,
        smtp_port=None if mail_relay is None else mail_relay.smtp_port,
        smtp_from_address=None if mail_relay is None else mail_relay.from_address,
        client=_build_dokploy_api_client(
            raw_env=raw_env,
            api_url=api_url,
            api_key=api_key,
            session_client=session_client,
        ),
    )


def _seaweedfs_internal_s3_endpoint(desired_state: DesiredState) -> str:
    return f"http://{desired_state.stack_name}-seaweedfs:8333"


def _build_seaweedfs_backend(
    *,
    raw_env: RawEnvInput,
    state_dir: Path,
    desired_state: DesiredState,
    session_client: DokployBootstrapAuthClient | None = None,
) -> SeaweedFsBackend:
    api_url = desired_state.dokploy_api_url
    api_key = raw_env.values.get("DOKPLOY_API_KEY")
    if not api_url or not api_key or "seaweedfs" not in desired_state.enabled_packs:
        return ShellSeaweedFsBackend(raw_env)
    # De-exposed s3 route: the compose Host rule and health probe ride the
    # internal hostname when the public one is no longer modeled.
    hostname = desired_state.hostnames.get("s3") or internal_s3_hostname(
        desired_state.stack_name
    )
    access_key = desired_state.seaweedfs_access_key
    secret_key = desired_state.seaweedfs_secret_key
    if access_key is None and secret_key is None and "seaweedfs" in desired_state.enabled_packs:
        generated_secrets = ensure_seaweedfs_generated_secrets(state_dir)
        access_key = generated_secrets.access_key
        secret_key = generated_secrets.secret_key
    if access_key is None or secret_key is None:
        return ShellSeaweedFsBackend(raw_env)
    return DokploySeaweedFsBackend(
        api_url=api_url,
        api_key=api_key,
        state_dir=state_dir,
        stack_name=desired_state.stack_name,
        hostname=hostname,
        access_key=access_key,
        secret_key=secret_key,
        client=_build_dokploy_api_client(
            raw_env=raw_env,
            api_url=api_url,
            api_key=api_key,
            session_client=session_client,
        ),
    )


def _casdoor_identity_inputs(
    *, raw_env: RawEnvInput, desired_state: DesiredState, state_dir: Path
) -> tuple[CasdoorSeedConfig | None, CasdoorRuntimeApi | None]:
    """Seed config + client for the identity-lane roster pivot (ADR 0020 F).

    None pair on non-federated boxes (or pre-seed fresh installs, where the
    provisioner document's absence keeps the Coder roster anyway)."""

    if desired_state.shared_core.casdoor is None:
        return None, None
    seed = build_casdoor_seed_config(
        raw_env=raw_env, desired_state=desired_state, state_dir=state_dir
    )
    if seed is None:
        return None, None
    return seed, CasdoorClient()


def _build_coder_backend(
    *,
    raw_env: RawEnvInput,
    state_dir: Path,
    desired_state: DesiredState,
    session_client: DokployBootstrapAuthClient | None = None,
) -> CoderBackend:
    api_url = desired_state.dokploy_api_url
    api_key = raw_env.values.get("DOKPLOY_API_KEY")
    if not api_url or not api_key or "coder" not in desired_state.enabled_packs:
        return ShellCoderBackend()
    hostname = desired_state.hostnames.get("coder")
    wildcard_hostname = desired_state.hostnames.get("coder-wildcard")
    allocation = next(
        (item for item in desired_state.shared_core.allocations if item.pack_name == "coder"),
        None,
    )
    if hostname is None or wildcard_hostname is None or allocation is None:
        return ShellCoderBackend()
    if allocation.postgres is None or desired_state.shared_core.postgres is None:
        return ShellCoderBackend()
    litellm_generated_keys = ensure_litellm_generated_keys(state_dir)
    # ADR 0018 addendum (2026-12-10): the identity lane materializes each
    # person's Private-<login> storage and needs the same S3 backend identity
    # the filex pack resolves for its default storage.
    s3_access_key = desired_state.seaweedfs_access_key
    s3_secret_key = desired_state.seaweedfs_secret_key
    if s3_access_key is None and s3_secret_key is None:
        generated_seaweedfs = ensure_seaweedfs_generated_secrets(state_dir)
        s3_access_key = generated_seaweedfs.access_key
        s3_secret_key = generated_seaweedfs.secret_key
    # The FileX pack reconciles before Coder in every lifecycle plan, so when
    # the pack is enabled its provisioner state document already exists and the
    # template can bake the ~/shared mount; a missing document (pack off, or
    # filex never reconciled) simply renders an empty door and no mount.
    filex_provisioner = (
        load_filex_provisioner(state_dir)
        if "filex" in desired_state.enabled_packs
        else None
    )
    # Same mid-run convergence for the Gitea lane: the gitea phase seeds its
    # provisioner before coder, whose template bakes the boot-lane door and
    # whose phase runs the deleted-user disable sync.
    gitea_provisioner = (
        load_gitea_provisioner(state_dir)
        if "gitea" in desired_state.enabled_packs
        else None
    )
    casdoor_identity = _casdoor_identity_inputs(
        raw_env=raw_env, desired_state=desired_state, state_dir=state_dir
    )
    ai_default_provider = _shared_ai_default_provider(raw_env)
    ai_default_model = _shared_ai_default_model(raw_env)
    hermes_model = raw_env.values.get("HERMES_MODEL", "").strip() or f"{ai_default_provider}/{ai_default_model}"
    from dokploy_wizard.networking.edge_https import acme_staging_enabled

    return DokployCoderBackend(
        api_url=api_url,
        api_key=api_key,
        # ADR 0029: the coder compose carries the staging CA mount while the
        # cutover knob is on; the classifier folds this phase into the flip.
        acme_staging=acme_staging_enabled(raw_env.values),
        stack_name=desired_state.stack_name,
        hostname=hostname,
        wildcard_hostname=wildcard_hostname,
        # ADR 0020 rung F: the Casdoor OIDC block, from the seed-lane state
        # document through the one pack-side chokepoint (empty here = the
        # pre-seed fresh install; the backend re-reads at compose render
        # time, once shared-core — and with it the seed — has applied in
        # this very process).
        oidc_env=_federated_pack_env_values(
            desired_state=desired_state, state_dir=state_dir
        ),
        casdoor_hostname=(
            desired_state.shared_core.casdoor.hostname
            if desired_state.shared_core.casdoor is not None
            else ""
        ),
        casdoor_front_door=desired_state.casdoor_front_door,
        image_ref=resolve_coder_image_ref(raw_env.values),
        root_domain=desired_state.root_domain,
        # ADR 0020 F roster pivot: the identity block reads the Casdoor org
        # when this box is seeded (provisioner doc gates it regardless).
        casdoor_seed=casdoor_identity[0],
        casdoor_api=casdoor_identity[1],
        admin_email=raw_env.values.get("DOKPLOY_ADMIN_EMAIL", "admin@example.com"),
        admin_password=raw_env.values.get("DOKPLOY_ADMIN_PASSWORD", _DEFAULT_DOKPLOY_ADMIN_PASSWORD),
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        postgres=allocation.postgres,
        ai_default_provider=ai_default_provider,
        ai_default_model=ai_default_model,
        hermes_inference_provider=raw_env.values.get("HERMES_INFERENCE_PROVIDER", "dokploy-litellm"),
        hermes_model=hermes_model,
        # Empty is the normal case and the backend resolves it to the channel that
        # ships the Desktop webapp, so the default lives in exactly one place.
        hermes_desktop_channel=raw_env.values.get("HERMES_DESKTOP_CHANNEL", ""),
        ai_default_base_url=_shared_ai_default_base_url(raw_env),
        ai_default_api_key=litellm_generated_keys.virtual_keys["coder-hermes"],
        workspace_issuer_api_key=litellm_generated_keys.virtual_keys.get(
            LITELLM_WORKSPACE_ISSUER_CONSUMER
        ),
        # Per-user model access policy baked into the template's MINTPY lane
        # (the seeded admin login is derived inside the backend).
        litellm_allow_new_users=desired_state.litellm_model_access_allow_new_users,
        litellm_allowed_users=desired_state.litellm_model_access_allowed_users,
        # Declared per-person passwords (ADR 0016): the whole declared map;
        # the lanes filter against the live roster and warn on the misses.
        collaborator_passwords=parse_collaborator_passwords(raw_env.values),
        filex_provisioner=filex_provisioner,
        gitea_provisioner=gitea_provisioner,
        gitea_hostname=desired_state.hostnames.get("gitea") or "",
        # One-ID lanes: the coder phase pre-stands roster people in FileX and
        # the gateway itself. The loopback:4000 door is the same one the
        # shared-core reconciler rides; master key comes from state.
        filex_hostname=desired_state.hostnames.get("filex") or "",
        # ADR 0018: the folder:group map baked into the template mount lane.
        filex_shared_folders=raw_env.values.get("FILEX_SHARED_FOLDERS", ""),
        s3_endpoint_url=_seaweedfs_internal_s3_endpoint(desired_state),
        s3_access_key=s3_access_key or "",
        s3_secret_key=s3_secret_key or "",
        # ADR 0019: default-OFF typed-sudo variant (the bake carries the stack
        # password only when this is on).
        workspace_sudo_password=raw_env.values.get("WORKSPACE_SUDO_PASSWORD", "").strip().lower()
        in {"1", "true", "yes"},
        litellm_admin_api=LiteLLMAdminClient(
            api_url="http://127.0.0.1:4000",
            master_key=litellm_generated_keys.master_key,
        ),
        state_dir=state_dir,
        client=_build_dokploy_api_client(
            raw_env=raw_env,
            api_url=api_url,
            api_key=api_key,
            session_client=session_client,
        ),
    )


def _dokploy_api_auth_required(
    *,
    desired_state: DesiredState,
    shared_core_backend: SharedCoreBackend | None,
    headscale_backend: HeadscaleBackend | None,
    matrix_backend: MatrixBackend | None,
    seaweedfs_backend: SeaweedFsBackend | None,
    coder_backend: CoderBackend | None,
) -> bool:
    if shared_core_backend is None and desired_state.shared_core.requires_reconciliation():
        return True
    if headscale_backend is None and "headscale" in desired_state.enabled_packs:
        return True
    if matrix_backend is None and "matrix" in desired_state.enabled_packs:
        return True
    if seaweedfs_backend is None and "seaweedfs" in desired_state.enabled_packs:
        return True
    if coder_backend is None and "coder" in desired_state.enabled_packs:
        return True
    return False


def _shared_ai_default_base_url(raw_env: RawEnvInput) -> str:
    value = raw_env.values.get("AI_DEFAULT_BASE_URL")
    if value is not None and value.strip() != "":
        return value.strip()
    legacy = raw_env.values.get("OPENCODE_GO_BASE_URL")
    if legacy is not None and legacy.strip() != "":
        return legacy.strip()
    return "https://opencode.ai/zen/go/v1"


def _shared_ai_default_provider(raw_env: RawEnvInput) -> str:
    value = raw_env.values.get("AI_DEFAULT_PROVIDER")
    if value is None or value.strip() == "":
        return "opencode-go"
    normalized = value.strip().lower()
    if normalized == "opencode":
        return "opencode-go"
    return normalized


def _shared_ai_default_model(raw_env: RawEnvInput) -> str:
    provider = _shared_ai_default_provider(raw_env)
    value = raw_env.values.get("AI_DEFAULT_MODEL")
    if value is None or value.strip() == "":
        return "deepseek-v4.1-flash"
    normalized = value.strip()
    prefix = f"{provider}/"
    if normalized.startswith(prefix):
        return normalized.removeprefix(prefix)
    return normalized


_DOKPLOY_AUTH_PROBE_DESCRIPTION = "Wizard-owned Dokploy auth qualifier"
_DOKPLOY_AUTH_PROBE_COMPOSE = """services:
  auth-probe:
    image: alpine:3.20
    command: [\"sh\", \"-c\", \"sleep 3600\"]
    restart: unless-stopped
"""


def _qualify_dokploy_mutation_auth(
    *,
    raw_env: RawEnvInput,
    desired_state: DesiredState,
    dry_run: bool,
    require_real_dokploy_auth: bool,
) -> None:
    if (
        dry_run
        or not require_real_dokploy_auth
        or raw_env.values.get("DOKPLOY_MOCK_API_MODE") == "true"
        or raw_env.values.get("DOKPLOY_BOOTSTRAP_MOCK_API_KEY") is not None
    ):
        return
    api_key = raw_env.values.get("DOKPLOY_API_KEY")
    api_url = raw_env.values.get("DOKPLOY_API_URL") or LOCAL_HEALTH_URL
    if api_key is None:
        raise StateValidationError(
            "Dokploy mutation auth qualification requires a usable DOKPLOY_API_KEY."
        )

    session_client = _build_dokploy_session_client(raw_env=raw_env, api_url=api_url)
    client = _build_dokploy_api_client(
        raw_env=raw_env,
        api_url=api_url,
        api_key=api_key,
        session_client=session_client,
    )
    probe_project_name = f"{desired_state.stack_name}-dokploy-wizard-auth-probe"
    probe_compose_name = probe_project_name

    projects = client.list_projects()
    for stale_project in tuple(
        project for project in projects if project.name == probe_project_name
    ):
        _delete_probe_composes(client, stale_project)
        delete_project = getattr(client, "delete_project", None)
        if callable(delete_project):
            try:
                delete_project(project_id=stale_project.project_id)
            except DokployApiError:
                pass
    # Rows can be pristine while containers survive (box-measured 2026-12-14:
    # 14 orphans behind zero rows) — sweep the name prefix on every qualifying
    # pass, entry and exit, so a half-finished qualification can never stack.
    _gc_auth_probe_containers(desired_state.stack_name)
    projects = client.list_projects()
    project = _find_dokploy_project(projects, probe_project_name)
    probe_project_id = project.project_id if project is not None else None
    environment_id = _default_dokploy_environment_id(project) if project is not None else None

    if project is None:
        try:
            created = client.create_project(
                name=probe_project_name,
                description=_DOKPLOY_AUTH_PROBE_DESCRIPTION,
                env="",
            )
        except DokployApiError as error:
            raise StateValidationError(
                f"Dokploy mutation auth qualification failed during project.create: {error}"
            ) from error
        environment_id = created.environment_id
        probe_project_id = created.project_id

    assert environment_id is not None

    compose_id = _find_dokploy_compose_id(project, probe_compose_name)
    if compose_id is None:
        try:
            compose = client.create_compose(
                name=probe_compose_name,
                environment_id=environment_id,
                compose_file=_DOKPLOY_AUTH_PROBE_COMPOSE,
                app_name=probe_compose_name,
            )
        except DokployApiError as error:
            projects = client.list_projects()
            project = _find_dokploy_project(projects, probe_project_name)
            compose_id = _find_dokploy_compose_id(project, probe_compose_name)
            if compose_id is None or not _looks_like_duplicate_dokploy_error(error):
                raise StateValidationError(
                    f"Dokploy mutation auth qualification failed during compose.create: {error}"
                ) from error
        else:
            compose_id = compose.compose_id

    assert compose_id is not None

    try:
        client.update_compose(
            compose_id=compose_id,
            compose_file=_DOKPLOY_AUTH_PROBE_COMPOSE,
        )
    except DokployApiError as error:
        raise StateValidationError(
            f"Dokploy mutation auth qualification failed during compose.update: {error}"
        ) from error

    try:
        try:
            deploy = client.deploy_compose(
                compose_id=compose_id,
                title="dokploy-wizard auth qualifier",
                description="Verifies compose mutation auth before lifecycle execution.",
            )
        except DokployApiError as error:
            raise StateValidationError(
                f"Dokploy mutation auth qualification failed during compose.deploy: {error}"
            ) from error
        if not deploy.success:
            raise StateValidationError(
                "Dokploy mutation auth qualification failed during compose.deploy: "
                f"{deploy.message or 'deploy returned unsuccessful result.'}"
            )
    finally:
        # Dokploy's project.remove only unfiles the project — deployed compose
        # containers keep running. Measured 2026-12-10 on the reference box:
        # a day of gates left 23 live auth-probe containers, because only
        # compose.remove runs the `docker compose down` teardown. Tear the
        # compose down first, then delete the project row. Second measurement
        # (2026-12-14, 14 survivors with pristine project/compose rows): even
        # compose.remove can leave the sleep-3600 container behind when the
        # delete races swarm teardown — so the lane finishes with a
        # name-prefixed docker sweep that closes every leaked generation,
        # this pass's included.
        delete_compose = getattr(client, "delete_compose", None)
        if compose_id is not None and callable(delete_compose):
            try:
                delete_compose(compose_id=compose_id)
            except DokployApiError:
                pass
        if probe_project_id is not None:
            try:
                delete_project = getattr(client, "delete_project", None)
                if callable(delete_project):
                    delete_project(project_id=probe_project_id)
            except DokployApiError:
                pass
        _gc_auth_probe_containers(desired_state.stack_name)


def _gc_auth_probe_containers(stack_name: str) -> int:
    """Docker-side sweep of leaked auth-probe containers; returns how many went.

    Dokploy's compose.remove deletes the row, but the deployed ``sleep 3600``
    container is box-measured (2026-12-14, reference box: 14 survivors across
    clean project/compose rows — the delete raced swarm teardown on some
    passes) to sometimes keep running. The probe is deliberately transient
    and never ledger-owned (ADR 0006 exception documented at the probe lane),
    so a name-prefixed ``docker rm -f`` is safe, and it closes both the
    modify-pass leak and uninstall's quiescence pollution. Best-effort: a
    missing or unresponsive docker CLI degrades to 0, never an error.
    """
    try:
        listing = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}"],
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    names = [
        line.strip()
        for line in listing.stdout.splitlines()
        if line.strip().startswith(f"{stack_name}-dokploy-wizard-auth-probe")
    ]
    if not names:
        return 0
    try:
        subprocess.run(
            ["docker", "rm", "-f", *names],
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    return len(names)


def _delete_probe_composes(client: object, project: object) -> None:
    delete_compose = getattr(client, "delete_compose", None)
    if not callable(delete_compose):
        return
    for environment in getattr(project, "environments", ()) or ():
        for compose in getattr(environment, "composes", ()) or ():
            compose_id = getattr(compose, "compose_id", None)
            if not compose_id:
                continue
            try:
                delete_compose(compose_id=compose_id)
            except DokployApiError:
                pass


def _optional_stripped_env_value(values: dict[str, str], key: str) -> str | None:
    value = values.get(key)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _resolve_dokploy_admin_auth(values: dict[str, str]) -> tuple[str | None, str | None]:
    admin_email = _optional_stripped_env_value(values, "DOKPLOY_ADMIN_EMAIL")
    admin_password = _optional_stripped_env_value(values, "DOKPLOY_ADMIN_PASSWORD")
    return admin_email, admin_password


def _ensure_dokploy_api_auth(
    *,
    env_file: Path,
    raw_env: RawEnvInput,
    desired_state: DesiredState,
    bootstrap_backend: DokployBootstrapBackend,
    dry_run: bool,
    require_real_dokploy_auth: bool,
) -> RawEnvInput:
    values = dict(raw_env.values)
    if values.get("DOKPLOY_MOCK_API_MODE") == "true":
        return raw_env
    admin_email, admin_password = _resolve_dokploy_admin_auth(values)
    if admin_email is not None and admin_password is not None:
        values["DOKPLOY_ADMIN_PASSWORD"] = admin_password
    if values.get("DOKPLOY_BOOTSTRAP_MOCK_API_KEY") and not dry_run:
        values["DOKPLOY_API_URL"] = LOCAL_HEALTH_URL
        values["DOKPLOY_API_KEY"] = values["DOKPLOY_BOOTSTRAP_MOCK_API_KEY"]
        values["DOKPLOY_MOCK_API_MODE"] = "true"
        updated = RawEnvInput(format_version=raw_env.format_version, values=values)
        _write_reusable_env_file(env_file, updated)
        return updated
    if values.get("DOKPLOY_API_KEY"):
        values["DOKPLOY_API_URL"] = LOCAL_HEALTH_URL
        updated = RawEnvInput(format_version=raw_env.format_version, values=values)
        if _can_reuse_existing_dokploy_api_key(
            raw_env=updated,
            dry_run=dry_run,
            require_real_dokploy_auth=require_real_dokploy_auth,
        ):
            if not dry_run:
                _write_reusable_env_file(env_file, updated)
            return updated
    if dry_run or not require_real_dokploy_auth:
        return raw_env
    if admin_email is None or admin_password is None:
        raise StateValidationError(
            "Dokploy admin email/password are required to bootstrap local "
            "Dokploy API auth for real installs. Set DOKPLOY_ADMIN_EMAIL and "
            "DOKPLOY_ADMIN_PASSWORD."
        )

    reconcile_dokploy(dry_run=False, backend=bootstrap_backend)
    result = _refresh_local_dokploy_api_key(
        admin_email=admin_email,
        admin_password=admin_password,
    )
    values["DOKPLOY_API_URL"] = LOCAL_HEALTH_URL
    values["DOKPLOY_API_KEY"] = result.api_key
    updated = RawEnvInput(format_version=raw_env.format_version, values=values)
    _write_reusable_env_file(env_file, updated)
    return updated


def _can_reuse_existing_dokploy_api_key(
    *,
    raw_env: RawEnvInput,
    dry_run: bool,
    require_real_dokploy_auth: bool,
) -> bool:
    if dry_run or not require_real_dokploy_auth:
        return True
    api_key = raw_env.values.get("DOKPLOY_API_KEY")
    if api_key is None:
        return False
    try:
        _qualify_dokploy_api_key_for_required_endpoints(api_key)
    except DokployApiError:
        return False
    return True


def _qualify_dokploy_api_key_for_required_endpoints(api_key: str) -> None:
    client = make_token_client(api_url=LOCAL_HEALTH_URL, api_key=api_key, rest_cls=DokployApiClient)
    client.list_projects()


def _build_dokploy_api_client(
    *,
    raw_env: RawEnvInput,
    api_url: str,
    api_key: str,
    session_client: DokployBootstrapAuthClient | None = None,
) -> DokployApiClient:
    session_client = session_client or _build_dokploy_session_client(
        raw_env=raw_env,
        api_url=api_url,
    )
    if session_client is None:
        return make_token_client(api_url=api_url, api_key=api_key, rest_cls=DokployApiClient)
    return make_token_client(
        api_url=api_url,
        api_key=api_key,
        rest_cls=DokployApiClient,
        list_projects_session_fallback=_build_dokploy_session_list_projects_fallback(
            raw_env=raw_env,
            session_client=session_client,
        ),
        project_create_session_fallback=_build_dokploy_session_project_create_fallback(
            raw_env=raw_env,
            session_client=session_client,
        ),
        compose_create_session_fallback=_build_dokploy_session_compose_create_fallback(
            raw_env=raw_env,
            session_client=session_client,
        ),
        compose_update_session_fallback=_build_dokploy_session_compose_update_fallback(
            raw_env=raw_env,
            session_client=session_client,
        ),
        deploy_session_fallback=_build_dokploy_session_deploy_fallback(
            raw_env=raw_env,
            session_client=session_client,
        ),
        list_compose_schedules_session_fallback=_build_dokploy_session_schedule_list_fallback(
            raw_env=raw_env,
            session_client=session_client,
        ),
        create_schedule_session_fallback=cast(
            Any,
            _build_dokploy_session_schedule_create_fallback(
                raw_env=raw_env,
                session_client=session_client,
            ),
        ),
        update_schedule_session_fallback=cast(
            Any,
            _build_dokploy_session_schedule_update_fallback(
                raw_env=raw_env,
                session_client=session_client,
            ),
        ),
        delete_schedule_session_fallback=_build_dokploy_session_schedule_delete_fallback(
            raw_env=raw_env,
            session_client=session_client,
        ),
        ai_providers_all_session_fallback=_build_dokploy_session_ai_providers_all_fallback(
            raw_env=raw_env,
            session_client=session_client,
        ),
        ai_provider_create_session_fallback=_build_dokploy_session_ai_provider_create_fallback(
            raw_env=raw_env,
            session_client=session_client,
        ),
        ai_provider_update_session_fallback=_build_dokploy_session_ai_provider_update_fallback(
            raw_env=raw_env,
            session_client=session_client,
        ),
        ai_provider_delete_session_fallback=_build_dokploy_session_ai_provider_delete_fallback(
            raw_env=raw_env,
            session_client=session_client,
        ),
        ai_provider_test_connection_session_fallback=(
            _build_dokploy_session_ai_provider_test_connection_fallback(
                raw_env=raw_env,
                session_client=session_client,
            )
        ),
    )


def _build_dokploy_session_client(
    *, raw_env: RawEnvInput, api_url: str
) -> DokployBootstrapAuthClient | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password:
        return None
    return DokployBootstrapAuthClient(base_url=api_url)


def _build_dokploy_session_deploy_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[str, str | None, str | None], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(compose_id: str, title: str | None, description: str | None) -> Any:
        return session_client.deploy_compose(
            admin_email=admin_email,
            admin_password=admin_password,
            compose_id=compose_id,
            title=title,
            description=description,
        )

    return _fallback


def _build_dokploy_session_list_projects_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback() -> Any:
        return session_client.list_projects(
            admin_email=admin_email,
            admin_password=admin_password,
        )

    return _fallback


def _build_dokploy_session_project_create_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[str, str | None, str | None], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(name: str, description: str | None, env: str | None) -> Any:
        return session_client.create_project(
            admin_email=admin_email,
            admin_password=admin_password,
            name=name,
            description=description,
            env=env,
        )

    return _fallback


def _build_dokploy_session_compose_create_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[..., Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(
        name: str,
        environment_id: str,
        compose_file: str,
        app_name: str,
        env: str | None = None,
    ) -> Any:
        return session_client.create_compose(
            admin_email=admin_email,
            admin_password=admin_password,
            name=name,
            environment_id=environment_id,
            compose_file=compose_file,
            app_name=app_name,
            env=env,
        )

    return _fallback


def _build_dokploy_session_compose_update_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[..., Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(
        compose_id: str,
        compose_file: str | None = None,
        env: str | None = None,
    ) -> Any:
        return session_client.update_compose(
            admin_email=admin_email,
            admin_password=admin_password,
            compose_id=compose_id,
            compose_file=compose_file,
            env=env,
        )

    return _fallback


def _build_dokploy_session_schedule_list_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[str], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(compose_id: str) -> Any:
        return session_client.list_compose_schedules(
            admin_email=admin_email,
            admin_password=admin_password,
            compose_id=compose_id,
        )

    return _fallback


def _build_dokploy_session_schedule_create_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[str, str, str, str, str, str, str, bool], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(
        name: str,
        compose_id: str,
        service_name: str,
        cron_expression: str,
        timezone: str,
        shell_type: str,
        command: str,
        enabled: bool,
    ) -> Any:
        return session_client.create_schedule(
            admin_email=admin_email,
            admin_password=admin_password,
            name=name,
            compose_id=compose_id,
            service_name=service_name,
            cron_expression=cron_expression,
            timezone=timezone,
            shell_type=shell_type,
            command=command,
            enabled=enabled,
        )

    return _fallback


def _build_dokploy_session_schedule_update_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[str, str, str, str, str, str, str, str, bool], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(
        schedule_id: str,
        name: str,
        compose_id: str,
        service_name: str,
        cron_expression: str,
        timezone: str,
        shell_type: str,
        command: str,
        enabled: bool,
    ) -> Any:
        return session_client.update_schedule(
            admin_email=admin_email,
            admin_password=admin_password,
            schedule_id=schedule_id,
            name=name,
            compose_id=compose_id,
            service_name=service_name,
            cron_expression=cron_expression,
            timezone=timezone,
            shell_type=shell_type,
            command=command,
            enabled=enabled,
        )

    return _fallback


def _build_dokploy_session_schedule_delete_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[str], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(schedule_id: str) -> Any:
        return session_client.delete_schedule(
            admin_email=admin_email,
            admin_password=admin_password,
            schedule_id=schedule_id,
        )

    return _fallback


def _build_dokploy_session_ai_providers_all_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback() -> Any:
        return session_client.list_ai_providers(
            admin_email=admin_email,
            admin_password=admin_password,
        )

    return _fallback


def _build_dokploy_session_ai_provider_create_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[str, str, str, str, bool], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(
        name: str,
        api_url: str,
        api_key: str,
        model: str,
        is_enabled: bool,
    ) -> Any:
        return session_client.create_ai_provider(
            admin_email=admin_email,
            admin_password=admin_password,
            name=name,
            api_url=api_url,
            api_key=api_key,
            model=model,
            is_enabled=is_enabled,
        )

    return _fallback


def _build_dokploy_session_ai_provider_update_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[str, str, str, str, str, bool], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(
        ai_id: str,
        name: str,
        api_url: str,
        api_key: str,
        model: str,
        is_enabled: bool,
    ) -> Any:
        return session_client.update_ai_provider(
            admin_email=admin_email,
            admin_password=admin_password,
            ai_id=ai_id,
            name=name,
            api_url=api_url,
            api_key=api_key,
            model=model,
            is_enabled=is_enabled,
        )

    return _fallback


def _build_dokploy_session_ai_provider_delete_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[str], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(ai_id: str) -> Any:
        return session_client.delete_ai_provider(
            admin_email=admin_email,
            admin_password=admin_password,
            ai_id=ai_id,
        )

    return _fallback


def _build_dokploy_session_ai_provider_test_connection_fallback(
    *, raw_env: RawEnvInput, session_client: DokployBootstrapAuthClient | None
) -> Callable[[str, str, str], Any] | None:
    admin_email, admin_password = _resolve_dokploy_admin_auth(raw_env.values)
    if not admin_email or not admin_password or session_client is None:
        return None

    def _fallback(api_url: str, api_key: str, model: str) -> Any:
        return session_client.test_ai_provider_connection(
            admin_email=admin_email,
            admin_password=admin_password,
            api_url=api_url,
            api_key=api_key,
            model=model,
        )

    return _fallback


def _find_dokploy_project(
    projects: tuple[DokployProjectSummary, ...], name: str
) -> DokployProjectSummary | None:
    return next((project for project in projects if project.name == name), None)


def _default_dokploy_environment_id(project: DokployProjectSummary) -> str:
    default = next(
        (environment for environment in project.environments if environment.is_default), None
    )
    if default is not None:
        return default.environment_id
    if project.environments:
        return project.environments[0].environment_id
    raise StateValidationError(
        f"Dokploy mutation auth qualification project '{project.name}' has no environments."
    )


def _find_dokploy_compose_id(
    project: DokployProjectSummary | None, compose_name: str
) -> str | None:
    if project is None:
        return None
    for environment in project.environments:
        for compose in environment.composes:
            if compose.name == compose_name:
                return compose.compose_id
    return None


def _looks_like_duplicate_dokploy_error(error: DokployApiError) -> bool:
    text = str(error).lower()
    return any(marker in text for marker in ("already exists", "duplicate", "unique"))


def _refresh_local_dokploy_api_key(
    *, admin_email: str, admin_password: str, attempts: int = 3
) -> Any:
    last_error: Exception | None = None
    for _ in range(attempts):
        result = DokployBootstrapAuthClient(base_url=LOCAL_HEALTH_URL).ensure_api_key(
            admin_email=admin_email,
            admin_password=admin_password,
            key_name=f"dokploy-wizard-{uuid.uuid4().hex[:12]}",
        )
        try:
            _qualify_dokploy_api_key_for_required_endpoints(result.api_key)
            return result
        except DokployApiError as error:
            last_error = error
    raise StateValidationError(
        "Dokploy local API key refresh succeeded, but the returned key could not access "
        "the required Dokploy API endpoint project.all. "
        "Check the Dokploy admin credentials and API key permissions, then rerun."
    ) from last_error
