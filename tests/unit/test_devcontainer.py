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


def test_default_config_boots_the_installer_into_a_private_preview() -> None:
    cfg = _load(ROOT / ".devcontainer" / "devcontainer.json")
    assert cfg["image"] == IMAGE
    # the image ships Python 3.12 + pip + this user, and no codespace user —
    # a remoteUser naming a missing user is the recovery-mode bug itself
    assert cfg["remoteUser"] == "vscode"
    # gh codespace ssh/logs (and the operator's laptop SSH lane) need an
    # in-container sshd; the slim python image ships none (measured 12-18 —
    # gh answered "failed to start SSH server" and recommended this feature)
    features = cfg["features"]
    assert isinstance(features, dict)
    assert any("sshd" in name for name in features)
    assert cfg["forwardPorts"] == [8765]
    ports = cfg["portsAttributes"]
    assert isinstance(ports, dict)
    lane = ports["8765"]
    assert isinstance(lane, dict)
    # the security story: GitHub login is the gate (private port). The door
    # IS an auto-forward, and exactly one port carries it: the web editor
    # opens the forwarded URL as one browser tab per attach (12-18 final —
    # the earlier storm was multi-port opens plus clicked localhost links,
    # which a browser editor answers with ?ew=true editor windows).
    assert lane["visibility"] == "private"
    assert lane["onAutoForward"] == "openBrowser"
    post_start = str(cfg["postStartCommand"])
    # setsid: nohup alone dies with the lifecycle runner's process group
    # (measured 12-18 — GitHub's proxy answered 502 with the boot banner fine)
    assert "setsid nohup" in post_start
    # serve the synced venv directly: no uv re-resolution at container start
    assert ".venv/bin/python -m dokploy_wizard web" in post_start
    assert "--port 8765" in post_start
    assert "--bind 0.0.0.0" in post_start
    # the boot self-probe writes its verdict into the creation log
    assert "installer probe:" in post_start
    # and the boot banner echoes the FORWARDED app URL, not a localhost a
    # browser editor cannot open
    assert "GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN" in post_start
    # ADR 0040 addendum (2026-12-18): the probe WAITS, it does not flat-sleep
    # — a first boot self-provisions OpenCode before binding the port, and
    # "sleep 3; curl" printed a false 000 on exactly the healthy boots
    assert "for n in" in post_start and "sleep 3" not in post_start
    # the click-lane: the boot banner echoes the FORWARDED app URL — a
    # browser editor has no localhost, and a forwarded URL click opens the
    # app itself (measured 12-18; the old localhost echo opened an ?ew editor
    # window instead)
    assert "https://${CODESPACE_NAME}-8765." in post_start
    update = cfg["updateContentCommand"]
    # one boring string: compound maps are spec-legal but earn nothing, and
    # the Codespaces validator's moods are not worth testing
    assert isinstance(update, str)
    assert "python3 -m pip install --user" in update  # root-site is read-only for vscode
    assert "python3 -m uv sync --extra dev" in update  # module form: no ~/.local/bin PATH bet
    # ADR 0041: the claim sign-in doors DRIVE from the Codespace (that's where
    # the web installer and its hub run), so playwright joins the box deps;
    # the chromium binary itself self-installs on first door use, and the
    # system libs come from the build (measured 12-18 first drive: the slim
    # base launches nothing without libatk — the door self-repairs, but the
    # build lane should not make the human wait for an apt pass)
    assert "--extra claim" in update
    assert "install-deps chromium" in update
    assert "sudo -n" in update  # passwordless in codespaces images; self-repair covers the rest
    assert str(cfg["postAttachCommand"]).endswith("tools/codespace-attach.sh")


def test_kiosk_config_adds_the_desktop_lane() -> None:
    cfg = _load(ROOT / ".devcontainer" / "kiosk" / "devcontainer.json")
    assert cfg["image"] == IMAGE
    assert cfg["remoteUser"] == "vscode"
    features = cfg["features"]
    assert isinstance(features, dict)
    # same sshd lane as the default config (gh codespace ssh needs it)
    assert any("sshd" in name for name in features)
    desktop = next(opts for name, opts in features.items() if "desktop-lite" in name)
    assert isinstance(desktop, dict)
    # desktop-lite ships no browser (feature README) — postCreate apt-installs
    # one, and the noVNC password must be waived explicitly or the ADR's
    # "GitHub login is the password" claim is a lie (feature default: vscode)
    assert desktop.get("password") == "noPassword"
    assert "chromium" in str(cfg["postCreateCommand"])
    assert cfg["forwardPorts"] == [8765, 6080]
    ports = cfg["portsAttributes"]
    assert isinstance(ports, dict)
    attrs_8765 = ports["8765"]
    attrs_6080 = ports["6080"]
    assert isinstance(attrs_8765, dict) and isinstance(attrs_6080, dict)
    # the app is already on the kiosk screen; no tab storm from 8765 either.
    # noVNC keeps openBrowser — it IS the desktop's only door, and one tab
    # per attach is the price of a remote desktop.
    assert attrs_8765["onAutoForward"] == "silent"
    assert attrs_6080["onAutoForward"] == "openBrowser"
    post_start = str(cfg["postStartCommand"])
    assert "--kiosk" in post_start and "http://127.0.0.1:8765/" in post_start
    assert post_start.count("setsid nohup") == 2  # both daemons detach
    # chromium waits for the installer port (up to 120 s) instead of the old
    # flat sleep 6 — the boot may be mid-OpenCode-install first (ADR 0040
    # addendum, 2026-12-18), and an eager kiosk paints connection-refused
    assert "for n in" in post_start and "sleep 6" not in post_start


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
