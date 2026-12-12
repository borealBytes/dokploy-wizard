"""ADR 0028: the host swap lane (percent-of-RAM OOM insurance).

The lane is grow-only, plan-neutral, and fatal to nothing: these tests pin
the sizing math, the noop/skip outcomes, the command recipe (including the
dd fallback for filesystems that refuse fallocate), the fstab idempotence,
and the classifier's plan-neutral treatment of HOST_SWAP_* keys.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from dokploy_wizard.host_swap import (
    FSTAB_SWAP_LINE,
    SWAP_FILE_PATH,
    HostSwapSummary,
    converge_host_swap,
    swap_target_gb,
)
from dokploy_wizard.preflight import HostFacts
from dokploy_wizard.state import RawEnvInput, StateValidationError


@pytest.fixture(autouse=True)
def _as_root(monkeypatch: pytest.MonkeyPatch) -> None:
    # The lane demands root before it touches the machine; the recipe tests
    # stand in for a root pass, the privilege test opts back down.
    monkeypatch.setattr("dokploy_wizard.host_swap.os.geteuid", lambda: 0)


@dataclass
class FakeSwapBackend:
    swap_mb: int = 0
    file_exists: bool = False
    file_active: bool = False
    fail_on: str | None = None  # first command token that must fail
    fstab: list[str] = field(default_factory=list)
    commands: list[tuple[str, ...]] = field(default_factory=list)

    def swap_total_mb(self) -> int:
        return self.swap_mb

    def swapfile_exists(self) -> bool:
        return self.file_exists

    def swapfile_active(self) -> bool:
        return self.file_active

    def run(self, command: tuple[str, ...]) -> None:
        if self.fail_on is not None and command[0] == self.fail_on:
            raise StateValidationError(f"Host swap convergence failed at '{command[0]}': boom")
        self.commands.append(command)

    def fstab_has_entry(self, line: str) -> bool:
        return line in self.fstab

    def fstab_append(self, line: str) -> None:
        self.fstab.append(line)


def _facts(memory_gb: int, distribution_id: str = "ubuntu") -> HostFacts:
    return HostFacts(
        distribution_id=distribution_id,
        version_id="24.04",
        cpu_count=6,
        memory_gb=memory_gb,
        disk_gb=150,
        disk_path="/",
        docker_installed=True,
        docker_daemon_reachable=True,
        ports_in_use=(),
        environment_classification="clean_ubuntu",
        hostname="box",
    )


def _env(**values: str) -> RawEnvInput:
    # RawEnvInput forbids an empty map; the lane only reads its own keys.
    return RawEnvInput(format_version=1, values={"STACK_NAME": "wizard-stack", **values})


def _converge(
    backend: FakeSwapBackend,
    *,
    memory_gb: int = 12,
    dry_run: bool = False,
    **values: str,
) -> HostSwapSummary:
    return converge_host_swap(
        raw_env=_env(**values),
        host_facts=_facts(memory_gb),
        dry_run=dry_run,
        backend=backend,
    )


# --- sizing math ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("memory_gb", "percent", "max_gb", "expected"),
    [
        (12, 50, 16, 6),  # the default posture: half of RAM
        (11, 50, 16, 5),  # the reference box (MemTotal floors to 11)
        (64, 50, 16, 16),  # the cap keeps big hosts from wasting the disk
        (2, 50, 16, 1),  # never under 1 GB
        (12, 0, 16, 0),  # 0 disables
        (12, -5, 16, 0),  # negatives disable
        (0, 50, 16, 0),  # a fact-less host disables
        (12, 12, 16, 1),  # small percentages still floor to 1
        (12, 200, 16, 16),  # >100% is allowed, capped anyway
    ],
)
def test_target_math(memory_gb: int, percent: int, max_gb: int, expected: int) -> None:
    assert swap_target_gb(memory_gb=memory_gb, percent=percent, max_gb=max_gb) == expected


# --- outcomes ------------------------------------------------------------------


def test_zero_percent_disables_without_touching_the_backend() -> None:
    backend = FakeSwapBackend()

    summary = _converge(backend, HOST_SWAP_PERCENT="0")

    assert summary.outcome == "disabled"
    assert summary.target_gb == 0
    assert backend.commands == []


def test_mock_mode_skips_so_tests_never_touch_the_laptop() -> None:
    backend = FakeSwapBackend()

    summary = _converge(backend, DOKPLOY_MOCK_API_MODE="true")

    assert summary.outcome == "skipped"
    assert backend.commands == []


def test_non_ubuntu_host_skips() -> None:
    backend = FakeSwapBackend()

    summary = converge_host_swap(
        raw_env=_env(),
        host_facts=_facts(12, distribution_id="arch"),
        dry_run=False,
        backend=backend,
    )

    assert summary.outcome == "skipped"
    assert backend.commands == []


def test_existing_swap_at_or_above_target_is_a_grow_only_noop() -> None:
    backend = FakeSwapBackend(swap_mb=6 * 1024, file_exists=True, file_active=True)

    summary = _converge(backend)  # target: 12*50% = 6 GB == existing

    assert summary.outcome == "noop"
    assert summary.swap_total_mb == 6 * 1024
    assert backend.commands == []


def test_dry_run_reports_the_plan_without_commands() -> None:
    backend = FakeSwapBackend(swap_mb=4 * 1024, file_exists=True, file_active=True)

    summary = _converge(backend, dry_run=True)

    assert summary.outcome == "planned"
    assert summary.target_gb == 6
    assert backend.commands == []


def test_grow_recipe_swaps_off_recreates_and_persists() -> None:
    # The reference-box story: a 4 GB file adopted and grown to the 6 GB
    # default target on an 12 GB host, with the fstab line written once.
    backend = FakeSwapBackend(swap_mb=4 * 1024, file_exists=True, file_active=True)

    summary = _converge(backend)

    assert summary.outcome == "converged"
    assert backend.commands == [
        ("swapoff", SWAP_FILE_PATH),
        ("fallocate", "-l", "6G", SWAP_FILE_PATH),
        ("chmod", "600", SWAP_FILE_PATH),
        ("mkswap", SWAP_FILE_PATH),
        ("swapon", SWAP_FILE_PATH),
    ]
    assert backend.fstab == [FSTAB_SWAP_LINE]
    assert "swapoff /swapfile" in summary.actions
    assert "fstab entry appended" in summary.actions


def test_first_creation_skips_swapoff_and_keeps_existing_fstab_line() -> None:
    backend = FakeSwapBackend(swap_mb=0, fstab=[FSTAB_SWAP_LINE])

    summary = _converge(backend, HOST_SWAP_PERCENT="25")  # target 3 GB

    assert summary.outcome == "converged"
    assert [command[0] for command in backend.commands] == [
        "fallocate",
        "chmod",
        "mkswap",
        "swapon",
    ]
    assert backend.fstab == [FSTAB_SWAP_LINE]  # not duplicated
    assert "fstab entry appended" not in summary.actions


def test_fallocate_refusal_falls_back_to_dd() -> None:
    backend = FakeSwapBackend(fail_on="fallocate")

    summary = _converge(backend)

    assert summary.outcome == "converged"
    assert ("truncate", "-s", "0", SWAP_FILE_PATH) in backend.commands
    assert ("dd", "if=/dev/zero", f"of={SWAP_FILE_PATH}", "bs=1M", "count=6144") in backend.commands


def test_privilege_failure_is_a_loud_note_not_a_fatal_pass() -> None:
    backend = FakeSwapBackend(fail_on="mkswap")

    summary = _converge(backend)

    assert summary.outcome == "failed"
    assert summary.notes  # loud
    assert len(summary.actions) == 2  # the partial recipe is reported


def test_non_root_pass_skips_loudly_and_hermetically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The autouse fixture raised us to root; the real world usually does not.
    monkeypatch.setattr("dokploy_wizard.host_swap.os.geteuid", lambda: 1000)
    backend = FakeSwapBackend()

    summary = _converge(backend)

    assert summary.outcome == "skipped"
    assert "root" in summary.notes[0]
    assert backend.commands == []


def test_stand_in_facts_without_memory_legs_skip_instead_of_crashing() -> None:
    # Integration tests hand in stand-in host facts; the lane must read them
    # defensively (getattr) — a machine mutator may not be what trips.
    from types import SimpleNamespace

    backend = FakeSwapBackend()

    summary = converge_host_swap(
        raw_env=_env(),
        host_facts=SimpleNamespace(distribution_id="ubuntu", memory_gb=0),  # type: ignore[arg-type]
        dry_run=False,
        backend=backend,
    )

    assert summary.outcome == "skipped"
    assert backend.commands == []


def test_invalid_percent_is_the_state_error_the_operator_hears() -> None:
    with pytest.raises(StateValidationError, match="HOST_SWAP_PERCENT"):
        _converge(FakeSwapBackend(), HOST_SWAP_PERCENT="half")
