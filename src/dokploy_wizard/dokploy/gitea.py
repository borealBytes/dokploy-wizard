# mypy: ignore-errors
# ruff: noqa: E501
"""Dokploy-backed Gitea runtime backend.

Gitea runs as the official rootless image: repositories live on a named volume
(``/var/lib/gitea`` + ``/etc/gitea`` on one volume), the database is a per-pack
allocation on the shared-core Postgres, and LFS objects plus attachments are
redirected to the ``gitea`` bucket on the stack's SeaweedFS gateway. Three
responsibilities live here:

* render the compose app (install-locked config, public route, internal SSH);
* provision the bucket itself over SigV4 through the loopback edge, exactly
  like FileX does (the host has no route into the swarm overlay and the
  gateway publishes no host port);
* seed the wizard's admin account through the in-container CLI (an
  install-locked Gitea has no signup path) and mint its API token once.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol
from urllib import error as urlerror
from urllib import parse
from urllib import request as urlrequest

from dokploy_wizard.core.models import SharedPostgresAllocation
from dokploy_wizard.dokploy.cli_client import make_token_client
from dokploy_wizard.dokploy.client import (
    DokployApiError,
    DokployComposeRecord,
    DokployCreatedProject,
    DokployDeployResult,
    DokployEnvironmentSummary,
    DokployProjectSummary,
)
from dokploy_wizard.dokploy.compose_noop import (
    apply_compose_noop_guard,
    apply_rendered_compose_to_existing,
    persist_compose_artifact_hash,
)
from dokploy_wizard.dokploy.env_spec import DokployEnvSpec, DokployEnvVar, RenderedCompose
from dokploy_wizard.dokploy.filex import LoopbackSigV4Client
from dokploy_wizard.identity import username_from_email
from dokploy_wizard.packs.gitea import (
    GITEA_BUCKET,
    GITEA_S3_REGION,
    GiteaBootstrapState,
    GiteaError,
    GiteaResourceRecord,
)
from dokploy_wizard.state.models import GiteaProvisionerState
from dokploy_wizard.state.store import (
    load_gitea_provisioner,
    write_gitea_provisioner,
)
from dokploy_wizard.verification import ServiceVerificationResult

# Pinned by digest so a rerun can never silently swap the binary under the
# ledger. Same digest serves 28.4-rootless and latest-rootless.
_DEFAULT_GITEA_IMAGE = (
    "gitea/gitea:28.4.0-rootless"
    "@sha256:15ab7fadb44981a2b781f40c712cad07066197f395100ea1c6326e14e5bb073a"
)
_DEFAULT_GITEA_PORT = "3000"
_DEFAULT_GITEA_SSH_PORT = "2222"
_GITEA_DATA_ROOT = "/var/lib/gitea"
_GITEA_CONFIG_ROOT = "/etc/gitea"
# ADR 0020 rung K: the org + team the 'Gitea Access' Casdoor group syncs.
# Gitea never auto-creates either (measured at the pin), so the wizard owns
# both; the org name is stack-prefixed because Gitea orgs share one global
# namespace, and the team name reads as the org chart the operator asked for.
GITEA_ACCESS_TEAM_NAME = "Members"
_GITEA_RUN_USER = "1000:1000"
_GITEA_HEALTH_PATH = "/api/healthz"
_GITEA_SHARED_DB_PASSWORD = "change-me"
_PROVISIONER_TOKEN_NAME = "wizard-provisioner"
# The service account this pack used to run its lanes as is dead: the
# deployer's own admin account (login derived silently from the admin
# email's local part) now owns the token, so the account list shows humans
# only. The constant lives on for the migration path — a modify pass finds
# and deletes the old row once the replacement stands.
_LEGACY_PROVISIONER_USERNAME = "dokploy-wizard"
# Admin user list pagination. The single-row admin GET is dead on the
# deployed Gitea 28.4 (405, measured), so the paged list is the only alive
# read lane; these mirror the coder phase's identity-sync lane (30/page,
# 20 pages).
_GITEA_LIST_PAGE_SIZE = 30
_GITEA_LIST_MAX_PAGES = 20
# Admin account, full write access: the provisioner drives identity automation
# (users, orgs, keys, OIDC bindings) from the box side. Gitea 28's scope grammar
# takes the bare "all" grant; the "category:access" forms (all:all, write:all,
# admin:write) are rejected with 400 — measured against the live API.
_PROVISIONER_TOKEN_SCOPES = "all"


class DokployGiteaApi(Protocol):
    def list_projects(self) -> tuple[DokployProjectSummary, ...]: ...

    def create_project(
        self, *, name: str, description: str | None, env: str | None
    ) -> DokployCreatedProject: ...

    def create_compose(
        self, *, name: str, environment_id: str, compose_file: str, app_name: str
    ) -> DokployComposeRecord: ...

    def update_compose(
        self, *, compose_id: str, compose_file: str | None = None, env: str | None = None
    ) -> DokployComposeRecord: ...

    def deploy_compose(
        self, *, compose_id: str, title: str | None, description: str | None
    ) -> DokployDeployResult: ...


@dataclass(frozen=True)
class _ComposeLocator:
    project_id: str
    environment_id: str
    compose_id: str


class DokployGiteaBackend:
    def __init__(
        self,
        *,
        api_url: str,
        api_key: str,
        stack_name: str,
        hostname: str,
        postgres_service_name: str,
        postgres: SharedPostgresAllocation,
        s3_endpoint_url: str,
        s3_internal_host: str,
        s3_access_key: str,
        s3_secret_key: str,
        smtp_host: str | None = None,
        smtp_port: int | None = None,
        smtp_from_address: str | None = None,
        admin_email: str = "",
        admin_password: str = "",
        bucket: str = GITEA_BUCKET,
        # ADR 0020 rung F: synthesized Casdoor OIDC env values for this
        # surface (casdoor/clients.federated_surface_values). Empty is the
        # local-only render — and empty at construction is the NORMAL fresh-
        # install case, because the seed lane runs mid-pass inside shared-core
        # (which applies before every pack): the map is re-read from the state
        # directory at compose render time, so the flip bakes in the same pass
        # that seeds (same pattern as the coder backend's provisioner docs).
        oidc_env: Mapping[str, str] | None = None,
        # The shared-core casdoor plan's hostname ("" = not planned), needed
        # by that re-read.
        casdoor_hostname: str = "",
        casdoor_front_door: bool = False,
        state_dir: Path = Path(".dokploy-wizard-state"),
        client: DokployGiteaApi | None = None,
        s3_client: object | None = None,
    ) -> None:
        self._stack_name = stack_name
        self._compose_name = _service_name(stack_name)
        self._hostname = hostname
        self._postgres_service_name = postgres_service_name
        self._postgres = postgres
        self._s3_endpoint_url = s3_endpoint_url
        self._s3_internal_host = s3_internal_host
        self._s3_access_key = s3_access_key
        self._s3_secret_key = s3_secret_key
        self._smtp_host = smtp_host
        self._smtp_port = smtp_port
        self._smtp_from_address = smtp_from_address
        self._admin_email = admin_email
        self._admin_password = admin_password
        self._bucket = bucket
        self._oidc_env = dict(oidc_env or {})
        self._casdoor_hostname = casdoor_hostname
        self._casdoor_front_door = casdoor_front_door
        self._secret_key_secret_ref = _secret_key_secret_ref(stack_name)
        self._state_dir = state_dir
        self._client = client or make_token_client(api_url=api_url, api_key=api_key)
        self._s3_client = s3_client
        self._applied_locator: _ComposeLocator | None = None
        self._created_in_process = False
        # Notes minted by the compose no-op guard's verify call (see
        # `_take_deferred_bootstrap_notes`); handed to the next full call.
        self._deferred_bootstrap_notes: list[str] = []

    # -- DocuSeal-shaped backend surface -------------------------------------

    def get_service(self, resource_id: str) -> GiteaResourceRecord | None:
        compose_id = _parse_resource_id(resource_id, "service")
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return GiteaResourceRecord(
            resource_id=resource_id,
            resource_name=_service_name(self._stack_name),
        )

    def find_service_by_name(self, resource_name: str) -> GiteaResourceRecord | None:
        if resource_name != _service_name(self._stack_name):
            return None
        if self._created_in_process:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return GiteaResourceRecord(
            resource_id=_resource_id(locator.compose_id, "service"),
            resource_name=resource_name,
        )

    def create_service(self, **kwargs: object) -> GiteaResourceRecord:
        resource_name = str(kwargs["resource_name"])
        hostname = str(kwargs["hostname"])
        postgres_service_name = str(kwargs["postgres_service_name"])
        postgres = kwargs["postgres"]
        data_resource_name = str(kwargs["data_resource_name"])
        if resource_name != _service_name(self._stack_name):
            raise GiteaError("Gitea service name does not match the active Dokploy plan.")
        if hostname != self._hostname:
            raise GiteaError("Gitea hostname no longer matches the active Dokploy plan.")
        if postgres_service_name != self._postgres_service_name or postgres != self._postgres:
            raise GiteaError("Gitea postgres inputs no longer match the active Dokploy plan.")
        if data_resource_name != _data_name(self._stack_name):
            raise GiteaError("Gitea data resource name does not match the active Dokploy plan.")
        locator = self._ensure_compose_applied()
        return GiteaResourceRecord(
            resource_id=_resource_id(locator.compose_id, "service"),
            resource_name=resource_name,
        )

    def update_service(self, **kwargs: object) -> GiteaResourceRecord:
        kwargs.pop("resource_id", None)
        return self.create_service(**kwargs)

    def get_persistent_data(self, resource_id: str) -> GiteaResourceRecord | None:
        compose_id = _parse_resource_id(resource_id, "data")
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return GiteaResourceRecord(
            resource_id=resource_id,
            resource_name=_data_name(self._stack_name),
        )

    def find_persistent_data_by_name(self, resource_name: str) -> GiteaResourceRecord | None:
        if resource_name != _data_name(self._stack_name):
            return None
        if self._created_in_process:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return GiteaResourceRecord(
            resource_id=_resource_id(locator.compose_id, "data"),
            resource_name=resource_name,
        )

    def create_persistent_data(self, resource_name: str) -> GiteaResourceRecord:
        if resource_name != _data_name(self._stack_name):
            raise GiteaError("Gitea data resource name does not match the active Dokploy plan.")
        locator = self._ensure_compose_applied()
        return GiteaResourceRecord(
            resource_id=_resource_id(locator.compose_id, "data"),
            resource_name=resource_name,
        )

    def check_health(self, *, service: GiteaResourceRecord, url: str) -> bool:
        del service
        return _local_https_health_check(url)

    # -- application readiness --------------------------------------------------

    def ensure_application_ready(
        self, *, secret_key_secret_ref: str
    ) -> tuple[GiteaBootstrapState, tuple[str, ...]]:
        if secret_key_secret_ref != self._secret_key_secret_ref:
            raise GiteaError(
                "Gitea SECRET_KEY secret ref no longer matches the active Dokploy plan."
            )
        notes: list[str] = self._take_deferred_bootstrap_notes()
        # Gate on the container first: a first install seeds while Dokploy has
        # just deployed Gitea and the task may still be starting (measured on
        # the clean-slate proof: the in-container CLI saw 'no running
        # container', the seed degraded to a WARNING, and the coder phase's
        # sync then 401ed against the stale doc left by the wiped database).
        # The health wait proves the container is up AND serving, which both
        # the CLI seed and the basic-auth token mint require; while it has not
        # passed, seeding is skipped and the reconciler's health gate owns the
        # verdict (a not-ready service raises there — the next pass retries).
        initialized = _wait_for_local_https_health(_health_url(self._hostname))
        bucket_ready, s3_notes = self._ensure_bucket()
        notes.extend(s3_notes)
        provisioner_ready = False
        if initialized:
            provisioner_ready, provisioner_note = self._ensure_provisioner()
            if provisioner_note is not None:
                notes.append(provisioner_note)
            if provisioner_ready:
                notes.extend(self._migrate_identity_visibility())
                notes.extend(self._ensure_access_org_team())
                notes.extend(self._ensure_casdoor_login_source())
                notes.extend(weld_casdoor_login_links(stack_name=self._stack_name))
        return (
            GiteaBootstrapState(
                initialized=initialized,
                secret_key_secret_ref=secret_key_secret_ref,
                bucket_ready=bucket_ready,
                provisioner_ready=provisioner_ready,
            ),
            tuple(notes),
        )

    def _take_deferred_bootstrap_notes(self) -> list[str]:
        """Notes minted by an earlier verify call, once, oldest first.

        `apply_compose_noop_guard` runs the verify lane on a hash match —
        BEFORE the reconciler's note-keeping `ensure_application_ready` — and
        a ServiceVerificationResult has no note surface, so a flip executed
        there would otherwise vanish from the payload (box-measured on the
        second-person proof: the visibility PATCH applied, the modify output
        said nothing). The verify lane therefore stows its notes here and
        the next full call carries them.
        """
        deferred = self._deferred_bootstrap_notes
        self._deferred_bootstrap_notes = []
        return deferred

    # -- bucket provisioning ---------------------------------------------------

    def _s3(self) -> LoopbackSigV4Client:
        if self._s3_client is None:
            self._s3_client = LoopbackSigV4Client(
                host_header=self._s3_internal_host,
                access_key=self._s3_access_key,
                secret_key=self._s3_secret_key,
            )
        return self._s3_client  # type: ignore[no-any-return]

    def _ensure_bucket(
        self, *, attempts: int = 12, delay_seconds: float = 5.0
    ) -> tuple[bool, tuple[str, ...]]:
        s3 = self._s3()
        bucket_path = f"/{self._bucket}/"
        notes: list[str] = []
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                status, body = s3.request("HEAD", bucket_path)  # type: ignore[attr-defined]
                if status == 404:
                    create_status, create_body = s3.request("PUT", bucket_path)  # type: ignore[attr-defined]
                    if create_status not in {200, 409} and "BucketAlreadyOwnedByYou" not in create_body:
                        raise GiteaError(
                            f"Creating Gitea bucket '{self._bucket}' failed with HTTP {create_status}: {create_body[:200]}"
                        )
                    notes.append(f"Created Gitea storage bucket '{self._bucket}'.")
                elif status >= 500 or status == 403:
                    raise _TransientS3Error(f"HEAD bucket returned HTTP {status}")
                return True, tuple(notes)
            except (GiteaError, _TransientS3Error) as error:
                last_error = error
                if attempt < attempts - 1:
                    time.sleep(delay_seconds)
        del last_error
        # The gateway may be wedged; surface as an unready bucket instead of a
        # hard failure so the reconciler's health gate owns the verdict.
        notes.append(
            f"Gitea bucket '{self._bucket}' could not be verified yet; the S3 gateway may still be starting."
        )
        return False, tuple(notes)

    # -- provisioner account -----------------------------------------------------

    def _provisioner_login(self) -> str:
        # The deployer's Gitea login, derived silently from the admin email's
        # local part (no new env key) — the same derivation the Coder
        # first-user lane and the template's admin-login bake use. Their
        # Gitea password is the stack admin password: one credential, every
        # surface.
        return username_from_email(self._admin_email or "admin@example.com")

    def _ensure_provisioner(self) -> tuple[bool, str | None]:
        """Seed (or verify) the deployer's admin account and its API token.

        The wizard runs no bot account anymore: the person who installed the
        stack IS the provisioner. The account is created through the
        in-container CLI (an install-locked Gitea exposes no signup path),
        its password is pinned to the stack admin password on every pass,
        and the token is minted through the API over the loopback edge with
        basic auth, then re-verified on every later pass from the state
        document. A `dokploy-wizard` leftover from the previous generation is
        deleted once its replacement proves alive — and on upgrade boxes the
        deployer's own account is repaired through the legacy bridge, but
        only after the basic-auth mint is refused (see
        `_bridge_legacy_provisioner`): the refusal is the only must-change
        signal this Gitea build still gives — the list payload omits the
        flag and the single-row admin GET is gone (405, measured live).
        """
        login = self._provisioner_login()
        email = self._admin_email
        password = self._admin_password
        existing = load_gitea_provisioner(self._state_dir)
        if (
            existing is not None
            and existing.username == login
            and self._api_token_valid(existing.token, username=login)
        ):
            self._pin_provisioner_password(login=login, password=password)
            retire_note = self._retire_legacy_provisioner(login=login, token=existing.token)
            return True, retire_note

        create = _gitea_cli_exec(
            self._compose_name,
            [
                "admin",
                "user",
                "create",
                "--username",
                login,
                "--email",
                email,
                "--password",
                password,
                "--admin",
                "--must-change-password=false",
            ],
        )
        if not create.ok and not _cli_reports_existing(create.output):
            return False, f"WARNING: Gitea provisioner account could not be created: {create.output[:200]}"
        self._pin_provisioner_password(login=login, password=password)
        token = self._mint_provisioner_token(login=login, password=password)
        bridge_note = None
        if token is None:
            # The mint's refusal is the drift signal; the bridge repairs
            # through the legacy token and the mint retries once. A healthy
            # box never reaches the PATCH.
            bridge_note = self._bridge_legacy_provisioner(existing, login=login)
            if bridge_note is not None:
                token = self._mint_provisioner_token(login=login, password=password)
        if token is None:
            return False, "WARNING: Gitea provisioner API token could not be minted."
        retire_note = self._retire_legacy_provisioner(login=login, token=token)
        write_gitea_provisioner(
            self._state_dir,
            GiteaProvisionerState(
                format_version=1,
                username=login,
                email=email,
                password=password,
                token=token,
            ),
        )
        if existing is None or existing.username != login:
            note = f"Seeded Gitea admin account '{login}' with an API token."
        else:
            note = "Re-minted the Gitea provisioner API token after verifying the account."
        if bridge_note:
            note = f"{bridge_note} {note}"
        if retire_note:
            note = f"{note} {retire_note}"
        return True, note

    def _pin_provisioner_password(self, *, login: str, password: str) -> None:
        # Keep the account password equal to the stack password so the boot
        # lane's basic-auth (one credential across surfaces) survives a
        # rotation; the FileX lane PATCHes adopted accounts the same way on
        # every boot. The must-change flag rides explicitly as false: this
        # Gitea build defaults `change-password`'s --must-change-password to
        # TRUE (measured end to end on the live box — a flagless pin flipped
        # a freshly created flag-clear row back to must-change, and the
        # mint one step later died at 403 "You must change your password";
        # the same flag on the pin returned the row to false and basic auth
        # to 200). Without this flag the CLI create's
        # --must-change-password=false is undone by the pin on every pass.
        _gitea_cli_exec(
            self._compose_name,
            [
                "admin",
                "user",
                "change-password",
                "--username",
                login,
                "--password",
                password,
                "--must-change-password=false",
            ],
        )

    def _bridge_legacy_provisioner(
        self, existing: GiteaProvisionerState | None, *, login: str
    ) -> str | None:
        """Repair the deployer's account on upgrade boxes, through the legacy token.

        Box-measured: on a box the previous wizard generation ran, the
        deployer's Gitea account arrives non-admin AND carrying the
        must-change-password flag, and Gitea answers every basic-auth call
        with 403 "You must change your password" until the flag clears —
        the token mint is the victim (the CLI pin rewrites the password but
        does not touch the flag; measured twice). At mint time the only
        credential able to PATCH those columns is the legacy service
        account's token from the state document: it is still admin until
        the retire step below deletes it. One PATCH, both columns, the
        documented basic-auth lane then mints again — the whole sequence
        measured live (200/200/201). The gate is the mint refusal itself:
        this Gitea build answers the single-row admin GET with 405 (no
        pre-read possible), the list payload omits the flag, and the PATCH
        is idempotent — so the bridge fires only after a basic-auth mint
        was refused, and a healthy account never feels it. Boxes that never
        ran the previous generation have no legacy token and skip here —
        their create+pin lane carries --must-change-password=false on both
        commands (measured the necessity on the live box: this Gitea build
        defaults change-password's flag to TRUE, so a flagless pin re-stamps
        the row the create just cleared, and the mint dies at 403).
        """
        if existing is None or existing.username == login:
            return None
        if login == _LEGACY_PROVISIONER_USERNAME:
            return None  # the deployer IS the legacy account: nothing to bridge
        if not self._api_token_valid(existing.token, username=existing.username):
            return None
        status, _body = self._gitea_api(
            "PATCH",
            f"/api/v1/admin/users/{parse.quote(login, safe='')}",
            token=existing.token,
            body={"must_change_password": False, "admin": True},
        )
        if status != 200:
            return None
        return (
            f"Repaired the deployer's Gitea account '{login}' through the legacy "
            f"'{_LEGACY_PROVISIONER_USERNAME}' bridge (admin hat, must-change flag)."
        )

    def _gitea_admin_user_rows(self, *, token: str) -> tuple[list[dict], int | None]:
        """Paged admin user list through the loopback edge.

        The single-row admin GET does not exist on this build (405,
        measured — see `_migrate_identity_visibility`); the paged list is
        the alive read lane and carries per-row `visibility`. Returns
        (rows, failed_page_status). Pagination mirrors the coder phase's
        identity-sync lane (page size 30, 20 pages).
        """
        rows: list[dict] = []
        page = 1
        while page <= _GITEA_LIST_MAX_PAGES:
            status, payload = self._gitea_api(
                "GET", f"/api/v1/admin/users?page={page}", token=token
            )
            if status != 200 or not isinstance(payload, list):
                return rows, status
            rows.extend(row for row in payload if isinstance(row, dict))
            if len(payload) < _GITEA_LIST_PAGE_SIZE:
                return rows, None
            page += 1
        return rows, None

    @staticmethod
    def _gitea_row_login(row: dict) -> str:
        return str(row.get("username") or row.get("login") or "").lower()

    def _retire_legacy_provisioner(self, *, login: str, token: str) -> str | None:
        """Delete the previous generation's service account, once.

        The replacement token is the authority: the old row is looked up
        through the paged admin list (an unreadable list reads as absent —
        the next pass retries) and deleted through the CLI. An account
        that still owns repositories survives the pass with a visible
        warning rather than a surprise purge — the wizard never deletes
        what a human may have moved there.
        """
        if login == _LEGACY_PROVISIONER_USERNAME:
            return None
        rows, _failure = self._gitea_admin_user_rows(token=token)
        if not any(self._gitea_row_login(row) == _LEGACY_PROVISIONER_USERNAME for row in rows):
            return None
        delete = _gitea_cli_exec(
            self._compose_name,
            ["admin", "user", "delete", "--username", _LEGACY_PROVISIONER_USERNAME],
        )
        if delete.ok:
            return (
                f"Deleted the legacy Gitea service account "
                f"'{_LEGACY_PROVISIONER_USERNAME}' (its token now rides '{login}')."
            )
        return (
            f"WARNING: legacy Gitea account '{_LEGACY_PROVISIONER_USERNAME}' could not be "
            f"deleted ({delete.output[:120]}); it likely still owns repositories."
        )

    def _mint_provisioner_token(self, *, login: str, password: str) -> str | None:
        basic = f"{login}:{password}"
        body = {"name": _PROVISIONER_TOKEN_NAME, "scopes": [_PROVISIONER_TOKEN_SCOPES]}
        status, payload = self._gitea_api(
            "POST", f"/api/v1/users/{login}/tokens", basic=basic, body=body
        )
        if status == 201 and isinstance(payload, dict) and payload.get("sha1"):
            return str(payload["sha1"])
        if status == 409:
            # A stale token row from a lost state document: drop and re-mint.
            self._gitea_api(
                "DELETE", f"/api/v1/users/{login}/tokens/{_PROVISIONER_TOKEN_NAME}", basic=basic
            )
            status, payload = self._gitea_api(
                "POST", f"/api/v1/users/{login}/tokens", basic=basic, body=body
            )
            if status == 201 and isinstance(payload, dict) and payload.get("sha1"):
                return str(payload["sha1"])
        return None

    def _api_token_valid(self, token: str, *, username: str) -> bool:
        status, payload = self._gitea_api("GET", "/api/v1/user", token=token)
        return status == 200 and isinstance(payload, dict) and payload.get("username") == username

    def _access_org_name(self) -> str:
        return f"{self._stack_name}-shared"

    def _ensure_access_org_team(self) -> list[str]:
        """Ensure the org + write team the Gitea Access group maps onto.

        The map's target must pre-exist or every login's sync warns and skips
        (measured at the pin), so the wizard creates both here. Idempotent by
        read: a present org or team is left exactly as found, and a manual
        rename is the operator's truth (we only create what is missing).
        """
        if not self._casdoor_front_door:
            return []
        from dokploy_wizard.state.store import load_gitea_provisioner

        provisioner = load_gitea_provisioner(self._state_dir)
        if provisioner is None:
            return []  # pre-provisioner pass: the next apply converges
        org = self._access_org_name()
        status, _body = self._gitea_api(
            "GET", f"/api/v1/orgs/{org}", token=provisioner.token
        )
        if status is None:
            return ["Skipped Gitea access org: the Gitea API door did not answer."]
        notes: list[str] = []
        if status == 404:
            status, _body = self._gitea_api(
                "POST",
                "/api/v1/orgs",
                token=provisioner.token,
                body={"username": org, "fullname": "Shared", "visibility": "private"},
            )
            if status in (200, 201):
                notes.append(f"Created Gitea organization '{org}' (group-mapped access).")
            elif status == 409:
                pass  # racing pass created it
            else:
                return [f"Gitea access org could not be created (HTTP {status})."]
        status, teams = self._gitea_api(
            "GET", f"/api/v1/orgs/{org}/teams", token=provisioner.token
        )
        team_names = {
            str(row.get("name") or "")
            for row in (teams if isinstance(teams, list) else [])
            if isinstance(row, dict)
        }
        if GITEA_ACCESS_TEAM_NAME not in team_names:
            # Passes 5+6 measured the 400 and its body: at v28.4.0 the team
            # option (modules/structs/org_team.go, CreateTeamOption) spells
            # the access level `permission` — the older `authorize` key is
            # not on this option and binds nothing, so the handler answers
            # "no permission specified" (unknown fields are silently
            # ignored, which is why the pass-4 payload's stray
            # can_create_repositories was innocent). The failure note keeps
            # receipting the body so the next proof reads the reason off the
            # install output.
            status, body = self._gitea_api(
                "POST",
                f"/api/v1/orgs/{org}/teams",
                token=provisioner.token,
                body={
                    "name": GITEA_ACCESS_TEAM_NAME,
                    "description": "Every identity in the Casdoor 'Gitea Access' group.",
                    "permission": "write",
                    "includes_all_repositories": False,
                },
            )
            if status in (200, 201):
                notes.append(f"Created Gitea team '{org}/{GITEA_ACCESS_TEAM_NAME}'.")
            elif status == 409:
                pass  # racing pass created it
            else:
                detail = str(body)[:160].replace("\n", " ")
                notes.append(
                    f"Gitea access team could not be created (HTTP {status}: {detail})."
                )
        return notes

    def _ensure_casdoor_login_source(self) -> list[str]:
        """Materialize the federated Casdoor login source in Gitea's own DB.

        ADR 0020 rung F, measured on the box (Gitea 28.4): the compose
        env block is NOT the mechanism — the env-to-ini transform turns
        ``GITEA__openid-connect__casdoor__KEY`` into literal ``casdoor__KEY``
        keys inside an unknown ``[openid-connect]`` ini section, and the login
        page stayed bare. The version-stable door is the admin CLI — the same
        one the account seed rides — and auth sources live in Gitea's DB, so
        the lane converges through list + add/update. Credentials read from
        the seed lane's ``casdoor-clients.json`` (server-adopted values).
        """

        if self._casdoor_hostname == "":
            return []
        from dokploy_wizard.state.store import load_casdoor_clients

        document = load_casdoor_clients(self._state_dir)
        record = (
            None
            if document is None
            else next((item for item in document.clients if item.surface == "gitea"), None)
        )
        if record is None:
            # Not seeded yet (pre-shared-core pass): the next apply converges.
            return []
        credentials = [
            "--key",
            record.client_id,
            "--secret",
            record.client_secret,
            "--auto-discover-url",
            f"https://{self._casdoor_hostname}/.well-known/openid-configuration",
            "--scopes",
            "openid",
            "--scopes",
            "profile",
            "--scopes",
            "email",
        ]
        if self._casdoor_front_door:
            # Rung K: the group IS the access list. Gitea re-asserts the map
            # on EVERY login (add and — with the removal flag — take-away),
            # keys on the claim's exact strings, and the value form is the
            # user row's "<org>/<name>" membership (source-read at v28.4.0:
            # claim arrays become per-element group names, no splitting).
            # update-oauth applies a flag only when set, so passing it every
            # pass is the convergence mechanism, not a diff risk.
            from dokploy_wizard.casdoor.seed import entitlement_group_ref

            group_map = json.dumps(
                {
                    entitlement_group_ref(self._stack_name, "gitea"): {
                        self._access_org_name(): [GITEA_ACCESS_TEAM_NAME]
                    }
                }
            )
            credentials.extend(
                [
                    "--group-claim-name",
                    "groups",
                    "--group-team-map",
                    group_map,
                    "--group-team-map-removal",
                ]
            )
        listing = _gitea_cli_exec(self._compose_name, ["admin", "auth", "list"])
        if not listing.ok:
            return [f"Skipped Gitea federated login source: {listing.output[:160]}"]
        source_id = _auth_source_id(listing.output, name="casdoor")
        if source_id is None:
            created = _gitea_cli_exec(
                self._compose_name,
                [
                    "admin",
                    "auth",
                    "add-oauth",
                    "--name",
                    "casdoor",
                    "--provider",
                    "openidConnect",
                    *credentials,
                ],
            )
            if created.ok:
                return ["Gitea federated login source 'casdoor' created (OpenID Connect via Casdoor)"]
            if _cli_reports_existing(created.output):
                return []  # racing pass created it; the update below catches up
            return [f"Gitea federated login source could not be created: {created.output[:160]}"]
        # Refresh rides every apply pass (silent, like the provisioner
        # password pin): credential rotation upstream converges without a
        # new mechanism, and --id (not --name alone) is what the update CLI
        # demands (measured: '--id flag is missing').
        updated = _gitea_cli_exec(
            self._compose_name,
            [
                "admin",
                "auth",
                "update-oauth",
                "--id",
                str(source_id),
                "--name",
                "casdoor",
                "--provider",
                "openidConnect",
                *credentials,
            ],
        )
        if not updated.ok:
            return [f"Gitea federated login source refresh failed: {updated.output[:160]}"]
        return []

    def _migrate_identity_visibility(self) -> list[str]:
        """Flip wizard-owned accounts to private visibility (privacy default).

        Accounts sprung before the privacy default shipped stand public on
        the box — and so does the fresh CLI-seeded deployer row: the admin
        CLI does not consult `DEFAULT_USER_VISIBILITY` (measured, the
        from-zero install's first pass booted 'clayton' public despite the
        option). The same ledger that authorizes the enable/disable sync
        authorizes this flip, plus the deployer's own seeded account (the
        pack created it, so it needs no ledger claim). Rows are read
        through the paged admin list — the single-row admin GET answers 405
        on the deployed Gitea 28.4 (measured; the lane that rode it silently
        skipped for a full pass, which is why a failed list read says so
        rather than continuing) — and only rows that are not already
        private are PATCHed; the PATCH route and its 200-on-visibility
        behavior are measured against the deployed Gitea 28.4.
        """
        from dokploy_wizard.state.store import load_gitea_identities

        existing = load_gitea_provisioner(self._state_dir)
        if existing is None:
            return []
        stored = load_gitea_identities(self._state_dir)
        targets = {login.lower() for login in (stored.usernames if stored else ())}
        targets.add(existing.username.lower())
        rows, list_failure = self._gitea_admin_user_rows(token=existing.token)
        if list_failure is not None:
            return [
                "Skipped the visibility migration: Gitea admin user list failed "
                f"(HTTP {list_failure})."
            ]
        visibilities = {
            self._gitea_row_login(row): str(row.get("visibility") or "").lower()
            for row in rows
        }
        notes: list[str] = []
        for login in sorted(targets):
            if visibilities.get(login) is None:
                continue  # row gone (manual delete): nothing to flip
            if visibilities[login] == "private":
                continue
            status, _body = self._gitea_api(
                "PATCH",
                f"/api/v1/admin/users/{parse.quote(login, safe='')}",
                token=existing.token,
                body={"visibility": "private"},
            )
            if status == 200:
                notes.append(f"Set Gitea account '{login}' visibility to private (privacy default).")
        return notes

    def _gitea_api(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        basic: str | None = None,
        body: dict | None = None,
    ) -> tuple[int | None, object]:
        """One Gitea API call through the loopback edge (no host route into the overlay)."""
        import base64

        headers = {"Host": self._hostname, "Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Token {token}"
        elif basic is not None:
            encoded = base64.b64encode(basic.encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {encoded}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urlrequest.Request(f"https://127.0.0.1{path}", data=data, method=method, headers=headers)
        try:
            with urlrequest.urlopen(req, timeout=20, context=_https_context()) as response:  # noqa: S310
                return response.status, _json_or_none(response.read())
        except urlerror.HTTPError as exc:
            return exc.code, _json_or_none(exc.read())
        except (urlerror.URLError, TimeoutError):
            return None, None

    # -- compose application ----------------------------------------------------

    def _federated_oidc_values(self) -> Mapping[str, str]:
        """The Casdoor provider env block, re-reading state when needed.

        Same mid-run convergence as the coder backend: lifecycle builds the
        backend before the shared-core phase seeds, so the seed document is
        re-read at render time and wins over the (possibly stale, possibly
        foreign-surface-only) build-time snapshot. The root domain only
        feeds Coder's email-domain pin, so the re-read of this surface
        passes it empty.
        """
        # Box-measured roster pass (ADR 0020): the re-read must key on
        # "my surface's rows are missing", not on "the map is empty" — an
        # already-seeded box's snapshot is non-empty yet lacks a NEWLY
        # enabled surface's rows, and the empty-check let the door silently
        # drop out of the render.
        from dokploy_wizard.casdoor.clients import federated_surface_values

        self._oidc_env = (
            federated_surface_values(
                self._state_dir,
                casdoor_planned=self._casdoor_hostname != "",
                casdoor_hostname=self._casdoor_hostname,
                root_domain="",
                enabled_packs=("gitea",),
                front_door=self._casdoor_front_door,
            )
            or self._oidc_env
        )
        return self._oidc_env

    def _find_compose_locator(self) -> _ComposeLocator | None:
        if self._applied_locator is not None:
            return self._applied_locator
        for project in self._client.list_projects():
            if project.name != self._stack_name:
                continue
            environment = _pick_environment(project)
            if environment is None:
                continue
            for compose in environment.composes:
                if compose.name == self._compose_name:
                    locator = _ComposeLocator(
                        project_id=project.project_id,
                        environment_id=environment.environment_id,
                        compose_id=compose.compose_id,
                    )
                    self._applied_locator = locator
                    return locator
        return None

    def _ensure_compose_applied(self) -> _ComposeLocator:
        if self._applied_locator is not None and self._created_in_process:
            return self._applied_locator
        compose_file = _render_compose_file(
            stack_name=self._stack_name,
            hostname=self._hostname,
            postgres_service_name=self._postgres_service_name,
            postgres=self._postgres,
            s3_endpoint_url=self._s3_endpoint_url,
            bucket=self._bucket,
            s3_access_key=self._s3_access_key,
            s3_secret_key=self._s3_secret_key,
            secret_key_secret_ref=self._secret_key_secret_ref,
            smtp_host=self._smtp_host,
            smtp_port=self._smtp_port,
            smtp_from_address=self._smtp_from_address,
            oidc_values=self._federated_oidc_values(),
        )
        try:
            if self._applied_locator is not None:
                current_locator = self._applied_locator
                result = apply_compose_noop_guard(
                    rendered_compose=compose_file,
                    service_key=self._compose_name,
                    state_dir=self._state_dir,
                    client=self._client,
                    locator=current_locator,
                    compose_id=current_locator.compose_id,
                    title="dokploy-wizard gitea reconcile",
                    description="Update Gitea compose app",
                    verify_current=self._verify_current_application,
                    locator_factory=lambda compose_id: _ComposeLocator(
                        project_id=current_locator.project_id,
                        environment_id=current_locator.environment_id,
                        compose_id=compose_id,
                    ),
                )
                self._created_in_process = result.status == "applied"
                self._applied_locator = result.locator
                return self._applied_locator
            projects = self._client.list_projects()
            for project in projects:
                if project.name != self._stack_name:
                    continue
                environment = _pick_environment(project)
                if environment is None:
                    break
                for compose in environment.composes:
                    if compose.name == self._compose_name:
                        locator = _ComposeLocator(
                            project_id=project.project_id,
                            environment_id=environment.environment_id,
                            compose_id=compose.compose_id,
                        )
                        result = apply_compose_noop_guard(
                            rendered_compose=compose_file,
                            service_key=self._compose_name,
                            state_dir=self._state_dir,
                            client=self._client,
                            locator=locator,
                            compose_id=compose.compose_id,
                            title="dokploy-wizard gitea reconcile",
                            description="Update Gitea compose app",
                            verify_current=self._verify_current_application,
                            locator_factory=lambda compose_id: _ComposeLocator(
                                project_id=project.project_id,
                                environment_id=environment.environment_id,
                                compose_id=compose_id,
                            ),
                        )
                        self._created_in_process = result.status == "applied"
                        self._applied_locator = result.locator
                        return result.locator
                created = self._client.create_compose(
                    name=self._compose_name,
                    environment_id=environment.environment_id,
                    compose_file="services: {}\n",
                    app_name=self._compose_name,
                )
                apply_rendered_compose_to_existing(
                    client=self._client,
                    compose_id=created.compose_id,
                    rendered_compose=compose_file,
                )
                self._client.deploy_compose(
                    compose_id=created.compose_id,
                    title="dokploy-wizard gitea reconcile",
                    description="Create Gitea compose app",
                )
                locator = _ComposeLocator(
                    project_id=project.project_id,
                    environment_id=environment.environment_id,
                    compose_id=created.compose_id,
                )
                persist_compose_artifact_hash(
                    state_dir=self._state_dir,
                    service_key=self._compose_name,
                    rendered_compose=compose_file,
                )
                self._applied_locator = locator
                self._created_in_process = True
                return locator
            created_project = self._client.create_project(
                name=self._stack_name,
                description="Managed by dokploy-wizard",
                env=None,
            )
            created_compose = self._client.create_compose(
                name=self._compose_name,
                environment_id=created_project.environment_id,
                compose_file="services: {}\n",
                app_name=self._compose_name,
            )
            apply_rendered_compose_to_existing(
                client=self._client,
                compose_id=created_compose.compose_id,
                rendered_compose=compose_file,
            )
            self._client.deploy_compose(
                compose_id=created_compose.compose_id,
                title="dokploy-wizard gitea reconcile",
                description="Create Gitea compose app",
            )
        except DokployApiError as error:
            raise GiteaError(str(error)) from error
        locator = _ComposeLocator(
            project_id=created_project.project_id,
            environment_id=created_project.environment_id,
            compose_id=created_compose.compose_id,
        )
        persist_compose_artifact_hash(
            state_dir=self._state_dir,
            service_key=self._compose_name,
            rendered_compose=compose_file,
        )
        self._created_in_process = True
        self._applied_locator = locator
        return locator

    def _verify_current_application(self) -> ServiceVerificationResult:
        try:
            bootstrap_state, bootstrap_notes = self.ensure_application_ready(
                secret_key_secret_ref=self._secret_key_secret_ref,
            )
        except GiteaError as error:
            return ServiceVerificationResult(
                service_name=self._compose_name,
                tier="app",
                status="fail",
                detail=str(error),
            )
        # Side effects done, narration owed: hold the notes for the next
        # note-keeping call (see `_take_deferred_bootstrap_notes`).
        self._deferred_bootstrap_notes.extend(bootstrap_notes)
        if not bootstrap_state.bucket_ready or not bootstrap_state.provisioner_ready:
            return ServiceVerificationResult(
                service_name=self._compose_name,
                tier="app",
                status="fail",
                detail="Gitea bucket or provisioner account is not ready.",
            )
        if not bootstrap_state.initialized:
            return ServiceVerificationResult(
                service_name=self._compose_name,
                tier="app",
                status="fail",
                detail="Gitea /api/healthz endpoint is not answering.",
            )
        return ServiceVerificationResult(
            service_name=self._compose_name,
            tier="app",
            status="pass",
            detail="Gitea runtime checks passed.",
        )

    def _verify_current_service(self) -> ServiceVerificationResult:
        is_up = _docker_container_is_up(self._compose_name)
        return ServiceVerificationResult(
            service_name=self._compose_name,
            tier="app",
            status="pass" if is_up else "fail",
            detail=f"Gitea container for '{self._compose_name}' is {'up' if is_up else 'not up'}.",
            evidence_command=["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"],
        )


class _TransientS3Error(RuntimeError):
    """SeaweedFS S3 route not ready yet; bucket provisioning retries."""


@dataclass(frozen=True)
class _CliResult:
    ok: bool
    output: str



def weld_casdoor_login_links(*, stack_name: str) -> list[str]:
    """Weld Casdoor identities onto existing Gitea accounts (DB-side link).

    ADR 0020 correction 14, box-proven at Gitea 28.4: an OIDC login matches a
    person by the ``external_login_user`` row keyed
    ``(external_id, login_source_id)`` where ``external_id`` is the Casdoor
    ``sub`` claim. Correction 20 (pass-6 box) sharpens what that claim IS:
    Casdoor signs ``sub`` from the user row's stored ``id`` column, and
    ``AddUser`` mints a random UUID for any row created without an explicit
    id (object/user.go ``GenerateIdForNewUser`` at v4.35.0) — so console- and
    API-added people, the exact flow the front-door walkthrough tells, carry
    a UUID subject, not ``"<org>/<login>"``. The wizard's own seed pins the
    formula (``_desired_person`` sets ``id``), which is why formula-only
    welding looked green on the deployer roster and bounced the walkthrough
    user straight to ``/user/link_account``. The lane therefore welds BOTH
    shapes for every roster row (the stored id and the formula), and counts
    a person linked only when every candidate row exists. Without a row, an
    already-existing account (every person the provisioner or the spring lane
    created first) bounces to ``/user/link_account``, whose only affordance at
    this pin is a button that re-runs the same unlinked flow — a dead loop,
    and the mobile template hides even the desktop password form. The CLI
    offers no link verb (``admin auth`` only adds/updates/deletes sources), so
    the weld is a direct DB write against the shared-core Postgres, the same
    lane class ``shared_core._run_psql`` rides. The INSERT is guarded twice (a
    NOT EXISTS subquery plus the composite PK) so reruns are silent no-ops,
    and it is SELECT-driven so a missing Gitea account or a missing 'casdoor'
    source simply inserts nothing — the spring lane and the source lane own
    those rows, and the next pass picks the weld up once they exist. Roster
    truth is the Casdoor organization itself: every new human the IdP gains is
    welded by the identity timer within its cadence, no browser hoop.
    """
    organization = stack_name  # the wizard's org name IS the stack name (ADR 0020)
    underscored = stack_name.replace("-", "_")
    service_name = f"{stack_name}-shared-postgres"
    container_id = _find_running_container(service_name)
    if container_id is None:
        return [
            f"Skipped Casdoor identity weld: no running container for '{service_name}'."
        ]
    try:
        databases = _weld_psql(
            container_id,
            "postgres",
            "select datname from pg_database where datname in "
            f"('{underscored}_gitea', '{underscored}_casdoor')",
        )
    except RuntimeError as error:
        return [f"Skipped Casdoor identity weld: {error}"]
    found = {line.strip() for line in databases.splitlines() if line.strip()}
    if f"{underscored}_gitea" not in found or f"{underscored}_casdoor" not in found:
        return ["Skipped Casdoor identity weld: shared-core service databases not found."]
    roster_rows = _weld_psql(
        container_id,
        f"{underscored}_casdoor",
        "select coalesce(id, '')||chr(9)||name||chr(9)||coalesce(email, '')"
        " from \"user\" where owner='" + organization.replace("'", "''") + "'",
    )
    gitea_db = f"{underscored}_gitea"
    welded: list[str] = []
    linked: list[str] = []
    deferred: list[str] = []
    for line in roster_rows.splitlines():
        if line.count("\t") < 2:
            continue
        user_id, _, rest = line.partition("\t")
        login, _, email = rest.partition("\t")
        user_id = user_id.strip()
        login = login.strip()
        if not login or login == "admin":
            continue
        safe_login = login.replace("'", "''")
        formula_id = f"{organization}/{safe_login}"
        # Weld the stored id (the actual sub claim at the pin) AND the
        # formula shape the seed pins — EVERY candidate row independently,
        # so a stale formula-only row (the pre-fix era) can never mask the
        # uuid row a console-born person signs in on (correction 20). A
        # person counts as linked only when all candidate rows exist.
        candidates = list(dict.fromkeys([user_id or formula_id, formula_id]))
        quoted_candidates = [c.replace("'", "''") for c in candidates]
        missing = [
            q for q in quoted_candidates if not _weld_link_exists(container_id, gitea_db, q)
        ]
        if not missing:
            linked.append(login)
            continue
        for quoted_id in missing:
            _weld_psql(
                container_id,
                gitea_db,
                "insert into external_login_user (external_id, user_id, login_source_id,"
                " provider, raw_data, email)"
                f" select '{quoted_id}', u.id, ls.id, 'casdoor', '{{}}',"
                f" '{email.strip().replace("'", "''")}'"
                " from \"user\" u, login_source ls"
                f" where u.name='{safe_login}' and ls.name='casdoor'"
                " and not exists (select 1 from external_login_user e"
                f"  where e.external_id='{quoted_id}' and e.login_source_id=ls.id)",
            )
        # Re-read rather than trust the command tag: `INSERT 0 0` cannot tell a
        # concurrent weld from a Gitea account (or the source row) that is not
        # there yet, and those two answers want different notes.
        if any(_weld_link_exists(container_id, gitea_db, q) for q in quoted_candidates):
            welded.append(login)
        else:
            deferred.append(login)
    notes: list[str] = []
    if welded:
        notes.append(
            "Welded Casdoor identities to Gitea accounts: " + ", ".join(sorted(welded)) + "."
        )
    if deferred:
        notes.append(
            "Casdoor identity weld deferred (account or source row pending): "
            + ", ".join(sorted(deferred))
            + "."
        )
    if not welded and not deferred:
        notes.append("Casdoor identity weld: every roster identity already linked.")
    return notes


def _weld_link_exists(container_id: str, gitea_db: str, external_id: str) -> bool:
    """True when the casdoor-sourced link row for this external id exists."""
    row = _weld_psql(
        container_id,
        gitea_db,
        "select 1 from external_login_user e join login_source ls on ls.id=e.login_source_id"
        f" where e.external_id='{external_id}' and ls.name='casdoor' limit 1",
    )
    return row.strip() == "1"


def _weld_psql(container_id: str, database: str, sql: str) -> str:
    """Run one psql statement as the shared-core superuser (inside its own net)."""
    shell = (
        'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U postgres'
        f" -d {shlex.quote(database)} -v ON_ERROR_STOP=1 -tA -c {shlex.quote(sql)}"
    )
    result = subprocess.run(
        ["docker", "exec", container_id, "sh", "-lc", shell],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"Casdoor identity weld SQL failed: {detail[:160] or 'unknown error'}")
    return result.stdout


def _gitea_cli_exec(service_name: str, args: list[str]) -> _CliResult:
    """Run `gitea <args>` as the rootless user inside the service container."""
    container_id = _find_running_container(service_name)
    if container_id is None:
        return _CliResult(ok=False, output=f"no running container for service '{service_name}'")
    command = [
        "docker",
        "exec",
        "--user",
        _GITEA_RUN_USER,
        container_id,
        "gitea",
        "-c",
        f"{_GITEA_CONFIG_ROOT}/app.ini",
        *args,
    ]
    try:
        result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        return _CliResult(ok=False, output=str(error))
    output = (result.stdout + result.stderr).strip()
    return _CliResult(ok=result.returncode == 0, output=output)


def _auth_source_id(list_output: str, *, name: str) -> int | None:
    """Row id from `gitea admin auth list` (tab-separated ID/Name/Type/Enabled)."""

    for line in list_output.splitlines():
        fields = [field.strip() for field in re.split(r"\t+", line) if field.strip()]
        if len(fields) >= 3 and fields[0].isdigit() and fields[1].lower() == name.lower():
            return int(fields[0])
    return None


def _cli_reports_existing(output: str) -> bool:
    lowered = output.lower()
    return "already exists" in lowered or "is already taken" in lowered or "name is taken" in lowered


def _find_running_container(service_name: str) -> str | None:
    # Dokploy deploys compose apps as their own projects: container names are
    # '{project}-{service}-{replica}' (project carries a random suffix), not the
    # swarm '<service>.<slot>.<task>' shape. The compose service label is the
    # stable identity; the same lookup the in-container CLI lanes have always
    # used (Gitea seeds through it, and FileX health gates on it).
    try:
        result = subprocess.run(
            [
                "docker",
                "ps",
                "--filter",
                f"label=com.docker.compose.service={service_name}",
                "--format",
                "{{.ID}}\t{{.Names}}",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    candidates: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        container_id, _, name = line.partition("\t")
        if container_id.strip() and name.strip():
            candidates.append((container_id.strip(), name.strip()))
    if not candidates:
        return None
    for container_id, name in candidates:
        if name == service_name or name.startswith(f"{service_name}."):
            return container_id
    for container_id, name in candidates:
        if name.endswith(f"-{service_name}-1"):
            return container_id
    return candidates[0][0]


def _resource_id(compose_id: str, kind: str) -> str:
    return f"dokploy-compose:{compose_id}:{kind}"


def _parse_resource_id(resource_id: str, kind: str) -> str | None:
    prefix = "dokploy-compose:"
    if not resource_id.startswith(prefix):
        return None
    _, _, remainder = resource_id.partition(prefix)
    compose_id, separator, tail = remainder.partition(":")
    if not separator or tail != kind or not compose_id:
        return None
    return compose_id


def _pick_environment(project: DokployProjectSummary) -> DokployEnvironmentSummary | None:
    return next((environment for environment in project.environments), None)


def _service_name(stack_name: str) -> str:
    return f"{stack_name}-gitea"


def _data_name(stack_name: str) -> str:
    return f"{stack_name}-gitea-data"


def _secret_key_secret_ref(stack_name: str) -> str:
    return f"{stack_name}-gitea-secret-key"


def _secret_key_value(stack_name: str, secret_key_secret_ref: str) -> str:
    material = f"dokploy-wizard:gitea:{stack_name}:{secret_key_secret_ref}"
    return sha256(material.encode("utf-8")).hexdigest()


def _health_url(hostname: str) -> str:
    return f"https://{hostname}{_GITEA_HEALTH_PATH}"


def _render_compose_file(
    *,
    stack_name: str,
    hostname: str,
    postgres_service_name: str,
    postgres: SharedPostgresAllocation,
    s3_endpoint_url: str,
    bucket: str,
    s3_access_key: str,
    s3_secret_key: str,
    secret_key_secret_ref: str,
    smtp_host: str | None = None,
    smtp_port: int | None = None,
    smtp_from_address: str | None = None,
    oidc_values: Mapping[str, str] | None = None,
) -> RenderedCompose:
    # ADR 0020 rung F: the Casdoor provider block. Lazy import: the casdoor
    # package's seed_config imports dokploy.coder, so dokploy modules keep
    # casdoor off their import tail (planner doctrine).
    from dokploy_wizard.casdoor.clients import (
        GITEA_OIDC_ENV_ORDER,
        GITEA_OIDC_PLACEHOLDER_NAMES,
        GITEA_OIDC_SENSITIVE_KEYS,
    )

    service_name = _service_name(stack_name)
    data_name = _data_name(stack_name)
    health_url = _health_url(hostname)
    db_password_env = "GITEA_DB_PASSWORD"
    secret_key_env = "GITEA_SECRET_KEY"
    s3_access_env = "GITEA_S3_ACCESS_KEY"
    s3_secret_env = "GITEA_S3_SECRET_KEY"
    secret_key_value = _secret_key_value(stack_name, secret_key_secret_ref)
    # Gitea's S3 driver takes a bare host:port and a USE_SSL flag; strip the
    # scheme from the stack endpoint the wizard standardizes on internally.
    s3_host = s3_endpoint_url.split("://", 1)[-1]
    mailer_lines: list[str] = []
    if smtp_host is not None and smtp_port is not None and smtp_from_address is not None:
        # SMTP_ADDR is looked up as a bare hostname — a host:port value fails
        # resolution with "no such host" (measured live). The port belongs in
        # SMTP_PORT.
        mailer_lines = [
            "      GITEA__mailer__ENABLED: 'true'\n",
            f"      GITEA__mailer__SMTP_ADDR: {_yaml_quote(smtp_host)}\n",
            f"      GITEA__mailer__SMTP_PORT: '{smtp_port}'\n",
            f"      GITEA__mailer__FROM: {_yaml_quote(smtp_from_address)}\n",
            "      GITEA__mailer__PROTOCOL: 'smtp'\n",
        ]
    else:
        mailer_lines = ["      GITEA__mailer__ENABLED: 'false'\n"]
    # ADR 0020 rung F: the Casdoor openid-connect provider block. Empty is
    # the local-only render (casdoor off, or a pre-seed box): the exact
    # compose every Gitea had before the flip. The secret pair follows the
    # GITEA_DB_PASSWORD pattern — the env-to-ini key itself carries a hyphen
    # (`openid-connect`), which is not a valid compose interpolation name,
    # so the Dokploy env payload rides the neutral GITEA_CASDOOR_* names and
    # the GITEA__ line interpolates from them. The subsection is deliberately
    # lowercase `casdoor`: it is the provider name in the callback path,
    # /user/oauth2/casdoor/callback, matching the URI the seed lane
    # registered. First-measure (F-checklist): grep the materialized [section
    # name] in app.ini inside the container — if Gitea capitalizes sections
    # the callback spelling shifts and the seed-registered URI needs the
    # reconciliation note; we do not guess it here.
    oidc = oidc_values or {}
    oidc_lines: list[str] = []
    oidc_specs: list[DokployEnvSpec] = []
    for key in GITEA_OIDC_ENV_ORDER:
        value = oidc.get(key, "")
        if value == "":
            continue
        if key in GITEA_OIDC_SENSITIVE_KEYS:
            placeholder = GITEA_OIDC_PLACEHOLDER_NAMES[key]
            oidc_lines.append(f'      {placeholder}: "{_required_placeholder(placeholder)}"\n')
            oidc_lines.append(f'      {key}: "{_required_placeholder(placeholder)}"\n')
            oidc_specs.append(
                _gitea_env_spec(
                    name=placeholder,
                    value=value,
                    target_services=(service_name,),
                    source=f"casdoor-client-{placeholder.lower()}",
                )
            )
        else:
            # Endpoint, claim mapping, and the button text are public.
            oidc_lines.append(f"      {key}: {_yaml_quote(value)}\n")
    compose_file = (
        "services:\n"
        f"  {service_name}:\n"
        f"    image: {_DEFAULT_GITEA_IMAGE}\n"
        "    restart: unless-stopped\n"
        f"    user: {_GITEA_RUN_USER}\n"
        "    environment:\n"
        f"      GITEA__database__DB_TYPE: postgres\n"
        f"      GITEA__database__HOST: {_yaml_quote(f'{postgres_service_name}:5432')}\n"
        f"      GITEA__database__NAME: {_yaml_quote(postgres.database_name)}\n"
        f"      GITEA__database__USER: {_yaml_quote(postgres.user_name)}\n"
        f"      {db_password_env}: \"{_required_placeholder(db_password_env)}\"\n"
        f"      GITEA__database__PASSWD: \"{_required_placeholder(db_password_env)}\"\n"
        "      GITEA__database__SSL_MODE: disable\n"
        f"      GITEA__server__ROOT_URL: {_yaml_quote(f'https://{hostname}/')}\n"
        f"      GITEA__server__SSH_DOMAIN: {_yaml_quote(hostname)}\n"
        f"      GITEA__server__SSH_PORT: '{_DEFAULT_GITEA_SSH_PORT}'\n"
        f"      GITEA__server__SSH_LISTEN_PORT: '{_DEFAULT_GITEA_SSH_PORT}'\n"
        "      GITEA__server__START_SSH_SERVER: 'true'\n"
        "      GITEA__server__LFS_START_SERVER: 'true'\n"
        "      GITEA__server__ENABLE_HEALTHCHECK: 'true'\n"
        "      GITEA__security__INSTALL_LOCK: 'true'\n"
        f"      {secret_key_env}: \"{_required_placeholder(secret_key_env)}\"\n"
        f"      GITEA__security__SECRET_KEY: \"{_required_placeholder(secret_key_env)}\"\n"
        "      GITEA__service__DISABLE_REGISTRATION: 'true'\n"
        # Private by default, opt-in public: new users see only their own
        # visibility options (nothing is force-published), freshly created
        # repos start private, and the explore page is closed to anonymous
        # web. A repo or profile the owner makes public stays public — the
        # point is that nothing leaks before the owner chooses, not that the
        # box is hermetic. (Identities arrive only through Coder's roster,
        # so registration has stayed off since the pack began.)
        "      GITEA__options__DEFAULT_USER_VISIBILITY: private\n"
        "      GITEA__repository__DEFAULT_PRIVATE: 'true'\n"
        "      GITEA__explore__DISABLE_ANONYMOUS_ACCESS: 'true'\n"
        "      GITEA__repository__DEFAULT_BRANCH: main\n"
        # Storage redirection, modern (1.20+) schema measured live on the box:
        # the consumer sections name the driver and their bucket; the shared
        # [storage.minio] section carries the connection with MINIO_-prefixed
        # keys. The pre-1.20 spellings (consumer STORAGE=, unprefixed keys,
        # [minio] section) are silently ignored — attachments fall back to
        # local storage without a word in the log.
        "      GITEA__attachment__STORAGE_TYPE: minio\n"
        f"      GITEA__attachment__MINIO_BUCKET: {_yaml_quote(bucket)}\n"
        "      GITEA__lfs__STORAGE_TYPE: minio\n"
        f"      GITEA__lfs__MINIO_BUCKET: {_yaml_quote(bucket)}\n"
        "      GITEA__storage.minio__STORAGE_TYPE: minio\n"
        f"      GITEA__storage.minio__MINIO_ENDPOINT: {_yaml_quote(s3_host)}\n"
        f"      GITEA__storage.minio__MINIO_LOCATION: {_yaml_quote(GITEA_S3_REGION)}\n"
        "      GITEA__storage.minio__MINIO_PATH_STYLE: 'true'\n"
        "      GITEA__storage.minio__MINIO_USE_SSL: 'false'\n"
        f"      {s3_access_env}: \"{_required_placeholder(s3_access_env)}\"\n"
        f"      GITEA__storage.minio__MINIO_ACCESS_KEY_ID: \"{_required_placeholder(s3_access_env)}\"\n"
        f"      {s3_secret_env}: \"{_required_placeholder(s3_secret_env)}\"\n"
        f"      GITEA__storage.minio__MINIO_SECRET_ACCESS_KEY: \"{_required_placeholder(s3_secret_env)}\"\n"
        + "".join(mailer_lines) + "".join(oidc_lines) +
        "    labels:\n"
        '      traefik.enable: "true"\n'
        f'      traefik.http.routers.{service_name}.entrypoints: "websecure"\n'
        f'      traefik.http.routers.{service_name}.rule: "Host(`{hostname}`)"\n'
        f'      traefik.http.routers.{service_name}.middlewares: "{service_name}-forwarded-https"\n'
        f'      traefik.http.routers.{service_name}.tls: "true"\n'
        f'      traefik.http.routers.{service_name}.tls.certresolver: letsencrypt\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Proto: "https"\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Host: "{hostname}"\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Port: "443"\n'
        f'      traefik.http.services.{service_name}.loadbalancer.server.port: "{_DEFAULT_GITEA_PORT}"\n'
        "    volumes:\n"
        f"      - {data_name}:{_GITEA_DATA_ROOT}\n"
        f"      - {data_name}:{_GITEA_CONFIG_ROOT}\n"
        "    expose:\n"
        f"      - '{_DEFAULT_GITEA_PORT}'\n"
        f"      - '{_DEFAULT_GITEA_SSH_PORT}'\n"
        "    networks:\n"
        "      - default\n"
        "      - dokploy-network\n"
        "      - shared\n"
        "volumes:\n"
        f"  {data_name}:\n"
        "networks:\n"
        "  dokploy-network:\n"
        "    external: true\n"
        # The shared overlay is created by the shared-core compose; attached
        # here (external) so Coder workspaces can reach the git remote at
        # http://{stack}-gitea:3000 over the private network.
        "  shared:\n"
        "    external: true\n"
        f"    name: {stack_name}-shared\n"
        f"# Managed health endpoint: {health_url}\n"
    )
    return RenderedCompose(
        compose_file=compose_file,
        env_specs=(
            _gitea_env_spec(
                name=db_password_env,
                value=_gitea_db_password(postgres),
                target_services=(service_name,),
                source="gitea-postgres-password",
            ),
            _gitea_env_spec(
                name=secret_key_env,
                value=secret_key_value,
                target_services=(service_name,),
                source="gitea-secret-key",
            ),
            _gitea_env_spec(
                name=s3_access_env,
                value=s3_access_key,
                target_services=(service_name,),
                source="gitea-s3-access-key",
            ),
            _gitea_env_spec(
                name=s3_secret_env,
                value=s3_secret_key,
                target_services=(service_name,),
                source="gitea-s3-secret-key",
            ),
            *oidc_specs,
        ),
    )


def _gitea_env_spec(
    *, name: str, value: str, target_services: tuple[str, ...], source: str
) -> DokployEnvSpec:
    return DokployEnvSpec(
        variable=DokployEnvVar(name=name, value=value, sensitive=True, source=source),
        owner="gitea",
        target_services=target_services,
        placeholder=_required_placeholder(name),
        required=True,
    )


def _gitea_db_password(postgres: SharedPostgresAllocation) -> str:
    # The shared-core init script provisions every per-pack role with the one
    # shared service password (overlay-only network, no host publish). Gitea
    # matches that literal rather than inventing a second secret.
    del postgres
    return _GITEA_SHARED_DB_PASSWORD


def _required_placeholder(name: str) -> str:
    return f"${{{name}:?{name} is required}}"


def _yaml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _json_or_none(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8", "ignore"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _https_context():
    import ssl

    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _local_https_health_check(url: str) -> bool:
    parsed = parse.urlsplit(url)
    if not parsed.hostname:
        return False
    request_path = parsed.path or "/"
    if parsed.query:
        request_path = f"{request_path}?{parsed.query}"
    req = urlrequest.Request(
        f"https://127.0.0.1{request_path}",
        headers={"Host": parsed.hostname},
        method="GET",
    )
    try:
        with urlrequest.urlopen(req, timeout=15, context=_https_context()):  # noqa: S310
            return True
    except urlerror.HTTPError:
        return False
    except (urlerror.URLError, TimeoutError):
        return False


def _wait_for_local_https_health(
    url: str, *, attempts: int = 12, delay_seconds: float = 5.0
) -> bool:
    for attempt in range(attempts):
        if _local_https_health_check(url):
            return True
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    return False


def _docker_container_is_up(service_name: str) -> bool:
    return _find_running_container(service_name) is not None


__all__ = ["DokployGiteaBackend"]
