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
        # Application names carry the literal `app-` prefix (the built-in is
        # `app-built-in`), so the id is the name as given.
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

    def update_organization(self, organization: Mapping[str, Any]) -> None:
        self._write("/api/update-organization", organization)

    def add_application(self, application: Mapping[str, Any]) -> None:
        self._write("/api/add-application", application)

    def update_application(self, application: Mapping[str, Any]) -> None:
        self._write("/api/update-application", application)

    def add_user(self, user: Mapping[str, Any]) -> None:
        self._write("/api/add-user", user)

    def update_user(self, user: Mapping[str, Any]) -> None:
        # Casdoor's UpdateUser is a partial-update route: it applies exactly
        # the fields listed in an `columns` query parameter (measured shape:
        # /api/update-user/<field>?id=<org>/<user>; to confirm at checklist 6,
        # where a wrong field list would silently drop the update).
        self._write("/api/update-user", user)

    def set_user_field(self, *, organization: str, name: str, field: str, value: Any) -> None:
        """One-field partial update against the documented ``/api/update-user/<field>`` lane."""

        self._call(
            "POST",
            f"/api/update-user/{parse.quote(field, safe='')}",
            payload={
                "id": f"{organization}/{name}",
                field: value,
            },
        )

    def add_provider(self, provider: Mapping[str, Any]) -> None:
        self._write("/api/add-provider", provider)

    def update_provider(self, provider: Mapping[str, Any]) -> None:
        self._write("/api/update-provider", provider)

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
    # Organizations and applications are addressed by bare name; users,
    # providers, and certs by owner/name (Casdoor's id convention).
    if "owner" in parts:
        return {"id": f"{parts['owner']}/{parts['name']}"}
    return {"id": parts["name"]}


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
