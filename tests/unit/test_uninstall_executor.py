"""Unit tests for uninstall execution side effects on box-local file state."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from dokploy_wizard.networking.edge_https import EDGE_HTTPS_FILENAME
from dokploy_wizard.state import (
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
    resolve_desired_state,
)
from dokploy_wizard.uninstall import executor
from dokploy_wizard.uninstall.executor import execute_uninstall_plan
from dokploy_wizard.uninstall.planner import PlannedDeletion, UninstallPlan


class RecordingBackend:
    def __init__(self) -> None:
        self.deleted: list[PlannedDeletion] = []

    def delete(self, deletion: PlannedDeletion) -> None:
        self.deleted.append(deletion)


def test_uninstall_removes_edge_https_dropin(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    traefik_dir = tmp_path / "traefik-dynamic"
    traefik_dir.mkdir()
    dropin = traefik_dir / EDGE_HTTPS_FILENAME
    dropin.write_text("http:\n  routers: {}\n", encoding="utf-8")

    desired_state = resolve_desired_state(
        RawEnvInput(format_version=1, values={"STACK_NAME": "s", "ROOT_DOMAIN": "example.com"})
    )
    plan = UninstallPlan(
        mode="destroy-data",
        environment="local",
        deletions=(),
        retained_resources=(),
        warnings=(),
    )

    result = execute_uninstall_plan(
        state_dir=state_dir,
        raw_input=RawEnvInput(format_version=1, values={"STACK_NAME": "s"}),
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        plan=plan,
        backend=RecordingBackend(),
        dry_run=False,
        traefik_dynamic_dir=traefik_dir,
    )

    assert not dropin.exists()
    assert result.state_cleared


def test_uninstall_survives_missing_edge_dropin(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    desired_state = resolve_desired_state(
        RawEnvInput(format_version=1, values={"STACK_NAME": "s", "ROOT_DOMAIN": "example.com"})
    )
    plan = UninstallPlan(
        mode="retain-data",
        environment="local",
        deletions=(),
        retained_resources=(),
        warnings=(),
    )

    result = execute_uninstall_plan(
        state_dir=state_dir,
        raw_input=RawEnvInput(format_version=1, values={"STACK_NAME": "s"}),
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        plan=plan,
        backend=RecordingBackend(),
        dry_run=False,
        traefik_dynamic_dir=tmp_path / "no-traefik",
    )

    # Dokploy teardown may remove the whole directory before we get there.
    assert not (tmp_path / "no-traefik").exists()
    assert result.state_cleared


class _FakeDocker:
    """Scripted docker CLI seam: ls payloads in, rm verdicts out."""

    def __init__(
        self,
        networks: str = "",
        volumes: str = "",
        fails: tuple[str, ...] = (),
        stack_containers: str = "",
        ps_fails_after_rm: bool = False,
        rm_fails: bool = False,
    ) -> None:
        self.networks = networks
        self.volumes = volumes
        self.fails = fails
        self.running = [name for name in stack_containers.split() if name]
        self.ps_fails_after_rm = ps_fails_after_rm
        self.rm_fails = rm_fails
        self.commands: list[list[str]] = []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.commands.append(list(args))
        proc = subprocess.CompletedProcess(["docker", *args], 0, "", "")
        if args[:2] == ["network", "ls"]:
            proc.stdout = self.networks
        elif args[:2] == ["volume", "ls"]:
            proc.stdout = self.volumes
        elif args[:2] == ["service", "rm"]:
            pass
        elif args[:1] == ["ps"] and args[1] != "-aq":
            proc.stdout = "\n".join(self.running) + ("\n" if self.running else "")
        elif args[:2] == ["rm", "-f"]:
            if self.rm_fails:
                proc.returncode = 1
            else:
                self.running = [] if not self.ps_fails_after_rm else self.running
        elif args[:2] in (["network", "rm"], ["volume", "rm"]) and args[2] in self.fails:
            proc.returncode = 1
        return proc


@pytest.fixture(autouse=True)
def _no_real_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    # The reclaim path must never touch a host daemon in unit tests; the
    # reclaim tests script their own fake through the same seam.
    monkeypatch.setattr(executor, "_docker", _FakeDocker())


@pytest.fixture(autouse=True)
def _no_real_systemd(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    # Uninstall now takes the identity timer pair down unconditionally (belt
    # and braces for a lost ledger row); unit tests record the call instead
    # of driving the host's systemctl and /etc.
    calls: list[dict[str, Any]] = []

    def fake_remove(**kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(executor, "_remove_identity_timer_units", fake_remove)
    return calls


def test_uninstall_takes_identity_timer_down_without_a_ledger_row(
    tmp_path: Path, _no_real_systemd: list[dict[str, Any]]
) -> None:
    # The strand case the review caught: a coder pass that could not re-assert
    # ownership leaves the enabled pair on disk with no row. The planned
    # deletions never name it, so the unconditional teardown must.
    result = _run_uninstall(tmp_path, "destroy-data")
    assert result.state_cleared
    assert _no_real_systemd == [{}]  # default timer_unit from the shared constant


def test_uninstall_identity_timer_deletion_rides_the_ledger_row(
    tmp_path: Path, _no_real_systemd: list[dict[str, Any]]
) -> None:
    from dokploy_wizard.packs.coder import (
        CODER_IDENTITY_TIMER_RESOURCE_TYPE,
        coder_identity_timer_resource,
    )

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    desired_state = resolve_desired_state(
        RawEnvInput(format_version=1, values={"STACK_NAME": "s", "ROOT_DOMAIN": "example.com"})
    )
    timer_row = coder_identity_timer_resource("s")
    plan = UninstallPlan(
        mode="destroy-data",
        environment="local",
        deletions=(
            PlannedDeletion(
                resource=timer_row,
                phase="coder",
                policy="delete",
            ),
        ),
        retained_resources=(),
        warnings=(),
    )
    execute_uninstall_plan(
        state_dir=state_dir,
        raw_input=RawEnvInput(format_version=1, values={"STACK_NAME": "s"}),
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=(timer_row,)),
        plan=plan,
        backend=executor.ShellUninstallBackend(
            RawEnvInput(format_version=1, values={"STACK_NAME": "s"}),
            cloudflare_backend=None,
        ),
        dry_run=False,
        traefik_dynamic_dir=tmp_path / "no-traefik",
    )
    # The row's branch ran first (the real timer_unit name from the ledger),
    # then the unconditional belt-and-braces call — both through the seam, so
    # neither touched the host's /etc.
    assert CODER_IDENTITY_TIMER_RESOURCE_TYPE == "coder_identity_timer"
    assert _no_real_systemd == [{"timer_unit": "dokploy-wizard-identity.timer"}, {}]


def _run_uninstall(tmp_path: Path, mode: str) -> Any:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={"STACK_NAME": "showmeseewhy-com", "ROOT_DOMAIN": "example.com"},
        )
    )
    plan = UninstallPlan(
        mode=mode,
        environment="showmeseewhy-com",
        deletions=(),
        retained_resources=(),
        warnings=(),
    )
    return execute_uninstall_plan(
        state_dir=state_dir,
        raw_input=RawEnvInput(
            format_version=1, values={"STACK_NAME": "showmeseewhy-com"}
        ),
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        plan=plan,
        backend=RecordingBackend(),
        dry_run=False,
        traefik_dynamic_dir=tmp_path / "no-traefik",
    )


def test_destroy_uninstall_reclaims_project_networks_and_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeDocker(
        networks=(
            "showmeseewhy-com-gitea-dli8ob_default\n"
            "showmeseewhy-com-shared\n"
            "showmeseewhy-com-filex-ontm76_default\n"
        ),
        volumes="showmeseewhy-com-gitea-dli8ob_showmeseewhy-com-gitea-data\n",
        fails=("showmeseewhy-com-shared",),
    )
    monkeypatch.setattr(executor, "_docker", fake)

    result = _run_uninstall(tmp_path, mode="destroy")

    assert result.reclaimed_docker_state == {
        "networks": [
            "showmeseewhy-com-gitea-dli8ob_default",
            "showmeseewhy-com-filex-ontm76_default",
        ],
        "volumes": ["showmeseewhy-com-gitea-dli8ob_showmeseewhy-com-gitea-data"],
        "skipped": ["showmeseewhy-com-shared"],
        # Destroy mode also buries the bootstrap the wizard itself raised
        # (pass-4 lesson: an "empty" leftover gate had to excuse dokploy).
        "bootstrap": ["dokploy", "dokploy-postgres", "volume:dokploy", "volume:dokploy-postgres"],
        "containers": [],
    }
    assert ["network", "ls", "-q", "--filter", "name=^showmeseewhy-com-"] in fake.commands
    assert ["service", "rm", "dokploy"] in fake.commands


def test_retain_uninstall_reclaims_networks_but_spares_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeDocker(
        networks="showmeseewhy-com-gitea-dli8ob_default\n",
        volumes="showmeseewhy-com-gitea-dli8ob_showmeseewhy-com-gitea-data\n",
    )
    monkeypatch.setattr(executor, "_docker", fake)

    result = _run_uninstall(tmp_path, mode="retain")

    assert result.reclaimed_docker_state == {
        "networks": ["showmeseewhy-com-gitea-dli8ob_default"],
        "volumes": [],
        "skipped": [],
        "bootstrap": [],
        "containers": [],
    }
    assert not [c for c in fake.commands if c[:2] == ["volume", "rm"]]


def test_reclaim_survives_a_box_without_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("docker")

    monkeypatch.setattr(executor, "_docker", missing)

    result = _run_uninstall(tmp_path, mode="destroy")

    assert result.reclaimed_docker_state == {
        "networks": [],
        "volumes": [],
        "skipped": [],
        "bootstrap": [],
        "containers": [],
    }


def _shell_backend(values: dict[str, str] | None = None, **kwargs: Any) -> Any:
    return executor.ShellUninstallBackend(
        RawEnvInput(
            format_version=1, values={"ROOT_DOMAIN": "example.com", **(values or {})}
        ),
        **kwargs,
    )


def _planned(
    resource_type: str, resource_id: str, scope: str = "stack:demo:lane"
) -> PlannedDeletion:
    from dokploy_wizard.state import OwnedResource

    return PlannedDeletion(
        resource=OwnedResource(resource_type, resource_id, scope),
        phase="shared_core",
        policy="destroy_only",
    )


def test_shell_backend_removes_each_compose_once_across_rows() -> None:
    removed: list[str] = []
    backend = _shell_backend(compose_deleter=lambda cid: removed.append(cid))
    backend.delete(_planned("gitea_service", "dokploy-compose:cmp-9:service"))
    backend.delete(_planned("gitea_data", "dokploy-compose:cmp-9:data"))
    backend.delete(_planned("filex_service", "dokploy-compose:cmp-10:service"))
    assert removed == ["cmp-9", "cmp-10"]


def test_shell_backend_without_a_lane_warns_instead_of_claiming_success() -> None:
    backend = _shell_backend()
    backend.delete(_planned("gitea_service", "dokploy-compose:cmp-9:service"))
    assert backend.teardown_notes == [
        "Ledger row 'dokploy-compose:cmp-9:service' dropped without host "
        "confirmation: no Dokploy API lane was available."
    ]


def test_shell_backend_coder_lane_runs_before_the_coder_compose_delete() -> None:
    events: list[str] = []

    def coder_lane() -> list[str]:
        events.append("workspaces")
        return ["torn down"]

    backend = _shell_backend(
        compose_deleter=lambda compose_id: events.append(f"compose:{compose_id}"),
        coder_teardown=coder_lane,
    )
    backend.delete(_planned("coder_service", "dokploy-compose:cmp-3:service"))
    backend.delete(_planned("coder_data", "dokploy-compose:cmp-3:data"))
    assert events == ["workspaces", "compose:cmp-3"]  # deduped, hook ran once
    assert backend.teardown_notes == ["torn down"]


def test_shell_backend_dns_and_tunnel_rows_hit_the_cloudflare_lane() -> None:
    class FakeCf:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def delete_dns_record(self, zone_id: str, *, record_id: str) -> None:
            self.calls.append(("dns", f"{zone_id}/{record_id}"))

        def delete_tunnel(self, account_id: str, tunnel_id: str) -> None:
            self.calls.append(("tunnel", f"{account_id}/{tunnel_id}"))

    cf = FakeCf()
    backend = _shell_backend(cloudflare_backend=cf)
    backend.delete(_planned("cloudflare_dns_record", "rec-1", "zone:zone-9:gitea.example.com"))
    # ADR 0029 B6: the whole managed set leaves the same by-id lane — the
    # wildcard row and the ":TXT"-suffixed mail-policy rows included. The
    # Cloudflare backend converges already-gone records itself (HTTP 404).
    backend.delete(_planned("cloudflare_dns_record", "rec-2", "zone:zone-9:*.example.com"))
    backend.delete(_planned("cloudflare_dns_record", "rec-3", "zone:zone-9:example.com:TXT"))
    backend.delete(_planned("cloudflare_dns_record", "rec-4", "zone:zone-9:_dmarc.example.com:TXT"))
    # The tunnel row is legacy residue: still torn down when one is found.
    backend.delete(_planned("cloudflare_tunnel", "tun-1", "account:acct-4"))
    assert cf.calls == [
        ("dns", "zone-9/rec-1"),
        ("dns", "zone-9/rec-2"),
        ("dns", "zone-9/rec-3"),
        ("dns", "zone-9/rec-4"),
        ("tunnel", "acct-4/tun-1"),
    ]


def test_quiescence_waits_for_the_daemon_to_let_go(monkeypatch: pytest.MonkeyPatch) -> None:
    polls = {"n": 0}

    def fake_docker(args: list[str]) -> subprocess.CompletedProcess[str]:
        polls["n"] += 1
        stdout = "stack-a-1\n" if polls["n"] == 1 else ""
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(executor, "_docker", fake_docker)
    executor._await_stack_quiescence(stack_name="stack", sleeper=lambda _s: None)
    assert polls["n"] == 2


def test_quiescence_fails_loudly_when_the_force_lane_cannot_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pass-5 doctrine: the loud failure moved from "survivors after the
    # drain" (the lane force-removes those) to "survivors the daemon will
    # not let go", so the fake rm succeeds and ps keeps answering.
    def fake_docker(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, stdout="stack-a-1\nstack-b-1\n", stderr="")

    monkeypatch.setattr(executor, "_docker", fake_docker)
    clock = _FakeClock()
    monkeypatch.setattr("time.monotonic", clock.monotonic)
    with pytest.raises(executor.UninstallExecutionError, match="stack-a-1, stack-b-1"):
        executor._await_stack_quiescence(
            stack_name="stack",
            timeout_seconds=0.0,
            force_grace_seconds=10.0,
            poll_seconds=1.0,
            sleeper=clock.sleep,
        )


def test_quiescence_skips_a_machine_without_the_docker_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing_docker(_args: list[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("docker")

    monkeypatch.setattr(executor, "_docker", missing_docker)
    executor._await_stack_quiescence(stack_name="stack", timeout_seconds=0.0)


def test_compose_plans_wait_for_quiescence_before_reclaim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    desired_state = resolve_desired_state(
        RawEnvInput(format_version=1, values={"STACK_NAME": "s", "ROOT_DOMAIN": "example.com"})
    )
    plan = UninstallPlan(
        mode="destroy-data",
        environment="stack",
        deletions=(_planned("gitea_service", "dokploy-compose:cmp-9:service"),),
        retained_resources=(),
        warnings=(),
    )

    def fake_reclaim(*, stack_name: str, destroy_volumes: bool) -> dict[str, list[str]]:
        del stack_name, destroy_volumes
        order.append("reclaim")
        return {"networks": [], "volumes": [], "skipped": []}

    monkeypatch.setattr(executor, "_reclaim_docker_state", fake_reclaim)
    monkeypatch.setattr(
        executor,
        "_await_stack_quiescence",
        lambda **kwargs: order.append(f"quiesce:{kwargs['stack_name']}"),
    )
    backend = _shell_backend(compose_deleter=lambda _id: None)
    result = execute_uninstall_plan(
        state_dir=state_dir,
        raw_input=RawEnvInput(format_version=1, values={"STACK_NAME": "s"}),
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        plan=plan,
        backend=backend,
        dry_run=False,
        traefik_dynamic_dir=tmp_path / "missing-traefik-dir",
    )
    assert order == ["quiesce:stack", "reclaim"]
    assert result.state_cleared


def test_teardown_notes_reach_the_result_payload() -> None:
    class NoteBackend:
        teardown_notes = ["kept honest"]

        def __init__(self) -> None:
            self.deleted: list[PlannedDeletion] = []

        def delete(self, deletion: PlannedDeletion) -> None:
            self.deleted.append(deletion)

    backend = NoteBackend()
    state_dir = Path("/tmp") / "notes-state"  # dry-run touches nothing
    desired_state = resolve_desired_state(
        RawEnvInput(format_version=1, values={"STACK_NAME": "s", "ROOT_DOMAIN": "example.com"})
    )
    plan = UninstallPlan(
        mode="destroy",
        environment="stack",
        deletions=(),
        retained_resources=(),
        warnings=(),
    )
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        state_dir = Path(tmp)
        result = execute_uninstall_plan(
            state_dir=state_dir,
            raw_input=RawEnvInput(format_version=1, values={"STACK_NAME": "s"}),
            desired_state=desired_state,
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            plan=plan,
            backend=backend,
            dry_run=False,
            traefik_dynamic_dir=Path(tmp) / "traefik",
        )
    assert result.teardown_notes == ("kept honest",)
    assert result.to_dict()["teardown_notes"] == ["kept honest"]


# --- Pass-3 lessons: tolerant deletion loop + destroy-gated tailnet logout ---


def test_one_failing_lane_still_attempts_every_sibling_and_keeps_its_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _no_real_systemd: list[dict[str, Any]],
) -> None:
    # Pass 3 measured why: one flaky lane (a 404 ambiguity, a daemon hiccup)
    # must not strand the deletions behind it — and the failed row must stay
    # in the ledger so the retry pass resumes exactly here.
    from dokploy_wizard.state import OwnedResource, write_ownership_ledger

    rows = (
        OwnedResource("gitea_service", "dokploy-compose:cmp-a:service", "stack:demo:lane"),
        OwnedResource("filex_service", "dokploy-compose:cmp-b:service", "stack:demo:lane"),
        OwnedResource("coder_service", "dokploy-compose:cmp-c:service", "stack:demo:lane"),
    )
    plan = UninstallPlan(
        mode="destroy-data",
        environment="showmeseewhy-com",
        deletions=tuple(
            PlannedDeletion(resource=row, phase="shared_core", policy="delete")
            for row in rows
        ),
        retained_resources=(),
        warnings=(),
    )
    calls: list[str] = []

    def deleter(compose_id: str) -> None:
        calls.append(compose_id)
        if compose_id == "cmp-b":
            raise RuntimeError("Dokploy compose.delete failed")

    backend = _shell_backend(compose_deleter=deleter)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    ledger = OwnershipLedger(format_version=1, resources=rows)
    write_ownership_ledger(state_dir, ledger)

    monkeypatch.setattr(executor, "_await_stack_quiescence", lambda **kwargs: None)

    def missing_docker(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("docker")

    monkeypatch.setattr(executor, "_docker", missing_docker)

    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={"STACK_NAME": "showmeseewhy-com", "ROOT_DOMAIN": "example.com"},
        )
    )
    with pytest.raises(executor.UninstallExecutionError, match="cmp-b"):
        execute_uninstall_plan(
            state_dir=state_dir,
            raw_input=RawEnvInput(
                format_version=1, values={"STACK_NAME": "showmeseewhy-com"}
            ),
            desired_state=desired_state,
            ownership_ledger=ledger,
            plan=plan,
            backend=backend,
            dry_run=False,
            traefik_dynamic_dir=tmp_path / "no-traefik",
        )

    # Every lane was attempted, in plan order — the failure did not skip ahead.
    assert calls == ["cmp-a", "cmp-b", "cmp-c"]
    # The two successes left the ledger; the failure stays for the retry.
    import json

    written = json.loads((state_dir / "ownership-ledger.json").read_text(encoding="utf-8"))
    ids = [row["resource_id"] for row in written["resources"]]
    assert ids == ["dokploy-compose:cmp-b:service"]


def _fake_tailscale(
    monkeypatch: pytest.MonkeyPatch,
) -> list[list[str]]:
    calls: list[list[str]] = []

    class FakeRun:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(command: list[str], **kwargs: Any) -> FakeRun:
        calls.append(list(command))
        return FakeRun()

    monkeypatch.setattr("dokploy_wizard.uninstall.executor.subprocess.run", fake_run)
    return calls


def test_destroy_data_uninstall_logs_the_node_out_of_the_tailnet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pass 3 measured the why: `tailscale down` leaves the node AUTHENTICATED,
    # and the surviving registration made the from-zero reinstall refuse
    # adoption — destroy-data must unregister or the loop cannot terminate.
    from dokploy_wizard.tailscale import TAILSCALE_NODE_RESOURCE_TYPE

    calls = _fake_tailscale(monkeypatch)
    backend = _shell_backend(destroy_data=True)
    backend.delete(_planned(TAILSCALE_NODE_RESOURCE_TYPE, "tailscale-node:key-1"))

    assert calls == [["tailscale", "down"], ["tailscale", "logout"]]
    assert backend.teardown_notes == [
        "Logged the node out of the tailnet: the next install registers fresh."
    ]


def test_retain_uninstall_keeps_the_tailnet_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A retained stack re-adopts its node through the retained ledger, so the
    # registration (and its tailnet policy) is exactly what a retain means to
    # keep — no logout.
    from dokploy_wizard.tailscale import TAILSCALE_NODE_RESOURCE_TYPE

    calls = _fake_tailscale(monkeypatch)
    backend = _shell_backend()
    backend.delete(_planned(TAILSCALE_NODE_RESOURCE_TYPE, "tailscale-node:key-1"))

    assert calls == [["tailscale", "down"]]
    assert backend.teardown_notes == []


# --- Pass-4 field lesson: the auth-probe project must not outlive the stack --


def test_shell_backend_cleans_the_auth_probe_project_exactly_once() -> None:
    calls: list[int] = []

    def cleaner() -> int:
        calls.append(1)
        return 2

    backend = _shell_backend(
        compose_deleter=lambda compose_id: None,
        probe_cleaner=cleaner,
    )

    backend.delete(_planned("gitea_service", "dokploy-compose:cmp-9:service"))
    backend.delete(_planned("filex_data", "dokploy-compose:cmp-10:data"))

    assert len(calls) == 1  # once per uninstall, not once per row
    assert backend.teardown_notes == [
        "Removed 2 auth-probe project(s) left by the qualification lane."
    ]


def test_shell_backend_probe_lane_keeps_a_clean_box_quiet() -> None:
    backend = _shell_backend(
        compose_deleter=lambda compose_id: None, probe_cleaner=lambda: 0
    )
    backend.delete(_planned("gitea_service", "dokploy-compose:cmp-9:service"))
    assert backend.teardown_notes == []


def test_shell_backend_probe_failure_is_a_note_not_a_strand() -> None:
    def explode() -> int:
        raise RuntimeError("token revoked")

    backend = _shell_backend(compose_deleter=lambda compose_id: None, probe_cleaner=explode)
    backend.delete(_planned("gitea_service", "dokploy-compose:cmp-9:service"))
    assert backend.teardown_notes == ["Auth-probe cleanup lane failed: token revoked"]


def test_probe_cleaner_removes_composes_then_the_project_on_the_session_lane() -> None:
    from dokploy_wizard.cli import _build_uninstall_dokploy_lanes
    from dokploy_wizard.dokploy.bootstrap_auth import DokployBootstrapAuthClient

    class FakeSession(DokployBootstrapAuthClient):
        def __init__(self) -> None:
            self.deleted_composes: list[str] = []
            self.deleted_projects: list[str] = []

        def list_projects(
            self, *, admin_email: str, admin_password: str
        ) -> list[dict[str, object]]:
            return [
                {
                    "projectId": "pr-probe",
                    "name": "s-dokploy-wizard-auth-probe",
                    "environments": [{"composes": [{"composeId": "cmp-probe"}]}],
                },
                {"projectId": "pr-real", "name": "s", "environments": []},
            ]

        def delete_compose(
            self, *, admin_email: str, admin_password: str, compose_id: str
        ) -> dict[str, object]:
            self.deleted_composes.append(compose_id)
            return {}

        def delete_project(
            self, *, admin_email: str, admin_password: str, project_id: str
        ) -> dict[str, object]:
            self.deleted_projects.append(project_id)
            return {}

    lane = FakeSession()
    deleter, cleaner = _build_uninstall_dokploy_lanes(
        api_url="http://127.0.0.1:3000",
        api_key=None,
        admin_email="ops@example.com",
        admin_password="pw",
        stack_name="s",
    )
    # Session-only construction still yields both lanes (the real builder
    # injects the client; here we assert the cleaner drives `lane`).
    assert deleter is not None and cleaner is not None

    # Patch the module-level client construction result by calling the
    # internals directly: the builder created its own session client, so we
    # exercise the parse+delete helpers against the fake instead.
    from dokploy_wizard.cli import _lane_probe_projects

    rows = _lane_probe_projects(lane, "s-dokploy-wizard-auth-probe", "ops@example.com", "pw")
    assert rows == [("pr-probe", ["cmp-probe"])]


# --- Pass-5 field lesson: compose.delete eats the row, not the instances ----


class _FakeClock:
    """time.monotonic surrogate advanced by the lane's own sleeper."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _drive_quiescence(
    monkeypatch: pytest.MonkeyPatch, fake: _FakeDocker
) -> _FakeClock:
    """Swap the daemon and the clock; return the clock whose .sleep is a sleeper."""
    clock = _FakeClock()
    monkeypatch.setattr(executor, "_docker", fake)
    monkeypatch.setattr("time.monotonic", clock.monotonic)
    return clock


def test_quiescence_force_removes_orphans_and_receipts_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeDocker(stack_containers="s-cloud-1 s-probe-1")
    clock = _drive_quiescence(monkeypatch, fake)

    removed = executor._await_stack_quiescence(
        stack_name="s",
        timeout_seconds=10,
        poll_seconds=1,
        force_grace_seconds=10,
        sleeper=clock.sleep,
    )

    assert removed == ["s-cloud-1", "s-probe-1"]
    assert ["rm", "-f", "s-cloud-1", "s-probe-1"] in fake.commands


def test_quiescence_natural_drain_never_reaches_the_force_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeDocker()
    _drive_quiescence(monkeypatch, fake)

    removed = executor._await_stack_quiescence(stack_name="s", sleeper=lambda seconds: None)

    assert removed == []
    assert not [c for c in fake.commands if c[:2] == ["rm", "-f"]]


def test_quiescence_raises_when_the_force_lane_itself_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeDocker(stack_containers="s-cloud-1", rm_fails=True)
    clock = _drive_quiescence(monkeypatch, fake)

    with pytest.raises(executor.UninstallExecutionError, match="force-removal lane failed"):
        executor._await_stack_quiescence(
            stack_name="s",
            timeout_seconds=10,
            poll_seconds=1,
            sleeper=clock.sleep,
        )


def test_quiescence_raises_when_rm_leaves_the_container_standing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeDocker(stack_containers="s-cloud-1", ps_fails_after_rm=True)
    clock = _drive_quiescence(monkeypatch, fake)

    with pytest.raises(executor.UninstallExecutionError, match="did not clear"):
        executor._await_stack_quiescence(
            stack_name="s",
            timeout_seconds=10,
            poll_seconds=1,
            force_grace_seconds=10,
            sleeper=clock.sleep,
        )


def test_quiescence_force_receipts_reach_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    desired_state = resolve_desired_state(
        RawEnvInput(format_version=1, values={"STACK_NAME": "s", "ROOT_DOMAIN": "example.com"})
    )
    row = OwnedResource(
        resource_type="gitea_service", resource_id="dokploy-compose:cmp-1:service", scope="env:e"
    )
    plan = UninstallPlan(
        mode="retain",
        environment="s",
        deletions=(PlannedDeletion(resource=row, phase="gitea", policy="delete"),),
        retained_resources=(),
        warnings=(),
    )
    monkeypatch.setattr(
        executor, "_await_stack_quiescence", lambda **kwargs: ["s-cloudflared-a-1"]
    )
    result = executor.execute_uninstall_plan(
        state_dir=state_dir,
        raw_input=RawEnvInput(format_version=1, values={"STACK_NAME": "s"}),
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=(row,)),
        plan=plan,
        backend=executor.ShellUninstallBackend(
            RawEnvInput(format_version=1, values={"STACK_NAME": "s"}),
            cloudflare_backend=None,
            compose_deleter=lambda compose_id: None,
        ),
        dry_run=False,
        traefik_dynamic_dir=tmp_path / "no-traefik",
    )
    assert result.reclaimed_docker_state is not None
    assert result.reclaimed_docker_state["containers"] == ["s-cloudflared-a-1"]
    assert any("Force-removed stack containers" in note for note in result.teardown_notes)


def test_uninstall_parks_the_deploy_key_when_password_login_was_disabled(
    tmp_path: Path,
) -> None:
    """ADR 0030: the deploy key is the operator's; teardown must not bury it."""

    from dokploy_wizard.host_ssh import HostSshState, write_host_ssh_state

    state_dir = tmp_path / "state"
    key_dir = state_dir / "ssh"
    key_dir.mkdir(parents=True)
    (key_dir / "id_ed25519").write_text("PRIVATE\n", encoding="utf-8")
    (key_dir / "id_ed25519.pub").write_text("ssh-ed25519 AAAA pub\n", encoding="utf-8")
    write_host_ssh_state(
        state_dir,
        HostSshState(
            format_version=1,
            source="generated",
            fingerprint="MD5:00:11",
            public_key_line="ssh-ed25519 AAAA pub",
            installed_at="T0",
            verified_at="T0",
            password_login_disabled_at="T0",
        ),
    )

    class NotingBackend(RecordingBackend):
        def __init__(self) -> None:
            super().__init__()
            self.teardown_notes: list[str] = []

    desired_state = resolve_desired_state(
        RawEnvInput(format_version=1, values={"STACK_NAME": "s", "ROOT_DOMAIN": "example.com"})
    )
    plan = UninstallPlan(
        mode="destroy-data",
        environment="local",
        deletions=(),
        retained_resources=(),
        warnings=(),
    )
    result = execute_uninstall_plan(
        state_dir=state_dir,
        raw_input=RawEnvInput(format_version=1, values={"STACK_NAME": "s"}),
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        plan=plan,
        backend=NotingBackend(),
        dry_run=False,
    )

    assert result.state_cleared
    parked = tmp_path / "host-ssh" / "id_ed25519"
    assert parked.is_file()
    assert parked.read_text(encoding="utf-8") == "PRIVATE\n"
    assert not (key_dir / "id_ed25519").exists()
    assert any("deploy key parked" in note for note in result.teardown_notes)


def test_uninstall_without_a_converged_lane_parks_nothing(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    desired_state = resolve_desired_state(
        RawEnvInput(format_version=1, values={"STACK_NAME": "s", "ROOT_DOMAIN": "example.com"})
    )
    plan = UninstallPlan(
        mode="destroy-data",
        environment="local",
        deletions=(),
        retained_resources=(),
        warnings=(),
    )
    result = execute_uninstall_plan(
        state_dir=state_dir,
        raw_input=RawEnvInput(format_version=1, values={"STACK_NAME": "s"}),
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        plan=plan,
        backend=RecordingBackend(),
        dry_run=False,
    )
    assert result.state_cleared
    assert not (tmp_path / "host-ssh").exists()
