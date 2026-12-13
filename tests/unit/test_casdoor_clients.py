# ruff: noqa: E501
"""ADR 0020 rung F: the surface OIDC flip contract (casdoor/clients.py).

Two jobs. First, behavior: federated_surface_values emits a surface's OIDC
env values ONLY when the box plans casdoor AND the seed lane issued that
surface's client — every other combination renders exactly as the stack did
before the identity provider existed. Second, the literal-pin: the pack
catalog, pack env metadata, and the drift classifier spell the env keys as
literals (import cycles keep them out of reach of casdoor.clients), so a
contract test pins those literals to the constants the seed reader owns.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dokploy_wizard.casdoor.clients import (
    CODER_OIDC_ENV_ORDER,
    CODER_OIDC_SENSITIVE_KEYS,
    FILEX_OIDC_ENV_ORDER,
    FILEX_OIDC_PLACEHOLDER_NAMES,
    FILEX_OIDC_SENSITIVE_KEYS,
    GITEA_OIDC_ENV_ORDER,
    GITEA_OIDC_PLACEHOLDER_NAMES,
    GITEA_OIDC_SENSITIVE_KEYS,
    HEADSCALE_OIDC_ENV_ORDER,
    HEADSCALE_OIDC_PLACEHOLDER_NAMES,
    HEADSCALE_OIDC_SENSITIVE_KEYS,
    MATRIX_OIDC_ENV_ORDER,
    MATRIX_OIDC_PLACEHOLDER_NAMES,
    MATRIX_OIDC_SENSITIVE_KEYS,
    federated_surface_values,
)
from dokploy_wizard.lifecycle.changes import (
    _CODER_RUNTIME_ENV_KEYS,
    _FEDERATED_PACK_PHASES,
    _FILEX_FEDERATED_ENV_KEYS,
    _GITEA_FEDERATED_ENV_KEYS,
    _HEADSCALE_FEDERATED_ENV_KEYS,
    _MATRIX_FEDERATED_ENV_KEYS,
)
from dokploy_wizard.packs.catalog import get_pack_definition
from dokploy_wizard.packs.env_metadata import get_pack_env_metadata
from dokploy_wizard.state import write_casdoor_clients
from dokploy_wizard.state.models import CasdoorClientRecord, CasdoorClientsDocument

_STATE_NOW = "2026-12-09T00:00:00+00:00"


def _record(surface: str, *, client_id: str, client_secret: str) -> CasdoorClientRecord:
    return CasdoorClientRecord(
        surface=surface,
        app_name=f"app-{surface}",
        client_id=client_id,
        client_secret=client_secret,
        redirect_uris=(f"https://{surface}.example.com/callback",),
    )


def _seed(
    state_dir: Path, *records: CasdoorClientRecord, fingerprint: str | None = "ab12"
) -> None:
    write_casdoor_clients(
        state_dir,
        CasdoorClientsDocument(
            format_version=1,
            updated_at=_STATE_NOW,
            clients=tuple(records),
            cert_fingerprint=fingerprint,
        ),
    )


def _values(state_dir: Path, **overrides: Any) -> dict[str, str]:
    kwargs: dict[str, Any] = {
        "casdoor_planned": True,
        "casdoor_hostname": "auth.example.com",
        "root_domain": "example.com",
        "enabled_packs": ("coder", "gitea"),
    }
    kwargs.update(overrides)
    return federated_surface_values(state_dir, **kwargs)


# --- behavior ----------------------------------------------------------------


def test_casdoor_off_never_federates_even_with_a_stale_document(tmp_path: Path) -> None:
    # An opted-out box keeps its old clients document in state; the plan gate,
    # not the document, is what holds the flip off.
    _seed(
        tmp_path,
        _record("coder", client_id="cid", client_secret="csecret"),
        _record("gitea", client_id="gid", client_secret="gsecret"),
    )

    assert _values(tmp_path, casdoor_planned=False) == {}
    # The hostname is the plan's only source: no plan, no lie.
    assert _values(tmp_path, casdoor_planned=True, casdoor_hostname="") == {}


def test_pre_seed_box_emits_nothing(tmp_path: Path) -> None:
    # The normal fresh-install moment: casdoor is planned, the seed lane has
    # not run yet (shared-core applies before packs), so every pack renders
    # local-only until the document appears — mid-pass or on the next modify.
    assert _values(tmp_path) == {}


def test_federated_box_emits_both_surfaces_exactly(tmp_path: Path) -> None:
    _seed(
        tmp_path,
        _record("coder", client_id="cid", client_secret="csecret"),
        _record("gitea", client_id="gid", client_secret="gsecret"),
    )

    assert _values(tmp_path) == {
        "CODER_OIDC_ISSUER_URL": "https://auth.example.com",
        "CODER_OIDC_EMAIL_DOMAIN": "example.com",
        "CODER_OIDC_CLIENT_ID": "cid",
        "CODER_OIDC_CLIENT_SECRET": "csecret",
        "CODER_OIDC_SCOPES": "openid,profile,email",
        "CODER_OIDC_SIGN_IN_TEXT": "Sign in with Casdoor",
        "GITEA__openid-connect__casdoor__ENDPOINT": (
            "https://auth.example.com/.well-known/openid-configuration"
        ),
        "GITEA__openid-connect__casdoor__CLIENT_ID": "gid",
        "GITEA__openid-connect__casdoor__CLIENT_SECRET": "gsecret",
        "GITEA__openid-connect__casdoor__SCOPES": "openid profile email",
        "GITEA__openid-connect__casdoor__USERNAME": "preferred_username",
        "GITEA__openid-connect__casdoor__EMAIL": "email",
        "GITEA__openid-connect__casdoor__LINK_EXISTING_USER_BY_EMAIL": "true",
        "GITEA__openid-connect__casdoor__AUTO_PROVISION": "true",
        "GITEA__openid-connect__casdoor__BUTTON_TEXT": "Sign in with Casdoor",
    }


def test_only_enabled_surfaces_are_emitted(tmp_path: Path) -> None:
    _seed(
        tmp_path,
        _record("coder", client_id="cid", client_secret="csecret"),
        _record("gitea", client_id="gid", client_secret="gsecret"),
        _record("filex", client_id="fid", client_secret="fsecret"),
    )

    gitea_only = _values(tmp_path, enabled_packs=("gitea", "seaweedfs"))
    assert all(key.startswith("GITEA__") for key in gitea_only)
    # The render order also carries the front-door-only [service] pair; the
    # default (flag-off) posture emits the nine rung-F keys exactly.
    assert set(gitea_only) == set(GITEA_OIDC_ENV_ORDER) - {
        "GITEA__service__ENABLE_PASSWORD_SIGNIN_FORM",
        "GITEA__service__ENABLE_PASSKEY_AUTHENTICATION",
    }
    # The surface hostname is a required parameter for the FileX block (the
    # redirect URI is the callback the seed lane registered on its own
    # origin); without it the surface emits nothing even when enabled.
    assert _values(tmp_path, enabled_packs=("filex",)) == {}
    assert set(
        _values(tmp_path, enabled_packs=("filex",), filex_hostname="filex.example.com")
    ) == set(FILEX_OIDC_ENV_ORDER) - {"FILEX_OIDC_AUTO_REDIRECT"}


def test_front_door_ships_every_surface_together_not_just_the_first(
    tmp_path: Path,
) -> None:
    # Box-measured roster pass (ADR 0020): the gitea front-door branch once
    # `return values`-ed early, so under CASDOOR_FRONT_DOOR the matrix and
    # headscale blocks — appended BELOW it in the roster commit — were dead
    # code and the box deployed doorless composes with zero failing logs.
    # Every surface must ship in one call. Single-pack-per-call tests are
    # what let the ordering bug hide.
    _seed(
        tmp_path,
        _record("coder", client_id="cid", client_secret="csecret"),
        _record("gitea", client_id="gid", client_secret="gsecret"),
        _record("matrix", client_id="mid", client_secret="msecret"),
        _record("headscale", client_id="hid", client_secret="hsecret"),
    )

    values = _values(
        tmp_path,
        enabled_packs=("coder", "gitea", "matrix", "headscale"),
        front_door=True,
        matrix_hostname="matrix.example.com",
        headscale_hostname="headscale.example.com",
    )

    assert values["GITEA__service__ENABLE_PASSWORD_SIGNIN_FORM"] == "false"
    assert values["GITEA__service__ENABLE_PASSKEY_AUTHENTICATION"] == "false"
    assert values["MATRIX_CASDOOR_OIDC_CLIENT_ID"] == "mid"
    assert values["MATRIX_CASDOOR_OIDC_FRONT_DOOR"] == "true"
    assert values["HEADSCALE_OIDC_CLIENT_ID"] == "hid"
    # Defect eleven (measured 2026-12-13): the allowlist 401'd principals on
    # external email domains — casdoor login is the gate, so no allow-list env
    # renders for headscale on ANY flag combination.
    assert "HEADSCALE_OIDC_ALLOWED_DOMAINS" not in values


def test_front_door_flag_swaps_the_form_hide_keys(tmp_path: Path) -> None:
    """CASDOOR_FRONT_DOOR is one env line per surface, additive on coder/filex
    and a replacement on gitea (the inert nine step down for the two REAL
    [service] keys — ADR 0020 front-door addendum)."""
    _seed(
        tmp_path,
        _record("coder", client_id="cid", client_secret="csecret"),
        _record("gitea", client_id="gid", client_secret="gsecret"),
        _record("filex", client_id="fid", client_secret="fsecret"),
    )

    coder = _values(tmp_path, enabled_packs=("coder",), front_door=True)
    assert coder["CODER_DISABLE_PASSWORD_AUTH"] == "true"
    assert coder["CODER_OIDC_IGNORE_EMAIL_VERIFIED"] == "true"
    # 2.40 ships a built-in default GitHub provider (box-measured: zero
    # CODER_GITHUB_* env and the container still logged "injecting default
    # github external auth provider"); the door kills the login-button half.
    # The ExternalAuth half is deliberately NOT rendered — its documented env
    # spelling crashes the server at this pin (upstream #32721: every
    # CODER_EXTERNAL_AUTH_* variable is Atoi'd as a numbered provider, so any
    # value kills boot with "parse number").
    assert coder["CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE"] == "false"
    assert "CODER_EXTERNAL_AUTH_GITHUB_DEFAULT_PROVIDER_ENABLE" not in coder
    # The email-domain pin stops rendering under the front door: the IdP
    # roster is the gate, and a person whose email lives off the stack root
    # must not be answered "Unauthorized email" at their own callback
    # (box-measured on the first flip).
    assert "CODER_OIDC_EMAIL_DOMAIN" not in coder
    assert coder["CODER_OIDC_CLIENT_ID"] == "cid"  # the base block is untouched

    door_off = _values(tmp_path, enabled_packs=("coder",))
    assert door_off["CODER_OIDC_EMAIL_DOMAIN"] == "example.com"  # rung-F pin stays
    assert "CODER_DISABLE_PASSWORD_AUTH" not in door_off
    assert "CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE" not in door_off

    filex = _values(
        tmp_path,
        enabled_packs=("filex",),
        filex_hostname="filex.example.com",
        front_door=True,
    )
    assert filex["FILEX_OIDC_AUTO_REDIRECT"] == "true"
    assert filex["FILEX_AUTH_DRIVERS"] == "local,oidc"  # local stays (break-glass)

    gitea = _values(tmp_path, enabled_packs=("gitea",), front_door=True)
    assert gitea == {
        "GITEA__service__ENABLE_PASSWORD_SIGNIN_FORM": "false",
        "GITEA__service__ENABLE_PASSKEY_AUTHENTICATION": "false",
    }


def test_matrix_and_headscale_surfaces_render_only_with_their_pack_and_hostname(
    tmp_path: Path,
) -> None:
    # ADR 0020 rung F (matrix + headscale join the door): the two new surfaces
    # are hostname-scoped like FileX — the callback rides the surface's own
    # origin, so a missing hostname (pack off, plan gone) emits nothing.
    _seed(
        tmp_path,
        _record("matrix", client_id="mid", client_secret="msecret"),
        _record("headscale", client_id="hid", client_secret="hsecret"),
    )
    assert _values(tmp_path, enabled_packs=("matrix", "headscale")) == {}

    matrix = _values(
        tmp_path,
        enabled_packs=("matrix",),
        matrix_hostname="matrix.example.com",
    )
    # Roster-5 doc receipts: these are NOT a Synapse env lane (the image
    # reads a fixed allowlist only) — they are DATA for the compose config
    # drop-in that dokploy/matrix.py renders into the container boot script.
    assert matrix == {
        "MATRIX_CASDOOR_OIDC_ISSUER": "https://auth.example.com",
        "MATRIX_CASDOOR_OIDC_CLIENT_ID": "mid",
        "MATRIX_CASDOOR_OIDC_CLIENT_SECRET": "msecret",
        # The /api-prefixed exchange endpoints (the SPA-shell trap the
        # litellm block documents): NOT the plausible /login/oauth spellings.
        "MATRIX_CASDOOR_OIDC_AUTHORIZE_URL": (
            "https://auth.example.com/login/oauth/authorize"
        ),
        "MATRIX_CASDOOR_OIDC_TOKEN_URL": (
            "https://auth.example.com/api/login/oauth/access_token"
        ),
        "MATRIX_CASDOOR_OIDC_USERINFO_URL": "https://auth.example.com/api/userinfo",
        "MATRIX_CASDOOR_OIDC_SCOPES": "openid profile email",
    }
    headscale = _values(
        tmp_path,
        enabled_packs=("headscale",),
        headscale_hostname="headscale.example.com",
    )
    # The REAL viper key set at the v0.29.8 pin (the roster's first spellings
    # — PUBLIC_URL, SCOPES plural, MAP_USERS_*, EXCEPT_ATTRS — were invented
    # and silently ignored). server_url is the pack base env's own line; the
    # email-verified relax is casdoor#2568 until the SMTP batch lands.
    assert headscale == {
        "HEADSCALE_OIDC_ISSUER": "https://auth.example.com",
        "HEADSCALE_OIDC_CLIENT_ID": "hid",
        "HEADSCALE_OIDC_CLIENT_SECRET": "hsecret",
        "HEADSCALE_OIDC_SCOPE": "openid profile email",
        "HEADSCALE_OIDC_EMAIL_VERIFIED_REQUIRED": "false",
        "HEADSCALE_OIDC_PKCE_ENABLED": "true",
    }

    # The front door welds the pre-auth lanes off on both surfaces.
    matrix_door = _values(
        tmp_path,
        enabled_packs=("matrix",),
        matrix_hostname="matrix.example.com",
        front_door=True,
    )
    assert matrix_door["MATRIX_CASDOOR_OIDC_FRONT_DOOR"] == "true"
    headscale_door = _values(
        tmp_path,
        enabled_packs=("headscale",),
        headscale_hostname="headscale.example.com",
        front_door=True,
    )
    # No disable_regular_user_access exists in headscale either: with the
    # allowed-domains list deleted (defect eleven) the casdoor session itself
    # is the front door, and headscale offers no local-password lane to weld
    # off — OIDC is its only login surface.
    assert "HEADSCALE_OIDC_ALLOWED_DOMAINS" not in headscale_door


def test_credentials_pass_through_verbatim_under_server_wins(tmp_path: Path) -> None:
    # The document carries what Casdoor actually holds (adoption doctrine):
    # whatever the server won, that exact string is what surfaces compose.
    _seed(
        tmp_path,
        _record("coder", client_id="server-rotated-id", client_secret="server-rotated-secret"),
    )

    values = _values(tmp_path, enabled_packs=("coder",))
    assert values["CODER_OIDC_CLIENT_ID"] == "server-rotated-id"
    assert values["CODER_OIDC_CLIENT_SECRET"] == "server-rotated-secret"


def test_filex_block_carries_the_measured_oidc_contract(tmp_path: Path) -> None:
    # The redirect URI is the callback route MEASURED on the box (400 asks
    # for code/state); TRUST_EMAIL is deliberate for our own wizard-seeded
    # addresses; LOGOUT=local until the app row registers post-logout URIs.
    _seed(tmp_path, _record("filex", client_id="fid", client_secret="fsecret"))

    assert _values(
        tmp_path,
        enabled_packs=("filex",),
        filex_hostname="filex.example.com",
    ) == {
        "FILEX_AUTH_DRIVERS": "local,oidc",
        "FILEX_OIDC_ISSUER": "https://auth.example.com",
        "FILEX_OIDC_CLIENT_ID": "fid",
        "FILEX_OIDC_CLIENT_SECRET": "fsecret",
        "FILEX_OIDC_REDIRECT_URL": "https://filex.example.com/api/auth/oidc/callback",
        "FILEX_OIDC_TRUST_EMAIL": "true",
        "FILEX_OIDC_LOGOUT": "local",
    }
    # A casdoor box WITHOUT the filex pack emits nothing for it.
    assert _values(tmp_path, filex_hostname="filex.example.com") == {}


# --- literal-pin contract -----------------------------------------------------


def test_catalog_spellings_match_the_clients_constants() -> None:
    coder_keys = set(get_pack_definition("coder").mutable_env_keys)
    assert set(CODER_OIDC_ENV_ORDER) <= coder_keys
    assert set(get_pack_definition("gitea").mutable_env_keys) == set(GITEA_OIDC_ENV_ORDER)
    assert set(get_pack_definition("filex").mutable_env_keys) == set(FILEX_OIDC_ENV_ORDER)
    # ADR 0020 rung F (matrix + headscale join the door).
    assert set(get_pack_definition("matrix").mutable_env_keys) == set(MATRIX_OIDC_ENV_ORDER)
    assert set(get_pack_definition("headscale").mutable_env_keys) == set(
        HEADSCALE_OIDC_ENV_ORDER
    )


def test_env_metadata_coverage_and_sensitivity_match() -> None:
    for key in CODER_OIDC_ENV_ORDER:
        metadata = get_pack_env_metadata("coder", key)
        assert metadata.sensitive is (key in CODER_OIDC_SENSITIVE_KEYS)
        assert metadata.owner == "coder"
        assert metadata.target_service_suffixes == ("coder",)
    for key in GITEA_OIDC_ENV_ORDER:
        metadata = get_pack_env_metadata("gitea", key)
        assert metadata.sensitive is (key in GITEA_OIDC_SENSITIVE_KEYS)
        assert metadata.owner == "gitea"
        assert metadata.target_service_suffixes == ("gitea",)
        # Hyphenated env-to-ini keys cannot be compose interpolation names;
        # the view carries exactly the placeholder the renderer emits.
        assert metadata.canonical_placeholder_name == GITEA_OIDC_PLACEHOLDER_NAMES.get(key, key)
    for key in FILEX_OIDC_ENV_ORDER:
        metadata = get_pack_env_metadata("filex", key)
        assert metadata.sensitive is (key in FILEX_OIDC_SENSITIVE_KEYS)
        assert metadata.owner == "filex"
        assert metadata.target_service_suffixes == ("filex",)
        # FileX's names are plain SNAKE_CASE: the placeholder is the key.
        assert metadata.canonical_placeholder_name == FILEX_OIDC_PLACEHOLDER_NAMES.get(key, key)
    for pack, order, sensitive, placeholders in (
        ("matrix", MATRIX_OIDC_ENV_ORDER, MATRIX_OIDC_SENSITIVE_KEYS, MATRIX_OIDC_PLACEHOLDER_NAMES),
        ("headscale", HEADSCALE_OIDC_ENV_ORDER, HEADSCALE_OIDC_SENSITIVE_KEYS, HEADSCALE_OIDC_PLACEHOLDER_NAMES),
    ):
        # ADR 0020 rung F (matrix + headscale): the secret pair rides neutral
        # payload names (dokploy/casdoor_env.py), the rest is public.
        for key in order:
            metadata = get_pack_env_metadata(pack, key)
            assert metadata.sensitive is (key in sensitive)
            assert metadata.owner == pack
            assert metadata.target_service_suffixes == (pack,)
            assert metadata.canonical_placeholder_name == placeholders.get(key, key)


def test_classifier_folds_the_oidc_keys_to_their_pack_phases() -> None:
    assert set(CODER_OIDC_ENV_ORDER) <= _CODER_RUNTIME_ENV_KEYS
    assert _GITEA_FEDERATED_ENV_KEYS == set(GITEA_OIDC_ENV_ORDER)
    assert _FILEX_FEDERATED_ENV_KEYS == set(FILEX_OIDC_ENV_ORDER)
    # ADR 0020 rung F (matrix + headscale join the door).
    assert _MATRIX_FEDERATED_ENV_KEYS == set(MATRIX_OIDC_ENV_ORDER)
    assert _HEADSCALE_FEDERATED_ENV_KEYS == set(HEADSCALE_OIDC_ENV_ORDER)
    assert _FEDERATED_PACK_PHASES == {"coder", "gitea", "filex", "matrix", "headscale", "moodle"}


def test_litellm_generic_oidc_block_ships_for_its_row(tmp_path: Path) -> None:
    # ADR 0020 directive: LiteLLM's login rides the door too. The row's own
    # existence is the opt-in (seed_config emits it under LITELLM_SSO_ENABLED
    # or the door), the endpoints are the measured Casdoor spellings, and the
    # claim pair answers the userinfo whitelist (preferred_username=login,
    # email=address; correction 13).
    from dokploy_wizard.casdoor.clients import LITELLM_SSO_ENV_ORDER

    _seed(tmp_path, _record("litellm", client_id="lcid", client_secret="lcsec"))
    values = _values(
        tmp_path, enabled_packs=(), litellm_hostname="litellm.example.com"
    )
    assert values["GENERIC_AUTHORIZATION_ENDPOINT"] == (
        "https://auth.example.com/login/oauth/authorize"
    )
    assert values["GENERIC_TOKEN_ENDPOINT"] == (
        "https://auth.example.com/api/login/oauth/access_token"
    )
    assert values["GENERIC_USERINFO_ENDPOINT"] == "https://auth.example.com/api/userinfo"
    assert values["GENERIC_CLIENT_ID"] == "lcid"
    assert values["GENERIC_CLIENT_SECRET"] == "lcsec"
    assert values["GENERIC_CLIENT_USE_PKCE"] == "true"
    assert values["GENERIC_SCOPE"] == "openid profile email"
    assert values["GENERIC_USER_ID_ATTRIBUTE"] == "preferred_username"
    assert values["GENERIC_USER_EMAIL_ATTRIBUTE"] == "email"
    assert values["PROXY_BASE_URL"] == "https://litellm.example.com"
    # Door-off selective opt-in keeps the username/password form alongside
    # the SSO button; only the door hides it.
    assert "AUTO_REDIRECT_UI_LOGIN_TO_SSO" not in values
    assert set(values) == set(LITELLM_SSO_ENV_ORDER) - {"AUTO_REDIRECT_UI_LOGIN_TO_SSO"}

    door_values = _values(
        tmp_path,
        enabled_packs=(),
        litellm_hostname="litellm.example.com",
        front_door=True,
    )
    assert door_values["AUTO_REDIRECT_UI_LOGIN_TO_SSO"] == "true"
    assert set(door_values) == set(LITELLM_SSO_ENV_ORDER)


def test_litellm_block_needs_both_the_row_and_the_admin_hostname(tmp_path: Path) -> None:
    _seed(tmp_path, _record("litellm", client_id="lcid", client_secret="lcsec"))
    # No admin hostname (the shared-core plan carries none): no lines.
    assert not any(
        key.startswith("GENERIC_") for key in _values(tmp_path, enabled_packs=())
    )
    # No row: the surface renders exactly as before the door existed.
    _seed(tmp_path, _record("coder", client_id="ccid", client_secret="csecret"))
    values = _values(
        tmp_path, enabled_packs=("coder",), litellm_hostname="litellm.example.com"
    )
    assert not any(key.startswith("GENERIC_") for key in values)
