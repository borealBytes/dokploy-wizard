"""Contabo provider flow for the claim gateway (ADR 0038).

The Contabo story the gateway finally closes: API credentials exist only
because a human pressed a button in the panel, and every follow-up (second
user, rotation) had the same panel-only friction. Here the human supplies
their credentials ONCE through the PIN-gated tunnel form, and the wizard
drives the panel-equivalent API calls headlessly with them.

Everything below was measured 2026-12-17 against the live account (the URL
shapes come from Contabo's own published OpenAPI spec, vendored in the
``contabo/cntb`` repo at ``openapi/api/openapi.yaml``):

* OAuth2 password grant lives at Keycloak —
  ``POST https://auth.contabo.com/auth/realms/contabo/protocol/openid-connect/token``
  (form-encoded; ``api.contabo.com/v1/public/token`` answers nginx-404 — the
  URL that costs a probe cycle to learn); the access token lives 300 seconds.
* ``GET /v1/users`` answers 200 for the password-grant bearer (the reference
  account holds two user rows); the API-username is the panel login email and
  the API password is the special second password set under API Access — the
  two are not the same string, and a login failure usually means exactly that.
* ``PUT /v1/users/client/secret`` rotates the calling pair's secret (the new
  value arrives in ``data[0].secret``; the old one dies immediately).
* ``POST /v1/users`` creates a user — required: firstName, lastName, email,
  enabled, locale, totp — and Contabo itself emails them to set their own
  password ("You can't specify any password / secrets for the user", per the
  spec). Role-scoping stays the open ledger line (roles API); the invite we
  create is enabled with no roles until that lands.
"""

from __future__ import annotations

import json
import re
import secrets
import uuid
from collections.abc import Callable, Mapping
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dokploy_wizard.claim_gateway.browser import (
    BrowserLaneError,
    LogFn,
    ReplayBrowser,
    ReplayBrowserApi,
    SessionScript,
    ensure_signed_in,
)
from dokploy_wizard.claim_gateway.hub import BrowserFlow, ClaimOutcome, FormField, ProviderFlow
from dokploy_wizard.snapshots.base import CONTABO_API_ENV_KEYS

AUTH_TOKEN_URL = "https://auth.contabo.com/auth/realms/contabo/protocol/openid-connect/token"
API_BASE = "https://api.contabo.com"
_TIMEOUT_SECONDS = 20

(
    ENV_CLIENT_ID,
    ENV_CLIENT_SECRET,
    ENV_USERNAME,
    ENV_PASSWORD,
) = CONTABO_API_ENV_KEYS

# -- the ADR 0041 sign-in door: selectors are DATA ----------------------------------
# TODO-MEASURE(ADR 0041 first live drive): every constant below is a guess pinned to
# the real page the first time a human's account drives the door; failures print the
# page's own headings and buttons, so each correction stays a one-line change here.
API_ACCESS_URL = "https://my.contabo.com/account/api_access"
CONTABO_SCRIPT = SessionScript(
    slug="contabo",
    origins=("https://auth.contabo.com", "https://my.contabo.com"),
    login_url="https://my.contabo.com/account/login",
    probe_url=API_ACCESS_URL,
    user_selector="#username",  # the Keycloak default-theme ids
    pass_selector="#password",
    submit_selector="#kc-login",
    code_selector="#otp",
)
_RE_UUID = re.compile(r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b")
_RE_SECRET = re.compile(r"\b[A-Za-z0-9]{30,}\b")
_RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_API_PW_SELECTOR = "input[name=apiPassword], input#apiPassword"
_API_PW_CONFIRM_SELECTOR = "input[name=apiPasswordConfirm], input#apiPasswordConfirm"
_API_PW_SAVE_SELECTOR = "button[type=submit]"


def _first(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text)
    return match.group(0) if match else ""


def _labelled_value(text: str, label: str, pattern: re.Pattern[str]) -> str:
    """First line containing ``label`` (or the line after it) that holds a value
    shaped like ``pattern`` — innerText scanning survives the SPA's markup."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if label in line.lower():
            window = " ".join(lines[index : index + 2])
            found = pattern.search(window)
            if found:
                return found.group(0)
    return ""


class PanelApi(Protocol):
    """The headless half, injectable so tests never touch Contabo."""

    def token(self, client_id: str, client_secret: str, username: str, password: str) -> str: ...

    def users(self, bearer: str) -> list[dict[str, Any]]: ...

    def rotate_client_secret(self, bearer: str) -> str: ...

    def create_user(self, bearer: str, payload: Mapping[str, Any]) -> str: ...


class HttpPanelApi:
    """Real transport: stdlib only, one JSON-or-form call per method."""

    def _call(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None = None,
    ) -> dict[str, Any]:
        request = Request(url, data=body, method=method, headers=dict(headers))
        try:
            with urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
                raw = response.read().decode("utf-8", "replace")
        except HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:300]
            raise _api_error(error.code, detail) from error
        except URLError as error:
            raise RuntimeError(f"network error talking to Contabo: {error.reason}") from error
        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError as parse_error:
            raise RuntimeError(f"Contabo answered non-JSON: {raw[:200]}") from parse_error

    def token(self, client_id: str, client_secret: str, username: str, password: str) -> str:
        form = urlencode(
            {
                "grant_type": "password",
                "client_id": client_id,
                "client_secret": client_secret,
                "username": username,
                "password": password,
            }
        ).encode()
        payload = self._call(
            "POST",
            AUTH_TOKEN_URL,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            body=form,
        )
        token = str(payload.get("access_token") or "")
        if not token:
            raise RuntimeError("Contabo returned a token response without access_token")
        return token

    def users(self, bearer: str) -> list[dict[str, Any]]:
        payload = self._call(
            "GET",
            f"{API_BASE}/v1/users?size=10",
            headers=_api_headers(bearer),
        )
        items = payload.get("data") or payload.get("items") or []
        return list(items) if isinstance(items, list) else []

    def rotate_client_secret(self, bearer: str) -> str:
        payload = self._call(
            "PUT",
            f"{API_BASE}/v1/users/client/secret",
            headers=_api_headers(bearer),
        )
        rows = payload.get("data") or []
        secret = str(rows[0].get("secret") or "") if rows else ""
        if not secret:
            raise RuntimeError("secret rotation returned no data[0].secret")
        return secret

    def create_user(self, bearer: str, payload_body: Mapping[str, Any]) -> str:
        payload = self._call(
            "POST",
            f"{API_BASE}/v1/users",
            headers={**_api_headers(bearer), "Content-Type": "application/json"},
            body=json.dumps(dict(payload_body)).encode(),
        )
        rows = payload.get("data") or []
        user_id = str(rows[0].get("userId") or "") if rows else ""
        return user_id or "(created)"


def _api_headers(bearer: str) -> dict[str, str]:
    # x-request-id is a REQUIRED header on these endpoints (uuid4 per call).
    return {
        "Authorization": f"Bearer {bearer}",
        "Accept": "application/json",
        "x-request-id": str(uuid.uuid4()),
    }


def _api_error(code: int, detail: str) -> RuntimeError:
    brief = detail
    try:
        parsed = json.loads(detail)
        for key in ("message", "error", "error_description"):
            if isinstance(parsed, dict) and parsed.get(key):
                brief = str(parsed[key])[:200]
                break
    except (json.JSONDecodeError, TypeError):
        pass
    return RuntimeError(f"HTTP {code}: {brief}")


def make_contabo_flow(
    env_values: Mapping[str, str],
    *,
    panel: PanelApi | None = None,
    browser_factory: Callable[[LogFn], ReplayBrowserApi] | None = None,
) -> ProviderFlow:
    """Build the contabo lane: verify, optionally rotate, optionally invite."""
    api = panel or HttpPanelApi()

    def handle(values: Mapping[str, str]) -> ClaimOutcome:
        username = (values.get("username") or "").strip() or env_values.get(
            ENV_USERNAME, ""
        ).strip()
        password = (values.get("password") or "").strip() or env_values.get(
            ENV_PASSWORD, ""
        ).strip()
        client_id = (values.get("client_id") or "").strip() or env_values.get(
            ENV_CLIENT_ID, ""
        ).strip()
        client_secret = (values.get("client_secret") or "").strip() or env_values.get(
            ENV_CLIENT_SECRET, ""
        ).strip()
        missing = [
            label
            for label, value in (
                ("username", username),
                ("API password", password),
                ("client id", client_id),
                ("client secret", client_secret),
            )
            if not value
        ]
        if missing:
            return ClaimOutcome(
                ok=False,
                error="missing input: " + ", ".join(missing)
                + " (blank client id/secret fall back to the env file)",
            )
        try:
            bearer = api.token(client_id, client_secret, username, password)
        except RuntimeError as error:
            return ClaimOutcome(
                ok=False,
                error=f"credential probe failed — {error} (note: the API password is the "
                "special one under my.contabo.com → API Access, not the panel login password)",
            )
        receipts: list[str] = []
        env_updates: dict[str, str] = {}
        try:
            rows = api.users(bearer)
        except RuntimeError as error:
            return ClaimOutcome(ok=False, error=f"credential probe failed — {error}")
        receipts.append(
            f"credentials verified: the API accepted this pair "
            f"({len(rows)} user row(s) visible)"
        )
        if username != env_values.get(ENV_USERNAME, "").strip():
            env_updates[ENV_USERNAME] = username
            receipts.append("env: username updated to the submitted value")
        if password != env_values.get(ENV_PASSWORD, "").strip():
            env_updates[ENV_PASSWORD] = password
            receipts.append("env: API password updated to the submitted value")
        if (values.get("rotate") or "").strip():
            try:
                new_secret = api.rotate_client_secret(bearer)
            except RuntimeError as error:
                return ClaimOutcome(
                    ok=False,
                    error=f"probe passed but rotation failed — {error}",
                    receipts=tuple(receipts),
                )
            env_updates[ENV_CLIENT_SECRET] = new_secret
            receipts.append(
                "client secret rotated; the old value is dead and the new one is in the env file"
            )
        second_email = (values.get("second_user_email") or "").strip()
        if second_email:
            local_part = second_email.split("@", 1)[0] or "wizard"
            body = {
                "firstName": local_part[:120],
                "lastName": "wizard-invite",
                "email": second_email,
                "enabled": True,
                "totp": False,
                "locale": "en",
            }
            try:
                user_id = api.create_user(bearer, body)
            except RuntimeError as error:
                receipts.append(
                    f"second user {second_email} NOT created — {error} "
                    "(roles stay empty until the role-scoping ledger line lands)"
                )
                return ClaimOutcome(ok=False, error="; ".join(receipts), receipts=tuple(receipts))
            receipts.append(
                f"second user {second_email} created (id {user_id}); Contabo emails them to set"
                " their own password — panel-only by design (no secret is ever POSTed here)"
            )
        return ClaimOutcome(ok=True, receipts=tuple(receipts), env_updates=env_updates)

    def _launch(log: LogFn) -> ReplayBrowserApi:
        return ReplayBrowser(CONTABO_SCRIPT, log)

    def browser_run(values: Mapping[str, str], log: LogFn) -> ClaimOutcome:
        """The ADR 0041 door: log in normally, the wizard fetches the four."""
        browser = (browser_factory or _launch)(log)
        try:
            ensure_signed_in(browser, values, log)
            log("reading the API Access card from your own session…")
            browser.goto(API_ACCESS_URL)
            text = browser.page_text()
            client_id = _labelled_value(text, "client id", _RE_UUID) or _first(_RE_UUID, text)
            client_secret = _labelled_value(text, "secret", _RE_SECRET)
            api_user = (
                (values.get("login_user") or "").strip()
                or _labelled_value(text, "api user", _RE_EMAIL)
                or _first(_RE_EMAIL, text)
            )
            if not client_id or not client_secret:
                raise BrowserLaneError(
                    "the API Access card did not give up its client pair — it said: "
                    + browser.describe_page()
                    + " (if this account has no API credentials yet, press Create on "
                    "the card once and rerun this door)"
                )
            # The API password rides its own form on the card: fill a fresh one
            # (we keep the generated value — never need to read it back) and
            # save. A card with no password form keeps the env's current one.
            generated = "dw-" + secrets.token_hex(16)
            api_password = ""
            set_fresh = False
            try:
                browser.fill(_API_PW_SELECTOR, generated)
                browser.fill(_API_PW_CONFIRM_SELECTOR, generated)
                browser.click(_API_PW_SAVE_SELECTOR)
                api_password = generated
                set_fresh = True
                log("set a fresh API password on the card (the old one dies now)")
            except Exception:  # noqa: BLE001 — no form: fall back to the saved password
                api_password = env_values.get(ENV_PASSWORD, "").strip()
            if not api_user:
                raise BrowserLaneError(
                    "the card showed the pair but no API user email — fill the panel "
                    "login field (it is your panel login email) and rerun"
                )
            log("proving the fetched quartet at the token endpoint before any write…")
            try:
                api.token(client_id, client_secret, api_user, api_password)
            except Exception as exc:  # noqa: BLE001 — named refusal, never a trace
                raise BrowserLaneError(
                    f"the fetched credentials failed Contabo's own token endpoint: {exc}"
                ) from exc
            updates = {
                ENV_CLIENT_ID: client_id,
                ENV_CLIENT_SECRET: client_secret,
                ENV_USERNAME: api_user,
                ENV_PASSWORD: api_password,
            }
            return ClaimOutcome(
                ok=True,
                receipts=(
                    "signed in with the panel login; the client pair was READ from the "
                    "API Access card"
                    + (" and a FRESH API password was set" if set_fresh else "")
                    + ", proven at the token endpoint, and stored as "
                    + ", ".join(f"{k}=<{len(v)} chars>" for k, v in sorted(updates.items()))
                    + " (the panel password never left the login form)",
                ),
                env_updates=updates,
            )
        finally:
            browser.close()

    def fields(_env: Mapping[str, str] = env_values) -> tuple[FormField, ...]:
        return (
            FormField(
                "username",
                "Contabo API user (your panel login email)",
                default=env_values.get(ENV_USERNAME, ""),
            ),
            FormField(
                "password",
                "Contabo API password",
                kind="password",
                help="the SPECIAL password on https://my.contabo.com/account/api_access "
                "— not the panel login password; they are different strings",
            ),
            FormField(
                "client_id",
                "Client id (from the API Access card)",
                default=env_values.get(ENV_CLIENT_ID, ""),
                help="Contabo demands this pair for EVERY API call and shows it only "
                "at https://my.contabo.com/account/api_access — it cannot be derived "
                "from the login; blank reuses the env file's value",
            ),
            FormField(
                "client_secret",
                "Client secret (from the same card)",
                kind="password",
                help="blank reuses the env file's value",
            ),
            FormField(
                "rotate",
                "Take over: rotate the client secret as part of this claim",
                kind="checkbox",
                help="the old secret dies the moment the new one arrives — the env "
                "file gets the new value",
            ),
            FormField(
                "second_user_email",
                "Optional second user (email)",
                kind="email",
                help="creates the user; they set their own password from Contabo's email",
            ),
        )

    return ProviderFlow(
        slug="contabo",
        title="Contabo credentials",
        blurb=(
            "Two doors in. The LOG-IN door (recommended): type your normal "
            "my.contabo.com login — the wizard signs in on Contabo's own page, READS "
            "the client pair off your API Access card, sets the API password itself "
            "when needed, proves everything at the token endpoint, and writes the "
            "config. The manual door below still takes the four values verbatim (the "
            "exact four on my.contabo.com/account/api_access) for headless scripts."
        ),
        fields=fields(),
        handler=handle,
        browser=BrowserFlow(
            fields=(
                FormField(
                    "login_user",
                    "Panel login (your Contabo email)",
                    "email",
                    default=env_values.get(ENV_USERNAME, ""),
                ),
                FormField(
                    "login_password",
                    "Panel login password",
                    "password",
                    help="your NORMAL my.contabo.com password — not the special API "
                    "one; fetching or setting that is this door's job",
                ),
                FormField(
                    "login_code",
                    "2FA code (only if Contabo asks)",
                    help="six digits from your authenticator; leave blank until challenged",
                ),
                FormField(
                    "login_link",
                    "Or paste a link from a Contabo login email",
                    help="magic-link logins: open the email, copy the button's link here",
                ),
            ),
            run=browser_run,
            button="Log in to Contabo & fetch the pair",
        ),
    )
