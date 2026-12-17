"""The browser half of the claim lane (ADR 0037) — the ONLY place this
repository touches Playwright, imported lazily so the core wheel and the
box never need it (``pip install 'dokploy-wizard[claim]'`` +
``playwright install chromium``, operator-side only).

The session is a dedicated persistent Chromium profile under the wizard's
own state directory. The lane's contract with the user (and the ADR's
disclosure): the window starts at ``login.tailscale.com``, the user signs
in however they normally do, and every follow-up call is a fetch from
INSIDE that page against the pinned console origins (measured: the console
API rejects fetches without a browser-set ``Sec-Fetch-Site``, so a
``page.evaluate`` in-page call is not a detail but the requirement). The
profile keeps the session for later reruns, which makes every claim after
the first one silent (measured with a GitHub web session: zero clicks).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from dokploy_wizard.tailscale.claim import (
    CLIENT_DESCRIPTION,
    CONSOLE_DEVICE_PATH,
    CONSOLE_KEY_PATH,
    CONSOLE_KEYS_PATH,
    CONSOLE_SELF_PATH,
    PINNED_ORIGINS,
    TAILSCALE_LOGIN_BASE,
    StatusFn,
    TailscaleClaimError,
    TailscaleOAuth,
)

DEFAULT_PROFILE_DIR = Path.home() / ".dokploy-wizard" / "playwright-tailscale"
_LOGIN_PAGE = TAILSCALE_LOGIN_BASE + "/login?next_url=%2Fadmin%2Fsettings%2Fkeys"


class PlaywrightConsole:
    """ConsoleLane over a dedicated persistent browser profile."""

    def __init__(
        self,
        on_status: StatusFn,
        *,
        profile_dir: Path = DEFAULT_PROFILE_DIR,
        headless: bool | None = None,
    ) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as error:  # pragma: no cover - env-dependent
            raise TailscaleClaimError(
                "the claim flow needs the optional browser extra: "
                "uv sync --extra claim (or pip install 'dokploy-wizard[claim]') "
                "followed by `playwright install chromium`"
            ) from error
        if headless is None:
            headless = not _has_display()
        self._on_status = on_status
        profile_dir.mkdir(parents=True, exist_ok=True)
        profile_dir.chmod(0o700)
        _refuse_a_held_profile(profile_dir)
        self._playwright = sync_playwright().start()
        self._context = self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=headless,
        )
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        self._navigate(_LOGIN_PAGE)

    # -- ConsoleLane -----------------------------------------------------------

    def signed_in(self) -> bool:
        payload = self._fetch("GET", CONSOLE_SELF_PATH)
        return payload.get("status_code") == 200

    def create_client(self, *, scopes: Sequence[str], tags: Sequence[str]) -> TailscaleOAuth:
        payload = self._fetch(
            "POST",
            CONSOLE_KEYS_PATH,
            body={
                "keyType": "client",
                "description": CLIENT_DESCRIPTION,
                "scopes": list(scopes),
                "tags": list(tags),
            },
        )
        if payload.get("status_code") != 200:
            raise TailscaleClaimError(
                f"console mint refused ({payload.get('status_code')}): "
                f"{_error_text(payload)[:200]}"
            )
        data = (payload.get("body") or {}).get("data") or {}
        key = str(data.get("key") or "")
        client_id = str(data.get("id") or "")
        if not key.startswith("tskey-client-") or not client_id:
            raise TailscaleClaimError("console mint returned no client key")
        # measured contract: the token endpoint wants the FULL key string as
        # the client_secret; the id rides inside it for convenience anyway.
        return TailscaleOAuth(client_id=client_id, client_secret=key)

    def delete_client(self, client_id: str) -> None:
        self._fetch("DELETE", CONSOLE_KEY_PATH + client_id)

    def delete_device(self, device_id: str) -> bool:
        payload = self._fetch("DELETE", CONSOLE_DEVICE_PATH + device_id)
        return payload.get("status_code") == 200

    def close(self) -> None:
        try:
            self._context.close()
        finally:
            self._playwright.stop()

    # -- plumbing ----------------------------------------------------------------

    def _navigate(self, url: str) -> None:
        if not any(url.startswith(origin) for origin in PINNED_ORIGINS):
            raise TailscaleClaimError(f"refusing to navigate off the pinned origins: {url}")
        self._page.goto(url, wait_until="domcontentloaded")

    def _fetch(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        """One console-API call from inside the page context, with the one
        retry the Sec-Fetch quirk needs (measured: the first call after a
        fresh navigation can answer 400 without the header)."""
        for attempt in (0, 1):
            result = self._page.evaluate(
                _CONSOLE_FETCH_JS, {"method": method, "path": path, "body": body}
            )
            payload = result if isinstance(result, dict) else {}
            if _is_secfetch_quirk(payload) and attempt == 0:
                self._on_status("console warmed up — retrying the call…")
                continue
            return payload
        return {}


_CONSOLE_FETCH_JS = """async ({method, path, body}) => {
  const init = {method, credentials: 'include',
                headers: {accept: 'application/json, text/plain/*'}};
  if (body !== null && body !== undefined) {
    init.headers['content-type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const res = await fetch('https://login.tailscale.com' + path, init);
  const text = await res.text();
  let parsed = null;
  try { parsed = JSON.parse(text); } catch (e) { parsed = {message: text.slice(0, 200)}; }
  return {status_code: res.status, body: parsed};
}"""


def _is_secfetch_quirk(payload: dict[str, Any]) -> bool:
    return payload.get("status_code") == 400 and "Sec-Fetch-Site" in _error_text(payload)


def _error_text(payload: dict[str, Any]) -> str:
    body = payload.get("body") or {}
    if isinstance(body, dict):
        return str(body.get("error") or body.get("message") or body)
    return str(body)


_PROFILE_LOCK = "SingletonLock"


def _refuse_a_held_profile(profile_dir: Path) -> None:
    """Name the browser that owns the profile instead of failing cryptically.

    Measured (ADR 0037 addendum): while any other Chromium holds the profile
    directory — a leftover Playwright instance, or the operator's daily
    browser opened with ``--user-data-dir`` pointed at it —
    ``launch_persistent_context`` answers ``Opening in existing browser
    session`` and the lane dies on a raw driver error. The lock is Chromium's
    own ownership marker: a ``SingletonLock`` symlink whose target is
    ``<hostname>-<pid>``. A dead owner is no problem (Chromium steals a stale
    lock), and neither is a recycled pid that never opened this profile; a
    live one gets the operator a sentence with a pid and a remedy in it.
    """
    holder = _profile_holder(profile_dir)
    if holder is None:
        return
    pid, owner = holder
    msg = (
        f"the claim profile {profile_dir} is held by a running browser "
        f"(pid {pid}: {owner}); the lane would hand its window to that session. "
        f"Close that browser and rerun, or clear the lock by hand: "
        f"rm -f {profile_dir / _PROFILE_LOCK}"
    )
    raise TailscaleClaimError(msg)


def _profile_holder(profile_dir: Path) -> tuple[int, str] | None:
    """(pid, description) for a live lock owner, or None when the lane may launch."""
    try:
        target = os.readlink(profile_dir / _PROFILE_LOCK)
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
    cmdline = _process_cmdline(pid)
    if cmdline is None:
        return pid, "a live process"  # non-Linux: liveness is all that can be proven
    if str(profile_dir) not in cmdline:
        return None  # pid recycled by something that never opened this profile
    return pid, cmdline.split("\0", 1)[0] or "chromium"


def _process_cmdline(pid: int) -> str | None:
    try:
        raw = (Path("/proc") / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    return raw.decode("utf-8", "replace").strip("\0") or None


def _has_display() -> bool:
    platform = sys.platform
    if platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return platform in {"darwin", "win32"}


def make_session_factory(
    *,
    profile_dir: Path = DEFAULT_PROFILE_DIR,
    headless: bool | None = None,
) -> Callable[[StatusFn], PlaywrightConsole]:
    def factory(on_status: StatusFn) -> PlaywrightConsole:
        return PlaywrightConsole(on_status, profile_dir=profile_dir, headless=headless)

    return factory
