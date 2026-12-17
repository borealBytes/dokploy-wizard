"""Claim-and-configure lane for the Tailscale control plane (ADR 0037).

The friction-free answer to "give me the keys": the operator signs in ONCE
through Tailscale's own login page (their normal IdP, OTP, or passkey), and
the wizard mints its own least-privilege OAuth client against the admin
console's same-origin API, repairs the tailnet policy so the wizard's tags
exist, optionally mints a reusable auth key, and saves the pair into the
env file. No token pasting, no console scavenger hunt.

Anti-phishing posture (the disclosure the TUI shows before opening a
window — ADR 0037): this lane only ever talks to the three pinned origins
below, from THIS machine; it reads no form fields and stores no cookies
outside its own browser-profile directory; the only credential it creates
is a tailnet-owned OAuth client named ``dokploy-wizard`` that the operator
can watch disappear when they revoke it under Settings → Trust credentials.

Every endpoint shape and error string quoted here was measured 2026-12-16
against the new ``console.tailscale.com`` control plane; the traps that cost
the most time:

* the OAuth token exchange is FORM-encoded and the ``client_secret`` is the
  FULL ``tskey-client-...`` string — the trailing segment alone answers 401
  ``{"message":"API token invalid"}`` and Basic auth answers the same;
* the policy document is replaced with **POST** ``/acl`` — PATCH and PUT
  answer 405 ``method_not_allowed``;
* auth-key creation nests under ``capabilities.devices.create`` — one level
  shallower answers 400 ``exactly one capability scope must be populated``;
* the console's cookie API enforces ``Sec-Fetch-Site`` — the mint fetches
  must run INSIDE the page context (``page.evaluate``), and the first
  attempt after a fresh navigation can still answer 400 ``Sec-Fetch-Site
  header is empty`` — one retry fixes it (measured);
* devices are removed via the console API ``DELETE /admin/api/public/
  device/<numericId>`` — the v2 route family ``/devices/{id}`` (numeric,
  nodeId, name, and IP all probed) answers 404 on this control plane, so
  the ghost sweep belongs to the claim (cookie) moment, not to the bearer
  lane.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

TAILSCALE_API_BASE = "https://api.tailscale.com"
TAILSCALE_CONSOLE_BASE = "https://console.tailscale.com"
TAILSCALE_LOGIN_BASE = "https://login.tailscale.com"
# The lane refuses to navigate the sign-in step anywhere off these hosts;
# this tuple IS the anti-phishing boundary (ADR 0037).
PINNED_ORIGINS: tuple[str, ...] = (
    TAILSCALE_API_BASE,
    TAILSCALE_CONSOLE_BASE,
    TAILSCALE_LOGIN_BASE,
)

CLIENT_DESCRIPTION = "dokploy-wizard"
# A client holding devices-write may only be minted once every declared tag
# already exists in the policy (measured: 400 "requested tags [...] are
# invalid or not permitted"). The bootstrap client therefore carries the
# policy scope alone, the lane adds the tags, and the real client is minted
# against the repaired policy.
BOOTSTRAP_SCOPES: tuple[str, ...] = ("policy_file", "tailnets:read")
FULL_SCOPES: tuple[str, ...] = ("devices:core", "auth_keys", "policy_file", "tailnets:read")
AUTH_KEY_EXPIRY_SECONDS = 90 * 24 * 60 * 60  # the longest option the API allows
# The renew lane's horizon: rotate a key that has less than this much life
# left (the cron note in ADR 0037 runs monthly, so a month of slack is the
# smallest window that can never wake up on a dead key).
RENEW_BEFORE_SECONDS_DEFAULT = 30 * 24 * 60 * 60
RENEW_BEFORE_DAYS_DEFAULT = RENEW_BEFORE_SECONDS_DEFAULT // 86_400
GHOST_OFFLINE_SECONDS = 24 * 60 * 60
CONSOLE_KEYS_PATH = "/admin/api/public/tailnet/-/keys/"
CONSOLE_KEY_PATH = "/admin/api/public/tailnet/-/keys/"  # + keyId for DELETE
CONSOLE_SELF_PATH = "/admin/api/self"
CONSOLE_DEVICE_PATH = "/admin/api/public/device/"  # + numericId
KEYS_LOGIN_PATH = "/api/v2/oauth/token"
# Measured 2026-12-17 against the reference tailnet with the wizard's own
# client: POST answers the created row INCLUDING ``id`` and the one-time
# ``key``; GET answers ``{"keys": […]}`` with id/description/created/expires
# and NO secret (no key prefix either — so a stored key cannot be matched to
# its row by its own text, which is why rotation retires by description and
# id instead); DELETE answers 200 with an empty body.
API_KEYS_PATH = "/api/v2/tailnet/-/keys"

# Callbacks: status lines (never secrets) and the sign-in URL to open.
StatusFn = Callable[[str], None]
_NOOP_STATUS: StatusFn = lambda _message: None  # noqa: E731


class TailscaleClaimError(RuntimeError):
    """One measured refusal, worded for operators."""


# -- credentials ---------------------------------------------------------------


@dataclass(frozen=True)
class TailscaleOAuth:
    """The env-file pair. ``client_secret`` carries the FULL
    ``tskey-client-...`` string (measured token-exchange contract)."""

    client_id: str
    client_secret: str

    @classmethod
    def from_env(cls, values: Mapping[str, str]) -> "TailscaleOAuth | None":
        from dokploy_wizard.operator_keys import TAILSCALE_OAUTH_ENV_KEYS

        client_id, client_secret = (
            (values.get(key) or "").strip() for key in TAILSCALE_OAUTH_ENV_KEYS
        )
        if client_id and client_secret:
            return cls(client_id=client_id, client_secret=client_secret)
        return None

    def as_env(self) -> dict[str, str]:
        from dokploy_wizard.operator_keys import TAILSCALE_OAUTH_ENV_KEYS

        return dict(
            zip(TAILSCALE_OAUTH_ENV_KEYS, (self.client_id, self.client_secret), strict=True)
        )


# -- the v2 API client (bearer lane) --------------------------------------------


def urlopen_json(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    body: str | None,
) -> tuple[int, Any]:
    request = Request(url, data=body.encode() if body is not None else None, method=method)
    for key, value in headers.items():
        request.add_header(key, value)
    try:
        with urlopen(request, timeout=30) as response:
            payload = response.read().decode("utf-8")
            return response.status, (json.loads(payload) if payload else {})
    except HTTPError as error:
        payload = error.read().decode("utf-8", errors="replace")
        try:
            return error.code, json.loads(payload)
        except ValueError:
            return error.code, {"message": payload[:200]}


class JsonHttp(Protocol):
    def __call__(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: str | None,
    ) -> tuple[int, Any]: ...


class TailscaleApi:
    """Bearer-lane calls the claim and reruns need. The token is exchanged
    lazily and cached; expiry is honoured client-side."""

    def __init__(self, oauth: TailscaleOAuth, *, http: JsonHttp = urlopen_json) -> None:
        self._oauth = oauth
        self._http = http
        self._token = ""
        self._token_deadline = 0.0

    def access_token(self) -> str:
        if self._token and time.time() < self._token_deadline:
            return self._token
        status, payload = self._http(
            "POST",
            TAILSCALE_API_BASE + KEYS_LOGIN_PATH,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=urlencode(
                {
                    "client_id": self._oauth.client_id,
                    # measured: the full tskey-client string is the secret;
                    # the trailing segment alone answers 401.
                    "client_secret": self._oauth.client_secret,
                }
            ),
        )
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if status != 200 or not token:
            message = payload.get("message") if isinstance(payload, dict) else payload
            raise TailscaleClaimError(
                f"token exchange failed ({status}): {message} — check the "
                "TAILSCALE_OAUTH_CLIENT_* pair (the SECRET must be the full tskey-client string)"
            )
        self._token = str(token)
        self._token_deadline = time.time() + int(payload.get("expires_in") or 3600) - 60
        return self._token

    def _authorized(self, method: str, path: str, body: str | None = None) -> Any:
        status, payload = self._http(
            method,
            TAILSCALE_API_BASE + path,
            headers={
                "Authorization": f"Bearer {self.access_token()}",
                "Content-Type": "application/json",
            },
            body=body,
        )
        if status >= 400:
            message = payload.get("message") if isinstance(payload, dict) else payload
            raise TailscaleClaimError(f"{method} {path} failed ({status}): {message}")
        return payload

    def policy(self) -> dict[str, Any]:
        payload = self._authorized("GET", "/api/v2/tailnet/-/acl")
        return payload if isinstance(payload, dict) else {}

    def save_policy(self, policy: Mapping[str, Any]) -> None:
        # measured 2026-12-16: PATCH and PUT answer 405 here; POST replaces.
        self._authorized("POST", "/api/v2/tailnet/-/acl", json.dumps(dict(policy)))

    def devices(self) -> list[dict[str, Any]]:
        payload = self._authorized("GET", "/api/v2/tailnet/-/devices")
        rows = payload.get("devices") if isinstance(payload, dict) else None
        return list(rows) if isinstance(rows, list) else []

    def mint_auth_key(
        self,
        *,
        tags: Sequence[str],
        description: str = CLIENT_DESCRIPTION,
        expiry_seconds: int = AUTH_KEY_EXPIRY_SECONDS,
    ) -> str:
        return self.create_auth_key(
            tags=tags, description=description, expiry_seconds=expiry_seconds
        ).key

    def create_auth_key(
        self,
        *,
        tags: Sequence[str],
        description: str = CLIENT_DESCRIPTION,
        expiry_seconds: int = AUTH_KEY_EXPIRY_SECONDS,
    ) -> "MintedAuthKey":
        body = json.dumps(
            {
                "description": description,
                # measured: the create object nests under "devices"; one
                # level shallower answers "exactly one capability scope".
                "capabilities": {
                    "devices": {
                        "create": {
                            "reusable": True,
                            "ephemeral": False,
                            "preauthorized": True,
                            "tags": list(tags),
                        }
                    }
                },
                "expirySeconds": int(expiry_seconds),
            }
        )
        payload = self._authorized("POST", API_KEYS_PATH, body)
        key = payload.get("key") if isinstance(payload, dict) else None
        if not key:
            raise TailscaleClaimError("auth key mint returned no key")
        return MintedAuthKey(
            key=str(key),
            key_id=str(payload.get("id") or ""),
            expires=str(payload.get("expires") or ""),
        )

    def list_auth_keys(self) -> tuple[dict[str, Any], ...]:
        payload = self._authorized("GET", API_KEYS_PATH)
        rows = payload.get("keys") if isinstance(payload, dict) else None
        return tuple(row for row in (rows or []) if isinstance(row, dict))

    def retire_auth_key(self, key_id: str) -> None:
        """Delete one key row; a row that is already gone counts as retired."""
        status, payload = self._http(
            "DELETE",
            TAILSCALE_API_BASE + API_KEYS_PATH + "/" + key_id,
            headers={"Authorization": f"Bearer {self.access_token()}"},
            body=None,
        )
        if status == 404:
            return
        if status >= 400:
            message = payload.get("message") if isinstance(payload, dict) else payload
            raise TailscaleClaimError(f"auth key retire failed ({status}): {message}")


# -- auth-key roster (pure; measured shapes from 2026-12-17) ------------------------


@dataclass(frozen=True)
class MintedAuthKey:
    """One freshly minted key: the secret, its row id, and its absolute expiry."""

    key: str
    key_id: str
    expires: str


@dataclass(frozen=True)
class AuthKeyRow:
    key_id: str
    description: str
    expires: str


@dataclass(frozen=True)
class AuthKeyStatus:
    """What the roster says about the lane's own reusable key — no secrets."""

    wizard_rows: int
    seconds_left: int | None
    renew_due: bool

    def summary(self) -> str:
        if self.seconds_left is None:
            return (
                f"auth key: expiry unknown ({self.wizard_rows} wizard row(s) readable)"
                if self.wizard_rows
                else "auth key: no wizard-minted key on the tailnet yet"
            )
        days, rest = divmod(max(self.seconds_left, 0), 86_400)
        hours = rest // 3_600
        state = " — renew due" if self.renew_due else ""
        return (
            f"auth key: {days} d {hours} h left across {self.wizard_rows} "
            f"wizard row(s){state}"
        )


def parse_auth_key_rows(rows: Sequence[Mapping[str, Any]]) -> tuple[AuthKeyRow, ...]:
    """Tolerant parse of the roster: a row without an id is not a row."""
    parsed: list[AuthKeyRow] = []
    for row in rows:
        key_id = str(row.get("id") or "").strip()
        if not key_id:
            continue
        parsed.append(
            AuthKeyRow(
                key_id=key_id,
                description=str(row.get("description") or "").strip(),
                expires=str(row.get("expires") or "").strip(),
            )
        )
    return tuple(parsed)


def _expiry_seconds(expires: str, *, now: float) -> int | None:
    if not expires:
        return None
    try:
        stamped = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(stamped.timestamp() - now)


def auth_key_status(
    rows: Sequence[Mapping[str, Any]],
    *,
    now: float,
    renew_before_seconds: int = RENEW_BEFORE_SECONDS_DEFAULT,
) -> AuthKeyStatus:
    """The lane's own key health: the LATEST expiry it can find.

    Only rows carrying the lane's description count — the operator's hand
    minted keys are theirs, and the renew lane never touches them. An expired
    or unparseable expiry reads as due: a key the lane cannot vouch for is a
    key the box should not have to discover at re-auth time.
    """
    owned = [row for row in parse_auth_key_rows(rows) if row.description == CLIENT_DESCRIPTION]
    lives = [
        life
        for life in (_expiry_seconds(row.expires, now=now) for row in owned)
        if life is not None
    ]
    seconds_left = max(lives) if lives else None
    return AuthKeyStatus(
        wizard_rows=len(owned),
        seconds_left=seconds_left,
        renew_due=seconds_left is None or seconds_left <= renew_before_seconds,
    )


# -- pure policy repair ----------------------------------------------------------


def ensure_tag_owner_in_policy(
    policy: Mapping[str, Any],
    tags: Sequence[str],
    *,
    owner: str = "autogroup:member",
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Return ``(policy, added)`` with each tag present in ``tagOwners``.

    Existing entries survive verbatim — the lane never rewrites the
    operator's grants, only adds the missing tag-owner rows.
    """
    merged = dict(policy)
    tag_owners = dict(merged.get("tagOwners") or {})
    added: list[str] = []
    for tag in tags:
        if tag not in tag_owners:
            tag_owners[tag] = [owner]
            added.append(tag)
    merged["tagOwners"] = tag_owners
    return merged, tuple(added)


def ghost_rows(
    devices: Sequence[Mapping[str, Any]],
    *,
    hostname: str,
    offline_before: float,
) -> list[str]:
    """Numeric ids of stale rows claiming ``hostname`` (or ``hostname-N``)
    that have not checked in for longer than ``offline_before`` (epoch)."""
    ids: list[str] = []
    for device in devices:
        name = str(device.get("hostname") or "")
        if name != hostname and not name.startswith(f"{hostname}-"):
            continue
        if device.get("connectedToControl"):
            continue
        if _seen_epoch(str(device.get("lastSeen") or "")) > offline_before:
            continue
        device_id = str(device.get("id") or "")
        if device_id:
            ids.append(device_id)
    return ids


def _seen_epoch(last_seen: str) -> float:
    if not last_seen:
        return 0.0
    from datetime import datetime

    try:
        return datetime.fromisoformat(last_seen.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


# -- console (cookie) lane protocol ----------------------------------------------


class ConsoleLane(Protocol):
    """What the browser session (or a test fake) must provide. All cookie
    traffic stays inside the session; only the returned pair escapes."""

    def signed_in(self) -> bool: ...
    def create_client(self, *, scopes: Sequence[str], tags: Sequence[str]) -> TailscaleOAuth: ...
    def delete_client(self, client_id: str) -> None: ...
    def delete_device(self, device_id: str) -> bool: ...
    def close(self) -> None: ...


ConsoleSessionFactory = Callable[[StatusFn], ConsoleLane]


# -- receipt ----------------------------------------------------------------------


@dataclass
class ClaimReceipt:
    client_id: str
    scopes: tuple[str, ...]
    tags: tuple[str, ...]
    policy_tags_added: tuple[str, ...] = ()
    auth_key_minted: bool = False
    ghosts_removed: tuple[str, ...] = ()
    reused_credential: bool = False
    notes: list[str] = field(default_factory=list)
    # roster health (secret-free) and the rows a rotation superseded.
    auth_key_status: AuthKeyStatus | None = None
    auth_key_expires: str = ""
    auth_keys_retired: tuple[str, ...] = ()
    # one-time auth key; deliberately never rendered by redacted_lines.
    _minted_key: str | None = field(default=None, repr=False, compare=False)

    def redacted_lines(self) -> list[str]:
        lines = [
            f"tailscale claim: client {self.client_id} (scopes: {', '.join(self.scopes)})",
            f"  tags: {', '.join(self.tags) or 'none'}",
        ]
        if self.policy_tags_added:
            lines.append(f"  policy: tagOwners added {', '.join(self.policy_tags_added)}")
        if self.ghosts_removed:
            lines.append(f"  policy: removed {len(self.ghosts_removed)} stale device row(s)")
        lines.append(
            "  auth key: minted (reusable, 90d, written to the env file)"
            if self.auth_key_minted
            else "  auth key: left as-is (the env pair keeps driving registration)"
        )
        if self.auth_key_expires:
            lines.append(f"  auth key: expires {self.auth_key_expires}")
        if self.auth_keys_retired:
            lines.append(
                f"  auth key: retired {len(self.auth_keys_retired)} superseded row(s)"
            )
        if self.auth_key_status is not None:
            lines.append(f"  {self.auth_key_status.summary()}")
        if self.reused_credential:
            lines.append("  credential: reused the pair already in the env file")
        lines.extend(f"  note: {note}" for note in self.notes)
        return lines


def _read_key_status(
    api: TailscaleApi,
    receipt: ClaimReceipt,
    *,
    renew_before_seconds: int,
) -> AuthKeyStatus:
    """Roster health, best effort: an unreadable roster is reported, not fatal.

    A pre-`auth_keys` credential (or a control plane that says no) must not
    stop a policy repair; the renew lane then treats the key as due, which is
    the safe direction for a credential the box signs in with.
    """
    try:
        status = auth_key_status(
            api.list_auth_keys(), now=time.time(), renew_before_seconds=renew_before_seconds
        )
    except TailscaleClaimError as error:
        receipt.notes.append(f"auth key roster unreadable ({error}); treating the key as due")
        return AuthKeyStatus(wizard_rows=0, seconds_left=None, renew_due=True)
    receipt.auth_key_status = status
    return status


def _rotate_auth_key(
    api: TailscaleApi,
    receipt: ClaimReceipt,
    *,
    tags: Sequence[str],
) -> str:
    """Mint the fresh key and retire every older row the lane itself minted."""
    minted = api.create_auth_key(tags=tags, description=CLIENT_DESCRIPTION)
    receipt.auth_key_minted = True
    receipt.auth_key_expires = minted.expires
    try:
        rows = api.list_auth_keys()
    except TailscaleClaimError as error:
        # The key is minted and that is what the box signs in with; a roster
        # that vanished between the calls must not fail the pass.
        receipt.notes.append(
            f"auth key roster unreadable after the mint ({error}); superseded rows left in place"
        )
        return minted.key
    for row in parse_auth_key_rows(rows):
        if row.description != CLIENT_DESCRIPTION or row.key_id == minted.key_id:
            continue  # an operator's own key is theirs to keep
        api.retire_auth_key(row.key_id)
        receipt.auth_keys_retired += (row.key_id,)
    return minted.key


# -- the lane ----------------------------------------------------------------------


def run_claim(
    *,
    env_values: Mapping[str, str],
    tags: Sequence[str],
    hostname: str = "",
    session_factory: ConsoleSessionFactory | None = None,
    http: JsonHttp = urlopen_json,
    on_status: StatusFn = _NOOP_STATUS,
    mint_auth_key: bool = False,
    renew: bool = False,
    renew_before_seconds: int = RENEW_BEFORE_SECONDS_DEFAULT,
    force_mint: bool = False,
    sweep_ghosts: bool = True,
) -> tuple[ClaimReceipt, TailscaleOAuth | None]:
    """Claim (or verify-and-reuse) the wizard's tailnet credential.

    When the env already carries a usable pair and ``force_mint`` is False
    the browser never opens — the pair is verified against the policy
    endpoint and, if asked, a fresh auth key is minted with it (the reuse
    path the operator gets for free by leaving the keys in ``.install.env``
    or typing them into the TUI). Otherwise ``session_factory`` must supply
    a console lane (the browser, or a test fake) and the full bootstrap →
    repair → mint → retire sequence runs.

    The key half comes with a renew lane (ADR 0037): the roster is always
    read and reported, ``mint_auth_key`` rotates now, and ``renew`` rotates
    only when the key has less than ``renew_before_seconds`` of life left —
    the idempotent shape a monthly cron wants. A rotation retires the rows it
    superseded, so the tailnet never accumulates wizard keys.
    """
    tags = tuple(dict.fromkeys(tag.strip() for tag in tags if tag.strip()))
    existing = None if force_mint else TailscaleOAuth.from_env(env_values)
    if existing is not None:
        on_status("verifying the existing wizard credential…")
        api = TailscaleApi(existing, http=http)
        policy = api.policy()
        merged, added = ensure_tag_owner_in_policy(policy, tags)
        if added:
            api.save_policy(merged)
        receipt = ClaimReceipt(
            client_id=existing.client_id,
            scopes=FULL_SCOPES,
            tags=tags,
            policy_tags_added=added,
            reused_credential=True,
        )
        status = _read_key_status(api, receipt, renew_before_seconds=renew_before_seconds)
        if mint_auth_key or (renew and status.renew_due):
            receipt._minted_key = _rotate_auth_key(
                api, receipt, tags=tags or _client_tags_from(env_values)
            )
            status = _read_key_status(api, receipt, renew_before_seconds=renew_before_seconds)
        elif renew:
            receipt.notes.append(f"renew not due: {status.summary()}")
        return receipt, existing
    if session_factory is None:
        raise TailscaleClaimError(
            "no wizard credential in the env file and no browser lane available — "
            "sign in once (the claim flow) or paste the pair manually; see docs/deployment.md"
        )
    session = session_factory(on_status)
    try:
        on_status("opening the Tailscale sign-in…")
        deadline = time.time() + 10 * 60
        while not session.signed_in():
            if time.time() > deadline:
                raise TailscaleClaimError("sign-in window timed out after 10 minutes")
            on_status("waiting for sign-in in the browser window…")
            time.sleep(2)
        on_status("signed in — minting the bootstrap policy credential…")
        bootstrap = session.create_client(scopes=BOOTSTRAP_SCOPES, tags=())
        api = TailscaleApi(bootstrap, http=http)
        merged, added = ensure_tag_owner_in_policy(api.policy(), tags)
        if added:
            api.save_policy(merged)
        on_status(f"policy repaired (added {', '.join(added) or 'nothing'}) — minting full client…")
        full = session.create_client(scopes=FULL_SCOPES, tags=tags)
        session.delete_client(bootstrap.client_id)
        receipt = ClaimReceipt(
            client_id=full.client_id,
            scopes=FULL_SCOPES,
            tags=tags,
            policy_tags_added=added,
        )
        if sweep_ghosts and hostname:
            full_api = TailscaleApi(full, http=http)
            doomed = ghost_rows(
                full_api.devices(),
                hostname=hostname,
                offline_before=time.time() - GHOST_OFFLINE_SECONDS,
            )
            for device_id in doomed:
                if session.delete_device(device_id):
                    receipt.ghosts_removed += (device_id,)
        else:
            full_api = TailscaleApi(full, http=http)
            _ = full_api  # verify the new pair works before persisting it
            full_api.policy()
        status = _read_key_status(full_api, receipt, renew_before_seconds=renew_before_seconds)
        if mint_auth_key or (renew and status.renew_due):
            receipt._minted_key = _rotate_auth_key(
                full_api, receipt, tags=tags or _client_tags_from(env_values)
            )
        return receipt, full
    finally:
        session.close()


def _client_tags_from(env_values: Mapping[str, str]) -> tuple[str, ...]:
    raw = (env_values.get("TAILSCALE_TAGS") or "").strip()
    return tuple(tag.strip() for tag in raw.split(",") if tag.strip())


# -- env-file writer ---------------------------------------------------------------


def upsert_env_keys(path: Path, values: Mapping[str, str]) -> None:
    """Add or update ``KEY=value`` lines in the env file in place.

    Comments, ordering, and unrelated lines survive; new keys append. The
    file's mode is pulled down to 0600 (never up) and the write is atomic,
    because this file holds secrets (ADR 0037).
    """
    remaining = dict(values)
    try:
        original = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        original = ""
    lines = original.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    for index, line in enumerate(lines):
        key, separator, _value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        if key in remaining:
            lines[index] = f"{key}={remaining.pop(key)}\n"
    for key, value in remaining.items():
        lines.append(f"{key}={value}\n")
    payload = "".join(lines)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(payload, encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(path)


# -- receipt secret plumbing (attribute stash keeps the dataclass frozen-clean) ----


def take_minted_key(receipt: ClaimReceipt) -> str | None:
    """The one-time auth key, if the lane minted one (never printed)."""
    return getattr(receipt, "_minted_key", None)
