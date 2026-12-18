"""The claim-gateway lane: hub up, tunnel published, links handed over (ADR 0038).

One cf-pin process, one hub, N provider links. The lane blocks while the human
works the browser half (anywhere, any device — that is the point of the PIN
gate), then applies every provider's write-back proposal to the operator env
file in one atomic pass and tears the tunnel down: when this process exits the
link is gone, and the quick-tunnel URL will never come back (upstream rate
limit: wait 60-120s before re-publishing, measured in the 429 lane).
"""

from __future__ import annotations

import signal
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from dokploy_wizard.claim_gateway.cfpin import PublishedTunnel
from dokploy_wizard.claim_gateway.contabo import make_contabo_flow
from dokploy_wizard.claim_gateway.hub import ClaimHub, ClaimOutcome, ProviderFlow
from dokploy_wizard.claim_gateway.providers import (
    make_nvidia_flow,
    make_opencode_flow,
    make_openrouter_flow,
)
from dokploy_wizard.claim_gateway.vendored import tooling_notes, verify_vendor_manifest

CLAIM_GATEWAY_EMAIL_KEY = "CLAIM_GATEWAY_EMAIL"
# Same fallback the alert lane established (ADR 0034): a stack that already
# names an operator mailbox does not need a second address knob.
ALERT_EMAIL_FALLBACK_KEY = "WIZARD_ALERT_EMAIL"

PROVIDER_FACTORIES: dict[str, Callable[[Mapping[str, str]], ProviderFlow]] = {
    "contabo": lambda env: make_contabo_flow(env),
    # ADR 0038's "registrations, not architecture", landed by the ADR 0039
    # web pass: each proves the provider's own key endpoint before any write
    "openrouter": lambda env: make_openrouter_flow(env),
    "nvidia": lambda env: make_nvidia_flow(env),
    "opencode": lambda env: make_opencode_flow(env),
}
DEFAULT_PROVIDERS: tuple[str, ...] = ("contabo",)
# the slugs the in-process mounts (web overlay, TUI pop-up) register: all of
# them, because opening an overlay is an explicit operator action — unlike
# ``claim-gateway --check``, which must stay offline on DEFAULT_PROVIDERS
OVERLAY_PROVIDERS: tuple[str, ...] = ("contabo", "openrouter", "nvidia", "opencode")


class ClaimGatewayError(RuntimeError):
    """A named refusal before or during the wait."""


def resolve_emails(args_emails: Sequence[str], env_values: Mapping[str, str]) -> tuple[str, ...]:
    """``--email`` wins; then CLAIM_GATEWAY_EMAIL; then WIZARD_ALERT_EMAIL."""
    explicit = tuple(e.strip() for e in args_emails if e.strip())
    if explicit:
        return explicit
    for key in (CLAIM_GATEWAY_EMAIL_KEY, ALERT_EMAIL_FALLBACK_KEY):
        raw = (env_values.get(key) or "").strip()
        if raw:
            return tuple(part.strip() for part in raw.split(",") if part.strip())
    return ()


@dataclass(frozen=True)
class GatewayReceipt:
    base_url: str
    links: tuple[tuple[str, str], ...]  # (title, url)
    statuses: Mapping[str, str]
    receipts: tuple[str, ...]
    env_written: tuple[str, ...]
    notes: tuple[str, ...] = field(default_factory=tuple)

    def redacted_lines(self) -> tuple[str, ...]:
        lines = [f"claim gateway published at {self.base_url}"]
        for title, url in self.links:
            lines.append(f"  {title}: {url}")
        for line in self.receipts:
            lines.append(f"  {line}")
        for slug, status in sorted(self.statuses.items()):
            lines.append(f"  {slug}: {status}")
        if self.env_written:
            lines.append("  env written: " + ", ".join(self.env_written))
        for note in self.notes:
            lines.append(f"  note: {note}")
        return tuple(lines)


def build_flows(provider_slugs: Sequence[str], env_values: Mapping[str, str]) -> list[ProviderFlow]:
    slugs = list(dict.fromkeys(provider_slugs)) or list(DEFAULT_PROVIDERS)
    unknown = [slug for slug in slugs if slug not in PROVIDER_FACTORIES]
    if unknown:
        raise ClaimGatewayError(
            f"unknown provider(s): {', '.join(unknown)} — wired today: "
            + ", ".join(sorted(PROVIDER_FACTORIES))
        )
    return [PROVIDER_FACTORIES[slug](env_values) for slug in slugs]


def _flush_print(text: str) -> None:
    print(text, flush=True)  # the link banner must reach the terminal before the wait


def run_claim_gateway(
    *,
    env_path: Path | None,
    env_values: Mapping[str, str],
    emails: Sequence[str],
    providers: Sequence[str],
    host: str | None = None,
    timeout_minutes: float = 30.0,
    write_env: bool = True,
    publish_fn: Callable[..., PublishedTunnel] | None = None,
    say: Callable[[str], None] = _flush_print,
) -> GatewayReceipt:
    publish_fn = publish_fn or _publish_default
    flows = build_flows(providers, env_values)
    problems = verify_vendor_manifest()
    if problems:
        raise ClaimGatewayError("; ".join(problems))
    for problem in tooling_notes():
        say(f"preflight note: {problem}")

    hub = ClaimHub(
        tuple(flows),
        on_progress=lambda slug, line: _flush_print(f"  {slug}: {line}"),
    )
    port = hub.start()
    tunnel: PublishedTunnel | None = None
    # SIGTERM must reach the finally-block: python's default action dies
    # without running it and orphans the tunnel (measured — a supervisor
    # TERM that bypassed the handler left cloudflared serving 502s).
    prior = signal.getsignal(signal.SIGTERM)

    def _on_term(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _on_term)
    except ValueError:
        prior = signal.SIG_DFL  # not the main thread: leave defaults alone
    try:
        say(f"publishing claim hub http://127.0.0.1:{port} through cf-pin …")
        tunnel = publish_fn(f"http://127.0.0.1:{port}", emails, host=host)
        links = tuple(
            (flow.title, f"{tunnel.base_url}/{flow.slug}/")
            for flow in flows
        )
        say("")
        say("=" * 64)
        for title, url in links:
            say(f"  {title}\n    {url}")
        say(f"  gate: one-time PIN to {', '.join(emails)} (single use, 10 min)")
        say("=" * 64)
        say("waiting for the browser half — Ctrl-C stops the tunnel …")

        deadline = time.monotonic() + timeout_minutes * 60
        outcomes: dict[str, ClaimOutcome] = {}
        interrupted = False
        try:
            while True:
                pending = [flow for flow in flows if hub.statuses()[flow.slug] == "pending"]
                if not pending:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    say(f"timed out after {timeout_minutes:g} minutes with "
                        f"{len(pending)} lane(s) unanswered")
                    break
                flow = pending[0]
                if hub.wait(flow.slug, min(5.0, remaining)):
                    outcome = hub.outcome(flow.slug)
                    if outcome is not None:
                        outcomes[flow.slug] = outcome
                        for line in outcome.receipts:
                            say(f"[{flow.slug}] {line}")
                        if not outcome.ok and outcome.error:
                            say(
                                f"[{flow.slug}] refused: {outcome.error}"
                                " (the form stays open for a retry)"
                            )
        except KeyboardInterrupt:
            interrupted = True
            say("interrupted — closing the tunnel (already-received lanes are still applied)")

        statuses = hub.statuses()
        env_updates: dict[str, str] = {}
        for slug, outcome in outcomes.items():
            for key, value in outcome.env_updates.items():
                if key in env_updates and env_updates[key] != value:
                    raise ClaimGatewayError(
                        f"two provider lanes both wrote {key}; refusing to guess a winner"
                    )
                env_updates[key] = value
        written: tuple[str, ...] = ()
        if env_updates and write_env and env_path is not None:
            from dokploy_wizard.env_io import upsert_env_keys

            upsert_env_keys(env_path, env_updates)
            written = tuple(sorted(env_updates))
        notes = ["the link dies with this process; quick-tunnel URLs change on every republish"]
        if interrupted:
            notes.append("interrupted before every lane answered; pending lanes never opened")
        return GatewayReceipt(
            base_url=tunnel.base_url,
            links=links,
            statuses=statuses,
            receipts=tuple(
                f"[{slug}] {line}"
                for slug, outcome in outcomes.items()
                for line in outcome.receipts
            ),
            env_written=written,
            notes=tuple(notes),
        )
    finally:
        try:
            signal.signal(signal.SIGTERM, prior)
        except (ValueError, TypeError):
            pass
        if tunnel is not None:
            tunnel.stop()
        hub.stop()


def _publish_default(
    origin_url: str, emails: Sequence[str], *, host: str | None = None
) -> PublishedTunnel:
    from dokploy_wizard.claim_gateway import cfpin

    return cfpin.publish(origin_url, emails, host=host)
