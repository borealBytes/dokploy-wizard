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
# ADR 0020 front-door addendum: the form-hide pair, rendered ONLY under
# CASDOOR_FRONT_DOOR. CODER_DISABLE_PASSWORD_AUTH rejects POST /users/login
# for everyone including owners — the weld answers 401 "Incorrect email or
# password." rather than the expected 403 (userauth.go at v2.40.1, box-measured
# 2026-12-10), so the wizard drives
# Coder with a long-lived API token (coder-wizard-token.json) minted BEFORE
# this key first ships; CODER_OIDC_IGNORE_EMAIL_VERIFIED is belt-and-braces —
# the claim rides the lowercase `email` userinfo field carrying the row's
# emailVerified value (measured at the tag), and every door-seeded person is
# true, but a stale row must never lock a person out of the front door.
CODER_DISABLE_PASSWORD_AUTH_KEY = "CODER_DISABLE_PASSWORD_AUTH"
CODER_OIDC_IGNORE_EMAIL_VERIFIED_KEY = "CODER_OIDC_IGNORE_EMAIL_VERIFIED"
# Box-measured on the second flip: Coder 2.40 SHIPS a built-in default GitHub
# provider — with zero CODER_GITHUB_* env the container logged "injecting
# default github external auth provider" and authmethods answered
# github.enabled=true. The front door kills the LOGIN-PAGE half with
# CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE (cli/server.go at the tag:
# getGithubOAuth2ConfigParams answers nil params when the default is off, so
# GithubOAuth2Config — and with it the button — never exists). The
# ExternalAuth half is deliberately NOT rendered: its documented env spelling
# POISONS the boot at this pin (upstream issue #32721 —
# parseExternalAuthProvidersFromEnv Atoi's every CODER_EXTERNAL_AUTH_*
# segment, so any value of CODER_EXTERNAL_AUTH_GITHUB_DEFAULT_PROVIDER_*
# crashes coder server with "parse number"; only the CLI flag/YAML works,
# which the compose env contract cannot ship). The residual injected provider
# is git-token plumbing that no login page shows; re-add when the upstream
# fix ships.
CODER_OAUTH2_GITHUB_DEFAULT_KEY = "CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE"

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
    CODER_DISABLE_PASSWORD_AUTH_KEY,
    CODER_OIDC_IGNORE_EMAIL_VERIFIED_KEY,
    CODER_OAUTH2_GITHUB_DEFAULT_KEY,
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
# ADR 0020 front-door addendum: the two REAL [service] keys that hide the
# form (app.example.ini at v28.4.0: "Show the password sign-in form…
# otherwise, only show OAuth2 or passkey login methods"). Passkeys must go
# off too: EnablePasskeyAuth defaults true and its button blocks the built-in
# `performAutoLoginOAuth2` bounce (one enabled provider, nothing else
# offering a form). Password BASIC auth is independent of the form
# (ENABLE_BASIC_AUTHENTICATION, default true) — the provisioner Token lane
# and every wizard probe keep working. The nine openid-connect keys above
# are INERT at this pin (env-to-ini needs _0X2D_ escapes for hyphens, and
# login sources are DB rows anyway): under the front-door flag we stop
# rendering them and the CLI lane stands as the single source of truth.
GITEA_DISABLE_PASSWORD_FORM_KEY = "GITEA__service__ENABLE_PASSWORD_SIGNIN_FORM"
GITEA_DISABLE_PASSKEY_KEY = "GITEA__service__ENABLE_PASSKEY_AUTHENTICATION"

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
    GITEA_DISABLE_PASSWORD_FORM_KEY,
    GITEA_DISABLE_PASSKEY_KEY,
)
GITEA_OIDC_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {GITEA_OIDC_CLIENT_ID_KEY, GITEA_OIDC_CLIENT_SECRET_KEY}
)
# env key -> the compose placeholder / Dokploy env payload name for it.
GITEA_OIDC_PLACEHOLDER_NAMES: dict[str, str] = {
    GITEA_OIDC_CLIENT_ID_KEY: GITEA_OIDC_CLIENT_ID_PLACEHOLDER,
    GITEA_OIDC_CLIENT_SECRET_KEY: GITEA_OIDC_CLIENT_SECRET_PLACEHOLDER,
}

# FileX's OIDC contract (BRF-Tech/filex docs/SSO.md, read at the v0.61.2 pin,
# Dec 2026): FILEX_AUTH_DRIVERS gains `oidc` and FILEX_OIDC_* configures the
# environment's provider. The callback route was MEASURED on the box
# (GET /api/auth/oidc/callback answers 400 asking for code/state; sibling
# spellings answer 404) — it is the URI the seed lane registers, so the
# redirect rides the surface hostname, not the issuer. FileX's names are
# plain SNAKE_CASE, so the compose placeholders are the keys themselves
# (no neutral rename like Gitea's hyphen problem). The legacy
# FILEX_AUTH_OIDC_* prefix is accepted upstream too; the modern spelling is
# what we ship.
FILEX_AUTH_DRIVERS_KEY = "FILEX_AUTH_DRIVERS"
FILEX_OIDC_ISSUER_KEY = "FILEX_OIDC_ISSUER"
FILEX_OIDC_CLIENT_ID_KEY = "FILEX_OIDC_CLIENT_ID"
FILEX_OIDC_CLIENT_SECRET_KEY = "FILEX_OIDC_CLIENT_SECRET"
FILEX_OIDC_REDIRECT_URL_KEY = "FILEX_OIDC_REDIRECT_URL"
FILEX_OIDC_TRUST_EMAIL_KEY = "FILEX_OIDC_TRUST_EMAIL"
FILEX_OIDC_LOGOUT_KEY = "FILEX_OIDC_LOGOUT"
# ADR 0020 front-door addendum: bounce the login page at the door (docs/
# SSO.md at v0.61.2). The `?local=1` query still reaches the password form —
# the break-glass door stays open while the flag is on.
FILEX_OIDC_AUTO_REDIRECT_KEY = "FILEX_OIDC_AUTO_REDIRECT"

FILEX_OIDC_ENV_ORDER: tuple[str, ...] = (
    FILEX_AUTH_DRIVERS_KEY,
    FILEX_OIDC_ISSUER_KEY,
    FILEX_OIDC_CLIENT_ID_KEY,
    FILEX_OIDC_CLIENT_SECRET_KEY,
    FILEX_OIDC_REDIRECT_URL_KEY,
    FILEX_OIDC_TRUST_EMAIL_KEY,
    FILEX_OIDC_LOGOUT_KEY,
    FILEX_OIDC_AUTO_REDIRECT_KEY,
)
FILEX_OIDC_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {FILEX_OIDC_CLIENT_ID_KEY, FILEX_OIDC_CLIENT_SECRET_KEY}
)
FILEX_OIDC_PLACEHOLDER_NAMES: dict[str, str] = {
    FILEX_OIDC_CLIENT_ID_KEY: FILEX_OIDC_CLIENT_ID_KEY,
    FILEX_OIDC_CLIENT_SECRET_KEY: FILEX_OIDC_CLIENT_SECRET_KEY,
}
_FILEX_AUTH_DRIVERS = "local,oidc"
_FILEX_OIDC_CALLBACK_PATH = "/api/auth/oidc/callback"
_FILEX_OIDC_LOGOUT = "local"

# ADR 0020 operator directive (2026-12-10): LiteLLM's login goes through the
# door too. The spellings are measured in-container at v1.83.14-stable: the
# GENERIC_* set is read by /sso/key/generate and /sso/callback
# (management_endpoints/ui_sso.py), and AUTO_REDIRECT_UI_LOGIN_TO_SSO is
# consumed by the built login page through the discovery endpoint
# (discovery_endpoints/ui_discovery_endpoints.py:24) — with it true the page
# client-side redirects /ui/login to /sso/key/generate and the
# username/password form never renders. The claim pair matches what the
# userinfo endpoint ACTUALLY answers once the app's tokenFields whitelist is
# spelled the way Casdoor reads it (correction 13: Go field names, title
# case): `preferred_username` carries the login, `email` the address the
# align lane upserted the LiteLLM row under. The OIDC `name` claim is the
# DISPLAY name at this pin (Userinfo in user.go), so pointing the user-id at
# `name` adopted nobody and minted an empty-user_id viewer.
LITELLM_GENERIC_AUTHORIZE_KEY = "GENERIC_AUTHORIZATION_ENDPOINT"
LITELLM_GENERIC_TOKEN_KEY = "GENERIC_TOKEN_ENDPOINT"
LITELLM_GENERIC_USERINFO_KEY = "GENERIC_USERINFO_ENDPOINT"
LITELLM_GENERIC_CLIENT_ID_KEY = "GENERIC_CLIENT_ID"
LITELLM_GENERIC_CLIENT_SECRET_KEY = "GENERIC_CLIENT_SECRET"
LITELLM_GENERIC_PKCE_KEY = "GENERIC_CLIENT_USE_PKCE"
LITELLM_GENERIC_SCOPE_KEY = "GENERIC_SCOPE"
LITELLM_GENERIC_USER_ID_KEY = "GENERIC_USER_ID_ATTRIBUTE"
LITELLM_GENERIC_USER_EMAIL_KEY = "GENERIC_USER_EMAIL_ATTRIBUTE"
LITELLM_PROXY_BASE_URL_KEY = "PROXY_BASE_URL"
LITELLM_AUTO_REDIRECT_KEY = "AUTO_REDIRECT_UI_LOGIN_TO_SSO"

LITELLM_SSO_ENV_ORDER: tuple[str, ...] = (
    LITELLM_GENERIC_AUTHORIZE_KEY,
    LITELLM_GENERIC_TOKEN_KEY,
    LITELLM_GENERIC_USERINFO_KEY,
    LITELLM_GENERIC_CLIENT_ID_KEY,
    LITELLM_GENERIC_CLIENT_SECRET_KEY,
    LITELLM_GENERIC_PKCE_KEY,
    LITELLM_GENERIC_SCOPE_KEY,
    LITELLM_GENERIC_USER_ID_KEY,
    LITELLM_GENERIC_USER_EMAIL_KEY,
    LITELLM_PROXY_BASE_URL_KEY,
    LITELLM_AUTO_REDIRECT_KEY,
)
_LITELLM_GENERIC_SCOPE = "openid profile email"
_LITELLM_GENERIC_USER_ID_CLAIM = "preferred_username"
_LITELLM_GENERIC_EMAIL_CLAIM = "email"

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

# Matrix (Synapse) — the DOORLESS-FIRST lesson, box-measured twice (ADR 0020
# roster receipts): the official image has NO generic env-config lane. Its
# docker README lists a fixed allowlist (SYNAPSE_SERVER_NAME/_CONFIG_PATH/
# _WORKER/proxies); arbitrary SYNAPSE_* names are silently ignored, and the
# "generate-config-on-the-fly" mode that once read env was REMOVED in v1.11
# (2020). The real lane is a second --config-path: Synapse shallow-merges
# successive config files, so the compose ships one rendered drop-in holding
# oidc_providers (plus the postgres/redis/registration sections the generated
# base file lacks) and the container writes it from these env values at every
# boot (start.py itself never touches the YAML). /api and /resource paths
# stay pinned explicitly — the SPA-shell trap the litellm block documents.
# The callback is Synapse's own derived redirect, /_synapse/client/oidc/
# callback (the legacy /_synapse/oidc/callback remains accepted).
MATRIX_OIDC_BLOCK = "MATRIX_CASDOOR_OIDC"
MATRIX_OIDC_ISSUER_KEY = f"{MATRIX_OIDC_BLOCK}_ISSUER"
MATRIX_OIDC_CLIENT_ID_KEY = f"{MATRIX_OIDC_BLOCK}_CLIENT_ID"
MATRIX_OIDC_CLIENT_SECRET_KEY = f"{MATRIX_OIDC_BLOCK}_CLIENT_SECRET"
MATRIX_OIDC_AUTHORIZE_KEY = f"{MATRIX_OIDC_BLOCK}_AUTHORIZE_URL"
MATRIX_OIDC_TOKEN_KEY = f"{MATRIX_OIDC_BLOCK}_TOKEN_URL"
MATRIX_OIDC_USERINFO_KEY = f"{MATRIX_OIDC_BLOCK}_USERINFO_URL"
MATRIX_OIDC_SCOPES_KEY = f"{MATRIX_OIDC_BLOCK}_SCOPES"
# Presence of this marker (never its value) is the render-time flag for the
# front-door weld: password_config.enabled=false rides the SAME drop-in as
# the provider block (there is no env key for it — see the block comment).
MATRIX_FRONT_DOOR_KEY = f"{MATRIX_OIDC_BLOCK}_FRONT_DOOR"

MATRIX_OIDC_ENV_ORDER: tuple[str, ...] = (
    MATRIX_OIDC_ISSUER_KEY,
    MATRIX_OIDC_CLIENT_ID_KEY,
    MATRIX_OIDC_CLIENT_SECRET_KEY,
    MATRIX_OIDC_AUTHORIZE_KEY,
    MATRIX_OIDC_TOKEN_KEY,
    MATRIX_OIDC_USERINFO_KEY,
    MATRIX_OIDC_SCOPES_KEY,
    MATRIX_FRONT_DOOR_KEY,
)

# Headscale — first-class OIDC, but the key spellings are SMALL (ADR 0020
# roster receipts, docs-verified at the v0.29.8 pin): viper maps dotted
# config keys to HEADSCALE_<PATH> envs one-for-one, so the whole real set is
# issuer/client_id/client_secret (+ optional scope singular — a SPACE list,
# cast.ToStringSlice splits on whitespace, JSON arrays arrive as one bogus
# element). oidc.issuer's mere presence enables the provider: there is no
# oidc.enabled, no map_users_by_claims_claim (users have keyed on iss+sub
# since 0.15, and the username has come from preferred_username natively),
# no exceptions list since 0.16, and no disable_regular_user_access ever —
# no domain allowlist ships: measured 2026-12-13 (defect eleven) that
# oidc.allowed_domains locks out every principal whose real email lives on
# another domain — the stack admin's casdoor row carries their work address
# and the box's own door answered 401 "authenticated principal does not match
# any allowed domain" on the registration walk. Casdoor login (org membership)
# is the gate; an email-domain allowlist downstream only re-checks it with a
# weaker key and can strand the only admin. email_verified_required
# defaults TRUE and Casdoor only sets emailVerified after a code verification
# (casdoor#2568), so the door ships it false until the SMTP batch lands.
# The callback has been /oidc/callback since the feature shipped in 2021 —
# derived from server_url alone; the redirect_uri we register must match it.
HEADSCALE_OIDC_ISSUER_KEY = "HEADSCALE_OIDC_ISSUER"
HEADSCALE_OIDC_CLIENT_ID_KEY = "HEADSCALE_OIDC_CLIENT_ID"
HEADSCALE_OIDC_CLIENT_SECRET_KEY = "HEADSCALE_OIDC_CLIENT_SECRET"
HEADSCALE_OIDC_SCOPE_KEY = "HEADSCALE_OIDC_SCOPE"
HEADSCALE_OIDC_EMAIL_VERIFIED_REQUIRED_KEY = "HEADSCALE_OIDC_EMAIL_VERIFIED_REQUIRED"
HEADSCALE_OIDC_PKCE_ENABLED_KEY = "HEADSCALE_OIDC_PKCE_ENABLED"

HEADSCALE_OIDC_ENV_ORDER: tuple[str, ...] = (
    HEADSCALE_OIDC_ISSUER_KEY,
    HEADSCALE_OIDC_CLIENT_ID_KEY,
    HEADSCALE_OIDC_CLIENT_SECRET_KEY,
    HEADSCALE_OIDC_SCOPE_KEY,
    HEADSCALE_OIDC_EMAIL_VERIFIED_REQUIRED_KEY,
    HEADSCALE_OIDC_PKCE_ENABLED_KEY,
)

_MATRIX_OIDC_SCOPES = "openid profile email"
_HEADSCALE_OIDC_SCOPES = "openid profile email"
_HEADSCALE_OIDC_CALLBACK_PATH = "/oidc/callback"

# The secret pair rides the Dokploy env payload under neutral names (the
# artifact scan reads compose text; ADR 0006), same as the Gitea lane.
HEADSCALE_OIDC_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {HEADSCALE_OIDC_CLIENT_ID_KEY, HEADSCALE_OIDC_CLIENT_SECRET_KEY}
)
HEADSCALE_OIDC_PLACEHOLDER_NAMES: dict[str, str] = {
    HEADSCALE_OIDC_CLIENT_ID_KEY: "HEADSCALE_CASDOOR_CLIENT_ID",
    HEADSCALE_OIDC_CLIENT_SECRET_KEY: "HEADSCALE_CASDOOR_CLIENT_SECRET",
}
MATRIX_OIDC_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {MATRIX_OIDC_CLIENT_ID_KEY, MATRIX_OIDC_CLIENT_SECRET_KEY}
)
MATRIX_OIDC_PLACEHOLDER_NAMES: dict[str, str] = {
    MATRIX_OIDC_CLIENT_ID_KEY: "MATRIX_CASDOOR_CLIENT_ID",
    MATRIX_OIDC_CLIENT_SECRET_KEY: "MATRIX_CASDOOR_CLIENT_SECRET",
}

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
    filex_hostname: str = "",
    front_door: bool = False,
    litellm_hostname: str = "",
    matrix_hostname: str = "",
    headscale_hostname: str = "",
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
    only appears when its pack is enabled.
    """
    if not casdoor_planned or casdoor_hostname == "":
        return {}
    credentials = surface_credentials(state_dir)
    values: dict[str, str] = {}

    coder = credentials.get("coder") if "coder" in enabled_packs else None
    if coder is not None:
        values[CODER_OIDC_ISSUER_URL_KEY] = f"https://{casdoor_hostname}"
        if not front_door:
            # The rung-F email-domain pin: JIT-created accounts must carry
            # the stack's own domain. Under the front door this pin becomes
            # a trap — box-measured on the first flip: the human admin's IdP
            # email lives on the operator's mail domain, not the stack root,
            # and Coder answered "Unauthorized email" at the OIDC callback
            # for the OWNER. The door's own gate (self-signup OFF; every
            # person arrives through a wizard lane) is the real admission
            # control there, so the key simply stops rendering.
            values[CODER_OIDC_EMAIL_DOMAIN_KEY] = root_domain
        values[CODER_OIDC_CLIENT_ID_KEY] = coder.client_id
        values[CODER_OIDC_CLIENT_SECRET_KEY] = coder.client_secret
        values[CODER_OIDC_SCOPES_KEY] = _CODER_OIDC_SCOPES
        values[CODER_OIDC_SIGN_IN_TEXT_KEY] = _CODER_OIDC_SIGN_IN_TEXT
        if front_door:
            # CODER_DISABLE_PASSWORD_AUTH renders even here; the coder pack
            # defers it (never this key, always the IGNORE pair) until the
            # wizard's long-lived API token exists AND the owner account has
            # converted to the door's login type — the server must not weld
            # the password door while either human or lane still knocks that
            # way (a password-typed account answering an OIDC callback just
            # bounces "Incorrect login type"). The GitHub pair kills the
            # 2.40 built-in default provider (box-measured injection); it
            # carries no lockout risk, so it ships whenever the door does.
            values[CODER_DISABLE_PASSWORD_AUTH_KEY] = _GITEA_OIDC_TRUE
            values[CODER_OIDC_IGNORE_EMAIL_VERIFIED_KEY] = _GITEA_OIDC_TRUE
            values[CODER_OAUTH2_GITHUB_DEFAULT_KEY] = "false"

    filex = credentials.get("filex") if "filex" in enabled_packs else None
    if filex is not None and filex_hostname != "":
        # FileX's OIDC contract is zero-touch env (docs/SSO.md, v0.57+): the
        # env vars SEED a stored provider setting on first start; later env
        # changes need `filex settings reseed` + restart, which compose
        # redeploys do anyway. `local` stays in the driver list (break-glass
        # doctrine). TRUST_EMAIL is deliberate: our own IdP's id_token
        # carries no email_verified claim (the id_token is the JWT-full
        # lane; the userinfo whitelist is Name/Email/Groups), and every
        # address it speaks was wizard-seeded — exactly
        # the provider the docs say may be trusted. LOGOUT=local keeps the
        # IdP session on sign-out (the app row carries no post-logout
        # redirect yet; the IdP stays single-click for the other surfaces).
        values[FILEX_AUTH_DRIVERS_KEY] = _FILEX_AUTH_DRIVERS
        values[FILEX_OIDC_ISSUER_KEY] = f"https://{casdoor_hostname}"
        values[FILEX_OIDC_CLIENT_ID_KEY] = filex.client_id
        values[FILEX_OIDC_CLIENT_SECRET_KEY] = filex.client_secret
        values[FILEX_OIDC_REDIRECT_URL_KEY] = (
            f"https://{filex_hostname}{_FILEX_OIDC_CALLBACK_PATH}"
        )
        values[FILEX_OIDC_TRUST_EMAIL_KEY] = _GITEA_OIDC_TRUE
        values[FILEX_OIDC_LOGOUT_KEY] = _FILEX_OIDC_LOGOUT
        if front_door:
            values[FILEX_OIDC_AUTO_REDIRECT_KEY] = _GITEA_OIDC_TRUE

    litellm = credentials.get("litellm") if litellm_hostname != "" else None
    if litellm is not None:
        # LiteLLM's generic-OIDC lane (ADR 0018, workspec §G.5; env spellings
        # measured in-container at v1.83.14-stable): explicit endpoints (no
        # discovery fetch at boot needed), PKCE on (Casdoor answers S256 —
        # the same exchange the coder hop rides), and the claim pair the
        # userinfo endpoint answers under our tokenFields whitelist:
        # `preferred_username` carries the login, `email` the address
        # the align lane upserted the row under, so the SSO login ADOPTS that
        # row instead of minting a duplicate. The row's own existence is the
        # opt-in: seed_config emits it under LITELLM_SSO_ENABLED or — ADR
        # 0020's directive — whenever the front door ships. The endpoint trio
        # is the discovery document's, NOT a hand-write (box-measured
        # 2026-12-10): the token/userinfo paths are the /api-prefixed ones —
        # the plausible-looking /login/oauth/token and /login/oauth/userinfo
        # answers are Casdoor's SPA shell at HTTP 200 (static_filter rewrites
        # every unknown path), so a wrong spelling exchanges HTML, not JSON.
        values[LITELLM_GENERIC_AUTHORIZE_KEY] = f"https://{casdoor_hostname}/login/oauth/authorize"
        values[LITELLM_GENERIC_TOKEN_KEY] = f"https://{casdoor_hostname}/api/login/oauth/access_token"
        values[LITELLM_GENERIC_USERINFO_KEY] = f"https://{casdoor_hostname}/api/userinfo"
        values[LITELLM_GENERIC_CLIENT_ID_KEY] = litellm.client_id
        values[LITELLM_GENERIC_CLIENT_SECRET_KEY] = litellm.client_secret
        values[LITELLM_GENERIC_PKCE_KEY] = _GITEA_OIDC_TRUE
        values[LITELLM_GENERIC_SCOPE_KEY] = _LITELLM_GENERIC_SCOPE
        values[LITELLM_GENERIC_USER_ID_KEY] = _LITELLM_GENERIC_USER_ID_CLAIM
        values[LITELLM_GENERIC_USER_EMAIL_KEY] = _LITELLM_GENERIC_EMAIL_CLAIM
        # The exchange and the redirect_uri are pinned to the admin hostname;
        # PROXY_BASE_URL is what the callback builds the redirect from
        # (measured: /sso/get/ui_settings echoes it back to the login page).
        values[LITELLM_PROXY_BASE_URL_KEY] = f"https://{litellm_hostname}"
        if front_door:
            # The SSO-only lever (box-measured at the pin): the built login
            # page fetches the discovery endpoint and client-side redirects
            # /ui/login straight to /sso/key/generate when this reads true —
            # the username/password form never renders. UI_USERNAME stays in
            # the compose as the break-glass basic-auth lane (the /v2/login
            # endpoint lives behind the hidden form).
            values[LITELLM_AUTO_REDIRECT_KEY] = _GITEA_OIDC_TRUE

    gitea = credentials.get("gitea") if "gitea" in enabled_packs else None
    if gitea is not None:
        if front_door:
            # The inert nine step down (see the constants block): at the pin
            # the CLI lane owns the provider row, and the compose carries
            # only the two [service] keys that actually hide the form and
            # let the built-in bounce fire.
            values[GITEA_DISABLE_PASSWORD_FORM_KEY] = "false"
            values[GITEA_DISABLE_PASSKEY_KEY] = "false"
            # Box-measured roster pass (ADR 0020): this branch must NOT
            # return — the matrix and headscale blocks live BELOW it, and
            # an early return here made the front door (the mode this
            # branch only fires under) silently strip every surface added
            # after gitea. Fall through instead; the nine inert keys are
            # skipped by the else.
        else:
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

    matrix = credentials.get("matrix") if "matrix" in enabled_packs else None
    if matrix is not None and matrix_hostname != "":
        # Synapse speaks standard OIDC discovery, but the endpoints are
        # pinned explicitly (the SPA-shell trap the litellm block documents):
        # authorize rides the /login/oauth path, token and userinfo the
        # /api-prefixed answers. These values are DATA for the compose-side
        # config drop-in (see the block constants): Synapse's docker image
        # has no generic env-config lane, so the matrix backend renders them
        # into a --config-path YAML file at container boot.
        values[MATRIX_OIDC_ISSUER_KEY] = f"https://{casdoor_hostname}"
        values[MATRIX_OIDC_CLIENT_ID_KEY] = matrix.client_id
        values[MATRIX_OIDC_CLIENT_SECRET_KEY] = matrix.client_secret
        values[MATRIX_OIDC_AUTHORIZE_KEY] = f"https://{casdoor_hostname}/login/oauth/authorize"
        values[MATRIX_OIDC_TOKEN_KEY] = f"https://{casdoor_hostname}/api/login/oauth/access_token"
        values[MATRIX_OIDC_USERINFO_KEY] = f"https://{casdoor_hostname}/api/userinfo"
        values[MATRIX_OIDC_SCOPES_KEY] = _MATRIX_OIDC_SCOPES
        if front_door:
            values[MATRIX_FRONT_DOOR_KEY] = _GITEA_OIDC_TRUE

    headscale = credentials.get("headscale") if "headscale" in enabled_packs else None
    if headscale is not None and headscale_hostname != "":
        # The whole real surface at the v0.29.8 pin (see the constants
        # comment): issuer enables the provider and NO allowed_domains ship
        # (defect eleven — casdoor login is the gate, not an email-domain
        # allowlist). server_url needs no entry: the pack's base compose env
        # already pins it to the public hostname, and it anchors the derived
        # /oidc/callback redirect plus the state-cookie flags.
        values[HEADSCALE_OIDC_ISSUER_KEY] = f"https://{casdoor_hostname}"
        values[HEADSCALE_OIDC_CLIENT_ID_KEY] = headscale.client_id
        values[HEADSCALE_OIDC_CLIENT_SECRET_KEY] = headscale.client_secret
        values[HEADSCALE_OIDC_SCOPE_KEY] = _HEADSCALE_OIDC_SCOPES
        # Casdoor only flips emailVerified after an email/OTP verification
        # (casdoor#2568); headscale's default-true check would 401 every
        # pre-SMTP door account. Revisit when the SMTP batch lands.
        values[HEADSCALE_OIDC_EMAIL_VERIFIED_REQUIRED_KEY] = "false"
        # Casdoor advertises S256 (measured discovery doc); PKCE-hardened
        # since headscale 0.24.
        values[HEADSCALE_OIDC_PKCE_ENABLED_KEY] = _GITEA_OIDC_TRUE

    return values
