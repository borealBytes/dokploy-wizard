"""Explicit pack environment metadata for compose env planning."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from dokploy_wizard.packs.catalog import iter_pack_catalog

if TYPE_CHECKING:
    from dokploy_wizard.dokploy.env_spec import DokployEnvSpec


@dataclass(frozen=True)
class PackEnvMetadata:
    """Classification and placeholder policy for one pack-owned env key."""

    pack_name: str
    env_key: str
    sensitive: bool
    required: bool
    shared: bool
    source: str
    owner: str
    target_service_suffixes: tuple[str, ...]
    canonical_placeholder_name: str

    def target_services_for_stack(self, stack_name: str) -> tuple[str, ...]:
        return tuple(f"{stack_name}-{suffix}" for suffix in self.target_service_suffixes)

    @property
    def required_placeholder(self) -> str | None:
        if not self.required:
            return None
        return _required_placeholder(self.canonical_placeholder_name)


class PackEnvMetadataError(ValueError):
    """Raised when pack env metadata is incomplete or colliding."""


_SENSITIVE_ENV_KEYS = frozenset(
    {
        "AI_DEFAULT_API_KEY",
        "LITELLM_OPENCODE_GO_API_KEY",
        "LITELLM_OPENROUTER_API_KEY",
        "LITELLM_NVIDIA_API_KEY",
        "OPENCODE_GO_API_KEY",
        # ADR 0020 rung F: the Casdoor-issued client pairs. The client ID is
        # carried through the placeholder channel too — the pair is what the
        # seed lane rotates together, and the compose text is a public
        # artifact (rung C eviction doctrine).
        "CODER_OIDC_CLIENT_ID",
        "CODER_OIDC_CLIENT_SECRET",
        "GITEA__openid-connect__casdoor__CLIENT_ID",
        "GITEA__openid-connect__casdoor__CLIENT_SECRET",
        "FILEX_OIDC_CLIENT_ID",
        "FILEX_OIDC_CLIENT_SECRET",
        # ADR 0020 rung F (matrix + headscale join the door).
        "SYNAPSE_OIDC_PROVIDERS_CASDOOR_CLIENT_ID",
        "SYNAPSE_OIDC_PROVIDERS_CASDOOR_CLIENT_SECRET",
        "HEADSCALE_OIDC_CLIENT_ID",
        "HEADSCALE_OIDC_CLIENT_SECRET",
    }
)
_REQUIRED_ENV_KEYS: frozenset[str] = frozenset()
_SHARED_AI_ENV_KEYS = frozenset(
    {
        "AI_DEFAULT_API_KEY",
        "AI_DEFAULT_BASE_URL",
        "AI_DEFAULT_MODEL",
        "AI_DEFAULT_MODEL_PATTERN",
        "AI_DEFAULT_PROVIDER",
    }
)
_SHARED_LITELLM_ENV_KEYS = frozenset(
    {
        "LITELLM_OPENCODE_GO_API_KEY",
        "LITELLM_OPENROUTER_API_KEY",
        "LITELLM_OPENROUTER_MODELS",
        "LITELLM_NVIDIA_API_KEY",
        "LITELLM_NVIDIA_BASE_URL",
        "LITELLM_NVIDIA_MODELS",
        "NVIDIA_BASE_URL",
    }
)
_SHARED_MAIL_ENV_KEYS = frozenset({"OUTBOUND_SMTP_FROM_ADDRESS", "OUTBOUND_SMTP_HOSTNAME"})

_MAIL_KEYS = ("OUTBOUND_SMTP_HOSTNAME", "OUTBOUND_SMTP_FROM_ADDRESS")
_CODER_KEYS = (
    "HERMES_INFERENCE_PROVIDER",
    "HERMES_MODEL",
    "HERMES_DESKTOP_CHANNEL",
    # ADR 0020 front-door addendum, correction 4: the coder image used to
    # render :latest; a box redeploy silently moved 2.39.4 -> 2.40.1. Pinned
    # now, with both halves operator-overridable (blank = default).
    "CODER_IMAGE",
    "CODER_IMAGE_TAG",
    "AI_DEFAULT_API_KEY",
    "AI_DEFAULT_BASE_URL",
    "AI_DEFAULT_PROVIDER",
    "AI_DEFAULT_MODEL",
    "AI_DEFAULT_MODEL_PATTERN",
    "LITELLM_OPENCODE_GO_API_KEY",
    "LITELLM_OPENROUTER_API_KEY",
    "LITELLM_OPENROUTER_MODELS",
    "LITELLM_NVIDIA_API_KEY",
    "LITELLM_NVIDIA_BASE_URL",
    "LITELLM_NVIDIA_MODELS",
    "NVIDIA_BASE_URL",
    "OPENCODE_GO_API_KEY",
    "OPENCODE_GO_BASE_URL",
)

# ADR 0020 rung F — the Casdoor-seeded OIDC keys. These literals mirror the
# constants in casdoor/clients.py; they are NOT imported because this module
# sits in core/planner's import tail and casdoor/clients reaches the state
# package, which imports the planner back (the same doctrine as the planner's
# deferred shared-core import). A contract test (tests/unit/
# test_casdoor_clients.py) pins the literals to the constants.
_CASDOOR_SEEDED_SOURCE = "casdoor-seed"
_CODER_OIDC_KEYS = (
    "CODER_OIDC_ISSUER_URL",
    "CODER_OIDC_EMAIL_DOMAIN",
    "CODER_OIDC_CLIENT_ID",
    "CODER_OIDC_CLIENT_SECRET",
    "CODER_OIDC_SCOPES",
    "CODER_OIDC_SIGN_IN_TEXT",
    # ADR 0020 front-door addendum (literals pinned by the contract test).
    "CODER_DISABLE_PASSWORD_AUTH",
    "CODER_OIDC_IGNORE_EMAIL_VERIFIED",
    # 2.40's built-in default GitHub provider: the login-button half renders
    # false under the door; the ExternalAuth half's env spelling is unusable
    # at the pin (upstream #32721 crash) and is deliberately not rendered.
    "CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE",
)
_GITEA_OIDC_KEYS = (
    "GITEA__openid-connect__casdoor__ENDPOINT",
    "GITEA__openid-connect__casdoor__CLIENT_ID",
    "GITEA__openid-connect__casdoor__CLIENT_SECRET",
    "GITEA__openid-connect__casdoor__SCOPES",
    "GITEA__openid-connect__casdoor__USERNAME",
    "GITEA__openid-connect__casdoor__EMAIL",
    "GITEA__openid-connect__casdoor__LINK_EXISTING_USER_BY_EMAIL",
    "GITEA__openid-connect__casdoor__AUTO_PROVISION",
    "GITEA__openid-connect__casdoor__BUTTON_TEXT",
    # ADR 0020 front-door addendum: the REAL [service] keys (env-to-ini
    # section names without hyphens, so they actually materialize).
    "GITEA__service__ENABLE_PASSWORD_SIGNIN_FORM",
    "GITEA__service__ENABLE_PASSKEY_AUTHENTICATION",
)
_FILEX_OIDC_KEYS = (
    "FILEX_AUTH_DRIVERS",
    "FILEX_OIDC_ISSUER",
    "FILEX_OIDC_CLIENT_ID",
    "FILEX_OIDC_CLIENT_SECRET",
    "FILEX_OIDC_REDIRECT_URL",
    "FILEX_OIDC_TRUST_EMAIL",
    "FILEX_OIDC_LOGOUT",
    # ADR 0020 front-door addendum: the login-page bounce.
    "FILEX_OIDC_AUTO_REDIRECT",
)
# The env-to-ini keys carry a hyphen (`openid-connect`), which is not a valid
# compose interpolation name, so the secret pair rides neutral payload names —
# the same names dokploy/gitea.py's renderer emits and the env payload ships.
_GITEA_OIDC_PLACEHOLDER_NAMES = {
    "GITEA__openid-connect__casdoor__CLIENT_ID": "GITEA_CASDOOR_CLIENT_ID",
    "GITEA__openid-connect__casdoor__CLIENT_SECRET": "GITEA_CASDOOR_CLIENT_SECRET",
}
# ADR 0020 rung F (matrix + headscale join the door): the Synapse env-override
# block (dotted yaml paths ride the docs' double-underscore env spelling) and
# the Headscale HEADSCALE_ config-override block. The client pairs ride
# neutral payload names — the same names dokploy/casdoor_env.py emits.
_MATRIX_OIDC_KEYS = (
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_ISSUER",
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_CLIENT_ID",
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_CLIENT_SECRET",
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_AUTHORIZE_URL",
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_TOKEN_URL",
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_USERINFO_API_URI",
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_SCOPES",
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_CLAIMS__USER_ID",
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_MAP_CLAIMS__EMAIL",
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_BYPASS_CONFIRMATION",
    "SYNAPSE_ENABLE_OIDC_LOGIN",
    "SYNAPSE_DISABLE_PASSWORD_LOGIN",
)
_MATRIX_OIDC_PLACEHOLDER_NAMES = {
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_CLIENT_ID": "MATRIX_CASDOOR_CLIENT_ID",
    "SYNAPSE_OIDC_PROVIDERS_CASDOOR_CLIENT_SECRET": "MATRIX_CASDOOR_CLIENT_SECRET",
}
_HEADSCALE_OIDC_KEYS = (
    "HEADSCALE_OIDC_ISSUER",
    "HEADSCALE_OIDC_PUBLIC_URL",
    "HEADSCALE_OIDC_CLIENT_ID",
    "HEADSCALE_OIDC_CLIENT_SECRET",
    "HEADSCALE_OIDC_SCOPES",
    "HEADSCALE_OIDC_MAP_USERS_CLAIMS_CLAIM",
    "HEADSCALE_OIDC_MAP_USERS_FROM_ID_TOKEN",
    "HEADSCALE_OIDC_EXCEPT_ATTRS",
    "HEADSCALE_DISABLE_REGULAR_USER_ACCESS",
)
_HEADSCALE_OIDC_PLACEHOLDER_NAMES = {
    "HEADSCALE_OIDC_CLIENT_ID": "HEADSCALE_CASDOOR_CLIENT_ID",
    "HEADSCALE_OIDC_CLIENT_SECRET": "HEADSCALE_CASDOOR_CLIENT_SECRET",
}


def iter_pack_env_metadata(pack_name: str | None = None) -> tuple[PackEnvMetadata, ...]:
    if pack_name is None:
        return _PACK_ENV_METADATA
    return tuple(metadata for metadata in _PACK_ENV_METADATA if metadata.pack_name == pack_name)


def get_pack_env_metadata(pack_name: str, env_key: str) -> PackEnvMetadata:
    for metadata in _PACK_ENV_METADATA:
        if metadata.pack_name == pack_name and metadata.env_key == env_key:
            return metadata
    raise KeyError(f"No env metadata for pack '{pack_name}' key '{env_key}'.")


def validate_pack_env_metadata(
    metadata_entries: Iterable[PackEnvMetadata] | None = None,
) -> None:
    metadata = tuple(_PACK_ENV_METADATA if metadata_entries is None else metadata_entries)
    catalog_keys = {
        (pack.name, key) for pack in iter_pack_catalog() for key in pack.mutable_env_keys
    }
    metadata_keys = {(entry.pack_name, entry.env_key) for entry in metadata}
    missing = sorted(catalog_keys - metadata_keys)
    extra = sorted(metadata_keys - catalog_keys)
    if missing or extra:
        raise PackEnvMetadataError(
            "Pack env metadata must exactly cover mutable env keys; "
            f"missing={missing} extra={extra}."
        )

    by_placeholder: dict[str, list[PackEnvMetadata]] = {}
    for entry in metadata:
        by_placeholder.setdefault(entry.canonical_placeholder_name, []).append(entry)

    collisions = []
    for placeholder_name, entries in sorted(by_placeholder.items()):
        if len(entries) <= 1 or all(entry.shared for entry in entries):
            continue
        owners = sorted({entry.owner for entry in entries})
        keys = sorted({entry.env_key for entry in entries})
        collisions.append(f"{placeholder_name} owners={owners} keys={keys}")
    if collisions:
        raise PackEnvMetadataError(
            "Non-shared pack env placeholder collision(s): " + "; ".join(collisions)
        )


def build_pack_env_specs(
    *,
    stack_name: str,
    enabled_packs: tuple[str, ...],
    values: Mapping[str, str],
) -> tuple[DokployEnvSpec, ...]:
    """Build least-privilege env specs from explicit pack metadata and present values."""

    from dokploy_wizard.dokploy.env_spec import DokployEnvSpec

    validate_pack_env_metadata()
    specs_by_name: dict[str, DokployEnvSpec] = {}
    for metadata in _metadata_for_enabled_packs(enabled_packs):
        raw_value = values.get(metadata.env_key, "")
        value = raw_value if raw_value.strip() != "" else _default_value_for_key(metadata.env_key)
        if value is None:
            continue
        spec = _metadata_to_env_spec(metadata, stack_name=stack_name, value=value)
        existing = specs_by_name.get(spec.name)
        if existing is None:
            specs_by_name[spec.name] = spec
            continue
        if not metadata.shared:
            raise PackEnvMetadataError(
                "Non-shared env spec collision for "
                f"key '{metadata.env_key}' owner '{metadata.owner}' placeholder '{spec.name}'."
            )
        if existing.value != spec.value or existing.sensitive != spec.sensitive:
            raise PackEnvMetadataError(
                "Shared env spec collision for "
                f"placeholder '{spec.name}' owners '{existing.owner}' and '{metadata.owner}'."
            )
        specs_by_name[spec.name] = DokployEnvSpec(
            variable=existing.variable,
            owner=existing.owner,
            target_services=tuple(
                dict.fromkeys((*existing.target_services, *spec.target_services))
            ),
            placeholder=existing.placeholder,
            required=existing.required,
            dokploy_scope=existing.dokploy_scope,
            ownership_marker=existing.ownership_marker,
            redacted_fingerprint=existing.redacted_fingerprint,
        )
    return tuple(specs_by_name[name] for name in sorted(specs_by_name))


def _metadata_for_enabled_packs(enabled_packs: tuple[str, ...]) -> tuple[PackEnvMetadata, ...]:
    enabled = set(enabled_packs)
    return tuple(metadata for metadata in _PACK_ENV_METADATA if metadata.pack_name in enabled)


def _default_value_for_key(key: str) -> str | None:
    return None


def _metadata_to_env_spec(
    metadata: PackEnvMetadata, *, stack_name: str, value: str
) -> DokployEnvSpec:
    from dokploy_wizard.dokploy.env_spec import DokployEnvSpec, DokployEnvVar

    return DokployEnvSpec(
        variable=DokployEnvVar(
            name=metadata.canonical_placeholder_name,
            value=value,
            sensitive=metadata.sensitive,
            source=metadata.source,
        ),
        owner=metadata.owner,
        target_services=metadata.target_services_for_stack(stack_name),
        placeholder=metadata.required_placeholder,
        required=metadata.required,
    )


def _pack_entries(
    pack_name: str,
    keys: tuple[str, ...],
    *,
    owner: str,
    target_service_suffixes: tuple[str, ...],
    shared_keys: frozenset[str] = frozenset(),
    source: str = "operator-input",
) -> tuple[PackEnvMetadata, ...]:
    return tuple(
        _pack_entry(
            pack_name,
            key,
            owner=owner,
            target_service_suffixes=_target_suffixes_for_key(
                key, default_suffixes=target_service_suffixes
            ),
            shared=key in shared_keys or key in _SHARED_LITELLM_ENV_KEYS,
            source=_source_for_key(key, default_source=source),
        )
        for key in keys
    )


def _pack_entry(
    pack_name: str,
    key: str,
    *,
    owner: str,
    target_service_suffixes: tuple[str, ...],
    shared: bool,
    source: str,
) -> PackEnvMetadata:
    return PackEnvMetadata(
        pack_name=pack_name,
        env_key=key,
        sensitive=key in _SENSITIVE_ENV_KEYS,
        required=key in _REQUIRED_ENV_KEYS,
        shared=shared,
        source=source,
        owner=_owner_for_key(key, default_owner=owner, shared=shared),
        target_service_suffixes=target_service_suffixes,
        canonical_placeholder_name=(key if shared else _service_prefixed_name(owner, key)),
    )


def _target_suffixes_for_key(
    key: str, *, default_suffixes: tuple[str, ...]
) -> tuple[str, ...]:
    if key in _SHARED_LITELLM_ENV_KEYS:
        return ("shared-litellm",)
    return default_suffixes


def _owner_for_key(key: str, *, default_owner: str, shared: bool) -> str:
    if key in _SHARED_AI_ENV_KEYS:
        return "shared-ai-defaults"
    if key in _SHARED_LITELLM_ENV_KEYS:
        return "shared-litellm"
    if key in _SHARED_MAIL_ENV_KEYS:
        return "shared-mail-relay"
    if shared:
        return f"shared-{default_owner}"
    return default_owner


def _source_for_key(key: str, *, default_source: str) -> str:
    if key in _SHARED_AI_ENV_KEYS:
        return f"operator-input:{key}:shared-ai-defaults"
    if key in _SHARED_LITELLM_ENV_KEYS:
        return f"operator-input:{key}:shared-litellm"
    return f"{default_source}:{key}"


def _service_prefixed_name(owner: str, key: str) -> str:
    return f"{_env_name(owner)}_{key}"


def _env_name(value: str) -> str:
    return "".join(char if char.isalnum() else "_" for char in value.upper()).strip("_")


def _required_placeholder(name: str) -> str:
    return f"${{{name}:?{name} is required}}"


def _oidc_pack_entries(
    pack_name: str,
    keys: tuple[str, ...],
    *,
    owner: str,
    target_service_suffixes: tuple[str, ...],
    placeholder_names: Mapping[str, str] | None = None,
) -> tuple[PackEnvMetadata, ...]:
    """Metadata for Casdoor-seeded OIDC values (ADR 0020 rung F).

    Not operator input (the source names the seed lane), not shared (one
    surface owns its client), and not required at spec-build time: the
    renderers omit the whole block when the document is absent — a missing
    value means local-only render, never a failed placeholder. Canonical
    placeholder names equal the env spellings themselves; the hyphenated
    Gitea pair overrides to the identifier-safe payload names the compose
    renderer emits, so the inspect-state view matches the Dokploy env
    payload apply ships, one-for-one.
    """
    overrides = placeholder_names or {}
    return tuple(
        PackEnvMetadata(
            pack_name=pack_name,
            env_key=key,
            sensitive=key in _SENSITIVE_ENV_KEYS,
            required=False,
            shared=False,
            source=f"{_CASDOOR_SEEDED_SOURCE}:{key}",
            owner=owner,
            target_service_suffixes=target_service_suffixes,
            canonical_placeholder_name=overrides.get(key, key),
        )
        for key in keys
    )


_PACK_ENV_METADATA: tuple[PackEnvMetadata, ...] = (
    *_pack_entries(
        "moodle",
        _MAIL_KEYS,
        owner="shared-mail-relay",
        target_service_suffixes=("shared-postfix",),
        shared_keys=_SHARED_MAIL_ENV_KEYS,
        source="operator-input:mail-relay",
    ),
    *_pack_entries(
        "docuseal",
        _MAIL_KEYS,
        owner="shared-mail-relay",
        target_service_suffixes=("shared-postfix",),
        shared_keys=_SHARED_MAIL_ENV_KEYS,
        source="operator-input:mail-relay",
    ),
    *_pack_entries(
        "coder",
        _CODER_KEYS,
        owner="coder",
        target_service_suffixes=("coder",),
        shared_keys=_SHARED_AI_ENV_KEYS,
    ),
    # ADR 0020 rung F: Casdoor-seeded OIDC coverage (see the literals block
    # above for why these are not imported from casdoor/clients).
    *_oidc_pack_entries(
        "coder",
        _CODER_OIDC_KEYS,
        owner="coder",
        target_service_suffixes=("coder",),
    ),
    *_oidc_pack_entries(
        "gitea",
        _GITEA_OIDC_KEYS,
        owner="gitea",
        target_service_suffixes=("gitea",),
        placeholder_names=_GITEA_OIDC_PLACEHOLDER_NAMES,
    ),
    *_oidc_pack_entries(
        "filex",
        _FILEX_OIDC_KEYS,
        owner="filex",
        target_service_suffixes=("filex",),
    ),
    # ADR 0020 rung F (matrix + headscale join the door).
    *_oidc_pack_entries(
        "matrix",
        _MATRIX_OIDC_KEYS,
        owner="matrix",
        target_service_suffixes=("matrix",),
        placeholder_names=_MATRIX_OIDC_PLACEHOLDER_NAMES,
    ),
    *_oidc_pack_entries(
        "headscale",
        _HEADSCALE_OIDC_KEYS,
        owner="headscale",
        target_service_suffixes=("headscale",),
        placeholder_names=_HEADSCALE_OIDC_PLACEHOLDER_NAMES,
    ),
)

validate_pack_env_metadata()
