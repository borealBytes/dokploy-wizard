# ADR 0036: the namespace lane — deterministic names, idempotent setup script,
# the subprocess provisioner (fake runner, injected roots), the headscale key
# mint, and the multi-lane reconciler with its per-net ledger rows.

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest

from dokploy_wizard.state.env import resolve_desired_state
from dokploy_wizard.state.models import (
    DesiredState,
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
)
from dokploy_wizard.tailscale import CommandResult, TailscaleError
from dokploy_wizard.tailscale.models import (
    TailscaleManagedResource,
    TailscaleNodeStatus,
    TailscalePhase,
)
from dokploy_wizard.tailscale.netns import (
    ShellNetnsProvisioner,
    find_headscale_container,
    net_names,
    read_stored_tailnet_key,
    render_setup_script,
    render_unit,
    store_tailnet_key,
)
from dokploy_wizard.tailscale.reconciler import (
    TAILSCALE_NODE_RESOURCE_TYPE,
    build_tailscale_ledger,
    reconcile_tailscale,
)

# -- names ---------------------------------------------------------------------------


def test_net_names_are_deterministic_and_disjoint() -> None:
    a = net_names("personal")
    b = net_names("work")
    assert a == net_names("personal")  # stable across passes
    assert a.netns == "dw-personal"
    assert a.veth_ns == "ts0"
    assert a.veth_host == f"v-{a.token}h" and len(a.token) == 6
    assert a.tun == f"dw{a.token}"
    # 169.253.<B>.0/30 (not link-local — tailscaled ignores 169.254/16
    # links): B divisible by 4, inside 4..248, host .1 / node .2.
    octet = a.octet
    assert octet % 4 == 0 and 4 <= octet <= 248
    assert (a.host_ip, a.ns_ip) == (f"169.253.{octet}.1", f"169.253.{octet}.2")
    # A list reorder never moves plumbing: names derive from the id alone.
    assert b.netns == "dw-work" and a.octet != b.octet


def test_net_names_roots_are_injectable() -> None:
    roots = {
        "unit_root": "/tmp/u",
        "lib_root": "/tmp/l",
        "state_root": "/tmp/s",
        "run_root": "/tmp/r",
    }
    names = net_names("hosted", **roots)
    assert names.unit_path == "/tmp/u/dokploy-wizard-tailnet-hosted.service"
    assert names.script_path == "/tmp/l/hosted/setup.sh"
    assert names.statedir == "/tmp/s/hosted"
    assert names.socket_path == "/tmp/r/hosted/tailscaled.sock"


# -- setup script / unit -------------------------------------------------------------


def test_setup_script_deletes_then_adds_so_toggle_off_converges() -> None:
    names = net_names("hosted")
    on = render_setup_script(names, dnat_ports=(22, 3000, 8124))
    # Every management port gets an unconditional delete loop first…
    for port in (22, 3000, 8124):
        assert f"iptables -t nat -D PREROUTING -i {names.tun} -p tcp --dport {port}" in on
    # …and an add only for the ports the toggle selected.
    adds = [line for line in on.splitlines() if " -A PREROUTING " in line]
    assert len(adds) == 3
    assert all("--to-destination" in line and names.host_ip in line for line in adds)
    # Off: same deletes, zero DNAT adds — the stale doors close on re-apply.
    off = render_setup_script(names, dnat_ports=())
    assert any(" -D PREROUTING " in line for line in off.splitlines())
    assert not any(" -A PREROUTING " in line for line in off.splitlines())
    # Always-on plumbing: netns, veth, MASQUERADE, forwarding, default route.
    for needle in ("ip netns add", "type veth", "MASQUERADE", "ip route replace default"):
        assert needle in off
    # Box-measured survival lines (ADR 0036 addenda): a host with a DROP
    # FORWARD policy needs the lane's own accepts; a netns with no DNS needs
    # its own resolv.conf; and internet-transit traffic from the /30 needs
    # host-side masquerade or the uplink silently never answers.
    for needle in (
        f"iptables -A FORWARD -i {names.veth_host} -j ACCEPT",
        f"iptables -A FORWARD -o {names.veth_host} -m conntrack",
        f"/etc/netns/{names.netns}/resolv.conf",
        "mount --bind",
        "MASQ_DEV",
    ):
        assert needle in off


def test_render_unit_runs_script_then_namespace_daemon() -> None:
    names = net_names("hosted")
    unit = render_unit(names)
    assert f"ExecStartPre=/usr/bin/env bash {names.script_path}" in unit
    assert f"ip netns exec {names.netns}" in unit
    assert f"--statedir={names.statedir}" in unit
    assert f"--socket={names.socket_path}" in unit
    # box-measured: tailscaled's flag is --tun; --tun-name looped the unit INVALIDARGUMENT
    assert f"--tun={names.tun}" in unit
    assert "Restart=always" in unit


# -- provisioner (fake runner, injected roots) ---------------------------------------

VALUES = {
    "TAILSCALE_MOCK_INSTALLED": "true",
    "TAILSCALE_STATUS_RETRY_ATTEMPTS": "1",
    "TAILSCALE_STATUS_RETRY_INTERVAL_SECONDS": "0",
}


def _roots(tmp_path: Path) -> dict[str, str]:
    return {
        "unit_root": str(tmp_path / "system"),
        "lib_root": str(tmp_path / "lib"),
        "state_root": str(tmp_path / "state"),
        "run_root": str(tmp_path / "run"),
    }


@dataclass
class Runner:
    """Responds to every command the namespace lane issues; records the calls."""

    calls: list[list[str]] = field(default_factory=list)
    online_after_up: bool = True
    upped: bool = False
    # The live-lane case: the node is already registered and online before
    # this pass (so `up` must never run again).
    already_online: bool = False
    # The probe-lane case: the socket's binary vanished from the host.
    missing_binary: bool = False
    self_hostname: str = "box-h"
    json_flag_ok: bool = True
    users: str = '[{"id": 1, "name": "dw-node"}]'  # v0.29.8 `-o json` shape (measured)
    preauth_json: str = '{"user": {"id": 1}, "id": 1, "key": "hskey-auth-pak-abc"}'
    preauth_list_json: str | None = None  # overrides the LIST reply (masked keys)
    users_created: list[str] = field(default_factory=list)
    # The answer to `tailscale debug prefs`: None keeps the daemon silent
    # (empty stdout — the SSH convergence lane must then leave the node
    # alone); a bool reports the RunSSH pref the toggle is compared against.
    run_ssh: bool | None = None

    def __call__(self, command: list[str]) -> CommandResult:
        self.calls.append(command)
        if command[:2] == ["systemctl", "daemon-reload"]:
            return CommandResult(0, "", "")
        if command[:2] == ["systemctl", "enable"]:
            return CommandResult(0, "", "")
        if command[:2] == ["systemctl", "restart"]:
            return CommandResult(0, "", "")
        if command[:2] == ["systemctl", "disable"]:
            return CommandResult(0, "", "")
        if command[:2] == ["ip", "netns"]:
            return CommandResult(0, "", "")
        if command[:1] == ["ufw"] or command[:2] == ["sh", "-c"]:
            return CommandResult(0, "", "")
        if command[:2] == ["tailscale", "up"] or (
            command[:2][0] == "tailscale" and "up" in command
        ):
            if self.online_after_up:
                self.upped = True
                return CommandResult(0, "", "")
            return CommandResult(1, "", "never connected")
        if "debug" in command and "prefs" in command:
            if self.run_ssh is None:
                return CommandResult(0, "", "")
            return CommandResult(
                0,
                json.dumps({"RunSSH": self.run_ssh, "Hostname": self.self_hostname}),
                "",
            )
        if "status" in command:
            if self.missing_binary:
                raise FileNotFoundError("tailscale")
            if self.already_online:
                payload = {
                    "Self": {
                        "HostName": self.self_hostname,
                        "Online": True,
                        "LoginName": "svc@hosted",
                        "TailscaleIPs": ["100.64.0.7"],
                    }
                }
                return CommandResult(0, json.dumps(payload), "")
            if not self.online_after_up or not self.upped:
                return CommandResult(1, "", "stopped")
            payload = {
                "Self": {
                    "HostName": self.self_hostname,
                    "Online": True,
                    "LoginName": "svc@hosted",
                    "TailscaleIPs": ["100.64.0.7", "fd7a::7"],
                }
            }
            return CommandResult(0, json.dumps(payload), "")
        if command[:2] == ["docker", "ps"]:
            return CommandResult(0, "abc123\n", "")
        if command[:5] == ["docker", "exec", "abc123", "headscale", "users"]:
            if "create" in command:
                login = command[-1]
                self.users_created.append(login)
                if self.users.strip() == "[]":  # the create becomes listable
                    self.users = f'[{{"id": 1, "name": "{login}"}}]'
                return CommandResult(0, "", "")
            if not self.json_flag_ok and ("--format" in command or "-o" in command):
                return CommandResult(2, "", "unknown flag")
            return CommandResult(0, self.users, "")
        if command[:5] == ["docker", "exec", "abc123", "headscale", "preauthkeys"]:
            if not self.json_flag_ok and ("--format" in command or "-o" in command):
                return CommandResult(2, "", "unknown flag")
            if "list" in command and self.preauth_list_json is not None:
                return CommandResult(0, self.preauth_list_json, "")
            return CommandResult(0, self.preauth_json, "")
        return CommandResult(0, "", "")


def _provisioner(tmp_path: Path, runner: Runner) -> ShellNetnsProvisioner:
    return ShellNetnsProvisioner(
        VALUES,
        runner,
        state_dir=tmp_path / "state-dir",
        roots=_roots(tmp_path),
    )


def test_ensure_writes_lane_and_joins_with_control_plane(tmp_path: Path) -> None:
    runner = Runner()
    provisioner = _provisioner(tmp_path, runner)
    status = provisioner.ensure(
        net_id="hosted",
        hostname="box-h",
        login_server="https://head.example.com",
        auth_key="pak-abc123",
        tags=("tag:dokploy",),
        subnet_routes=("10.77.0.0/16",),
        enable_ssh=False,
        control_plane=True,
    )
    assert status.online and status.ipv4 == "100.64.0.7"
    names = net_names("hosted", **_roots(tmp_path))
    unit = Path(names.unit_path).read_text(encoding="utf-8")
    assert names.unit_path.endswith("dokploy-wizard-tailnet-hosted.service")
    assert "Description=Dokploy Wizard tailnet node hosted" in unit
    script = Path(names.script_path).read_text(encoding="utf-8")
    assert " -A PREROUTING " in script  # cp on: the trio is DNAT-ed
    assert Path(names.script_path).stat().st_mode & 0o777 == 0o755
    up = next(call for call in runner.calls if "up" in call and call[0] == "tailscale")
    assert "--login-server=https://head.example.com" in up
    assert "--auth-key=pak-abc123" in up
    assert "--advertise-tags=tag:dokploy" in up
    assert "--advertise-routes=10.77.0.0/16" in up
    assert ["ufw", "allow", "in", "on", names.veth_host] in runner.calls
    assert ["systemctl", "enable", "--now", "dokploy-wizard-tailnet-hosted.service"] in runner.calls


def test_ensure_control_plane_off_denies_the_trio(tmp_path: Path) -> None:
    runner = Runner(self_hostname="box-q")
    provisioner = _provisioner(tmp_path, runner)
    provisioner.ensure(
        net_id="quiet",
        hostname="box-q",
        login_server=None,
        auth_key="tskey-q",
        tags=(),
        subnet_routes=(),
        enable_ssh=False,
        control_plane=False,
    )
    names = net_names("quiet", **_roots(tmp_path))
    script = Path(names.script_path).read_text(encoding="utf-8")
    assert " -A PREROUTING " not in script  # no DNAT doors
    assert not any(call[:1] == ["ufw"] for call in runner.calls)
    denies = [call for call in runner.calls if call[:2] == ["sh", "-c"]]
    assert len(denies) == 3
    assert all(names.veth_host in call[2] for call in denies)
    ups = [c for c in runner.calls if c[0] == "tailscale" and "up" in c]
    assert not any("--login-server" in " ".join(c) for c in ups)


def test_ensure_surfaces_tailscale_up_failure(tmp_path: Path) -> None:
    runner = Runner(online_after_up=False)
    provisioner = _provisioner(tmp_path, runner)
    with pytest.raises(TailscaleError, match="tailnet 'hosted'"):
        provisioner.ensure(
            net_id="hosted",
            hostname="box-h",
            login_server=None,
            auth_key="k",
            tags=(),
            subnet_routes=(),
            enable_ssh=False,
            control_plane=True,
        )


def test_status_requires_matching_hostname(tmp_path: Path) -> None:
    provisioner = _provisioner(tmp_path, Runner(self_hostname="other"))
    assert provisioner.status(net_id="hosted", hostname="box-h") is None


def test_teardown_disables_and_removes_files(tmp_path: Path) -> None:
    runner = Runner()
    provisioner = _provisioner(tmp_path, runner)
    provisioner.ensure(
        net_id="hosted",
        hostname="box-h",
        login_server=None,
        auth_key="k",
        tags=(),
        subnet_routes=(),
        enable_ssh=False,
        control_plane=True,
    )
    names = net_names("hosted", **_roots(tmp_path))
    provisioner.teardown(net_id="hosted")
    assert not Path(names.unit_path).exists()
    assert not Path(names.script_path).exists()
    disable = ["systemctl", "disable", "--now", "dokploy-wizard-tailnet-hosted.service"]
    assert disable in runner.calls
    assert ["ip", "netns", "rm", "dw-hosted"] in runner.calls


# -- headscale key lane ---------------------------------------------------------------


def test_ensure_hosted_key_mints_once_and_stores_0600(tmp_path: Path) -> None:
    runner = Runner()
    provisioner = _provisioner(tmp_path, runner)
    key = provisioner.ensure_hosted_key(
        net_id="hosted", service_name="st-headscale", user_login="dw-node"
    )
    assert key == "hskey-auth-pak-abc"
    # box-measured v0.29.8: `preauthkeys create --user` parses as uint —
    # the lane must pass the numeric id, never the login.
    preauth = next(c for c in runner.calls if "preauthkeys" in c)
    assert preauth[preauth.index("--user") + 1] == "1"
    path = tmp_path / "state-dir" / "tailnet-keys" / "hosted.key"
    assert path.read_text(encoding="utf-8").strip() == "hskey-auth-pak-abc"
    assert path.stat().st_mode & 0o777 == 0o600
    # Second call reads the file lane: the stored key is only PROBED
    # (list, never create) — the liveness check is what lets an expired key
    # re-mint transparently instead of failing the join with "authkey expired".
    runner.calls.clear()
    assert (
        provisioner.ensure_hosted_key(
            net_id="hosted", service_name="st-headscale", user_login="dw-node"
        )
        == "hskey-auth-pak-abc"
    )
    preauth_calls = [c for c in runner.calls if "preauthkeys" in c]
    assert all("list" in c for c in preauth_calls)  # probe only, no re-mint


def _preauth_list(seconds_left: int) -> str:
    """A v0.29.8 `preauthkeys list -o json` entry for hskey-auth-pak-abc.

    The mask shape is box-measured: headscale replaces the trailing secret
    segments with *** but keeps the prefix and the absolute expiry.
    """
    import json as _json
    import time as _time

    return _json.dumps(
        [
            {
                "id": 7,
                "key": "hskey-auth-pak-***",
                "reusable": True,
                "expiration": {
                    "seconds": int(_time.time()) + seconds_left,
                    "nanos": 0,
                },
            }
        ]
    )


def test_ensure_hosted_key_remints_when_the_stored_key_expired(tmp_path: Path) -> None:
    # box-measured: headscale v0.29.8 applies an implicit 1 h expiry — a lane
    # that trusted its stored file forever died on "authkey expired" hours in.
    provisioner0 = ShellNetnsProvisioner(
        VALUES, Runner(), state_dir=tmp_path / "state-dir", roots=_roots(tmp_path)
    )
    provisioner0.ensure_hosted_key(
        net_id="hosted", service_name="st-headscale", user_login="dw-node"
    )  # seeds the file with hskey-auth-pak-abc
    runner = Runner(preauth_list_json=_preauth_list(-1))  # the hour is long gone
    provisioner = _provisioner(tmp_path, runner)
    key = provisioner.ensure_hosted_key(
        net_id="hosted", service_name="st-headscale", user_login="dw-node"
    )
    assert key == "hskey-auth-pak-abc"  # fake create returns the same value…
    creates = [c for c in runner.calls if "preauthkeys" in c and "create" in c]
    assert creates  # …but a fresh mint demonstrably ran
    assert "--expiration" in creates[0]  # and it will not expire in an hour
    assert creates[0][creates[0].index("--expiration") + 1] == "87600h"


def test_ensure_hosted_key_keeps_a_live_stored_key(tmp_path: Path) -> None:
    provisioner0 = ShellNetnsProvisioner(
        VALUES, Runner(), state_dir=tmp_path / "state-dir", roots=_roots(tmp_path)
    )
    provisioner0.ensure_hosted_key(
        net_id="hosted", service_name="st-headscale", user_login="dw-node"
    )
    runner = Runner(preauth_list_json=_preauth_list(3600))
    provisioner = _provisioner(tmp_path, runner)
    key = provisioner.ensure_hosted_key(
        net_id="hosted", service_name="st-headscale", user_login="dw-node"
    )
    assert key == "hskey-auth-pak-abc"
    assert not [c for c in runner.calls if "preauthkeys" in c and "create" in c]


def test_ensure_hosted_key_creates_the_missing_user(tmp_path: Path) -> None:
    runner = Runner(users="[]")
    provisioner = _provisioner(tmp_path, runner)
    provisioner.ensure_hosted_key(
        net_id="hosted", service_name="st-headscale", user_login="dw-node"
    )
    creates = [
        c
        for c in runner.calls
        if c[:5] == ["docker", "exec", "abc123", "headscale", "users"]
        and c[5:] == ["create", "dw-node"]
    ]
    assert creates


def test_key_mint_falls_back_when_the_json_flag_is_rejected(tmp_path: Path) -> None:
    runner = Runner(json_flag_ok=False, preauth_json="pak-table-shape-0123456789")
    # measured table shape (ANSI-stripped): pipe columns, login under the
    # legacy Username header — the matcher takes the exact cell, id column 0
    runner.users = (
        "ID | Name | Username | Email | Created\n"
        "1 |  | dw-node |  | 2026-12-16 20:19:20\n"
    )
    provisioner = _provisioner(tmp_path, runner)
    key = provisioner.ensure_hosted_key(
        net_id="hosted", service_name="st-headscale", user_login="dw-node"
    )
    assert key == "pak-table-shape-0123456789"
    preauth_calls = [c for c in runner.calls if "preauthkeys" in c]
    assert preauth_calls[0][-1] == "json"  # JSON was tried first…
    assert "--format" not in preauth_calls[-1]  # …and the table fallback answered


def test_find_headscale_container_requires_a_running_service(tmp_path: Path) -> None:
    runner = Runner()
    assert (
        find_headscale_container(runner, service_name="st-headscale") == "abc123"
    )

    def empty(command: list[str]) -> CommandResult:
        runner.calls.append(command)
        return CommandResult(0, "", "")

    with pytest.raises(TailscaleError, match="not running"):
        find_headscale_container(empty, service_name="st-headscale")


def test_store_and_read_key_lane(tmp_path: Path) -> None:
    store_tailnet_key(tmp_path, "personal", "tskey-p")
    assert read_stored_tailnet_key(tmp_path, "personal") == "tskey-p"
    assert read_stored_tailnet_key(tmp_path, "absent") is None


# -- reconciler multi-lane ------------------------------------------------------------


class FakeBackend:
    """Host-daemon lane backend: apply, then reuse the row it handed back."""

    def __init__(self) -> None:
        self.applied: list[str] = []
        self._node: TailscaleManagedResource | None = None

    def apply(
        self,
        *,
        resource_name: str,
        auth_key: str,
        enable_ssh: bool = False,
        tags: tuple[str, ...] = (),
        subnet_routes: tuple[str, ...] = (),
    ) -> TailscaleManagedResource:
        del auth_key, enable_ssh, tags, subnet_routes
        self.applied.append(resource_name)
        self._node = TailscaleManagedResource(
            action="reuse_owned", resource_id=f"node-{resource_name}", resource_name=resource_name
        )
        return self._node

    def get_node(self, resource_id: str) -> TailscaleManagedResource | None:
        if self._node is not None and self._node.resource_id == resource_id:
            return self._node
        return None

    def find_node_by_name(self, resource_name: str) -> TailscaleManagedResource | None:
        del resource_name
        return None

    def get_status(self, hostname: str) -> TailscaleNodeStatus | None:
        return TailscaleNodeStatus(
            hostname=hostname, online=True, login_name=None, ipv4=None, ipv6=None
        )

    def disconnect(self) -> None:
        return None


@dataclass
class FakeProvisioner:
    ensured: list[dict[str, object]] = field(default_factory=list)
    torn: list[str] = field(default_factory=list)
    refreshed: list[dict[str, object]] = field(default_factory=list)
    # Live health by net id: an absent (or None) entry means the socket answers
    # nothing, a status means the lane is up under that name.
    live: dict[str, TailscaleNodeStatus | None] = field(default_factory=dict)

    def ensure(self, **kwargs: object) -> TailscaleNodeStatus:
        self.ensured.append(kwargs)
        return TailscaleNodeStatus(
            hostname=str(kwargs["hostname"]),
            online=True,
            login_name=None,
            ipv4="100.64.0.9",
            ipv6=None,
        )

    def refresh(self, **kwargs: object) -> None:
        self.refreshed.append(kwargs)

    def status(self, *, net_id: str, hostname: str) -> TailscaleNodeStatus | None:
        del hostname
        return self.live.get(net_id)

    def teardown(self, *, net_id: str) -> None:
        self.torn.append(net_id)


def _three_net_state() -> DesiredState:
    return resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "ROOT_DOMAIN": "example.com",
                "STACK_NAME": "st",
                "ENABLE_HEADSCALE": "true",
                "TAILNETS": "personal,work,hosted",
                "TAILNET_PERSONAL_AUTH_KEY": "tskey-p",
                "TAILNET_PERSONAL_HOSTNAME": "box-p",
                "TAILNET_WORK_AUTH_KEY": "tskey-w",
                "TAILNET_WORK_HOSTNAME": "box-w",
                "TAILNET_HOSTED_MODE": "hosted",
                "TAILNET_HOSTED_AUTH_KEY": "pak-abc123",
                "TAILNET_HOSTED_HOSTNAME": "st-hosted",
                "TAILNET_HOSTED_CONTROL_PLANE": "false",
            },
        )
    )


def test_three_lanes_join_their_own_rows_and_ledger() -> None:
    state = _three_net_state()
    backend, provisioner = FakeBackend(), FakeProvisioner()
    phase = reconcile_tailscale(
        dry_run=False,
        raw_env=_three_raw(),
        desired_state=state,
        ownership_ledger=OwnershipLedger(
            format_version=1,
            resources=(
                OwnedResource(
                    resource_type=TAILSCALE_NODE_RESOURCE_TYPE,
                    resource_id="node-gone",
                    scope="stack:st:tailscale:gone",
                ),
            ),
        ),
        backend=backend,
        provisioner=provisioner,
        state_dir=None,
    )
    # First join net rides the host daemon (applied exactly once)…
    assert backend.applied == ["box-p"]
    # …every other net through its own namespace daemon.
    assert [kwargs["net_id"] for kwargs in provisioner.ensured] == ["work", "hosted"]
    hosted = provisioner.ensured[1]
    assert hosted["login_server"] == "https://headscale.example.com"
    assert hosted["control_plane"] is False
    # Lanes report per-net, and the vanished lane got torn down.
    rows = {row["net_id"]: row for row in phase.result.tailnets}
    assert rows["personal"]["lane"] == "host-daemon"
    assert rows["work"]["lane"] == "namespace" and rows["work"]["online"] is True
    assert rows["hosted"]["dnat_ports"] == []
    assert provisioner.torn == ["gone"]
    # Ledger: one row per lane, per-net scopes.
    ledger = build_tailscale_ledger(
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        stack_name="st",
        node_resource_id=phase.node_resource_id,
        net_resource_entries=phase.net_resource_entries,
    )
    scopes = {resource.scope: resource.resource_id for resource in ledger.resources}
    assert scopes == {
        "stack:st:tailscale": "node-box-p",
        "stack:st:tailscale:work": "box-w@work",
        "stack:st:tailscale:hosted": "st-hosted@hosted",
    }


def _three_raw() -> RawEnvInput:
    return RawEnvInput(
        format_version=1,
        values={
            "ROOT_DOMAIN": "example.com",
            "STACK_NAME": "st",
            "ENABLE_HEADSCALE": "true",
            "TAILNETS": "personal,work,hosted",
            "TAILNET_PERSONAL_AUTH_KEY": "tskey-p",
            "TAILNET_WORK_AUTH_KEY": "tskey-w",
            "TAILNET_HOSTED_MODE": "hosted",
            "TAILNET_HOSTED_AUTH_KEY": "pak-abc123",
        },
    )


def test_dry_run_plans_every_lane_without_a_provisioner() -> None:
    state = _three_net_state()
    phase = reconcile_tailscale(
        dry_run=True,
        raw_env=_three_raw(),
        desired_state=state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=FakeBackend(),
        provisioner=None,
        state_dir=None,
    )
    assert phase.result.outcome == "plan_only"
    lanes = {row["net_id"]: row["lane"] for row in phase.result.tailnets}
    assert lanes == {
        "personal": "host-daemon",
        "work": "namespace",
        "hosted": "namespace",
    }
    # No provisioner means no probe: the rows carry the plan, not health.
    assert "online" not in _lane_rows(phase)["work"]
    assert "online" not in _lane_rows(phase)["hosted"]


def _lane_rows(phase: TailscalePhase) -> dict[str, dict[str, object]]:
    return {str(row["net_id"]): row for row in phase.result.tailnets}


def _online(hostname: str) -> TailscaleNodeStatus:
    return TailscaleNodeStatus(
        hostname=hostname,
        online=True,
        login_name=None,
        ipv4="100.64.0.9",
        ipv6=None,
    )


def test_dry_run_with_a_provisioner_probes_live_netns_health() -> None:
    # ADR 0036 drift lane: the dry-run pass reports a namespace lane's live
    # health, so a silent socket reads as offline instead of as "unknown".
    provisioner = FakeProvisioner(live={"work": _online("box-w")})
    phase = reconcile_tailscale(
        dry_run=True,
        raw_env=_three_raw(),
        desired_state=_three_net_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=FakeBackend(),
        provisioner=provisioner,
        state_dir=None,
    )
    assert phase.result.outcome == "plan_only"
    rows = {row["net_id"]: row for row in phase.result.tailnets}
    assert rows["work"]["online"] is True
    assert rows["hosted"]["online"] is False
    # The probe reports the live SSH pref too: None here means "the fake
    # never spoke prefs", which the drift check must read as NOT drift.
    assert rows["work"]["ssh_enabled"] is None
    assert rows["work"]["enable_ssh"] is False
    assert rows["work"]["dnat_ports"] == [22, 3000, 8124]
    assert provisioner.ensured == [] and provisioner.refreshed == []


def test_live_lane_converges_by_refresh_not_a_rejoin() -> None:
    # A lane that is already up must still re-render its files and firewall
    # posture (the reference box kept a setup script one revision behind the
    # live plumbing); it does not need `tailscale up` again.
    provisioner = FakeProvisioner(live={"work": _online("box-w")})
    phase = reconcile_tailscale(
        dry_run=False,
        raw_env=_three_raw(),
        desired_state=_three_net_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=FakeBackend(),
        provisioner=provisioner,
        state_dir=None,
    )
    assert [kwargs["net_id"] for kwargs in provisioner.ensured] == ["hosted"]
    (refreshed,) = provisioner.refreshed
    assert refreshed["net_id"] == "work"
    assert refreshed["hostname"] == "box-w"
    assert refreshed["login_server"] is None  # a joined extra net, not the hosted one
    assert refreshed["enable_ssh"] is False
    assert refreshed["control_plane"] is True
    rows = {row["net_id"]: row for row in phase.result.tailnets}
    assert rows["work"]["online"] is True


def test_missing_join_key_names_its_own_env_field() -> None:
    raw = _three_raw()
    raw.values.pop("TAILNET_WORK_AUTH_KEY")
    provisioner = FakeProvisioner()
    with pytest.raises(TailscaleError, match="TAILNET_WORK_AUTH_KEY"):
        reconcile_tailscale(
            dry_run=False,
            raw_env=raw,
            desired_state=_three_net_state(),
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            backend=FakeBackend(),
            provisioner=provisioner,
            state_dir=None,
        )
    # The lane that already joined applied; only the keyless one failed.
    assert [kwargs["net_id"] for kwargs in provisioner.ensured] == []


def test_key_file_lane_feeds_the_join(tmp_path: Path) -> None:
    raw = _three_raw()
    raw.values.pop("TAILNET_WORK_AUTH_KEY")
    store_tailnet_key(tmp_path, "work", "tskey-file-lane")
    provisioner = FakeProvisioner()
    reconcile_tailscale(
        dry_run=False,
        raw_env=raw,
        desired_state=_three_net_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=FakeBackend(),
        provisioner=provisioner,
        state_dir=tmp_path,
    )
    work = next(k for k in provisioner.ensured if k["net_id"] == "work")
    assert work["auth_key"] == "tskey-file-lane"


def test_legacy_mirrors_still_reconcile_the_single_host_lane() -> None:
    from dokploy_wizard.core.models import SharedCorePlan
    from dokploy_wizard.state.models import DesiredState

    manual = DesiredState(
        format_version=1,
        stack_name="st",
        root_domain="example.com",
        dokploy_url="https://dokploy.example.com",
        dokploy_api_url=None,
        enable_tailscale=True,
        tailscale_hostname="box-legacy",
        tailscale_enable_ssh=False,
        tailscale_tags=(),
        tailscale_subnet_routes=(),
        cloudflare_access_otp_emails=(),
        enabled_features=(),
        selected_packs=(),
        enabled_packs=(),
        hostnames={},
        seaweedfs_access_key=None,
        seaweedfs_secret_key=None,
        shared_core=SharedCorePlan(
            network_name="st-shared", postgres=None, redis=None, allocations=()
        ),
        tailnets=(),
    )
    backend = FakeBackend()
    phase = reconcile_tailscale(
        dry_run=False,
        raw_env=RawEnvInput(
            format_version=1,
            values={
                "ROOT_DOMAIN": "example.com",
                "STACK_NAME": "st",
                "ENABLE_TAILSCALE": "true",
                "TAILSCALE_HOSTNAME": "box-legacy",
                "TAILSCALE_AUTH_KEY": "tskey-legacy",
            },
        ),
        desired_state=manual,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
        provisioner=None,
        state_dir=None,
    )
    assert backend.applied == ["box-legacy"]
    assert phase.result.tailnets[0]["lane"] == "host-daemon"


def test_hosted_lane_without_headscale_hostname_is_fatal() -> None:
    broken = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "ROOT_DOMAIN": "example.com",
                "STACK_NAME": "st",
                "ENABLE_HEADSCALE": "true",
                "TAILNETS": "hosted",
                "TAILNET_HOSTED_MODE": "hosted",
                "TAILNET_HOSTED_HOSTNAME": "st-hosted",
            },
        )
    )
    broken.hostnames.pop("headscale")
    with pytest.raises(TailscaleError, match="no headscale hostname"):
        reconcile_tailscale(
            dry_run=False,
            raw_env=_three_raw(),
            desired_state=broken,
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            backend=FakeBackend(),
            provisioner=FakeProvisioner(),
            state_dir=None,
        )


# -- host-lane drift lane (ADR 0036 addendum, measured 2026-12-16) ------------------


class DriftedBackend:
    """Models the reference-box state after the spent-key re-registration:
    the ledger row says ``openmerge``, the daemon's self auto-suffixed to
    ``openmerge-2``, and ``tailscale up`` under the desired name re-claims
    the name in place on the SAME tailnet identity (reusable key)."""

    def __init__(self, *, reclaim: bool = True) -> None:
        self.self_name = "openmerge-2"
        self.reclaim = reclaim
        self.applied: list[str] = []

    def get_node(self, resource_id: str) -> TailscaleManagedResource | None:
        if resource_id != self.self_name:
            return None
        return TailscaleManagedResource(
            action="reuse_owned", resource_id=resource_id, resource_name=resource_id
        )

    def find_node_by_name(self, resource_name: str) -> TailscaleManagedResource | None:
        del resource_name
        return None

    def apply(
        self,
        *,
        resource_name: str,
        auth_key: str,
        enable_ssh: bool,
        tags: tuple[str, ...],
        subnet_routes: tuple[str, ...],
    ) -> TailscaleManagedResource:
        del auth_key, enable_ssh, tags, subnet_routes
        self.applied.append(resource_name)
        if self.reclaim:
            self.self_name = resource_name
        return TailscaleManagedResource(
            action="reuse_existing", resource_id=self.self_name, resource_name=self.self_name
        )

    def get_status(self, resource_name: str) -> TailscaleNodeStatus | None:
        if resource_name != self.self_name:
            return None
        return TailscaleNodeStatus(
            hostname=self.self_name, online=True, login_name=None, ipv4=None, ipv6=None
        )

    def disconnect(self) -> None:
        return None


def _drift_env() -> RawEnvInput:
    return RawEnvInput(
        format_version=1,
        values={
            "ROOT_DOMAIN": "example.com",
            "STACK_NAME": "st",
            "TAILNETS": "tailscale",
            "TAILNET_TAILSCALE_HOSTNAME": "openmerge",
            "TAILNET_TAILSCALE_AUTH_KEY": "tskey-reusable",
        },
    )


def _drift_ledger() -> OwnershipLedger:
    # The pre-drift row: written when the node still answered to the name.
    return OwnershipLedger(
        format_version=1,
        resources=(
            OwnedResource(
                resource_type=TAILSCALE_NODE_RESOURCE_TYPE,
                resource_id="openmerge",
                scope="stack:st:tailscale",
            ),
        ),
    )


def test_host_lane_drift_dry_run_plans_the_reclaim() -> None:
    state = resolve_desired_state(_drift_env())
    phase = reconcile_tailscale(
        dry_run=True,
        raw_env=_drift_env(),
        desired_state=state,
        ownership_ledger=_drift_ledger(),
        backend=DriftedBackend(),
        provisioner=None,
        state_dir=None,
    )
    assert phase.result.outcome == "plan_only"
    assert phase.result.node is not None and phase.result.node.action == "update"
    assert any("re-claim" in note for note in phase.result.notes)


def test_host_lane_drift_apply_reclaims_in_place_and_rekeys_the_ledger() -> None:
    state = resolve_desired_state(_drift_env())
    backend = DriftedBackend()
    phase = reconcile_tailscale(
        dry_run=False,
        raw_env=_drift_env(),
        desired_state=state,
        ownership_ledger=_drift_ledger(),
        backend=backend,
        provisioner=None,
        state_dir=None,
    )
    assert backend.applied == ["openmerge"]  # one tailscale up, same identity
    assert phase.result.outcome == "applied"
    assert phase.node_resource_id == "openmerge"
    assert any("drifted" in note for note in phase.result.notes)
    ledger = build_tailscale_ledger(
        existing_ledger=_drift_ledger(),
        stack_name="st",
        node_resource_id=phase.node_resource_id,
        net_resource_entries=phase.net_resource_entries,
    )
    rows = [r for r in ledger.resources if r.resource_type == TAILSCALE_NODE_RESOURCE_TYPE]
    assert [(r.resource_id, r.scope) for r in rows] == [("openmerge", "stack:st:tailscale")]


def test_host_lane_drift_reclaim_failure_names_the_ghost_rows() -> None:
    state = resolve_desired_state(_drift_env())
    with pytest.raises(TailscaleError, match="admin console"):
        reconcile_tailscale(
            dry_run=False,
            raw_env=_drift_env(),
            desired_state=state,
            ownership_ledger=_drift_ledger(),
            backend=DriftedBackend(reclaim=False),
            provisioner=None,
            state_dir=None,
        )


# -- live-lane convergence + probe hardening (ADR 0036 addendum) --------------------


def test_status_treats_a_missing_binary_as_an_offline_lane(tmp_path: Path) -> None:
    # The drift probe must not explode on a host whose tailscale vanished: an
    # unreadable lane is an offline one, and the apply re-claims it.
    provisioner = _provisioner(tmp_path, Runner(missing_binary=True))
    assert provisioner.status(net_id="hosted", hostname="box-h") is None


def test_ensure_lands_the_veth_posture_before_the_online_shortcut(tmp_path: Path) -> None:
    runner = Runner(already_online=True)
    status = _provisioner(tmp_path, runner).ensure(
        net_id="hosted",
        hostname="box-h",
        login_server="https://head.example.com",
        auth_key="pak-abc123",
        tags=(),
        subnet_routes=(),
        enable_ssh=False,
        control_plane=True,
    )
    assert status.online is True
    # No re-join for a node that is already up…
    assert not [call for call in runner.calls if call[:1] == ["tailscale"] and "up" in call]
    # …but the firewall posture still lands: the pre-fix code returned early
    # here and the reference box's veth allow never existed because of it.
    assert ["ufw", "allow", "in", "on", net_names("hosted").veth_host] in runner.calls


def test_ensure_denies_the_trio_on_a_data_only_live_lane(tmp_path: Path) -> None:
    runner = Runner(already_online=True)
    _provisioner(tmp_path, runner).ensure(
        net_id="hosted",
        hostname="box-h",
        login_server="https://head.example.com",
        auth_key="pak-abc123",
        tags=(),
        subnet_routes=(),
        enable_ssh=False,
        control_plane=False,
    )
    guards = [call for call in runner.calls if call[:2] == ["sh", "-c"]]
    assert len(guards) == 3
    assert all("ufw insert 1 deny" in call[2] for call in guards)


def test_refresh_restarts_only_when_a_rendered_byte_moved(tmp_path: Path) -> None:
    runner = Runner(already_online=True)
    provisioner = _provisioner(tmp_path, runner)
    veth = net_names("hosted").veth_host

    def _refresh(*, control_plane: bool) -> None:
        provisioner.refresh(
            net_id="hosted",
            hostname="box-h",
            login_server="https://head.example.com",
            tags=(),
            subnet_routes=(),
            enable_ssh=False,
            control_plane=control_plane,
        )

    def _restarts() -> int:
        return len([call for call in runner.calls if call[:2] == ["systemctl", "restart"]])

    _refresh(control_plane=True)
    # First pass writes the lane's files: a fresh render is a real change.
    assert _restarts() == 1
    assert ["ufw", "allow", "in", "on", veth] in runner.calls
    runner.calls.clear()
    _refresh(control_plane=True)
    # Steady state: files rewritten with the same bytes, so the live daemon is
    # never blinked — but the posture still re-applies.
    assert _restarts() == 0
    assert ["ufw", "allow", "in", "on", veth] in runner.calls
    runner.calls.clear()
    # A toggle flip changes the rendered DNAT lines, so the lane restarts once
    # onto the new plumbing.
    _refresh(control_plane=False)
    assert _restarts() == 1
    # A silent prefs socket is NOT a proven mismatch: refresh never re-`up`s
    # (that is the spent-one-shot-key re-auth trap the ADR names).
    assert not [call for call in runner.calls if "up" in call]


# -- ENABLE_SSH convergence on live lanes (ADR 0036 addendum) -----------------------

def _ups(runner: Runner) -> list[list[str]]:
    return [call for call in runner.calls if call[0] == "tailscale" and "up" in call]


def _refresh(
    provisioner: ShellNetnsProvisioner, *, enable_ssh: bool, control_plane: bool
) -> None:
    provisioner.refresh(
        net_id="hosted",
        hostname="box-h",
        login_server="https://head.example.com",
        tags=("tag:dokploy",),
        subnet_routes=(),
        enable_ssh=enable_ssh,
        control_plane=control_plane,
    )


def test_every_up_names_the_ssh_flag_explicitly(tmp_path: Path) -> None:
    # Box-measured 2026-12-17: `up` on a REGISTERED node refuses to run
    # without mentioning every non-default flag, so a lane that once joined
    # with --ssh would wedge the next re-up if the flag set omitted it. The
    # explicit false is both safe on a fresh join and the toggle-off lane.
    runner = Runner()
    _provisioner(tmp_path, runner).ensure(
        net_id="hosted",
        hostname="box-h",
        login_server="https://head.example.com",
        auth_key="pak-abc123",
        tags=(),
        subnet_routes=(),
        enable_ssh=False,
        control_plane=True,
    )
    (up,) = _ups(runner)
    assert "--ssh=false" in up


def test_refresh_reups_once_on_a_proven_ssh_pref_drift(tmp_path: Path) -> None:
    runner = Runner(already_online=True, run_ssh=False)
    _refresh(_provisioner(tmp_path, runner), enable_ssh=True, control_plane=True)
    (up,) = _ups(runner)
    assert "--ssh=true" in up
    # A prefs move is not a re-registration: no auth key rides the command,
    # and the non-default flags the daemon already runs under are named.
    assert not [arg for arg in up if arg.startswith("--auth-key")]
    assert "--hostname=box-h" in up
    assert "--login-server=https://head.example.com" in up
    assert "--advertise-tags=tag:dokploy" in up


def test_refresh_converges_a_toggle_off_with_explicit_false(tmp_path: Path) -> None:
    runner = Runner(already_online=True, run_ssh=True)
    _refresh(_provisioner(tmp_path, runner), enable_ssh=False, control_plane=True)
    (up,) = _ups(runner)
    assert "--ssh=false" in up


def test_refresh_leaves_matching_ssh_prefs_alone(tmp_path: Path) -> None:
    runner = Runner(already_online=True, run_ssh=True)
    _refresh(_provisioner(tmp_path, runner), enable_ssh=True, control_plane=True)
    assert _ups(runner) == []


def test_status_reports_the_live_ssh_pref(tmp_path: Path) -> None:
    for pref, expected in ((True, True), (False, False), (None, None)):
        provisioner = _provisioner(tmp_path, Runner(already_online=True, run_ssh=pref))
        status = provisioner.status(net_id="hosted", hostname="box-h")
        assert status is not None
        assert status.ssh_enabled is expected


def test_enable_ssh_carves_22_out_of_the_dnat_set(tmp_path: Path) -> None:
    # The DNAT rule intercepts tailnet-originated :22 BEFORE local delivery,
    # so on a control-plane net it would steal every connection from the
    # node's own daemon-sshd; the carve-out is what makes the toggle mean
    # Tailscale SSH instead of the host sshd.
    provisioner = _provisioner(tmp_path, Runner())
    provisioner.ensure(
        net_id="hosted",
        hostname="box-h",
        login_server="https://head.example.com",
        auth_key="pak-abc123",
        tags=(),
        subnet_routes=(),
        enable_ssh=True,
        control_plane=True,
    )
    script = (tmp_path / "lib" / "hosted" / "setup.sh").read_text(encoding="utf-8")
    adds = [line for line in script.splitlines() if "-A PREROUTING" in line]
    assert not [line for line in adds if "--dport 22" in line]
    assert [line for line in adds if "--dport 3000" in line]
    assert [line for line in adds if "--dport 8124" in line]
    # The delete-then-add sweep still sweeps 22, so a lane that flips the
    # toggle on converges its stale DNAT door away on the next apply.
    deletes = [line for line in script.splitlines() if "-D PREROUTING" in line]
    assert [line for line in deletes if "--dport 22" in line]


def test_ladder_node_plan_matches_the_script(tmp_path: Path) -> None:
    from dokploy_wizard.tailscale.netns import lane_dnat_ports, node_plan

    assert node_plan("work", control_plane=True, enable_ssh=False)["dnat_ports"] == [
        22,
        3000,
        8124,
    ]
    assert node_plan("work", control_plane=True, enable_ssh=True)["dnat_ports"] == [
        3000,
        8124,
    ]
    assert node_plan("work", control_plane=False, enable_ssh=True)["dnat_ports"] == []
    assert lane_dnat_ports(control_plane=True, enable_ssh=True) == (3000, 8124)


# -- hosted-net policy lane (ADR 0036 ENABLE_SSH follow-up) ------------------------

from dokploy_wizard.tailscale.netns import (  # noqa: E402
    POLICY_CONTAINER_PATH,
    headscale_policy_sync,
    hosted_policy_document,
)


class PolicyRunner:
    """Answers the docker/headscale policy verbs with scripted verdicts."""

    def __init__(
        self,
        *,
        current: str | None = None,
        check_rc: int = 0,
        check_err: str = "",
        set_rc: int = 0,
        set_err: str = "",
    ) -> None:
        self.calls: list[list[str]] = []
        self.current = current
        self.check_rc = check_rc
        self.check_err = check_err
        self.set_rc = set_rc
        self.set_err = set_err

    def __call__(self, command: list[str]) -> CommandResult:
        self.calls.append(command)
        if command[:3] == ["docker", "ps", "--quiet"]:
            return CommandResult(0, "hs1\n", "")
        if command[:2] == ["docker", "cp"]:
            return CommandResult(0, "", "")
        if "policy" in command and "get" in command:
            if self.current is None:
                # File-mode headscale before the lane: get answers an error.
                return CommandResult(1, "", 'Error: loading ACL policy: open : no such file')
            return CommandResult(0, self.current, "")
        if "policy" in command and "check" in command:
            return CommandResult(self.check_rc, "", self.check_err)
        if "policy" in command and "set" in command:
            return CommandResult(self.set_rc, "", self.set_err)
        return CommandResult(0, "", "")


def _policy_commands(runner: PolicyRunner) -> list[list[str]]:
    return [call for call in runner.calls if "policy" in call and "ps" not in call]


def test_hosted_policy_document_defaults_to_reachability_only() -> None:
    doc = hosted_policy_document(tags=(), enable_ssh=False)
    assert doc == {"acls": [{"action": "accept", "src": ["*"], "dst": ["*:*"]}]}
    # No tagOwners section for a lane that advertises no tags; no ssh rules
    # while the toggle stands down (the DNAT-ed host sshd serves the net).
    assert "tagOwners" not in doc and "ssh" not in doc


def test_hosted_policy_document_with_ssh_falls_back_to_member_devices() -> None:
    doc: dict[str, Any] = hosted_policy_document(tags=(), enable_ssh=True)
    (rule,) = doc["ssh"]
    # Measured at v0.29.8: * and bare hostnames are not valid ssh dsts;
    # autogroup:member is the wizard-node dst when nothing is tagged.
    assert rule == {
        "action": "accept",
        "src": ["@all"],
        "dst": ["autogroup:member"],
        "users": ["root"],
    }


def test_hosted_policy_document_tags_the_owners_and_narrows_ssh() -> None:
    doc: dict[str, Any] = hosted_policy_document(tags=("tag:dokploy",), enable_ssh=True)
    assert doc["tagOwners"] == {"tag:dokploy": ["@all"]}
    (rule,) = doc["ssh"]
    # Tags accept the port suffix; the reconciler pushes AFTER the node joins,
    # so the tag exists by the moment the server enforces tag-ownership.
    assert rule["dst"] == ["tag:dokploy:22"]


def test_policy_sync_pushes_when_server_holds_nothing(tmp_path: Path) -> None:
    runner = PolicyRunner()
    outcome = headscale_policy_sync(
        runner,
        container="hs1",
        document=hosted_policy_document(tags=(), enable_ssh=False),
        stage_path=tmp_path / "policy.json",
    )
    assert outcome == "pushed"
    assert (tmp_path / "policy.json").is_file()
    commands = _policy_commands(runner)
    assert commands[0][:5] == ["docker", "exec", "hs1", "headscale", "policy"]  # get
    assert [
        "docker",
        "cp",
        str(tmp_path / "policy.json"),
        f"hs1:{POLICY_CONTAINER_PATH}",
    ] in runner.calls
    # check happens BEFORE set — a rejected document never reaches the DB.
    kinds = ["check" if "check" in c else "set" if "set" in c else "other" for c in commands]
    assert kinds.index("check") < kinds.index("set")


def test_policy_sync_skips_the_set_when_the_server_already_agrees(tmp_path: Path) -> None:
    document = hosted_policy_document(tags=("tag:dokploy",), enable_ssh=True)
    runner = PolicyRunner(current=json.dumps(document, sort_keys=True))
    outcome = headscale_policy_sync(
        runner, container="hs1", document=document, stage_path=tmp_path / "p.json"
    )
    assert outcome == "unchanged"
    assert not [c for c in _policy_commands(runner) if "set" in c or "cp" in c]
    # Key order and whitespace are not drift.
    shuffled = json.dumps({"ssh": document["ssh"], "acls": document["acls"],
                           "tagOwners": document["tagOwners"]})
    runner2 = PolicyRunner(current=shuffled)
    assert (
        headscale_policy_sync(
            runner2, container="hs1", document=document, stage_path=tmp_path / "p.json"
        )
        == "unchanged"
    )


def test_policy_sync_rejected_document_never_sets(tmp_path: Path) -> None:
    runner = PolicyRunner(check_rc=1, check_err='parsing policy: user "*" is not valid')
    with pytest.raises(TailscaleError, match="wizard policy document"):
        headscale_policy_sync(
            runner,
            container="hs1",
            document=hosted_policy_document(tags=(), enable_ssh=True),
            stage_path=tmp_path / "p.json",
        )
    assert not [c for c in _policy_commands(runner) if "set" in c]


def test_policy_sync_names_the_db_mode_requirement(tmp_path: Path) -> None:
    # Measured error at file mode: set answers "update is disabled for modes
    # other than 'database'" — the hint points at the pack env that fixes it.
    runner = PolicyRunner(
        set_rc=1,
        set_err="setting ACL policy: update is disabled for modes other than 'database'",
    )
    with pytest.raises(TailscaleError, match="HEADSCALE_POLICY_MODE=database") as excinfo:
        headscale_policy_sync(
            runner,
            container="hs1",
            document=hosted_policy_document(tags=(), enable_ssh=False),
            stage_path=tmp_path / "p.json",
        )
    assert "headscale policy set failed" in str(excinfo.value)


def test_provisioner_ensure_hosted_policy_walks_the_full_lane(tmp_path: Path) -> None:
    runner = PolicyRunner()
    provisioner = _provisioner(tmp_path, cast("Runner", runner))
    outcome = provisioner.ensure_hosted_policy(
        net_id="hosted",
        service_name="stack-headscale",
        tags=("tag:dokploy",),
        enable_ssh=True,
    )
    assert outcome == "pushed"
    # The container came from the compose-service label, the way the key
    # lane already finds it.
    assert any(
        call[:3] == ["docker", "ps", "--quiet"]
        and any("com.docker.compose.service=stack-headscale" in arg for arg in call)
        for call in runner.calls
    )
    staged = json.loads((Path(provisioner._names("hosted").statedir) / "policy.json").read_text())
    assert staged["tagOwners"] == {"tag:dokploy": ["@all"]}
    assert staged["ssh"][0]["dst"] == ["tag:dokploy:22"]


def test_reconcile_pushes_the_hosted_policy_on_a_real_provisioner(
    tmp_path: Path,
) -> None:
    # Wiring proof: with the real namespace provisioner, the hosted row
    # reports the policy verdict and the set rides the container lookup.
    lane = Runner(already_online=True, self_hostname="st-hosted")
    policy = PolicyRunner()

    def combined(command: list[str]) -> CommandResult:
        if command[0] == "docker":
            return policy(command)
        return lane(command)

    raw_env = RawEnvInput(
        format_version=1,
        values={
            "ROOT_DOMAIN": "example.com",
            "STACK_NAME": "st",
            "ENABLE_HEADSCALE": "true",
            "TAILNETS": "hosted",
            "TAILNET_HOSTED_MODE": "hosted",
            "TAILNET_HOSTED_AUTH_KEY": "pak-abc123",
            "TAILNET_HOSTED_HOSTNAME": "st-hosted",
            "TAILNET_HOSTED_CONTROL_PLANE": "true",
        },
    )
    state = resolve_desired_state(raw_env)
    phase = reconcile_tailscale(
        dry_run=False,
        raw_env=raw_env,
        desired_state=state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=FakeBackend(),
        provisioner=_provisioner(tmp_path, cast("Runner", combined)),
        state_dir=tmp_path / "state-dir",
    )
    (row,) = phase.result.tailnets
    assert row["policy"] == "pushed"
    assert any(
        call[:2] == ["docker", "cp"] for call in policy.calls
    )
    # With the toggle off no ssh rule was pushed; the document is on disk.
    staged = json.loads(Path(policy.calls[2][2]).read_text(encoding="utf-8"))  # docker cp source
    assert "ssh" not in staged


def test_hosted_policy_document_uses_the_ssh_users_knob() -> None:
    doc: dict[str, Any] = hosted_policy_document(
        tags=(), enable_ssh=True, ssh_users=("admin", "root")
    )
    (rule,) = doc["ssh"]
    # The TAILNET_<ID>_SSH_USERS csv lands verbatim in the one ssh rule.
    assert rule["users"] == ["admin", "root"]
    # Empty falls back to the documented default rather than an invalid rule
    # (the server rejects users:[] the same way it rejects "*").
    fallback: dict[str, Any] = hosted_policy_document(
        tags=(), enable_ssh=True, ssh_users=()
    )
    (rule,) = fallback["ssh"]
    assert rule["users"] == ["root"]


def test_policy_override_document_replaces_the_generated_one(tmp_path: Path) -> None:
    # The operator's TAILNET_<ID>_POLICY_JSON is an override of the CONTENT,
    # not of the ownership: the lane still compare/check/set-stages it.
    override: dict[str, object] = {
        "acls": [{"action": "accept", "src": ["group:ops"], "dst": ["tag:web:80"]}]
    }
    runner = PolicyRunner()
    provisioner = _provisioner(tmp_path, cast("Runner", runner))
    outcome = provisioner.ensure_hosted_policy(
        net_id="hosted",
        service_name="stack-headscale",
        tags=("tag:dokploy",),
        enable_ssh=True,
        ssh_users=("root",),
        policy_document=override,
    )
    assert outcome == "pushed"
    staged = json.loads((Path(provisioner._names("hosted").statedir) / "policy.json").read_text())
    assert staged == override
    # The generated document's shape (tagOwners, ssh rules) is absent — the
    # operator wrote the whole document, and the wizard converges exactly it.
    assert "tagOwners" not in staged and "ssh" not in staged


def test_policy_override_still_skips_the_set_when_the_server_agrees(tmp_path: Path) -> None:
    override: dict[str, object] = {
        "acls": [{"action": "accept", "src": ["group:ops"], "dst": ["tag:web:80"]}]
    }
    runner = PolicyRunner(current=json.dumps(override, sort_keys=True))
    outcome = headscale_policy_sync(
        runner, container="hs1", document=override, stage_path=tmp_path / "p.json"
    )
    assert outcome == "unchanged"
    assert not [c for c in _policy_commands(runner) if "set" in c or "cp" in c]


def test_policy_override_must_be_a_json_object() -> None:
    from dokploy_wizard.state.models import Tailnet
    from dokploy_wizard.tailscale.reconciler import _hosted_policy_override

    def net(raw: str | None) -> Tailnet:
        return Tailnet(
            net_id="hosted",
            mode="hosted",
            label="hosted",
            control_plane=True,
            hostname="box-hosted",
            policy_json=raw,
        )

    assert _hosted_policy_override(net(None)) is None
    assert _hosted_policy_override(net('{"acls": []}')) == {"acls": []}
    with pytest.raises(TailscaleError, match="not valid JSON"):
        _hosted_policy_override(net("{oops"))
    with pytest.raises(TailscaleError, match="JSON object"):
        _hosted_policy_override(net('["acls"]'))


def test_reconcile_pushes_the_operator_override(tmp_path: Path) -> None:
    lane = Runner(already_online=True, self_hostname="st-hosted")
    policy = PolicyRunner()

    def combined(command: list[str]) -> CommandResult:
        if command[0] == "docker":
            return policy(command)
        return lane(command)

    raw_env = RawEnvInput(
        format_version=1,
        values={
            "ROOT_DOMAIN": "example.com",
            "STACK_NAME": "st",
            "ENABLE_HEADSCALE": "true",
            "TAILNETS": "hosted",
            "TAILNET_HOSTED_MODE": "hosted",
            "TAILNET_HOSTED_AUTH_KEY": "pak-abc123",
            "TAILNET_HOSTED_HOSTNAME": "st-hosted",
            "TAILNET_HOSTED_CONTROL_PLANE": "true",
            "TAILNET_HOSTED_ENABLE_SSH": "true",
            "TAILNET_HOSTED_SSH_USERS": "deploy,root",
        },
    )
    state = resolve_desired_state(raw_env)
    phase = reconcile_tailscale(
        dry_run=False,
        raw_env=raw_env,
        desired_state=state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=FakeBackend(),
        provisioner=_provisioner(tmp_path, cast("Runner", combined)),
        state_dir=tmp_path / "state-dir",
    )
    (row,) = phase.result.tailnets
    assert row["policy"] == "pushed"
    copy = next(call for call in policy.calls if call[:2] == ["docker", "cp"])
    staged = json.loads(Path(copy[2]).read_text(encoding="utf-8"))
    # The knob reached the document: the users list is the operator's csv.
    assert staged["ssh"][0]["users"] == ["deploy", "root"]
