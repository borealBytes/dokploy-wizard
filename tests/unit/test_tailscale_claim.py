"""ADR 0037: the claim-and-configure lane (measured contracts as fixtures).

Every payload shape here is the byte-for-byte shape measured against the
console.tailscale.com control plane on 2026-12-16 — the traps (form-encoded
exchange with the FULL key as secret, POST-not-PATCH policy replace, the
capabilities.devices.create nesting, the bootstrap-before-tags rule) each
own an assertion.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from dokploy_wizard import browser_profile
from dokploy_wizard import cli as cli_module
from dokploy_wizard.tailscale import claim
from dokploy_wizard.tailscale.claim import (
    TailscaleApi,
    TailscaleClaimError,
    TailscaleOAuth,
    auth_key_status,
    ensure_tag_owner_in_policy,
    ghost_rows,
    run_claim,
    take_minted_key,
    upsert_env_keys,
)

MEASURED_POLICY: dict[str, Any] = {
    "grants": [{"src": ["*"], "dst": ["*"], "ip": ["*"]}],
    "ssh": [{"action": "check", "src": ["autogroup:member"], "dst": ["autogroup:self"]}],
    "tagOwners": {"tag:hermes-watch": ["autogroup:member"]},
    "nodeAttrs": [],
}


class RecordingHttp:
    """JsonTransport double: scripted responses, full call log."""

    def __init__(self, responses: dict[tuple[str, str], Any]) -> None:
        self._responses = responses
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        method: str,
        url: str,
        *,
        headers: Any,
        body: str | None,
    ) -> tuple[int, Any]:
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        for (m, u), response in self._responses.items():
            if m == method and url.endswith(u):
                break
        else:
            return 404, {"message": f"unscripted {method} {url}"}
        if callable(response):
            response = response(method, url, headers, body)
        return response if isinstance(response, tuple) else (200, response)

    def find(self, method: str, url_suffix: str) -> dict[str, Any] | None:
        return next(
            (
                call
                for call in self.calls
                if call["method"] == method and call["url"].endswith(url_suffix)
            ),
            None,
        )


class FakeConsole:
    """ConsoleLane double recording the sequence."""

    def __init__(self, *, signed_in_after_polls: int = 0) -> None:
        self.events: list[str] = []
        self._polls = signed_in_after_polls
        self.clients: list[TailscaleOAuth] = []
        self.deleted_clients: list[str] = []
        self.deleted_devices: list[str] = []

    def signed_in(self) -> bool:
        self._polls -= 1
        return self._polls < 0

    def create_client(self, *, scopes: Any, tags: Any) -> TailscaleOAuth:
        self.events.append(f"create:{','.join(scopes)}:{','.join(tags)}")
        oauth = TailscaleOAuth(
            client_id=f"kfake{len(self.clients)}CNTRL",
            client_secret=f"tskey-client-kfake{len(self.clients)}CNTRL-secret",
        )
        self.clients.append(oauth)
        return oauth

    def delete_client(self, client_id: str) -> None:
        self.events.append(f"delete-client:{client_id}")
        self.deleted_clients.append(client_id)

    def delete_device(self, device_id: str) -> bool:
        self.events.append(f"delete-device:{device_id}")
        self.deleted_devices.append(device_id)
        return True

    def close(self) -> None:
        self.events.append("close")


def _api_http() -> RecordingHttp:
    return RecordingHttp(
        {
            ("POST", "/api/v2/oauth/token"): (
                200,
                {"access_token": "tskey-token-x", "expires_in": 3600},
            ),
            ("GET", "/api/v2/tailnet/-/acl"): (200, MEASURED_POLICY),
            ("POST", "/api/v2/tailnet/-/acl"): (200, MEASURED_POLICY),
            ("GET", "/api/v2/tailnet/-/devices"): (200, {"devices": []}),
            (
                "POST",
                "/api/v2/tailnet/-/keys",
            ): (200, {"key": "tskey-auth-kNEWCNTRL-magic", "id": "kNEWCNTRL"}),
        }
    )


# -- pure policy repair ---------------------------------------------------------


def test_ensure_tag_owner_adds_missing_and_keeps_existing() -> None:
    merged, added = ensure_tag_owner_in_policy(MEASURED_POLICY, ["tag:dokploy"])
    assert added == ("tag:dokploy",)
    assert merged["tagOwners"]["tag:dokploy"] == ["autogroup:member"]
    assert merged["tagOwners"]["tag:hermes-watch"] == ["autogroup:member"]
    assert merged["grants"] == MEASURED_POLICY["grants"]  # untouched


def test_ensure_tag_owner_is_idempotent() -> None:
    once, _ = ensure_tag_owner_in_policy(MEASURED_POLICY, ["tag:dokploy"])
    twice, added = ensure_tag_owner_in_policy(once, ["tag:dokploy"])
    assert added == ()
    assert twice == once


# -- token exchange: the measured contract ---------------------------------------


def test_token_exchange_is_form_encoded_with_the_full_key_secret() -> None:
    http = _api_http()
    api = TailscaleApi(
        TailscaleOAuth("kclient1", "tskey-client-kclient1-secret123"), http=http
    )
    assert api.access_token() == "tskey-token-x"
    call = http.find("POST", "/api/v2/oauth/token")
    assert call is not None
    assert call["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert "client_secret=tskey-client-kclient1-secret123" in (call["body"] or "")


def test_token_exchange_failure_words_the_pair_hint() -> None:
    http = RecordingHttp({("POST", "/api/v2/oauth/token"): (401, {"message": "API token invalid"})})
    api = TailscaleApi(TailscaleOAuth("k", "tskey-client-k-s"), http=http)
    with pytest.raises(TailscaleClaimError, match="full tskey-client"):
        api.access_token()


def test_policy_replacement_uses_post_not_patch() -> None:
    http = _api_http()
    api = TailscaleApi(TailscaleOAuth("k", "tskey-client-k-s"), http=http)
    api.save_policy(MEASURED_POLICY)
    assert http.find("POST", "/api/v2/tailnet/-/acl") is not None


def test_mint_auth_key_nests_under_devices_create() -> None:
    http = _api_http()
    api = TailscaleApi(TailscaleOAuth("k", "tskey-client-k-s"), http=http)
    key = api.mint_auth_key(tags=["tag:dokploy"])
    assert key == "tskey-auth-kNEWCNTRL-magic"
    call = http.find("POST", "/api/v2/tailnet/-/keys")
    assert call is not None
    body = json.loads(call["body"] or "{}")
    create = body["capabilities"]["devices"]["create"]
    assert create == {
        "reusable": True,
        "ephemeral": False,
        "preauthorized": True,
        "tags": ["tag:dokploy"],
    }
    assert body["expirySeconds"] == claim.AUTH_KEY_EXPIRY_SECONDS


# -- ghost rules ------------------------------------------------------------------


def test_ghost_rows_only_takes_offline_stale_name_claims() -> None:
    from datetime import datetime, timezone

    def epoch(iso: str) -> float:
        return datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp()

    fresh = "2026-12-16T12:00:00+00:00"
    stale = "2026-12-01T00:00:00+00:00"
    devices = [
        {"id": "1", "hostname": "openmerge", "connectedToControl": False, "lastSeen": stale},
        {"id": "2", "hostname": "openmerge-1", "connectedToControl": False, "lastSeen": stale},
        {"id": "3", "hostname": "openmerge-2", "connectedToControl": True, "lastSeen": stale},
        {"id": "4", "hostname": "openmerge-3", "connectedToControl": False, "lastSeen": fresh},
        {"id": "5", "hostname": "showmeseewhy", "connectedToControl": False, "lastSeen": stale},
    ]
    cutoff = epoch(fresh) - 6 * 3600  # between the stale and fresh rows
    doomed = ghost_rows(devices, hostname="openmerge", offline_before=cutoff)
    assert doomed == ["1", "2"]


# -- the lane ------------------------------------------------------------------


def test_run_claim_full_sequence_repairs_policy_and_retires_bootstrap() -> None:
    http = _api_http()
    console = FakeConsole()
    receipt, oauth = run_claim(
        env_values={},
        tags=["tag:dokploy"],
        hostname="openmerge",
        session_factory=lambda _status: console,
        http=http,
        mint_auth_key=True,
    )
    # bootstrap (no tags, policy only) first — measured: tags don't exist yet
    # so a tags-bearing devices-write client 400s.
    assert console.events == [
        "create:policy_file,tailnets:read:",
        "create:devices:core,auth_keys,policy_file,tailnets:read:tag:dokploy",
        "delete-client:kfake0CNTRL",
        "close",
    ]
    assert receipt.policy_tags_added == ("tag:dokploy",)
    assert receipt.auth_key_minted and take_minted_key(receipt) == "tskey-auth-kNEWCNTRL-magic"
    assert oauth is not None and oauth.client_secret.startswith("tskey-client-")
    # the receipt is secret-free: no value anywhere in the redacted lines
    assert all("secret" not in line for line in receipt.redacted_lines())


def test_run_claim_reuse_path_never_opens_a_browser() -> None:
    http = _api_http()

    def explode(_status: Any) -> Any:
        raise AssertionError("browser opened on the reuse path")

    receipt, oauth = run_claim(
        env_values={
            "TAILSCALE_OAUTH_CLIENT_ID": "kclient1",
            "TAILSCALE_OAUTH_CLIENT_SECRET": "tskey-client-kclient1-secret",
        },
        tags=["tag:dokploy"],
        session_factory=explode,
        http=http,
    )
    assert receipt.reused_credential
    assert oauth is not None and oauth.client_id == "kclient1"
    assert http.find("POST", "/api/v2/tailnet/-/acl") is not None  # repaired in passing


def test_run_claim_without_pair_or_session_says_how_to_get_one() -> None:
    with pytest.raises(TailscaleClaimError, match="paste the pair"):
        run_claim(env_values={}, tags=["tag:dokploy"], session_factory=None, http=_api_http())


def test_run_claim_sweeps_ghosts_over_the_console_lane() -> None:
    http = RecordingHttp(
        {
            ("POST", "/api/v2/oauth/token"): (200, {"access_token": "t", "expires_in": 3600}),
            ("GET", "/api/v2/tailnet/-/acl"): (
                200,
                {**MEASURED_POLICY, "tagOwners": {"tag:dokploy": ["autogroup:member"]}},
            ),
            ("GET", "/api/v2/tailnet/-/devices"): (
                200,
                {
                    "devices": [
                        {
                            "id": "77",
                            "hostname": "openmerge",
                            "connectedToControl": False,
                            "lastSeen": "2026-12-01T00:00:00Z",
                        }
                    ]
                },
            ),
        }
    )
    console = FakeConsole()
    receipt, _oauth = run_claim(
        env_values={},
        tags=["tag:dokploy"],
        hostname="openmerge",
        session_factory=lambda _status: console,
        http=http,
    )
    assert receipt.ghosts_removed == ("77",)
    assert console.deleted_devices == ["77"]


# -- env writer ------------------------------------------------------------------


def test_upsert_env_keys_updates_appends_and_keeps_mode(tmp_path: Path) -> None:
    env = tmp_path / ".install.env"
    env.write_text("# comment\nA=1\nTAILSCALE_OAUTH_CLIENT_ID=old\n", encoding="utf-8")
    env.chmod(0o644)
    upsert_env_keys(env, {"TAILSCALE_OAUTH_CLIENT_ID": "new", "TAILSCALE_OAUTH_CLIENT_SECRET": "s"})
    text = env.read_text(encoding="utf-8")
    assert text.splitlines() == [
        "# comment",
        "A=1",
        "TAILSCALE_OAUTH_CLIENT_ID=new",
        "TAILSCALE_OAUTH_CLIENT_SECRET=s",
    ]
    assert env.stat().st_mode & 0o777 == 0o600  # never up, only down


def test_credential_pair_from_and_to_env_round_trip() -> None:
    oauth = TailscaleOAuth("kid", "tskey-client-kid-secret")
    assert TailscaleOAuth.from_env(oauth.as_env()) == oauth
    assert TailscaleOAuth.from_env({"TAILSCALE_OAUTH_CLIENT_ID": "kid"}) is None


# -- the CLI verb (handler plumbing; the lane itself is covered above) ----------


def _env_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".install.env"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def _fake_run_claim(
    monkeypatch: pytest.MonkeyPatch, *, key: str | None = None
) -> dict[str, Any]:
    from dokploy_wizard.tailscale import claim as claim_module

    seen: dict[str, Any] = {}

    def fake_run_claim(**kwargs: Any) -> tuple[Any, Any]:
        seen.update(kwargs)
        receipt = claim_module.ClaimReceipt(
            client_id="kverb", scopes=claim.FULL_SCOPES, tags=kwargs["tags"]
        )
        if key is not None:
            receipt.auth_key_minted = True
            receipt._minted_key = key
        oauth = claim_module.TailscaleOAuth("kverb", "tskey-client-kverb-secret")
        seen["factory"] = kwargs.get("session_factory")
        return receipt, oauth

    monkeypatch.setattr(claim_module, "run_claim", fake_run_claim)
    return seen


def test_verb_writes_pair_and_row_key_for_list_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _env_file(
        tmp_path,
        "STACK_NAME=stack\nTAILNETS=tailscale,hosted\n"
        "TAILNET_TAILSCALE_MODE=join\nTAILNET_TAILSCALE_HOSTNAME=box\n"
        "TAILNET_TAILSCALE_TAGS=tag:dokploy\n"
        "TAILNET_HOSTED_MODE=hosted\nTAILNET_HOSTED_HOSTNAME=box-h\n",
    )
    seen = _fake_run_claim(monkeypatch, key="tskey-auth-kNEW-magic")
    rc = cli_module.main(
        ["tailscale-claim", "--env-file", str(env), "--rotate-auth-key"]
    )
    assert rc == 0
    assert seen["force_mint"] is False and seen["mint_auth_key"] is True
    assert seen["tags"] == ("tag:dokploy",)
    text = env.read_text(encoding="utf-8")
    # list-format row gets the per-net key field, not the legacy one
    assert "TAILNET_TAILSCALE_AUTH_KEY=tskey-auth-kNEW-magic" in text
    assert "TAILSCALE_OAUTH_CLIENT_ID=kverb" in text
    assert "TAILSCALE_OAUTH_CLIENT_SECRET=tskey-client-kverb-secret" in text
    out = capsys.readouterr().out
    assert "kverb" in out and "tskey-auth" not in out  # receipt is secret-free


def test_verb_uses_legacy_key_field_when_no_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _env_file(
        tmp_path,
        "STACK_NAME=stack\nENABLE_TAILSCALE=true\nTAILSCALE_HOSTNAME=box\n",
    )
    _fake_run_claim(monkeypatch, key="tskey-auth-kLEG-magic")
    rc = cli_module.main(["tailscale-claim", "--env-file", str(env), "--rotate-auth-key"])
    assert rc == 0
    assert "TAILSCALE_AUTH_KEY=tskey-auth-kLEG-magic" in env.read_text(encoding="utf-8")


def test_verb_names_the_rows_when_net_id_is_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _env_file(
        tmp_path,
        "STACK_NAME=stack\nTAILNETS=tailscale\nTAILNET_TAILSCALE_MODE=join\n"
        "TAILNET_TAILSCALE_HOSTNAME=box\n",
    )
    rc = cli_module.main(["tailscale-claim", "--env-file", str(env), "--check", "--net-id", "work"])
    assert rc == 2
    assert "work" in capsys.readouterr().out


# -- profile ownership: the named refusal (ADR 0037 addendum) ----------------------


def _locked_profile(tmp_path: Path, *, target: str) -> Path:
    profile = tmp_path / "playwright-tailscale"
    profile.mkdir()
    (profile / "SingletonLock").symlink_to(target)
    return profile


def test_a_foreign_browser_holding_the_profile_refuses_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The addendum's pitfall: `launch_persistent_context` answered "Opening in
    # existing browser session" and the lane died on a raw driver error. The
    # lock Chromium owns names the holder, so the refusal can too.
    profile = _locked_profile(tmp_path, target="myhost-4242")
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(
        browser_profile,
        "process_cmdline",
        lambda pid: f"/usr/bin/chrome\0--user-data-dir={profile}\0--headless\0",
    )
    with pytest.raises(TailscaleClaimError) as excinfo:
        browser_profile.refuse_a_held_profile(profile, error_cls=TailscaleClaimError)
    message = str(excinfo.value)
    assert "pid 4242" in message
    assert "/usr/bin/chrome" in message
    assert "SingletonLock" in message  # the remedy rides in the sentence


def test_a_stale_lock_never_blocks_the_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _locked_profile(tmp_path, target="myhost-4242")

    def dead(pid: int, sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", dead)
    browser_profile.refuse_a_held_profile(profile)


def test_a_recycled_pid_that_never_opened_the_profile_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _locked_profile(tmp_path, target="myhost-4242")
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(browser_profile, "process_cmdline", lambda pid: "/usr/bin/sleep\03600\0")
    browser_profile.refuse_a_held_profile(profile)


def test_a_live_owner_without_a_readable_cmdline_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Non-Linux boxes have no /proc: liveness is all the probe can prove, and a
    # wrong refusal is cheaper than a hung browser handoff.
    profile = _locked_profile(tmp_path, target="myhost-4242")
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(browser_profile, "process_cmdline", lambda pid: None)
    with pytest.raises(TailscaleClaimError, match="a live process"):
        browser_profile.refuse_a_held_profile(profile, error_cls=TailscaleClaimError)


def test_no_lock_file_is_the_normal_case(tmp_path: Path) -> None:
    profile = tmp_path / "playwright-tailscale"
    profile.mkdir()
    browser_profile.refuse_a_held_profile(profile)


# -- the renew lane (ADR 0037 v2 follow-up, measured 2026-12-17) --------------------

_PAIR_ENV = {
    "TAILSCALE_OAUTH_CLIENT_ID": "kclient1",
    "TAILSCALE_OAUTH_CLIENT_SECRET": "tskey-client-kclient1-secret",
}


def _wizard_row(key_id: str, *, hours: int, description: str = "dokploy-wizard") -> dict[str, Any]:
    expires = datetime.now(UTC) + timedelta(hours=hours)
    return {
        "id": key_id,
        "description": description,
        "created": "2026-12-16T20:33:47Z",
        "expires": expires.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "capabilities": {"devices": {"create": {"reusable": True}}},
    }


class KeyRosterHttp:
    """Bearer-lane double holding a live key roster: mints append, deletes remove.

    Shapes are the 2026-12-17 measurements: the create response carries the
    id AND the one-time key, the list carries neither, and the delete answers
    200 with an empty body.
    """

    def __init__(self, rows: list[dict[str, Any]], *, list_status: int = 200) -> None:
        self.rows = rows
        self.list_status = list_status
        self.calls: list[tuple[str, str]] = []
        self.minted = 0

    def __call__(
        self, method: str, url: str, *, headers: Any, body: str | None
    ) -> tuple[int, Any]:
        self.calls.append((method, url.split("api.tailscale.com")[-1]))
        if url.endswith("/api/v2/oauth/token"):
            return 200, {"access_token": "tskey-token-x", "expires_in": 3600}
        if url.endswith("/api/v2/tailnet/-/acl"):
            return 200, {"grants": []}
        if url.endswith("/api/v2/tailnet/-/keys"):
            if method == "GET":
                if self.list_status >= 400:
                    return self.list_status, {"message": "insufficient scopes"}
                return 200, {"keys": [dict(row) for row in self.rows]}
            self.minted += 1
            expires = datetime.now(UTC) + timedelta(days=90)
            row = {
                "id": f"kNEW{self.minted}",
                "description": "dokploy-wizard",
                "created": "2026-12-17T01:00:00Z",
                "expires": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "capabilities": {"devices": {"create": {"reusable": True}}},
                "key": f"tskey-auth-kNEW{self.minted}-magic",
                "keyType": "auth",
            }
            self.rows.append({key: value for key, value in row.items() if key != "key"})
            return 200, row
        if method == "DELETE" and "/api/v2/tailnet/-/keys/" in url:
            key_id = url.rsplit("/", 1)[-1]
            self.rows = [row for row in self.rows if row.get("id") != key_id]
            return 200, {}
        return 404, {"message": f"unscripted {method} {url}"}

    def deleted(self) -> list[str]:
        return [url.rsplit("/", 1)[-1] for method, url in self.calls if method == "DELETE"]


def _no_browser(_status: Any) -> Any:
    raise AssertionError("browser opened on a headless path")


def test_renew_rotates_a_key_that_is_short_on_life() -> None:
    http = KeyRosterHttp([_wizard_row("kOLD1", hours=72)])
    receipt, _ = run_claim(
        env_values=_PAIR_ENV,
        tags=["tag:dokploy"],
        http=http,
        renew=True,
        session_factory=_no_browser,
    )
    assert receipt.auth_key_minted is True
    assert take_minted_key(receipt) == "tskey-auth-kNEW1-magic"
    assert http.deleted() == ["kOLD1"]
    assert receipt.auth_keys_retired == ("kOLD1",)
    assert receipt.auth_key_status is not None and receipt.auth_key_status.renew_due is False


def test_renew_leaves_a_healthy_key_alone() -> None:
    http = KeyRosterHttp([_wizard_row("kGOOD", hours=24 * 80 + 1)])
    receipt, _ = run_claim(
        env_values=_PAIR_ENV,
        tags=["tag:dokploy"],
        http=http,
        renew=True,
        session_factory=_no_browser,
    )
    assert receipt.auth_key_minted is False
    assert take_minted_key(receipt) is None
    assert not [1 for method, url in http.calls if method == "POST" and url.endswith("/keys")]
    status = receipt.auth_key_status
    assert status is not None and status.renew_due is False
    assert "80 d" in status.summary()
    # A cron-shaped --renew pass that does nothing says WHY in the receipt —
    # a silent no-op on a monthly schedule reads like a broken timer.
    (note,) = receipt.notes
    assert note.startswith("renew not due: ")
    assert "80 d" in note


def test_a_rotation_never_touches_an_operators_own_key() -> None:
    http = KeyRosterHttp(
        [_wizard_row("kOLD1", hours=12), {"id": "kHUMAN", "description": "hand key", "expires": ""}]
    )
    receipt, _ = run_claim(
        env_values=_PAIR_ENV,
        tags=["tag:dokploy"],
        http=http,
        mint_auth_key=True,
        session_factory=_no_browser,
    )
    assert http.deleted() == ["kOLD1"]
    assert [row["id"] for row in http.rows] == ["kHUMAN", "kNEW1"]
    assert receipt.auth_key_expires.endswith("Z")


def test_an_unreadable_roster_is_a_note_not_a_crash() -> None:
    http = KeyRosterHttp([_wizard_row("kOLD1", hours=72)], list_status=403)
    receipt, _ = run_claim(
        env_values=_PAIR_ENV,
        tags=["tag:dokploy"],
        http=http,
        renew=True,
        session_factory=_no_browser,
    )
    # The key the box signs in with is the thing that matters: the lane mints
    # fresh and says the roster went unreadable instead of failing the pass.
    assert receipt.auth_key_minted is True
    assert http.deleted() == []
    assert any("roster unreadable" in note for note in receipt.notes)


def test_check_reports_key_health_without_secrets() -> None:
    http = KeyRosterHttp([_wizard_row("kGOOD", hours=24 * 45 + 1)])
    receipt, _ = run_claim(
        env_values=_PAIR_ENV, tags=["tag:dokploy"], http=http, session_factory=_no_browser
    )
    lines = "\n".join(receipt.redacted_lines())
    assert "45 d" in lines
    assert "tskey-auth" not in lines  # the secret never rides the receipt


def test_auth_key_status_parsing_tolerates_junk() -> None:
    rows = [
        {"description": "dokploy-wizard", "expires": "2027-01-01T00:00:00Z"},  # no id
        {"id": "k1", "description": "dokploy-wizard", "expires": "not a date"},
        {"id": "k2", "description": "other", "expires": "2030-01-01T00:00:00Z"},
    ]
    status = auth_key_status(rows, now=time.time())
    # the id-less row is not a row, the foreign row is not ours, and a row
    # whose expiry cannot be parsed is a key the lane cannot vouch for.
    assert status.wizard_rows == 1
    assert status.seconds_left is None and status.renew_due is True
    assert "expiry unknown" in status.summary()
