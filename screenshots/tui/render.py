"""Render the TUI doc shots headlessly (ADR 0035).

No box is involved: the screens run through Textual's own test harness with
synthetic data (example.com, TEST-NET addresses), export SVG, and any SVG
rasterizer turns them into the committed PNGs — the studio's Playwright
Chromium works (`node …/svg2png.mjs /tmp/tui-*.svg`). Run from the repo root:

    uv run python3 screenshots/tui/render.py
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path

from textual.widgets import Static

from dokploy_wizard.networking.cf_bootstrap import MintedToken
from dokploy_wizard.tui import app as tui_app
from dokploy_wizard.tui.app import PairingScreen, ReviewScreen, WizardApp
from dokploy_wizard.tui.plan import Collaborator, InstallPlan

OUT = Path(tempfile.gettempdir())


def _plan() -> InstallPlan:
    plan = InstallPlan(
        root_domain="example.com",
        host="203.0.113.10",
        ssh_password="rootpw",
        cloudflare_token="cfut_seed",
        cloudflare_account_id="acct",
        dokploy_admin_password="",  # generated -> shown as dw-<token>
        alert_email="ops@example.com",
        contabo_client_id="ci",
        contabo_client_secret="cs",
        contabo_username="snapshots@example.com",
        contabo_password="cpw",
    )
    plan.packs = {"seaweedfs", "coder", "gitea", "headscale"}
    plan.collaborators = [Collaborator(login="ana"), Collaborator(login="bo", password="pw")]
    plan.extra["SEAWEEDFS_ACCESS_KEY"] = "seaweed-fixed"
    plan.extra["SEAWEEDFS_SECRET_KEY"] = "seaweed-secret-fixed"
    return plan


def _fake_device_script(directory: Path) -> Path:
    """Speaks the cf CLI's stderr shape (URL + code), then blocks like a poll."""
    script = directory / "fake-cf-device.sh"
    script.write_text(
        "#!/bin/sh\n"
        "echo 'To request access, visit: https://dash.cloudflare.com/oauth2/device/verify' >&2\n"
        "echo 'and enter the code: WDJB-XSGT-QKLM' >&2\n"
        "sleep 2\n"
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


async def _render() -> None:
    plan = _plan()
    with tempfile.TemporaryDirectory() as raw:
        script = _fake_device_script(Path(raw))
        box: list[PairingScreen] = []

        def fake_login(cli: object, root_domain: str) -> bool:
            box[0]._stream_device_run([str(script)], {}, 10.0)
            return True

        def fake_mint(cli: object, *, stack_name: str, root_domain: str) -> MintedToken:
            return MintedToken(
                token="cfut_fake",
                token_id="tok",
                account_id="acct",
                zone_id="zone",
                name=f"{stack_name}-wizard",
            )

        setattr(tui_app, "login_for_mint", fake_login)
        setattr(tui_app, "mint_zone_wizard_token", fake_mint)
        app = WizardApp(plan)
        async with app.run_test(size=(120, 68)) as pilot:
            app.push_screen(ReviewScreen(plan))
            await pilot.pause()
            (OUT / "tui-review.svg").write_text(app.export_screenshot(), encoding="utf-8")
            app.pop_screen()
            screen = PairingScreen(plan)
            box.append(screen)
            app.push_screen(screen)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:  # shot while the poll is still open
                await pilot.pause(0.05)
                content = box[0].query_one("#pair-code", Static).__dict__["_Static__content"]
                if "device/verify" in str(content):
                    break
            (OUT / "tui-pairing.svg").write_text(app.export_screenshot(), encoding="utf-8")
            if isinstance(app.screen, PairingScreen):
                app.pop_screen()
    print(f"wrote {OUT}/tui-review.svg and {OUT}/tui-pairing.svg")


if __name__ == "__main__":
    asyncio.run(_render())
