# ruff: noqa: E501
"""Host-level Tailscale reconciliation."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from dokploy_wizard.state.models import (
    DesiredState,
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
    Tailnet,
)
from dokploy_wizard.tailnets import LEGACY_TAILNET_ID
from dokploy_wizard.tailscale.models import (
    TailscaleManagedResource,
    TailscaleNodeStatus,
    TailscalePhase,
    TailscaleResult,
)

if TYPE_CHECKING:
    from dokploy_wizard.tailscale.netns import NetnsNodeProvisioner

TAILSCALE_NODE_RESOURCE_TYPE = "tailscale_node"
TAILSCALE_INSTALL_COMMAND = "curl -fsSL https://tailscale.com/install.sh | sh"
DEFAULT_STATUS_RETRY_ATTEMPTS = 12
DEFAULT_STATUS_RETRY_INTERVAL_SECONDS = 5.0


class TailscaleError(RuntimeError):
    """Raised when Tailscale reconciliation fails."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class TailscaleBackend(Protocol):
    def get_node(self, resource_id: str) -> TailscaleManagedResource | None: ...

    def find_node_by_name(self, resource_name: str) -> TailscaleManagedResource | None: ...

    def apply(
        self,
        *,
        resource_name: str,
        auth_key: str,
        enable_ssh: bool,
        tags: tuple[str, ...],
        subnet_routes: tuple[str, ...],
    ) -> TailscaleManagedResource: ...

    def get_status(self, resource_name: str) -> TailscaleNodeStatus | None: ...

    def disconnect(self) -> None: ...


class CommandRunner(Protocol):
    def __call__(self, command: list[str]) -> CommandResult: ...


class ShellTailscaleBackend:
    """Subprocess-backed host Tailscale backend with test seams."""

    def __init__(self, raw_env: RawEnvInput, runner: CommandRunner | None = None) -> None:
        self._values = raw_env.values
        self._runner = runner or _run_command

    def get_node(self, resource_id: str) -> TailscaleManagedResource | None:
        status = self.get_status(resource_id)
        if status is None:
            return None
        return TailscaleManagedResource(
            action="reuse_owned",
            resource_id=resource_id,
            resource_name=resource_id,
        )

    def find_node_by_name(self, resource_name: str) -> TailscaleManagedResource | None:
        try:
            status = self.get_status(resource_name)
        except TailscaleError as error:
            if _is_missing_tailscale_binary_error(error):
                return None
            raise
        if status is None:
            return None
        if not status.online:
            # A NeedsLogin/Stopped daemon keeps a CACHED Self — measured
            # 2026-12-16 on the from-zero box: after uninstall logout (and a
            # tailnet-side device delete) `tailscale status --json` still
            # answered BackendState NeedsLogin with the old Self hostname.
            # That residue is not an adoptable node; refusing here turned the
            # ghost-swept re-registration into a deadlock. Offline self is
            # exactly what the re-claim lane re-authenticates.
            return None
        return TailscaleManagedResource(
            action="reuse_existing",
            resource_id=resource_name,
            resource_name=resource_name,
        )

    def apply(
        self,
        *,
        resource_name: str,
        auth_key: str,
        enable_ssh: bool,
        tags: tuple[str, ...],
        subnet_routes: tuple[str, ...],
    ) -> TailscaleManagedResource:
        if not self._is_installed():
            self._install()
        else:
            self._ensure_daemon_running()
        existing = self.get_status(resource_name)
        if existing is not None and existing.online:
            # ADR 0036 addendum: an online owned node still converges its SSH
            # pref. Only a PROVEN mismatch re-ups (unreadable prefs leave the
            # node alone — a pointless `up` against a spent one-shot key is
            # the re-auth trap); the re-up names every non-default flag and
            # no auth key, so it moves prefs instead of re-registering.
            if (
                existing.ssh_enabled is not None
                and existing.ssh_enabled != enable_ssh
            ):
                self._reup_ssh_pref(
                    resource_name,
                    enable_ssh=enable_ssh,
                    tags=tags,
                    subnet_routes=subnet_routes,
                )
            return TailscaleManagedResource(
                action="reuse_existing",
                resource_id=resource_name,
                resource_name=resource_name,
            )
        command = [
            "tailscale",
            "up",
            # Fail loudly instead of hanging the whole pass: an unreachable
            # control plane makes `up` block indefinitely (box-measured — the
            # hosted join sat 80+ minutes behind a DROPped FORWARD chain).
            "--timeout=120s",
            f"--auth-key={auth_key}",
            f"--hostname={resource_name}",
            # Always explicit (ADR 0036 addendum): `up` on a registered node
            # refuses to run without mentioning every non-default flag, so an
            # omitted flag after an enabled SSH toggle would wedge the next
            # re-up; the explicit false doubles as the toggle-off convergence.
            "--ssh=true" if enable_ssh else "--ssh=false",
        ]
        if tags:
            command.append(f"--advertise-tags={','.join(tags)}")
        if subnet_routes:
            command.append(f"--advertise-routes={','.join(subnet_routes)}")
        result = self._run_tailscale_command(command)
        if result.returncode != 0:
            stderr = result.stderr.strip()
            msg = "tailscale up failed"
            if stderr:
                msg = f"{msg}: {stderr}"
            raise TailscaleError(msg)
        status = self._wait_for_online_status(resource_name)
        if status is None or not status.online:
            raise TailscaleError(
                "tailscale up completed but Tailscale did not report an online node."
            )
        return TailscaleManagedResource(
            action="create",
            resource_id=resource_name,
            resource_name=resource_name,
        )

    def get_status(self, resource_name: str) -> TailscaleNodeStatus | None:
        status_result = self._run_tailscale_command(["tailscale", "status", "--json"])
        if status_result.returncode != 0:
            return None
        if status_result.stdout.strip() == "":
            return None
        try:
            payload = json.loads(status_result.stdout)
        except json.JSONDecodeError as error:
            raise TailscaleError("tailscale status --json returned invalid JSON.") from error
        self_payload = payload.get("Self")
        if not isinstance(self_payload, dict):
            raise TailscaleError("tailscale status --json did not contain a Self object.")
        hostname = self_payload.get("HostName")
        if not isinstance(hostname, str) or hostname == "":
            raise TailscaleError("tailscale status --json did not contain a valid hostname.")
        if hostname != resource_name:
            return None
        online = bool(self_payload.get("Online", payload.get("BackendState") == "Running"))
        login_name = self_payload.get("LoginName")
        if login_name is not None and not isinstance(login_name, str):
            login_name = None
        ipv4 = _command_stdout_or_none(self._run_tailscale_command(["tailscale", "ip", "-4"]))
        ipv6 = _command_stdout_or_none(self._run_tailscale_command(["tailscale", "ip", "-6"]))
        return TailscaleNodeStatus(
            hostname=hostname,
            online=online,
            login_name=login_name,
            ipv4=ipv4,
            ipv6=ipv6,
            ssh_enabled=self._prefs_ssh(),
        )

    def _prefs_ssh(self) -> bool | None:
        """The host daemon's RunSSH pref; None when the daemon cannot answer.

        Best-effort by contract: a lane whose prefs cannot be read is left
        exactly as it is — the caller only acts on a proven mismatch, so an
        older daemon or a silent socket never triggers a re-up.
        """
        try:
            result = self._run_tailscale_command(["tailscale", "debug", "prefs"])
        except (TailscaleError, OSError):
            return None
        if result.returncode != 0 or not result.stdout.strip():
            return None
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None
        value = payload.get("RunSSH") if isinstance(payload, dict) else None
        return value if isinstance(value, bool) else None

    def _reup_ssh_pref(
        self,
        resource_name: str,
        *,
        enable_ssh: bool,
        tags: tuple[str, ...],
        subnet_routes: tuple[str, ...],
    ) -> None:
        # Same rule as the namespace lane (measured 2026-12-17): `up` on a
        # registered node must name every non-default flag, and names no
        # auth key — this moves prefs, it does not re-register.
        command = [
            "tailscale",
            "up",
            "--timeout=120s",
            f"--hostname={resource_name}",
            "--ssh=true" if enable_ssh else "--ssh=false",
        ]
        if tags:
            command.append(f"--advertise-tags={','.join(tags)}")
        if subnet_routes:
            command.append(f"--advertise-routes={','.join(subnet_routes)}")
        result = self._run_tailscale_command(command)
        if result.returncode != 0:
            stderr = result.stderr.strip()
            msg = "tailscale up (SSH prefs) failed"
            if stderr:
                msg = f"{msg}: {stderr}"
            raise TailscaleError(msg)

    def disconnect(self) -> None:
        result = self._run_tailscale_command(["tailscale", "down"])
        if result.returncode != 0:
            stderr = result.stderr.strip()
            msg = "tailscale down failed"
            if stderr:
                msg = f"{msg}: {stderr}"
            raise TailscaleError(msg)

    def _wait_for_online_status(self, resource_name: str) -> TailscaleNodeStatus | None:
        attempts = _retry_attempts(self._values)
        interval_seconds = _retry_interval_seconds(self._values)
        last_status: TailscaleNodeStatus | None = None
        for attempt in range(attempts):
            last_status = self.get_status(resource_name)
            if last_status is not None and last_status.online:
                return last_status
            if attempt < attempts - 1 and interval_seconds > 0:
                time.sleep(interval_seconds)
        return last_status

    def _is_installed(self) -> bool:
        forced = self._values.get("TAILSCALE_MOCK_INSTALLED")
        if forced is not None:
            return forced.lower() in {"1", "true", "yes", "on"}
        return shutil.which("tailscale") is not None

    def _install(self) -> None:
        forced = self._values.get("TAILSCALE_MOCK_INSTALL_OK")
        if forced is not None:
            if forced.lower() in {"1", "true", "yes", "on"}:
                return
            raise TailscaleError("tailscale install command failed.")
        result = self._run_install_command(["sh", "-c", TAILSCALE_INSTALL_COMMAND])
        if result.returncode != 0:
            stderr = result.stderr.strip()
            msg = "tailscale install command failed"
            if stderr:
                msg = f"{msg}: {stderr}"
            raise TailscaleError(msg)
        try:
            version_result = self._run_tailscale_command(["tailscale", "version"])
        except TailscaleError as error:
            detail = str(error).lower()
            if "binary was not found on path" in detail:
                raise TailscaleError(
                    "tailscale install command reported success but the tailscale binary was not found on PATH afterward"
                ) from error
            raise
        if version_result.returncode != 0:
            stderr = version_result.stderr.strip()
            msg = "tailscale install verification failed"
            if stderr:
                msg = f"{msg}: {stderr}"
            raise TailscaleError(msg)

    def _ensure_daemon_running(self) -> None:
        # The package can exist on a host whose daemon is stopped (an operator
        # stopped it, or a provisioning pass wiped /var/lib/tailscale): `tailscale up`
        # then dies with "failed to connect to local tailscaled" and blames the
        # binary. Start the unit when systemd says it is down; hosts without
        # systemctl or without the unit fall through — the later `up` reports the
        # real failure and this function never invents one.
        probe = self._run_service_command(["systemctl", "is-active", "--quiet", "tailscaled"])
        if probe.returncode == 0:
            return
        self._run_service_command(["systemctl", "start", "tailscaled"])

    def _run_service_command(self, command: list[str]) -> CommandResult:
        # Service probes never raise: their exit status is the answer and any
        # missing-systemd case must fall through to the normal tailscale path.
        try:
            return self._runner(command)
        except Exception:
            return CommandResult(returncode=127, stdout="", stderr="service command unavailable")

    def _run_tailscale_command(self, command: list[str]) -> CommandResult:
        try:
            return self._runner(command)
        except FileNotFoundError as error:
            raise TailscaleError(
                "tailscale command could not be executed because the tailscale "
                "binary was not found on PATH."
            ) from error

    def _run_install_command(self, command: list[str]) -> CommandResult:
        try:
            return self._runner(command)
        except FileNotFoundError as error:
            raise TailscaleError(
                "tailscale install command could not be executed on this host."
            ) from error


def reconcile_tailscale(
    *,
    dry_run: bool,
    raw_env: RawEnvInput,
    desired_state: DesiredState,
    ownership_ledger: OwnershipLedger,
    backend: TailscaleBackend,
    provisioner: "NetnsNodeProvisioner | None" = None,
    state_dir: "Path | None" = None,
) -> TailscalePhase:
    """Reconcile every ADR 0036 tailnet lane on this host.

    The first ``join`` network rides the host daemon (pre-0036 behavior,
    lane-for-lane); every other network — additional joins and the box's own
    node on a tailnet it hosts — rides a namespace-local daemon through the
    provisioner. Ledger bookkeeping moves from one row to one row per lane,
    and lanes that disappear from the desired list are torn down.
    """
    nets = desired_state.tailnets or _synthesize_from_mirrors(desired_state)
    if not nets:
        return TailscalePhase(
            result=TailscaleResult(
                outcome="skipped",
                enabled=False,
                hostname=None,
                node=None,
                ssh_enabled=False,
                tags=(),
                subnet_routes=(),
                status=None,
                notes=("Tailscale private/admin access is disabled for this install.",),
            ),
            node_resource_id=None,
        )
    _teardown_missing_lanes(
        dry_run=dry_run,
        desired_state=desired_state,
        ownership_ledger=ownership_ledger,
        provisioner=provisioner,
        nets=nets,
    )
    net_rows: list[dict[str, object]] = []
    entries: list[tuple[str, str]] = []
    primary = next((net for net in nets if net.mode == "join"), None)
    node_resource_id: str | None = None
    primary_phase: TailscalePhase | None = None
    if primary is not None:
        primary_phase = _reconcile_host_daemon(
            dry_run=dry_run,
            raw_env=raw_env,
            desired_state=desired_state,
            ownership_ledger=ownership_ledger,
            backend=backend,
            net=primary,
            state_dir=state_dir,
        )
        node_resource_id = primary_phase.node_resource_id
        net_rows.append(
            {
                "net_id": primary.net_id,
                "mode": primary.mode,
                "label": primary.label,
                "lane": "host-daemon",
                "hostname": primary.hostname,
                "control_plane": primary.control_plane,
                "enable_ssh": primary.enable_ssh,
                "online": bool(
                    primary_phase.result.status is not None and primary_phase.result.status.online
                ),
                "ssh_enabled": (
                    None
                    if primary_phase.result.status is None
                    else primary_phase.result.status.ssh_enabled
                ),
                "outcome": primary_phase.result.outcome,
            }
        )
    for net in nets:
        if primary is not None and net.net_id == primary.net_id:
            continue
        row = _reconcile_namespace_lane(
            dry_run=dry_run,
            raw_env=raw_env,
            desired_state=desired_state,
            ownership_ledger=ownership_ledger,
            provisioner=provisioner,
            state_dir=state_dir,
            net=net,
        )
        if row["resource_id"] is not None:
            entries.append((net.net_id, str(row.pop("resource_id"))))
        net_rows.append({key: value for key, value in row.items() if key != "resource_id"})
    if dry_run:
        outcome = "plan_only"
    else:
        outcome = "applied"
    base = primary_phase.result if primary_phase is not None else None
    result = TailscaleResult(
        outcome=outcome,
        enabled=True,
        hostname=None if base is None else base.hostname,
        node=None if base is None else base.node,
        ssh_enabled=False if base is None else base.ssh_enabled,
        tags=() if base is None else base.tags,
        subnet_routes=() if base is None else base.subnet_routes,
        status=None if base is None else base.status,
        notes=_merge_notes(
            () if base is None else base.notes,
            tuple(
                f"Tailnet '{row['net_id']}' ({row['mode']}, lane {row['lane']}): {row['outcome']}."
                for row in net_rows
                if row["lane"] == "namespace"
            ),
        ),
        tailnets=tuple(net_rows),
    )
    return TailscalePhase(
        result=result, node_resource_id=node_resource_id, net_resource_entries=tuple(entries)
    )


def _merge_notes(*groups: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(item for group in groups for item in group)


def _synthesize_from_mirrors(desired_state: DesiredState) -> tuple["Tailnet", ...]:
    """Manual/legacy DesiredState constructions carry the mirrors alone."""
    from dokploy_wizard.state.models import Tailnet

    if not desired_state.enable_tailscale:
        return ()
    return (
        Tailnet(
            net_id=LEGACY_TAILNET_ID,
            mode="join",
            label="Tailscale",
            control_plane=True,
            hostname=desired_state.tailscale_hostname,
            tags=desired_state.tailscale_tags,
            subnet_routes=desired_state.tailscale_subnet_routes,
            enable_ssh=desired_state.tailscale_enable_ssh,
        ),
    )


def _planned_reclaim(
    *,
    net: "Tailnet",
    hostname: str,
    status: "TailscaleNodeStatus | None",
) -> TailscalePhase:
    """Dry-run artifact for the drift lane: an owned node exists but not
    online under the desired name, so the next real pass re-claims it in
    place (or merely re-keys the ledger row when the node already answers
    to the desired name and only the ledger id went stale)."""
    notes = (
        (
            "Ledger row is stale but the node is online under the desired name; "
            "the apply re-keys the ledger row.",
        )
        if status is not None
        else (
            "Owned node drifted out from under the ledger row; the apply would "
            "re-claim the hostname in place (reusable key required).",
        )
    )
    return TailscalePhase(
        result=TailscaleResult(
            outcome="plan_only",
            enabled=True,
            hostname=hostname,
            node=TailscaleManagedResource(
                action="update",
                resource_id=hostname,
                resource_name=hostname,
            ),
            ssh_enabled=net.enable_ssh,
            tags=net.tags,
            subnet_routes=net.subnet_routes,
            status=status,
            notes=notes,
        ),
        node_resource_id=None,
    )


def _reconcile_host_daemon(
    *,
    dry_run: bool,
    raw_env: RawEnvInput,
    desired_state: DesiredState,
    ownership_ledger: OwnershipLedger,
    backend: TailscaleBackend,
    net: "Tailnet",
    state_dir: "Path | None",
) -> TailscalePhase:
    """The pre-ADR-0036 single-node flow, verbatim, for the first join net."""
    hostname = net.hostname
    if hostname is None:
        raise TailscaleError(
            "Desired state is missing tailscale_hostname while Tailscale is enabled."
        )
    auth_key = _auth_key_for(net, raw_env, state_dir)
    if auth_key is None:
        raise TailscaleError(_missing_key_message(net))
    owned_resource = _find_owned_resource(ownership_ledger, desired_state.stack_name)
    if owned_resource is not None:
        existing = backend.get_node(owned_resource.resource_id)
        healthy = existing is not None and existing.resource_name == hostname
        if dry_run:
            status = backend.get_status(hostname)
            if healthy:
                if status is None:
                    raise TailscaleError("Tailscale node exists but status verification failed.")
                return TailscalePhase(
                    result=TailscaleResult(
                        outcome="plan_only",
                        enabled=True,
                        hostname=hostname,
                        node=existing,
                        ssh_enabled=net.enable_ssh,
                        tags=net.tags,
                        subnet_routes=net.subnet_routes,
                        status=status,
                        notes=(
                            "Tailscale configuration is already present and would be preserved.",
                        ),
                    ),
                    node_resource_id=None,
                )
            # Drift (ADR 0036 addendum, measured 2026-12-16): the ledger row
            # is present but the daemon's self is not online under the
            # desired name — typically a spent-key re-registration where
            # control auto-suffixed the hostname. A dry pass plans the
            # re-claim instead of dying on the old equality guard.
            return _planned_reclaim(net=net, hostname=hostname, status=status)
        # Non-dry: a healthy owned node short-circuits inside apply() (no
        # `tailscale up`, spent key untouched); anything else — ledger id the
        # daemon no longer answers to, or a node renamed/renamed-away — rides
        # the same lane and re-claims the hostname in place. Re-auth needs a
        # REUSABLE key (the ADR's measured rule); tailscale's own error names
        # it when the key cannot answer.
        applied = backend.apply(
            resource_name=hostname,
            auth_key=auth_key,
            enable_ssh=net.enable_ssh,
            tags=net.tags,
            subnet_routes=net.subnet_routes,
        )
        status = backend.get_status(hostname)
        if status is None:
            raise TailscaleError(
                f"Tailscale re-claim as '{hostname}' finished but no online node answers "
                "to that name — a stale tailnet device row most likely still holds it "
                "(delete the offline duplicate in the admin console and rerun)."
            )
        reclaim_notes = (
            ("Tailscale host access is configured and verified.",)
            if healthy
            else (
                "Owned node drifted out from under the ledger row; hostname re-claimed "
                "in place on the same tailnet identity (ADR 0036 drift lane).",
            )
        )
        return TailscalePhase(
            result=TailscaleResult(
                outcome="applied",
                enabled=True,
                hostname=hostname,
                node=applied,
                ssh_enabled=net.enable_ssh,
                tags=net.tags,
                subnet_routes=net.subnet_routes,
                status=status,
                notes=reclaim_notes,
            ),
            node_resource_id=applied.resource_id,
        )
    collision = backend.find_node_by_name(hostname)
    adopt_notes: tuple[str, ...] = ()
    if collision is not None:
        # ADR 0036 addendum (2026-12-16, from-zero box): a ledger row can be
        # lost between the phase's `tailscale up` and its checkpoint (the pass
        # died in the hosted-lane mint AFTER the host join landed). The name
        # the old guard refused is THIS box's own daemon self — an online self
        # is exactly what the re-claim lane re-authenticates — so the
        # collision falls through to apply: the wizard's reusable key
        # re-authorizes the same identity in place and the row re-lands. A
        # daemon answering a foreign tailnet still fails loudly at up time,
        # and an offline cached Self never reaches here (find_node_by_name
        # requires online).
        adopt_notes = (
            "Existing Tailscale join with a lost ledger row adopted: the node is this "
            "box's own online daemon self; re-authorized with the wizard's reusable key "
            "and re-ledgered (ADR 0036 crash-residue lane).",
        )
    if dry_run:
        planned_id = f"planned:{hostname}"
        return TailscalePhase(
            result=TailscaleResult(
                outcome="plan_only",
                enabled=True,
                hostname=hostname,
                node=TailscaleManagedResource(
                    action="create",
                    resource_id=planned_id,
                    resource_name=hostname,
                ),
                ssh_enabled=net.enable_ssh,
                tags=net.tags,
                subnet_routes=net.subnet_routes,
                status=None,
                notes=adopt_notes
                or ("Tailscale would be installed if needed and enrolled with tailscale up.",),
            ),
            node_resource_id=None,
        )
    applied = backend.apply(
        resource_name=hostname,
        auth_key=auth_key,
        enable_ssh=net.enable_ssh,
        tags=net.tags,
        subnet_routes=net.subnet_routes,
    )
    status = backend.get_status(hostname)
    if status is None:
        raise TailscaleError(
            f"Tailscale enroll as '{hostname}' finished but no online node answers to that "
            "name — control auto-suffixed it because a stale device row holds the name "
            "(delete the offline duplicate in the admin console and rerun)."
        )
    return TailscalePhase(
        result=TailscaleResult(
            outcome="applied",
            enabled=True,
            hostname=hostname,
            node=applied,
            ssh_enabled=net.enable_ssh,
            tags=net.tags,
            subnet_routes=net.subnet_routes,
            status=status,
            notes=adopt_notes
            + (
                "Tailscale host access is configured and verified.",
            ),
        ),
        node_resource_id=applied.resource_id,
    )


def _reconcile_namespace_lane(
    *,
    dry_run: bool,
    raw_env: RawEnvInput,
    desired_state: DesiredState,
    ownership_ledger: OwnershipLedger,
    provisioner: "NetnsNodeProvisioner | None",
    state_dir: "Path | None",
    net: "Tailnet",
) -> dict[str, object]:
    """One namespace-local node: hosted join or additional joined network."""
    from dokploy_wizard.tailscale.netns import node_plan

    login_server: str | None = None
    identity: dict[str, object] = {
        "net_id": net.net_id,
        "mode": net.mode,
        "label": net.label,
        "hostname": net.hostname,
        "control_plane": net.control_plane,
        "enable_ssh": net.enable_ssh,
    }
    if net.mode == "hosted":
        headscale_hostname = desired_state.hostnames.get("headscale")
        if headscale_hostname is None:
            raise TailscaleError(
                f"Hosted tailnet '{net.net_id}' has no headscale hostname in desired state."
            )
        login_server = f"https://{headscale_hostname}"
    if dry_run:
        plan = node_plan(
            net.net_id, control_plane=net.control_plane, enable_ssh=net.enable_ssh
        )
        row: dict[str, object] = {
            **identity,
            **plan,
            "outcome": "plan_only",
            "resource_id": None,
        }
        if provisioner is not None and net.hostname is not None:
            # ADR 0036 drift lane: with a provisioner wired, the dry-run pass
            # reports the lane's LIVE health too, so a namespace node that
            # went offline (or drifted off the desired name) fails the drift
            # check instead of being proved only by the next apply.
            status = provisioner.status(net_id=net.net_id, hostname=str(net.hostname))
            row["online"] = status is not None and status.online
            row["ssh_enabled"] = None if status is None else status.ssh_enabled
        return row
    if provisioner is None:
        raise TailscaleError(
            f"Tailnet '{net.net_id}' needs the namespace lane but no provisioner is wired."
        )
    auth_key = _auth_key_for(net, raw_env, state_dir)
    if auth_key is None and net.mode == "hosted":
        auth_key = _ensure_hosted_key(
            provisioner=provisioner,
            desired_state=desired_state,
            net=net,
            state_dir=state_dir,
        )
    if auth_key is None:
        raise TailscaleError(_missing_key_message(net))
    status = provisioner.status(net_id=net.net_id, hostname=str(net.hostname))
    if status is None or not status.online:
        status = provisioner.ensure(
            net_id=net.net_id,
            hostname=str(net.hostname),
            login_server=login_server,
            auth_key=auth_key,
            tags=net.tags,
            subnet_routes=net.subnet_routes,
            enable_ssh=net.enable_ssh,
            control_plane=net.control_plane,
        )
    else:
        # A live lane still converges: the setup script and unit re-render, the
        # veth firewall posture re-applies, the SSH pref re-ups when it misses
        # the toggle, and the daemon only restarts when a rendered byte
        # actually moved (ADR 0036 addendum — the reference box kept a lane
        # whose on-disk plumbing was a revision behind its live one, and a
        # flipped ENABLE_SSH never reached the running node at all).
        provisioner.refresh(
            net_id=net.net_id,
            hostname=str(net.hostname),
            login_server=login_server,
            tags=net.tags,
            subnet_routes=net.subnet_routes,
            enable_ssh=net.enable_ssh,
            control_plane=net.control_plane,
        )
        # Re-read after the convergence so the row reports what the lane now
        # is, not what it was when the pass walked in.
        status = provisioner.status(net_id=net.net_id, hostname=str(net.hostname)) or status
    policy_outcome: str | None = None
    if net.mode == "hosted":
        from dokploy_wizard.tailscale.netns import ShellNetnsProvisioner

        if isinstance(provisioner, ShellNetnsProvisioner):
            # ADR 0036 follow-up: the hosted net's policy document is the wizard's.
            # Pushed after the node (re-)joined so any advertised tag already
            # exists when the server validates an ssh-rule tag dst, and every
            # real pass re-converges it (the compare makes a settled net a no-op).
            policy_outcome = provisioner.ensure_hosted_policy(
                net_id=net.net_id,
                service_name=f"{desired_state.stack_name}-headscale",
                tags=net.tags,
                enable_ssh=net.enable_ssh,
                ssh_users=net.ssh_users,
                policy_document=_hosted_policy_override(net),
            )
    plan = node_plan(net.net_id, control_plane=net.control_plane, enable_ssh=net.enable_ssh)
    return {
        **identity,
        **plan,
        "outcome": "applied" if status.online else "applied-offline",
        "online": status.online,
        "ssh_enabled": status.ssh_enabled,
        "policy": policy_outcome,
        "resource_id": f"{net.hostname}@{net.net_id}",
    }


def _hosted_policy_override(net: "Tailnet") -> dict[str, object] | None:
    """Parse ``TAILNET_<ID>_POLICY_JSON`` into the lane's document override.

    A named refusal beats a server-side parse error: the value must be a
    JSON *object*, because everything else (arrays, scalars, typos) means
    the operator's env file is not holding a policy document.
    """
    import json

    raw = net.policy_json
    if raw is None:
        return None
    try:
        payload: object = json.loads(raw)
    except ValueError as error:
        raise TailscaleError(
            f"Tailnet '{net.net_id}' POLICY_JSON is not valid JSON: {error}"
        ) from error
    if not isinstance(payload, dict):
        raise TailscaleError(
            f"Tailnet '{net.net_id}' POLICY_JSON must be a JSON object (a policy "
            "document), not an array or scalar."
        )
    return {str(key): value for key, value in payload.items()}


def _ensure_hosted_key(
    *,
    provisioner: "NetnsNodeProvisioner | None",
    desired_state: DesiredState,
    net: "Tailnet",
    state_dir: "Path | None",
) -> str | None:
    from dokploy_wizard.tailscale.netns import ShellNetnsProvisioner

    if state_dir is None or not isinstance(provisioner, ShellNetnsProvisioner):
        return None
    service_name = f"{desired_state.stack_name}-headscale"
    return provisioner.ensure_hosted_key(
        net_id=net.net_id,
        service_name=service_name,
        user_login=f"{desired_state.stack_name}-node",
    )


def _teardown_missing_lanes(
    *,
    dry_run: bool,
    desired_state: DesiredState,
    ownership_ledger: OwnershipLedger,
    provisioner: "NetnsNodeProvisioner | None",
    nets: tuple["Tailnet", ...],
) -> None:
    """Ledger rows for lanes the desired list dropped stop their netns."""
    wanted = {net.net_id for net in nets}
    stack_scope_prefix = f"stack:{desired_state.stack_name}:tailscale:"
    stale: list[str] = []
    for resource in ownership_ledger.resources:
        if resource.resource_type != TAILSCALE_NODE_RESOURCE_TYPE:
            continue
        if resource.scope.startswith(stack_scope_prefix):
            net_id = resource.scope[len(stack_scope_prefix) :]
            if net_id not in wanted:
                stale.append(net_id)
    if not stale or dry_run or provisioner is None:
        return
    for net_id in stale:
        provisioner.teardown(net_id=net_id)


def _auth_key_for(net: "Tailnet", raw_env: RawEnvInput, state_dir: "Path | None") -> str | None:
    from dokploy_wizard.tailnets import env_field_for
    from dokploy_wizard.tailscale.netns import read_stored_tailnet_key

    for key in (env_field_for(net.net_id, "AUTH_KEY"),):
        value = (raw_env.values.get(key) or "").strip()
        if value:
            return value
    if net.net_id == LEGACY_TAILNET_ID:
        value = (raw_env.values.get("TAILSCALE_AUTH_KEY") or "").strip()
        if value:
            return value
    if state_dir is not None:
        return read_stored_tailnet_key(state_dir, net.net_id)
    return None


def _missing_key_message(net: "Tailnet") -> str:
    from dokploy_wizard.tailnets import env_field_for

    if net.mode == "hosted":
        return (
            f"No join key for hosted tailnet '{net.net_id}': the key lane "
            "(tailnet-keys/<id>.key) was empty and the headscale CLI mint "
            "could not run (no state directory or provisioner lane)."
        )
    return (
        f"{env_field_for(net.net_id, 'AUTH_KEY')} is required to join tailnet "
        f"'{net.net_id}' (or write the key to tailnet-keys/{net.net_id}.key "
        "in the state directory)."
    )


def build_tailscale_ledger(
    *,
    existing_ledger: OwnershipLedger,
    stack_name: str,
    node_resource_id: str | None,
    net_resource_entries: tuple[tuple[str, str], ...] = (),
) -> OwnershipLedger:
    resources = [
        resource
        for resource in existing_ledger.resources
        if not (
            resource.resource_type == TAILSCALE_NODE_RESOURCE_TYPE
            and (
                resource.scope == _node_scope(stack_name)
                or resource.scope.startswith(f"{_node_scope(stack_name)}:")
            )
        )
    ]
    if node_resource_id is not None:
        resources.append(
            OwnedResource(
                resource_type=TAILSCALE_NODE_RESOURCE_TYPE,
                resource_id=node_resource_id,
                scope=_node_scope(stack_name),
            )
        )
    for net_id, resource_id in net_resource_entries:
        resources.append(
            OwnedResource(
                resource_type=TAILSCALE_NODE_RESOURCE_TYPE,
                resource_id=resource_id,
                scope=_tailnet_scope(stack_name, net_id),
            )
        )
    return OwnershipLedger(
        format_version=existing_ledger.format_version, resources=tuple(resources)
    )


def _find_owned_resource(
    ownership_ledger: OwnershipLedger, stack_name: str
) -> OwnedResource | None:
    matches = [
        resource
        for resource in ownership_ledger.resources
        if resource.resource_type == TAILSCALE_NODE_RESOURCE_TYPE
        and resource.scope == _node_scope(stack_name)
    ]
    if len(matches) > 1:
        raise TailscaleError(
            "Ownership ledger contains multiple Tailscale nodes for scope "
            f"'{_node_scope(stack_name)}'."
        )
    return matches[0] if matches else None


def _node_scope(stack_name: str) -> str:
    return f"stack:{stack_name}:tailscale"


def _tailnet_scope(stack_name: str, net_id: str) -> str:
    return f"stack:{stack_name}:tailscale:{net_id}"


def _command_stdout_or_none(result: CommandResult) -> str | None:
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _is_missing_tailscale_binary_error(error: TailscaleError) -> bool:
    return str(error) == (
        "tailscale command could not be executed because the tailscale "
        "binary was not found on PATH."
    )


def _retry_attempts(values: dict[str, str]) -> int:
    raw_value = values.get("TAILSCALE_STATUS_RETRY_ATTEMPTS")
    if raw_value is None:
        return DEFAULT_STATUS_RETRY_ATTEMPTS
    parsed = int(raw_value)
    return parsed if parsed > 0 else 1


def _retry_interval_seconds(values: dict[str, str]) -> float:
    raw_value = values.get("TAILSCALE_STATUS_RETRY_INTERVAL_SECONDS")
    if raw_value is None:
        return DEFAULT_STATUS_RETRY_INTERVAL_SECONDS
    parsed = float(raw_value)
    return parsed if parsed > 0 else 0.0


def _run_command(command: list[str]) -> CommandResult:
    result = subprocess.run(command, check=False, capture_output=True, text=True)
    return CommandResult(returncode=result.returncode, stdout=result.stdout, stderr=result.stderr)
