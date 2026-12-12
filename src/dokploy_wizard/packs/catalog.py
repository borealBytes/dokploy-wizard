"""Pure pack metadata catalog for selection and planning."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class PackHostname:
    key: str
    default_subdomain: str
    env_key: str


@dataclass(frozen=True)
class PackDefinition:
    name: str
    prompt_label: str
    env_flag: str
    default_enabled: bool
    depends_on: tuple[str, ...]
    slot: str | None
    shared_core_requirements: tuple[str, ...]
    hostnames: tuple[PackHostname, ...]
    mutable_env_keys: tuple[str, ...]
    mutable_resource_keys: tuple[str, ...]
    enabled_features: tuple[str, ...]
    resource_profile: Literal["core", "recommended"]
    # Marks a pack that entered the catalog through the legacy `ENABLE_*` flag
    # path and is now canonically selected through a `PACKS` entry. The flag
    # keeps folding into the enabled set, but the resolver stamps a deprecation
    # note on stderr; the flag stops being read one release after marking.
    env_flag_deprecated: bool = False


_PACK_CATALOG: tuple[PackDefinition, ...] = (
    PackDefinition(
        name="headscale",
        prompt_label="Headscale",
        env_flag="ENABLE_HEADSCALE",
        default_enabled=False,
        depends_on=(),
        slot=None,
        shared_core_requirements=(),
        hostnames=(
            PackHostname(
                key="headscale",
                default_subdomain="headscale",
                env_key="HEADSCALE_SUBDOMAIN",
            ),
        ),
        # ADR 0020 rung F (headscale joins the door): the Casdoor OIDC
        # override block rides the compose env (literals pinned by the
        # contract test in test_casdoor_clients.py; the constants live in
        # casdoor/clients.py — import cycles keep them out of reach here).
        mutable_env_keys=(
            "HEADSCALE_OIDC_ISSUER",
            "HEADSCALE_OIDC_PUBLIC_URL",
            "HEADSCALE_OIDC_CLIENT_ID",
            "HEADSCALE_OIDC_CLIENT_SECRET",
            "HEADSCALE_OIDC_SCOPES",
            "HEADSCALE_OIDC_MAP_USERS_CLAIMS_CLAIM",
            "HEADSCALE_OIDC_MAP_USERS_FROM_ID_TOKEN",
            "HEADSCALE_OIDC_EXCEPT_ATTRS",
            "HEADSCALE_DISABLE_REGULAR_USER_ACCESS",
        ),
        mutable_resource_keys=(),
        enabled_features=("headscale",),
        resource_profile="core",
    ),
    PackDefinition(
        name="matrix",
        prompt_label="Matrix",
        env_flag="ENABLE_MATRIX",
        default_enabled=False,
        depends_on=(),
        slot=None,
        shared_core_requirements=("postgres", "redis"),
        hostnames=(
            PackHostname(
                key="matrix",
                default_subdomain="matrix",
                env_key="MATRIX_SUBDOMAIN",
            ),
        ),
        # ADR 0020 rung F (matrix joins the door): the Synapse env-override
        # block for the Casdoor provider (literals pinned by the contract
        # test; constants in casdoor/clients.py).
        mutable_env_keys=(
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
        ),
        mutable_resource_keys=(),
        enabled_features=(),
        resource_profile="recommended",
    ),
    PackDefinition(
        name="moodle",
        prompt_label="Moodle",
        env_flag="ENABLE_MOODLE",
        default_enabled=False,
        depends_on=(),
        slot=None,
        shared_core_requirements=("postgres",),
        hostnames=(
            PackHostname(
                key="moodle",
                default_subdomain="moodle",
                env_key="MOODLE_SUBDOMAIN",
            ),
        ),
        mutable_env_keys=("OUTBOUND_SMTP_HOSTNAME", "OUTBOUND_SMTP_FROM_ADDRESS"),
        mutable_resource_keys=(),
        enabled_features=(),
        resource_profile="recommended",
    ),
    PackDefinition(
        name="docuseal",
        prompt_label="DocuSeal",
        env_flag="ENABLE_DOCUSEAL",
        default_enabled=False,
        depends_on=(),
        slot=None,
        shared_core_requirements=("postgres",),
        hostnames=(
            PackHostname(
                key="docuseal",
                default_subdomain="docuseal",
                env_key="DOCUSEAL_SUBDOMAIN",
            ),
        ),
        mutable_env_keys=("OUTBOUND_SMTP_HOSTNAME", "OUTBOUND_SMTP_FROM_ADDRESS"),
        mutable_resource_keys=(),
        enabled_features=(),
        resource_profile="recommended",
    ),
    PackDefinition(
        name="seaweedfs",
        prompt_label="SeaweedFS",
        env_flag="ENABLE_SEAWEEDFS",
        default_enabled=False,
        depends_on=(),
        slot=None,
        shared_core_requirements=(),
        # The S3 endpoint is deliberately not exposed on a public hostname: the
        # gateway is anonymous-by-default (no s3.json on this deployment) and a
        # bare open bucket on the internet invites abuse. SeaweedFS serves S3 on
        # the internal host '<stack>-s3.internal' only; a re-exposure needs an
        # identity layer first (see the plan doc).
        hostnames=(),
        mutable_env_keys=(),
        mutable_resource_keys=(),
        enabled_features=(),
        resource_profile="recommended",
    ),
    PackDefinition(
        name="filex",
        prompt_label="FileX",
        env_flag="ENABLE_FILEX",
        default_enabled=False,
        depends_on=("seaweedfs",),
        slot=None,
        shared_core_requirements=(),
        hostnames=(
            PackHostname(
                key="filex",
                default_subdomain="filex",
                env_key="FILEX_SUBDOMAIN",
            ),
            # The ONLYOFFICE editing sidecar needs its own origin: FileX
            # refuses a frame hosted on its own hostname (config guard —
            # measured crash-loop: "a frame on filex's own origin would
            # run its script with filex's session"). The key and env name
            # follow the retired Nextcloud pack, so upgrade boxes keep
            # the same office.<root-domain> continuity.
            PackHostname(
                key="onlyoffice",
                default_subdomain="office",
                env_key="ONLYOFFICE_SUBDOMAIN",
            ),
        ),
        # ADR 0020 rung F part 3: the Casdoor-seeded OIDC block (literals
        # contract-tested against casdoor/clients.py constants).
        mutable_env_keys=(
            "FILEX_AUTH_DRIVERS",
            "FILEX_OIDC_ISSUER",
            "FILEX_OIDC_CLIENT_ID",
            "FILEX_OIDC_CLIENT_SECRET",
            "FILEX_OIDC_REDIRECT_URL",
            "FILEX_OIDC_TRUST_EMAIL",
            "FILEX_OIDC_LOGOUT",
            "FILEX_OIDC_AUTO_REDIRECT",
        ),
        mutable_resource_keys=(),
        enabled_features=(),
        resource_profile="recommended",
    ),
    PackDefinition(
        name="gitea",
        prompt_label="Gitea",
        env_flag="ENABLE_GITEA",
        default_enabled=False,
        depends_on=("seaweedfs",),
        slot=None,
        shared_core_requirements=("postgres",),
        hostnames=(
            PackHostname(
                key="gitea",
                default_subdomain="gitea",
                env_key="GITEA_SUBDOMAIN",
            ),
        ),
        # ADR 0020 rung F: the Casdoor openid-connect provider block. Values
        # are synthesized from the seed-lane state document (never operator
        # env), and the spellings are pinned to casdoor/clients constants by
        # a contract test. Listed as mutable so a hand-edited override maps to
        # the gitea phase in the modify classifier and the specs surface in
        # the inspect-state env view.
        mutable_env_keys=(
            "GITEA__openid-connect__casdoor__ENDPOINT",
            "GITEA__openid-connect__casdoor__CLIENT_ID",
            "GITEA__openid-connect__casdoor__CLIENT_SECRET",
            "GITEA__openid-connect__casdoor__SCOPES",
            "GITEA__openid-connect__casdoor__USERNAME",
            "GITEA__openid-connect__casdoor__EMAIL",
            "GITEA__openid-connect__casdoor__LINK_EXISTING_USER_BY_EMAIL",
            "GITEA__openid-connect__casdoor__AUTO_PROVISION",
            "GITEA__openid-connect__casdoor__BUTTON_TEXT",
            "GITEA__service__ENABLE_PASSWORD_SIGNIN_FORM",
            "GITEA__service__ENABLE_PASSKEY_AUTHENTICATION",
        ),
        mutable_resource_keys=(),
        enabled_features=(),
        # Rootless image, repos on the data volume, LFS/attachments in the
        # SeaweedFS bucket, shared-core Postgres. Built-in SSH listens on 2222
        # inside the overlay network only (git-over-HTTPS rides the public
        # route; publishing 2222 is an operator choice, not a wizard default).
        resource_profile="recommended",
        env_flag_deprecated=True,
    ),
    PackDefinition(
        name="coder",
        prompt_label="Coder",
        env_flag="ENABLE_CODER",
        default_enabled=False,
        depends_on=(),
        slot=None,
        shared_core_requirements=("postgres",),
        hostnames=(
            PackHostname(
                key="coder",
                default_subdomain="coder",
                env_key="CODER_SUBDOMAIN",
            ),
            PackHostname(
                key="coder-wildcard",
                default_subdomain="*",
                env_key="CODER_WILDCARD_SUBDOMAIN",
            ),
        ),
        mutable_env_keys=(
            "HERMES_INFERENCE_PROVIDER",
            "HERMES_MODEL",
            # Which Hermes build the Desktop workspace installs; the browser-hosted
            # Desktop the tile serves exists only on the newer channel.
            "HERMES_DESKTOP_CHANNEL",
            "AI_DEFAULT_API_KEY",
            "AI_DEFAULT_BASE_URL",
            "AI_DEFAULT_PROVIDER",
            "AI_DEFAULT_MODEL",
            # The pattern drives the sidecar's sync/default-chat selection, so it is
            # operator-tunable on the same footing as AI_DEFAULT_MODEL itself.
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
            # ADR 0020 rung F: the Casdoor OIDC block (issuer, email-domain
            # pin, client pair, scopes, button text). Synthesized from the
            # seed-lane state document; spellings contract-tested against
            # casdoor/clients. Mutable so a hand-edit re-runs the coder lane
            # and the specs surface in the inspect-state env view.
            "CODER_OIDC_ISSUER_URL",
            "CODER_OIDC_EMAIL_DOMAIN",
            "CODER_OIDC_CLIENT_ID",
            "CODER_OIDC_CLIENT_SECRET",
            "CODER_OIDC_SCOPES",
            "CODER_OIDC_SIGN_IN_TEXT",
            "CODER_DISABLE_PASSWORD_AUTH",
            "CODER_OIDC_IGNORE_EMAIL_VERIFIED",
            "CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE",
            # ADR 0020 front-door addendum, correction 4: the image pin —
            # blank means the shipped default (ghcr.io/coder/coder:v2.40.1).
            "CODER_IMAGE",
            "CODER_IMAGE_TAG",
        ),
        mutable_resource_keys=(),
        enabled_features=(),
        resource_profile="recommended",
    ),
)

_PACKS_BY_NAME = {pack.name: pack for pack in _PACK_CATALOG}


def iter_pack_catalog() -> tuple[PackDefinition, ...]:
    return _PACK_CATALOG


def get_pack_definition(name: str) -> PackDefinition:
    try:
        return _PACKS_BY_NAME[name]
    except KeyError as error:
        known_packs = ", ".join(sorted(_PACKS_BY_NAME))
        raise ValueError(f"Unknown pack '{name}'. Known packs: {known_packs}.") from error


def get_known_pack_names() -> tuple[str, ...]:
    return tuple(sorted(_PACKS_BY_NAME))


def get_mutable_pack_env_keys() -> tuple[str, ...]:
    keys = {key for pack in _PACK_CATALOG for key in pack.mutable_env_keys}
    return tuple(sorted(keys))


def get_mutable_pack_resource_keys() -> tuple[str, ...]:
    keys = {key for pack in _PACK_CATALOG for key in pack.mutable_resource_keys}
    return tuple(sorted(keys))
