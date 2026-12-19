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

REPO = pathlib.Path(__file__).resolve().parents[2]  # .devcontainer/desktop/kiosk.py
PROFILE = pathlib.Path.home() / ".dokploy-wizard" / "kiosk-profile"
URL = "http://127.0.0.1:8765/"
ARGS = [
    # measured 12-18 (noVNC screenshot): --kiosk does NOT strip the tab
    # strip on the persistent-context window this build opens, but APP
    # MODE does — the installer opens as a chromeless app window, and
    # Hyprland's dwindle layout tiles it across the whole output anyway.
    f"--app={URL}",
    "--start-fullscreen",
    "--no-first-run",
    "--no-sandbox",
    "--disable-session-crashed-bubble",
    # the hybrid seat is Wayland-only (no Xwayland — ADR 0042): ozone
    # native, same choice the claim doors make on this box
    "--ozone-platform=wayland",
]


def ensure_browser() -> None:
    """Browser + system libs, the same two repairs the doors run (ADR 0041),
    under the SHARED install lock (drive 8, box hypr-default-3).

    Measured on the local hybrid: the binary self-install fired correctly
    but the launch then died 127 on libnspr4 — a kiosk with no LIBS repair
    is a black desktop. install-deps takes sudo -n (the daemon user may not
    be root); a denied sudo is a warning, not a death, exactly like the
    devcontainer's updateContent pass.

    The lock matters because the kiosk and the claim doors boot TOGETHER:
    whoever execs chromium while the other is still unzipping it gets
    ``spawn ETXTBSY``. Inside the lock the existence re-check is the dedupe
    — a kiosk that waited behind a door's install skips the download whole.
    """
    repo = pathlib.Path(__file__).resolve().parents[2]
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))  # launched as a script: cwd is not sys.path
    from playwright.sync_api import sync_playwright

    from dokploy_wizard import browser_profile

    with browser_profile.install_lock():
        need_browser = False
        with sync_playwright() as pw:
            try:
                need_browser = not pathlib.Path(pw.chromium.executable_path).exists()
            except Exception:  # noqa: BLE001 — any "not installed" shape
                need_browser = True
        if need_browser:
            print("kiosk: no chromium yet — installing the pinned browser…", flush=True)
            subprocess.run(  # noqa: S603 — repo venv, fixed argv
                [sys.executable, "-m", "playwright", "install", "chromium"],
                check=False,
            )
        print("kiosk: ensuring chromium system libraries…", flush=True)
        subprocess.run(  # noqa: S603
            ["sudo", "-n", sys.executable, "-m", "playwright", "install-deps", "chromium"],
            check=False,
        )


def main() -> int:
    ensure_browser()
    from playwright.sync_api import sync_playwright

    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        while True:
            try:
                ctx = pw.chromium.launch_persistent_context(
                    str(PROFILE), headless=False, args=ARGS
                )
            except Exception as exc:  # noqa: BLE001 — retry a black desktop
                print(f"kiosk: launch failed ({exc}); retrying in 10s", flush=True)
                time.sleep(10)
                continue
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
