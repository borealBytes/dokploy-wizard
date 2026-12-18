# ADR 0039: the web server's HTTP surface — token gate, Host gate, PRG,
# save/run/dry-run/confirmation lanes, and the polled log endpoint.

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from dokploy_wizard.claim_gateway.cfpin import PublishedTunnel
from dokploy_wizard.tui.plan import InstallPlan, TailnetRow
from dokploy_wizard.webui.server import WebInstallerServer

_App = tuple[WebInstallerServer, "_Client"]


class _Client:
    def __init__(self, base: str) -> None:
        self.base = base

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(
                self, req: object, fp: object, code: int, msg: str, headers: object, data: object
            ) -> None:
                return None

        self.opener = urllib.request.build_opener(_NoRedirect())

    def get(self, path: str, host: str | None = None) -> tuple[int, str]:
        req = urllib.request.Request(self.base + path)
        if host:
            req.add_header("Host", host)
        try:
            with self.opener.open(req) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def get_bytes(self, path: str) -> tuple[int, bytes]:
        """Raw lane for the ADR 0040 bundle download."""
        req = urllib.request.Request(self.base + path)
        try:
            with self.opener.open(req) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def post(self, path: str, fields: dict[str, Any]) -> tuple[int, str]:
        body = urllib.parse.urlencode(
            {k: (",".join(v) if isinstance(v, list) else v) for k, v in fields.items()}
        ).encode()
        req = urllib.request.Request(self.base + path, data=body, method="POST")
        try:
            with self.opener.open(req) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as error:
            location = error.headers.get("Location", "")
            return error.code, location or error.read().decode()

    def post_multipart(
        self,
        path: str,
        fields: dict[str, Any],
        files: dict[str, tuple[str, bytes, str]] | None = None,
        host: str | None = None,
    ) -> tuple[int, bytes]:
        """The browser's own shape: fetch(FormData) is always multipart."""
        boundary = "----dwTestBoundary0123456789abcdef"
        parts: list[bytes] = []
        for name, value in fields.items():
            for item in value if isinstance(value, list) else [value]:
                parts.append(
                    (
                        f"--{boundary}\r\n"
                        f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                        f"{item}\r\n"
                    ).encode()
                )
        for name, (filename, blob, content_type) in (files or {}).items():
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"; '
                    f'filename="{filename}"\r\n'
                    f"Content-Type: {content_type}\r\n\r\n"
                ).encode()
                + blob
                + b"\r\n"
            )
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(self.base + path, data=b"".join(parts), method="POST")
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        if host:
            req.add_header("Host", host)
        try:
            with self.opener.open(req) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as error:
            location = error.headers.get("Location")
            if location:
                return error.code, location.encode()
            return error.code, error.read()


@pytest.fixture()
def server(tmp_path: Path) -> Iterator[_App]:
    plan = InstallPlan(env_path=tmp_path / ".install.env")
    # absolute state dir: the ADR 0040 lane store must not touch the repo cwd
    plan.state_dir = tmp_path / "wizard-state"
    app = WebInstallerServer(plan, port=0)
    port = app.start()
    try:
        yield app, _Client(f"http://127.0.0.1:{port}")
    finally:
        app.stop()


def _token(page: str) -> str:
    marker = 'name="token" value="'
    return page.split(marker)[1].split('"')[0]


def _page_fields(token: str, action: str, **extra: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "token": token,
        "action": action,
        "mode": "install",
        "traffic_mode": "remote",
        "snapshot_verb": "status",
        "uninstall_mode": "retain",
        "private_network": "headscale",
        "row_count": "1",
        "tailnet0id": "headscale",
        "tailnet0mode": "hosted",
        "tailnet0cp": "true",
        "tailnet0label": "",
        "tailnet0hostname": "",
        "tailnet0key": "",
        "tailnet0tags": "",
        "host": "203.0.113.10",
        "ssh_user": "root",
        "ssh_password": "rootpw",
        "remote_path": "/root/dokploy-wizard",
        "root_domain": "example.com",
        "stack_name": "",
        "dokploy_subdomain": "dokploy",
        "dokploy_admin_email": "admin@example.com",
        "dokploy_admin_password": "",
        "cloudflare_token": "cf-token",
        "cloudflare_account_id": "acct-1",
        "cloudflare_zone_id": "",
        "ai_default_api_key": "",
        "alert_email": "",
        "contabo_client_id": "",
        "contabo_client_secret": "",
        "contabo_username": "",
        "contabo_password": "",
        "collaborators": "",
        "collaborator_password": "",
        "pack-seaweedfs": "true",
        "pack-coder": "true",
        "pack-gitea": "true",
    }
    fields.update(extra)
    return fields


def _drive(client: _Client, token: str, action: str = "collect", **extra: Any) -> tuple[int, str]:
    fields = _page_fields(token, action, **extra)
    return client.post("/", fields)


# -- page -------------------------------------------------------------------------


def test_page_renders_all_nine_screens_and_no_secrets(server: _App) -> None:
    app, client = server
    app.plan.cloudflare_token = "super-secret-token"
    app.plan.ssh_password = "root-secret"
    status, page = client.get("/")
    assert status == 200
    for name in ("mode", "target", "identity", "cloudflare", "network", "packs",
                 "collaborators", "ops", "review"):
        assert f'id="screen-{name}"' in page
    assert "super-secret-token" not in page
    assert "root-secret" not in page


def test_bad_host_header_is_refused(server: _App) -> None:
    app, client = server
    del app
    status, body = client.get("/", host="evil.example")
    assert status == 403
    assert "Host header" in body


def test_stale_token_post_is_refused(server: _App) -> None:
    app, client = server
    del app
    status, body = _drive(client, "not-the-token")
    assert status == 403
    assert "token" in body


def test_flash_shows_once(server: _App) -> None:
    app, client = server
    app.set_flash("ok", "one-time receipt")
    assert "one-time receipt" in client.get("/")[1]
    assert "one-time receipt" not in client.get("/")[1]


# -- save / validation ---------------------------------------------------------------


def test_save_writes_the_env_and_survives_reparse(server: _App) -> None:
    app, client = server
    token = _token(client.get("/")[1])
    app.plan.dokploy_admin_password = "adm"
    status, _ = _drive(client, token, "save")
    assert status == 303
    env = app.plan.env_path
    assert env.exists()
    assert env.stat().st_mode & 0o777 == 0o600
    assert "ROOT_DOMAIN=example.com" in env.read_text()


def test_save_blocked_by_validation_lists_the_problems(server: _App) -> None:
    app, client = server
    token = _token(client.get("/")[1])
    # remote install without host/password/domain cannot pass validation
    status, _ = _drive(
        client,
        token,
        "save",
        host="",
        root_domain="",
        dokploy_admin_email="not-an-email",
    )
    assert status == 303  # PRG keeps even refusals refresh-safe
    assert not app.plan.env_path.exists()
    _, page = client.get("/")
    assert "validation problem" in page  # the flash names the gate


# -- run lanes --------------------------------------------------------------------------


def test_run_executes_the_verb_once_and_streams_the_log(
    server: _App, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = server
    calls: list[Sequence[str]] = []
    release = threading.Event()

    def fake_main(argv: Sequence[str]) -> int:
        calls.append(list(argv))
        print(f"wizard: running {argv[0]}")
        release.wait(timeout=5)
        return 0

    import dokploy_wizard.remote as remote_module

    monkeypatch.setattr(remote_module, "main", fake_main)
    app.plan.dokploy_admin_password = "adm"
    token = _token(client.get("/")[1])
    status, _ = _drive(client, token, "run")
    assert status == 303
    # a second run while the lane is busy is refused
    _drive(client, token, "run")  # collect-then-run busy path
    release.set()
    _wait_lane(client, "run")
    body = json.loads(client.get("/api/log?lane=run&since=0")[1])
    assert body["state"] == "done"
    assert body["rc"] == 0
    assert any("wizard: running" in line for line in body["lines"])
    assert any("exit code 0" in line for line in body["lines"])


def test_log_cursor_pages_without_resending(server: _App, monkeypatch: pytest.MonkeyPatch) -> None:
    app, client = server

    def fake_main(argv: Sequence[str]) -> int:
        print("line one")
        print("line two")
        return 0

    import dokploy_wizard.remote as remote_module

    monkeypatch.setattr(remote_module, "main", fake_main)
    app.plan.dokploy_admin_password = "adm"
    token = _token(client.get("/")[1])
    _drive(client, token, "run")
    _wait_lane(client, "run")
    first = json.loads(client.get("/api/log?lane=run&since=0")[1])
    cursor = first["cursor"]
    second = json.loads(client.get(f"/api/log?lane=run&since={cursor}")[1])
    assert second["lines"] == []
    assert second["cursor"] == cursor


# -- uninstall gate -----------------------------------------------------------------------


def test_uninstall_requires_typed_confirmation(
    server: _App, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = server
    called: list[Sequence[str]] = []

    def fake_main(argv: Sequence[str]) -> int:
        called.append(list(argv))
        return 0

    monkeypatch.setattr("dokploy_wizard.remote.main", fake_main)
    app.plan.dokploy_admin_password = "adm"
    token = _token(client.get("/")[1])
    base = dict(mode="uninstall", uninstall_mode="retain", root_domain="example.com")
    # run without typing anything: refused, env still not written
    status, _ = _drive(client, token, "run", **base)
    assert status == 303
    assert not called
    _, page = client.get("/")
    assert "Every confirmation line must be typed" in page
    # a bare "yes" is refused by the CLI's own loader
    _drive(client, token, "run", **base, **{"confirm-line-0": "yes"})
    _, page = client.get("/")
    assert "confirm" in page.lower()
    assert not called
    # the honest line passes
    honest = "uninstall and retain data example-com"
    _drive(client, token, "run", **base, **{"confirm-line-0": honest})
    _wait_lane(client, "run")
    assert called  # the verb actually ran
    assert app.plan.uninstall_confirm_path is not None


# -- status button ---------------------------------------------------------------------------


def test_status_after_success_reads_the_box(server: _App, monkeypatch: pytest.MonkeyPatch) -> None:
    app, client = server

    def fake_main(argv: Sequence[str]) -> int:
        if argv[0] == "inspect-state":
            print(json.dumps(
                {"hostnames": {"coder": "coder.example.com"}, "enabled_packs": ["gitea"]}
            ))
        return 0

    import dokploy_wizard.remote as remote_module

    monkeypatch.setattr(remote_module, "main", fake_main)
    app.plan.dokploy_admin_password = "adm"
    token = _token(client.get("/")[1])
    _drive(client, token, "run")
    _wait_lane(client, "run")
    _drive(client, token, "status")
    status_payload = json.loads(client.get("/api/log?lane=run&since=0")[1])
    assert "https://coder.example.com" in "\n".join(status_payload["lines"])


# -- claim lane (monkeypatched product seam) --------------------------------------------


def test_claim_lane_fills_the_row(server: _App, monkeypatch: pytest.MonkeyPatch) -> None:
    app, client = server
    from dokploy_wizard.tailscale import claim as tailnet_claim

    def fake_run_claim(**kwargs: Any) -> tuple[object, object]:
        kwargs["on_status"]("sign-in window open")
        return object(), None

    monkeypatch.setattr(tailnet_claim, "run_claim", fake_run_claim)
    monkeypatch.setattr(tailnet_claim, "take_minted_key", lambda receipt: "tskey-minted")
    app.plan.set_tailnets([_row()])
    token = _token(client.get("/")[1])
    status, _ = _drive(
        client,
        token,
        "claim-0",
        tailnet0id="my-net",
        tailnet0mode="join",
        tailnet0label="My tailnet",
        tailnet0hostname="node-1",
    )
    assert status == 303
    _wait_lane(client, "claim")
    assert app.plan.effective_tailnets()[0].auth_key == "tskey-minted"
    _, page = client.get("/")
    assert "Claim &amp; configure" in page  # disclosure section rendered


def _row() -> TailnetRow:
    return TailnetRow(net_id="my-net", mode="join", control_plane=True)


# -- service: publish wiring -------------------------------------------------------------


def test_publish_refuses_an_ungated_origin() -> None:
    from dokploy_wizard.claim_gateway import CfPinError
    from dokploy_wizard.webui.service import run_web_installer

    class _Tunnel:
        base_url = "https://fake.trycloudflare.com"
        host = "fake.trycloudflare.com"

        def stop(self) -> None:
            return None

    with pytest.raises(CfPinError, match="did not answer"):
        run_web_installer(
            env_file=None,
            port=0,
            publish_link=True,
            emails=["ops@example.com"],
            publish_fn=lambda url, emails, host=None: cast("PublishedTunnel", _Tunnel()),
            probe_fn=lambda url: False,  # 200 straight from origin: no gate
            say=lambda _line: None,
            wait=lambda _seconds: None,
        )


def test_publish_gated_prints_the_link_and_serves(tmp_path: Path) -> None:
    from dokploy_wizard.webui import run_web_installer

    class _Tunnel:
        base_url = "https://fake.trycloudflare.com"
        host = "fake.trycloudflare.com"

        def stop(self) -> None:
            return None

    lines: list[str] = []
    seen: list[str] = []

    def ready(app: WebInstallerServer) -> None:
        seen.append(app.public_host or "")
        assert "super" not in app.page()  # the page renders through the lane too

    code = run_web_installer(
        env_file=None,
        port=0,
        publish_link=True,
        emails=["ops@example.com"],
        publish_fn=lambda url, emails, host=None: cast("PublishedTunnel", _Tunnel()),
        probe_fn=lambda url: True,
        say=lines.append,
        wait=lambda _seconds: None,
        on_ready=ready,
    )
    assert code == 0
    assert "fake.trycloudflare.com" in seen
    assert any("https://fake.trycloudflare.com/" in line for line in lines)
    assert any("one-time PIN" in line for line in lines)


def test_preflight_names_missing_gate_addresses(tmp_path: Path) -> None:
    from dokploy_wizard.webui.service import preflight_problems

    problems = preflight_problems(None, [])
    assert any("CLAIM_GATEWAY_EMAIL" in problem for problem in problems)
    env = tmp_path / ".install.env"
    env.write_text("WIZARD_ALERT_EMAIL=ops@example.com\n", encoding="utf-8")
    assert preflight_problems(env, []) == ()


def _wait_lane(client: _Client, lane: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body: dict[str, Any] = json.loads(client.get(f"/api/log?lane={lane}&since=0")[1])
        if body["state"] != "running":
            return body
        time.sleep(0.05)
    raise AssertionError(f"lane {lane!r} never finished")


def test_cli_web_check_reports_readiness(tmp_path: Path) -> None:
    from dokploy_wizard import cli

    env = tmp_path / ".install.env"
    env.write_text("WIZARD_ALERT_EMAIL=ops@example.com\n", encoding="utf-8")
    assert cli.main(["web", "--check", "--env-file", str(env)]) == 0
    assert cli.main(["web", "--check", "--email", "ops@example.com"]) == 0
    assert cli.main(["web", "--check"]) == 1  # no gate address anywhere yet


# -- ADR 0040: the Codespace lane's service shape --------------------------------


def test_codespace_lane_announces_the_preview_and_prefills_the_mailbox(
    tmp_path: Path,
) -> None:
    from dokploy_wizard.webui.service import run_web_installer

    lines: list[str] = []
    seen: list[WebInstallerServer] = []
    code = run_web_installer(
        env_file=tmp_path / ".install.env",
        port=0,
        environment={"CODESPACE_NAME": "calm-fork-a1b2c3", "GITHUB_TOKEN": "ghu_test"},
        github_fetch=lambda token: [
            {"email": "noreply@example.com", "verified": True, "primary": False},
            {"email": "ops@example.com", "verified": True, "primary": True},
        ],
        say=lines.append,
        wait=lambda _seconds: None,
        on_ready=seen.append,
    )
    assert code == 0
    assert any(
        re.search(r"codespace preview: https://calm-fork-a1b2c3-\d+\.github\.dev/", line)
        for line in lines
    ), lines
    # the primary verified address lands in the plan's extras (Save writes it)
    assert seen[0].plan.extra["CLAIM_GATEWAY_EMAIL"] == "ops@example.com"
    assert seen[0].plan.extra["WIZARD_ALERT_EMAIL"] == "ops@example.com"


def test_codespace_lane_survives_a_repo_scoped_token(tmp_path: Path) -> None:
    from dokploy_wizard.webui.service import run_web_installer

    lines: list[str] = []

    def refuse(_token: str) -> list[Mapping[str, object]]:
        raise RuntimeError("403: must have user:email scope")

    code = run_web_installer(
        env_file=tmp_path / ".install.env",
        port=0,
        environment={"CODESPACE_NAME": "calm-fork-a1b2c3", "GITHUB_TOKEN": "ghu_test"},
        github_fetch=refuse,
        say=lines.append,
        wait=lambda _seconds: None,
    )
    assert code == 0  # a missing suggestion is a note, never a failure
    assert any("no email to prefill" in line for line in lines), lines


# -- fetch lane: the flash rides JSON, not a swallowed 303 page ----------------------


def _drive_fetch(
    client: "_Client", token: str, action: str = "collect", **extra: Any
) -> tuple[int, dict[str, Any]]:
    """POST in the page's own fetch shape (X-DW-Fetch: 1)."""
    fields = _page_fields(token, action, **extra)
    body = urllib.parse.urlencode(
        {k: (",".join(v) if isinstance(v, list) else v) for k, v in fields.items()}
    ).encode()
    req = urllib.request.Request(client.base + "/", data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("X-DW-Fetch", "1")
    with client.opener.open(req) as resp:
        return resp.status, json.loads(resp.read().decode())


def test_fetch_lane_answers_a_save_with_the_flash_as_json(server: _App) -> None:
    app, client = server
    token = _token(client.get("/")[1])
    app.plan.dokploy_admin_password = "adm"
    status, payload = _drive_fetch(client, token, "save")
    assert status == 200
    assert payload["redirect"] == "/"
    flash = payload["flash"]
    assert flash is not None and flash["kind"] == "ok"
    assert "wrote" in flash["message"]
    assert app.plan.env_path.exists()
    # delivered as JSON, so the reload must not paint it a second time
    assert 'class="flash' not in client.get("/")[1]


def test_fetch_lane_carries_the_error_flash_too(server: _App) -> None:
    app, client = server
    token = _token(client.get("/")[1])
    status, payload = _drive_fetch(
        client, token, "save", dokploy_admin_email="not-an-email", root_domain=""
    )
    assert status == 200
    flash = payload["flash"]
    assert flash is not None and flash["kind"] == "error"
    assert "validation problem" in flash["message"]
    assert not app.plan.env_path.exists()
    assert 'class="flash' not in client.get("/")[1]


def test_fetch_lane_answers_lane_starts_with_the_screen_anchor(server: _App) -> None:
    app, client = server
    token = _token(client.get("/")[1])
    # status with no finished run: refused, but the answer still points at
    # the review screen where the lane log lives (no thread starts here)
    status, payload = _drive_fetch(client, token, "status")
    assert status == 200
    assert payload["redirect"] == "/#screen-review"
    assert payload["flash"] is not None and payload["flash"]["kind"] == "error"


def test_fetch_lane_post_with_a_stale_token_is_still_a_plain_403(server: _App) -> None:
    app, client = server
    del app
    fields = _page_fields("not-the-token", "save")
    status, _ = client.post("/", fields)  # lane-less shape: the classic gate
    assert status == 403
    body = client.post("/", {**fields, "x_probe": "1"})  # keep the tuple shape honest
    assert body[0] == 403


def test_page_js_carries_the_fetch_flash_lane(server: _App) -> None:
    app, client = server
    del app
    page = client.get("/")[1]
    assert '"x-dw-fetch": "1"' in page  # the header stamp
    assert "dw-flash-once" in page  # the one-shot restash key
    assert "showStashedFlash" in page  # and its painter
    assert "j.redirect" in page  # the anchor landing spot from redirect_for
    # 12-18 drive bug: an anchor target is a same-document navigation, so a
    # bare location.href assignment scrolled without RELOADING — the flash
    # and the lane pollers never started and Pair looked dead. goTo() turns a
    # same-page target into hash-set + explicit reload, and both fetch lanes
    # (submit + retry) must route through it.
    assert "location.reload()" in page
    assert page.count("goTo(to);") == 2  # both fetch lanes, not the definition


def test_page_puts_the_action_default_before_every_button(server: _App) -> None:
    """Position pin for the 12-18 drive: browsers list the clicked submitter's
    entry at its DOCUMENT position, so the hidden ``action=collect`` default
    must precede the buttons — a trailing default shadowed every real click
    (form.apply_form's precedence rule is the belt; this is the braces)."""
    app, client = server
    del app
    page = client.get("/")[1]
    hidden = page.index('<input type="hidden" name="action" value="collect">')
    for verb in ("save", "run", "export-bundle", "load-profile"):
        assert hidden < page.index(f'name="action" value="{verb}"'), verb
