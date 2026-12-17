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

ADR 0033 widens the cage into a telemetry cage. The access log now carries
EVERY response (the statusCodes filter came off — the jail's failregex still
selects only 401/403, so ban semantics are unchanged while GoAccess gets the
full traffic stream), and size is bounded by logrotate ``maxsize`` instead of
a content filter: hourly poll, 64 MB cap, 6 rotations, compressed. The log
file is 0600 (client IPs were world-readable; the tailer is root —
box-measured: noble's fail2ban unit has no User= and the fail2ban system
user does not even exist on this box, so the old 0644 "for the tailer"
posture bought nothing). The DOCKER-USER drop gets an ip6tables twin so the
v6 half of the cage renders the same posture as the v4 half. The report lane
is a zero-resident viewer: a oneshot ``goaccess`` timer renders the log to
static HTML under ``/var/lib/dokploy-wizard/report`` and a foreground
busybox-httpd serves it on :8124 — loopback and tailnet only (ufw default
deny never learns 8124, the tailscale0 allow already covers the tailnet).
The alert lane is edge-triggered mail through the shared-core Postfix relay:
one mail when posture turns red, one all-clear when it heals, nothing in
between; an optional daily heartbeat line proves the box alive on request.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable, Literal, Protocol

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
# ADR 0033: the unfiltered edge log is bounded by rotation, not by a status
# filter — hourly poll, one rotation every 64 MB, six generations compressed
# (worst-case on-disk ~64 MB live + six small gz, far less in practice).
ACCESS_LOG_MODE = "0600"
ACCESS_LOG_MAX_SIZE = "64M"
ACCESS_LOG_ROTATE = 6
# ADR 0033 report lane: static viewer over the cage's own log. The httpd bind
# is 0.0.0.0 but ufw never allows :8124, so the public path dies at the
# default-deny and only loopback + tailscale0 (blanket allow) ever reach it.
REPORT_STATE_DIR = "/var/lib/dokploy-wizard/report"
REPORT_HTTPD_PORT = 8124
REPORT_SERVICE_UNIT_PATH = "/etc/systemd/system/dokploy-wizard-report.service"
REPORT_TIMER_UNIT_PATH = "/etc/systemd/system/dokploy-wizard-report.timer"
REPORT_HTTPD_UNIT_PATH = "/etc/systemd/system/dokploy-wizard-report-httpd.service"
GOACCESS_CONF_PATH = "/var/lib/dokploy-wizard/goaccess.conf"
# ADR 0033 alert lane: the script owns edge-trigger state under
# /var/lib/dokploy-wizard/alerts; cron drives --check every 15 minutes and an
# optional daily --heartbeat. Mail rides the shared-core Postfix container's
# own sendmail (measured: no host MTA, the relay container is internal-only,
# so docker-exec into it rather than opening a host listener).
ALERT_SCRIPT_PATH = "/usr/local/bin/dokploy-wizard-alert"
ALERT_CRON_PATH = "/etc/cron.d/dokploy-wizard-alert"
ALERT_STATE_DIR = "/var/lib/dokploy-wizard/alerts"
# The Traefik ACME store, read for cert-expiry posture by the alert probe and
# the `security` verb. Box-measured 2026-12-15: Dokploy's bundled Traefik
# points its acme storage at the file-provider *dynamic* dir (the same path
# edge_https.ACME_STORAGE_PATH writes into the resolver config), NOT the old
# bare traefik/acme.json. Probed at both locations at runtime (cheaper than
# assuming the vendor never moves it again) so a cert about to expire can
# never alert on a stale guess and stay silent — the whole point of the check.
ALERT_ACME_JSON_CANDIDATES: tuple[str, ...] = (
    "/etc/dokploy/traefik/dynamic/acme.json",
    "/etc/dokploy/traefik/acme.json",
)
# Back-compatible name (tests + the alert render keep referring to a single
# path); resolves to the first candidate that actually exists on the box.
ALERT_ACME_JSON_PATH = ALERT_ACME_JSON_CANDIDATES[0]


def resolve_acme_json_path() -> str:
    """The first ACME-store candidate present on this host (else the default).

    The alert script embeds the candidate list and picks at runtime; this is
    the package-side equivalent for the `security` verb, so a location drift
    (the vendor moved this file once already) never silences the cert check.
    """
    import os

    for candidate in ALERT_ACME_JSON_CANDIDATES:
        if os.path.exists(candidate):
            return candidate
    return ALERT_ACME_JSON_CANDIDATES[0]


# RFC 5737 TEST-NET-2: never routable on the public internet, never a real
# client IP, so the live ban proof can use it without collateral.
JAIL_PROOF_SOURCE_IP = "198.51.100.10"
JAIL_PROOF_REQUESTS = 21


@dataclass(frozen=True)
class AlertConfig:
    """Render inputs for the alert lane; None means the lane is not asked for.

    ADR 0033: there is no host list to render — the cert probe reads Traefik's
    own ACME store (ground truth for every certificate the box holds, wildcard
    included, and it only changes when renewal happens to notice)."""

    email: str
    sender: str
    heartbeat: bool = False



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


def ufw_pre_enable_commands(
    *,
    tailscale_enabled: bool,
    tailscale0_control_plane: bool = True,
    tailnet_ifaces: tuple[tuple[str, bool], ...] = (),
) -> tuple[tuple[str, ...], ...]:
    """Lockout-safe ordering (man ufw(8) REMOTE MANAGEMENT): every allow
    lands BEFORE enable, so the default-deny flip can never strand the
    session that is doing the work.

    ADR 0036 per-network control-plane toggles: the host-daemon interface
    keeps the blanket allow only when its network carries the control plane;
    otherwise the management trio (22, 3000, 8124) is DENIED interface-wide
    (guarded inserts, idempotent across re-runs). Namespace lanes add the
    blanket allow on their host-side veth when — only when — they carry the
    control plane; the DNAT side of that toggle lives in the netns setup
    script (tailscale/netns.py).
    """
    commands: list[tuple[str, ...]] = [
        ("ufw", "allow", "22/tcp"),
        ("ufw", "limit", "22/tcp"),  # 6 connections / 30s, documented
    ]
    if tailscale_enabled:
        if tailscale0_control_plane:
            commands.append(("ufw", "allow", "in", "on", "tailscale0"))
        else:
            commands.extend(tailnet_management_deny_commands(iface="tailscale0"))
    for iface, control_plane in tailnet_ifaces:
        if control_plane:
            commands.append(("ufw", "allow", "in", "on", iface))
        else:
            commands.extend(tailnet_management_deny_commands(iface=iface))
    commands.append(("ufw", "--force", "enable"))
    return tuple(commands)


def tailnet_management_deny_commands(*, iface: str) -> tuple[tuple[str, ...], ...]:
    """Idempotent guarded deny inserts for the management trio on one iface."""
    guards: list[tuple[str, ...]] = []
    for port in (22, 3000, 8124):
        guards.append(
            (
                "sh",
                "-c",
                (
                    f"ufw status | grep -qE '{_iface_deny_pattern(port, iface)}'"
                    f" || ufw insert 1 deny in on {iface} to any port {port} proto tcp"
                ),
            )
        )
    return tuple(guards)


def _iface_deny_pattern(port: int, iface: str) -> str:
    r"""The ``ufw status`` shape of one interface-scoped management deny.

    ``ufw status`` prints an interface-scoped rule with the interface in the
    To column, not beside the action: the reference box measured
    ``8123/tcp on tailscale0     DENY        Anywhere`` plus the ``(v6)``
    twin. A guard that looks for ``DENY IN … <iface>$`` never matches that
    and re-inserts the trio on every apply (ADR 0036 addendum), so the
    guard and the drift probe read this one shape. ``\s`` is the GNU-grep twin
    of ``[[:space:]]``, so one pattern serves both. Interface names are the
    deterministic lane names (``tailscale0``, ``v-<token>h``), never operator
    text, so they interpolate as-is.
    """
    return rf"^{port}/tcp( \(v6\))? on {iface}( \(v6\))?\s+DENY"


def ufw_status_has_iface_allow(status_text: str, iface: str) -> bool:
    """True when ufw already carries a blanket allow on one interface."""
    pattern = rf"^\s*\S+( \(v6\))? on {iface}( \(v6\))?\s+ALLOW"
    return re.search(pattern, status_text, re.M) is not None


def ufw_status_has_iface_deny(status_text: str, iface: str, port: int) -> bool:
    """True when ufw already denies one management port on one interface."""
    return re.search(_iface_deny_pattern(port, iface), status_text, re.M) is not None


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
        "# ADR 0033: the edge access log now carries EVERY response (the\n"
        "# statusCodes filter moved out of Traefik into the jail's failregex,\n"
        "# so GoAccess sees traffic while ban semantics stay 401/403-only).\n"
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
        "# dokploy-wizard (ADR 0029 + ADR 0033): fail2ban source for the edge.\n"
        "# ADR 0033: the accessLog statusCodes filter is gone (GoAccess wants\n"
        "# the full stream; the jail's failregex still narrows to 401/403), so\n"
        "# size is bounded here — hourly poll, rotate once the file crosses\n"
        "# 64 MB, six generations kept compressed. Dokploy's own 'Requests'\n"
        "# toggle trims to 1000 entries; this file is ours, and Traefik\n"
        "# reopens on SIGUSR1 (official log rotation doc).\n"
        f"{TRAEFIK_ACCESS_LOG_PATH} {{\n"
        "    hourly\n"
        f"    maxsize {ACCESS_LOG_MAX_SIZE}\n"
        f"    rotate {ACCESS_LOG_ROTATE}\n"
        "    compress\n"
        "    delaycompress\n"
        "    missingok\n"
        "    notifempty\n"
        f"    create {ACCESS_LOG_MODE} root root\n"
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
        "# dokploy-wizard (ADR 0029 + ADR 0033): the raw :3000 drop, both families.\n"
        "# Dokploy publishes the panel host-mode with no loopback option, so\n"
        "# the firewall layer is the only control point. DOCKER-USER is jumped\n"
        "# to before Docker's own ACCEPT rules (moby creates it empty and\n"
        "# never flushes it; UFW's MANAGE_BUILTINS=never keeps the jump across\n"
        "# reloads), and swarm ingress packets arrive here post-DNAT — which\n"
        "# is why the match rides conntrack's original destination port.\n"
        "# Traefik's own path to the panel bypasses the FORWARD chains, so\n"
        "# the panel keeps serving through the edge; only off-box :3000 dies.\n"
        "# ADR 0033: the v6 twin closes the principle gap — dokploy has no v6\n"
        "# listener today (measured: :3000 is v4-only), so v6 traffic can only\n"
        "# reach the panel if a future release dual-stacks it; the rule is\n"
        "# rendered NOW so that future never has an open DOCKER-USER.\n"
        "set -eu\n"
        "\n"
        "ensure_chain() {\n"
        "    \"$1\" -n -L DOCKER-USER >/dev/null 2>&1 || \"$1\" -N DOCKER-USER\n"
        "}\n"
        "\n"
        "drop_raw_panel() {\n"
        "    \"$1\" -C DOCKER-USER -p tcp -m conntrack --ctorigdstport "
        f"{PANEL_RAW_PORT} ! -i lo -j DROP 2>/dev/null \\\n"
        f"        || \"$1\" -A DOCKER-USER -p tcp -m conntrack --ctorigdstport "
        f"{PANEL_RAW_PORT} ! -i lo -j DROP\n"
        "}\n"
        "\n"
        "ensure_chain iptables\n"
        "drop_raw_panel iptables\n"
        "if command -v ip6tables >/dev/null 2>&1; then\n"
        "    ensure_chain ip6tables\n"
        "    drop_raw_panel ip6tables\n"
        "fi\n"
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


# -- ADR 0033: report lane (zero-resident static viewer) ----------------------


GOACCESS_LOG_FORMAT_TEMPLATE = (
    '{"ClientAddr":"%^","ClientHost":"%h","ClientPort":"%^","ClientUsername":"%^",'
    '"DownstreamContentSize":"%b","DownstreamStatus":"%s","Duration":"%T",'
    '"OriginContentSize":"%^","OriginDuration":"%^","OriginStatus":"%^","Overhead":"%^",'
    '"RequestAddr":"%^","RequestContentSize":"%^","RequestCount":"%^","RequestHost":"%v",'
    '"RequestMethod":"%m","RequestPath":"%U","RequestPort":"%^","RequestProtocol":"%H",'
    '"RequestScheme":"%^","RetryAttempts":"%^","RouterName":"%^","ServiceAddr":"%^",'
    '"ServiceName":"%^","ServiceURL":"%^","StartLocal":"%^","StartUTC":"%^",'
    '"TLSCipher":"%^","TLSVersion":"%^","entryPointName":"%^","level":"%^","msg":"%^",'
    '"time":"%dT%tZ"}'
)


def render_goaccess_conf() -> str:
    """Traefik JSON -> GoAccess, measured on noble's goaccess 1.8.1 (ADR 0033
    addendum): auto-`log-format JSON` only understands standard keys
    (Traefik's ClientHost made it cry "IPv4/6 is required"), and its JSON
    template parser matches TOKENS POSITIONALLY — so the template mirrors
    Traefik's full, stable key order verbatim, %^ skipping what the report
    does not plot. The timestamp splits as %dT%tZ around the RFC3339 parts
    (%x stubbornly refuses this shape; %d%^%t reads the directives as NULL).
    """
    return (
        "# dokploy-wizard (ADR 0033): Traefik access-log JSON recipe.\n"
        "# Positional template — regenerate alongside Traefik's schema.\n"
        "date-format %Y-%m-%d\n"
        "time-format %H:%M:%S\n"
        f"log-format {GOACCESS_LOG_FORMAT_TEMPLATE}\n"
    )


def render_report_service_unit() -> str:
    """Oneshot: parse the (now unfiltered) edge access log into one static
    page. GoAccess runs, exits, and costs nothing until the timer next fires
    — the whole 'dashboard' is a file, exactly the constraint ADR 0033 set."""
    return (
        "# dokploy-wizard (ADR 0033): static traffic/threat report generator.\n"
        "[Unit]\n"
        "Description=Dokploy Wizard edge traffic report (GoAccess)\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStartPre=/usr/bin/install -d -m 0755 {REPORT_STATE_DIR}\n"
        f"ExecStartPre=/usr/bin/install -d -m 0700 {REPORT_STATE_DIR}/.goaccess\n"
        "ExecStart=/usr/bin/goaccess "
        f"{TRAEFIK_ACCESS_LOG_PATH} --no-global-config --config-file={GOACCESS_CONF_PATH} "
        f"--db-path={REPORT_STATE_DIR}/.goaccess "
        f"--output={REPORT_STATE_DIR}/index.html\n"
        "Nice=10\n"
        "IOSchedulingClass=idle\n"
    )


def render_report_timer_unit() -> str:
    """Boot-catchup shape: fire two minutes after boot (a host that slept
    through hours still gets a fresh page) and one hour after each completed
    run — freshness within the hour, no wall-clock stampede, no Persistent
    replay pile-up."""
    return (
        "# dokploy-wizard (ADR 0033): regenerate the report hourly-ish.\n"
        "[Unit]\n"
        "Description=Dokploy Wizard edge traffic report timer\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=2min\n"
        "OnUnitInactiveSec=1h\n"
        "AccuracySec=10min\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_report_httpd_unit() -> str:
    """busybox httpd in foreground. It binds 0.0.0.0 on purpose: ufw never
    learns 8124, so the public path dies at the default-deny while the
    tailscale0 blanket allow (cage-rendered when tailscale is on) makes the
    page reachable from the tailnet. ~1 MB RSS, static files only."""
    return (
        "# dokploy-wizard (ADR 0033): serve the static report (loopback + tailnet\n"
        "# only — ufw has no allow for 8124; the tailnet rides the blanket\n"
        "# tailscale0 allow).\n"
        "[Unit]\n"
        "Description=Dokploy Wizard report httpd (busybox)\n"
        "After=network-online.target\n"
        "Documentation=man:busybox(1)\n"
        "\n"
        "[Service]\n"
        f"ExecStart=/usr/bin/busybox httpd -f -p {REPORT_HTTPD_PORT} "
        f"-h {REPORT_STATE_DIR} -u nobody:nogroup\n"
        "Restart=on-failure\n"
        "RestartSec=5s\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


# -- ADR 0033: alert lane (edge-triggered mail, no monitor box) ---------------


_ALERT_SCRIPT_TEMPLATE = """#!/bin/bash
# dokploy-wizard (ADR 0033): edge-triggered posture mail through the shared-core
# relay. One mail when posture turns red, one all-clear when it heals, nothing
# in between. Mail rides `docker exec <postfix> sendmail` — measured: the box
# has no host MTA and the relay container publishes no host port, and this
# keeps the alert lane at zero new listeners and zero new packages.
set -u
STATE_DIR="__STATE_DIR__"
# The ACME store moved once already (bare traefik/acme.json -> the dynamic
# dir), so the probe picks the first readable candidate at runtime rather than
# trusting a baked path — a stale guess would silence the cert check forever.
ACME_JSON=""
for candidate in __ACME_JSON_CANDIDATES__; do
  if [ -r "$candidate" ]; then ACME_JSON="$candidate"; break; fi
done
TO="__EMAIL__"
FROM="__SENDER__"
HOSTNAME_LABEL="$(hostname -f 2>/dev/null || hostname)"
DISK_LIMIT=90
CERT_WARN_DAYS=30
mkdir -p "$STATE_DIR"
exec 9>"$STATE_DIR/lock"
flock -n 9 || exit 0

red=()
disk=$(df -P / | awk 'NR==2 {gsub("%","",$5); print $5}')
if [ "${disk:-0}" -ge "$DISK_LIMIT" ]; then red+=("disk ${disk}% used on /"); fi
sec=$(LANG=C apt-get -s upgrade 2>/dev/null | awk '/^Inst/' | grep -c security)
if [ "${sec:-0}" -gt 0 ]; then red+=("security updates pending: ${sec}"); fi
ufw status 2>/dev/null | grep -q "Status: active" || red+=("ufw inactive (cage down: every port is exposed)")
systemctl is-active --quiet fail2ban || red+=("fail2ban inactive")
systemctl is-active --quiet docker || red+=("docker inactive")
# Cert health reads Traefik's ACME store directly: ground truth for every
# cert the box holds (wildcards included), with no DNS or TLS round-trip and
# no dependence on a rendered host list going stale between passes. This
# Dokploy-bundled Traefik writes NO notAfter/issuedAt JSON field (measured
# 2026-12-15), so the expiry is read from the leaf certificate with stdlib ssl
# — no cryptography, no openssl subprocess in the cron probe — falling back to
# the JSON field when a build does carry one.
if [ -n "$ACME_JSON" ] && [ -r "$ACME_JSON" ]; then
  expiring=$(python3 - "$ACME_JSON" "$CERT_WARN_DAYS" <<'PYEOF'
import base64, datetime, json, os, ssl, sys, tempfile


def leaf_pem(blob):
    if not isinstance(blob, str):
        return None
    try:
        raw = base64.b64decode(blob, validate=True)
    except Exception:
        return None
    start = raw.find(b"-----BEGIN CERTIFICATE-----")
    stop = raw.find(b"-----END CERTIFICATE-----")
    if start == -1 or stop == -1:
        return None
    return raw[start : stop + len(b"-----END CERTIFICATE-----")]


def not_after(entry):
    after = entry.get("notAfter")
    if isinstance(after, str) and after:  # some Traefik builds carry it
        return after
    pem = leaf_pem(entry.get("certificate"))
    if pem is None:
        return None
    handle = tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False)
    try:
        handle.write(pem)
        handle.close()
        return ssl._ssl._test_decode_cert(handle.name).get("notAfter")
    except Exception:
        return None
    finally:
        os.unlink(handle.name)


def parse(value):
    if not value:
        return None
    text = str(value).strip()
    for suffix in (" GMT", " UTC"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    try:  # openssl %c: "Mar 14 20:29:48 2027"
        return datetime.datetime.strptime(text, "%b %d %H:%M:%S %Y").replace(
            tzinfo=datetime.timezone.utc
        )
    except ValueError:
        pass
    try:  # ISO-8601, for builds that emit it
        return datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


limit = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=int(sys.argv[2]))
try:
    data = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    print("acme-store-unreadable")
    raise SystemExit
seen = False
for resolver in (data.values() if isinstance(data, dict) else []):
    if not isinstance(resolver, dict):
        continue
    for entry in resolver.get("Certificates", []) or []:
        if not isinstance(entry, dict):
            continue
        domain = entry.get("domain") if isinstance(entry.get("domain"), dict) else {}
        main = domain.get("main") or "?"
        seen = True
        when = parse(not_after(entry))
        if when is None:
            print(f"{main}\\tunparsable-notAfter")
            continue
        if when < limit:
            print(f"{main}\\t{when.date().isoformat()}")
if not seen:
    print("acme-store-empty")
PYEOF
) || expiring="acme-store-probe-failed"
  if [ -n "$expiring" ]; then
    while IFS=$'\\t' read -r host when; do
      [ -n "$host" ] || continue
      red+=("tls cert expiring soon (${when}): ${host}")
    done <<< "$expiring"
  fi
fi

send_mail() {
  local subject="$1" body="$2" cid="" candidate svc
  # The shared-core relay service is named `<stack>-shared-postfix` (the
  # planner owns the suffix; box-measured: an exact `postfix` label filter
  # matched nothing and every mail skipped silently).
  for candidate in $(docker ps -q 2>/dev/null); do
    svc=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$candidate" 2>/dev/null)
    case "$svc" in *shared-postfix) cid="$candidate"; break;; esac
  done
  if [ -z "$cid" ]; then
    logger -t dokploy-wizard-alert "no relay container; skipped mail: $subject"
    return
  fi
  { printf 'From: %s\\nTo: %s\\nSubject: %s\\nX-Mailer: dokploy-wizard\\n\\n%s\\n' "$FROM" "$TO" "$subject" "$body" \\
    | docker exec -i "$cid" /usr/sbin/sendmail -t -i
  } 2>>"$STATE_DIR/mail.err" || logger -t dokploy-wizard-alert "relay refused mail: $subject"
}

dump_posture() {
  printf 'host: %s\\n' "$HOSTNAME_LABEL"
  printf 'disk: %s%% used on /\\n' "${disk:-?}"
  printf 'pending security updates: %s\\n' "${sec:-0}"
  printf 'ufw: %s\\n' "$(ufw status 2>/dev/null | head -n1)"
  printf 'fail2ban: %s\\n' "$(systemctl is-active fail2ban 2>/dev/null)"
  printf 'bans now: sshd=%s traefik=%s\\n' \\
    "$(fail2ban-client status sshd 2>/dev/null | awk -F: '/Currently banned/{gsub(/[ \\t]/,"",$2); print $2}')" \\
    "$(fail2ban-client status traefik 2>/dev/null | awk -F: '/Currently banned/{gsub(/[ \\t]/,"",$2); print $2}')"
}

mode="${1:---check}"
if [ "$mode" = "--send" ]; then
  # Explicit single-shot notice for sibling lanes (pin adoptions, snapshot
  # failures). Body arrives on stdin; the subject is argv[2].
  subject="${2:-dokploy-wizard notice}"
  body="$(cat)"
  send_mail "$subject" "$body"
  exit 0
fi
if [ "$mode" = "--heartbeat" ]; then
  if [ "${#red[@]}" -eq 0 ]; then
    send_mail "[daily] ${HOSTNAME_LABEL}: green" "heartbeat — $(dump_posture)"
  else
    send_mail "[ALERT] ${HOSTNAME_LABEL}: red" "$(printf '%s\\n' "${red[@]}")"
  fi
  exit 0
fi

now="$(printf '%s\\n' "${red[@]:-}" | sed '/^$/d' | sort)"
prev="$(cat "$STATE_DIR/last-red" 2>/dev/null || true)"
if [ "$now" != "$prev" ]; then
  if [ -n "$now" ]; then
    send_mail "[ALERT] ${HOSTNAME_LABEL}: posture red" "$now"$'\\n'"$(dump_posture)"
  else
    send_mail "[ALL CLEAR] ${HOSTNAME_LABEL}: posture green" "$(dump_posture)"
  fi
  printf '%s' "$now" > "$STATE_DIR/last-red"
fi
"""


def render_alert_script(config: AlertConfig) -> str:
    body = _ALERT_SCRIPT_TEMPLATE
    body = body.replace("__STATE_DIR__", ALERT_STATE_DIR)
    body = body.replace(
        "__ACME_JSON_CANDIDATES__",
        " ".join(f'"{c}"' for c in ALERT_ACME_JSON_CANDIDATES),
    )
    body = body.replace("__EMAIL__", config.email)
    body = body.replace("__SENDER__", config.sender)
    return body


def render_alert_cron(*, heartbeat: bool) -> str:
    lines = [
        "# dokploy-wizard (ADR 0033): posture probe; edge-triggered mail.",
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        f"*/15 * * * * root {ALERT_SCRIPT_PATH} --check",
    ]
    if heartbeat:
        lines.append(f"30 6 * * * root {ALERT_SCRIPT_PATH} --heartbeat")
    return "\n".join(lines) + "\n"


# -- ADR 0033: live jail proof ------------------------------------------------


def _post_from_source(url: str, source_ip: str) -> int:
    """One POST bound to ``source_ip``; returns the response status.

    http.client rather than curl: Ubuntu's curl 8.5 build ships WITHOUT
    --local-ip/--local-address (box-measured: the options are rejected at
    usage), so a curl-bound proof traffic can silently never leave the box.
    The stdlib connection takes ``source_address`` directly, verifies the
    edge's real certificate along the way, and hands back the status code
    the jail is supposed to count.
    """
    import http.client
    import ssl
    from urllib.parse import urlparse

    parsed = urlparse(url)
    context = ssl.create_default_context()
    conn = http.client.HTTPSConnection(
        parsed.hostname or "",
        port=parsed.port or 443,
        timeout=10,
        source_address=(source_ip, 0),
        context=context,
    )
    try:
        conn.request(
            "POST",
            parsed.path or "/",
            body=b"{}",
            headers={"Host": parsed.netloc, "Content-Type": "application/json"},
        )
        response = conn.getresponse()
        response.read()
        return int(response.status)
    finally:
        conn.close()


def _latest_failure_source(run: Callable[..., Any], log_path: str, *, tail_lines: int = 64) -> str:
    """ClientHost of the newest 401/403 line in the wizard access log.

    The jail's own witness: whatever the edge LOGGED is what the jail will
    ban, so the proof polls that subject instead of the bind it asked for
    (box-measured: docker's blanket MASQUERADE turns every locally fired
    connection into a bridge gateway). Empty string when the tail holds no
    parseable failure line.
    """
    tail = run("tail", "-n", str(tail_lines), log_path)
    for line in reversed(tail.stdout.splitlines()):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("DownstreamStatus") in (401, 403):
            host = record.get("ClientHost")
            if isinstance(host, str) and host:
                return host
    return ""


def prove_traefik_jail(
    *,
    url: str,
    method: str = "POST",
    source_ip: str = JAIL_PROOF_SOURCE_IP,
    requests: int = JAIL_PROOF_REQUESTS,
    sleeper: Callable[[float], None] = time.sleep,
    runner: Callable[..., Any] = subprocess.run,
    poster: Callable[[str, str], int] = _post_from_source,
    poll_limit: int = 24,
) -> tuple[bool, list[str]]:
    """Drive the traefik jail end-to-end from the box itself.

    The run binds a throwaway RFC 5737 TEST-NET address to the default-route
    interface (best-effort identity) and fires ``requests`` POSTs at the
    public edge — then, box-measured, it learns the arrival source from the
    access log instead of trusting the bind: Docker's blanket
    ``POSTROUTING -o br-* --src-type LOCAL -j MASQUERADE`` rewrites EVERY
    locally-originated connection to the bridge gateway (the first live run
    "failed to ban" while the jail had actually banned 172.18.0.1, twice).
    Deriving the banned subject from the freshest log line keeps the proof
    correct on host-network and bridge topologies alike, and the ban lands
    on a docker-internal gateway at worst — never the operator, and self-
    cleaned either way. The run asserts the ban in the jail status AND the
    f2b-traefik jump in DOCKER-USER (first-ban chain creation was the whole
    unknown). Returns (proven, step receipts).
    """
    receipts: list[str] = []

    def run(*argv: str) -> Any:
        # argv travels as ONE sequence arg: subprocess.run's second
        # positional is bufsize, so star-expanding here is a TypeError
        # (box-measured on the first live proof).
        return runner(list(argv), capture_output=True, text=True, timeout=60, check=False)

    route = run("ip", "route", "get", "1.1.1.1")
    parts = route.stdout.split()
    iface = parts[parts.index("dev") + 1] if "dev" in parts[:-1] else ""
    if not iface:
        return False, ["could not resolve the default-route interface"]
    add = run("ip", "addr", "add", f"{source_ip}/32", "dev", iface)
    if add.returncode != 0:
        return False, [f"ip addr add failed: {add.stderr.strip() or add.stdout.strip()}"]
    receipts.append(f"source {source_ip} bound on {iface}")
    subject = source_ip  # may be re-learned from the log; cleanup unbans both
    arrival = ""
    try:
        statuses: dict[int, int] = {}
        failures = 0
        for _ in range(requests):
            try:
                status = poster(url, source_ip)
            except OSError:
                failures += 1
                continue
            statuses[status] = statuses.get(status, 0) + 1
        eligible = sum(n for code, n in statuses.items() if code in (401, 403))
        receipts.append(
            f"fired {requests} {method} requests at {url} from {source_ip}: "
            f"statuses {dict(sorted(statuses.items()))}"
            + (f", {failures} failed" if failures else "")
            + f" -> {eligible} ban-eligible"
        )
        if eligible == 0:
            return False, receipts + [
                "FAIL: the jail saw nothing to count — traffic carried no 401/403"
            ]
        # Which source did the edge ACTUALLY see? Docker's blanket
        # POSTROUTING MASQUERADE rewrites local traffic to a bridge
        # gateway; the log line we just caused is the authority, not the
        # bind we asked for. The derivation rides the poll loop so a log
        # flush racing the last request cannot strand the search.
        banned = False
        for _ in range(poll_limit):
            status = run("fail2ban-client", "status", "traefik")
            if subject in status.stdout:
                banned = True
                break
            if not arrival:
                arrival = _latest_failure_source(run, TRAEFIK_ACCESS_LOG_PATH)
                if arrival and arrival != subject:
                    receipts.append(
                        f"edge saw the traffic as {arrival} (docker NAT rewrote the bind)"
                    )
                    subject = arrival
                    if arrival in status.stdout:
                        banned = True
                        break
            sleeper(10)
        chains = run("iptables", "-S", "DOCKER-USER")
        chain_ok = "f2b-traefik" in chains.stdout
        if banned and chain_ok:
            receipts.append(f"ban of {subject} live in jail + f2b-traefik jump present in DOCKER-USER")
            proven = True
        elif banned:
            receipts.append(f"ban of {subject} live in jail, but NO f2b-traefik jump in DOCKER-USER")
            proven = False
        else:
            receipts.append(
                f"no ban of {subject} within the poll budget (arrival: {arrival or 'unknown'})"
            )
            proven = False
    finally:
        for candidate in sorted({source_ip, subject}):
            run("fail2ban-client", "set", "traefik", "unbanip", candidate)
        run("ip", "addr", "del", f"{source_ip}/32", "dev", iface)
        receipts.append("unbanned and source address removed (cleanup complete)")
    return proven, receipts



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


def cage_files(
    *, tailscale_enabled: bool, alert: AlertConfig | None = None
) -> tuple[CageFile, ...]:
    """Every drift-managed cage artifact (ADR 0029 + ADR 0033). The report
    lane always ships (the cage's log deserves its viewer); the alert lane
    ships only when an operator mail target is configured."""
    files = [
        CageFile(FAILO2BAN_DEFAULTS_PATH, "0644", render_fail2ban_defaults()),
        CageFile(FAILO2BAN_JAILS_PATH, "0644", render_fail2ban_jails(tailscale_enabled=tailscale_enabled)),
        CageFile(FAILO2BAN_TRAEFIK_FILTER_PATH, "0644", render_fail2ban_traefik_filter()),
        CageFile(LOGROTATE_TRAEFIK_PATH, "0644", render_logrotate_traefik()),
        CageFile(DOCKER_USER_SCRIPT_PATH, "0755", render_docker_user_script()),
        CageFile(CAGE_SERVICE_UNIT_PATH, "0644", render_cage_service_unit()),
        CageFile(REPORT_SERVICE_UNIT_PATH, "0644", render_report_service_unit()),
        CageFile(REPORT_TIMER_UNIT_PATH, "0644", render_report_timer_unit()),
        CageFile(REPORT_HTTPD_UNIT_PATH, "0644", render_report_httpd_unit()),
        CageFile(GOACCESS_CONF_PATH, "0644", render_goaccess_conf()),
        CageFile(APT_AUTO_UPGRADES_PATH, "0644", render_apt_auto_upgrades()),
        CageFile(APT_UNATTENDED_LOCAL_PATH, "0644", render_apt_unattended_local()),
    ]
    if alert is not None:
        files.extend(
            [
                CageFile(ALERT_SCRIPT_PATH, "0755", render_alert_script(alert)),
                CageFile(ALERT_CRON_PATH, "0644", render_alert_cron(heartbeat=alert.heartbeat)),
            ]
        )
    return tuple(files)


def docker_user_drop_rule(*, v6: bool = False) -> tuple[str, ...]:
    """The exact rule the script renders, as iptables argv — used by the
    ready-probe (`iptables -C`) and by the live ban proof. ``v6=True`` swaps
    the binary (ADR 0033 twin; the rule text is family-agnostic)."""
    return (
        "ip6tables" if v6 else "iptables",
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


# -- ADR 0032: pin-refresh timer (pinned-but-never-stuck heartbeat) -----------


PINS_SERVICE_UNIT_PATH = "/etc/systemd/system/dokploy-wizard-pins.service"
PINS_TIMER_UNIT_PATH = "/etc/systemd/system/dokploy-wizard-pins.timer"


def render_pin_refresh_units(
    *, env_file: str, state_dir: str, repo_src: str
) -> tuple[str, str]:
    """Daily observe/adopt pair for digest pins (ADR 0032).

    Same lane philosophy as the coder identity timer: the quiet machinery is
    a systemd pair on the box, and the CLI verb it invokes is exactly what
    an operator would run by hand. 24h cadence with boot catchup; the quiet
    period (days) makes a missed run harmless."""
    service = (
        "# dokploy-wizard (ADR 0032): daily digest-pin observe/adopt pass.\n"
        "[Unit]\n"
        "Description=Dokploy Wizard image pin refresh\n"
        f"ConditionPathExists={env_file}\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"Environment=PYTHONPATH={repo_src}\n"
        "ExecStart=/usr/bin/python3 -m dokploy_wizard upgrade --refresh-pins "
        f"--non-interactive --env-file {env_file} --state-dir {state_dir}\n"
        "Nice=10\n"
    )
    timer = (
        "# dokploy-wizard (ADR 0032): daily pin refresh.\n"
        "[Unit]\n"
        "Description=Dokploy Wizard image pin refresh timer\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=30min\n"
        "OnUnitActiveSec=24h\n"
        "AccuracySec=10min\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service, timer


def install_timer_pair(
    *, name: str, service_text: str, timer_text: str
) -> tuple[list[str], bool]:
    """Write + enable a (service, timer) pair idempotently by content.

    Mirrors the coder identity-timer doctrine: unit files are rewritten only
    when rendered text changed; non-root passes report and keep ownership of
    files already on disk. Returns (notes, installed_now)."""
    import os
    import pathlib

    unit_dir = pathlib.Path("/etc/systemd/system")
    service_path = unit_dir / f"{name}.service"
    timer_path = unit_dir / f"{name}.timer"
    present = service_path.is_file() and timer_path.is_file()
    if os.geteuid() != 0:
        skipped = f"{name} timer skipped: not running as root."
        return ([skipped] if not present else [f"{name} timer owned; refresh needs root."]), present
    changed = False
    notes: list[str] = []
    for path, text in ((service_path, service_text), (timer_path, timer_text)):
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            continue
        path.write_text(text, encoding="utf-8")
        changed = True
    if changed or not present:
        subprocess.run(
            ["systemctl", "daemon-reload"], check=False, capture_output=True, text=True
        )
        completed = subprocess.run(
            ["systemctl", "enable", "--now", f"{name}.timer"],
            check=False,
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            notes.append(
                f"{name} timer enable failed: {(completed.stderr or '').strip()[:200]}"
            )
        else:
            notes.append(f"{name} timer installed.")
    else:
        notes.append(f"{name} timer current.")
    return notes, True


def send_alert_notice(
    subject: str, body: str, *, script_path: str = ALERT_SCRIPT_PATH
) -> bool:
    """One-shot notice through the alert script's --send mode (ADR 0033).

    Sibling lanes (pin adoptions, snapshot failures) use this instead of a
    second mail implementation; a missing script means the lane was never
    opted in, which is documented silence, not an error."""
    import pathlib

    if not pathlib.Path(script_path).is_file():
        return False
    try:
        subprocess.run(
            [script_path, "--send", subject],
            input=body,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return True
