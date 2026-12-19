"""The headless sign-in door machinery for claim lanes (ADR 0041).

The operator doctrine this serves: a provider claim asks for a LOGIN, not
for credentials the human had to fetch from a website themselves. The door
drives a dedicated persistent Chromium (the discipline shared with the ADR
0037 tailnet lane — see ``dokploy_wizard.browser_profile``), fills the
provider's REAL login form with the values from our small form, and then
reads the credential out of the logged-in page or the provider's own
session-authenticated web API — so the human's half is "log in normally"
and every follow-up (client pair, API password, key mint) is ours.

The login ladder, in one paragraph: a provider-native handshake (OAuth
redirect, device consent) beats all of this whenever it exists; replay
comes next; a TOTP screen is answered from the form's optional code field;
a magic link is answered by pasting the link itself; a wall we cannot
drive (Google bot-gate, push prompt, captcha) is a NAMED refusal that says
exactly what happened, never a stack trace. Playwright is the same lazy
import as the tailnet lane: the core wheel and the box never touch it, and
a codespace that has no browser binary yet gets a self-installed one with
progress lines on the lane log (one Chromium download, once).

Every selector lives in a ``SessionScript`` — pure data. An unmeasured site
fails with page-context diagnostics (title, headings, button labels) so the
one-line selector fix is visible from the failure message alone (the ADR's
one-line-fix rule).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from dokploy_wizard import browser_profile

LogFn = Callable[[str], None]
_NOOP_LOG: LogFn = lambda _line: None  # noqa: E731

# Cloudflare-family interstitial vocabulary (measured 12-18 at my.contabo.com:
# title "Just a moment...", heading "Security check"). While these words are
# on screen the browser is WORKING, not failing — see _await_login_form.
_BOTCHECK_MARKERS = (
    "just a moment",
    "security check",
    "checking your browser",
    "verifying you are human",
    "attention required",
    # measured 12-18 local drive: after the challenge self-passes, Cloudflare
    # holds a "Verification successful. Waiting for <site> to respond" page
    # for seconds — the redirect is the success path, not a refusal
    "verification successful",
    "waiting for",
)


def _wall_hold_s() -> float:
    """Seconds the door HOLDS a bot-check wall open for a human tick
    (rung 4 of the ADR 0041 ladder). Default four minutes; the identity of
    the window is the kiosk's own noVNC tab (box-measured 12-19: Contabo at
    a cloud IP parks on the interactive checkbox — residential auto-passed)."""
    raw = os.environ.get("DW_DOOR_WALL_HOLD_S", "240")
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 240.0


def _novnc_hint() -> str:
    """Where the human finger goes, spelled as a URL when the codespace
    env tells us (empty otherwise — a laptop-driven door has no kiosk)."""
    name = os.environ.get("CODESPACE_NAME", "")
    if not name:
        return ""
    domain = os.environ.get("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev")
    return f" https://{name}-6080.{domain}/vnc.html"


class BrowserLaneError(RuntimeError):
    """A named refusal: the form shows it, the log never sees a secret."""


@dataclass(frozen=True)
class SessionScript:
    """What one provider's door knows about its site (selectors are DATA)."""

    slug: str
    origins: tuple[str, ...]  # the ONLY origins the lane may navigate
    login_url: str  # sign-in page (or the page that redirects to it)
    probe_url: str  # GET: 2xx == session lives (login redirect == it does not)
    user_selector: str = "#username"
    # per-attempt selector wait (measured 12-18: Contabo's CF pass, and the
    # ngc SSO round-trip after it, both outlast 2s; the bot-check patience
    # in _await_login_form is the LOOP cap — each iteration must give the
    # page real time, capped per loop or a dead page would stall the door)
    wait_ms: int = 10_000
    pass_selector: str = "#password"
    submit_selector: str = "button[type=submit]"
    code_selector: str = ""  # TOTP/2FA input, when the provider shows one
    # portals that land on a SHELL first (measured 12-18 at org.ngc.nvidia:
    # the "login url" renders Sign In / Sign Up links, the form is one click
    # deeper): the wait clicks the first of these when no field appears,
    # then keeps waiting. One click, then the ordinary ladder.
    advance_selectors: tuple[str, ...] = ()
    # CONSENT/BANNER dismissals are not advances: the cookie wall (measured
    # twice at ngc) re-appears and eats the one advance click when it shares
    # the list (click_any returns on first match), so these are retried on
    # EVERY wait iteration and the advance list stays honest.
    dismiss_selectors: tuple[str, ...] = ()
    timeout_ms: int = 20_000


def _launch_args() -> list[str]:
    """Chromium launch args, seat-aware (ADR 0042).

    On the hybrid desktop the seat is Wayland and there is NO Xwayland
    (measured 12-18: it starts lazily and nothing triggered it — and the
    single-quoted config exec that was to mint DISPLAY died in Hyprland's
    own parser). Playwright's chromium speaks Wayland natively via ozone;
    the flag is added only when a Wayland display exists with no X
    fallback, so the X11 lanes and plain CI runs are untouched.
    """
    args = ["--disable-blink-features=AutomationControlled"]
    if os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY"):
        args.append("--ozone-platform=wayland")
    return args


class ReplayBrowserApi(Protocol):
    """The seam a provider lane drives — faked in tests, ReplayBrowser live."""

    def logged_in(self) -> bool: ...
    def login(self, user: str, password: str, code: str = "") -> None: ...
    def goto(self, url: str) -> None: ...
    def page_text(self) -> str: ...
    def click(self, selector: str, timeout_ms: int | None = None) -> None: ...
    def fill(self, selector: str, value: str) -> None: ...
    def fetch_json(
        self, method: str, url: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]: ...
    def describe_page(self) -> str: ...
    def close(self) -> None: ...


def default_profile_dir(slug: str) -> Path:
    """Persistent profiles live OUTSIDE the repo (and outside the 64 MB
    bundle cap): a codespace re-login is one form, and the portable bundle
    carries the env file that matters."""
    root = Path.home() / ".dokploy-wizard"
    return root / f"playwright-{slug}"


class ReplayBrowser:
    """One provider's dedicated persistent Chromium session (Playwright, lazy)."""

    def __init__(
        self,
        script: SessionScript,
        on_status: LogFn = _NOOP_LOG,
        *,
        profile_dir: Path | None = None,
        headless: bool | None = None,
    ) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as error:  # pragma: no cover - env-dependent
            raise BrowserLaneError(
                "the sign-in door needs the optional browser extra: "
                "uv sync --extra claim (or pip install 'dokploy-wizard[claim]')"
                " followed by `playwright install chromium`"
            ) from error
        if headless is None:
            headless = not browser_profile.has_display()
        self._script = script
        self._log = on_status
        profile = profile_dir or default_profile_dir(script.slug)
        profile.mkdir(parents=True, exist_ok=True)
        profile.chmod(0o700)
        browser_profile.refuse_a_held_profile(profile, error_cls=BrowserLaneError)
        # The one shared install lock (ADR 0042, drive 8): the kiosk and
        # sibling doors boot together, and launching chromium while a
        # sibling is mid-`playwright install` answers spawn ETXTBSY. The
        # lock covers install AND first launch, so the window is closed at
        # the root; the ETXTBSY vocabulary in _wants_browser_install is the
        # backstop for whoever ran without the lock.
        with browser_profile.install_lock():
            self._playwright = sync_playwright().start()
            kwargs: dict[str, Any] = {
                "user_data_dir": str(profile),
                "headless": headless,
                # measured 12-18 first drive: the headless-shell flavor of the
                # browser gets sat-challenged by Contabo's Cloudflare gate; the
                # native-headless full build plus the classic automation flag is
                # the lane that passes managed challenges (Playwright channel
                # "chromium" = --headless=new on the same installed binary)
                "channel": "chromium",
                "args": _launch_args(),
            }
            try:
                self._context = self._playwright.chromium.launch_persistent_context(**kwargs)
            except Exception as exc:
                self._playwright.stop()
                self._context = self._launch_after_repair(kwargs, exc)
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()

    def _launch_after_repair(self, kwargs: dict[str, Any], first: Exception) -> Any:
        """The two one-time repairs a fresh Codespace needs, then a named refusal.

        Measured 12-18 first drive: the binary self-install fixed itself but
        python:3.12 (Debian slim) has no chromium shared libs — launch died
        exitCode=127 naming libatk. So: no binary → install; no libs →
        install-deps (sudo -n where we are not root); either repair retries
        the launch, and a still-failing launch refuses with the driver's
        single decisive line, never the whole call log.

        Drive 8 (box hypr-default-3) added the third shape: ``spawn ETXTBSY``
        — a sibling (the kiosk) is UNZIPPING the same binary right now. The
        install lock around this whole path is the root fix; the retry loop
        below (settle grows 5 → 15 → 45 s) is the backstop for whoever got
        there first outside the lock. Same refusal as a one-off download
        race, so the doors never refuse on a sibling's success.
        """
        if not (_wants_browser_install(first) or _wants_deps(first)):
            raise BrowserLaneError(f"chromium would not start: {_driver_error(first)}") from first
        if "etxtbsy" in str(first).lower():
            self._log("a sibling is still installing the browser — waiting it out…")
        else:
            self._log("no chromium yet — installing the pinned browser (one-time, ~1 min)…")
        _install_chromium(self._log)
        settle = 5.0
        retry_exc: Exception = first
        for attempt in (1, 2, 3):
            try:
                return self._retry_launch(kwargs, settle_s=settle)
            except Exception as exc:
                retry_exc = exc
                if _wants_deps(exc):
                    break  # real repair below
                if not _wants_browser_install(exc) or attempt == 3:
                    raise BrowserLaneError(
                        f"chromium would not start: {_driver_error(exc)}"
                    ) from exc
                settle *= 3  # sibling still writing: wait longer next pass
        # the loop only falls through on a deps error (break); the guard is
        # defensive — reaching it with anything else is still a named refusal
        if not _wants_deps(retry_exc):
            raise BrowserLaneError(f"chromium would not start: {_driver_error(retry_exc)}")
        self._log("chromium needs system libraries — installing them (one-time)…")
        _install_deps(self._log)
        try:
            context = self._retry_launch(kwargs)
        except Exception as exc:
            raise BrowserLaneError(f"chromium would not start: {_driver_error(exc)}") from exc
        self._log("system libraries in place — chromium will remember this login")

    def _retry_launch(self, kwargs: dict[str, Any], *, settle_s: float = 0.0) -> Any:
        from playwright.sync_api import sync_playwright

        # the driver was stopped before the repair; restart it. A nonzero
        # settle is the ETXTBSY backstop: the binary may still be mid-write
        # by a sibling that got there outside the install lock.
        if settle_s:
            time.sleep(settle_s)
        self._playwright = sync_playwright().start()
        return self._playwright.chromium.launch_persistent_context(**kwargs)

    # -- ReplayBrowserApi ---------------------------------------------------------

    def logged_in(self) -> bool:
        try:
            status, _ = self.fetch_json("GET", self._script.probe_url)
        except Exception:
            return False
        return 200 <= status < 300

    def login(self, user: str, password: str, code: str = "") -> None:
        s = self._script
        self.goto(s.login_url)
        self._await_login_form(s)
        self.fill(s.user_selector, user)
        if not self._visible(s.pass_selector):
            # Email-first portals (measured 12-18 at Google and ngc): email
            # on page one, password one submit later — and Google RE-ASKS
            # the email on its own identifier page. So: submit, re-wait for
            # the password, and if the page wants the email again, give it
            # again (bounded). Only a page that still shows no password
            # after that is a magic-link flow — name it, and the profile
            # means the resubmit is link-only.
            for _ in range(3):
                try:
                    self.click(s.submit_selector, timeout_ms=5000)
                except Exception:  # noqa: BLE001 — the re-check decides
                    pass
                if self._first_match(s.pass_selector, 8000) is not None:
                    break
                if self._visible(s.user_selector):  # the page re-asks the email
                    self.fill(s.user_selector, user)
            else:
                raise BrowserLaneError(
                    "the sign-in page has no password field — it is a magic-link "
                    "flow: check the inbox for that address and resubmit with the "
                    "link pasted (the login session is remembered; page said: "
                    f"{self.describe_page()})"
                )
        self.fill(s.pass_selector, password)
        self.click(s.submit_selector)
        if s.code_selector and self._visible(s.code_selector):
            # a live 2FA screen: an answered code came with the form; nothing
            # we can invent here — name the remedy, keep the session profile
            if not code:
                raise BrowserLaneError(
                    "the provider asked for a 2FA code — resubmit with the six-digit "
                    "code filled in (the login session is remembered, so the next "
                    "attempt may not need the password dance again)"
                )
            self.fill(s.code_selector, code)
            self.click(s.submit_selector)
        self._page.wait_for_load_state("load", timeout=s.timeout_ms)
        deadline = s.timeout_ms / 1000
        waited = 0.0
        while not self.logged_in() and waited < deadline:
            time.sleep(0.5)
            waited += 0.5
        if not self.logged_in():
            raise BrowserLaneError(
                f"login did not land a session — the provider page says: {self.describe_page()}"
            )

    def _await_login_form(self, s: SessionScript) -> None:
        """Wait for the username field — with two patience rules learned from
        the drives: (1) a bot-check interstitial is NOT a refusal, it is a
        page that usually resolves itself (Contabo on residential did), so
        while the challenge's own words are on screen, keep waiting (each
        extension small, cap at ~2x the timeout); and (2) at a CLOUD egress
        the checkbox is interactive and resolves only under a finger — the
        ADR 0041 rung-4 promise is one human tick in noVNC, so the lane
        HOLDS the wall open for a window (DW_DOOR_WALL_HOLD_S, default
        four minutes) instead of refusing and closing the page the human
        was meant to click. Only after the hold expires is it a named
        refusal — with the noVNC pointer."""
        start = time.monotonic()
        advanced = False
        held = False
        while True:
            if self._first_match(s.user_selector, s.wait_ms) is not None:
                return
            if s.dismiss_selectors:
                # consent walls re-appear; every pass takes one (measured at
                # ngc: sharing the advance list let the banner eat the
                # click). SHORT per-selector budget: these are opportunistic,
                # and six absent selectors at the full 20 s actionability
                # timeout each starved the whole patience cap (measured 12-18
                # drive 5 — the banner never fell because the pass never
                # finished).
                click_any(self, s.dismiss_selectors, timeout_ms=5000)
            elapsed = time.monotonic() - start
            desc = self.describe_page().lower()
            challenged = any(marker in desc for marker in _BOTCHECK_MARKERS)
            # patience while challenged: 2x the timeout plus a minute — the
            # measured Contabo redirect tail ("Verification successful.
            # Waiting for … to respond") outlasted the old timeout+45 cap
            if challenged and elapsed < s.timeout_ms / 1000 * 2 + 60:
                continue
            if challenged and not held:
                # rung 4, box #5 measured: Contabo at a cloud IP parks on
                # the interactive checkbox; residential auto-passed. The
                # window is the hand-off — the tick happens on the visible
                # kiosk and cf_clearance lands in this very profile.
                held = True
                hold_until = start + s.timeout_ms / 1000 * 2 + 60 + _wall_hold_s()
                self._log(
                    "bot-check wall — if it wants a click, tick it in the "
                    f"noVNC desktop ({_novnc_hint() or 'tab 6080'}); holding the page open…"
                )
            if challenged and time.monotonic() < hold_until:
                continue
            # no elapsed gate on the advance itself (measured 12-18 drive 5:
            # a legitimate dismiss pass — nine optional selectors — outlasts
            # the timeout window and the one advance attempt would be lost);
            # the ONE-SHOT rule is `not advanced`, and the bot-check
            # patience below still caps the whole wait.
            if not advanced and s.advance_selectors and click_any(self, s.advance_selectors):
                self._log("clicked the page's own sign-in link — waiting for the form…")
                advanced = True
                continue
            if advanced and self._adopt_new_page():
                # measured 12-18 local drive: ngc's "Sign In / Sign Up" opens
                # the form in a NEW TAB; the old page sits on the landing
                # wall forever ("links: Organization, Catalog, Sign In /
                # Sign Up"), so the drive that never follows the popup can
                # only ever refuse. Adopt the newest page and keep waiting.
                self._log("the sign-in opened a new tab — following it")
                continue
            raise BrowserLaneError(
                f"the provider's sign-in page never showed a username field — it said: "
                f"{self.describe_page()}"
            )

    def _adopt_new_page(self) -> bool:
        """Switch to the newest tab if the browser opened one (returns
        whether it did). Later logins/POSTs ride this page's origin jar the
        same way; the context-wide storage is what the harvest reads."""
        pages = self._context.pages
        if len(pages) > 1 and pages[-1] is not self._page:
            cand = pages[-1]
            try:
                cand.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:  # noqa: BLE001 — best effort, then re-check
                pass
            self._page = cand
            return True
        return False

    def goto(self, url: str) -> None:
        if not any(url.startswith(origin) for origin in self._script.origins):
            raise BrowserLaneError(f"refusing to navigate off the pinned origins: {url}")
        self._page.goto(url, wait_until="domcontentloaded")

    def page_text(self) -> str:
        return str(self._page.evaluate("() => document.body ? document.body.innerText : ''"))

    def click(self, selector: str, timeout_ms: int | None = None) -> None:
        target = self._first_match(selector, timeout_ms or self._script.timeout_ms)
        if target is None:
            raise BrowserLaneError(
                f"click target never appeared: {selector} — {self.describe_page()}"
            )
        self._clear_inert(target)
        try:
            target.click(timeout=self._script.timeout_ms)
        except Exception as exc:
            raise BrowserLaneError(
                f"could not click {selector} — {_driver_error(exc)}; page: {self.describe_page()}"
            ) from exc

    def fill(self, selector: str, value: str) -> None:
        target = self._first_match(selector, self._script.timeout_ms)
        if target is None:
            raise BrowserLaneError(
                f"fill target never appeared: {selector} — {self.describe_page()}"
            )
        self._clear_inert(target)
        try:
            target.fill(value)
        except Exception as exc:
            # measured 12-19 at NVIDIA's SSO: the email field is VISIBLE but
            # `element is inert` — React hydration marks the subtree until
            # consent finishes, and Playwright's actionability retry burns
            # the whole timeout on it (60 silent rounds in the call log).
            # _clear_inert already tried once; whatever is left is named
            # here WITH the page's own words instead of a raw call log.
            raise BrowserLaneError(
                f"could not type into {selector} — {_driver_error(exc)}; "
                f"page: {self.describe_page()}"
            ) from exc

    def _clear_inert(self, target: Any) -> None:
        """Drop the HTML `inert` attribute blocking TARGET (it is inherited,
        so the nearest ANCESTOR carrying it is the one that matters)."""
        try:
            blocked = target.evaluate(
                "el => { const a = el.closest('[inert]');"
                " if (a) a.removeAttribute('inert'); return !!a; }"
            )
        except Exception:  # noqa: BLE001 — best effort; the action re-checks
            return
        if blocked:
            self._log("cleared an inert page region (mid-hydration form)")

    def _visible(self, selector: str) -> bool:
        """One frame-aware existence+visibility pass (no waiting)."""
        return self._first_match(selector, 0) is not None

    def _first_match(self, selector: str, timeout_ms: int) -> Any:
        """Playwright's page-level ops do NOT cross iframe boundaries — and
        NVIDIA's step-2 form is a cross-origin IFRAME (login.nvgs.nvidia.com,
        measured 12-18: main-frame email fills, everything after Continue is
        invisible to page.fill). This is the one selector resolver the lane
        uses: page first, then every child frame, polling until visible or
        the budget dies. Returns the Locator (first match) or None."""
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            for frame in self._page.frames:
                try:
                    loc = frame.locator(selector)
                    if loc.count() and loc.first.is_visible():
                        return loc.first
                except Exception:  # noqa: BLE001 — a frame mid-navigation
                    pass
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.25)

    def fetch_json(
        self, method: str, url: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        """One in-page fetch: the session cookies ride exactly as the
        provider's own front-end sends them (measured ADR 0037: some console
        APIs reject anything without browser-set Sec-Fetch headers — an
        in-page call is the requirement, not a nicety)."""
        if not any(url.startswith(origin) for origin in self._script.origins):
            raise BrowserLaneError(f"refusing a fetch off the pinned origins: {url}")
        result = self._page.evaluate(
            """async ({method, url, body}) => {
                 const init = {method, credentials: 'include',
                               headers: {accept: 'application/json, text/plain/*'}};
                 if (body !== null && body !== undefined) {
                   init.headers['content-type'] = 'application/json';
                   init.body = JSON.stringify(body);
                 }
                 const res = await fetch(url, init);
                 const text = await res.text();
                 let parsed = null;
                 try { parsed = JSON.parse(text); }
                 catch (e) { parsed = {message: text.slice(0, 200)}; }
                 return {status_code: res.status, body: parsed};
               }""",
            {"method": method, "url": url, "body": body},
        )
        payload = result if isinstance(result, dict) else {}
        status = int(payload.get("status_code") or 0)
        body_json = payload.get("body")
        return status, body_json if isinstance(body_json, dict) else {}

    def describe_page(self) -> str:
        """Failure-context one-liner: what the page SAYS (never a secret)."""
        try:
            return _describe(self._page)
        except Exception:  # noqa: BLE001 — diagnostics never mask the real error
            return "(page unreadable)"

    def close(self) -> None:
        try:
            self._context.close()
        finally:
            self._playwright.stop()


_FETCH_DESCRIBE_JS = """() => {
  const bits = [document.title || '(no title)'];
  const heads = [...document.querySelectorAll('h1,h2')].slice(0, 3).map(h => h.innerText.trim());
  if (heads.length) bits.push('headings: ' + heads.join(' / '));
  const btns = [...document.querySelectorAll('button, a.button, input[type=submit], a')].map(b =>
    (b.innerText || b.value || '').trim()).filter(t => t && t.length < 40).slice(0, 8);
  if (btns.length) bits.push('links/buttons: ' + btns.join(', '));
  return bits.join(' | ').slice(0, 300);
}"""


def _describe(page: Any) -> str:
    return str(page.evaluate(_FETCH_DESCRIBE_JS))


def _wants_browser_install(exc: Exception) -> bool:
    text = str(exc)
    low = text.lower()
    # ETXTBSY (drive 8, box hypr-default-3): the kiosk's one-time install
    # and the doors' launches are boot-time siblings sharing
    # ~/.cache/ms-playwright — launching mid-unzip is "text file busy", not
    # a refusal. The install lock closes the window; this vocabulary makes
    # the repair path (re-install + pause + retry) the handler for whoever
    # still lands in it.
    return (
        "Executable doesn't exist" in text
        or "playwright install" in low
        or "etxtbsy" in low
    )


def _wants_deps(exc: Exception) -> bool:
    text = str(exc)
    return "shared libraries" in text or "cannot open shared object" in text


def _driver_error(exc: Exception) -> str:
    """The driver's call log is pages; the refusal needs the ONE line that
    names the cause (measured 12-18: the banner drowned a one-lib verdict in
    a 4 kB argv dump)."""
    for line in str(exc).splitlines():
        stripped = line.strip()
        if "error while loading shared libraries" in stripped or "[err]" in stripped:
            return stripped.split("[err] ", 1)[-1][:300]
    return str(exc).splitlines()[0][:300] if str(exc) else repr(exc)


def _install_chromium(log: LogFn) -> None:
    proc = subprocess.run(  # noqa: S603 — this interpreter's own playwright module
        [sys.executable, "-m", "playwright", "install", "chromium"],
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or ["no output"]
        raise BrowserLaneError(f"the chromium self-install failed: {tail[0][:200]}")
    log("chromium installed — the profile will remember this login")


def _install_deps(log: LogFn) -> None:
    """apt-level chromium deps; needs root, and the Codespaces user has
    passwordless sudo — everywhere else the refusal says what to run."""
    cmd = [sys.executable, "-m", "playwright", "install-deps", "chromium"]
    if os.geteuid() != 0:
        cmd = ["sudo", "-n", *cmd]
    proc = subprocess.run(  # noqa: S603 — pinned above, this interpreter's module
        cmd, capture_output=True, text=True, check=False, timeout=900
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or ["no output"]
        raise BrowserLaneError(
            f"the chromium system-deps install failed: {tail[0][:200]} "
            "(remedy: run `playwright install-deps chromium` as root)"
        )
    log("system libraries installed")


def make_factory(
    script: SessionScript,
    *,
    profile_dir: Path | None = None,
    headless: bool | None = None,
    on_status: LogFn = _NOOP_LOG,
) -> Callable[[], ReplayBrowserApi]:
    """Bind one script into a zero-arg factory (the lanes' seam)."""

    def factory() -> ReplayBrowserApi:
        return ReplayBrowser(
            script, on_status, profile_dir=profile_dir, headless=headless
        )

    return factory


# -- door scripts shared by every provider registration ------------------------------


def ensure_signed_in(
    browser: ReplayBrowserApi,
    values: Mapping[str, object],
    log: LogFn,
    *,
    user_field: str = "login_user",
    pass_field: str = "login_password",
    code_field: str = "login_code",
    link_field: str = "login_link",
) -> None:
    """The ladder's login rung, identical on every door: pasted link first
    (magic-link providers), then the password form, then the remembered
    session — and a named refusal when none of the three applies."""
    user = str(values.get(user_field) or "").strip()
    password = str(values.get(pass_field) or "")
    code = str(values.get(code_field) or "").strip()
    link = str(values.get(link_field) or "").strip()
    if link:
        log("following the link from your login email…")
        browser.goto(link)
        if not browser.logged_in():
            raise BrowserLaneError(
                "the pasted link left no session (expired?) — submit again with the "
                "login fields instead"
            )
        return
    if user and password:
        log("signing in at the provider's own page…")
        browser.login(user, password, code)
        return
    if browser.logged_in():
        log("the browser profile still holds your session — no password this time")
        return
    raise BrowserLaneError(
        "fill the login (email + normal password), or paste the link from a login "
        "email — the profile has no session to ride"
    )


def click_any(
    browser: ReplayBrowserApi, selectors: tuple[str, ...], timeout_ms: int | None = None
) -> bool:
    """First selector that matches gets clicked; none matching is not an error
    (the reveal/create affordances differ per account state — the harvest
    re-reads the page after and the failure message carries the truth)."""
    for selector in selectors:
        try:
            if timeout_ms:
                browser.click(selector, timeout_ms)
            else:
                browser.click(selector)
            return True
        except Exception:  # noqa: BLE001 — try the next shape, the page decides
            continue
    return False


def harvest_key(
    browser: ReplayBrowserApi,
    *,
    keys_url: str,
    key_re: str,
    create_selectors: tuple[str, ...],
    reveal_selectors: tuple[str, ...],
    log: LogFn,
    what: str,
) -> str:
    """Open the keys page, reveal or create, and take the ONE plaintext key.

    Masked rows (`nvapi-abc…xyz` shapes) can't match a length-bearing regex —
    only a freshly minted or revealed key can, which is exactly the property
    that makes this safe on a page listing many keys. A page that yields
    nothing fails with its own words (title, headings, buttons), so the
    selector fix is a one-liner from the message alone (ADR 0041)."""
    browser.goto(keys_url)
    if reveal_selectors:
        click_any(browser, reveal_selectors)
    pattern = key_re
    found = re.search(pattern, browser.page_text())
    if found is None and create_selectors:
        log(f"no plaintext key on the page — asking {what}'s own button to make one…")
        click_any(browser, create_selectors)
        found = re.search(pattern, browser.page_text())
    if found is None:
        raise BrowserLaneError(
            f"the {what} keys page gave up no key — it said: {browser.describe_page()}"
        )
    return found.group(0)
