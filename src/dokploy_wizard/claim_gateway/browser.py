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
)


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
    pass_selector: str = "#password"
    submit_selector: str = "button[type=submit]"
    code_selector: str = ""  # TOTP/2FA input, when the provider shows one
    # portals that land on a SHELL first (measured 12-18 at org.ngc.nvidia:
    # the "login url" renders Sign In / Sign Up links, the form is one click
    # deeper): the wait clicks the first of these when no field appears,
    # then keeps waiting. One click, then the ordinary ladder.
    advance_selectors: tuple[str, ...] = ()
    timeout_ms: int = 20_000


class ReplayBrowserApi(Protocol):
    """The seam a provider lane drives — faked in tests, ReplayBrowser live."""

    def logged_in(self) -> bool: ...
    def login(self, user: str, password: str, code: str = "") -> None: ...
    def goto(self, url: str) -> None: ...
    def page_text(self) -> str: ...
    def click(self, selector: str) -> None: ...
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
            "args": ["--disable-blink-features=AutomationControlled"],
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
        the launch ONCE, and a still-failing launch refuses with the driver's
        single decisive line, never the whole call log.
        """
        if not (_wants_browser_install(first) or _wants_deps(first)):
            raise BrowserLaneError(f"chromium would not start: {_driver_error(first)}") from first
        self._log("no chromium yet — installing the pinned browser (one-time, ~1 min)…")
        _install_chromium(self._log)
        try:
            return self._retry_launch(kwargs)
        except Exception as exc:
            if not _wants_deps(exc):
                raise BrowserLaneError(f"chromium would not start: {_driver_error(exc)}") from exc
        self._log("chromium needs system libraries — installing them (one-time)…")
        _install_deps(self._log)
        try:
            context = self._retry_launch(kwargs)
        except Exception as exc:
            raise BrowserLaneError(f"chromium would not start: {_driver_error(exc)}") from exc
        self._log("system libraries in place — chromium will remember this login")
        return context

    def _retry_launch(self, kwargs: dict[str, Any]) -> Any:
        from playwright.sync_api import sync_playwright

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
        self._page.fill(s.user_selector, user)
        if self._page.locator(s.pass_selector).count() == 0:
            # Email-first portals (measured 12-18 at Google and ngc): email
            # on page one, password one submit later — and Google RE-ASKS
            # the email on its own identifier page. So: submit, re-wait for
            # the password, and if the page wants the email again, give it
            # again (bounded). Only a page that still shows no password
            # after that is a magic-link flow — name it, and the profile
            # means the resubmit is link-only.
            for _ in range(3):
                try:
                    self._page.click(s.submit_selector, timeout=5000)
                except Exception:  # noqa: BLE001 — the re-check decides
                    pass
                try:
                    self._page.wait_for_selector(s.pass_selector, timeout=8000)
                    break
                except Exception:  # noqa: BLE001 — next round or refusal
                    if self._page.locator(s.user_selector).count():
                        self._page.fill(s.user_selector, user)
            else:
                raise BrowserLaneError(
                    "the sign-in page has no password field — it is a magic-link "
                    "flow: check the inbox for that address and resubmit with the "
                    "link pasted (the login session is remembered; page said: "
                    f"{self.describe_page()})"
                )
        self._page.fill(s.pass_selector, password)
        self._page.click(s.submit_selector)
        if s.code_selector and self._page.locator(s.code_selector).count() > 0:
            # a live 2FA screen: an answered code came with the form; nothing
            # we can invent here — name the remedy, keep the session profile
            if not code:
                raise BrowserLaneError(
                    "the provider asked for a 2FA code — resubmit with the six-digit "
                    "code filled in (the login session is remembered, so the next "
                    "attempt may not need the password dance again)"
                )
            self._page.fill(s.code_selector, code)
            self._page.click(s.submit_selector)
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
        """Wait for the username field — with one patience rule learned from
        the first Contabo drive: a bot-check interstitial is NOT a refusal,
        it is a page that usually resolves itself. While the challenge's own
        words are on screen, keep waiting (each extension small, hard cap at
        ~2x the timeout); only then name the wall with the page's words."""
        start = time.monotonic()
        advanced = False
        while True:
            try:
                self._page.wait_for_selector(s.user_selector, timeout=2000)
                return
            except Exception:  # noqa: BLE001 — the describe decides the branch
                pass
            elapsed = time.monotonic() - start
            desc = self.describe_page().lower()
            challenged = any(marker in desc for marker in _BOTCHECK_MARKERS)
            if challenged and elapsed < s.timeout_ms / 1000 + 45:
                continue
            if (
                not advanced
                and s.advance_selectors
                and elapsed < s.timeout_ms / 1000
                and click_any(self, s.advance_selectors)
            ):
                self._log("clicked the page's own sign-in link — waiting for the form…")
                advanced = True
                continue
            raise BrowserLaneError(
                f"the provider's sign-in page never showed a username field — it said: "
                f"{self.describe_page()}"
            )

    def goto(self, url: str) -> None:
        if not any(url.startswith(origin) for origin in self._script.origins):
            raise BrowserLaneError(f"refusing to navigate off the pinned origins: {url}")
        self._page.goto(url, wait_until="domcontentloaded")

    def page_text(self) -> str:
        return str(self._page.evaluate("() => document.body ? document.body.innerText : ''"))

    def click(self, selector: str) -> None:
        self._page.click(selector, timeout=self._script.timeout_ms)

    def fill(self, selector: str, value: str) -> None:
        self._page.fill(selector, value, timeout=self._script.timeout_ms)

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
    return "Executable doesn't exist" in text or "playwright install" in text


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


def click_any(browser: ReplayBrowserApi, selectors: tuple[str, ...]) -> bool:
    """First selector that matches gets clicked; none matching is not an error
    (the reveal/create affordances differ per account state — the harvest
    re-reads the page after and the failure message carries the truth)."""
    for selector in selectors:
        try:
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
