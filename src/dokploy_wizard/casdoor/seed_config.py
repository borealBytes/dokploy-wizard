# ruff: noqa: E501
"""Derive the Casdoor seed input from the wizard's desired state (ADR 0020, rung E).

One chokepoint, mirroring the LiteLLM config chokepoints: the seed lane never
invents hostnames or credentials of its own — everything here is read off the
resolved desired state and the env contract, so the same inputs always produce
the same seed and a reviewer can trace every URI back to its source.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from dokploy_wizard.casdoor.seed import (
    CasdoorSeedConfig,
    CasdoorSmtp,
    CasdoorSocial,
    CasdoorSurfaceClient,
)
from dokploy_wizard.dokploy.coder import parse_collaborator_passwords
from dokploy_wizard.identity import username_from_email
from dokploy_wizard.networking.planner import resolve_litellm_admin_hostname
from dokploy_wizard.state.store import load_casdoor_clients

if TYPE_CHECKING:
    from pathlib import Path

    from dokploy_wizard.state.models import DesiredState, RawEnvInput

# Callback URIs per surface. Coder's and Gitea's are documented upstream
# spellings; FileX's is the route the rung-F patch reads back, marked
# PENDING-VPS checklist 11 (the exact path is a FileX-side measurement).
_CALLBACKS: dict[str, str] = {
    # Coder's OIDC callback (docs v2.40, measured 2026-12-09): /api/v2 —
    # the older /api/v1 spelling is Coder's legacy alias; register the
    # current path, and the box pass proves it end to end.
    "coder": "/api/v2/users/oidc/callback",
    "gitea": "/user/oauth2/casdoor/callback",
    "filex": "/api/auth/oidc/callback",
    # LiteLLM's generic-OIDC callback is the fixed path /sso/callback
    # (docs-verified 2026-12-08, ADR 0018; PROXY_BASE_URL must match the
    # admin hostname for the exchange to complete).
    "litellm": "/sso/callback",
    # Synapse's canonical OIDC callback (the legacy /_synapse/oidc/callback
    # still answers, but current Syn derives and sends the client path —
    # and Casdoor's matcher is exact-URI first). Lives on the homeserver
    # hostname, which is also the issuer Syn reports.
    "matrix": "/_synapse/client/oidc/callback",
    # Headscale's callback — UNversioned since the feature shipped in 2021
    # (hscontrol/app.go route table, v0.13.0→v0.29.8), derived from
    # server_url alone. The roster's first "/oidc/2.4.0/callback" was our own
    # artifact; headscale answered it 404 while /oidc/callback answered 400
    # (the documented missing-code/state signature).
    "headscale": "/oidc/callback",
    # Moodle's fixed OAuth2 callback (OAuth2::callback_url, lib/oauthlib.php;
    # the plausible /auth/oauth2/callback.php 404s on every branch 3.4→5.3).
    # Moodle carries no compose env block — the pack lane writes the issuer
    # rows (dokploy/moodle.py); this row only mints the client pair.
    "moodle": "/admin/oauth2callback.php",
}


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def build_casdoor_seed_config(
    *, raw_env: RawEnvInput, desired_state: DesiredState, state_dir: Path | None = None
) -> CasdoorSeedConfig | None:
    """The seed input for this box, or None when casdoor is opted out."""

    casdoor = desired_state.shared_core.casdoor
    if casdoor is None:
        return None

    clients: list[CasdoorSurfaceClient] = []
    for surface in ("coder", "gitea", "filex", "matrix", "headscale", "moodle"):
        hostname = desired_state.hostnames.get(surface)
        if hostname is None:
            continue
        clients.append(
            CasdoorSurfaceClient(
                surface=surface,
                redirect_uris=(f"https://{hostname}{_CALLBACKS[surface]}",),
            )
        )
    # ADR 0020 operator directive: the front door owns EVERY public login
    # surface except Dokploy, so under CASDOOR_FRONT_DOOR the LiteLLM client
    # row is seeded unconditionally; LITELLM_SSO_ENABLED stays the door-off
    # opt-in for boxes that federate selectively.
    front_door = _truthy(raw_env.values.get("CASDOOR_FRONT_DOOR"))
    if (front_door or _truthy(raw_env.values.get("LITELLM_SSO_ENABLED"))) and (
        desired_state.shared_core.litellm is not None
    ):
        admin_hostname = resolve_litellm_admin_hostname(
            raw_env=raw_env, desired_state=desired_state
        )
        if admin_hostname is not None:
            clients.append(
                CasdoorSurfaceClient(
                    surface="litellm",
                    redirect_uris=(f"https://{admin_hostname}{_CALLBACKS['litellm']}",),
                )
            )

    admin_email = raw_env.values.get("DOKPLOY_ADMIN_EMAIL", "admin@example.com").strip()
    admin_password = raw_env.values.get("DOKPLOY_ADMIN_PASSWORD", "").strip()

    smtp = _build_smtp(raw_env)
    social = _build_social(raw_env)

    previous_fingerprint: str | None = None
    if state_dir is not None:
        document = load_casdoor_clients(state_dir)
        previous_fingerprint = document.cert_fingerprint if document is not None else None

    return CasdoorSeedConfig(
        organization=desired_state.stack_name,
        display_name=desired_state.root_domain,
        origin=f"https://{casdoor.hostname}",
        admin_email=admin_email,
        admin_login=username_from_email(admin_email) if admin_email else "admin",
        admin_password=admin_password,
        clients=tuple(clients),
        smtp=smtp,
        social=social,
        require_mfa=_truthy(raw_env.values.get("CASDOOR_REQUIRE_MFA")),
        front_door=_truthy(raw_env.values.get("CASDOOR_FRONT_DOOR")),
        collaborator_passwords=parse_collaborator_passwords(raw_env.values),
        previous_cert_fingerprint=previous_fingerprint,
    )


def _build_smtp(raw_env: RawEnvInput) -> CasdoorSmtp | None:
    host = (raw_env.values.get("CASDOOR_SMTP_HOST") or "").strip()
    username = (raw_env.values.get("CASDOOR_SMTP_USERNAME") or "").strip()
    password = (raw_env.values.get("CASDOOR_SMTP_PASSWORD") or "").strip()
    from_address = (raw_env.values.get("CASDOOR_SMTP_FROM_ADDRESS") or "").strip()
    # Host + from-address are the contract; credentials are OPTIONAL: the
    # default lane is the shared-core postfix relay on the internal overlay
    # (submission :587, no AUTH), box-proven 2026-12-14. A credentialed
    # provider (Cloudflare Email Sending et al.) remains one env pair away.
    if not (host and from_address):
        return None
    try:
        port = int((raw_env.values.get("CASDOOR_SMTP_PORT") or "587").strip())
    except ValueError:
        port = 587
    return CasdoorSmtp(
        host=host, port=port, username=username, password=password, from_address=from_address
    )


def _build_social(raw_env: RawEnvInput) -> tuple[CasdoorSocial, ...]:
    social: list[CasdoorSocial] = []
    for kind, prefix in (("Google", "CASDOOR_GOOGLE"), ("GitHub", "CASDOOR_GITHUB")):
        client_id = (raw_env.values.get(f"{prefix}_CLIENT_ID") or "").strip()
        client_secret = (raw_env.values.get(f"{prefix}_CLIENT_SECRET") or "").strip()
        if client_id and client_secret:
            social.append(CasdoorSocial(kind=kind, client_id=client_id, client_secret=client_secret))
    return tuple(social)
