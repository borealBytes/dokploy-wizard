# ruff: noqa: E501
"""Dokploy-backed shared-core backend using a compose-first deployment flow."""

from __future__ import annotations

import dataclasses
import json
import shlex
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

from dokploy_wizard.casdoor.client import BUILTIN_ORG, CasdoorClient, CasdoorError
from dokploy_wizard.casdoor.seed import (
    CasdoorRuntimeApi,
    CasdoorSeedConfig,
    CasdoorSeedResult,
    seed_casdoor,
)
from dokploy_wizard.core import (
    SharedCoreError,
    SharedCorePlan,
    SharedCoreResourceRecord,
    SharedPostgresAllocation,
)
from dokploy_wizard.dokploy.cli_client import make_token_client
from dokploy_wizard.dokploy.client import (
    DokployAiProvider,
    DokployAiProviderTestConnectionResult,
    DokployApiError,
    DokployComposeRecord,
    DokployCreatedProject,
    DokployDeployResult,
    DokployEnvironmentSummary,
    DokployProjectSummary,
)
from dokploy_wizard.dokploy.compose_noop import (
    load_compose_artifact_hash,
    persist_compose_artifact_hash,
)
from dokploy_wizard.dokploy.container_resolution import resolve_compose_container_name
from dokploy_wizard.dokploy.env_spec import (
    DokployEnvReconciler,
    DokployEnvSpec,
    DokployEnvVar,
    RenderedCompose,
)
from dokploy_wizard.image_pins import active_pinned_ref
from dokploy_wizard.litellm import (
    LiteLLMAdminApi,
    LiteLLMGatewayManager,
    build_litellm_config,
    render_litellm_config_yaml,
)
from dokploy_wizard.litellm.admin import (
    LiteLLMAdminError,
    LiteLLMWorkspaceKeyPolicy,
    _matches_generated_key,
)
from dokploy_wizard.litellm.model_catalog import (
    DEFAULT_LOCAL_CANONICAL_ALIAS,
    DEFAULT_LOCAL_UPSTREAM_TARGET,
    ModelCatalog,
    ModelCostMetadata,
    build_model_catalog,
)
from dokploy_wizard.litellm.model_sync import (
    MODEL_SYNC_ALIAS_PREFIX,
    MODEL_SYNC_CONSUMER_WILDCARD,
    model_sync_default_chat_alias,
    model_sync_enabled,
    model_sync_interval_minutes,
    model_sync_script_text,
    model_sync_service_name,
    render_model_sync_sources_document,
)
from dokploy_wizard.state import (
    write_casdoor_clients,
    write_casdoor_provisioner,
    write_litellm_generated_keys,
)
from dokploy_wizard.state.models import (
    LITELLM_CONSUMER_VIRTUAL_KEY_NAMES,
    LITELLM_WORKSPACE_ISSUER_CONSUMER,
    STATE_FORMAT_VERSION,
    CasdoorClientRecord,
    CasdoorClientsDocument,
    CasdoorProvisionerDocument,
    ComposeArtifactHashState,
    LiteLLMGeneratedKeys,
)
from dokploy_wizard.state.store import load_casdoor_clients
from dokploy_wizard.verification import ServiceVerificationResult, make_verification_result

_DOKPLOY_AI_PROVIDER_NAME = "Dokploy Wizard LiteLLM"
_DOKPLOY_AI_PROVIDER_NAME_PREFIX = _DOKPLOY_AI_PROVIDER_NAME + " \u00b7 "
_DEFAULT_REMOTE_MODEL_ALIAS = "opencode-go/deepseek-v4.1-flash"
DEFAULT_LITELLM_IMAGE = "ghcr.io/berriai/litellm"
DEFAULT_LITELLM_IMAGE_TAG = "v1.83.14-stable"
# ADR 0020. Measured at pin time (Dec 9): casbin/casdoor v4.35.0 was the newest
# release tag on Docker Hub; the v4 line is Apache-2.0, the image is ~56 MB,
# schema self-migrates at boot, and the standard image ships its own
# healthcheck (curl on /api/health, WORKDIR /), so the exact env names below
# follow its documented contract (driverName/dataSourceName/dbName minimal set;
# `httpport` is lowercase — the image's own HEALTHCHECK reads ${httpport:-8000}).
DEFAULT_CASDOOR_IMAGE = "casbin/casdoor"
DEFAULT_CASDOOR_IMAGE_TAG = "v4.35.0"
# ADR 0032 (Dec 15): the relay's floating :latest was digest-matched to
# v5.2.1-debian on the reference box — pinned like everything else the box
# runs, and the alert lane depends on this container staying who it was.
DEFAULT_POSTFIX_IMAGE = "boky/postfix"
DEFAULT_POSTFIX_IMAGE_TAG = "v5.2.1-debian"
_CASDOOR_HTTP_PORT = 8000
# beego convention: the production value is "pro", not "prod" (the shipped
# conf/app.conf and the upstream release notes both use "pro").
_CASDOOR_RUNMODE = "pro"


class DokploySharedCoreApi(Protocol):
    def list_projects(self) -> tuple[DokployProjectSummary, ...]: ...

    def create_project(
        self, *, name: str, description: str | None, env: str | None
    ) -> DokployCreatedProject: ...

    def create_compose(
        self, *, name: str, environment_id: str, compose_file: str, app_name: str
    ) -> DokployComposeRecord: ...

    def update_compose(self, *, compose_id: str, compose_file: str) -> DokployComposeRecord: ...

    def deploy_compose(
        self, *, compose_id: str, title: str | None, description: str | None
    ) -> DokployDeployResult: ...


@runtime_checkable
class DokployAiProviderApi(Protocol):
    def ai_providers_all(self) -> tuple[DokployAiProvider, ...]: ...

    def ai_provider_create(
        self,
        *,
        name: str,
        api_url: str,
        api_key: str,
        model: str,
        is_enabled: bool,
    ) -> DokployAiProvider: ...

    def ai_provider_update(
        self,
        *,
        ai_id: str,
        name: str,
        api_url: str,
        api_key: str,
        model: str,
        is_enabled: bool,
    ) -> DokployAiProvider: ...

    def ai_provider_delete(self, *, ai_id: str) -> None: ...


@dataclass(frozen=True)
class _ComposeLocator:
    project_id: str
    environment_id: str
    compose_id: str


class DokploySharedCoreBackend:
    def __init__(
        self,
        *,
        api_url: str,
        api_key: str,
        stack_name: str,
        plan: SharedCorePlan,
        mail_relay_config: dict[str, str] | None = None,
        litellm_env: dict[str, str] | None = None,
        casdoor_env: dict[str, str] | None = None,
        client: DokploySharedCoreApi | None = None,
        allocation_provisioner: Callable[[tuple[SharedPostgresAllocation, ...]], None]
        | None = None,
        litellm_generated_keys: LiteLLMGeneratedKeys | None = None,
        litellm_consumer_model_allowlists: dict[str, tuple[str, ...]] | None = None,
        litellm_admin_api: LiteLLMAdminApi | None = None,
        litellm_admin_hostname: str | None = None,
        litellm_workspace_key_policy: LiteLLMWorkspaceKeyPolicy | None = None,
        casdoor_seed: CasdoorSeedConfig | None = None,
        casdoor_api: CasdoorRuntimeApi | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        state_dir: Path = Path(".dokploy-wizard-state"),
    ) -> None:
        self._stack_name = stack_name
        self._plan = plan
        self._compose_name = plan.network_name
        self._mail_relay_config = mail_relay_config or {}
        self._litellm_env = litellm_env or {}
        # Pin > env > default was resolved by the caller's chokepoint (same
        # ladder as LITELLM_IMAGE/_TAG); the renderer just reads the pair.
        self._casdoor_env = casdoor_env or {}
        self._client = client or make_token_client(api_url=api_url, api_key=api_key)
        self._applied_locator: _ComposeLocator | None = None
        self._created_in_process = False
        self._allocation_provisioner = allocation_provisioner
        self._litellm_admin_hostname = litellm_admin_hostname
        self._litellm_generated_keys = litellm_generated_keys
        self._litellm_consumer_model_allowlists = _litellm_key_model_allowlists(
            litellm_consumer_model_allowlists or {},
            litellm_env=self._litellm_env,
        )
        self._litellm_admin_api = litellm_admin_api
        self._litellm_workspace_key_policy = litellm_workspace_key_policy
        self._casdoor_seed = casdoor_seed
        self._casdoor_api = casdoor_api
        self._casdoor_seed_notes: tuple[str, ...] = ()
        self._sleep_fn = sleep_fn
        self._state_dir = state_dir

    def get_network(self, resource_id: str) -> SharedCoreResourceRecord | None:
        if self._lookup_locator(resource_id, "network") is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=resource_id, resource_name=self._plan.network_name
        )

    def find_network_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        if resource_name != self._plan.network_name:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "network"),
            resource_name=resource_name,
        )

    def create_network(self, resource_name: str) -> SharedCoreResourceRecord:
        if resource_name != self._plan.network_name:
            raise SharedCoreError("Shared-core network name does not match the active plan.")
        locator = self._ensure_compose_applied()
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "network"),
            resource_name=resource_name,
        )

    def get_postgres_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        if self._plan.postgres is None or self._lookup_locator(resource_id, "postgres") is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=resource_id,
            resource_name=self._plan.postgres.service_name,
        )

    def find_postgres_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        if self._plan.postgres is None or resource_name != self._plan.postgres.service_name:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "postgres"),
            resource_name=resource_name,
        )

    def create_postgres_service(self, resource_name: str) -> SharedCoreResourceRecord:
        if self._plan.postgres is None or resource_name != self._plan.postgres.service_name:
            raise SharedCoreError("Shared-core Postgres name does not match the active plan.")
        locator = self._ensure_compose_applied()
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "postgres"),
            resource_name=resource_name,
        )

    def ensure_postgres_allocations(
        self, allocations: tuple[SharedPostgresAllocation, ...]
    ) -> None:
        if self._plan.postgres is None or not allocations:
            return
        if self._allocation_provisioner is not None:
            self._allocation_provisioner(allocations)
            return
        container_name = _wait_for_container_name(self._plan.postgres.service_name)
        if container_name is None:
            raise SharedCoreError(
                "Shared-core Postgres container is not running; "
                "cannot provision per-pack databases."
            )
        _wait_for_postgres_ready(container_name)
        for allocation in allocations:
            password = _postgres_password_for_allocation(allocation)
            _ensure_postgres_role(container_name, allocation.user_name, password)
            _ensure_postgres_database(
                container_name,
                allocation.database_name,
                allocation.user_name,
            )

    def validate_postgres_allocations(
        self, allocations: tuple[SharedPostgresAllocation, ...]
    ) -> bool:
        if self._plan.postgres is None or not allocations:
            return True
        container_name = _find_container_name(self._plan.postgres.service_name)
        if container_name is None:
            return False
        for allocation in allocations:
            if not _can_connect_as_allocation(container_name, allocation):
                return False
        return True

    def get_redis_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        if self._plan.redis is None or self._lookup_locator(resource_id, "redis") is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=resource_id,
            resource_name=self._plan.redis.service_name,
        )

    def find_redis_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        if self._plan.redis is None or resource_name != self._plan.redis.service_name:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "redis"),
            resource_name=resource_name,
        )

    def create_redis_service(self, resource_name: str) -> SharedCoreResourceRecord:
        if self._plan.redis is None or resource_name != self._plan.redis.service_name:
            raise SharedCoreError("Shared-core Redis name does not match the active plan.")
        locator = self._ensure_compose_applied()
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "redis"),
            resource_name=resource_name,
        )

    def get_mail_relay_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        if self._plan.mail_relay is None or self._lookup_locator(resource_id, "postfix") is None:
            return None
        if _find_container_name(self._plan.mail_relay.service_name) is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=resource_id,
            resource_name=self._plan.mail_relay.service_name,
        )

    def find_mail_relay_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        if self._plan.mail_relay is None or resource_name != self._plan.mail_relay.service_name:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        if _find_container_name(resource_name) is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "postfix"),
            resource_name=resource_name,
        )

    def create_mail_relay_service(self, resource_name: str) -> SharedCoreResourceRecord:
        if self._plan.mail_relay is None or resource_name != self._plan.mail_relay.service_name:
            raise SharedCoreError("Shared-core mail relay name does not match the active plan.")
        locator = self._ensure_compose_applied()
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "postfix"),
            resource_name=resource_name,
        )

    def get_litellm_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        if self._plan.litellm is None or self._lookup_locator(resource_id, "litellm") is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=resource_id,
            resource_name=self._plan.litellm.service_name,
        )

    def find_litellm_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        if self._plan.litellm is None or resource_name != self._plan.litellm.service_name:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "litellm"),
            resource_name=resource_name,
        )

    def create_litellm_service(self, resource_name: str) -> SharedCoreResourceRecord:
        if self._plan.litellm is None or resource_name != self._plan.litellm.service_name:
            raise SharedCoreError("Shared-core LiteLLM name does not match the active plan.")
        locator = self._ensure_compose_applied()
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "litellm"),
            resource_name=resource_name,
        )

    def get_casdoor_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        if self._plan.casdoor is None or self._lookup_locator(resource_id, "casdoor") is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=resource_id,
            resource_name=self._plan.casdoor.service_name,
        )

    def find_casdoor_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        if self._plan.casdoor is None or resource_name != self._plan.casdoor.service_name:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "casdoor"),
            resource_name=resource_name,
        )

    def create_casdoor_service(self, resource_name: str) -> SharedCoreResourceRecord:
        if self._plan.casdoor is None or resource_name != self._plan.casdoor.service_name:
            raise SharedCoreError("Shared-core Casdoor name does not match the active plan.")
        locator = self._ensure_compose_applied()
        return SharedCoreResourceRecord(
            resource_id=_resource_id(locator.compose_id, "casdoor"),
            resource_name=resource_name,
        )

    def refresh_compose(self) -> None:
        self._ensure_compose_applied()
        self._wait_for_shared_core_containers()

    @property
    def casdoor_seed_notes(self) -> tuple[str, ...]:
        """Notes from the last seed pass (empty before the first apply)."""

        return self._casdoor_seed_notes

    def reconcile_litellm_runtime(self) -> None:
        self._ensure_litellm_runtime_ready_and_reconciled()

    def reconcile_casdoor_runtime(self) -> None:
        """Seed the identity provider after the compose applied (ADR 0020, rung E).

        Same shape as the LiteLLM runtime reconcile: wait for readiness, then
        converge the seed lane over the REST API and persist what the server
        actually carries. Sign-in rides the image's own built-in admin — the
        deterministic init password the compose renders — because Casdoor has
        no static API tokens; the human admin is seeded inside the lane.
        """

        if self._plan.casdoor is None or self._casdoor_seed is None:
            return
        api = self._casdoor_api or CasdoorClient()
        self._wait_for_casdoor_ready(api)
        init_password = _shared_core_generated_secret(
            f"{self._plan.casdoor.service_name}-admin-password"
        )
        if not api.sign_in(
            organization=BUILTIN_ORG, username="admin", password=init_password
        ):
            raise SharedCoreError(
                "Casdoor rejected the built-in admin sign-in; the seed lane cannot "
                "converge (wrong init password, or the image changed its login contract)."
            )
        try:
            result = seed_casdoor(api, self._casdoor_seed)
        except CasdoorError as error:
            raise SharedCoreError(str(error)) from error
        self._write_casdoor_state(result, init_password=init_password)
        if self._litellm_sso_values():
            # The seed lane may have just issued the app-litellm row this
            # render consumes (first federated pass): re-apply so the SSO
            # block lands in the SAME phase on boxes whose compose predates
            # this process (the noop guard absorbs the churn when the render
            # is unchanged). A fresh install's in-process compose early-returns
            # here and converges on the next pass — the two-pass doctrine of
            # workspec §H.5.
            self.refresh_compose()

    def _litellm_sso_values(self) -> dict[str, str]:
        """The Casdoor SSO env for the litellm service, from current state.

        Re-read per call (same mid-run convergence as the coder lane): the
        row appears mid-phase on the seeding pass, and the compose must see
        it without waiting for a reseed.
        """

        from dokploy_wizard.casdoor.clients import (
            LITELLM_SSO_ENV_ORDER,
            federated_surface_values,
        )

        casdoor = self._plan.casdoor
        if casdoor is None or self._plan.litellm is None:
            return {}
        if self._litellm_admin_hostname is None:
            return {}
        values = federated_surface_values(
            self._state_dir,
            casdoor_planned=True,
            casdoor_hostname=casdoor.hostname,
            root_domain="",
            enabled_packs=(),
            front_door=self._casdoor_seed.front_door if self._casdoor_seed is not None else False,
            litellm_hostname=self._litellm_admin_hostname,
        )
        return {key: values[key] for key in LITELLM_SSO_ENV_ORDER if key in values}

    def _mark_litellm_sso_shipped(self) -> None:
        document = load_casdoor_clients(self._state_dir)
        if document is None or document.litellm_sso_shipped:
            return
        write_casdoor_clients(
            self._state_dir,
            dataclasses.replace(document, litellm_sso_shipped=True),
        )

    def _wait_for_casdoor_ready(self, api: CasdoorRuntimeApi) -> None:
        assert self._plan.casdoor is not None
        _wait_for_container_name(
            self._plan.casdoor.service_name, attempts=30, delay_seconds=2.0
        )
        for _ in range(30):
            try:
                if api.health():
                    return
            except CasdoorError:
                pass
            self._sleep_fn(2.0)
        raise SharedCoreError(
            f"Casdoor service '{self._plan.casdoor.service_name}' never became healthy."
        )

    def _write_casdoor_state(self, result: CasdoorSeedResult, *, init_password: str) -> None:
        assert self._casdoor_seed is not None
        updated_at = datetime.now(UTC).astimezone(UTC).isoformat()
        previous = load_casdoor_clients(self._state_dir)
        write_casdoor_clients(
            self._state_dir,
            CasdoorClientsDocument(
                format_version=STATE_FORMAT_VERSION,
                updated_at=updated_at,
                cert_fingerprint=result.cert_fingerprint,
                # The SSO weld fact outlives a reseed: losing it would
                # re-arm the plan-time fold for a block already in the
                # compose (same inheritance doctrine as the coder weld).
                litellm_sso_shipped=(
                    previous.litellm_sso_shipped if previous is not None else False
                ),
                clients=tuple(
                    CasdoorClientRecord(
                        surface=client.surface,
                        app_name=client.app_name,
                        client_id=client.client_id,
                        client_secret=client.client_secret,
                        redirect_uris=client.redirect_uris,
                    )
                    for client in result.clients
                ),
            ),
        )
        write_casdoor_provisioner(
            self._state_dir,
            CasdoorProvisionerDocument(
                format_version=STATE_FORMAT_VERSION,
                updated_at=updated_at,
                organization=BUILTIN_ORG,
                username="admin",
                init_password=init_password,
            ),
        )
        self._casdoor_seed_notes = result.notes

    def _wait_for_shared_core_containers(
        self, *, attempts: int = 30, delay_seconds: float = 2.0
    ) -> None:
        services_to_wait = [self._plan.network_name]
        if self._plan.postgres is not None:
            services_to_wait.append(self._plan.postgres.service_name)
        if self._plan.redis is not None:
            services_to_wait.append(self._plan.redis.service_name)
        if self._plan.litellm is not None:
            services_to_wait.append(self._plan.litellm.service_name)
        if self._plan.casdoor is not None:
            services_to_wait.append(self._plan.casdoor.service_name)
        if self._plan.mail_relay is not None:
            services_to_wait.append(self._plan.mail_relay.service_name)
        for service_name in services_to_wait:
            _wait_for_container_name(
                service_name, attempts=attempts, delay_seconds=delay_seconds
            )

    def _lookup_locator(self, resource_id: str, kind: str) -> _ComposeLocator | None:
        compose_id = _parse_resource_id(resource_id, kind)
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return locator

    def _find_compose_locator(self) -> _ComposeLocator | None:
        if self._applied_locator is not None:
            return self._applied_locator
        try:
            projects = self._client.list_projects()
        except DokployApiError as error:
            raise SharedCoreError(str(error)) from error
        for project in projects:
            if project.name != self._stack_name:
                continue
            environment = _pick_environment(project)
            if environment is None:
                continue
            for compose in environment.composes:
                if compose.name == self._compose_name:
                    return _ComposeLocator(
                        project_id=project.project_id,
                        environment_id=environment.environment_id,
                        compose_id=compose.compose_id,
                    )
        return None

    def _ensure_compose_applied(self) -> _ComposeLocator:
        if self._applied_locator is not None and self._created_in_process:
            return self._applied_locator
        sso_values = self._litellm_sso_values()
        rendered_compose = _render_compose_file(
            self._plan,
            self._mail_relay_config,
            self._litellm_env,
            self._litellm_generated_keys,
            litellm_admin_hostname=self._litellm_admin_hostname,
            casdoor_env=self._casdoor_env,
            litellm_sso_values=sso_values,
        )
        if sso_values:
            # ADR 0020 directive: this pass rendered the Casdoor SSO block
            # into the shared-core compose Dokploy accepted — record it on the
            # clients document so the modify planner stops folding shared_core
            # (the synthesized lines are not env-ledger keys; the same
            # blindness correction 9 documents for the coder weld).
            self._mark_litellm_sso_shipped()
        reconcile_title = "dokploy-wizard shared core reconcile"
        try:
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
                        result = _apply_rendered_compose_noop_guard(
                            rendered_compose=rendered_compose,
                            service_key=self._compose_name,
                            state_dir=self._state_dir,
                            client=self._client,
                            locator=locator,
                            compose_id=compose.compose_id,
                            title=reconcile_title,
                            description="Update shared core compose app",
                            verify_current=self._shared_core_runtime_ready_for_noop,
                            locator_factory=lambda compose_id: _ComposeLocator(
                                project_id=project.project_id,
                                environment_id=environment.environment_id,
                                compose_id=compose_id,
                            ),
                        )
                        self._applied_locator = result.locator
                        self._created_in_process = result.status == "applied"
                        return result.locator
                created = self._client.create_compose(
                    name=self._compose_name,
                    environment_id=environment.environment_id,
                    compose_file="services: {}\n",
                    app_name=self._compose_name,
                )
                updated = _apply_rendered_compose_to_existing(
                    client=self._client,
                    compose_id=created.compose_id,
                    rendered_compose=rendered_compose,
                )
                deployment = self._client.deploy_compose(
                    compose_id=updated.compose_id,
                    title=reconcile_title,
                    description="Create shared core compose app",
                )
                if not deployment.success:
                    raise SharedCoreError(
                        "Dokploy deploy for shared core compose app did not report success."
                    )
                persist_compose_artifact_hash(
                    state_dir=self._state_dir,
                    service_key=self._compose_name,
                    rendered_compose=rendered_compose,
                )
                locator = _ComposeLocator(
                    project_id=project.project_id,
                    environment_id=environment.environment_id,
                    compose_id=updated.compose_id,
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
            updated_compose = _apply_rendered_compose_to_existing(
                client=self._client,
                compose_id=created_compose.compose_id,
                rendered_compose=rendered_compose,
            )
            deployment = self._client.deploy_compose(
                compose_id=updated_compose.compose_id,
                title=reconcile_title,
                description="Create shared core compose app",
            )
            if not deployment.success:
                raise SharedCoreError(
                    "Dokploy deploy for shared core compose app did not report success."
                )
            persist_compose_artifact_hash(
                state_dir=self._state_dir,
                service_key=self._compose_name,
                rendered_compose=rendered_compose,
            )
        except DokployApiError as error:
            raise SharedCoreError(str(error)) from error
        locator = _ComposeLocator(
            project_id=created_project.project_id,
            environment_id=created_project.environment_id,
            compose_id=updated_compose.compose_id,
        )
        self._applied_locator = locator
        self._created_in_process = True
        return locator

    def _ensure_litellm_runtime_ready_and_reconciled(self) -> None:
        if self._plan.litellm is None or self._litellm_generated_keys is None:
            return
        if self._litellm_admin_api is None:
            return
        manager = LiteLLMGatewayManager(api=self._litellm_admin_api, sleep_fn=self._sleep_fn)
        try:
            manager.wait_until_ready()
            reconciled = manager.reconcile_virtual_keys(
                generated_keys=self._litellm_generated_keys.virtual_keys,
                consumer_model_allowlists=self._litellm_consumer_model_allowlists,
                workspace_key_policy=self._litellm_workspace_key_policy,
                # ADR 0017: the deployer the service keys act on behalf of —
                # every wizard key carries the owner tuple from this pass on.
                owner_email=_optional_value(self._litellm_env, "DOKPLOY_ADMIN_EMAIL"),
            )
        except Exception as error:
            raise SharedCoreError(str(error)) from error
        updated_virtual_keys = dict(self._litellm_generated_keys.virtual_keys)
        changed = False
        for consumer, record in reconciled.items():
            if record.token is not None and record.key == record.token:
                # Hashed list material, not raw key material: /key/list carries
                # `token == sha256(raw)` and no raw value at all (measured on
                # the box), so adopting it back would replace the state's raw
                # key with its own hash — irreversible, and every later bake
                # hands consumers a token the gateway rejects with 401
                # ("expected to start with 'sk-'"). The raw in state already
                # proved itself (the reconciler matched it through the hash).
                continue
            if updated_virtual_keys.get(consumer) != record.key:
                updated_virtual_keys[consumer] = record.key
                changed = True
        if changed:
            self._litellm_generated_keys = LiteLLMGeneratedKeys(
                format_version=self._litellm_generated_keys.format_version,
                master_key=self._litellm_generated_keys.master_key,
                salt_key=self._litellm_generated_keys.salt_key,
                virtual_keys=updated_virtual_keys,
            )
            write_litellm_generated_keys(self._state_dir, self._litellm_generated_keys)
        self._reconcile_model_sync_visibility()
        # The workspace key grant is a named access group (all registered
        # sync/* models), not a per-key model list: the boot lane mints keys
        # referencing the group, so it must converge here, after the sync
        # first-cycle wait has made the sync/* names real. A no-op pass
        # re-PUTs only on drift.
        if self._litellm_workspace_key_policy is not None:
            try:
                manager.ensure_workspace_access_group()
            except LiteLLMAdminError as error:
                raise SharedCoreError(str(error)) from error
        if isinstance(self._client, DokployAiProviderApi):
            try:
                _ensure_dokploy_ai_provider(
                    self._client,
                    litellm_service_name=self._plan.litellm.service_name,
                    generated_keys=self._litellm_generated_keys,
                    litellm_env=self._litellm_env,
                    consumer_allowlists=self._litellm_consumer_model_allowlists,
                )
            except DokployApiError as error:
                raise SharedCoreError(str(error)) from error

    def _reconcile_model_sync_visibility(self) -> None:
        """Hand consumer key tokens to the sync sidecar and await its cycle.

        LiteLLM's /v1/models does not expand the sync/* wildcard, so the
        sidecar needs the consumer tokens to list the active sync/* aliases
        explicitly on each key; workspace tooling seeds model pickers from
        /v1/models at boot and must see the full, current set. Blocking on the
        first successful cycle guarantees a same-run workspace starts fresh.
        """

        litellm_plan = self._plan.litellm
        if litellm_plan is None or self._litellm_generated_keys is None:
            return
        if not model_sync_enabled(
            self._litellm_env, _build_litellm_upstream_creds(self._litellm_env)
        ):
            return
        sync_container = _wait_for_container_name(
            model_sync_service_name(litellm_plan.service_name),
            attempts=10,
            delay_seconds=3.0,
        )
        if sync_container is None:
            return
        consumer_keys = {
            consumer: key
            for consumer, key in self._litellm_generated_keys.virtual_keys.items()
            if key and consumer != LITELLM_WORKSPACE_ISSUER_CONSUMER
        }
        if not consumer_keys or not _push_model_sync_consumer_keys(sync_container, consumer_keys):
            return
        _model_sync_first_cycle_completed(
            sync_container,
            attempts=40,
            delay_seconds=5.0,
            sleep_fn=self._sleep_fn,
        )

    def _shared_core_runtime_ready_for_noop(self) -> bool:
        postgres_allocations = [
            allocation.postgres for allocation in self._plan.allocations if allocation.postgres is not None
        ]
        if self._plan.litellm is not None:
            postgres_allocations.append(self._plan.litellm.postgres)
        if self._plan.casdoor is not None:
            postgres_allocations.append(self._plan.casdoor.postgres)
        if self._plan.postgres is not None and not self.validate_postgres_allocations(
            tuple(postgres_allocations)
        ):
            return False
        if self._plan.redis is not None:
            container_name = _find_container_name(self._plan.redis.service_name)
            if container_name is None or not _redis_is_ready(container_name):
                return False
        if self._plan.casdoor is not None:
            container_name = _find_container_name(self._plan.casdoor.service_name)
            if container_name is None or not _casdoor_is_ready(container_name):
                return False
        return self._litellm_runtime_ready_for_noop()

    def _litellm_runtime_ready_for_noop(self) -> bool:
        if self._plan.litellm is None:
            return True
        if self._litellm_admin_api is None:
            return False
        try:
            LiteLLMGatewayManager(api=self._litellm_admin_api, sleep_fn=self._sleep_fn).wait_until_ready(
                attempts=3,
                delay_seconds=2.0,
            )
        except Exception:
            return False
        return True

    def validate_litellm_virtual_keys(self) -> bool:
        if self._plan.litellm is None:
            return True
        if self._litellm_admin_api is None or self._litellm_generated_keys is None:
            return False
        try:
            records = {record.key_alias: record for record in self._litellm_admin_api.list_keys()}
        except Exception:
            return False
        for consumer, expected_key in self._litellm_generated_keys.virtual_keys.items():
            record = records.get(consumer)
            # Live /key/list returns hashed token material, never the raw key
            # (measured on the box: token == sha256(raw) for every wizard
            # alias), so a raw string comparison here can never converge.
            if record is None or not _matches_generated_key(record, expected_key):
                return False
            expected_models = tuple(
                dict.fromkeys(self._litellm_consumer_model_allowlists.get(consumer, ()))
            )
            # The sync sidecar appends the explicit current sync/* alias set to
            # consumer keys (for /v1/models visibility); treat the wizard's own
            # allowlist as the floor, not the exact expected value.
            if not set(expected_models) <= set(record.models):
                return False
        return True


def _pick_environment(project: DokployProjectSummary) -> DokployEnvironmentSummary | None:
    if not project.environments:
        return None
    for environment in project.environments:
        if environment.is_default:
            return environment
    return project.environments[0]


def _resource_id(compose_id: str, kind: str) -> str:
    return f"dokploy-compose:{compose_id}:{kind}"


def _parse_resource_id(resource_id: str, kind: str) -> str | None:
    prefix = "dokploy-compose:"
    suffix = f":{kind}"
    if not resource_id.startswith(prefix) or not resource_id.endswith(suffix):
        return None
    compose_id = resource_id.removeprefix(prefix).removesuffix(suffix)
    return compose_id or None


@dataclass(frozen=True)
class _RenderedComposeApplyResult:
    locator: _ComposeLocator
    status: str


def _apply_rendered_compose_noop_guard(
    *,
    rendered_compose: RenderedCompose,
    service_key: str,
    state_dir: Path,
    client: DokploySharedCoreApi,
    locator: _ComposeLocator,
    compose_id: str,
    title: str | None,
    description: str | None,
    verify_current: Callable[[], bool],
    locator_factory: Callable[[str], _ComposeLocator],
) -> _RenderedComposeApplyResult:
    rendered_hash = ComposeArtifactHashState.from_rendered_compose(
        service_id=service_key,
        rendered_compose=rendered_compose.compose_file,
        env_specs=rendered_compose.env_specs,
    )
    stored_hash = load_compose_artifact_hash(state_dir=state_dir, service_key=service_key)
    if stored_hash == rendered_hash and verify_current():
        return _RenderedComposeApplyResult(locator=locator, status="already_present")

    updated = _apply_rendered_compose_to_existing(
        client=client,
        compose_id=compose_id,
        rendered_compose=rendered_compose,
    )
    deployment = client.deploy_compose(
        compose_id=updated.compose_id,
        title=title,
        description=description,
    )
    if not deployment.success:
        raise SharedCoreError(
            f"Dokploy deploy for compose service '{service_key}' did not report success."
        )
    persist_compose_artifact_hash(
        state_dir=state_dir,
        service_key=service_key,
        rendered_compose=rendered_compose,
    )
    return _RenderedComposeApplyResult(
        locator=locator_factory(updated.compose_id),
        status="applied",
    )


def _apply_rendered_compose_to_existing(
    *,
    client: DokploySharedCoreApi,
    compose_id: str,
    rendered_compose: RenderedCompose,
) -> DokployComposeRecord:
    env_payload = DokployEnvReconciler(client=cast(Any, client)).build_env_payload(rendered_compose)
    if env_payload:
        _update_compose_env_if_supported(client, compose_id=compose_id, env_payload=env_payload)
    return client.update_compose(compose_id=compose_id, compose_file=rendered_compose.compose_file)


def _update_compose_env_if_supported(
    client: DokploySharedCoreApi, *, compose_id: str, env_payload: str
) -> None:
    update_compose = cast(Any, client).update_compose
    try:
        update_compose(compose_id=compose_id, env=env_payload)
    except TypeError as error:
        message = str(error)
        if "env" not in message and "compose_file" not in message:
            raise


def _dokploy_ai_model_alias(litellm_env: dict[str, str]) -> str:
    provider = litellm_env.get("AI_DEFAULT_PROVIDER")
    model = litellm_env.get("AI_DEFAULT_MODEL")
    if provider and model:
        provider = provider.strip()
        model = model.strip()
        if provider:
            if provider == "local":
                provider_alias, _, _ = DEFAULT_LOCAL_CANONICAL_ALIAS.partition("/")
                alias = f"{provider_alias}/{model}"
            else:
                alias = f"{provider}/{model}"
            if _is_local_alias(alias) and _optional_value(litellm_env, "LITELLM_LOCAL_BASE_URL") is None:
                return _DEFAULT_REMOTE_MODEL_ALIAS
            return alias
    return _DEFAULT_REMOTE_MODEL_ALIAS


def verify_dokploy_ai_provider(
    client: DokployAiProviderApi,
    *,
    litellm_service_name: str,
    generated_keys: LiteLLMGeneratedKeys | None,
    litellm_env: dict[str, str] | None = None,
    plan: SharedCorePlan | None = None,
) -> ServiceVerificationResult:
    litellm_env = litellm_env or {}
    expected_url = f"http://{litellm_service_name}:4000/v1"
    expected_model = _dokploy_ai_model_alias(litellm_env)
    expected_aliases = _verify_dokploy_ai_expected_aliases(
        litellm_env,
        plan=plan,
        generated_keys=generated_keys,
    )
    expected_key = None
    if generated_keys is not None:
        expected_key = generated_keys.virtual_keys.get("dokploy-ai")
    if generated_keys is None or expected_key is None:
        return make_verification_result(
            service_name="dokploy-ai",
            tier="app",
            passed=False,
            detail=_dokploy_ai_verification_detail(
                status="fail",
                reason="missing_dokploy_ai_virtual_key",
                expected_url=expected_url,
                expected_model=expected_model,
                expected_aliases=expected_aliases,
                providers=(),
                generated_keys=generated_keys,
            ),
        )

    try:
        providers = tuple(
            provider
            for provider in client.ai_providers_all()
            if _dokploy_ai_alias_from_row_name(provider.name, default_alias=expected_model)
            is not None
        )
    except DokployApiError as error:
        return make_verification_result(
            service_name="dokploy-ai",
            tier="app",
            passed=False,
            detail=f"Dokploy AI provider verification failed while listing providers: {error}",
        )

    rows_by_alias: dict[str, list[DokployAiProvider]] = {}
    for provider in providers:
        alias = _dokploy_ai_alias_from_row_name(provider.name, default_alias=expected_model)
        assert alias is not None
        rows_by_alias.setdefault(alias, []).append(provider)
    expected = set(expected_aliases)
    missing_aliases = [alias for alias in expected_aliases if alias not in rows_by_alias]
    unexpected_aliases = sorted(
        alias
        for alias in rows_by_alias
        if alias not in expected and not alias.startswith(f"{MODEL_SYNC_ALIAS_PREFIX}/")
    )
    duplicate_aliases = sorted(alias for alias, rows in rows_by_alias.items() if len(rows) > 1)
    drifted_rows = tuple(
        provider
        for rows in rows_by_alias.values()
        for provider in rows
        if not (
            provider.name
            == _dokploy_ai_provider_row_name(provider.model, default_alias=expected_model)
            and provider.api_url == expected_url
            and provider.is_enabled is True
            # Blank means getAll hid the key; the test connection below is the
            # functional check for those rows.
            and (provider.api_key == "" or provider.api_key == expected_key)
        )
    )
    metadata_matches = (
        not missing_aliases and not unexpected_aliases and not duplicate_aliases and not drifted_rows
    )

    connection_result: DokployAiProviderTestConnectionResult | None = None
    connection_error: str | None = None
    default_rows = rows_by_alias.get(expected_model, [])
    test_connection = getattr(client, "ai_provider_test_connection", None)
    if metadata_matches and default_rows and callable(test_connection):
        try:
            connection_result = cast(
                DokployAiProviderTestConnectionResult,
                test_connection(
                    api_url=expected_url,
                    api_key=expected_key,
                    model=expected_model,
                ),
            )
        except Exception as error:  # noqa: BLE001 - verification reports failures as detail
            connection_error = _redact_dokploy_ai_text(str(error), generated_keys=generated_keys)

    connection_passed = connection_result is None or connection_result.success is True
    passed = metadata_matches and connection_passed and connection_error is None
    if not metadata_matches:
        reason = "provider_state_drift"
    elif connection_error is not None:
        reason = "test_connection_error"
    elif connection_result is not None and not connection_result.success:
        reason = "test_connection_failed"
    elif connection_result is not None:
        reason = "providers_match_expected_state_and_test_connection_passed"
    else:
        reason = "providers_match_expected_state"
    return make_verification_result(
        service_name="dokploy-ai",
        tier="app",
        passed=passed,
        detail=_dokploy_ai_verification_detail(
            status="pass" if passed else "fail",
            reason=reason,
            expected_url=expected_url,
            expected_model=expected_model,
            expected_aliases=expected_aliases,
            providers=providers,
            generated_keys=generated_keys,
            connection_result=connection_result,
            connection_error=connection_error,
            drift={
                "duplicate_aliases": duplicate_aliases,
                "missing_aliases": missing_aliases,
                "unexpected_aliases": unexpected_aliases,
            },
        ),
    )


def _verify_dokploy_ai_expected_aliases(
    litellm_env: dict[str, str],
    *,
    plan: SharedCorePlan | None,
    generated_keys: LiteLLMGeneratedKeys | None,
) -> tuple[str, ...]:
    # Verification never probes the running gateway: runtime-synced aliases arrive
    # and retire between cycles, so the check requires the statically visible set
    # and tolerates any additional ``sync/*`` row the wildcard already allows.
    default_alias = _dokploy_ai_model_alias(litellm_env)
    if plan is None or generated_keys is None:
        return (default_alias,)
    allowlists = _litellm_key_model_allowlists(
        build_litellm_consumer_model_allowlists(
            flat_env=litellm_env,
            plan=plan,
            include_default_chat_alias=True,
        ),
        litellm_env=litellm_env,
    )
    visible = {
        alias
        for alias in allowlists.get("dokploy-ai", ())
        if alias != MODEL_SYNC_CONSUMER_WILDCARD
    }
    return (default_alias, *sorted(visible - {default_alias}))


def _dokploy_ai_verification_detail(
    *,
    status: str,
    reason: str,
    expected_url: str,
    expected_model: str,
    expected_aliases: tuple[str, ...],
    providers: tuple[DokployAiProvider, ...],
    generated_keys: LiteLLMGeneratedKeys | None,
    connection_result: DokployAiProviderTestConnectionResult | None = None,
    connection_error: str | None = None,
    drift: dict[str, list[str]] | None = None,
) -> str:
    payload = {
        "expected": {
            "aliases": list(expected_aliases),
            "api_url": expected_url,
            "model": expected_model,
            "name": _DOKPLOY_AI_PROVIDER_NAME,
        },
        "providers": [
            _redacted_dokploy_ai_provider_metadata(provider, generated_keys=generated_keys)
            for provider in providers
        ],
        "reason": reason,
        "status": status,
    }
    if drift is not None and any(drift.values()):
        payload["drift"] = drift
    if connection_result is not None:
        payload["test_connection"] = {
            "success": connection_result.success,
            "message": _redact_dokploy_ai_text(
                connection_result.message or "", generated_keys=generated_keys
            ) or None,
        }
    if connection_error is not None:
        payload["test_connection"] = {"success": False, "message": connection_error}
    return "Dokploy AI provider verification: " + json.dumps(payload, sort_keys=True)


def _redact_dokploy_ai_text(text: str, *, generated_keys: LiteLLMGeneratedKeys | None) -> str:
    redacted = text
    if generated_keys is not None:
        redacted = redacted.replace(generated_keys.master_key, "<REDACTED>")
        for key in generated_keys.virtual_keys.values():
            redacted = redacted.replace(key, "<REDACTED>")
    return redacted


def _redacted_dokploy_ai_provider_metadata(
    provider: DokployAiProvider,
    *,
    generated_keys: LiteLLMGeneratedKeys | None,
) -> dict[str, object]:
    return {
        "api_url": provider.api_url,
        "enabled": provider.is_enabled,
        "key_fingerprint": _redacted_key_fingerprint(provider.api_key),
        "key_status": _dokploy_ai_key_status(provider.api_key, generated_keys=generated_keys),
        "model": provider.model,
        "name": provider.name,
    }


def _dokploy_ai_key_status(
    api_key: str,
    *,
    generated_keys: LiteLLMGeneratedKeys | None,
    connection_result: DokployAiProviderTestConnectionResult | None = None,
    connection_error: str | None = None,
) -> str:
    if generated_keys is None:
        return "cannot_validate_without_generated_keys"
    if api_key == "":
        return "hidden_by_dokploy"
    if api_key == generated_keys.master_key:
        return "uses_litellm_master_key"
    expected_key = generated_keys.virtual_keys.get("dokploy-ai")
    if expected_key is None:
        return "missing_dokploy_ai_virtual_key"
    if api_key == expected_key:
        return "matches_dokploy_ai_virtual_key"
    return "mismatched_virtual_key"


def _redacted_key_fingerprint(value: str) -> str:
    return f"sha256:{sha256(value.encode('utf-8')).hexdigest()[:12]}"


def _dokploy_ai_provider_row_name(alias: str, *, default_alias: str) -> str:
    if alias == default_alias:
        return _DOKPLOY_AI_PROVIDER_NAME
    return f"{_DOKPLOY_AI_PROVIDER_NAME_PREFIX}{alias}"


def _dokploy_ai_alias_from_row_name(name: str, *, default_alias: str) -> str | None:
    if name == _DOKPLOY_AI_PROVIDER_NAME:
        return default_alias
    if name.startswith(_DOKPLOY_AI_PROVIDER_NAME_PREFIX):
        return name.removeprefix(_DOKPLOY_AI_PROVIDER_NAME_PREFIX)
    return None


def _litellm_exposed_aliases(*, litellm_service_name: str, master_key: str) -> tuple[str, ...] | None:
    """Ask the running LiteLLM which model aliases it currently serves.

    Returns ``None`` when the gateway cannot be reached, so the caller can fall
    back to the statically configured set instead of deleting every provider row.
    """

    container_name = _wait_for_container_name(litellm_service_name, attempts=10, delay_seconds=3.0)
    if container_name is None:
        return None
    script = (
        "import json,os,urllib.request;"
        "req=urllib.request.Request("
        "'http://127.0.0.1:4000/v1/models',"
        "{'Authorization':'Bearer '+os.environ['DW_PROBE_KEY']});"
        "print(json.dumps([m['id'] for m in"
        " json.load(urllib.request.urlopen(req, timeout=10))['data']]))"
    )
    try:
        result = subprocess.run(
            [
                "docker",
                "exec",
                "-e",
                f"DW_PROBE_KEY={master_key}",
                container_name,
                "python3",
                "-c",
                script,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        # A stalled docker exec is just another shape of "gateway unreachable".
        return None
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout.strip())
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(payload, list):
        return None
    return tuple(item for item in payload if isinstance(item, str) and item)


def _dokploy_ai_desired_aliases(
    litellm_env: dict[str, str],
    *,
    consumer_allowlists: Mapping[str, tuple[str, ...]],
    litellm_service_name: str,
    master_key: str,
) -> tuple[str, ...]:
    """Every alias the dokploy-ai key can actually invoke, default alias first.

    Dokploy's AI provider table stores exactly one model per row, so full model
    visibility for the built-in picker means one wizard-owned row per alias. The
    seed set is the consumer allowlist the wizard just enforced, widened with the
    runtime-synced aliases LiteLLM currently reports (row staleness between
    passes is the D2 follow-on).
    """

    default_alias = _dokploy_ai_model_alias(litellm_env)
    dokploy_visible = consumer_allowlists.get("dokploy-ai", ())
    visible = {alias for alias in dokploy_visible if alias != MODEL_SYNC_CONSUMER_WILDCARD}
    if MODEL_SYNC_CONSUMER_WILDCARD in dokploy_visible:
        exposed = _litellm_exposed_aliases(
            litellm_service_name=litellm_service_name,
            master_key=master_key,
        )
        if exposed is not None:
            visible |= {
                alias for alias in exposed if alias.startswith(f"{MODEL_SYNC_ALIAS_PREFIX}/")
            }
    return (default_alias, *sorted(visible - {default_alias}))


def _ensure_dokploy_ai_provider(
    client: DokployAiProviderApi,
    *,
    litellm_service_name: str,
    generated_keys: LiteLLMGeneratedKeys | None,
    litellm_env: dict[str, str] | None = None,
    consumer_allowlists: Mapping[str, tuple[str, ...]],
) -> None:
    if generated_keys is None:
        return
    internal_url = f"http://{litellm_service_name}:4000/v1"
    litellm_env = litellm_env or {}
    default_alias = _dokploy_ai_model_alias(litellm_env)
    try:
        api_key = generated_keys.virtual_keys["dokploy-ai"]
    except KeyError as error:
        raise SharedCoreError(
            "LiteLLM generated keys are missing the required 'dokploy-ai' virtual key."
        ) from error
    desired_aliases = _dokploy_ai_desired_aliases(
        litellm_env,
        consumer_allowlists=consumer_allowlists,
        litellm_service_name=litellm_service_name,
        master_key=generated_keys.master_key,
    )
    existing = client.ai_providers_all()
    desired = set(desired_aliases)
    wizard_rows_by_alias: dict[str, list[DokployAiProvider]] = {}
    for provider in existing:
        alias = _dokploy_ai_alias_from_row_name(provider.name, default_alias=default_alias)
        if alias is None:
            continue
        wizard_rows_by_alias.setdefault(alias, []).append(provider)
    for alias in desired_aliases:
        rows = wizard_rows_by_alias.get(alias, [])
        name = _dokploy_ai_provider_row_name(alias, default_alias=default_alias)
        for provider in rows[1:]:
            client.ai_provider_delete(ai_id=provider.ai_id)
        if not rows:
            client.ai_provider_create(
                name=name,
                api_url=internal_url,
                api_key=api_key,
                model=alias,
                is_enabled=True,
            )
            continue
        keeper = rows[0]
        # A blank stored key means Dokploy hid it from getAll; it is not evidence
        # of drift, and the key is always re-sent whenever metadata forces an update.
        if (
            keeper.name != name
            or keeper.api_url != internal_url
            or keeper.model != alias
            or keeper.is_enabled is not True
            or (keeper.api_key != "" and keeper.api_key != api_key)
        ):
            client.ai_provider_update(
                ai_id=keeper.ai_id,
                name=name,
                api_url=internal_url,
                api_key=api_key,
                model=alias,
                is_enabled=True,
            )
    for alias, rows in wizard_rows_by_alias.items():
        if alias in desired:
            continue
        for provider in rows:
            client.ai_provider_delete(ai_id=provider.ai_id)


def _render_compose_file(
    plan: SharedCorePlan,
    mail_relay_config: dict[str, str],
    litellm_env: dict[str, str] | None = None,
    litellm_generated_keys: LiteLLMGeneratedKeys | None = None,
    *,
    litellm_admin_hostname: str | None = None,
    casdoor_env: dict[str, str] | None = None,
    litellm_sso_values: dict[str, str] | None = None,
) -> RenderedCompose:
    litellm_env = litellm_env or {}
    casdoor_env = casdoor_env or {}
    litellm_sso_values = litellm_sso_values or {}
    env_specs: list[DokployEnvSpec] = []
    postgres_block = ""
    volume_block = ""
    config_entries: list[str] = []
    if plan.postgres is not None:
        postgres_volume = f"{plan.postgres.service_name}-data"
        postgres_allocations = [
            allocation.postgres
            for allocation in plan.allocations
            if allocation.postgres is not None
        ]
        if plan.litellm is not None:
            postgres_allocations.append(plan.litellm.postgres)
        if plan.casdoor is not None:
            postgres_allocations.append(plan.casdoor.postgres)
        postgres_config_mount_block = ""
        postgres_password_env = "POSTGRES_PASSWORD"
        env_specs.append(
            _shared_core_env_spec(
                name=postgres_password_env,
                value=_shared_core_generated_secret(f"{plan.postgres.service_name}-root-password"),
                owner="shared-core-postgres",
                target_services=(plan.postgres.service_name,),
                source="generated-shared-core",
            )
        )
        for allocation in postgres_allocations:
            allocation_password_env = _compose_env_var_name(allocation.password_secret_ref)
            targets = [plan.postgres.service_name]
            if plan.litellm is not None and allocation == plan.litellm.postgres:
                targets.append(plan.litellm.service_name)
            if plan.casdoor is not None and allocation == plan.casdoor.postgres:
                targets.append(plan.casdoor.service_name)
            env_specs.append(
                _shared_core_env_spec(
                    name=allocation_password_env,
                    value=_postgres_password_for_allocation(allocation),
                    owner="shared-core-postgres",
                    target_services=tuple(targets),
                    source=allocation.password_secret_ref,
                )
            )
        postgres_init_script = _render_postgres_init_script(tuple(postgres_allocations))
        if postgres_init_script:
            postgres_init_config_name = f"{plan.postgres.service_name}-init"
            postgres_config_mount_block = (
                "    configs:\n"
                f"      - source: {postgres_init_config_name}\n"
                "        target: /docker-entrypoint-initdb.d/01-init.sh\n"
            )
            config_entries.append(
                f"  {postgres_init_config_name}:\n"
                "    content: |\n"
                f"{_indent_block(postgres_init_script, 6)}"
            )
        postgres_block = (
            f"  {plan.postgres.service_name}:\n"
            f"    image: {active_pinned_ref('pgvector', 'pgvector/pgvector', 'pg16')}\n"
            "    restart: unless-stopped\n"
            "    command: [\"postgres\"]\n"
            "    environment:\n"
            '      POSTGRES_DB: "postgres"\n'
            '      POSTGRES_USER: "postgres"\n'
            f"      POSTGRES_PASSWORD: \"{_required_placeholder(postgres_password_env)}\"\n"
            f"{_render_postgres_allocation_env_lines(tuple(postgres_allocations))}"
            f"    volumes:\n      - {postgres_volume}:/var/lib/postgresql/data\n"
            f"{postgres_config_mount_block}"
            "    networks:\n      - shared\n"
        )
        volume_block += f"  {postgres_volume}:\n"
    redis_block = ""
    if plan.redis is not None:
        redis_volume = f"{plan.redis.service_name}-data"
        redis_password_env = "REDIS_PASSWORD"
        env_specs.append(
            _shared_core_env_spec(
                name=redis_password_env,
                value=_shared_core_generated_secret(f"{plan.redis.service_name}-password"),
                owner="shared-core-redis",
                target_services=(plan.redis.service_name,),
                source="generated-shared-core",
            )
        )
        redis_block = (
            f"  {plan.redis.service_name}:\n"
            f"    image: {active_pinned_ref('redis', 'redis', '7-alpine')}\n"
            "    restart: unless-stopped\n"
            "    command: redis-server --appendonly yes "
            f"--requirepass \"{_required_placeholder(redis_password_env)}\"\n"
            "    environment:\n"
            f"      REDIS_PASSWORD: \"{_required_placeholder(redis_password_env)}\"\n"
            f"    volumes:\n      - {redis_volume}:/data\n"
            "    networks:\n      - shared\n"
        )
        volume_block += f"  {redis_volume}:\n"
    mail_block = ""
    if plan.mail_relay is not None:
        mail_volume = f"{plan.mail_relay.service_name}-spool"
        sender_domain = plan.mail_relay.from_address.split("@", 1)[1]
        mail_sender_domains_env = "SHARED_MAIL_RELAY_ALLOWED_SENDER_DOMAINS"
        mail_hostname_env = "SHARED_MAIL_RELAY_HOSTNAME"
        env_specs.extend(
            (
                _shared_core_env_spec(
                    name=mail_sender_domains_env,
                    value=sender_domain,
                    owner="shared-core-mail-relay",
                    target_services=(plan.mail_relay.service_name,),
                    sensitive=False,
                    source="shared-core-plan",
                ),
                _shared_core_env_spec(
                    name=mail_hostname_env,
                    value=plan.mail_relay.mail_hostname,
                    owner="shared-core-mail-relay",
                    target_services=(plan.mail_relay.service_name,),
                    sensitive=False,
                    source="shared-core-plan",
                ),
            )
        )
        mail_block = (
            f"  {plan.mail_relay.service_name}:\n"
            f"    image: {active_pinned_ref('postfix', DEFAULT_POSTFIX_IMAGE, DEFAULT_POSTFIX_IMAGE_TAG)}\n"
            "    restart: unless-stopped\n"
            "    user: '0:0'\n"
            "    environment:\n"
            f"      ALLOWED_SENDER_DOMAINS: \"{_required_placeholder(mail_sender_domains_env)}\"\n"
            f"      POSTFIX_myhostname: \"{_required_placeholder(mail_hostname_env)}\"\n"
            "      POSTFIX_mynetworks: 0.0.0.0/0\n"
            f"    volumes:\n      - {mail_volume}:/var/spool/postfix\n"
            "    expose:\n"
            f"      - '{plan.mail_relay.smtp_port}'\n"
            "    networks:\n"
            "      - shared\n"
        )
        volume_block += f"  {mail_volume}:\n"
    litellm_block = ""
    if plan.litellm is not None:
        litellm_image = (
            litellm_env.get("LITELLM_IMAGE", DEFAULT_LITELLM_IMAGE).strip()
            or DEFAULT_LITELLM_IMAGE
        )
        litellm_tag = (
            litellm_env.get("LITELLM_IMAGE_TAG", DEFAULT_LITELLM_IMAGE_TAG).strip()
            or DEFAULT_LITELLM_IMAGE_TAG
        )
        upstream_creds = _build_litellm_upstream_creds(litellm_env)
        # The generic-OIDC values are rendered into the compose as the
        # sso_lines block below — NOT part of litellm_env — so the renderer
        # only sees the door when the SSO map is merged into its env view;
        # without the merge the rung-K `litellm_jwtauth` gate could never
        # fire (the block keys off GENERIC_CLIENT_ID's presence).
        litellm_config_payload = build_litellm_config(
            {**litellm_env, **litellm_sso_values}, upstream_creds
        )
        _use_litellm_env_refs(litellm_config_payload, litellm_env)
        _configure_local_litellm_chat_template_compatibility(litellm_config_payload)
        litellm_config = render_litellm_config_yaml(litellm_config_payload)
        postgres_service_name = (
            plan.postgres.service_name if plan.postgres is not None else "shared-postgres"
        )
        postgres_password_env = _compose_env_var_name(plan.litellm.postgres.password_secret_ref)
        config_name = _config_name_with_hash(
            f"{plan.litellm.service_name}-config", litellm_config
        )
        provider_env_lines = _render_litellm_upstream_env_lines(
            litellm_env=litellm_env, upstream_creds=upstream_creds
        )
        sync_enabled = model_sync_enabled(litellm_env, upstream_creds)
        sync_service = (
            model_sync_service_name(plan.litellm.service_name) if sync_enabled else ""
        )
        env_specs.extend(
            _litellm_env_specs(
                litellm_env=litellm_env,
                upstream_creds=upstream_creds,
                service_name=plan.litellm.service_name,
                generated_keys=litellm_generated_keys,
                extra_target_services=(sync_service,) if sync_enabled else (),
            )
        )
        master_key_lines = (
            f'      LITELLM_MASTER_KEY: "{_required_placeholder("LITELLM_MASTER_KEY")}"\n'
            f'      MASTER_KEY: "{_required_placeholder("LITELLM_MASTER_KEY")}"\n'
        )
        salt_key_lines = (
            f'      LITELLM_SALT_KEY: "{_required_placeholder("LITELLM_SALT_KEY")}"\n'
            f'      SALT_KEY: "{_required_placeholder("LITELLM_SALT_KEY")}"\n'
        )
        # Root serves Swagger, which is what an operator who just types the hostname
        # lands on; the admin UI is the surface they wanted. Keep the docs reachable at
        # their own path instead of losing them to the redirect.
        ui_redirect_lines = '      ROOT_REDIRECT_URL: "/ui"\n      DOCS_URL: "/docs"\n'
        ui_credential_lines = (
            ""
            if _litellm_ui_credentials(litellm_env) is None
            else (
                f'      UI_USERNAME: "{_required_placeholder("LITELLM_UI_USERNAME")}"\n'
                f'      UI_PASSWORD: "{_required_placeholder("LITELLM_UI_PASSWORD")}"\n'
            )
        )
        from dokploy_wizard.casdoor.clients import LITELLM_SSO_ENV_ORDER

        # ADR 0020 directive: the Casdoor SSO block for the admin UI, fixed
        # order so a re-render is byte-stable for the noop guard. The secret
        # rides inline exactly like the coder compose's CODER_OIDC_CLIENT_-
        # SECRET (same Dokploy-UI trust class). UI_USERNAME lines above stay
        # regardless: break-glass basic auth behind the hidden form (the
        # /v2/login endpoint lives on — ADR 0021's caveat, re-measured true
        # at v1.83.14-stable).
        sso_lines = "".join(
            f'      {key}: "{litellm_sso_values[key]}"\n'
            for key in LITELLM_SSO_ENV_ORDER
            if key in litellm_sso_values
        )
        service_name = plan.litellm.service_name
        # Dokploy's Traefik serves 404 for any hostname it has no rule for, and a 404 at
        # the proxy is indistinguishable from a dead service to anyone outside the box.
        # The DNS record and the Cloudflare Access application mean nothing until a router
        # exists, so the admin hostname gets one, on the same entrypoint, TLS posture, and
        # forwarded-header middleware the other hostnames on this box use.
        admin_route_lines = (
            ""
            if litellm_admin_hostname is None
            else (
                "    labels:\n"
                '      traefik.enable: "true"\n'
                f'      traefik.http.routers.{service_name}.entrypoints: "websecure"\n'
                f'      traefik.http.routers.{service_name}.rule: "Host(`{litellm_admin_hostname}`)"\n'
                f'      traefik.http.routers.{service_name}.tls: "true"\n'
                f'      traefik.http.routers.{service_name}.tls.certresolver: letsencrypt\n'
                f'      traefik.http.routers.{service_name}.middlewares: "{service_name}-forwarded-https"\n'
                f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Proto: "https"\n'
                f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Port: "443"\n'
                f'      traefik.http.services.{service_name}.loadbalancer.server.port: "4000"\n'
            )
        )
        litellm_block = (
            f"  {plan.litellm.service_name}:\n"
            f"    image: {active_pinned_ref('litellm', litellm_image, litellm_tag)}\n"
            "    restart: unless-stopped\n"
            "    command: [\"--config\", \"/app/config.yaml\", \"--port\", \"4000\"]\n"
            "    environment:\n"
            f'      DATABASE_URL: "postgresql://{plan.litellm.postgres.user_name}:{_required_placeholder(postgres_password_env)}@{postgres_service_name}:5432/{plan.litellm.postgres.database_name}"\n'
            '      ENFORCE_PRISMA_MIGRATION_CHECK: "true"\n'
            f"{provider_env_lines}"
            f"{master_key_lines}"
            f"{salt_key_lines}"
            f"{ui_redirect_lines}"
            f"{ui_credential_lines}"
            f"{sso_lines}"
            f"{admin_route_lines}"
            "    configs:\n"
            f"      - source: {config_name}\n"
            "        target: /app/config.yaml\n"
            "    ports:\n"
            '      - "127.0.0.1:4000:4000"\n'
            "    healthcheck:\n"
            '      test: ["CMD-SHELL", "python -c \'import urllib.request; urllib.request.urlopen(\\\"http://127.0.0.1:4000/health/liveliness\\\", timeout=5)\'"]\n'
            "      interval: 30s\n"
            "      timeout: 5s\n"
            "      retries: 5\n"
            "      start_period: 15s\n"
            "    networks:\n"
            "      shared:\n"
            "        aliases:\n"
            f"          - {plan.litellm.service_name}\n"
            "      dokploy-network:\n"
            "        aliases:\n"
            f"          - {plan.litellm.service_name}\n"
        )
        config_entries.append(
            f"  {config_name}:\n"
            "    content: |\n"
            f"{_indent_block(litellm_config, 6)}"
        )
        if sync_enabled:
            sync_script = model_sync_script_text()
            sync_sources = render_model_sync_sources_document(litellm_env, upstream_creds)
            sync_script_config = _config_name_with_hash(f"{sync_service}-script", sync_script)
            sync_sources_config = _config_name_with_hash(f"{sync_service}-sources", sync_sources)
            sync_volume = f"{sync_service}-state"
            litellm_block += (
                f"  {sync_service}:\n"
                "    image: python:3.12-alpine3.20\n"
                "    restart: unless-stopped\n"
                '    entrypoint: ["python3", "/app/model_sync.py"]\n'
                "    environment:\n"
                f'      LITELLM_GATEWAY_URL: "http://{plan.litellm.service_name}:4000"\n'
                f'      LITELLM_MASTER_KEY: "{_required_placeholder("LITELLM_MASTER_KEY")}"\n'
                f"{provider_env_lines}"
                f'      MODEL_SYNC_INTERVAL_MINUTES: "{model_sync_interval_minutes(litellm_env)}"\n'
                "    configs:\n"
                f"      - source: {sync_script_config}\n"
                "        target: /app/model_sync.py\n"
                f"      - source: {sync_sources_config}\n"
                "        target: /app/sources.json\n"
                "    depends_on:\n"
                f"      {plan.litellm.service_name}:\n"
                "        condition: service_healthy\n"
                "    volumes:\n"
                f"      - {sync_volume}:/state\n"
                "    healthcheck:\n"
                '      test: ["CMD", "python3", "/app/model_sync.py", "--healthcheck"]\n'
                "      interval: 300s\n"
                "      timeout: 10s\n"
                "      retries: 3\n"
                "      start_period: 120s\n"
                "    networks:\n"
                "      shared:\n"
                "        aliases:\n"
                f"          - {sync_service}\n"
                "      dokploy-network:\n"
                "        aliases:\n"
                f"          - {sync_service}\n"
            )
            volume_block += f"  {sync_volume}:\n"
            config_entries.extend(
                (
                    f"  {sync_script_config}:\n"
                    "    content: |\n"
                    f"{_indent_block(sync_script, 6)}",
                    f"  {sync_sources_config}:\n"
                    "    content: |\n"
                    f"{_indent_block(sync_sources, 6)}",
                )
            )
    casdoor_block = ""
    if plan.casdoor is not None:
        casdoor_image = (
            casdoor_env.get("CASDOOR_IMAGE", DEFAULT_CASDOOR_IMAGE).strip()
            or DEFAULT_CASDOOR_IMAGE
        )
        casdoor_tag = (
            casdoor_env.get("CASDOOR_IMAGE_TAG", DEFAULT_CASDOOR_IMAGE_TAG).strip()
            or DEFAULT_CASDOOR_IMAGE_TAG
        )
        casdoor_service = plan.casdoor.service_name
        casdoor_password_env = _compose_env_var_name(plan.casdoor.postgres.password_secret_ref)
        casdoor_admin_env = "CASDOOR_INIT_ADMIN_PASSWORD"
        casdoor_volume = f"{casdoor_service}-data"
        env_specs.append(
            _shared_core_env_spec(
                name=casdoor_admin_env,
                value=_shared_core_generated_secret(f"{casdoor_service}-admin-password"),
                owner="shared-core-casdoor",
                target_services=(casdoor_service,),
                source="generated-shared-core",
            )
        )
        # The first boot seeds built-in/admin with this password and the
        # welcome page is skipped (initAdminPassword is Casdoor's documented
        # switch for both). Deterministic like the Postgres root secret, so a
        # rebuilt box re-presents the same credential instead of a new random
        # one; the ADR-0020 seed lane (rung E) rotates it to the stack admin.
        # The DSN is Casdoor's documented minimal postgres trio: driverName +
        # dataSourceName + dbName (the dbname parameter must be duplicated in
        # dbName). beego's production spelling is "pro", and the camelCase env
        # names are literal here — Casdoor reads them by exact name, and the
        # image's own HEALTHCHECK proves the lowercase `httpport` convention.
        casdoor_pg_host = (
            plan.postgres.service_name if plan.postgres is not None else "shared-postgres"
        )
        casdoor_dsn = (
            f"host={casdoor_pg_host}"
            f" port=5432"
            f" user={plan.casdoor.postgres.user_name}"
            f" password={_required_placeholder(casdoor_password_env)}"
            f" dbname={plan.casdoor.postgres.database_name}"
            " sslmode=disable"
        )
        casdoor_route_lines = (
            "    labels:\n"
            '      traefik.enable: "true"\n'
            f'      traefik.http.routers.{casdoor_service}.entrypoints: "websecure"\n'
            f'      traefik.http.routers.{casdoor_service}.rule: "Host(`{plan.casdoor.hostname}`)"\n'
            f'      traefik.http.routers.{casdoor_service}.tls: "true"\n'
            f'      traefik.http.routers.{casdoor_service}.tls.certresolver: letsencrypt\n'
            f'      traefik.http.routers.{casdoor_service}.middlewares: "{casdoor_service}-forwarded-https"\n'
            f'      traefik.http.middlewares.{casdoor_service}-forwarded-https.headers.customrequestheaders.X-Forwarded-Proto: "https"\n'
            f'      traefik.http.middlewares.{casdoor_service}-forwarded-https.headers.customrequestheaders.X-Forwarded-Port: "443"\n'
            f'      traefik.http.services.{casdoor_service}.loadbalancer.server.port: "{_CASDOOR_HTTP_PORT}"\n'
        )
        depends_on_block = (
            "    depends_on:\n"
            f"      {plan.postgres.service_name}:\n"
            "        condition: service_started\n"
            if plan.postgres is not None
            else ""
        )
        casdoor_block = (
            f"  {casdoor_service}:\n"
            f"    image: {active_pinned_ref('casdoor', casdoor_image, casdoor_tag)}\n"
            "    restart: unless-stopped\n"
            f"{depends_on_block}"
            "    environment:\n"
            '      RUNNING_IN_DOCKER: "true"\n'
            '      driverName: "postgres"\n'
            f'      dbName: "{plan.casdoor.postgres.database_name}"\n'
            f'      httpport: "{_CASDOOR_HTTP_PORT}"\n'
            f'      runmode: "{_CASDOOR_RUNMODE}"\n'
            f'      origin: "https://{plan.casdoor.hostname}"\n'
            f'      dataSourceName: "{casdoor_dsn}"\n'
            f'      initAdminPassword: "{_required_placeholder(casdoor_admin_env)}"\n'
            f"{casdoor_route_lines}"
            "    ports:\n"
            f'      - "127.0.0.1:{_CASDOOR_HTTP_PORT}:{_CASDOOR_HTTP_PORT}"\n'
            # The standard image runs with WORKDIR /, so Casdoor's local file
            # provider and any runtime artifacts land under /files; a named
            # volume keeps them across recreate (the ADR's cert-persistence
            # assertion: losing the volume would silently mint a new keypair).
            "    volumes:\n"
            f"      - {casdoor_volume}:/files\n"
            "    networks:\n"
            "      shared:\n"
            "        aliases:\n"
            f"          - {casdoor_service}\n"
            "      dokploy-network:\n"
            "        aliases:\n"
            f"          - {casdoor_service}\n"
        )
        volume_block += f"  {casdoor_volume}:\n"
    config_block = f"configs:\n{''.join(config_entries)}" if config_entries else ""
    compose_file = (
        "services:\n"
        f"{postgres_block}"
        f"{redis_block}"
        f"{mail_block}"
        f"{litellm_block}"
        f"{casdoor_block}"
        "networks:\n"
        "  shared:\n"
        f"    name: {plan.network_name}\n"
        "  dokploy-network:\n"
        "    external: true\n"
        "volumes:\n"
        f"{volume_block or '  {}\n'}"
        f"{config_block}"
    )
    return RenderedCompose(compose_file=compose_file, env_specs=tuple(env_specs))


def _shared_core_env_spec(
    *,
    name: str,
    value: str,
    owner: str,
    target_services: tuple[str, ...],
    source: str,
    sensitive: bool = True,
    required: bool = True,
) -> DokployEnvSpec:
    return DokployEnvSpec(
        variable=DokployEnvVar(
            name=name,
            value=value,
            sensitive=sensitive,
            source=source,
        ),
        owner=owner,
        target_services=target_services,
        placeholder=_required_placeholder(name) if required else None,
        required=required,
    )


def _required_placeholder(name: str) -> str:
    return f"${{{name}:?{name} is required}}"


def _shared_core_generated_secret(secret_ref: str) -> str:
    return "dw-" + sha256(secret_ref.encode("utf-8")).hexdigest()[:32]


def _render_postgres_allocation_env_lines(
    allocations: tuple[SharedPostgresAllocation, ...],
) -> str:
    return "".join(
        f"      {_compose_env_var_name(allocation.password_secret_ref)}: "
        f'"{_required_placeholder(_compose_env_var_name(allocation.password_secret_ref))}"\n'
        for allocation in allocations
    )


def _build_litellm_upstream_creds(litellm_env: dict[str, str]) -> dict[str, str]:
    upstream_creds: dict[str, str] = {}
    if _first_configured_env_name(
        litellm_env, *_litellm_secret_ref_candidates("LITELLM_OPENCODE_GO_API_KEY")
    ) is not None:
        upstream_creds["opencode_go_api_key_env"] = "LITELLM_OPENCODE_GO_API_KEY"
    if _first_configured_env_name(
        litellm_env, *_litellm_secret_ref_candidates("LITELLM_OPENROUTER_API_KEY")
    ) is not None:
        upstream_creds["openrouter_api_key_env"] = "LITELLM_OPENROUTER_API_KEY"
    nvidia_env_name = _first_configured_env_name(
        litellm_env,
        "LITELLM_NVIDIA_API_KEY",
        "NVIDIA_API_KEY",
    )
    if nvidia_env_name is not None:
        upstream_creds["nvidia_api_key_env"] = nvidia_env_name
    # The local endpoint's key rides the same rails as the provider keys: one env
    # line on the gateway and on the autosync sidecar (which lists /v1/models and
    # registers deployments with that key). Absence just means the endpoint answers
    # keyless, and the local sync source carries no api_key_env.
    if _first_configured_env_name(litellm_env, "LITELLM_LOCAL_API_KEY") is not None:
        upstream_creds["local_api_key_env"] = "LITELLM_LOCAL_API_KEY"
    return upstream_creds


def _first_configured_env_name(litellm_env: dict[str, str], *candidates: str) -> str | None:
    for candidate in candidates:
        value = litellm_env.get(candidate)
        if value is not None and value.strip() != "":
            return candidate
    return None


def _config_name_with_hash(base_name: str, content: str) -> str:
    return f"{base_name}-{sha256(content.encode('utf-8')).hexdigest()[:12]}"


def _render_litellm_upstream_env_lines(
    *, litellm_env: dict[str, str], upstream_creds: dict[str, str]
) -> str:
    lines: list[str] = []
    rendered_names: set[str] = set()
    for env_name in upstream_creds.values():
        if env_name in rendered_names:
            continue
        if _resolve_litellm_secret_ref_value(litellm_env, env_name) is None:
            continue
        lines.append(f'      {env_name}: "{_required_placeholder(env_name)}"\n')
        rendered_names.add(env_name)
    return "".join(lines)


def _litellm_env_specs(
    *,
    litellm_env: dict[str, str],
    upstream_creds: dict[str, str],
    service_name: str,
    generated_keys: LiteLLMGeneratedKeys | None,
    extra_target_services: tuple[str, ...] = (),
) -> tuple[DokployEnvSpec, ...]:
    specs: list[DokployEnvSpec] = []
    for env_name in dict.fromkeys(upstream_creds.values()):
        value = _resolve_litellm_secret_ref_value(litellm_env, env_name)
        if value is None:
            continue
        specs.append(
            _shared_core_env_spec(
                name=env_name,
                value=value,
                owner="shared-core-litellm",
                target_services=(service_name, *extra_target_services),
                source=_litellm_secret_ref_source(litellm_env, env_name) or "operator-input",
            )
        )
    specs.extend(
        (
            _shared_core_env_spec(
                name="LITELLM_MASTER_KEY",
                value=_litellm_master_key_value(litellm_env, generated_keys),
                owner="shared-core-litellm",
                target_services=(service_name, *extra_target_services),
                source="generated-litellm" if generated_keys is not None else "operator-input",
            ),
            _shared_core_env_spec(
                name="LITELLM_SALT_KEY",
                value=_litellm_salt_key_value(litellm_env, generated_keys),
                owner="shared-core-litellm",
                target_services=(service_name,),
                source="generated-litellm" if generated_keys is not None else "operator-input",
            ),
        )
    )
    ui_credentials = _litellm_ui_credentials(litellm_env)
    if ui_credentials is not None:
        ui_username, ui_password = ui_credentials
        specs.extend(
            (
                _shared_core_env_spec(
                    name="LITELLM_UI_USERNAME",
                    value=ui_username,
                    owner="shared-core-litellm",
                    target_services=(service_name,),
                    source="operator-input",
                    sensitive=False,
                ),
                _shared_core_env_spec(
                    name="LITELLM_UI_PASSWORD",
                    value=ui_password,
                    owner="shared-core-litellm",
                    target_services=(service_name,),
                    source="operator-input",
                ),
            )
        )
    if generated_keys is not None:
        for consumer, virtual_key in sorted(generated_keys.virtual_keys.items()):
            specs.append(
                _shared_core_env_spec(
                    name=f"LITELLM_VIRTUAL_KEY_{_compose_env_var_name(consumer)}",
                    value=virtual_key,
                    owner="shared-core-litellm",
                    target_services=(service_name,),
                    source="generated-litellm",
                    required=False,
                )
            )
    return tuple(specs)


def _litellm_master_key_value(
    litellm_env: dict[str, str], generated_keys: LiteLLMGeneratedKeys | None
) -> str:
    if generated_keys is not None:
        return generated_keys.master_key
    return _optional_value(litellm_env, "LITELLM_MASTER_KEY") or _shared_core_generated_secret(
        "litellm-master-key"
    )


def _litellm_salt_key_value(
    litellm_env: dict[str, str], generated_keys: LiteLLMGeneratedKeys | None
) -> str:
    if generated_keys is not None:
        return generated_keys.salt_key
    return _optional_value(litellm_env, "LITELLM_SALT_KEY") or _shared_core_generated_secret(
        "litellm-salt-key"
    )


def _litellm_ui_credentials(litellm_env: dict[str, str]) -> tuple[str, str] | None:
    """Credentials for LiteLLM's own admin UI, which are the stack admin credentials.

    Every other app on this box is reached with the Dokploy admin email and password,
    and LiteLLM would otherwise ask for its master key as the UI password: one more
    secret per box to remember for no benefit. Returns None when either is absent so
    the compose block does not reference env placeholders nothing will fill.
    """
    username = _optional_value(litellm_env, "DOKPLOY_ADMIN_EMAIL")
    password = _optional_value(litellm_env, "DOKPLOY_ADMIN_PASSWORD")
    if username is None or password is None:
        return None
    return username, password


def _litellm_secret_ref_candidates(env_name: str) -> tuple[str, ...]:
    if env_name == "LITELLM_OPENCODE_GO_API_KEY":
        return ("LITELLM_OPENCODE_GO_API_KEY", "OPENCODE_GO_API_KEY")
    if env_name == "LITELLM_OPENROUTER_API_KEY":
        return (
            "LITELLM_OPENROUTER_API_KEY",
            "AI_DEFAULT_API_KEY",
            "OPENROUTER_API_KEY",
        )
    return (env_name,)


def _resolve_litellm_secret_ref_value(
    litellm_env: dict[str, str], env_name: str
) -> str | None:
    source_env_name = _litellm_secret_ref_source(litellm_env, env_name)
    if source_env_name is None:
        return None
    value = litellm_env.get(source_env_name)
    if value is None or value.strip() == "":
        return None
    return value


def _litellm_secret_ref_source(litellm_env: dict[str, str], env_name: str) -> str | None:
    return _first_configured_env_name(litellm_env, *_litellm_secret_ref_candidates(env_name))


def _use_litellm_env_refs(config: dict[str, object], litellm_env: dict[str, str]) -> None:
    model_list = config.get("model_list")
    if not isinstance(model_list, list):
        return
    for entry in model_list:
        if not isinstance(entry, dict):
            continue
        litellm_params = entry.get("litellm_params")
        if not isinstance(litellm_params, dict):
            continue
        if _optional_value(litellm_env, "LITELLM_LOCAL_API_KEY") is not None:
            api_base = litellm_params.get("api_base")
            api_key = litellm_params.get("api_key")
            if api_base == _optional_value(litellm_env, "LITELLM_LOCAL_BASE_URL") and isinstance(
                api_key, str
            ):
                litellm_params["api_key"] = "os.environ/LITELLM_LOCAL_API_KEY"
        api_key_ref = litellm_params.get("api_key")
        if not isinstance(api_key_ref, str) or not api_key_ref.startswith("os.environ/"):
            continue
        env_name = api_key_ref.removeprefix("os.environ/")
        if env_name in {"OPENCODE_GO_API_KEY", "OPENROUTER_API_KEY"}:
            litellm_params["api_key"] = f"os.environ/LITELLM_{env_name}"


def _configure_local_litellm_chat_template_compatibility(config: dict[str, object]) -> None:
    model_list = config.get("model_list")
    if not isinstance(model_list, list):
        return
    for entry in model_list:
        if not isinstance(entry, dict):
            continue
        model_name = entry.get("model_name")
        if not isinstance(model_name, str) or not _is_local_alias(model_name):
            continue
        litellm_params = entry.get("litellm_params")
        if not isinstance(litellm_params, dict):
            continue
        # vLLM-hosted local chat templates can reject system-role messages unless the
        # only system message is first. LiteLLM maps system content into user content
        # when this flag is false, which keeps local-model chat histories compatible.
        litellm_params.setdefault("supports_system_message", False)


def _litellm_key_model_allowlists(
    allowlists: dict[str, tuple[str, ...]], *, litellm_env: dict[str, str]
) -> dict[str, tuple[str, ...]]:
    if not allowlists or not model_sync_enabled(
        litellm_env, _build_litellm_upstream_creds(litellm_env)
    ):
        return allowlists
    keyed: dict[str, tuple[str, ...]] = {}
    for consumer, models in allowlists.items():
        normalized = tuple(models)
        if normalized and "*" not in normalized and MODEL_SYNC_CONSUMER_WILDCARD not in normalized:
            normalized = (*normalized, MODEL_SYNC_CONSUMER_WILDCARD)
        keyed[consumer] = normalized
    return keyed


def build_litellm_consumer_model_allowlists(
    *,
    flat_env: dict[str, str],
    plan: SharedCorePlan,
    include_default_chat_alias: bool = False,
) -> dict[str, tuple[str, ...]]:
    if plan.litellm is None:
        return {}
    config = build_litellm_config(flat_env, _build_litellm_upstream_creds(flat_env))
    projection_catalog = _build_litellm_consumer_projection_catalog(
        config=config,
        plan=plan,
    )
    # The default-chat alias is chosen by the sidecar at runtime, so it cannot come
    # from the projection catalog; consumer keys are explicit lists, so a name missing
    # here is a name no consumer can use until the sidecar's first cycle merges it in.
    # Only the key path asks for it: the same builder also feeds pack fallback chains,
    # and an alias nobody configured belongs at the end of a runtime failover list.
    default_chat_alias = (
        model_sync_default_chat_alias(flat_env, _build_litellm_upstream_creds(flat_env))
        if include_default_chat_alias
        else None
    )
    allowlists: dict[str, tuple[str, ...]] = {}
    for consumer in _litellm_consumers():
        if consumer == LITELLM_WORKSPACE_ISSUER_CONSUMER:
            # The issuer mints child keys for whatever the gateway can serve
            # today and tomorrow; pinning it to a snapshot of names would make
            # every synced model require a wizard rerun before a workspace can
            # ask for it.
            allowlists[consumer] = ("*",)
            continue
        aliases = projection_catalog.fallback_alias_order_for(consumer)
        if default_chat_alias is not None and default_chat_alias not in aliases:
            aliases = (*aliases, default_chat_alias)
        allowlists[consumer] = aliases
    return allowlists


def _build_litellm_consumer_projection_catalog(
    *,
    config: Mapping[str, object],
    plan: SharedCorePlan,
) -> ModelCatalog:
    litellm_plan = plan.litellm
    if litellm_plan is None:
        raise ValueError("LiteLLM consumer projection catalog requires an active LiteLLM plan.")
    base_catalog = _build_catalog_from_litellm_config(config)
    configured_aliases = _configured_litellm_aliases(config)
    default_aliases = tuple(
        alias
        for alias in _resolve_litellm_default_aliases(
            aliases=(*base_catalog.default_alias_order, *litellm_plan.default_model_alias_order),
            catalog=base_catalog,
        )
        if alias in configured_aliases and _is_shared_default_alias(alias)
    )
    shared_aliases = tuple(
        dict.fromkeys(
            [
                *default_aliases,
                *(
                    entry.alias
                    for entry in base_catalog.entries
                    if entry.alias in configured_aliases
                    and entry.provider_slug in {"opencode-go", "openrouter"}
                ),
            ]
        )
    )
    visible_aliases_by_consumer = {
        consumer: shared_aliases for consumer in _litellm_consumers()
    }
    return _project_catalog(base_catalog, visible_aliases_by_consumer)


def _configured_litellm_aliases(config: Mapping[str, object]) -> set[str]:
    model_entries = config.get("model_list")
    if not isinstance(model_entries, list):
        return set()
    aliases: set[str] = set()
    for entry in model_entries:
        if not isinstance(entry, dict):
            continue
        alias = entry.get("model_name")
        if isinstance(alias, str) and alias.strip():
            aliases.add(alias)
    return aliases


def _is_shared_default_alias(alias: str) -> bool:
    provider_slug, _, _ = alias.partition("/")
    local_provider, _, _ = DEFAULT_LOCAL_CANONICAL_ALIAS.partition("/")
    return provider_slug in {local_provider, "opencode-go", "openrouter"} or "." in provider_slug


def _build_catalog_from_litellm_config(config: Mapping[str, object]) -> ModelCatalog:
    model_entries = config.get("model_list")
    if not isinstance(model_entries, list):
        raise ValueError("LiteLLM config model_list must be a list.")
    local_alias = DEFAULT_LOCAL_CANONICAL_ALIAS
    local_upstream_target = DEFAULT_LOCAL_UPSTREAM_TARGET
    openrouter_model_ids: list[str] = []
    opencode_go_model_ids: list[str] = []
    passthrough_alias_targets: dict[str, str] = {}
    cost_metadata_by_alias: dict[str, ModelCostMetadata] = {}
    default_alias_order: list[str] = []

    for entry in model_entries:
        if not isinstance(entry, dict):
            continue
        alias = entry.get("model_name")
        litellm_params = entry.get("litellm_params")
        if not isinstance(alias, str) or not isinstance(litellm_params, dict):
            continue
        upstream_target = litellm_params.get("model")
        if not isinstance(upstream_target, str):
            continue
        if _is_local_alias(alias):
            local_alias = alias
            local_upstream_target = upstream_target
        elif alias.startswith("openrouter/"):
            openrouter_model_ids.append(alias.removeprefix("openrouter/"))
        elif alias.startswith("opencode-go/"):
            opencode_go_model_ids.append(alias.removeprefix("opencode-go/"))
        else:
            passthrough_alias_targets[alias] = upstream_target

        default_alias_order.append(alias)

        model_info = entry.get("model_info")
        if isinstance(model_info, dict):
            input_cost = model_info.get("input_cost_per_token")
            output_cost = model_info.get("output_cost_per_token")
            if isinstance(input_cost, (int, float)) or isinstance(output_cost, (int, float)):
                cost_metadata_by_alias[alias] = ModelCostMetadata(
                    input_cost_per_token=float(input_cost)
                    if isinstance(input_cost, (int, float))
                    else None,
                    output_cost_per_token=float(output_cost)
                    if isinstance(output_cost, (int, float))
                    else None,
                )

    return build_model_catalog(
        local_alias=local_alias,
        local_upstream_target=local_upstream_target,
        openrouter_model_ids=tuple(openrouter_model_ids),
        opencode_go_model_ids=tuple(opencode_go_model_ids),
        nvidia_alias_targets=passthrough_alias_targets,
        default_alias_order=tuple(default_alias_order),
        cost_metadata_by_alias=cost_metadata_by_alias,
    )


def _is_local_alias(alias: str) -> bool:
    provider_slug, _, _ = alias.partition("/")
    default_local_provider, _, _ = DEFAULT_LOCAL_CANONICAL_ALIAS.partition("/")
    return provider_slug == default_local_provider or "." in provider_slug


def _project_catalog(
    base_catalog: ModelCatalog,
    visible_aliases_by_consumer: Mapping[str, tuple[str, ...]],
) -> ModelCatalog:
    passthrough_alias_targets: dict[str, str] = {}
    openrouter_model_ids: list[str] = []
    opencode_go_model_ids: list[str] = []
    cost_metadata_by_alias: dict[str, ModelCostMetadata] = {}
    local_entry = next((entry for entry in base_catalog.entries if _is_local_alias(entry.alias)), None)
    if local_entry is None:
        local_entry = base_catalog.entry_for(DEFAULT_LOCAL_CANONICAL_ALIAS)

    for entry in base_catalog.entries:
        if entry.alias == local_entry.alias:
            continue
        if entry.provider_slug == "openrouter":
            openrouter_model_ids.append(entry.model_id)
        elif entry.provider_slug == "opencode-go":
            opencode_go_model_ids.append(entry.model_id)
        else:
            passthrough_alias_targets[entry.alias] = entry.upstream_target
        if entry.input_cost_per_token is not None or entry.output_cost_per_token is not None:
            cost_metadata_by_alias[entry.alias] = ModelCostMetadata(
                input_cost_per_token=entry.input_cost_per_token,
                output_cost_per_token=entry.output_cost_per_token,
            )

    return build_model_catalog(
        local_alias=local_entry.alias,
        local_upstream_target=local_entry.upstream_target,
        openrouter_model_ids=tuple(openrouter_model_ids),
        opencode_go_model_ids=tuple(opencode_go_model_ids),
        nvidia_alias_targets=passthrough_alias_targets,
        visible_aliases_by_consumer=visible_aliases_by_consumer,
        default_alias_order=tuple(entry.alias for entry in base_catalog.entries),
        cost_metadata_by_alias=cost_metadata_by_alias,
    )


def _resolve_litellm_default_aliases(
    *,
    aliases: tuple[str, ...],
    catalog: ModelCatalog,
) -> tuple[str, ...]:
    resolved: list[str] = []
    for alias in aliases:
        for projected_alias in _project_catalog_alias(alias, catalog):
            if projected_alias not in resolved:
                resolved.append(projected_alias)
    return tuple(resolved)


def _project_catalog_alias(alias: str, catalog: ModelCatalog) -> tuple[str, ...]:
    if alias.endswith("/*"):
        provider_slug = alias.removesuffix("/*")
        return tuple(
            entry.alias for entry in catalog.entries if entry.provider_slug == provider_slug
        )
    resolved_alias = _resolve_requested_catalog_alias(alias, catalog)
    return (resolved_alias,) if resolved_alias is not None else ()


def _resolve_requested_catalog_alias(model_ref: str | None, catalog: ModelCatalog) -> str | None:
    if model_ref is None:
        return None
    alias_lookup = _catalog_alias_lookup(catalog)
    if model_ref in alias_lookup:
        return alias_lookup[model_ref]
    legacy_local_ref = model_ref.removeprefix("local/") if model_ref.startswith("local/") else None
    if legacy_local_ref is not None:
        return alias_lookup.get(legacy_local_ref)
    return None


def _catalog_alias_lookup(catalog: ModelCatalog) -> dict[str, str]:
    alias_lookup = {entry.alias: entry.alias for entry in catalog.entries}
    aliases_by_model_id: dict[str, list[str]] = {}
    for entry in catalog.entries:
        aliases_by_model_id.setdefault(entry.model_id, []).append(entry.alias)
    for model_id, matching_aliases in aliases_by_model_id.items():
        if len(matching_aliases) == 1:
            alias_lookup[model_id] = matching_aliases[0]
    return alias_lookup


def _litellm_consumers() -> tuple[str, ...]:
    return LITELLM_CONSUMER_VIRTUAL_KEY_NAMES


def _optional_value(flat_env: dict[str, str], key: str) -> str | None:
    value = flat_env.get(key)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _compose_env_var_name(secret_ref: str) -> str:
    return "".join(character if character.isalnum() else "_" for character in secret_ref).upper()


def _render_postgres_init_script(allocations: tuple[SharedPostgresAllocation, ...]) -> str:
    if not allocations:
        return ""
    lines = [
        "set -eu",
        "escape_sql_literal() {",
        "  printf '%s' \"$1\" | sed \"s/'/''/g\"",
        "}",
        "run_sql() {",
        "  psql -v ON_ERROR_STOP=1 --username \"$POSTGRES_USER\" --dbname \"$POSTGRES_DB\" -c \"$1\"",
        "}",
        "",
    ]
    for allocation in allocations:
        user_name = _quote_postgres_identifier(allocation.user_name)
        database_name = _quote_postgres_identifier(allocation.database_name)
        password_env = _compose_env_var_name(allocation.password_secret_ref)
        dollar_quote = "\\$\\$"
        lines.extend(
            (
                f'{password_env}_SQL=$(escape_sql_literal "$${{{password_env}}}")',
                f'run_sql "DO {dollar_quote} BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = \'{_sql_literal(allocation.user_name)}\') THEN CREATE ROLE {user_name} WITH LOGIN PASSWORD \'${password_env}_SQL\'; END IF; END {dollar_quote};"',
                f'run_sql "ALTER ROLE {user_name} WITH LOGIN PASSWORD \'${password_env}_SQL\';"',
                # TEMPLATE template0 + explicit C collation/ctype: Synapse
                # v1.167.0 refuses databases whose datcollate is not 'C'
                # (box crash, roster-9), and deterministic byte-order
                # collation is the safe default for every consumer — the
                # cluster default here is en_US.utf8 and the locale can
                # only be chosen at CREATE DATABASE time. ENCODING stays
                # UTF8 (Moodle's hard requirement is the encoding, not
                # the collation; Synapse checks the encoding too).
                f'run_sql "SELECT \'CREATE DATABASE {database_name} OWNER {user_name}\' WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = \'{_sql_literal(allocation.database_name)}\')" | grep -q "CREATE DATABASE" && run_sql "CREATE DATABASE {database_name} OWNER {user_name} TEMPLATE template0 ENCODING \'UTF8\' LC_COLLATE \'C\' LC_CTYPE \'C\';" || true',
                f'run_sql "ALTER DATABASE {database_name} OWNER TO {user_name};"',
                f'run_sql "GRANT ALL PRIVILEGES ON DATABASE {database_name} TO {user_name};"',
                "",
            )
        )
    return "\n".join(lines).rstrip()


def _quote_postgres_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _quote_postgres_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _indent_block(text: str, spaces: int) -> str:
    prefix = " " * spaces
    return "".join(f"{prefix}{line}\n" for line in text.rstrip("\n").splitlines())


def _find_container_name(service_name: str) -> str | None:
    try:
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
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return resolve_compose_container_name(service_name, result.stdout.splitlines())


def _wait_for_container_name(
    service_name: str, *, attempts: int = 20, delay_seconds: float = 3.0
) -> str | None:
    for attempt in range(attempts):
        container_name = _find_container_name(service_name)
        if container_name is not None:
            return container_name
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    return None


def _wait_for_postgres_ready(
    container_name: str, *, attempts: int = 20, delay_seconds: float = 3.0
) -> None:
    result = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")
    for attempt in range(attempts):
        result = subprocess.run(
            [
                "docker",
                "exec",
                container_name,
                "sh",
                "-lc",
                'PGPASSWORD="$POSTGRES_PASSWORD" pg_isready -h 127.0.0.1 -U postgres -d postgres',
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    detail = (result.stderr or result.stdout).strip()
    raise SharedCoreError(
        "Shared-core Postgres did not become ready for allocation provisioning: "
        f"{detail or 'unknown error'}"
    )


def _casdoor_is_ready(container_name: str) -> bool:
    # The standard image is alpine + curl and ships this exact endpoint in its
    # own HEALTHCHECK (measured from the upstream Dockerfile), so readiness
    # needs no new dependency inside the container.
    result = subprocess.run(
        ["docker", "exec", container_name, "curl", "-fsS", "http://127.0.0.1:8000/api/health"],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _redis_is_ready(container_name: str) -> bool:
    result = subprocess.run(
        ["docker", "exec", container_name, "sh", "-lc", 'redis-cli -a "$REDIS_PASSWORD" ping'],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "PONG"


def _push_model_sync_consumer_keys(container_name: str, consumer_keys: Mapping[str, str]) -> bool:
    """Deliver consumer key tokens to the sync sidecar via its state volume.

    Virtual keys are minted after the compose stack is first deployed, so the
    tokens cannot ride in as compose env on a fresh install. Writing them into
    the sidecar's state directory (which the sidecar watches by mtime) lets it
    reconcile key allowlists without redeploying anything.
    """

    payload = json.dumps(dict(sorted(consumer_keys.items())))
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            container_name,
            "sh",
            "-lc",
            "umask 077; cat > /state/consumer-keys.json.tmp"
            " && mv /state/consumer-keys.json.tmp /state/consumer-keys.json",
        ],
        input=payload,
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _model_sync_first_cycle_completed(
    container_name: str,
    *,
    attempts: int,
    delay_seconds: float,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    for attempt in range(attempts):
        result = subprocess.run(
            ["docker", "exec", container_name, "python3", "/app/model_sync.py", "--healthcheck"],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return True
        if attempt < attempts - 1:
            sleep_fn(delay_seconds)
    return False


def _postgres_password_for_allocation(allocation: SharedPostgresAllocation) -> str:
    del allocation
    return "change-me"


def _ensure_postgres_role(container_name: str, user_name: str, password: str) -> None:
    exists = _run_psql_scalar(
        container_name,
        f"SELECT 1 FROM pg_roles WHERE rolname = '{_sql_literal(user_name)}';",
    )
    if exists == "1":
        _run_psql(
            container_name,
            f'ALTER ROLE "{_sql_ident(user_name)}" '
            f"WITH LOGIN PASSWORD '{_sql_literal(password)}';",
        )
        return
    _run_psql(
        container_name,
        f"CREATE ROLE \"{_sql_ident(user_name)}\" WITH LOGIN PASSWORD '{_sql_literal(password)}';",
    )


def _ensure_postgres_database(container_name: str, database_name: str, owner_name: str) -> None:
    exists = _run_psql_scalar(
        container_name,
        f"SELECT 1 FROM pg_database WHERE datname = '{_sql_literal(database_name)}';",
    )
    if exists != "1":
        _run_psql(
            container_name,
            # Locale is only choosable at CREATE DATABASE time; C collation
            # is what Synapse's startup check hard-requires (box crash,
            # roster-9) and the deterministic default for every consumer.
            f'CREATE DATABASE "{_sql_ident(database_name)}" OWNER "{_sql_ident(owner_name)}" '
            "TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C';",
        )
        return
    _run_psql(
        container_name,
        f'ALTER DATABASE "{_sql_ident(database_name)}" OWNER TO "{_sql_ident(owner_name)}";',
    )
    _run_psql(
        container_name,
        f'GRANT ALL PRIVILEGES ON DATABASE "{_sql_ident(database_name)}" '
        f'TO "{_sql_ident(owner_name)}";',
    )


def _can_connect_as_allocation(container_name: str, allocation: SharedPostgresAllocation) -> bool:
    password = _postgres_password_for_allocation(allocation)
    shell = (
        f"PGPASSWORD={shlex.quote(password)} "
        "psql -h 127.0.0.1 "
        f"-U {shlex.quote(allocation.user_name)} "
        f"-d {shlex.quote(allocation.database_name)} "
        "-v ON_ERROR_STOP=1 -tAc 'SELECT 1'"
    )
    result = subprocess.run(
        ["docker", "exec", container_name, "sh", "-lc", shell],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "1"


def _run_psql_scalar(container_name: str, sql: str) -> str:
    result = _run_psql(container_name, sql)
    return result.stdout.strip()


def _run_psql(
    container_name: str, sql: str, *, database_name: str = "postgres"
) -> subprocess.CompletedProcess[str]:
    shell = (
        'PGPASSWORD="$POSTGRES_PASSWORD" '
        f"psql -h 127.0.0.1 -U postgres -d {shlex.quote(database_name)} -v ON_ERROR_STOP=1 "
        f"-tAc {shlex.quote(sql)}"
    )
    result = subprocess.run(
        ["docker", "exec", container_name, "sh", "-lc", shell],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise SharedCoreError(
            f"Shared-core Postgres provisioning failed: {detail or 'unknown error'}"
        )
    return result


def _sql_literal(value: str) -> str:
    return value.replace("'", "''")


def _sql_ident(value: str) -> str:
    return value.replace('"', '""')
