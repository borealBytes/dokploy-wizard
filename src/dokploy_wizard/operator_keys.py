"""Operator-only env keys (ADR 0037).

These credentials exist so the OPERATOR's machine can manage third-party
control planes (Tailscale today, Contabo next); the box never needs them:

* the remote helper scrubs them from the env file it uploads, so they never
  touch the VPS filesystem at all,
* the CLI strips them from the state document (raw-input.json), so they
  never appear in state, collect artifacts, or logs,
* the lifecycle diff ignores them on both sides (``_OPS_LANE_ENV_KEYS``), so
  rotating a credential never folds a phase.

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

# Single scrub list for the box bundle. Keep sorted for stable receipts.
OPERATOR_ONLY_ENV_KEYS: frozenset[str] = frozenset(TAILSCALE_OAUTH_ENV_KEYS)
