# mypy: ignore-errors
# pyright: reportMissingImports=false

from __future__ import annotations

from dataclasses import dataclass, field

from dokploy_wizard.host_prereqs import (
    APT_LOCK_RETRY_DELAY_SECONDS,
    APT_LOCK_TIMEOUT_SECONDS,
    CF_CLI_VERSION,
    DOCKER_APT_PACKAGES,
    DOCKER_APT_REPOSITORY_URL,
    DOCKER_APT_SOURCE_PATH,
    DOKPLOY_CLI_APT_PACKAGES,
    HOST_CAGE_APT_PACKAGES,
    NODESOURCE_APT_SOURCE_PATH,
    NODESOURCE_REPO_URL,
    UbuntuAptHostPrerequisiteBackend,
    _apt_get_command,
    _docker_apt_source_line,
    _nodesource_apt_source_line,
    assess_host_prerequisites,
    remediate_host_prerequisites,
)
from dokploy_wizard.preflight import HostFacts
from dokploy_wizard.state import RawEnvInput, StateValidationError


@dataclass
class FakeRun:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def _lock_failure() -> FakeRun:
    return FakeRun(
        1,
        stderr=(
            "E: Could not get lock /var/lib/apt/lists/lock. "
            "It is held by process 1136 (apt-get)"
        ),
    )


# A host whose packages satisfy every non-CLI check (baseline + ADR 0029 cage).
FULLY_PACKAGED = {"git", "curl", "ca-certificates", *HOST_CAGE_APT_PACKAGES}


@dataclass
class FakeHostPrereqBackend:
    installed_packages: set[str] = field(default_factory=set)
    docker_daemon_ready: bool = False
    dokploy_cli_ready_flag: bool = True
    cf_cli_ready_flag: bool = True
    cage_ready_flag: bool = True
    calls: list[tuple[str, object]] = field(default_factory=list)

    def package_installed(self, package_name: str) -> bool:
        return package_name in self.installed_packages

    def docker_daemon_reachable(self) -> bool:
        return self.docker_daemon_ready

    def install_packages(self, package_names: tuple[str, ...]) -> None:
        self.calls.append(("install_packages", package_names))

    def bootstrap_docker_engine(self) -> None:
        self.calls.append(("bootstrap_docker_engine", DOCKER_APT_PACKAGES))

    def dokploy_cli_ready(self) -> bool:
        return self.dokploy_cli_ready_flag

    def install_dokploy_cli(self) -> None:
        self.calls.append(("install_dokploy_cli", DOKPLOY_CLI_APT_PACKAGES))

    def cf_cli_ready(self) -> bool:
        return self.cf_cli_ready_flag

    def install_cf_cli(self) -> None:
        self.calls.append(("install_cf_cli", f"cf@{CF_CLI_VERSION}"))

    def cage_disabled(self) -> bool:
        return False

    def cage_drift(self) -> tuple[str, ...]:
        return () if self.cage_ready_flag else ("forced drift",)

    def apply_cage(self) -> None:
        self.calls.append(("apply_cage", "host_cage"))

    def ensure_docker_daemon(self) -> None:
        self.calls.append(("ensure_docker_daemon", "docker"))


def test_fresh_ubuntu_24_04_host_requires_official_docker_apt_bootstrap() -> None:
    host_facts = _host_facts(docker_installed=False, docker_daemon_reachable=False)
    backend = FakeHostPrereqBackend(installed_packages=set(FULLY_PACKAGED))

    result = assess_host_prerequisites(host_facts=host_facts, backend=backend)

    assert result.outcome == "missing_prerequisites"
    assert result.remediation_eligible is True
    assert result.missing_packages == ()
    assert result.docker_bootstrap_required is True
    assert tuple((check.name, check.status) for check in result.checks) == (
        ("os_support", "pass"),
        ("git", "pass"),
        ("curl", "pass"),
        ("ca_certificates", "pass"),
        ("fail2ban", "pass"),
        ("unattended_upgrades", "pass"),
        # ADR 0033 report lane rides the cage package gate.
        ("goaccess", "pass"),
        ("busybox_static", "pass"),
        ("dokploy_cli", "pass"),
        ("cf_cli", "pass"),
        ("host_cage", "pass"),
        ("docker_cli", "fail"),
        ("docker_daemon", "fail"),
    )
    assert "official Ubuntu apt repository" in " ".join(result.notes)
    assert result.install_command is not None
    assert DOCKER_APT_REPOSITORY_URL in result.install_command
    for package_name in DOCKER_APT_PACKAGES:
        assert package_name in result.install_command
    assert "sudo systemctl enable --now docker" in result.install_command


def test_remediation_runs_baseline_packages_then_docker_bootstrap_then_daemon_enablement() -> None:
    host_facts = _host_facts(docker_installed=False, docker_daemon_reachable=False)
    backend = FakeHostPrereqBackend(installed_packages={"git"})

    assessment = assess_host_prerequisites(host_facts=host_facts, backend=backend)
    remediate_host_prerequisites(assessment=assessment, backend=backend)

    assert assessment.missing_packages == (
        "curl",
        "ca-certificates",
        "fail2ban",
        "unattended-upgrades",
        "goaccess",
        "busybox-static",
    )
    assert assessment.docker_bootstrap_required is True
    assert backend.calls == [
        (
            "install_packages",
            (
                "curl",
                "ca-certificates",
                "fail2ban",
                "unattended-upgrades",
                "goaccess",
                "busybox-static",
            ),
        ),
        ("bootstrap_docker_engine", DOCKER_APT_PACKAGES),
        ("ensure_docker_daemon", "docker"),
    ]


def test_docker_apt_source_line_uses_concrete_architecture_token(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "dokploy_wizard.host_prereqs._docker_apt_architecture",
        lambda: "arm64",
    )

    source_line = _docker_apt_source_line()

    assert source_line == (
        "deb [arch=arm64 signed-by=/etc/apt/keyrings/docker.asc] "
        "https://download.docker.com/linux/ubuntu noble stable"
    )
    assert "$" not in source_line
    assert "$(dpkg --print-architecture)" not in source_line
    install_command = assess_host_prerequisites(
        host_facts=_host_facts(docker_installed=False, docker_daemon_reachable=False),
        backend=FakeHostPrereqBackend(installed_packages=set(FULLY_PACKAGED)),
    )
    assert install_command.install_command is not None
    assert f"sudo tee {DOCKER_APT_SOURCE_PATH}" in install_command.install_command
    # ADR 0029: the cf lane's NodeSource repo renders the same shape (nodistro).
    assert _nodesource_apt_source_line() == (
        "deb [arch=arm64 signed-by=/etc/apt/keyrings/nodesource.asc] "
        "https://deb.nodesource.com/node_22.x nodistro main"
    )


def test_cf_cli_lane_bootstraps_nodesource_and_pinned_global() -> None:
    """ADR 0029: a host missing cf gets the NodeSource repo + cf@pin global."""
    host_facts = _host_facts(docker_installed=True, docker_daemon_reachable=True)
    backend = FakeHostPrereqBackend(
        installed_packages=set(FULLY_PACKAGED),
        docker_daemon_ready=True,
        cf_cli_ready_flag=False,
    )

    result = assess_host_prerequisites(host_facts=host_facts, backend=backend)
    assert result.outcome == "missing_prerequisites"
    assert ("cf_cli", "fail") in [(c.name, c.status) for c in result.checks]
    assert result.install_command is not None
    assert NODESOURCE_REPO_URL in result.install_command
    assert f"sudo tee {NODESOURCE_APT_SOURCE_PATH}" in result.install_command
    assert f"sudo npm install -g cf@{CF_CLI_VERSION}" in result.install_command

    remediate_host_prerequisites(assessment=result, backend=backend)
    assert ("install_cf_cli", f"cf@{CF_CLI_VERSION}") in backend.calls


def test_apt_get_command_uses_dpkg_lock_timeout() -> None:
    assert _apt_get_command("update") == (
        "apt-get",
        "-o",
        f"DPkg::Lock::Timeout={APT_LOCK_TIMEOUT_SECONDS}",
        "update",
    )
    assert _apt_get_command("install", "-y", "docker-ce") == (
        "apt-get",
        "-o",
        f"DPkg::Lock::Timeout={APT_LOCK_TIMEOUT_SECONDS}",
        "install",
        "-y",
        "docker-ce",
    )


def test_privileged_command_retries_until_first_boot_apt_lock_releases(monkeypatch) -> None:  # noqa: E501
    failures = iter(
        [
            _lock_failure(),
            _lock_failure(),
        ]
    )

    def fake_run(*args, **kwargs):
        try:
            return next(failures)
        except StopIteration:
            return FakeRun(0, stdout="", stderr="")

    slept: list[float] = []
    monkeypatch.setattr("dokploy_wizard.host_prereqs.subprocess.run", fake_run)
    monkeypatch.setattr("dokploy_wizard.host_prereqs._sleep_for_lock_retry", slept.append)

    backend = UbuntuAptHostPrerequisiteBackend(
        RawEnvInput(format_version=1, values={"HOST_PREREQ_DOCKER_INSTALLED": "true"})
    )
    backend.install_packages(("curl",))

    assert slept == [APT_LOCK_RETRY_DELAY_SECONDS, APT_LOCK_RETRY_DELAY_SECONDS]


def test_privileged_command_does_not_retry_non_lock_failures(monkeypatch) -> None:
    calls: list[object] = []

    def fake_run(*args, **kwargs):
        calls.append(args)
        return FakeRun(100, stderr="E: Some repository returned a 404")

    monkeypatch.setattr("dokploy_wizard.host_prereqs.subprocess.run", fake_run)

    backend = UbuntuAptHostPrerequisiteBackend(
        RawEnvInput(format_version=1, values={"HOST_PREREQ_DOCKER_INSTALLED": "true"})
    )
    try:
        backend.install_packages(("curl",))
    except StateValidationError:
        pass
    else:
        raise AssertionError("expected StateValidationError")

    assert len(calls) == 1


def _host_facts(*, docker_installed: bool, docker_daemon_reachable: bool) -> HostFacts:
    return HostFacts(
        distribution_id="ubuntu",
        version_id="24.04",
        cpu_count=4,
        memory_gb=8,
        disk_gb=100,
        disk_path="/var/lib/docker",
        docker_installed=docker_installed,
        docker_daemon_reachable=docker_daemon_reachable,
        ports_in_use=(),
        environment_classification="cloud",
        hostname="fresh-vps",
    )


def test_cli_lane_adds_nodejs_runtime_and_pinned_global() -> None:
    """ADR 0027: a host missing the official CLI gets nodejs+npm + the pin."""
    host_facts = _host_facts(docker_installed=True, docker_daemon_reachable=True)
    backend = FakeHostPrereqBackend(
        installed_packages={*FULLY_PACKAGED, "nodejs", "npm"},
        docker_daemon_ready=True,
        dokploy_cli_ready_flag=False,
    )

    result = assess_host_prerequisites(host_facts=host_facts, backend=backend)
    assert result.outcome == "missing_prerequisites"
    assert ("dokploy_cli", "fail") in [(c.name, c.status) for c in result.checks]
    assert "nodejs" in result.install_command
    assert "npm" in result.install_command

    remediate_host_prerequisites(assessment=result, backend=backend)
    assert ("install_dokploy_cli", DOKPLOY_CLI_APT_PACKAGES) in backend.calls


def test_cli_lane_does_not_disturb_the_noop_answer() -> None:
    host_facts = _host_facts(docker_installed=True, docker_daemon_reachable=True)
    backend = FakeHostPrereqBackend(
        installed_packages=set(FULLY_PACKAGED),
        docker_daemon_ready=True,
    )
    result = assess_host_prerequisites(host_facts=host_facts, backend=backend)
    assert result.outcome == "noop"
    assert ("dokploy_cli", "pass") in [(c.name, c.status) for c in result.checks]
