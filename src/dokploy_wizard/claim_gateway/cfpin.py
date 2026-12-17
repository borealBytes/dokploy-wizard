"""Lifecycle wrapper around the vendored cf-pin CLI (ADR 0038).

The script's ``up`` is a foreground process that owns the tunnel: it prints
the public URL once between banner rules and dies with its own process. This
module keeps the reader thread draining (a full stdout pipe would freeze
cf-pin), lifts the URL out of the stream with the same regex cf-pin itself
uses internally, and stops the tunnel on purpose so "the link is gone" is a
lane fact and not an accident.

Measured behaviour baked in here (upstream commit in ``vendor/cf-pin/PIN.json``):

* quick mode runs ``cloudflared tunnel --url <origin> --allowed-mail <e>`` and
  prints exactly one ``https://<random>.trycloudflare.com`` line;
* a failed quick start (the Cloudflare 429 that fires after several tunnels a
  minute) exits WITHOUT a URL line — surfaced as ``CfPinError`` with the tail;
* named mode (``--host``) ends in ``os.execv(cloudflared …)``, so the pid we
  spawned becomes the connector itself — terminate() still owns it;
* the gate answers non-browser clients with a 30x to ``*.cloudflareaccess.com``
  (or a 403/429 bot-check), which is what ``probe_gate`` checks — a 200 means
  the gate is MISSING, the one finding that must never ship.

The one trap measured the same day the lane first ran live: **killing cf-pin
does not kill the tunnel.** Quick mode spawns cloudflared as a child with no
signal cascade, so a lone SIGTERM to the parent orphans the connector — the
URL stays live and serves 502s over a dead hub (caught within minutes: an
interrupted first pass left its cloudflared running while the lane had
already exited). The fix is process-group ownership: cf-pin is spawned as a
session leader and ``stop()`` SIGTERMs the whole group, so "the link dies
with the lane" is enforced, not hoped for.

**First-run edge notes (measured during the live proof the same day).**
A fresh quick-tunnel hostname can stay NXDOMAIN at the Cloudflare edge for
**up to ten minutes** after `cf-pin up` printed the URL — the connector is
registered and the origin is answering while the DNS entry has not appeared
yet. The lane does not treat this as failure (the human retries the link a
moment later); anyone scripting the gate probe must poll, not assume. And
the process-group rule cuts both ways: a supervisor that SIGTERMs the lane's
whole group takes cloudflared with it — the link is gone even though no
`CfPinError` was ever printed.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from dokploy_wizard.claim_gateway.vendored import cfpin_command, shlex_join

QUICK_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_TAIL_LINES = 30


class CfPinError(RuntimeError):
    """A named refusal with the cf-pin output tail attached (no secrets ride)."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


@dataclass
class PublishedTunnel:
    """Handle to a live ``cf-pin up`` process."""

    base_url: str
    named: bool
    command: str
    _proc: subprocess.Popen[str]
    _lines: deque[str] = field(default_factory=lambda: deque(maxlen=120))
    _reader: threading.Thread | None = None

    @property
    def host(self) -> str:
        return urlparse(self.base_url).netloc

    def alive(self) -> bool:
        return self._proc.poll() is None

    def output_tail(self) -> tuple[str, ...]:
        return tuple(self._lines)

    def stop(self) -> None:
        if self._proc.poll() is None:
            _terminate_tree(self._proc)
        if self._reader is not None:
            self._reader.join(timeout=2)


def _drain(proc: subprocess.Popen[str], url_event: threading.Event, lines: deque[str]) -> None:
    assert proc.stdout is not None
    for line in proc.stdout:
        lines.append(line.rstrip())
        if QUICK_URL_RE.search(line):
            url_event.set()
    url_event.set()  # stream closed: wake whoever is waiting


def publish(
    origin_url: str,
    emails: Sequence[str],
    *,
    host: str | None = None,
    timeout_s: float = 90.0,
    popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
) -> PublishedTunnel:
    """Run ``cf-pin up <origin_url> --email …`` and return once public.

    ``origin_url`` must be an ``http(s)`` URL cf-pin can proxy (the claim hub).
    Quick mode waits for the trycloudflare banner; named mode (``host``) uses
    the known hostname and waits for the connector to survive its first
    seconds. Either way a death before publication raises ``CfPinError`` with
    the captured output — including the 429 rate-limit hint.
    """
    if not emails:
        raise CfPinError("an empty allowlist locks everyone out — pass at least one --email")
    cmd = cfpin_command(["up", origin_url])
    for email in emails:
        cmd += ["--email", email]
    if host:
        cmd += ["--host", host]
    proc = popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,  # session leader: stop() reaps the cloudflared child too
    )
    url_event = threading.Event()
    lines: deque[str] = deque(maxlen=120)
    reader = threading.Thread(target=_drain, args=(proc, url_event, lines), daemon=True)
    reader.start()

    deadline = time.monotonic() + timeout_s
    if host:
        base_url = f"https://{host}"
        # Named mode ends in os.execv(cloudflared …): the spawn becomes the
        # connector, so "published" == "alive past the setup phase".
        grace_until = min(time.monotonic() + 5.0, deadline)
        while time.monotonic() < grace_until:
            if proc.poll() is not None or url_event.is_set():
                break
            time.sleep(0.5)
        if proc.poll() is not None or url_event.is_set():
            if proc.poll() is None:
                _stop_quietly(proc)
            tail = " ; ".join(tuple(lines)[-8:]) or "(no output)"
            raise CfPinError(
                f"cf-pin failed to attach the named tunnel for {host}: {tail} —"
                " named mode needs `cf-pin login` first (or a scoped token at"
                " ~/.config/cf-pin/api-token)"
            )
        return PublishedTunnel(base_url, True, shlex_join(cmd), proc, lines, reader)

    while time.monotonic() < deadline:
        if url_event.wait(0.5):
            for line in lines:
                match = QUICK_URL_RE.search(line)
                if match:
                    return PublishedTunnel(
                        match.group(0), False, shlex_join(cmd), proc, lines, reader
                    )
            break
        if proc.poll() is not None:
            break
    _stop_quietly(proc)
    tail = " ; ".join(tuple(lines)[-8:]) or "(no output)"
    raise CfPinError(
        f"cf-pin produced no tunnel URL: {tail} — quick tunnels are rate-limited"
        " (429) after several per minute; wait 60-120s before retrying"
    )


def _terminate_tree(proc: subprocess.Popen[str]) -> None:
    """SIGTERM the spawn's whole process group, then SIGKILL if it lags.

    Quick mode cf-pin spawns cloudflared as a child and installs no cascade,
    so a parent-only terminate would leave the tunnel alive over a dead hub
    (measured 2026-12-17); ``publish`` spawns with ``start_new_session`` so
    the group exists to kill.
    """
    pid = getattr(proc, "pid", None)
    if pid is not None:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            proc.terminate()
    else:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if pid is not None:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
        else:
            proc.kill()


def _stop_quietly(proc: subprocess.Popen[str]) -> None:
    _terminate_tree(proc)


def probe_gate(url: str, timeout_s: float = 10.0) -> bool | None:
    """``True`` gated, ``False`` open (ungated — refuse the link), ``None`` unknown."""
    opener = build_opener(_NoRedirect)
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; dokploy-wizard)"})
    try:
        with opener.open(request, timeout=timeout_s) as response:
            code, location = response.status, response.headers.get("location", "")
    except HTTPError as error:
        code, location = error.code, error.headers.get("location", "")
    except OSError:
        return None
    if code in (301, 302, 303, 307) and "cloudflareaccess.com" in location:
        return True
    if code == 200:
        return False
    return None  # 403/429: the edge bot-checks non-browser clients
