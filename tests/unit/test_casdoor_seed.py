# ruff: noqa: E501
"""ADR 0020 rung E: the Casdoor seed lane.

Covers the REST client against a scripted fake transport, the idempotent
get-or-create seeding flow against an in-memory fake of the CasdoorApi
protocol, the env-driven seed-config chokepoint, the two new state documents
and their store files, and the shared-core backend's reconcile_casdoor_runtime
lane (health wait, built-in sign-in, state persistence).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import bcrypt
import pytest

from dokploy_wizard.casdoor.client import CasdoorClient, CasdoorError, CasdoorResponseError
from dokploy_wizard.casdoor.seed import (
    CasdoorSeedConfig,
    CasdoorSmtp,
    CasdoorSocial,
    CasdoorSurfaceClient,
    cert_fingerprint,
    derived_secret,
    desired_application,
    desired_organization,
    seed_casdoor,
)
from dokploy_wizard.casdoor.seed_config import build_casdoor_seed_config
from dokploy_wizard.core.planner import build_shared_core_plan
from dokploy_wizard.core.reconciler import SharedCoreError
from dokploy_wizard.dokploy import shared_core
from dokploy_wizard.dokploy.shared_core import (
    DokploySharedCoreBackend,
    _shared_core_generated_secret,
)
from dokploy_wizard.state import (
    STATE_FORMAT_VERSION,
    RawEnvInput,
    StateValidationError,
    resolve_desired_state,
    write_casdoor_clients,
    write_casdoor_provisioner,
)
from dokploy_wizard.state.models import (
    CasdoorClientRecord,
    CasdoorClientsDocument,
    CasdoorProvisionerDocument,
)
from dokploy_wizard.state.store import load_casdoor_clients, load_casdoor_provisioner

from .fake_dokploy import FakeDokployApiClient

CLIENT_BASE = "https://auth.example.test"
STACK = "openmerge-me"
CASDOOR_SERVICE = "openmerge-me-shared-casdoor"

CODER_CALLBACK = "https://coder.example.com/api/v2/users/oidc/callback"
GITEA_CALLBACK = "https://gitea.example.com/user/oauth2/casdoor/callback"
FILEX_CALLBACK = "https://filex.example.com/api/auth/oidc/callback"
LITELLM_CALLBACK = "https://litellm.example.com/sso/callback"
MATRIX_CALLBACK = "https://matrix.example.com/_synapse/client/oidc/callback"
MOODLE_CALLBACK = "https://moodle.example.com/admin/oauth2callback.php"
HEADSCALE_CALLBACK = "https://headscale.example.com/oidc/callback"


def _ok_body(data: Any = None, *, msg: str = "") -> bytes:
    return json.dumps({"status": "ok", "data": data, "msg": msg}).encode("utf-8")


# --- CasdoorClient over a scripted transport ------------------------------------


@dataclass
class _TransportSpy:
    """Scripted (status, headers, body) queue recording every request."""

    responses: list[tuple[int, Mapping[str, str], bytes]]
    requests: list[tuple[str, str, Mapping[str, str], bytes | None]] = field(default_factory=list)

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> tuple[int, Mapping[str, str], bytes]:
        self.requests.append((method, url, dict(headers), body))
        if not self.responses:
            raise AssertionError("scripted Casdoor transport ran out of responses")
        return self.responses.pop(0)


def _client(*responses: tuple[int, Mapping[str, str], bytes]) -> tuple[CasdoorClient, _TransportSpy]:
    spy = _TransportSpy(list(responses))
    return CasdoorClient(base_url=CLIENT_BASE, transport=spy), spy


def test_sign_in_captures_the_session_cookie_and_later_calls_carry_it() -> None:
    client, spy = _client(
        (200, {"Set-Cookie": "casdoor_session_id=session-42; Path=/; HttpOnly"}, _ok_body({"success": True})),
        (200, {}, _ok_body({"name": "acme"})),
    )

    assert client.sign_in(organization="built-in", username="admin", password="init-pw") is True
    assert client.signed_in is True

    client.get_organization("acme")
    _method, url, headers, _body = spy.requests[1]
    # Box-measured (v4.35.0): every row id is "owner/name" — orgs live under the
    # literal owner "admin", so the read addresses admin/acme.
    assert url == f"{CLIENT_BASE}/api/get-organization?id=admin%2Facme"
    assert headers["Cookie"] == "casdoor_session_id=session-42"


def test_sign_in_posts_a_form_login_against_the_built_in_app() -> None:
    client, spy = _client((200, {}, _ok_body({"success": True})))

    assert client.sign_in(organization="built-in", username="admin", password="init-pw") is True

    method, url, headers, body = spy.requests[0]
    assert method == "POST"
    assert url == f"{CLIENT_BASE}/api/login"
    assert headers["Content-Type"] == "application/json"
    assert body is not None
    assert json.loads(body) == {
        "application": "app-built-in",
        "organization": "built-in",
        "username": "admin",
        "password": "init-pw",
        "type": "login",
        "name": "admin",
    }
    # The cookie jar is empty before the login: the request carries no Cookie.
    assert "Cookie" not in headers


def test_sign_in_reports_false_when_the_envelope_is_not_ok() -> None:
    client, _spy = _client((200, {}, json.dumps({"status": "fail", "msg": "wrong password"}).encode()))

    assert client.sign_in(organization="built-in", username="admin", password="nope") is False


def test_get_organization_returns_the_row_when_present() -> None:
    client, _spy = _client((200, {}, _ok_body({"name": "acme", "displayName": "Acme"})))

    assert client.get_organization("acme") == {"name": "acme", "displayName": "Acme"}


def test_get_organization_returns_none_on_a_404_error_envelope() -> None:
    client, _spy = _client(
        (404, {}, json.dumps({"status": "error", "msg": "organization not found"}).encode())
    )

    assert client.get_organization("acme") is None


def test_get_organization_surfaces_a_loud_rejection_that_is_not_a_miss() -> None:
    client, _spy = _client((403, {}, json.dumps({"status": "error", "msg": "permission denied"}).encode()))

    with pytest.raises(CasdoorResponseError, match="permission denied") as excinfo:
        client.get_organization("acme")
    assert excinfo.value.status_code == 403


def test_add_organization_posts_the_payload_as_json() -> None:
    client, spy = _client((200, {}, _ok_body(True)))

    client.add_organization({"name": "acme", "displayName": "Acme"})

    method, url, headers, body = spy.requests[0]
    assert method == "POST"
    assert url == f"{CLIENT_BASE}/api/add-organization"
    assert headers["Content-Type"] == "application/json"
    assert headers["Accept"] == "application/json"
    assert body is not None
    assert json.loads(body) == {"name": "acme", "displayName": "Acme"}


def test_error_envelope_raises_casdoor_response_error_carrying_the_status() -> None:
    client, _spy = _client((400, {}, json.dumps({"status": "error", "msg": "bad request"}).encode()))

    with pytest.raises(CasdoorResponseError, match="Casdoor rejected POST /api/add-organization") as excinfo:
        client.add_organization({"name": "acme"})
    assert isinstance(excinfo.value, CasdoorError)
    assert excinfo.value.status_code == 400


def test_non_json_answer_raises_casdoor_response_error() -> None:
    client, _spy = _client((502, {}, b"<html>bad gateway</html>"))

    with pytest.raises(CasdoorResponseError, match="non-JSON body \\(HTTP 502\\)"):
        client.get_organization("acme")


def test_off_contract_json_answer_raises_casdoor_response_error() -> None:
    client, _spy = _client((200, {}, b'[{"unexpected": "array"}]'))

    with pytest.raises(CasdoorResponseError, match="off-contract"):
        client.get_organization("acme")


def test_error_status_alone_raises_with_the_http_code() -> None:
    client, _spy = _client((500, {}, _ok_body(None)))

    with pytest.raises(CasdoorResponseError, match="HTTP 500") as excinfo:
        client.add_organization({"name": "acme"})
    assert excinfo.value.status_code == 500


def test_health_is_true_only_for_the_ok_envelope() -> None:
    client, spy = _client((200, {}, _ok_body()))

    assert client.health() is True
    method, url, _headers, body = spy.requests[0]
    assert method == "GET"
    assert url == f"{CLIENT_BASE}/api/health"
    assert body is None


@pytest.mark.parametrize(
    ("status", "raw"),
    [(200, b"ok"), (200, b'{"status":"degraded"}'), (500, None)],
)
def test_health_is_false_on_garbage_off_ok_or_error_status(status: int, raw: bytes | None) -> None:
    client, _spy = _client((status, {}, raw if raw is not None else _ok_body()))

    assert client.health() is False


def test_get_user_addresses_the_owner_name_id_convention() -> None:
    client, spy = _client((200, {}, _ok_body({"name": "bob"})), (200, {}, _ok_body({"name": "smtp-dokploy-wizard"})))

    assert client.get_user("acme", "bob") == {"name": "bob"}
    assert client.get_provider("admin", "smtp-dokploy-wizard") == {"name": "smtp-dokploy-wizard"}

    assert spy.requests[0][1] == f"{CLIENT_BASE}/api/get-user?id=acme%2Fbob"
    assert spy.requests[1][1] == f"{CLIENT_BASE}/api/get-provider?id=admin%2Fsmtp-dokploy-wizard"


def test_get_application_takes_the_bare_name_and_keys_the_admin_id() -> None:
    client, spy = _client((200, {}, _ok_body({"name": "app-coder"})))

    # Box-measured: the server normalizes every app row's owner to "admin" on
    # add, so the call takes ONLY the name and addresses admin/<name>.
    assert client.get_application("app-coder") == {"name": "app-coder"}
    assert spy.requests[0][1] == f"{CLIENT_BASE}/api/get-application?id=admin%2Fapp-coder"


def test_set_user_field_posts_the_columns_lane_with_the_org_name_id() -> None:
    client, spy = _client(
        (200, {}, _ok_body(True)),
        (200, {}, _ok_body(True)),
    )

    client.set_user_field(organization="acme", name="admin", field="password", value="new-pw")

    method, url, _headers, body = spy.requests[0]
    assert method == "POST"
    # Box-measured (v4.35.0): the field-suffixed /api/update-user/<field> route
    # does NOT exist at the pin, and an update-user WITHOUT a `columns` query
    # answers "ok" while applying NOTHING (the seeded password never moved).
    # The real lane is POST /api/update-user?id=<org>/<name>&columns=<fields>
    # with those fields on the body row — and a password edit must carry
    # passwordType along so the verbatim-stored digest is honored.
    assert url == f"{CLIENT_BASE}/api/update-user?columns=password%2CpasswordType&id=acme%2Fadmin"
    assert body is not None
    assert json.loads(body) == {
        "owner": "acme",
        "name": "admin",
        "password": "new-pw",
        "passwordType": "bcrypt",
    }

    # A non-password field rides the same lane with just its own column.
    client.set_user_field(organization="acme", name="admin", field="properties", value={})
    _method, url, _headers, body = spy.requests[1]
    assert url == f"{CLIENT_BASE}/api/update-user?columns=properties&id=acme%2Fadmin"
    assert body is not None
    assert json.loads(body) == {"owner": "acme", "name": "admin", "properties": {}}


# --- seed_casdoor over the in-memory fake API -----------------------------------

CERT_PEM_A = "-----BEGIN CERTIFICATE-----\nPEM-A\n-----END CERTIFICATE-----"
CERT_PEM_B = "-----BEGIN CERTIFICATE-----\nPEM-B\n-----END CERTIFICATE-----"


def _expected_fingerprint(material: str) -> str:
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


@dataclass
class _FakeCasdoorApi:
    """Dict-backed CasdoorRuntimeApi double: an in-memory store plus call log.

    Writes mirror the box-measured v4.35.0 server closely enough to exercise
    the seed lane's get-or-create and drift logic: adds store the payload,
    updates key on the row-name argument (the client carries owner/name in the
    QUERY id) and merge into the stored row, and application rows come back
    with the owner normalized to literal "admin" — the body's owner is silently
    rewritten (measured), while the login/signup scope stays the row's
    `organization` field."""

    organizations: dict[str, dict[str, Any]] = field(default_factory=dict)
    # org -> login -> stored user row
    users: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    applications: dict[str, dict[str, Any]] = field(default_factory=dict)
    # "owner/name" -> stored provider row
    providers: dict[str, dict[str, Any]] = field(default_factory=dict)
    # "owner/name" -> stored group row (rung K)
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    cert: dict[str, Any] | None = field(default_factory=lambda: {"certificate": CERT_PEM_A})
    calls: list[tuple[str, Any]] = field(default_factory=list)
    sign_ins: list[dict[str, str]] = field(default_factory=list)
    health_ok: bool = True
    sign_in_ok: bool = True
    health_checks: int = 0
    seed_error: CasdoorError | None = None

    @property
    def mutations(self) -> list[tuple[str, Any]]:
        return [call for call in self.calls if call[0].startswith(("add_", "update_"))]

    def _record(self, name: str, payload: Any = None) -> None:
        self.calls.append((name, payload))

    # -- runtime surface ------------------------------------------------------

    def health(self) -> bool:
        self.health_checks += 1
        return self.health_ok

    def sign_in(self, *, organization: str, username: str, password: str) -> bool:
        self.sign_ins.append({"organization": organization, "username": username, "password": password})
        return self.sign_in_ok

    # -- CasdoorApi surface -----------------------------------------------------

    def get_organization(self, name: str) -> dict[str, Any] | None:
        self._record("get_organization", name)
        if self.seed_error is not None:
            raise self.seed_error
        return self.organizations.get(name)

    def add_organization(self, organization: Mapping[str, Any]) -> None:
        self._record("add_organization", dict(organization))
        self.organizations[organization["name"]] = dict(organization)

    def update_organization(self, name: str, organization: Mapping[str, Any]) -> None:
        # The update keys on the row name (client: ?id=admin/<name>); the body
        # must be the full merged row, so the fake records it whole.
        self._record("update_organization", {"name": name, "body": dict(organization)})
        self.organizations[name].update(organization)

    def get_user(self, organization: str, name: str) -> dict[str, Any] | None:
        self._record("get_user", f"{organization}/{name}")
        return self.users.get(organization, {}).get(name)

    def add_user(self, user: Mapping[str, Any]) -> None:
        self._record("add_user", dict(user))
        self.users.setdefault(user["owner"], {})[user["name"]] = dict(user)

    def update_user(self, user: Mapping[str, Any]) -> None:
        self._record("update_user", dict(user))
        self.users[user["owner"]][user["name"]].update(user)

    def list_users(self, organization: str) -> tuple[dict[str, Any], ...]:
        return tuple(self.users.get(organization, {}).values())

    def get_application(self, name: str) -> dict[str, Any] | None:
        self._record("get_application", name)
        return self.applications.get(name)

    def add_application(self, application: Mapping[str, Any]) -> None:
        self._record("add_application", dict(application))
        # Box-measured: the server rewrites the body's owner to the literal
        # "admin"; the wizard-sent owner (<org>) only survives in the call log.
        self.applications[application["name"]] = {**application, "owner": "admin"}

    def update_application(self, name: str, application: Mapping[str, Any]) -> None:
        # Query-id-keyed, full-row body (sparse bodies drop relations — measured).
        self._record("update_application", {"name": name, "body": dict(application)})
        self.applications[name].update({**application, "owner": "admin"})

    def get_provider(self, owner: str, name: str) -> dict[str, Any] | None:
        self._record("get_provider", f"{owner}/{name}")
        return self.providers.get(f"{owner}/{name}")

    def add_provider(self, provider: Mapping[str, Any]) -> None:
        self._record("add_provider", dict(provider))
        self.providers[f"{provider['owner']}/{provider['name']}"] = dict(provider)

    def update_provider(self, provider: Mapping[str, Any]) -> None:
        self._record("update_provider", dict(provider))
        self.providers[f"{provider['owner']}/{provider['name']}"].update(provider)

    def get_group(self, organization: str, name: str) -> dict[str, Any] | None:
        self._record("get_group", f"{organization}/{name}")
        return self.groups.get(f"{organization}/{name}")

    def add_group(self, group: Mapping[str, Any]) -> None:
        self._record("add_group", dict(group))
        self.groups[f"{group['owner']}/{group['name']}"] = dict(group)

    def update_group(self, organization: str, name: str, group: Mapping[str, Any]) -> None:
        self._record("update_group", {"id": f"{organization}/{name}", "body": dict(group)})
        self.groups[f"{organization}/{name}"].update(group)

    def set_user_field(self, *, organization: str, name: str, field: str, value: Any) -> None:
        self._record(
            "set_user_field",
            {"organization": organization, "name": name, "field": field, "value": value},
        )
        # The columns lane names Go fields ("Groups"); the stored row carries
        # the JSON spelling — the fake keeps that casing faithful.
        key = field[:1].lower() + field[1:]
        self.users[organization][name][key] = value

    def get_cert(self, owner: str, name: str = "cert-built-in") -> dict[str, Any] | None:
        self._record("get_cert", f"{owner}/{name}")
        return self.cert


def _seed_config(**overrides: Any) -> CasdoorSeedConfig:
    base: dict[str, Any] = {
        "organization": "acme",
        "display_name": "example.com",
        "origin": "https://auth.example.com",
        "admin_email": "ops@example.com",
        "admin_login": "ops",
        "admin_password": "admin-pw",
        "clients": (CasdoorSurfaceClient(surface="coder", redirect_uris=(CODER_CALLBACK,)),),
    }
    base.update(overrides)
    return CasdoorSeedConfig(**base)


def _full_smtp(password: str = "smtp-pw") -> CasdoorSmtp:
    return CasdoorSmtp(
        host="mail.example.com",
        port=587,
        username="bot",
        password=password,
        from_address="bot@example.com",
    )


def _existing_box(api: _FakeCasdoorApi, config: CasdoorSeedConfig) -> None:
    """Pre-seed the fake with exactly what the desired state asks for."""

    api.organizations[config.organization] = desired_organization(config)
    api.users.setdefault(config.organization, {})[config.admin_login] = {
        "owner": config.organization,
        "name": config.admin_login,
        "password": "server-hash",
    }
    for client in config.clients:
        api.applications[f"app-{client.surface}"] = {
            "owner": "admin",  # server-stamped on add (measured)
            "name": f"app-{client.surface}",
            "organization": config.organization,
            # Measured key spelling: clientId with a lowercase d.
            "clientId": derived_secret(f"casdoor-client-id-{client.surface}"),
            "clientSecret": derived_secret(f"casdoor-client-secret-{client.surface}"),
            "redirectUris": list(client.redirect_uris),
            "grantTypes": ["authorization_code", "refresh_token"],
            "responseTypes": ["code"],
            "tokenFormat": "JWT",
        }


def _seeded_first_pass_api() -> _FakeCasdoorApi:
    api = _FakeCasdoorApi()
    config = _seed_config(smtp=_full_smtp())
    seed_casdoor(api, config)
    return api


def test_first_seed_pass_creates_organization_admin_clients_and_providers() -> None:
    api = _FakeCasdoorApi()
    config = _seed_config(
        smtp=_full_smtp(),
        social=(CasdoorSocial(kind="Google", client_id="gid", client_secret="gsecret"),),
    )

    result = seed_casdoor(api, config)

    assert result.outcome == "applied"
    # Box-measured ordering: organization -> applications -> USERS -> providers.
    # Casdoor refuses add-user into an org that carries no application, so the
    # app rows must precede the people rows.
    assert [name for name, _payload in api.calls if name.startswith("add_")] == [
        "add_organization",
        "add_application",
        "add_user",
        "add_provider",
        "add_provider",
    ]

    org = api.organizations["acme"]
    assert org["owner"] == "admin"  # orgs live under the literal admin owner
    assert org["displayName"] == "example.com"
    assert org["websiteUrl"] == "https://auth.example.com"
    assert org["passwordType"] == "bcrypt"
    # Measured: the org row carries NO signup or verified-email toggle — v4
    # moved signup to the application (pinned below) and verification rides the
    # user row (emailVerified).
    assert "enableSignup" not in org
    assert "enableVerifiedEmail" not in org
    assert org["passwordOptions"] == ["AtLeast6"]
    assert org["countryCodes"] == ["1"]
    assert org["initScore"] == 2000

    admin = api.users["acme"]["ops"]
    assert admin["id"] == "acme/ops"
    assert admin["email"] == "ops@example.com"
    assert admin["emailVerified"] is True
    assert admin["isAdmin"] is True
    # Measured: every user row is type "normal-user" — the console role is the
    # isAdmin flag, not the type field.
    assert admin["type"] == "normal-user"
    assert admin["passwordType"] == "bcrypt"
    # Measured (verbatim-store): with passwordType "bcrypt" Casdoor stores the
    # password field AS the hash — the lane ships a real bcrypt digest, never
    # plaintext (a plaintext seed answered wrong-password on every login).
    assert admin["password"] != "admin-pw"
    assert admin["password"].startswith("$2b$")
    assert bcrypt.checkpw(b"admin-pw", admin["password"].encode("utf-8"))
    assert admin["properties"] == {"managed-by": "dokploy-wizard"}

    app = [payload for name, payload in api.calls if name == "add_application"][0]
    assert app["owner"] == "acme"  # the wizard sends the org-owned body...
    # ...and the row's `organization` field — not the owner — is the login/signup
    # scope the add-user gate reads.
    assert app["organization"] == "acme"
    assert app["category"] == "Login"
    # Measured key spelling: clientId/clientSecret with a lowercase d.
    assert app["clientId"] == derived_secret("casdoor-client-id-coder")
    assert app["clientSecret"] == derived_secret("casdoor-client-secret-coder")
    assert app["redirectUris"] == [CODER_CALLBACK]
    assert app["grantTypes"] == ["authorization_code", "refresh_token"]
    assert app["responseTypes"] == ["code"]
    assert app["tokenFormat"] == "JWT"
    assert app["tokenFields"] == ["Name", "Email", "Groups"]
    # S-5 at its measured home: self-signup OFF on the application row.
    assert app["enableSignUp"] is False
    assert app["disableSelfSignup"] is True
    # signinMethods is a list of objects at the pin, and the email-OTP method is
    # spelled exactly "Verification code".
    assert app["signinMethods"] == [
        {"name": "Password", "displayName": "Password", "rule": "All"},
        {"name": "Verification code", "displayName": "Verification code", "rule": "All"},
    ]
    # Social rows ride the app as FULL provider objects (rule "Last" = after
    # password login, never replacing it) and auto-signin follows them.
    assert app["providers"] == [
        {
            "owner": "acme",
            "name": "oauth-google",
            "canSignUp": False,
            "canSignIn": True,
            "canUnlink": True,
            "bindingRule": None,
            "countryCodes": None,
            "prompted": False,
            "signupGroup": "",
            "rule": "Last",
            "skipMfa": False,
            "provider": {"owner": "acme", "name": "oauth-google"},
        }
    ]
    assert app["enableAutoSignin"] is True
    # The server rewrites the body owner to the literal "admin" (measured on
    # add; mirrored by the fake) — only the query id moves the row.
    assert api.applications["app-coder"]["owner"] == "admin"
    assert result.clients[0].client_id == derived_secret("casdoor-client-id-coder")
    assert result.clients[0].app_name == "app-coder"
    assert result.clients[0].redirect_uris == (CODER_CALLBACK,)

    smtp_provider = api.providers["admin/smtp-dokploy-wizard"]
    assert smtp_provider["category"] == "Email"
    assert smtp_provider["type"] == "Self"
    assert smtp_provider["method"] == "SMTP"
    # Measured: host and port are SEPARATE fields (no host:port concat), there
    # is no `user` field — the SMTP username rides clientId (Casdoor's Email
    # provider convention) — and `state` replaced the enable bool at v4.
    assert smtp_provider["host"] == "mail.example.com"
    assert smtp_provider["port"] == 587
    assert "user" not in smtp_provider
    assert smtp_provider["clientId"] == "bot"
    assert smtp_provider["clientSecret"] == "smtp-pw"
    assert "enable" not in smtp_provider
    assert smtp_provider["state"] == "Active"

    google = api.providers["acme/oauth-google"]
    assert google["owner"] == "acme"
    assert google["category"] == "OAuth"
    assert google["type"] == "Google"
    assert google["clientId"] == "gid"
    assert google["clientSecret"] == "gsecret"
    assert google["state"] == "Active"

    assert result.cert_fingerprint == _expected_fingerprint(CERT_PEM_A)
    assert any("organization 'acme' created" in note for note in result.notes)
    assert any("admin 'ops' seeded" in note for note in result.notes)
    assert any("SMTP provider created" in note for note in result.notes)
    assert any("Google sign-in enabled" in note for note in result.notes)
    assert any(
        f"fingerprint recorded ({_expected_fingerprint(CERT_PEM_A)})" in note for note in result.notes
    )


def test_second_seed_pass_converges_with_zero_mutations() -> None:
    api = _FakeCasdoorApi()
    config = _seed_config(smtp=_full_smtp())
    first = seed_casdoor(api, config)
    assert first.outcome == "applied"

    api.calls.clear()
    second = seed_casdoor(api, config)

    assert second.outcome == "already_present"
    assert api.mutations == []
    # Box-measured no-op shape: the admin-present line, the in-place provider
    # line, and the fingerprint line — nothing else.
    assert second.notes == (
        "admin 'ops' already present; password left as-is",
        "SMTP provider already in place",
        f"casdoor certificate fingerprint recorded ({_expected_fingerprint(CERT_PEM_A)})",
    )
    assert second.user_count == first.user_count


def test_redirect_uri_growth_updates_the_app_and_honors_the_server_credentials() -> None:
    api = _FakeCasdoorApi()
    config = _seed_config()
    api.organizations["acme"] = desired_organization(config)
    api.users["acme"] = {"ops": {"owner": "acme", "name": "ops", "password": "server-hash"}}
    api.applications["app-coder"] = {
        "owner": "admin",  # server-stamped on add (measured)
        "name": "app-coder",
        "organization": "acme",
        # Measured key spelling: clientId with a lowercase d.
        "clientId": "server-id",
        "clientSecret": "server-secret",
        "redirectUris": ["https://coder.example.com/legacy"],
        "grantTypes": ["authorization_code", "refresh_token"],
        "responseTypes": ["code"],
        "tokenFormat": "JWT",
        # A live-row field the wizard never sends: the update body must ECHO the
        # existing row (sparse bodies drop relations — measured).
        "cert": "cert-built-in",
    }

    result = seed_casdoor(api, config)

    updates = [payload for name, payload in api.calls if name == "update_application"]
    assert len(updates) == 1
    # The update keys on the row name (the client sends ?id=admin/<name>).
    assert updates[0]["name"] == "app-coder"
    body = updates[0]["body"]
    assert body["clientId"] == "server-id"
    assert body["clientSecret"] == "server-secret"
    assert body["redirectUris"] == [CODER_CALLBACK]
    assert body["cert"] == "cert-built-in"
    # Server-wins adoption: the returned credentials are Casdoor's, not ours.
    assert result.clients[0].client_id == "server-id"
    assert result.clients[0].client_secret == "server-secret"
    assert result.clients[0].redirect_uris == (CODER_CALLBACK,)
    assert any("redirects/signin corrected" in note for note in result.notes)
    assert result.outcome == "applied"


def test_signin_contract_drift_alone_triggers_an_application_update() -> None:
    api = _FakeCasdoorApi()
    config = _seed_config()
    api.organizations["acme"] = desired_organization(config)
    api.users["acme"] = {"ops": {"owner": "acme", "name": "ops", "password": "server-hash"}}
    api.applications["app-coder"] = {
        "owner": "admin",
        "name": "app-coder",
        "organization": "acme",
        "clientId": "server-id",
        "clientSecret": "server-secret",
        # Redirects already converge; only the grant list drifted.
        "redirectUris": [CODER_CALLBACK],
        "grantTypes": ["authorization_code"],
        "responseTypes": ["code"],
        "tokenFormat": "JWT",
    }

    seed_casdoor(api, config)

    updates = [payload for name, payload in api.calls if name == "update_application"]
    assert len(updates) == 1
    assert updates[0]["name"] == "app-coder"
    assert updates[0]["body"]["grantTypes"] == ["authorization_code", "refresh_token"]
    # Server-wins for the credentials even on a grants-only correction.
    assert updates[0]["body"]["clientId"] == "server-id"
    assert updates[0]["body"]["clientSecret"] == "server-secret"


def test_rotated_smtp_password_refreshes_the_email_provider() -> None:
    api = _FakeCasdoorApi()
    config = _seed_config(smtp=_full_smtp("old-pw"))
    seed_casdoor(api, config)

    rotated = replace(config, smtp=replace(_full_smtp("new-pw")))
    api.calls.clear()
    result = seed_casdoor(api, rotated)

    updates = [payload for name, payload in api.calls if name == "update_provider"]
    assert len(updates) == 1
    assert updates[0]["clientSecret"] == "new-pw"
    assert api.providers["admin/smtp-dokploy-wizard"]["clientSecret"] == "new-pw"
    assert any("SMTP provider refreshed from env" in note for note in result.notes)
    assert result.outcome == "applied"


def test_social_provider_is_owned_by_the_seeded_organization() -> None:
    api = _FakeCasdoorApi()
    config = _seed_config(social=(CasdoorSocial(kind="GitHub", client_id="gh-id", client_secret="gh-secret"),))

    seed_casdoor(api, config)

    # CasdoorSocial.provider_name folds the kind to oauth-<lower>.
    assert "acme/oauth-github" in api.providers
    assert api.providers["acme/oauth-github"]["type"] == "GitHub"
    assert api.providers["acme/oauth-github"]["state"] == "Active"
    # The per-app row is the full provider object measured off the live
    # built-in app — sign-in yes, sign-up no, password login never displaced.
    assert api.applications["app-coder"]["providers"] == [
        {
            "owner": "acme",
            "name": "oauth-github",
            "canSignUp": False,
            "canSignIn": True,
            "canUnlink": True,
            "bindingRule": None,
            "countryCodes": None,
            "prompted": False,
            "signupGroup": "",
            "rule": "Last",
            "skipMfa": False,
            "provider": {"owner": "acme", "name": "oauth-github"},
        }
    ]


def test_require_mfa_enrolls_the_organization_at_creation() -> None:
    api = _FakeCasdoorApi()

    seed_casdoor(api, _seed_config(require_mfa=True))

    org = api.organizations["acme"]
    # Measured: the org row has NO enableMfa toggle — the Required-rule items
    # ARE the enforcement.
    assert "enableMfa" not in org
    assert org["mfaItems"] == [
        {"name": "Email", "rule": "Required"},
        {"name": "TOTP", "rule": "Required"},
    ]


def test_require_mfa_on_an_existing_org_never_rewrites_the_org_row() -> None:
    config = _seed_config(require_mfa=True)
    api = _FakeCasdoorApi()
    api.organizations["acme"] = desired_organization(_seed_config())
    api.users["acme"] = {"ops": {"owner": "acme", "name": "ops", "password": "server-hash"}}
    api.applications["app-coder"] = {
        "owner": "admin",
        "name": "app-coder",
        "organization": "acme",
        "clientId": derived_secret("casdoor-client-id-coder"),
        "clientSecret": derived_secret("casdoor-client-secret-coder"),
        "redirectUris": [CODER_CALLBACK],
        "grantTypes": ["authorization_code", "refresh_token"],
        "responseTypes": ["code"],
        "tokenFormat": "JWT",
    }

    result = seed_casdoor(api, config)

    # Measured: org correction is creation-only. update-organization keys on the
    # query id and demands a full-row echo, and the org's `applications` field
    # is computed (client writes are dropped) — so the seed stopped rewriting an
    # existing org in place (no org-applications patch block, no enableMfa
    # field). MFA enforcement lands on the creation payload (pinned above);
    # retrofitting MFA onto a live org is operator work, not a silent patch.
    assert [name for name, _payload in api.calls if name.startswith("update_")] == []
    assert "mfaItems" not in api.organizations["acme"]
    assert result.outcome == "already_present"
    assert any("already present" in note for note in result.notes)


def test_cert_rotation_raises_a_warning_naming_both_fingerprints() -> None:
    api = _FakeCasdoorApi(cert={"certificate": CERT_PEM_B})
    new_fp = _expected_fingerprint(CERT_PEM_B)

    result = seed_casdoor(api, _seed_config(previous_cert_fingerprint="aaa"))

    warnings = [note for note in result.notes if "WARNING" in note]
    assert len(warnings) == 1
    assert "aaa" in warnings[0]
    assert new_fp in warnings[0]
    assert result.cert_fingerprint == new_fp


def test_matching_fingerprint_stays_silent() -> None:
    api = _FakeCasdoorApi()

    result = seed_casdoor(api, _seed_config(previous_cert_fingerprint=_expected_fingerprint(CERT_PEM_A)))

    assert not any("WARNING" in note for note in result.notes)
    assert not any("recorded" in note for note in result.notes)


def test_missing_cert_never_warns_about_rotation() -> None:
    api = _FakeCasdoorApi(cert=None)

    result = seed_casdoor(api, _seed_config(previous_cert_fingerprint="aaa"))

    assert result.cert_fingerprint is None
    assert not any("WARNING" in note for note in result.notes)
    # cert_fingerprint() is None-safe on an absent or empty row.
    assert cert_fingerprint(None) is None
    assert cert_fingerprint({"certificate": "", "cryptoMaterial": ""}) is None


def test_declared_collaborators_join_the_roster_as_normal_users() -> None:
    api = _FakeCasdoorApi()

    result = seed_casdoor(api, _seed_config(collaborator_passwords={"alice": "apw", "bob": "bpw"}))

    added_users = [payload for name, payload in api.calls if name == "add_user"]
    # Sorted iteration keeps the lane deterministic: admin first, then roster.
    assert [payload["name"] for payload in added_users] == ["ops", "alice", "bob"]
    alice = api.users["acme"]["alice"]
    assert alice["email"] == "alice@example.com"
    # Measured: the type field is "normal-user" for EVERY row; the console role
    # is the isAdmin flag.
    assert alice["type"] == "normal-user"
    assert alice["isAdmin"] is False
    assert alice["emailVerified"] is True
    # Carryover passwords ride the same verbatim-store bcrypt lane.
    assert bcrypt.checkpw(b"apw", alice["password"].encode("utf-8"))
    assert alice["properties"] == {"managed-by": "dokploy-wizard"}
    assert any("2 declared collaborator(s) carried into the roster" in note for note in result.notes)
    assert result.user_count == 3


def test_existing_admin_password_is_never_resent() -> None:
    api = _seeded_first_pass_api()
    stored_before = dict(api.users["acme"]["ops"])

    result = seed_casdoor(api, _seed_config(admin_password="a-fresh-config-password"))

    call_names = [name for name, _payload in api.calls]
    assert "update_user" not in call_names
    assert api.users["acme"]["ops"]["password"] == stored_before["password"]
    assert any("password left as-is" in note for note in result.notes)
    assert result.outcome == "already_present"


# --- build_casdoor_seed_config ---------------------------------------------------


def _raw(values: dict[str, str]) -> RawEnvInput:
    return RawEnvInput(format_version=1, values=values)


def _seed_env(**overrides: str) -> RawEnvInput:
    return _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
            "ENABLE_GITEA": "true",
            "ENABLE_FILEX": "true",
            **overrides,
        }
    )


def _build(raw_env: RawEnvInput, *, state_dir: Path | None = None) -> CasdoorSeedConfig | None:
    return build_casdoor_seed_config(
        raw_env=raw_env, desired_state=resolve_desired_state(raw_env), state_dir=state_dir
    )


def test_build_returns_none_when_casdoor_is_opted_out() -> None:
    assert _build(_seed_env(CASDOOR_ENABLED="0")) is None


def test_build_mints_one_client_per_enabled_surface_with_exact_callbacks() -> None:
    config = _build(
        _seed_env(ENABLE_MATRIX="true", ENABLE_HEADSCALE="true", ENABLE_MOODLE="true")
    )
    assert config is not None

    # ADR 0020 rung F (matrix + headscale + moodle join the door): one client
    # row per enabled surface, in catalog order, each with its product-fixed
    # callback. Moodle's row carries the client pair only — the issuer lives
    # in Moodle's own database (no compose env block).
    assert config.clients == (
        CasdoorSurfaceClient(surface="coder", redirect_uris=(CODER_CALLBACK,)),
        CasdoorSurfaceClient(surface="gitea", redirect_uris=(GITEA_CALLBACK,)),
        CasdoorSurfaceClient(surface="filex", redirect_uris=(FILEX_CALLBACK,)),
        CasdoorSurfaceClient(surface="matrix", redirect_uris=(MATRIX_CALLBACK,)),
        CasdoorSurfaceClient(surface="headscale", redirect_uris=(HEADSCALE_CALLBACK,)),
        CasdoorSurfaceClient(surface="moodle", redirect_uris=(MOODLE_CALLBACK,)),
    )
    assert config.organization == "wizard-stack"
    assert config.display_name == "example.com"
    assert config.origin == "https://auth.example.com"


def test_build_skips_the_client_of_a_disabled_pack() -> None:
    config = _build(_seed_env(ENABLE_CODER="false"))
    assert config is not None

    assert tuple(client.surface for client in config.clients) == ("gitea", "filex")


@pytest.mark.parametrize("flag", ["1", "true", "yes", "on"])
def test_build_appends_the_litellm_client_only_with_the_sso_flag(flag: str) -> None:
    config = _build(_seed_env(LITELLM_SSO_ENABLED=flag))
    assert config is not None
    assert config.clients[-1] == CasdoorSurfaceClient(surface="litellm", redirect_uris=(LITELLM_CALLBACK,))

    off = _build(_seed_env())
    assert off is not None
    assert "litellm" not in tuple(client.surface for client in off.clients)


def test_front_door_appends_the_litellm_client_without_the_opt_in(tmp_path: Path) -> None:
    # ADR 0020 directive: the door owns EVERY public login surface except
    # Dokploy, so under CASDOOR_FRONT_DOOR the app-litellm row is seeded
    # unconditionally; LITELLM_SSO_ENABLED stays the door-off selective path.
    config = _build(_seed_env(CASDOOR_FRONT_DOOR="1"))
    assert config is not None
    assert config.clients[-1] == CasdoorSurfaceClient(
        surface="litellm", redirect_uris=(LITELLM_CALLBACK,)
    )


def test_build_defaults_the_admin_identity_to_the_env_contract() -> None:
    config = _build(_seed_env(DOKPLOY_ADMIN_PASSWORD="s3cret"))
    assert config is not None
    assert config.admin_email == "admin@example.com"
    assert config.admin_login == "admin"
    assert config.admin_password == "s3cret"
    assert config.require_mfa is False
    # The default_factory keeps the frozen dataclass mutable-state-free.
    assert config.collaborator_passwords == {}

    named = _build(_seed_env(DOKPLOY_ADMIN_EMAIL="Ops.Team@partner.io", DOKPLOY_ADMIN_PASSWORD="pw"))
    assert named is not None
    assert named.admin_login == "ops-team"


def test_build_smtp_allows_an_unauthenticated_internal_relay() -> None:
    # The shared-core postfix hop needs no SASL (box-proven): empty username
    # and password are a VALID posture, not a missing config. Host +
    # from-address remain the required pair.
    from dokploy_wizard.casdoor.seed_config import _build_smtp

    relay = _raw(
        {
            "CASDOOR_SMTP_HOST": "wizard-stack-shared-postfix",
            "CASDOOR_SMTP_PORT": "587",
            "CASDOOR_SMTP_USERNAME": "",
            "CASDOOR_SMTP_PASSWORD": "",
            "CASDOOR_SMTP_FROM_ADDRESS": "DoNotReply@example.com",
        }
    )
    built = _build_smtp(relay)
    assert built == CasdoorSmtp(
        host="wizard-stack-shared-postfix",
        port=587,
        username="",
        password="",
        from_address="DoNotReply@example.com",
    )
    # still gated on the two that matter
    assert _build_smtp(_raw({"CASDOOR_SMTP_HOST": "", "CASDOOR_SMTP_FROM_ADDRESS": "a@b.c"})) is None
    assert _build_smtp(_raw({"CASDOOR_SMTP_HOST": "h", "CASDOOR_SMTP_FROM_ADDRESS": ""})) is None


def test_build_requires_the_full_smtp_quartet() -> None:
    complete = _seed_env(
        CASDOOR_SMTP_HOST="mail.example.com",
        CASDOOR_SMTP_USERNAME="bot",
        CASDOOR_SMTP_PASSWORD="pw",
        CASDOOR_SMTP_FROM_ADDRESS="bot@example.com",
    )
    config = _build(complete)
    assert config is not None
    assert config.smtp == CasdoorSmtp(
        host="mail.example.com",
        port=587,
        username="bot",
        password="pw",
        from_address="bot@example.com",
    )

    # Password dropped now means UNAUTHENTICATED relay, not "mail off":
    # only host/from absence disables the lane.
    noauth = _build(replace_env(complete, CASDOOR_SMTP_PASSWORD=" ", CASDOOR_SMTP_USERNAME=" "))
    assert noauth is not None and noauth.smtp is not None
    assert noauth.smtp.username == "" and noauth.smtp.password == ""
    nohost = _build(replace_env(complete, CASDOOR_SMTP_HOST=" "))
    assert nohost is not None
    assert nohost.smtp is None


def replace_env(raw_env: RawEnvInput, **overrides: str) -> RawEnvInput:
    return _raw({**raw_env.values, **overrides})


def test_build_smtp_honors_the_explicit_port_and_falls_back_on_garbage() -> None:
    base = {
        "CASDOOR_SMTP_HOST": "mail.example.com",
        "CASDOOR_SMTP_USERNAME": "bot",
        "CASDOOR_SMTP_PASSWORD": "pw",
        "CASDOOR_SMTP_FROM_ADDRESS": "bot@example.com",
    }
    explicit = _build(_seed_env(**base, CASDOOR_SMTP_PORT="2525"))
    assert explicit is not None
    assert explicit.smtp is not None and explicit.smtp.port == 2525

    garbage = _build(_seed_env(**base, CASDOOR_SMTP_PORT="starttls"))
    assert garbage is not None
    assert garbage.smtp is not None and garbage.smtp.port == 587


def test_build_requires_social_pairs_whole() -> None:
    config = _build(
        _seed_env(
            CASDOOR_GOOGLE_CLIENT_ID="gid",
            CASDOOR_GOOGLE_CLIENT_SECRET="gsecret",
            CASDOOR_GITHUB_CLIENT_ID="ghid",
            CASDOOR_GITHUB_CLIENT_SECRET="ghsecret",
        )
    )
    assert config is not None
    assert config.social == (
        CasdoorSocial(kind="Google", client_id="gid", client_secret="gsecret"),
        CasdoorSocial(kind="GitHub", client_id="ghid", client_secret="ghsecret"),
    )

    half = _build(_seed_env(CASDOOR_GOOGLE_CLIENT_ID="gid"))
    assert half is not None
    assert half.social == ()


def test_build_parses_the_mfa_flag_like_every_other_truthy_key() -> None:
    on = _build(_seed_env(CASDOOR_REQUIRE_MFA="on"))
    assert on is not None and on.require_mfa is True

    off = _build(_seed_env(CASDOOR_REQUIRE_MFA="0"))
    assert off is not None and off.require_mfa is False


def test_build_parses_the_front_door_flag_like_every_other_truthy_key() -> None:
    # ADR 0020 front-door addendum: one env line, lenient truthy spelling,
    # unset means the historical side-by-side posture (and it also lands in
    # the desired state, so flipping it is drift by construction).
    on = _build(_seed_env(CASDOOR_FRONT_DOOR="1"))
    assert on is not None and on.front_door is True

    off = _build(_seed_env(CASDOOR_FRONT_DOOR="0"))
    assert off is not None and off.front_door is False

    unset = _build(_seed_env())
    assert unset is not None and unset.front_door is False


def test_front_door_app_row_carries_the_real_single_login_pair() -> None:
    # The mechanism at v4.35.0 is enableSigninSession + enableAutoSignin; the
    # "affiliates" list the rung-E lane used to send is silently DROPPED at
    # the pin (no such field on the Application struct — measured), so the
    # row must not carry it at all. Portal tiles deep-link into the surface
    # (the callback's origin), not back at the door.
    client = CasdoorSurfaceClient(surface="coder", redirect_uris=(CODER_CALLBACK,))
    body = desired_application(
        client, _seed_config(front_door=True), client_id="cid", client_secret="csecret"
    )

    assert body["enableSigninSession"] is True
    assert body["enableAutoSignin"] is True
    assert body["homepageUrl"] == "https://coder.example.com"
    assert "affiliates" not in body

    off = desired_application(client, _seed_config(), client_id="cid", client_secret="csecret")
    assert off["enableSigninSession"] is False
    # Social rows still drive auto-signin without the flag (rung E behavior).
    assert off["enableAutoSignin"] is False
    # The tile deep-link is posture-independent: a portal tile should always
    # go where it points; only the SHARED SESSION half of the story is gated.
    assert off["homepageUrl"] == "https://coder.example.com"
    assert "affiliates" not in off


def test_coder_wizard_token_document_round_trips_at_0600(tmp_path: Path) -> None:
    # ADR 0020 front-door addendum: the minted API token is a secret-bearing
    # state document like the provisioner pair — same format gate, same 0600,
    # optional label/expires fields survive the trip.
    from dokploy_wizard.state.models import CoderWizardTokenDocument
    from dokploy_wizard.state.store import load_coder_wizard_token, write_coder_wizard_token

    document = CoderWizardTokenDocument(
        format_version=STATE_FORMAT_VERSION,
        updated_at="2026-12-10T00:00:00+00:00",
        login="admin",
        token="pat-abcdefghijklmnop",
        expires_at="2027-01-09T00:00:00+00:00",
    )
    write_coder_wizard_token(tmp_path, document)

    assert load_coder_wizard_token(tmp_path) == document
    path = tmp_path / "coder-wizard-token.json"
    assert path.stat().st_mode & 0o777 == 0o600

    with pytest.raises(StateValidationError):
        CoderWizardTokenDocument(
            format_version=STATE_FORMAT_VERSION,
            updated_at="2026-12-10T00:00:00+00:00",
            login="admin",
            token="",
        )


def test_build_reuses_the_coder_collaborator_password_keys() -> None:
    config = _build(
        _seed_env(
            CODER_COLLABORATOR_PASSWORD_ALICE="apw",
            CODER_COLLABORATOR_PASSWORD_BOB_SMITH="bpw",
        )
    )
    assert config is not None
    assert config.collaborator_passwords == {"alice": "apw", "bob-smith": "bpw"}


def test_build_loads_the_previous_fingerprint_from_the_state_dir(tmp_path: Path) -> None:
    write_casdoor_clients(
        tmp_path,
        CasdoorClientsDocument(
            format_version=STATE_FORMAT_VERSION,
            updated_at="2026-12-09T00:00:00+00:00",
            clients=(),
            cert_fingerprint="f" * 16,
        ),
    )

    config = _build(_seed_env(), state_dir=tmp_path)
    assert config is not None
    assert config.previous_cert_fingerprint == "f" * 16

    # A state dir without the document reads as a first pass.
    fresh = _build(_seed_env(), state_dir=tmp_path / "fresh")
    assert fresh is not None
    assert fresh.previous_cert_fingerprint is None


# --- state documents -------------------------------------------------------------


def _client_record() -> CasdoorClientRecord:
    return CasdoorClientRecord(
        surface="coder",
        app_name="app-coder",
        client_id="dw-client-id",
        client_secret="dw-client-secret",
        redirect_uris=(CODER_CALLBACK,),
    )


def _clients_document(**overrides: Any) -> CasdoorClientsDocument:
    base: dict[str, Any] = {
        "format_version": STATE_FORMAT_VERSION,
        "updated_at": "2026-12-09T00:00:00+00:00",
        "clients": (_client_record(),),
        "cert_fingerprint": _expected_fingerprint(CERT_PEM_A),
    }
    base.update(overrides)
    return CasdoorClientsDocument(**base)


def test_casdoor_clients_document_round_trips() -> None:
    document = _clients_document()

    assert CasdoorClientsDocument.from_dict(document.to_dict()) == document


def test_casdoor_clients_document_allows_a_null_fingerprint() -> None:
    document = _clients_document(cert_fingerprint=None)

    round_tripped = CasdoorClientsDocument.from_dict(document.to_dict())
    assert round_tripped.cert_fingerprint is None
    assert round_tripped == document


def test_casdoor_clients_document_rejects_a_non_object_client_row() -> None:
    payload = _clients_document().to_dict()
    payload["clients"] = ["coder"]

    with pytest.raises(StateValidationError, match="must be an object, got str"):
        CasdoorClientsDocument.from_dict(payload)


def test_casdoor_clients_document_rejects_a_non_string_fingerprint() -> None:
    payload = _clients_document().to_dict()
    payload["cert_fingerprint"] = 7

    with pytest.raises(StateValidationError, match="cert_fingerprint must be a string or null"):
        CasdoorClientsDocument.from_dict(payload)


def test_casdoor_clients_document_rejects_a_foreign_format_version() -> None:
    with pytest.raises(StateValidationError, match="Unsupported format_version"):
        _clients_document(format_version=99)
    payload = _clients_document().to_dict()
    payload["format_version"] = 99
    with pytest.raises(StateValidationError, match="Unsupported format_version 99"):
        CasdoorClientsDocument.from_dict(payload)


def test_casdoor_client_record_requires_non_empty_identity_fields() -> None:
    with pytest.raises(StateValidationError, match="non-empty strings"):
        replace(_client_record(), surface="")
    with pytest.raises(StateValidationError, match="non-empty strings"):
        replace(_client_record(), client_secret="")


def test_casdoor_provisioner_document_round_trips() -> None:
    document = CasdoorProvisionerDocument(
        format_version=STATE_FORMAT_VERSION,
        updated_at="2026-12-09T00:00:00+00:00",
        organization="built-in",
        username="admin",
        init_password="dw-initpw",
    )

    assert CasdoorProvisionerDocument.from_dict(document.to_dict()) == document


def test_casdoor_provisioner_document_rejects_blank_required_fields() -> None:
    with pytest.raises(StateValidationError, match="init_password must be a non-empty string"):
        CasdoorProvisionerDocument(
            format_version=STATE_FORMAT_VERSION,
            updated_at="2026-12-09T00:00:00+00:00",
            organization="built-in",
            username="admin",
            init_password="",
        )
    with pytest.raises(StateValidationError, match="updated_at, organization, and username"):
        CasdoorProvisionerDocument(
            format_version=STATE_FORMAT_VERSION,
            updated_at="",
            organization="built-in",
            username="admin",
            init_password="dw-initpw",
        )


def test_casdoor_state_files_round_trip_at_mode_0600(tmp_path: Path) -> None:
    assert load_casdoor_clients(tmp_path) is None
    assert load_casdoor_provisioner(tmp_path) is None

    document = _clients_document()
    provisioner = CasdoorProvisionerDocument(
        format_version=STATE_FORMAT_VERSION,
        updated_at="2026-12-09T00:00:00+00:00",
        organization="built-in",
        username="admin",
        init_password="dw-initpw",
    )
    write_casdoor_clients(tmp_path, document)
    write_casdoor_provisioner(tmp_path, provisioner)

    clients_path = tmp_path / "casdoor-clients.json"
    provisioner_path = tmp_path / "casdoor-provisioner.json"
    assert clients_path.exists()
    assert provisioner_path.exists()
    assert oct(clients_path.stat().st_mode & 0o777) == "0o600"
    assert oct(provisioner_path.stat().st_mode & 0o777) == "0o600"
    assert load_casdoor_clients(tmp_path) == document
    assert load_casdoor_provisioner(tmp_path) == provisioner


def test_missing_casdoor_state_documents_load_as_none(tmp_path: Path) -> None:
    assert load_casdoor_clients(tmp_path / "never-written") is None
    assert load_casdoor_provisioner(tmp_path / "never-written") is None


# --- shared-core backend lane -----------------------------------------------------


def _plan(**values: str) -> Any:
    return build_shared_core_plan(STACK, (), {"ROOT_DOMAIN": "example.com", **values})


def _patch_docker_wait(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The container wait shells out to docker; fake it at the module seam."""

    waited: list[str] = []

    def _fake_wait(service_name: str, *, attempts: int = 20, delay_seconds: float = 3.0) -> str | None:
        waited.append(service_name)
        return f"{service_name}-0"

    monkeypatch.setattr(shared_core, "_wait_for_container_name", _fake_wait)
    return waited


def _backend(
    tmp_path: Path,
    *,
    plan: Any,
    casdoor_seed: CasdoorSeedConfig | None,
    casdoor_api: _FakeCasdoorApi,
) -> DokploySharedCoreBackend:
    return DokploySharedCoreBackend(
        api_url="",
        api_key="",
        stack_name=STACK,
        plan=plan,
        client=object(),  # type: ignore[arg-type]
        casdoor_seed=casdoor_seed,
        casdoor_api=casdoor_api,
        sleep_fn=lambda _seconds: None,
        state_dir=tmp_path,
    )


def test_runtime_lane_noops_without_a_casdoor_plan_or_a_seed(tmp_path: Path) -> None:
    api = _FakeCasdoorApi()
    disabled = _backend(
        tmp_path,
        plan=_plan(CASDOOR_ENABLED="0"),
        casdoor_seed=_seed_config(),
        casdoor_api=api,
    )
    without_seed = _backend(tmp_path, plan=_plan(), casdoor_seed=None, casdoor_api=api)

    disabled.reconcile_casdoor_runtime()
    without_seed.reconcile_casdoor_runtime()

    assert api.calls == []
    assert api.health_checks == 0
    assert api.sign_ins == []
    assert (tmp_path / "casdoor-clients.json").exists() is False


def test_runtime_lane_seeds_and_persists_both_documents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    waited = _patch_docker_wait(monkeypatch)
    api = _FakeCasdoorApi()
    config = _seed_config()
    backend = _backend(tmp_path, plan=_plan(), casdoor_seed=config, casdoor_api=api)

    backend.reconcile_casdoor_runtime()

    assert waited == [CASDOOR_SERVICE]
    assert api.health_checks >= 1
    init_password = _shared_core_generated_secret(f"{CASDOOR_SERVICE}-admin-password")
    assert api.sign_ins == [{"organization": "built-in", "username": "admin", "password": init_password}]
    # The lane is a real seed pass against the same fake the unit tests use.
    # Measured: the signup gate lives on the application row, not the org row.
    assert api.applications["app-coder"]["enableSignUp"] is False
    assert api.applications["app-coder"]["disableSelfSignup"] is True

    document = load_casdoor_clients(tmp_path)
    assert document is not None
    assert document.cert_fingerprint == _expected_fingerprint(CERT_PEM_A)
    assert document.clients == (
        CasdoorClientRecord(
            surface="coder",
            app_name="app-coder",
            client_id=derived_secret("casdoor-client-id-coder"),
            client_secret=derived_secret("casdoor-client-secret-coder"),
            redirect_uris=(CODER_CALLBACK,),
        ),
    )
    provisioner = load_casdoor_provisioner(tmp_path)
    assert provisioner is not None
    assert provisioner.organization == "built-in"
    assert provisioner.username == "admin"
    assert provisioner.init_password == init_password
    assert any("organization 'acme' created" in note for note in backend.casdoor_seed_notes)
    assert any("fingerprint recorded" in note for note in backend.casdoor_seed_notes)


def test_runtime_lane_gives_up_when_health_never_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_docker_wait(monkeypatch)
    api = _FakeCasdoorApi(health_ok=False)

    with pytest.raises(SharedCoreError, match="never became healthy"):
        _backend(tmp_path, plan=_plan(), casdoor_seed=_seed_config(), casdoor_api=api).reconcile_casdoor_runtime()

    assert api.health_checks == 30
    assert api.sign_ins == []
    assert (tmp_path / "casdoor-clients.json").exists() is False


def test_runtime_lane_rejects_a_failed_builtin_signin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_docker_wait(monkeypatch)
    api = _FakeCasdoorApi(sign_in_ok=False)

    with pytest.raises(SharedCoreError, match="built-in admin sign-in"):
        _backend(tmp_path, plan=_plan(), casdoor_seed=_seed_config(), casdoor_api=api).reconcile_casdoor_runtime()

    assert api.calls == []
    assert (tmp_path / "casdoor-clients.json").exists() is False


def test_runtime_lane_wraps_seed_errors_in_a_shared_core_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_docker_wait(monkeypatch)
    api = _FakeCasdoorApi(
        seed_error=CasdoorResponseError("Casdoor rejected the organization read", status_code=503)
    )

    with pytest.raises(SharedCoreError, match="organization read"):
        _backend(tmp_path, plan=_plan(), casdoor_seed=_seed_config(), casdoor_api=api).reconcile_casdoor_runtime()

    assert (tmp_path / "casdoor-clients.json").exists() is False


def test_casdoor_identity_pass_reports_group_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # ADR 0018 checkbox bridge: the pass doubles as the group reader the FileX
    # lane mirrors. Measured shape: user rows carry groups as "<org>/<name>"
    # strings; empty/null group fields read back as an empty set.
    from dokploy_wizard.dokploy import coder as coder_module
    from dokploy_wizard.state import store as state_store
    from dokploy_wizard.state.models import STATE_FORMAT_VERSION, CasdoorProvisionerDocument

    monkeypatch.setattr(
        state_store,
        "load_casdoor_provisioner",
        lambda state_dir: CasdoorProvisionerDocument(
            format_version=STATE_FORMAT_VERSION,
            updated_at="2026-12-10T00:00:00Z",
            organization="built-in",
            username="admin",
            init_password="init-pw",
        ),
    )
    config = _seed_config()
    api = _FakeCasdoorApi()
    _existing_box(api, config)
    api.users[config.organization]["nina"] = {
        "owner": config.organization,
        "name": "nina",
        "email": "nina@example.com",
        "groups": ["acme/team"],
    }
    api.users[config.organization]["omar"] = {
        "owner": config.organization,
        "name": "omar",
        "email": "omar@example.com",
        "groups": None,
    }

    roster, groups, _notes = coder_module._casdoor_identity_pass(
        state_dir=tmp_path, api=api, seed=config
    )

    assert roster is not None and groups is not None
    assert set(roster) >= {"ops", "nina", "omar"}
    assert groups["nina"] == {"team"}
    assert groups["omar"] == set()
    assert groups["ops"] == set()


def test_casdoor_identity_pass_stays_silent_on_non_federated_boxes() -> None:
    from dokploy_wizard.dokploy import coder as coder_module

    roster, groups, notes = coder_module._casdoor_identity_pass(
        state_dir=Path("/unused"), api=None, seed=None
    )
    assert (roster, groups, notes) == (None, None, [])


def test_front_door_row_fields_reach_a_pre_door_row_even_when_redirects_match() -> None:
    # Box-measured on the flip: the pre-door fixpoint compared only redirects
    # and token plumbing, so a row that already matched there never received
    # the door's fields — the reseed after the flip skipped its own update
    # and the row kept enableSigninSession=False with the bare-origin homepage.
    api = _FakeCasdoorApi()
    config = _seed_config(front_door=True)
    api.organizations["acme"] = desired_organization(config)
    api.users["acme"] = {"ops": {"owner": "acme", "name": "ops", "password": "server-hash"}}
    api.applications["app-coder"] = {
        "owner": "admin",
        "name": "app-coder",
        "organization": "acme",
        "clientId": "server-id",
        "clientSecret": "server-secret",
        "redirectUris": [CODER_CALLBACK],  # already converged
        "grantTypes": ["authorization_code", "refresh_token"],
        "responseTypes": ["code"],
        "tokenFormat": "JWT",
        "tokenFields": ["Name", "Email", "Groups"],
        "homepageUrl": "https://auth.example.com",  # bare origin, pre-door
        "enableSignUp": True,
        "disableSelfSignup": False,
        "enableSigninSession": False,
        "enableAutoSignin": False,
    }

    seed_casdoor(api, config)

    updates = [payload for name, payload in api.calls if name == "update_application"]
    assert len(updates) == 1
    body = updates[0]["body"]
    assert body["enableSigninSession"] is True
    assert body["enableAutoSignin"] is True
    # The portal tile deep-links into the surface, not back at the door.
    assert body["homepageUrl"] == "https://coder.example.com"
    assert body["disableSelfSignup"] is True
    assert body["enableSignUp"] is False
    assert updates[0]["body"]["clientId"] == "server-id"  # credentials still server-wins


# --- LiteLLM SSO delivery through the seed lane (ADR 0020 directive) -----------


def test_seed_pass_that_issues_the_litellm_row_ships_the_sso_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The app-litellm row is issued mid-phase, after the compose already
    # applied; without the post-seed re-apply the GENERIC_* block would wait
    # for the next pass. The seed lane therefore re-applies its own render
    # when it consumed a fresh row, and the accepted compose marks the
    # clients document — the applied-state oracle the modify planner folds on.
    from dokploy_wizard.state import write_applied_checkpoint
    from dokploy_wizard.state.models import AppliedStateCheckpoint

    write_applied_checkpoint(
        tmp_path,
        AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint="fingerprint",
            completed_steps=("preflight",),
        ),
    )
    _patch_docker_wait(monkeypatch)
    api = _FakeCasdoorApi()
    client = FakeDokployApiClient()
    config = _seed_config(
        clients=(
            CasdoorSurfaceClient(surface="coder", redirect_uris=(CODER_CALLBACK,)),
            CasdoorSurfaceClient(surface="litellm", redirect_uris=(LITELLM_CALLBACK,)),
        ),
        front_door=True,
    )
    backend = DokploySharedCoreBackend(
        api_url="",
        api_key="",
        stack_name=STACK,
        plan=_plan(),
        client=client,
        litellm_admin_hostname="litellm.example.com",
        casdoor_seed=config,
        casdoor_api=api,
        sleep_fn=lambda _seconds: None,
        state_dir=tmp_path,
    )

    backend.reconcile_casdoor_runtime()

    compose = client.compose_files_by_name[_plan().network_name]
    assert 'GENERIC_CLIENT_ID: "dw-' in compose  # derived-secret credentials
    assert 'GENERIC_AUTHORIZATION_ENDPOINT: "https://auth.example.com/login/oauth/authorize"' in compose
    assert 'AUTO_REDIRECT_UI_LOGIN_TO_SSO: "true"' in compose
    document = load_casdoor_clients(tmp_path)
    assert document is not None
    assert document.litellm_sso_shipped is True

    # A second pass converges: same compose, flag inherited through the
    # document rewrite, no re-arms.
    backend2 = DokploySharedCoreBackend(
        api_url="",
        api_key="",
        stack_name=STACK,
        plan=_plan(),
        client=client,
        litellm_admin_hostname="litellm.example.com",
        casdoor_seed=config,
        casdoor_api=api,
        sleep_fn=lambda _seconds: None,
        state_dir=tmp_path,
    )
    backend2.reconcile_casdoor_runtime()

    document = load_casdoor_clients(tmp_path)
    assert document is not None
    assert document.litellm_sso_shipped is True
    assert (
        client.compose_files_by_name[_plan().network_name]
        == compose
    )


def test_no_post_seed_reapply_without_a_consumed_litellm_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_docker_wait(monkeypatch)
    api = _FakeCasdoorApi()
    client = FakeDokployApiClient()
    backend = DokploySharedCoreBackend(
        api_url="",
        api_key="",
        stack_name=STACK,
        plan=_plan(),
        client=client,
        litellm_admin_hostname="litellm.example.com",
        casdoor_seed=_seed_config(),  # coder surface only: nothing to consume
        casdoor_api=api,
        sleep_fn=lambda _seconds: None,
        state_dir=tmp_path,
    )

    backend.reconcile_casdoor_runtime()

    # Nothing consumed: the seed pass never touches the compose.
    assert client.compose_files_by_name == {}
    document = load_casdoor_clients(tmp_path)
    assert document is not None
    assert document.litellm_sso_shipped is False


# --- ADR 0020 rung K: purpose groups ------------------------------------------


def test_rung_k_groups_seed_with_members_at_creation() -> None:
    from dokploy_wizard.casdoor.seed import ENTITLEMENT_GROUPS

    api = _FakeCasdoorApi()
    config = _seed_config(
        front_door=True, collaborator_passwords={"nina": "pw-nina", "omar": "pw-omar"}
    )
    result = seed_casdoor(api, config)

    assert result.outcome == "applied"
    for name, display_name in ENTITLEMENT_GROUPS:
        assert api.groups[f"acme/{name}"] == {
            "owner": "acme",
            "name": name,
            "displayName": display_name,
        }
    for login in ("ops", "nina", "omar"):
        stored = set(api.users["acme"][login].get("groups") or [])
        assert stored >= {"acme/team", "acme/gitea", "acme/litellm"}, login


def test_rung_k_removals_stick_and_labels_converge() -> None:
    api = _FakeCasdoorApi()
    config = _seed_config(front_door=True, collaborator_passwords={"nina": "pw-nina"})
    seed_casdoor(api, config)

    # The operator's console actions between passes: nina left one group and
    # someone renamed a label by hand.
    nina = api.users["acme"]["nina"]
    nina["groups"] = [g for g in nina["groups"] if g != "acme/gitea"]
    api.groups["acme/litellm"]["displayName"] = "old label"
    api.calls.clear()

    result = seed_casdoor(api, config)

    assert api.users["acme"]["nina"]["groups"] == ["acme/team", "acme/litellm"]
    assert api.groups["acme/litellm"]["displayName"] == "LiteLLM APIs"
    assert result.outcome == "applied"  # the label drift counts as a change
    mutation_names = [name for name, _payload in api.calls if name.startswith("add_")]
    assert mutation_names == []  # nothing re-created, no membership re-added
    assert [c for c in api.calls if c[0] == "set_user_field"] == []


def test_rung_k_groups_are_inert_without_the_front_door() -> None:
    api = _FakeCasdoorApi()
    seed_casdoor(api, _seed_config(collaborator_passwords={"nina": "pw-nina"}))
    assert api.groups == {}
    assert all(name != "set_user_field" for name, _payload in api.calls)


def test_mail_relay_plans_for_casdoor_smtp_without_mail_packs() -> None:
    # ADR 0020 batch (2026-12-14): the shared-core postfix hop must exist
    # for the casdoor email lane even when no pack is enabled — the gate
    # widened from packs-only to packs-or-CASDOOR_SMTP_HOST.
    from dokploy_wizard.core.planner import _build_shared_mail_relay_plan

    planned = _build_shared_mail_relay_plan(
        "wizard-stack", ("shared_core",), {"ROOT_DOMAIN": "example.com", "CASDOOR_SMTP_HOST": "x"}
    )
    assert planned is not None
    assert planned.service_name == "wizard-stack-shared-postfix"
    assert planned.smtp_port == 587

    off = _build_shared_mail_relay_plan("wizard-stack", ("shared_core",), {"ROOT_DOMAIN": "example.com"})
    assert off is None
