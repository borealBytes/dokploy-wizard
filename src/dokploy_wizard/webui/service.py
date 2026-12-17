"""The ``web`` verb: serve the installer, optionally through cf-pin (ADR 0039).

Local mode answers on loopback. ``--publish`` reuses the whole ADR 0038
gateway machinery — the checksum-pinned vendored ``cf-pin up`` process, the
one-time-PIN gate, the quick-tunnel caveats — pointed at the installer page
instead of the claim hub, so the same operator story works from any browser:
open the link, pass the PIN from the allowlisted mailbox, install.

The page mutates only the in-process plan; the env file lands on Save, and
verbs run here, on the operator's machine, exactly where ``dokploy-wizard tui``
would have run them.
"""

from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Callable, Sequence
from pathlib import Path

from dokploy_wizard.claim_gateway.cfpin import (
    CfPinError,
    PublishedTunnel,
    probe_gate,
    publish,
)
from dokploy_wizard.claim_gateway.service import resolve_emails
from dokploy_wizard.claim_gateway.vendored import tooling_notes, verify_vendor_manifest
from dokploy_wizard.state.env import parse_env_file
from dokploy_wizard.tui.plan import InstallPlan
from dokploy_wizard.webui.server import WebInstallerServer


class WebInstallerError(RuntimeError):
    """A named refusal before the page is up."""


def build_plan(env_file: Path | None) -> InstallPlan:
    """Hydrate from the operator's env file when one exists; start fresh otherwise."""
    if env_file is None:
        return InstallPlan()
    if env_file.exists():
        return InstallPlan.from_env_file(env_file)
    return InstallPlan(env_path=env_file)


def preflight_problems(env_file: Path | None, emails: Sequence[str]) -> tuple[str, ...]:
    """Everything ``--check`` reports, no socket, no process."""
    problems = list(verify_vendor_manifest())
    values = dict(parse_env_file(env_file).values) if env_file and env_file.exists() else {}
    if not resolve_emails(emails, values):
        problems.append(
            "no gate addresses: pass --email or set CLAIM_GATEWAY_EMAIL "
            "(WIZARD_ALERT_EMAIL works too) — only --publish needs them"
        )
    return tuple(problems)


def _flush_print(text: str) -> None:
    print(text, flush=True)  # the link banner must reach the terminal before the wait


def run_web_installer(
    *,
    env_file: Path | None,
    port: int = 0,
    publish_link: bool = False,
    emails: Sequence[str] = (),
    tunnel_host: str | None = None,
    publish_fn: Callable[..., PublishedTunnel] = publish,
    probe_fn: Callable[[str], bool | None] = probe_gate,
    say: Callable[[str], None] = _flush_print,
    wait: Callable[[float], None] | None = None,  # test seam for the keep-alive wait
    on_ready: Callable[[WebInstallerServer], None] | None = None,  # test seam
) -> int:
    plan = build_plan(env_file)
    server = WebInstallerServer(plan, port=port)
    resolved_emails: tuple[str, ...] = ()
    if publish_link:
        problems = list(verify_vendor_manifest())
        if problems:
            raise WebInstallerError("; ".join(problems))
        values = dict(parse_env_file(env_file).values) if env_file and env_file.exists() else {}
        resolved_emails = resolve_emails(emails, values)
        if not resolved_emails:
            raise WebInstallerError(
                "no gate addresses: pass --email or set CLAIM_GATEWAY_EMAIL "
                "(WIZARD_ALERT_EMAIL works too)"
            )
        for note in tooling_notes():
            say(f"preflight note: {note}")

    port = server.start()
    tunnel: PublishedTunnel | None = None
    stop_wait = threading.Event()
    prior = signal.getsignal(signal.SIGTERM)

    def _on_term(signum: int, frame: object) -> None:
        del signum, frame
        stop_wait.set()

    try:
        signal.signal(signal.SIGTERM, _on_term)
    except ValueError:
        prior = signal.SIG_DFL  # not the main thread: leave defaults alone
    try:
        if publish_link:
            say(f"publishing installer http://127.0.0.1:{port} through cf-pin …")
            tunnel = publish_fn(f"http://127.0.0.1:{port}", resolved_emails, host=tunnel_host)
            server.public_host = tunnel.host
            gated = probe_fn(tunnel.base_url)
            if gated is False:
                raise CfPinError(
                    "the gate did not answer at "
                    f"{tunnel.base_url} (200 straight from origin: unprotected)"
                )
            say("")
            say("=" * 64)
            say(f"  installer: {tunnel.base_url}/")
            say(f"  gate: one-time PIN to {', '.join(resolved_emails)} (single use, 10 min)")
            say("=" * 64)
            if gated is None:
                say(
                    "note: the fresh quick hostname does not resolve at the edge yet "
                    "(measured up to ~10 minutes) — the connector is up, retry shortly"
                )
            say("the link dies with this process; quick-tunnel URLs change on every republish")
            say("waiting at the install page — Ctrl-C stops the tunnel …")
        else:
            say(f"web installer on {server.url}")
            say("Ctrl-C stops the server; the env file is written on Save only")
        if on_ready is not None:
            on_ready(server)
        if wait is not None:
            wait(0.2)
        else:
            stop_wait.wait()
        return 0
    except KeyboardInterrupt:
        say("stopping …")
        return 0
    finally:
        if prior not in (None, signal.SIG_DFL):
            with contextlib.suppress(ValueError):
                signal.signal(signal.SIGTERM, prior)
        server.stop()
        if tunnel is not None:
            tunnel.stop()
