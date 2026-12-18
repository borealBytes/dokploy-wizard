"""Shared browser-profile discipline (ADR 0037; generalized by ADR 0041).

Every wizard-owned Chromium (the tailnet claim lane, the claim-gateway
browser doors) opens a DEDICATED persistent profile directory. Two rules
travel with it, both measured in the tailnet era:

* a profile held by a live browser must produce a NAMED refusal with the
  pid, the owner's argv[0], and the ``rm -f`` remedy — not a raw driver
  error (``launch_persistent_context`` otherwise answers "Opening in
  existing browser session" and dies cryptically);
* a stale lock or a recycled pid that never opened this profile is NOT a
  problem: Chromium steals stale locks, and liveness of an unrelated pid
  proves nothing.

The helpers live here so the claim gateway imports the discipline, not the
Tailscale module; each caller raises its own domain error via ``error_cls``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TypeVar

PROFILE_LOCK = "SingletonLock"

ErrorT = TypeVar("ErrorT", bound=Exception)


class BrowserProfileError(RuntimeError):
    """Default refusal when a caller brings no domain error class."""


def refuse_a_held_profile(
    profile_dir: Path, *, error_cls: type[Exception] = BrowserProfileError
) -> None:
    """Name the browser that owns the profile instead of failing cryptically."""
    holder = profile_holder(profile_dir)
    if holder is None:
        return
    pid, owner = holder
    msg = (
        f"the claim profile {profile_dir} is held by a running browser "
        f"(pid {pid}: {owner}); the lane would hand its window to that session. "
        f"Close that browser and rerun, or clear the lock by hand: "
        f"rm -f {profile_dir / PROFILE_LOCK}"
    )
    raise error_cls(msg)


def profile_holder(profile_dir: Path) -> tuple[int, str] | None:
    """(pid, description) for a live lock owner, or None when a lane may launch."""
    try:
        target = os.readlink(profile_dir / PROFILE_LOCK)
    except OSError:
        return None
    _, _, pid_text = target.rpartition("-")
    if not pid_text.isdigit():
        return None
    pid = int(pid_text)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None  # dead owner: the lock is stale and Chromium takes it over
    except PermissionError:
        return pid, "a process owned by another user"
    cmdline = process_cmdline(pid)
    if cmdline is None:
        return pid, "a live process"  # non-Linux: liveness is all that can be proven
    if str(profile_dir) not in cmdline:
        return None  # pid recycled by something that never opened this profile
    return pid, cmdline.split("\0", 1)[0] or "chromium"


def process_cmdline(pid: int) -> str | None:
    try:
        raw = (Path("/proc") / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    return raw.decode("utf-8", "replace").strip("\0") or None


def has_display() -> bool:
    """Whether a HEADED window would be seen (else the lane runs headless)."""
    platform = sys.platform
    if platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return platform in {"darwin", "win32"}
