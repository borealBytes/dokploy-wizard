from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_devcontainer_syncs_the_branch_with_the_dev_extra() -> None:
    # ADR 0040 replaced the two-line stub with the Codespaces lane; ADR 0042's
    # inversion made the Wayland hybrid the default — and the bare ubuntu base
    # it needs carries NO python3 (obituary III), so the sync moved into the
    # lifecycle script. The full lane contract lives in
    # tests/unit/test_devcontainer.py.
    text = (REPO_ROOT / ".devcontainer" / "devcontainer.json").read_text(encoding="utf-8")
    payload = json.loads(re.sub(r"^\s*//.*$", "", text, flags=re.MULTILINE))

    assert payload["image"] == "mcr.microsoft.com/devcontainers/base:ubuntu-24.04"
    sync = str(payload["updateContentCommand"])
    assert sync == "bash .devcontainer/desktop/lifecycle.sh update-content"
    script = (REPO_ROOT / ".devcontainer" / "desktop" / "lifecycle.sh").read_text(
        encoding="utf-8"
    )
    assert "uv>=0.5" in script and "--extra dev" in script  # the sync really happens
    assert "uv.lock" not in json.dumps(payload)


def test_pyproject_declares_paramiko_for_devcontainer_sync() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert 'requires-python = ">=3.12"' in pyproject
    assert '"paramiko>=3.0"' in pyproject
