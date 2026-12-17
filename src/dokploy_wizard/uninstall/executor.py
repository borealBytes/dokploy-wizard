"""Execution helpers for safe uninstall flows."""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from dokploy_wizard.networking import (
    ACCESS_OTP_PROVIDER_RESOURCE_TYPE,
    DNS_RESOURCE_TYPE,
    TUNNEL_RESOURCE_TYPE,
)
from dokploy_wizard.networking.cf_bootstrap import API_TOKEN_RESOURCE_TYPE
from dokploy_wizard.networking.edge_https import EDGE_HTTPS_FILENAME, TRAEFIK_DYNAMIC_DIR
from dokploy_wizard.packs.coder import (
    CODER_IDENTITY_TIMER_RESOURCE_TYPE,
    CODER_IDENTITY_TIMER_UNIT,
    CODER_SERVICE_RESOURCE_TYPE,
)
from dokploy_wizard.state import (
    LIFECYCLE_CHECKPOINT_CONTRACT_VERSION,
    AppliedStateCheckpoint,
    DesiredState,
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
    clear_state_documents,
    write_applied_checkpoint,
    write_ownership_ledger,
)
from dokploy_wizard.tailscale import TAILSCALE_NODE_RESOURCE_TYPE
from dokploy_wizard.uninstall.planner import (
    PlannedDeletion,
    UninstallPlan,
    compute_remaining_completed_steps,
)


class UninstallExecutionError(RuntimeError):
    """Raised when a resource deletion fails during uninstall."""


class UninstallBackend(Protocol):
    def delete(self, deletion: PlannedDeletion) -> None: ...


ACCESS_APPLICATION_RESOURCE_TYPE = "cloudflare_access_application"
ACCESS_POLICY_RESOURCE_TYPE = "cloudflare_access_policy"
_ACCESS_DELETION_TYPES = frozenset({ACCESS_APPLICATION_RESOURCE_TYPE, ACCESS_POLICY_RESOURCE_TYPE})
_CLOUDFLARE_DELETION_TYPES = _ACCESS_DELETION_TYPES | {
    ACCESS_OTP_PROVIDER_RESOURCE_TYPE,
    DNS_RESOURCE_TYPE,
    TUNNEL_RESOURCE_TYPE,
}
_COMPOSE_RESOURCE_PREFIX = "dokploy-compose:"


def _parse_access_scope(scope: str) -> tuple[str, str] | None:
    """Return (account_id, hostname) from an access ledger scope string.

    Scopes look like ``account:<id>:access-app:<hostname>`` (or
    ``access-policy``); the provider scope carries no hostname and returns None.
    """

    parts = scope.split(":")
    if len(parts) != 4 or parts[0] != "account" or parts[2] not in {"access-app", "access-policy"}:
        return None
    return parts[1], parts[3]


def _systemctl_noinput(*args: str) -> None:
    subprocess.run(
        ["systemctl", *args],
        check=False,
        capture_output=True,
        text=True,
    )


def _remove_identity_timer_units(
    *,
    timer_unit: str = CODER_IDENTITY_TIMER_UNIT,
    unit_dir: Path = Path("/etc/systemd/system"),
) -> None:
    """Take the coder phase's identity timer pair down for good.

    Best effort by design: `disable --now` on an absent unit and unlink of an
    absent file are both no-ops, so a half-torn-down host (or one where the
    timer never activated) still comes out clean, and uninstall must not die
    on housekeeping it already finished. The service unit is derived from the
    ledger's own resource id, so coder.py and this branch can never disagree
    on names.
    """
    stem = timer_unit.removesuffix(".timer")
    _systemctl_noinput("disable", "--now", timer_unit)
    for unit in (f"{stem}.service", timer_unit):
        try:
            (unit_dir / unit).unlink(missing_ok=True)
        except OSError:
            pass
    _systemctl_noinput("daemon-reload")


class ShellUninstallBackend:
    """Deterministic default backend for ledger-driven teardown execution."""

    def __init__(
        self,
        raw_input: RawEnvInput,
        cloudflare_backend: Any | None = None,
        compose_deleter: Callable[[str], None] | None = None,
        coder_teardown: Callable[[], list[str]] | None = None,
        destroy_data: bool = False,
        probe_cleaner: Callable[[], int] | None = None,
        cf_token_teardown: Callable[[OwnedResource], str] | None = None,
    ) -> None:
        values = raw_input.values
        self._cloudflare_backend = cloudflare_backend
        self._compose_deleter = compose_deleter
        self._coder_teardown = coder_teardown
        self._destroy_data = destroy_data
        self._probe_cleaner = probe_cleaner
        self._cf_token_teardown = cf_token_teardown
        self._probe_cleaned = False
        self._removed_composes: set[str] = set()
        self._coder_torndown = False
        self.teardown_notes: list[str] = []
        self._failing_types = {
            item.strip()
            for item in values.get("UNINSTALL_FAIL_RESOURCE_TYPES", "").split(",")
            if item.strip() != ""
        }
        self._failing_ids = {
            item.strip()
            for item in values.get("UNINSTALL_FAIL_RESOURCE_IDS", "").split(",")
            if item.strip() != ""
        }

    def delete(self, deletion: PlannedDeletion) -> None:
        resource = deletion.resource
        if self._probe_cleaner is not None and not self._probe_cleaned:
            # Once, before the first row: the qualification lane's transient
            # auth-probe project is not ledger-owned (the next INSTALL gc's
            # it), and pass 4 measured the hole — its container survived an
            # uninstall, tripped the quiescence wait, and polluted the
            # leftover gate. Running inside the lane means a box without a
            # Dokploy client (fixtures) is untouched, as ever.
            self._probe_cleaned = True
            try:
                removed = self._probe_cleaner()
            except Exception as exc:  # noqa: BLE001 - lane doctrine: notes, not noise
                self.teardown_notes.append(f"Auth-probe cleanup lane failed: {exc}")
            else:
                if removed:
                    self.teardown_notes.append(
                        f"Removed {removed} auth-probe project(s) left by the qualification lane."
                    )
        compose_id = _compose_id_of(resource.resource_id)
        if compose_id is not None:
            if resource.resource_type == CODER_SERVICE_RESOURCE_TYPE and not self._coder_torndown:
                self._coder_torndown = True
                if self._coder_teardown is not None:
                    try:
                        self.teardown_notes.extend(self._coder_teardown())
                    except Exception as exc:  # noqa: BLE001 - lane doctrine: notes, not noise
                        self.teardown_notes.append(
                            f"Coder workspace teardown lane failed: {exc}"
                        )
            if compose_id in self._removed_composes:
                return
            if self._compose_deleter is None:
                self.teardown_notes.append(
                    f"Ledger row '{resource.resource_id}' dropped without host "
                    "confirmation: no Dokploy API lane was available."
                )
                return
            self._compose_deleter(compose_id)
            self._removed_composes.add(compose_id)
            return
        if resource.resource_type == TAILSCALE_NODE_RESOURCE_TYPE:
            result = subprocess.run(
                ["tailscale", "down"],
                check=False,
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                stderr = result.stderr.strip()
                msg = "tailscale down failed during uninstall"
                if stderr:
                    msg = f"{msg}: {stderr}"
                raise UninstallExecutionError(msg)
            if self._destroy_data:
                # Pass 3 of the from-zero loop measured why this is needed:
                # `down` leaves the node AUTHENTICATED, so the surviving
                # registration stayed claimed on the tailnet while its ledger
                # row was being destroyed — destroy-data must unregister, or
                # the tailnet keeps rows nobody owns any more. (Before the
                # ADR 0036 adopt lane this residue also hard-refused the next
                # from-zero install.) Retain keeps the registration
                # (a reinstall adopts it back through the retained ledger).
                logout = subprocess.run(
                    ["tailscale", "logout"],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if logout.returncode != 0:
                    stderr = logout.stderr.strip()
                    msg = "tailscale logout failed during destroy-data uninstall"
                    if stderr:
                        msg = f"{msg}: {stderr}"
                    raise UninstallExecutionError(msg)
                self.teardown_notes.append(
                    "Logged the node out of the tailnet: the next install registers fresh."
                )
            return
        if resource.resource_type in _CLOUDFLARE_DELETION_TYPES:
            self._delete_cloudflare_resource(resource)
            return
        if resource.resource_type == API_TOKEN_RESOURCE_TYPE:
            # ADR 0029 B5: the ledger row is a promise the minted token dies
            # with the stack. The cf CLI's revoke-by-value lane authenticates
            # WITH the token itself (a zone-scoped token has no token:edit
            # scope for an id-addressed delete); already-gone converges like
            # the DNS/tunnel DELETE lanes, and a real failure keeps the row
            # for the retry pass.
            if self._cf_token_teardown is None:
                self.teardown_notes.append(
                    f"Ledger row '{resource.resource_id}' dropped without host "
                    "confirmation: no cf-CLI token lane was available."
                )
                return
            self.teardown_notes.append(self._cf_token_teardown(resource))
            return
        if resource.resource_type == CODER_IDENTITY_TIMER_RESOURCE_TYPE:
            _remove_identity_timer_units(timer_unit=resource.resource_id)
            return
        if resource.resource_type in self._failing_types:
            raise UninstallExecutionError(
                "Simulated uninstall failure for resource type "
                f"'{deletion.resource.resource_type}'."
            )
        if deletion.resource.resource_id in self._failing_ids:
            raise UninstallExecutionError(
                f"Simulated uninstall failure for resource id '{deletion.resource.resource_id}'."
            )

    def _delete_cloudflare_resource(self, resource: OwnedResource) -> None:
        # Disabling Access OTP must take the application and policy down with
        # it; otherwise the hostname stays gated even though the wizard no
        # longer manages or intends the policy. ADR 0006 correction 15 widened
        # this lane to the tunnel and its DNS records: a ledger row for a
        # cloudflare resource is a promise the zone gets cleaned, too.
        backend = self._cloudflare_backend
        if backend is None:
            return
        if resource.resource_type == DNS_RESOURCE_TYPE:
            zone_id = _zone_id_of_scope(resource.scope)
            if zone_id is not None:
                backend.delete_dns_record(zone_id, record_id=resource.resource_id)
            return
        account_id = _account_id_of_scope(resource.scope)
        if account_id is None:
            return
        if resource.resource_type == TUNNEL_RESOURCE_TYPE:
            delete_tunnel = getattr(backend, "delete_tunnel", None)
            if callable(delete_tunnel):
                delete_tunnel(account_id, resource.resource_id)
            return
        if resource.resource_type == ACCESS_OTP_PROVIDER_RESOURCE_TYPE:
            delete_provider = getattr(backend, "delete_access_identity_provider", None)
            if callable(delete_provider):
                delete_provider(account_id, resource.resource_id)
            return
        parsed = _parse_access_scope(resource.scope)
        if parsed is None:
            return
        account_id, hostname = parsed
        if resource.resource_type == ACCESS_APPLICATION_RESOURCE_TYPE:
            backend.delete_access_application(account_id, resource.resource_id)
            return
        app = backend.find_access_application_by_domain(account_id, hostname)
        if app is None:
            # Cloudflare cascades policies with the application.
            return
        backend.delete_access_policy(account_id, app.app_id, resource.resource_id)


@dataclass(frozen=True)
class UninstallExecutionResult:
    deleted_resources: tuple[PlannedDeletion, ...]
    remaining_completed_steps: tuple[str, ...]
    state_cleared: bool
    reclaimed_docker_state: dict[str, list[str]] | None = None
    teardown_notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "deleted_resources": [item.to_dict() for item in self.deleted_resources],
            "remaining_completed_steps": list(self.remaining_completed_steps),
            "state_cleared": self.state_cleared,
        }
        if self.reclaimed_docker_state is not None:
            payload["reclaimed_docker_state"] = self.reclaimed_docker_state
        if self.teardown_notes:
            payload["teardown_notes"] = list(self.teardown_notes)
        return payload


def _docker(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], check=False, capture_output=True, text=True)


def _compose_id_of(resource_id: str) -> str | None:
    """Return the Dokploy compose id behind a ledger row's resource id."""
    if not resource_id.startswith(_COMPOSE_RESOURCE_PREFIX):
        return None
    remainder = resource_id[len(_COMPOSE_RESOURCE_PREFIX) :]
    compose_id = remainder.split(":", 1)[0]
    return compose_id or None


def _account_id_of_scope(scope: str) -> str | None:
    if not scope.startswith("account:"):
        return None
    parts = scope.split(":")
    return parts[1] if len(parts) > 1 and parts[1] else None


def _zone_id_of_scope(scope: str) -> str | None:
    if not scope.startswith("zone:"):
        return None
    parts = scope.split(":")
    return parts[1] if len(parts) > 1 and parts[1] else None


def _await_stack_quiescence(
    *,
    stack_name: str,
    timeout_seconds: float = 240.0,
    poll_seconds: float = 4.0,
    force_grace_seconds: float = 30.0,
    sleeper: Callable[[float], None] = time.sleep,
) -> list[str]:
    """Block until zero stack-prefixed containers run; force-remove survivors.

    Returns the containers this lane force-removed (usually none). Pass 5
    measured why the wait cannot end in a raise: Dokploy's compose.delete
    consumes the row but does NOT always stop long-lived compose instances —
    the cloudflared and auth-probe containers ran for 50+ minutes past their
    rows, which in turn made the Cloudflare tunnel delete fail its 1022
    drain-race retries forever (connections don't close on a live replica).
    The row is gone, so the containers are orphaned daemon state: the ledger
    doctrine has no more claim on them, and the only convergent move is
    `docker rm -f` with a short re-wait — and that move makes the tunnel
    retry pass converge. A raise now means the daemon itself refused the
    removal, which genuinely needs an operator.
    """
    deadline = time.monotonic() + timeout_seconds
    names: list[str] | None = []
    while True:
        names = _running_stack_container_names(stack_name)
        if names is None or not names:
            # None: no usable daemon to ask (the reclaim lane already treats a
            # missing docker CLI as 'nothing to do'); empty: genuinely drained.
            return []
        if time.monotonic() >= deadline:
            break
        sleeper(poll_seconds)
    survivors = sorted(set(names or ()))
    removal = _docker(["rm", "-f", *survivors])
    if removal.returncode != 0:
        raise UninstallExecutionError(
            "Dokploy's teardown left stack containers running after "
            f"{int(timeout_seconds)}s and the force-removal lane failed "
            f"(rc {removal.returncode}): {', '.join(survivors)}"
        )
    force_deadline = time.monotonic() + force_grace_seconds
    while True:
        names = _running_stack_container_names(stack_name)
        if names is None or not names:
            return survivors
        if time.monotonic() >= force_deadline:
            raise UninstallExecutionError(
                f"docker rm -f did not clear the stack containers after "
                f"{int(force_grace_seconds)}s: {', '.join(sorted(set(names)))}"
            )
        sleeper(poll_seconds)


def _running_stack_container_names(stack_name: str) -> list[str] | None:
    try:
        result = _docker(
            ["ps", "--format", "{{.Names}}", "--filter", f"name=^{stack_name}-"]
        )
    except FileNotFoundError:
        return None
    if result.returncode != 0:
        return None
    return [line for line in result.stdout.splitlines() if line]


def _reclaim_docker_state(*, stack_name: str, destroy_volumes: bool) -> dict[str, list[str]]:
    """Reclaim daemon state Dokploy's stack teardown abandons: project networks,
    and (destroy mode) named volumes.

    Measured on the zero-state loop, iteration 4: every compose project leaves
    its `<project>_default` bridge network when its services go away, and
    stack removal spares named volumes (the same leak iteration 2 caught —
    the ledger records them, but Dokploy's own teardown never deletes them).
    The wizard owns these by name: they all carry the stack prefix. After
    four install generations the leaked allocations drained Docker's
    predefined address pool, and the next stack died at deploy with 'all
    predefined address pools have been fully subnetted' (35 networks stood on
    the box, ~31 of them stale wizard-era generations). The sweep is
    best-effort (an in-use resource belongs to a stack that is still tearing
    down; skip, the next pass retries) and never fails a teardown.

    In destroy mode the sweep ends with the Dokploy bootstrap itself — the
    first thing the wizard installed, so from-zero means it leaves too
    (from-zero pass 4 measured the alternative: every "clean" uninstall left
    dokploy, dokploy-postgres, and dokploy-traefik standing, and the loop's
    leftover gate had to excuse the control plane it was meant to bury).
    This is the manual lane AGENTS.md documents, productized: services
    first, force-remove the draining tasks and the Traefik sidecar by name,
    then the two bootstrap volumes. Retain mode keeps the bootstrap (that is
    what a retained stack re-adopts into).
    """
    reclaimed: dict[str, list[str]] = {
        "networks": [],
        "volumes": [],
        "skipped": [],
        "bootstrap": [],
    }
    try:
        networks = _docker(["network", "ls", "-q", "--filter", f"name=^{stack_name}-"])
    except FileNotFoundError:
        return reclaimed
    for network_id in networks.stdout.split():
        if _docker(["network", "rm", network_id]).returncode == 0:
            reclaimed["networks"].append(network_id)
        else:
            reclaimed["skipped"].append(network_id)
    if destroy_volumes:
        volumes = _docker(["volume", "ls", "-q", "--filter", f"name=^{stack_name}-"])
        for volume_name in volumes.stdout.split():
            if _docker(["volume", "rm", volume_name]).returncode == 0:
                reclaimed["volumes"].append(volume_name)
            else:
                reclaimed["skipped"].append(volume_name)
        for service in ("dokploy", "dokploy-postgres"):
            if _docker(["service", "rm", service]).returncode == 0:
                reclaimed["bootstrap"].append(service)
        tasks = _docker(["ps", "-aq", "--filter", "name=^dokploy"])
        if tasks.returncode == 0 and tasks.stdout.split():
            _docker(["rm", "-f", *tasks.stdout.split()])
        for volume in ("dokploy", "dokploy-postgres"):
            if _docker(["volume", "rm", volume]).returncode == 0:
                reclaimed["bootstrap"].append(f"volume:{volume}")
    return reclaimed


def execute_uninstall_plan(
    *,
    state_dir: Path,
    raw_input: RawEnvInput,
    desired_state: DesiredState,
    ownership_ledger: OwnershipLedger,
    plan: UninstallPlan,
    backend: UninstallBackend,
    dry_run: bool,
    traefik_dynamic_dir: Path | None = None,
) -> UninstallExecutionResult:
    if dry_run:
        return UninstallExecutionResult(
            deleted_resources=plan.deletions,
            remaining_completed_steps=_cap_completed_steps(
                compute_remaining_completed_steps(
                    desired_state=desired_state,
                    raw_input=raw_input,
                    ownership_ledger=ownership_ledger,
                ),
                plan.completed_steps_ceiling,
            ),
            state_cleared=False,
        )

    deleted_resources: list[PlannedDeletion] = []
    deletion_failures: list[str] = []
    current_ledger = ownership_ledger
    remaining_completed_steps = _cap_completed_steps(
        compute_remaining_completed_steps(
            desired_state=desired_state,
            raw_input=raw_input,
            ownership_ledger=current_ledger,
        ),
        plan.completed_steps_ceiling,
    )
    for deletion in plan.deletions:
        try:
            backend.delete(deletion)
        except Exception as exc:  # noqa: BLE001 - attempt every lane, report the aggregate
            # The failed row stays in the ledger (this loop only drops rows on
            # success), so the next uninstall pass resumes exactly here; one
            # flaky lane must not strand the sibling deletions behind it.
            deletion_failures.append(f"{deletion.resource.resource_id}: {exc}")
            continue
        deleted_resources.append(deletion)
        current_ledger = OwnershipLedger(
            format_version=current_ledger.format_version,
            resources=tuple(
                resource
                for resource in current_ledger.resources
                if not (
                    resource.resource_type == deletion.resource.resource_type
                    and resource.resource_id == deletion.resource.resource_id
                    and resource.scope == deletion.resource.scope
                )
            ),
        )
        write_ownership_ledger(state_dir, current_ledger)
        remaining_completed_steps = _cap_completed_steps(
            compute_remaining_completed_steps(
                desired_state=desired_state,
                raw_input=raw_input,
                ownership_ledger=current_ledger,
            ),
            plan.completed_steps_ceiling,
        )
        write_applied_checkpoint(
            state_dir,
            AppliedStateCheckpoint(
                format_version=desired_state.format_version,
                desired_state_fingerprint=desired_state.fingerprint(),
                completed_steps=remaining_completed_steps,
                lifecycle_checkpoint_contract_version=LIFECYCLE_CHECKPOINT_CONTRACT_VERSION,
            ),
        )

    force_removed: list[str] = []
    quiescence_notes: list[str] = []
    if any(
        _compose_id_of(deletion.resource.resource_id) is not None
        for deletion in plan.deletions
    ):
        # compose.remove answers before the daemon lets go: Dokploy stops the
        # containers through its own queue. Wait the stack out BEFORE the
        # reclaim sweep below (networks and volumes are still in use while
        # tasks drain). Pass 5 made the wait end in a force-removal lane:
        # Dokploy's compose.delete consumes the row without guaranteeing the
        # instances stop, so survivors are orphaned daemon state the ledger
        # no longer claims — docker rm -f is the convergent move, receipted.
        try:
            force_removed = (
                _await_stack_quiescence(stack_name=plan.environment) or []
            )
        except UninstallExecutionError as exc:
            if not deletion_failures:
                raise
            # Failed lanes keep their containers running by design; the
            # survivors are evidence for the aggregate failure below, not a
            # second error to propagate.
            deletion_failures.append(f"stack quiescence: {exc}")
            force_removed = []
        if force_removed:
            quiescence_notes.append(
                "Force-removed stack containers Dokploy's teardown abandoned: "
                + ", ".join(sorted(force_removed))
            )

    # The Traefik HTTPS-edge drop-in is wizard-owned file state on the box.
    # Dokploy's own teardown usually removes the whole dynamic directory, but
    # a stale redirect router must never outlive the wizard, so remove ours.
    edge_dir = traefik_dynamic_dir or TRAEFIK_DYNAMIC_DIR
    try:
        (edge_dir / EDGE_HTTPS_FILENAME).unlink(missing_ok=True)
    except OSError:
        pass

    # Belt and braces for the identity timer: the ledger-driven deletion above
    # only fires when the coder_identity_timer row survived to this point,
    # but every known way to lose the row (a non-root coder pass predating
    # the present-report fix, a failed unit write) leaves the enabled pair
    # standing on disk. The teardown is idempotent, so run it unconditionally
    # here too: an orphaned timer must not outlive the stack it reconciles.
    _remove_identity_timer_units()

    # Dokploy's stack teardown spares the compose project networks (and in
    # retain terms the named volumes): sweep the stack-prefixed leftovers or
    # every future install generation leaks another daemon allocation. See
    # _reclaim_docker_state for the iteration-4 measurement.
    reclaimed = _reclaim_docker_state(
        stack_name=plan.environment,
        destroy_volumes=plan.mode == "destroy",
    )
    reclaimed["containers"] = sorted(force_removed)

    state_cleared = not current_ledger.resources
    if state_cleared:
        # ADR 0030: the deploy key is the operator's, the state dir is the
        # wizard's. Only a box that actually disabled root password login
        # can lock anyone out, so that is the single condition that parks a
        # copy beside the state dir before the clear erases it.
        from dokploy_wizard.host_ssh import (
            HostSshError,
            preserve_host_ssh_key_on_teardown,
        )
        from dokploy_wizard.host_ssh import load_host_ssh_state as _load_ssh

        try:
            ssh_state = _load_ssh(state_dir)
            if ssh_state is not None and ssh_state.password_login_disabled_at is not None:
                parked = preserve_host_ssh_key_on_teardown(state_dir)
                if parked is not None:
                    backend_notes = getattr(backend, "teardown_notes", None)
                    note = (
                        f"Host SSH deploy key parked at {parked} before state clearing: root "
                        "password login is disabled on this box (ADR 0030), so move the key "
                        "somewhere you trust. Delete /etc/ssh/sshd_config.d/"
                        "01-dokploy-wizard.conf and reload ssh to restore passwords."
                    )
                    if isinstance(backend_notes, list):
                        backend_notes.append(note)
        except (HostSshError, OSError) as exc:
            backend_notes = getattr(backend, "teardown_notes", None)
            if isinstance(backend_notes, list):
                backend_notes.append(f"Host SSH preserve lane failed: {exc}")
        clear_state_documents(state_dir)
    if deletion_failures:
        notes = tuple(getattr(backend, "teardown_notes", ()) or ()) + tuple(quiescence_notes)
        detail = "; ".join(deletion_failures)
        if notes:
            detail = f"{detail} (notes: {'; '.join(str(note) for note in notes)})"
        raise UninstallExecutionError(
            f"uninstall completed with {len(deletion_failures)} failed resource(s); "
            f"the ledger retains them for the retry pass: {detail}"
        )

    return UninstallExecutionResult(
        deleted_resources=tuple(deleted_resources),
        remaining_completed_steps=remaining_completed_steps,
        state_cleared=state_cleared,
        reclaimed_docker_state=reclaimed,
        teardown_notes=tuple(
            str(note)
            for note in (
                tuple(getattr(backend, "teardown_notes", ()) or ()) + tuple(quiescence_notes)
            )
        ),
    )


def _cap_completed_steps(
    completed_steps: tuple[str, ...], ceiling: tuple[str, ...] | None
) -> tuple[str, ...]:
    if ceiling is None or len(completed_steps) <= len(ceiling):
        return completed_steps
    return ceiling
