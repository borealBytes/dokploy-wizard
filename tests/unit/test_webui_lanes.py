# ADR 0039 (12-17 pass): the new web lanes — profiles dropdown, the in-page
# claim gateway mount under /gateway/, the Update checkbox, and the pairing
# observer's next-line code shape.

from __future__ import annotations

import html
import json
import re
import time
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from dokploy_wizard.claim_gateway import providers as claim_providers
from dokploy_wizard.claim_gateway import service as claim_service
from dokploy_wizard.tui.cf_pairing import DeviceFlowObserver
from dokploy_wizard.tui.plan import InstallPlan
from dokploy_wizard.webui.render import LANE_GATEWAY
from tests.unit.test_claim_gateway import _FakeBrowser
from tests.unit.test_webui_server import (  # noqa: F401
    _App,
    _Client,
    _page_fields,
    _token,
    server,
)

# NOTE: `server` is the shared fixture (imported, not defined here).


# -- pairing observer (measured cf CLI shapes) ------------------------------------


def test_observer_reads_the_measured_next_line_code_shape() -> None:
    # cf CLI 1.0.0-beta.28 (measured 2026-12-17): bare URL line, prompt line
    # ending in "code:", code on the NEXT line. The first web pass missed the
    # code here and printed the link without it.
    seen: list[str] = []
    observer = DeviceFlowObserver(on_update=seen.append)
    for line in (
        "Attempting to login via OAuth Device Authorization Grant...",
        "To authorize cf, please visit:",
        "",
        "  https://dash.cloudflare.com/oauth2/device/verify",
        "",
        "and enter the code:",
        "  QKRT-MELB",
    ):
        observer.feed(line)
    assert observer.url == "https://dash.cloudflare.com/oauth2/device/verify"
    assert observer.code == "QKRT-MELB"
    assert seen  # the UI got its update callback


def test_observer_still_reads_the_inline_code_shape() -> None:
    observer = DeviceFlowObserver()
    observer.feed("https://dash.cloudflare.com/oauth2/device/verify code: ABC-123XYZ")
    assert observer.code == "ABC-123XYZ"


# -- profiles lane -----------------------------------------------------------------


def test_profiles_dropdown_offers_the_neighbourhood_configs(server: _App) -> None:
    app, client = server
    (app.plan.env_path.parent / ".install-previous.env").write_text(
        "ROOT_DOMAIN=previous.example\nVPS_HOST=203.0.113.7\n", encoding="utf-8"
    )
    _, page = client.get("/")
    assert ".install-previous.env" in page
    assert "New config (blank form)" in page
    assert 'value="load-profile"' in page and 'value="new-profile"' in page


def test_load_profile_switches_the_verb_to_update(server: _App) -> None:
    app, client = server
    other = app.plan.env_path.parent / ".install-other.env"
    other.write_text(
        "ROOT_DOMAIN=other.example\nVPS_HOST=203.0.113.99\n"
        "DOKPLOY_ADMIN_EMAIL=o@example.com\nPACKS=seaweedfs,filex,gitea,coder\n",
        encoding="utf-8",
    )
    _, page = client.get("/")
    status, _ = client.post(
        "/", _page_fields(_token(page), "load-profile", profile=".install-other.env")
    )
    assert status == 303
    assert app.plan.root_domain == "other.example"
    assert app.plan.host == "203.0.113.99"
    assert app.plan.mode == "modify"  # a loaded config means update
    assert app.plan.env_path == other
    _, page = client.get("/")
    # the simple view shows the checkbox ticked, not a bare radio
    assert 'name="update_mode" value="true" checked' in page


def test_new_profile_blanks_the_form_without_touching_disk(server: _App) -> None:
    app, client = server
    app.plan.env_path.write_text("ROOT_DOMAIN=gone.example\n", encoding="utf-8")
    _, page = client.get("/")
    status, _ = client.post(
        "/", _page_fields(_token(page), "new-profile", profile=".install-never.env")
    )
    assert status == 303
    assert app.plan.root_domain == ""
    assert app.plan.mode == "install"
    assert app.plan.env_path.read_text().startswith("ROOT_DOMAIN=gone.example")


# -- in-page claim gateway ----------------------------------------------------------


def test_gateway_overlay_mounts_every_provider(server: _App) -> None:
    app, client = server
    _, page = client.get("/")
    for slug in ("contabo", "openrouter", "nvidia", "opencode"):
        assert f'value="gateway-{slug}"' in page
    status, location = client.post(
        "/", _page_fields(_token(page), "gateway-openrouter")
    )
    assert status == 303
    _, page = client.get("/")
    assert 'id="gateway-dialog"' in page and 'src="/gateway/openrouter/"' in page
    status, body = client.get("/gateway/openrouter/")
    assert status == 200 and "OpenRouter API key" in body
    status, body = client.get("/gateway/")  # the hub's own index lane
    assert status == 200 and "/nvidia/" in body
    status, _ = client.get("/gateway/nosuch/")
    assert status == 404
    del app  # fixture keeps the server alive for the GETs


def test_gateway_submit_without_a_key_fails_offline_and_lands_in_the_lane(
    server: _App,
) -> None:
    app, client = server
    _, page = client.get("/")
    client.post("/", _page_fields(_token(page), "gateway-opencode"))
    status, body = client.post("/gateway/opencode/", {"api_key": ""})
    assert status == 200  # the hub answers the iframe with the form again
    assert "paste the" in body
    snapshot = app.log_snapshot(LANE_GATEWAY, 0)
    assert snapshot["state"] == "done"
    assert snapshot["rc"] == 1
    assert any("refused" in line for line in snapshot["lines"])
    # a refused outcome writes no keys: no provider key landed on the plan and
    # no env file was conjured (the seeded SEAWEEDFS_* mints are not gateway's)
    assert "LITELLM_OPENCODE_GO_API_KEY" not in app.plan.extra
    assert not app.plan.env_path.exists()


def test_gateway_mounted_signin_lands_the_key_through_the_callback(
    server: _App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 12-18 operator demand — \"taking care of the login and provisioning
    automatically\" — pinned end to end on the installer origin: signin POST
    -> authorize link with a callback URL on THIS mount -> provider redirect
    (query intact!) -> exchange -> write-back."""
    calls: list[tuple[str, dict[str, str]]] = []

    def fake_http(
        url: str, headers: Mapping[str, str], body: "bytes | None"
    ) -> "tuple[int, Any, str]":
        calls.append((url, json.loads(body) if body else {}))
        return 200, {"key": "sk-or-mounted"}, ""

    monkeypatch.setitem(
        claim_service.PROVIDER_FACTORIES,
        "openrouter",
        lambda env: claim_providers.make_openrouter_flow(env, http=fake_http),
    )
    app, client = server
    _, page = client.get("/")
    client.post("/", _page_fields(_token(page), "gateway-openrouter"))
    status, body = client.post(
        "/gateway/openrouter/", {"lane": "signin", "label": "dw-mount-test"}
    )
    assert status == 200 and "Sign in at the provider" in body
    match = re.search(r'href="([^"]+)"', html.unescape(body))
    assert match is not None
    qs = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(match.group(1)).query))
    assert qs["key_label"] == "dw-mount-test"
    assert qs["callback_url"].endswith("/gateway/openrouter/callback")
    # the provider bounces the browser back — a mount that drops the query
    # strand this request in the form page (the 12-18 bug this test pins)
    status, body = client.get(
        "/gateway/openrouter/callback?"
        + urllib.parse.urlencode({"code": "c-9", "state": qs["state"]})
    )
    assert status == 200 and "Received" in body
    assert calls[0][0] == claim_providers.OPENROUTER_EXCHANGE_URL
    assert calls[0][1]["code_challenge_method"] == "S256"
    assert app.plan.extra["LITELLM_OPENROUTER_API_KEY"] == "sk-or-mounted"
    env_text = app.plan.env_path.read_text(encoding="utf-8")
    assert "LITELLM_OPENROUTER_API_KEY=sk-or-mounted" in env_text
    snapshot = app.log_snapshot(LANE_GATEWAY, 0)
    assert snapshot["state"] == "done" and snapshot["rc"] == 0
    assert any("signed in" in line for line in snapshot["lines"])


def test_gateway_mounted_browser_door_signs_in_fetches_and_writes_back(
    server: _App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0041 pinned on the installer origin end to end: the browser door
    POST logs in through the fake browser, harvests the key off the fake
    keys page, verifies it at the (faked) provider endpoint, writes the env,
    and streams its progress into the gateway lane log — all while the hub
    status runs and the dialog rides the refresh page."""
    browser = _FakeBrowser(
        texts=["Console\nAPI keys\noc_sk_doorkey123\n"],
    )
    calls: list[tuple[str, dict[str, str]]] = []

    def fake_http(
        url: str, headers: Mapping[str, str], body: "bytes | None"
    ) -> "tuple[int, Any, str]":
        calls.append((url, dict(headers)))
        return 200, {"object": "list", "data": []}, ""

    monkeypatch.setitem(
        claim_service.PROVIDER_FACTORIES,
        "opencode",
        lambda env: claim_providers.make_opencode_flow(
            env, http=fake_http, browser_factory=lambda _log: browser
        ),
    )
    app, client = server
    _, page = client.get("/")
    client.post("/", _page_fields(_token(page), "gateway-opencode"))
    status, body = client.post(
        "/gateway/opencode/",
        {"lane": "browser", "login_user": "me@example.invalid", "login_password": "pwpw"},
    )
    assert status == 200 and "http-equiv=refresh" in body  # the in-flight page
    # the worker thread lands the outcome; the refresh page shows it
    deadline = time.time() + 5
    while time.time() < deadline:
        status, body = client.get("/gateway/opencode/")
        if "stored as" in body:
            break
        time.sleep(0.05)
    assert "stored as" in body
    assert browser.logins == [("me@example.invalid", "pwpw", "")]
    assert browser.closed
    # the harvested key rode the same verification the paste lane uses…
    assert calls[0][1]["authorization"] == "Bearer oc_sk_doorkey123"
    # …and the write-back is the ordinary claim write-back
    assert app.plan.extra["LITELLM_OPENCODE_GO_API_KEY"] == "oc_sk_doorkey123"
    env_text = app.plan.env_path.read_text(encoding="utf-8")
    assert "LITELLM_OPENCODE_GO_API_KEY=oc_sk_doorkey123" in env_text
    # progress lines rode the lane log
    snapshot = app.log_snapshot(LANE_GATEWAY, 0)
    assert snapshot["state"] == "done" and snapshot["rc"] == 0
    assert any("signing in" in line for line in snapshot["lines"])
    assert any("proving the harvested key" in line for line in snapshot["lines"])


# -- the Update checkbox ------------------------------------------------------------


def test_update_checkbox_drives_the_mode_and_advanced_toggles_view(server: _App) -> None:
    app, client = server
    _, page = client.get("/")
    token = _token(page)
    status, _ = client.post(
        "/",
        _page_fields(token, "collect", page_epoch="1", mode="install",
                     update_mode="true", advanced="true"),
    )
    assert status == 303
    assert app.plan.mode == "modify"
    assert app.plan.advanced is True
    _, page = client.get("/")
    assert '<body class="advanced">' in page  # advanced view revealed
    # the advanced radio naming a verb beyond the pair wins over the checkbox
    status, _ = client.post(
        "/",
        _page_fields(_token(page), "collect", page_epoch="1", mode="snapshot",
        update_mode="true"),
    )
    assert status == 303
    assert app.plan.mode == "snapshot"


def test_pair_lane_logs_the_consent_line_once_with_its_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the 12-17 pairing fix: one complete line (url + code), not one per stderr
    from dokploy_wizard.tui.cf_pairing import DeviceFlowObserver
    from dokploy_wizard.webui import server as srv

    class FakeProc:
        stderr = iter(
            [
                "Attempting to login via OAuth Device Authorization Grant...\n",
                "To authorize cf, please visit:\n",
                "\n",
                "  https://dash.cloudflare.com/oauth2/device/verify\n",
                "\n",
                "and enter the code:\n",
                "  QKRT-MELB\n",
            ]
        )

        def wait(self, timeout: float) -> int:
            return 0

        def kill(self) -> None:
            pass

    # getattr keeps mypy off the re-export question: server.py imports the
    # subprocess MODULE, and that module object is the patch target
    monkeypatch.setattr(getattr(srv, "subprocess"), "Popen", lambda *a, **k: FakeProc())
    lane = srv._Lane("device pairing")
    run = srv._make_device_run(lane, DeviceFlowObserver())
    assert run(["cf"], {}, 5) == ""
    consent = [line for line in lane.lines if "consent link" in line]
    assert len(consent) == 1
    assert "QKRT-MELB" in consent[0]


# -- gate recovery lane (ADR 0038/0039 2026-12-17 addendum) -----------------------


def test_keepalive_answers_json_for_the_gate_warm_timer(server: _App) -> None:
    # the page pings this while open; a protected quick tunnel may slide its
    # PIN session on any authenticated GET, so the ping keeps a live form alive
    app, client = server
    del app
    status, body = client.get("/api/keepalive")
    assert status == 200
    assert json.loads(body) == {"ok": True}


def test_page_carries_the_gate_recovery_script(server: _App) -> None:
    # the recovery is client-side JS (fetch-routed submits + sessionStorage
    # draft), so the contract assertable server-side is that the markers
    # ship in the same document as the form they guard
    app, client = server
    del app
    _, page = client.get("/")
    assert 'id="installer"' in page
    for marker in (
        "dw-draft",
        "dw-pending",
        "dw-repin",
        "dw-pinned",
        "/api/keepalive",
        "gateBounced",
        "retryPending",
        "openRePin",
        "showGateBar",
    ):
        assert marker in page
    assert "applyDraft" in page  # the reload re-POST + draft restore is wired
    # the claim pop-over is the ~90% screen, not a strip (12-17 operator ask)
    assert "height: 90vh" in page


def test_the_wizard_itself_never_answers_401(server: _App) -> None:
    # the bare 401 "Unauthorized" the operator hit came from the Cloudflare
    # gate, not us: our token gate answers 403. If a future lane starts
    # emitting 401 the fetch layer's bounce test must change with it.
    app, client = server
    del app
    status, _ = client.post("/", _page_fields("wrong-token", "collect"))
    assert status == 403  # not 401 — 401 is reserved for the gate's bounce
    status, _ = client.get("/no-such-path")
    assert status == 404


# -- ADR 0040: multipart parity, the bundle routes, the Codespace Host gate,
# and lane persistence across a paused container --------------------------------


def _browser_fields(token: str, action: str) -> dict[str, str]:
    """The field set a real page posts (page_epoch marker included)."""
    return {
        "token": token,
        "action": action,
        "page_epoch": "1",
        "mode": "install",
        "traffic_mode": "remote",
        "snapshot_verb": "status",
        "uninstall_mode": "retain",
        "private_network": "headscale",
        "row_count": "0",
        "root_domain": "multipart.example",
        "dokploy_admin_email": "admin@example.com",
        "advanced": "",
    }


def test_multipart_post_from_the_browser_lane_reaches_the_plan(server: _App) -> None:
    # regression pin (ADR 0040): fetch(FormData) is ALWAYS multipart, and
    # since 41a8fb4 every browser click fell through parse_qs and died on the
    # token gate with a 403 no urlencoded test client could reproduce
    app, client = server
    _, page = client.get("/")
    status, _ = client.post_multipart("/", _browser_fields(_token(page), "collect"))
    assert status == 303
    assert app.plan.root_domain == "multipart.example"
    status, _ = client.post_multipart("/", _browser_fields("wrong-token", "collect"))
    assert status == 403


def test_export_bundle_download_roundtrip(server: _App) -> None:
    import io
    import re

    import pyzipper  # type: ignore[import-untyped]

    from dokploy_wizard.core import bundle

    app, client = server
    (app.plan.env_path.parent / ".install-first.env").write_text(
        "ROOT_DOMAIN=first.example\n", encoding="utf-8"
    )
    _, page = client.get("/")
    status, _ = client.post_multipart(
        "/",
        {**_browser_fields(_token(page), "export-bundle"), "bundle_state": "true",
         "bundle_password": "hunter2"},
    )
    assert status == 303
    _, page = client.get("/")
    assert "wizard-bundle" in page and "AES-256" in page
    href = re.search(r'href="(/export\.zip\?token=[^"]+)"', page)
    assert href is not None
    status, blob = client.get_bytes(href.group(1))
    assert status == 200
    with pyzipper.AESZipFile(io.BytesIO(blob)) as zip_file:
        zip_file.setpassword(b"hunter2")
        names = set(zip_file.namelist())
        manifest = json.loads(zip_file.read(bundle.MANIFEST_NAME))
    assert ".install-first.env" in names
    assert manifest["format"] == "dokploy-wizard-bundle/1"
    wrong = href.group(1).split("?")[0] + "?token=nope"
    status, _ = client.get_bytes(wrong)
    assert status == 403


def test_export_requires_something_to_bundle(server: _App) -> None:
    app, client = server
    del app  # fresh tmp dir: no .install*.env exists yet
    _, page = client.get("/")
    status, _ = client.post_multipart(
        "/", {**_browser_fields(_token(page), "export-bundle"), "page_epoch": "1"}
    )
    assert status == 303
    _, page = client.get("/")
    assert "nothing to bundle" in page
    status, _ = client.get(f"/export.zip?token={_token(page)}")
    assert status == 404  # nothing in flight, and the 404 says so


def test_import_bundle_lands_beside_the_env_and_lights_the_dropdown(
    server: _App, tmp_path: Path
) -> None:
    from dokploy_wizard.core import bundle

    app, client = server
    source = tmp_path / "operator-home"
    source.mkdir()
    (source / ".install-imported.env").write_text(
        "ROOT_DOMAIN=imported.example\nVPS_HOST=203.0.113.55\n", encoding="utf-8"
    )
    (source / ".install-imported.ssh_ed25519").write_text("KEY\n", encoding="utf-8")
    state = source / ".dokploy-wizard-state"
    state.mkdir()
    (state / "image-pins.json").write_text('{"pins": {}}', encoding="utf-8")
    blob = bundle.pack(source / ".install-imported.env", include_state=True)

    _, page = client.get("/")
    status, _ = client.post_multipart(
        "/",
        _browser_fields(_token(page), "import-bundle"),
        files={"bundle_file": ("bundle.zip", blob, "application/zip")},
    )
    assert status == 303
    home = app.plan.env_path.parent
    assert (home / ".install-imported.env").is_file()
    assert (home / ".install-imported.ssh_ed25519").is_file()
    assert (app.plan.state_dir / "image-pins.json").is_file()
    _, page = client.get("/")
    assert ".install-imported.env" in page  # the dropdown lights up
    assert "imported 3 file(s) + state" in page


def test_import_wrong_password_answers_an_error_flash(server: _App, tmp_path: Path) -> None:
    from dokploy_wizard.core import bundle

    app, client = server
    del app
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / ".install.env").write_text(
        "ROOT_DOMAIN=x.example\n", encoding="utf-8"
    )
    blob = bundle.encrypt(
        bundle.pack(tmp_path / "src" / ".install.env", include_state=False), "right"
    )
    _, page = client.get("/")
    status, _ = client.post_multipart(
        "/",
        {**_browser_fields(_token(page), "import-bundle"), "bundle_password": "wrong"},
        files={"bundle_file": ("b.zip", blob, "application/zip")},
    )
    assert status == 303
    _, page = client.get("/")
    assert "encrypted" in page and "password" in page


def test_host_gate_admits_the_codespace_preview_and_allow_hosts(tmp_path: Path) -> None:
    from dokploy_wizard.webui.server import WebInstallerServer

    plan = InstallPlan(env_path=tmp_path / ".install.env")
    plan.state_dir = tmp_path / "state"
    app = WebInstallerServer(
        plan,
        port=0,
        codespace_name="calm-fork-a1b2c3",
        allow_hosts=["installer.example"],
    )
    port = app.start()
    try:
        client = _Client(f"http://127.0.0.1:{port}")
        for host, expected in (
            ("calm-fork-a1b2c3-8765.github.dev", 200),  # the shape GitHub routes today
            ("calm-fork-a1b2c3-8765.app.github.dev", 200),
            ("calm-fork-a1b2c3-9999.preview.app.github.dev", 200),
            ("calm-fork-a1b2c3-8765.githubpreview.dev", 200),
            ("installer.example", 200),
            ("evil-calm-fork-a1b2c3-8765.app.github.dev", 403),
            ("calm-fork-a1b2c3-8765.evil.github.dev", 403),
            ("calm-fork-a1b2c3.evil.example", 403),
            ("elsewhere.example", 403),
            ("127.0.0.1", 200),
        ):
            status, _ = client.get("/", host=host)
            assert status == expected, host
    finally:
        app.stop()


def test_lane_story_survives_restart_and_a_dead_run_comes_back_interrupted(
    tmp_path: Path,
) -> None:
    from dokploy_wizard.webui.server import WebInstallerServer

    def fresh() -> WebInstallerServer:
        plan = InstallPlan(env_path=tmp_path / ".install.env")
        plan.state_dir = tmp_path / "wizard-state"
        return WebInstallerServer(plan, port=0)

    first = fresh()
    port = first.start()
    client = _Client(f"http://127.0.0.1:{port}")
    _, page = client.get("/")
    status, _ = client.post(
        "/", _page_fields(_token(page), "gateway-contabo")
    )
    assert status == 303  # opens the overlay: gateway lane resets, logs, runs
    assert first._lanes[LANE_GATEWAY].state == "running"
    first.stop()  # container pause: the worker thread dies with the process

    second = fresh()
    second_port = second.start()  # start() rehydrates the story
    second_client = _Client(f"http://127.0.0.1:{second_port}")
    _, page = second_client.get("/")
    assert "interrupted" in page
    assert second._lanes[LANE_GATEWAY].state == "done"
    assert "waiting for the pop-up form" in page  # the old story is back
    # the open dialog restores too (view state, not a new claim)
    assert 'data-open="true"' in page
    snapshot = second.log_snapshot(LANE_GATEWAY, 0)
    assert snapshot["state"] == "done"
    second.stop()
    lines = (tmp_path / "wizard-state" / "webui" / "lanes" / "gateway.log").read_text(
        encoding="utf-8"
    )
    assert "waiting for the pop-up form" in lines


def test_lane_store_stays_quiet_on_a_broken_disk(tmp_path: Path) -> None:
    # a state dir that cannot be written must not take the page down
    from dokploy_wizard.webui.server import WebInstallerServer

    plan = InstallPlan(env_path=tmp_path / ".install.env")
    plan.state_dir = tmp_path / "state"
    (tmp_path / "state").write_text("not a directory", encoding="utf-8")
    app = WebInstallerServer(plan, port=0)
    port = app.start()
    try:
        client = _Client(f"http://127.0.0.1:{port}")
        _, page = client.get("/")
        status, _ = client.post("/", _page_fields(_token(page), "collect"))
        assert status == 303  # every lane call still answers
        assert app._store.broken
    finally:
        app.stop()
