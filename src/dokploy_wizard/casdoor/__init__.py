"""Shared-core Casdoor integration (ADR 0020).

``client`` speaks the REST contract of the pinned image, ``seed`` converges the
org/clients/providers idempotently, and ``seed_config`` derives the seed input
from the wizard's desired state so the lane never invents its own topology.
"""

from dokploy_wizard.casdoor.client import (
    BUILTIN_APP,
    BUILTIN_ORG,
    CasdoorClient,
    CasdoorError,
    CasdoorReadinessError,
    CasdoorResponseError,
)
from dokploy_wizard.casdoor.seed import (
    CasdoorApi,
    CasdoorClientCredentials,
    CasdoorSeedConfig,
    CasdoorSeedResult,
    CasdoorSmtp,
    CasdoorSocial,
    CasdoorSurfaceClient,
    derived_secret,
    seed_casdoor,
)
from dokploy_wizard.casdoor.seed_config import build_casdoor_seed_config

__all__ = [
    "BUILTIN_APP",
    "BUILTIN_ORG",
    "CasdoorApi",
    "CasdoorClient",
    "CasdoorClientCredentials",
    "CasdoorError",
    "CasdoorReadinessError",
    "CasdoorResponseError",
    "CasdoorSeedConfig",
    "CasdoorSeedResult",
    "CasdoorSocial",
    "CasdoorSmtp",
    "CasdoorSurfaceClient",
    "build_casdoor_seed_config",
    "derived_secret",
    "seed_casdoor",
]
