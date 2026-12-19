# ADR 0038: the claim gateway — vendored cf-pin dependency, the loopback claim
# hub (one path per provider), the cf-pin lifecycle wrapper, the Contabo
# adapter, and the CLI verb. No test here talks to Cloudflare or Contabo: the
# live publish proof lives in deployment docs, the same way the tailnet claim
# lane's browser work is tested.

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, cast

import pytest

from dokploy_wizard.claim_gateway import browser as browser_module
from dokploy_wizard.claim_gateway import cfpin
from dokploy_wizard.claim_gateway.browser import (
    BrowserLaneError,
    _driver_error,
    _wants_deps,
)
from dokploy_wizard.claim_gateway.cfpin import CfPinError
from dokploy_wizard.claim_gateway.contabo import API_ACCESS_URL, make_contabo_flow
from dokploy_wizard.claim_gateway.hub import (
    BrowserFlow,
    ClaimHub,
    ClaimOutcome,
    FormField,
    PkceLane,
    ProviderFlow,
)
from dokploy_wizard.claim_gateway.providers import (
    OPENROUTER_AUTH_URL,
    OPENROUTER_EXCHANGE_URL,
    make_nvidia_flow,
    make_opencode_flow,
    make_openrouter_flow,
)
from dokploy_wizard.claim_gateway.service import (
    DEFAULT_PROVIDERS,
    OVERLAY_PROVIDERS,
    PROVIDER_FACTORIES,
    ClaimGatewayError,
    build_flows,
    resolve_emails,
    run_claim_gateway,
)
from dokploy_wizard.claim_gateway.vendored import (
    CFPIN_OVERRIDE_ENV,
    VENDOR_ROOT,
    cfpin_command,
    script_path,
    verify_vendor_manifest,
)
from dokploy_wizard.operator_keys import OPERATOR_ONLY_ENV_KEYS

PASSWORD = "dw-contabo-api-password"

ENV_VALUES = {
    "CONTABO_API_CLIENT_ID": "dw-client",
    "CONTABO_API_CLIENT_SECRET": "dw-secret",
    "CONTABO_API_USERNAME": "dw-user@example.invalid",
    "CONTABO_API_PASSWORD": PASSWORD,
    "VPS_HOST": "203.0.113.7",
}


# ------------------------------------------------------------- vendored dep


def test_vendored_cf_pin_matches_pin_json() -> None:
    assert verify_vendor_manifest() == []


def test_vendored_scripts_are_executable() -> None:
    for name in ("cf-pin", "install.sh"):
        assert (VENDOR_ROOT / name).stat().st_mode & 0o111


def test_manifest_drift_is_a_hard_problem(tmp_path: Path) -> None:
    tree = tmp_path / "cf-pin-tree"
    shutil.copytree(VENDOR_ROOT, tree)
    (tree / "cf-pin").write_bytes((tree / "cf-pin").read_bytes() + b"\n# drift\n")
    problems = verify_vendor_manifest(tree)
    assert len(problems) == 1
    assert "off-pin" in problems[0] and "cf-pin" in problems[0]


def test_script_path_honours_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    custom = tmp_path / "my-cf-pin"
    custom.write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setenv(CFPIN_OVERRIDE_ENV, str(custom))
    assert script_path() == custom.resolve()
    monkeypatch.setenv(CFPIN_OVERRIDE_ENV, str(tmp_path / "nowhere"))
    with pytest.raises(FileNotFoundError):
        script_path()


def test_cfpin_command_runs_through_this_interpreter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CFPIN_OVERRIDE_ENV, raising=False)
    cmd = cfpin_command(["up", "http://127.0.0.1:9", "--email", "a@b.c"])
    assert cmd[0] == __import__("sys").executable
    assert cmd[1].endswith("vendor/cf-pin/cf-pin")
    assert cmd[2:] == ["up", "http://127.0.0.1:9", "--email", "a@b.c"]


def test_claim_gateway_email_is_scrubbed_from_the_box() -> None:
    # ADR 0038: the PIN recipient address is operator-side PII; the bundle
    # never needs it (unlike the CONTABO_API_* set, which rides on purpose).
    assert "CLAIM_GATEWAY_EMAIL" in OPERATOR_ONLY_ENV_KEYS
    assert not any(key.startswith("CONTABO_API_") for key in OPERATOR_ONLY_ENV_KEYS)


def test_preflight_separates_refusals_from_notes() -> None:
    from dokploy_wizard.claim_gateway.vendored import preflight, tooling_notes

    notes = tooling_notes()
    assert all("off-pin" not in note for note in notes)
    assert preflight() == verify_vendor_manifest() + notes


# ------------------------------------------------------------ cf-pin wrapper


class FakeProc:
    """A Popen stand-in that replays scripted cf-pin stdout lines."""

    def __init__(self, lines: list[str], exit_code: int | None = None) -> None:
        self._lines = lines
        self._exit = exit_code
        self.terminated = False

    @property
    def stdout(self) -> Iterator[str]:
        return iter(self._lines)

    def poll(self) -> int | None:
        return self._exit if self.terminated or self._exit is not None else None

    def terminate(self) -> None:
        self.terminated = True
        self._exit = self._exit if self._exit is not None else 0

    def kill(self) -> None:
        self.terminate()

    def wait(self, timeout: float | None = None) -> int:
        return int(self._exit or 0)


def _fake_popen(proc: FakeProc) -> Any:
    return cast(Any, lambda *args, **kwargs: proc)


def test_publish_quick_mode_parses_banner_url() -> None:
    proc = FakeProc(
        [
            "\norigin http://127.0.0.1:41111\n",
            "opening quick tunnel ...\n",
            "==================================================================\n",
            "  https://dw-random-tries.trycloudflare.com\n",
            "==================================================================\n",
        ]
    )
    seen: dict[str, Any] = {}

    def capturing_popen(cmd: list[str], **kwargs: object) -> Any:
        seen.update(kwargs)
        return cast(Any, proc)

    handle = cfpin.publish(
        "http://127.0.0.1:41111", ["a@b.c"], popen=capturing_popen, timeout_s=5
    )
    assert handle.base_url == "https://dw-random-tries.trycloudflare.com"
    assert handle.named is False
    # The group-kill contract: cf-pin's cloudflared child must die with the
    # lane (killing only the parent orphans the tunnel — measured 2026-12-17).
    assert seen.get("start_new_session") is True
    assert "--allowed-mail" not in handle.command  # the gate flags live in cf-pin
    assert "--email a@b.c" in handle.command
    handle.stop()


def test_publish_quick_rate_limit_surfaces_429_hint() -> None:
    proc = FakeProc(
        ["ERR 429 Tunnelstore request failed\n"], exit_code=1
    )
    with pytest.raises(CfPinError) as caught:
        cfpin.publish("http://127.0.0.1:41111", ["a@b.c"], popen=_fake_popen(proc), timeout_s=3)
    message = str(caught.value)
    assert "429 Tunnelstore" in message and "rate-limited" in message


def test_publish_refuses_empty_allowlist() -> None:
    with pytest.raises(CfPinError, match="empty allowlist"):
        cfpin.publish("http://127.0.0.1:41111", [], popen=_fake_popen(FakeProc([])))


def test_publish_named_mode_reports_login_hint_on_death() -> None:
    proc = FakeProc(["\nerror: not signed in. Run:\n  cf-pin login\n"], exit_code=1)
    with pytest.raises(CfPinError) as caught:
        cfpin.publish(
            "http://127.0.0.1:41111",
            ["a@b.c"],
            host="claims.example.invalid",
            popen=_fake_popen(proc),
            timeout_s=3,
        )
    assert "cf-pin login" in str(caught.value)
    assert "claims.example.invalid" in str(caught.value)


# ------------------------------------------------------------------- hub


def _flow(sink: list[dict[str, str]], *, ok: bool = True) -> ProviderFlow:
    def handle(values: Mapping[str, str]) -> ClaimOutcome:
        sink.append(dict(values))
        if not ok:
            return ClaimOutcome(ok=False, error="nope")
        return ClaimOutcome(ok=True, receipts=("received",), env_updates={"K": "V"})

    return ProviderFlow(
        slug="demo",
        title="Demo lane",
        blurb="A test provider.",
        fields=(
            FormField("user", "User", default="pre-filled"),
            FormField("pass", "Pass", kind="password"),
        ),
        handler=handle,
    )


class _HubClient:
    def __init__(self, port: int) -> None:
        self.base = f"http://127.0.0.1:{port}"

    def get(self, path: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(self.base + path, timeout=5) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def post(self, path: str, form: dict[str, str]) -> tuple[int, str]:
        body = urllib.parse.urlencode(form).encode()
        request = urllib.request.Request(
            self.base + path,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode()


@pytest.fixture()
def hub() -> Iterator[tuple[ClaimHub, _HubClient, list[dict[str, str]]]]:
    sink: list[dict[str, str]] = []
    server = ClaimHub((_flow(sink),))
    port = server.start()
    try:
        yield server, _HubClient(port), sink
    finally:
        server.stop()


def test_hub_index_lists_lanes(
    hub: tuple[ClaimHub, _HubClient, list[dict[str, str]]]
) -> None:
    _, client, _ = hub
    code, page = client.get("/")
    assert code == 200
    assert "./demo/" in page and "pending" in page


def test_hub_form_has_no_secret_prefill(
    hub: tuple[ClaimHub, _HubClient, list[dict[str, str]]]
) -> None:
    _, client, _ = hub
    code, page = client.get("/demo/")
    assert code == 200
    assert 'value="pre-filled"' in page
    assert 'type=password name=pass value=""' in page


def test_hub_post_completes_once(hub: tuple[ClaimHub, _HubClient, list[dict[str, str]]]) -> None:
    server, client, sink = hub
    code, page = client.post("/demo/", {"user": "u", "pass": PASSWORD})
    assert code == 200 and "Received" in page and PASSWORD not in page
    assert server.statuses()["demo"] == "done"
    assert sink == [{"user": "u", "pass": PASSWORD}]
    # A refresh-repost is answered with the done page, not a second mint.
    code, page = client.post("/demo/", {"user": "u", "pass": PASSWORD})
    assert "Received" in page
    assert len(sink) == 1
    assert server.wait("demo", 0.1)


def test_hub_unknown_paths_404(hub: tuple[ClaimHub, _HubClient, list[dict[str, str]]]) -> None:
    _, client, _ = hub
    assert client.get("/other/deep/")[0] == 404
    assert client.get("/nope/")[0] == 404


def test_hub_failed_lane_reraises_the_form_for_retry() -> None:
    sink: list[dict[str, str]] = []
    server = ClaimHub((_flow(sink, ok=False),))
    port = server.start()
    try:
        client = _HubClient(port)
        code, page = client.post("/demo/", {"user": "u", "pass": "p"})
        assert code == 200 and "⚠️ nope" in page
        assert server.statuses()["demo"] == "failed"
        _, page = client.get("/demo/")  # retry surface keeps the error visible
        assert "⚠️ nope" in page
    finally:
        server.stop()


def test_hub_rejects_no_flows() -> None:
    with pytest.raises(ValueError):
        ClaimHub(())


# --------------------------------------------------------------- contabo


class FakePanel:
    def __init__(
        self,
        *,
        fail_token: str | None = None,
        fail_rotate: str | None = None,
        fail_create: str | None = None,
        users: list[dict[str, Any]] | None = None,
    ) -> None:
        self.fail_token = fail_token
        self.fail_rotate = fail_rotate
        self.fail_create = fail_create
        self.token_calls: list[tuple[str, str, str, str]] = []
        self.users_calls: list[str] = []
        self.rotate_calls: list[str] = []
        self.create_bodies: list[dict[str, Any]] = []
        self._users = users if users is not None else [{"userId": "u-1"}]

    def token(self, client_id: str, client_secret: str, username: str, password: str) -> str:
        if self.fail_token:
            raise RuntimeError(self.fail_token)
        assert client_id and client_secret and username and password
        self.token_calls.append((client_id, client_secret, username, password))
        return "dw-bearer"

    def users(self, bearer: str) -> list[dict[str, Any]]:
        self.users_calls.append(bearer)
        return list(self._users)

    def rotate_client_secret(self, bearer: str) -> str:
        self.rotate_calls.append(bearer)
        if self.fail_rotate:
            raise RuntimeError(self.fail_rotate)
        return "dw-new-secret"

    def create_user(self, bearer: str, payload: Any) -> str:
        self.create_bodies.append(dict(payload))
        if self.fail_create:
            raise RuntimeError(self.fail_create)
        return "new-user-id"


def _contabo_handle(
    panel: FakePanel, values: dict[str, str], env: dict[str, str] | None = None
) -> ClaimOutcome:
    flow = make_contabo_flow(env or ENV_VALUES, panel=panel)
    return flow.handler(values)


def test_contabo_happy_path_no_writes_when_env_matches() -> None:
    panel = FakePanel()
    outcome = _contabo_handle(panel, {"username": "", "password": PASSWORD})
    assert outcome.ok
    assert outcome.env_updates == {}
    assert "2 user row" in " ".join(outcome.receipts) or "1 user row" in " ".join(
        outcome.receipts
    )
    assert panel.users_calls == ["dw-bearer"]


def test_contabo_updates_env_for_fresh_credentials() -> None:
    panel = FakePanel()
    outcome = _contabo_handle(
        panel,
        {
            "username": "fresh@example.invalid",
            "password": "fresh-password",
            "client_id": "dw-client",
            "client_secret": "dw-secret",
        },
    )
    assert outcome.ok
    assert panel.token_calls == [
        ("dw-client", "dw-secret", "fresh@example.invalid", "fresh-password")
    ]
    assert outcome.env_updates == {
        "CONTABO_API_USERNAME": "fresh@example.invalid",
        "CONTABO_API_PASSWORD": "fresh-password",
    }


def test_contabo_rotation_writes_the_new_secret() -> None:
    panel = FakePanel()
    outcome = _contabo_handle(panel, {"username": "", "password": PASSWORD, "rotate": "on"})
    assert outcome.ok
    assert outcome.env_updates["CONTABO_API_CLIENT_SECRET"] == "dw-new-secret"
    assert "rotated" in " ".join(outcome.receipts)
    assert "dw-new-secret" not in " ".join(outcome.receipts)  # receipts never carry secrets


def test_contabo_token_failure_names_the_api_password_trap() -> None:
    panel = FakePanel(fail_token="HTTP 401: invalid_user_credentials")
    outcome = _contabo_handle(panel, {"username": "", "password": "wrong"})
    assert not outcome.ok
    assert "API password" in outcome.error and "panel login password" in outcome.error


def test_contabo_missing_inputs_are_named() -> None:
    panel = FakePanel(fail_token="should not be reached")
    outcome = _contabo_handle(
        panel,
        {"username": "", "password": ""},
        env={**ENV_VALUES, "CONTABO_API_USERNAME": "", "CONTABO_API_PASSWORD": ""},
    )
    assert not outcome.ok
    assert "username" in outcome.error and "API password" in outcome.error


def test_contabo_second_user_invite_shape() -> None:
    panel = FakePanel()
    outcome = _contabo_handle(
        panel, {"username": "", "password": PASSWORD, "second_user_email": "pal@example.invalid"}
    )
    assert outcome.ok
    body = panel.create_bodies[0]
    assert body["email"] == "pal@example.invalid"
    assert body["enabled"] is True and body["totp"] is False and body["locale"] == "en"
    assert body["firstName"] == "pal"
    assert "pal@example.invalid" in " ".join(outcome.receipts)


def test_contabo_second_user_failure_keeps_the_probe_receipts() -> None:
    panel = FakePanel(fail_create="HTTP 400: role not found")
    outcome = _contabo_handle(
        panel, {"username": "", "password": PASSWORD, "second_user_email": "pal@example.invalid"}
    )
    assert not outcome.ok
    joined = outcome.error
    assert "credentials verified" in joined  # what already happened is reported
    assert "role" in joined


# ---------------------------------------------------------------- service


class FakeTunnel:
    def __init__(self, base_url: str = "https://dw-stopped-tries.trycloudflare.com") -> None:
        self.base_url = base_url
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True

    @property
    def named(self) -> bool:
        return False

    @property
    def command(self) -> str:
        return "cf-pin up"


def test_run_claim_gateway_completes_writes_env_and_stops_tunnel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "claim.env"
    env_file.write_text("CONTABO_API_CLIENT_ID=dw-client\n")
    env_file.chmod(0o600)
    tunnel = FakeTunnel()

    def fake_publish(origin_url: str, emails: Any, *, host: str | None = None) -> Any:
        assert emails == ["a@b.c"] and host is None
        port = int(origin_url.rsplit(":", 1)[1])

        def click() -> None:
            body = urllib.parse.urlencode(
                {"username": "", "password": PASSWORD, "rotate": "on"}
            ).encode()
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/contabo/",
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            urllib.request.urlopen(request, timeout=10).read()

        thread = threading.Thread(target=click)
        thread.start()
        return tunnel

    monkeypatch.setattr(
        "dokploy_wizard.claim_gateway.contabo.HttpPanelApi",
        lambda: FakePanel(),
    )
    quiet = lambda text: None  # noqa: E731
    receipt = run_claim_gateway(
        env_path=env_file,
        env_values=ENV_VALUES,
        emails=["a@b.c"],
        providers=["contabo"],
        publish_fn=fake_publish,
        say=quiet,
        timeout_minutes=1,
    )
    assert tunnel.stopped is True
    assert receipt.statuses == {"contabo": "done"}
    assert receipt.env_written == ("CONTABO_API_CLIENT_SECRET",)
    saved = env_file.read_text()
    assert "CONTABO_API_CLIENT_SECRET=dw-new-secret" in saved
    assert env_file.stat().st_mode & 0o077 == 0
    lines = "\n".join(receipt.redacted_lines())
    assert "https://dw-stopped-tries.trycloudflare.com/contabo/" in lines
    assert PASSWORD not in lines


def test_run_claim_gateway_timeout_reports_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "claim.env"
    env_file.write_text("X=1\n")

    def silent_publish(origin_url: str, emails: Any, *, host: str | None = None) -> Any:
        return FakeTunnel()

    monkeypatch.setattr(
        "dokploy_wizard.claim_gateway.contabo.HttpPanelApi",
        lambda: FakePanel(fail_token="not reached"),
    )
    receipt = run_claim_gateway(
        env_path=env_file,
        env_values=ENV_VALUES,
        emails=["a@b.c"],
        providers=["contabo"],
        publish_fn=silent_publish,
        say=lambda text: None,
        timeout_minutes=0.03,  # ~2s: the poll loop must notice the deadline
    )
    assert receipt.statuses == {"contabo": "pending"}
    assert receipt.env_written == ()


def test_run_claim_gateway_unknown_provider() -> None:
    with pytest.raises(ClaimGatewayError, match="unknown provider"):
        run_claim_gateway(
            env_path=None,
            env_values=ENV_VALUES,
            emails=["a@b.c"],
            providers=["bogus"],
        )


def test_resolve_emails_precedence() -> None:
    env = {"CLAIM_GATEWAY_EMAIL": "one@x.y, two@x.y", "WIZARD_ALERT_EMAIL": "alert@x.y"}
    assert resolve_emails(["a@b.c"], env) == ("a@b.c",)
    assert resolve_emails([], env) == ("one@x.y", "two@x.y")
    assert resolve_emails([], {"WIZARD_ALERT_EMAIL": "alert@x.y"}) == ("alert@x.y",)
    assert resolve_emails([], {}) == ()


# -------------------------------------------------------------------- cli


def test_cli_parser_shape(tmp_path: Path) -> None:
    from dokploy_wizard.cli import build_parser

    args = build_parser().parse_args(
        [
            "claim-gateway",
            "--env-file",
            str(tmp_path / "e.env"),
            "--email",
            "a@b.c",
            "--provider",
            "contabo",
            "--host",
            "claims.example.invalid",
            "--timeout-minutes",
            "5",
        ]
    )
    assert args.email == ["a@b.c"]
    assert args.provider == ["contabo"]
    assert args.host == "claims.example.invalid"
    assert args.timeout_minutes == 5.0 and args.check is False


def test_cli_check_reports_readiness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dokploy_wizard import cli

    env_file = tmp_path / "e.env"
    env_file.write_text("X=1\n")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/local/bin/" + name)
    assert cli.main(["claim-gateway", "--env-file", str(env_file), "--check"]) == 0


# -- ADR 0039 12-17 pass: provider claim adapters + the hub's mount seam ----------


def _http(status: int, payload: Any, raw: str = "") -> Any:
    def call(url: str, headers: Mapping[str, str], body: bytes | None) -> Any:
        call.seen.append((url, dict(headers), body))  # type: ignore[attr-defined]
        return status, payload, raw
    call.seen = []  # type: ignore[attr-defined]
    return call


def test_openrouter_verifies_the_pasted_key_and_never_echoes_it() -> None:
    http = _http(200, {"data": {"label": "wizard", "is_provisioning_key": False}})
    outcome = make_openrouter_flow({}, http=http).handler({"api_key": "sk-or-secret"})
    assert outcome.ok
    assert outcome.env_updates == {"LITELLM_OPENROUTER_API_KEY": "sk-or-secret"}
    assert all("sk-or-secret" not in line for line in outcome.receipts)
    url, headers, body = http.seen[0]
    assert url == "https://openrouter.ai/api/v1/key"
    assert headers["authorization"] == "Bearer sk-or-secret"
    assert body is None


def test_openrouter_blank_field_reverifies_the_saved_key() -> None:
    http = _http(200, {"data": {"label": "saved"}})
    flow = make_openrouter_flow({"LITELLM_OPENROUTER_API_KEY": "sk-or-saved"}, http=http)
    outcome = flow.handler({"api_key": ""})
    assert outcome.ok and outcome.env_updates["LITELLM_OPENROUTER_API_KEY"] == "sk-or-saved"


def test_openrouter_refusal_carries_the_providers_message() -> None:
    http = _http(401, {"error": {"message": "Missing Authentication header"}}, "raw")
    outcome = make_openrouter_flow({}, http=http).handler({"api_key": "sk-or-bad"})
    assert not outcome.ok
    assert "Missing Authentication header" in outcome.error


def test_openrouter_create_new_mints_with_the_measured_name_field() -> None:
    http = _http(
        200, {"data": {"key": "sk-or-created"}}, ""
    )
    flow = make_openrouter_flow({}, http=http)
    outcome = flow.handler(
        {"api_key": "sk-or-prov", "create_new": "on", "label": "wizard key"}
    )
    assert outcome.ok
    assert outcome.env_updates["LITELLM_OPENROUTER_API_KEY"] == "sk-or-created"
    _url, _headers, body = http.seen[-1]
    assert body is not None and b'"name": "wizard key"' in body


def test_openrouter_create_new_names_the_provisioning_gap_when_refused() -> None:
    def http(url: str, headers: Mapping[str, str], body: bytes | None) -> Any:
        if url.endswith("/key"):
            return 200, {"data": {"label": "l", "is_provisioning_key": False}}, ""
        return 403, {"error": {"message": "provisioning key required"}}, ""

    outcome = make_openrouter_flow({}, http=http).handler(
        {"api_key": "sk-or-x", "create_new": "on", "label": ""}
    )
    assert not outcome.ok
    assert "provisioning" in outcome.error  # the gap is named, not papered over


def test_nvidia_verifies_through_the_models_endpoint_and_pins_base() -> None:
    http = _http(200, {"object": "list", "data": []})
    outcome = make_nvidia_flow({}, http=http).handler(
        {"api_key": "nvapi-measured", "base_url": "https://integrate.api.nvidia.com/v1/"}
    )
    assert outcome.ok
    assert outcome.env_updates["LITELLM_NVIDIA_API_KEY"] == "nvapi-measured"
    assert outcome.env_updates["LITELLM_NVIDIA_BASE_URL"] == (
        "https://integrate.api.nvidia.com/v1"  # trailing slash normalized
    )
    assert http.seen[0][0] == "https://integrate.api.nvidia.com/v1/models"


def test_nvidia_reports_a_refusal_as_the_provider_worded_it() -> None:
    http = _http(401, {"detail": "Invalid API key"})
    outcome = make_nvidia_flow({}, http=http).handler({"api_key": "nvapi-bad", "base_url": ""})
    assert not outcome.ok and "Invalid API key" in outcome.error


def test_opencode_counts_the_models_it_saw() -> None:
    http = _http(200, {"object": "list", "data": [{"id": "big-pickle"}, {"id": "x"}]})
    outcome = make_opencode_flow({}, http=http).handler({"api_key": "oc_sk_live"})
    assert outcome.ok
    assert "2 models visible" in outcome.receipts[0]
    assert outcome.env_updates == {"LITELLM_OPENCODE_GO_API_KEY": "oc_sk_live"}


def test_all_overlay_providers_register_but_default_stays_offline() -> None:
    assert set(OVERLAY_PROVIDERS) <= set(PROVIDER_FACTORIES)
    # ``claim-gateway --check`` must keep working without any provider reachable
    assert DEFAULT_PROVIDERS == ("contabo",)
    flows = build_flows(list(OVERLAY_PROVIDERS), {})
    assert [flow.slug for flow in flows] == list(OVERLAY_PROVIDERS)


def test_hub_handle_fires_the_outcome_callback_once_per_slug() -> None:
    calls: list[tuple[str, bool]] = []
    handler_seen: list[int] = []

    def flow() -> ProviderFlow:
        def handle(values: Mapping[str, str]) -> ClaimOutcome:
            handler_seen.append(len(handler_seen) + 1)
            return ClaimOutcome(ok=True, env_updates={"K": "v"}, receipts=("done",))

        return ProviderFlow(
            slug="probe", title="Probe", blurb="", fields=(), handler=handle
        )

    hub = ClaimHub(
        (flow(),), on_outcome=lambda slug, outcome: calls.append((slug, outcome.ok))
    )
    status, body = hub.handle("POST", "/probe/", "k=v")
    assert status == 200 and b"done" in body
    # a refresh-repost must not re-mint nor re-fire the callback
    hub.handle("POST", "/probe/", "k=v")
    assert calls == [("probe", True)]
    assert handler_seen == [1]
    # the standalone wait lane is still fed
    assert hub.wait("probe", timeout=0.1)


def test_hub_handle_serves_forms_and_404s_off_router() -> None:
    def handle(values: Mapping[str, str]) -> ClaimOutcome:
        return ClaimOutcome(ok=False, error="nope")

    hub = ClaimHub(
        (ProviderFlow(slug="solo", title="Solo", blurb="b", fields=(), handler=handle),)
    )
    assert hub.handle("GET", "/solo/", None)[0] == 200
    assert hub.handle("GET", "/solo/extra/", None)[0] == 404
    assert hub.handle("GET", "/other/", None)[0] == 404
    status, body = hub.handle("GET", "/", None)
    assert status == 200 and b"/solo/" in body


# ------------------------------------------------------ PKCE sign-in lane
# (ADR 0038 OpenRouter addendum, 12-18: the operator rejected the paste forms —
# "it should be taking care of the login and provisioning automatically". The
# hub drives a full PKCE round; OpenRouter's docs define the shapes.)


def _pkce_flow(
    exchanges: list[tuple[str, str]],
    pasted: list[dict[str, str]],
    outcomes: list[ClaimOutcome],
    *,
    key: str = "sk-tested",
) -> ProviderFlow:
    def handle(values: Mapping[str, str]) -> ClaimOutcome:
        pasted.append(dict(values))
        return ClaimOutcome(ok=True, receipts=("pasted lane verified",))

    def exchange(code: str, verifier: str) -> str:
        exchanges.append((code, verifier))
        return key

    return ProviderFlow(
        slug="pk",
        title="PKCE lane",
        blurb="Sign in, get a key.",
        fields=(FormField("label", "Key label", default="dw"),),
        handler=handle,
        pkce=PkceLane(
            authorize_base="https://provider.invalid/auth",
            exchange=exchange,
            env_key="LITELLM_OPENROUTER_API_KEY",
            env_key_cli="OPENROUTER_CLI_API_KEY",
            provider_label="Provider",
        ),
    )


def _pkce_hub(
    exchanges: list[tuple[str, str]],
    pasted: list[dict[str, str]],
    outcomes: list[ClaimOutcome],
) -> ClaimHub:
    return ClaimHub(
        (_pkce_flow(exchanges, pasted, outcomes),),
        on_outcome=lambda _slug, outcome: outcomes.append(outcome),
    )


def _authorize_link(hub: ClaimHub, form: str = "lane=signin&label=my-key") -> dict[str, str]:
    status, body = hub.handle("POST", "/pk/", form, mount="https://installer.invalid")
    assert status == 200
    match = re.search(r'href="([^"]+)"', html.unescape(body.decode()))
    assert match is not None
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(match.group(1)).query))


def test_pkce_form_offers_the_two_lanes_explicitly() -> None:
    hub = _pkce_hub([], [], [])
    _, body = hub.handle("GET", "/pk/", None)
    assert b'name=lane value=signin' in body  # the zero-paste door
    assert b"name=lane value=verify" in body  # the paste door stays


def test_pkce_signin_start_builds_the_measured_authorize_roundtrip() -> None:
    hub = _pkce_hub([], [], [])
    qs = _authorize_link(hub)
    assert qs["code_challenge_method"] == "S256"
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", qs["code_challenge"])
    assert qs["key_label"] == "my-key"  # prefill param, measured docs shape
    assert qs["callback_url"] == "https://installer.invalid/pk/callback"
    assert qs["state"]
    # the verifier rides the hub, never the URL (the whole point of PKCE)
    assert "code_verifier" not in hub.handle("POST", "/pk/", "lane=signin", mount="")[1].decode()


def test_pkce_callback_mints_records_and_fires_the_writeback_once() -> None:
    exchanges: list[tuple[str, str]] = []
    outcomes: list[ClaimOutcome] = []
    hub = _pkce_hub(exchanges, [], outcomes)
    qs = _authorize_link(hub)
    callback = "/pk/callback?" + urllib.parse.urlencode(
        {"code": "c-1", "state": qs["state"]}
    )
    status, body = hub.handle("GET", callback, None)
    assert status == 200 and b"Received" in body
    assert exchanges and exchanges[0][0] == "c-1"  # code travels; verifier stays home
    assert len(exchanges) == 1
    assert outcomes and outcomes[-1].env_updates == {
        "LITELLM_OPENROUTER_API_KEY": "sk-tested"
    }
    assert hub.statuses()["pk"] == "done"
    # a replayed callback must not re-mint (code is single-use anyway)
    hub.handle("GET", callback, None)
    assert len(exchanges) == 1 and len(outcomes) == 1


def test_pkce_cli_checkbox_targets_the_cli_key() -> None:
    outcomes: list[ClaimOutcome] = []
    hub = _pkce_hub([], [], outcomes)
    qs = _authorize_link(hub, "lane=signin&issue_cli=on")
    hub.handle(
        "GET",
        "/pk/callback?" + urllib.parse.urlencode({"code": "c", "state": qs["state"]}),
        None,
    )
    assert outcomes[-1].env_updates == {"OPENROUTER_CLI_API_KEY": "sk-tested"}


def test_pkce_state_mismatch_refuses_the_handoff_without_minting() -> None:
    exchanges: list[tuple[str, str]] = []
    hub = _pkce_hub(exchanges, [], [])
    _authorize_link(hub)
    status, body = hub.handle(
        "GET", "/pk/callback?code=c-1&state=not-the-state", None
    )
    assert status == 200 and b"hand-off was refused" in body
    assert exchanges == [] and hub.statuses()["pk"] == "pending"


def test_pkce_exchange_failure_surfaces_as_the_form_banner() -> None:
    def dying_exchange(code: str, verifier: str) -> str:
        raise RuntimeError("Authorization code expired")

    hub = ClaimHub(
        (
            ProviderFlow(
                slug="pk",
                title="PKCE lane",
                blurb="b",
                fields=(),
                handler=lambda v: ClaimOutcome(ok=False),
                pkce=PkceLane(
                    authorize_base="https://provider.invalid/auth",
                    exchange=dying_exchange,
                    env_key="K",
                ),
            ),
        )
    )
    qs = _authorize_link(hub)
    _, body = hub.handle(
        "GET", "/pk/callback?" + urllib.parse.urlencode({"code": "c", "state": qs["state"]}), None
    )
    assert b"the provider refused the exchange" in body
    assert b"Authorization code expired" in body


def test_pkce_restart_reopens_the_lane_for_the_second_key() -> None:
    exchanges: list[tuple[str, str]] = []
    outcomes: list[ClaimOutcome] = []
    hub = _pkce_hub(exchanges, [], outcomes)
    qs = _authorize_link(hub)
    hub.handle(
        "GET", "/pk/callback?" + urllib.parse.urlencode({"code": "c-1", "state": qs["state"]}), None
    )
    assert hub.statuses()["pk"] == "done"
    status, body = hub.handle("GET", "/pk/restart", None)
    assert status == 200 and b"name=lane value=signin" in body
    assert hub.statuses()["pk"] == "pending"
    # round two: the CLI key — the done-page link's whole purpose
    qs2 = _authorize_link(hub, "lane=signin&issue_cli=on")
    hub.handle(
        "GET",
        "/pk/callback?" + urllib.parse.urlencode({"code": "c-2", "state": qs2["state"]}),
        None,
    )
    assert len(exchanges) == 2
    assert outcomes[-1].env_updates == {"OPENROUTER_CLI_API_KEY": "sk-tested"}


def test_pkce_raw_post_without_lane_keeps_the_paste_semantics() -> None:
    pasted: list[dict[str, str]] = []
    hub = _pkce_hub([], pasted, [])
    hub.handle("POST", "/pk/", "api_key=sk-pasted", mount="")
    assert pasted == [{"api_key": "sk-pasted"}]  # programmatic POST: old behaviour
    # and the explicit verify button routes to the handler too
    pasted2: list[dict[str, str]] = []
    hub2 = _pkce_hub([], pasted2, [])
    hub2.handle("POST", "/pk/", "lane=verify&api_key=", mount="")
    assert len(pasted2) == 1


def test_openrouter_flow_wires_the_pkce_lane_with_the_measured_shapes() -> None:
    calls: list[tuple[str, Any]] = []

    def fake_http(
        url: str, headers: Mapping[str, str], body: "bytes | None"
    ) -> tuple[int, Any, str]:
        calls.append((url, json.loads(body) if body else None))
        return 200, {"key": "sk-or-v1-minted"}, ""

    flow = make_openrouter_flow({}, http=fake_http)
    assert flow.pkce is not None and flow.pkce.authorize_base == OPENROUTER_AUTH_URL
    assert flow.pkce.exchange("code-1", "verifier-1") == "sk-or-v1-minted"
    url, payload = calls[0]
    assert url == OPENROUTER_EXCHANGE_URL
    assert payload == {
        "code": "code-1",
        "code_verifier": "verifier-1",
        "code_challenge_method": "S256",
    }


def test_openrouter_exchange_refusal_raises_with_the_provider_words() -> None:
    def fake_http(
        url: str, headers: Mapping[str, str], body: "bytes | None"
    ) -> tuple[int, Any, str]:
        return 403, {"error": {"message": "Authorization code expired"}}, ""

    flow = make_openrouter_flow({}, http=fake_http)
    assert flow.pkce is not None
    with pytest.raises(RuntimeError, match="Authorization code expired"):
        flow.pkce.exchange("c", "v")


def test_openrouter_signin_form_carries_the_cli_checkbox_and_label_field() -> None:
    hub = ClaimHub((make_openrouter_flow({}),))
    _, body = hub.handle("GET", "/openrouter/", None)
    assert b"name=issue_cli" in body  # second-key target (ADR 0040 pairing)
    assert b"name=label" in body  # key_label prefill source


# ---------------------------------------------- ADR 0041 sign-in doors


class _FakeBrowser:
    """ReplayBrowserApi double: a queue of page texts, fill/click recorders."""

    def __init__(
        self,
        *,
        session: bool = False,
        texts: "list[str] | None" = None,
        fill_raises: bool = False,
    ) -> None:
        self.session = session
        self.texts = texts or [""]
        self.fill_raises = fill_raises
        self.gone: list[str] = []
        self.filled: list[tuple[str, str]] = []
        self.clicked: list[str] = []
        self.logins: list[tuple[str, str, str]] = []
        self.closed = False
        self._reads = 0

    def logged_in(self) -> bool:
        return self.session

    def login(self, user: str, password: str, code: str = "") -> None:
        self.logins.append((user, password, code))
        self.session = True

    def goto(self, url: str) -> None:
        self.gone.append(url)

    def page_text(self) -> str:
        index = min(self._reads, len(self.texts) - 1)
        self._reads += 1
        return self.texts[index]

    def click(self, selector: str, timeout_ms: int | None = None) -> None:
        self.clicked.append(selector)

    def fill(self, selector: str, value: str) -> None:
        if self.fill_raises:
            raise RuntimeError("no such input")
        self.filled.append((selector, value))

    def fetch_json(self, method, url, body=None):  # type: ignore[no-untyped-def]
        return 200, {}

    def describe_page(self) -> str:
        return "(fake page: headings=API Access, buttons=Save)"

    def close(self) -> None:
        self.closed = True


CONTABO_CARD = (
    "API Access\n"
    "Client ID: 6ba7b810-9dad-11d1-80b4-00c04fd430c8\n"
    "Client secret: abc0123456789def0123456789ABCDEF\n"
    "API User: ops@example.invalid\n"
)


def _contabo_door(
    browser: _FakeBrowser,
    panel: FakePanel,
    values: dict[str, str],
    env: dict[str, str] | None = None,
    logs: "list[str] | None" = None,
) -> ClaimOutcome:
    flow = make_contabo_flow(
        env or ENV_VALUES, panel=panel, browser_factory=lambda _log: browser
    )
    assert flow.browser is not None
    return _run_door(flow, values, logs)


def _run_door(
    flow: ProviderFlow, values: dict[str, str], logs: "list[str] | None"
) -> ClaimOutcome:
    """Run the door the way the hub worker does: a named refusal lands as a
    failed outcome, never a trace."""
    assert flow.browser is not None
    sink = logs if logs is not None else []
    try:
        return flow.browser.run(values, sink.append)
    except BrowserLaneError as exc:
        return ClaimOutcome(ok=False, error=str(exc))


def test_door_requires_a_login_or_a_session_or_a_link() -> None:
    browser = _FakeBrowser()  # no session, no credentials
    outcome = _contabo_door(browser, FakePanel(), {})
    assert not outcome.ok and "fill the login" in outcome.error
    assert browser.closed  # the refusal path still packs the browser away


def test_contabo_door_reads_the_card_and_writes_the_quartet() -> None:
    browser = _FakeBrowser(texts=[CONTABO_CARD])
    panel = FakePanel()
    logs: list[str] = []
    outcome = _contabo_door(
        browser,
        panel,
        {"login_user": "ops@example.invalid", "login_password": "panel-pw"},
        logs=logs,
    )
    assert outcome.ok, outcome.error
    assert browser.logins == [("ops@example.invalid", "panel-pw", "")]
    assert browser.gone[-1] == API_ACCESS_URL
    # the password FORM on the card got a fresh wizard-minted API password
    assert len(browser.filled) == 2 and all(
        value.startswith("dw-") for _, value in browser.filled
    )
    client_id, secret, user, password = panel.token_calls[0]
    assert client_id == "6ba7b810-9dad-11d1-80b4-00c04fd430c8"
    assert secret == "abc0123456789def0123456789ABCDEF"
    assert user == "ops@example.invalid" and password.startswith("dw-")
    assert outcome.env_updates == {
        "CONTABO_API_CLIENT_ID": client_id,
        "CONTABO_API_CLIENT_SECRET": secret,
        "CONTABO_API_USERNAME": user,
        "CONTABO_API_PASSWORD": password,
    }
    assert "FRESH API password" in str(outcome.receipts)  # the durable record says so
    assert any("fresh API password" in line for line in logs)  # and the lane saw it live
    # receipts are shapes, never the panel password
    assert "panel-pw" not in str(outcome.receipts)


def test_contabo_door_keeps_the_saved_password_when_the_form_is_absent() -> None:
    browser = _FakeBrowser(texts=[CONTABO_CARD], fill_raises=True)
    panel = FakePanel()
    outcome = _contabo_door(
        browser,
        panel,
        {"login_user": "ops@example.invalid", "login_password": "x"},
        env=ENV_VALUES,
    )
    assert outcome.ok, outcome.error
    assert panel.token_calls[0][3] == PASSWORD  # the env file's current one
    assert outcome.env_updates["CONTABO_API_PASSWORD"] == PASSWORD


def test_contabo_door_refuses_loudly_when_the_token_endpoint_disagrees() -> None:
    browser = _FakeBrowser(texts=[CONTABO_CARD])
    outcome = _contabo_door(
        browser,
        FakePanel(fail_token="invalid_client"),
        {"login_user": "ops@example.invalid", "login_password": "x"},
        env=ENV_VALUES,
    )
    assert not outcome.ok
    assert "invalid_client" in outcome.error and "token endpoint" in outcome.error


def test_contabo_door_names_the_card_when_it_yields_no_pair() -> None:
    browser = _FakeBrowser(texts=["Nothing here yet."])
    outcome = _contabo_door(
        browser,
        FakePanel(),
        {"login_user": "ops@example.invalid", "login_password": "x"},
        env=ENV_VALUES,
    )
    assert not outcome.ok
    assert "did not give up its client pair" in outcome.error
    assert "headings=API Access" in outcome.error  # the page's own words ride along


def _door_flow(run: Any) -> ProviderFlow:
    return ProviderFlow(
        slug="door",
        title="Door lane",
        blurb="b",
        fields=(),
        handler=lambda values: ClaimOutcome(ok=False, error="paste lane refused"),
        browser=BrowserFlow(
            fields=(FormField("login_user", "Login", "email"),),
            run=run,
            button="Log in to Door",
        ),
    )


def test_hub_door_runs_on_a_worker_thread_and_streams_progress() -> None:
    release = threading.Event()
    done = threading.Event()

    def slow_run(values: Mapping[str, str], log: Any) -> ClaimOutcome:
        log("opening the keys page")
        assert release.wait(5)
        return ClaimOutcome(ok=True, receipts=("landed",), env_updates={"K": "V"})

    progress: list[tuple[str, str]] = []
    hub = ClaimHub(
        (_door_flow(slow_run),),
        on_progress=lambda slug, line: progress.append((slug, line)),
    )
    status, body = hub.handle("POST", "/door/", "lane=browser", mount="https://x.invalid")
    assert status == 200 and b"http-equiv=refresh" in body
    assert hub.statuses()["door"] == "running"
    # a second click while the door works answers the SAME inflight page —
    # no second Chromium, no double claim
    assert b"http-equiv=refresh" in hub.handle("POST", "/door/", "lane=browser")[1]
    release.set()
    assert hub.wait("door", timeout=5)
    assert ("door", "opening the keys page") in progress
    assert hub.statuses()["door"] == "done"
    assert b"landed" in hub.handle("GET", "/door/", None)[1]
    del done


def test_hub_door_failure_is_a_named_banner_not_a_trace() -> None:
    def wall(values: Mapping[str, str], log: Any) -> ClaimOutcome:
        raise BrowserLaneError("Google bot-gated the replay")

    hub = ClaimHub((_door_flow(wall),))
    hub.handle("POST", "/door/", "lane=browser")

    def settled() -> bool:
        return hub.statuses()["door"] != "running"

    deadline = time.time() + 5
    while time.time() < deadline and not settled():
        time.sleep(0.02)
    assert settled()
    assert hub.statuses()["door"] == "failed"
    _, body = hub.handle("GET", "/door/", None)
    assert b"Google bot-gated the replay" in body


def test_hub_form_shows_the_door_button_and_its_fields() -> None:
    hub = ClaimHub((_door_flow(lambda v, log: ClaimOutcome(ok=True)),))
    _, body = hub.handle("GET", "/door/", None)
    assert b"name=lane value=browser" in body
    assert b"name=login_user" in body  # the door's own small login form
    assert b"Log in, and the wizard fetches the rest" in body
    # the live-page catch: a browser-only flow must STILL carry its manual
    # door as a clickable button — the fields above the <hr> had none
    assert b"name=lane value=manual" in body


def test_hub_manual_button_reaches_the_paste_handler() -> None:
    hub = ClaimHub((_door_flow(lambda v, log: ClaimOutcome(ok=True)),))
    _, body = hub.handle("POST", "/door/", "lane=manual&login_user=u@example.invalid")
    # the stub handler answers its own refusal — proof the manual button IS
    # the paste door (any lane the router doesn't claim reaches the handler)
    assert b"paste lane refused" in body
    assert hub.statuses()["door"] == "failed"


def test_nvidia_door_harvests_past_masked_rows_past_the_create_button() -> None:
    http = _http(200, {"object": "list", "data": []})
    browser = _FakeBrowser(
        session=True,
        texts=[
            "API Keys\nnvapi-abcDEF...XYZ123 (yesterday)\n",  # masked: cannot match
            "New API Key Generated\nnvapi-REALkeyabcdefghijklmnopqrstuvwxyz01\n",
        ],
    )
    flow = make_nvidia_flow({}, http=http, browser_factory=lambda _log: browser)
    outcome = _run_door(flow, {"login_user": "me@example.invalid", "login_password": "p"}, [])
    assert outcome.ok, outcome.error
    assert outcome.env_updates["LITELLM_NVIDIA_API_KEY"] == (
        "nvapi-REALkeyabcdefghijklmnopqrstuvwxyz01"
    )
    assert any("Add Key" in sel or "Generate" in sel for sel in browser.clicked)
    # the harvested key rode the SAME verification the paste lane uses
    assert http.seen and http.seen[0][1]["authorization"] == (
        "Bearer nvapi-REALkeyabcdefghijklmnopqrstuvwxyz01"
    )


def test_opencode_door_names_the_page_when_it_yields_no_key() -> None:
    http = _http(200, {"object": "list", "data": []})
    browser = _FakeBrowser(session=True, texts=["Settings\nno keys listed\n"])
    flow = make_opencode_flow({}, http=http, browser_factory=lambda _log: browser)
    outcome = _run_door(flow, {"login_user": "u@example.invalid", "login_password": "p"}, [])
    assert not outcome.ok
    assert "gave up no key" in outcome.error
    assert "headings=API Access" in outcome.error  # describe_page rode along


def test_the_driver_dump_is_trimmed_to_the_line_that_names_the_cause() -> None:
    # measured 12-18 first drive: a 4 kB argv dump hid the one-lib verdict
    dump = (
        "TargetClosedError: BrowserType.launch_persistent_context: ... closed\n"
        "Browser logs:\n<launching> /home/vscode/.cache/.../chrome-headless-shell ...\n"
        "  - [pid=536][err] .../chrome-headless-shell: error while loading shared "
        "libraries: libatk-1.0.so.0: cannot open shared object file: No such file "
        "or directory\n  - [pid=536] <kill>\n"
    )
    err = RuntimeError(dump)
    assert _wants_deps(err)
    message = _driver_error(err)
    assert "libatk-1.0.so.0" in message
    assert "<launching>" not in message and len(message) < 320


def test_the_deps_install_asks_for_sudo_off_root(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class _P:
        returncode, stdout, stderr = 0, "", ""

    def fake_run(cmd: "list[str]", **kwargs: object) -> _P:
        seen["cmd"] = cmd
        seen["timeout"] = kwargs["timeout"]
        return _P()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    logs: list[str] = []
    browser_module._install_deps(logs.append)
    assert seen["cmd"][:2] == ["sudo", "-n"]
    assert seen["cmd"][2:] == [
        sys.executable, "-m", "playwright", "install-deps", "chromium"
    ]


def test_the_botcheck_vocabulary_is_the_measured_one() -> None:
    # pinned from the 12-18 second drive at my.contabo.com: title "Just a
    # moment...", heading "Security check" — the wait extends on these words
    assert "just a moment" in browser_module._BOTCHECK_MARKERS
    assert "security check" in browser_module._BOTCHECK_MARKERS


def test_measured_oauth_and_two_step_origins_are_pinned() -> None:
    # drive-4 DOM probes (12-18): OpenCode's email door rides Google OAuth
    # (accounts.google.com identifier page), and NVIDIA's Sign In button
    # lands on ngc.nvidia.com (not org.) — both origins must be allowed or
    # the doors refuse as off-limits mid-flow; both password pages arrive
    # one submit later, so the submit selectors carry the real buttons.
    from dokploy_wizard.claim_gateway.providers import NVIDIA_SCRIPT, OPENCODE_SCRIPT

    assert "https://accounts.google.com" in OPENCODE_SCRIPT.origins
    assert "https://opencode.ai" in OPENCODE_SCRIPT.origins
    assert "https://ngc.nvidia.com" in NVIDIA_SCRIPT.origins
    assert "Continue" in NVIDIA_SCRIPT.submit_selector
    assert "Next" in OPENCODE_SCRIPT.submit_selector  # Google's identifier button


def test_consent_walls_are_DISMISS_not_advance() -> None:
    """Drive-5 lesson: click_any returns on the FIRST match, so a OneTrust
    button at the head of advance_selectors ate the one advance click every
    time the banner was up — the Sign In press never happened. Consent
    dismissal is a per-iteration action (dismiss_selectors); the advance
    list is navigation only."""
    from dokploy_wizard.claim_gateway.providers import NVIDIA_SCRIPT, OPENCODE_SCRIPT

    for script in (NVIDIA_SCRIPT, OPENCODE_SCRIPT):
        assert any("onetrust" in s for s in script.dismiss_selectors)
        assert all("onetrust" not in s and "Accept" not in s for s in script.advance_selectors)
    assert NVIDIA_SCRIPT.user_selector and NVIDIA_SCRIPT.advance_selectors
    assert OPENCODE_SCRIPT.advance_selectors


def test_the_driver_is_frame_aware_because_nvidia_step2_is_an_iframe() -> None:
    """Playwright page ops do not cross frames; NVIDIA's password step lives
    on login.nvgs.nvidia.com INSIDE an iframe. The lane's one selector
    resolver must therefore poll page + every child frame (and the origin
    list must name the SSO host)."""
    from dokploy_wizard.claim_gateway import browser as brw
    from dokploy_wizard.claim_gateway.providers import NVIDIA_SCRIPT

    assert hasattr(brw.ReplayBrowser, "_first_match")
    assert any("login.nvgs.nvidia.com" in o for o in NVIDIA_SCRIPT.origins)


def test_nvidia_submit_shapes_are_measured() -> None:
    """Drive 5 reached the NVIDIA account page: its password step submits
    on a button NAMED login (text 'Log In'), not a type=submit - the
    email-first loop needs every measured shape or it names a magic-link
    flow that does not exist."""
    from dokploy_wizard.claim_gateway.providers import NVIDIA_SCRIPT

    for shape in ("button[type=submit]", "Continue", "button[name=login]", "Log In"):
        assert shape in NVIDIA_SCRIPT.submit_selector


def test_measured_shells_get_an_advance_affordance() -> None:
    # drive-3 measurements (12-18): org.ngc renders a Sign In LINK around the
    # Okta form (which idents as #identifier); console.opencode gates its
    # email field behind a "Continue with email" BUTTON. The wait-data must
    # carry the click-through for both, or the doors stall on the shell.
    from dokploy_wizard.claim_gateway.providers import NVIDIA_SCRIPT, OPENCODE_SCRIPT

    assert NVIDIA_SCRIPT.advance_selectors and any(
        "Sign In" in s for s in NVIDIA_SCRIPT.advance_selectors
    )
    assert "#identifier" in NVIDIA_SCRIPT.user_selector  # Okta's field id
    assert any(
        "Continue with email" in s for s in OPENCODE_SCRIPT.advance_selectors
    )


def test_drive5_the_redirect_phrase_and_the_new_tab_are_not_refusals() -> None:
    """The local hybrid drive (12-18, ADR 0042) taught two one-line lessons.

    (1) Cloudflare's PASS is an interstitial too: "Verification successful.
    Waiting for <site> to respond" holds for seconds before the redirect —
    the botcheck patience set must include it or the drive refuses at the
    moment of success. (2) ngc's "Sign In / Sign Up" opens a NEW TAB: a
    driver that never adopts the popup waits on the landing wall forever,
    so _await_login_form follows the newest page once it has advanced."""
    from dokploy_wizard.claim_gateway import browser as b
    from dokploy_wizard.claim_gateway.browser import _BOTCHECK_MARKERS

    assert "verification successful" in _BOTCHECK_MARKERS
    assert "waiting for" in _BOTCHECK_MARKERS
    assert hasattr(b.ReplayBrowser, "_adopt_new_page")
    # the hybrid seat has no X: the doors add the ozone flag iff a Wayland
    # display exists AND DISPLAY does not (X11 lanes and CI unaffected)
    old_wl, old_x = os.environ.get("WAYLAND_DISPLAY"), os.environ.get("DISPLAY")
    try:
        os.environ["WAYLAND_DISPLAY"] = "wayland-1"
        os.environ.pop("DISPLAY", None)
        assert "--ozone-platform=wayland" in b._launch_args()
        os.environ["DISPLAY"] = ":1"
        assert "--ozone-platform=wayland" not in b._launch_args()
        os.environ.pop("WAYLAND_DISPLAY")
        assert "--ozone-platform=wayland" not in b._launch_args()
    finally:
        if old_wl is not None:
            os.environ["WAYLAND_DISPLAY"] = old_wl
        else:
            os.environ.pop("WAYLAND_DISPLAY", None)
        if old_x is not None:
            os.environ["DISPLAY"] = old_x


def test_drive6_the_cloud_ip_wall_holds_a_window_and_inert_is_not_a_deadlock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Box #5 (12-19 — first green hypr boot) drove all three doors at a
    CLOUD egress and moved two measurements into code.

    (1) Contabo no longer self-passes off a datacenter IP: it parks on the
    interactive checkbox, so the ADR 0041 rung-4 hand-off must be REAL —
    the driver HOLDS the wall page open (DW_DOOR_WALL_HOLD_S, default 240
    s) with the noVNC URL in the log line. A refusal that CLOSES the page
    makes "one human tick" a lie: there is nothing left to click, and the
    cf_clearance that the tick earns lands in this very profile only if
    this very page is still open.

    (2) NVIDIA's SSO marks the email field's subtree `inert` mid-hydration
    (the field is visible; every fill round answers "element is inert" —
    measured: 60 silent actionability retries then a raw call log). The
    driver strips the inherited attribute before acting, and a still-failed
    action is NAMED with the page's own words, never a call-log dump."""
    import inspect

    from dokploy_wizard.claim_gateway import browser as b

    wait_src = inspect.getsource(b.ReplayBrowser._await_login_form)
    assert "bot-check wall" in wait_src and "holding the page open" in wait_src
    assert "_wall_hold_s()" in wait_src and "_novnc_hint()" in inspect.getsource(
        b.ReplayBrowser._await_login_form
    )
    monkeypatch.delenv("DW_DOOR_WALL_HOLD_S", raising=False)
    assert b._wall_hold_s() == 240.0
    monkeypatch.setenv("DW_DOOR_WALL_HOLD_S", "not-a-number")
    assert b._wall_hold_s() == 240.0  # a broken knob does not disable the hold
    monkeypatch.setenv("DW_DOOR_WALL_HOLD_S", "0")
    assert b._wall_hold_s() == 0.0  # 0 is the opt-out
    monkeypatch.setenv("CODESPACE_NAME", "test-box")
    assert "test-box-6080.app.github.dev/vnc.html" in b._novnc_hint()
    monkeypatch.delenv("CODESPACE_NAME")
    assert b._novnc_hint() == ""
    # the inert strip rides BOTH action paths, and the failure names the page
    assert hasattr(b.ReplayBrowser, "_clear_inert")
    for action in ("fill", "click"):
        src = inspect.getsource(getattr(b.ReplayBrowser, action))
        assert "_clear_inert" in src and "describe_page()" in src
    inert_src = inspect.getsource(b.ReplayBrowser._clear_inert)
    assert "closest('[inert]')" in inert_src  # inherited: strip the ANCESTOR


def test_drive8_the_install_is_locked_not_looped(tmp_path: Path) -> None:
    """Box hypr-default-3 (12-19): the kiosk's one-time `playwright install
    chromium` and the three doors' launches boot together and share
    ~/.cache/ms-playwright — the one who execs mid-unzip gets ``spawn
    ETXTBSY`` and (then) all three doors refused with it. The kiosk absorbed
    the same race on its retry loop (that's why the screenshot showed a
    spinner where the doors showed refusals), so the fix is shared
    MUTUAL EXCLUSION, not more retries: one flock around install+first
    launch, plus ETXTBSY in the repair vocabulary as the backstop."""
    import fcntl
    import inspect
    import os

    from dokploy_wizard import browser_profile
    from dokploy_wizard.claim_gateway import browser as b

    saved_home = os.environ.get("HOME")
    os.environ["HOME"] = str(tmp_path)  # Path.home() follows $HOME on posix

    def _restore() -> None:
        if saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved_home

    try:
        # held lock: a fresh open-file-description sees it contested
        lock_file = tmp_path / ".dokploy-wizard" / "browser-install.lock"
        with browser_profile.install_lock(timeout_s=5.0):
            assert lock_file.exists()
            with open(lock_file, "a+") as probe:  # noqa: SIM115 — fresh fd
                started = time.monotonic()
                with pytest.raises(OSError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                assert time.monotonic() - started < 1.0  # NON-BLOCKING probe
        # released: re-acquiring is immediate
        started = time.monotonic()
        with browser_profile.install_lock(timeout_s=5.0):
            pass
        assert time.monotonic() - started < 1.0

        # wedged lock (a crashed sibling could not, but a hostile holder
        # can): a short timeout YIELDS UNLOCKED — the lock must never become
        # the outage the race wasn't
        with open(lock_file, "a+") as hog:
            fcntl.flock(hog, fcntl.LOCK_EX)
            started = time.monotonic()
            with browser_profile.install_lock(timeout_s=0.5):
                pass
            waited = time.monotonic() - started
            assert 0.4 < waited < 5.0  # waited its timeout, then proceeded
    finally:
        _restore()

    # unwritable home degrades to a no-op context, never a crash
    os.environ["HOME"] = "/nonexistent-home-dw"
    try:
        with browser_profile.install_lock(timeout_s=0.1):
            pass
    finally:
        _restore()

    # the door lane takes the lock around BOTH the launch and its repair,
    # and the kiosk's ensure_browser holds the same lock around its install
    init_src = inspect.getsource(b.ReplayBrowser.__init__)
    assert "browser_profile.install_lock()" in init_src
    kiosk = (
        Path(__file__).parents[2] / ".devcontainer" / "desktop" / "kiosk.py"
    ).read_text(encoding="utf-8")
    assert "browser_profile.install_lock()" in kiosk

    # the repair vocabulary knows the race: ETXTBSY means "a sibling is
    # mid-write" — wait it out (settle loop), never refuse on it
    assert b._wants_browser_install(RuntimeError("spawn ETXTBSY"))
    assert b._wants_browser_install(RuntimeError("BrowserType.launch: spawn ETXTBSY"))
    repair_src = inspect.getsource(b.ReplayBrowser._launch_after_repair)
    assert "settle" in repair_src and "sibling is still installing" in repair_src
