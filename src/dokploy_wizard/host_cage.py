# ruff: noqa: E501
"""ADR 0029 host cage: UFW + DOCKER-USER + fail2ban + unattended-upgrades.

The tunnel era promised 'no published ports' and never enforced it — the box
measured UFW inactive, :80/:443/:3000 public, DOCKER-USER empty (2026-12-13,
docs/plans/direct-ingress-host-cage-cf-autoconfig.md). Direct grey-cloud
ingress ships the cage with it, because the ADR-0023 hardening clause says
the firewall layer is the sanctioned control point (Dokploy publishes
host-mode with no loopback option). Everything here is idempotent: the
remediation lane re-applies every pass and converges.

Measured rails baked into the renders (do not 'clean up' without re-measuring):

* noble's ``jail.d/defaults-debian.conf`` forces ``banaction=nftables`` — an
  INPUT-only table blind to Docker's FORWARD path — so the override MUST
  land in ``jail.d/defaults-debian.local`` (the .local variant of the SAME
  basename, not an arbitrary .local file) plus our own jail file;
* OpenSSH 9.8+ logs failures with ``_SYSTEMD_UNIT=ssh.service`` while the
  shipped filter matches ``sshd.service`` literally — the journalmatch fix
  below is the difference between a live jail and one that sees zero records;
* bans ride the UFW action so they land as persisted ``ufw status`` rules
  (survive reload/reboot, operator-visible); ``kill-mode=ss`` tears the
  banned IP's live sessions instead of letting them ride ESTABLISHED;
* the raw :3000 drop lives in DOCKER-USER (the chain Docker jumps to FIRST,
  before its own ACCEPT rules, and UFW's MANAGE_BUILTINS=never keeps that
  jump across reloads — deb-verified ufw-framework(8)), so the panel keeps
  answering Traefik's path while off-box clients see nothing on :3000.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal, Protocol

CAGE_CHECK_NAME = "host_cage"

FAILO2BAN_DEFAULTS_PATH = "/etc/fail2ban/jail.d/defaults-debian.local"
FAILO2BAN_JAILS_PATH = "/etc/fail2ban/jail.d/dokploy-wizard.local"
FAILO2BAN_TRAEFIK_FILTER_PATH = "/etc/fail2ban/filter.d/dokploy-wizard-traefik.conf"
# The access log lives in Dokploy's watched dynamic dir: the box measured the
# dir bind-mounted at the SAME path inside the container, so one location
# serves Traefik (writer), fail2ban (tailer), and logrotate (rotator).
TRAEFIK_ACCESS_LOG_PATH = "/etc/dokploy/traefik/dynamic/wizard-access.log"
LOGROTATE_TRAEFIK_PATH = "/etc/logrotate.d/dokploy-wizard-traefik"
TRAEFIK_ACCESS_LOG_DIR = "/etc/dokploy/traefik/dynamic"
DOCKER_USER_SCRIPT_PATH = "/usr/local/sbin/dokploy-wizard-cage.sh"
CAGE_SERVICE_UNIT_PATH = "/etc/systemd/system/dokploy-wizard-cage.service"
APT_AUTO_UPGRADES_PATH = "/etc/apt/apt.conf.d/20auto-upgrades"
APT_UNATTENDED_LOCAL_PATH = "/etc/apt/apt.conf.d/52unattended-upgrades-local"
DOCKER_DAEMON_JSON_PATH = "/etc/docker/daemon.json"
PANEL_RAW_PORT = 3000
TAILNET_CIDR = "100.64.0.0/10"
SSHD_MAX_RETRY = "5"
SSHD_FINDTIME = "10m"
SSHD_BANTIME = "1h"
EDGE_MAX_RETRY = "20"
EDGE_FINDTIME = "10m"
EDGE_BANTIME = "1h"


@dataclass(frozen=True)
class CageFile:
    """One rendered cage artifact: path, mode, exact bytes."""

    path: str
    mode: str
    content: str

    def sha256_hex(self) -> str:
        import hashlib

        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()


class HostCageBackend(Protocol):
    """The cage's surface on the host backend (implemented by
    UbuntuAptHostPrerequisiteBackend alongside the prereq methods)."""

    def cage_drift(self) -> tuple[str, ...]:
        """Empty when the cage is fully converged; otherwise one line per
        broken invariant."""
        ...

    def apply_cage(self) -> None: ...


def ufw_pre_enable_commands(*, tailscale_enabled: bool) -> tuple[tuple[str, ...], ...]:
    """Lockout-safe ordering (man ufw(8) REMOTE MANAGEMENT): every allow
    lands BEFORE enable, so the default-deny flip can never strand the
    session that is doing the work."""
    commands: list[tuple[str, ...]] = [
        ("ufw", "allow", "22/tcp"),
        ("ufw", "limit", "22/tcp"),  # 6 connections / 30s, documented
    ]
    if tailscale_enabled:
        commands.append(("ufw", "allow", "in", "on", "tailscale0"))
    commands.append(("ufw", "--force", "enable"))
    return tuple(commands)


def ufw_edge_commands() -> tuple[tuple[str, ...], ...]:
    """Public ingress ports; 443/udp because Dokploy publishes HTTP/3."""
    return (
        ("ufw", "allow", "80/tcp"),
        ("ufw", "allow", "443/tcp"),
        ("ufw", "allow", "443/udp"),
    )


def render_fail2ban_defaults() -> str:
    """The .local twin of Debian's shipped defaults: override the INPUT-only
    nftables banaction with the UFW action (persisted, visible, kill-mode
    ss so banned IPs lose live sessions), keep the journald backend."""
    return (
        "# dokploy-wizard (ADR 0029): override jail.d/defaults-debian.conf.\n"
        "# The shipped banaction is nftables — a separate inet table on INPUT\n"
        "# only, blind to Docker's FORWARD path. UFW's action writes ordinary\n"
        "# persisted rules (survive reload/reboot, visible in `ufw status`);\n"
        "# kill-mode=ss (iproute2 ss -K) ends live sessions of a banned IP.\n"
        "[DEFAULT]\n"
        "backend = systemd\n"
        "banaction = ufw[kill-mode=ss]\n"
        f"ignoreip = 127.0.0.0/8 ::1 {TAILNET_CIDR}\n"
        "# Persisted ban history; recidive stays disabled in v1 (the plan).\n"
        "dbpurgeage = 8d\n"
    )


def render_fail2ban_jails(*, tailscale_enabled: bool) -> str:
    tailscale_note = (
        f"# ignoreip carries {TAILNET_CIDR} so the tailnet can never be banned.\n"
        if tailscale_enabled
        else ""
    )
    return (
        "# dokploy-wizard (ADR 0029) jails.\n"
        "[sshd]\n"
        "enabled = true\n"
        "journalmatch = _SYSTEMD_UNIT=ssh.service\n"
        # OpenSSH 9.8+ emits _SYSTEMD_UNIT=ssh.service + _COMM=sshd-session;
        # the shipped filter matches sshd.service literally and sees nothing.
        f"maxretry = {SSHD_MAX_RETRY}\n"
        f"findtime = {SSHD_FINDTIME}\n"
        f"bantime = {SSHD_BANTIME}\n"
        "\n"
        "[traefik]\n"
        "enabled  = true\n"
        # The .local twin keeps backend=systemd for the journald jails, and
        # fail2ban 1.0.2 inherits [DEFAULT] per jail — a journal reader never
        # sees the JSON access log (measured at the B4 rollout: config alive,
        # jail born dark, "Jail 'traefik' uses systemd {}" in the log). File
        # tailing must be pinned for the edge jail.
        "backend  = polling\n"
        "port     = 80,443\n"
        "protocol = tcp\n"
        "filter   = dokploy-wizard-traefik\n"
        f"logpath  = {TRAEFIK_ACCESS_LOG_PATH}\n"
        # The edge is reached through Docker's DNAT, so bans must live on the
        # FORWARD path: the iptables lane's per-jail chain puts the f2b jump
        # at the top of DOCKER-USER (post-DNAT packets visible).
        "action   = iptables-multiport[name=traefik, port=\"%(port)s\", protocol=\"%(protocol)s\", chain=DOCKER-USER]\n"
        f"maxretry = {EDGE_MAX_RETRY}\n"
        f"findtime = {EDGE_FINDTIME}\n"
        f"bantime = {EDGE_BANTIME}\n"
        f"{tailscale_note}"
    )


def render_fail2ban_traefik_filter() -> str:
    """Traefik v3 JSON access-log lines: fail on 401/403 responses."""
    return (
        "# dokploy-wizard (ADR 0029): Traefik v3 JSON access log failures.\n"
        "# v3 field names are ClientHost / DownstreamStatus (v2-era community\n"
        "# filters reference renamed fields — ours matches the live shape).\n"
        "[Definition]\n"
        'failregex = ^.*"ClientHost":\\s*"<HOST>".*"DownstreamStatus":\\s*(401|403)\\b.*$\n'
        "ignoreregex =\n"
    )


def render_logrotate_traefik() -> str:
    return (
        "# dokploy-wizard (ADR 0029): fail2ban source for the edge.\n"
        "# Dokploy's own 'Requests' toggle trims to 1000 entries; this file is\n"
        "# ours, and Traefik reopens on SIGUSR1 (official log rotation doc).\n"
        f"{TRAEFIK_ACCESS_LOG_PATH} {{\n"
        "    weekly\n"
        "    rotate 4\n"
        "    compress\n"
        "    delaycompress\n"
        "    missingok\n"
        "    notifempty\n"
        "    create 0644 root root\n"
        "    postrotate\n"
        "        for pid in $(docker inspect -f '{{.State.Pid}}' $(docker ps --filter name=dokploy-traefik -q) 2>/dev/null); do\n"
        "            kill -USR1 \"$pid\" 2>/dev/null || true\n"
        "        done\n"
        "    endscript\n"
        "}\n"
    )


def render_docker_user_script() -> str:
    return (
        "#!/bin/sh\n"
        "# dokploy-wizard (ADR 0029): the raw :3000 drop.\n"
        "# Dokploy publishes the panel host-mode with no loopback option, so\n"
        "# the firewall layer is the only control point. DOCKER-USER is jumped\n"
        "# to before Docker's own ACCEPT rules (moby creates it empty and\n"
        "# never flushes it; UFW's MANAGE_BUILTINS=never keeps the jump across\n"
        "# reloads), and swarm ingress packets arrive here post-DNAT — which\n"
        "# is why the match rides conntrack's original destination port.\n"
        "# Traefik's own path to the panel bypasses the FORWARD chains, so\n"
        "# the panel keeps serving through the edge; only off-box :3000 dies.\n"
        "set -eu\n"
        "\n"
        "ensure_chain() {\n"
        "    iptables -n -L DOCKER-USER >/dev/null 2>&1 || iptables -N DOCKER-USER\n"
        "}\n"
        "\n"
        "drop_raw_panel() {\n"
        "    iptables -C DOCKER-USER -p tcp -m conntrack --ctorigdstport "
        f"{PANEL_RAW_PORT} ! -i lo -j DROP 2>/dev/null \\\n"
        "        || iptables -A DOCKER-USER -p tcp -m conntrack --ctorigdstport "
        f"{PANEL_RAW_PORT} ! -i lo -j DROP\n"
        "}\n"
        "\n"
        "ensure_chain\n"
        "drop_raw_panel\n"
    )


def render_cage_service_unit() -> str:
    return (
        "# dokploy-wizard (ADR 0029): re-apply the DOCKER-USER cage rules at\n"
        "# boot and after Docker (the script is idempotent by -C check).\n"
        "[Unit]\n"
        "Description=Dokploy Wizard host cage (DOCKER-USER rules)\n"
        "After=docker.service\n"
        "BindsTo=docker.service\n"
        "ReloadPropagatedFrom=docker.service\n"
        "\n"
        "[Service]\n"
        f"Type=oneshot\n"
        f"RemainAfterExit=yes\n"
        f"ExecStart={DOCKER_USER_SCRIPT_PATH}\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def render_apt_auto_upgrades() -> str:
    return (
        '// dokploy-wizard (ADR 0029): unattended security patches.\n'
        'APT::Periodic::Update-Package-Lists "1";\n'
        'APT::Periodic::Unattended-Upgrade "1";\n'
    )


def render_apt_unattended_local() -> str:
    return (
        "// dokploy-wizard (ADR 0029): sort after 50unattended-upgrades.\n"
        'Unattended-Upgrade::Automatic-Reboot "false";\n'
    )


def render_daemon_posture(existing: dict[str, object] | None) -> str:
    """Merge Dokploy's hardening posture into daemon.json — swarm-corrected.

    Dokploy's guide suggests ``live-restore: true``, but the box MEASURED
    otherwise during the B3 rollout (docker 29.10.1): ``failed to start
    cluster component: --live-restore daemon configuration is incompatible
    with swarm mode`` — Dokploy is always swarm, so the enforceable posture
    is live-restore explicitly FALSE (the swarm-compatible default, stated
    so an operator's ``true`` reads as drift we correct) plus
    userland-proxy false. Unknown operator keys ride through untouched.
    """
    merged: dict[str, object] = dict(existing or {})
    merged["live-restore"] = False
    merged["userland-proxy"] = False
    return json.dumps(merged, indent=2, sort_keys=True) + "\n"


def cage_files(*, tailscale_enabled: bool) -> tuple[CageFile, ...]:
    return (
        CageFile(FAILO2BAN_DEFAULTS_PATH, "0644", render_fail2ban_defaults()),
        CageFile(FAILO2BAN_JAILS_PATH, "0644", render_fail2ban_jails(tailscale_enabled=tailscale_enabled)),
        CageFile(FAILO2BAN_TRAEFIK_FILTER_PATH, "0644", render_fail2ban_traefik_filter()),
        CageFile(LOGROTATE_TRAEFIK_PATH, "0644", render_logrotate_traefik()),
        CageFile(DOCKER_USER_SCRIPT_PATH, "0755", render_docker_user_script()),
        CageFile(CAGE_SERVICE_UNIT_PATH, "0644", render_cage_service_unit()),
        CageFile(APT_AUTO_UPGRADES_PATH, "0644", render_apt_auto_upgrades()),
        CageFile(APT_UNATTENDED_LOCAL_PATH, "0644", render_apt_unattended_local()),
    )


def docker_user_drop_rule() -> tuple[str, ...]:
    """The exact rule the script renders, as iptables argv — used by the
    ready-probe (`iptables -C`) and by the live ban proof."""
    return (
        "iptables",
        "-C",
        "DOCKER-USER",
        "-p",
        "tcp",
        "-m",
        "conntrack",
        "--ctorigdstport",
        str(PANEL_RAW_PORT),
        "!",
        "-i",
        "lo",
        "-j",
        "DROP",
    )


def assess_host_cage(*, backend: HostCageBackend) -> tuple[Literal["pass", "fail"], str]:
    """One check summarizing the cage posture; the detail names the drift so
    operators see WHICH invariant moved (remediation converges regardless)."""
    drift = backend.cage_drift()
    if not drift:
        return (
            "pass",
            "host cage active: ufw enabled, DOCKER-USER panel drop applied, fail2ban jails live.",
        )
    return "fail", "host cage drift: " + "; ".join(drift)
