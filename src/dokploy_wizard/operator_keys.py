"""Operator-only env keys (ADR 0037).

These credentials exist so the OPERATOR's machine can manage third-party
control planes; the box never needs them:

* the remote helper scrubs them from the env file it uploads, so they never
  touch the VPS filesystem at all,
* the CLI strips them from the state document (raw-input.json), so they
  never appear in state, collect artifacts, or logs,
* the lifecycle diff ignores them on both sides (``_OPS_LANE_ENV_KEYS``), so
  rotating a credential never folds a phase.

Not every vendor pair belongs here, and Contabo is the measured proof: its
snapshot timer runs ON the box (ADR 0034), so the ``CONTABO_API_*`` set must
ride the upload — the ``contabo-claim`` lane therefore verifies and pins
without scrubbing (ADR 0037 addendum). The list holds credentials the box
has no business seeing, nothing else.

Consumers: ``lifecycle.changes`` (plan gate), ``cli`` (state strip),
``remote`` (bundle scrub).
"""

from __future__ import annotations

# Tailscale OAuth client pair minted by the claim lane (or pasted by the
# operator). The secret carries the full ``tskey-client-...`` string because
# that exact string is what the token endpoint expects as client_secret
# (measured 2026-12-16: the trailing segment alone answers 401).
TAILSCALE_OAUTH_ENV_KEYS: tuple[str, ...] = (
    "TAILSCALE_OAUTH_CLIENT_ID",
    "TAILSCALE_OAUTH_CLIENT_SECRET",
)

# The mailbox the claim gateway's one-time PIN is sent to (ADR 0038). Not a
# credential, but same destination analysis: only the operator's machine ever
# reads it, and it is PII the bundle has no reason to carry.
CLAIM_GATEWAY_ENV_KEYS: tuple[str, ...] = ("CLAIM_GATEWAY_EMAIL",)

# Dedicated opencode-CLI keys (ADR 0040 correction, 12-18): the CLI on the
# operator's machine (codespace included) gets its OWN provider keys so a
# CLI-side leak or revocation never touches the stack's LiteLLM pair. The
# box runs LiteLLM, not opencode — the box has no business seeing these.
OPENCODE_CLI_ENV_KEYS: tuple[str, ...] = ("OPENCODE_GO_CLI_API_KEY", "OPENROUTER_CLI_API_KEY")

# Single scrub list for the box bundle. Keep sorted for stable receipts.
OPERATOR_ONLY_ENV_KEYS: frozenset[str] = frozenset(
    TAILSCALE_OAUTH_ENV_KEYS + CLAIM_GATEWAY_ENV_KEYS + OPENCODE_CLI_ENV_KEYS
)
