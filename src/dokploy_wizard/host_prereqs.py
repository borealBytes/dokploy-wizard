# ruff: noqa: E501
"""Baseline host prerequisite detection for Dokploy wizard installs."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Literal, Protocol

from dokploy_wizard.preflight import (
    SUPPORTED_OS_ID,
    SUPPORTED_OS_VERSION,
    HostFacts,
    _is_supported_ubuntu_version,
)
from dokploy_wizard.state import RawEnvInput, StateValidationError

APT_INSTALL_PREFIX = "sudo apt-get update && sudo apt-get install -y"
APT_LOCK_TIMEOUT_SECONDS = "600"
# Ubuntu 24.04's apt ignores DPkg::Lock::Timeout for /var/lib/apt/lists/lock
# (failing instantly against first-boot unattended-upgrade runs), so lock
# contention is retried here until the competing apt job finishes.
APT_LOCK_RETRY_ATTEMPTS = 20
APT_LOCK_RETRY_DELAY_SECONDS = 15.0
_APT_LOCK_MARKERS = ("could not get lock", "unable to lock")
UBUNTU_BASELINE_PACKAGES = ("git", "curl", "ca-certificates")
# ADR 0029 (cage): the host-cage packages ship in the same lane that installs the
# baseline tools — fail2ban serves the SSH and edge jails (overrides live in
# jail.d/*.local; see docs/plans/direct-ingress-host-cage-cf-autoconfig.md) and
# unattended-upgrades is the security-patch lane the ADR-0023 hardening promised.
HOST_CAGE_APT_PACKAGES = ("fail2ban", "unattended-upgrades")
# ADR 0027: the official dokploy CLI is the token-lane transport, and it is
# Node code — the installer grows the runtime it needs (Ubuntu 24.04 ships
# Node 18+, the CLI's engines floor). The pin rides the shared constant in
# cli_client so the upgrade checklist moves both together.
DOKPLOY_CLI_APT_PACKAGES = ("nodejs", "npm")
# ADR 0029 (cf CLI): the official Cloudflare CLI ships ONLY as the npm package
# `cf` (the cloudflare/cf GitHub release carries zero assets — measured
# 2026-12-13) and its launcher refuses Node below 22.23, while noble's apt
# nodejs is 18.19. So the lane grows a NodeSource node-22 deb (same signed-by
# apt-repo pattern as Docker's above) when the host's own Node is too old,
# then installs the pinned global package; npm verifies the registry sha512 at
# install, which is the ADR-0005 pin-the-artifact rails in package-manager
# clothes. The pin moves with the upgrade checklist.
CF_CLI_VERSION = "1.1.0"
CF_CLI_MIN_NODE_MAJOR = 22
NODESOURCE_REPO_URL = "https://deb.nodesource.com/node_22.x"
NODESOURCE_GPG_URL = "https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key"
NODESOURCE_GPG_KEYRING_PATH = "/etc/apt/keyrings/nodesource.asc"
NODESOURCE_APT_SOURCE_PATH = "/etc/apt/sources.list.d/nodesource.list"
DOCKER_APT_PACKAGES = (
    "docker-ce",
    "docker-ce-cli",
    "containerd.io",
    "docker-buildx-plugin",
    "docker-compose-plugin",
)
DOCKER_APT_REPOSITORY_URL = "https://download.docker.com/linux/ubuntu"
DOCKER_APT_GPG_URL = f"{DOCKER_APT_REPOSITORY_URL}/gpg"
DOCKER_APT_GPG_KEYRING_PATH = "/etc/apt/keyrings/docker.asc"
DOCKER_APT_SOURCE_PATH = "/etc/apt/sources.list.d/docker.list"
DOCKER_APT_SUPPORTED_CODENAME = "noble"


@dataclass(frozen=True)
class HostPrerequisiteCheck:
    name: str
    status: Literal["pass", "fail"]
    detail: str
    package_name: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        return {
            "detail": self.detail,
            "name": self.name,
            "package_name": self.package_name,
            "status": self.status,
        }


@dataclass(frozen=True)
class HostPrerequisiteResult:
    outcome: Literal["noop", "missing_prerequisites", "unsupported_host"]
    remediation_eligible: bool
    install_command: str | None
    missing_packages: tuple[str, ...]
    docker_bootstrap_required: bool
    checks: tuple[HostPrerequisiteCheck, ...]
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "checks": [check.to_dict() for check in self.checks],
            "docker_bootstrap_required": self.docker_bootstrap_required,
            "install_command": self.install_command,
            "missing_packages": list(self.missing_packages),
            "notes": list(self.notes),
            "outcome": self.outcome,
            "remediation_eligible": self.remediation_eligible,
        }


class HostPrerequisiteBackend(Protocol):
    def package_installed(self, package_name: str) -> bool: ...

    def docker_daemon_reachable(self) -> bool: ...

    def install_packages(self, package_names: tuple[str, ...]) -> None: ...

    def bootstrap_docker_engine(self) -> None: ...

    def ensure_docker_daemon(self) -> None: ...

    def dokploy_cli_ready(self) -> bool: ...

    def install_dokploy_cli(self) -> None: ...

    def cf_cli_ready(self) -> bool: ...

    def install_cf_cli(self) -> None: ...


class UbuntuAptHostPrerequisiteBackend:
    """Default subprocess-backed prerequisite detector for Ubuntu 24.04 hosts."""

    def __init__(self, raw_env: RawEnvInput) -> None:
        values = raw_env.values
        self._forced_package_state = {
            "git": _optional_bool(values, "HOST_PREREQ_GIT_INSTALLED"),
            "curl": _optional_bool(values, "HOST_PREREQ_CURL_INSTALLED"),
            "ca-certificates": _optional_bool(values, "HOST_PREREQ_CA_CERTIFICATES_INSTALLED"),
            "fail2ban": _optional_bool(values, "HOST_PREREQ_FAIL2BAN_INSTALLED"),
            "unattended-upgrades": _optional_bool(
                values, "HOST_PREREQ_UNATTENDED_UPGRADES_INSTALLED"
            ),
        }
        self._forced_docker_installed = _optional_bool(values, "HOST_PREREQ_DOCKER_INSTALLED")
        if self._forced_docker_installed is None:
            self._forced_docker_installed = _optional_bool(
                values, "HOST_PREREQ_DOCKER_IO_INSTALLED"
            )
        if self._forced_docker_installed is None:
            self._forced_docker_installed = _optional_bool(values, "HOST_DOCKER_INSTALLED")
        self._forced_dokploy_cli = _optional_bool(values, "HOST_PREREQ_DOKPLOY_CLI_READY")
        self._forced_cf_cli = _optional_bool(values, "HOST_PREREQ_CF_CLI_READY")
        self._forced_docker_daemon = _optional_bool(values, "HOST_PREREQ_DOCKER_DAEMON_REACHABLE")
        if self._forced_docker_daemon is None:
            self._forced_docker_daemon = _optional_bool(values, "HOST_DOCKER_DAEMON_REACHABLE")

    def package_installed(self, package_name: str) -> bool:
        forced_value = self._forced_package_state.get(package_name)
        if forced_value is not None:
            return forced_value

        dpkg_query = shutil.which("dpkg-query")
        if dpkg_query is None:
            return False
        result = subprocess.run(
            [dpkg_query, "-W", "-f=${Status}", package_name],
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0 and result.stdout.strip() == "install ok installed"

    def dokploy_cli_ready(self) -> bool:
        if self._forced_dokploy_cli is not None:
            return self._forced_dokploy_cli
        from dokploy_wizard.dokploy.cli_client import resolved_cli_command

        # Same resolver the transport factory uses: a global binary OR the
        # pinned npx form both count; the apt lane exists for hosts where
        # neither is available.
        return resolved_cli_command() is not None

    def install_dokploy_cli(self) -> None:
        from dokploy_wizard.dokploy.cli_client import DOKPLOY_CLI_VERSION

        self.install_packages(DOKPLOY_CLI_APT_PACKAGES)
        self._run_privileged_command(
            ("npm", "install", "-g", f"@dokploy/cli@{DOKPLOY_CLI_VERSION}"),
            failure_detail=f"installing @dokploy/cli@{DOKPLOY_CLI_VERSION} globally",
        )

    def cf_cli_ready(self) -> bool:
        if self._forced_cf_cli is not None:
            return self._forced_cf_cli
        cf_binary = shutil.which("cf")
        if cf_binary is None:
            return False
        # A too-old Node makes the launcher itself exit non-zero, so one
        # version probe covers presence and floor together.
        result = subprocess.run(
            [cf_binary, "--version"],
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0

    def install_cf_cli(self) -> None:
        """Install the pinned cf global (ADR 0029), growing Node 22 when needed.

        The npm package refuses Node below 22.23; noble's apt nodejs is 18.19,
        so when the host's Node floor is not met the lane bootstraps the
        NodeSource node-22 deb first (it ships npm too).
        """
        if _node_major() < CF_CLI_MIN_NODE_MAJOR:
            self.bootstrap_nodesource_node()
        self._run_privileged_command(
            ("npm", "install", "-g", f"cf@{CF_CLI_VERSION}"),
            failure_detail=f"installing cf@{CF_CLI_VERSION} globally",
        )

    def bootstrap_nodesource_node(self) -> None:
        """Install the NodeSource node-22 deb (npm included) for the cf CLI floor.

        The NodeSource key ships ASCII-armored (verified 2026-12-13: armor
        head, release fingerprint 0FA5ECC8C0CA58863C0AC5867E955B26), so noble's
        apt consumes it directly as ``signed-by`` — the same no-gpg lane as the
        Docker repository below.
        """
        self._run_privileged_command(
            ("install", "-m", "0755", "-d", "/etc/apt/keyrings"),
            failure_detail="creating /etc/apt/keyrings for the NodeSource apt repository",
        )
        self._run_privileged_command(
            ("curl", "-fsSL", NODESOURCE_GPG_URL, "-o", NODESOURCE_GPG_KEYRING_PATH),
            failure_detail="downloading the NodeSource apt repository signing key",
        )
        self._run_privileged_command(
            ("chmod", "a+r", NODESOURCE_GPG_KEYRING_PATH),
            failure_detail="setting NodeSource apt repository key permissions",
        )
        self._run_privileged_command(
            ("tee", NODESOURCE_APT_SOURCE_PATH),
            failure_detail="writing the NodeSource apt repository source list",
            input_text=_nodesource_apt_source_line() + "\n",
        )
        self._run_privileged_command(
            _apt_get_command("update"),
            failure_detail=(
                "refreshing apt package indexes after configuring the NodeSource repository"
            ),
        )
        self._run_privileged_command(
            _apt_get_command("install", "-y", "nodejs"),
            failure_detail="installing the NodeSource nodejs package (npm included)",
        )

    def docker_daemon_reachable(self) -> bool:
        if self._forced_docker_daemon is not None:
            return self._forced_docker_daemon

        docker_binary = shutil.which("docker")
        if docker_binary is None:
            return False
        result = subprocess.run(
            [docker_binary, "info", "--format", "{{json .ServerVersion}}"],
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0

    def install_packages(self, package_names: tuple[str, ...]) -> None:
        if not package_names:
            return
        self._run_privileged_command(
            _apt_get_command("update"),
            failure_detail="refreshing apt package indexes",
        )
        self._run_privileged_command(
            _apt_get_command("install", "-y", *package_names),
            failure_detail=(f"installing baseline host prerequisites ({', '.join(package_names)})"),
        )

    def bootstrap_docker_engine(self) -> None:
        self._run_privileged_command(
            ("install", "-m", "0755", "-d", "/etc/apt/keyrings"),
            failure_detail="creating /etc/apt/keyrings for the Docker apt repository",
        )
        self._run_privileged_command(
            ("curl", "-fsSL", DOCKER_APT_GPG_URL, "-o", DOCKER_APT_GPG_KEYRING_PATH),
            failure_detail="downloading the Docker apt repository signing key",
        )
        self._run_privileged_command(
            ("chmod", "a+r", DOCKER_APT_GPG_KEYRING_PATH),
            failure_detail="setting Docker apt repository key permissions",
        )
        self._run_privileged_command(
            ("tee", DOCKER_APT_SOURCE_PATH),
            failure_detail="writing the Docker apt repository source list",
            input_text=_docker_apt_source_line() + "\n",
        )
        self._run_privileged_command(
            _apt_get_command("update"),
            failure_detail="refreshing apt package indexes after configuring the Docker repository",
        )
        self._run_privileged_command(
            _apt_get_command("install", "-y", *DOCKER_APT_PACKAGES),
            failure_detail=(
                f"installing Docker Engine packages ({', '.join(DOCKER_APT_PACKAGES)})"
            ),
        )

    def ensure_docker_daemon(self) -> None:
        self._run_privileged_command(
            ("systemctl", "enable", "--now", "docker"),
            failure_detail="starting and enabling the Docker daemon",
        )

    def _run_privileged_command(
        self,
        command: tuple[str, ...],
        *,
        failure_detail: str,
        input_text: str | None = None,
    ) -> None:
        argv = list(_privileged_command(command))
        for attempt in range(APT_LOCK_RETRY_ATTEMPTS):
            result = subprocess.run(
                argv,
                check=False,
                capture_output=True,
                input=input_text,
                text=True,
            )
            if result.returncode == 0:
                return

            combined_output = "\n".join(
                part.strip() for part in (result.stderr, result.stdout) if part.strip()
            )
            if _looks_like_privilege_failure(combined_output):
                raise StateValidationError(
                    "Baseline host prerequisite remediation requires apt/systemd privileges; "
                    "rerun dokploy-wizard install as root or with sudo."
                )
            if _looks_like_lock_contention(combined_output) and attempt < APT_LOCK_RETRY_ATTEMPTS - 1:
                _sleep_for_lock_retry(APT_LOCK_RETRY_DELAY_SECONDS)
                continue
            break

        detail = combined_output or f"command exited with status {result.returncode}"
        raise StateValidationError(
            f"Host prerequisite remediation failed while {failure_detail}: {detail}"
        )


def assess_host_prerequisites(
    *,
    host_facts: HostFacts,
    backend: HostPrerequisiteBackend,
) -> HostPrerequisiteResult:
    os_check = _os_support_check(host_facts)
    if os_check.status == "fail":
        return HostPrerequisiteResult(
            outcome="unsupported_host",
            remediation_eligible=False,
            install_command=None,
            missing_packages=(),
            docker_bootstrap_required=False,
            checks=(os_check,),
            notes=("Baseline apt remediation is supported for Ubuntu 24.04 LTS and newer hosts.",),
        )

    checks = [os_check]
    missing_packages: list[str] = []
    for package_name in (*UBUNTU_BASELINE_PACKAGES, *HOST_CAGE_APT_PACKAGES):
        package_check = _package_check(package_name, backend)
        checks.append(package_check)
        if package_check.status == "fail":
            missing_packages.append(package_name)

    cli_ready = backend.dokploy_cli_ready()
    checks.append(
        HostPrerequisiteCheck(
            name="dokploy_cli",
            status="pass" if cli_ready else "fail",
            detail=(
                "official dokploy CLI available"
                if cli_ready
                else "official dokploy CLI not installed; remediation installs nodejs+npm"
            ),
        )
    )
    cf_cli_ready = backend.cf_cli_ready()
    checks.append(
        HostPrerequisiteCheck(
            name="cf_cli",
            status="pass" if cf_cli_ready else "fail",
            detail=(
                "official Cloudflare CLI available"
                if cf_cli_ready
                else "official Cloudflare CLI not installed; remediation installs the"
                f" pinned cf@{CF_CLI_VERSION} global (NodeSource node-22 when the"
                " host's Node is below the package floor)"
            ),
        )
    )

    docker_cli_check = _docker_cli_check(host_facts)
    checks.append(docker_cli_check)
    docker_daemon_check = _docker_daemon_check(backend)
    checks.append(docker_daemon_check)
    docker_bootstrap_required = docker_cli_check.status == "fail"

    if (
        not missing_packages
        and not docker_bootstrap_required
        and docker_daemon_check.status == "pass"
        and cli_ready
        and cf_cli_ready
    ):
        return HostPrerequisiteResult(
            outcome="noop",
            remediation_eligible=True,
            install_command=None,
            missing_packages=(),
            docker_bootstrap_required=False,
            checks=tuple(checks),
            notes=("Baseline Ubuntu host prerequisites are already satisfied.",),
        )

    notes = []
    install_command: str | None = None
    if missing_packages:
        notes.append("Missing apt-managed baseline packages can be remediated on this host.")
    if docker_bootstrap_required:
        notes.append(
            "Docker Engine can be bootstrapped with the official Ubuntu apt repository on this host."
        )
    if docker_daemon_check.status == "fail":
        notes.append("Docker daemon reachability is required before install can proceed.")
    if not cli_ready:
        notes.append(
            "The official dokploy CLI (ADR 0027) will be installed via nodejs+npm and the"
            " pinned @dokploy/cli global."
        )
    if not cf_cli_ready:
        notes.append(
            "The official Cloudflare CLI (ADR 0029) will be installed as the pinned"
            f" cf@{CF_CLI_VERSION} global, via the NodeSource node-22 repository when the"
            " host's Node is below the package floor."
        )
    if not cli_ready or not cf_cli_ready:
        missing_packages = [*missing_packages, *(
            pkg for pkg in DOKPLOY_CLI_APT_PACKAGES if pkg not in missing_packages
        )]
    install_command = _build_install_command(
        missing_packages=tuple(missing_packages),
        docker_bootstrap_required=docker_bootstrap_required,
        docker_daemon_unreachable=docker_daemon_check.status == "fail",
        cf_cli_missing=not cf_cli_ready,
    )

    return HostPrerequisiteResult(
        outcome="missing_prerequisites",
        remediation_eligible=True,
        install_command=install_command,
        missing_packages=tuple(missing_packages),
        docker_bootstrap_required=docker_bootstrap_required,
        checks=tuple(checks),
        notes=tuple(notes),
    )


def remediate_host_prerequisites(
    *,
    assessment: HostPrerequisiteResult,
    backend: HostPrerequisiteBackend,
) -> None:
    if not assessment.remediation_eligible or assessment.outcome != "missing_prerequisites":
        return
    if assessment.missing_packages:
        backend.install_packages(assessment.missing_packages)
    if assessment.docker_bootstrap_required:
        backend.bootstrap_docker_engine()
    if any(check.name == "docker_daemon" and check.status == "fail" for check in assessment.checks):
        backend.ensure_docker_daemon()
    if any(check.name == "dokploy_cli" and check.status == "fail" for check in assessment.checks):
        backend.install_dokploy_cli()
    if any(check.name == "cf_cli" and check.status == "fail" for check in assessment.checks):
        backend.install_cf_cli()


def _os_support_check(host_facts: HostFacts) -> HostPrerequisiteCheck:
    if host_facts.distribution_id != SUPPORTED_OS_ID:
        return HostPrerequisiteCheck(
            name="os_support",
            status="fail",
            detail=(
                f"unsupported host OS '{host_facts.distribution_id} {host_facts.version_id}'; "
                f"expected Ubuntu {SUPPORTED_OS_VERSION} LTS or newer"
            ),
        )
    if not _is_supported_ubuntu_version(host_facts.version_id):
        return HostPrerequisiteCheck(
            name="os_support",
            status="fail",
            detail=(
                f"unsupported Ubuntu version '{host_facts.version_id}'; "
                f"expected {SUPPORTED_OS_VERSION} or newer"
            ),
        )
    return HostPrerequisiteCheck(
        name="os_support",
        status="pass",
        detail=(
            f"Ubuntu {host_facts.version_id} host detected for apt-backed prerequisite checks "
            f"(baseline {SUPPORTED_OS_VERSION} LTS or newer)."
        ),
    )


def _package_check(package_name: str, backend: HostPrerequisiteBackend) -> HostPrerequisiteCheck:
    if not backend.package_installed(package_name):
        return HostPrerequisiteCheck(
            name=package_name.replace("-", "_").replace(".", "_"),
            status="fail",
            detail=f"required Ubuntu package '{package_name}' is not installed",
            package_name=package_name,
        )
    return HostPrerequisiteCheck(
        name=package_name.replace("-", "_").replace(".", "_"),
        status="pass",
        detail=f"Ubuntu package '{package_name}' is installed.",
        package_name=package_name,
    )


def _docker_cli_check(host_facts: HostFacts) -> HostPrerequisiteCheck:
    if not host_facts.docker_installed:
        return HostPrerequisiteCheck(
            name="docker_cli",
            status="fail",
            detail="Docker CLI is not installed on the host",
        )
    return HostPrerequisiteCheck(
        name="docker_cli",
        status="pass",
        detail="Docker CLI is available.",
    )


def _docker_daemon_check(backend: HostPrerequisiteBackend) -> HostPrerequisiteCheck:
    if not backend.docker_daemon_reachable():
        return HostPrerequisiteCheck(
            name="docker_daemon",
            status="fail",
            detail="Docker daemon is unavailable or unreachable",
            package_name="docker",
        )
    return HostPrerequisiteCheck(
        name="docker_daemon",
        status="pass",
        detail="Docker daemon responded successfully.",
        package_name="docker",
    )


def _build_install_command(
    *,
    missing_packages: tuple[str, ...],
    docker_bootstrap_required: bool,
    docker_daemon_unreachable: bool,
    cf_cli_missing: bool = False,
) -> str | None:
    commands: list[str] = []
    if missing_packages:
        commands.append(f"{APT_INSTALL_PREFIX} {' '.join(missing_packages)}")
    if docker_bootstrap_required:
        commands.extend(
            [
                "sudo install -m 0755 -d /etc/apt/keyrings",
                f"sudo curl -fsSL {DOCKER_APT_GPG_URL} -o {DOCKER_APT_GPG_KEYRING_PATH}",
                f"sudo chmod a+r {DOCKER_APT_GPG_KEYRING_PATH}",
                (
                    "sudo tee "
                    f"{DOCKER_APT_SOURCE_PATH} >/dev/null <<'EOF'\n{_docker_apt_source_line()}\nEOF"
                ),
                "sudo apt-get update",
                f"sudo apt-get install -y {' '.join(DOCKER_APT_PACKAGES)}",
            ]
        )
    if cf_cli_missing:
        commands.extend(
            [
                "sudo install -m 0755 -d /etc/apt/keyrings",
                f"sudo curl -fsSL {NODESOURCE_GPG_URL} -o {NODESOURCE_GPG_KEYRING_PATH}",
                f"sudo chmod a+r {NODESOURCE_GPG_KEYRING_PATH}",
                (
                    "sudo tee "
                    f"{NODESOURCE_APT_SOURCE_PATH} >/dev/null <<'EOF'"
                    f"\n{_nodesource_apt_source_line()}\nEOF"
                ),
                "sudo apt-get update",
                "sudo apt-get install -y nodejs",
                f"sudo npm install -g cf@{CF_CLI_VERSION}",
            ]
        )
    if docker_daemon_unreachable:
        commands.append("sudo systemctl enable --now docker")
    if not commands:
        return None
    return " && ".join(commands)


def _apt_get_command(*args: str) -> tuple[str, ...]:
    return (
        "apt-get",
        "-o",
        f"DPkg::Lock::Timeout={APT_LOCK_TIMEOUT_SECONDS}",
        *args,
    )


def _docker_apt_source_line() -> str:
    return (
        f"deb [arch={_docker_apt_architecture()} "
        f"signed-by={DOCKER_APT_GPG_KEYRING_PATH}] "
        f"{DOCKER_APT_REPOSITORY_URL} {DOCKER_APT_SUPPORTED_CODENAME} stable"
    )


def _nodesource_apt_source_line() -> str:
    return (
        f"deb [arch={_docker_apt_architecture()} "
        f"signed-by={NODESOURCE_GPG_KEYRING_PATH}] "
        f"{NODESOURCE_REPO_URL} nodistro main"
    )


def _node_major() -> int:
    """Major of the host's Node (0 when absent) — the cf CLI floor probe."""
    node_binary = shutil.which("node")
    if node_binary is None:
        return 0
    result = subprocess.run(
        [node_binary, "--version"],
        check=False,
        capture_output=True,
        text=True,
    )
    raw = result.stdout.strip()
    if result.returncode != 0 or not raw.startswith("v"):
        return 0
    head, _, _ = raw[1:].partition(".")
    try:
        return int(head)
    except ValueError:
        return 0


def _docker_apt_architecture() -> str:
    dpkg_binary = shutil.which("dpkg")
    if dpkg_binary is not None:
        result = subprocess.run(
            [dpkg_binary, "--print-architecture"],
            check=False,
            capture_output=True,
            text=True,
        )
        architecture = result.stdout.strip()
        if result.returncode == 0 and architecture and " " not in architecture:
            return architecture

    machine = os.uname().machine.lower()
    return {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }.get(machine, machine)


def _optional_bool(values: dict[str, str], key: str) -> bool | None:
    raw_value = values.get(key)
    if raw_value is None:
        return None
    normalized = raw_value.lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    msg = f"Invalid boolean value for '{key}': {raw_value!r}."
    raise StateValidationError(msg)


def _privileged_command(command: tuple[str, ...]) -> tuple[str, ...]:
    if os.geteuid() == 0:
        return command
    sudo_binary = shutil.which("sudo")
    if sudo_binary is None:
        raise StateValidationError(
            "Baseline host prerequisite remediation requires apt/systemd privileges; "
            "rerun dokploy-wizard install as root or with sudo."
        )
    return (sudo_binary, *command)


def _looks_like_privilege_failure(output: str) -> bool:
    normalized = output.lower()
    return any(
        token in normalized
        for token in (
            "permission denied",
            "are you root",
            "must be root",
            "not in the sudoers",
            "sudo: a password is required",
            "sudo password",
            "a terminal is required",
        )
    )


def _looks_like_lock_contention(output: str) -> bool:
    normalized = output.lower()
    return any(marker in normalized for marker in _APT_LOCK_MARKERS)


def _sleep_for_lock_retry(delay_seconds: float) -> None:
    time.sleep(delay_seconds)
