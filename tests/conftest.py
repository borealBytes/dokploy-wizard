from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from dokploy_wizard.uninstall import executor as _uninstall_executor  # noqa: E402


@pytest.fixture(autouse=True)
def _dokploy_transport_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite on the REST lane unless a test opts into the CLI.

    ADR 0027's ``make_token_client`` defaults to ``auto``, which prefers the
    real ``dokploy`` binary — on a dev box with an npx cache that would make
    hundreds of pre-CLI tests shell out for real. The CLI transport has its
    own dedicated coverage (test_dokploy_cli_client.py, which passes the
    transport explicitly); everything else rides the sealed HTTP seam.
    """
    monkeypatch.setenv("DOKPLOY_WIZARD_TRANSPORT", "rest")


@pytest.fixture(autouse=True)
def _no_host_systemctl(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may make the host's systemctl talk (polkit capture, 2026-12-10).

    The suite's uninstall lanes fan into
    ``execute_uninstall_plan -> _remove_identity_timer_units -> systemctl
    disable --now / daemon-reload``, and three integration files proved a
    module-local seal leaks: on a desktop box each call surfaced as a polkit
    password dialog (and on a host WITH the timer installed it would disable
    the real unit mid-test). Seal the lowest seam suite-wide; tests that
    script systemctl commands hold a reference to the real function captured
    at import time and restore it through their own monkeypatch.
    """
    monkeypatch.setattr(_uninstall_executor, "_systemctl_noinput", lambda *args: None)
