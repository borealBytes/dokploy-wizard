# ruff: noqa: E501
"""Cloudflare credential bootstrap over the official ``cf`` CLI (ADR 0029 B5).

ADR 0029 demotes Cloudflare to DNS-only and puts the official ``cf`` CLI
(ADR 0027 CLI-first, applied to networking) in charge of the *config* lane:
the operator supplies only ``ROOT_DOMAIN``, a device-flow consent (asked only
when the box session cannot already mint) produces a zone-scoped ``cfut_``
USER token named ``{stack}-wizard``, and the wizard persists it in the state
directory. The typed API client (:mod:`.cloudflare`) stays the runtime lane —
the cf CLI has no machine-output mode, only the lenient stdout-JSON parsing
documented here.

Measured CLI shapes (2026-12-14, cf@1.1.0, plus the 2026-12-13 beta.28 audit
re-verified by the B2 addendum):

* stdout is the JSON payload; a ``result_info: {...}`` line may print BEFORE
  the payload on any verb — every parse here is lenient about it (and about an
  empty array).
* ``cf auth login --device --no-browser --force`` prints the verification URL
  and one-time code and BLOCKS until consent (RFC 8628, 300s CLI cap). With
  ``CLOUDFLARE_API_TOKEN`` exported, ``login`` no-ops (exit 0) — the device
  step therefore runs with the token (and the account pin) UNSET from the
  child env: the device login must own the session.
* ``cf zones list --name <domain>`` answers with the zone JSON, which carries
  ``account: {..., "id": ...}`` — the account id is read off the ZONE, so the
  bootstrap never depends on ``cf accounts list`` (which answers an empty
  array for a zone-scoped token).
* ``--scopes`` on ``login`` REPLACES the CLI's 478-scope default grant list
  (measured; a lone ``--scopes user-api-tokens.write`` login came back with
  two scopes). The device login therefore requests exactly the bootstrap's
  working set: ``zone:read``, ``user:read``, ``user-api-tokens.write``. The
  consent screen renders the mint scope as "Sensitive scopes → API Tokens
  Write" and the toggle must stay ON.
* Login is DEMANDED ONLY WHEN NEEDED: ``session_can_mint`` probes the two
  capability ceilings (catalog read, zone visibility) before asking a human
  for a five-minute window. A capable leftover session — the operator's own
  ``cf auth login`` with these scopes — is exactly the credential the flow
  would hold seconds after consenting, so the wizard reuses it and the
  outcome note says so; an incapable or absent session still forces
  ``--force`` re-consent (the logged-in no-op trap).
* The mint rides the USER lane (``cf user tokens permission-groups list`` /
  ``cf user tokens create``, policy bodies identical, zone-context resources
  carrying the reach). The ACCOUNT lane 403s [9109] to an OAuth device
  session even with consent: account-token delegation is a separate,
  still-open product question (cloudflare/cf#433 and #616,
  cloudflare/developer-platform#87). The user catalog spells groups flat
  ("Zone Read", "DNS Read", "DNS Write"); the account catalog's "Zone/…"
  spellings ride the alias sets.
* The secret arrives on the CREATE response ONLY — the CLI prints the
  UNWRAPPED result (``{"id": …, "value": "cfut_…"}``; the REST envelope's
  ``result.value`` shape rides along in the parser, but cf@1.1.0 answers the
  bare form on create, verify, and delete).
* Every subprocess env carries ``CF_SEND_TELEMETRY=false`` (the B2 note moved
  this from the install lane to the call site).

Destruction (uninstall and rotate) is ``cf user tokens delete <id> --force``
 authenticated by an authority that carries user-token WRITE — the login
session or a user-lane token (measured cf@1.1.0: there is NO ``revoke`` verb;
the legacy ``POST /user/tokens/revoke`` self-revoke route answers 7003/7000;
``DELETE /user/tokens`` answers 7001; and a zone-scoped wizard token 403s
[9109] trying to delete even ITSELF — minimum privilege means exactly that).
A token that already died upstream converges as "already gone" (1003/404 —
same posture as the DNS/tunnel DELETE lanes). Rotate DESTROYS BEFORE MINT so
a refused delete can never orphan a superseded token (run #7's measured
leak). Rotate and uninstall therefore report the token ID and keep the state
docs when no authority can delete: a later pass with a fresh login converges.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dokploy_wizard.dokploy.cli_client import RunFn
from dokploy_wizard.host_prereqs import CF_CLI_VERSION
from dokploy_wizard.networking.cloudflare import CloudflareError
from dokploy_wizard.state import (
    STATE_FORMAT_VERSION,
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
    StateValidationError,
    load_state_dir,
    write_ownership_ledger,
)
from dokploy_wizard.state.store import CLOUDFLARE_STATE_DIRNAME

# Ledger type for the minted token; the row is the uninstall authority, and
# the scope shape is the B5 ladder line: account:{id}:api-token:{stack}-wizard.
API_TOKEN_RESOURCE_TYPE = "cloudflare_api_token"

TOKEN_FILE_NAME = "token"
CONFIG_FILE_NAME = "config.json"

# The cf CLI caps the device flow at 300s (DEVICE_FLOW_MAX_DURATION_SECONDS);
# the wizard waits a little past that so the CLI's OWN expiry message is what
# the operator reads, not ours.
CF_DEVICE_FLOW_TIMEOUT_SECONDS = 330.0

_BOOTSTRAP_TRUTHY = frozenset({"1", "true", "yes", "on"})

# Predefined permission-group identities, matched by normalized NAME against
# the LIVE list (uuid values are opaque; the names are the contract we read).
# Aliases cover every spelling the console and the API have shipped; a miss
# fails loudly with the live list, because moving names must not silently
# change what the minted token can do. The USER catalog (the mint lane's
# resolution endpoint) spells groups flat — "Zone Read" / "DNS Read" /
# "DNS Write" (box-measured 2026-12-14); the account catalog's "Zone/…"
# spellings ride along for robustness.
_ZONE_READ_ALIASES = frozenset({"zone zone read", "zone read", "zone - read"})
_DNS_READ_ALIASES = frozenset({"dns read", "zone dns read", "zone - dns read"})
_DNS_EDIT_ALIASES = frozenset(
    {"zone dns edit", "zone zone dns edit", "dns edit", "zone dns write", "dns write"}
)

# The minimal OAuth scope set the device login requests (measured 2026-12-14,
# cf@1.1.0): --scopes REPLACES the CLI's 478-scope default list, so the
# bootstrap asks for exactly what its own lane performs — discovery (zone
# list), catalog read, and the mint. The consent screen shows the mint right
# as "Sensitive scopes → API Tokens Write"; the operator must leave that
# toggle ON or the mint 403s later (box screenshot, same date).
DEVICE_LOGIN_SCOPES = ("zone:read", "user:read", "user-api-tokens.write")

# Subprocess-detail markers meaning "the token is already not there" on the
# destroy lane (Cloudflare error 1000 = Invalid API Token, 1003 = token not
# found on DELETE /user/tokens/<id>; the compose/DNS DELETE lanes converge on
# 404 the same way). Matched lowercased, and pinned to the code shape so
# unrelated numbers in the message cannot trip a false convergence.
_ALREADY_GONE_MARKERS = (
    '"code":1003',
    '"code": 1003',
    "token not found",
    "not found",
    "status 404",
)


class CfBootstrapError(CloudflareError):
    """cf-CLI bootstrap/verify/revoke failure (missing binary, parse failure,
    denied or expired consent, or a zone/group that is not what we expected)."""


MISSING_CREDENTIAL_MESSAGE = (
    "The networking phase has no Cloudflare credential: no CLOUDFLARE_API_TOKEN in the "
    "env file and no state-dir cloudflare/token to verify. Either set CLOUDFLARE_API_TOKEN "
    "(with CLOUDFLARE_ACCOUNT_ID) in the env file, or run install from an interactive "
    "terminal with CLOUDFLARE_BOOTSTRAP=1 so the wizard mints its own zone-scoped token "
    "through the official cf CLI device flow (ADR 0029 B5)."
)

STALE_MINT_AUTHORITY_MESSAGE = (
    "The state-dir Cloudflare token failed verification and there is no authority to mint "
    "its replacement: set CLOUDFLARE_API_TOKEN in the env file for one pass, or rerun "
    "interactively with CLOUDFLARE_BOOTSTRAP=1 to redo the cf device-flow consent "
    "(ADR 0029 B5, rotate-on-stale)."
)

STALE_DRY_RUN_MESSAGE = (
    "The state-dir Cloudflare token failed verification; a real pass would rotate it "
    "(the env token or the cf device flow is the mint authority; ADR 0029 B5)."
)

DEVICE_DRY_RUN_MESSAGE = (
    "No Cloudflare credential exists yet; a real pass would run the cf device-flow "
    "bootstrap (CLOUDFLARE_BOOTSTRAP=1; the login step is skipped on dry runs; ADR 0029 B5)."
)


# -- subprocess lanes -----------------------------------------------------------


def _default_run(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> str:
    proc = subprocess.run(  # noqa: S603
        list(argv),
        capture_output=True,
        text=True,
        env=dict(env),
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise CfBootstrapError(
            f"cf CLI request failed with status {proc.returncode}: {detail[:400]}."
        )
    return proc.stdout


def _default_device_run(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> str:
    """Run the blocking device login, echoing the CLI's stderr (URL + code).

    The one-time code and verification URL print on stderr (measured); the
    operator must see them while the CLI polls for consent, so stderr streams
    through and stdout (the eventual profile banner) is discarded.
    """
    proc = subprocess.Popen(  # noqa: S603
        list(argv),
        env=dict(env),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.stderr is not None:
        for line in proc.stderr:
            print(line.rstrip(), file=sys.stderr, flush=True)
    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        raise CfBootstrapError(
            "cf device login timed out waiting for browser consent (the CLI's own cap is "
            "300s; rerun and complete the consent at the printed URL)."
        ) from exc
    if returncode != 0:
        raise CfBootstrapError(
            f"cf device login exited with status {returncode} (denied, expired, or the "
            "consent window closed before it was completed)."
        )
    return ""


def _parse_json_output(text: str, *, verb: str) -> Any:
    """Lenient cf-CLI JSON extraction: strip known status lines, parse.

    stdout is documented to be the payload, but the 1.1.0 build prints a
    ``result_info: {...}`` line ahead of it on list verbs (measured). An empty
    payload parses to an empty list — that is an answer, not a failure.
    """
    lines = [
        line
        for line in text.splitlines()
        if not line.lstrip().startswith("result_info")
    ]
    candidate = "\n".join(lines).strip()
    if candidate == "":
        return []
    try:
        return json.loads(candidate)
    except ValueError:
        pass
    for index, char in enumerate(candidate):
        if char not in "[{":
            continue
        try:
            return json.loads(candidate[index:])
        except ValueError:
            continue
    raise CfBootstrapError(
        f"cf CLI {verb} returned output with no parseable JSON payload: {text[:200]!r}"
    )


def _as_list(payload: Any, *, verb: str) -> list[dict[str, Any]]:
    if isinstance(payload, dict) and isinstance(payload.get("result"), list):
        payload = payload["result"]
    if not isinstance(payload, list):
        raise CfBootstrapError(f"cf CLI {verb} did not return a JSON array.")
    return [item for item in payload if isinstance(item, dict)]


# -- the CLI wrapper --------------------------------------------------------------


class CfCli:
    """Typed subprocess wrapper over the pinned ``cf`` CLI (ADR 0027 CLI-first).

    ``api_token`` is the standing credential for every verb that is not the
    device login (verify/zone discovery/token create/revoke can also pass an
    explicit ``token`` per call). It is deliberately NOT read from the ambient
    environment: an exported ``CLOUDFLARE_API_TOKEN`` would silently override
    the OAuth session after a device login (measured no-op trap), so the base
    env is stripped and only the constructor's value — supplied by the caller
    from the env file or the state docs — rides back in.
    """

    def __init__(
        self,
        *,
        run_fn: RunFn | None = None,
        device_run_fn: Callable[[Sequence[str], Mapping[str, str], float], str] | None = None,
        base_env: Mapping[str, str] | None = None,
        api_token: str | None = None,
        command: Sequence[str] | None = None,
        timeout_seconds: float = 60.0,
        device_timeout_seconds: float = CF_DEVICE_FLOW_TIMEOUT_SECONDS,
    ) -> None:
        self._run = run_fn or _default_run
        self._device_run = device_run_fn or _default_device_run
        self._base_env = dict(base_env if base_env is not None else os.environ)
        self._api_token = (api_token or "").strip() or None
        self._command = tuple(command or ("cf",))
        self._timeout = timeout_seconds
        self._device_timeout = device_timeout_seconds

    def with_api_token(self, api_token: str) -> CfCli:
        """Same transport, different standing credential (env-token mint lane)."""
        return CfCli(
            run_fn=self._run,
            device_run_fn=self._device_run,
            base_env=self._base_env,
            api_token=api_token,
            command=self._command,
            timeout_seconds=self._timeout,
            device_timeout_seconds=self._device_timeout,
        )

    # -- env hygiene
    def _env(
        self,
        *,
        token: str | None = None,
        account_id: str | None = None,
        for_device: bool = False,
    ) -> dict[str, str]:
        env = {
            key: value
            for key, value in self._base_env.items()
            if key not in {"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "CF_SEND_TELEMETRY"}
        }
        # B2 → B5: telemetry is a call-site posture, never host state.
        env["CF_SEND_TELEMETRY"] = "false"
        if for_device:
            # The device login must own the session: an exported token makes
            # `cf auth login` no-op (exit 0) and an exported account pin makes
            # the non-interactive account selection lie when the operator has
            # more than one account. Both are re-pinned explicitly after the
            # zone discovery answers the REAL account.
            return env
        credential = token if token is not None else self._api_token
        if credential:
            env["CLOUDFLARE_API_TOKEN"] = credential
        if account_id:
            env["CLOUDFLARE_ACCOUNT_ID"] = account_id
        return env

    def _call(
        self,
        args: Sequence[str],
        *,
        token: str | None = None,
        account_id: str | None = None,
    ) -> str:
        argv = [*self._command, *args]
        try:
            return self._run(argv, self._env(token=token, account_id=account_id), self._timeout)
        except FileNotFoundError as exc:
            raise CfBootstrapError(
                f"the pinned cf CLI ({CF_CLI_VERSION}) is not installed; the host_prereqs "
                "cf_cli lane installs it (NodeSource node-22 + npm install -g "
                f"cf@{CF_CLI_VERSION})."
            ) from exc

    # -- verbs
    def device_login(self) -> None:
        # The scoped request is deliberate (see DEVICE_LOGIN_SCOPES): a bare
        # login would carry 478 scopes into a job that performs three calls.
        scope_flags: list[str] = []
        for scope in DEVICE_LOGIN_SCOPES:
            scope_flags.extend(["--scopes", scope])
        self._device_run(
            [
                *self._command,
                "auth",
                "login",
                "--device",
                "--no-browser",
                "--force",
                *scope_flags,
            ],
            self._env(for_device=True),
            self._device_timeout,
        )

    def token_status(self, token: str) -> str:
        raw = ""
        try:
            raw = self._call(["user", "tokens", "verify"], token=token)
            payload = _parse_json_output(raw, verb="user tokens verify")
        except CfBootstrapError:
            # A 401 on verify IS the invalid-token answer, and an unparseable
            # happy-path body can never prove the token active.
            return "invalid"
        status: Any = None
        if isinstance(payload, dict):
            result = payload.get("result")
            if isinstance(result, dict) and isinstance(result.get("status"), str):
                status = result.get("status")
            elif isinstance(payload.get("status"), str):
                # Measured cf@1.1.0: `user tokens verify` prints the UNWRAPPED
                # result ({"id": …, "status": "active"}) - the REST envelope's
                # success/result keys belong to curl, not the CLI. A parser
                # that trusted the docs shape read a live token as stale and
                # triggered a phantom rotation on the B7 burn box.
                status = payload["status"]
            elif payload.get("success") is True:
                status = "active"
        return status if isinstance(status, str) else "invalid"

    def token_verify(self, token: str) -> bool:
        return self.token_status(token) == "active"

    def zones_list(self, name: str) -> list[dict[str, Any]]:
        raw = self._call(["zones", "list", "--name", name])
        return _as_list(_parse_json_output(raw, verb="zones list"), verb="zones list")

    def accounts_list(self) -> list[dict[str, Any]]:
        raw = self._call(["accounts", "list"])
        return _as_list(_parse_json_output(raw, verb="accounts list"), verb="accounts list")

    def tokens_list(self, *, account_id: str | None = None) -> list[dict[str, Any]]:
        args = ["accounts", "tokens", "list"] if account_id else ["user", "tokens", "list"]
        raw = self._call(args, account_id=account_id)
        return _as_list(_parse_json_output(raw, verb="tokens list"), verb="tokens list")

    def permission_groups(self, *, account_id: str | None = None) -> list[dict[str, Any]]:
        args = (
            ["accounts", "tokens", "permission-groups", "list"]
            if account_id
            else ["user", "tokens", "permission-groups", "list"]
        )
        raw = self._call(args, account_id=account_id)
        return _as_list(_parse_json_output(raw, verb="permission-groups list"), verb="permission-groups list")

    def token_create(
        self,
        *,
        name: str,
        policies: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Mint a USER-OWNED token (the login-approvable lane).

        Measured 2026-12-14 (cf@1.1.0, reference box): the ACCOUNT-token
        endpoints (`cf accounts tokens …`) answer 403 [9109] to an OAuth
        device session even with `user-api-tokens write` consented — account
        token delegation is the separate, still-open product question
        (cloudflare/cf#433, developer-platform#87). The USER lane mints with
        identical policy bodies (zone-context resources carry the account
        reach), so the wizard token is user-owned: same verify lane, same
        revoke-by-value, same ledger discipline.
        """
        raw = self._call(
            [
                "user",
                "tokens",
                "create",
                "--name",
                name,
                "--policies",
                json.dumps(list(policies), separators=(",", ":")),
            ]
        )
        payload = _parse_json_output(raw, verb="user tokens create")
        if not isinstance(payload, dict):
            raise CfBootstrapError("cf token create did not return a JSON object.")
        return payload

    def token_delete(self, *, token_id: str, authority: str | None = None) -> bool:
        """Destroy a wizard token BY ID; True = destroyed now, False = already gone.

        The measured destroy reality (cf@1.1.0, B7 burn box, 2026-12-14): the
        CLI has NO ``revoke`` verb (``Unknown command: revoke`` - the trusted
        B5-era verb name does not exist), the legacy REST self-revoke route is
        dead (``POST /user/tokens/revoke`` answers 7003/7000) and a bare
        ``DELETE /user/tokens`` answers 7001, so the ONLY lane is
        ``cf user tokens delete <id> --force`` - which prompts without
        ``--force`` (the coder-CLI family shape) and demands user-token-write
        authority: a zone-scoped wizard token cannot even delete ITSELF
        (403 [9109]). ``authority`` overrides the standing credential; the
        caller passes ``""`` to force the login session, or leaves it None to
        use whatever the client already carries. Success prints the unwrapped
        ``{"id": …}``; an already-deleted id answers APIError [1003]
        'token not found' (404) - the same convergence the compose and DNS
        DELETE lanes practice.
        """
        try:
            self._call(
                ["user", "tokens", "delete", token_id, "--force"],
                token=authority,
            )
        except CfBootstrapError as exc:
            detail = str(exc).lower()
            if any(marker in detail for marker in _ALREADY_GONE_MARKERS):
                return False
            raise
        return True


# -- discovery + minting -----------------------------------------------------------


def _normalized_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def discover_zone(cli: CfCli, root_domain: str) -> tuple[str, str]:
    """(zone_id, account_id) for the exact zone named ``root_domain``.

    The account id rides the ZONE payload — no ``accounts list`` dependency,
    which a zone-scoped token answers empty anyway (measured).
    """
    zones = cli.zones_list(root_domain)
    exact = [zone for zone in zones if zone.get("name") == root_domain]
    if not exact:
        raise CfBootstrapError(
            f"The cf CLI found no zone named '{root_domain}' (the device consent may "
            "cover a different account, or the zone lives elsewhere). "
            f"Found: {[zone.get('name') for zone in zones] or 'no zones'}."
        )
    if len(exact) > 1:
        raise CfBootstrapError(
            f"The cf CLI returned multiple zones named '{root_domain}'; the wizard "
            "refuses to guess which one the stack lives in."
        )
    zone = exact[0]
    zone_id = zone.get("id")
    account = zone.get("account")
    account_id = account.get("id") if isinstance(account, Mapping) else None
    if not isinstance(zone_id, str) or zone_id == "":
        raise CfBootstrapError("cf zone payload is missing a valid id.")
    if not isinstance(account_id, str) or account_id == "":
        raise CfBootstrapError(
            f"cf zone payload for '{root_domain}' is missing its account id."
        )
    return zone_id, account_id


def resolve_permission_group_ids(cli: CfCli) -> tuple[str, str, str]:
    """Live (zone-read, dns-read, dns-write) permission-group ids, by name.

    Resolved through the USER catalog (the mint lane is user-owned; see
    ``CfCli.token_create``): the account variant 403s to an OAuth device
    session, while the user catalog carries the identical groups.

    Fails loudly listing the live group names when an expected group is not
    there — a renamed upstream group must abort the mint, not downgrade the
    token's grants.
    """
    groups = cli.permission_groups()

    def find(aliases: frozenset[str], label: str) -> str:
        for group in groups:
            name = group.get("name")
            if isinstance(name, str) and _normalized_name(name) in aliases:
                group_id = group.get("uuid") or group.get("id")
                if isinstance(group_id, str) and group_id != "":
                    return group_id
        live = ", ".join(sorted(str(group.get("name")) for group in groups)) or "none"
        raise CfBootstrapError(
            f"The cf permission-group list has no entry for {label}; matching moved "
            f"upstream. Live groups: {live}."
        )

    # Three groups, not two: the runtime lane READS records during adoption
    # (list_dns_records rides every upsert-by-name pass), so a token without
    # DNS Read would mint green and die at the first networking modify.
    return (
        find(_ZONE_READ_ALIASES, "Zone Read"),
        find(_DNS_READ_ALIASES, "DNS Read"),
        find(_DNS_EDIT_ALIASES, "DNS Write"),
    )


def zone_scoped_read_dns_policies(zone_id: str, group_ids: Sequence[str]) -> list[dict[str, Any]]:
    return [
        {
            "effect": "allow",
            "permission_groups": [{"id": group_id} for group_id in group_ids],
            "resources": {f"com.cloudflare.api.account.zone.{zone_id}": "*"},
        }
    ]


@dataclass(frozen=True)
class MintedToken:
    token: str
    token_id: str
    account_id: str
    zone_id: str
    name: str


def session_can_mint(cli: CfCli, root_domain: str) -> bool:
    """Whether the CURRENT cf CLI session already carries the mint authority.

    Two probe calls, both measured ceilings of the login lane: the user
    token catalog (needs ``user-api-tokens.write`` — the consent screen's
    "Sensitive scopes → API Tokens Write" toggle) and the zone lookup by
    name (needs ``zone:read``; a token that cannot see the zone answers an
    empty list, which is an ANSWER meaning 'look elsewhere'). Any failure
    reads as 'cannot': no session at all, a 9109 ceiling, or an empty zone
    list under a session that cannot see the root zone. Both calls run
    independently so one ceiling cannot mask the other.
    """
    try:
        groups = cli.permission_groups()
    except CfBootstrapError:
        groups = []
    try:
        zones = cli.zones_list(root_domain)
    except CfBootstrapError:
        zones = []
    return bool(groups) and any(zone.get("name") == root_domain for zone in zones)


def login_for_mint(cli: CfCli, root_domain: str) -> bool:
    """Device-login UNLESS the existing session can already mint.

    Returns True when a fresh consent ran. The consent window is five
    minutes and the operator is a human; forcing re-consent on every pass
    turned transient availability into failed installs (measured three
    times on the B7 burn box). A capable leftover session — e.g. the
    operator's own ``cf auth login`` with the wizard's scopes, run when
    they have time for the screen — is exactly the credential the flow
    would hold right after consenting, so the wizard uses it instead of
    demanding a second approval.
    """
    if session_can_mint(cli, root_domain):
        return False
    cli.device_login()
    return True


def mint_zone_wizard_token(cli: CfCli, *, stack_name: str, root_domain: str) -> MintedToken:
    """Login session or env token → zone-scoped {stack}-wizard token (cfut_).

    Zone-scoped BY CONSTRUCTION: the policy resource is the discovered zone's
    own id, and the permission groups are the three the runtime lane needs
    (Zone Read + DNS Read + DNS Write — reads ride every adoption pass). The
    secret is only in this response. The token is USER-OWNED (the login-approvable
    lane; account-token delegation 403s to OAuth sessions as measured in
    ``token_create``). Destruction rides ``token_delete`` by id.
    """
    zone_id, account_id = discover_zone(cli, root_domain)
    group_ids = resolve_permission_group_ids(cli)
    name = f"{stack_name}-wizard"
    created = cli.token_create(
        name=name,
        policies=zone_scoped_read_dns_policies(zone_id, group_ids),
    )
    body: Mapping[str, Any] = created
    result = created.get("result")
    if isinstance(result, Mapping):
        body = result
    token = body.get("value")
    token_id = body.get("id")
    if not isinstance(token, str) or token == "":
        raise CfBootstrapError(
            "cf token create did not carry the secret (the unwrapped value arrives "
            "on the create response only; the mint is incomplete)."
        )
    if not isinstance(token_id, str) or token_id == "":
        raise CfBootstrapError("cf token create did not carry a token id.")
    return MintedToken(
        token=token, token_id=token_id, account_id=account_id, zone_id=zone_id, name=name
    )


# -- state documents ----------------------------------------------------------------


@dataclass(frozen=True)
class StoredCloudflareToken:
    token: str
    token_id: str
    account_id: str
    zone_id: str
    minted_at: str


def cloudflare_state_dir(state_dir: Path) -> Path:
    return state_dir / CLOUDFLARE_STATE_DIRNAME


def persist_cloudflare_state(state_dir: Path, minted: MintedToken) -> None:
    """cloudflare/token (0600) + cloudflare/config.json (0600) in the state dir."""
    directory = cloudflare_state_dir(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    # ADR 0029 posture nit (2026-12-14 review): the dir shipped 0755 while its
    # files are 0600 — directory listings leaked the credential filenames.
    directory.chmod(0o700)
    token_path = directory / TOKEN_FILE_NAME
    token_path.write_text(f"{minted.token}\n", encoding="utf-8")
    token_path.chmod(0o600)
    config = {
        "format_version": 1,
        "token_id": minted.token_id,
        "token_name": minted.name,
        "account_id": minted.account_id,
        "zone_id": minted.zone_id,
        "minted_at": datetime.now(tz=UTC).isoformat(timespec="seconds"),
    }
    config_path = directory / CONFIG_FILE_NAME
    config_path.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    config_path.chmod(0o600)


def remove_cloudflare_state(state_dir: Path) -> None:
    directory = cloudflare_state_dir(state_dir)
    for name in (TOKEN_FILE_NAME, CONFIG_FILE_NAME):
        (directory / name).unlink(missing_ok=True)
    try:
        directory.rmdir()
    except OSError:
        pass


def load_cloudflare_state(state_dir: Path) -> StoredCloudflareToken | None:
    directory = cloudflare_state_dir(state_dir)
    token_path = directory / TOKEN_FILE_NAME
    config_path = directory / CONFIG_FILE_NAME
    if not token_path.exists():
        return None
    token = token_path.read_text(encoding="utf-8").strip()
    if token == "":
        raise StateValidationError(
            f"State file '{CLOUDFLARE_STATE_DIRNAME}/{TOKEN_FILE_NAME}' is empty."
        )
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise StateValidationError(
            f"'{CLOUDFLARE_STATE_DIRNAME}/{TOKEN_FILE_NAME}' exists without its "
            f"'{CLOUDFLARE_STATE_DIRNAME}/{CONFIG_FILE_NAME}' companion."
        ) from exc
    except ValueError as exc:
        raise StateValidationError(
            f"State file '{CLOUDFLARE_STATE_DIRNAME}/{CONFIG_FILE_NAME}' is not valid JSON."
        ) from exc
    if not isinstance(config, dict):
        raise StateValidationError(
            f"State file '{CLOUDFLARE_STATE_DIRNAME}/{CONFIG_FILE_NAME}' must be a JSON object."
        )

    def field(key: str) -> str:
        value = config.get(key)
        if not isinstance(value, str) or value == "":
            raise StateValidationError(
                f"Cloudflare bootstrap config is missing string field '{key}'."
            )
        return value

    return StoredCloudflareToken(
        token=token,
        token_id=field("token_id"),
        account_id=field("account_id"),
        zone_id=field("zone_id"),
        minted_at=str(config.get("minted_at", "")),
    )


def token_ledger_scope(account_id: str, stack_name: str) -> str:
    return f"account:{account_id}:api-token:{stack_name}-wizard"


def record_token_ledger_row(state_dir: Path, *, account_id: str, stack_name: str, token_id: str) -> None:
    """Replace this stack's api-token row (exact B5 scope) and persist the ledger."""
    loaded = load_state_dir(state_dir)
    ledger = loaded.ownership_ledger or OwnershipLedger(
        format_version=STATE_FORMAT_VERSION, resources=()
    )
    resources = [
        resource
        for resource in ledger.resources
        if not (
            resource.resource_type == API_TOKEN_RESOURCE_TYPE
            and resource.scope.endswith(f":api-token:{stack_name}-wizard")
        )
    ]
    resources.append(
        OwnedResource(
            resource_type=API_TOKEN_RESOURCE_TYPE,
            resource_id=token_id,
            scope=token_ledger_scope(account_id, stack_name),
        )
    )
    write_ownership_ledger(
        state_dir,
        OwnershipLedger(format_version=ledger.format_version, resources=tuple(resources)),
    )


def with_cloudflare_state(raw_env: RawEnvInput, state_dir: Path) -> RawEnvInput:
    """State-dir Cloudflare docs OUTRANK env values (ADR 0029 B5).

    Once the wizard minted its own token, that mint is the credential — an
    operator who later drops CLOUDFLARE_API_TOKEN into the env file does not
    silently swap what Traefik and the DNS lane run under. Absent state docs
    (every env-token box) the env values pass through untouched.
    """
    stored = load_cloudflare_state(state_dir)
    if stored is None:
        return raw_env
    values = dict(raw_env.values)
    values["CLOUDFLARE_API_TOKEN"] = stored.token
    values["CLOUDFLARE_ACCOUNT_ID"] = stored.account_id
    values["CLOUDFLARE_ZONE_ID"] = stored.zone_id
    return RawEnvInput(format_version=raw_env.format_version, values=values)


# -- orchestration -------------------------------------------------------------------


@dataclass(frozen=True)
class CfBootstrapOutcome:
    action: str  # none | reused | minted | rotated | stale
    account_id: str | None = None
    zone_id: str | None = None
    token_id: str | None = None
    ledger_changed: bool = False
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "account_id": self.account_id,
            "zone_id": self.zone_id,
            "token_id": self.token_id,
            "notes": list(self.notes),
        }


def bootstrap_opt_in(env_values: Mapping[str, str]) -> bool:
    return str(env_values.get("CLOUDFLARE_BOOTSTRAP", "") or "").strip().lower() in _BOOTSTRAP_TRUTHY


def ensure_cloudflare_bootstrap_token(
    *,
    cli: CfCli,
    state_dir: Path,
    stack_name: str,
    root_domain: str,
    env_values: Mapping[str, str],
    interactive: bool,
    dry_run: bool = False,
) -> CfBootstrapOutcome:
    """The B5 guard, run before every phase-bearing pass.

    * state file present → VERIFY: valid reuses it (no-op), stale ROTATES
      (destroy the old, mint the replacement, persist, swap the ledger row).
    * no state file, env token present → untouched (existing boxes keep the
      hand-made-token posture).
    * no credential at all → device-flow mint when interactive + opted in
      (``CLOUDFLARE_BOOTSTRAP=1``); otherwise fail with the actionable message.
    """
    env_token = str(env_values.get("CLOUDFLARE_API_TOKEN", "") or "").strip()
    opt_in = bootstrap_opt_in(env_values)
    stored = load_cloudflare_state(state_dir)

    if stored is not None:
        if cli.token_verify(stored.token):
            return CfBootstrapOutcome(
                action="reused",
                account_id=stored.account_id,
                zone_id=stored.zone_id,
                token_id=stored.token_id,
                notes=("State-dir Cloudflare token verified active; reused as-is.",),
            )
        if dry_run:
            return CfBootstrapOutcome(
                action="stale",
                account_id=stored.account_id,
                zone_id=stored.zone_id,
                token_id=stored.token_id,
                notes=(STALE_DRY_RUN_MESSAGE,),
            )
        consented = True
        if env_token:
            # The env token is the mint authority for this pass: no new
            # consent asked, and the fresh token still lands in the state docs.
            cli = cli.with_api_token(env_token)
        elif interactive and opt_in:
            consented = login_for_mint(cli, root_domain)
        else:
            raise CfBootstrapError(STALE_MINT_AUTHORITY_MESSAGE)
        # DESTROY BEFORE MINT. The measured shape of burn-box run #7 was
        # mint-first, row-replaced, destroy-failed - which left the superseded
        # token as an untracked orphan in the account. A failed delete here
        # leaves the state docs pointing at a token that still EXISTS and the
        # pass retries cleanly.
        destroyed = _destroy_superseded_token(cli, stored.token_id)
        minted = mint_zone_wizard_token(cli, stack_name=stack_name, root_domain=root_domain)
        persist_cloudflare_state(state_dir, minted)
        record_token_ledger_row(
            state_dir,
            account_id=minted.account_id,
            stack_name=stack_name,
            token_id=minted.token_id,
        )
        notes = [
            "Rotated the stale state-dir Cloudflare token: the replacement is minted, "
            "persisted, and ledgered; the old token's row was replaced.",
        ]
        if not consented:
            notes.append(
                "Reused the existing cf CLI session for the mint (no new consent screen)."
            )
        notes.append(
            "Deleted the superseded Cloudflare bootstrap token."
            if destroyed
            else "The superseded Cloudflare bootstrap token was already gone upstream."
        )
        return CfBootstrapOutcome(
            action="rotated",
            account_id=minted.account_id,
            zone_id=minted.zone_id,
            token_id=minted.token_id,
            ledger_changed=True,
            notes=tuple(notes),
        )

    if env_token:
        # Env-token box: the whole B5 lane is opt-in state, and nothing here
        # mints, verifies, or rewrites a hand-made token.
        return CfBootstrapOutcome(action="none")

    if not opt_in:
        raise CfBootstrapError(MISSING_CREDENTIAL_MESSAGE)
    if not interactive:
        raise CfBootstrapError(
            "CLOUDFLARE_BOOTSTRAP is set, but the device flow needs a terminal on this "
            "pass (the operator visits the printed URL and enters the one-time code). "
            + MISSING_CREDENTIAL_MESSAGE
        )
    if dry_run:
        raise CfBootstrapError(DEVICE_DRY_RUN_MESSAGE)

    consented = login_for_mint(cli, root_domain)
    minted = mint_zone_wizard_token(cli, stack_name=stack_name, root_domain=root_domain)
    persist_cloudflare_state(state_dir, minted)
    record_token_ledger_row(
        state_dir,
        account_id=minted.account_id,
        stack_name=stack_name,
        token_id=minted.token_id,
    )
    return CfBootstrapOutcome(
        action="minted",
        account_id=minted.account_id,
        zone_id=minted.zone_id,
        token_id=minted.token_id,
        ledger_changed=True,
        notes=(
            "Minted the zone-scoped Cloudflare bootstrap token"
            + (
                " via the cf device flow"
                if consented
                else " on the already-capable cf CLI session (no new consent screen)"
            )
            + "; persisted at cloudflare/token (0600) with its config and ledger row.",
        ),
    )


# -- uninstall lane -------------------------------------------------------------------


def _destroy_superseded_token(cli: CfCli, token_id: str) -> bool:
    """Delete the token a rotation supersedes; False ONLY means already gone.

    Tries the pass authority (the env token or the session the client already
    carries), then the login session explicitly: a measured refusing shape is
    a hand-made ACCOUNT-lane env token, which 403s against /user/tokens/
    while the device session on the same box deletes fine.
    """
    try:
        return cli.token_delete(token_id=token_id)
    except CfBootstrapError:
        pass
    try:
        return cli.token_delete(token_id=token_id, authority="")
    except CfBootstrapError as refused:
        raise CfBootstrapError(
            f"The superseded Cloudflare token (id {token_id}) could not be deleted by "
            "either authority this pass carries; it stays ACTIVE and the state docs "
            f"are kept, so the rotation retries after a capable login: {refused}"
        ) from refused


def destroy_bootstrap_token(state_dir: Path, *, cli: CfCli | None = None) -> str:
    """Teardown for one ledger row: destroy the minted token, drop the state docs.

    Tolerates already-gone (the DELETE-lane posture); a real failure raises
    with the token id so the executor keeps the row and the retry pass —
    after the operator re-arms a capable login — resumes exactly here. The
    destroy authority is the CLI's standing credential or the login session:
    the token's own value CANNOT do it (measured 9109 — a zone-scoped user
    token cannot delete itself, and the legacy self-revoke route is dead).
    """
    stored = load_cloudflare_state(state_dir)
    if stored is None:
        remove_cloudflare_state(state_dir)
        return (
            "Cloudflare bootstrap token row dropped: no state-dir token document remained "
            "to destroy (already torn down by an earlier pass)."
        )
    revoker = cli or CfCli()
    try:
        destroyed = revoker.token_delete(token_id=stored.token_id)
    except CfBootstrapError as exc:
        raise CfBootstrapError(
            f"The wizard-minted Cloudflare API token could not be destroyed (id "
            f"{stored.token_id}): {exc}. The state docs and ledger row are kept; a later "
            "uninstall pass resumes exactly here once a capable credential is present "
            "(a cf device login with 'API Tokens Write', or a user token carrying "
            "user-token write - the wizard token cannot delete itself, measured)."
        ) from exc
    remove_cloudflare_state(state_dir)
    if destroyed:
        return (
            "Destroyed the wizard-minted Cloudflare API token and removed its state docs "
            "(cloudflare/token, cloudflare/config.json)."
        )
    return (
        "The wizard-minted Cloudflare API token was already gone upstream; its state docs "
        "and ledger row came out."
    )


def cf_binary_present() -> bool:
    """Whether the pinned cf CLI answers on PATH (B5 host lane, B6 inspection)."""
    return shutil.which("cf") is not None


def inspect_credential_lane(
    state_dir: Path, *, env_token_present: bool
) -> dict[str, Any]:
    """ADR 0029 B6 inspect-state lane: describe the Cloudflare credential posture.

    Read-only and never raising — inspecting a sick box must not fail because
    its credential is sick; it must say so. The state-docs token value is
    verified through a read-only ``cf user tokens verify`` and never echoed.
    Key names dodge the inspect-state redactor (no ``token`` substring).
    """
    section: dict[str, Any] = {
        "credential_lane": "env-file" if env_token_present else "none"
    }
    try:
        stored = load_cloudflare_state(state_dir)
    except StateValidationError as error:
        section["state_docs"] = {"present": True, "status": "unreadable"}
        section["verify_status"] = "unreadable"
        section["detail"] = str(error)
        return section
    if stored is None:
        section["state_docs"] = {"present": False}
        return section
    section["credential_lane"] = "state-docs"
    section["state_docs"] = {"present": True, "minted_at": stored.minted_at}
    section["credential_id"] = stored.token_id
    section["account_id"] = stored.account_id
    section["zone_id"] = stored.zone_id
    if not cf_binary_present():
        section["verify_status"] = "unavailable: cf CLI not installed"
        return section
    section["verify_status"] = CfCli(api_token=stored.token).token_status(stored.token)
    return section
