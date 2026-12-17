# mypy: ignore-errors
# pyright: reportMissingImports=false

from __future__ import annotations

from typing import Any, cast

import pytest

import dokploy_wizard.lifecycle.changes as change_module
import dokploy_wizard.networking.cloudflare as cloudflare_module
import dokploy_wizard.networking.planner as networking_planner
import dokploy_wizard.state.env as env_module
from dokploy_wizard import cli
from dokploy_wizard.packs.catalog import get_mutable_pack_env_keys, get_pack_definition
from dokploy_wizard.packs.resolver import resolve_pack_selection
from dokploy_wizard.state import resolve_desired_state
from dokploy_wizard.state.models import (
    DesiredState,
    RawEnvInput,
    StateValidationError,
)

_ALWAYS_REQUIRED_KEYS = frozenset({"ROOT_DOMAIN"})
_LIVE_BOOTSTRAP_REQUIRED_KEYS = frozenset(
    {
        "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_ZONE_ID",
        "DOKPLOY_ADMIN_EMAIL",
        "DOKPLOY_ADMIN_PASSWORD",
    }
)
_ENABLED_FEATURE_REQUIRED_KEYS = frozenset({"TAILSCALE_AUTH_KEY", "TAILSCALE_HOSTNAME"})
_GENERATED_STATE_BACKED_KEYS = frozenset(
    {
        "DOKPLOY_API_KEY",
        "SEAWEEDFS_ACCESS_KEY",
        "SEAWEEDFS_SECRET_KEY",
    }
)
_DEFAULTED_KEYS = frozenset(
    {
        "AI_DEFAULT_PROVIDER",
        "AI_DEFAULT_MODEL",
        "ALLOW_LITELLM_MODELS_FOR_NEW_USERS",
        "STACK_NAME",
        "DOKPLOY_SUBDOMAIN",
        "LITELLM_ADMIN_SUBDOMAIN",
        "MATRIX_SUBDOMAIN",
        "MOODLE_SUBDOMAIN",
    }
)
_OPTIONAL_COMMENTED_KEYS = frozenset(
    {
        "DOCKER_USERNAME",
        "DOCKER_PAT",
        "ENABLE_TAILSCALE",
        "TAILSCALE_AUTH_KEY",
        "TAILSCALE_HOSTNAME",
        "LITELLM_LOCAL_BASE_URL",
        "LITELLM_LOCAL_MODEL",
        "LITELLM_LOCAL_API_KEY",
        "LITELLM_NVIDIA_API_KEY",
        "LITELLM_NVIDIA_BASE_URL",
        "LITELLM_OPENROUTER_MODELS",
        "LITELLM_ADMIN_SUBDOMAIN",
        "CLOUDFLARE_ACCESS_OTP_EMAILS",
        "ALLOWED_LITELLM_ADDITIONAL_USERS",
    }
)
_DEFAULT_AI_PROVIDER = "opencode-go"
_DEFAULT_AI_MODEL = "deepseek-v4.1-flash"


def _repo_root():
    from pathlib import Path

    return Path(__file__).resolve().parents[2]


def _install_min_env_path():
    """Use the operator's local minimal env when present, else the shipped example.

    ``.install-min.env`` is gitignored, so a clean checkout only ships
    ``.install-min.env.example`` — and that example is what a new operator actually
    copies, so it is the artifact whose shape these contract tests must pin.
    """
    root = _repo_root()
    operator_env = root / ".install-min.env"
    return operator_env if operator_env.exists() else root / ".install-min.env.example"


def _load_install_min_env_shape() -> tuple[
    frozenset[str], dict[str, tuple[bool, bool]], dict[str, str]
]:
    active_keys: set[str] = set()
    model_shape: dict[str, tuple[bool, bool]] = {}
    safe_values: dict[str, str] = {}
    safe_value_keys = {"PACKS", "AI_DEFAULT_PROVIDER", "AI_DEFAULT_MODEL"}
    for raw_line in _install_min_env_path().read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if stripped == "" or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        active_keys.add(key)
        if key in safe_value_keys:
            safe_values[key] = value.strip()
        if key == "LITELLM_OPENROUTER_MODELS":
            model_shape[key] = ("/" in value, ":" in value)
    return frozenset(active_keys), model_shape, safe_values


def _load_active_env_keys(relative_path: str) -> frozenset[str]:
    active_keys: set[str] = set()
    for raw_line in (_repo_root() / relative_path).read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if stripped == "" or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _value = stripped.split("=", 1)
        active_keys.add(key.strip())
    return frozenset(active_keys)


def _minimal_env(**overrides: str) -> RawEnvInput:
    values = {
        "ROOT_DOMAIN": "example.test",
        "PACKS": "moodle,coder",
    }
    values.update(overrides)
    return RawEnvInput(format_version=1, values=values)


def _litellm_env(**overrides: str) -> RawEnvInput:
    values = {
        "ROOT_DOMAIN": "example.com",
        "PACKS": "coder",
        "LITELLM_IMAGE": "ghcr.io/berriai/litellm",
        "LITELLM_IMAGE_TAG": "main-v1.40.14-stable",
        "LITELLM_LOCAL_BASE_URL": "http://local-model.internal:61434/v1",
        "LITELLM_LOCAL_MODEL": "unsloth-active",
        "LITELLM_LOCAL_API_KEY": "sk-no-key-required",
        "LITELLM_ADMIN_SUBDOMAIN": "litellm",
        "OPENCODE_GO_BASE_URL": "https://opencode.ai/zen/go/v1",
        "OPENCODE_GO_API_KEY": "opencode-go-upstream-key",
        "LITELLM_OPENROUTER_MODELS": (
            "openrouter/hunter-alpha=openrouter/openai/gpt-4.1-mini,"
            "openrouter/healer-alpha=openrouter/anthropic/claude-3.5-sonnet"
        ),
        "LITELLM_NVIDIA_BASE_URL": "https://integrate.api.nvidia.com/v1",
    }
    values.update(overrides)
    return RawEnvInput(format_version=1, values=values)


def test_minimal_env_contract_key_categories_are_explicit_and_secret_free() -> None:
    install_min_keys, _model_shape, _safe_values = _load_install_min_env_shape()
    categorized_keys = (
        _ALWAYS_REQUIRED_KEYS
        | _LIVE_BOOTSTRAP_REQUIRED_KEYS
        | _ENABLED_FEATURE_REQUIRED_KEYS
        | _GENERATED_STATE_BACKED_KEYS
        | _DEFAULTED_KEYS
        | _OPTIONAL_COMMENTED_KEYS
    )

    assert {"ROOT_DOMAIN", "PACKS"} <= install_min_keys
    assert {
        "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_ZONE_ID",
    } <= install_min_keys
    assert {"DOKPLOY_ADMIN_EMAIL", "DOKPLOY_ADMIN_PASSWORD"} <= install_min_keys
    assert {
        "AI_DEFAULT_PROVIDER",
        "AI_DEFAULT_MODEL",
    } <= install_min_keys
    assert _ALWAYS_REQUIRED_KEYS <= categorized_keys
    assert _GENERATED_STATE_BACKED_KEYS.isdisjoint(_LIVE_BOOTSTRAP_REQUIRED_KEYS)
    assert _DEFAULT_AI_PROVIDER == "opencode-go"
    assert _DEFAULT_AI_MODEL == "deepseek-v4.1-flash"


def test_install_min_env_safe_shape_matches_minimized_remote_proof_stack() -> None:
    install_min_keys, _model_shape, safe_values = _load_install_min_env_shape()
    active_packs = safe_values["PACKS"].split(",")
    # The minimal class-proof stack is Coder plus the shared services it needs
    # and SeaweedFS object storage, with Gitea riding that same storage layer
    # (no new service class of its own); heavier packs stay opt-in.
    required_proof_packs = ["seaweedfs", "coder", "gitea"]
    optional_proof_packs: set[str] = set()

    assert active_packs[: len(required_proof_packs)] == required_proof_packs
    assert len(active_packs) == len(set(active_packs))
    assert set(active_packs).issubset(set(required_proof_packs) | optional_proof_packs)
    assert safe_values["AI_DEFAULT_PROVIDER"] == _DEFAULT_AI_PROVIDER
    assert safe_values["AI_DEFAULT_MODEL"] == _DEFAULT_AI_MODEL
    assert _GENERATED_STATE_BACKED_KEYS.isdisjoint(install_min_keys)


def test_minimal_env_uses_packs_for_enablement_and_defaults_optional_hostnames() -> None:
    raw_env = _minimal_env(PACKS="moodle,coder")
    selection = resolve_pack_selection(raw_env.values, root_domain=raw_env.values["ROOT_DOMAIN"])
    desired_state = resolve_desired_state(raw_env)

    assert "ENABLE_MOODLE" not in raw_env.values
    assert "ENABLE_CODER" not in raw_env.values
    assert "STACK_NAME" not in raw_env.values
    assert "DOKPLOY_SUBDOMAIN" not in raw_env.values
    assert selection.selected_packs == ("coder", "moodle")
    assert desired_state.stack_name == "example-test"
    assert desired_state.shared_core.network_name == "example-test-shared"
    assert desired_state.enabled_packs == ("coder", "moodle")
    assert desired_state.enable_tailscale is False
    assert desired_state.tailscale_hostname is None
    assert desired_state.hostnames["coder"] == "coder.example.test"
    assert desired_state.hostnames["coder-wildcard"] == "*.coder.example.test"
    assert desired_state.hostnames["moodle"] == "moodle.example.test"
    assert desired_state.hostnames["dokploy"] == "dokploy.example.test"


def test_stack_name_defaults_from_root_domain_and_preserves_explicit_override() -> None:
    default_state = resolve_desired_state(_minimal_env(ROOT_DOMAIN="openmerge.me"))
    blank_state = resolve_desired_state(
        _minimal_env(ROOT_DOMAIN="openmerge.me", STACK_NAME="  ")
    )
    explicit_state = resolve_desired_state(
        _minimal_env(ROOT_DOMAIN="openmerge.me", STACK_NAME="custom-stack")
    )

    assert default_state.stack_name == "openmerge-me"
    assert blank_state.stack_name == "openmerge-me"
    assert explicit_state.stack_name == "custom-stack"
    assert default_state.shared_core.network_name == "openmerge-me-shared"
    assert default_state.shared_core.litellm is not None
    assert default_state.shared_core.litellm.service_name == "openmerge-me-shared-litellm"
    assert default_state.dokploy_url == "https://dokploy.openmerge.me"


def test_subdomain_defaults_are_optional_and_overrides_are_honored() -> None:
    default_state = resolve_desired_state(_litellm_env())
    override_state = resolve_desired_state(
        _litellm_env(
            DOKPLOY_SUBDOMAIN="control",
            CODER_SUBDOMAIN="dev",
        )
    )

    assert default_state.hostnames["dokploy"] == "dokploy.example.com"
    assert default_state.dokploy_url == "https://dokploy.example.com"
    assert default_state.hostnames["coder"] == "coder.example.com"
    assert override_state.hostnames["dokploy"] == "control.example.com"
    assert override_state.dokploy_url == "https://control.example.com"
    assert override_state.hostnames["coder"] == "dev.example.com"


def test_cloudflare_access_otp_emails_are_opt_in_and_always_honored() -> None:
    # Access also gates the LiteLLM admin hostname, so any stack can ask for it. The
    # recipient list is purely opt-in now: every shipped surface has its own
    # application login, and the wizard no longer invents a policy from the admin
    # email behind the operator's back.
    explicit = resolve_desired_state(
        _litellm_env(
            PACKS="seaweedfs,coder",
            CLOUDFLARE_ACCESS_OTP_EMAILS="owner@example.com",
        )
    )
    assert explicit.cloudflare_access_otp_emails == ("owner@example.com",)

    opted_out = resolve_desired_state(
        _litellm_env(DOKPLOY_ADMIN_EMAIL="owner@example.com")
    )
    assert opted_out.cloudflare_access_otp_emails == ()
    quiet = resolve_desired_state(
        _litellm_env(
            PACKS="seaweedfs,coder",
            DOKPLOY_ADMIN_EMAIL="owner@example.com",
            LITELLM_ADMIN_SUBDOMAIN="",
        )
    )
    assert quiet.cloudflare_access_otp_emails == ()


def test_litellm_model_access_policy_defaults_to_deny_with_normalized_allowlist() -> None:
    # Brand-new Coder users see the operator's LiteLLM models only when the
    # operator opens the flag or names their login in the allowlist (the
    # seeded admin is always exempt — that exemption is derived at apply time
    # from the admin email, not carried in the state).
    default_state = resolve_desired_state(_minimal_env())
    assert default_state.litellm_model_access_allow_new_users is False
    assert default_state.litellm_model_access_allowed_users == ()

    blank = resolve_desired_state(_minimal_env(ALLOW_LITELLM_MODELS_FOR_NEW_USERS=""))
    assert blank.litellm_model_access_allow_new_users is False

    granted = resolve_desired_state(_minimal_env(ALLOW_LITELLM_MODELS_FOR_NEW_USERS="TRUE"))
    assert granted.litellm_model_access_allow_new_users is True

    denied = resolve_desired_state(_minimal_env(ALLOW_LITELLM_MODELS_FOR_NEW_USERS="FALSE"))
    assert denied.litellm_model_access_allow_new_users is False

    with pytest.raises(StateValidationError):
        resolve_desired_state(_minimal_env(ALLOW_LITELLM_MODELS_FOR_NEW_USERS="maybe"))

    # Coder logins are lowercase by derivation, so the allowlist normalizes
    # case, trims, dedupes, and sorts: the same intent always resolves to the
    # same desired-state tuple and fingerprint.
    allowlisted = resolve_desired_state(
        _minimal_env(ALLOWED_LITELLM_ADDITIONAL_USERS=" Bob ,alice,BOB,, jo-ho ")
    )
    assert allowlisted.litellm_model_access_allowed_users == ("alice", "bob", "jo-ho")


def test_pre_policy_desired_state_docs_load_with_model_access_defaults() -> None:
    # On-box state docs predate the policy feature: the fields are optional on
    # load (flag false, empty allowlist), so a wizard upgrade never strands an
    # existing stack and the reloaded doc fingerprints identically.
    payload = resolve_desired_state(_minimal_env()).to_dict()
    del payload["litellm_model_access_allow_new_users"]
    del payload["litellm_model_access_allowed_users"]

    legacy = DesiredState.from_dict(payload)

    assert legacy.litellm_model_access_allow_new_users is False
    assert legacy.litellm_model_access_allowed_users == ()
    assert legacy.fingerprint() == resolve_desired_state(_minimal_env()).fingerprint()


def test_public_examples_do_not_make_default_subdomains_active_inputs() -> None:
    for relative_path in (".install.env.example", ".install-min.env.example"):
        active_keys = _load_active_env_keys(relative_path)
        assert "STACK_NAME" not in active_keys
        assert "DOKPLOY_SUBDOMAIN" not in active_keys
        assert "CODER_SUBDOMAIN" not in active_keys
        assert "CODER_WILDCARD_SUBDOMAIN" not in active_keys


def test_omitted_optional_integrations_pass_when_features_are_disabled_or_unconfigured() -> None:
    raw_env = _minimal_env(PACKS="moodle,coder")
    desired_state = resolve_desired_state(raw_env)

    assert cli._docker_hub_credentials_from_env(raw_env) is None
    assert desired_state.enable_tailscale is False
    assert desired_state.tailscale_tags == ()
    assert desired_state.tailscale_subnet_routes == ()
    assert "docuseal" not in desired_state.enabled_packs
    assert "LITELLM_LOCAL_BASE_URL" not in raw_env.values
    assert "LITELLM_NVIDIA_API_KEY" not in raw_env.values
    assert _OPTIONAL_COMMENTED_KEYS.isdisjoint(raw_env.values)


@pytest.mark.parametrize("key", sorted(_ALWAYS_REQUIRED_KEYS))
def test_missing_always_required_keys_fail_with_clear_messages(key: str) -> None:
    raw_env = _minimal_env()
    values = dict(raw_env.values)
    values.pop(key)

    with pytest.raises(StateValidationError, match=rf"Missing required env key '{key}'"):
        resolve_desired_state(RawEnvInput(format_version=1, values=values))


def test_missing_cloudflare_api_token_fails_before_live_api_calls() -> None:
    raw_env = _minimal_env(CLOUDFLARE_ACCOUNT_ID="account-id", CLOUDFLARE_ZONE_ID="zone-id")

    with pytest.raises(
        StateValidationError,
        match="Missing required env key 'CLOUDFLARE_API_TOKEN'",
    ):
        cloudflare_module.CloudflareApiBackend(raw_env)


def test_missing_cloudflare_account_id_resolves_from_the_zone_payload() -> None:
    """ADR 0029 hygiene (box-measured 2026-12-15): the account id is no longer
    a required key — it rides inside the zone payload the planner can fetch
    with the zone-scoped token alone."""

    class ZoneAccountBackend:
        def resolve_account_id_for_zone(self, zone_id: str) -> str:
            assert zone_id == "zone-id"
            return "account-derived"

    raw_env = _minimal_env(CLOUDFLARE_API_TOKEN="cf-token", CLOUDFLARE_ZONE_ID="zone-id")

    credentials = networking_planner._resolve_credentials(
        raw_env,
        resolve_desired_state(_minimal_env()),
        backend=cast(Any, ZoneAccountBackend()),
    )
    assert credentials.account_id == "account-derived"
    assert credentials.zone_id == "zone-id"


def test_missing_cloudflare_zone_id_requires_resolvable_root_domain() -> None:
    class NoZoneBackend:
        def resolve_zone_id(self, account_id: str, root_domain: str) -> None:
            assert account_id == "account-id"
            assert root_domain == "example.test"
            return None

    raw_env = _minimal_env(CLOUDFLARE_ACCOUNT_ID="account-id", CLOUDFLARE_API_TOKEN="cf-token")

    with pytest.raises(
        cloudflare_module.CloudflareError,
        match="Cloudflare could not find a matching zone for the root domain",
    ):
        networking_planner._resolve_credentials(
            raw_env,
            resolve_desired_state(_minimal_env()),
            backend=cast(Any, NoZoneBackend()),
        )


def test_missing_dokploy_admin_auth_fails_for_real_bootstrap(tmp_path) -> None:
    raw_env = _minimal_env()

    with pytest.raises(StateValidationError, match="Dokploy admin email/password are required"):
        cli._ensure_dokploy_api_auth(
            env_file=tmp_path / "install.env",
            raw_env=raw_env,
            desired_state=resolve_desired_state(raw_env),
            bootstrap_backend=cast(Any, object()),
            dry_run=False,
            require_real_dokploy_auth=True,
        )


def test_generated_state_backed_pack_secrets_are_not_operator_required() -> None:
    desired_state = resolve_desired_state(_minimal_env(PACKS="seaweedfs"))

    assert desired_state.seaweedfs_access_key is None
    assert desired_state.seaweedfs_secret_key is None


def test_dokploy_admin_password_is_required_when_email_is_set_for_real_bootstrap(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    class RefreshedApiKey:
        api_key = "generated-api-key"

    monkeypatch.setattr(cli, "reconcile_dokploy", lambda **_kwargs: None)
    monkeypatch.setattr(
        cli,
        "_refresh_local_dokploy_api_key",
        lambda **_kwargs: RefreshedApiKey(),
    )
    raw_env = _minimal_env(DOKPLOY_ADMIN_EMAIL="admin@example.test")

    with pytest.raises(StateValidationError, match="DOKPLOY_ADMIN_PASSWORD"):
        cli._ensure_dokploy_api_auth(
            env_file=tmp_path / "install.env",
            raw_env=raw_env,
            desired_state=resolve_desired_state(raw_env),
            bootstrap_backend=cast(Any, object()),
            dry_run=False,
            require_real_dokploy_auth=True,
        )


def test_litellm_canonical_env_validates_without_direct_consumer_provider_keys() -> None:
    desired_state = resolve_desired_state(
        _litellm_env(
            AI_DEFAULT_API_KEY="",
            AI_DEFAULT_BASE_URL="",
        )
    )

    assert "coder" in desired_state.enabled_packs


def test_coder_can_be_enabled_by_packs_without_duplicate_flag() -> None:
    raw_env = _litellm_env()
    desired_state = resolve_desired_state(raw_env)

    assert raw_env.values["PACKS"] == "coder"
    assert "ENABLE_CODER" not in raw_env.values
    assert "CODER_SUBDOMAIN" not in raw_env.values
    assert desired_state.selected_packs == ("coder",)
    assert desired_state.enabled_packs == ("coder",)
    assert desired_state.hostnames["coder"] == "coder.example.com"
    assert desired_state.hostnames["coder-wildcard"] == "*.coder.example.com"


def test_litellm_canonical_env_rejects_missing_local_endpoint_with_actionable_error() -> None:
    with pytest.raises(StateValidationError, match="LITELLM_LOCAL_BASE_URL"):
        resolve_desired_state(
            _litellm_env(
                AI_DEFAULT_API_KEY="",
                AI_DEFAULT_BASE_URL="",
                LITELLM_LOCAL_BASE_URL="",
                OPENCODE_GO_API_KEY="",
                OPENCODE_GO_BASE_URL="",
            )
        )


def test_local_base_url_alone_is_a_complete_local_lane() -> None:
    # Autosync discovers whatever the endpoint serves; MODEL and KEY are only
    # needed for the static pinned alias, so URL-only must validate clean.
    raw_env = _litellm_env(
        LITELLM_LOCAL_BASE_URL="http://deskbox.ts.net:30000/v1",
        LITELLM_LOCAL_MODEL="",
        LITELLM_LOCAL_API_KEY="",
    )

    assert "coder" in resolve_desired_state(raw_env).enabled_packs


def test_local_static_alias_requires_its_key_but_key_needs_no_model() -> None:
    with pytest.raises(StateValidationError, match="LITELLM_LOCAL_API_KEY"):
        resolve_desired_state(
            _litellm_env(
                LITELLM_LOCAL_BASE_URL="http://deskbox.ts.net:30000/v1",
                LITELLM_LOCAL_MODEL="unsloth-active",
                LITELLM_LOCAL_API_KEY="",
            )
        )

    keyless_of_model = _litellm_env(
        LITELLM_LOCAL_BASE_URL="http://deskbox.ts.net:30000/v1",
        LITELLM_LOCAL_MODEL="",
        LITELLM_LOCAL_API_KEY="sk-no-key-required",
    )
    assert "coder" in resolve_desired_state(keyless_of_model).enabled_packs


def test_ai_default_provider_and_model_resolve_local_alias_but_requires_local_base_url() -> None:
    raw_env = _litellm_env(
        AI_DEFAULT_API_KEY="",
        AI_DEFAULT_BASE_URL="",
        LITELLM_LOCAL_BASE_URL="",
        AI_DEFAULT_PROVIDER="local-model.internal",
        AI_DEFAULT_MODEL="unsloth-active",
    )

    assert env_module.resolve_ai_default_model_ref(raw_env.values) == (
        "local-model.internal/unsloth-active"
    )
    with pytest.raises(StateValidationError, match="LITELLM_LOCAL_BASE_URL"):
        resolve_desired_state(raw_env)


def test_ai_default_provider_and_model_resolve_opencode_alias() -> None:
    raw_env = _litellm_env(
        AI_DEFAULT_API_KEY="",
        AI_DEFAULT_BASE_URL="",
        LITELLM_LOCAL_BASE_URL="",
        LITELLM_LOCAL_MODEL="",
        LITELLM_LOCAL_API_KEY="",
        AI_DEFAULT_PROVIDER="opencode",
        AI_DEFAULT_MODEL="minimax/minimax-m2.5:free",
    )

    assert env_module.resolve_ai_default_model_ref(raw_env.values) == (
        "opencode-go/minimax/minimax-m2.5:free"
    )
    assert "coder" in resolve_desired_state(raw_env).enabled_packs


def test_litellm_openrouter_models_accept_raw_openrouter_model_ids() -> None:
    raw_env = _litellm_env(
        AI_DEFAULT_API_KEY="",
        AI_DEFAULT_BASE_URL="",
        LITELLM_LOCAL_BASE_URL="",
        LITELLM_LOCAL_MODEL="",
        LITELLM_LOCAL_API_KEY="",
        LITELLM_OPENROUTER_API_KEY="SECRET_TEST_OPENROUTER_PROVIDER_KEY",
        AI_DEFAULT_PROVIDER="openrouter",
        AI_DEFAULT_MODEL="openai/gpt-4.1-mini",
        LITELLM_OPENROUTER_MODELS=(
            "openrouter/openai/gpt-4.1-mini,"
            "openrouter/anthropic/claude-3.5-sonnet"
        ),
    )

    assert env_module.parse_litellm_openrouter_models(raw_env.values) == (
        (
            "openrouter/openai/gpt-4.1-mini",
            "openrouter/openai/gpt-4.1-mini",
        ),
        (
            "openrouter/anthropic/claude-3.5-sonnet",
            "openrouter/anthropic/claude-3.5-sonnet",
        ),
    )
    assert "coder" in resolve_desired_state(raw_env).enabled_packs


def test_litellm_nvidia_models_accept_user_style_raw_model_ids() -> None:
    raw_env = _litellm_env(
        AI_DEFAULT_API_KEY="",
        AI_DEFAULT_BASE_URL="",
        LITELLM_LOCAL_BASE_URL="",
        LITELLM_LOCAL_MODEL="",
        LITELLM_LOCAL_API_KEY="",
        LITELLM_NVIDIA_API_KEY="fake-nvidia-key",
        LITELLM_NVIDIA_BASE_URL="https://integrate.api.nvidia.example.com/v1",
        LITELLM_NVIDIA_MODELS=(
            "moonshotai/kimi-k2.6,"
            "deepseek-ai/deepseek-v4.1-flash,"
            "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"
        ),
        AI_DEFAULT_PROVIDER="nvidia",
        AI_DEFAULT_MODEL="moonshotai/kimi-k2.6",
    )

    assert env_module.parse_litellm_nvidia_models(raw_env.values) == (
        ("nvidia/moonshotai/kimi-k2.6", "nvidia/moonshotai/kimi-k2.6"),
        (
            "nvidia/deepseek-ai/deepseek-v4.1-flash",
            "nvidia/deepseek-ai/deepseek-v4.1-flash",
        ),
        (
            "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
            "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
        ),
    )
    assert "coder" in resolve_desired_state(raw_env).enabled_packs


def test_litellm_nvidia_env_is_valid_without_manual_model_list() -> None:
    raw_env = _litellm_env(
        AI_DEFAULT_API_KEY="",
        AI_DEFAULT_BASE_URL="",
        LITELLM_LOCAL_BASE_URL="",
        LITELLM_LOCAL_MODEL="",
        LITELLM_LOCAL_API_KEY="",
        LITELLM_NVIDIA_API_KEY="fake-nvidia-key",
        LITELLM_NVIDIA_BASE_URL="https://integrate.api.nvidia.example.com/v1",
        LITELLM_NVIDIA_MODELS="",
        AI_DEFAULT_PROVIDER="nvidia",
        AI_DEFAULT_MODEL="moonshotai/kimi-k2.6",
    )

    assert env_module.parse_litellm_nvidia_models(raw_env.values) == ()
    assert "coder" in resolve_desired_state(raw_env).enabled_packs


def test_litellm_nvidia_routing_without_base_url_raises() -> None:
    with pytest.raises(StateValidationError, match="LITELLM_NVIDIA_BASE_URL"):
        resolve_desired_state(
            _litellm_env(
                LITELLM_NVIDIA_API_KEY="fake-nvidia-key",
                LITELLM_NVIDIA_BASE_URL="",
                LITELLM_NVIDIA_MODELS="",
            )
        )


def test_ai_default_provider_requires_model_name() -> None:
    with pytest.raises(StateValidationError, match="AI_DEFAULT_MODEL"):
        resolve_desired_state(
            _litellm_env(
                AI_DEFAULT_API_KEY="",
                AI_DEFAULT_BASE_URL="",
                LITELLM_LOCAL_BASE_URL="",
                AI_DEFAULT_PROVIDER="opencode",
                AI_DEFAULT_MODEL="",
            )
        )


def test_ai_default_model_requires_provider_name() -> None:
    with pytest.raises(StateValidationError, match="AI_DEFAULT_PROVIDER"):
        resolve_desired_state(
            _litellm_env(
                AI_DEFAULT_API_KEY="",
                AI_DEFAULT_BASE_URL="",
                LITELLM_LOCAL_BASE_URL="",
                AI_DEFAULT_PROVIDER="",
                AI_DEFAULT_MODEL="unsloth-active",
            )
        )


def test_new_ai_contract_keys_are_mutable_and_sensitive() -> None:
    raw_env = RawEnvInput(
        format_version=1,
        values={
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "AI_DEFAULT_PROVIDER": "opencode",
            "AI_DEFAULT_MODEL": "minimax/minimax-m2.5:free",
            "LITELLM_OPENROUTER_API_KEY": "should-not-leak-openrouter",
            "LITELLM_OPENCODE_GO_API_KEY": "should-not-leak-opencode",
        },
    )

    redacted = cli._redacted_raw_env_input(raw_env)

    assert redacted.values["LITELLM_OPENROUTER_API_KEY"] == "<redacted>"
    assert redacted.values["LITELLM_OPENCODE_GO_API_KEY"] == "<redacted>"
    assert "AI_DEFAULT_PROVIDER" in get_pack_definition("coder").mutable_env_keys
    assert "AI_DEFAULT_MODEL" in get_pack_definition("coder").mutable_env_keys
    assert {
        "AI_DEFAULT_PROVIDER",
        "AI_DEFAULT_MODEL",
        "LITELLM_OPENROUTER_API_KEY",
        "LITELLM_OPENCODE_GO_API_KEY",
    } <= set(get_mutable_pack_env_keys())
    assert {
        "AI_DEFAULT_PROVIDER",
        "AI_DEFAULT_MODEL",
        "LITELLM_OPENROUTER_API_KEY",
        "LITELLM_OPENCODE_GO_API_KEY",
    } <= change_module._SUPPORTED_MODIFY_KEYS
    assert {
        "AI_DEFAULT_PROVIDER",
        "AI_DEFAULT_MODEL",
        "LITELLM_OPENROUTER_API_KEY",
        "LITELLM_OPENCODE_GO_API_KEY",
    } <= change_module._LITELLM_SHARED_CONFIG_ENV_KEYS
    assert change_module._LITELLM_CONSUMER_PHASES == {"coder"}


def test_docs_document_litellm_core_gateway_contract() -> None:
    # ADR 0031: the gateway contract is documented across the README (the
    # one-line pitch + lifecycle note), docs/deployment.md (env seeding), and
    # docs/litellm-gateway.md (the deep dive). The trio must carry it.
    readme = (_repo_root() / "README.md").read_text(encoding="utf-8")
    combined = readme + (_repo_root() / "docs/deployment.md").read_text(encoding="utf-8") + (
        _repo_root() / "docs/litellm-gateway.md"
    ).read_text(encoding="utf-8")

    assert "LiteLLM" in readme
    assert "always installed" in combined or "core infrastructure" in combined
    assert "optional" not in readme.lower().split("liteLLM")[0].split("litellm")[0][-200:].lower()
    assert ".install.env" in combined
    assert "flat" in combined.lower()
    assert "local/unsloth-active" in combined
    assert "OpenCode Go" in combined or "opencode" in combined.lower()
    assert "wildcard" in combined.lower()
    assert "explicit" in combined.lower() and "OpenRouter" in combined
    assert "virtual key" in combined.lower()
    assert "generated" in combined.lower()
    assert "stable" in combined.lower()
    assert "state" in combined.lower()
    assert "not written back" in combined.lower() or "not written" in combined.lower()
    assert "litellm." in combined
    assert "401" in combined
    assert "302" in combined and "403" in combined
    assert "docker run --rm --network" in combined
    assert "tailscale ssh" in combined
    assert "migration" in combined.lower() or "migrating" in combined.lower()
    assert "direct provider" in combined.lower() or "upstream" in combined.lower()
    assert "pytest" in readme
    assert "ruff" in readme
    assert "sk-" + "or-v1-" not in combined
    assert "sk-" + "ant-" not in combined
    assert "nv" + "api-" not in combined


def test_resolve_coder_image_ref_defaults_overrides_and_blanks() -> None:
    # ADR 0020 front-door addendum, correction 4: the coder pack shipped
    # `:latest`; the resolver pins and stays blank-tolerant like every other
    # key (blank and unset mean the same default).
    from dokploy_wizard.state.env import resolve_coder_image_ref

    assert resolve_coder_image_ref({}) == "ghcr.io/coder/coder:v2.40.1"
    assert resolve_coder_image_ref({"CODER_IMAGE_TAG": "v2.41.0"}) == (
        "ghcr.io/coder/coder:v2.41.0"
    )
    assert resolve_coder_image_ref({"CODER_IMAGE": "registry.local/coder"}) == (
        "registry.local/coder:v2.40.1"
    )
    assert (
        resolve_coder_image_ref({"CODER_IMAGE": "", "CODER_IMAGE_TAG": "   "})
        == "ghcr.io/coder/coder:v2.40.1"
    )
    # Tag spellings ride verbatim, digests included.
    assert resolve_coder_image_ref({"CODER_IMAGE_TAG": "sha256:88ccd18"}) == (
        "ghcr.io/coder/coder:sha256:88ccd18"
    )
