# ruff: noqa: E501
"""Baseline host prerequisite detection for Dokploy wizard installs."""

from __future__ import annotations

import json
import os
import pathlib
import posixpath
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from dokploy_wizard.host_cage import (
    ACCESS_LOG_MODE,
    ALERT_CRON_PATH,
    ALERT_SCRIPT_PATH,
    CAGE_CHECK_NAME,
    DOCKER_DAEMON_JSON_PATH,
    TRAEFIK_ACCESS_LOG_DIR,
    TRAEFIK_ACCESS_LOG_PATH,
    AlertConfig,
    assess_host_cage,
    cage_files,
    docker_user_drop_rule,
    render_daemon_posture,
    ufw_edge_commands,
    ufw_pre_enable_commands,
    ufw_status_has_iface_allow,
    ufw_status_has_iface_deny,
)
from dokploy_wizard.host_ssh import (
    LEGACY_SSHD_DROPIN_PATH,
    MANAGED_KEY_COMMENT,
    ROOT_AUTHORIZED_KEYS_PATH,
    ROOT_SSH_DIR,
    SSHD_DROPIN_PATH,
)
from dokploy_wizard.preflight import (
    SUPPORTED_OS_ID,
    SUPPORTED_OS_VERSION,
    HostFacts,
    _is_supported_ubuntu_version,
)
from dokploy_wizard.state import RawEnvInput, StateValidationError
from dokploy_wizard.tailnets import MANAGEMENT_PORTS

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
HOST_CAGE_APT_PACKAGES = ("fail2ban", "unattended-upgrades", "goaccess", "busybox-static")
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

    def cage_disabled(self) -> bool: ...

    def cage_drift(self) -> tuple[str, ...]: ...

    def apply_cage(self) -> None: ...

    # ADR 0030 host SSH lane (see dokploy_wizard.host_ssh.SshLaneBackend —
    # mirrored here so the SAME backend instance drives cage and ssh lanes).
    def ssh_lane_disabled(self) -> bool: ...

    def read_authorized_keys(self) -> str | None: ...

    def write_authorized_keys(self, content: str) -> None: ...

    def read_dropin(self) -> str | None: ...

    def write_dropin(self, content: str) -> None: ...

    def remove_dropin(self) -> None: ...

    def read_legacy_dropin(self) -> str | None: ...

    def remove_legacy_dropin(self) -> None: ...

    def sshd_config_valid(self) -> bool: ...

    def reload_ssh(self) -> None: ...

    def generate_deploy_key(self, private_key_path: pathlib.Path) -> str: ...

    def public_from_private(self, private_key_path: pathlib.Path) -> str: ...

    def key_login_selftest(self, private_key_path: pathlib.Path) -> bool: ...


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
            # ADR 0033 report lane payload (cage packages ride the same gate).
            "goaccess": _optional_bool(values, "HOST_PREREQ_GOACCESS_INSTALLED"),
            "busybox-static": _optional_bool(values, "HOST_PREREQ_BUSYBOX_STATIC_INSTALLED"),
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
        self._forced_cage = _optional_bool(values, "HOST_PREREQ_HOST_CAGE_READY")
        self._cage_disabled = bool(_optional_bool(values, "HOST_CAGE_DISABLE"))
        self._ssh_lane_disabled = bool(_optional_bool(values, "SSH_KEY_DISABLE")) or bool(
            _optional_bool(values, "HOST_PREREQ_HOST_SSH_READY")
        )
        # ADR 0036: the whole per-network ufw posture comes from one resolver
        # so the legacy flag and the new list keys can never disagree here.
        from dokploy_wizard.state.env import derive_stack_name_from_root_domain
        from dokploy_wizard.tailnets import cage_posture

        _posture = cage_posture(
            values,
            stack_name=(values.get("STACK_NAME") or "").strip()
            or derive_stack_name_from_root_domain(values.get("ROOT_DOMAIN") or ""),
        )
        self._tailscale_enabled = _posture.tailscale_enabled
        self._tailscale0_control_plane = _posture.tailscale0_control_plane
        self._tailnet_ifaces = _posture.tailnet_ifaces
        # ADR 0033 alert lane: opt-in by mail target (no address, no lane).
        # The sender defaults to the relay's own authenticated from-address
        # so the shared-core Postfix relay never rejects our own mail.
        alert_email = (values.get("WIZARD_ALERT_EMAIL") or "").strip()
        alert_sender = (
            (values.get("WIZARD_ALERT_FROM") or "").strip()
            or (values.get("CASDOOR_SMTP_FROM_ADDRESS") or "").strip()
        )
        if alert_email:
            self._alert_config: AlertConfig | None = AlertConfig(
                email=alert_email,
                sender=alert_sender or "root@localhost",
                heartbeat=bool(_optional_bool(values, "WIZARD_ALERT_HEARTBEAT")),
            )
        else:
            self._alert_config = None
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

    # -- ADR 0029 host cage ------------------------------------------------

    def cage_disabled(self) -> bool:
        return self._cage_disabled

    # -- ADR 0030 host SSH lane ------------------------------------------------

    def ssh_lane_disabled(self) -> bool:
        return self._ssh_lane_disabled

    def read_authorized_keys(self) -> str | None:
        # A non-root wizard pass (dev-box test suites) cannot even read
        # /root/.ssh — treat unreadable as absent; the WRITES are the
        # privileged surface and they raise loudly through
        # _run_privileged_command, same posture as the cage files.
        try:
            text = pathlib.Path(ROOT_AUTHORIZED_KEYS_PATH).read_text(encoding="utf-8")
        except OSError:
            return None
        return text

    def write_authorized_keys(self, content: str) -> None:
        self._run_privileged_command(
            ("install", "-m", "0700", "-d", ROOT_SSH_DIR),
            failure_detail="ensuring /root/.ssh exists (0700)",
        )
        self._run_privileged_command(
            ("tee", ROOT_AUTHORIZED_KEYS_PATH),
            failure_detail="writing /root/.ssh/authorized_keys",
            input_text=content,
        )
        self._run_privileged_command(
            ("chmod", "0600", ROOT_AUTHORIZED_KEYS_PATH),
            failure_detail="setting authorized_keys mode 0600",
        )

    def read_dropin(self) -> str | None:
        try:
            text = pathlib.Path(SSHD_DROPIN_PATH).read_text(encoding="utf-8")
        except OSError:
            return None
        return text

    def write_dropin(self, content: str) -> None:
        self._run_privileged_command(
            ("install", "-m", "0755", "-d", "/etc/ssh/sshd_config.d"),
            failure_detail="ensuring sshd_config.d exists",
        )
        self._write_cage_file(SSHD_DROPIN_PATH, "0644", content)

    def remove_dropin(self) -> None:
        self._run_privileged_command(
            ("rm", "-f", SSHD_DROPIN_PATH),
            failure_detail=f"removing {SSHD_DROPIN_PATH}",
        )

    def read_legacy_dropin(self) -> str | None:
        try:
            text = pathlib.Path(LEGACY_SSHD_DROPIN_PATH).read_text(encoding="utf-8")
        except OSError:
            return None
        return text

    def remove_legacy_dropin(self) -> None:
        # One-shot migration from the pre-measurement 99- sort name (the
        # provider 50-cloud-init.conf first-match trap, ADR 0030).
        if self.read_legacy_dropin() is None:
            return
        self._run_privileged_command(
            ("rm", "-f", LEGACY_SSHD_DROPIN_PATH),
            failure_detail=f"removing {LEGACY_SSHD_DROPIN_PATH}",
        )

    def sshd_config_valid(self) -> bool:
        executable = (
            "/usr/sbin/sshd" if pathlib.Path("/usr/sbin/sshd").exists() else "sshd"
        )
        probe = subprocess.run((executable, "-t"), check=False, capture_output=True)
        return probe.returncode == 0

    def reload_ssh(self) -> None:
        self._run_privileged_command(
            ("systemctl", "reload", "ssh"),
            failure_detail="reloading sshd after the drop-in change",
        )

    def generate_deploy_key(self, private_key_path: pathlib.Path) -> str:
        private_key_path.parent.mkdir(parents=True, exist_ok=True)
        private_key_path.parent.chmod(0o700)
        if not private_key_path.exists():
            subprocess.run(
                (
                    "ssh-keygen",
                    "-t",
                    "ed25519",
                    "-N",
                    "",
                    "-C",
                    MANAGED_KEY_COMMENT,
                    "-f",
                    str(private_key_path),
                ),
                check=True,
                capture_output=True,
                text=True,
            )
        private_key_path.chmod(0o600)
        return self.public_from_private(private_key_path)

    def public_from_private(self, private_key_path: pathlib.Path) -> str:
        probe = subprocess.run(
            ("ssh-keygen", "-y", "-f", str(private_key_path)),
            check=True,
            capture_output=True,
            text=True,
        )
        text: str = probe.stdout.strip()
        return text

    def key_login_selftest(self, private_key_path: pathlib.Path) -> bool:
        # BatchMode forbids every interactive fallback: success can ONLY come
        # from key auth. fail2ban's ignoredefault covers 127.0.0.0/8, so the
        # self-test can never ban the box itself.
        probe = subprocess.run(
            (
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=accept-new",
                "-o",
                "IdentitiesOnly=yes",
                "-i",
                str(private_key_path),
                "root@127.0.0.1",
                "true",
            ),
            check=False,
            capture_output=True,
            timeout=20,
        )
        return probe.returncode == 0

    def cage_drift(self) -> tuple[str, ...]:
        if self._cage_disabled:
            return ()
        if self._forced_cage is not None:
            return () if self._forced_cage else ("forced drift (HOST_PREREQ_HOST_CAGE_READY)",)
        drift: list[str] = []

        status = self._run_capture(("ufw", "status"))
        if "Status: active" not in status:
            drift.append("ufw is not enabled")
        else:
            if "22/tcp" not in status or "LIMIT" not in status.upper():
                drift.append("ssh rate-limit allow missing from ufw")
            for port in ("80/tcp", "443/tcp", "443/udp"):
                if port not in status:
                    drift.append(f"ufw allow {port} missing")
            drift.extend(self._tailnet_ufw_drift(status))

        probe = (*docker_user_drop_rule(),)
        if subprocess.run(probe, check=False, capture_output=True).returncode != 0:
            drift.append("DOCKER-USER raw :3000 drop not applied")
        try:
            v6_probe = subprocess.run(
                docker_user_drop_rule(v6=True), check=False, capture_output=True
            )
        except FileNotFoundError:
            v6_probe = None
        if v6_probe is not None and v6_probe.returncode != 0:
            # ADR 0033: the v6 twin is part of the posture; a host without
            # ip6tables at all skips the check (the render guards the same way).
            drift.append("ip6tables DOCKER-USER raw :3000 drop not applied")
        for cage_file in cage_files(tailscale_enabled=self._tailscale_enabled, alert=self._alert_config):
            if not self._path_matches_rendered(cage_file.path, cage_file.content, mode=cage_file.mode):
                drift.append(f"{cage_file.path} missing or stale")
        if not self._daemon_posture_current():
            drift.append(f"{DOCKER_DAEMON_JSON_PATH} missing the hardening posture")
        if subprocess.run(
            ("systemctl", "is-active", "--quiet", "fail2ban"), check=False
        ).returncode != 0:
            drift.append("fail2ban is not running")
        # A jail can be enabled, reloaded, and still dark (B4 rollout: the
        # inherited systemd backend read the journal, not our log file). The
        # config-file check above cannot see that; this one can.
        try:
            monitored = subprocess.run(
                ("fail2ban-client", "get", "traefik", "logpath"),
                check=False,
                capture_output=True,
                text=True,
            ).stdout
        except FileNotFoundError:
            # No CLI means the jail cannot be tailing anything (bare test
            # machines ride this lane; the apt step owns installation).
            monitored = ""
        if TRAEFIK_ACCESS_LOG_PATH not in monitored:
            drift.append("traefik jail is not tailing the edge access log")
        return tuple(drift)

    def _tailnet_ufw_drift(self, status: str) -> list[str]:
        """ADR 0036: the per-interface tailnet posture, in both directions.

        A control-plane network needs its blanket interface allow; a data-only
        network needs the management trio denied on that same interface. A
        stale row of the wrong kind is as much drift as a missing one — the
        toggle flip lands here, so the plan-neutral cage lane (ADR 0029)
        re-renders the posture on the next real pass instead of waiting for an
        operator to force the preflight phase by hand.
        """
        if not self._tailscale_enabled and not self._tailnet_ifaces:
            return []
        drift: list[str] = []
        ifaces: list[tuple[str, bool]] = []
        if self._tailscale_enabled:
            # tailscale0 only exists when a join network owns the host daemon;
            # a hosted-only box still carries its namespace lanes' veth postures.
            ifaces.append(("tailscale0", self._tailscale0_control_plane))
        ifaces.extend(self._tailnet_ifaces)
        for iface, control_plane in ifaces:
            if control_plane:
                if not ufw_status_has_iface_allow(status, iface):
                    drift.append(f"{iface} interface allow missing")
                continue
            missing = [
                port for port in MANAGEMENT_PORTS if not ufw_status_has_iface_deny(status, iface, port)
            ]
            if missing:
                ports = ", ".join(str(port) for port in missing)
                drift.append(f"{iface} management deny missing for {ports}")
        return drift

    def apply_cage(self) -> None:
        if self._cage_disabled:
            return
        # Lockout ordering (man ufw(8)): every allow lands BEFORE enable.
        for command in ufw_pre_enable_commands(
            tailscale_enabled=self._tailscale_enabled,
            tailscale0_control_plane=self._tailscale0_control_plane,
            tailnet_ifaces=self._tailnet_ifaces,
        ):
            self._run_privileged_command(command, failure_detail=f"applying {' '.join(command)}")
        # Edge allows BEFORE daemon surgery: the rollout measured that a
        # failed docker restart between enable and the edge allows strands
        # the whole cage default-deny (every door 530) — the firewall must
        # be complete before the riskiest mutation.
        for command in ufw_edge_commands():
            self._run_privileged_command(command, failure_detail=f"applying {' '.join(command)}")
        self._apply_daemon_posture()
        self._run_privileged_command(
            ("install", "-m", "0755", "-d", TRAEFIK_ACCESS_LOG_DIR),
            failure_detail="creating the edge access log directory",
        )
        # fail2ban tails the access log from day one; the shared dynamic dir
        # is root-owned, so the file must exist before the jail starts. ADR
        # 0033: 0600, not 0644 — the old world-readable posture dated from a
        # "the tailer needs read" assumption that the box disproved (noble's
        # fail2ban unit has no User=; it runs as root, the fail2ban system
        # user does not even exist here). Client IPs are personal data; they
        # now stay root-only, matching acme.json next door.
        self._run_privileged_command(
            ("touch", TRAEFIK_ACCESS_LOG_PATH),
            failure_detail="creating the edge access log",
        )
        self._run_privileged_command(
            ("chmod", ACCESS_LOG_MODE, TRAEFIK_ACCESS_LOG_PATH),
            failure_detail="setting the edge access log mode",
        )
        for cage_file in cage_files(tailscale_enabled=self._tailscale_enabled, alert=self._alert_config):
            self._write_cage_file(cage_file.path, cage_file.mode, cage_file.content)
        if self._alert_config is None:
            # A mail target that disappeared (operator opt-out) must take the
            # stale cron + script with it, or the old posture keeps mailing.
            self._run_privileged_command(
                ("rm", "-f", ALERT_SCRIPT_PATH, ALERT_CRON_PATH),
                failure_detail="removing a stale alert lane",
            )
        self._run_privileged_command(
            ("systemctl", "daemon-reload"),
            failure_detail="reloading systemd units after writing the cage unit",
        )
        self._run_privileged_command(
            ("systemctl", "enable", "--now", "dokploy-wizard-cage"),
            failure_detail="enabling the DOCKER-USER cage unit",
        )
        # A oneshot with RemainAfterExit stays "active" after its first run,
        # so enable --now alone never re-executes a REWRITTEN script (box
        # measured: the v6 twin sat unapplied until a restart). The rules are
        # idempotent; restart every apply is the honest convergence.
        self._run_privileged_command(
            ("systemctl", "restart", "dokploy-wizard-cage"),
            failure_detail="restarting the DOCKER-USER cage unit",
        )
        # ADR 0033 report lane: the static viewer over the cage's own log.
        # httpd serves loopback + tailnet only (ufw never allows 8124 from
        # public); the timer regenerates the page hourly-ish.
        self._run_privileged_command(
            ("systemctl", "enable", "--now", "dokploy-wizard-report-httpd"),
            failure_detail="starting the report httpd",
        )
        self._run_privileged_command(
            ("systemctl", "enable", "--now", "dokploy-wizard-report.timer"),
            failure_detail="enabling the report timer",
        )
        self._run_privileged_command(
            ("systemctl", "enable", "--now", "fail2ban"),
            failure_detail="starting and enabling fail2ban",
        )
        self._run_privileged_command(
            ("fail2ban-client", "reload"),
            failure_detail="reloading fail2ban jails",
        )

    def _apply_daemon_posture(self) -> None:
        path = pathlib.Path(DOCKER_DAEMON_JSON_PATH)
        existing: dict[str, object] = {}
        if path.exists():
            loaded = json.loads(path.read_text(encoding="utf-8") or "{}")
            if isinstance(loaded, dict):
                existing = loaded
        rendered = render_daemon_posture(existing)
        if path.exists() and path.read_text(encoding="utf-8") == rendered:
            return
        self._run_privileged_command(
            ("tee", DOCKER_DAEMON_JSON_PATH),
            failure_detail="writing the Docker daemon posture",
            input_text=rendered,
        )
        self._run_privileged_command(
            ("systemctl", "restart", "docker"),
            failure_detail="restarting Docker to apply the daemon posture",
        )

    def _daemon_posture_current(self) -> bool:
        path = pathlib.Path(DOCKER_DAEMON_JSON_PATH)
        if not path.exists():
            return False
        try:
            loaded = json.loads(path.read_text(encoding="utf-8") or "{}")
        except (ValueError, OSError):
            return False
        return isinstance(loaded, dict) and loaded.get("live-restore") is not True and loaded.get(
            "userland-proxy"
        ) is False

    def _path_matches_rendered(self, path: str, content: str, *, mode: str) -> bool:
        import pathlib
        import stat as stat_module

        candidate = pathlib.Path(path)
        if not candidate.exists():
            return False
        if candidate.read_text(encoding="utf-8") != content:
            return False
        try:
            mode_bits = stat_module.S_IMODE(candidate.stat().st_mode)
        except OSError:
            return False
        return mode_bits == int(mode, 8)

    def _write_cage_file(self, path: str, mode: str, content: str) -> None:
        if self._path_matches_rendered(path, content, mode=mode):
            return
        # Fresh-host measured (first from-zero TUI proof, 2026-12-16): tee
        # dies on a parent that only older boxes have (/var/lib/dokploy-wizard
        # was a leftover on the reference box). Create it every pass; install
        # -d is the same idempotent shape the access-log dir already uses.
        self._run_privileged_command(
            ("install", "-m", "0755", "-d", posixpath.dirname(path)),
            failure_detail=f"creating the parent directory for {path}",
        )
        self._run_privileged_command(
            ("tee", path),
            failure_detail=f"writing {path}",
            input_text=content,
        )
        self._run_privileged_command(
            ("chmod", mode, path),
            failure_detail=f"setting {path} mode",
        )

    def _run_capture(self, command: tuple[str, ...]) -> str:
        argv = list(_privileged_command(command))
        result = subprocess.run(argv, check=False, capture_output=True, text=True)
        return f"{result.stdout}\n{result.stderr}"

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
    cage_status, cage_detail = assess_host_cage(backend=backend)
    checks.append(
        HostPrerequisiteCheck(name=CAGE_CHECK_NAME, status=cage_status, detail=cage_detail)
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
        and cage_status == "pass"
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
    if cage_status == "fail":
        notes.append(
            "The ADR 0029 host cage will be converged: ufw allow-before-enable (ssh limit,"
            " tailscale0, 80/443 tcp + 443 udp), the DOCKER-USER raw-:3000 drop unit,"
            " fail2ban jails (sshd + edge on the DOCKER-USER chain), and the apt/daemon"
            " hardening files."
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
    if any(check.name == CAGE_CHECK_NAME and check.status == "fail" for check in assessment.checks):
        backend.apply_cage()


def converge_host_cage(
    *,
    raw_env: RawEnvInput,
    dry_run: bool = False,
    backend_factory: Callable[[RawEnvInput], HostPrerequisiteBackend] | None = None,
) -> dict[str, object]:
    """ADR 0029: the cage converges on EVERY real pass, host_swap-style.

    Install passes already saw the cage inside the prerequisite remediation
    (which orders the package install first); modify and rerun passes land
    here instead — the lane is plan-neutral by construction and respects
    the HOST_CAGE_DISABLE brake. Cage packages are ensured here too so a
    modify on a pre-cage box converges in one pass. The factory is injected
    by the CLI so test seams that patch the backend class still seal this
    lane.
    """
    factory = backend_factory or UbuntuAptHostPrerequisiteBackend
    backend = factory(raw_env)
    if backend.cage_disabled():
        return {"outcome": "disabled", "drift": []}
    drift = list(backend.cage_drift())
    if not drift:
        return {"outcome": "noop", "drift": []}
    if dry_run:
        return {"outcome": "dry_run", "drift": drift}
    missing = [name for name in HOST_CAGE_APT_PACKAGES if not backend.package_installed(name)]
    if missing:
        backend.install_packages(tuple(missing))
    backend.apply_cage()
    after = list(backend.cage_drift())
    return {"outcome": "applied" if not after else "drifted_after_apply", "drift": after}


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
