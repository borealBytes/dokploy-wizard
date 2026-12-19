"""ADR 0042 — the hybrid-lane kiosk browser.

Ubuntu ships ``chromium`` as a snap stub that cannot run inside a container,
so the kiosk rides the SAME browser the doors drive: Playwright's pinned
build. The profile lives under the wizard's home dir so a human tick (the
Contabo bot-check, rung 4) persists to every later headless door pass — the
same continuity the doors' own profiles give the browser lanes.

Runs under the boot script's seat (DISPLAY/XAUTHORITY from Hyprland's
Xwayland child). The launch is an unbounded waiter upstream (boot.sh); once
in, a closed browser is retried — a kiosk with no retry is how the 12-18
first boot froze a wall over the desktop.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import time

REPO = pathlib.Path(__file__).resolve().parents[3]
PROFILE = pathlib.Path.home() / ".dokploy-wizard" / "kiosk-profile"
URL = "http://127.0.0.1:8765/"
ARGS = [
    "--kiosk",
    "--no-first-run",
    "--no-sandbox",
    "--disable-session-crashed-bubble",
]


def ensure_browser() -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        try:
            pw.chromium.executable_path
            return
        except Exception:  # noqa: BLE001 — any "not installed" shape
            pass
    print("kiosk: no chromium yet — installing the pinned browser…", flush=True)
    subprocess.run(  # noqa: S603 — repo venv, fixed argv
        [sys.executable, "-m", "playwright", "install", "chromium"],
        check=False,
    )


def main() -> int:
    ensure_browser()
    from playwright.sync_api import sync_playwright

    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        while True:
            ctx = pw.chromium.launch_persistent_context(
                str(PROFILE), headless=False, args=ARGS
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            while True:
                try:
                    page.goto(URL, timeout=30000)
                    break
                except Exception:  # noqa: BLE001 — the app is still booting
                    time.sleep(5)
            print("kiosk: installer painted", flush=True)
            try:
                while page.evaluate("1") == 1:
                    time.sleep(5)
            except Exception:  # noqa: BLE001 — window closed/crashed: relaunch
                pass
            try:
                ctx.close()
            except Exception:  # noqa: BLE001 — already gone
                pass
            time.sleep(2)


if __name__ == "__main__":
    raise SystemExit(main())
