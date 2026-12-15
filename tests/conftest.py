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
def _hermetic_host_prereqs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep install-flow prereq checks off this machine's package table.

    Install-flow tests run the real ``UbuntuAptHostPrerequisiteBackend``, and
    its dpkg/npm probes (git, …, cf) were reading the dev box itself — the
    answer started lying the moment ADR 0029 added fail2ban to the required
    set. Default every ``HOST_PREREQ_*`` override to "true"; an env that pins
    its own value (like the docker-bootstrap tests' false pins) still wins,
    and tests that replace the backend class entirely are untouched because
    their monkeypatch lands after this one.
    """
    from dokploy_wizard import cli as _cli
    from dokploy_wizard.host_prereqs import UbuntuAptHostPrerequisiteBackend
    from dokploy_wizard.state import RawEnvInput

    _keys = (
        "HOST_PREREQ_GIT_INSTALLED",
        "HOST_PREREQ_CURL_INSTALLED",
        "HOST_PREREQ_CA_CERTIFICATES_INSTALLED",
        "HOST_PREREQ_FAIL2BAN_INSTALLED",
        "HOST_PREREQ_UNATTENDED_UPGRADES_INSTALLED",
        "HOST_PREREQ_GOACCESS_INSTALLED",
        "HOST_PREREQ_BUSYBOX_STATIC_INSTALLED",
        "HOST_PREREQ_DOCKER_IO_INSTALLED",
        "HOST_PREREQ_DOCKER_DAEMON_REACHABLE",
        "HOST_PREREQ_DOKPLOY_CLI_READY",
        "HOST_PREREQ_CF_CLI_READY",
        "HOST_PREREQ_HOST_CAGE_READY",
        "HOST_PREREQ_HOST_SSH_READY",
    )

    def _hermetic_backend(raw_env: RawEnvInput) -> UbuntuAptHostPrerequisiteBackend:
        values = dict(raw_env.values)
        for key in _keys:
            values.setdefault(key, "true")
        return UbuntuAptHostPrerequisiteBackend(
            RawEnvInput(format_version=raw_env.format_version, values=values)
        )

    monkeypatch.setattr(_cli, "UbuntuAptHostPrerequisiteBackend", _hermetic_backend)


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
