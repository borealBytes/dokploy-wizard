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
from typing import Any, Protocol, runtime_checkable

import bcrypt

BUILTIN_ORG = "built-in"


# runtime_checkable: the identity lanes duck-check an injected object
# (isinstance on a member-presence protocol) before driving it.
@runtime_checkable
class CasdoorApi(Protocol):
    """The subset of :class:`CasdoorClient` the seed lane drives."""

    def get_organization(self, name: str) -> dict[str, Any] | None: ...
    def update_organization(self, name: str, organization: Mapping[str, Any]) -> None: ...
    def add_organization(self, organization: Mapping[str, Any]) -> None: ...
    def get_user(self, organization: str, name: str) -> dict[str, Any] | None: ...
    def add_user(self, user: Mapping[str, Any]) -> None: ...
    def update_user(self, user: Mapping[str, Any]) -> None: ...
    def list_users(self, organization: str) -> tuple[dict[str, Any], ...]: ...
    def get_application(self, name: str) -> dict[str, Any] | None: ...
    def add_application(self, application: Mapping[str, Any]) -> None: ...
    def update_application(self, name: str, application: Mapping[str, Any]) -> None: ...
    def get_provider(self, owner: str, name: str) -> dict[str, Any] | None: ...

    def get_group(self, organization: str, name: str) -> dict[str, Any] | None: ...

    def add_group(self, group: Mapping[str, Any]) -> None: ...

    def update_group(self, organization: str, name: str, group: Mapping[str, Any]) -> None: ...

    def set_user_field(self, *, organization: str, name: str, field: str, value: Any) -> None: ...
    def add_provider(self, provider: Mapping[str, Any]) -> None: ...
    def update_provider(self, provider: Mapping[str, Any]) -> None: ...
    def get_cert(self, owner: str, name: str = ...) -> dict[str, Any] | None: ...


@runtime_checkable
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
    # ADR 0020 front-door addendum: consumer app rows gain the shared-signin
    # session + auto-signin pair (the real single-login mechanism at
    # v4.35.0 — the "affiliates" field this lane used to send is not on the
    # Application struct anymore, silently dropped).
    front_door: bool = False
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
    # Box-measured at the pin (openmerge.me, v4.35.0, 2026-12-09): the org row
    # carries NO signup switch — v4 moved signup to the application
    # (enableSignUp / disableSelfSignup below) — and no verified-email
    # toggle; verification lives on the user row (emailVerified, honored at
    # every surface's adoption doctrine). passwordOptions is the measured
    # complexity policy field; the ADR's policy lands as ["AtLeast6"].
    return {
        "owner": "admin",
        "name": config.organization,
        "displayName": config.display_name,
        "websiteUrl": config.origin,
        "passwordType": "bcrypt",
        "passwordOptions": ["AtLeast6"],
        "countryCodes": ["1"],
        "initScore": 2000,
    }


def _bcrypt_digest(password: str) -> str:
    """Real bcrypt digest for seeded user rows (v4.35.0 verbatim-store)."""

    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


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
        # Measured: every user row is type "normal-user"; the console role is
        # the isAdmin flag, not the type field.
        "type": "normal-user",
        "passwordType": "bcrypt",
        # Measured (openmerge.me, v4.35.0, 2026-12-09): with passwordType
        # "bcrypt" Casdoor stores the `password` field VERBATIM as the hash —
        # a plaintext seed answers every later login with `wrong-password`
        # (the console error the operator hit on clayton). The lane hashes
        # here, so the stored digest is real bcrypt, matching the org's
        # declared type.
        "password": _bcrypt_digest(password),
        "isAdmin": admin,
        "properties": {"managed-by": "dokploy-wizard"},
    }


def _surface_origin(client: CasdoorSurfaceClient) -> str:
    """Scheme+host of the client's first callback — the surface's own origin."""

    from urllib.parse import urlsplit

    if not client.redirect_uris:
        return ""
    parts = urlsplit(client.redirect_uris[0])
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return ""


def desired_application(
    client: CasdoorSurfaceClient,
    config: CasdoorSeedConfig,
    *,
    client_id: str,
    client_secret: str,
) -> dict[str, Any]:
    social_rows = [
        # The per-app provider rows are what renders the social buttons on the
        # sign-in page (rule "Last" = after password login, never replacing
        # it). Shape measured from the live built-in app: the row carries the
        # provider object, not a bare name.
        {
            "owner": config.organization,
            "name": social.provider_name,
            "canSignUp": False,
            "canSignIn": True,
            "canUnlink": True,
            "bindingRule": None,
            "countryCodes": None,
            "prompted": False,
            "signupGroup": "",
            "rule": "Last",
            "skipMfa": False,
            "provider": {"owner": config.organization, "name": social.provider_name},
        }
        for social in config.social
    ]
    return {
        # Live-measured: consumer apps are OWNED by their organization — the
        # owner doubles as the signup gate's lookup ("users can only be added
        # after an application is created in it"), and the built-in app shows
        # the same owner==organization convention (admin/app-built-in). The
        # email provider row alone stays admin-owned (shared infrastructure).
        "owner": config.organization,
        "name": f"app-{client.surface}",
        "organization": config.organization,
        "displayName": f"{client.surface.title()} (dokploy-wizard)",
        "logo": "",
        # The surface's own origin (first callback's scheme+host), so the
        # Casdoor portal tile deep-links INTO the app instead of back at the
        # door (front-door addendum; falls back to the shared origin when a
        # client carries no parseable callback).
        "homepageUrl": _surface_origin(client) or config.origin,
        "category": "Login",
        # PKCE + code flow only: the exact posture every consumer surface
        # (Coder, Gitea, FileX, LiteLLM) speaks natively. Key spelling
        # measured from the live built-in row: clientId (lowercase d).
        "clientId": client_id,
        "clientSecret": client_secret,
        "redirectUris": list(client.redirect_uris),
        "grantTypes": ["authorization_code", "refresh_token"],
        "responseTypes": ["code"],
        "tokenFormat": "JWT",
        # The userinfo whitelist is Go-field-name matched, case-SENSITIVE
        # (user.go GetUserInfo at the pin: allowed("Name"), allowed("Email"),
        # allowed("Groups")). A lowercase list whitelist-matches NOTHING and
        # silently strips the userinfo response to sub/iss/aud — the box ate
        # that as an empty LiteLLM user_id and a viewer-role ghost row
        # (correction 13). Title case is the contract.
        "tokenFields": ["Name", "Email", "Groups"],
        # S-5 at its measured home: signup lives on the application in v4 —
        # self-signup OFF, the wizard's lanes are the only door.
        "enableSignUp": False,
        "disableSelfSignup": True,
        # ADR 0020 front-door addendum: single login across surfaces is the
        # shared SIGNIN SESSION plus auto-signin (application.go at v4.35.0:
        # enableSigninSession must be on before enableAutoSignin bites). The
        # "affiliates" list this lane used to send is silently dropped at
        # the pin — no such field on the Application struct (measured).
        "enableSigninSession": config.front_door,
        "enableAutoSignin": bool(social_rows) or config.front_door,
        "providers": social_rows,
        # signinMethods is a list of {name, displayName, rule} objects at the
        # pin (measured), and the email-OTP method is spelled exactly
        # "Verification code" — the old flat-string list answered shape errors.
        "signinMethods": [
            {"name": "Password", "displayName": "Password", "rule": "All"},
            {"name": "Verification code", "displayName": "Verification code", "rule": "All"},
        ],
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
        "host": smtp.host,
        "port": smtp.port,
        "title": smtp.from_address.split("@", 1)[0],
        "disableSsl": False,
        # Measured: there is no `user` field on the provider row — the SMTP
        # username rides clientId (Casdoor's Email provider convention) — and
        # v4 replaced the enable bool with `state`.
        "clientId": smtp.username,
        "state": "Active",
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
        "state": "Active",
    }


def cert_fingerprint(cert: Mapping[str, Any] | None) -> str | None:
    if cert is None:
        return None
    material = str(cert.get("certificate") or cert.get("cryptoMaterial") or "")
    if material == "":
        return None
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


# ADR 0020 rung K: purpose-named groups whose member list IS the access
# list. The internal name is the stable handle carried in the `groups` claim
# as "<org>/<name>" (the sole membership column on the user row, box-measured);
# displayName is the human label the console shows, so the roster page reads
# as one clean org chart. Internal names never move.
ENTITLEMENT_GROUPS: tuple[tuple[str, str], ...] = (
    ("team", "FileX Shared Folder"),
    ("gitea", "Gitea Access"),
    ("litellm", "LiteLLM APIs"),
)


def entitlement_group_ref(organization: str, name: str) -> str:
    """The claim/column membership string for one entitlement group."""
    return f"{organization}/{name}"


def _seed_entitlement_groups(api: CasdoorApi, config: CasdoorSeedConfig) -> tuple[list[str], bool]:
    """Create the purpose groups; initial members are written AT CREATION ONLY.

    The operator doctrine that makes "remove yourself to disable it" survive
    the 5-minute identity timer: memberships this lane seeds once are truth
    the console owns afterwards — a rerun never re-adds a deliberate
    removal. Only the human label (displayName) converges on drift, because
    a label is presentation, not access.
    """
    notes: list[str] = []
    changed = False
    initial = sorted({config.admin_login, *config.collaborator_passwords})
    for name, display_name in ENTITLEMENT_GROUPS:
        ref = entitlement_group_ref(config.organization, name)
        existing = api.get_group(config.organization, name)
        if existing is None:
            api.add_group(
                {
                    "owner": config.organization,
                    "name": name,
                    "displayName": display_name,
                }
            )
            notes.append(f"group '{name}' created (display name '{display_name}')")
            changed = True
            for login in initial:
                row = api.get_user(config.organization, login)
                if row is None:
                    continue
                groups = [str(entry) for entry in (row.get("groups") or [])]
                if ref in groups:
                    continue
                api.set_user_field(
                    organization=config.organization,
                    name=login,
                    field="Groups",
                    value=groups + [ref],
                )
            continue
        if str(existing.get("displayName") or "") != display_name:
            api.update_group(
                config.organization, name, {**existing, "displayName": display_name}
            )
            notes.append(f"group '{name}' display name converged")
            changed = True
    return notes, changed


def seed_casdoor(api: CasdoorApi, config: CasdoorSeedConfig) -> CasdoorSeedResult:
    """Converge org, admin, people, clients, SMTP, and social — idempotently."""

    notes: list[str] = []
    created = False

    organization = desired_organization(config)
    if config.require_mfa:
        # Post-Contabo doctrine (S-6): the crown jewel gets 2FA first. The
        # org-level enrollment prompt covers admins; the console itself stays
        # behind Access OTP regardless (checklist 8 records the enrollment UX).
        # Measured: the org row has no enableMfa toggle — Required-rule items
        # ARE the enforcement.
        organization["mfaItems"] = [
            {"name": "Email", "rule": "Required"},
            {"name": "TOTP", "rule": "Required"},
        ]
    existing_org = api.get_organization(config.organization)
    org_created = existing_org is None
    if org_created:
        api.add_organization(organization)
        notes.append(f"organization '{config.organization}' created")
        created = True
        existing_org = organization

    credentials: list[CasdoorClientCredentials] = []
    # Applications BEFORE people, live-measured: Casdoor refuses add-user into
    # an organization whose name no application carries yet ("users can only
    # be added after an application is created in it"). The org<->app link is
    # the app row's `organization` field, NOT the org row's `applications`
    # list — that field is computed and drops client writes (measured). App
    # rows live in the admin owner namespace like the built-in (the server
    # normalizes the body owner to "admin" on add, also measured); the
    # wizard's rows are still named app-<surface> and carry
    # organization=<stack org>, which is the gate the signup check reads.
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
        # are the values consumers must use, recorded in state. Redirect URIs
        # converge toward the wizard's desired list, and so does the CONFIG
        # surface of the row — the pre-door fixpoint only compared redirects
        # and token plumbing, which meant the front-door fields (signin
        # session, auto-signin, deep-link homepage, signup pair) could never
        # reach a row that already matched on redirects. Box-measured: the
        # reseed after the door shipped skipped its own update. Credentials
        # (clientId/clientSecret) stay server-wins, as always.
        server_id = str(existing.get("clientId") or client_id)
        server_secret = str(existing.get("clientSecret") or client_secret)
        current_uris = [str(uri) for uri in (existing.get("redirectUris") or [])]
        wanted = [str(uri) for uri in application["redirectUris"]]
        config_keys = (
            "grantTypes",
            "responseTypes",
            "tokenFormat",
            "tokenFields",
            "homepageUrl",
            "enableSignUp",
            "disableSelfSignup",
            "enableSigninSession",
            "enableAutoSignin",
        )
        config_drift = any(
            key in existing and existing.get(key) != application[key] for key in config_keys
        )
        if sorted(set(wanted) - set(current_uris)) or config_drift:
            api.update_application(
                application["name"],
                {**existing, **application, "clientId": server_id, "clientSecret": server_secret},
            )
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

    if config.front_door:
        # Rung K rides the front door: on a pre-door stack the groups would
        # be a claim surface nobody reads yet, and the FileX gate group keeps
        # its own lane's semantics (folder groups are FileX's to create).
        group_notes, groups_changed = _seed_entitlement_groups(api, config)
        notes.extend(group_notes)
        if groups_changed:
            created = True

    if config.smtp is not None:
        provider = desired_email_provider(config.smtp)
        existing = api.get_provider(provider["owner"], provider["name"])
        if existing is None:
            api.add_provider(provider)
            notes.append("SMTP provider created (invites and resets go out this door)")
            created = True
        elif _provider_drift(existing, provider, sensitive=("clientId", "clientSecret")):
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
    for key in ("host", "port", "state", *sensitive):
        if key in desired and existing.get(key) != desired[key]:
            return True
    return False
