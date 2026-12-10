# ruff: noqa: E501
"""Idempotent get-or-create seeding for the shared-core Casdoor (ADR 0020, rung E).

The whole lane converges on rerun: first pass creates, second pass verifies and
touches nothing. Field spellings follow Casdoor's API as documented at the pin
(v4.35.0); every payload function is separated so the first-box pass can amend
one measured field without restructuring the flow. Where a field's exact
contract is not yet measured it carries a PENDING-VPS note pointing at its
checklist item — the lane refuses to guess silently.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

BUILTIN_ORG = "built-in"


class CasdoorApi(Protocol):
    """The subset of :class:`CasdoorClient` the seed lane drives."""

    def get_organization(self, name: str) -> dict[str, Any] | None: ...
    def update_organization(self, organization: Mapping[str, Any]) -> None: ...
    def add_organization(self, organization: Mapping[str, Any]) -> None: ...
    def get_user(self, organization: str, name: str) -> dict[str, Any] | None: ...
    def add_user(self, user: Mapping[str, Any]) -> None: ...
    def update_user(self, user: Mapping[str, Any]) -> None: ...
    def list_users(self, organization: str) -> tuple[dict[str, Any], ...]: ...
    def get_application(self, name: str) -> dict[str, Any] | None: ...
    def add_application(self, application: Mapping[str, Any]) -> None: ...
    def update_application(self, application: Mapping[str, Any]) -> None: ...
    def get_provider(self, owner: str, name: str) -> dict[str, Any] | None: ...
    def add_provider(self, provider: Mapping[str, Any]) -> None: ...
    def update_provider(self, provider: Mapping[str, Any]) -> None: ...
    def get_cert(self, owner: str, name: str = ...) -> dict[str, Any] | None: ...


class CasdoorRuntimeApi(CasdoorApi, Protocol):
    """:class:`CasdoorApi` plus the auth surface the shared-core lane drives."""

    def health(self) -> bool: ...

    def sign_in(self, *, organization: str, username: str, password: str) -> bool: ...


@dataclass(frozen=True)
class CasdoorSurfaceClient:
    """One OIDC client per human surface, with its measured callback URIs."""

    surface: str
    redirect_uris: tuple[str, ...]


@dataclass(frozen=True)
class CasdoorSmtp:
    host: str
    port: int
    username: str
    password: str
    from_address: str

    @property
    def host_port(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass(frozen=True)
class CasdoorSocial:
    """An upstream social provider (Google or GitHub), linked by verified email."""

    kind: str  # "Google" | "GitHub" (Casdoor's provider type spellings)
    client_id: str
    client_secret: str

    @property
    def provider_name(self) -> str:
        return f"oauth-{self.kind.lower()}"


@dataclass(frozen=True)
class CasdoorSeedConfig:
    organization: str
    display_name: str
    origin: str
    admin_email: str
    admin_login: str
    admin_password: str
    clients: Sequence[CasdoorSurfaceClient]
    smtp: CasdoorSmtp | None = None
    social: Sequence[CasdoorSocial] = ()
    require_mfa: bool = False
    # Silent carryover (ADR 0016): declared collaborator passwords seed the
    # people as casdoor users so the roster page is complete from hour zero.
    collaborator_passwords: Mapping[str, str] = field(default_factory=dict)
    previous_cert_fingerprint: str | None = None


@dataclass(frozen=True)
class CasdoorClientCredentials:
    surface: str
    app_name: str
    client_id: str
    client_secret: str
    redirect_uris: tuple[str, ...]


@dataclass(frozen=True)
class CasdoorSeedResult:
    outcome: str  # "applied" | "already_present"
    clients: tuple[CasdoorClientCredentials, ...]
    notes: tuple[str, ...]
    cert_fingerprint: str | None
    user_count: int


def derived_secret(ref: str) -> str:
    """Deterministic secret, same ladder as the shared-core generated secrets:
    stable across reseeds, unique per ref, no randomness in the document."""

    return "dw-" + hashlib.sha256(ref.encode("utf-8")).hexdigest()[:32]


def login_from_email(email: str) -> str:
    return email.split("@", 1)[0].strip().lower()


def desired_organization(config: CasdoorSeedConfig) -> dict[str, Any]:
    return {
        "name": config.organization,
        "displayName": config.display_name,
        "websiteUrl": config.origin,
        # S-5: self-signup stays OFF — accounts arrive through the wizard's
        # lanes, not the open door. Field spelling (enableSignup) is the
        # PENDING-VPS item at checklist 5: the console labels it "Sign up",
        # and if the API field differs this is the one-line fix.
        "enableSignup": False,
        # Admin-created accounts must carry verified emails (the verified-email
        # adoption doctrine at every surface).
        "enableVerifiedEmail": True,
        "passwordType": "bcrypt",
        "countryCodes": ["1"],
        "initScore": 2000,
    }


def desired_admin_user(config: CasdoorSeedConfig) -> dict[str, Any]:
    return _desired_person(
        organization=config.organization,
        login=config.admin_login,
        email=config.admin_email,
        password=config.admin_password,
        admin=True,
    )


def _desired_person(
    *, organization: str, login: str, email: str, password: str, admin: bool
) -> dict[str, Any]:
    return {
        "owner": organization,
        "name": login,
        "id": f"{organization}/{login}",
        "displayName": login,
        "email": email,
        "emailVerified": True,
        "type": "admin" if admin else "normal",
        "passwordType": "bcrypt",
        # Casdoor hashes a password it receives as plaintext when passwordType
        # is bcrypt (measured shape at checklist 6); an already-hashed value is
        # stored as-is, so reseeding never double-hashes.
        "password": password,
        "isAdmin": admin,
        "properties": {"managed-by": "dokploy-wizard"},
    }


def desired_application(
    client: CasdoorSurfaceClient,
    config: CasdoorSeedConfig,
    *,
    client_id: str,
    client_secret: str,
) -> dict[str, Any]:
    social_rows = [
        # The per-app provider rows are what renders the social buttons on the
        # sign-in page (rule "Last" = after password login, never replacing it).
        {"name": social.provider_name, "rule": "Last", "provider": social.provider_name}
        for social in config.social
    ]
    return {
        "name": f"app-{client.surface}",
        "organization": "admin",
        "displayName": f"{client.surface.title()} (dokploy-wizard)",
        "logo": "",
        "homepageUrl": config.origin,
        # PKCE + code flow only: the exact posture every consumer surface
        # (Coder, Gitea, FileX, LiteLLM) speaks natively.
        "clientID": client_id,
        "clientSecret": client_secret,
        "redirectUris": list(client.redirect_uris),
        "grantTypes": ["authorization_code", "refresh_token"],
        "responseTypes": ["code"],
        "tokenFormat": "JWT",
        "tokenFields": ["name", "email", "groups"],
        # Affiliate apps share the single-sign-on state across surfaces: one
        # login at auth.<root>, every surface adopts the session.
        "affiliates": [f"app-{other.surface}" for other in config.clients if other.surface != client.surface],
        "enableAutoSignin": bool(social_rows),
        "providers": social_rows,
        "orgTypes": ["None", "Organization"],
        "organizationTypes": ["All"],
        "signinMethods": ["Password", "Email", "Code"],
    }


def desired_email_provider(smtp: CasdoorSmtp) -> dict[str, Any]:
    return {
        "owner": "admin",
        "name": "smtp-dokploy-wizard",
        "displayName": "Dokploy Wizard SMTP",
        "category": "Email",
        "type": "Self",
        "method": "SMTP",
        "clientSecret": smtp.password,
        "host": smtp.host_port,
        "title": smtp.from_address.split("@", 1)[0],
        "port": smtp.port,
        "disableSsl": False,
        "enable": True,
        # `user` spells the SMTP username on Casdoor's Email provider rows
        # (PENDING-VPS checklist 7: confirm the field name against the pinned
        # image before trusting an invite email).
        "user": smtp.username,
    }


def desired_social_provider(social: CasdoorSocial, config: CasdoorSeedConfig) -> dict[str, Any]:
    return {
        # Org-owned OAuth providers are the ones offered on that org's sign-in
        # page; the callback route is Casdoor's own /callback.
        "owner": config.organization,
        "name": social.provider_name,
        "displayName": social.kind,
        "category": "OAuth",
        "type": social.kind,
        "clientId": social.client_id,
        "clientSecret": social.client_secret,
        "enable": True,
    }


def cert_fingerprint(cert: Mapping[str, Any] | None) -> str | None:
    if cert is None:
        return None
    material = str(cert.get("certificate") or cert.get("cryptoMaterial") or "")
    if material == "":
        return None
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def seed_casdoor(api: CasdoorApi, config: CasdoorSeedConfig) -> CasdoorSeedResult:
    """Converge org, admin, people, clients, SMTP, and social — idempotently."""

    notes: list[str] = []
    created = False

    organization = desired_organization(config)
    if config.require_mfa:
        # Post-Contabo doctrine (S-6): the crown jewel gets 2FA first. The
        # org-level enrollment prompt covers admins; the console itself stays
        # behind Access OTP regardless (checklist 8 records the enrollment UX).
        organization["enableMfa"] = True
        organization["mfaItems"] = [
            {"name": "Email", "rule": "Required"},
            {"name": "TOTP", "rule": "Required"},
        ]
    existing_org = api.get_organization(config.organization)
    if existing_org is None:
        api.add_organization(organization)
        notes.append(f"organization '{config.organization}' created")
        created = True
    else:
        changed = {
            key: value
            for key, value in organization.items()
            if key in {"displayName", "websiteUrl", "enableSignup", "enableVerifiedEmail", "enableMfa", "mfaItems"}
            and existing_org.get(key) != value
        }
        if changed:
            api.update_organization({"name": config.organization, "id": config.organization, **changed})
            notes.append(
                "organization corrected: " + ", ".join(sorted(str(key) for key in changed))
            )
            created = True

    admin = desired_admin_user(config)
    if api.get_user(config.organization, config.admin_login) is None:
        api.add_user(admin)
        notes.append(f"admin '{config.admin_login}' seeded (bcrypt-stored, email verified)")
        created = True
    else:
        # Subsequent password changes live in Casdoor (ADR 0020): the seed
        # lane never resets a password an operator may have rotated.
        notes.append(f"admin '{config.admin_login}' already present; password left as-is")

    people_added = 0
    for login, password in sorted(config.collaborator_passwords.items()):
        if api.get_user(config.organization, login) is not None:
            continue
        api.add_user(
            _desired_person(
                organization=config.organization,
                login=login,
                email=f"{login}@{config.display_name}",
                password=password,
                admin=False,
            )
        )
        people_added += 1
    if people_added:
        notes.append(f"{people_added} declared collaborator(s) carried into the roster")
        created = True

    credentials: list[CasdoorClientCredentials] = []
    for client in config.clients:
        client_id = derived_secret(f"casdoor-client-id-{client.surface}")
        client_secret = derived_secret(f"casdoor-client-secret-{client.surface}")
        application = desired_application(
            client, config, client_id=client_id, client_secret=client_secret
        )
        existing = api.get_application(application["name"])
        if existing is None:
            api.add_application(application)
            notes.append(f"client '{client.surface}' created ({len(client.redirect_uris)} redirect uri/s)")
            created = True
            credentials.append(
                CasdoorClientCredentials(
                    surface=client.surface,
                    app_name=application["name"],
                    client_id=client_id,
                    client_secret=client_secret,
                    redirect_uris=tuple(client.redirect_uris),
                )
            )
            continue
        # Server-wins adoption (rung-B doctrine): the values Casdoor carries
        # are the values consumers must use, recorded in state. Only redirect
        # URIs converge toward the wizard's desired list — they are config,
        # not credentials.
        server_id = str(existing.get("clientID") or client_id)
        server_secret = str(existing.get("clientSecret") or client_secret)
        current_uris = [str(uri) for uri in (existing.get("redirectUris") or [])]
        wanted = [str(uri) for uri in application["redirectUris"]]
        if sorted(set(wanted) - set(current_uris)) or any(
            existing.get(key) != application[key]
            for key in ("grantTypes", "responseTypes", "tokenFormat")
            if key in existing
        ):
            api.update_application({**application, "clientID": server_id, "clientSecret": server_secret})
            notes.append(f"client '{client.surface}' redirects/signin corrected")
            created = True
        credentials.append(
            CasdoorClientCredentials(
                surface=client.surface,
                app_name=application["name"],
                client_id=server_id,
                client_secret=server_secret,
                redirect_uris=tuple(wanted),
            )
        )

    if config.smtp is not None:
        provider = desired_email_provider(config.smtp)
        existing = api.get_provider(provider["owner"], provider["name"])
        if existing is None:
            api.add_provider(provider)
            notes.append("SMTP provider created (invites and resets go out this door)")
            created = True
        elif _provider_drift(existing, provider, sensitive=("clientSecret",)):
            api.update_provider(provider)
            notes.append("SMTP provider refreshed from env")
            created = True
        else:
            notes.append("SMTP provider already in place")

    for social in config.social:
        provider = desired_social_provider(social, config)
        existing = api.get_provider(provider["owner"], provider["name"])
        if existing is None:
            api.add_provider(provider)
            notes.append(
                f"{social.kind} sign-in enabled (add people by their {social.kind} id; "
                "linkage rides verified emails)"
            )
            created = True
        elif _provider_drift(existing, provider, sensitive=("clientId", "clientSecret")):
            api.update_provider(provider)
            notes.append(f"{social.kind} provider refreshed from env")
            created = True

    fingerprint = cert_fingerprint(api.get_cert(config.organization))
    if (
        config.previous_cert_fingerprint is not None
        and fingerprint is not None
        and fingerprint != config.previous_cert_fingerprint
    ):
        # The ADR's cert-persistence assertion: a lost data volume silently
        # minting a new keypair must be loud, not a slow token-not-found
        # support ticket. First pass records the baseline.
        notes.append(
            "WARNING: casdoor certificate fingerprint changed — the signing keypair rotated "
            f"(was {config.previous_cert_fingerprint}, now {fingerprint}); every issued token is stale"
        )
    elif fingerprint is not None and config.previous_cert_fingerprint is None:
        notes.append(f"casdoor certificate fingerprint recorded ({fingerprint})")

    users = api.list_users(config.organization)
    return CasdoorSeedResult(
        outcome="applied" if created else "already_present",
        clients=tuple(credentials),
        notes=tuple(notes),
        cert_fingerprint=fingerprint,
        user_count=len(users),
    )


def _provider_drift(
    existing: Mapping[str, Any], desired: Mapping[str, Any], *, sensitive: Sequence[str]
) -> bool:
    # A rotated env password must re-enter the provider row, so sensitive
    # fields compare desired-over-server here (unlike app credentials, which
    # the server owns once issued).
    for key in ("host", "port", "user", "enable", *sensitive):
        if key in desired and existing.get(key) != desired[key]:
            return True
    return False
