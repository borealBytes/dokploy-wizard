# pyright: reportMissingImports=false

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from dokploy_wizard.core.models import SharedCorePlan
from dokploy_wizard.dokploy import (
    DokployComposeRecord,
    DokployComposeSummary,
    DokployCreatedProject,
    DokployDeployResult,
    DokployEnvironmentSummary,
    DokployMatrixBackend,
    DokployProjectSummary,
)
from dokploy_wizard.dokploy.matrix import _render_compose_file
from dokploy_wizard.packs.matrix import (
    MATRIX_DATA_RESOURCE_TYPE,
    MATRIX_SERVICE_RESOURCE_TYPE,
    MatrixError,
    MatrixResourceRecord,
    build_matrix_ledger,
    reconcile_matrix,
)
from dokploy_wizard.state import (
    AppliedStateCheckpoint,
    ComposeArtifactHashState,
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
    resolve_desired_state,
    write_applied_checkpoint,
)

from .fake_dokploy import FakeDokployApiClient as SharedFakeDokployApiClient


@dataclass
class FakeMatrixBackend:
    existing_service: MatrixResourceRecord | None = None
    existing_data: MatrixResourceRecord | None = None
    health_ok: bool = True
    create_service_calls: int = 0
    create_data_calls: int = 0

    def get_service(self, resource_id: str) -> MatrixResourceRecord | None:
        if self.existing_service is not None and self.existing_service.resource_id == resource_id:
            return self.existing_service
        return None

    def find_service_by_name(self, resource_name: str) -> MatrixResourceRecord | None:
        if (
            self.existing_service is not None
            and self.existing_service.resource_name == resource_name
        ):
            return self.existing_service
        return None

    def create_service(
        self,
        *,
        resource_name: str,
        hostname: str,
        secret_refs: tuple[str, ...],
        shared_allocation: object,
        postgres_service_name: str,
        redis_service_name: str,
        data_resource_name: str,
    ) -> MatrixResourceRecord:
        del (
            hostname,
            secret_refs,
            shared_allocation,
            postgres_service_name,
            redis_service_name,
            data_resource_name,
        )
        self.create_service_calls += 1
        self.existing_service = MatrixResourceRecord(
            resource_id="matrix-service-1",
            resource_name=resource_name,
        )
        return self.existing_service

    def get_persistent_data(self, resource_id: str) -> MatrixResourceRecord | None:
        if self.existing_data is not None and self.existing_data.resource_id == resource_id:
            return self.existing_data
        return None

    def find_persistent_data_by_name(self, resource_name: str) -> MatrixResourceRecord | None:
        if self.existing_data is not None and self.existing_data.resource_name == resource_name:
            return self.existing_data
        return None

    def create_persistent_data(self, resource_name: str) -> MatrixResourceRecord:
        self.create_data_calls += 1
        self.existing_data = MatrixResourceRecord(
            resource_id="matrix-data-1",
            resource_name=resource_name,
        )
        return self.existing_data

    def check_health(self, *, service: MatrixResourceRecord, url: str) -> bool:
        del service, url
        return self.health_ok


@dataclass
class FakeDokployApiClient:
    projects: list[DokployProjectSummary] = field(default_factory=list)
    create_project_calls: int = 0
    create_compose_calls: int = 0
    update_calls: int = 0
    deploy_calls: int = 0

    def list_projects(self) -> tuple[DokployProjectSummary, ...]:
        return tuple(self.projects)

    def create_project(
        self, *, name: str, description: str | None, env: str | None
    ) -> DokployCreatedProject:
        del description, env
        self.create_project_calls += 1
        self.projects.append(
            DokployProjectSummary(
                project_id="proj-1",
                name=name,
                environments=(
                    DokployEnvironmentSummary(
                        environment_id="env-1",
                        name="production",
                        is_default=True,
                        composes=(),
                    ),
                ),
            )
        )
        return DokployCreatedProject(project_id="proj-1", environment_id="env-1")

    def create_compose(
        self, *, name: str, environment_id: str, compose_file: str, app_name: str
    ) -> DokployComposeRecord:
        del compose_file, app_name
        self.create_compose_calls += 1
        record = DokployComposeRecord(compose_id="cmp-1", name=name)
        self.projects[0] = DokployProjectSummary(
            project_id="proj-1",
            name=self.projects[0].name,
            environments=(
                DokployEnvironmentSummary(
                    environment_id=environment_id,
                    name="production",
                    is_default=True,
                    composes=(
                        DokployComposeSummary(
                            compose_id=record.compose_id,
                            name=record.name,
                            status=None,
                        ),
                    ),
                ),
            ),
        )
        return record

    def update_compose(
        self, *, compose_id: str, compose_file: str | None = None, env: str | None = None
    ) -> DokployComposeRecord:
        del compose_file, env
        self.update_calls += 1
        return DokployComposeRecord(compose_id=compose_id, name="wizard-stack-matrix")

    def deploy_compose(
        self, *, compose_id: str, title: str | None, description: str | None
    ) -> DokployDeployResult:
        del title, description
        self.deploy_calls += 1
        return DokployDeployResult(success=True, compose_id=compose_id, message="queued")


def test_reconcile_matrix_plans_runtime_when_enabled() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )

    phase = reconcile_matrix(
        dry_run=True,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=FakeMatrixBackend(),
    )

    assert phase.result.outcome == "plan_only"
    assert phase.result.enabled is True
    assert phase.result.hostname == "matrix.example.com"
    assert phase.result.service is not None
    assert phase.result.service.resource_name == "wizard-stack-matrix"
    assert phase.result.persistent_data is not None
    assert phase.result.persistent_data.resource_name == "wizard-stack-matrix-data"
    assert phase.result.shared_postgres_service == "wizard-stack-shared-postgres"
    assert phase.result.shared_redis_service == "wizard-stack-shared-redis"
    assert phase.result.shared_allocation is not None
    assert phase.result.shared_allocation.pack_name == "matrix"
    assert phase.result.shared_allocation.postgres is not None
    assert phase.result.shared_allocation.redis is not None
    assert phase.result.secret_refs == (
        "wizard-stack-matrix-registration-shared-secret",
        "wizard-stack-matrix-macaroon-secret-key",
    )
    assert phase.result.health_check is not None
    assert phase.result.health_check.url == "https://matrix.example.com/_matrix/client/versions"
    assert phase.result.health_check.passed is None


def test_reconcile_matrix_fails_closed_when_shared_core_dependency_missing() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )
    desired_state = replace(
        desired_state,
        shared_core=SharedCorePlan(
            network_name=desired_state.shared_core.network_name,
            postgres=desired_state.shared_core.postgres,
            redis=desired_state.shared_core.redis,
            allocations=(),
        ),
    )

    with pytest.raises(MatrixError, match="requires shared-core postgres, shared-core redis"):
        reconcile_matrix(
            dry_run=False,
            desired_state=desired_state,
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            backend=FakeMatrixBackend(),
        )


def test_reconcile_matrix_reuses_owned_resources_and_requires_health() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )
    backend = FakeMatrixBackend(
        existing_service=MatrixResourceRecord(
            resource_id="matrix-service-1",
            resource_name="wizard-stack-matrix",
        ),
        existing_data=MatrixResourceRecord(
            resource_id="matrix-data-1",
            resource_name="wizard-stack-matrix-data",
        ),
        health_ok=True,
    )

    phase = reconcile_matrix(
        dry_run=False,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(
            format_version=1,
            resources=(
                OwnedResource(
                    resource_type=MATRIX_SERVICE_RESOURCE_TYPE,
                    resource_id="matrix-service-1",
                    scope="stack:wizard-stack:matrix-service",
                ),
                OwnedResource(
                    resource_type=MATRIX_DATA_RESOURCE_TYPE,
                    resource_id="matrix-data-1",
                    scope="stack:wizard-stack:matrix-data",
                ),
            ),
        ),
        backend=backend,
    )

    assert phase.result.outcome == "already_present"
    assert phase.result.service is not None
    assert phase.result.service.action == "reuse_owned"
    assert phase.result.persistent_data is not None
    assert phase.result.persistent_data.action == "reuse_owned"
    assert phase.result.health_check is not None
    assert phase.result.health_check.passed is True
    # ADR 0020 roster pass: reuse CONVERGES on the service (one
    # re-apply through the backend); the persistent data has no content to
    # converge and must stay untouched.
    assert backend.create_service_calls == 1
    assert backend.create_data_calls == 0


def test_reconcile_matrix_adopts_unowned_existing_service_by_name() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )

    phase = reconcile_matrix(
        dry_run=False,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=FakeMatrixBackend(
            existing_service=MatrixResourceRecord(
                resource_id="collision-service",
                resource_name="wizard-stack-matrix",
            ),
            existing_data=MatrixResourceRecord(
                resource_id="matrix-data-existing",
                resource_name="wizard-stack-matrix-data",
            ),
            health_ok=True,
        ),
    )

    assert phase.result.service is not None
    assert phase.result.service.action == "reuse_existing"


def test_reconcile_matrix_adopts_matching_existing_resources_by_name() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )
    backend = FakeMatrixBackend(
        existing_service=MatrixResourceRecord(
            resource_id="matrix-service-existing",
            resource_name="wizard-stack-matrix",
        ),
        existing_data=MatrixResourceRecord(
            resource_id="matrix-data-existing",
            resource_name="wizard-stack-matrix-data",
        ),
        health_ok=True,
    )

    phase = reconcile_matrix(
        dry_run=False,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )

    assert phase.result.outcome == "already_present"
    assert phase.result.service is not None
    assert phase.result.service.action == "reuse_existing"
    assert phase.result.persistent_data is not None
    assert phase.result.persistent_data.action == "reuse_existing"
    assert phase.service_resource_id == "matrix-service-1"
    assert phase.data_resource_id == "matrix-data-1"
    assert backend.create_service_calls == 1
    assert backend.create_data_calls == 1


def test_reconcile_matrix_fails_closed_on_health_check_failure() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )

    with pytest.raises(MatrixError, match="health check failed"):
        reconcile_matrix(
            dry_run=False,
            desired_state=desired_state,
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            backend=FakeMatrixBackend(health_ok=False),
        )


def test_build_matrix_ledger_persists_narrow_service_and_data_scopes() -> None:
    updated = build_matrix_ledger(
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        stack_name="wizard-stack",
        service_resource_id="matrix-service-1",
        data_resource_id="matrix-data-1",
    )

    assert updated.resources == (
        OwnedResource(
            resource_type=MATRIX_SERVICE_RESOURCE_TYPE,
            resource_id="matrix-service-1",
            scope="stack:wizard-stack:matrix-service",
        ),
        OwnedResource(
            resource_type=MATRIX_DATA_RESOURCE_TYPE,
            resource_id="matrix-data-1",
            scope="stack:wizard-stack:matrix-data",
        ),
    )


def test_dokploy_matrix_re_read_beats_a_foreign_build_time_snapshot(
    tmp_path: Path,
) -> None:
    # Box-measured roster pass (ADR 0020): the non-empty build-time snapshot
    # of an already-seeded box carries OTHER surfaces' rows; the door rows
    # for a NEWLY enabled pack arrive later in the same pass, and the old
    # empty-guard skipped the re-read — Synapse deployed without a door.
    from dokploy_wizard.core.models import PackSharedAllocation
    from dokploy_wizard.state import write_casdoor_clients
    from dokploy_wizard.state.models import CasdoorClientRecord, CasdoorClientsDocument

    write_casdoor_clients(
        tmp_path,
        CasdoorClientsDocument(
            format_version=1,
            updated_at="2026-12-12T00:00:00+00:00",
            clients=(
                CasdoorClientRecord(
                    surface="matrix",
                    app_name="app-matrix",
                    client_id="mx-client",
                    client_secret="mx-secret",
                    redirect_uris=("https://matrix.example.com/_synapse/client/oidc/callback",),
                ),
            ),
        ),
    )
    backend = DokployMatrixBackend(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        state_dir=tmp_path,
        stack_name="wizard-stack",
        hostname="matrix.example.com",
        shared_allocation=PackSharedAllocation(
            pack_name="matrix",
            network_alias="matrix",
            postgres=None,
            redis=None,
        ),
        postgres_service_name="wizard-stack-postgres",
        redis_service_name="wizard-stack-redis",
        secret_refs=("wizard-stack-matrix-registration-shared-secret",),
        oidc_env={"CODER_OIDC_CLIENT_ID": "foreign-surface-snapshot"},
        casdoor_hostname="auth.example.com",
        casdoor_front_door=False,
        client=FakeDokployApiClient(),
    )

    values = backend._federated_oidc_values()

    assert values["MATRIX_CASDOOR_OIDC_CLIENT_ID"] == "mx-client"


def test_dokploy_matrix_keeps_an_injected_snapshot_without_a_document(
    tmp_path: Path,
) -> None:
    # The merge must not discard injected values on a box with no seed
    # document (unit tests and pre-seed fresh installs): an empty document
    # leaves the build-time map standing.
    from dokploy_wizard.core.models import PackSharedAllocation

    backend = DokployMatrixBackend(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        state_dir=tmp_path,
        stack_name="wizard-stack",
        hostname="matrix.example.com",
        shared_allocation=PackSharedAllocation(
            pack_name="matrix",
            network_alias="matrix",
            postgres=None,
            redis=None,
        ),
        postgres_service_name="wizard-stack-postgres",
        redis_service_name="wizard-stack-redis",
        secret_refs=("wizard-stack-matrix-registration-shared-secret",),
        oidc_env={"CODER_OIDC_CLIENT_ID": "injected"},
        casdoor_hostname="auth.example.com",
        casdoor_front_door=False,
        client=FakeDokployApiClient(),
    )

    assert backend._federated_oidc_values() == {"CODER_OIDC_CLIENT_ID": "injected"}


def test_dokploy_matrix_backend_creates_one_compose_for_service_and_data() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )
    allocation = next(
        item for item in desired_state.shared_core.allocations if item.pack_name == "matrix"
    )
    assert desired_state.shared_core.postgres is not None
    assert desired_state.shared_core.redis is not None
    client = FakeDokployApiClient()
    backend = DokployMatrixBackend(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        state_dir=Path("/tmp/state"),
        stack_name=desired_state.stack_name,
        hostname=desired_state.hostnames["matrix"],
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        secret_refs=(
            "wizard-stack-matrix-registration-shared-secret",
            "wizard-stack-matrix-macaroon-secret-key",
        ),
        client=client,
    )

    data = backend.create_persistent_data("wizard-stack-matrix-data")
    service = backend.create_service(
        resource_name="wizard-stack-matrix",
        hostname="matrix.example.com",
        secret_refs=(
            "wizard-stack-matrix-registration-shared-secret",
            "wizard-stack-matrix-macaroon-secret-key",
        ),
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        data_resource_name="wizard-stack-matrix-data",
    )

    assert data.resource_id == "dokploy-compose:cmp-1:matrix-data"
    assert service.resource_id == "dokploy-compose:cmp-1:matrix-service"
    assert client.create_project_calls == 1
    assert client.create_compose_calls == 1
    assert client.deploy_calls == 1


def test_dokploy_matrix_backend_redeploys_existing_compose_resources(tmp_path: Path) -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )
    allocation = next(
        item for item in desired_state.shared_core.allocations if item.pack_name == "matrix"
    )
    assert desired_state.shared_core.postgres is not None
    assert desired_state.shared_core.redis is not None
    client = FakeDokployApiClient(
        projects=[
            DokployProjectSummary(
                project_id="proj-1",
                name="wizard-stack",
                environments=(
                    DokployEnvironmentSummary(
                        environment_id="env-1",
                        name="production",
                        is_default=True,
                        composes=(
                            DokployComposeSummary(
                                compose_id="cmp-existing",
                                name="wizard-stack-matrix",
                                status=None,
                            ),
                        ),
                    ),
                ),
            )
        ]
    )
    _write_empty_checkpoint(tmp_path)
    backend = DokployMatrixBackend(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        state_dir=tmp_path,
        stack_name=desired_state.stack_name,
        hostname=desired_state.hostnames["matrix"],
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        secret_refs=(
            "wizard-stack-matrix-registration-shared-secret",
            "wizard-stack-matrix-macaroon-secret-key",
        ),
        client=client,
    )

    service = backend.create_service(
        resource_name="wizard-stack-matrix",
        hostname="matrix.example.com",
        secret_refs=(
            "wizard-stack-matrix-registration-shared-secret",
            "wizard-stack-matrix-macaroon-secret-key",
        ),
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        data_resource_name="wizard-stack-matrix-data",
    )
    data = backend.create_persistent_data("wizard-stack-matrix-data")

    assert service.resource_id == "dokploy-compose:cmp-existing:matrix-service"
    assert data.resource_id == "dokploy-compose:cmp-existing:matrix-data"
    assert client.create_project_calls == 0
    assert client.create_compose_calls == 0
    assert client.deploy_calls == 1


def test_dokploy_matrix_data_lookup_first_does_not_swallow_the_apply(
    tmp_path: Path,
) -> None:
    # Roster-6 box receipts (defect six): the reconciler resolves persistent
    # data BEFORE the service, and the data lookup parks a merely-found
    # locator in _applied_locator. The old _ensure_compose_applied
    # short-circuited on any locator, so the service's create_service — the
    # only compose re-apply call the phase makes — returned the cached
    # locator WITHOUT update or deploy: matrix's DB compose stayed at its
    # create-time bytes across two full passes (the sibling test above calls
    # create_service first with a clean cache and could never see it).
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )
    allocation = next(
        item for item in desired_state.shared_core.allocations if item.pack_name == "matrix"
    )
    assert desired_state.shared_core.postgres is not None
    assert desired_state.shared_core.redis is not None
    client = FakeDokployApiClient(
        projects=[
            DokployProjectSummary(
                project_id="proj-1",
                name="wizard-stack",
                environments=(
                    DokployEnvironmentSummary(
                        environment_id="env-1",
                        name="production",
                        is_default=True,
                        composes=(
                            DokployComposeSummary(
                                compose_id="cmp-existing",
                                name="wizard-stack-matrix",
                                status=None,
                            ),
                        ),
                    ),
                ),
            )
        ]
    )
    _write_empty_checkpoint(tmp_path)
    backend = DokployMatrixBackend(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        state_dir=tmp_path,
        stack_name=desired_state.stack_name,
        hostname=desired_state.hostnames["matrix"],
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        secret_refs=(
            "wizard-stack-matrix-registration-shared-secret",
            "wizard-stack-matrix-macaroon-secret-key",
        ),
        client=client,
    )

    # The exact box order: data looked up (pollutes the cache), data created,
    # and only THEN the service call that must re-apply.
    assert backend.find_persistent_data_by_name("wizard-stack-matrix-data") is not None
    backend.create_persistent_data("wizard-stack-matrix-data")
    service = backend.create_service(
        resource_name="wizard-stack-matrix",
        hostname="matrix.example.com",
        secret_refs=(
            "wizard-stack-matrix-registration-shared-secret",
            "wizard-stack-matrix-macaroon-secret-key",
        ),
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        data_resource_name="wizard-stack-matrix-data",
    )

    assert service.resource_id == "dokploy-compose:cmp-existing:matrix-service"
    assert client.create_compose_calls == 0
    # Exactly one apply: the first create_* goes through the guard (env and
    # compose text are two update calls + one deploy); the second create_*
    # finds the in-process-APPLIED cache and rides it.
    assert client.update_calls == 2
    assert client.deploy_calls == 1


def test_dokploy_matrix_compose_generates_static_config_on_first_start() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )
    allocation = next(
        item for item in desired_state.shared_core.allocations if item.pack_name == "matrix"
    )
    assert desired_state.shared_core.postgres is not None
    assert desired_state.shared_core.redis is not None

    rendered_compose = _render_compose_file(
        stack_name=desired_state.stack_name,
        hostname=desired_state.hostnames["matrix"],
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        secret_refs=(
            "wizard-stack-matrix-registration-shared-secret",
            "wizard-stack-matrix-macaroon-secret-key",
        ),
    )
    rendered = rendered_compose.compose_file

    entry_line = 'entrypoint: ["/bin/sh", "-c"]'
    assert entry_line in rendered
    # Roster-5 doc receipts: the image's run mode NEVER touches the config
    # (generate-config-on-the-fly was removed in v1.11), so the boot script
    # generates the base file once and rewrites the wizard's --config-path
    # drop-in from env on EVERY boot. migrate_config is gone.
    assert "migrate_config" not in rendered
    assert "/start.py generate" in rendered
    assert "> /data/casdoor-oidc.yaml" in rendered
    assert "exec /start.py run -c /data/homeserver.yaml -c /data/casdoor-oidc.yaml" in rendered
    assert "user: '$$POSTGRES_USER'" in rendered
    # Roster-7 box receipts: compose-spec interpolation eats bare $VAR in
    # every service value (the command reached the container with
    # user: '' — Dokploy doubles '$' in its own labels for the same
    # reason). Every variable reference must ride as '$$NAME' in the
    # compose text so the BOOT SHELL is the one that expands it.
    assert "$$SYNAPSE_MACAROON_SECRET_KEY" in rendered and "$$REDIS_HOST" in rendered
    assert "name: psycopg2" in rendered
    # Box-measured (first matrix boot on the reference box): a string command
    # is shell-lexed into argv by compose itself (not Dokploy), and the image
    # ENTRYPOINT is /start.py with no shell — the script must live in exactly
    # one argv slot (one JSON-style list element).
    assert "command: >-" not in rendered
    cmd_lines = [ln for ln in rendered.splitlines() if ln.startswith("    command:")]
    assert len(cmd_lines) == 1 and cmd_lines[0].startswith('    command: ["')
    # Roster-8 box receipts: the slim image has NO wget (healthcheck died
    # 127), and the pre-door render joined no shared overlay (psycopg2
    # could not translate the host). The lane now mirrors the gitea join.
    assert "wget" not in rendered
    assert "python3" in rendered and "_matrix/client/versions" in rendered
    # Edge route (defect eight): matrix's render never carried traefik
    # labels; the headscale render is the pattern of record.
    assert 'traefik.http.routers.wizard-stack-matrix.rule: "Host(`matrix.example.com`)"' in rendered
    assert 'traefik.http.services.wizard-stack-matrix.loadbalancer.server.port: "8008"' in rendered
    assert 'traefik.http.routers.wizard-stack-matrix.entrypoints: "websecure"' in rendered
    assert "    networks:\n      - default\n      - dokploy-network\n      - shared\n" in rendered
    assert (
        "networks:\n  dokploy-network:\n    external: true\n"
        "  shared:\n    external: true\n    name: wizard-stack-shared\n"
    ) in rendered
    assert "SYNAPSE_CONFIG_PATH: /data/homeserver.yaml" in rendered
    assert (
        'SYNAPSE_REGISTRATION_SHARED_SECRET: '
        '"${WIZARD_STACK_MATRIX_REGISTRATION_SHARED_SECRET:?'
        'WIZARD_STACK_MATRIX_REGISTRATION_SHARED_SECRET is required}"'
        in rendered
    )
    assert any(
        spec.name == "WIZARD_STACK_MATRIX_REGISTRATION_SHARED_SECRET"
        for spec in rendered_compose.env_specs
    )


def test_dokploy_matrix_health_requires_healthy_not_merely_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Roster-8 box receipts (defect eight): the phase gate passed on the
    # crash-loop's Up blips. An UP container is not enough; the verdict is
    # the served endpoint or Docker's HEALTHY status.

    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )
    allocation = next(
        item for item in desired_state.shared_core.allocations if item.pack_name == "matrix"
    )
    assert desired_state.shared_core.postgres is not None
    assert desired_state.shared_core.redis is not None
    backend = DokployMatrixBackend(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        state_dir=Path("/tmp/state"),
        stack_name=desired_state.stack_name,
        hostname=desired_state.hostnames["matrix"],
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        secret_refs=(
            "wizard-stack-matrix-registration-shared-secret",
            "wizard-stack-matrix-macaroon-secret-key",
        ),
        client=FakeDokployApiClient(),
    )
    monkeypatch.setattr(
        "dokploy_wizard.dokploy.matrix._docker_container_is_healthy",
        lambda compose_name: compose_name == "wizard-stack-matrix",
    )
    monkeypatch.setattr("dokploy_wizard.dokploy.matrix._http_health_check", lambda url: False)

    assert (
        backend.check_health(
            service=MatrixResourceRecord(
                resource_id="dokploy-compose:cmp-1:matrix-service",
                resource_name="wizard-stack-matrix",
            ),
            url="https://matrix.example.com/_matrix/client/versions",
        )
        is True
    )


def test_dokploy_matrix_health_gate_fails_blips_and_gives_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Up (health: starting) is the crash-loop's blip state: neither helper
    # may read it as success, and the grace window must actually end.
    from dokploy_wizard.dokploy.matrix import (
        _docker_container_is_healthy,
        _docker_container_is_up,
    )

    class _PsResult:
        returncode = 0
        stdout = "wizard-stack-matrix-abc\tUp 3 seconds (health: starting)\n"

    monkeypatch.setattr(
        "dokploy_wizard.dokploy.matrix.subprocess.run", lambda *a, **k: _PsResult()
    )
    assert _docker_container_is_healthy("wizard-stack-matrix") is False
    assert _docker_container_is_up("wizard-stack-matrix") is True

    class _HealthyResult:
        returncode = 0
        stdout = "wizard-stack-matrix-abc\tUp 2 minutes (healthy)\n"

    monkeypatch.setattr(
        "dokploy_wizard.dokploy.matrix.subprocess.run", lambda *a, **k: _HealthyResult()
    )
    assert _docker_container_is_healthy("wizard-stack-matrix") is True


def test_dokploy_matrix_backend_skips_redeploy_when_hash_matches_and_container_is_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )
    allocation = next(
        item for item in desired_state.shared_core.allocations if item.pack_name == "matrix"
    )
    assert desired_state.shared_core.postgres is not None
    assert desired_state.shared_core.redis is not None
    rendered_compose = _render_compose_file(
        stack_name=desired_state.stack_name,
        hostname=desired_state.hostnames["matrix"],
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        secret_refs=(
            "wizard-stack-matrix-registration-shared-secret",
            "wizard-stack-matrix-macaroon-secret-key",
        ),
    )
    compose_file = rendered_compose.compose_file
    _write_hash_checkpoint(
        tmp_path,
        service_name="wizard-stack-matrix",
        rendered_compose=rendered_compose,
    )
    client = SharedFakeDokployApiClient()
    client.seed_existing_service(
        service_name="wizard-stack-matrix",
        compose_id="cmp-matrix",
        project_name="wizard-stack",
        compose_file=compose_file,
    )
    backend = DokployMatrixBackend(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        state_dir=tmp_path,
        stack_name=desired_state.stack_name,
        hostname=desired_state.hostnames["matrix"],
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        secret_refs=(
            "wizard-stack-matrix-registration-shared-secret",
            "wizard-stack-matrix-macaroon-secret-key",
        ),
        client=client,
    )
    monkeypatch.setattr(
        "dokploy_wizard.dokploy.matrix._docker_container_is_up",
        lambda compose_name: compose_name == "wizard-stack-matrix",
    )

    data = backend.create_persistent_data("wizard-stack-matrix-data")
    service = backend.create_service(
        resource_name="wizard-stack-matrix",
        hostname="matrix.example.com",
        secret_refs=(
            "wizard-stack-matrix-registration-shared-secret",
            "wizard-stack-matrix-macaroon-secret-key",
        ),
        shared_allocation=allocation,
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        redis_service_name=desired_state.shared_core.redis.service_name,
        data_resource_name="wizard-stack-matrix-data",
    )

    assert data.resource_id == "dokploy-compose:cmp-matrix:matrix-data"
    assert service.resource_id == "dokploy-compose:cmp-matrix:matrix-service"
    client.assert_unchanged_service("wizard-stack-matrix")


def _write_hash_checkpoint(state_dir: Path, *, service_name: str, rendered_compose: object) -> None:
    compose_file = getattr(rendered_compose, "compose_file", rendered_compose)
    env_specs = getattr(rendered_compose, "env_specs", ())
    assert isinstance(compose_file, str)
    write_applied_checkpoint(
        state_dir,
        AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint="fingerprint",
            completed_steps=("matrix",),
            compose_artifact_hashes={
                service_name: ComposeArtifactHashState.from_rendered_compose(
                    service_id=service_name,
                    rendered_compose=compose_file,
                    env_specs=env_specs,
                )
            },
        ),
    )


def _write_empty_checkpoint(state_dir: Path) -> None:
    write_applied_checkpoint(
        state_dir,
        AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint="fingerprint",
            completed_steps=("matrix",),
        ),
    )


def test_matrix_compose_bakes_the_casdoor_block() -> None:
    # ADR 0020 rung F (matrix joins the door): Synapse reads its provider via
    # env overrides of homeserver.yaml; the dotted `claims:` sub-keys ride the
    # docs' double-underscore spelling, and the secret pair rides the neutral
    # payload names (compose text is a public artifact).
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_MATRIX": "true",
            },
        )
    )
    allocation = next(
        item for item in desired_state.shared_core.allocations if item.pack_name == "matrix"
    )
    assert desired_state.shared_core.postgres is not None
    assert desired_state.shared_core.redis is not None
    postgres_service_name = desired_state.shared_core.postgres.service_name
    redis_service_name = desired_state.shared_core.redis.service_name

    def render(oidc_values: dict[str, str] | None = None) -> str:
        rendered_compose = _render_compose_file(
            stack_name=desired_state.stack_name,
            hostname=desired_state.hostnames["matrix"],
            shared_allocation=allocation,
            postgres_service_name=postgres_service_name,
            redis_service_name=redis_service_name,
            secret_refs=(
                "wizard-stack-matrix-registration-shared-secret",
                "wizard-stack-matrix-macaroon-secret-key",
            ),
            oidc_values=oidc_values,
        )
        return rendered_compose.compose_file

    local = render()
    federated = render(
        {
            "MATRIX_CASDOOR_OIDC_ISSUER": "https://auth.example.com",
            "MATRIX_CASDOOR_OIDC_CLIENT_ID": "mid",
            "MATRIX_CASDOOR_OIDC_CLIENT_SECRET": "msecret",
            "MATRIX_CASDOOR_OIDC_AUTHORIZE_URL": (
                "https://auth.example.com/login/oauth/authorize"
            ),
            "MATRIX_CASDOOR_OIDC_TOKEN_URL": (
                "https://auth.example.com/api/login/oauth/access_token"
            ),
            "MATRIX_CASDOOR_OIDC_USERINFO_URL": "https://auth.example.com/api/userinfo",
            "MATRIX_CASDOOR_OIDC_SCOPES": "openid profile email",
        }
    )

    def script(text: str) -> str:
        # The command line is a flow list holding one JSON string by
        # construction — decode exactly what the container receives.
        import json as _json
        line = next(ln for ln in text.splitlines() if ln.startswith("    command: "))
        decoded = _json.loads(line.strip().removeprefix("command: "))
        assert isinstance(decoded, list) and len(decoded) == 1
        argv: str = decoded[0]
        return argv

    federated_script = script(federated)
    assert "SYNAPSE_OIDC" not in local
    assert "casdoor-oidc.yaml" in local  # the db drop-in is door-independent
    assert 'MATRIX_CASDOOR_OIDC_ISSUER: "https://auth.example.com"' in federated
    # The provider block rides the boot script (there is no env lane), on the
    # CURRENT mapping module with userinfo forced — the endpoint where
    # Casdoor's preferred_username actually lives (its id_token names the
    # login `name` under the default JWT format).
    assert "user_profile_method: userinfo_endpoint" in federated_script
    # idp_name is a REQUIRED provider property (box-measured crash).
    assert "  idp_name: Casdoor" in federated_script
    assert "bypass_confirmation: true" in federated_script
    assert "JinjaOidcMappingProvider" in federated_script
    assert 'localpart_template: "{{ user.preferred_username }}"' in federated_script
    assert "client_secret: '$$MATRIX_CASDOOR_CLIENT_SECRET'" in federated_script
    # No bare (single-dollar) reference may survive: compose would eat it.
    assert "$" not in federated_script.replace("$$", "")
    assert "mid" not in federated and "msecret" not in federated
    assert (
        'MATRIX_CASDOOR_CLIENT_ID: '
        '"${MATRIX_CASDOOR_CLIENT_ID:?MATRIX_CASDOOR_CLIENT_ID is required}"'
        in federated
    )
    assert 'MATRIX_CASDOOR_OIDC_CLIENT_ID: "${MATRIX_CASDOOR_CLIENT_ID:' in federated

    front_door = render(
        {
            "MATRIX_CASDOOR_OIDC_ISSUER": "https://auth.example.com",
            "MATRIX_CASDOOR_OIDC_CLIENT_ID": "mid",
            "MATRIX_CASDOOR_OIDC_CLIENT_SECRET": "msecret",
            "MATRIX_CASDOOR_OIDC_AUTHORIZE_URL": (
                "https://auth.example.com/login/oauth/authorize"
            ),
            "MATRIX_CASDOOR_OIDC_TOKEN_URL": (
                "https://auth.example.com/api/login/oauth/access_token"
            ),
            "MATRIX_CASDOOR_OIDC_USERINFO_URL": "https://auth.example.com/api/userinfo",
            "MATRIX_CASDOOR_OIDC_SCOPES": "openid profile email",
            "MATRIX_CASDOOR_OIDC_FRONT_DOOR": "true",
        }
    )
    # The weld rides the SAME drop-in: password_config replaces wholesale.
    front_script = script(front_door)
    assert "password_config:" in front_script and "enabled: false" in front_script
    assert "password_config:" not in federated_script

    # The door's env lines are additive: the pre-door body still renders whole.
    for line in ("SYNAPSE_SERVER_NAME", "SYNAPSE_CONFIG_PATH", "REDIS_HOST"):
        assert line in local and line in federated
