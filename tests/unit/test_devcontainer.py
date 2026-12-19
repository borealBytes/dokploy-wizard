# ADR 0040: the Codespaces lane's shape, pinned. The devcontainer.json files
# are configuration nobody imports at test time — without this file they can
# rot silently (a renamed script, a dropped flag) and the first fork to try
# the lane discovers it. So the contract is asserted here instead.
#
# The image and user pins below are NOT opinions: the first codespace drive
# (2026-12-17) died in "recovery mode: container error" because
# base:ubuntu-24.04 carries no python3 and no `codespace` user (measured in
# docker). Everything here reflects what the images actually ship.

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).parents[2]

IMAGE = "mcr.microsoft.com/devcontainers/python:3.12"


def _load(path: Path) -> dict[str, object]:
    # devcontainer.json is JSONC (line comments allowed); the lane's files
    # only use line comments, so a cheap stripper keeps the stdlib parse
    text = re.sub(r"^\s*//.*$", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE)
    loaded = json.loads(text)
    assert isinstance(loaded, dict)
    return loaded


def _attach_script() -> str:
    return (ROOT / "tools" / "codespace-attach.sh").read_text(encoding="utf-8")


def test_default_config_is_the_kiosk_with_the_passwordless_desktop() -> None:
    """12-18 inversion: the KIOSK is the default lane (ADR 0040 addendum) —
    Contabo's bot-check needs a display a human can look at, and the fast
    headless twin is parked. The default config therefore owes BOTH stories:
    the installer daemon AND the desktop that shows it."""
    cfg = _load(ROOT / ".devcontainer" / "devcontainer.json")
    assert cfg["image"] == IMAGE
    # the image ships Python 3.12 + pip + this user, and no codespace user —
    # a remoteUser naming a missing user is the recovery-mode bug itself
    assert cfg["remoteUser"] == "vscode"
    features = cfg["features"]
    assert isinstance(features, dict)
    # gh codespace ssh/logs need an in-container sshd (measured 12-18)
    assert any("sshd" in name for name in features)
    desktop = next(opts for name, opts in features.items() if "desktop-lite" in name)
    assert isinstance(desktop, dict)
    assert str(desktop.get("webPort")) == "6080"
    # the operator rule (12-18): noVNC is PASSWORDLESS because it is not the
    # gate — GitHub's private-port login is, and you must already be signed
    # in to this codespace to reach the tab at all. The feature's default
    # password (vscode) must be explicitly waived or the claim is a lie.
    assert desktop.get("password") == "noPassword"
    # desktop-lite ships no browser (feature README) — postCreate installs
    # the kiosk browser; the doors use Playwright's own, libs pre-installed
    assert "chromium" in str(cfg["postCreateCommand"])
    assert cfg["forwardPorts"] == [8765, 6080]
    ports = cfg["portsAttributes"]
    assert isinstance(ports, dict)
    lane = ports["8765"]
    assert isinstance(lane, dict)
    assert lane["visibility"] == "private"
    # the app is already fullscreen on the kiosk screen — 8765 stays silent;
    # noVNC is the ONE auto-opened tab (one tab per attach, the price of a
    # remote desktop, and the Contabo checkbox's hand-off point)
    assert lane["onAutoForward"] == "silent"
    novnc = ports["6080"]
    assert isinstance(novnc, dict) and novnc["visibility"] == "private"
    assert novnc["onAutoForward"] == "openBrowser"
    post_start = str(cfg["postStartCommand"])
    # setsid for BOTH daemons: nohup alone dies with the lifecycle runner's
    # process group (measured 12-18 — GitHub's proxy answered 502)
    assert post_start.count("setsid nohup") == 2
    # serve the synced venv directly: no uv re-resolution at container start
    assert ".venv/bin/python -m dokploy_wizard web" in post_start
    assert "--port 8765" in post_start
    assert "--bind 0.0.0.0" in post_start
    # the display export is load-bearing for the doors: headless-vs-headed
    # is decided by the WEB SERVER's environment (browser_profile.
    # has_display), and the lifecycle shell carries no DISPLAY — without
    # this the kiosk would drive its browsers invisibly
    assert "setsid nohup env DISPLAY=:1 .venv/bin/python" in post_start
    # the kiosk browser is the FULLSCREEN main page (the operator ask,
    # 12-18): chromium --kiosk at the installer, on the virtual display
    assert "--kiosk" in post_start and "http://127.0.0.1:8765/" in post_start
    # the launch is an UNBOUNDED waiter, not a capped loop: the inversion
    # box measured the cap dying mid-OpenCode-provision — chromium painted
    # a frozen connection-refused wall over the whole desktop (ADR 0040
    # same-day correction). The waiter polls every 5 s forever, then execs.
    assert "while ! curl" in post_start
    # the creation log still carries a probe line (capped, informational)
    assert "installer probe:" in post_start
    assert "for n in" in post_start and "sleep 3" not in post_start and "sleep 6" not in post_start
    # the banner echoes BOTH forwarded URLs — a browser editor has no
    # localhost, and the noVNC line is the desktop's second door
    assert "https://${CODESPACE_NAME}-8765." in post_start
    assert "https://${CODESPACE_NAME}-6080." in post_start
    update = cfg["updateContentCommand"]
    assert isinstance(update, str)
    assert "python3 -m pip install --user" in update  # root-site is read-only for vscode
    assert "python3 -m uv sync --extra dev" in update  # module form: no ~/.local/bin PATH bet
    # ADR 0041: the sign-in doors DRIVE from this box — playwright joins the
    # deps, the system libs come from the build (measured: the slim base
    # launches nothing without libatk; the door self-repair is the fallback)
    assert "--extra claim" in update
    assert "install-deps chromium" in update
    assert "sudo -n" in update
    assert str(cfg["postAttachCommand"]).endswith("tools/codespace-attach.sh")


def test_the_fast_headless_lane_is_parked_where_nothing_discovers_it() -> None:
    """The shelving must be REAL: Codespaces discovers .devcontainer/
    devcontainer.json and FIRST-LEVEL .devcontainer/<id>/devcontainer.json —
    so the parked twin lives two levels deep, where no picker lists it and
    no create builds it without an explicit --devcontainer-path."""
    parked = ROOT / ".devcontainer" / "parked" / "headless" / "devcontainer.json"
    cfg = _load(parked)
    # two levels below .devcontainer: below one-level discovery
    rel = parked.relative_to(ROOT / ".devcontainer")
    assert rel.parts == ("parked", "headless", "devcontainer.json")
    # and the old kiosk SIBLING is gone — otherwise its one-level folder
    # would reappear in the picker as a second (identical) default
    assert not (ROOT / ".devcontainer" / "kiosk").exists()
    assert cfg["image"] == IMAGE
    assert cfg["remoteUser"] == "vscode"
    update = str(cfg["updateContentCommand"])
    assert "--extra claim" in update and "install-deps chromium" in update
    # the fast lane's whole point, kept intact for the day it revives: the
    # app itself is the auto-opened tab, no desktop in between
    ports = cfg["portsAttributes"]
    assert isinstance(ports, dict)
    lane = ports["8765"]
    assert isinstance(lane, dict) and lane["onAutoForward"] == "openBrowser"
    assert cfg["forwardPorts"] == [8765]
    # the header owes the WHY and the revival recipe (parked ≠ deleted)
    header = parked.read_text(encoding="utf-8")[:1500]
    assert "PARKED" in header and "devcontainer.json" in header


def test_the_hybrid_lane_boots_the_wayland_hybrid_desktop() -> None:
    """ADR 0042: the Hyprland opt-in twin at .devcontainer/hypr (one level
    deep = discoverable by --devcontainer-path; NOT yet the default). Pins
    the shape the first boot can least afford to get wrong."""
    lane = ROOT / ".devcontainer" / "hypr" / "devcontainer.json"
    cfg = _load(lane)
    # Ubuntu 24.04 because the PPA (slug measured against Launchpad; noble
    # published; hyprland 0.57.2 = the hyprmasq pin) carries hyprland there,
    # and the bookworm-based python image carries nothing
    assert cfg["image"] == "mcr.microsoft.com/devcontainers/base:ubuntu-24.04"
    assert cfg["remoteUser"] == "vscode"
    post_create = str(cfg["postCreateCommand"])
    assert "ppa:cppiber/hyprland" in post_create  # the VERIFIED slug
    for pkg in ("hyprland", "wayvnc", "novnc", "websockify", "xwayland", "kmod",
                "dbus-x11", "seatd", "libgl1-mesa-dri"):
        assert pkg in post_create
    # vkms needs the module cap and the VM's module tree (see ADR 0042)
    run_args = cfg["runArgs"]
    assert isinstance(run_args, list)
    assert "--cap-add=SYS_MODULE" in run_args and "/lib/modules:/lib/modules:ro" in run_args
    # the device cgroup, not file perms, is what denies DRM opens (EPERM 666)
    assert "--device-cgroup-rule=c 226:* rwm" in run_args
    # the snap trap: Ubuntu's chromium deb cannot run in a container, so the
    # lane must NOT apt-install it — the kiosk uses the project's Playwright
    assert not re.search(r"apt-get install[^&]*\bchromium\b", post_create)
    assert "uv tool install hypruse" in post_create
    assert "--break-system-packages" in post_create  # noble's pip is marked
    assert cfg["forwardPorts"] == [8765, 6080]
    ports = cfg["portsAttributes"]
    assert isinstance(ports, dict)
    assert ports["6080"]["onAutoForward"] == "openBrowser"
    assert ports["8765"]["onAutoForward"] == "silent"
    assert "boot.sh" in str(cfg["postStartCommand"])
    assert str(cfg["postAttachCommand"]).endswith("tools/codespace-attach.sh")

    boot = (ROOT / ".devcontainer" / "hypr" / "desktop" / "boot.sh").read_text(
        encoding="utf-8"
    )
    # every daemon detaches (the process-group kill lesson, ADR 0040)
    assert boot.count("setsid nohup") >= 4
    # $USER is unset in non-login shells (first local boot died on it)
    assert 'RUNTIME_USER="$(id -un)"' in boot and "runtime-$USER" not in boot
    assert "Hyprland --config" in boot
    # software GL + explicit headless backend: no GPU, no /dev/dri in the
    # box or the container (local boot died in CBackend::create() otherwise)
    assert "LIBGL_ALWAYS_SOFTWARE=1" in boot and "GALLIUM_DRIVER=llvmpipe" in boot
    # libseat needs A seat service; containers have none (no logind). Measured:
    # seatd-launch as a plain user cannot bind /run/seatd.sock, so the daemon
    # runs via sudo (root) and the socket goes 666; the client joins by env.
    assert "sudo -n seatd -g video" in boot and "LIBSEAT_BACKEND=seatd" in boot
    assert 'chmod 666 /run/seatd.sock' in boot
    # a compositor that never publishes a socket must fail LOUD
    assert "wayland socket never appeared" in boot or "never published a wayland socket" in boot
    # the output name is READ from the compositor (HEADLESS-1 vs VKMS-1
    # was a TODO-MEASURE; no more guessing)
    assert "hyprctl monitors" in boot and 'wayvnc -r "$OUT"' in boot
    # vkms: the no-GPU DRM card the GBM allocator demands
    assert "modprobe vkms" in boot and "mknod \"/dev/dri/" in boot
    assert "--web=/usr/share/novnc" in boot
    # the unbounded kiosk waiter carries over (ADR 0040 correction)
    assert "while ! curl" in boot
    # the web daemon joins the seat — the doors' visibility depends on it
    assert "DISPLAY=" in boot and "-m dokploy_wizard web" in boot
    assert "hypruse" in boot  # the MCP registration for the box-side agent

    conf = (ROOT / ".devcontainer" / "hypr" / "desktop" / "hyprland.conf").read_text(
        encoding="utf-8"
    )
    assert "monitor = headless,1920x1080@60,auto,1" in conf
    assert "SUPER SHIFT, BACKSPACE, exit" in conf  # the panic bind
    # the seat handoff that lets postStart shells find the display
    assert "/tmp/hypr-xenv" in conf

    kiosk = (ROOT / ".devcontainer" / "hypr" / "desktop" / "kiosk.py").read_text(
        encoding="utf-8"
    )
    assert '"--kiosk"' in kiosk
    assert "launch_persistent_context" in kiosk  # the tick must survive restarts
    assert "kiosk-profile" in kiosk


def test_attach_script_is_pure_text_the_command_lane_was_the_window_storm() -> None:
    script = _attach_script()
    # regression pin for correction 3 (12-18): `code --command` on the web
    # client routes the command into a CLIENT WINDOW, and when none is ready
    # (first load, trust dialog) the router SPAWNS ONE — every call an extra
    # ?ew=true tab, and the layout change never lands (sidebar stayed open
    # through every attempt). The clean room is settings-only now. (The
    # ban is on EXECUTABLE lines; the header comment explains the history.)
    executable = "\n".join(
        line for line in script.splitlines() if not line.lstrip().startswith("#")
    )
    assert "code --command" not in executable
    assert "workbench.action" not in executable
    # the banner is still the documented second door, forwarded URL and all:
    # a browser editor has no localhost, so a clicked localhost link opens an
    # ?ew editor window, not the wizard (12-18 final)
    assert "app.github.dev" in script
    assert "CODESPACE_NAME" in script
    assert "Save" in script  # the write-your-own-terms promise
    # hidden, never locked: the script closes views, it never touches
    # activityBar.location or disables the workbench UI
    assert "activityBar.location" not in script


def test_web_verb_parses_the_codespace_flags() -> None:
    from dokploy_wizard.cli import build_parser

    args = build_parser().parse_args(
        ["web", "--env-file", ".install.env", "--bind", "0.0.0.0",
         "--allow-host", "installer.example", "--allow-host", "other.example"]
    )
    assert args.bind == "0.0.0.0"
    assert args.allow_host == ["installer.example", "other.example"]
    default = build_parser().parse_args(["web"])
    assert default.bind == "127.0.0.1"
    assert default.allow_host == []
