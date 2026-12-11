# ruff: noqa: E501
"""REST client for the shared-core Casdoor instance (ADR 0020, rung E).

The wire contract follows Casdoor's documented JSON API: every call is a POST
or GET under ``/api/`` returning ``{"status": "ok", "data": ...}``. Bootstrap
auth is the form login (``/api/login`` with the built-in app), after which
Casdoor identifies the caller by its session cookie — the same door a human
browser uses, so the seed lane exercises the real path rather than a
privileged back door (there isn't one: Casdoor has no static API tokens; the
alternative, an OAuth code flow to a machine client, needs an app that seeding
itself creates).

Every endpoint spelling here is measured against the pinned image at the first
box pass (checklist items 5-8); a 404 on an unknown action is a loud
CasdoorError naming the path, never a silent skip. The transport is injectable
for tests, mirroring the LiteLLM admin client's opener pattern.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib import error, parse, request

CASDOOR_INTERNAL_URL = "http://127.0.0.1:8000"
_CASDOOR_TIMEOUT_SECONDS = 15
# The built-in application ships with the image and is the only OAuth client
# that exists before seeding runs.
BUILTIN_APP = "app-built-in"
BUILTIN_ORG = "built-in"


class CasdoorError(RuntimeError):
    """Raised when a Casdoor API request fails or answers off-contract."""


class CasdoorReadinessError(CasdoorError):
    """Raised when Casdoor never becomes reachable."""


class CasdoorResponseError(CasdoorError):
    """A response carried a non-ok status or an unexpected shape."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class CasdoorResponse:
    status: str
    data: Any
    msg: str = ""


# Transport: (method, url, headers, body_bytes) -> (status, header-dict, body-bytes).
CasdoorTransport = Callable[
    [str, str, Mapping[str, str], bytes | None], tuple[int, Mapping[str, str], bytes]
]


class CasdoorClient:
    """Session-cookie client for the local shared-core Casdoor."""

    def __init__(
        self,
        *,
        base_url: str = CASDOOR_INTERNAL_URL,
        transport: CasdoorTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._transport = transport or _default_transport
        self._cookie: str | None = None
        self._signed_in = False

    # -- lifecycle ----------------------------------------------------------

    def health(self) -> bool:
        status, _, body = self._transport("GET", f"{self._base_url}/api/health", {}, None)
        if status != 200:
            return False
        try:
            payload = json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return False
        # Measured shape (to confirm at checklist 5): v4 answers
        # {"status":"ok"} on GET /api/health (the image's own HEALTHCHECK).
        return isinstance(payload, dict) and payload.get("status") == "ok"

    def sign_in(self, *, organization: str, username: str, password: str) -> bool:
        """Form login against the built-in app; keeps the session cookie."""

        response = self._call(
            "POST",
            "/api/login",
            payload={
                "application": BUILTIN_APP,
                "organization": organization,
                "username": username,
                "password": password,
                # Box-measured 2026-12-09 (openmerge.me, casdoor v4.35.0):
                # the form-login discriminator is type="login"; "password"
                # answers 200 with "unknown response type" (the same door the
                # web console posts through).
                "type": "login",
                "name": username,
            },
        )
        self._signed_in = response.status == "ok"
        return self._signed_in

    @property
    def signed_in(self) -> bool:
        return self._signed_in

    # -- reads ---------------------------------------------------------------

    def get_organization(self, name: str) -> dict[str, Any] | None:
        return self._get_optional("/api/get-organization", name=name)

    def get_application(self, name: str) -> dict[str, Any] | None:
        # Box-measured (v4.35.0): the server normalizes EVERY application
        # row's owner to "admin" on add — the body's owner is ignored — so
        # consumer apps read back at admin/<name> exactly like the built-in.
        # The login/signup scope is the row's `organization` field, not the
        # owner; that is what the add-user gate checks.
        return self._get_optional("/api/get-application", name=name)

    def get_user(self, organization: str, name: str) -> dict[str, Any] | None:
        return self._get_optional("/api/get-user", owner=organization, name=name)

    def list_users(self, organization: str) -> tuple[dict[str, Any], ...]:
        response = self._call(
            "GET",
            "/api/get-users",
            query={"owner": organization},
        )
        rows = response.data if isinstance(response.data, list) else []
        return tuple(row for row in rows if isinstance(row, dict))

    def get_provider(self, owner: str, name: str) -> dict[str, Any] | None:
        return self._get_optional("/api/get-provider", owner=owner, name=name)

    def get_cert(self, owner: str, name: str = "cert-built-in") -> dict[str, Any] | None:
        return self._get_optional("/api/get-cert", owner=owner, name=name)

    # -- writes --------------------------------------------------------------

    def add_organization(self, organization: Mapping[str, Any]) -> None:
        self._write("/api/add-organization", organization)

    def update_organization(self, name: str, organization: Mapping[str, Any]) -> None:
        # Keyed by the QUERY id (measured: a full-row body without it still
        # answers 'the ID: "" is invalid' — org rows have no id FIELD, the id
        # is owner/name and only the query carries it), and the body must
        # echo the LIVE row: sparse bodies drop omitted relations (the
        # applications list). Callers pass the merged row.
        self._write_update("/api/update-organization", f"admin/{name}", organization)

    def add_application(self, application: Mapping[str, Any]) -> None:
        self._write("/api/add-application", application)

    def update_application(self, name: str, application: Mapping[str, Any]) -> None:
        # Query-id-keyed (admin/<name> — the server-stamped owner), live-row-
        # echoed: sparse bodies drop omitted relations (measured on the box).
        self._write_update("/api/update-application", f"admin/{name}", application)

    def add_user(self, user: Mapping[str, Any]) -> None:
        self._write("/api/add-user", user)

    def update_user(self, user: Mapping[str, Any]) -> None:
        # Full-row update, query-id-keyed like every other update at the pin.
        # Box-measured trap: WITHOUT a `columns` query the route answers "ok"
        # and applies NOTHING; the columns list names the body fields to
        # write (password edits also need passwordType to land with them).
        owner = str(user.get("owner", ""))
        name = str(user.get("name", ""))
        columns = ",".join(
            key
            for key in user
            if key not in {"owner", "name", "id", "createdTime", "updatedTime"}
        )
        self._call(
            "POST",
            "/api/update-user",
            query={"id": f"{owner}/{name}", "columns": columns},
            payload=dict(user),
        )

    def delete_application(self, row: Mapping[str, Any]) -> None:
        # Delete routes read the body row (measured: a query-keyed POST with
        # no body answers 'invalid JSON: unexpected end of JSON input').
        self._write("/api/delete-application", row)

    def set_user_field(self, *, organization: str, name: str, field: str, value: Any) -> None:
        """One-field partial update against the ``columns`` lane of update-user.

        Box-measured (v4.35.0): the field-suffixed route ``/api/update-user/<field>``
        does NOT exist at the pin ("the API ... does not exist, see /swagger"), and a
        full-row update WITHOUT the ``columns`` query answers "ok" while applying
        NOTHING (measured twice: the seeded password never moved). The real lane is
        ``POST /api/update-user?id=<owner>/<name>&columns=<a,b>`` with those fields on
        the body row; "Affected"/"Unaffected" is the honest signal.
        """

        columns = f"{field},passwordType" if field == "password" else field
        body: dict[str, Any] = {"owner": organization, "name": name, field: value}
        if field == "password":
            body["passwordType"] = "bcrypt"
        self._call(
            "POST",
            "/api/update-user",
            query={"id": f"{organization}/{name}", "columns": columns},
            payload=body,
        )

    def get_group(self, organization: str, name: str) -> dict[str, Any] | None:
        return self._get_optional("/api/get-group", owner=organization, name=name)

    def add_group(self, group: Mapping[str, Any]) -> None:
        self._write("/api/add-group", group)

    def update_group(self, organization: str, name: str, group: Mapping[str, Any]) -> None:
        # Query-id-keyed and live-row-echoed like the org/app updates at this
        # pin (the id is owner/name and only the query carries it).
        self._write_update("/api/update-group", f"{organization}/{name}", group)

    def add_provider(self, provider: Mapping[str, Any]) -> None:
        self._write("/api/add-provider", provider)

    def update_provider(self, provider: Mapping[str, Any]) -> None:
        # Query-id-keyed like every update at the pin.
        owner = str(provider.get("owner", ""))
        name = str(provider.get("name", ""))
        self._write_update("/api/update-provider", f"{owner}/{name}", provider)

    # -- plumbing ------------------------------------------------------------

    def _get_optional(self, path: str, **parts: str) -> dict[str, Any] | None:
        query = _id_query(parts)
        try:
            response = self._call("GET", path, query=query)
        except CasdoorResponseError as error_value:
            if _is_not_found(error_value):
                return None
            raise
        if response.data is None:
            return None
        if isinstance(response.data, dict):
            return response.data
        raise CasdoorResponseError(f"Casdoor returned an unexpected payload for {path}.")

    def _write(self, path: str, body: Mapping[str, Any]) -> None:
        self._call("POST", path, payload=dict(body))

    def _write_update(self, path: str, row_id: str, body: Mapping[str, Any]) -> None:
        # Update routes read the target id from the query (measured: an update
        # POST without it answers 'the ID: "" is invalid').
        self._call("POST", path, query={"id": row_id}, payload=dict(body))

    def _call(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] = {},
        payload: Mapping[str, Any] | None = None,
    ) -> CasdoorResponse:
        url = f"{self._base_url}{path}"
        if query:
            url = f"{url}?{parse.urlencode(dict(sorted(query.items())))}"
        headers = {"Accept": "application/json"}
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(dict(payload)).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self._cookie is not None:
            headers["Cookie"] = self._cookie
        status, response_headers, raw = self._transport(method, url, headers, body)
        cookie = _session_cookie(response_headers)
        if cookie is not None:
            self._cookie = cookie
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise CasdoorResponseError(
                f"Casdoor answered {method} {path} with a non-JSON body (HTTP {status})."
            ) from exc
        if not isinstance(parsed, dict):
            raise CasdoorResponseError(f"Casdoor answered {method} {path} off-contract.")
        response = CasdoorResponse(
            status=str(parsed.get("status", "")),
            data=parsed.get("data"),
            msg=str(parsed.get("msg", "")),
        )
        if status == 404 or response.status == "error":
            raise CasdoorResponseError(
                f"Casdoor rejected {method} {path}: {response.msg or f'HTTP {status}'}",
                status_code=status,
            )
        if status >= 400:
            raise CasdoorResponseError(
                f"Casdoor answered {method} {path} with HTTP {status}.",
                status_code=status,
            )
        return response


def _id_query(parts: Mapping[str, str]) -> dict[str, str]:
    # Box-measured (v4.35.0, openmerge.me 2026-12-09): every id is
    # "owner/name". Organizations and applications live under the literal
    # owner "admin" (the built-in rows read back as admin/built-in and
    # admin/app-built-in; server-stamped owner on create too); users,
    # providers, and certs carry their explicit owner.
    if "owner" in parts:
        return {"id": f"{parts['owner']}/{parts['name']}"}
    return {"id": f"admin/{parts['name']}"}


def _is_not_found(error_value: CasdoorResponseError) -> bool:
    return error_value.status_code == 404 or "not found" in str(error_value).lower()


def _session_cookie(headers: Mapping[str, str]) -> str | None:
    for key, value in headers.items():
        if key.lower() == "set-cookie" and value.startswith("casdoor_session_id="):
            return value.split(";", 1)[0]
    return None


def _default_transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None
) -> tuple[int, Mapping[str, str], bytes]:
    req = request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with request.urlopen(req, timeout=_CASDOOR_TIMEOUT_SECONDS) as response:  # noqa: S310
            return response.status, dict(response.headers.items()), response.read()
    except error.HTTPError as exc:
        payload = exc.read() if exc.fp is not None else b""
        return exc.code, dict(exc.headers.items()) if exc.headers else {}, payload
