"""The ``web`` verb: serve the installer, optionally through cf-pin (ADR 0039).

Local mode answers on loopback. ``--publish`` reuses the whole ADR 0038
gateway machinery — the checksum-pinned vendored ``cf-pin up`` process, the
one-time-PIN gate, the quick-tunnel caveats — pointed at the installer page
instead of the claim hub, so the same operator story works from any browser:
open the link, pass the PIN from the allowlisted mailbox, install.

ADR 0040 adds the Codespaces lane: ``--bind 0.0.0.0`` plus the preview-Host
allowlist derived from ``CODESPACE_NAME`` make the port-forwarded private
preview URL (``https://{codespace}-{port}.app.github.dev``) a first-class
entry — GitHub login is the gate there, so no PIN and no tunnel. When the
codespace's own ``GITHUB_TOKEN`` can name an email, the PIN/alert recipient
prefills from it (best effort: a repo-scoped token says nothing, quietly).

The page mutates only the in-process plan; the env file lands on Save, and
verbs run here, on the operator's machine, exactly where ``dokploy-wizard tui``
would have run them.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import threading
import urllib.request
from collections.abc import Callable, Mapping, Sequence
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


def github_account_emails(token: str) -> list[Mapping[str, object]]:
    """``GET /user/emails`` — the prefill source (raises on any refusal).

    A codespace's default GITHUB_TOKEN is repo-scoped and 403s here; the
    caller treats that as "no suggestion", never as an error worth a trace.
    """
    request = urllib.request.Request(  # noqa: S310 - fixed https host
        "https://api.github.com/user/emails",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "dokploy-wizard",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        payload = json.load(response)
    if not isinstance(payload, list):
        raise ValueError("unexpected /user/emails shape")
    return [item for item in payload if isinstance(item, dict)]


def _prefill_email_from_github(
    plan: InstallPlan,
    env: Mapping[str, str],
    say: Callable[[str], None],
    *,
    fetch: Callable[[str], list[Mapping[str, object]]] = github_account_emails,
) -> None:
    """Suggest the PIN/alert mailbox when the codespace can name it (ADR 0040)."""
    token = env.get("GITHUB_TOKEN", "")
    if not (env.get("CODESPACE_NAME") and token):
        return
    if plan.extra.get("CLAIM_GATEWAY_EMAIL") or plan.extra.get("WIZARD_ALERT_EMAIL"):
        return  # a configured mailbox beats a suggestion
    try:
        rows = fetch(token)
    except Exception:  # noqa: BLE001 - a missing suggestion is never fatal
        say("note: GitHub gave this codespace no email to prefill (token scope) — "
            "type the PIN recipient if you publish")
        return
    verified = [row for row in rows if row.get("verified")]
    pick = next((row for row in verified if row.get("primary")), verified[0] if verified else None)
    email = str(pick.get("email", "")) if pick else ""
    if not email:
        return
    plan.extra.setdefault("CLAIM_GATEWAY_EMAIL", email)
    plan.extra.setdefault("WIZARD_ALERT_EMAIL", email)
    say(f"prefilled the PIN/alert mailbox from GitHub: {email}")


def run_web_installer(
    *,
    env_file: Path | None,
    port: int = 0,
    publish_link: bool = False,
    emails: Sequence[str] = (),
    tunnel_host: str | None = None,
    bind: str = "127.0.0.1",
    allow_hosts: Sequence[str] = (),
    environment: Mapping[str, str] | None = None,  # test seam for CODESPACE_* env
    github_fetch: Callable[[str], list[Mapping[str, object]]] = github_account_emails,
    publish_fn: Callable[..., PublishedTunnel] = publish,
    probe_fn: Callable[[str], bool | None] = probe_gate,
    say: Callable[[str], None] = _flush_print,
    wait: Callable[[float], None] | None = None,  # test seam for the keep-alive wait
    on_ready: Callable[[WebInstallerServer], None] | None = None,  # test seam
) -> int:
    env = os.environ if environment is None else environment
    plan = build_plan(env_file)
    _prefill_email_from_github(plan, env, say, fetch=github_fetch)
    codespace_name = env.get("CODESPACE_NAME", "")
    server = WebInstallerServer(
        plan,
        host=bind,
        port=port,
        allow_hosts=allow_hosts,
        codespace_name=codespace_name,
    )
    resolved_emails: tuple[str, ...] = ()
    if publish_link:
        problems = list(verify_vendor_manifest())
        if problems:
            raise WebInstallerError("; ".join(problems))
        values = dict(parse_env_file(env_file).values) if env_file and env_file.exists() else {}
        for key in ("CLAIM_GATEWAY_EMAIL", "WIZARD_ALERT_EMAIL"):
            # a codespace GitHub prefill counts as an answer for the gate
            if not values.get(key) and plan.extra.get(key):
                values[key] = plan.extra[key]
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
        elif codespace_name:
            # the ADR 0040 lane: the private preview port IS the door — GitHub
            # login authenticates it, so no PIN, no tunnel, no #1752 bounce
            say(f"web installer on {server.url}")
            # GitHub routes codespace ports on the plain github.dev parent
            # today (measured 12-17); the legacy hosts stay for older boxes
            say(
                f"codespace preview: https://{codespace_name}-{port}.github.dev/ "
                "(your GitHub login is the gate)"
            )
            say("waiting at the install page — Ctrl-C stops the server")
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
