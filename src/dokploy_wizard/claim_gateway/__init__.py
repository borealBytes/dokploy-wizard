"""Claim gateway (ADR 0038): one PIN-gated tunnel, one path per provider.

The operator runs ``claim-gateway``, a local hub server is published through
the vendored, checksum-pinned cf-pin, and each wired provider gets its own
link under the same URL. The human completes the login step in their browser
(from anywhere, on any device); the wizard then drives the rest headlessly
with the captured credentials. Stdlib-only — the box wheel and the remote
bundle never import this lane (operator-side, like the tailnet claim).
"""

from dokploy_wizard.claim_gateway.cfpin import (
    CfPinError,
    PublishedTunnel,
    probe_gate,
    publish,
)
from dokploy_wizard.claim_gateway.hub import ClaimHub, ClaimOutcome, ProviderFlow
from dokploy_wizard.claim_gateway.service import (
    ClaimGatewayError,
    GatewayReceipt,
    run_claim_gateway,
)
from dokploy_wizard.claim_gateway.vendored import (
    cfpin_command,
    script_path,
    verify_vendor_manifest,
)

__all__ = [
    "ClaimGatewayError",
    "ClaimHub",
    "ClaimOutcome",
    "CfPinError",
    "GatewayReceipt",
    "ProviderFlow",
    "PublishedTunnel",
    "cfpin_command",
    "probe_gate",
    "publish",
    "run_claim_gateway",
    "script_path",
    "verify_vendor_manifest",
]
