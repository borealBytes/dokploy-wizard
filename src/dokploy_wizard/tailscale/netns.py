"""Namespace-local tailnet nodes (ADR 0036).

The host ``tailscaled`` belongs to exactly one tailnet — the first ``join``
network. Every remaining network (additional joins, and the box's own node
on the tailnet it HOSTS) runs a namespace-local ``tailscaled`` instead, so
two control planes never fight over one daemon state.

Layout for a network whose id is ``hosted``:

    netns    dw-hosted                     (/var/run/netns/dw-hosted)
    veth     v-<tok>h (host)  <->  ts0 (inside the netns)
    tun      dw<tok>          (the netns-local tailscale interface)
    unit     /etc/systemd/system/dokploy-wizard-tailnet-<id>.service
    script   /usr/lib/dokploy-wizard/tailnet/<id>/setup.sh
    state    /var/lib/dokploy-wizard-tailnet-<id>
    socket   /run/dokploy-wizard-tailnet-<id>/tailscaled.sock
    addressing 169.253.<B>.0/30 — host side .1, netns side .2. ``B`` is
    (NOT 169.254/16: tailscaled's netmon refuses link-local-only links as
    "network down" and defers login forever — box-measured),
    derived from the id so a list reorder never moves a node's plumbing.

The control-plane toggle IS the plumbing: when a network carries the control
plane, the setup script installs in-netns DNAT rules for the management
trio (SSH :22, Dokploy panel :3000, report :8124) from the node's tailnet
address onto the host side of the veth, plus MASQUERADE so the host answers
its own node, and the cage allows the veth interface. Without the toggle
nothing is DNAT-ed and the network is data-plane-only.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from dokploy_wizard.tailnets import MANAGEMENT_PORTS
from dokploy_wizard.tailscale.models import TailscaleNodeStatus
from dokploy_wizard.tailscale.reconciler import (
    TAILSCALE_INSTALL_COMMAND,
    CommandResult,
    TailscaleError,
    _retry_attempts,
    _retry_interval_seconds,
)

UNIT_PREFIX = "dokploy-wizard-tailnet-"
LIB_DIR = Path("/usr/lib/dokploy-wizard/tailnet")
STATE_ROOT = "/var/lib/dokploy-wizard-tailnet"
RUN_ROOT = "/run/dokploy-wizard-tailnet"
TAILSCALED_BIN = "/usr/sbin/tailscaled"
TAILSCALE_BIN = "tailscale"
HEADSCALE_CONTAINER_LABEL_KEY = "com.docker.compose.service"


@dataclass(frozen=True)
class NetNames:
    """Every deterministic name one namespace lane needs (pure; unit-tested)."""

    net_id: str
    token: str
    netns: str
    veth_host: str
    veth_ns: str
    tun: str
    octet: int
    host_ip: str
    ns_ip: str
    socket_path: str
    statedir: str
    unit_path: str
    script_path: str
    key_dir: str

    @property
    def dnat_target(self) -> str:
        return self.host_ip


def net_names(
    net_id: str,
    *,
    unit_root: str = "/etc/systemd/system",
    lib_root: str = "/usr/lib/dokploy-wizard/tailnet",
    state_root: str = "/var/lib/dokploy-wizard-tailnet",
    run_root: str = "/run/dokploy-wizard-tailnet",
) -> NetNames:
    """Deterministic names for one lane; roots are injectable for tests."""
    token = hashlib.sha256(net_id.encode("utf-8")).hexdigest()[:6]
    octet = (int(token[:2], 16) % 62) * 4 + 4  # /30 base, 4..248, never 0
    return NetNames(
        net_id=net_id,
        token=token,
        netns=f"dw-{net_id}",
        veth_host=f"v-{token}h",
        veth_ns="ts0",
        tun=f"dw{token}",
        octet=octet,
        host_ip=f"169.253.{octet}.1",
        ns_ip=f"169.253.{octet}.2",
        socket_path=f"{run_root}/{net_id}/tailscaled.sock",
        statedir=f"{state_root}/{net_id}",
        unit_path=f"{unit_root}/{UNIT_PREFIX}{net_id}.service",
        script_path=f"{lib_root}/{net_id}/setup.sh",
        key_dir=f"{run_root}/{net_id}",
    )


def render_setup_script(names: NetNames, *, dnat_ports: tuple[int, ...]) -> str:
    """Idempotent netns plumbing: re-running the script converges, never doubles."""
    # Lanes rendered before the transit moved out of the link-local range
    # (tailscaled ignores 169.254/16 — ADR 0036 addendum); swept away below.
    legacy_host_ip = names.host_ip.replace("169.253.", "169.254.", 1)
    legacy_ns_ip = names.ns_ip.replace("169.253.", "169.254.", 1)
    lines = [
        "#!/usr/bin/env bash",
        "# dokploy-wizard tailnet lane (ADR 0036) — idempotent, run by the unit.",
        "set -eu",
        f"NS={names.netns}",
        "mkdir -p /var/run/netns",
        f"mkdir -p {names.statedir}",
        f"mkdir -p {names.key_dir}",
        'if ! ip netns list | awk \'{print $1}\' | grep -qx "$NS"; then ip netns add "$NS"; fi',
        (
            f"if ! ip link show {names.veth_host} >/dev/null 2>&1; then "
            f"ip link add {names.veth_host} type veth peer name {names.veth_ns}; "
            f"ip link set {names.veth_ns} netns \"$NS\"; fi"
        ),
        f"ip addr flush dev {names.veth_host}",
        f"ip addr add {names.host_ip}/30 dev {names.veth_host}",
        f"ip link set {names.veth_host} up",
        f"ip netns exec \"$NS\" ip addr flush dev {names.veth_ns}",
        f"ip netns exec \"$NS\" ip addr add {names.ns_ip}/30 dev {names.veth_ns}",
        "ip netns exec \"$NS\" ip link set lo up",
        f"ip netns exec \"$NS\" ip link set {names.veth_ns} up",
        "ip netns exec \"$NS\" ip route replace default via {host} dev {veth_ns}".format(
            host=names.host_ip, veth_ns=names.veth_ns
        ),
        "sysctl -q -w net.ipv4.ip_forward=1",
        # The lane's own FORWARD accept (noble defaults ship
        # DEFAULT_FORWARD_POLICY="DROP", box-measured): the hosted node must
        # reach the box's edge (headscale over its public hostname) and, for
        # joined nets, DERP/peers on the open internet. Inbound-on-our-veth
        # plus the conntrack reply leg — nothing else routes through here.
        (
            f"iptables -C FORWARD -i {names.veth_host} -j ACCEPT 2>/dev/null || "
            f"iptables -A FORWARD -i {names.veth_host} -j ACCEPT"
        ),
        (
            f"iptables -C FORWARD -o {names.veth_host} -m conntrack "
            "--ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || "
            f"iptables -A FORWARD -o {names.veth_host} -m conntrack "
            "--ctstate RELATED,ESTABLISHED -j ACCEPT"
        ),
        # Host-side masquerade for the transit /30 (box-measured): without it
        # the namespace speaks with a link-local source the VPS uplink never
        # answers — DNS from inside the netns goes out unanswered, so the
        # daemon can't even resolve its control plane, let alone reach DERP
        # or peers on joined nets. The egress device is read from the host's
        # own default route, not hardcoded. The legacy sweep retires the
        # pre-169.253 (link-local) transit rules on already-provisioned lanes.
        (
            'MASQ_DEV=$(ip -4 route get 1.1.1.1 2>/dev/null '
            '| sed -n "s/.* dev \\([^ ]*\\).*/\\1/p") && [ -n "$MASQ_DEV" ] '
            f"&& {{ iptables -t nat -C POSTROUTING -s {names.host_ip}/30 "
            f"-o \"$MASQ_DEV\" -j MASQUERADE 2>/dev/null "
            f"|| iptables -t nat -A POSTROUTING -s {names.host_ip}/30 "
            f"-o \"$MASQ_DEV\" -j MASQUERADE; "
            f'for DEV in "$MASQ_DEV" {names.veth_host}; do iptables -t nat '
            f"-D POSTROUTING -s {legacy_host_ip}/30 -o \"$DEV\" "
            "-j MASQUERADE 2>/dev/null || true; done; } || true"
        ),
        # DNS for the namespace: a fresh netns inherits the host's
        # /etc/resolv.conf, whose systemd-resolved stub lives on the HOST
        # loopback — unreachable in here (box-measured: registration stall
        # with an empty AuthURL). /etc/netns/<ns>/resolv.conf is mounted at
        # netns create; an existing netns gets the bind explicitly.
        f"mkdir -p /etc/netns/{names.netns}",
        (
            f"if [ -s /run/systemd/resolve/resolv.conf ]; then "
            f"install -m 0644 /run/systemd/resolve/resolv.conf "
            f"/etc/netns/{names.netns}/resolv.conf; else "
            f"printf 'nameserver 1.1.1.1\\nnameserver 9.9.9.9\\n' "
            f"> /etc/netns/{names.netns}/resolv.conf; fi"
        ),
        (
            f"ip netns exec \"$NS\" cmp -s /etc/netns/{names.netns}/resolv.conf "
            f"/etc/resolv.conf || ip netns exec \"$NS\" mount --bind "
            f"/etc/netns/{names.netns}/resolv.conf /etc/resolv.conf"
        ),
        (
            f"ip netns exec \"$NS\" iptables -t nat -C POSTROUTING -o {names.veth_ns} "
            f"-s {names.ns_ip}/32 -j MASQUERADE 2>/dev/null || "
            f"ip netns exec \"$NS\" iptables -t nat -A POSTROUTING -o {names.veth_ns} "
            f"-s {names.ns_ip}/32 -j MASQUERADE"
        ),
        # Legacy sweep (inside the netns too): retire the pre-169.253 transit
        # rules an older render left behind, so the set converges to exactly
        # this pass's posture instead of accumulating dead-address matches.
        (
            f"ip netns exec \"$NS\" iptables -t nat -D POSTROUTING -o {names.veth_ns} "
            f"-s {legacy_ns_ip}/32 -j MASQUERADE 2>/dev/null || true"
        ),
        (
            f"ip netns exec \"$NS\" iptables -C FORWARD -i {names.tun} "
            f"-o {names.veth_ns} -j ACCEPT 2>/dev/null || "
            f"ip netns exec \"$NS\" iptables -A FORWARD -i {names.tun} "
            f"-o {names.veth_ns} -j ACCEPT"
        ),
    ]
    # Delete-then-add so the DNAT set converges to exactly this pass's
    # posture: an operator flipping control_plane off loses the old rules
    # on the next apply instead of keeping a stale door.
    for port in sorted(MANAGEMENT_PORTS):
        lines.append(
            f"while ip netns exec \"$NS\" iptables -t nat -D PREROUTING -i {names.tun} "
            f"-p tcp --dport {port} -j DNAT --to-destination {names.host_ip}:{port} "
            "2>/dev/null; do :; done"
        )
        lines.append(
            f"while ip netns exec \"$NS\" iptables -t nat -D PREROUTING -i {names.tun} "
            f"-p tcp --dport {port} -j DNAT --to-destination {legacy_host_ip}:{port} "
            "2>/dev/null; do :; done"
        )
    for port in sorted(dnat_ports):
        lines.append(
            f"while ip netns exec \"$NS\" iptables -t nat -D PREROUTING -i {names.tun} "
            f"-p tcp --dport {port} -j DNAT --to-destination {legacy_host_ip}:{port} "
            "2>/dev/null; do :; done"
        )
        # -C guard: netns nat rules survive unit restarts, so a plain -A
        # would pile a new copy of the same door on every ExecStartPre.
        lines.append(
            f"ip netns exec \"$NS\" iptables -t nat -C PREROUTING -i {names.tun} "
            f"-p tcp --dport {port} -j DNAT --to-destination {names.host_ip}:{port} "
            "2>/dev/null || "
            f"ip netns exec \"$NS\" iptables -t nat -A PREROUTING -i {names.tun} "
            f"-p tcp --dport {port} -j DNAT --to-destination {names.host_ip}:{port}"
        )
    return "\n".join(lines) + "\n"


def render_unit(names: NetNames) -> str:
    return (
        "[Unit]\n"
        f"Description=Dokploy Wizard tailnet node {names.net_id} (ADR 0036)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStartPre=/usr/bin/env bash {names.script_path}\n"
        f"ExecStart=/usr/bin/ip netns exec {names.netns} {TAILSCALED_BIN} "
        f"--statedir={names.statedir} --socket={names.socket_path} "
        f"--tun={names.tun}\n"
        "Restart=always\n"
        "RestartSec=2\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


class CommandRunner(Protocol):
    def __call__(self, command: list[str]) -> CommandResult: ...


class NetnsNodeProvisioner(Protocol):
    """Lifecycle of one namespace-local tailnet node (the extra-net lane)."""

    def ensure(
        self,
        *,
        net_id: str,
        hostname: str,
        login_server: str | None,
        auth_key: str,
        tags: tuple[str, ...],
        subnet_routes: tuple[str, ...],
        enable_ssh: bool,
        control_plane: bool,
    ) -> TailscaleNodeStatus: ...

    def status(self, *, net_id: str, hostname: str) -> TailscaleNodeStatus | None: ...

    def refresh(
        self,
        *,
        net_id: str,
        hostname: str,
        login_server: str | None,
        tags: tuple[str, ...],
        subnet_routes: tuple[str, ...],
        enable_ssh: bool,
        control_plane: bool,
    ) -> None:
        """Re-render a live lane's files + posture, and re-up on an SSH drift."""
        ...

    def teardown(self, *, net_id: str) -> None: ...


def lane_dnat_ports(*, control_plane: bool, enable_ssh: bool) -> tuple[int, ...]:
    """Which management ports the netns DNAT carries (ADR 0036 addendum).

    A control-plane net reaches the host's sshd/panel/report through DNAT on
    the node's tailscale interface — except SSH itself once ENABLE_SSH is on:
    then the node serves Tailscale SSH from inside the namespace, and a DNAT
    rule for :22 would steal every tailnet-originated connection from
    ``daemon-sshd`` before it is ever locally delivered. The script's
    delete-then-add sweep makes the carve-out converge on the next apply.
    """
    if not control_plane:
        return ()
    return tuple(port for port in MANAGEMENT_PORTS if not (enable_ssh and port == 22))


def node_plan(net_id: str, *, control_plane: bool, enable_ssh: bool = False) -> dict[str, object]:
    """Dry-run artifact: everything apply would write, minus the secrets."""
    names = net_names(net_id)
    return {
        "net_id": net_id,
        "lane": "namespace",
        "netns": names.netns,
        "unit_path": names.unit_path,
        "script_path": names.script_path,
        "socket_path": names.socket_path,
        "veth_host": names.veth_host,
        "host_ip": names.host_ip,
        "ns_ip": names.ns_ip,
        "dnat_ports": list(lane_dnat_ports(control_plane=control_plane, enable_ssh=enable_ssh)),
        "ufw_allow_iface": names.veth_host if control_plane else None,
    }


def _write_if_changed(path: str, content: str) -> bool:
    """Write only on a real change; True when bytes moved (or the file is new)."""
    target = Path(path)
    if target.is_file():
        try:
            if target.read_text(encoding="utf-8") == content:
                return False
        except OSError:
            pass  # unreadable (or vanished mid-probe): rewrite and report
    target.write_text(content, encoding="utf-8")
    return True


class ShellNetnsProvisioner:
    """Subprocess-backed namespace lane with test seams (runner, clock-free)."""

    def __init__(
        self,
        values: dict[str, str],
        runner: CommandRunner | None = None,
        *,
        state_dir: Path | None = None,
        roots: dict[str, str] | None = None,
    ) -> None:
        self._values = values
        self._runner = runner or _run_command
        self._state_dir = state_dir
        # Path-injection seam: unit tests point the four filesystem roots at
        # a tmp directory; production leaves the system defaults.
        self._roots = roots or {}

    def _names(self, net_id: str) -> NetNames:
        return net_names(net_id, **self._roots)

    def ensure_hosted_key(self, *, net_id: str, service_name: str, user_login: str) -> str:
        """Return the reusable headscale preauth key for this net, minting once.

        The key is stored in the state directory's key lane (0600) and read
        back on every later pass — exactly the deploy-key discipline, and the
        reason a re-login never burns the secret. The stored key is still
        *checked* against the server's list every pass: headscale v0.29.8
        mints with an implicit 1 h expiry (box-measured — a stored key that
        outlives its hour answers registration as "authkey expired"), so an
        expired or server-lost key transparently re-mints into the same file.
        """
        if self._state_dir is None:
            raise TailscaleError(
                f"cannot mint the join key for hosted tailnet '{net_id}': "
                "no state directory is wired for the key lane."
            )
        container: str | None = None
        stored = read_stored_tailnet_key(self._state_dir, net_id)
        if stored is not None:
            container = find_headscale_container(
                self._runner, service_name=service_name
            )
            if _hosted_key_alive(self._runner, container=container, key=stored):
                return stored
        if container is None:
            container = find_headscale_container(
                self._runner, service_name=service_name
            )
        key = headscale_preauth_key(
            runner=self._runner, container=container, user_login=user_login
        )
        store_tailnet_key(self._state_dir, net_id, key)
        return key

    def ensure_hosted_policy(
        self,
        *,
        net_id: str,
        service_name: str,
        tags: tuple[str, ...],
        enable_ssh: bool,
        ssh_users: tuple[str, ...] = ("root",),
        policy_document: dict[str, object] | None = None,
    ) -> str:
        """Converge the hosted net's headscale policy document (ADR 0036).

        Runs on every real pass for a hosted lane — the CLI is cheap and the
        compare skips the set when the server already holds exactly the
        wizard's document. Returns ``"unchanged"`` or ``"pushed"`` for the
        row. This is the hosted mirror of the SaaS claim lane's policy
        repair: it makes ENABLE_SSH on a hosted net mean a checked-in
        session, not just a pref the node announces.

        ``policy_document`` is the ``TAILNET_<ID>_POLICY_JSON`` escape
        hatch: when the operator supplies a document, the lane converges
        *that* instead of the generated one — an override of the content,
        not of the ownership: the wizard still compares, checks, and sets,
        so a drifted server gets the operator's doc back, exactly as it
        would get the wizard's.
        """
        container = find_headscale_container(self._runner, service_name=service_name)
        names = self._names(net_id)
        document = policy_document if policy_document is not None else hosted_policy_document(
            tags=tags, enable_ssh=enable_ssh, ssh_users=ssh_users
        )
        return headscale_policy_sync(
            self._runner,
            container=container,
            document=document,
            stage_path=Path(names.statedir) / "policy.json",
        )

    def ensure(
        self,
        *,
        net_id: str,
        hostname: str,
        login_server: str | None,
        auth_key: str,
        tags: tuple[str, ...],
        subnet_routes: tuple[str, ...],
        enable_ssh: bool,
        control_plane: bool,
    ) -> TailscaleNodeStatus:
        names = self._names(net_id)
        if not self._tailscale_installed():
            installed = self._runner(["sh", "-c", TAILSCALE_INSTALL_COMMAND])
            if installed.returncode != 0:
                detail = installed.stderr.strip()
                msg = "tailscale install failed for the namespace lane"
                raise TailscaleError(f"{msg}: {detail}" if detail else msg)
        changed = self._write_lane_files(
            names, control_plane=control_plane, enable_ssh=enable_ssh
        )
        self._run_ok(["systemctl", "daemon-reload"])
        unit = f"{UNIT_PREFIX}{net_id}.service"
        self._run_ok(["systemctl", "enable", "--now", unit])
        # enable --now is a no-op on an already-running unit, so a re-render
        # only takes effect when the rendered bytes actually moved the
        # plumbing; steady-state passes write identical files and the live
        # node never blinks.
        if changed and self.status(net_id=net_id, hostname=hostname) is not None:
            self._run_ok(["systemctl", "restart", unit])
        self._apply_iface_posture(names, control_plane=control_plane)
        up = self.status(net_id=net_id, hostname=hostname)
        if up is not None and up.online:
            self._converge_ssh(
                names,
                hostname=hostname,
                login_server=login_server,
                tags=tags,
                subnet_routes=subnet_routes,
                enable_ssh=enable_ssh,
                net_id=net_id,
            )
            return up
        result = self._runner(
            self._up_command(
                names,
                hostname=hostname,
                login_server=login_server,
                auth_key=auth_key,
                tags=tags,
                subnet_routes=subnet_routes,
                enable_ssh=enable_ssh,
            )
        )
        if result.returncode != 0:
            detail = result.stderr.strip()
            msg = f"tailscale up failed for tailnet '{net_id}'"
            raise TailscaleError(f"{msg}: {detail}" if detail else msg)
        status = self._wait_online(net_id=net_id, hostname=hostname)
        if status is None or not status.online:
            raise TailscaleError(
                f"tailscale up completed for tailnet '{net_id}' but the node "
                "never reported online."
            )
        return status

    def refresh(
        self,
        *,
        net_id: str,
        hostname: str,
        login_server: str | None,
        tags: tuple[str, ...],
        subnet_routes: tuple[str, ...],
        enable_ssh: bool,
        control_plane: bool,
    ) -> None:
        """Re-render a LIVE lane's files, posture, and SSH prefs, no re-join.

        An online lane never needs a fresh registration, but the renderer and
        the node's prefs may have moved under it: the reference box ran a lane
        whose on-disk setup script still carried the pre-fix 169.254 transit
        while the live plumbing had moved to 169.253 (one restart from a node
        parked on the range tailscaled's netmon refuses), and the same early
        return meant a flipped ``ENABLE_SSH`` never reached the running node
        at all (ADR 0036 addendum). Writing the files is cheap; restarting a
        working daemon is not, so the restart only rides an actual byte
        change. The SSH pref is the cheap half: re-`up`ing a REGISTERED node
        with the full flag set (no auth key — it is not a pref, and a re-up
        must never look like a re-auth) just moves prefs, box-measured.
        """
        names = self._names(net_id)
        changed = self._write_lane_files(names, control_plane=control_plane, enable_ssh=enable_ssh)
        self._run_ok(["systemctl", "daemon-reload"])
        unit = f"{UNIT_PREFIX}{net_id}.service"
        self._run_ok(["systemctl", "enable", unit])
        self._apply_iface_posture(names, control_plane=control_plane)
        if changed:
            self._run_ok(["systemctl", "restart", unit])
            self._wait_online(net_id=net_id, hostname=hostname)
        self._converge_ssh(
            names,
            hostname=hostname,
            login_server=login_server,
            tags=tags,
            subnet_routes=subnet_routes,
            enable_ssh=enable_ssh,
            net_id=net_id,
        )

    def _converge_ssh(
        self,
        names: NetNames,
        *,
        net_id: str,
        hostname: str,
        login_server: str | None,
        tags: tuple[str, ...],
        subnet_routes: tuple[str, ...],
        enable_ssh: bool,
    ) -> None:
        """Re-up the registered node when its RunSSH pref misses the toggle.

        Only a PROVEN mismatch re-ups: unreadable prefs (None) leave the node
        alone, because a pointless ``up`` against a spent one-shot key is the
        exact ADR-0036 re-auth trap. The re-up names every non-default flag
        (``tailscale up`` on a registered node refuses otherwise, measured)
        but never an auth key — registration is not what this is for.
        """
        current = self._prefs_ssh(names)
        if current is None or current == enable_ssh:
            return
        result = self._runner(
            self._up_command(
                names,
                hostname=hostname,
                login_server=login_server,
                auth_key=None,
                tags=tags,
                subnet_routes=subnet_routes,
                enable_ssh=enable_ssh,
            )
        )
        if result.returncode != 0:
            detail = result.stderr.strip()
            msg = f"tailscale up (SSH prefs) failed for tailnet '{net_id}'"
            raise TailscaleError(f"{msg}: {detail}" if detail else msg)

    def _up_command(
        self,
        names: NetNames,
        *,
        hostname: str,
        login_server: str | None,
        auth_key: str | None,
        tags: tuple[str, ...],
        subnet_routes: tuple[str, ...],
        enable_ssh: bool,
    ) -> list[str]:
        command = [
            TAILSCALE_BIN,
            f"--socket={names.socket_path}",
            "up",
            # Fail loudly instead of hanging the whole pass: an unreachable
            # control plane (or a silent one) makes `up` block forever —
            # box-measured, 80+ minutes behind a DROPped FORWARD chain with
            # an empty AuthURL.
            "--timeout=120s",
            f"--hostname={hostname}",
        ]
        if auth_key is not None:
            command.append(f"--auth-key={auth_key}")
        if login_server:
            command.append(f"--login-server={login_server}")
        # `--ssh=` is ALWAYS explicit: `up` on a registered node refuses to
        # run without mentioning every non-default flag (measured 2026-12-17),
        # so an omitted flag after an enabled SSH toggle would wedge the next
        # re-up; the explicit false doubles as the toggle-off convergence.
        command.append("--ssh=true" if enable_ssh else "--ssh=false")
        if tags:
            command.append(f"--advertise-tags={','.join(tags)}")
        if subnet_routes:
            command.append(f"--advertise-routes={','.join(subnet_routes)}")
        return command

    def _prefs_ssh(self, names: NetNames) -> bool | None:
        """The lane daemon's RunSSH pref; None when the daemon cannot answer."""

        try:
            result = self._runner(
                [TAILSCALE_BIN, f"--socket={names.socket_path}", "debug", "prefs"]
            )
        except OSError:
            return None
        if result.returncode != 0 or not result.stdout.strip():
            return None
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None
        value = payload.get("RunSSH") if isinstance(payload, dict) else None
        return bool(value) if isinstance(value, bool) else None

    def _write_lane_files(self, names: NetNames, *, control_plane: bool, enable_ssh: bool) -> bool:
        """Write the unit + setup script; True when a rendered byte moved."""
        Path(names.script_path).parent.mkdir(parents=True, exist_ok=True)
        Path(names.unit_path).parent.mkdir(parents=True, exist_ok=True)
        changed = _write_if_changed(names.unit_path, render_unit(names))
        changed = _write_if_changed(
            names.script_path,
            render_setup_script(
                names,
                dnat_ports=lane_dnat_ports(control_plane=control_plane, enable_ssh=enable_ssh),
            ),
        ) or changed
        Path(names.script_path).chmod(0o755)
        return changed

    def _apply_iface_posture(self, names: NetNames, *, control_plane: bool) -> None:
        """The veth half of the control-plane toggle, interface-scoped."""
        if control_plane:
            # The DNAT'd management traffic arrives from the veth; the cage's
            # blanket tailscale0 doctrine repeats here, interface-scoped.
            self._run_ok(["ufw", "allow", "in", "on", names.veth_host])
            return
        from dokploy_wizard.host_cage import tailnet_management_deny_commands

        for rule in tailnet_management_deny_commands(iface=names.veth_host):
            self._run_ok(list(rule))

    def status(self, *, net_id: str, hostname: str) -> TailscaleNodeStatus | None:
        names = self._names(net_id)
        try:
            result = self._runner(
                [TAILSCALE_BIN, f"--socket={names.socket_path}", "status", "--json"]
            )
        except OSError:
            # A lane whose binary or socket vanished is an OFFLINE lane, not a
            # crash: the drift probe must report it, and the apply re-claims it.
            return None
        if result.returncode != 0 or result.stdout.strip() == "":
            return None

        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise TailscaleError(
                f"tailscale status --json for tailnet '{net_id}' returned invalid JSON."
            ) from error
        self_payload = payload.get("Self")
        if not isinstance(self_payload, dict):
            return None
        if self_payload.get("HostName") != hostname:
            return None
        online = bool(self_payload.get("Online", payload.get("BackendState") == "Running"))
        ipv4 = _first_ip(self_payload.get("TailscaleIPs"), v6=False)
        ipv6 = _first_ip(self_payload.get("TailscaleIPs"), v6=True)
        login_name = self_payload.get("LoginName")
        return TailscaleNodeStatus(
            hostname=hostname,
            online=online,
            login_name=login_name if isinstance(login_name, str) else None,
            ipv4=ipv4,
            ipv6=ipv6,
            ssh_enabled=self._prefs_ssh(names),
        )

    def teardown(self, *, net_id: str) -> None:
        names = self._names(net_id)
        unit = f"{UNIT_PREFIX}{net_id}.service"
        self._runner(["systemctl", "disable", "--now", unit])
        self._runner(["ip", "netns", "rm", names.netns])
        for path in (names.unit_path, names.script_path):
            Path(path).unlink(missing_ok=True)
        self._runner(["systemctl", "daemon-reload"])
        if Path(names.statedir).exists():
            import shutil

            shutil.rmtree(names.statedir, ignore_errors=True)

    def _wait_online(self, *, net_id: str, hostname: str) -> TailscaleNodeStatus | None:
        import time

        attempts = _retry_attempts(self._values)
        interval = _retry_interval_seconds(self._values)
        last: TailscaleNodeStatus | None = None
        for attempt in range(attempts):
            last = self.status(net_id=net_id, hostname=hostname)
            if last is not None and last.online:
                return last
            if attempt < attempts - 1 and interval > 0:
                time.sleep(interval)
        return last

    def _tailscale_installed(self) -> bool:
        forced = self._values.get("TAILSCALE_MOCK_INSTALLED")
        if forced is not None:
            return forced.lower() in {"1", "true", "yes", "on"}
        import shutil

        return shutil.which("tailscale") is not None

    def _run_ok(self, command: list[str]) -> None:
        result = self._runner(command)
        if result.returncode != 0:
            detail = result.stderr.strip()
            msg = f"command failed: {command[0]}"
            raise TailscaleError(f"{msg}: {detail}" if detail else msg)


def headscale_preauth_key(
    *,
    runner: CommandRunner,
    container: str,
    user_login: str,
    reusable: bool = True,
    expiration: str = "87600h",
) -> str:
    """Mint a headscale preauth key through the server's own CLI (ADR 0027).

    The user is created first when missing (headscale has no implicit users);
    the key is reusable so a re-login never consumes the stored secret.
    ``--user`` takes the user's NUMERIC id at the v0.29.8 pin (box-measured:
    a login name answers strconv.ParseUint — the name-accepting behaviour is
    a newer CLI), so the login is resolved through ``users list`` first.
    ``--expiration`` is NOT optional at this pin (box-measured): the CLI
    applies an implicit 1 h hour to a created key, so the lane mints 10 years
    — a stored-but-expired key would otherwise fail the next re-auth, and
    ``ensure_hosted_key`` re-mints when the liveness check sees the hour gone.
    """
    user_id = _headscale_user_id(runner, container=container, user_login=user_login)
    if user_id is None:
        created = runner(
            ["docker", "exec", container, "headscale", "users", "create", user_login]
        )
        if created.returncode != 0 and "already exists" not in created.stderr:
            detail = created.stderr.strip()
            msg = f"headscale user '{user_login}' could not be created"
            raise TailscaleError(f"{msg}: {detail}" if detail else msg)
        user_id = _headscale_user_id(runner, container=container, user_login=user_login)
    if user_id is None:
        raise TailscaleError(
            f"headscale user '{user_login}' exists but its numeric id was not "
            "readable from `users list`."
        )
    create = [
        "docker", "exec", container, "headscale", "preauthkeys", "create",
        "--user", str(user_id),
    ]
    if reusable:
        create.append("--reusable")
    if expiration:
        create.extend(["--expiration", expiration])
    # measured at the v0.29.8 pin: structured output is `-o json` (the
    # older `--format json` answers "unknown flag"), and the payload carries
    # the secret under lowercase "key". Both flag shapes are attempted, then
    # the default table, oldest CLIs first-class.
    key = None
    for structured in (["-o", "json"], ["--format", "json"]):
        result = runner(create + structured)
        if result.returncode == 0:
            key = _parse_preauth_json(result.stdout)
            if key is not None:
                break
    if key is None:
        result = runner(create)
        if result.returncode != 0:
            detail = result.stderr.strip()
            msg = "headscale preauth key could not be created"
            raise TailscaleError(f"{msg}: {detail}" if detail else msg)
        key = _parse_preauth_table(result.stdout)
    if key is None:
        raise TailscaleError("headscale preauth key output could not be parsed.")
    return key


def _headscale_user_id(
    runner: CommandRunner, *, container: str, user_login: str
) -> int | None:
    """Numeric id of ``user_login`` from ``users list`` (json, table fallback).

    ``preauthkeys create --user`` parses as uint at the v0.29.8 pin (login
    names answer strconv.ParseUint), so the lane resolves login -> id here.
    """
    for flags in (["-o", "json"], ["--format", "json"]):
        listed = runner(
            ["docker", "exec", container, "headscale", "users", "list", *flags]
        )
        if listed.returncode != 0:
            continue
        try:
            rows = json.loads(listed.stdout or "[]")
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and (
                    row.get("name") or row.get("Name")
                ) == user_login:
                    raw_id = row.get("id")
                    if raw_id is None:
                        return None
                    try:
                        return int(str(raw_id))
                    except ValueError:
                        return None
            return None  # structured answer received; the user is absent
    # No structured output on this CLI: fall back to the default table
    # (measured: pipe-separated columns behind ANSI colour codes; the login
    # sits under the legacy "Username" header — match any exact cell).
    listed = runner(["docker", "exec", container, "headscale", "users", "list"])
    if listed.returncode != 0:
        return None
    import re

    for line in re.sub(r"\x1b\[[0-9;]*m", "", listed.stdout).splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if user_login in cells and len(cells) >= 2:
            try:
                return int(cells[0])
            except ValueError:
                continue
    return None


def find_headscale_container(runner: CommandRunner, *, service_name: str) -> str:
    result = runner(
        [
            "docker",
            "ps",
            "--quiet",
            "--filter",
            f"label={HEADSCALE_CONTAINER_LABEL_KEY}={service_name}",
        ]
    )
    container = result.stdout.strip().splitlines()[0].strip() if result.stdout.strip() else ""
    if result.returncode != 0 or not container:
        raise TailscaleError(
            f"the headscale container for service '{service_name}' is not running."
        )
    return container


# -- hosted-net policy lane (ADR 0036 ENABLE_SSH follow-up) ------------------------

# The container path the policy document is staged to before each check/set
# (the distroless image has /tmp and no shell: docker cp in, headscale flags in).
POLICY_CONTAINER_PATH = "/tmp/dokploy-wizard-policy.json"


def hosted_policy_document(
    *,
    tags: tuple[str, ...],
    enable_ssh: bool,
    ssh_users: tuple[str, ...] = ("root",),
) -> dict[str, object]:
    """The policy document the wizard owns on a hosted net's headscale.

    Schema measured against v0.29.8 with the server's own ``policy check``
    (2026-12-17): ssh rules take ``src``/``dst``/``users`` (the vendored
    tailscale v2 parser — no ``hosts``/``dstPorts`` fields, ``*`` is not a
    valid dst, a bare hostname is not a valid dst, and ``user@host`` dsts
    restrict ``src`` to that same user); ``dst`` accepts the autogroups
    ``member``/``tagged``/``self`` without port suffixes and tags **with**
    them (``tag:x:22``) but a tag dst must already exist on some node;
    ``users: ["*"]`` is rejected, and a tagged src may not target
    ``autogroup:member``. So the honest, reachability-preserving shape is:

    * ``acls`` keep the explicit accept-all (headscale's file-less default
      today is accept-all; an explicit document must not make the net
      stricter the day it gains a policy),
    * ``tagOwners`` covers every advertised tag with ``@all`` — the hosted
      mirror of the SaaS claim lane's repair (ADR 0037),
    * the ``ssh`` rule exists only when a net carries ``ENABLE_SSH``: every
      tailnet identity may reach member devices as ``ssh_users`` (the
      ``TAILNET_<ID>_SSH_USERS`` knob; ``root`` documented default) when
      nothing is tagged; with tags the dst narrows to those tags on :22.
    """
    policy: dict[str, object] = {
        "acls": [{"action": "accept", "src": ["*"], "dst": ["*:*"]}],
    }
    if tags:
        policy["tagOwners"] = {tag: ["@all"] for tag in tags}
    if enable_ssh:
        dst = [f"{tag}:22" for tag in tags] or ["autogroup:member"]
        policy["ssh"] = [
            {
                "action": "accept",
                "src": ["@all"],
                "dst": dst,
                "users": list(ssh_users) or ["root"],
            }
        ]
    return policy


def _canonical_policy(text: str) -> dict[str, object] | None:
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def headscale_policy_sync(
    runner: CommandRunner,
    *,
    container: str,
    document: dict[str, object],
    stage_path: Path,
) -> str:
    """Converge the server's stored policy onto ``document``; return the verb.

    ``"unchanged"`` when the server already answers exactly this document,
    ``"pushed"`` after a check-then-set. The compare is canonical JSON of
    parsed payloads, so key order and formatting drift are not re-pushes.
    A server that cannot answer ``policy get`` (no policy yet, or a mode
    that predates the lane) counts as absent — the push is the repair.
    """
    current = runner(
        ["docker", "exec", container, "headscale", "policy", "get", "-o", "json"]
    )
    desired = _canonical_policy(json.dumps(document))
    if (
        current.returncode == 0
        and desired is not None
        and _canonical_policy(current.stdout) == desired
    ):
        return "unchanged"
    stage_path.parent.mkdir(parents=True, exist_ok=True)
    stage_path.write_text(json.dumps(document, indent=2, sort_keys=True), encoding="utf-8")
    copy = runner(["docker", "cp", str(stage_path), f"{container}:{POLICY_CONTAINER_PATH}"])
    if copy.returncode != 0:
        raise TailscaleError(
            f"could not stage the headscale policy document: {copy.stderr.strip()[:200]}"
        )
    check = runner(
        [
            "docker",
            "exec",
            container,
            "headscale",
            "policy",
            "check",
            "-f",
            POLICY_CONTAINER_PATH,
        ]
    )
    if check.returncode != 0:
        detail = (check.stderr.strip() or check.stdout.strip())[:400]
        raise TailscaleError(f"headscale rejected the wizard policy document: {detail}")
    set_result = runner(
        [
            "docker",
            "exec",
            container,
            "headscale",
            "policy",
            "set",
            "--force",
            "-f",
            POLICY_CONTAINER_PATH,
        ]
    )
    if set_result.returncode != 0:
        detail = (set_result.stderr.strip() or set_result.stdout.strip())[:400]
        hint = ""
        if "database" in detail.lower() or "mode" in detail.lower():
            hint = (
                " (headscale must run with HEADSCALE_POLICY_MODE=database — "
                "the pack renders it; the headscale phase redeploys on the "
                "next pass)"
            )
        raise TailscaleError(f"headscale policy set failed: {detail}{hint}")
    return "pushed"


def store_tailnet_key(state_dir: Path, net_id: str, key: str) -> Path:
    """Persist a join key in the key lane: 0600 under the state directory."""
    directory = state_dir / "tailnet-keys"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{net_id}.key"
    path.write_text(key + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def read_stored_tailnet_key(state_dir: Path, net_id: str) -> str | None:
    path = state_dir / "tailnet-keys" / f"{net_id}.key"
    if not path.is_file():
        return None
    value = path.read_text(encoding="utf-8").strip()
    return value or None


def _hosted_key_alive(
    runner: CommandRunner, *, container: str, key: str
) -> bool:
    """Whether the stored preauth key is still usable on the headscale server.

    Box-measured at the v0.29.8 pin: ``preauthkeys list -o json`` masks the
    secret (``hskey-auth-<prefix>-***``) but carries the absolute expiry as
    ``{"seconds": <unix>}`` — enough to answer alive/expired without ever
    reading a secret back out of the server. Anything the lane cannot prove
    dead is trusted (a CLI that answers nothing readable must not cause a
    key re-mint storm).
    """
    result = runner(
        ["docker", "exec", container, "headscale", "preauthkeys", "list", "-o", "json"]
    )
    if result.returncode != 0:
        return True
    import time

    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return True
    if not isinstance(payload, list):
        return True
    for item in payload:
        if not isinstance(item, dict):
            continue
        listed = str(item.get("key", ""))
        if listed == key or (
            listed.endswith("-***") and key.startswith(listed[:-3])
        ):
            expiry = item.get("expiration")
            if isinstance(expiry, dict) and isinstance(
                expiry.get("seconds"), (int, float)
            ):
                return float(expiry["seconds"]) > time.time() + 300  # 5 min margin
            return True
    return False


def _parse_preauth_json(raw: str) -> str | None:

    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    for item in payload if isinstance(payload, list) else [payload]:
        if isinstance(item, dict):
            secret = item.get("Secret") or item.get("secret") or item.get("Key") or item.get("key")
            if isinstance(secret, str) and secret.strip():
                return secret.strip()
    return None


def _parse_preauth_table(raw: str) -> str | None:
    for line in raw.splitlines():
        for token in line.split():
            if len(token) >= 20 and all(c.isalnum() or c in "-_==" for c in token):
                return token
    return None


def _first_ip(ips: object, *, v6: bool) -> str | None:
    if not isinstance(ips, list):
        return None
    for item in ips:
        if isinstance(item, str) and (":" in item) == v6 and ("." in item) == (not v6):
            return item
    return None


def _run_command(command: list[str]) -> CommandResult:
    result = subprocess.run(command, check=False, capture_output=True, text=True)
    return CommandResult(returncode=result.returncode, stdout=result.stdout, stderr=result.stderr)
