# ADR 0035: the Textual shell driven headless (Pilot) — no terminal in CI.

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.screen import Screen  # noqa: E402
from textual.widgets import (  # noqa: E402
    Button,
    Checkbox,
    Input,
    RadioSet,
    RichLog,
    Select,
    Static,
)

from dokploy_wizard.state.env import parse_env_file  # noqa: E402
from dokploy_wizard.tui.app import WizardApp, masked_env_lines  # noqa: E402
from dokploy_wizard.tui.plan import InstallPlan  # noqa: E402


def test_masking_shows_shape_not_secrets() -> None:
    lines = masked_env_lines(
        {
            "ROOT_DOMAIN": "example.com",
            "DOKPLOY_ADMIN_PASSWORD": "sup3rsecret",
            "SEAWEEDFS_ACCESS_KEY": "seaweed-abc123",
            "CODER_COLLABORATOR_PASSWORD_BO": "",
            "PACKS": "coder",
        }
    )
    joined = "\n".join(lines)
    assert "ROOT_DOMAIN=example.com" in joined
    assert "sup3rsecret" not in joined
    assert "DOKPLOY_ADMIN_PASSWORD=<11 chars>" in joined
    assert "SEAWEEDFS_ACCESS_KEY=seaweed-<token>" in joined
    assert 'CODER_COLLABORATOR_PASSWORD_BO=""' in joined  # declared, stack password


def _fill(screen: Screen[Any], field: str, value: str) -> None:
    screen.query_one(f"#input-{field}", Input).value = value


def _screen_name(screen: Screen[Any]) -> str:
    return type(screen).__name__


def test_pilot_happy_path_writes_the_env_file(tmp_path: Path) -> None:
    async def drive() -> None:
        plan = InstallPlan(env_path=tmp_path / ".install.env")
        app = WizardApp(plan)
        # ADR 0036 made the network screen taller (one block per row); the
        # pilot window must fit the whole form so #next clicks hit the
        # button, not the footer bar (an operator scrolls the real thing).
        async with app.run_test(size=(120, 160)) as pilot:
            assert _screen_name(app.screen) == "ModeScreen"
            await pilot.click("#next")
            assert _screen_name(app.screen) == "TargetScreen"

            _fill(app.screen, "host", "203.0.113.10")
            _fill(app.screen, "ssh_password", "rootpw")
            await pilot.click("#next")
            assert _screen_name(app.screen) == "IdentityScreen"

            _fill(app.screen, "root_domain", "example.com")
            await pilot.click("#next")
            assert _screen_name(app.screen) == "CloudflareScreen"

            _fill(app.screen, "cloudflare_token", "cf-token")
            _fill(app.screen, "cloudflare_account_id", "acct-1")
            await pilot.click("#next")
            assert _screen_name(app.screen) == "NetworkScreen"

            await pilot.click("#next")  # headscale default
            assert _screen_name(app.screen) == "PacksScreen"

            app.screen.query_one("#pack-matrix", Checkbox).value = True
            await pilot.click("#next")
            assert _screen_name(app.screen) == "CollaboratorsScreen"

            _fill(app.screen, "collaborators", "ana")
            _fill(app.screen, "collaborator_password", "secretpw")
            await pilot.click("#add-collaborator")
            await pilot.click("#next")
            assert _screen_name(app.screen) == "OpsScreen"

            _fill(app.screen, "alert_email", "ops@example.com")
            await pilot.click("#next")
            assert _screen_name(app.screen) == "ReviewScreen"

            app.screen.query_one("#save", Button).scroll_visible(animate=False)
            await pilot.pause()
            await pilot.click("#save")
            await pilot.pause()

    asyncio.run(drive())

    written = parse_env_file(tmp_path / ".install.env")
    assert written.values["ROOT_DOMAIN"] == "example.com"
    assert written.values["TAILNETS"] == "headscale"  # ADR 0036 default answer
    assert written.values["PACKS"] == "coder,filex,gitea,matrix,seaweedfs"
    assert written.values["CODER_COLLABORATOR_PASSWORD_ANA"] == "secretpw"
    assert written.values["WIZARD_ALERT_EMAIL"] == "ops@example.com"
    assert (tmp_path / ".install.env").stat().st_mode & 0o777 == 0o600


def test_pilot_blocks_advance_with_visible_errors(tmp_path: Path) -> None:
    async def drive() -> None:
        plan = InstallPlan(env_path=tmp_path / ".install.env")
        app = WizardApp(plan)
        async with app.run_test(size=(120, 100)) as pilot:
            await pilot.click("#next")  # mode defaults are valid -> target
            await pilot.click("#next")  # host+password empty -> blocked, errors render
            errors = app.screen.query_one("#screen-errors", Static)
            assert "VPS_HOST" in str(_static_text(errors))
            assert _screen_name(app.screen) == "TargetScreen"  # stayed put

    asyncio.run(drive())


# -- cloudflare pairing (fake cf lane, no binary needed) --------------------------------


def _minted_token() -> object:
    from dokploy_wizard.networking.cf_bootstrap import MintedToken

    return MintedToken(
        token="cfut_minted", token_id="tok-1", account_id="acct-mint", zone_id="zone-mint",
        name="example-com-wizard",
    )


def _valid_plan(tmp_path: Path) -> InstallPlan:
    plan = InstallPlan(
        root_domain="example.com",
        host="203.0.113.10",
        ssh_password="rootpw",
        cloudflare_token="seed",
        cloudflare_account_id="seed-acct",
        dokploy_admin_password="pw-1",
        env_path=tmp_path / ".install.env",
    )
    plan.extra["SEAWEEDFS_ACCESS_KEY"] = "seaweed-fixed"
    plan.extra["SEAWEEDFS_SECRET_KEY"] = "seaweed-secret-fixed"
    return plan


def test_pairing_success_fills_the_plan_and_pops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dokploy_wizard.tui.app as tui_app

    calls: list[str] = []

    def fake_login_for_mint(cli: object, root_domain: str) -> bool:
        calls.append(f"login:{root_domain}")
        return True

    def fake_mint(cli: object, *, stack_name: str, root_domain: str) -> object:
        calls.append(f"mint:{stack_name}")
        return _minted_token()

    monkeypatch.setattr(tui_app, "login_for_mint", fake_login_for_mint)
    monkeypatch.setattr(tui_app, "mint_zone_wizard_token", fake_mint)

    async def drive() -> None:
        plan = _valid_plan(tmp_path)
        app = WizardApp(plan)
        async with app.run_test(size=(120, 100)) as pilot:
            from dokploy_wizard.tui.app import CloudflareScreen

            app.push_screen(CloudflareScreen(plan))
            await pilot.pause()
            await pilot.click("#pair")
            for _ in range(10):
                await pilot.pause(0.05)
                if isinstance(app.screen, CloudflareScreen) and calls:
                    break
            assert calls == ["login:example.com", "mint:example-com"]
            assert plan.cloudflare_token == "cfut_minted"
            assert plan.cloudflare_account_id == "acct-mint"
            assert plan.cloudflare_zone_id == "zone-mint"
            # the pasted-token inputs were re-seeded from the plan
            assert app.screen.query_one("#input-cloudflare_token", Input).value == "cfut_minted"

    asyncio.run(drive())


def test_pairing_failure_keeps_the_screen_with_the_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dokploy_wizard.tui.app as tui_app
    from dokploy_wizard.networking.cf_bootstrap import CfBootstrapError

    def boom(cli: object, root_domain: str) -> bool:
        raise CfBootstrapError("cf CLI request failed: 9107 insufficient scope")

    monkeypatch.setattr(tui_app, "login_for_mint", boom)

    async def drive() -> None:
        plan = _valid_plan(tmp_path)
        app = WizardApp(plan)
        async with app.run_test(size=(120, 100)) as pilot:
            from dokploy_wizard.tui.app import PairingScreen

            app.push_screen(PairingScreen(plan))
            for _ in range(10):
                await pilot.pause(0.05)
                status = app.screen.query_one("#pair-status", Static)
                if "9107" in str(_static_text(status)):
                    break
            assert "9107" in str(_static_text(app.screen.query_one("#pair-status", Static)))
            assert isinstance(app.screen, PairingScreen)  # stays put, retry stays possible
            await pilot.click("#cancel")
            await pilot.pause()

    asyncio.run(drive())


def _static_text(widget: Static) -> str:
    """Rendered source of a Static: the mangled attribute mypy won't let us name."""
    return str(widget.__dict__["_Static__content"])


def _log_text(log: RichLog) -> str:
    return "\n".join(strip.text for strip in log.lines)


async def _press_confirm(screen: Screen[Any], pilot: object) -> None:
    """Press the modal's Confirm deterministically.

    Pilot mouse routing on ModalScreen merges the repeat synthetic click
    (Textual#-known modal click-suppression); ``press()`` posts the same
    ``Button.Pressed`` the real click raises, without the mouse layer.
    """
    from textual.widgets import Button

    screen.query_one("#confirm", Button).press()
    await pilot.pause()  # type: ignore[attr-defined]
    for _ in range(8):
        await asyncio.sleep(0)


# -- uninstall typed confirmations ------------------------------------------------------


def _push_review(app: WizardApp, pilot: object) -> None:
    from dokploy_wizard.tui.app import ReviewScreen

    app.push_screen(ReviewScreen(app.plan))
    assert pilot is not None


def test_uninstall_run_gates_on_typed_confirmation(tmp_path: Path) -> None:
    plan = _valid_plan(tmp_path)
    plan.mode = "uninstall"

    async def drive() -> None:
        app = WizardApp(plan)
        async with app.run_test(size=(120, 100)) as pilot:
            from dokploy_wizard.tui.app import ReviewScreen, UninstallConfirmScreen

            app.push_screen(ReviewScreen(plan))
            await pilot.pause()
            await pilot.click("#run")
            assert isinstance(app.screen, UninstallConfirmScreen)

            # weak first, then the real line
            app.screen.query_one("#confirm-line-0", Input).value = "yes"
            await _press_confirm(app.screen, pilot)
            errors = app.screen.query_one("#confirm-errors", Static)
            assert "Weak confirmation" in str(_static_text(errors))
            assert not plan.uninstall_confirm_file_path().exists()

            app.screen.query_one("#confirm-line-0", Input).value = (
                "uninstall the stack and retain data for example-com"
            )
            await _press_confirm(app.screen, pilot)

    asyncio.run(drive())
    confirm = plan.uninstall_confirm_file_path()
    assert confirm.exists()
    assert confirm.stat().st_mode & 0o777 == 0o600
    assert "retain data" in confirm.read_text()


def test_destroy_confirmation_needs_three_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dokploy_wizard.remote as remote_module

    seen: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        seen.append(list(argv))
        return 0

    monkeypatch.setattr(remote_module, "main", fake_main)
    plan = _valid_plan(tmp_path)
    plan.mode = "uninstall"
    plan.uninstall_mode = "destroy"

    async def drive() -> None:
        app = WizardApp(plan)
        async with app.run_test(size=(120, 100)) as pilot:
            from dokploy_wizard.tui.app import ReviewScreen, UninstallConfirmScreen

            app.push_screen(ReviewScreen(plan))
            await pilot.pause()
            await pilot.click("#run")
            assert isinstance(app.screen, UninstallConfirmScreen)
            app.screen.query_one("#confirm-line-0", Input).value = (
                "I understand this is destructive"
            )
            await _press_confirm(app.screen, pilot)
            errors = app.screen.query_one("#confirm-errors", Static)
            assert "Every confirmation line must be typed" in str(_static_text(errors))
            app.screen.query_one("#confirm-line-1", Input).value = "destroy all data"
            app.screen.query_one("#confirm-line-2", Input).value = "wrack and ruin"
            await _press_confirm(app.screen, pilot)
            # full but wrong last line: the engine's own rule answers
            errors = app.screen.query_one("#confirm-errors", Static)
            assert "line 3" in str(_static_text(errors))  # loader's exact wording
            app.screen.query_one("#confirm-line-2", Input).value = (
                "destroy everything for example-com"
            )
            await _press_confirm(app.screen, pilot)
            rendered = ""
            for _ in range(10):
                await pilot.pause(0.05)
                rendered = _log_text(app.screen.query_one("#run-log", RichLog))
                if "exit code 0" in rendered:
                    break
            assert "exit code 0" in rendered  # confirmed -> Run executed the verb
        # the confirm file rode the real argv, at the exact path it was written to
        assert seen and seen[0][0] == "uninstall"
        assert seen[0][seen[0].index("--confirm-file") + 1] == str(
            plan.uninstall_confirm_path
        )

    asyncio.run(drive())


# -- RunScreen execution (fake engine entry points) -------------------------------------


def test_run_screen_executes_remote_via_remote_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dokploy_wizard.remote as remote_module

    seen: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        seen.append(list(argv))
        if argv[0] == "inspect-state":
            print(_SNAPSHOT_JSON)
            return 0
        print("uploading repo…")
        return 0

    monkeypatch.setattr(remote_module, "main", fake_main)

    async def drive() -> None:
        plan = _valid_plan(tmp_path)
        plan.mode = "modify"
        app = WizardApp(plan)
        async with app.run_test(size=(120, 100)) as pilot:
            from dokploy_wizard.tui.app import RunScreen

            app.push_screen(RunScreen(plan, plan.env_path))
            rendered = ""
            for _ in range(10):
                await pilot.pause(0.05)
                rendered = _log_text(app.screen.query_one("#run-log", RichLog))
                if "exit code 0" in rendered:
                    break
            assert "uploading repo…" in rendered
            assert "exit code 0" in rendered
            assert "rootpw" not in rendered  # argv preview masks the password
            assert app.screen.query_one("#back", Button).disabled is False
            assert "coder: https://coder.example.com" in rendered  # the results roster
            assert app.screen.query_one("#status", Button).disabled is False
        assert seen[0][0] == "modify"
        assert "--password" in seen[0]  # the real argv carries it unmasked
        assert seen[1][0] == "inspect-state"  # success leads into the status pass

    asyncio.run(drive())


def test_run_screen_executes_local_via_run_install_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dokploy_wizard.cli as cli_module

    seen: dict[str, object] = {}

    def fake_flow(**kwargs: object) -> dict[str, object]:
        seen.update(kwargs)
        return {"status": "completed"}

    monkeypatch.setattr(cli_module, "run_install_flow", fake_flow)
    monkeypatch.setattr(cli_module, "main", lambda argv: print(_SNAPSHOT_JSON) or 0)

    async def drive() -> None:
        plan = _valid_plan(tmp_path)
        plan.traffic_mode = "local"
        app = WizardApp(plan)
        async with app.run_test(size=(120, 100)) as pilot:
            from dokploy_wizard.tui.app import RunScreen

            app.push_screen(RunScreen(plan, plan.env_path))
            rendered = ""
            for _ in range(10):
                await pilot.pause(0.05)
                rendered = _log_text(app.screen.query_one("#run-log", RichLog))
                if "exit code 0" in rendered:
                    break
            assert '"status": "completed"' in rendered

    asyncio.run(drive())
    assert seen["dry_run"] is False
    assert seen["prompt_for_memory_shortfall"] is False


def test_device_stream_parses_url_and_code_from_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The regex pair is the whole contract with the cf CLI's human output."""

    import dokploy_wizard.tui.app as tui_app
    from dokploy_wizard.networking.cf_bootstrap import CfBootstrapError
    from dokploy_wizard.tui.app import PairingScreen

    script = tmp_path / "fakecf.sh"
    script.write_text(
        "#!/bin/sh\n"
        "echo 'To request access, visit: https://dash.cloudflare.com/oauth2/device/verify' >&2\n"
        "echo 'and enter the code: WDJB-XSGT-QKLM' >&2\n"
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o755)

    plan = _valid_plan(tmp_path)

    async def drive() -> None:
        app = WizardApp(plan)
        screen_box: list[PairingScreen] = []

        def fake_login(cli: object, root_domain: str) -> bool:
            screen = screen_box[0]
            screen._stream_device_run([str(script)], {}, 10.0)
            raise CfBootstrapError("stop-after-capture")

        monkeypatch.setattr(tui_app, "login_for_mint", fake_login)
        async with app.run_test(size=(120, 100)) as pilot:
            screen = PairingScreen(plan)
            screen_box.append(screen)
            app.push_screen(screen)
            for _ in range(10):
                await pilot.pause(0.05)
                content = str(_static_text(screen.query_one("#pair-code", Static)))
                if "device/verify" in content:
                    break
            content = str(_static_text(screen.query_one("#pair-code", Static)))
            assert "https://dash.cloudflare.com/oauth2/device/verify" in content
            assert "WDJB-XSGT-QKLM" in content
            assert str(screen.query_one("#reopen", Button).disabled) == "False"

    asyncio.run(drive())


# -- dry run + status pass --------------------------------------------------------------

import re  # noqa: E402

_SNAPSHOT_JSON = (
    '{"stack_name": "example-com", "enabled_packs": ["coder", "gitea", "headscale"],'
    ' "hostnames": {"coder": "coder.example.com", "gitea": "gitea.example.com"},'
    ' "dokploy_url": "https://dokploy.example.com"}'
)


def test_review_dry_run_writes_the_named_env_and_runs_nothing(tmp_path: Path) -> None:
    plan = _valid_plan(tmp_path)

    async def drive() -> None:
        app = WizardApp(plan)
        async with app.run_test(size=(120, 100)) as pilot:
            from dokploy_wizard.tui.app import ReviewScreen

            app.push_screen(ReviewScreen(plan))
            await pilot.pause()
            app.screen.query_one("#check-dry_run", Checkbox).value = True
            await pilot.pause()
            # press(), not pilot.click(): mouse dispatch onto a scrolled review
            # screen is what made the first take of this test flaky
            app.screen.query_one("#save", Button).press()  # Save honors the checkbox too
            await asyncio.sleep(0)
            await pilot.pause()
            after_save = list(tmp_path.glob("install-example.com-*-tui.env"))
            assert len(after_save) == 1  # the artifact lands on Save alone
            app.screen.query_one("#run", Button).press()
            await asyncio.sleep(0)
            await pilot.pause()
            assert isinstance(app.screen, ReviewScreen)  # no RunScreen for a dry run

    asyncio.run(drive())
    # the second write may carry a new stamp (second boundary) or reuse the name
    artifacts = list(tmp_path.glob("install-example.com-*-tui.env"))
    assert 1 <= len(artifacts) <= 2
    assert all(re.search(r"-\d{8}T\d{6}Z-", path.name) for path in artifacts)
    assert not (tmp_path / ".install.env").exists()


def test_status_pass_survives_a_stateless_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a teardown there is no state to inspect: the pass says so, politely."""
    import dokploy_wizard.remote as remote_module

    def fake_main(argv: list[str]) -> int:
        if argv[0] == "inspect-state":
            print("error: Cannot inspect before a successful install.", file=sys.stderr)
            return 1
        return 0

    monkeypatch.setattr(remote_module, "main", fake_main)

    async def drive() -> None:
        plan = _valid_plan(tmp_path)
        plan.mode = "modify"
        app = WizardApp(plan)
        async with app.run_test(size=(120, 100)) as pilot:
            from dokploy_wizard.tui.app import RunScreen

            app.push_screen(RunScreen(plan, plan.env_path))
            rendered = ""
            for _ in range(10):
                await pilot.pause(0.05)
                rendered = _log_text(app.screen.query_one("#run-log", RichLog))
                if "exit code 0" in rendered:
                    break
            assert "no persisted state to read" in rendered

    asyncio.run(drive())


def test_simple_view_gates_the_advanced_blocks(tmp_path: Path) -> None:
    async def drive() -> None:
        plan = InstallPlan(env_path=tmp_path / ".install.env")
        app = WizardApp(plan)
        async with app.run_test(size=(120, 160)) as pilot:
            blocks = list(app.screen.query(".adv"))
            assert blocks, "mode screen carries advanced blocks"
            assert not any(block.display for block in blocks)
            # the verb radio exists but rides a hidden block (hide, never remove)
            assert app.screen.query_one("#radio-mode", RadioSet) is not None

            await pilot.click("#check-advanced")
            assert all(block.display for block in app.screen.query(".adv"))

            await pilot.click("#check-update_mode")
            await pilot.click("#next")
            assert _screen_name(app.screen) == "TargetScreen"
            assert plan.mode == "modify"  # the checkbox drove the verb
            assert plan.advanced is True
            # the target screen honours the revealed view: the env path shows
            assert app.screen.query_one("#input-env_path", Input).display

    asyncio.run(drive())


def test_load_profile_button_switches_the_verb_to_update(tmp_path: Path) -> None:
    other = tmp_path / ".install-previous.env"
    other.write_text(
        "ROOT_DOMAIN=previous.example\nVPS_HOST=203.0.113.5\n"
        "DOKPLOY_ADMIN_EMAIL=p@example.com\n",
        encoding="utf-8",
    )

    async def drive() -> None:
        plan = InstallPlan(env_path=tmp_path / ".install.env")
        app = WizardApp(plan)
        async with app.run_test(size=(120, 160)) as pilot:
            prompts = [prompt for prompt, _value in _select_options(app.screen)]
            assert ".install-previous.env" in prompts  # the dropdown lists configs
            select = app.screen.query_one("#select-profile", Select)
            select.value = ".install-previous.env"
            await pilot.pause()
            await pilot.click("#load-profile")
            await pilot.pause()
            assert plan.root_domain == "previous.example"
            assert plan.mode == "modify"  # loading an old config = update
            await pilot.click("#next")
            assert _screen_name(app.screen) == "TargetScreen"
            await pilot.click("#back")
            assert _screen_name(app.screen) == "ModeScreen"
            select = app.screen.query_one("#select-profile", Select)
            select.value = "__new__"
            await pilot.pause()
            await pilot.click("#load-profile")
            await pilot.pause()
            # "New config" on a loaded config: blank form, fresh install verb
            assert plan.root_domain == ""
            assert plan.mode == "install"

    asyncio.run(drive())


def _select_options(screen: Screen[Any]) -> list[Any]:
    return list(screen.query_one("#select-profile", Select)._options)


def test_claim_modal_carries_the_walkthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0043 parity: the TUI's claim modal shows the SAME numbered
    guidance the web form embeds — a terminal-only operator never has to
    read the browser half to know where the key comes from."""
    from dokploy_wizard.claim_gateway.hub import ClaimHub, ClaimOutcome, FormField, ProviderFlow
    from dokploy_wizard.tui.app import GatewayClaimScreen

    async def drive() -> None:
        flow = ProviderFlow(
            slug="contabo",
            title="Contabo",
            blurb="paste four values",
            fields=(FormField("client_id", "Client ID"),),
            handler=lambda _v: ClaimOutcome(ok=True, receipts=("x",)),
        )
        hub = ClaimHub((flow,))
        hub.start()
        try:
            plan = InstallPlan(env_path=tmp_path / ".install.env")
            app = WizardApp(plan)
            async with app.run_test(size=(120, 160)) as pilot:
                app.push_screen(GatewayClaimScreen(plan, "contabo", hub))
                await pilot.pause()
                text = str(app.screen.query_one("#gateway-walk-text", Static).content)
                assert "Contabo: getting your four API values" in text
                assert any(line.startswith("1. ") for line in text.splitlines())
                # the panel URL is spelled out in full (no anchors in a terminal)
                assert "https://my.contabo.com/account/api_access" in text
                app.screen.query_one("#gateway-close", Button).press()
                await pilot.pause()
        finally:
            hub.stop()

    monkeypatch.setattr("webbrowser.open", lambda _url: True)
    asyncio.run(drive())
