"""Shared browser-profile discipline (ADR 0037; generalized 2026-12-18).

Every wizard-owned Chromium (the tailnet claim lane's console browser; the
parked kiosk's project browser) opens a DEDICATED persistent profile
directory. Two rules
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

import contextlib
import os
import sys
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TypeVar

_fcntl: object
try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows keeps the no-op lock
    _fcntl = None  # windows: the lane still runs, it just cannot serialize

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


def install_lock(timeout_s: float = 300.0) -> AbstractContextManager[object]:
    """Cross-PROCESS mutual exclusion around `playwright install chromium`
    and the FIRST launch of that binary.

    Measured 12-19 on the box (hypr-default-3): two browser lanes booted
    together, and whoever execs chromium while a sibling is still UNZIPPING
    it gets ``spawn ETXTBSY`` (text file busy — the binary is mid-write).
    The kiosk absorbed that on its retry loop; an on-demand lane must not
    REFUSE because a sibling was mid-download. Every browser lane in the
    project therefore takes this one lock around install+launch (the
    parked kiosk at ``.devcontainer/parked/hypr/desktop/kiosk.py``; the
    ADR 0041 doors used it until ADR 0043 rolled them back).

    flock rides process death (a crashed installer cannot wedge the lane),
    and a timeout yields ANYWAY, unlocked: the ETXTBSY retry vocabulary is
    the backstop, and a lock must never become the new outage.
    """
    flock = getattr(_fcntl, "flock", None)
    lock_ex = getattr(_fcntl, "LOCK_EX", 0)
    lock_nb = getattr(_fcntl, "LOCK_NB", 0)
    lock_un = getattr(_fcntl, "LOCK_UN", 0)
    lock_dir = Path.home() / ".dokploy-wizard"
    if flock is None:  # windows: no lock, keep the ETXTBSY backstop
        return contextlib.nullcontext(None)
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        handle = (lock_dir / "browser-install.lock").open("a+")
    except OSError:  # unwritable home: no lock, no outage
        return contextlib.nullcontext(None)

    import time

    deadline = time.monotonic() + timeout_s
    while True:
        try:
            flock(handle, lock_ex | lock_nb)
            break
        except OSError:
            if time.monotonic() >= deadline:
                break  # best effort: run unlocked rather than wedge the lane
            time.sleep(0.5)

    @contextlib.contextmanager
    def _held() -> Iterator[object]:
        try:
            yield handle
        finally:
            with contextlib.suppress(OSError):
                flock(handle, lock_un)
            with contextlib.suppress(OSError):
                handle.close()

    return _held()
