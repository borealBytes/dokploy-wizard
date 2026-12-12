"""Host swap convergence — the box's OOM insurance, kept standing (ADR 0028).

The wizard runs a lot of servers on one modest VPS, and the reference box is
sold as 12 GB while MemTotal reports 11.68 GiB. The memory profiles that size
pack sets (preflight's Full Pack Set gate) protect the PLAN; swap protects the
RUNTIME: when memory gets tight, apps idle since morning should page out
instead of the OOM killer eating Coder mid-push. So every real pass converges
a plain /swapfile sized as a PERCENTAGE of the host's RAM — 50% by default,
capped at 16 GB so a 128 GB monster does not waste half its disk on an
insurance policy it will never cash.

Doctrine notes:

- Plan-neutral by construction. The lane re-runs on every pass and reads its
  env fresh, so a HOST_SWAP_* delta is never "a change no phase models" (the
  classifier treats these keys like preflight's probe overrides).
- Grow-only convergence. Existing swap at or above the target is never
  churned, shrunk, or swapped off — hosts that arrive with vendor-partition
  swap converge to a no-op.
- Insurance, not anchor. Missing privileges or a failing swapon lands in the
  pass summary as a skipped/failed outcome with a loud note; it never fails
  the pass itself. The next pass retries.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from dokploy_wizard.host_prereqs import _privileged_command
from dokploy_wizard.preflight import HostFacts
from dokploy_wizard.state import RawEnvInput, StateValidationError

SWAP_FILE_PATH = "/swapfile"
FSTAB_PATH = "/etc/fstab"
PROC_SWAPS_PATH = "/proc/swaps"
FSTAB_SWAP_LINE = f"{SWAP_FILE_PATH} none swap defaults 0 0"
DEFAULT_SWAP_PERCENT = 50
DEFAULT_SWAP_MAX_GB = 16


class HostSwapBackend(Protocol):
    """The narrow privileged surface the swap lane needs (faked in tests)."""

    def swap_total_mb(self) -> int: ...

    def swapfile_exists(self) -> bool: ...

    def swapfile_active(self) -> bool: ...

    def run(self, command: tuple[str, ...]) -> None: ...

    def fstab_has_entry(self, line: str) -> bool: ...

    def fstab_append(self, line: str) -> None: ...


class SubprocessHostSwapBackend:
    """Subprocess-backed default; privileged commands ride sudo when needed."""

    def swap_total_mb(self) -> int:
        total = 0
        for line in _read_proc_swaps_lines():
            parts = line.split()
            if len(parts) >= 3 and parts[2].isdigit():
                total += int(parts[2]) // 1024
        return total

    def swapfile_exists(self) -> bool:
        return Path(SWAP_FILE_PATH).exists()

    def swapfile_active(self) -> bool:
        return any(line.split(maxsplit=1)[0] == SWAP_FILE_PATH for line in _read_proc_swaps_lines())

    def run(self, command: tuple[str, ...]) -> None:
        result = subprocess.run(
            list(_privileged_command(command)),
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            detail = "\n".join(
                part.strip() for part in (result.stderr, result.stdout) if part.strip()
            )
            raise StateValidationError(
                f"Host swap convergence failed at '{command[0]}': {detail or 'unknown error'}"
            )

    def fstab_has_entry(self, line: str) -> bool:
        try:
            return any(raw.strip() == line for raw in Path(FSTAB_PATH).read_text().splitlines())
        except OSError:
            return False

    def fstab_append(self, line: str) -> None:
        with Path(FSTAB_PATH).open("a", encoding="utf-8") as handle:
            handle.write(f"\n{line}\n")


@dataclass(frozen=True)
class HostSwapSummary:
    """One pass of the swap lane, reportable verbatim in the flow summary."""

    outcome: str  # converged | noop | disabled | planned | skipped | failed
    target_gb: int
    percent: int
    max_gb: int
    swap_total_mb: int
    actions: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "target_gb": self.target_gb,
            "percent": self.percent,
            "max_gb": self.max_gb,
            "swap_total_mb": self.swap_total_mb,
            "actions": list(self.actions),
            "notes": list(self.notes),
        }


def swap_target_gb(*, memory_gb: int, percent: int, max_gb: int) -> int:
    """The insurance size: percent-of-RAM floored to whole GB, never under 1.

    A non-positive percent disables the lane entirely; the caller maps 0 to
    outcome=disabled.
    """
    if percent <= 0 or memory_gb <= 0:
        return 0
    return max(1, min(max_gb, memory_gb * percent // 100))


def converge_host_swap(
    *,
    raw_env: RawEnvInput,
    host_facts: HostFacts,
    dry_run: bool,
    backend: HostSwapBackend | None = None,
) -> HostSwapSummary:
    """Converge /swapfile toward the declared percentage of RAM (grow-only).

    Reads HOST_SWAP_PERCENT (default 50; 0 disables) and HOST_SWAP_MAX_GB
    (default 16). Mock-mode runs, non-Ubuntu hosts, and non-root passes skip:
    the lane is Ubuntu-host doctrine, and a mocked pass must not touch the
    laptop it runs on. Privilege or command failures land as a loud outcome,
    never a raised error — insurance does not sink the ship it protects.

    Host facts are read defensively (getattr): integration tests hand in
    stand-in fact objects, and a lane that mutates the machine may not be the
    thing that trips over their missing legs.
    """
    percent = _env_int(raw_env.values, "HOST_SWAP_PERCENT", DEFAULT_SWAP_PERCENT)
    max_gb = _env_int(raw_env.values, "HOST_SWAP_MAX_GB", DEFAULT_SWAP_MAX_GB)
    memory_gb = int(getattr(host_facts, "memory_gb", 0) or 0)
    distribution_id = str(getattr(host_facts, "distribution_id", "") or "")
    target = swap_target_gb(memory_gb=memory_gb, percent=percent, max_gb=max_gb)

    def report(
        outcome: str,
        *,
        actions: tuple[str, ...] = (),
        notes: tuple[str, ...] = (),
        swap_total_mb: int = 0,
    ) -> HostSwapSummary:
        return HostSwapSummary(
            outcome=outcome,
            target_gb=target,
            percent=percent,
            max_gb=max_gb,
            swap_total_mb=swap_total_mb,
            actions=actions,
            notes=notes,
        )

    if percent <= 0:
        return report("disabled", notes=("HOST_SWAP_PERCENT=0: swap lane disabled.",))
    if raw_env.values.get("DOKPLOY_MOCK_API_MODE", "").lower() in {"1", "true", "yes", "on"}:
        return report(
            "skipped",
            notes=("Mock API mode: the swap lane does not touch the host it runs on.",),
        )
    if distribution_id != "ubuntu":
        return report(
            "skipped",
            notes=(
                "Swap convergence is Ubuntu-host doctrine; this host reports "
                f"'{distribution_id or 'unknown'}'.",
            ),
        )
    if memory_gb <= 0:
        return report(
            "skipped",
            notes=("No memory fact on this host: the swap lane declines to guess a size.",),
        )
    if os.geteuid() != 0:
        return report(
            "skipped",
            notes=(
                "Swap convergence needs root (fallocate/mkswap/swapon); rerun as "
                "root or sudo to take out the insurance.",
            ),
        )

    backend = backend or SubprocessHostSwapBackend()
    existing_mb = backend.swap_total_mb()
    if existing_mb >= target * 1024:
        return report("noop", swap_total_mb=existing_mb)
    if dry_run:
        return report("planned", swap_total_mb=existing_mb)

    actions: list[str] = []
    try:
        if backend.swapfile_active():
            backend.run(("swapoff", SWAP_FILE_PATH))
            actions.append("swapoff /swapfile")
        # fallocate is the fast path; dd is the portable fallback (some
        # filesystems refuse fallocate for the files swap later cares about).
        try:
            backend.run(("fallocate", "-l", f"{target}G", SWAP_FILE_PATH))
            actions.append(f"fallocate -l {target}G /swapfile")
        except StateValidationError:
            backend.run(("truncate", "-s", "0", SWAP_FILE_PATH))
            backend.run(
                ("dd", "if=/dev/zero", f"of={SWAP_FILE_PATH}", "bs=1M", f"count={target * 1024}")
            )
            actions.append(f"dd -> /swapfile ({target} GiB)")
        backend.run(("chmod", "600", SWAP_FILE_PATH))
        actions.append("chmod 600 /swapfile")
        backend.run(("mkswap", SWAP_FILE_PATH))
        actions.append("mkswap /swapfile")
        backend.run(("swapon", SWAP_FILE_PATH))
        actions.append("swapon /swapfile")
        if not backend.fstab_has_entry(FSTAB_SWAP_LINE):
            backend.fstab_append(FSTAB_SWAP_LINE)
            actions.append("fstab entry appended")
    except StateValidationError as error:
        return report(
            "failed",
            actions=tuple(actions),
            swap_total_mb=backend.swap_total_mb(),
            notes=(f"{error}. The pass continues without the resize; the next pass retries.",),
        )
    return report(
        "converged",
        actions=tuple(actions),
        swap_total_mb=backend.swap_total_mb(),
    )


def _read_proc_swaps_lines() -> list[str]:
    try:
        lines = Path(PROC_SWAPS_PATH).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return lines[1:]  # the header row


def _env_int(values: dict[str, str], key: str, default: int) -> int:
    raw = values.get(key)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as error:
        raise StateValidationError(f"Invalid integer value for '{key}': {raw!r}.") from error
