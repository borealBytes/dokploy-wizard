# ADR 0039 (12-17 pass): the new web lanes — profiles dropdown, the in-page
# claim gateway mount under /gateway/, the Update checkbox, and the pairing
# observer's next-line code shape.

from __future__ import annotations

import json

import pytest

from dokploy_wizard.tui.cf_pairing import DeviceFlowObserver
from dokploy_wizard.webui.render import LANE_GATEWAY
from tests.unit.test_webui_server import _App, _page_fields, _token, server  # noqa: F401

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
