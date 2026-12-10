# ruff: noqa: E501
"""Read the seed lane's issued OIDC credentials for pack surfaces (ADR 0020, rung F).

Pack compose renderers and the identity lane consume this instead of touching
the state store directly: one place knows that a surface's client id/secret
come from ``casdoor-clients.json`` (written by the seed lane after the first
shared-core apply), that the document is absent on pre-seed boxes (the flip is
simply not baked yet — render stays local-only), and that the document may be
re-written with different values after adoption (server-wins), so readers must
never cache across passes.
"""

from __future__ import annotations

from pathlib import Path

from dokploy_wizard.state.models import CasdoorClientRecord
from dokploy_wizard.state.store import load_casdoor_clients


def surface_credentials(state_dir: Path) -> dict[str, CasdoorClientRecord]:
    document = load_casdoor_clients(state_dir)
    if document is None:
        return {}
    return {record.surface: record for record in document.clients}


def surface_credential(state_dir: Path, surface: str) -> CasdoorClientRecord | None:
    return surface_credentials(state_dir).get(surface)


# --------------------------------------------------------------------------
# Rung F: the surface OIDC flip (ADR 0020)
#
# Exact env spellings, measured against the upstream docs (Coder:
# coder.com/docs/admin/users/oidc-auth at v2.40, Dec 2026; Gitea:
# docs.gitea.com Admin Guide "OpenID Connect" section, Dec 2026). These are
# SYNTHESIZED values — they never come from the operator env file and never
# persist into raw-input.json; they exist so the pack compose renderers and
# the Dokploy env-spec view can carry a surface's issued client at render
# time, and so the drift classifier can map a hand-edited override to the
# right phase. The pack lanes' catalog/env_metadata literals are pinned to
# these constants by a contract test (tests/unit/test_casdoor_clients.py).
# --------------------------------------------------------------------------

CODER_OIDC_ISSUER_URL_KEY = "CODER_OIDC_ISSUER_URL"
CODER_OIDC_EMAIL_DOMAIN_KEY = "CODER_OIDC_EMAIL_DOMAIN"
CODER_OIDC_CLIENT_ID_KEY = "CODER_OIDC_CLIENT_ID"
CODER_OIDC_CLIENT_SECRET_KEY = "CODER_OIDC_CLIENT_SECRET"
CODER_OIDC_SCOPES_KEY = "CODER_OIDC_SCOPES"
CODER_OIDC_SIGN_IN_TEXT_KEY = "CODER_OIDC_SIGN_IN_TEXT"

# Compose render order for the coder surface; the sensitive pair renders as
# `${KEY:?...}` placeholders with Dokploy env specs (rung C eviction
# doctrine), the rest as literals — only the client credentials are secrets.
CODER_OIDC_ENV_ORDER: tuple[str, ...] = (
    CODER_OIDC_ISSUER_URL_KEY,
    CODER_OIDC_EMAIL_DOMAIN_KEY,
    CODER_OIDC_CLIENT_ID_KEY,
    CODER_OIDC_CLIENT_SECRET_KEY,
    CODER_OIDC_SCOPES_KEY,
    CODER_OIDC_SIGN_IN_TEXT_KEY,
)
CODER_OIDC_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {CODER_OIDC_CLIENT_ID_KEY, CODER_OIDC_CLIENT_SECRET_KEY}
)

# Gitea's env-to-ini contract: `GITEA__<section>__<KEY>` materializes the
# `[section]` file. The subsection name is deliberately LOWERCASE `casdoor`
# because it IS the provider name in the callback path —
# https://<gitea-host>/user/oauth2/casdoor/callback — which must match the
# URI the seed lane registered (casdoor/seed_config.py `_CALLBACKS`).
# First-measure (F-checklist): grep app.ini inside the container for the
# section as materialized; if Gitea capitalizes sections the callback
# spelling shifts and the seed lane's lowercase URI must be reconciled.
GITEA_OPENID_CONNECT_CASDOOR_PREFIX = "GITEA__openid-connect__casdoor__"
GITEA_OIDC_ENDPOINT_KEY = f"{GITEA_OPENID_CONNECT_CASDOOR_PREFIX}ENDPOINT"
GITEA_OIDC_CLIENT_ID_KEY = f"{GITEA_OPENID_CONNECT_CASDOOR_PREFIX}CLIENT_ID"
GITEA_OIDC_CLIENT_SECRET_KEY = f"{GITEA_OPENID_CONNECT_CASDOOR_PREFIX}CLIENT_SECRET"
GITEA_OIDC_SCOPES_KEY = f"{GITEA_OPENID_CONNECT_CASDOOR_PREFIX}SCOPES"
GITEA_OIDC_USERNAME_KEY = f"{GITEA_OPENID_CONNECT_CASDOOR_PREFIX}USERNAME"
GITEA_OIDC_EMAIL_KEY = f"{GITEA_OPENID_CONNECT_CASDOOR_PREFIX}EMAIL"
GITEA_OIDC_LINK_EXISTING_USER_BY_EMAIL_KEY = (
    f"{GITEA_OPENID_CONNECT_CASDOOR_PREFIX}LINK_EXISTING_USER_BY_EMAIL"
)
GITEA_OIDC_AUTO_PROVISION_KEY = f"{GITEA_OPENID_CONNECT_CASDOOR_PREFIX}AUTO_PROVISION"
GITEA_OIDC_BUTTON_TEXT_KEY = f"{GITEA_OPENID_CONNECT_CASDOOR_PREFIX}BUTTON_TEXT"

# The Gitea keys contain hyphens (`openid-connect`), and hyphens are not valid
# in Docker Compose interpolation names — so the secret pair rides neutral,
# identifier-safe env payload names, exactly like GITEA_DB_PASSWORD carries
# GITEA__database__PASSWD today.
GITEA_OIDC_CLIENT_ID_PLACEHOLDER = "GITEA_CASDOOR_CLIENT_ID"
GITEA_OIDC_CLIENT_SECRET_PLACEHOLDER = "GITEA_CASDOOR_CLIENT_SECRET"

GITEA_OIDC_ENV_ORDER: tuple[str, ...] = (
    GITEA_OIDC_ENDPOINT_KEY,
    GITEA_OIDC_CLIENT_ID_KEY,
    GITEA_OIDC_CLIENT_SECRET_KEY,
    GITEA_OIDC_SCOPES_KEY,
    GITEA_OIDC_USERNAME_KEY,
    GITEA_OIDC_EMAIL_KEY,
    GITEA_OIDC_LINK_EXISTING_USER_BY_EMAIL_KEY,
    GITEA_OIDC_AUTO_PROVISION_KEY,
    GITEA_OIDC_BUTTON_TEXT_KEY,
)
GITEA_OIDC_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {GITEA_OIDC_CLIENT_ID_KEY, GITEA_OIDC_CLIENT_SECRET_KEY}
)
# env key -> the compose placeholder / Dokploy env payload name for it.
GITEA_OIDC_PLACEHOLDER_NAMES: dict[str, str] = {
    GITEA_OIDC_CLIENT_ID_KEY: GITEA_OIDC_CLIENT_ID_PLACEHOLDER,
    GITEA_OIDC_CLIENT_SECRET_KEY: GITEA_OIDC_CLIENT_SECRET_PLACEHOLDER,
}

# Fixed values (docs-measured, Dec 2026). Coder's scope list is
# comma-separated (its docs' separator for this env); Gitea's is
# space-separated. Both surface the button text so the local password form
# and the SSO button sit side by side — local auth STAYS: CODER_DISABLE_-
# PASSWORD_AUTH is deliberately never rendered, and Gitea keeps its local
# login (registration stays off; identities arrive through the roster).
_CODER_OIDC_SCOPES = "openid,profile,email"
_CODER_OIDC_SIGN_IN_TEXT = "Sign in with Casdoor"
_GITEA_OIDC_SCOPES = "openid profile email"
_GITEA_OIDC_USERNAME_CLAIM = "preferred_username"
_GITEA_OIDC_EMAIL_CLAIM = "email"
_GITEA_OIDC_BUTTON_TEXT = "Sign in with Casdoor"
_GITEA_OIDC_TRUE = "true"

# CODER_OIDC_IGNORE_EMAIL_VERIFIED is deliberately LEFT UNSET: Casdoor marks
# admin-created users' email verified (the S-5 seeding), so Coder's default
# "trust the email_verified claim" behavior is exactly the one-ID doctrine.
# Box first-measure (F-checklist): a wizard-seeded person's OIDC sign-in
# lands on their existing row without the flag; if Casdoor ever withholds
# the claim, set it here rather than loosening the link rule.


def federated_surface_values(
    state_dir: Path,
    *,
    casdoor_planned: bool,
    casdoor_hostname: str,
    root_domain: str,
    enabled_packs: tuple[str, ...],
) -> dict[str, str]:
    """Synthesized pack env values for the surfaces this box federates (ADR 0020 rung F).

    Returns ``{}`` — render exactly as today, local-only — unless BOTH hold:
    the box plans the casdoor service (``casdoor_planned`` and its hostname,
    read off the shared-core plan; the flag and the hostname are the same
    fact, kept as two arguments only so a caller with no plan at all can
    pass ``False, ""`` without lying about the hostname), and the seed lane
    has issued that surface's client in ``casdoor-clients.json``. A pre-seed
    box is the normal fresh-install state at backend-build time — the seed
    runs inside the shared-core phase, which applies before every pack — so
    the pack backends re-read this at compose render time and bake the flip
    in the same pass. Legacy boxes converge it on the next modify, where the
    classifier schedules the pack phases alongside the reseed (rung F).

    The values are keyed by the packs' documented env spellings; each surface
    only appears when its pack is enabled. FileX's OIDC flip rides the
    identity-roster workstream and is intentionally not emitted here.
    """
    if not casdoor_planned or casdoor_hostname == "":
        return {}
    credentials = surface_credentials(state_dir)
    values: dict[str, str] = {}

    coder = credentials.get("coder") if "coder" in enabled_packs else None
    if coder is not None:
        values[CODER_OIDC_ISSUER_URL_KEY] = f"https://{casdoor_hostname}"
        values[CODER_OIDC_EMAIL_DOMAIN_KEY] = root_domain
        values[CODER_OIDC_CLIENT_ID_KEY] = coder.client_id
        values[CODER_OIDC_CLIENT_SECRET_KEY] = coder.client_secret
        values[CODER_OIDC_SCOPES_KEY] = _CODER_OIDC_SCOPES
        values[CODER_OIDC_SIGN_IN_TEXT_KEY] = _CODER_OIDC_SIGN_IN_TEXT

    gitea = credentials.get("gitea") if "gitea" in enabled_packs else None
    if gitea is not None:
        # The provider metadata URL, not the bare origin: Gitea discovers the
        # token/userinfo endpoints from the well-known document.
        values[GITEA_OIDC_ENDPOINT_KEY] = (
            f"https://{casdoor_hostname}/.well-known/openid-configuration"
        )
        values[GITEA_OIDC_CLIENT_ID_KEY] = gitea.client_id
        values[GITEA_OIDC_CLIENT_SECRET_KEY] = gitea.client_secret
        values[GITEA_OIDC_SCOPES_KEY] = _GITEA_OIDC_SCOPES
        values[GITEA_OIDC_USERNAME_KEY] = _GITEA_OIDC_USERNAME_CLAIM
        values[GITEA_OIDC_EMAIL_KEY] = _GITEA_OIDC_EMAIL_CLAIM
        # The migration keystone (ADR 0020): an existing local row adopts the
        # OIDC identity on the verified email instead of a duplicate appearing.
        values[GITEA_OIDC_LINK_EXISTING_USER_BY_EMAIL_KEY] = _GITEA_OIDC_TRUE
        values[GITEA_OIDC_AUTO_PROVISION_KEY] = _GITEA_OIDC_TRUE
        values[GITEA_OIDC_BUTTON_TEXT_KEY] = _GITEA_OIDC_BUTTON_TEXT

    return values
