from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_devcontainer_syncs_the_branch_with_the_dev_extra() -> None:
    # ADR 0040 replaced the two-line stub (python:3.12 image + postCreateCommand)
    # with the Codespaces lane; the ubuntu-24.04 base ships Python 3.12 and the
    # dependency sync moved to updateContentCommand so every branch's own
    # lockfile is what runs. The full lane contract lives in
    # tests/unit/test_devcontainer.py.
    text = (REPO_ROOT / ".devcontainer" / "devcontainer.json").read_text(encoding="utf-8")
    payload = json.loads(re.sub(r"^\s*//.*$", "", text, flags=re.MULTILINE))

    assert payload["image"] == "mcr.microsoft.com/devcontainers/base:ubuntu-24.04"
    sync = json.dumps(payload["updateContentCommand"])
    assert "install --user --break-system-packages" in sync
    assert "uv sync --extra dev" in sync
    assert "uv.lock" not in json.dumps(payload)


def test_pyproject_declares_paramiko_for_devcontainer_sync() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert 'requires-python = ">=3.12"' in pyproject
    assert '"paramiko>=3.0"' in pyproject
