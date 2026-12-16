"""Render every TUI doc frame headlessly (ADR 0035).

No box is involved: the real screens run through Textual's own test harness
with synthetic data (example.com zones, TEST-NET addresses, a fake cf script
that speaks the device flow's stderr shape, and a fake remote lane that
prints progress plus an inspect-state snapshot). Any SVG rasterizer turns
the output into the committed PNGs — the studio's Playwright Chromium works.
Run from the repo root:

    uv run python3 screenshots/tui/render.py      # 12 SVGs -> /tmp
    rsvg-convert -w 1200 /tmp/tui-mode.svg -o screenshots/tui/tui-mode.png   # or any rasterizer

(The studio's Playwright Chromium rasterizer works too; the committed frames
were made with it.) The gallery generator ``tour_gallery.py`` enumerates a
fixed AREAS tuple, so ``tui/`` never leaks into TOUR.md; docs/tui.md embeds
the frames directly.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path
from typing import Any, cast

from textual.screen import Screen
from textual.widgets import Input, RichLog

from dokploy_wizard.networking.cf_bootstrap import MintedToken
from dokploy_wizard.tui import app as tui_app
from dokploy_wizard.tui.app import (
    CloudflareScreen,
    CollaboratorsScreen,
    IdentityScreen,
    ModeScreen,
    NetworkScreen,
    OpsScreen,
    PacksScreen,
    PairingScreen,
    ReviewScreen,
    RunScreen,
    TargetScreen,
    UninstallConfirmScreen,
    WizardApp,
)
from dokploy_wizard.tui.plan import Collaborator, InstallPlan, TailnetRow

OUT = Path(tempfile.gettempdir())

SNAPSHOT = {
    "stack_name": "example-com",
    "enabled_packs": ["coder", "gitea", "headscale", "seaweedfs"],
    "hostnames": {
        "casdoor": "auth.example.com",
        "coder": "coder.example.com",
        "filex": "files.example.com",
        "gitea": "git.example.com",
        "headscale": "head.example.com",
        "litellm": "llm.example.com",
        "seaweedfs": "s3.example.com",
    },
    "dokploy_url": "https://dokploy.example.com",
}


def _plan(**overrides: object) -> InstallPlan:
    plan = InstallPlan(
        root_domain="example.com",
        host="203.0.113.10",
        ssh_password="rootpw",
        cloudflare_token="",
        cloudflare_account_id="",
        dokploy_admin_password="",  # generated: review shows dw-<token>
        alert_email="ops@example.com",
        ai_default_api_key="sk-examplekey",
        contabo_client_id="ci",
        contabo_client_secret="cs",
        contabo_username="snapshots@example.com",
        contabo_password="cpw",
    )
    # ADR 0036: the network screen renders one block per tailnet row.
    rows = [
        TailnetRow(
            net_id="tailscale",
            mode="join",
            label="My tailnet",
            hostname="openmerge",
            auth_key="tskey-example",
        )
    ]
    if overrides.get("private_network") == "both":
        rows.append(TailnetRow(net_id="headscale", mode="hosted", label="Hosted tailnet"))
    plan.set_tailnets(rows)
    plan.packs = {"seaweedfs", "coder", "gitea"}
    plan.collaborators = [
        Collaborator(login="ana"),                    # rides the stack password
        Collaborator(login="bo-smith", password="pw"),
    ]
    plan.extra["SEAWEEDFS_ACCESS_KEY"] = "seaweed-fixed"
    plan.extra["SEAWEEDFS_SECRET_KEY"] = "seaweed-secret-fixed"
    for key, value in overrides.items():
        setattr(plan, key, value)
    return plan


def _fake_cf_script(directory: Path) -> Path:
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


def _install_fake_remote() -> None:
    """A remote lane that prints progress and answers inspect-state."""

    def fake_main(argv: list[str]) -> int:
        import sys

        if argv[0] == "inspect-state":
            print(json.dumps(SNAPSHOT))
            return 0
        stream = [
            "  [ 1/9] uploaded repo + env file",
            "  [ 2/9] host prereqs: docker, node, pinned cf cli (cached)",
            "  [ 3/9] dokploy bootstrap: service ready, admin seeded",
            "  [ 4/9] cloudflare: zone records adopted (grey A, wildcard, MX TXT)",
            "  [ 5/9] shared core: casdoor + postgres + litellm up",
            "  [ 6/9] headscale + tailscale lanes joined",
            "  [ 7/9] packs applied: coder, gitea, seaweedfs, filex",
            "  [ 8/9] identity roster: 2 collaborators seeded",
            "  [ 9/9] verification: 12 services healthy",
        ]
        for line in stream:
            print(line, file=sys.stderr, flush=True)
            time.sleep(0.03)
        return 0

    import dokploy_wizard.remote as remote_module

    setattr(remote_module, "main", fake_main)


async def _render() -> None:
    with tempfile.TemporaryDirectory() as raw:
        script = _fake_cf_script(Path(raw))
        box: list[PairingScreen] = []

        def fake_login(cli: object, root_domain: str) -> bool:
            del cli, root_domain
            box[0]._stream_device_run([str(script)], {}, 10.0)
            return True

        def fake_mint(cli: object, *, stack_name: str, root_domain: str) -> MintedToken:
            del cli, root_domain
            return MintedToken(
                token="cfut_fake",
                token_id="tok",
                account_id="acct",
                zone_id="zone",
                name=f"{stack_name}-wizard",
            )

        setattr(tui_app, "login_for_mint", fake_login)
        setattr(tui_app, "mint_zone_wizard_token", fake_mint)
        _install_fake_remote()

        plan = _plan()
        app = WizardApp(plan)
        async with app.run_test(size=(120, 68)) as pilot:

            def shoot(name: str) -> None:
                (OUT / f"tui-{name}.svg").write_text(app.export_screenshot(), encoding="utf-8")

            async def show(screen: Screen[Any]) -> None:
                app.push_screen(screen)
                await pilot.pause()

            await show(ModeScreen(_plan(mode="proof", strict_idempotency=True)))
            shoot("mode")
            app.pop_screen()

            await show(TargetScreen(plan))
            shoot("target")
            app.pop_screen()

            await show(IdentityScreen(plan))
            shoot("identity")
            app.pop_screen()

            await show(CloudflareScreen(plan))
            shoot("cloudflare")
            app.pop_screen()

            screen = PairingScreen(plan)
            box.append(screen)
            await show(screen)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:  # shoot while the poll is still open
                await pilot.pause(0.05)
                content = box[0].query_one("#pair-code").__dict__["_Static__content"]
                if "device/verify" in str(content):
                    break
            shoot("pairing")
            app.pop_screen()

            await show(NetworkScreen(_plan(private_network="both")))
            shoot("network")
            app.pop_screen()

            await show(PacksScreen(plan))
            shoot("packs")
            app.pop_screen()

            await show(CollaboratorsScreen(plan))
            shoot("collaborators")
            app.pop_screen()

            await show(OpsScreen(plan))
            shoot("ops")
            app.pop_screen()

            review_plan = _plan(
                dry_run=True, cloudflare_token="cfut_seed", cloudflare_account_id="acct"
            )
            await show(ReviewScreen(review_plan))
            shoot("review")
            app.pop_screen()

            confirm_plan = _plan(
                mode="uninstall",
                uninstall_mode="destroy",
                cloudflare_token="cfut_seed",
                cloudflare_account_id="acct",
            )
            confirm = UninstallConfirmScreen(confirm_plan)
            await show(confirm)
            # fill the three lines with the third wrong: the engine's own rule shows
            inputs = {w.id: w for w in confirm.query(Input)}
            inputs["confirm-line-0"].value = "I understand this is destructive"
            inputs["confirm-line-1"].value = "I want to destroy the data"
            inputs["confirm-line-2"].value = "yes"
            confirm.confirm()
            shoot("confirm")
            app.pop_screen()

            run_plan = _plan(cloudflare_token="cfut_seed", cloudflare_account_id="acct")
            await show(RunScreen(run_plan, Path(".install.env")))
            for _ in range(60):
                await pilot.pause(0.05)
                log = app.screen.query_one("#run-log")
                rendered = "\n".join(
                    strip.text for strip in cast("RichLog", log).lines
                )
                if "exit code 0" in rendered:
                    break
            shoot("run")
            app.pop_screen()

    names = sorted(OUT.glob("tui-*.svg"))
    print(f"wrote {len(names)} frames: {', '.join(n.name for n in names)}")


if __name__ == "__main__":
    asyncio.run(_render())
