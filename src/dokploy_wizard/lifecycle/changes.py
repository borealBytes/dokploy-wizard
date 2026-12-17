# ruff: noqa: E501
"""Lifecycle change classification for rerun, resume, and modify flows."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from dokploy_wizard.core.models import COLLABORATOR_PASSWORD_PREFIX, SharedCorePlan
from dokploy_wizard.operator_keys import TAILSCALE_OAUTH_ENV_KEYS
from dokploy_wizard.packs.catalog import (
    get_mutable_pack_env_keys,
    get_mutable_pack_resource_keys,
    get_pack_definition,
    iter_pack_catalog,
)
from dokploy_wizard.preflight import REQUIRED_PORTS
from dokploy_wizard.snapshots.base import (
    CONTABO_ENV_KEYS,
    SNAPSHOT_AUTO_BACKUP_ENV_KEY,
    SNAPSHOT_MAX_SLOTS_ENV_KEY,
    SNAPSHOT_PROVIDER_ENV_KEY,
)
from dokploy_wizard.state.models import (
    LIFECYCLE_CHECKPOINT_CONTRACT_VERSION,
    AppliedStateCheckpoint,
    DesiredState,
    OwnershipLedger,
    RawEnvInput,
    StateValidationError,
)

PHASE_ORDER: tuple[str, ...] = (
    "preflight",
    "dokploy_bootstrap",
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

# LiteLLM is always installed as shared-core infrastructure, not as a standalone
# lifecycle phase or optional pack.
_LITELLM_PHASE = "shared_core"

_SUPPORTED_AUTH_KEYS = {
    "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_ACCOUNT_ID",
    "CLOUDFLARE_ZONE_ID",
}
_SUPPORTED_DOKPLOY_ADMIN_KEYS = {
    "DOKPLOY_ADMIN_EMAIL",
    "DOKPLOY_ADMIN_PASSWORD",
}
_SUPPORTED_TAILSCALE_KEYS = {
    "ENABLE_TAILSCALE",
    "TAILSCALE_AUTH_KEY",
    "TAILSCALE_HOSTNAME",
    "TAILSCALE_ENABLE_SSH",
    "TAILSCALE_TAGS",
    "TAILSCALE_SUBNET_ROUTES",
    # ADR 0036: the list key. The per-net keys (TAILNET_<ID>_* ) are matched
    # by prefix wherever this set is used — see _touches_tailnets().
    "TAILNETS",
}


def _touches_tailnets(changed_keys: set[str]) -> bool:
    """True when any ADR 0036 list key moved (exact set plus the prefix lane)."""
    return "TAILNETS" in changed_keys or any(
        key.startswith("TAILNET_") for key in changed_keys
    )
_SUPPORTED_ACCESS_KEYS = {"CLOUDFLARE_ACCESS_OTP_EMAILS"}
# ADR 0029: the cutover-only ACME staging knob must survive a modify pass —
# it is the edge's static-config posture, read straight from raw env by the
# networking planner (no DesiredState field on purpose: it changes nothing
# about the desired topology, only which CA issues).
_SUPPORTED_ACME_KEYS = {"CF_ACME_STAGING"}
_SUPPORTED_HOSTNAME_KEYS = {
    "ROOT_DOMAIN",
    "DOKPLOY_SUBDOMAIN",
    # Derived from the catalog so every pack hostname stays whitelisted.
    *(hostname.env_key for pack in iter_pack_catalog() for hostname in pack.hostnames),
    "LITELLM_ADMIN_SUBDOMAIN",
    # ADR 0020: the identity provider's hostname is derived the same way.
    "CASDOOR_SUBDOMAIN",
}
# The LiteLLM admin hostname is derived from this key on demand instead of being
# modeled as a desired hostname, so it never reaches the hostname-change phases.
_LITELLM_ADMIN_HOSTNAME_ENV_KEYS = frozenset({"LITELLM_ADMIN_SUBDOMAIN"})
_SUPPORTED_ENABLEMENT_KEYS = {
    "PACKS",
    # Derived from the catalog so no pack's flag can drift out of the whitelist.
    *(pack.env_flag for pack in iter_pack_catalog()),
}
_SUPPORTED_MUTABLE_PACK_ENV_KEYS = set(get_mutable_pack_env_keys())
_SUPPORTED_MUTABLE_PACK_RESOURCE_KEYS = set(get_mutable_pack_resource_keys())
_REMOTE_HELPER_RAW_ENV_KEYS = {
    "VPS_HOST",
    "VPS_ROOT_PASSWORD",
}
# Preflight's probe overrides (collect_host_facts / HostFacts): these declare
# the MACHINE the operator is standing up, not the stack's desired state —
# they are read fresh by the preflight every pass, so a modify must not treat
# them as "a change no phase models". Box-measured on the roster-verification
# night: a box sold as 12 GB reports MemTotal 11.68 GiB, _read_memory_gb
# floor-divides to 11, and the Full Pack Set gate (matrix+coder, 12 GB) misses
# on the floor rather than on silicon — exactly the case the operator-side
# HOST_MEMORY_GB declaration exists to correct.
_PREFLIGHT_PROBE_ENV_KEYS = {
    "HOST_ENVIRONMENT",
    "HOST_HOSTNAME",
    "HOST_OS_ID",
    "HOST_OS_VERSION_ID",
    "HOST_CPU_COUNT",
    "HOST_MEMORY_GB",
    "HOST_DISK_GB",
    "HOST_DISK_PATH",
    "HOST_DOCKER_INSTALLED",
    "HOST_DOCKER_DAEMON_REACHABLE",
    *(f"HOST_PORT_{port}_IN_USE" for port in REQUIRED_PORTS),
}
# ADR 0028: the swap lane's size declarations. Not probes (they steer a
# writer, not a reader) but plan-neutral for the same structural reason: the
# lane converges EVERY pass and reads the env fresh, so a HOST_SWAP_* delta
# is never a change some phase must model — the next pass simply converges
# toward the new number.
_HOST_SWAP_ENV_KEYS = {
    "HOST_SWAP_PERCENT",
    "HOST_SWAP_MAX_GB",
}
# ADR 0032/0033/0034: the quiet-machinery opt-ins — alert recipients, the
# pin auto-adoption brake, provider snapshots. Each is read fresh every pass
# by a lane that converges unconditionally (cage apply, timer-pair install),
# so a delta is never a change a phase must model: flipping one just changes
# what the next pass converges toward, like the swap and probe lanes above.
_OPS_LANE_ENV_KEYS = {
    "WIZARD_ALERT_EMAIL",
    "WIZARD_ALERT_FROM",
    "WIZARD_ALERT_HEARTBEAT",
    "IMAGE_PIN_AUTO_ADOPT",
    SNAPSHOT_PROVIDER_ENV_KEY,
    SNAPSHOT_AUTO_BACKUP_ENV_KEY,
    SNAPSHOT_MAX_SLOTS_ENV_KEY,
    *CONTABO_ENV_KEYS,
    # ADR 0037: the Tailscale operator-credential pair is consumed by the
    # operator-side claim lane and scrubbed from the box bundle, so the box
    # never sees it; the ignore entry is the second line of defense for
    # local passes that read the operator env file directly.
    *TAILSCALE_OAUTH_ENV_KEYS,
}
# The HOST_PREREQ_* family asserts MACHINE facts (declared readiness that
# skips a probe) — structurally plan-neutral, same reason as the preflight
# overrides. Toggling one mid-life (e.g. teaching an old env file about the
# report packages) must not fail the modify plan.
_HOST_PREREQ_ASSERTION_KEYS = {
    "HOST_PREREQ_GIT_INSTALLED",
    "HOST_PREREQ_CURL_INSTALLED",
    "HOST_PREREQ_CA_CERTIFICATES_INSTALLED",
    "HOST_PREREQ_FAIL2BAN_INSTALLED",
    "HOST_PREREQ_UNATTENDED_UPGRADES_INSTALLED",
    "HOST_PREREQ_GOACCESS_INSTALLED",
    "HOST_PREREQ_BUSYBOX_STATIC_INSTALLED",
    "HOST_PREREQ_DOCKER_INSTALLED",
    "HOST_PREREQ_DOCKER_IO_INSTALLED",
    "HOST_PREREQ_DOCKER_DAEMON_REACHABLE",
    "HOST_PREREQ_DOKPLOY_CLI_READY",
    "HOST_PREREQ_CF_CLI_READY",
    "HOST_PREREQ_HOST_CAGE_READY",
    "HOST_PREREQ_HOST_SSH_READY",
}
_IGNORED_INSTALL_RAW_ENV_KEYS = {
    "CLOUDFLARE_API_TOKEN",
    # ADR 0029 B6: the tunnel era's env pair is retired. Carrying the keys
    # must not fail a plan — old env files keep them, and inspect-state says
    # one INFO line about it; a delta is plan-neutral either way.
    "CLOUDFLARE_TUNNEL_NAME",
    "CLOUDFLARE_TUNNEL_TOKEN",
    # ADR 0029 B5: the device-flow opt-in switch is read fresh by the bootstrap
    # guard on every pass (and the state-dir token outranks env values at
    # consumption), so a CLOUDFLARE_BOOTSTRAP delta is never a change a phase
    # must model — flipping it just changes which lane the next pass takes.
    "CLOUDFLARE_BOOTSTRAP",
    "DOKPLOY_API_URL",
    "DOKPLOY_API_KEY",
    "DOKPLOY_ADMIN_EMAIL",
    "DOKPLOY_ADMIN_PASSWORD",
    "DOKPLOY_BOOTSTRAP_MOCK_API_KEY",
    "DOKPLOY_MOCK_API_MODE",
    # Ephemeral-by-design: the state directory never persists the docker
    # pair (cli strips it before writing raw-input.json), so the comparison
    # must not require it either — measured on the true-zero proof: the
    # retry of a half-finished install always mismatched whenever the env
    # carried docker auth (first-pass state lacked the keys, the request
    # had them). The modify ignore list has always carried these two.
    "DOCKER_USERNAME",
    "DOCKER_PAT",
} | _REMOTE_HELPER_RAW_ENV_KEYS | _PREFLIGHT_PROBE_ENV_KEYS | _HOST_SWAP_ENV_KEYS | _OPS_LANE_ENV_KEYS | _HOST_PREREQ_ASSERTION_KEYS
_IGNORED_MODIFY_RAW_ENV_KEYS = {
    # ADR 0029 B6: retired tunnel-era pair, ignored on both sides of the diff
    # (see the install-ignore comment for the doctrine).
    "CLOUDFLARE_TUNNEL_NAME",
    "CLOUDFLARE_TUNNEL_TOKEN",
    "DOKPLOY_API_URL",
    "DOKPLOY_API_KEY",
    "DOKPLOY_BOOTSTRAP_MOCK_API_KEY",
    "DOKPLOY_MOCK_API_MODE",
    "DOCKER_USERNAME",
    "DOCKER_PAT",
    # ADR 0029 B5: same posture as the install-ignore above — the bootstrap
    # opt-in is read fresh every pass; and the state-dir overlay must never
    # look like a credential change (raw-input.json stores the env-file pair
    # WITHOUT the overlay, so a bootstrap box carries none of these keys and
    # the comparison stays noop-clean). CLOUDFLARE_API_TOKEN/ACCOUNT_ID/
    # ZONE_ID are NOT ignored here: an env-token change is a real auth change
    # that folds networking.
    "CLOUDFLARE_BOOTSTRAP",
} | _REMOTE_HELPER_RAW_ENV_KEYS | _PREFLIGHT_PROBE_ENV_KEYS | _HOST_SWAP_ENV_KEYS | _OPS_LANE_ENV_KEYS | _HOST_PREREQ_ASSERTION_KEYS
_SUPPORTED_MODIFY_KEYS = (
    _SUPPORTED_AUTH_KEYS
    | _SUPPORTED_DOKPLOY_ADMIN_KEYS
    | _SUPPORTED_TAILSCALE_KEYS
    | _SUPPORTED_ACCESS_KEYS
    | _SUPPORTED_ACME_KEYS
    | _SUPPORTED_HOSTNAME_KEYS
    | _SUPPORTED_ENABLEMENT_KEYS
    | _SUPPORTED_MUTABLE_PACK_ENV_KEYS
    | _SUPPORTED_MUTABLE_PACK_RESOURCE_KEYS
)
_LEGACY_HOSTNAME_PHASES = {
    "dokploy": ("networking",),
    # Legacy public s3 hostname: stacks installed before the de-expose still
    # model it as a desired hostname, and removing it has to schedule the
    # rebind of the SeaweedFS route onto the internal host plus the DNS prune.
    "s3": ("networking", "seaweedfs"),
}


def _hostname_owner_phases(key: str) -> tuple[str, ...]:
    # Derived from the catalog, never a hand-maintained copy: a hostname key
    # that appears, moves, or vanishes between desired states always re-runs
    # networking (route/DNS reconciliation) and the owning pack (its compose
    # must learn the new public address). A hand-maintained map rotted once —
    # the ONLYOFFICE editing sidecar joined the filex pack under the
    # retired nextcloud pack's 'onlyoffice' key and the classifier saw no
    # phase to run (live-box modify, measured).
    for pack in iter_pack_catalog():
        if any(hostname.key == key for hostname in pack.hostnames):
            return ("networking", pack.name)
    return _LEGACY_HOSTNAME_PHASES.get(key, ())


def _hostname_change_phases(
    existing_desired: DesiredState, requested_desired: DesiredState
) -> set[str]:
    changed: set[str] = set()
    all_keys = set(existing_desired.hostnames) | set(requested_desired.hostnames)
    for key in sorted(all_keys):
        if existing_desired.hostnames.get(key) == requested_desired.hostnames.get(key):
            continue
        changed.update(_hostname_owner_phases(key))
        if key not in requested_desired.hostnames:
            # A vanished hostname still has to leave through networking even
            # when no current pack owns the key anymore (pack retirement).
            changed.add("networking")
    return changed
_OUTBOUND_MAIL_ENV_KEYS = {
    "OUTBOUND_SMTP_HOSTNAME",
    "OUTBOUND_SMTP_FROM_ADDRESS",
}
_CODER_RUNTIME_ENV_KEYS = {
    "HERMES_INFERENCE_PROVIDER",
    "HERMES_MODEL",
    # Which Hermes build the Desktop workspace installs is what decides whether the
    # browser-hosted Desktop exists at all, so a change has to re-push the template.
    "HERMES_DESKTOP_CHANNEL",
    "AI_DEFAULT_API_KEY",
    "AI_DEFAULT_BASE_URL",
    "AI_DEFAULT_PROVIDER",
    "AI_DEFAULT_MODEL",
    "OPENCODE_GO_API_KEY",
    "OPENCODE_GO_BASE_URL",
    "LITELLM_NVIDIA_API_KEY",
    "LITELLM_NVIDIA_BASE_URL",
    "LITELLM_NVIDIA_MODELS",
    "NVIDIA_BASE_URL",
    # ADR 0020 rung F: the Casdoor OIDC block baked into the coder compose.
    # The values are synthesized from casdoor-clients.json, so they normally
    # move when the SEED moves (see _CASDOOR_SHARED_CONFIG_ENV_KEYS below,
    # which schedules the federated pack phases alongside the reseed) — but a
    # hand-edited override in the env file is a supported change too, and the
    # secret pair is included precisely so an override cannot reach the "no
    # phase models this change" error.
    "CODER_OIDC_ISSUER_URL",
    "CODER_OIDC_EMAIL_DOMAIN",
    "CODER_OIDC_CLIENT_ID",
    "CODER_OIDC_CLIENT_SECRET",
    "CODER_OIDC_SCOPES",
    "CODER_OIDC_SIGN_IN_TEXT",
    # ADR 0020 front-door addendum: the synthesized form-hide pair.
    "CODER_DISABLE_PASSWORD_AUTH",
    "CODER_OIDC_IGNORE_EMAIL_VERIFIED",
    # 2.40 injects a default GitHub provider out of the box (box-measured);
    # the front door renders the login-button half false (the ExternalAuth
    # env spelling crashes boot at the pin — upstream #32721), and an env
    # override of it has to re-run the lane that renders it.
    "CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE",
    # The image pin (correction 4): a tag bump is a deliberate coder redeploy.
    "CODER_IMAGE",
    "CODER_IMAGE_TAG",
}
# ADR 0020 rung F: the Gitea side of the same flip — the Casdoor
# openid-connect provider block (spelled exactly as the catalog's gitea
# mutable_env_keys; contract-tested). Synthesized like the coder keys; the
# pair maps here so any change — hand-edit or override — re-runs the lane
# that renders it.
_GITEA_FEDERATED_ENV_KEYS = {
    "GITEA__openid-connect__casdoor__ENDPOINT",
    "GITEA__openid-connect__casdoor__CLIENT_ID",
    "GITEA__openid-connect__casdoor__CLIENT_SECRET",
    "GITEA__openid-connect__casdoor__SCOPES",
    "GITEA__openid-connect__casdoor__USERNAME",
    "GITEA__openid-connect__casdoor__EMAIL",
    "GITEA__openid-connect__casdoor__LINK_EXISTING_USER_BY_EMAIL",
    "GITEA__openid-connect__casdoor__AUTO_PROVISION",
    "GITEA__openid-connect__casdoor__BUTTON_TEXT",
    # ADR 0020 front-door addendum: the two REAL [service] keys (the nine
    # above stay listed so their retirement — the front-door flip renders
    # them no more — folds the gitea phase like any other compose change).
    "GITEA__service__ENABLE_PASSWORD_SIGNIN_FORM",
    "GITEA__service__ENABLE_PASSKEY_AUTHENTICATION",
}
# ADR 0020 rung F part 3: the FileX side of the same flip — the OIDC provider
# env block (spelled exactly as the catalog's filex mutable_env_keys;
# contract-tested). FILEX_AUTH_DRIVERS is included: dropping `oidc` back out
# of the driver list is the un-flip, and it has to re-run the renderer too.
_FILEX_FEDERATED_ENV_KEYS = {
    "FILEX_AUTH_DRIVERS",
    "FILEX_OIDC_ISSUER",
    "FILEX_OIDC_CLIENT_ID",
    "FILEX_OIDC_CLIENT_SECRET",
    "FILEX_OIDC_REDIRECT_URL",
    "FILEX_OIDC_TRUST_EMAIL",
    "FILEX_OIDC_LOGOUT",
    # ADR 0020 front-door addendum: the login-page bounce.
    "FILEX_OIDC_AUTO_REDIRECT",
}
# ADR 0020 rung F (matrix joins the door; roster-5 receipts): the door block
# for Synapse is DATA for the compose config drop-in (the image has no
# generic env lane — see casdoor/clients.py), spelled exactly as the catalog's
# matrix mutable_env_keys and contract-tested. Synthesized like the
# coder/gitea/filex keys; the pair maps here so any change — hand-edit or a
# seed-lane rotation — re-runs the lane that renders it.
_MATRIX_FEDERATED_ENV_KEYS = {
    "MATRIX_CASDOOR_OIDC_ISSUER",
    "MATRIX_CASDOOR_OIDC_CLIENT_ID",
    "MATRIX_CASDOOR_OIDC_CLIENT_SECRET",
    "MATRIX_CASDOOR_OIDC_AUTHORIZE_URL",
    "MATRIX_CASDOOR_OIDC_TOKEN_URL",
    "MATRIX_CASDOOR_OIDC_USERINFO_URL",
    "MATRIX_CASDOOR_OIDC_SCOPES",
    "MATRIX_CASDOOR_OIDC_FRONT_DOOR",
}
# ADR 0020 rung F (headscale joins the door): the HEADSCALE_ OIDC block —
# the real viper key set at the v0.29.8 pin (roster-5 receipts; the
# roster's first spellings were invented and silently ignored).
_HEADSCALE_FEDERATED_ENV_KEYS = {
    "HEADSCALE_OIDC_ISSUER",
    "HEADSCALE_OIDC_CLIENT_ID",
    "HEADSCALE_OIDC_CLIENT_SECRET",
    "HEADSCALE_OIDC_SCOPE",
    "HEADSCALE_OIDC_EMAIL_VERIFIED_REQUIRED",
    "HEADSCALE_OIDC_PKCE_ENABLED",
}
# Pack phases whose compose carries the Casdoor OIDC flip (ADR 0020 rung F).
# FileX reads the same seed document, so a reseed recomposes it too. Moodle is
# listed for the same reason although its compose carries no env block: the
# issuer lives in Moodle's database and the phase's apply re-bakes those rows
# from the document (a rotation must not wait for an unrelated env edit).
_FEDERATED_PACK_PHASES = frozenset(
    {"coder", "gitea", "filex", "matrix", "headscale", "moodle"}
)
_LITELLM_SHARED_CONFIG_ENV_KEYS = {
    "AI_DEFAULT_API_KEY",
    "AI_DEFAULT_BASE_URL",
    "AI_DEFAULT_PROVIDER",
    "AI_DEFAULT_MODEL",
    # The pattern is rendered into the model-sync sources document, so a change has to
    # re-push shared core config the same way a key change does; the Coder templates
    # bake the literal AI_DEFAULT_MODEL and are unaffected either way.
    "AI_DEFAULT_MODEL_PATTERN",
    "LITELLM_OPENCODE_GO_API_KEY",
    "LITELLM_OPENROUTER_API_KEY",
    "LITELLM_NVIDIA_API_KEY",
    "LITELLM_NVIDIA_BASE_URL",
    "OPENCODE_GO_API_KEY",
    "OPENCODE_GO_BASE_URL",
    "NVIDIA_BASE_URL",
    "LITELLM_LOCAL_BASE_URL",
    "LITELLM_LOCAL_MODEL",
    "LITELLM_LOCAL_API_KEY",
    # The per-user workspace-key policy: shared_core re-runs so the reconcile
    # sweep re-scopes the minted keys (granted logins regain model access
    # without rebooting workspaces), and the coder phase re-seeds so the
    # template's MINTPY lane mints new keys under the fresh policy.
    "ALLOW_LITELLM_MODELS_FOR_NEW_USERS",
    "ALLOWED_LITELLM_ADDITIONAL_USERS",
    "LITELLM_OPENROUTER_MODELS",
    "LITELLM_NVIDIA_MODELS",
    "LITELLM_OPENCODE_GO_WILDCARD",
    "OPENROUTER_API_KEY",
}
_LITELLM_CONSUMER_PHASES = {"coder"}

# ADR 0020: the identity-provider service lane. The image pair re-renders the
# compose service; ENABLED/SUBDOMAIN additionally move DNS records, tunnel
# ingress, and the Access application derived from the plan projection.
_CASDOOR_SHARED_CONFIG_ENV_KEYS = {
    "CASDOOR_ENABLED",
    "CASDOOR_IMAGE",
    "CASDOOR_IMAGE_TAG",
    "CASDOOR_SUBDOMAIN",
    # Rung E seed-lane inputs: changing any of these re-runs shared_core,
    # where the seed lane converges the corresponding Casdoor row. SMTP and
    # social secrets compare env-over-server on that pass (the operator edited
    # the env file, that IS the intent); the human admin password is NOT here
    # — after the first seed the password lives in Casdoor (ADR 0020), so a
    # rotation there never triggers a reseed.
    "CASDOOR_SMTP_HOST",
    "CASDOOR_SMTP_PORT",
    "CASDOOR_SMTP_USERNAME",
    "CASDOOR_SMTP_PASSWORD",
    "CASDOOR_SMTP_FROM_ADDRESS",
    "CASDOOR_GOOGLE_CLIENT_ID",
    "CASDOOR_GOOGLE_CLIENT_SECRET",
    "CASDOOR_GITHUB_CLIENT_ID",
    "CASDOOR_GITHUB_CLIENT_SECRET",
    "CASDOOR_REQUIRE_MFA",
    # ADR 0020 front-door addendum: the one-line posture flip. Re-runs the
    # seed (app rows carry the signin-session pair under it) and — via the
    # existing fold of _federated_pack_phases into the same plan — every
    # surface compose whose renderer consumes the flag.
    "CASDOOR_FRONT_DOOR",
    # ADR 0020 directive addendum: the door-off selective opt-in for the
    # LiteLLM login. Same seed-lane input (the app-litellm row is emitted
    # under it) and the same shared-core render consumer; on a flip the
    # Access gate over the admin hostname also moves (branch below).
    "LITELLM_SSO_ENABLED",
}

_SUPPORTED_MODIFY_KEYS |= (
    _OUTBOUND_MAIL_ENV_KEYS
    | _CODER_RUNTIME_ENV_KEYS
    | _LITELLM_SHARED_CONFIG_ENV_KEYS
    | _CASDOOR_SHARED_CONFIG_ENV_KEYS
)

@dataclass(frozen=True)
class LifecyclePlan:
    mode: str
    reasons: tuple[str, ...]
    applicable_phases: tuple[str, ...]
    phases_to_run: tuple[str, ...]
    preserved_phases: tuple[str, ...]
    initial_completed_steps: tuple[str, ...]
    start_phase: str | None
    raw_equivalent: bool
    desired_equivalent: bool


def applicable_phases_for(desired_state: DesiredState) -> tuple[str, ...]:
    phases = {
        "preflight",
        "dokploy_bootstrap",
        "networking",
        "shared_core",
    }
    if "seaweedfs" in desired_state.enabled_packs:
        phases.add("seaweedfs")
    if "headscale" in desired_state.selected_packs:
        phases.add("headscale")
    if desired_state.enable_tailscale or desired_state.tailnets:
        # ADR 0036: a hosted-only posture (namespace-local node, no host
        # daemon join) still needs the tailscale phase to own the node lane.
        phases.add("tailscale")
    if "matrix" in desired_state.enabled_packs:
        phases.add("matrix")
    if "moodle" in desired_state.enabled_packs:
        phases.add("moodle")
    if "docuseal" in desired_state.enabled_packs:
        phases.add("docuseal")
    if "filex" in desired_state.enabled_packs:
        phases.add("filex")
    if "gitea" in desired_state.enabled_packs:
        phases.add("gitea")
    if "coder" in desired_state.enabled_packs:
        phases.add("coder")
    # ADR 0029: the Access phase is ALWAYS applicable — it is teardown-only
    # now, and mid-cutover boxes must be able to shed apps, policies, and the
    # OTP provider regardless of OTP emails (correction 12's widening, made
    # unconditional). Converged boxes pay nothing: the sweep sees no owned
    # rows and no stale app and returns skipped without an Access call.
    # Appended LAST in PHASE_ORDER, so widening an existing checkpoint resumes
    # exactly one phase and lands on noop after.
    phases.add("cloudflare_access")
    return tuple(phase for phase in PHASE_ORDER if phase in phases)


def validate_completed_steps(
    completed_steps: tuple[str, ...], applicable_phases: tuple[str, ...]
) -> None:
    expected_prefix = applicable_phases[: len(completed_steps)]
    if completed_steps != expected_prefix:
        msg = (
            "Applied checkpoint does not match the supported lifecycle phase order. "
            f"Expected prefix {list(expected_prefix)}, found {list(completed_steps)}."
        )
        raise StateValidationError(msg)


def validate_checkpoint_contract(
    applied_state: AppliedStateCheckpoint, applicable_phases: tuple[str, ...]
) -> None:
    if applied_state.lifecycle_checkpoint_contract_version != LIFECYCLE_CHECKPOINT_CONTRACT_VERSION:
        msg = (
            "Applied checkpoint uses lifecycle checkpoint contract version "
            f"{applied_state.lifecycle_checkpoint_contract_version}, but the current "
            f"contract version is {LIFECYCLE_CHECKPOINT_CONTRACT_VERSION}. "
            "Only empty install scaffolds can be restarted across contract versions; "
            "existing non-empty checkpoints must not be resumed or modified under the new order."
        )
        raise StateValidationError(msg)
    validate_completed_steps(applied_state.completed_steps, applicable_phases)


def classify_install_request(
    *,
    existing_raw: RawEnvInput,
    existing_desired: DesiredState,
    existing_applied: AppliedStateCheckpoint,
    requested_raw: RawEnvInput,
    requested_desired: DesiredState,
) -> LifecyclePlan:
    raw_equivalent = _normalized_install_raw_values(existing_raw) == _normalized_install_raw_values(
        requested_raw
    )
    desired_equivalent = _normalized_install_desired_values(
        existing_desired
    ) == _normalized_install_desired_values(requested_desired)
    if not raw_equivalent or not desired_equivalent:
        raise StateValidationError(
            "Existing install state does not match this install request. "
            "Use 'modify' for supported lifecycle changes."
        )
    return _classify_same_target(
        existing_applied=existing_applied,
        desired_state=requested_desired,
        raw_equivalent=raw_equivalent,
        desired_equivalent=desired_equivalent,
    )


def classify_modify_request(
    *,
    existing_raw: RawEnvInput,
    existing_desired: DesiredState,
    existing_applied: AppliedStateCheckpoint,
    existing_ledger: OwnershipLedger,
    requested_raw: RawEnvInput,
    requested_desired: DesiredState,
) -> LifecyclePlan:
    old_applicable = applicable_phases_for(existing_desired)
    validate_checkpoint_contract(existing_applied, old_applicable)
    raw_equivalent = _normalized_modify_raw_values(existing_raw) == _normalized_modify_raw_values(
        requested_raw
    )
    desired_equivalent = _normalized_modify_desired_values(
        existing_desired
    ) == _normalized_modify_desired_values(requested_desired)
    if raw_equivalent and desired_equivalent:
        return _classify_same_target(
            existing_applied=existing_applied,
            desired_state=requested_desired,
            raw_equivalent=True,
            desired_equivalent=True,
        )

    reasons: list[str] = []
    changed_keys = _changed_env_keys(existing_raw, requested_raw)
    effective_changed_keys = set(changed_keys)
    if desired_equivalent:
        effective_changed_keys -= _SUPPORTED_ENABLEMENT_KEYS
    removed_packs = set(existing_desired.enabled_packs) - set(requested_desired.enabled_packs)
    unsupported_keys = sorted(
        key
        for key in effective_changed_keys - _SUPPORTED_MODIFY_KEYS - {"STACK_NAME"}
        # ADR 0019: the collaborator roster is dynamic (one key per person),
        # so the guard matches the prefix; the coder identity lane — and the
        # standalone sync-identities verb — converge declared passwords.
        if not key.startswith(COLLABORATOR_PASSWORD_PREFIX)
        # ADR 0036: per-net tailnet keys are dynamic (one block per network).
        and not key.startswith("TAILNET_")
    )
    if existing_desired.stack_name != requested_desired.stack_name:
        reasons.append("STACK_NAME changes are unsupported in Task 11.")
    if unsupported_keys:
        reasons.append(f"Unsupported mutable env keys for Task 11: {unsupported_keys}.")

    if reasons:
        raise StateValidationError(" ".join(reasons))

    if not effective_changed_keys and desired_equivalent:
        return _classify_same_target(
            existing_applied=existing_applied,
            desired_state=requested_desired,
            raw_equivalent=raw_equivalent,
            desired_equivalent=True,
        )

    phases_to_run: set[str] = set()
    litellm_desired_projection_changed = _desired_diff_is_only_litellm_projection(
        existing_desired, requested_desired
    )
    tailscale_disable_only = (
        existing_desired.enable_tailscale and not requested_desired.enable_tailscale
    )
    if (
        effective_changed_keys & _SUPPORTED_TAILSCALE_KEYS
        or _touches_tailnets(effective_changed_keys)
    ) and (
        requested_desired.enable_tailscale
        or any(net.mode == "hosted" for net in requested_desired.tailnets)
    ):
        phases_to_run.add("tailscale")
    if effective_changed_keys & {"DOKPLOY_ADMIN_EMAIL", "DOKPLOY_ADMIN_PASSWORD"}:
        # The admin credentials are runtime inputs, not just bootstrap ones:
        # the Gitea provisioner pin rides the login and stack password, the
        # FileX lane document and adopted accounts carry them, and the Coder
        # first-user/template bake derives from them. Any enabled consumer
        # re-runs on drift so the whole stack re-converges on the new pair.
        if "gitea" in requested_desired.enabled_packs:
            phases_to_run.add("gitea")
        if "filex" in requested_desired.enabled_packs:
            phases_to_run.add("filex")
        if "coder" in requested_desired.enabled_packs:
            phases_to_run.add("coder")
    if effective_changed_keys & _SUPPORTED_AUTH_KEYS:
        phases_to_run.add("networking")
    if effective_changed_keys & _SUPPORTED_ACME_KEYS:
        # The staging/prod CA flip is the cutover pass itself: networking
        # rewrites the Traefik static posture (add/remove caServer, write/
        # remove the staging CA bundle), the coder compose re-renders to gain
        # or shed the bundle mount + SSL_CERT_FILE pin, and the Access sweep
        # rides the same pass so a tunnel-era box retires the proxy leftovers
        # while the edge is being re-pointed anyway (ADR 0029).
        phases_to_run.add("networking")
        phases_to_run.add("cloudflare_access")
        # All three OIDC-at-startup surfaces re-render on the flip: coder
        # through its SSL_CERT_FILE pin, headscale and filex through the
        # store-overlay mount (filex measured: a failed discovery fetch
        # disables SSO until restart, quietly — the login form just reverts).
        if "headscale" in requested_desired.enabled_packs:
            phases_to_run.add("headscale")
        if "filex" in requested_desired.enabled_packs:
            phases_to_run.add("filex")
        if "coder" in requested_desired.enabled_packs:
            phases_to_run.add("coder")
    # ADR 0029: the Access phase is teardown-only, so every rule that used to
    # fold it in "when Access is enabled" now folds it in unconditionally:
    # the pass either sheds owned rows/stale gates or converges to skipped
    # without a single Access API call.
    if effective_changed_keys & (_SUPPORTED_AUTH_KEYS | _SUPPORTED_ACCESS_KEYS):
        phases_to_run.add("cloudflare_access")
    if (
        (
            effective_changed_keys & _CODER_RUNTIME_ENV_KEYS
            or any(
                key.startswith(COLLABORATOR_PASSWORD_PREFIX) for key in effective_changed_keys
            )
        )
        and "coder" in requested_desired.enabled_packs
    ):
        phases_to_run.add("coder")
    if (
        effective_changed_keys & _GITEA_FEDERATED_ENV_KEYS
        and "gitea" in requested_desired.enabled_packs
    ):
        # ADR 0020 rung F: the Gitea compose carries the provider block.
        phases_to_run.add("gitea")
    if (
        effective_changed_keys & _FILEX_FEDERATED_ENV_KEYS
        and "filex" in requested_desired.enabled_packs
    ):
        # ADR 0020 rung F part 3: the FileX compose carries the provider block.
        phases_to_run.add("filex")
    if (
        effective_changed_keys & _MATRIX_FEDERATED_ENV_KEYS
        and "matrix" in requested_desired.enabled_packs
    ):
        # ADR 0020 rung F: the Synapse compose carries the env-override block.
        phases_to_run.add("matrix")
    if (
        effective_changed_keys & _HEADSCALE_FEDERATED_ENV_KEYS
        and "headscale" in requested_desired.enabled_packs
    ):
        # ADR 0020 rung F: the Headscale compose carries the override block.
        phases_to_run.add("headscale")
    if (effective_changed_keys & _LITELLM_SHARED_CONFIG_ENV_KEYS) or litellm_desired_projection_changed:
        phases_to_run.add(_LITELLM_PHASE)
        phases_to_run.update(
            _litellm_dependent_consumer_phases(effective_changed_keys, requested_desired)
        )
        if litellm_desired_projection_changed:
            phases_to_run.update(
                _litellm_dependent_consumer_phases(
                    _LITELLM_SHARED_CONFIG_ENV_KEYS,
                    requested_desired,
                )
            )
    if existing_desired.cloudflare_access_otp_emails != requested_desired.cloudflare_access_otp_emails:
        # Any drift in the (now legacy) recipient list re-runs the teardown
        # lane: on the disable path it sheds owned rows instead of stranding
        # them in the ledger; on any other change it is a cheap no-op.
        phases_to_run.add("cloudflare_access")
    if effective_changed_keys & _OUTBOUND_MAIL_ENV_KEYS:
        phases_to_run.add("shared_core")
        if "moodle" in requested_desired.enabled_packs:
            phases_to_run.add("moodle")
        if "docuseal" in requested_desired.enabled_packs:
            phases_to_run.add("docuseal")
    if (
        effective_changed_keys
        and existing_desired.shared_core.to_dict() != requested_desired.shared_core.to_dict()
    ):
        phases_to_run.add("shared_core")
    elif _model_sync_projection_drift_only(
        existing_desired.shared_core, requested_desired.shared_core
    ):
        # A wizard upgrade added or removed the model-sync sidecar projection
        # with identical env input; the idempotent shared_core phase applies
        # or prunes the sidecar service inside the existing compose app.
        phases_to_run.add("shared_core")
    elif _casdoor_projection_drift_only(
        existing_desired.shared_core, requested_desired.shared_core
    ):
        # ADR 0020: the same story for the identity provider — a box installed
        # before Casdoor became shared-core converges the service in on a
        # plain modify with zero env changes, exactly like any other
        # shared-core addition.
        phases_to_run.add("shared_core")
        # Rung F: that pass runs the seed lane, and the seed lane is what
        # writes casdoor-clients.json — the surfaces must recompose in the
        # same plan or the flip would wait for an unrelated env edit.
        phases_to_run.update(_federated_pack_phases(requested_desired))
    if effective_changed_keys & _CASDOOR_SHARED_CONFIG_ENV_KEYS:
        phases_to_run.add("shared_core")
        # ADR 0020 rung F: every key in this set re-runs shared_core, where
        # the seed lane lives — and the seed may rotate the server-won client
        # credentials (server-wins adoption) or, on a CASDOOR_ENABLED=0 opt-
        # out, strand them entirely. Either way the surfaces carrying an OIDC
        # block must recompose with it, so the federated pack phases fold
        # into the same plan (their renders read the state document fresh).
        phases_to_run.update(_federated_pack_phases(requested_desired))
        if effective_changed_keys & {"CASDOOR_ENABLED", "CASDOOR_SUBDOMAIN"}:
            # The hostname moves: networking owns the DNS record, and any
            # Access-era gate under the OLD hostname comes out on the same
            # pass (ADR 0029 teardown).
            phases_to_run.add("networking")
            phases_to_run.add("cloudflare_access")
        if effective_changed_keys & {"LITELLM_SSO_ENABLED"}:
            # A gate over the LiteLLM admin hostname, if any still exists,
            # is swept whenever the login story changes under it.
            phases_to_run.add("cloudflare_access")
    if set(removed_packs) & _LITELLM_CONSUMER_PHASES:
        phases_to_run.add("shared_core")
    phases_to_run.update(_hostname_change_phases(existing_desired, requested_desired))
    if "ROOT_DOMAIN" in effective_changed_keys:
        # A domain rotation rewrites every hostname, including the derived
        # LiteLLM admin hostname; any Access-era gate under an old hostname
        # is out of scope for the zone now and must be swept (ADR 0029).
        phases_to_run.add("cloudflare_access")
    if effective_changed_keys & _LITELLM_ADMIN_HOSTNAME_ENV_KEYS:
        # networking publishes the grey DNS record for the admin hostname,
        # shared_core re-renders the LiteLLM service that advertises it, and
        # the Access lane sweeps any gate left under the OLD admin hostname.
        phases_to_run.update({"networking", _LITELLM_PHASE, "cloudflare_access"})
    phases_to_run.update(_new_pack_phases(existing_desired, requested_desired))

    access_disable_only = bool(existing_desired.cloudflare_access_otp_emails) and not bool(
        requested_desired.cloudflare_access_otp_emails
    )
    if not phases_to_run and not tailscale_disable_only and not access_disable_only:
        raise StateValidationError(
            "Requested modify operation changes values that are not modeled as supported "
            "runtime mutations in Task 11."
        )

    applicable_phases = applicable_phases_for(requested_desired)
    completed_intersection = set(existing_applied.completed_steps) & set(applicable_phases)
    if set(applicable_phases) - completed_intersection - phases_to_run:
        # A previous lifecycle run stopped before finishing (for example a
        # failed install phase); modify must finish the unfinished tail even
        # when the requested change itself only touches other phases.
        phases_to_run.update(set(applicable_phases) - completed_intersection)
    preserved_phases = tuple(
        phase
        for phase in applicable_phases
        if phase in completed_intersection and phase not in phases_to_run
    )
    initial_completed_steps = _longest_valid_prefix(applicable_phases, set(preserved_phases))
    start_phase = next((phase for phase in applicable_phases if phase in phases_to_run), None)
    return LifecyclePlan(
        mode="modify",
        reasons=_sorted_reasons(changed_keys, phases_to_run),
        applicable_phases=applicable_phases,
        phases_to_run=tuple(phase for phase in applicable_phases if phase in phases_to_run),
        preserved_phases=preserved_phases,
        initial_completed_steps=initial_completed_steps,
        start_phase=start_phase,
        raw_equivalent=raw_equivalent,
        desired_equivalent=desired_equivalent,
    )


def force_shared_core_refresh(
    *,
    existing_applied: AppliedStateCheckpoint,
    desired_state: DesiredState,
    reason: str,
) -> LifecyclePlan:
    """Plan used by ``upgrade --litellm`` when nothing else changed.

    The image pin lives in state, so a tag bump leaves the raw env and the
    desired state byte-identical; the same-target classifier would answer
    ``noop`` and the freshly pinned image would never be rendered into the
    compose app. This plan forces one real ``shared_core`` pass, which
    re-renders compose from the pin and deploys it while every other phase
    keeps its preserved evidence.
    """

    applicable_phases = applicable_phases_for(desired_state)
    validate_checkpoint_contract(existing_applied, applicable_phases)
    return LifecyclePlan(
        mode="modify",
        reasons=(reason,),
        applicable_phases=applicable_phases,
        phases_to_run=(_LITELLM_PHASE,),
        preserved_phases=tuple(
            phase for phase in applicable_phases if phase != _LITELLM_PHASE
        ),
        initial_completed_steps=applicable_phases,
        start_phase=_LITELLM_PHASE,
        raw_equivalent=True,
        desired_equivalent=True,
    )


def force_phase_into_plan(plan: LifecyclePlan, *, phase: str, reason: str) -> LifecyclePlan:
    """Make one already-completed phase run again inside an existing plan.

    ``upgrade --litellm`` repins the shared-core image out of band, so the
    classification it triggers may be ``noop`` (nothing in the env changed) or
    a ``modify`` that never touches ``shared_core`` (some unrelated key moved).
    Both answers would leave the freshly pinned image unreached; this helper
    folds the phase into either plan shape, preserving every other phase's
    evidence.
    """

    if phase in plan.phases_to_run:
        return plan
    if phase not in plan.applicable_phases:
        return plan
    if plan.mode == "noop":
        preserved_phases = tuple(p for p in plan.applicable_phases if p != phase)
        return replace(
            plan,
            mode="modify",
            reasons=(reason,),
            phases_to_run=(phase,),
            preserved_phases=preserved_phases,
            initial_completed_steps=_longest_valid_prefix(
                plan.applicable_phases, set(preserved_phases) | {phase}
            ),
            start_phase=phase,
        )
    preserved_phases = tuple(p for p in plan.preserved_phases if p != phase)
    phases_to_run = tuple(
        sorted(
            set(plan.phases_to_run) | {phase},
            key=lambda item: plan.applicable_phases.index(item),
        )
    )
    return replace(
        plan,
        reasons=(*plan.reasons, reason),
        phases_to_run=phases_to_run,
        preserved_phases=preserved_phases,
        initial_completed_steps=_longest_valid_prefix(
            plan.applicable_phases, set(preserved_phases) | {phase}
        ),
        start_phase=next(
            (item for item in plan.applicable_phases if item in phases_to_run),
            plan.start_phase,
        ),
    )


def _classify_same_target(
    *,
    existing_applied: AppliedStateCheckpoint,
    desired_state: DesiredState,
    raw_equivalent: bool,
    desired_equivalent: bool,
) -> LifecyclePlan:
    applicable_phases = applicable_phases_for(desired_state)
    validate_checkpoint_contract(existing_applied, applicable_phases)
    if (
        existing_applied.completed_steps != applicable_phases
        and existing_applied.desired_state_fingerprint != desired_state.fingerprint()
    ):
        return LifecyclePlan(
            mode="resume",
            reasons=(
                "Existing checkpoint is incomplete and targets an older desired state; "
                "rerunning from the start conservatively.",
            ),
            applicable_phases=applicable_phases,
            phases_to_run=applicable_phases,
            preserved_phases=(),
            initial_completed_steps=(),
            start_phase=applicable_phases[0] if applicable_phases else None,
            raw_equivalent=raw_equivalent,
            desired_equivalent=desired_equivalent,
        )
    if existing_applied.completed_steps == applicable_phases:
        return LifecyclePlan(
            mode="noop",
            reasons=("Requested raw input and desired state match the persisted target.",),
            applicable_phases=applicable_phases,
            phases_to_run=(),
            preserved_phases=applicable_phases,
            initial_completed_steps=applicable_phases,
            start_phase=None,
            raw_equivalent=raw_equivalent,
            desired_equivalent=desired_equivalent,
        )
    preserved_phases = existing_applied.completed_steps
    remaining = applicable_phases[len(existing_applied.completed_steps) :]
    return LifecyclePlan(
        mode="resume",
        reasons=(
            "Existing checkpoint is incomplete; resuming from the last persisted successful "
            "phase prefix.",
        ),
        applicable_phases=applicable_phases,
        phases_to_run=remaining,
        preserved_phases=preserved_phases,
        initial_completed_steps=preserved_phases,
        start_phase=remaining[0],
        raw_equivalent=raw_equivalent,
        desired_equivalent=desired_equivalent,
    )


def _new_pack_phases(existing_desired: DesiredState, requested_desired: DesiredState) -> set[str]:
    phases: set[str] = set()
    new_packs = set(requested_desired.enabled_packs) - set(existing_desired.enabled_packs)
    if not new_packs:
        return phases
    for pack_name in sorted(new_packs):
        definition = get_pack_definition(pack_name)
        # A pack enabled through modify always runs its own lifecycle phase,
        # and any pack backed by the shared core has to re-run that phase so
        # the per-pack Postgres/Redis allocation is live-provisioned (the
        # Postgres init scripts only answer a first boot, never a data volume
        # that already exists).
        if definition.shared_core_requirements:
            phases.add("shared_core")
        phases.add(pack_name)
    if (
        "headscale" in requested_desired.selected_packs
        and "headscale" not in existing_desired.selected_packs
    ):
        phases.add("headscale")
    return phases


def _changed_env_keys(existing_raw: RawEnvInput, requested_raw: RawEnvInput) -> set[str]:
    all_keys = (set(existing_raw.values) | set(requested_raw.values)) - _IGNORED_MODIFY_RAW_ENV_KEYS
    return {
        key for key in all_keys if existing_raw.values.get(key) != requested_raw.values.get(key)
    }


def _normalized_install_raw_values(raw_env: RawEnvInput) -> dict[str, str]:
    return {
        key: value
        for key, value in raw_env.values.items()
        if key not in _IGNORED_INSTALL_RAW_ENV_KEYS
    }


def _normalized_modify_raw_values(raw_env: RawEnvInput) -> dict[str, str]:
    return {
        key: value
        for key, value in raw_env.values.items()
        if key not in _IGNORED_MODIFY_RAW_ENV_KEYS
    }


def _normalized_install_desired_values(desired_state: DesiredState) -> dict[str, object]:
    payload = desired_state.to_dict()
    payload["dokploy_api_url"] = None
    return payload


def _normalized_modify_desired_values(desired_state: DesiredState) -> dict[str, object]:
    payload = desired_state.to_dict()
    payload["dokploy_api_url"] = None
    return payload


def _longest_valid_prefix(
    applicable_phases: tuple[str, ...], valid_phases: set[str]
) -> tuple[str, ...]:
    prefix: list[str] = []
    for phase in applicable_phases:
        if phase not in valid_phases:
            break
        prefix.append(phase)
    return tuple(prefix)


def _sorted_reasons(changed_keys: set[str], phases_to_run: set[str]) -> tuple[str, ...]:
    scheduled_phases = [phase for phase in PHASE_ORDER if phase in phases_to_run]
    return (
        f"Supported modify keys changed: {sorted(changed_keys)}.",
        f"Lifecycle phases scheduled in fixed order: {scheduled_phases}.",
    )


def _model_sync_projection_drift_only(
    existing: SharedCorePlan, requested: SharedCorePlan
) -> bool:
    if existing.model_sync == requested.model_sync:
        return False
    return replace(existing, model_sync=None) == replace(requested, model_sync=None)


def _casdoor_projection_drift_only(existing: SharedCorePlan, requested: SharedCorePlan) -> bool:
    if existing.casdoor == requested.casdoor:
        return False
    return replace(existing, casdoor=None) == replace(requested, casdoor=None)


def _federated_pack_phases(desired_state: DesiredState) -> set[str]:
    """Pack phases whose compose may carry the Casdoor OIDC block (rung F).

    Only enabled packs schedule: a surface that is not installed has no
    compose to recompose, and an opted-out box's pack renders the block back
    OUT through this same scheduling (the renderers read the state document
    and the plan gate at apply time).
    """
    return set(desired_state.enabled_packs) & _FEDERATED_PACK_PHASES


def _desired_diff_is_only_litellm_projection(
    existing_desired: DesiredState, requested_desired: DesiredState
) -> bool:
    if _litellm_desired_projection(existing_desired) == _litellm_desired_projection(
        requested_desired
    ):
        return False
    existing_payload = existing_desired.to_dict()
    requested_payload = requested_desired.to_dict()
    _drop_litellm_desired_projection(existing_payload)
    _drop_litellm_desired_projection(requested_payload)
    return existing_payload == requested_payload


def _litellm_desired_projection(desired_state: DesiredState) -> tuple[str, ...] | None:
    litellm = desired_state.shared_core.litellm
    if litellm is None:
        return None
    return litellm.default_model_alias_order


def _drop_litellm_desired_projection(payload: dict[str, Any]) -> None:
    shared_core = payload.get("shared_core")
    if not isinstance(shared_core, dict):
        return
    litellm = shared_core.get("litellm")
    if isinstance(litellm, dict):
        litellm.pop("default_model_alias_order", None)


def _litellm_dependent_consumer_phases(
    changed_keys: set[str], desired_state: DesiredState
) -> set[str]:
    phases: set[str] = set()
    enabled_packs = set(desired_state.enabled_packs)
    if changed_keys & _LITELLM_SHARED_CONFIG_ENV_KEYS:
        phases.update(enabled_packs & _LITELLM_CONSUMER_PHASES)
    return phases
