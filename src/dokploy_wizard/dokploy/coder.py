# mypy: ignore-errors
# ruff: noqa: E501
"""Dokploy-backed Coder runtime backend."""

from __future__ import annotations

import base64
import dataclasses
import datetime
import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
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
from dokploy_wizard.dokploy.container_resolution import resolve_compose_container_name
from dokploy_wizard.dokploy.env_spec import DokployEnvSpec, DokployEnvVar, RenderedCompose
from dokploy_wizard.dokploy.filex import FILEX_SHARED_FOLDERS_DEFAULT, parse_shared_folders
from dokploy_wizard.identity import display_name_from_email, username_from_email
from dokploy_wizard.litellm.admin import (
    LITELLM_USER_ROLE_ADMIN,
    LITELLM_USER_ROLE_INTERNAL,
    WORKSPACE_KEY_DENY_MODEL,
    WORKSPACE_KEY_GRANTED_MODELS,
    LiteLLMAdminApi,
    LiteLLMGatewayManager,
    LiteLLMUserAssignment,
)
from dokploy_wizard.litellm.model_catalog import DEFAULT_LOCAL_CANONICAL_ALIAS
from dokploy_wizard.packs.coder import (
    CoderError,
    CoderResourceRecord,
    coder_identity_timer_resource,
)
from dokploy_wizard.state import load_state_dir
from dokploy_wizard.state.models import (
    FilexProvisionerState,
    GiteaProvisionerState,
    OwnedResource,
)
from dokploy_wizard.verification import make_verification_result, redact_text

if TYPE_CHECKING:
    # The seed-lane types ride the identity-pivot seams as forward refs only:
    # dokploy_wizard.casdoor imports this module (via seed_config), so a
    # top-level runtime import here would be a cycle.
    from dokploy_wizard.casdoor.seed import CasdoorRuntimeApi, CasdoorSeedConfig
    from dokploy_wizard.state.models import CoderWizardTokenDocument


class DokployCoderApi(Protocol):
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


_DEFAULT_AI_DEFAULT_PROVIDER = "opencode-go"
_DEFAULT_AI_DEFAULT_MODEL = "deepseek-v4.1-flash"
_DEFAULT_HERMES_INFERENCE_PROVIDER = "dokploy-litellm"
_DEFAULT_HERMES_MODEL = "opencode-go/deepseek-v4.1-flash"
# The Hermes Desktop tile serves the browser-hosted Desktop, which merged upstream on
# 2026-10-25 and has not shipped in a release yet, so that workspace tracks the channel
# carrying it. Anything older has no `hermes webapp` at all.
_DEFAULT_HERMES_DESKTOP_CHANNEL = "main"
_HERMES_CHANNEL_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9._-]*")
_DEFAULT_AI_DEFAULT_BASE_URL = "https://opencode.ai/zen/go/v1"
_DEFAULT_LITELLM_INTERNAL_PORT = 4000
_COPILOT_BYOK_SETTING_KEY = "github.copilot.chat.customOAIModels"
_COPILOT_BYOK_PROVIDER_LABEL = "Dokploy LiteLLM"
_COPILOT_BYOK_CHAT_ONLY_LIMITATION = (
    "Official Copilot BYOK models apply to VS Code chat and agents only; "
    "inline completions still use Copilot-managed models."
)
_CODER_STATE_REQUIRED_FOR_MODIFY = frozenset({"applied-state.json", "ownership-ledger.json"})
# Coder enforces this on templates, workspaces, and agent names alike, and the CLI only
# says so after the template has already been packaged and the push attempted.
_CODER_MAX_NAME_LENGTH = 32



class DokployCoderBackend:
    def __init__(
        self,
        *,
        api_url: str,
        api_key: str,
        stack_name: str,
        hostname: str,
        wildcard_hostname: str,
        admin_email: str,
        admin_password: str,
        postgres_service_name: str,
        postgres: SharedPostgresAllocation,
        ai_default_provider: str = _DEFAULT_AI_DEFAULT_PROVIDER,
        ai_default_model: str = _DEFAULT_AI_DEFAULT_MODEL,
        hermes_inference_provider: str = _DEFAULT_HERMES_INFERENCE_PROVIDER,
        hermes_model: str = _DEFAULT_HERMES_MODEL,
        hermes_desktop_channel: str = _DEFAULT_HERMES_DESKTOP_CHANNEL,
        ai_default_base_url: str = _DEFAULT_AI_DEFAULT_BASE_URL,
        ai_default_api_key: str | None = None,
        workspace_issuer_api_key: str | None = None,
        litellm_allow_new_users: bool = False,
        litellm_allowed_users: tuple[str, ...] = (),
        collaborator_passwords: Mapping[str, str] | None = None,
        filex_provisioner: FilexProvisionerState | None = None,
        gitea_provisioner: GiteaProvisionerState | None = None,
        gitea_hostname: str = "",
        filex_hostname: str = "",
        filex_shared_folders: str = "",
        # ADR 0018 addendum (2026-12-10): the S3 backend identity used to
        # materialize each person's `Private-<login>` storage in the identity
        # lane (same bucket, prefix `private/<login>`). Empty triple = the
        # private lane stays inert (legacy tests, packs-off renders).
        s3_endpoint_url: str = "",
        s3_access_key: str = "",
        s3_secret_key: str = "",
        workspace_sudo_password: bool = False,
        # ADR 0020 rung F: synthesized Casdoor OIDC env values for this
        # surface (casdoor/clients.federated_surface_values). Empty is the
        # local-only render — and empty at construction is the NORMAL fresh-
        # install case, because the seed lane runs mid-pass inside shared-core
        # (which applies before every pack): like the FileX/Gitea provisioner
        # documents above, the map is re-read from the state directory at
        # compose render time, so the flip bakes in the same pass that seeds.
        oidc_env: Mapping[str, str] | None = None,
        # The shared-core casdoor plan's hostname ("" = not planned) and the
        # stack root domain — the inputs the render-time re-read needs.
        casdoor_hostname: str = "",
        casdoor_front_door: bool = False,
        # ADR 0029 cutover trust: while CF_ACME_STAGING is on, the compose
        # mounts the staging CA bundle and pins SSL_CERT_FILE (see
        # _render_compose_file). The classifier folds this phase on the flip.
        acme_staging: bool = False,
        image_ref: str = "ghcr.io/coder/coder:v2.40.1",
        root_domain: str = "",
        # ADR 0020 rung F roster pivot: the seed-lane input + an Api to run
        # it with. Present = the identity lanes read the ROSTER from the IdP
        # org (carrying declared people in first); absent = today's behavior
        # (Coder is the roster authority).
        casdoor_seed: "CasdoorSeedConfig | None" = None,
        casdoor_api: "CasdoorRuntimeApi | None" = None,
        litellm_admin_api: LiteLLMAdminApi | None = None,
        state_dir: Path = Path(".dokploy-wizard-state"),
        client: DokployCoderApi | None = None,
    ) -> None:
        self._stack_name = stack_name
        self._compose_name = _service_name(stack_name)
        self._hostname = hostname
        self._wildcard_hostname = wildcard_hostname
        self._acme_staging = bool(acme_staging)
        self._admin_email = admin_email
        self._admin_password = admin_password
        self._postgres_service_name = postgres_service_name
        self._postgres = postgres
        self._ai_default_provider = ai_default_provider.strip() or _DEFAULT_AI_DEFAULT_PROVIDER
        self._ai_default_model = _normalize_ai_default_model(ai_default_model)
        self._hermes_inference_provider = (
            hermes_inference_provider.strip() or _DEFAULT_HERMES_INFERENCE_PROVIDER
        )
        self._hermes_model = _normalize_hermes_model_ref(hermes_model)
        self._hermes_desktop_channel = _normalize_hermes_channel(hermes_desktop_channel)
        self._ai_default_base_url = ai_default_base_url
        self._ai_default_api_key = ai_default_api_key
        # Lets each Coder workspace mint its own LiteLLM child key at startup
        # (see the template MINTPY block); None keeps the shared baked key.
        self._workspace_issuer_api_key = workspace_issuer_api_key
        # Per-user model access policy baked into the template's MINTPY lane:
        # who may mint a key carrying the operator's models. The seeded admin
        # login is always exempt and is derived from `admin_email` below.
        self._litellm_allow_new_users = bool(litellm_allow_new_users)
        self._litellm_allowed_users = tuple(
            user.strip().lower() for user in litellm_allowed_users if user.strip()
        )
        # Declared per-person passwords from CODER_COLLABORATOR_PASSWORD_*
        # (ADR 0016): login -> secret, roster-agnostic here — the lanes filter
        # against the live roster and the typo catcher reports the misses.
        self._collaborator_passwords = {
            str(login).strip().lower(): value
            for login, value in (collaborator_passwords or {}).items()
            if str(login).strip() and value != ""
        }
        # When the FileX pack reconciled, its provisioner account rides into the
        # template so every workspace boot can materialize the owner's account
        # and per-(user, workspace) credentials; None keeps ~/shared unmounted.
        self._filex_provisioner = filex_provisioner
        # The Gitea pack reconciles before Coder too, so its provisioner token
        # can ride into the template (GITEAPROV boot lane) and the coder phase
        # can run the identity sync (deleted-user disable / return re-enable).
        self._gitea_provisioner = gitea_provisioner
        self._gitea_hostname = gitea_hostname
        # One-ID lanes: the coder phase pre-stands each roster person's FileX
        # account and gateway user, so identities exist before first boot.
        # Empty hostname / absent api (packs off, no key material) makes each
        # lane quietly inert.
        self._filex_hostname = filex_hostname
        # ADR 0018: the folder:group config rides into the template so the
        # boot lane gates each ~/shared[-name] mount on the person's FileX
        # group membership. The raw string is passed through (the lane parses
        # it with the same fallbacks as `parse_shared_folders`).
        self._filex_shared_folders = filex_shared_folders or FILEX_SHARED_FOLDERS_DEFAULT
        self._s3_endpoint_url = s3_endpoint_url
        self._s3_access_key = s3_access_key
        self._s3_secret_key = s3_secret_key
        # ADR 0019: default-OFF typed-sudo toggle. Off (the doctrine) means no
        # stack password anywhere in the bake; on bakes it once so the boot
        # lane can chpasswd + flip sudoers and pipe the value it holds.
        self._workspace_sudo_password = bool(workspace_sudo_password)
        self._oidc_env = dict(oidc_env or {})
        self._casdoor_hostname = casdoor_hostname
        self._casdoor_front_door = casdoor_front_door
        self._image_ref = image_ref
        # Set when this process minted the wizard API token, so the phase
        # re-applies the compose once (delivering CODER_DISABLE_PASSWORD_AUTH
        # in the SAME pass instead of waiting for the next modify).
        self._wizard_token_minted = False
        # Set when THIS pass flipped a Coder login row to the door's login
        # type. The token document's `owner_login_type` claim can lag the
        # flip by a pass (box-measured, proof run 7: the refresh probe rides
        # `/users/me`, whose answer on the pinned version does not always
        # carry the field, and the re-mint lane records the LOGIN SESSION's
        # type — a password session, minted before the flip ran). The flip
        # itself is the stronger fact, so the deferral honors the latch
        # directly: a pass that just converted the rows never defers on a
        # claim it has not yet managed to re-measure.
        self._door_rows_converted = False
        self._root_domain = root_domain
        self._litellm_admin_api = litellm_admin_api
        self._state_dir = state_dir
        self._casdoor_seed = casdoor_seed
        self._casdoor_api = casdoor_api
        self._client = client or make_token_client(api_url=api_url, api_key=api_key)
        self._applied_locator: _ComposeLocator | None = None
        self._created_in_process = False
        # The exact render the in-process create or a mid-pass re-push sent
        # to Dokploy (run 8): `_apply_compose_render` no-ops a second call
        # only while the render matches this byte-for-byte.
        self._in_process_render: RenderedCompose | None = None
        # Protocol member (`CoderBackend.apply_time_owned_resources`): set
        # inside `ensure_application_ready`; initialized empty so the engine
        # harvest before any apply reads as "nothing claimed", not an
        # AttributeError.
        self._apply_time_owned_resources: list[OwnedResource] = []

    def _federated_oidc_values(self) -> Mapping[str, str]:
        """The Casdoor OIDC env block to render, re-reading state when needed.

        Same mid-run convergence as the FileX/Gitea provisioner documents:
        lifecycle builds backends up front, but on a fresh install the seed
        lane only writes casdoor-clients.json later, inside the shared-core
        phase. An empty build-time map is therefore re-read from the state
        directory at compose render time, so the same process bakes the flip;
        a box that never federates keeps rendering the pre-ADR-0020 compose.

        Front-door deferral (ADR 0020 addendum): CODER_DISABLE_PASSWORD_AUTH
        only ships once (a) the wizard's API-token document exists in state —
        the flag welds the password door shut for EVERYONE (userauth.go at
        v2.40.1: postLogin rejects owners included, answering 401 "Incorrect
        email or password." — box-measured 2026-12-10), so a render ordering where
        the flag deploys before the first mint would lock the lane that owns
        the mint — and (b) the owner account no longer carries the `password`
        login type. Box-measured on the second flip: a legacy password-typed
        account answering the OIDC callback bounces "Incorrect login type"
        (coder refuses to silently re-type an account), so closing the
        password door before the rows convert would trap the human owner
        outside the box they own. ADR 0020 correction 21 removed the manual
        half of that doctrine: `ensure_application_ready` converts every
        casdoor-roster row DB-side (and the identity timer re-runs the same
        conversion every tick), then re-measures the stored token's login
        type — so the deferral lifts from the rows' real state, the flag
        ships in the SAME pass as the conversion, and a row that ever drifts
        back to `password` re-converts and re-shields the form on the next
        pass. The lock is the pass itself, not a one-time browser visit.
        """
        # Box-measured roster pass (ADR 0020): the re-read must fire on
        # "my surface's rows are missing", not on "the map is empty" — an
        # already-seeded box hands the build a snapshot that is non-empty
        # yet lacks the NEWLY enabled surface, and the empty-check let the
        # door silently drop out of the render. The seed document is
        # re-read at render time and wins; the build-time snapshot is the
        # fallback only while the document has nothing for this surface
        # (and is the whole story for injected values in unit tests).
        from dokploy_wizard.casdoor.clients import federated_surface_values

        self._oidc_env = (
            federated_surface_values(
                self._state_dir,
                casdoor_planned=self._casdoor_hostname != "",
                casdoor_hostname=self._casdoor_hostname,
                root_domain=self._root_domain,
                enabled_packs=("coder",),
                front_door=self._casdoor_front_door,
            )
            or self._oidc_env
        )
        values = dict(self._oidc_env)
        from dokploy_wizard.casdoor.clients import CODER_DISABLE_PASSWORD_AUTH_KEY
        from dokploy_wizard.state.store import load_coder_wizard_token

        if values.get(CODER_DISABLE_PASSWORD_AUTH_KEY):
            document = load_coder_wizard_token(self._state_dir)
            if document is None or (
                document.owner_login_type != "oidc" and not self._door_rows_converted
            ):
                # Fail-closed on the door and fail-safe on the human: any
                # unmeasured or password-typed owner keeps the form visible —
                # unless THIS pass flipped the rows itself (run 7, box-measured:
                # the claim lags the flip one pass, and the lag starved the
                # weld the pass had already earned).
                values.pop(CODER_DISABLE_PASSWORD_AUTH_KEY)
            elif document.password_door_shipped and _coder_password_auth_enabled(
                hostname=self._hostname
            ):
                # A `shipped` claim lives in a file; the weld lives on the
                # box, and `proof --fresh` measured the two disagreeing (box,
                # 2026-12-11): the destroy-data pass rebuilt Coder's database
                # under a state directory that survived, the stale claim
                # rendered the flag into the NEW server's first apply, and
                # the fresh box booted welded before any lane could re-mint
                # the token the old file still pointed at — the password
                # lane to re-mint died on its own 403 (empty body). The live
                # capability door outranks the file: drop the flag for this
                # render and clear the claim, so the same-pass conversion
                # re-earns the weld through the open door.
                values.pop(CODER_DISABLE_PASSWORD_AUTH_KEY)
                self._clear_password_door_shipped_claim()
        return values

    def _coder_session_token(self) -> str:
        """The admin credential the wizard's own Coder calls ride (ADR 0020).

        Password login while the door exists; the stored personal API token
        once the front door has shipped it (or is shipping it this pass).
        The ladder lives in `_resolve_coder_session` — the same code the
        identity-timer lane runs, so a token revoked server-side (box-measured:
        `/users/logout` with a personal API key DELETES the key) heals the same
        way on a five-minute pass as on a modify.
        """
        token, minted, _logout = _resolve_coder_session(
            hostname=self._hostname,
            state_dir=self._state_dir,
            admin_email=self._admin_email,
            admin_password=self._admin_password,
            front_door=self._casdoor_front_door,
        )
        if minted:
            self._wizard_token_minted = True
        return token

    def _door_flag_owed(self) -> bool:
        """True when this pass must (re-)apply to ship CODER_DISABLE_PASSWORD_AUTH.

        The flag is owed exactly when the render carries it — the deferral in
        `_federated_oidc_values` has lifted (token document minted, owner row
        reads `oidc`) — and it has never shipped (`password_door_shipped`
        unset; `_mark_password_door_shipped` writes that the first time Dokploy
        accepts a render carrying the flag). A box already welded answers
        False, so converged passes stay noops; a box whose rows were just
        converted answers True and the flag ships in that same pass.
        """
        if not self._casdoor_front_door:
            return False
        from dokploy_wizard.casdoor.clients import CODER_DISABLE_PASSWORD_AUTH_KEY
        from dokploy_wizard.state.store import load_coder_wizard_token

        if CODER_DISABLE_PASSWORD_AUTH_KEY not in self._federated_oidc_values():
            # The render is not inert: it live-verifies the shipped claim and
            # may have JUST stripped the flag while clearing that stale claim
            # (run 7, box-measured — the owed check's own render killed the
            # debt it was checking, and the cold box never re-welded). One
            # re-render asks the question honestly: a claim this call cleared
            # leaves the flag on the next render, and the debt is honored.
            if CODER_DISABLE_PASSWORD_AUTH_KEY not in self._federated_oidc_values():
                return False
        document = load_coder_wizard_token(self._state_dir)
        return document is None or not document.password_door_shipped

    def _filex_provisioner_state(self) -> FilexProvisionerState | None:
        """The provisioner record to bake, re-reading state when needed.

        Lifecycle builds every backend up front, but the FileX phase runs (and
        creates its provisioner document) before the Coder phase in the same
        process. A backend constructed earlier would otherwise push a template
        with no door and only gain the mount on a second pass, so the document
        is re-read from the state directory at push time.
        """
        if self._filex_provisioner is None:
            from dokploy_wizard.state.store import load_filex_provisioner

            self._filex_provisioner = load_filex_provisioner(self._state_dir)
        return self._filex_provisioner

    def _filex_internal_url(self) -> str:
        """Workspace-reachable FileX base URL, or empty when the pack is off.

        The service rides the shared overlay (see the FileX pack compose), so
        the service DNS name answers from inside any workspace; the S3 door the
        ~/shared mount rides lives at {url}/s3.
        """
        if self._filex_provisioner_state() is None:
            return ""
        # The FileX pack's service name is its own ({stack}-filex); the local
        # _service_name here belongs to the Coder pack.
        return f"http://{self._stack_name}-filex:{_FILEX_INTERNAL_PORT}"

    def _gitea_provisioner_state(self) -> GiteaProvisionerState | None:
        """The Gitea provisioner record, re-reading state when needed.

        Same mid-run convergence as the FileX document: the Gitea phase seeds
        its provisioner before the Coder phase pushes the template in the same
        process, so the document is re-read from the state directory at push
        time instead of only at backend construction.
        """
        if self._gitea_provisioner is None:
            from dokploy_wizard.state.store import load_gitea_provisioner

            self._gitea_provisioner = load_gitea_provisioner(self._state_dir)
        return self._gitea_provisioner

    def _gitea_internal_url(self) -> str:
        """Workspace-reachable Gitea base URL, or empty when the pack is off.

        The compose exposes 3000 on the shared overlay (external network), so
        the service DNS name answers from inside any workspace.
        """
        if self._gitea_provisioner_state() is None:
            return ""
        return f"http://{self._stack_name}-gitea:{_GITEA_INTERNAL_PORT}"

    def _sync_gitea_identities(
        self, session_token: str, coder_users: Mapping[str, str] | None = None
    ) -> list[str]:
        """Align Gitea wizard-sprung accounts with the Coder user roster.

        Ownership lives in the state ledger (`gitea-identities.json`): Gitea's
        admin list cannot tell a wizard account from a manual one once emails
        carry real values, and Coder deleted users are unqueryable (measured),
        so the ledger is the only durable "this account is mine" signal. The
        sync claims every Gitea row whose username and primary email match a
        current Coder user, tracks it, and only ever flips accounts it knows.
        Missing accounts spring here too (pre-flight create), so a new person
        can sign into Gitea before their first workspace boot; declared
        collaborator passwords (ADR 0016) seed those creates and align the
        standing rows.
        """
        provisioner = self._gitea_provisioner_state()
        if provisioner is None or not self._gitea_hostname:
            return []
        return _gitea_identity_lane(
            state_dir=self._state_dir,
            coder_hostname=self._hostname,
            session_token=session_token,
            gitea_hostname=self._gitea_hostname,
            provisioner=provisioner,
            coder_users=coder_users,
            password=self._admin_password,
            collaborator_passwords=self._collaborator_passwords_for(coder_users),
            stack_name=self._stack_name,
        )

    def _collaborator_passwords_for(
        self, coder_users: Mapping[str, str] | None
    ) -> dict[str, str]:
        """Declared passwords intersected with the live roster (if one is known).

        The backend holds every declared login (env keys are static); the
        lanes key off the roster, so the intersection is computed at call
        time — and when a caller hands no roster (the fallback-fetch lanes)
        every declaration rides and the roster read filters it downstream.
        """
        if coder_users is None:
            return dict(self._collaborator_passwords)
        return {
            login: value
            for login, value in sorted(self._collaborator_passwords.items())
            if login in coder_users
        }

    def _sync_filex_identities(
        self,
        coder_users: Mapping[str, str],
        casdoor_groups: Mapping[str, set[str]] | None = None,
    ) -> list[str]:
        """Pre-stand each roster person's FileX account (one-ID plan).

        The boot lane keeps its adopt-or-create rules untouched; this pass
        only removes the surprise of a first boot with no account at all.
        Declared collaborator passwords (ADR 0016) seed those creates and
        align the standing rows. Inert when the pack is off (no provisioner
        document, no hostname).
        """
        provisioner = self._filex_provisioner_state()
        if provisioner is None or not self._filex_hostname:
            return []
        return _sync_filex_identities(
            hostname=self._filex_hostname,
            provisioner_token=provisioner.token,
            coder_users=coder_users,
            password=self._admin_password,
            collaborator_passwords=self._collaborator_passwords_for(coder_users),
            s3_endpoint_url=self._s3_endpoint_url,
            s3_access_key=self._s3_access_key,
            s3_secret_key=self._s3_secret_key,
            shared_gate_group=parse_shared_folders(self._filex_shared_folders)[0][1],
            casdoor_groups=casdoor_groups,
        )

    def _sync_litellm_identities(self, coder_users: Mapping[str, str]) -> list[str]:
        """Upsert each roster person as a gateway user (one-ID plan).

        Every login gets `user_id=<login>`, the person's real email, the lane
        password (declared collaborator password when set, else the stack
        password), and `internal_user` — the deployer's own login alone rides
        `proxy_admin`. Workspace keys can attribute to the row from
        the first mint because the row predates the boot.
        """
        if self._litellm_admin_api is None or not coder_users:
            return []
        return _litellm_identity_lane(
            coder_users=coder_users,
            admin_email=self._admin_email,
            password=self._admin_password,
            api=self._litellm_admin_api,
            collaborator_passwords=self._collaborator_passwords_for(coder_users),
            group_team_id=(
                f"{self._stack_name}/litellm" if self._casdoor_front_door else None
            ),
        )

    @property
    def apply_time_owned_resources(self) -> tuple[OwnedResource, ...]:
        """Ledger rows for host resources claimed during this apply.

        The identity timer units are installed from inside
        `ensure_application_ready`, but the coder ledger is rebuilt by the
        engine after the apply returns — so the engine harvests this tuple
        and folds it into `build_coder_ledger` (a mid-apply direct ledger
        write would be clobbered by that rebuild). Initialized empty in the
        constructor so reads before any apply return no rows.
        """
        return tuple(self._apply_time_owned_resources)

    def get_service(self, resource_id: str) -> CoderResourceRecord | None:
        compose_id = _parse_resource_id(resource_id, "service")
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return CoderResourceRecord(
            resource_id=resource_id, resource_name=_service_name(self._stack_name)
        )

    def find_service_by_name(self, resource_name: str) -> CoderResourceRecord | None:
        if resource_name != _service_name(self._stack_name):
            return None
        if self._created_in_process:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return CoderResourceRecord(
            resource_id=_resource_id(locator.compose_id, "service"), resource_name=resource_name
        )

    def create_service(self, **kwargs: object) -> CoderResourceRecord:
        resource_name = str(kwargs["resource_name"])
        hostname = str(kwargs["hostname"])
        wildcard_hostname = str(kwargs["wildcard_hostname"])
        postgres_service_name = str(kwargs["postgres_service_name"])
        postgres = kwargs["postgres"]
        data_resource_name = str(kwargs["data_resource_name"])
        if resource_name != _service_name(self._stack_name):
            raise CoderError("Coder service name does not match the active Dokploy plan.")
        if hostname != self._hostname or wildcard_hostname != self._wildcard_hostname:
            raise CoderError("Coder hostnames no longer match the active Dokploy plan.")
        if postgres_service_name != self._postgres_service_name or postgres != self._postgres:
            raise CoderError("Coder postgres inputs no longer match the active Dokploy plan.")
        if data_resource_name != _data_name(self._stack_name):
            raise CoderError("Coder data resource name does not match the active Dokploy plan.")
        locator = self._ensure_compose_applied()
        return CoderResourceRecord(
            resource_id=_resource_id(locator.compose_id, "service"), resource_name=resource_name
        )

    def update_service(self, **kwargs: object) -> CoderResourceRecord:
        kwargs.pop("resource_id", None)
        return self.create_service(**kwargs)

    def get_persistent_data(self, resource_id: str) -> CoderResourceRecord | None:
        compose_id = _parse_resource_id(resource_id, "data")
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return CoderResourceRecord(
            resource_id=resource_id, resource_name=_data_name(self._stack_name)
        )

    def find_persistent_data_by_name(self, resource_name: str) -> CoderResourceRecord | None:
        if resource_name != _data_name(self._stack_name):
            return None
        if self._created_in_process:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return CoderResourceRecord(
            resource_id=_resource_id(locator.compose_id, "data"), resource_name=resource_name
        )

    def create_persistent_data(self, resource_name: str) -> CoderResourceRecord:
        if resource_name != _data_name(self._stack_name):
            raise CoderError("Coder data name does not match the active Dokploy plan.")
        locator = self._ensure_compose_applied()
        return CoderResourceRecord(
            resource_id=_resource_id(locator.compose_id, "data"), resource_name=resource_name
        )

    def check_health(self, *, service: CoderResourceRecord, url: str) -> bool:
        del service
        if _local_https_health_check(url):
            return True
        if _public_https_health_check(url):
            return True
        if self._created_in_process:
            return _wait_for_public_https_health(url)
        return False

    def ensure_application_ready(self) -> tuple[str, ...]:
        notes: list[str] = []
        if self._created_in_process:
            _wait_for_coder_bootstrap_api_ready(self._hostname)
        bootstrap_ready = False
        if not self._created_in_process:
            bootstrap_ready = self._verify_current_compose_application().passed
        first_user_provisioned = False
        if not bootstrap_ready and not _coder_first_user_exists(self._hostname):
            _create_coder_first_user(
                hostname=self._hostname,
                email=self._admin_email,
                password=self._admin_password,
            )
            first_user_provisioned = True
            notes.append(f"Provisioned initial Coder admin for '{self._admin_email}'.")
        session_token = self._coder_session_token()
        # ADR 0020 correction 21 — the door lock, read BEFORE the re-apply
        # decision below. The Casdoor org is the roster of who may hold a
        # Coder row, so every password-typed roster row is converted to the
        # OIDC login type here, on the shared Postgres, and the token
        # document is re-measured so the deferral in `_federated_oidc_values`
        # lifts from the rows' real state: the password form ships away in
        # THIS pass instead of waiting on a manual browser conversion. The
        # roster read here is the one read the identity lanes below consume
        # unchanged.
        casdoor_roster, casdoor_groups, casdoor_notes = _casdoor_identity_pass(
            state_dir=self._state_dir,
            api=self._casdoor_api,
            seed=self._casdoor_seed,
        )
        notes.extend(casdoor_notes)
        if casdoor_roster is not None and self._casdoor_front_door:
            converted = _convert_coder_door_login_types(
                stack_name=self._stack_name,
                casdoor_roster=casdoor_roster,
            )
            notes.extend(converted)
            if any(note.startswith("Converted Coder") for note in converted):
                # The flip is the fact; the document's claim is only its
                # shadow, and the shadow lags (run 7). Latch it so every
                # render of this pass — and the shipping decision below —
                # reads the rows' real state.
                self._door_rows_converted = True
                _refresh_coder_token_login_type(
                    state_dir=self._state_dir,
                    hostname=self._hostname,
                    session_token=session_token,
                )
        from dokploy_wizard.casdoor.clients import CODER_DISABLE_PASSWORD_AUTH_KEY

        if self._wizard_token_minted or self._door_flag_owed():
            # The flag is owed the moment the render carries it (the token
            # document was minted just now and/or the conversion above
            # flipped the rows) and it has never shipped: one re-apply
            # delivers it inside this same pass. A cold box with a stale
            # `shipped` claim from a destroyed server takes the same route —
            # the first render's live-verify dropped the flag and cleared the
            # claim (proof --fresh, box-measured), the password lane re-mints
            # through the open door, and this branch re-earns the weld in
            # this pass.
            #
            # The shipping decision is evaluated AFTER the owed check, never
            # before it (the repair pass, box-measured): when the owed check's
            # own render live-verifies a stale shipped claim it strips the
            # flag from that render (correct) — and a decision computed
            # before the check would read "not shipping", skip the settle
            # gate, and then watch the mark write `shipped` onto a deploy the
            # gate never confirmed. After the check the claim is cleared, so
            # this render is the one _ensure_compose_applied below delivers.
            door_shipping = CODER_DISABLE_PASSWORD_AUTH_KEY in self._federated_oidc_values()
            self._wizard_token_minted = False
            notes.append(
                "Re-applying the Coder compose to weld the front door "
                "(CODER_DISABLE_PASSWORD_AUTH): the Casdoor button is the only way in."
            )
            self._ensure_compose_applied()
            # The re-apply restarts the server with the flag baked in; the
            # rest of this pass drives it through the stored token, so the
            # same bootstrap wait the fresh install rides applies here.
            _wait_for_coder_bootstrap_api_ready(self._hostname)
            if door_shipping:
                # The compose really changed (this is the shipping pass), so
                # Dokploy is rolling the service asynchronously — box-taught
                # on the correction-21 deploy: the next in-container CLI lane
                # exec'd into the dying task and died on an empty-stderr
                # secret upsert. Do not proceed until the RUNNING server
                # itself answers with the door welded — and until the weld
                # HOLDS through a settle window (the fourth proof pass
                # measured a queued un-welded deploy landing ~40s late and
                # re-opening the door behind the flag; the re-arm re-runs
                # the stored content so the weld lands last).
                rearms = _wait_for_password_door_welded(
                    hostname=self._hostname, rearm=self._redeploy_coder_compose
                )
                if rearms:
                    notes.append(
                        f"Coder door settle: re-armed the stored deploy {rearms}x "
                        "after a queued revision re-opened the password form."
                    )
            session_token = self._coder_session_token()
        container_name = _coder_container_name(_service_name(self._stack_name))
        if container_name is None:
            raise CoderError("Coder container is not running; cannot finish application bootstrap.")
        hermes_litellm_base_url = _litellm_internal_base_url(self._stack_name)
        litellm_fallback_models_json = _shell_double_quote_escape(
            _litellm_workspace_fallback_models_json(
                default_alias=f"{self._ai_default_provider}/{self._ai_default_model}"
            )
        )
        def _sync_hermes_secrets() -> None:
            nonlocal container_name
            # Repair pass 2, box-measured: Dokploy can swap the task container
            # between the name resolution above and the exec below (the pass
            # crashed on `container ... is not running` right after a welded
            # settle). The replacement comes up seconds later — re-resolve and
            # retry, the same patience the settle gate already shows.
            for attempt in range(3):
                try:
                    _sync_hermes_workspace_secrets(
                        container_name=container_name,
                        hostname=self._hostname,
                        session_token=session_token,
                        hermes_inference_provider=self._hermes_inference_provider,
                        hermes_model=self._hermes_model,
                        ai_default_base_url=hermes_litellm_base_url,
                        ai_default_api_key=self._ai_default_api_key,
                    )
                    return
                except CoderError as error:
                    if "is not running" not in str(error) or attempt == 2:
                        raise
                    time.sleep(5.0)
                    container_name = (
                        _coder_container_name(_service_name(self._stack_name))
                        or container_name
                    )

        _sync_hermes_secrets()
        shared_network_name = _shared_network_name(self._stack_name)
        # One template, one world: the collapsed desktop template is the only thing
        # the wizard seeds. Everything else the wizard ever pushed is retired below,
        # and workspaces still riding a retired template are migrated in place (the
        # home volume is named off the workspace id, so an in-place template switch
        # keeps /home while delete-plus-recreate would not).
        seeded = _seed_template(
            container_name=container_name,
            hostname=self._hostname,
            session_token=session_token,
            template_name=_default_template_name(),
            template_dir=_default_template_dir(),
            replacements={
                    "__DOKPLOY_WIZARD_SHARED_NETWORK_NAME__": shared_network_name,
                    "__DOKPLOY_WIZARD_HERMES_INFERENCE_PROVIDER__": _shell_double_quote_escape(
                        self._hermes_inference_provider
                    ),
                    "__DOKPLOY_WIZARD_HERMES_MODEL__": _shell_double_quote_escape(
                        self._hermes_model
                    ),
                    "__DOKPLOY_WIZARD_HERMES_BASE_URL__": _shell_double_quote_escape(
                        hermes_litellm_base_url
                    ),
                    "__DOKPLOY_WIZARD_HERMES_API_KEY__": _shell_double_quote_escape(
                        self._ai_default_api_key or ""
                    ),
                    "__DOKPLOY_WIZARD_CODER_PUBLIC_ORIGIN__": f"https://{self._hostname}",
                    "__DOKPLOY_WIZARD_LITELLM_ISSUER_KEY__": _shell_double_quote_escape(
                        self._workspace_issuer_api_key or ""
                    ),
                    "__DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON__": litellm_fallback_models_json,
                    # Per-user LiteLLM workspace-key policy (MINTPY lane): the
                    # flag grants every owner, the allowlist names logins, and
                    # the seeded admin login — derived from the same email the
                    # first-user lane used — is always exempt. A denied owner
                    # mints against the deny model instead of the operator's
                    # models (the boot stays healthy; inference fails honestly
                    # at the gateway instead of leaking the shared baked key).
                    "__DOKPLOY_WIZARD_LITELLM_ALLOW_NEW_USERS__": (
                        "true" if self._litellm_allow_new_users else "false"
                    ),
                    "__DOKPLOY_WIZARD_LITELLM_ALLOWED_USERS__": _shell_double_quote_escape(
                        ",".join(self._litellm_allowed_users)
                    ),
                    "__DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN__": _shell_double_quote_escape(
                        username_from_email(self._admin_email)
                    ),
                    "__DOKPLOY_WIZARD_LITELLM_DENY_MODEL__": _shell_double_quote_escape(
                        WORKSPACE_KEY_DENY_MODEL
                    ),
                    # The allow-side grant is the named access group (single
                    # source: litellm.admin). The group carries every synced
                    # model, reconciled on the shared-core pass, so a per-person
                    # model story later is a group swap on the person, not a
                    # key re-mint.
                    "__DOKPLOY_WIZARD_LITELLM_GRANTED_MODELS__": _shell_double_quote_escape(
                        ",".join(WORKSPACE_KEY_GRANTED_MODELS)
                    ),
                    # ~/shared: the FileX internal door (empty when the pack is off,
                    # which the startup script treats as "no mount, no warnings") and
                    # the provisioner token. The *_SENTINEL__ markers below are
                    # deliberately NOT mapped — same trick as the issuer guard: a
                    # guard comparing against a second copy of the replaced marker
                    # would compare the value to itself and skip forever.
                    "__DOKPLOY_WIZARD_FILEX_INTERNAL_URL__": self._filex_internal_url(),
                    "__DOKPLOY_WIZARD_FILEX_PROVISIONER_TOKEN__": _shell_double_quote_escape(
                        provisioner.token if (provisioner := self._filex_provisioner_state()) else ""
                    ),
                    # The lane's per-person FileX accounts sign in with the stack
                    # admin password (the gitea lane's choice, one credential),
                    # so the derived-password seed is gone.
                    "__DOKPLOY_WIZARD_FILEX_ACCOUNT_PASSWORD__": _shell_double_quote_escape(
                        self._admin_password or "ChangeMeSoon"
                    ),
                    # ADR 0018: the folder:group map the boot lane mounts from,
                    # verbatim (no commas or quotes can hurt; escape for safety).
                    "__DOKPLOY_WIZARD_FILEX_SHARED_FOLDERS__": _shell_double_quote_escape(
                        self._filex_shared_folders
                    ),
                    # Gitea identity lane: the overlay door + provisioner token
                    # for the GITEAPROV boot lane (account spring with the stack
                    # admin password, SSH key). The *_SENTINEL__ markers stay
                    # unmapped (same guard trick).
                    "__DOKPLOY_WIZARD_GITEA_INTERNAL_URL__": self._gitea_internal_url(),
                    # Correction 13: the tea/git-credential half of the lane
                    # belongs on the PUBLIC hostname — the compose DNS name
                    # is a plain http hop the credential store and tea's
                    # https config can't speak, and a workspace clone over
                    # the tunnel answers the public host.
                    "__DOKPLOY_WIZARD_GITEA_PUBLIC_HOST__": self._gitea_hostname,
                    "__DOKPLOY_WIZARD_GITEA_PROVISIONER_TOKEN__": _shell_double_quote_escape(
                        gitea_provisioner.token
                        if (gitea_provisioner := self._gitea_provisioner_state())
                        else ""
                    ),
                    "__DOKPLOY_WIZARD_GITEA_ACCOUNT_PASSWORD__": _shell_double_quote_escape(
                        self._admin_password or "ChangeMeSoon"
                    ),
                    # ADR 0019 eviction: the tile passwords (OpenCode serve,
                    # Hermes webapp basic auth) are GONE from the bake — the
                    # tiles are click-through (session in = logged in; the
                    # webapp pair is a boot-derived machine secret). The one
                    # way a human secret re-enters a workspace is the opt-in
                    # typed-sudo toggle: the stack password rides the bake
                    # ONLY while WORKSPACE_SUDO_PASSWORD=1, and never at all
                    # when it is off (verification 24's grep-assert).
                    "__DOKPLOY_WIZARD_WORKSPACE_SUDO_PASSWORD__": (
                        "1" if self._workspace_sudo_password else "0"
                    ),
                    "__DOKPLOY_WIZARD_SUDO_PASSWORD__": (
                        _shell_double_quote_escape(self._admin_password or "ChangeMeSoon")
                        if self._workspace_sudo_password
                        else ""
                    ),
                    # Only this template needs the newer channel: the Webapp artifact it
                    # serves does not exist on the release channel, and the other Hermes
                    # templates stay on their proven build.
                    "__DOKPLOY_WIZARD_HERMES_INSTALL_CHANNEL__": _shell_double_quote_escape(
                        self._hermes_desktop_channel
                    ),
                },
        )
        if seeded:
            notes.append(f"Seeded default Coder template '{_default_template_name()}'.")
        migrated = _migrate_retired_template_workspaces(
            container_name=container_name,
            hostname=self._hostname,
            session_token=session_token,
            template_name=_default_template_name(),
        )
        notes.extend(
            f"Migrated Coder workspace '{name}' onto template '{_default_template_name()}'."
            for name in migrated
        )
        try:
            retired_templates = _retire_removed_templates(
                container_name=container_name,
                hostname=self._hostname,
                session_token=session_token,
            )
        except CoderError as e:
            note = f"Skipped retiring removed Coder templates: {_safe_progress_reason(str(e))}"
            _emit_coder_progress(note)
            notes.append(note)
            retired_templates = ()
        notes.extend(f"Retired removed Coder template '{name}'." for name in retired_templates)
        # One-ID identity sync: one roster read feeds all surfaces, and
        # each surface fails alone (the doctrine the Gitea lane established —
        # identity convenience must never take a coder pass down). An empty
        # roster (unreadable users API) skips every lane with one honest note.
        # Declared collaborator passwords (ADR 0016): the Coder surface aligns
        # first (it is where the person types the password before anything
        # else can attribute to them), the typo catcher fires once per pass,
        # and the seed/align rides into the per-surface lanes below.
        roster: dict[str, str] = {}
        # The casdoor roster/groups/notes read was hoisted above the re-apply
        # block (the door conversion needs it there); this is the same single
        # read the surfaces below consume.
        if casdoor_roster is not None:
            # ADR 0020 F: the IdP org is the roster for this pass.
            roster = casdoor_roster
        else:
            try:
                roster = _coder_roster(coder_hostname=self._hostname, session_token=session_token)
            except Exception as exc:  # noqa: BLE001 - see above
                note = f"Skipped identity sync: Coder roster unreadable ({_safe_progress_reason(str(exc))})"
                _emit_coder_progress(note)
                notes.append(note)
        if roster:
            notes.extend(_collaborator_warning_notes(self._collaborator_passwords, roster))
            declared = self._collaborator_passwords_for(roster)
            for label, lane in (
                (
                    "Coder password",
                    lambda: _align_coder_passwords(
                        hostname=self._hostname,
                        session_token=session_token,
                        coder_users=roster,
                        collaborator_passwords=declared,
                    ),
                ),
                ("Gitea", lambda: self._sync_gitea_identities(session_token, coder_users=roster)),
                (
                    "FileX",
                    lambda: self._sync_filex_identities(roster, casdoor_groups=casdoor_groups),
                ),
                ("LiteLLM", lambda: self._sync_litellm_identities(roster)),
            ):
                try:
                    notes.extend(lane())
                except Exception as exc:  # noqa: BLE001 - see above
                    note = f"Skipped {label} identity sync: {_safe_progress_reason(str(exc))}"
                    _emit_coder_progress(note)
                    notes.append(note)
        # The identity timer is what turns "we ran a coder pass" into "new Coder
        # users get FileX/Gitea/gateway accounts automatically": a host systemd
        # pair that re-runs exactly the lanes above every few minutes (see the
        # `sync-identities` command). Its ledger row rides `apply_time_owned_resources`
        # because the engine rebuilds this phase's ledger after the apply.
        timer_notes, timer_installed = _install_identity_timer(state_dir=self._state_dir)
        for timer_note in timer_notes:
            _emit_coder_progress(timer_note)
        notes.extend(timer_notes)
        self._apply_time_owned_resources = (
            [coder_identity_timer_resource(self._stack_name)] if timer_installed else []
        )
        workspace_name = _default_workspace_name(self._hostname)
        # The adopt-or-create lane rides every coder pass, healthy included: on
        # a box upgraded from a pre-fix wizard the compose application verifies
        # clean while legacy date-stamped workspaces still stand, and skipping
        # the lane there pinned the legacy names (and the retired templates
        # holding them) in place forever — measured on a box running Coder
        # v2.38.3. On a converged stack the lane is a read-only exists noop;
        # the template-version convergence inside it is the same check this
        # path used directly, so the ~/shared bootstrap still lands without
        # waiting for the one pass where bootstrap verification fails.
        try:
            outcome = _ensure_default_workspace(
                container_name=container_name,
                hostname=self._hostname,
                session_token=session_token,
                workspace_name=workspace_name,
                template_name=_default_template_name(),
            )
            if outcome.action == "created":
                if first_user_provisioned:
                    notes.append(
                        f"Created default Coder workspace '{workspace_name}' for '{self._admin_email}'."
                    )
                else:
                    notes.append(f"Created missing default Coder workspace '{workspace_name}'.")
            elif outcome.action == "adopted":
                notes.append(
                    f"Renamed legacy default Coder workspace '{outcome.adopted_from}' "
                    f"to '{workspace_name}'."
                )
            notes.extend(
                f"Pruned duplicate wizard-created Coder workspace '{name}'."
                for name in outcome.pruned
            )
            if outcome.updated:
                notes.append(
                    f"Updated Coder workspace '{workspace_name}' onto the active "
                    f"template version."
                )
        except CoderError as e:
            notes.append(f"Coder default workspace step did not complete: {e}")
        return tuple(notes)

    def _find_compose_locator(self) -> _ComposeLocator | None:
        if self._applied_locator is not None:
            return self._applied_locator
        try:
            projects = self._client.list_projects()
        except DokployApiError as error:
            raise CoderError(str(error)) from error
        for project in projects:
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
        oidc_values = self._federated_oidc_values()
        locator = self._apply_compose_render(oidc_values=oidc_values)
        from dokploy_wizard.casdoor.clients import CODER_DISABLE_PASSWORD_AUTH_KEY

        if CODER_DISABLE_PASSWORD_AUTH_KEY in oidc_values:
            # This pass rendered the welded door into the compose Dokploy
            # accepted, so the plan-time fold hook can stop scheduling coder
            # (see CoderWizardTokenDocument.password_door_shipped).
            self._mark_password_door_shipped()
        return locator

    def _mark_password_door_shipped(self) -> None:
        """Record on the token document that the password door is welded."""
        from dokploy_wizard.state.store import (
            load_coder_wizard_token,
            write_coder_wizard_token,
        )

        document = load_coder_wizard_token(self._state_dir)
        if document is None or document.password_door_shipped:
            return
        write_coder_wizard_token(
            self._state_dir,
            dataclasses.replace(
                document,
                password_door_shipped=True,
                updated_at=datetime.datetime.now(datetime.timezone.utc).isoformat(
                    timespec="seconds"
                ),
            ),
        )

    def _redeploy_coder_compose(self) -> None:
        """Re-run the STORED compose deploy — the door-settle re-arm.

        The settle window caught a queued un-welded deploy landing after
        the welded one; Dokploy's stored content already carries the flag,
        so the repair is not another update but a fresh deploy job of the
        stored file — which lands behind everything already queued.
        """
        locator = self._applied_locator
        if locator is None:
            raise CoderError("Cannot re-arm the door settle without an applied compose locator.")
        deployment = self._client.deploy_compose(
            compose_id=locator.compose_id,
            title="dokploy-wizard coder door settle",
            description="Re-deploy the stored Coder compose so the welded flag lands last",
        )
        if not deployment.success:
            raise CoderError("Dokploy refused the coder door-settle redeploy.")

    def _clear_password_door_shipped_claim(self) -> None:
        """Drop a `shipped` claim the live server no longer honors.

        The counterpart of `_mark_password_door_shipped` for the rebuild case
        in `_federated_oidc_values`: the weld was earned on a server that no
        longer exists, so the claim must not shield the form on the new one —
        clearing it makes `_door_flag_owed` answer True and the door re-welds
        inside the same pass through the (now open) password lane.
        """
        from dokploy_wizard.state.store import (
            load_coder_wizard_token,
            write_coder_wizard_token,
        )

        document = load_coder_wizard_token(self._state_dir)
        if document is None or not document.password_door_shipped:
            return
        write_coder_wizard_token(
            self._state_dir,
            dataclasses.replace(
                document,
                password_door_shipped=False,
                updated_at=datetime.datetime.now(datetime.timezone.utc).isoformat(
                    timespec="seconds"
                ),
            ),
        )

    def _apply_compose_render(
        self, *, oidc_values: Mapping[str, str]
    ) -> _ComposeLocator:
        compose_file = _render_compose_file(
            stack_name=self._stack_name,
            hostname=self._hostname,
            wildcard_hostname=self._wildcard_hostname,
            postgres_service_name=self._postgres_service_name,
            postgres=self._postgres,
            oidc_values=oidc_values,
            image_ref=self._image_ref,
            acme_staging=self._acme_staging,
        )
        if self._applied_locator is not None and self._created_in_process:
            # Proof run 8 (box-measured): the run-7 guard returned
            # unconditionally whenever the compose was created in-process —
            # but a cold install's create render is un-welded BY DEFINITION
            # (no token document yet), and the mint+conversion that follows
            # makes a later render carry the flag. The swallowed re-apply
            # marked the door shipped on a flagless compose. A create-time
            # push stays a noop only while the render is byte-identical to
            # what that push delivered; a render that gained the flag
            # re-pushes in the same pass. A locator FOUND from Dokploy's
            # listing takes the guarded path below instead — its stored text
            # can legitimately differ from our render (Dokploy decorations),
            # so equivalence cannot decide that lane's noop.
            if compose_file == self._in_process_render:
                return self._applied_locator
            try:
                self._applied_locator = self._apply_existing_compose(
                    locator=self._applied_locator,
                    compose_file=compose_file,
                )
            except (DokployApiError, RuntimeError) as error:
                raise CoderError(str(error)) from error
            self._in_process_render = compose_file
            self._persist_compose_hash_if_checkpoint_present(compose_file)
            return self._applied_locator
        try:
            if self._applied_locator is not None:
                self._applied_locator = self._apply_existing_compose(
                    locator=self._applied_locator,
                    compose_file=compose_file,
                )
                self._in_process_render = compose_file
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
                        self._applied_locator = self._apply_existing_compose(
                            locator=locator,
                            compose_file=compose_file,
                        )
                        return self._applied_locator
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
                deployment = self._client.deploy_compose(
                    compose_id=created.compose_id,
                    title="dokploy-wizard coder reconcile",
                    description="Create Coder compose app",
                )
                if not deployment.success:
                    msg = "Dokploy deploy for compose service 'coder' did not report success."
                    raise RuntimeError(msg)
                locator = _ComposeLocator(
                    project_id=project.project_id,
                    environment_id=environment.environment_id,
                    compose_id=created.compose_id,
                )
                self._applied_locator = locator
                self._created_in_process = True
                self._persist_compose_hash_if_checkpoint_present(compose_file)
                return locator
            created_project = self._client.create_project(
                name=self._stack_name, description="Managed by dokploy-wizard", env=None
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
            deployment = self._client.deploy_compose(
                compose_id=created_compose.compose_id,
                title="dokploy-wizard coder reconcile",
                description="Create Coder compose app",
            )
            if not deployment.success:
                msg = "Dokploy deploy for compose service 'coder' did not report success."
                raise RuntimeError(msg)
        except (DokployApiError, RuntimeError) as error:
            raise CoderError(str(error)) from error
        locator = _ComposeLocator(
            project_id=created_project.project_id,
            environment_id=created_project.environment_id,
            compose_id=created_compose.compose_id,
        )
        self._applied_locator = locator
        self._created_in_process = True
        self._persist_compose_hash_if_checkpoint_present(compose_file)
        return locator

    def _apply_existing_compose(
        self, *, locator: _ComposeLocator, compose_file: RenderedCompose
    ) -> _ComposeLocator:
        if not self._has_applied_state_checkpoint():
            updated = apply_rendered_compose_to_existing(
                client=self._client,
                compose_id=locator.compose_id,
                rendered_compose=compose_file,
            )
            deployment = self._client.deploy_compose(
                compose_id=updated.compose_id,
                title="dokploy-wizard coder reconcile",
                description="Update Coder compose app",
            )
            if not deployment.success:
                msg = "Dokploy deploy for compose service 'coder' did not report success."
                raise RuntimeError(msg)
            self._created_in_process = True
            self._in_process_render = compose_file
            return _ComposeLocator(
                project_id=locator.project_id,
                environment_id=locator.environment_id,
                compose_id=updated.compose_id,
            )
        apply_result = apply_compose_noop_guard(
            rendered_compose=compose_file,
            service_key=self._compose_name,
            state_dir=self._state_dir,
            client=self._client,
            locator=locator,
            compose_id=locator.compose_id,
            title="dokploy-wizard coder reconcile",
            description="Update Coder compose app",
            verify_current=self._verify_current_compose_application,
            locator_factory=lambda compose_id: _ComposeLocator(
                project_id=locator.project_id,
                environment_id=locator.environment_id,
                compose_id=compose_id,
            ),
        )
        self._created_in_process = apply_result.status == "applied"
        self._in_process_render = compose_file
        return apply_result.locator

    def _has_applied_state_checkpoint(self) -> bool:
        return load_state_dir(self._state_dir).applied_state is not None

    def _persist_compose_hash_if_checkpoint_present(self, compose_file: RenderedCompose) -> None:
        if not self._has_applied_state_checkpoint():
            return
        persist_compose_artifact_hash(
            state_dir=self._state_dir,
            service_key=self._compose_name,
            rendered_compose=compose_file,
        )

    def _verify_current_compose_application(self):
        service_name = _service_name(self._stack_name)
        health_url = f"https://{self._hostname}/healthz"
        if not self.check_health(
            service=CoderResourceRecord(
                resource_id=_resource_id(self._compose_name, "service"),
                resource_name=service_name,
            ),
            url=health_url,
        ):
            return make_verification_result(
                service_name=self._compose_name,
                tier="app",
                passed=False,
                detail=f"Coder health checks failed for '{health_url}'.",
            )
        container_name = _coder_container_name(service_name)
        if container_name is None:
            return make_verification_result(
                service_name=self._compose_name,
                tier="bootstrap",
                passed=False,
                detail="Coder container is not running.",
            )
        try:
            _wait_for_coder_bootstrap_api_ready(self._hostname)
            if not _coder_first_user_exists(self._hostname):
                return make_verification_result(
                    service_name=self._compose_name,
                    tier="bootstrap",
                    passed=False,
                    detail=f"Coder first user '{self._admin_email}' is not provisioned.",
                )
            session_token = self._coder_session_token()
            workspace_name = _default_workspace_name(self._hostname)
            missing_templates: list[str] = []
            workspace_missing = False
            for attempt in range(3):
                template_names = {
                    item.get("name")
                    for item in _list_templates(
                        container_name=container_name,
                        hostname=self._hostname,
                        session_token=session_token,
                    )
                    if isinstance(item.get("name"), str)
                }
                missing_templates = [
                    template_name
                    for template_name in _required_template_names()
                    if template_name not in template_names
                ]
                workspace_names = _list_workspaces(
                    container_name=container_name,
                    hostname=self._hostname,
                    session_token=session_token,
                )
                # A legacy date-stamped default counts as present: reconcile adopts
                # (renames) it into the stable name on the same pass, and a hard
                # failure here would fight that in-flight adoption.
                workspace_missing = workspace_name not in workspace_names and not (
                    _legacy_default_workspace_names(self._hostname, workspace_names)
                )
                if not missing_templates and not workspace_missing:
                    break
                if attempt < 2:
                    time.sleep(2.0)

            if missing_templates:
                return make_verification_result(
                    service_name=self._compose_name,
                    tier="bootstrap",
                    passed=False,
                    detail=(
                        "Coder templates are missing or not visible: "
                        + ", ".join(missing_templates)
                        + "."
                    ),
                )
            if workspace_missing:
                return make_verification_result(
                    service_name=self._compose_name,
                    tier="bootstrap",
                    passed=False,
                    detail=f"Coder default workspace '{workspace_name}' is missing.",
                )
        except CoderError as error:
            return make_verification_result(
                service_name=self._compose_name,
                tier="bootstrap",
                passed=False,
                detail=str(error),
            )
        return make_verification_result(
            service_name=self._compose_name,
            tier="bootstrap",
            passed=True,
            detail=(
                "Coder container/API, first user bootstrap, seeded templates, "
                "and default workspace are ready."
            ),
        )


def _resource_id(compose_id: str, kind: str) -> str:
    return f"dokploy-compose:{compose_id}:{kind}"


def _parse_resource_id(resource_id: str, kind: str) -> str | None:
    prefix = "dokploy-compose:"
    suffix = f":{kind}"
    if not resource_id.startswith(prefix) or not resource_id.endswith(suffix):
        return None
    compose_id = resource_id.removeprefix(prefix).removesuffix(suffix)
    return compose_id or None


def _pick_environment(project: DokployProjectSummary) -> DokployEnvironmentSummary | None:
    if not project.environments:
        return None
    for environment in project.environments:
        if environment.is_default:
            return environment
    return project.environments[0]


# The FileX pack's listening port; the ~/shared mount talks to it over the
# shared overlay (http://{stack}-filex:5212/s3 for the S3 door).
_FILEX_INTERNAL_PORT = 5212


def _service_name(stack_name: str) -> str:
    return f"{stack_name}-coder"


def _data_name(stack_name: str) -> str:
    return f"{stack_name}-coder-data"


def _shared_network_name(stack_name: str) -> str:
    return f"{stack_name}-shared"


def _litellm_internal_base_url(stack_name: str) -> str:
    return f"http://{stack_name}-shared-litellm:{_DEFAULT_LITELLM_INTERNAL_PORT}"


def _normalize_hermes_channel(value: str) -> str:
    """The update channel name, or the default.

    The value is interpolated into an installer argument and a startup script, so it is
    a name from the release archive (`stable`, `main`, ...) and nothing that needs shell
    quoting. A nonsense name would be refused by the installer at workspace boot, minutes
    later and far from the env file, so it is corrected here instead.
    """

    candidate = value.strip()
    if not _HERMES_CHANNEL_PATTERN.fullmatch(candidate):
        return _DEFAULT_HERMES_DESKTOP_CHANNEL
    return candidate


def _normalize_hermes_model_ref(model_ref: str) -> str:
    normalized = model_ref.strip()
    if normalized in {"", "unsloth-active", "local/unsloth-active"}:
        return DEFAULT_LOCAL_CANONICAL_ALIAS
    return normalized


def _normalize_ai_default_model(model_ref: str) -> str:
    normalized = model_ref.strip()
    if normalized == "":
        return _DEFAULT_AI_DEFAULT_MODEL
    provider_prefix = f"{_DEFAULT_AI_DEFAULT_PROVIDER}/"
    if normalized.startswith(provider_prefix):
        return normalized.removeprefix(provider_prefix)
    return normalized


def _wildcard_suffix(wildcard_hostname: str) -> str:
    if not wildcard_hostname.startswith("*."):
        raise CoderError("Coder wildcard hostname must start with '*.'")
    return wildcard_hostname.removeprefix("*.")


def _render_compose_file(
    *,
    stack_name: str,
    hostname: str,
    wildcard_hostname: str,
    postgres_service_name: str,
    postgres: SharedPostgresAllocation,
    oidc_values: Mapping[str, str] | None = None,
    image_ref: str = "ghcr.io/coder/coder:v2.40.1",
    acme_staging: bool = False,
) -> RenderedCompose:
    # ADR 0020 rung F: the Casdoor OIDC block. Imported lazily because the
    # casdoor package's seed_config imports this module — the same doctrine
    # as the planner's deferred shared-core import.
    from dokploy_wizard.casdoor.clients import CODER_OIDC_ENV_ORDER, CODER_OIDC_SENSITIVE_KEYS
    from dokploy_wizard.networking.edge_https import (
        STAGING_CA_BUNDLE_CONTAINER_PATH,
        STAGING_CA_BUNDLE_HOST_PATH,
    )

    # ADR 0029 cutover trust (box-measured): with the resolver on the staging
    # CA this server's own OIDC discovery fetch fails x509 against the served
    # chain. The bundle mounts read-only and SSL_CERT_FILE points at it — the
    # static Go binary honors the env (v2.40.1 carries no CODER_TLS_*
    # custom-CA knob; control/test-proven on the reference box).
    staging_env_lines = (
        f"      SSL_CERT_FILE: {_yaml_quote(STAGING_CA_BUNDLE_CONTAINER_PATH)}\n"
        if acme_staging
        else ""
    )
    staging_mount_lines = (
        f"      - {STAGING_CA_BUNDLE_HOST_PATH}:{STAGING_CA_BUNDLE_CONTAINER_PATH}:ro\n"
        if acme_staging
        else ""
    )

    service_name = _service_name(stack_name)
    data_name = _data_name(stack_name)
    shared_network = _shared_network_name(stack_name)
    wildcard_suffix = _wildcard_suffix(wildcard_hostname)
    pg_url_env = "CODER_PG_CONNECTION_URL"
    pg_url = (
        f"postgres://{postgres.user_name}:change-me@{postgres_service_name}:5432/"
        f"{postgres.database_name}?sslmode=disable"
    )
    # Empty (or absent) is the local-only render: casdoor off, or pre-seed —
    # exactly the byte-for-byte compose every box had before ADR 0020.
    oidc = oidc_values or {}
    oidc_lines: list[str] = []
    oidc_specs: list[DokployEnvSpec] = []
    for key in CODER_OIDC_ENV_ORDER:
        value = oidc.get(key, "")
        if value == "":
            continue
        if key in CODER_OIDC_SENSITIVE_KEYS:
            # Rung C eviction doctrine: the client credentials are secrets, so
            # the compose text carries the placeholder and the Dokploy env
            # spec (owner: the coder lane) carries the value — the same
            # contract CODER_PG_CONNECTION_URL ships on.
            oidc_lines.append(f'      {key}: "{_required_placeholder(key)}"\n')
            oidc_specs.append(
                _coder_env_spec(
                    name=key,
                    value=value,
                    target_services=(service_name,),
                    source=f"casdoor-client-{key.lower()}",
                )
            )
        else:
            # Issuer, email domain, scopes, and the button text are public.
            oidc_lines.append(f"      {key}: {_yaml_quote(value)}\n")
    compose_file = (
        "services:\n"
        f"  {service_name}:\n"
        f"    image: {_yaml_quote(image_ref)}\n"
        "    restart: unless-stopped\n"
        '    user: "0:0"\n'
        "    environment:\n"
        "      CODER_HTTP_ADDRESS: 0.0.0.0:3000\n"
        f"      CODER_ACCESS_URL: {_yaml_quote(f'https://{hostname}/')}\n"
        f"      CODER_WILDCARD_ACCESS_URL: {_yaml_quote(wildcard_hostname)}\n"
        f"      CODER_PG_CONNECTION_URL: \"{_required_placeholder(pg_url_env)}\"\n"
        '      CODER_DERP_FORCE_WEBSOCKETS: "true"\n'
        f"      CODER_PROXY_TRUSTED_HEADERS: {_yaml_quote('X-Forwarded-For')}\n"
        f"      CODER_PROXY_TRUSTED_ORIGINS: {_yaml_quote('10.0.0.0/8,172.16.0.0/12,192.168.0.0/16')}\n"
        f"      CODER_CACHE_DIRECTORY: {_yaml_quote('/home/coder/.cache')}\n"
        # Front-door addendum, correction 4: Coder 2.40 cut the default token
        # ceiling to 168h, which 400s the wizard's 30-day PAT mint (and any
        # CLI token a person mints for a laptop week). 90 days on both gates,
        # explicit, so the ceiling never silently moves again.
        '      CODER_MAX_TOKEN_LIFETIME: "2160h"\n'
        '      CODER_MAX_ADMIN_TOKEN_LIFETIME: "2160h"\n'
        + staging_env_lines
        + "".join(oidc_lines) +
        "    labels:\n"
        '      traefik.enable: "true"\n'
        f'      traefik.http.routers.{service_name}.entrypoints: "websecure"\n'
        f'      traefik.http.routers.{service_name}.rule: "Host(`{hostname}`)"\n'
        f'      traefik.http.routers.{service_name}.middlewares: "{service_name}-forwarded-https,{service_name}-forwarded-host"\n'
        f'      traefik.http.routers.{service_name}.tls: "true"\n'
        f'      traefik.http.routers.{service_name}.tls.certresolver: letsencrypt\n'
        f'      traefik.http.routers.{service_name}-wildcard.entrypoints: "websecure"\n'
        # ADR 0029 fix 10 (box-measured on v3.8.0): the {name:...} capture
        # syntax is V2 rule syntax. Under the v3 default the braces are a
        # literal RE2 fragment — the router COMPILES, shows status "enabled"
        # in the API, and never matches: every workspace-app hostname fell
        # through to Traefik's no-router 404 ("404 page not found", no
        # upstream hit, access log RouterName null). The v3-native lane is
        # the Host() wildcard: coder's app hostnames are ONE DNS label
        # (app--ws--owner joined by '--', never dots), so the single-star
        # form covers them exactly, and its computed priority (stars don't
        # count toward rule length) keeps every concrete Host() router
        # ahead of it. Coder's own subdomain proxy answers the structural
        # check — an unknown shape is its 404, not ours.
        f'      traefik.http.routers.{service_name}-wildcard.rule: "Host(`*.{wildcard_suffix}`)"\n'
        f'      traefik.http.routers.{service_name}-wildcard.middlewares: "{service_name}-forwarded-https"\n'
        f'      traefik.http.routers.{service_name}-wildcard.tls: "true"\n'
        # ADR 0029 fix 9 (box-measured): Regexp rules contribute NO domain to
        # ACME — the B4-era hope of "one HTTP-01 cert per app host, minted on
        # first request" silently served the self-signed TRAEFIK DEFAULT CERT
        # after the tunnel edge went. The wildcard SAN is DECLARED here and
        # issued over the DNS-01 resolver the networking phase renders;
        # tls.domains parses on label providers (verified live via a throwaway
        # probe's router JSON). One wildcard cert covers every app host and
        # dodges the LE 50-cert/week/registered-domain burn of per-host certs.
        f'      traefik.http.routers.{service_name}-wildcard.tls.certresolver: letsencrypt-dns\n'
        f'      traefik.http.routers.{service_name}-wildcard.tls.domains[0].main: "{wildcard_hostname}"\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Proto: "https"\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Port: "443"\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-host.headers.customrequestheaders.X-Forwarded-Host: "{hostname}"\n'
        f'      traefik.http.services.{service_name}.loadbalancer.server.port: "3000"\n'
        "    healthcheck:\n"
        "      test: ['CMD-SHELL', 'wget -qO- http://127.0.0.1:3000/healthz >/dev/null']\n"
        "      interval: 30s\n"
        "      timeout: 5s\n"
        "      retries: 10\n"
        f"    volumes:\n      - {data_name}:/home/coder\n"
        "      - /var/run/docker.sock:/var/run/docker.sock\n"
        + staging_mount_lines +
        "    expose:\n"
        "      - '3000'\n"
        "    networks:\n"
        "      - default\n"
        "      - dokploy-network\n"
        f"      - {shared_network}\n"
        "volumes:\n"
        f"  {data_name}:\n"
        "networks:\n"
        "  dokploy-network:\n"
        "    external: true\n"
        f"  {shared_network}:\n"
        f"    name: {shared_network}\n"
        "    external: true\n"
    )
    return RenderedCompose(
        compose_file=compose_file,
        env_specs=(
            _coder_env_spec(
                name=pg_url_env,
                value=pg_url,
                target_services=(service_name,),
                source="coder-postgres-url",
            ),
            *oidc_specs,
        ),
    )


def _coder_env_spec(
    *, name: str, value: str, target_services: tuple[str, ...], source: str
) -> DokployEnvSpec:
    return DokployEnvSpec(
        variable=DokployEnvVar(name=name, value=value, sensitive=True, source=source),
        owner="coder",
        target_services=target_services,
        placeholder=_required_placeholder(name),
        required=True,
    )


def _required_placeholder(name: str) -> str:
    return f"${{{name}:?{name} is required}}"


def _local_https_health_check(url: str) -> bool:
    parsed = parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname is None:
        return False
    connection = http.client.HTTPSConnection(
        "127.0.0.1",
        443,
        timeout=10,
        context=ssl._create_unverified_context(),
    )
    try:
        connection.request(
            "GET",
            parsed.path or "/",
            headers={"Host": parsed.netloc},
        )
        response = connection.getresponse()
        response.read()
        return response.status == 200
    except OSError:
        return False
    finally:
        connection.close()


def _public_https_health_check(url: str) -> bool:
    try:
        context = ssl._create_unverified_context()
        with urlrequest.urlopen(url, timeout=10, context=context) as response:  # noqa: S310
            response.read()
            return response.status == 200
    except (urlerror.HTTPError, urlerror.URLError, OSError, TimeoutError):
        return False


def _wait_for_public_https_health(
    url: str, *, attempts: int = 19, delay_seconds: float = 5.0
) -> bool:
    for attempt in range(attempts):
        if _public_https_health_check(url):
            return True
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    return False


def _wait_for_coder_bootstrap_api_ready(
    hostname: str, *, attempts: int = 12, delay_seconds: float = 5.0
) -> None:
    for attempt in range(attempts):
        try:
            _coder_request(hostname=hostname, method="GET", path="/api/v2/users/first")
            return
        except _CoderHTTPError as exc:
            if exc.status == 404:
                return
            if attempt < attempts - 1:
                time.sleep(delay_seconds)
                continue
            raise CoderError(
                f"Coder bootstrap API did not become ready before first-user setup (HTTP {exc.status})."
            ) from exc
    raise CoderError("Coder bootstrap API did not become ready before first-user setup.")


def _wait_for_password_door_welded(
    hostname: str,
    *,
    attempts: int = 60,
    delay_seconds: float = 3.0,
    settle_seconds: float = 90.0,
    rearm: Callable[[], None] | None = None,
    rearm_limit: int = 3,
) -> int:
    """Wait until the RUNNING server reports password login switched off —
    and keeps reporting it through a settle window.

    The front-door re-apply is Dokploy-async (measured on the correction-21
    shipping pass: the health probe still rides the old task, and the next
    in-container CLI lane exec'd into the dying task with an empty-stderr
    failure). `GET /users/authmethods` is the unauthenticated capability
    door, so it doubles as the roll-completion oracle: an old task answers
    `enabled: true`, only a task carrying CODER_DISABLE_PASSWORD_AUTH
    answers `enabled: false` — and transient request misses during the roll
    read as `true` and keep the wait honest. A never-flipping answer raises:
    the lane refuses to build the rest of the pass against a half-welded
    server.

    A single flip is NOT the end of the story (the fourth `proof --fresh`
    pass, box-measured): every compose update enqueues its own deploy job,
    and an EARLIER job — the un-welded first apply, still packaging — can
    land AFTER the welded one and silently re-open the door ~40 seconds
    into the pass, while the stored content (Dokploy's DB) correctly
    carries the flag. So after first seeing the weld the wait holds a
    settle window: a flip back to `enabled` re-arms (a redeploy of the
    stored content, bounded), and the door must stay welded for
    `settle_seconds` straight before the pass may build on it.
    """
    rearms = 0
    settle_needed = max(1, int(settle_seconds // max(delay_seconds, 0.001)))
    settle_streak = 0
    for _ in range(attempts * (rearm_limit + 2)):
        enabled = _coder_password_auth_enabled(hostname=hostname)
        if not enabled:
            settle_streak += 1
            if settle_streak >= settle_needed:
                return rearms  # welded and holding; report re-arms spent
        elif settle_streak:
            # The weld regressed: a queued un-welded deploy landed on top.
            if rearm is None or rearms >= rearm_limit:
                raise CoderError(
                    "The password door re-opened after the weld — queued Dokploy "
                    "deploys are outracing the flag"
                    + (", and the re-arm budget is spent" if rearm is not None else "")
                    + "."
                )
            rearms += 1
            settle_streak = 0
            rearm()
        time.sleep(delay_seconds)
    raise CoderError(
        "Coder did not come back with CODER_DISABLE_PASSWORD_AUTH active; "
        "the front-door re-apply is still rolling or the flag was rejected."
    )


def _yaml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _coder_first_user_exists(hostname: str) -> bool:
    try:
        _coder_request(hostname=hostname, method="GET", path="/api/v2/users/first")
    except _CoderHTTPError as exc:
        if exc.status == 404:
            return False
        raise CoderError(f"Unable to determine Coder bootstrap state: HTTP {exc.status}") from exc
    return True


def _create_coder_first_user(
    *, hostname: str, email: str, password: str, attempts: int = 12, delay_seconds: float = 5.0
) -> None:
    path = "/api/v2/users/first"
    payload: dict[str, object] = {
        "email": email,
        "username": _username_from_email(email),
        "name": _display_name_from_email(email),
        "password": password,
    }
    for attempt in range(attempts):
        try:
            _coder_request(
                hostname=hostname,
                method="POST",
                path=path,
                payload=payload,
                expected_statuses={201},
            )
            return
        except _CoderHTTPError as exc:
            if exc.status == 404 and attempt < attempts - 1:
                time.sleep(delay_seconds)
                continue
            raise CoderError(
                f"Coder bootstrap first-user creation failed at POST {path}: HTTP {exc.status}."
            ) from exc
    raise CoderError(f"Coder bootstrap first-user creation failed at POST {path}.")


CODER_WIZARD_TOKEN_LABEL = "dokploy-wizard"
CODER_WIZARD_TOKEN_LIFETIME_SECONDS = 30 * 86400
_CODER_WIZARD_TOKEN_REMINT_WINDOW_SECONDS = 7 * 86400


def _wizard_token_expiring(document: object) -> bool:
    """True when a stored wizard token has no usable expiry horizon left.

    Unknown expiry (`expires_at` empty) is treated as durable: an adopted
    token rotates on the next explicit modify rather than on a guess.
    """
    from dokploy_wizard.state.models import CoderWizardTokenDocument

    if not isinstance(document, CoderWizardTokenDocument) or not document.expires_at:
        return False
    try:
        expires = datetime.datetime.fromisoformat(document.expires_at)
    except ValueError:
        return True
    remaining = (expires - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    return remaining < _CODER_WIZARD_TOKEN_REMINT_WINDOW_SECONDS


def _coder_token_login_type(*, hostname: str, session_token: str) -> str | None:
    """The credential's login type as `GET /api/v2/users/me` answers — three ways.

    A login-type string when the server ACCEPTS the credential; `""` when it
    REFUSES it (401/403/404 — the box experiment showed a deleted personal API
    key 401s and its row disappears from the token list, which answers `null`,
    not `[]`, at v2.40.1); and `None` when no answer arrived (5xx or transport,
    e.g. mid Dokploy's asynchronous service roll) — an unreachable server must
    never read as a revoked token, or a routine redeploy would trigger a
    recovery mint whose own login attempt rides the same blip.
    """
    try:
        response = _coder_request(
            hostname=hostname,
            method="GET",
            path="/api/v2/users/me",
            session_token=session_token,
        )
    except _CoderHTTPError as exc:
        return None if exc.status not in (401, 403, 404) else ""
    except (urlerror.URLError, OSError, ValueError):
        return None
    if not isinstance(response, dict):
        return ""
    return str(response.get("login_type") or "")


def _resolve_coder_session(
    *,
    hostname: str,
    state_dir: Path,
    admin_email: str,
    admin_password: str,
    front_door: bool,
) -> tuple[str, bool, str | None]:
    """The wizard's Coder credential ladder (ADR 0020 correction 8).

    Returns `(session_token, minted_now, logout_token)`. `logout_token` names
    the credential a caller should dispose of when its pass ends — and it is
    ONLY ever a login session this call created: `POST /api/v2/users/logout`
    riding a personal API key DELETES the key (box-measured on the reference
    box, 2026-12-10, with a throwaway token: the POST answers 200, the row
    vanishes from the token list, the next call 401s). The session-leak
    cleanup predates the PAT; the identity timer rode it and killed each
    freshly minted token on its first five-minute pass.

    The ladder: a live document outside the re-mint window rides as-is (the
    liveness probe's answer doubles as the while-unconverted watchdog's);
    a missing document on a non-door box is the historical plain password
    session; anything else re-mints — over the document's own live session
    when the row still authenticates (in-window rotation survives the welded
    password door), over the password door while it is open (the deleted-token
    recovery). A deleted token behind a welded door fails LOUD: the lane has
    no third way in.
    """
    from dokploy_wizard.state.store import (
        load_coder_wizard_token,
        write_coder_wizard_token,
    )

    document = load_coder_wizard_token(state_dir)
    measured = (
        _coder_token_login_type(hostname=hostname, session_token=document.token)
        if document is not None
        else None
    )
    if document is not None and measured != "" and not _wizard_token_expiring(document):
        # `measured is None` (transient) rides the stored token on purpose:
        # the mint below, when one is owed this pass, keeps the patient
        # tokenconfig poller as its oracle (correction 5).
        token = document.token
        minted = False
        logout_token: str | None = None
    elif document is None and not front_door:
        # No door, no need for a PAT: the plain password session is the
        # historical lane and minting would leave a stray token behind. The
        # returned session belongs to the caller to dispose (the timer lane
        # does; the coder phase has always left its login sessions).
        session = _coder_login(hostname=hostname, email=admin_email, password=admin_password)
        return session, False, session
    else:
        if document is not None and measured != "":
            # In-window rotation (or a transient probe miss): ride the token's
            # own still-live session — after the flip the password door is
            # welded shut and the lane must never need it again.
            mint_session = document.token
        else:
            try:
                mint_session = _coder_login(
                    hostname=hostname,
                    email=admin_email,
                    password=admin_password,
                )
            except (_CoderHTTPError, urlerror.URLError, OSError) as exc:
                raise CoderError(
                    "The wizard's Coder API token is gone on the server side and the"
                    f" password lane to re-mint it failed ({exc}). Mint a token named"
                    f" '{CODER_WIZARD_TOKEN_LABEL}' once from the Coder UI, or leave"
                    " the password login enabled for one pass so the lane can heal."
                ) from exc
        fresh = _mint_coder_wizard_token(
            hostname=hostname,
            session_token=mint_session,
            # "me", not the email-derived guess: box-measured the first flip,
            # the owner login is the admin email's local part, and UserParam
            # 404s on a non-self name for a plain member — the self-scope is
            # exactly the permission boundary a mint needs anyway (and the
            # stored login rides the mint response).
            login="me",
        )
        if document is not None and document.password_door_shipped:
            # The weld outlives the credential: a rotated token must not put
            # the shipped flag back into the pending state.
            fresh = dataclasses.replace(fresh, password_door_shipped=True)
        write_coder_wizard_token(state_dir, fresh)
        minted = document is None
        document, token = fresh, fresh.token
        # The mint already recorded this session's login type; the watchdog
        # stays quiet until a later pass' probe.
        measured = None
        # The old credential: dead by the rotation's retire, or the login
        # session this call created.
        logout_token = mint_session
    if (
        document is not None
        and measured
        and measured != document.owner_login_type
    ):
        # Cheap while-unconverted watchdog: the probe doubles as one GET
        # /users/me per pass until the owner account answers `oidc`, so the
        # pass after the human's one-time browser conversion already ships
        # CODER_DISABLE_PASSWORD_AUTH without needing a hint. A measured
        # downgrade back to `password` rewrites too — the gate re-defers,
        # honestly.
        write_coder_wizard_token(
            state_dir,
            dataclasses.replace(
                document,
                owner_login_type=measured,
                updated_at=datetime.datetime.now(datetime.timezone.utc).isoformat(
                    timespec="seconds"
                ),
            ),
        )
    return token, minted, logout_token


def _delete_wizard_named_tokens(
    *,
    hostname: str,
    session_token: str,
    login: str,
) -> None:
    """Retire any existing token named `dokploy-wizard` before re-minting.

    Measured at the v2.39.4 router: token names are unique per user
    (`UniqueIndexAPIKeyName` answers 409 on collision), so rotation is
    delete-then-create. `DELETE /api/v2/users/{user}/keys/{keyid}` answers
    204 with no body; the list route rides the same subtree.
    """
    listed = _coder_request(
        hostname=hostname,
        method="GET",
        path=f"/api/v2/users/{parse.quote(login, safe='')}/keys/tokens",
        session_token=session_token,
    )
    # No include_all: at the pin the list answers only the caller's own
    # tokens (owner-widening is the query param), so a same-name row is by
    # construction ours to retire — no shadowing is possible here.
    rows = [row for row in (listed if isinstance(listed, list) else []) if isinstance(row, dict)]
    for row in rows:
        if not isinstance(row, dict) or str(row.get("token_name") or "") != (
            CODER_WIZARD_TOKEN_LABEL
        ):
            continue
        key_id = str(row.get("id") or "")
        if key_id == "":
            continue
        _coder_request(
            hostname=hostname,
            method="DELETE",
            path=f"/api/v2/users/{parse.quote(login, safe='')}/keys/{key_id}",
            expected_statuses={200, 204},
            session_token=session_token,
        )


def _wait_for_pat_ceiling(
    *,
    hostname: str,
    session_token: str,
    required_ns: int,
    attempts: int = 36,
    delay_seconds: float = 5.0,
) -> None:
    """Block until the RUNNING server's token ceiling can hold `required_ns`.

    Box-taught on the second flip: the compose re-apply hands Dokploy an
    ASYNC deploy, so a mint issued in the same breath races the old container
    — and 2.40's 168h default ceiling answers the wizard's 30-day request
    with a 400. `GET /api/v2/users/me/keys/tokens/tokenconfig` is the exact
    oracle (self-scoped, rides this same session); transport hiccups while
    the service rolls are transient, so the poll keeps knocking, and a
    ceiling that never lifts fails LOUD with the number actually enforced.
    """
    last = "no answer"
    for attempt in range(attempts):
        try:
            response = _coder_request(
                hostname=hostname,
                method="GET",
                path="/api/v2/users/me/keys/tokens/tokenconfig",
                session_token=session_token,
            )
            if isinstance(response, dict):
                try:
                    max_ns = int(response.get("max_token_lifetime") or 0)
                except (TypeError, ValueError):
                    max_ns = 0
                if max_ns >= required_ns:
                    return
                last = f"max_token_lifetime={max_ns}ns"
        except (_CoderHTTPError, urlerror.URLError, OSError, ValueError):
            last = "transient error during service roll"
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    raise CoderError(
        "The Coder server's token ceiling cannot hold the wizard's "
        f"{CODER_WIZARD_TOKEN_LIFETIME_SECONDS // 86400}-day API token "
        f"(tokenconfig reported {last} after {attempts} attempts; the coder "
        "compose ships CODER_MAX_TOKEN_LIFETIME=2160h — check for an override)."
    )


def _mint_coder_wizard_token(
    *,
    hostname: str,
    session_token: str,
    login: str,
) -> CoderWizardTokenDocument:
    """Create the wizard's personal API token over a live admin session.

    `POST /api/v2/users/{user}/keys/tokens` is Coder's PAT mint at v2.39.4
    (coderd/apikey.go — the verb `coder tokens create` rides; the `/pattern`
    route is NEWER Coder and 404s here, box-measured on the first flip).
    Request spelling at the tag (codersdk/apikey.go): `token_name` for the
    label, `lifetime` as a Go duration — i.e. whole nanoseconds (30d =
    2.592e15, exact in float64 JSON). The response carries the key under
    `key`. A same-name leftover is retired first because names are unique per
    user (409 on collision). Lifetime against the gates: 2.39's owner max was
    8760h, but 2.40 cut the default ceiling to 168h and 400s the 30-day mint
    ("lifetime must be less than 168h0m0s", box-measured) — the compose
    render ships CODER_MAX_TOKEN_LIFETIME 2160h for that, and the flip's
    re-apply restarts the server ASYNCHRONOUSLY (Dokploy queues the deploy),
    so the mint first waits for the running server to actually carry the
    ceiling (box-taught: the second flip 400'd racing its own redeploy).
    """
    _wait_for_pat_ceiling(
        hostname=hostname,
        session_token=session_token,
        required_ns=CODER_WIZARD_TOKEN_LIFETIME_SECONDS * 1_000_000_000,
    )
    _delete_wizard_named_tokens(hostname=hostname, session_token=session_token, login=login)
    from dokploy_wizard.state.models import STATE_FORMAT_VERSION, CoderWizardTokenDocument

    response = _coder_request(
        hostname=hostname,
        method="POST",
        path=f"/api/v2/users/{parse.quote(login, safe='')}/keys/tokens",
        payload={
            "token_name": CODER_WIZARD_TOKEN_LABEL,
            "lifetime": CODER_WIZARD_TOKEN_LIFETIME_SECONDS * 1_000_000_000,
        },
        expected_statuses={200, 201},
        session_token=session_token,
    )
    token = str(response.get("key") or "")
    if token == "":
        raise CoderError("Coder returned no key for the wizard API token mint.")
    now = datetime.datetime.now(datetime.timezone.utc)
    expires_at = now + datetime.timedelta(seconds=CODER_WIZARD_TOKEN_LIFETIME_SECONDS)
    return CoderWizardTokenDocument(
        format_version=STATE_FORMAT_VERSION,
        updated_at=now.isoformat(timespec="seconds"),
        # The mint response is {key} only at the pin (GenerateAPIKeyResponse),
        # so the recorded login is whatever identified the caller — "me" is
        # honest about that and nothing reads it for routing.
        login=str(response.get("user_name") or login),
        token=token,
        label=CODER_WIZARD_TOKEN_LABEL,
        expires_at=expires_at.isoformat(timespec="seconds"),
        # Read over the mint session while it is certainly alive: this value
        # is what the front-door deferral gate reads (see the model docstring).
        owner_login_type=_coder_owner_login_type(
            hostname=hostname, session_token=session_token
        ),
    )


def _coder_owner_login_type(*, hostname: str, session_token: str) -> str:
    """The session account's login type (`password`, `oidc`, ...), `""` unknown.

    GET /api/v2/users/me carries `login_type` on the user row (codersdk.User
    at v2.40.1); `me` rides the same self-scope the mint proved exists for
    this lane, so no extra privilege or hostname guesswork is needed.
    """
    response = _coder_request(
        hostname=hostname,
        method="GET",
        path="/api/v2/users/me",
        session_token=session_token,
    )
    if not isinstance(response, dict):
        return ""
    return str(response.get("login_type") or "")


def _coder_password_auth_enabled(*, hostname: str) -> bool:
    """True unless the server itself reports password login switched off.

    `GET /api/v2/users/authmethods` is Coder's UNAUTHENTICATED capability
    door (userauth.go at v2.39.4:814 answers password.enabled =
    !DisablePasswordAuth; router line: r.Get("/authmethods") — one word, no
    hyphen, and the per-user /users/{user}/login-type route nearby needs a
    session, so it cannot serve a lane that may have lost the password door).
    Anything other than a clean `password.enabled: false` — including a
    request miss — keeps the historical behavior: skipping the align lane on
    an unknowable oracle is as much a guess as aligning on one.
    """
    try:
        response = _coder_request(
            hostname=hostname, method="GET", path="/api/v2/users/authmethods"
        )
    except Exception:  # noqa: BLE001 - capability probes default to old behavior
        return True
    password = response.get("password")
    if not isinstance(password, dict):
        return True
    return bool(password.get("enabled", True))


def _coder_login(*, hostname: str, email: str, password: str) -> str:
    response = _coder_request(
        hostname=hostname,
        method="POST",
        path="/api/v2/users/login",
        payload={"email": email, "password": password},
        expected_statuses={200, 201},
    )
    token = response.get("session_token")
    if not isinstance(token, str) or token == "":
        raise CoderError("Coder login response did not include a session token.")
    return token


def _coder_logout(*, hostname: str, session_token: str) -> None:
    """Delete a login-session token created by `_coder_login` (best effort).

    `/api/v2/users/login` mints a PERSISTENT session (unlike the one Coder's
    own UI cookie flow issues at sign-in): leaving every sync pass logged in
    piles a visible row onto the user's tokens page each run. Measured on the
    box at the v2.39.4 pin: POST /api/v2/users/logout answers 200 "Logged
    out!" and the token is dead on reuse (401); DELETE answers 404. The DELETE
    fallback keeps the lane honest on newer builds that renamed the verb, and
    a miss either way is a leak to tolerate, not a reason to fail a pass.
    """
    for method in ("POST", "DELETE"):
        try:
            _coder_request(
                hostname=hostname,
                method=method,
                path="/api/v2/users/logout",
                expected_statuses={200, 204},
                session_token=session_token,
            )
            return
        except (CoderError, _CoderHTTPError):
            continue


def _coder_request(
    *,
    hostname: str,
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
    expected_statuses: set[int] | None = None,
    session_token: str | None = None,
) -> dict[str, object]:
    if expected_statuses is None:
        expected_statuses = {200}
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Host": hostname,
    }
    if session_token is not None:
        # Measured on the box at the v2.39.4 pin: `Coder-Session-Token` is the
        # accepted spelling (`CoderSessionToken` and ?session_token= → 401).
        headers["Coder-Session-Token"] = session_token
    req = urlrequest.Request(
        f"https://127.0.0.1{path}",
        data=body,
        headers=headers,
        method=method,
    )
    try:
        context = ssl._create_unverified_context()
        opener = urlrequest.build_opener(urlrequest.HTTPSHandler(context=context))
        with opener.open(req, timeout=20) as response:
            raw = response.read().decode("utf-8", "ignore")
            if response.status not in expected_statuses:
                raise CoderError(f"Coder request {method} {path} returned HTTP {response.status}.")
            return {} if raw == "" else json.loads(raw)
    except urlerror.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "ignore").strip()
        except Exception:  # noqa: BLE001 - body is best-effort context
            detail = ""
        raise _CoderHTTPError(status=exc.code, body=detail[:200]) from exc


# Gitea's compose exposes 3000 on the shared overlay (no publish); workspaces
# reach the identity lane door at that service DNS name.
_GITEA_INTERNAL_PORT = 3000
# Gitea's admin user list defaults to 30 rows per page; paginate to stay
# correct at stack scale (the box scale is tiny, the cap keeps bugs bounded).
_GITEA_PAGE_SIZE = 30
_GITEA_MAX_PAGES = 20


def _gitea_api_request(
    *,
    hostname: str,
    method: str,
    path: str,
    token: str,
    payload: dict[str, object] | None = None,
) -> tuple[int | None, object]:
    """One Gitea API call with the provisioner token through the loopback edge.

    Same door the Gitea pack itself uses: the host has no route into the
    swarm overlay (measured 2026-12-13 — never UFW, it sat inactive) and the
    pack publishes no host port, so the HTTPS-only edge on loopback is the
    door, answered with the pack hostname as Host.
    """
    headers = {
        "Host": hostname,
        "Accept": "application/json",
        "Authorization": f"Token {token}",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urlrequest.Request(
        f"https://127.0.0.1{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        context = ssl._create_unverified_context()
        opener = urlrequest.build_opener(urlrequest.HTTPSHandler(context=context))
        with opener.open(req, timeout=20) as response:
            raw = response.read().decode("utf-8", "ignore")
            return response.status, (json.loads(raw) if raw else None)
    except urlerror.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8", "ignore") or "null")
        except Exception:
            return exc.code, None
    except (urlerror.URLError, TimeoutError, OSError):
        return None, None


def _gitea_admin_user_rows(*, hostname: str, token: str) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    page = 1
    while page <= _GITEA_MAX_PAGES:
        status, payload = _gitea_api_request(
            hostname=hostname,
            method="GET",
            path=f"/api/v1/admin/users?page={page}",
            token=token,
        )
        if status != 200 or not isinstance(payload, list):
            raise CoderError(f"Gitea admin user list failed (HTTP {status}).")
        rows.extend(row for row in payload if isinstance(row, dict))
        if len(payload) < _GITEA_PAGE_SIZE:
            break
        page += 1
    return rows


def _casdoor_identity_pass(
    *,
    state_dir: Path,
    api: object,
    seed: object,
) -> tuple[dict[str, str] | None, dict[str, set[str]] | None, list[str]]:
    """Carry the roster into the IdP and read it back as the authority.

    ADR 0020 rung F: once the box is federated, the Casdoor organization —
    not Coder — is where people exist. The pass first converges the seed
    (declaring a person in the env file must reach the IdP within the timer
    cadence, and password carryover is the rung-E contract), then returns
    the org's login -> email map for the surface lanes to consume. Presence
    in the org IS the deprovision signal: removing a person from Casdoor is
    what disables their surface accounts downstream (the claim-ledger
    doctrine unchanged, only its source moved).

    Also returns the per-login group names (measured shape: ``groups`` on
    the user row is a list of ``"<org>/<name>"`` strings; joining rides the
    update-user columns lane), which the FileX lane mirrors into its gate
    group — the ADR 0018 "group membership is the only checkbox" moment.

    Returns (None, None, notes) when the pass could not run at all — callers
    keep the Coder roster and the honest note; an identity convenience never
    takes the pass down.
    """

    from dokploy_wizard.casdoor.seed import CasdoorRuntimeApi, CasdoorSeedConfig, seed_casdoor
    from dokploy_wizard.state.store import load_casdoor_provisioner

    if not isinstance(api, CasdoorRuntimeApi) or not isinstance(seed, CasdoorSeedConfig):
        # Non-federated box (CASDOOR_ENABLED=0): local auth is the doctrine
        # here, not a failure — stay silent so the notes tuple keeps its
        # pre-rung-F shape on every pass. The branches below DO note, because
        # there the box WAS federated and something went wrong.
        return None, None, []
    notes: list[str] = []
    provisioner = load_casdoor_provisioner(state_dir)
    if provisioner is None:
        return None, None, [
            "Casdoor identity pass skipped: no provisioner document yet (shared-core "
            "has not seeded this box?)."
        ]
    if not api.sign_in(
        organization=provisioner.organization,
        username=provisioner.username,
        password=provisioner.init_password,
    ):
        return None, None, ["Casdoor identity pass skipped: built-in admin sign-in rejected."]
    result = seed_casdoor(api, seed)
    notes.extend(result.notes)
    users = api.list_users(seed.organization)
    roster = {
        str(user["name"]): str(user.get("email") or f"{user['name']}@{seed.display_name}")
        for user in users
        if isinstance(user, dict) and user.get("name")
    }
    groups: dict[str, set[str]] = {}
    for user in users:
        if not isinstance(user, dict) or not user.get("name"):
            continue
        memberships: set[str] = set()
        for entry in user.get("groups") or []:
            text = str(entry or "").strip().lstrip("/")
            _, _, name = text.partition("/")
            if name:
                memberships.add(name.lower())
        groups[str(user["name"])] = memberships
    if not roster:
        return None, None, [*notes, "Casdoor identity pass: org is empty; keeping the Coder roster."]
    return roster, groups, notes


def _convert_coder_door_login_types(
    *,
    stack_name: str,
    casdoor_roster: Mapping[str, str],
) -> list[str]:
    """Convert casdoor-roster Coder rows to the OIDC login type (ADR 0020 correction 21).

    At the v2.40.1 pin there is NO single-shot conversion to ride: the
    `/api/v2/users/{user}/login-type` route is GET-only (PATCH and PUT both
    answer 405, box-measured), `coder users` has no `update` subcommand, and
    the one server lane that converts — POST `/api/v2/users/{user}/convert-login`
    — is a two-step browser handshake: it issues an OAuth state JWT that only
    completes by riding the OIDC callback, which no headless pass can finish
    (and a human completing it is exactly the revert-prone manual step this
    lane removes). So the wizard mirrors the handshake's own completion write
    — `userauth.go` `db.UpdateUserLoginType`, a system-restricted
    `UPDATE users SET login_type = 'oidc'` leaving the password hash in place
    (that is what lets the server's own flow convert back) — over the same
    psql-on-shared-postgres channel the Gitea identity weld already runs.
    Rows are matched by username OR email against the org roster, so a legacy
    row and a JIT row re-typed by hand land the same way; people outside the
    org (none on a front-door box by doctrine, but an adopted Coder-only
    account answers here) keep their password door.

    Idempotent and drift-proof: converged rows answer zero-affected, so the
    lane is a no-op note on healthy passes, and a row that ever drifts back
    to `password` — the "Coder keeps reverting" symptom, whatever wrote it —
    re-converts on the next pass (or the next timer tick). Skipping is
    honest: no shared-postgres container, no coder database, or a SQL failure
    returns notes, and the deferral in `_federated_oidc_values` keeps the
    password form visible rather than trapping anyone.
    """
    from dokploy_wizard.dokploy.gitea import _find_running_container, _weld_psql

    def quote(text: str) -> str:
        return text.replace("'", "''")

    underscored = stack_name.replace("-", "_")
    database = f"{underscored}_coder"
    service_name = f"{stack_name}-shared-postgres"
    container_id = _find_running_container(service_name)
    if container_id is None:
        return [f"Skipped Coder door conversion: no running container for '{service_name}'."]
    try:
        answered = _weld_psql(
            container_id,
            "postgres",
            f"select datname from pg_database where datname = '{quote(database)}'",
        )
    except RuntimeError as error:
        return [f"Skipped Coder door conversion: {error}"]
    if database not in {line.strip() for line in answered.splitlines() if line.strip()}:
        return [f"Skipped Coder door conversion: database '{database}' not found."]
    pairs = sorted(
        (login.strip().lower(), (email or "").strip().lower())
        for login, email in casdoor_roster.items()
        if login and login.strip()
    )
    if not pairs:
        return []
    values = ", ".join(f"('{quote(login)}', '{quote(email)}')" for login, email in pairs)
    sql = (
        f"with params(login, email) as (values {values}) "
        "update users as u set login_type = 'oidc' from params "
        "where u.login_type = 'password' "
        "and (lower(u.username) = params.login "
        "or (params.email <> '' and lower(u.email) = params.email)) "
        "returning u.username"
    )
    try:
        converted_rows = _weld_psql(container_id, database, sql)
    except RuntimeError as error:
        return [f"Skipped Coder door conversion: {error}"]
    names = {line.strip().lower() for line in converted_rows.splitlines() if line.strip()}
    # psql answers `UPDATE ... RETURNING` with the affected-count command tag
    # on its own line (box-measured on the correction-21 second pass: the
    # zero-affected tag surfaced as a converted login named 'update 0').
    # Coder usernames never carry spaces, so `<verb> <count>` is noise.
    names = {name for name in names if not re.fullmatch(r"(update|insert|delete|select) \d+", name)}
    if not names:
        return []
    roster_by_login = {login.strip().lower(): login.strip() for login in casdoor_roster if login.strip()}
    by_email = {
        (email or "").strip().lower(): login.strip()
        for login, email in casdoor_roster.items()
        if login and login.strip() and email and email.strip()
    }
    return [
        f"Converted Coder login '{roster_by_login.get(name) or by_email.get(name) or name}' "
        "to the Casdoor door (login type oidc)."
        for name in sorted(names)
    ]


def _refresh_coder_token_login_type(
    *,
    state_dir: Path,
    hostname: str,
    session_token: str,
) -> None:
    """Mirror the stored credential's live login type onto the token document.

    The deferral in `_federated_oidc_values` reads the document, not the
    database, so after a DB-side conversion the document must be re-measured
    or the flag stays deferred for a pass. Only a real answer rewrites it: a
    refused or unreachable `/users/me` keeps the stored value (fail-safe —
    the form stays visible rather than the flag shipping on a guess).
    """
    from dokploy_wizard.state.store import load_coder_wizard_token, write_coder_wizard_token

    document = load_coder_wizard_token(state_dir)
    if document is None:
        return
    login_type = _coder_token_login_type(hostname=hostname, session_token=session_token)
    if not login_type or login_type == document.owner_login_type:
        return
    write_coder_wizard_token(
        state_dir,
        dataclasses.replace(
            document,
            owner_login_type=login_type,
            updated_at=datetime.datetime.now(datetime.timezone.utc).isoformat(
                timespec="seconds"
            ),
        ),
    )


def _coder_roster(*, coder_hostname: str, session_token: str) -> dict[str, str]:
    """Current (non-deleted) Coder users as ``login -> real email``.

    Deleted rows carry status ``deleted`` on the list (measured, v2.39.4) and
    every identity surface treats them as absent; disable-not-delete then
    lives on each surface's own claim mechanism.
    """
    users = _coder_request(
        hostname=coder_hostname,
        method="GET",
        path="/api/v2/users",
        session_token=session_token,
    )
    rows = users.get("users")
    roster: dict[str, str] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or str(row.get("status") or "") == "deleted":
            continue
        login = str(row.get("username") or "").lower()
        email = str(row.get("email") or "").lower()
        if login and email:
            roster[login] = email
    return roster


def _coder_user_ids(*, coder_hostname: str, session_token: str) -> dict[str, tuple[str, str]]:
    """Current (non-deleted) Coder users as ``login -> (user id, login type)``.

    Same rows and the same deleted-status rule as `_coder_roster`; the align
    lane needs the id (password mutations are addressed by user id, while the
    roster keys everything by login) and the login type (the ADR 0020
    correction-21 skip: an oidc-typed row answers every password probe with
    "Incorrect login type", and aligning on that read would re-PUT a hash
    the door never checks, every pass).
    """
    users = _coder_request(
        hostname=coder_hostname,
        method="GET",
        path="/api/v2/users",
        session_token=session_token,
    )
    rows = users.get("users")
    ids: dict[str, tuple[str, str]] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or str(row.get("status") or "") == "deleted":
            continue
        login = str(row.get("username") or "").lower()
        user_id = str(row.get("id") or "")
        if login and user_id:
            ids[login] = (user_id, str(row.get("login_type") or ""))
    return ids


_COLLABORATOR_PASSWORD_PREFIX = "CODER_COLLABORATOR_PASSWORD_"


def parse_collaborator_passwords(values: Mapping[str, str]) -> dict[str, str]:
    """Declared per-person passwords from the env file (ADR 0016).

    ``CODER_COLLABORATOR_PASSWORD_<LOGIN>``: the login uppercased with ``-``
    spelled as ``_`` (env keys cannot carry a dash); the suffix lowercased back
    and ``_`` re-spelled as ``-`` recovers the login, and Coder usernames
    cannot contain an underscore, so the round trip is lossless. The value is
    verbatim what `parse_env_file` stored (it trims whitespace, never quotes —
    passwords may carry a literal ``"``). An empty value is unset, the rule
    every other env key follows. No roster filtering here: roster-matching (and
    the typo catcher for misses) happens where the live roster is in hand.
    """
    passwords: dict[str, str] = {}
    for key, value in values.items():
        if not key.startswith(_COLLABORATOR_PASSWORD_PREFIX):
            continue
        login = key[len(_COLLABORATOR_PASSWORD_PREFIX) :].lower().replace("_", "-")
        if login == "" or value == "":
            continue
        passwords[login] = value
    return passwords


def _collaborator_warning_notes(
    declared: Mapping[str, str], roster: Mapping[str, str]
) -> list[str]:
    """One honest note per declared login that no Coder user carries.

    Almost always a typo in the env key — the warning is why the parser keeps
    unmatched declarations instead of dropping them silently.
    """
    return [
        f"Warning: {_COLLABORATOR_PASSWORD_PREFIX}{login.upper().replace('-', '_')} "
        f"matches no Coder user (typo, or the person was deleted?)."
        for login in sorted(declared)
        if login not in roster
    ]


def _align_coder_passwords(
    *,
    hostname: str,
    session_token: str,
    coder_users: Mapping[str, str],
    collaborator_passwords: Mapping[str, str],
) -> list[str]:
    """Keep declared collaborator passwords true on Coder itself (ADR 0016).

    The oracle is the person's own login (measured lane rules): a success
    proves alignment, so undeclared rows and converged rows are untouched.
    On a refused login the admin sets the password — measured at the v2.39.4
    pin, `PUT /api/v2/users/{id}/password` by an admin session carries no old
    password and needs `force: true` (self-service confirmations are checked
    on that route). The login the oracle mints is logged out (session-leak
    doctrine, `54801d4`). Anything that is not a plain refusal (network miss,
    5xx) spares the row: aligning on an unknowable oracle is a guess.
    """
    notes: list[str] = []
    ids: dict[str, tuple[str, str]] | None = None
    if collaborator_passwords and not _coder_password_auth_enabled(hostname=hostname):
        # ADR 0020 front-door: the oracle IS a login, and under
        # CODER_DISABLE_PASSWORD_AUTH every probe 403s — a lane that "aligned"
        # on that signal would PUT every declared row on every pass. The
        # server's own capability door settles it; silence, not guesses.
        return notes
    for login in sorted(collaborator_passwords):
        email = coder_users.get(login)
        if email is None:
            continue
        try:
            probe = _coder_login(hostname=hostname, email=email, password=collaborator_passwords[login])
        except _CoderHTTPError as exc:
            if exc.status not in (401, 403):
                notes.append(
                    f"Skipped Coder password align for '{login}': login probe answered HTTP {exc.status}."
                )
                continue
        except CoderError:
            notes.append(f"Skipped Coder password align for '{login}': login probe was unreadable.")
            continue
        else:
            _coder_logout(hostname=hostname, session_token=probe)
            continue
        if ids is None:
            ids = _coder_user_ids(coder_hostname=hostname, session_token=session_token)
        entry = ids.get(login)
        if entry is None:
            notes.append(f"Skipped Coder password align for '{login}': user id not found (raced delete?).")
            continue
        user_id, login_type = entry
        if login_type and login_type != "password":
            # ADR 0020 correction 21: the door owns this credential — a
            # password probe on a converted row always 401s "Incorrect login
            # type", and a lane that PUT on that signal would re-write a hash
            # nothing reads, every pass, forever.
            notes.append(
                f"Skipped Coder password align for '{login}': login type is "
                f"'{login_type}' (the Casdoor door owns this credential)."
            )
            continue
        try:
            _coder_request(
                hostname=hostname,
                method="PUT",
                path=f"/api/v2/users/{user_id}/password",
                payload={
                    "user_id": user_id,
                    "old_password": "",
                    "password": collaborator_passwords[login],
                    "confirm_password": collaborator_passwords[login],
                    "force": True,
                },
                session_token=session_token,
            )
        except (CoderError, _CoderHTTPError) as exc:
            status = getattr(exc, "status", None)
            reason = f"HTTP {status}" if isinstance(status, int) else "request failed"
            notes.append(f"Coder password align for '{login}' did not complete: {reason}.")
            continue
        notes.append(f"Aligned Coder password for '{login}' to the declared collaborator password.")
    return notes


def _gitea_basic_auth_matches(*, hostname: str, username: str, password: str) -> bool:
    """True only when Gitea accepts ``username:password`` basic auth.

    Same loopback edge as the token lane (basic auth rides the pack hostname
    in the Host header, HTTPS, unverified context). A non-401 refusal counts
    as "matches": the account might be inactive or the edge hiccuped, and the
    align lane must not treat an unknowable answer as drift. Gitea basic auth
    is stateless — no lockout oracle to protect here (unlike FileX).
    """
    credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
    req = urlrequest.Request(
        "https://127.0.0.1/api/v1/user",
        method="GET",
        headers={
            "Host": hostname,
            "Accept": "application/json",
            "Authorization": f"Basic {credentials}",
        },
    )
    try:
        context = ssl._create_unverified_context()
        opener = urlrequest.build_opener(urlrequest.HTTPSHandler(context=context))
        with opener.open(req, timeout=20):
            return True
    except urlerror.HTTPError as exc:
        return exc.code != 401
    except (urlerror.URLError, TimeoutError, OSError):
        return True


def _align_gitea_passwords(
    *,
    gitea_hostname: str,
    provisioner_token: str,
    gitea_rows: Sequence[object],
    coder_users: Mapping[str, str],
    collaborator_passwords: Mapping[str, str],
) -> list[str]:
    """Keep declared collaborator passwords true on Gitea (ADR 0016).

    Only rows that already stand for the declared person's email are probed (a
    missing account is the spring lane's job, seeded with the declared password
    on create). A refused basic auth is repaired by the admin PATCH — measured
    route: `PATCH /api/v1/admin/users/{username}` takes `password` directly
    (it is the same route the active-flag flips ride).
    """
    notes: list[str] = []
    rows_by_email = {
        str(row.get("email") or "").lower(): row
        for row in gitea_rows
        if isinstance(row, dict) and row.get("email")
    }
    for login in sorted(collaborator_passwords):
        email = coder_users.get(login)
        if email is None:
            continue
        row = rows_by_email.get(email)
        if row is None:
            continue
        username = str(row.get("username") or login)
        if _gitea_basic_auth_matches(
            hostname=gitea_hostname, username=username, password=collaborator_passwords[login]
        ):
            continue
        status, _payload = _gitea_api_request(
            hostname=gitea_hostname,
            method="PATCH",
            path=f"/api/v1/admin/users/{parse.quote(username, safe='')}",
            token=provisioner_token,
            payload={"password": collaborator_passwords[login]},
        )
        if status != 200:
            raise CoderError(f"Gitea password align for '{login}' returned HTTP {status}.")
        notes.append(f"Aligned Gitea password for '{login}' to the declared collaborator password.")
    return notes


# The pre-email-fix lane value (see FILEXPROV): an account row riding this
# email is the lane's own legacy twin, not a manual account — the lane's
# rules own it, the identity pre-flight never touches it.
_FILEX_LEGACY_EMAIL_SUFFIX = "@coder.wizard.local"


def _filex_api_request(
    *,
    hostname: str,
    method: str,
    path: str,
    token: str,
    body: dict[str, object] | None = None,
) -> tuple[int | None, object]:
    """One FileX API call with the provisioner token through the loopback edge.

    Same door the FileX pack itself uses (no host route into the swarm
    overlay, no published host port; the HTTPS-only edge answers on loopback
    with the pack hostname as Host). An
    empty token sends no Authorization header at all — the login oracle is a
    tokenless POST, and a bare `Bearer ` risks a parse-rejection that would
    read as a credential refusal.
    """
    headers = {"Host": hostname, "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urlrequest.Request(f"https://127.0.0.1{path}", data=data, method=method, headers=headers)
    try:
        context = ssl._create_unverified_context()
        opener = urlrequest.build_opener(urlrequest.HTTPSHandler(context=context))
        with opener.open(req, timeout=20) as response:
            raw = response.read().decode("utf-8", "ignore")
            return response.status, (json.loads(raw) if raw else None)
    except urlerror.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8", "ignore") or "null")
        except Exception:
            return exc.code, None
    except (urlerror.URLError, TimeoutError, OSError):
        return None, None


def _filex_login_matches(*, hostname: str, email: str, password: str) -> bool:
    """True only when FileX accepts the credentials at its own login route.

    Same door and body the pack's admin-login probe uses (`POST
    /api/auth/login` with email + password, token on 200). Measured: the login
    throttle is per account and locks at 5 failed strikes, so this oracle
    burns exactly one strike **only while the row is drifted** — a converged
    pass succeeds (and success resets strikes), an unreachable service returns
    "matches" so align never guesses.
    """
    status, body = _filex_api_request(
        hostname=hostname,
        method="POST",
        path="/api/auth/login",
        token="",
        body={"email": email, "password": password},
    )
    if status is None:
        return True
    return status == 200 and isinstance(body, dict) and isinstance(body.get("token"), str)


def _align_filex_passwords(
    *,
    hostname: str,
    provisioner_token: str,
    rows: Sequence[object],
    coder_users: Mapping[str, str],
    collaborator_passwords: Mapping[str, str],
) -> list[str]:
    """Keep declared collaborator passwords true on FileX (ADR 0016).

    Only accounts that already stand for the declared email are probed (the
    pre-flight spring seeds missing rows with the declared password). On a
    refused login the admin PATCH carries the declared secret — measured
    route: `PATCH /api/admin/users/{id}` with `{"password": ...}` answers
    200. The row id rides the same users snapshot the pre-flight already lists.
    """
    notes: list[str] = []
    rows_by_email = {
        str(row.get("email") or "").lower(): row
        for row in rows
        if isinstance(row, dict) and row.get("email")
    }
    for login in sorted(collaborator_passwords):
        email = coder_users.get(login)
        if email is None:
            continue
        row = rows_by_email.get(email)
        if row is None:
            continue
        if _filex_login_matches(hostname=hostname, email=email, password=collaborator_passwords[login]):
            continue
        user_id = row.get("id")
        if not isinstance(user_id, (int, str)) or str(user_id) == "":
            notes.append(f"Skipped FileX password align for '{login}': account row carries no id.")
            continue
        status, _body = _filex_api_request(
            hostname=hostname,
            method="PATCH",
            path=f"/api/admin/users/{parse.quote(str(user_id), safe='')}",
            token=provisioner_token,
            body={"password": collaborator_passwords[login]},
        )
        if status != 200:
            raise CoderError(f"FileX password align for '{login}' returned HTTP {status}.")
        notes.append(f"Aligned FileX password for '{login}' to the declared collaborator password.")
    return notes


def _mirror_shared_group_membership(
    *,
    hostname: str,
    provisioner_token: str,
    coder_users: Mapping[str, str],
    rows: list[dict],
    shared_gate_group: str,
    casdoor_groups: Mapping[str, set[str]] | None,
) -> list[str]:
    """Mirror the Casdoor gate group into FileX (ADR 0018 checkbox, automated).

    The shared folder's access story is FileX group membership; the people
    story lives in Casdoor. This lane is the bridge: every roster person
    whose IdP row carries the gate group joins the FileX group of the same
    name. Additive by design (the folder lane's admin seeding floors the
    membership; departures are a future deprovision story, reported once
    the FileX side grows a removal route). Inert on non-federated passes
    (no group signal) and on packs without the gate group (the FileX folder
    lane owns group creation; a missing row means that lane has not run).
    Measured 2026-12-10 at the pinned build: the user row's ``groups`` field
    lists ``"<org>/<name>"`` strings, the member list reads exactly via
    ``GET /api/admin/groups/{id}`` (``members[].user_id``), and joins are the
    already-pinned ``POST /api/admin/groups/{id}/members {"user_ids":[…]}``
    (idempotent; 409-safe).
    """
    if not shared_gate_group or casdoor_groups is None:
        return []
    wanted = sorted(
        login
        for login in coder_users
        if shared_gate_group.lower() in {g.lower() for g in casdoor_groups.get(login, set())}
    )
    if not wanted:
        return []
    _status, groups_body = _filex_api_request(
        hostname=hostname, method="GET", path="/api/admin/groups", token=provisioner_token
    )
    group_rows = groups_body if isinstance(groups_body, list) else (groups_body or {}).get(
        "groups", []
    )
    group_row = next(
        (
            row
            for row in group_rows
            if isinstance(row, dict)
            and str(row.get("name") or "").lower() == shared_gate_group.lower()
        ),
        None,
    )
    if not isinstance(group_row, dict):
        return [
            f"Casdoor group '{shared_gate_group}' not mirrored: FileX group does not "
            "exist yet (the FileX folder lane creates it)."
        ]
    group_id = str(group_row.get("id") or "")
    if not group_id:
        return []
    detail_status, detail = _filex_api_request(
        hostname=hostname,
        method="GET",
        path=f"/api/admin/groups/{parse.quote(group_id, safe='')}",
        token=provisioner_token,
    )
    current = {
        str(member.get("user_id") or "")
        for member in (detail or {}).get("members", [])
        if isinstance(detail, dict) and isinstance(member, dict)
    }
    if detail_status != 200:
        current = set()  # unknown members: the idempotent join re-seeds what it can
    ids_by_email = {
        str(row.get("email") or "").lower(): str(row.get("id") or "")
        for row in rows
        if isinstance(row, dict)
    }
    missing: list[object] = []
    notes: list[str] = []
    for login in wanted:
        email = coder_users[login]
        user_id = ids_by_email.get(email.lower(), "")
        if not user_id:
            notes.append(
                f"Could not mirror '{login}' into FileX group '{shared_gate_group}': "
                "no account row for their email."
            )
            continue
        if user_id in current:
            continue
        missing.append(int(user_id) if user_id.isdigit() else user_id)
        notes.append(f"Mirrored Casdoor group '{shared_gate_group}': joined '{login}' in FileX.")
    if missing:
        joined = _filex_api_request(
            hostname=hostname,
            method="POST",
            path=f"/api/admin/groups/{parse.quote(group_id, safe='')}/members",
            token=provisioner_token,
            body={"user_ids": missing},
        )
        if joined[0] not in (200, 201, 204, 409):
            notes.append(
                f"FileX refused the mirrored membership for group '{shared_gate_group}' "
                f"(HTTP {joined[0]})."
            )
    return notes


def _sync_filex_identities(
    *,
    hostname: str,
    provisioner_token: str,
    coder_users: Mapping[str, str],
    password: str,
    collaborator_passwords: Mapping[str, str] | None = None,
    s3_endpoint_url: str = "",
    s3_access_key: str = "",
    s3_secret_key: str = "",
    shared_gate_group: str = "",
    casdoor_groups: Mapping[str, set[str]] | None = None,
) -> list[str]:
    """Pre-stand each roster person's FileX account (the one-ID plan).

    The lookup mirrors the boot lane exactly — find the person's row by their
    real email; a username owned by any other email is a manual account (or
    a legacy twin) and keeps its own secret and meaning; only a fully free
    login gets created, with the lane password for them (declared collaborator
    password when one is set, else the stack password the lane would always
    have used). A person whose account already stands changes nothing here —
    except declared people, whose standing row gets the password align (ADR
    0016): the pre-flight and the boot lane converge on the same row and never
    twin, and the align oracle only consumes a lockout strike while drifted.
    """
    status, users = _filex_api_request(
        hostname=hostname, method="GET", path="/api/admin/users", token=provisioner_token
    )
    if status != 200:
        raise CoderError(f"FileX identity pre-flight list failed (HTTP {status}).")
    rows = (
        users
        if isinstance(users, list)
        else (users or {}).get("users", [])
        if isinstance(users, dict)
        else []
    )
    emails = {
        str(row.get("email") or "").lower() for row in rows if isinstance(row, dict)
    }
    names = {
        str(row.get("username") or "").lower() for row in rows if isinstance(row, dict)
    }
    declared = collaborator_passwords or {}
    notes: list[str] = []
    for login in sorted(coder_users):
        email = coder_users[login]
        if email in emails:
            continue
        if login in names:
            # Manual owner or legacy twin: the lane's rules already cover it.
            continue
        status, _body = _filex_api_request(
            hostname=hostname,
            method="POST",
            path="/api/admin/users",
            token=provisioner_token,
            body={
                "email": email,
                "username": login,
                "role": "user",
                "password": declared.get(login) or password,
            },
        )
        if status not in (200, 201):
            raise CoderError(f"FileX identity pre-flight create for '{login}' failed (HTTP {status}).")
        notes.append(f"Created FileX account '{login}' (identity pre-flight).")
    notes.extend(
        _align_filex_passwords(
            hostname=hostname,
            provisioner_token=provisioner_token,
            rows=rows,
            coder_users=coder_users,
            collaborator_passwords=declared,
        )
    )
    notes.extend(
        _mirror_shared_group_membership(
            hostname=hostname,
            provisioner_token=provisioner_token,
            coder_users=coder_users,
            rows=rows,
            shared_gate_group=shared_gate_group,
            casdoor_groups=casdoor_groups,
        )
    )
    notes.extend(
        _ensure_filex_private_storages(
            hostname=hostname,
            provisioner_token=provisioner_token,
            coder_users=coder_users,
            rows=rows,
            s3_endpoint_url=s3_endpoint_url,
            s3_access_key=s3_access_key,
            s3_secret_key=s3_secret_key,
        )
    )
    return notes


def _ensure_filex_private_storages(
    *,
    hostname: str,
    provisioner_token: str,
    coder_users: Mapping[str, str],
    rows: list[dict],
    s3_endpoint_url: str,
    s3_access_key: str,
    s3_secret_key: str,
) -> list[str]:
    """Give every roster person a `Private-<login>` folder (ADR 0018).

    The folder is a FileX storage row on the SAME bucket the team folder
    uses, under prefix `private/<login>` — bucket-level versioning and
    FileX's write-once-never-truly-overwrite semantics therefore apply to
    private exactly as they do to shared (the parity the operator asked
    for). RBAC is enabled and the person is granted `owner` at the storage
    root, so the folder is theirs alone. Measured exceptions and shapes
    (reference box, 2026-12-10, error-driven probes): the create body wants
    `mount_path:"/"` (omitting it leaves the row mounted at `""`); a row
    whose `last_sync_state` reads `failed` is almost always a wrong-backend-
    creds row — feeding the FileX-minted door key (`FLXM…`) where SeaweedFS
    expects its own generated pair yields `sync=failed` and a misleading
    `InvalidAccessKeyId` from the door, and the cure is PATCH with the FULL
    config object plus POST /api/admin/storages/{id}/sync (measured: flips
    the row back to ok); user grants revoke at DELETE /api/files/permissions/
    {id} and group grants at DELETE /api/files/permissions/groups/{id} —
    grant ids are kind-scoped. The sidebar "Shared" chip is access-derived
    (FileX badges every storage carrying any grant row, self-grants
    included), and a zero-grant non-admin cannot reach an rbac-on storage
    at all — turning RBAC off instead opens every private row to every
    user — so the lane grants UNIFORMLY: every person, admin included,
    carries exactly one owner grant on their private row and the chip
    lands on everyone's row alike (owner decision 2026-12-10). Foreign
    grants (group rows, other users' rows) are pruned. The
    workspace boot lane mounts the folder as ~/private the moment it
    appears in the S3 listing — no other wiring. Inert (returns no notes)
    without the S3 backend triple, which keeps legacy callers and
    packs-off renders exactly as before.
    """
    from dokploy_wizard.packs.filex.reconciler import FILEX_BUCKET, FILEX_S3_REGION

    if not s3_endpoint_url or not s3_access_key or not s3_secret_key:
        return []
    notes: list[str] = []
    status, storages = _filex_api_request(
        hostname=hostname, method="GET", path="/api/admin/storages", token=provisioner_token
    )
    if status != 200:
        raise CoderError(f"FileX private-folder list failed (HTTP {status}).")
    storage_rows = storages if isinstance(storages, list) else (storages or {}).get("storages", [])
    by_name = {
        str(row.get("name") or "").lower(): row
        for row in storage_rows
        if isinstance(row, dict)
    }
    grant_status, grants_body = _filex_api_request(
        hostname=hostname, method="GET", path="/api/admin/grants", token=provisioner_token
    )
    grant_rows = grants_body if isinstance(grants_body, list) else (grants_body or {}).get("grants", [])
    if grant_status != 200:
        raise CoderError(f"FileX private-folder grant list failed (HTTP {grant_status}).")
    user_ids = {
        str(row.get("email") or "").lower(): str(row.get("id") or "")
        for row in rows
        if isinstance(row, dict)
    }

    def storage_config(login: str) -> dict[str, object]:
        return {
            "bucket": FILEX_BUCKET,
            "prefix": f"private/{login}",
            "endpoint": s3_endpoint_url,
            "region": FILEX_S3_REGION,
            "path_style": True,
            "access_key": s3_access_key,
            "secret_key": s3_secret_key,
        }

    for login in sorted(coder_users):
        email = coder_users[login]
        storage_name = f"Private-{login}"
        row = by_name.get(storage_name.lower())
        if row is None:
            created_status, created = _filex_api_request(
                hostname=hostname,
                method="POST",
                path="/api/admin/storages",
                token=provisioner_token,
                body={
                    "name": storage_name,
                    "driver": "s3",
                    "mount_path": "/",
                    "config": storage_config(login),
                },
            )
            if created_status not in (200, 201, 409):
                raise CoderError(
                    f"FileX private-folder create for '{login}' failed (HTTP {created_status})."
                )
            notes.append(f"Provisioned FileX private storage '{storage_name}'.")
            row = created if isinstance(created, dict) else {}
        storage_id = str(row.get("id") or "")
        if not storage_id:
            continue
        if not row.get("rbac_enabled"):
            toggled = _filex_api_request(
                hostname=hostname,
                method="PATCH",
                path=f"/api/admin/storages/{storage_id}",
                token=provisioner_token,
                body={"rbac_enabled": True},
            )
            if toggled[0] not in (200, 204):
                notes.append(
                    f"FileX private storage '{storage_name}' exists but RBAC stayed off "
                    f"(HTTP {toggled[0]})."
                )
        if str(row.get("last_sync_state") or "") == "failed":
            repaired = _filex_api_request(
                hostname=hostname,
                method="PATCH",
                path=f"/api/admin/storages/{storage_id}",
                token=provisioner_token,
                body={"config": storage_config(login), "mount_path": "/"},
            )
            armed = _filex_api_request(
                hostname=hostname,
                method="POST",
                path=f"/api/admin/storages/{storage_id}/sync",
                token=provisioner_token,
            )
            if repaired[0] in (200, 204) and armed[0] in (200, 202):
                notes.append(
                    f"Re-armed FileX private storage '{storage_name}' "
                    "(backend config repair)."
                )
            else:
                notes.append(
                    f"FileX private storage '{storage_name}' failed its last sync and "
                    f"the repair returned HTTP {repaired[0]}/{armed[0]}."
                )
        user_id = user_ids.get(email.lower(), "")
        if not user_id:
            continue
        # Uniform posture (owner decision 2026-12-10, after measuring the
        # zero-grant path for a throwaway non-admin): every person — admin
        # included — carries exactly one owner grant on their private row.
        # A non-admin cannot reach an rbac-on storage without a grant row,
        # and turning RBAC off would open every private row to every user,
        # so the grant is the only safe door; the sidebar "Shared" chip it
        # triggers is FileX's label for "this row carries access rules" and
        # lands on everyone's private row equally. The lane still prunes
        # anything else off the row (group grants, foreign user grants) so
        # the grant table remains the whole privacy story.
        own_grants = [
            g
            for g in grant_rows
            if isinstance(g, dict) and str(g.get("storage_id") or "") == storage_id
        ]
        has_person_owner = False
        for grant in own_grants:
            kind = str(grant.get("kind") or ("group" if grant.get("group_id") else "user"))
            grantee = str(
                grant.get("user_id") if kind == "user" else grant.get("group_id") or ""
            )
            if kind == "user" and grantee == user_id:
                has_person_owner = True
                continue
            grant_id = str(grant.get("id") or "")
            if not grant_id:
                continue
            revoke_path = (
                f"/api/files/permissions/groups/{parse.quote(grant_id, safe='')}"
                if kind == "group"
                else f"/api/files/permissions/{parse.quote(grant_id, safe='')}"
            )
            revoked = _filex_api_request(
                hostname=hostname,
                method="DELETE",
                path=revoke_path,
                token=provisioner_token,
            )
            if revoked[0] in (200, 204, 404):
                notes.append(
                    f"Revoked a stray {kind} grant on '{storage_name}' "
                    "(private rows carry only the owner's grant)."
                )
            else:
                notes.append(
                    f"FileX refused to revoke a {kind} grant on '{storage_name}' "
                    f"(HTTP {revoked[0]})."
                )
        if has_person_owner:
            continue
        grantee: object = int(user_id) if user_id.isdigit() else user_id
        granted = _filex_api_request(
            hostname=hostname,
            method="POST",
            path="/api/files/permissions",
            token=provisioner_token,
            body={"path": f"{storage_name}://", "user_id": grantee, "level": "owner"},
        )
        if granted[0] in (200, 201, 409):
            notes.append(f"Granted '{login}' owner on their FileX private storage.")
        else:
            notes.append(
                f"FileX refused the owner grant on '{storage_name}' (HTTP {granted[0]})."
            )
    return notes


def _identity_sync_actions(
    *,
    gitea_rows: Sequence[object],
    coder_users: Mapping[str, str],
    provisioner_username: str,
    tracked: set[str],
) -> tuple[list[tuple[str, bool]], set[str]]:
    """Accounts to flip, as (username, desired-active) pairs, plus the claim set.

    Scope: only wizard-sprung accounts. A Gitea row is claimed as wizard-owned
    when its username and primary email exactly match a current (non-deleted)
    Coder user; the ledger's tracked set carries that claim forward, so an
    account stays managed after its Coder user is deleted (measured: v2.39.4
    drops deleted rows from the default list, and they are unqueryable by any
    status/type/name filter — the roster has no durable deleted-user signal,
    which is exactly why the ledger is the ownership authority). Manual
    accounts, the provisioner itself, and accounts never claimed are never
    touched. A tracked login present in Coder's users list must be active in
    Gitea; absent (deleted) must be inactive. A tracked login that has gone
    from BOTH rosters — no Gitea row and no Coder user — is untracked: an
    operator teardown (e.g. the demo prop removed after a screenshot run)
    deletes the account outright, and a claim over a nonexistent account is
    ledger noise, not ownership. The history rule that motivated carrying
    claims through deletion still holds while the Gitea row exists to be
    disabled, re-enabled, or audited.
    """
    actions: list[tuple[str, bool]] = []
    claimed = set(tracked)
    seen: set[str] = set()
    for row in gitea_rows:
        if not isinstance(row, dict):
            continue
        username = str(row.get("username") or "")
        login = username.lower()
        email = str(row.get("email") or "").lower()
        if not login or login == provisioner_username.lower():
            continue
        seen.add(login)
        if email and coder_users.get(login) == email:
            claimed.add(login)
        if login not in claimed:
            # Not ours this pass and never claimed before: a manual account
            # (or one we have not adopted). Leave its secret and meaning alone.
            continue
        desired_active = login in coder_users
        if bool(row.get("active")) is not desired_active:
            actions.append((username, desired_active))
    claimed &= seen | {
        # A claimed login with no Gitea row at all (deleted outright) stays
        # claimed only while its Coder user lives — the workspace boot lane
        # will spring the account again, and the claim must survive that gap.
        login
        for login in claimed & tracked
        if login in coder_users
    }
    return actions, claimed


def _prestand_gitea_identities(
    *,
    gitea_hostname: str,
    provisioner_token: str,
    coder_users: Mapping[str, str],
    password: str,
    collaborator_passwords: Mapping[str, str] | None = None,
) -> tuple[list[str], set[str]]:
    """Spring missing roster accounts into Gitea (the one-ID pre-flight lane).

    Mirrors `_sync_filex_identities` across the Gitea surface: email-first
    lookup, the same manual-owner/legacy-twin skip, and the same lane password
    on the seed (declared collaborator password when one is set, else the
    stack password) — with one addition the FileX lane does not need: the
    create carries `must_change_password: False` because a pending must-change
    turns every basic-auth call into a 403 (measured). An admin-API create
    verifies and primaries the given email instantly (measured), so the person
    signs in with username or email from the first second and the sync lane's
    own email match claims the row on this very pass. The workspace boot lane
    keeps its spring untouched: this only removes the surprise of an account
    that does not exist yet. (A boot lane that wins the race before any lane
    pass seeds with the stack password; the align below heals a declared
    person's row on the next pass — FileX-style, one note, self-converging.)
    Returns notes plus the logins created this pass (the caller unions them
    into the ledger claims — the sync above pruned against the pre-create
    snapshot, so a fresh row would otherwise be lost).
    """
    rows = _gitea_admin_user_rows(hostname=gitea_hostname, token=provisioner_token)
    emails = {
        str(row.get("email") or "").lower() for row in rows if isinstance(row, dict)
    }
    names = {
        str(row.get("username") or "").lower() for row in rows if isinstance(row, dict)
    }
    declared = collaborator_passwords or {}
    notes: list[str] = []
    created: set[str] = set()
    for login in sorted(coder_users):
        email = coder_users[login]
        if email in emails:
            continue
        if login in names:
            # Manual owner or legacy twin: the sync and boot lanes' rules cover it.
            continue
        status, _body = _gitea_api_request(
            hostname=gitea_hostname,
            method="POST",
            path="/api/v1/admin/users",
            token=provisioner_token,
            payload={
                "username": login,
                "email": email,
                "password": declared.get(login) or password,
                "must_change_password": False,
                "send_notify_email": False,
            },
        )
        if status in (200, 201):
            notes.append(f"Created Gitea account '{login}' (identity pre-flight).")
            created.add(login)
        elif status in (409, 422):
            # Raced with a boot lane or a manual create; leave the row alone.
            notes.append(
                f"Skipped Gitea account for '{login}': identity already taken (HTTP {status})."
            )
        else:
            raise CoderError(f"Gitea identity pre-flight create for '{login}' failed (HTTP {status}).")
    return notes, created


def _sync_gitea_identities(
    *,
    coder_hostname: str,
    session_token: str,
    gitea_hostname: str,
    provisioner_token: str,
    provisioner_username: str,
    tracked: set[str],
    coder_users: Mapping[str, str] | None = None,
    password: str = "",
    collaborator_passwords: Mapping[str, str] | None = None,
) -> tuple[list[str], set[str]]:
    """Keep wizard-sprung Gitea accounts aligned with the Coder roster.

    ``coder_users`` (login -> email) may be supplied by the caller when the
    roster was already read for another identity surface; fetching it here is
    the fallback. ``password`` seeds accounts this pass springs (empty keeps
    the lane to flips-only, for callers with no secret to hand);
    ``collaborator_passwords`` overrides the seed per declared person and
    enables the password align (ADR 0016). Returns the human-readable notes
    and the updated claim set to persist in the state ledger.
    """
    roster = (
        dict(coder_users)
        if coder_users is not None
        else _coder_roster(coder_hostname=coder_hostname, session_token=session_token)
    )
    gitea_rows = _gitea_admin_user_rows(hostname=gitea_hostname, token=provisioner_token)
    notes: list[str] = []
    actions, claimed = _identity_sync_actions(
        gitea_rows=gitea_rows,
        coder_users=roster,
        provisioner_username=provisioner_username,
        tracked=tracked,
    )
    for username, desired_active in actions:
        status, _payload = _gitea_api_request(
            hostname=gitea_hostname,
            method="PATCH",
            path=f"/api/v1/admin/users/{parse.quote(username, safe='')}",
            token=provisioner_token,
            payload={"active": desired_active},
        )
        if status != 200:
            raise CoderError(f"Gitea identity sync for '{username}' returned HTTP {status}.")
        if desired_active:
            notes.append(f"Re-enabled Gitea account '{username}' (Coder user returned).")
        else:
            notes.append(f"Disabled Gitea account '{username}' (Coder user deleted).")
    if password:
        notes.extend(
            _align_gitea_passwords(
                gitea_hostname=gitea_hostname,
                provisioner_token=provisioner_token,
                gitea_rows=gitea_rows,
                coder_users=roster,
                collaborator_passwords=collaborator_passwords or {},
            )
        )
        preflight_notes, created = _prestand_gitea_identities(
            gitea_hostname=gitea_hostname,
            provisioner_token=provisioner_token,
            coder_users=roster,
            password=password,
            collaborator_passwords=collaborator_passwords,
        )
        notes.extend(preflight_notes)
        # Freshly created rows were not in the snapshot the claim prune above
        # worked from; union them in so this pass's ledger write keeps them.
        claimed |= created
    return notes, claimed


def _gitea_identity_lane(
    *,
    state_dir: Path,
    coder_hostname: str,
    session_token: str,
    gitea_hostname: str,
    provisioner: GiteaProvisionerState,
    coder_users: Mapping[str, str] | None,
    password: str,
    collaborator_passwords: Mapping[str, str] | None = None,
    stack_name: str = "",
) -> list[str]:
    """The Gitea identity surface end to end: sync, spring, persist claims.

    Shared by the coder phase backend and the `sync-identities` command so the
    timer pass and the wizard pass can never drift on what "in sync" means.
    """
    from dokploy_wizard.state.models import STATE_FORMAT_VERSION, GiteaIdentityLedger
    from dokploy_wizard.state.store import load_gitea_identities, write_gitea_identities

    stored = load_gitea_identities(state_dir)
    tracked = set(stored.usernames) if stored is not None else set()
    notes, updated = _sync_gitea_identities(
        coder_hostname=coder_hostname,
        session_token=session_token,
        gitea_hostname=gitea_hostname,
        provisioner_token=provisioner.token,
        provisioner_username=provisioner.username,
        tracked=tracked,
        coder_users=coder_users,
        password=password,
        collaborator_passwords=collaborator_passwords,
    )
    if updated != tracked:
        write_gitea_identities(
            state_dir,
            GiteaIdentityLedger(
                format_version=STATE_FORMAT_VERSION,
                usernames=tuple(sorted(updated)),
            ),
        )
    if stack_name:
        # ADR 0020 correction 14: weld every IdP identity onto its Gitea
        # account so a brand-new person's first browser bounce lands on the
        # dashboard, not /user/link_account (which at this pin offers only a
        # dead-loop button). The weld reads the Casdoor org, so it covers
        # humans the spring lane has never seen.
        from dokploy_wizard.dokploy.gitea import weld_casdoor_login_links

        notes.extend(weld_casdoor_login_links(stack_name=stack_name))
    return notes


def _litellm_identity_lane(
    *,
    coder_users: Mapping[str, str],
    admin_email: str,
    password: str,
    api: LiteLLMAdminApi,
    collaborator_passwords: Mapping[str, str] | None = None,
    group_team_id: str | None = None,
) -> list[str]:
    """The gateway identity surface: upsert every roster person as a user.

    Password re-sync is drift-only inside `ensure_user_identities`, so a
    person's personal password survives later passes (measured on the box).
    A **declared** person flips that rule: their assignment carries
    `password_locked`, the declared secret is the authority, and the row
    re-upserts every pass (ADR 0016). The lane also reports unattributed
    dashboard keys for operator decision (ADR 0017) — a report, never a
    silent mutation of records the ledger does not own.
    """
    declared = collaborator_passwords or {}
    admin_login = username_from_email(admin_email).lower()
    assignments = tuple(
        LiteLLMUserAssignment(
            user_id=login,
            user_email=email,
            user_role=(
                LITELLM_USER_ROLE_ADMIN
                if login == admin_login
                else LITELLM_USER_ROLE_INTERNAL
            ),
            password=declared.get(login) or password,
            password_locked=login in declared,
        )
        for login, email in sorted(coder_users.items())
    )
    manager = LiteLLMGatewayManager(api=api, sleep_fn=lambda _: None)
    notes = manager.ensure_user_identities(assignments)
    notes.extend(manager.report_unattributed_keys())
    if group_team_id:
        # ADR 0020 rung K: the 'LiteLLM APIs' group binds through a team
        # whose id is the claim string; the row must exist before the first
        # login (the renderer's litellm_jwtauth block never creates teams).
        notes.extend(manager.ensure_group_team(team_id=group_team_id, team_alias="LiteLLM APIs"))
    return notes


_CODER_IDENTITY_TIMER_NAME = "dokploy-wizard-identity"
_SYSTEMD_UNIT_DIR = Path("/etc/systemd/system")


def _identity_timer_unit_texts(*, env_file: Path, state_dir: Path) -> tuple[str, str]:
    """Render the (service, timer) unit texts for the identity reconciliation pair.

    The service invokes the package the same way `bin/dokploy-wizard` does
    (module invocation over the repo's `src`), so the timer rides whichever
    checkout produced it — on the box, the `/root/dokploy-wizard` bundle the
    remote helper maintains. `ConditionPathExists` keeps a vanished env file
    (operator cleanup, partial uninstall) from spamming the journal: the unit
    refuses cleanly and the next wizard pass re-decides.
    """
    repo_src = Path(__file__).resolve().parents[2]
    service = (
        "[Unit]\n"
        "Description=Dokploy Wizard identity reconciliation (Coder roster -> FileX, Gitea, LiteLLM)\n"
        f"ConditionPathExists={env_file}\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"Environment=PYTHONPATH={repo_src}\n"
        f"ExecStart=/usr/bin/python3 -m dokploy_wizard sync-identities "
        f"--env-file {env_file} --state-dir {state_dir}\n"
        "Nice=10\n"
    )
    timer = (
        "[Unit]\n"
        "Description=Dokploy Wizard identity reconciliation timer\n"
        "\n"
        "[Timer]\n"
        # Boot delay lets Dokploy/Coder/Gitea/traefik finish coming up on a
        # power-cycled host; the short period is what makes "new Coder user ->
        # accounts appear" feel automatic without being noisy on the box.
        "OnBootSec=3min\n"
        "OnUnitActiveSec=5min\n"
        "AccuracySec=30s\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service, timer


def _systemctl(*args: str) -> bool:
    result = subprocess.run(
        ["systemctl", *args],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _install_identity_timer(*, state_dir: Path) -> tuple[list[str], bool]:
    """Install or refresh the identity timer pair; report (notes, ledger-owned).

    Idempotent by content: units are rewritten only when the rendered text
    changed, and the ledger row is owned whenever the pair stands on disk —
    enable failures warn but do not drop ownership (the files are ours to
    remove, whoever enabled them).
    """
    resolved_state = state_dir.expanduser().resolve()
    env_file = resolved_state.parent / ".install.env"
    service_path = _SYSTEMD_UNIT_DIR / f"{_CODER_IDENTITY_TIMER_NAME}.service"
    timer_path = _SYSTEMD_UNIT_DIR / f"{_CODER_IDENTITY_TIMER_NAME}.timer"
    present = service_path.is_file() and timer_path.is_file()
    if os.geteuid() != 0:
        # A pass without root cannot install or refresh the pair, but when the
        # pair already stands on disk it is still ours: ownership rides the
        # files (the uninstaller removes them with root later), and dropping
        # the row here would strand an enabled timer against a torn-down stack.
        return (
            ["Identity timer skipped: not running as root (every coder pass still syncs)."],
            present,
        )
    if not env_file.is_file() and not present:
        return (
            ["Identity timer skipped: no .install.env beside the state directory to bake into the unit."],
            False,
        )
    service_text, timer_text = _identity_timer_unit_texts(env_file=env_file, state_dir=resolved_state)
    notes: list[str] = []
    changed = False
    for path, text in ((service_path, service_text), (timer_path, timer_text)):
        try:
            if path.is_file() and path.read_text(encoding="utf-8") == text:
                continue
            path.write_text(text, encoding="utf-8")
            changed = True
        except OSError as exc:
            # Same rule as the non-root branch: a failed refresh of a pair
            # that already stands leaves the old (owned) units in place.
            return ([f"Identity timer skipped: cannot write '{path.name}' ({exc})."], present)
    if changed and not _systemctl("daemon-reload"):
        notes.append(
            "Identity timer warning: systemctl daemon-reload failed; the new unit text lands on next boot."
        )
    if _systemctl("enable", "--now", f"{_CODER_IDENTITY_TIMER_NAME}.timer"):
        notes.append(f"Enabled the identity reconciliation timer ({_CODER_IDENTITY_TIMER_NAME}.timer).")
    else:
        notes.append(
            f"Identity timer warning: systemctl enable --now {_CODER_IDENTITY_TIMER_NAME}.timer failed; "
            "run it by hand to activate the pair."
        )
    return notes, True


def sync_stack_identities(
    *,
    coder_hostname: str,
    admin_email: str,
    admin_password: str,
    gitea_hostname: str,
    filex_hostname: str,
    state_dir: Path,
    litellm_admin_api: LiteLLMAdminApi | None = None,
    collaborator_passwords: Mapping[str, str] | None = None,
    casdoor_seed: "CasdoorSeedConfig | None" = None,
    casdoor_api: "CasdoorRuntimeApi | None" = None,
    s3_endpoint_url: str = "",
    s3_access_key: str = "",
    s3_secret_key: str = "",
    filex_shared_gate_group: str = "",
    stack_name: str = "",
) -> list[str]:
    """Reconcile every identity surface against the live roster.

    ADR 0020 rung F: on federated boxes the roster authority is the Casdoor
    organization (the pass below seeds carryover first, then reads the org
    back); ``casdoor_*`` unset — or any Casdoor failure — falls back to the
    Coder roster, which stays the authority on CASDOOR_ENABLED=0 boxes.

    The standalone twin of the coder phase's identity block — the exact body
    the host timer runs, and what `sync-identities` exposes for operators.
    One login, one roster read, then the lanes each fail alone (the doctrine
    the Gitea lane established). ``collaborator_passwords`` (parsed from the
    env file by `parse_collaborator_passwords`) drives the ADR 0016 align: the
    Coder surface aligns first (it is where the person types the password
    before anything else can attribute to them), then the per-surface lanes
    seed and align. A declared login the roster does not carry is warned about
    once per pass. Sessions are disposed on the way: `/api/v2/users/login`
    mints a PERSISTENT session per call and a timer pass must not pile them
    up (measured: each login row shows in the Coder access tokens UI) — but
    the wizard's personal API token is NEVER logged out, because
    `/users/logout` riding a personal API key deletes the key (box-measured
    correction 8; the earlier unconditional logout here killed each freshly
    minted token on its first five-minute pass).
    """
    from dokploy_wizard.state.store import (
        load_filex_provisioner,
        load_gitea_provisioner,
    )

    # ADR 0020 front-door + correction 8: the timer rides the same credential
    # ladder the coder phase uses — including the recovery that re-mints a
    # token revoked server-side over the still-open password door, so the
    # lane heals itself between modify passes.
    session_token, _minted, logout_token = _resolve_coder_session(
        hostname=coder_hostname,
        state_dir=state_dir,
        admin_email=admin_email,
        admin_password=admin_password,
        front_door=bool(getattr(casdoor_seed, "front_door", False)),
    )
    notes: list[str] = []
    try:
        casdoor_roster, casdoor_groups, casdoor_notes = _casdoor_identity_pass(
            state_dir=state_dir, api=casdoor_api, seed=casdoor_seed
        )
        notes.extend(casdoor_notes)
        if casdoor_roster is not None:
            roster = casdoor_roster
            if stack_name and bool(getattr(casdoor_seed, "front_door", False)):
                # ADR 0020 correction 21 — the five-minute watchdog: a
                # password-typed roster row (a legacy row, or anything that
                # ever re-types one) lands back behind the Casdoor door
                # within one tick, without waiting for a modify pass. A
                # conversion here ships no flag (the timer has no Dokploy
                # client), but a converted row makes the door button work
                # immediately; the next modify pass welds the form away.
                notes.extend(
                    _convert_coder_door_login_types(
                        stack_name=stack_name, casdoor_roster=casdoor_roster
                    )
                )
        else:
            try:
                roster = _coder_roster(coder_hostname=coder_hostname, session_token=session_token)
            except Exception as exc:  # noqa: BLE001 - lane doctrine
                notes.append(
                    f"Skipped identity sync: Coder roster unreadable ({_safe_progress_reason(str(exc))})"
                )
                return notes
        if not roster:
            notes.append("Skipped identity sync: roster is empty (Casdoor org and Coder alike).")
            return notes
        declared = {
            login: value
            for login, value in sorted((collaborator_passwords or {}).items())
            if login in roster
        }
        notes.extend(_collaborator_warning_notes(collaborator_passwords or {}, roster))
        try:
            notes.extend(
                _align_coder_passwords(
                    hostname=coder_hostname,
                    session_token=session_token,
                    coder_users=roster,
                    collaborator_passwords=declared,
                )
            )
        except Exception as exc:  # noqa: BLE001 - lane doctrine
            notes.append(f"Skipped Coder password align: {_safe_progress_reason(str(exc))}")
        gitea_provisioner = load_gitea_provisioner(state_dir) if gitea_hostname else None
        if gitea_provisioner is not None:
            try:
                notes.extend(
                    _gitea_identity_lane(
                        state_dir=state_dir,
                        coder_hostname=coder_hostname,
                        session_token=session_token,
                        gitea_hostname=gitea_hostname,
                        provisioner=gitea_provisioner,
                        coder_users=roster,
                        password=admin_password,
                        collaborator_passwords=declared,
                        stack_name=stack_name,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - lane doctrine
                notes.append(f"Skipped Gitea identity sync: {_safe_progress_reason(str(exc))}")
        else:
            notes.append("Gitea identity sync skipped: no provisioner token in state (pack off?).")
        filex_provisioner = load_filex_provisioner(state_dir) if filex_hostname else None
        if filex_provisioner is not None:
            try:
                notes.extend(
                    _sync_filex_identities(
                        hostname=filex_hostname,
                        provisioner_token=filex_provisioner.token,
                        coder_users=roster,
                        password=admin_password,
                        collaborator_passwords=declared,
                        s3_endpoint_url=s3_endpoint_url,
                        s3_access_key=s3_access_key,
                        s3_secret_key=s3_secret_key,
                        shared_gate_group=filex_shared_gate_group,
                        casdoor_groups=casdoor_groups,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - lane doctrine
                notes.append(f"Skipped FileX identity sync: {_safe_progress_reason(str(exc))}")
        else:
            notes.append("FileX identity sync skipped: no provisioner token in state (pack off?).")
        if litellm_admin_api is not None:
            try:
                notes.extend(
                    _litellm_identity_lane(
                        coder_users=roster,
                        admin_email=admin_email,
                        password=admin_password,
                        api=litellm_admin_api,
                        collaborator_passwords=declared,
                        group_team_id=(
                            # The Casdoor pass answered (casdoor_groups is set
                            # on the path that reaches here), so the org IS the
                            # identity authority and the group team belongs.
                            f"{stack_name}/litellm"
                            if casdoor_groups is not None and stack_name
                            else None
                        ),
                    )
                )
            except Exception as exc:  # noqa: BLE001 - lane doctrine
                notes.append(f"Skipped LiteLLM identity sync: {_safe_progress_reason(str(exc))}")
        return notes
    finally:
        if logout_token is not None:
            _coder_logout(hostname=coder_hostname, session_token=logout_token)


def _coder_container_name(service_name: str) -> str | None:
    result = subprocess.run(
        [
            "docker",
            "ps",
            "--filter",
            f"label=com.docker.compose.service={service_name}",
            "--format",
            "{{.Names}}",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise CoderError(
            f"Unable to locate Coder container: {(result.stderr or result.stdout).strip()}"
        )
    return resolve_compose_container_name(service_name, result.stdout.splitlines())


def _default_template_dir() -> Path:
    return _default_hermes_desktop_template_dir()


def _default_template_name() -> str:
    return _default_hermes_desktop_template_name()


def _default_hermes_desktop_template_dir() -> Path:
    return (
        Path(__file__).resolve().parents[3]
        / "templates"
        / "coder"
        / "default-ubuntu-vscode-hermes-desktop"
    )


def _default_hermes_desktop_template_name() -> str:
    return "ubuntu-vscode-hermes-desktop"


_LEGACY_DEFAULT_WORKSPACE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LEGACY_DEFAULT_WORKSPACE_SUFFIX = "-workspace-"
_ISO_DATE_LENGTH = len("2026-04-18")


def _default_workspace_root_token(hostname: str) -> str:
    root_domain = (
        hostname.split(".", 1)[1] if hostname.startswith("coder.") and "." in hostname else hostname
    )
    return re.sub(r"[^a-z0-9]+", "", root_domain.lower())


def _default_workspace_name(hostname: str) -> str:
    # Stable by design. The pre-Group-4 name embedded today's date, so every
    # post-midnight rerun minted a second full Hermes stack. Legacy date-stamped
    # names are adopted (renamed) or pruned by `_ensure_default_workspace`.
    suffix = "-workspace"
    max_root_length = max(1, _CODER_MAX_NAME_LENGTH - len(suffix))
    normalized_root = (_default_workspace_root_token(hostname) or "workspace")[:max_root_length]
    return f"{normalized_root}{suffix}"


def _legacy_default_workspace_names(
    hostname: str, workspace_names: Sequence[str]
) -> tuple[str, ...]:
    """Wizard-created date-stamped names (the pre-Group-4 pattern), oldest first.

    The prefix mirrors the old truncation exactly: the dated suffix consumed 21 of
    the 32 allowed characters, so legacy roots were clamped to 11 characters.
    """

    legacy_max_root = max(
        1, _CODER_MAX_NAME_LENGTH - len(_LEGACY_DEFAULT_WORKSPACE_SUFFIX) - _ISO_DATE_LENGTH
    )
    legacy_root = (_default_workspace_root_token(hostname) or "workspace")[:legacy_max_root]
    prefix = f"{legacy_root}{_LEGACY_DEFAULT_WORKSPACE_SUFFIX}"
    return tuple(
        sorted(
            name
            for name in workspace_names
            if name.startswith(prefix)
            and _LEGACY_DEFAULT_WORKSPACE_DATE_RE.match(name[len(prefix) :])
        )
    )


def _required_template_names() -> tuple[str, ...]:
    # The collapse: one seeded template. Everything the wizard ever pushed before
    # it lives in `_retired_template_names()` and is removed on the next pass.
    return (_default_template_name(),)


def _retired_template_names() -> tuple[str, ...]:
    # Workspaces still on a retired template are migrated in place first (see
    # `_migrate_retired_template_workspaces`), so the delete never orphans one.
    return (
        "ubuntu-vscode-openwork",
        "ubuntu-vscode-pi-web",
        "ubuntu-vscode-hermes",
        "ubuntu-vscode",
        "ubuntu-vscode-opencode-web",
        "ubuntu-vscode-kdense-byok",
        "ubuntu-vscode-opencode-hermes-pi",
    )


def _ensure_template_name_length(template_name: str) -> None:
    if len(template_name) > _CODER_MAX_NAME_LENGTH:
        raise CoderError(
            f"Coder template name '{template_name}' is {len(template_name)} characters; "
            f"Coder accepts at most {_CODER_MAX_NAME_LENGTH}, so no workspace can ever "
            "be created from it."
        )


def _seed_template(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    template_name: str,
    template_dir: Path,
    replacements: dict[str, str] | None,
) -> bool:
    _ensure_template_name_length(template_name)
    _emit_coder_progress(f"Checking Coder template '{template_name}'.")
    desired_version_name = _template_version_name(
        template_dir=template_dir,
        replacements=replacements,
    )
    if (
        _active_template_version_name(
            container_name=container_name,
            hostname=hostname,
            session_token=session_token,
            template_name=template_name,
        )
        == desired_version_name
    ):
        _emit_coder_progress(
            f"Coder template '{template_name}' already has the desired active version."
        )
        return False
    if desired_version_name in _template_version_names(
        container_name=container_name,
        hostname=hostname,
        session_token=session_token,
        template_name=template_name,
    ):
        _emit_coder_progress(
            f"Coder template '{template_name}' already has desired version '{desired_version_name}'."
        )
        return False
    _copy_template_into_container(
        container_name=container_name,
        template_dir=template_dir,
        template_name=template_name,
        replacements=replacements,
    )
    _emit_coder_progress(
        f"Pushing Coder template '{template_name}' as version '{desired_version_name}'."
    )
    try:
        _push_default_template(
            container_name=container_name,
            hostname=hostname,
            session_token=session_token,
            template_name=template_name,
            template_version_name=desired_version_name,
        )
    except CoderError as e:
        _emit_coder_progress(
            f"Coder template '{template_name}' push failed: {_safe_progress_reason(str(e), limit=6000)}"
        )
        raise
    _emit_coder_progress(f"Finished Coder template '{template_name}' push.")
    return True


def _emit_coder_progress(message: str) -> None:
    print(f"[dokploy-wizard] {message}", file=sys.stderr)


def _safe_progress_reason(reason: str, *, limit: int = 360) -> str:
    safe = " ".join(redact_text(reason).split())
    if len(safe) <= limit:
        return safe
    # Clip the middle, not the end. A terraform diagnosis arrives after the banner and
    # the streamed log, so a head-only clip reliably threw away the one line that said
    # what was wrong and kept only "exit status 1".
    keep = max(1, (limit - 4) // 2)
    return f"{safe[:keep]} … {safe[-keep:]}"


def _template_version_name(*, template_dir: Path, replacements: dict[str, str] | None) -> str:
    digest = hashlib.sha256()
    with _rendered_template_dir(template_dir=template_dir, replacements=replacements) as rendered_dir:
        for path in sorted(path for path in rendered_dir.rglob("*") if path.is_file()):
            digest.update(path.relative_to(rendered_dir).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return f"dokploy-wizard-{digest.hexdigest()[:16]}"


def _copy_template_into_container(
    *,
    container_name: str,
    template_dir: Path,
    template_name: str,
    replacements: dict[str, str] | None,
) -> None:
    subprocess.run(
        ["docker", "exec", container_name, "rm", "-rf", f"/tmp/{template_name}"],
        check=False,
        capture_output=True,
        text=True,
    )
    with _rendered_template_dir(template_dir=template_dir, replacements=replacements) as copy_source:
        _docker_copy_template_dir(
            container_name=container_name,
            template_name=template_name,
            template_dir=copy_source,
        )


@contextmanager
def _rendered_template_dir(
    *, template_dir: Path, replacements: dict[str, str] | None
) -> Iterator[Path]:
    if not template_dir.exists():
        raise CoderError(f"Default Coder template directory is missing: {template_dir}")
    if not replacements:
        yield template_dir
        return
    with tempfile.TemporaryDirectory(prefix="dokploy-wizard-coder-template-") as tmp_dir:
        rendered_dir = Path(tmp_dir) / template_dir.name
        shutil.copytree(template_dir, rendered_dir)
        rendered_main_tf = rendered_dir / "main.tf"
        contents = rendered_main_tf.read_text(encoding="utf-8")
        for placeholder, value in replacements.items():
            contents = contents.replace(placeholder, value)
        rendered_main_tf.write_text(contents, encoding="utf-8")
        yield rendered_dir


def _docker_copy_template_dir(
    *, container_name: str, template_name: str, template_dir: Path
) -> None:
    result = subprocess.run(
        ["docker", "cp", str(template_dir), f"{container_name}:/tmp/{template_name}"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise CoderError(
            f"Unable to copy default Coder template into container: {(result.stderr or result.stdout).strip()}"
        )


def _coder_cli_url() -> str:
    return "http://127.0.0.1:3000"


def _push_default_template(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    template_name: str,
    template_version_name: str | None = None,
) -> None:
    command = [
        "docker",
        "exec",
        "-e",
        f"CODER_URL={_coder_cli_url()}",
        "-e",
        f"CODER_SESSION_TOKEN={session_token}",
        container_name,
        "/opt/coder",
        "templates",
        "push",
        template_name,
    ]
    if template_version_name:
        command.extend(["--name", template_version_name])
    command.extend(
        [
            "--directory",
            f"/tmp/{template_name}",
            "--ignore-lockfile",
            "--yes",
        ]
    )
    result = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        output = "\n".join(part for part in (result.stderr, result.stdout) if part).strip()
        if template_version_name and _is_duplicate_template_version_error(
            output=output,
            template_version_name=template_version_name,
        ):
            # Box-measured (2026-12-10): a same-name duplicate can be a stuck
            # import tombstone (registry flake mid-import leaves the job
            # `running`). The push then silently keeps the PREVIOUS active
            # version and every workspace restart rebuilds stale content.
            # Verify activation before calling the duplicate a success.
            _ensure_duplicate_template_version_activated(
                hostname=hostname,
                session_token=session_token,
                template_name=template_name,
                template_version_name=template_version_name,
            )
            return
        raise CoderError(
            f"Unable to push default Coder template '{template_name}': {output}"
        )


def _ensure_duplicate_template_version_activated(
    *,
    hostname: str,
    session_token: str,
    template_name: str,
    template_version_name: str,
) -> None:
    """Raise unless the duplicate version is demonstrably the active one.

    A duplicate push is only benign when the existing version finished
    importing AND is the template's active version; anything else (running /
    canceled / failed import, or a succeeded version that never activated)
    must fail the phase loudly instead of letting restarts ride stale content.
    """
    templates = _coder_request(
        hostname=hostname,
        method="GET",
        path="/api/v2/templates",
        session_token=session_token,
    )
    rows = templates if isinstance(templates, list) else templates.get("templates", [])
    template = next(
        (
            row
            for row in rows
            if isinstance(row, dict) and row.get("name") == template_name
        ),
        None,
    )
    if not isinstance(template, dict) or not template.get("id"):
        raise CoderError(
            f"Coder template version '{template_version_name}' was reported as an "
            f"existing duplicate, but template '{template_name}' is not visible via "
            "the Coder API."
        )
    template_id = str(template["id"])
    versions = _coder_request(
        hostname=hostname,
        method="GET",
        path=f"/api/v2/templates/{template_id}/versions",
        session_token=session_token,
    )
    version_rows = versions if isinstance(versions, list) else versions.get("versions") or []
    target = next(
        (
            row
            for row in version_rows
            if isinstance(row, dict) and row.get("name") == template_version_name
        ),
        None,
    )
    detail = _coder_request(
        hostname=hostname,
        method="GET",
        path=f"/api/v2/templates/{template_id}",
        session_token=session_token,
    )
    active_version_id = str(detail.get("active_version_id") or "")
    if isinstance(target, dict) and str(target.get("id") or "") == active_version_id:
        return
    job_status = ""
    if isinstance(target, dict) and isinstance(target.get("job"), dict):
        job_status = str(target["job"].get("status") or "")
    raise CoderError(
        f"Coder template version '{template_version_name}' already exists for template "
        f"'{template_name}' but is not the active version (import job status: "
        f"{job_status or 'unknown'}). Recovery: while the job is running, cancel it "
        "with PATCH /api/v2/templateversions/<id>/cancel; the version name is "
        "content-derived, so a clean re-push needs a template content change, or "
        "promote a succeeded version with 'coder templates versions promote'."
    )


def _is_duplicate_template_version_error(*, output: str, template_version_name: str) -> bool:
    if not output:
        return False
    normalized_output = output.lower()
    if template_version_name.lower() not in normalized_output:
        return False
    if "template version" not in normalized_output:
        return False
    return (
        "already exists" in normalized_output
        or "already in use" in normalized_output
    )


def _sync_hermes_workspace_secrets(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    hermes_inference_provider: str,
    hermes_model: str,
    ai_default_base_url: str,
    ai_default_api_key: str | None,
) -> None:
    managed_values = (
        (
            "hermes-inference-provider",
            "HERMES_INFERENCE_PROVIDER",
            hermes_inference_provider,
            "Hermes provider for wizard-managed workspaces.",
        ),
        (
            "hermes-model",
            "HERMES_MODEL",
            hermes_model,
            "Hermes model for wizard-managed workspaces.",
        ),
        (
            "hermes-openai-api-base",
            "OPENAI_API_BASE",
            ai_default_base_url,
            "Hermes LiteLLM base URL for wizard-managed workspaces.",
        ),
    )
    for secret_name, env_name, value, description in managed_values:
        try:
            _upsert_coder_secret(
                container_name=container_name,
                hostname=hostname,
                session_token=session_token,
                secret_name=secret_name,
                env_name=env_name,
                value=value,
                description=description,
            )
        except CoderError as error:
            if "unknown flag: --env" in str(error):
                return
            raise
    if ai_default_api_key:
        try:
            _upsert_coder_secret(
                container_name=container_name,
                hostname=hostname,
                session_token=session_token,
                secret_name="hermes-openai-api-key",
                env_name="OPENAI_API_KEY",
                value=ai_default_api_key,
                description="Hermes LiteLLM virtual key for wizard-managed workspaces.",
            )
        except CoderError as error:
            if "unknown flag: --env" not in str(error):
                raise


def _upsert_coder_secret(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    secret_name: str,
    env_name: str,
    value: str,
    description: str,
) -> None:
    command_prefix = [
        "docker",
        "exec",
        "-i",
        "-e",
        f"CODER_URL={_coder_cli_url()}",
        "-e",
        f"CODER_SESSION_TOKEN={session_token}",
        container_name,
        "/opt/coder",
        "secret",
    ]
    update_result = subprocess.run(
        [
            *command_prefix,
            "update",
            secret_name,
            "--env",
            env_name,
            "--description",
            description,
        ],
        input=value,
        check=False,
        capture_output=True,
        text=True,
    )
    if update_result.returncode == 0:
        return
    create_result = subprocess.run(
        [
            *command_prefix,
            "create",
            secret_name,
            "--env",
            env_name,
            "--description",
            description,
        ],
        input=value,
        check=False,
        capture_output=True,
        text=True,
    )
    if create_result.returncode != 0:
        raise CoderError(
            f"Unable to sync Coder secret '{secret_name}': {(create_result.stderr or create_result.stdout).strip()}"
        )


def _shell_double_quote_escape(value: str) -> str:
    """Escape a substitution for templates' Terraform *quoted string* context.

    Placeholders like ``VAR="__PLACEHOLDER__"`` are evaluated by Terraform's
    string lexer before the startup script ever reaches bash, so a backslash
    escape (``\\"``) would be consumed by Terraform and let embedded quotes
    terminate the literal. Doubling dollars keeps generated ``${...}`` inert;
    plain quotes are legal here (JSON fallback lists rely on it).
    """

    return value.replace("$", "$$")


def _litellm_workspace_fallback_models_json(*, default_alias: str) -> str:
    """Last-resort workspace model list when the gateway is unreachable at boot.

    Everything else comes from the gateway's live /v1/models (which the sync
    sidecar keeps authoritative), so baking pinned catalog samples here would
    only resurrect stale aliases. The default alias route always exists.
    """

    return json.dumps([default_alias])


def _copilot_byok_contract() -> dict[str, str]:
    return {
        "setting": _COPILOT_BYOK_SETTING_KEY,
        "provider_label": _COPILOT_BYOK_PROVIDER_LABEL,
        "scope": "chat-and-agents-only",
        "limitation": _COPILOT_BYOK_CHAT_ONLY_LIMITATION,
        "reference": "https://code.visualstudio.com/docs/copilot/customization/language-models",
    }


def _copilot_byok_openai_base_url(base_url: str) -> str:
    normalized = base_url.strip().rstrip("/")
    if normalized.endswith("/v1") or normalized.endswith("/v1/chat/completions"):
        return normalized
    return f"{normalized}/v1"


def _copilot_byok_model_ids(*, default_alias: str, fallback_models_json: str) -> tuple[str, ...]:
    model_ids: list[str] = []
    try:
        parsed = json.loads(fallback_models_json)
    except json.JSONDecodeError:
        parsed = []
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, str) and item.strip():
                model_ids.append(item.strip())
    if default_alias and default_alias not in model_ids:
        model_ids.insert(0, default_alias)
    return tuple(dict.fromkeys(model_ids))


def _copilot_byok_settings_json(
    *,
    base_url: str,
    api_key: str,
    default_alias: str,
    fallback_models_json: str,
) -> str:
    openai_base_url = _copilot_byok_openai_base_url(base_url)
    model_ids = _copilot_byok_model_ids(
        default_alias=default_alias, fallback_models_json=fallback_models_json
    )
    custom_models = {
        model_id: {
            "name": f"{_COPILOT_BYOK_PROVIDER_LABEL}: {model_id}",
            "model": model_id,
            "url": openai_base_url,
            "apiKey": api_key,
            "keyStorage": "dokploy-litellm",
            "requiresAPIKey": bool(api_key),
            "toolCalling": True,
            "vision": False,
            "thinking": False,
            "maxInputTokens": 131072,
            "maxOutputTokens": 8192,
        }
        for model_id in model_ids
    }
    settings = {
        _COPILOT_BYOK_SETTING_KEY: custom_models,
    }
    return json.dumps(settings, indent=2, sort_keys=True)


def _copilot_byok_compatibility_probe() -> str:
    return (
        f"official-byok-supported: target-setting={_COPILOT_BYOK_SETTING_KEY}; "
        "scope=chat-and-agents-only; "
        "requires VS Code/code-server build with Copilot Chat BYOK/OpenAI-compatible model support; "
        "no secrets required for this dry-run probe"
    )


def _coder_state_gap_diagnosis(state_files: tuple[str, ...]) -> str:
    present = set(state_files)
    missing = sorted(_CODER_STATE_REQUIRED_FOR_MODIFY - present)
    if not missing:
        return "state-complete: modify can perform normal non-destructive Coder template reseed"
    return (
        "state-incomplete: focused-coder-template-reseed-required; "
        f"missing={','.join(missing)}; do-not-reinstall"
    )


def _coder_live_template_update_command_bundle() -> tuple[str, ...]:
    return (
        "./bin/dokploy-wizard inspect-state --env-file ./.install.env --state-dir .dokploy-wizard-state",
        (
            "python3 - <<'PY'\n"
            "# Focused Coder template reseed only. Do not print DOKPLOY_API_KEY, Coder session tokens, or LiteLLM keys.\n"
            "# 1. Load .install.env and .dokploy-wizard-state.\n"
            "# 2. If applied-state.json and ownership-ledger.json exist, run non-interactive modify to invoke DokployCoderBackend.ensure_application_ready().\n"
            "# 3. If state is incomplete, authenticate to live Coder with redacted operator credentials, copy templates/coder/* into the running Coder container, and run /opt/coder templates push for the four wizard-managed templates only.\n"
            "# 4. Query template versions and assert github.copilot.chat.customOAIModels exists in all four payloads.\n"
            "print('focused-coder-template-reseed <redacted credentials>')\n"
            "PY"
        ),
    )


def _list_workspaces(*, container_name: str, hostname: str, session_token: str) -> tuple[str, ...]:
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            f"CODER_URL={_coder_cli_url()}",
            "-e",
            f"CODER_SESSION_TOKEN={session_token}",
            container_name,
            "/opt/coder",
            "list",
            "--output",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise CoderError(
            f"Unable to list Coder workspaces: {(result.stderr or result.stdout).strip()}"
        )
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise CoderError("Coder workspace list returned invalid JSON.") from exc
    if not isinstance(payload, list):
        raise CoderError("Coder workspace list returned an unexpected payload shape.")
    names: list[str] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return tuple(names)


def _list_templates(
    *, container_name: str, hostname: str, session_token: str
) -> tuple[dict[str, object], ...]:
    del hostname
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            f"CODER_URL={_coder_cli_url()}",
            "-e",
            f"CODER_SESSION_TOKEN={session_token}",
            container_name,
            "/opt/coder",
            "templates",
            "list",
            "--output",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise CoderError(
            f"Unable to list Coder templates: {(result.stderr or result.stdout).strip()}"
        )
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise CoderError("Coder template list returned invalid JSON.") from exc
    if not isinstance(payload, list):
        raise CoderError("Coder template list returned an unexpected payload shape.")
    templates: list[dict[str, object]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        template = item.get("Template")
        templates.append(template if isinstance(template, dict) else item)
    return tuple(templates)


def _retire_removed_templates(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
) -> tuple[str, ...]:
    existing = {
        item.get("name")
        for item in _list_templates(
            container_name=container_name,
            hostname=hostname,
            session_token=session_token,
        )
        if isinstance(item.get("name"), str)
    }
    retired: list[str] = []
    for template_name in _retired_template_names():
        if template_name not in existing:
            continue
        if _delete_template(
            container_name=container_name,
            session_token=session_token,
            template_name=template_name,
        ):
            retired.append(template_name)
    return tuple(retired)


def _delete_template(
    *,
    container_name: str,
    session_token: str,
    template_name: str,
) -> bool:
    _emit_coder_progress(f"Retiring removed Coder template '{template_name}'.")
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            f"CODER_URL={_coder_cli_url()}",
            "-e",
            f"CODER_SESSION_TOKEN={session_token}",
            container_name,
            "/opt/coder",
            "templates",
            "delete",
            template_name,
            "--yes",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        output = "\n".join(part for part in (result.stderr, result.stdout) if part).strip()
        if _is_missing_template_error(output=output):
            return False
        raise CoderError(
            f"Unable to retire Coder template '{template_name}': {_safe_progress_reason(output)}"
        )
    return True


def _is_missing_template_error(*, output: str) -> bool:
    normalized_output = output.lower()
    return "template not found" in normalized_output or "no templates found" in normalized_output


def _active_template_version_name(
    *, container_name: str, hostname: str, session_token: str, template_name: str
) -> str | None:
    for item in _list_template_versions(
        container_name=container_name,
        hostname=hostname,
        session_token=session_token,
        template_name=template_name,
    ):
        if item.get("active") is True:
            name = item.get("name")
            if isinstance(name, str) and name:
                return name
            return None
    return None


def _template_version_names(
    *, container_name: str, hostname: str, session_token: str, template_name: str
) -> tuple[str, ...]:
    names: list[str] = []
    for item in _list_template_versions(
        container_name=container_name,
        hostname=hostname,
        session_token=session_token,
        template_name=template_name,
    ):
        name = item.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return tuple(names)


def _list_template_versions(
    *, container_name: str, hostname: str, session_token: str, template_name: str
) -> tuple[dict[str, object], ...]:
    template_exists = False
    for item in _list_templates(
        container_name=container_name,
        hostname=hostname,
        session_token=session_token,
    ):
        name = item.get("name")
        if isinstance(name, str) and name == template_name:
            template_exists = True
            break
    if not template_exists:
        return ()
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            f"CODER_URL={_coder_cli_url()}",
            "-e",
            f"CODER_SESSION_TOKEN={session_token}",
            container_name,
            "/opt/coder",
            "templates",
            "versions",
            "list",
            template_name,
            "--output",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise CoderError(
            f"Unable to list Coder template versions for '{template_name}': {(result.stderr or result.stdout).strip()}"
        )
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise CoderError(f"Coder template version list for '{template_name}' returned invalid JSON.") from exc
    versions: list[dict[str, object]]
    if isinstance(payload, list):
        versions = [item for item in payload if isinstance(item, dict)]
    elif isinstance(payload, dict):
        raw_versions = payload.get("versions")
        if not isinstance(raw_versions, list):
            raise CoderError(
                f"Coder template version list for '{template_name}' returned an unexpected payload shape."
            )
        versions = [item for item in raw_versions if isinstance(item, dict)]
    else:
        raise CoderError(
            f"Coder template version list for '{template_name}' returned an unexpected payload shape."
        )
    return tuple(versions)


def _create_default_workspace(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    workspace_name: str,
    template_name: str,
) -> None:
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            f"CODER_URL={_coder_cli_url()}",
            "-e",
            f"CODER_SESSION_TOKEN={session_token}",
            container_name,
            "/opt/coder",
            "create",
            workspace_name,
            "--template",
            template_name,
            "--use-parameter-defaults",
            "--yes",
            "--no-wait",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise CoderError(
            f"Unable to create default Coder workspace '{workspace_name}': {(result.stderr or result.stdout).strip()}"
        )


@dataclass(frozen=True)
class DefaultWorkspaceOutcome:
    """What `_ensure_default_workspace` did: ``exists``, ``created``, or ``adopted``.

    ``adopted_from`` carries the legacy date-stamped name that was renamed to the
    stable default name; ``pruned`` lists wizard-created date-stamped duplicates
    that were deleted after the stable workspace was in place. ``updated`` is
    true when the workspace was out of date on the active template version and
    the wizard ran ``coder update`` to move it onto that version — the step
    that makes a template change (a new ~/shared block, a new container flag)
    land inside running workspaces on the same modify pass.
    """

    action: str
    adopted_from: str | None = None
    pruned: tuple[str, ...] = ()
    updated: bool = False


def _workspace_template_name(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    workspace_name: str,
) -> str | None:
    """Best-effort template name for a workspace; None when the list shape is unknown.

    Read from ``coder list``, not ``coder show``: the show subcommand's ``--output``
    flag is not portable across Coder builds (v2.38.3 rejects it outright, measured
    on a box upgraded from an older wizard), and silently returning None there let
    every legacy workspace escape the migrate lane, blocking template retirement
    forever. The list payload is the shape the rest of this module already parses
    on every pass (flat ``owner_name``/``template_name``).
    """

    del hostname
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            f"CODER_URL={_coder_cli_url()}",
            "-e",
            f"CODER_SESSION_TOKEN={session_token}",
            container_name,
            "/opt/coder",
            "list",
            "--output",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, list):
        return None
    for item in payload:
        if not isinstance(item, dict) or item.get("name") != workspace_name:
            continue
        direct = item.get("template_name")
        if isinstance(direct, str) and direct:
            return direct
        latest_build = item.get("latest_build")
        if isinstance(latest_build, dict):
            build_template_name = latest_build.get("template_name")
            if isinstance(build_template_name, str) and build_template_name:
                return build_template_name
            template = latest_build.get("template")
            if isinstance(template, dict):
                name = template.get("name")
                if isinstance(name, str) and name:
                    return name
    return None


def _rename_workspace(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    workspace_name: str,
    new_workspace_name: str,
) -> None:
    del hostname
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            f"CODER_URL={_coder_cli_url()}",
            "-e",
            f"CODER_SESSION_TOKEN={session_token}",
            container_name,
            "/opt/coder",
            "update",
            workspace_name,
            "--name",
            new_workspace_name,
            "--yes",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise CoderError(
            f"Unable to rename Coder workspace '{workspace_name}' to '{new_workspace_name}': "
            f"{(result.stderr or result.stdout).strip()}"
        )


def _migrate_retired_template_workspaces(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    template_name: str,
) -> tuple[str, ...]:
    """Move every workspace off a retiring template, preserving the workspace itself.

    The home volume is `coder-<workspace-id>-home` with `ignore_changes = all`, so
    the id must survive: `coder update --template` re-bases the workspace in place,
    while a delete-and-recreate would hand the user an empty home.
    """

    retired = set(_retired_template_names())
    migrated: list[str] = []
    for workspace_name in _list_workspaces(
        container_name=container_name,
        hostname=hostname,
        session_token=session_token,
    ):
        observed = _workspace_template_name(
            container_name=container_name,
            hostname=hostname,
            session_token=session_token,
            workspace_name=workspace_name,
        )
        if observed is None or observed not in retired:
            continue
        _update_workspace_template(
            container_name=container_name,
            hostname=hostname,
            session_token=session_token,
            workspace_name=workspace_name,
            template_name=template_name,
        )
        migrated.append(workspace_name)
    return tuple(migrated)


def _update_workspace_template(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    workspace_name: str,
    template_name: str,
) -> None:
    del hostname
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            f"CODER_URL={_coder_cli_url()}",
            "-e",
            f"CODER_SESSION_TOKEN={session_token}",
            container_name,
            "/opt/coder",
            "update",
            workspace_name,
            "--template",
            template_name,
            "--yes",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise CoderError(
            f"Unable to move Coder workspace '{workspace_name}' onto template "
            f"'{template_name}': {(result.stderr or result.stdout).strip()}"
        )


def _delete_workspace(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    workspace_name: str,
) -> None:
    del hostname
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            f"CODER_URL={_coder_cli_url()}",
            "-e",
            f"CODER_SESSION_TOKEN={session_token}",
            container_name,
            "/opt/coder",
            "delete",
            workspace_name,
            "--yes",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise CoderError(
            f"Unable to delete Coder workspace '{workspace_name}': "
            f"{(result.stderr or result.stdout).strip()}"
        )


def teardown_workspaces_for_uninstall(
    *,
    state_dir: Path,
    stack_name: str,
    hostname: str,
    email: str,
    password: str,
) -> list[str]:
    """Delete every Coder workspace before the coder compose goes away.

    Dokploy's compose.remove only knows its own project: provider-created
    workspace containers are Coder's children, and an orphan keeps the
    workspace NAME — the next install would adopt a corpse and a brand-new
    first login would meet a stale machine. The wizard PAT document rides
    first (after the front-door flip the password lane can be welded shut);
    the daemon sweep is the belt when the API door is unreachable, because
    uninstall doctrine says the box must end empty, not tidy (ADR 0006
    correction 15).
    """
    notes: list[str] = []
    from dokploy_wizard.state.store import load_coder_wizard_token

    document = load_coder_wizard_token(state_dir)
    session = document.token if document is not None else None
    if session is None and email and password:
        try:
            session = _coder_login(hostname=hostname, email=email, password=password)
        except (_CoderHTTPError, urlerror.URLError, OSError) as exc:
            notes.append(f"Coder login refused during uninstall ({exc}); daemon sweep only.")
    if session is not None:
        container = _coder_container_name(_service_name(stack_name))
        if container is None:
            notes.append("Coder container already gone; daemon sweep only.")
        else:
            try:
                listing = _coder_request(
                    hostname=hostname,
                    method="GET",
                    path="/api/v2/workspaces?limit=100",
                    session_token=session,
                )
                rows = listing.get("workspaces")
                for row in rows if isinstance(rows, list) else []:
                    name = str(row.get("name") or "") if isinstance(row, dict) else ""
                    if not name:
                        continue
                    subprocess.run(
                        [
                            "docker",
                            "exec",
                            "-e",
                            f"CODER_URL={_coder_cli_url()}",
                            "-e",
                            f"CODER_SESSION_TOKEN={session}",
                            container,
                            "/opt/coder",
                            "stop",
                            name,
                            "--yes",
                        ],
                        check=False,
                        capture_output=True,
                        text=True,
                    )
                    try:
                        _delete_workspace(
                            container_name=container,
                            hostname=hostname,
                            session_token=session,
                            workspace_name=name,
                        )
                        notes.append(f"Deleted Coder workspace '{name}'.")
                    except CoderError as exc:
                        notes.append(
                            f"Coder workspace '{name}' delete refused ({exc}); daemon sweep."
                        )
            except (CoderError, _CoderHTTPError, urlerror.URLError, OSError) as exc:
                notes.append(f"Coder workspace enumeration failed ({exc}); daemon sweep.")
    swept = subprocess.run(
        ["docker", "ps", "-a", "--format", "{{.Names}}", "--filter", "name=^coder-"],
        check=False,
        capture_output=True,
        text=True,
    )
    for container_name in swept.stdout.split():
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            check=False,
            capture_output=True,
            text=True,
        )
        notes.append(f"Removed orphan Coder workspace container '{container_name}'.")
    return notes


def _ensure_default_workspace(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    workspace_name: str,
    template_name: str,
) -> DefaultWorkspaceOutcome:
    """Adopt-or-name the single default workspace and prune wizard-created duplicates.

    The name is stable, so a rerun is a noop. An existing legacy date-stamped
    workspace on the default template is adopted via rename instead of being
    duplicated; leftover date-stamped duplicates on that template are pruned once
    the stable workspace is in place. A legacy-shaped name on a foreign template
    is left alone: the date shape is the wizard's own fingerprint, but a template
    the wizard did not seed is the user's. A legacy name whose template cannot be
    determined is still treated as wizard-created, so a CLI shape change can never
    resurrect the dated-duplicate bug.
    """

    workspace_names = _list_workspaces(
        container_name=container_name,
        hostname=hostname,
        session_token=session_token,
    )
    legacy_names = _legacy_default_workspace_names(hostname, workspace_names)
    adopted_from: str | None = None
    if workspace_name in workspace_names:
        action = "exists"
    else:
        action = "created"
        for candidate in reversed(legacy_names):  # newest date first
            if _workspace_is_wizard_owned(
                container_name=container_name,
                hostname=hostname,
                session_token=session_token,
                workspace_name=candidate,
                template_name=template_name,
            ):
                _rename_workspace(
                    container_name=container_name,
                    hostname=hostname,
                    session_token=session_token,
                    workspace_name=candidate,
                    new_workspace_name=workspace_name,
                )
                adopted_from = candidate
                action = "adopted"
                break
        if action == "created":
            _create_default_workspace(
                container_name=container_name,
                hostname=hostname,
                session_token=session_token,
                workspace_name=workspace_name,
                template_name=template_name,
            )
    pruned: list[str] = []
    for candidate in legacy_names:
        if candidate == adopted_from:
            continue
        if _workspace_is_wizard_owned(
            container_name=container_name,
            hostname=hostname,
            session_token=session_token,
            workspace_name=candidate,
            template_name=template_name,
        ):
            _delete_workspace(
                container_name=container_name,
                hostname=hostname,
                session_token=session_token,
                workspace_name=candidate,
            )
            pruned.append(candidate)
    updated = _update_workspace_if_outdated(
        container_name=container_name,
        hostname=hostname,
        session_token=session_token,
        workspace_name=workspace_name,
        template_name=template_name,
    )
    return DefaultWorkspaceOutcome(
        action=action,
        adopted_from=adopted_from,
        pruned=tuple(pruned),
        updated=updated,
    )


def _update_workspace_if_outdated(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    workspace_name: str,
    template_name: str,
) -> bool:
    """Bring the wizard's default workspace onto the active template version.

    A template push only creates a version; the running workspace keeps its
    build until something updates it. Without this step the changes a modify
    pass just pushed (the ~/shared bootstrap is the concrete case) would sit
    unreachable until a human ran ``coder update`` — so the wizard owns the
    last mile for the workspace it owns. Only the default workspace on the
    default template: anything else belongs to the user, mid-session rebuilds
    included.
    """
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            f"CODER_URL={_coder_cli_url()}",
            "-e",
            f"CODER_SESSION_TOKEN={session_token}",
            container_name,
            "/opt/coder",
            "list",
            "--output",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return False
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, list):
        return False
    for item in payload:
        if not isinstance(item, dict):
            continue
        if item.get("name") != workspace_name or item.get("template_name") != template_name:
            continue
        if item.get("outdated") is not True:
            return False
        owner = item.get("owner_name")
        target = f"{owner}/{workspace_name}" if isinstance(owner, str) and owner else workspace_name
        update = subprocess.run(
            [
                "docker",
                "exec",
                "-e",
                f"CODER_URL={_coder_cli_url()}",
                "-e",
                f"CODER_SESSION_TOKEN={session_token}",
                container_name,
                "/opt/coder",
                "update",
                target,
                "--yes",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if update.returncode != 0:
            raise CoderError(
                f"Unable to update Coder workspace '{target}' onto the active template "
                f"version: {(update.stderr or update.stdout).strip()}"
            )
        return True
    return False


def _workspace_is_wizard_owned(
    *,
    container_name: str,
    hostname: str,
    session_token: str,
    workspace_name: str,
    template_name: str,
) -> bool:
    observed_template = _workspace_template_name(
        container_name=container_name,
        hostname=hostname,
        session_token=session_token,
        workspace_name=workspace_name,
    )
    return observed_template is None or observed_template == template_name


def _username_from_email(email: str) -> str:
    return username_from_email(email)


def _display_name_from_email(email: str) -> str:
    return display_name_from_email(email)


@dataclass(frozen=True)
class _CoderHTTPError(RuntimeError):
    """HTTP failure on the Coder API lane; the message always names the status.

    A 403 with an empty body used to answer `()` inside the re-mint error on
    the rebuild box (proof --fresh, 2026-12-11) and sent diagnosis to the
    wrong file; the status (and any server detail) is what the lanes and
    tests have always patterned on.
    """

    status: int
    body: str = ""

    def __str__(self) -> str:
        return f"HTTP {self.status}" + (f": {self.body}" if self.body else "")
