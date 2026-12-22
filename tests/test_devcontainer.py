from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_devcontainer_syncs_the_branch_with_the_dev_extra() -> None:
    # ADR 0040 built the Codespaces lane; ADR 0042 parked the desktop
    # experiments behind it. ADR 0043 rolled the lane back to its 12-18
    # shape: the python image hosts the installer and nothing else, so the
    # dependency sync rides the image's own python (no lifecycle bootstrap
    # — that machinery only existed because the bare ubuntu base carries no
    # python3). The full lane contract lives in tests/unit/test_devcontainer.py.
    text = (REPO_ROOT / ".devcontainer" / "devcontainer.json").read_text(encoding="utf-8")
    payload = json.loads(re.sub(r"^\s*//.*$", "", text, flags=re.MULTILINE))

    assert payload["image"] == "mcr.microsoft.com/devcontainers/python:3.12"
    sync = str(payload["updateContentCommand"])
    assert "uv>=0.5" in sync and "--extra dev" in sync  # the sync really happens
    # ADR 0043: the claim lane is paste + guidance, but Playwright still
    # ships — the Tailscale claim's console browser runs here.
    assert "--extra claim" in sync
    assert "uv.lock" not in json.dumps(payload)


def test_pyproject_declares_paramiko_for_devcontainer_sync() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert 'requires-python = ">=3.12"' in pyproject
    assert '"paramiko>=3.0"' in pyproject
