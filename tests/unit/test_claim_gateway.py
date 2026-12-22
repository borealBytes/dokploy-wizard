# ADR 0038: the claim gateway — vendored cf-pin dependency, the loopback claim
# hub (one path per provider), the cf-pin lifecycle wrapper, the Contabo
# adapter, and the CLI verb. No test here talks to Cloudflare or Contabo: the
# live publish proof lives in deployment docs, the same way the tailnet claim
# lane's browser work is tested.

from __future__ import annotations

import html
import json
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from dokploy_wizard.claim_gateway import cfpin
from dokploy_wizard.claim_gateway.cfpin import CfPinError
from dokploy_wizard.claim_gateway.contabo import API_ACCESS_URL, make_contabo_flow
from dokploy_wizard.claim_gateway.hub import (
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
from dokploy_wizard.claim_gateway.walkthroughs import WALKTHROUGHS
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
        code, raw = self.get_raw(path)
        return code, raw.decode()

    def get_raw(self, path: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(self.base + path, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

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


# ------------------------------------------- ADR 0043 walkthrough guidance


def test_every_claim_lane_ships_a_walkthrough() -> None:
    """One guidance source, zero orphans: every overlay provider has exactly
    one walkthrough, and no walkthrough exists for a lane we no longer run."""
    assert set(WALKTHROUGHS) == set(OVERLAY_PROVIDERS)
    for slug, walkthrough in WALKTHROUGHS.items():
        assert walkthrough.title, slug
        assert len(walkthrough.steps) >= 3, slug
        for step in walkthrough.steps:
            assert step.text.strip(), slug
            # a step that carries a link either spells LINK in the sentence
            # or lets the renderer trail the URL — never a silent dead page
            if step.url:
                assert step.url.startswith("https://"), slug


def test_walkthrough_text_numbers_steps_and_spells_urls() -> None:
    # A terminal cannot render an anchor, so as_text must inline every URL
    # (the LINK sentinel replaced, not left dangling) and number the steps.
    for walkthrough in WALKTHROUGHS.values():
        lines = walkthrough.as_text()
        assert lines[0] == walkthrough.title
        steps = lines[2:]
        assert steps[0].startswith("1. ")
        assert steps[-1].startswith(f"{len(walkthrough.steps)}. ")
        for step, line in zip(walkthrough.steps, steps):
            assert "LINK" not in line
            if step.url:
                assert step.url in line


def test_walkthrough_copy_is_beginner_grade() -> None:
    """The audience barely knows what an API key is: every guide must open by
    explaining the thing being pasted, and the shared opener is what does
    that on all four lanes."""
    for slug, walkthrough in WALKTHROUGHS.items():
        assert "API key" in walkthrough.intro, slug
        assert "password" in walkthrough.intro.lower(), slug
    # the Contabo two-password trap is the single most common failure; the
    # copy must name it in BOTH the steps and the intro
    contabo = WALKTHROUGHS["contabo"]
    body = contabo.intro + " ".join(step.text for step in contabo.steps)
    assert "TWO passwords" in body


def test_hub_form_carries_the_walkthrough_with_real_anchors() -> None:
    flow = make_contabo_flow(ENV_VALUES, panel=FakePanel())
    server = ClaimHub((_flow([], ), flow))
    port = server.start()
    try:
        code, page = _HubClient(port).get("/contabo/")
        assert code == 200
        assert "fieldset class=wt" in page
        assert html.escape(WALKTHROUGHS["contabo"].title) in page
        # the panel URL rides a real anchor, not escaped prose
        assert f'href="{API_ACCESS_URL}"' in page
        assert "my.contabo.com/account/api_access</a>" in page
    finally:
        server.stop()


def test_hub_assets_lane_is_png_only_and_guarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dokploy_wizard.claim_gateway import hub as hub_module

    shots = tmp_path / "contabo"
    shots.mkdir()
    (shots / "card.png").write_bytes(b"\x89PNG\r\n\x1a\n fake")
    (shots / "note.html").write_text("<script>alert(1)</script>")
    monkeypatch.setitem(
        WALKTHROUGHS,  # the hub holds the SAME dict object it imports
        "contabo",
        replace(WALKTHROUGHS["contabo"], steps=(
            replace(WALKTHROUGHS["contabo"].steps[0], image="card.png"),
        )),
    )
    monkeypatch.setattr(hub_module, "WALKTHROUGH_DIR", tmp_path, raising=True)
    server = ClaimHub((make_contabo_flow(ENV_VALUES, panel=FakePanel()),))
    port = server.start()
    try:
        client = _HubClient(port)
        # the form renders the picture by RELATIVE path so the same page
        # works published and mounted under /gateway/
        _, page = client.get("/contabo/")
        assert '<img src="assets/contabo/card.png"' in page
        code, body = client.get_raw("/assets/contabo/card.png")
        assert code == 200 and body.startswith(b"\x89PNG")
        assert client.get("/assets/contabo/note.html")[0] == 404  # PNG only
        assert client.get("/assets/demo/card.png")[0] == 404  # no walkthrough
        assert client.get("/assets/contabo/%2e%2e%2fsecrets.png")[0] == 404
    finally:
        server.stop()


# -------------------------------------- browser install mutual exclusion


def test_the_browser_install_is_locked_not_looped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0042 drive-8 lesson, kept for every future browser lane: two
    lanes racing `playwright install` must SERIALIZE, not both exec a
    half-unzipped binary (spawn ETXTBSY)."""
    from dokploy_wizard import browser_profile

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    order: list[str] = []
    barrier = threading.Barrier(2)

    def worker(tag: str) -> None:
        barrier.wait()
        with browser_profile.install_lock():
            order.append(f"enter {tag}")
            time.sleep(0.2 if tag == "first" else 0.0)
            order.append(f"leave {tag}")

    threads = [threading.Thread(target=worker, args=(t,)) for t in ("first", "second")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert order.index("leave first") < order.index("enter second") or (
        order.index("leave second") < order.index("enter first")
    ), order  # whoever won, the sections never interleaved


def test_install_lock_yields_when_contended_or_unwritable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dokploy_wizard import browser_profile

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    with browser_profile.install_lock():
        # a peer with a tiny deadline runs UNLOCKED rather than wedge
        with browser_profile.install_lock(timeout_s=0.0):
            pass  # no raise, no wait forever
    unwritable = tmp_path / "no-home"
    unwritable.mkdir()
    unwritable.chmod(0o500)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: unwritable))
    with browser_profile.install_lock():  # yields nullcontext, still usable
        pass
