# ADR 0040: the Codespaces lane's shape, pinned. The devcontainer.json files
# are configuration nobody imports at test time — without this file they can
# rot silently (a renamed script, a dropped flag) and the first fork to try
# the lane discovers it. So the contract is asserted here instead.

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).parents[2]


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
    assert cfg["image"] == "mcr.microsoft.com/devcontainers/base:ubuntu-24.04"
    assert cfg["forwardPorts"] == [8765]
    ports = cfg["portsAttributes"]
    assert isinstance(ports, dict)
    lane = ports["8765"]
    assert isinstance(lane, dict)
    # the security story: GitHub login is the gate (private port), and the
    # installer tab opens itself — no PIN, no tunnel, no #1752 bounce
    assert lane["visibility"] == "private"
    assert lane["onAutoForward"] == "openPreview"
    post_start = str(cfg["postStartCommand"])
    assert "dokploy_wizard web" in post_start
    assert "--port 8765" in post_start
    assert "--bind 0.0.0.0" in post_start
    update = cfg["updateContentCommand"]
    assert isinstance(update, dict)
    assert "uv" in json.dumps(update)
    assert "uv sync" in str(update.get("sync"))
    assert str(cfg["postAttachCommand"]).endswith("tools/codespace-attach.sh")


def test_kiosk_config_adds_the_desktop_lane() -> None:
    cfg = _load(ROOT / ".devcontainer" / "kiosk" / "devcontainer.json")
    features = cfg["features"]
    assert isinstance(features, dict)
    assert any("desktop-lite" in name for name in features)
    assert cfg["forwardPorts"] == [8765, 6080]
    post_start = str(cfg["postStartCommand"])
    assert "--kiosk" in post_start and "http://127.0.0.1:8765/" in post_start


def test_attach_script_builds_the_clean_room_on_every_start() -> None:
    script = _attach_script()
    for command in (
        "workbench.action.closeSidebar",
        "workbench.action.closePanel",
        "workbench.action.closeAuxiliaryBar",
    ):
        assert command in script, command
    assert "simpleBrowser.show" in script  # the preview fallback lane
    assert "CODESPACE_NAME" in script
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
