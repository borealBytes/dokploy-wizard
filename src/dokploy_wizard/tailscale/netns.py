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
    addressing 169.254.<B>.0/30 — host side .1, netns side .2. ``B`` is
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
        host_ip=f"169.254.{octet}.1",
        ns_ip=f"169.254.{octet}.2",
        socket_path=f"{run_root}/{net_id}/tailscaled.sock",
        statedir=f"{state_root}/{net_id}",
        unit_path=f"{unit_root}/{UNIT_PREFIX}{net_id}.service",
        script_path=f"{lib_root}/{net_id}/setup.sh",
        key_dir=f"{run_root}/{net_id}",
    )


def render_setup_script(names: NetNames, *, dnat_ports: tuple[int, ...]) -> str:
    """Idempotent netns plumbing: re-running the script converges, never doubles."""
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
        f"ip netns exec \"$NS\" ip route replace default via {names.host_ip} dev {names.veth_ns}",
        "sysctl -q -w net.ipv4.ip_forward=1",
        (
            f"ip netns exec \"$NS\" iptables -t nat -C POSTROUTING -o {names.veth_ns} "
            f"-s {names.ns_ip}/32 -j MASQUERADE 2>/dev/null || "
            f"ip netns exec \"$NS\" iptables -t nat -A POSTROUTING -o {names.veth_ns} "
            f"-s {names.ns_ip}/32 -j MASQUERADE"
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
    for port in sorted(dnat_ports):
        lines.append(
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
        f"--tun-name={names.tun}\n"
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

    def teardown(self, *, net_id: str) -> None: ...


def node_plan(net_id: str, *, control_plane: bool) -> dict[str, object]:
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
        "dnat_ports": list(MANAGEMENT_PORTS) if control_plane else [],
        "ufw_allow_iface": names.veth_host if control_plane else None,
    }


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
        reason a re-login never burns the secret.
        """
        if self._state_dir is None:
            raise TailscaleError(
                f"cannot mint the join key for hosted tailnet '{net_id}': "
                "no state directory is wired for the key lane."
            )
        stored = read_stored_tailnet_key(self._state_dir, net_id)
        if stored is not None:
            return stored
        container = find_headscale_container(self._runner, service_name=service_name)
        key = headscale_preauth_key(
            runner=self._runner, container=container, user_login=user_login
        )
        store_tailnet_key(self._state_dir, net_id, key)
        return key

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
        Path(names.script_path).parent.mkdir(parents=True, exist_ok=True)
        Path(names.unit_path).parent.mkdir(parents=True, exist_ok=True)
        Path(names.script_path).write_text(
            render_setup_script(
                names,
                dnat_ports=MANAGEMENT_PORTS if control_plane else (),
            ),
            encoding="utf-8",
        )
        Path(names.script_path).chmod(0o755)
        Path(names.unit_path).write_text(render_unit(names), encoding="utf-8")
        self._run_ok(["systemctl", "daemon-reload"])
        unit = f"{UNIT_PREFIX}{net_id}.service"
        self._run_ok(["systemctl", "enable", "--now", unit])
        # enable --now is a no-op on an already-running unit; a re-render must
        # still take effect, so restart when the daemon is already up.
        if self.status(net_id=net_id, hostname=hostname) is not None:
            self._run_ok(["systemctl", "restart", unit])
        up = self.status(net_id=net_id, hostname=hostname)
        if up is not None and up.online:
            return up
        command = [
            TAILSCALE_BIN,
            f"--socket={names.socket_path}",
            "up",
            f"--hostname={hostname}",
            f"--auth-key={auth_key}",
        ]
        if login_server:
            command.append(f"--login-server={login_server}")
        if enable_ssh:
            command.append("--ssh")
        if tags:
            command.append(f"--advertise-tags={','.join(tags)}")
        if subnet_routes:
            command.append(f"--advertise-routes={','.join(subnet_routes)}")
        result = self._runner(command)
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
        if control_plane:
            # The DNAT'd management traffic arrives from the veth; the cage's
            # blanket tailscale0 doctrine repeats here, interface-scoped.
            self._run_ok(["ufw", "allow", "in", "on", names.veth_host])
        else:
            from dokploy_wizard.host_cage import tailnet_management_deny_commands

            for rule in tailnet_management_deny_commands(iface=names.veth_host):
                self._run_ok(list(rule))
        return status

    def status(self, *, net_id: str, hostname: str) -> TailscaleNodeStatus | None:
        names = self._names(net_id)
        result = self._runner(
            [TAILSCALE_BIN, f"--socket={names.socket_path}", "status", "--json"]
        )
        if result.returncode != 0 or result.stdout.strip() == "":
            return None
        import json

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
) -> str:
    """Mint a headscale preauth key through the server's own CLI (ADR 0027).

    The user is created first when missing (headscale has no implicit users);
    the key is reusable so a re-login never consumes the stored secret.
    """
    listed = runner(
        ["docker", "exec", container, "headscale", "users", "list", "--format", "json"]
    )
    exists = listed.returncode == 0 and user_login in listed.stdout
    if listed.returncode != 0:
        # Older/newer CLI format flags: fall back to the default table.
        listed = runner(["docker", "exec", container, "headscale", "users", "list"])
        exists = listed.returncode == 0 and user_login in listed.stdout
    if not exists:
        created = runner(
            ["docker", "exec", container, "headscale", "users", "create", user_login]
        )
        if created.returncode != 0 and "already exists" not in created.stderr:
            detail = created.stderr.strip()
            msg = f"headscale user '{user_login}' could not be created"
            raise TailscaleError(f"{msg}: {detail}" if detail else msg)
    create = [
        "docker", "exec", container, "headscale", "preauthkeys", "create",
        "--user", user_login,
    ]
    if reusable:
        create.append("--reusable")
    result = runner(create + ["--format", "json"])
    key = _parse_preauth_json(result.stdout) if result.returncode == 0 else None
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


def _parse_preauth_json(raw: str) -> str | None:
    import json

    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    for item in payload if isinstance(payload, list) else [payload]:
        if isinstance(item, dict):
            secret = item.get("Secret") or item.get("secret") or item.get("Key")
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
