# ruff: noqa: E501
"""ADR 0020 rung D: Casdoor as shared-core identity-provider service.

Covers the plan projection (planner + models), reconciliation and ledger
rows (reconciler), the compose render lane (_render_compose_file), the
upgrade pin ladder and gated bump, the modify classifier, and the
networking publish/Access lanes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from dokploy_wizard.core.models import (
    SharedCasdoorServicePlan,
    SharedCorePlan,
    SharedCoreResourceRecord,
    SharedPostgresAllocation,
)
from dokploy_wizard.core.planner import build_shared_core_plan
from dokploy_wizard.core.reconciler import (
    SHARED_CASDOOR_RESOURCE_TYPE,
    build_shared_core_ledger,
    reconcile_shared_core,
)
from dokploy_wizard.dokploy import (
    DokployComposeSummary,
    DokployEnvironmentSummary,
    DokployProjectSummary,
)
from dokploy_wizard.dokploy.shared_core import (
    DEFAULT_CASDOOR_IMAGE,
    DEFAULT_CASDOOR_IMAGE_TAG,
    DokploySharedCoreBackend,
    _render_compose_file,
    _shared_core_generated_secret,
)
from dokploy_wizard.lifecycle import LifecyclePlan, classify_modify_request
from dokploy_wizard.lifecycle.changes import _CASDOOR_SHARED_CONFIG_ENV_KEYS
from dokploy_wizard.networking import CloudflareError
from dokploy_wizard.networking.planner import (
    _public_hostnames,
    resolve_litellm_admin_hostname,
)
from dokploy_wizard.state import (
    STATE_FORMAT_VERSION,
    AppliedStateCheckpoint,
    CasdoorImagePin,
    ComposeArtifactHashState,
    DesiredState,
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
    load_casdoor_image_pin,
    load_state_dir,
    persist_install_scaffold,
    resolve_desired_state,
    write_applied_checkpoint,
    write_casdoor_image_pin,
)
from dokploy_wizard.upgrade import (
    UpgradeError,
    apply_casdoor_image_pin_to_env,
    apply_casdoor_pin,
    build_upgrade_drift_report,
    casdoor_effective_pin,
    casdoor_tag_sort_key,
    managed_service_candidates,
    resolve_casdoor_bump_plan,
)

FAKE_SHA_A = "sha256:" + "a" * 64
FAKE_SHA_B = "sha256:" + "b" * 64

STACK = "openmerge-me"
CASDOOR_SERVICE = "openmerge-me-shared-casdoor"
POSTGRES_SERVICE = "openmerge-me-shared-postgres"
CASDOOR_PASSWORD_ENV = "OPENMERGE_ME_CASDOOR_POSTGRES_PASSWORD"


def _raw(values: dict[str, str]) -> RawEnvInput:
    return RawEnvInput(format_version=1, values=values)


def _casdoor_plan(values: dict[str, str] | None = None) -> SharedCorePlan:
    return build_shared_core_plan(
        stack_name=STACK,
        enabled_packs=(),
        values={"ROOT_DOMAIN": "example.com", **(values or {})},
    )


def _desired_env(**overrides: str) -> RawEnvInput:
    return _raw({"STACK_NAME": "wizard-stack", "ROOT_DOMAIN": "example.com", **overrides})


# --- planner ------------------------------------------------------------------


def test_casdoor_planned_by_default_when_root_domain_present() -> None:
    plan = _casdoor_plan()

    assert plan.casdoor is not None
    assert plan.casdoor.service_name == CASDOOR_SERVICE
    assert plan.casdoor.hostname == "auth.example.com"
    # Hyphenated stacks fold to underscores in Postgres identifiers.
    assert plan.casdoor.postgres == SharedPostgresAllocation(
        database_name="openmerge_me_casdoor",
        user_name="openmerge_me_casdoor",
        password_secret_ref="openmerge-me-casdoor-postgres-password",
    )


@pytest.mark.parametrize("flag", ["0", "false", "no", "off", "OFF"])
def test_casdoor_opt_out_flag_suppresses_the_plan(flag: str) -> None:
    assert _casdoor_plan({"CASDOOR_ENABLED": flag}).casdoor is None


def test_casdoor_root_domain_missing_or_blank_suppresses_the_plan() -> None:
    assert build_shared_core_plan(STACK, (), {}).casdoor is None
    assert build_shared_core_plan(STACK, (), {"ROOT_DOMAIN": ""}).casdoor is None
    assert build_shared_core_plan(STACK, (), {"ROOT_DOMAIN": "   "}).casdoor is None


def test_casdoor_subdomain_override_is_lowercased_and_blank_falls_back() -> None:
    overridden = _casdoor_plan({"CASDOOR_SUBDOMAIN": "Login"})
    assert overridden.casdoor is not None
    assert overridden.casdoor.hostname == "login.example.com"

    blank = _casdoor_plan({"CASDOOR_SUBDOMAIN": "   "})
    assert blank.casdoor is not None
    assert blank.casdoor.hostname == "auth.example.com"


@pytest.mark.parametrize("subdomain", ["bad_sub", "not.this", "-bad", "bad-"])
def test_casdoor_invalid_subdomain_raises(subdomain: str) -> None:
    with pytest.raises(ValueError, match="CASDOOR_SUBDOMAIN must be a single DNS label"):
        _casdoor_plan({"CASDOOR_SUBDOMAIN": subdomain})


def test_casdoor_root_domain_is_normalized_to_lowercase() -> None:
    plan = build_shared_core_plan(STACK, (), {"ROOT_DOMAIN": "Example.COM"})
    assert plan.casdoor is not None
    assert plan.casdoor.hostname == "auth.example.com"


# --- models -------------------------------------------------------------------


def test_casdoor_service_plan_round_trips() -> None:
    plan = _casdoor_plan()
    casdoor = plan.casdoor
    assert casdoor is not None

    assert SharedCasdoorServicePlan.from_dict(casdoor.to_dict()) == casdoor


def test_shared_core_plan_round_trips_with_casdoor() -> None:
    plan = _casdoor_plan()

    assert SharedCorePlan.from_dict(plan.to_dict()) == plan


def test_casdoor_alone_makes_the_plan_require_reconciliation() -> None:
    bare = SharedCorePlan(network_name="wizard-stack-shared", postgres=None, redis=None, allocations=())
    assert bare.requires_reconciliation() is False

    casdoor = _casdoor_plan().casdoor
    assert casdoor is not None
    assert SharedCorePlan(
        network_name="wizard-stack-shared", postgres=None, redis=None, allocations=(), casdoor=casdoor
    ).requires_reconciliation() is True


def test_casdoor_from_dict_rejects_missing_fields() -> None:
    with pytest.raises(ValueError, match="hostname must be a string"):
        SharedCasdoorServicePlan.from_dict({"service_name": CASDOOR_SERVICE, "postgres": {}})


# --- reconciler ---------------------------------------------------------------


@dataclass
class FakeSharedCoreBackend:
    """Minimal SharedCoreBackend recording casdoor resolution + allocations."""

    records: dict[str, SharedCoreResourceRecord] = field(default_factory=dict)
    created_names: list[str] = field(default_factory=list)
    ensured_allocations: tuple[SharedPostgresAllocation, ...] = ()

    def _get(self, resource_id: str) -> SharedCoreResourceRecord | None:
        return next((record for record in self.records.values() if record.resource_id == resource_id), None)

    def _find_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        return self.records.get(resource_name)

    def _create(self, kind: str, resource_name: str) -> SharedCoreResourceRecord:
        record = SharedCoreResourceRecord(resource_id=f"{kind}-1", resource_name=resource_name)
        self.records[resource_name] = record
        self.created_names.append(resource_name)
        return record

    def get_network(self, resource_id: str) -> SharedCoreResourceRecord | None:
        return self._get(resource_id)

    def find_network_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        return self._find_by_name(resource_name)

    def create_network(self, resource_name: str) -> SharedCoreResourceRecord:
        return self._create("network", resource_name)

    def get_postgres_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        return self._get(resource_id)

    def find_postgres_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        return self._find_by_name(resource_name)

    def create_postgres_service(self, resource_name: str) -> SharedCoreResourceRecord:
        return self._create("postgres", resource_name)

    def get_redis_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        return self._get(resource_id)

    def find_redis_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        return self._find_by_name(resource_name)

    def create_redis_service(self, resource_name: str) -> SharedCoreResourceRecord:
        return self._create("redis", resource_name)

    def get_mail_relay_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        return self._get(resource_id)

    def find_mail_relay_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        return self._find_by_name(resource_name)

    def create_mail_relay_service(self, resource_name: str) -> SharedCoreResourceRecord:
        return self._create("postfix", resource_name)

    def get_litellm_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        return self._get(resource_id)

    def find_litellm_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        return self._find_by_name(resource_name)

    def create_litellm_service(self, resource_name: str) -> SharedCoreResourceRecord:
        return self._create("litellm", resource_name)

    def get_casdoor_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        return self._get(resource_id)

    def find_casdoor_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        return self._find_by_name(resource_name)

    def create_casdoor_service(self, resource_name: str) -> SharedCoreResourceRecord:
        return self._create("casdoor", resource_name)

    def ensure_postgres_allocations(self, allocations: tuple[SharedPostgresAllocation, ...]) -> None:
        self.ensured_allocations = allocations


def test_reconcile_dry_run_schedules_casdoor_creation_with_planned_id() -> None:
    desired = resolve_desired_state(_desired_env())
    assert desired.shared_core.casdoor is not None
    backend = FakeSharedCoreBackend()

    phase = reconcile_shared_core(
        dry_run=True,
        desired_state=desired,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )

    assert phase.result.outcome == "plan_only"
    assert phase.result.casdoor is not None
    assert phase.result.casdoor.action == "create"
    assert phase.result.casdoor.resource_id == f"planned:{desired.shared_core.casdoor.service_name}"
    assert phase.casdoor_resource_id is None
    assert backend.created_names == []


def test_reconcile_applies_casdoor_and_ensures_its_postgres_allocation() -> None:
    desired = resolve_desired_state(_desired_env())
    casdoor = desired.shared_core.casdoor
    litellm = desired.shared_core.litellm
    assert casdoor is not None and litellm is not None
    backend = FakeSharedCoreBackend()

    phase = reconcile_shared_core(
        dry_run=False,
        desired_state=desired,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )

    assert phase.result.outcome == "applied"
    assert phase.result.casdoor is not None
    assert phase.result.casdoor.action == "create"
    assert phase.casdoor_resource_id == "casdoor-1"
    assert desired.shared_core.postgres is not None
    assert backend.created_names == [
        desired.shared_core.network_name,
        desired.shared_core.postgres.service_name,
        litellm.service_name,
        casdoor.service_name,
    ]
    # The casdoor allocation rides the same provisioning lane as LiteLLM's.
    assert backend.ensured_allocations == (litellm.postgres, casdoor.postgres)


def test_build_shared_core_ledger_emits_and_replaces_casdoor_row() -> None:
    existing_ledger = OwnershipLedger(
        format_version=1,
        resources=(
            OwnedResource(
                resource_type="shared_core_network",
                resource_id="network-1",
                scope="stack:wizard-stack:shared-network",
            ),
            OwnedResource(
                resource_type=SHARED_CASDOOR_RESOURCE_TYPE,
                resource_id="dokploy-compose:stale:casdoor",
                scope="stack:wizard-stack:shared-casdoor",
            ),
        ),
    )

    ledger = build_shared_core_ledger(
        existing_ledger=existing_ledger,
        stack_name="wizard-stack",
        network_resource_id="network-1",
        postgres_resource_id=None,
        redis_resource_id=None,
        mail_relay_resource_id=None,
        litellm_resource_id=None,
        casdoor_resource_id="dokploy-compose:cmp-9:casdoor",
    )

    casdoor_rows = [r for r in ledger.resources if r.resource_type == SHARED_CASDOOR_RESOURCE_TYPE]
    assert len(casdoor_rows) == 1
    assert casdoor_rows[0].resource_id == "dokploy-compose:cmp-9:casdoor"
    assert casdoor_rows[0].scope == "stack:wizard-stack:shared-casdoor"
    # Unrelated rows survive the rebuild.
    assert any(r.resource_type == "shared_core_network" for r in ledger.resources)


def test_dokploy_backend_casdoor_locator_is_keyed_to_the_casdoor_kind(tmp_path: Path) -> None:
    plan = build_shared_core_plan(STACK, (), {"ROOT_DOMAIN": "example.com"})
    assert plan.casdoor is not None
    project = DokployProjectSummary(
        project_id="proj-1",
        name=STACK,
        environments=(
            DokployEnvironmentSummary(
                environment_id="env-1",
                name="production",
                is_default=True,
                composes=(
                    DokployComposeSummary(compose_id="cmp-1", name=plan.network_name, status="running"),
                ),
            ),
        ),
    )

    class _ListOnlyClient:
        def list_projects(self) -> tuple[DokployProjectSummary, ...]:
            return (project,)

    backend = DokploySharedCoreBackend(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        stack_name=STACK,
        plan=plan,
        client=_ListOnlyClient(),  # type: ignore[arg-type]
        state_dir=tmp_path / "state",
    )

    found = backend.find_casdoor_service_by_name(CASDOOR_SERVICE)
    assert found is not None
    assert found.resource_id == "dokploy-compose:cmp-1:casdoor"
    assert backend.find_casdoor_service_by_name("some-other-service") is None
    assert backend.get_casdoor_service("dokploy-compose:cmp-1:casdoor") is not None
    # A locator keyed to a different service kind never resolves casdoor.
    assert backend.get_casdoor_service("dokploy-compose:cmp-1:postgres") is None


# --- render -------------------------------------------------------------------


def _rendered_casdoor_compose(**render_kwargs: object) -> str:
    rendered = _render_compose_file(_casdoor_plan(), {}, {}, **render_kwargs)  # type: ignore[arg-type]
    return rendered.compose_file


def test_casdoor_compose_block_carries_the_documented_env_contract() -> None:
    compose = _rendered_casdoor_compose()

    assert f"  {CASDOOR_SERVICE}:\n    image: {DEFAULT_CASDOOR_IMAGE}:{DEFAULT_CASDOOR_IMAGE_TAG}\n" in compose
    assert '      RUNNING_IN_DOCKER: "true"\n' in compose
    assert '      driverName: "postgres"\n' in compose
    assert '      dbName: "openmerge_me_casdoor"\n' in compose
    assert '      httpport: "8000"\n' in compose
    assert '      runmode: "pro"\n' in compose
    assert '      origin: "https://auth.example.com"\n' in compose
    assert (
        f'      dataSourceName: "host={POSTGRES_SERVICE} port=5432 user=openmerge_me_casdoor'
        f" password=${{{CASDOOR_PASSWORD_ENV}:?{CASDOOR_PASSWORD_ENV} is required}}"
        ' dbname=openmerge_me_casdoor sslmode=disable"\n'
    ) in compose
    assert '      initAdminPassword: "${CASDOOR_INIT_ADMIN_PASSWORD:?CASDOOR_INIT_ADMIN_PASSWORD is required}"\n' in compose


def test_casdoor_compose_block_wires_routing_ports_and_volumes() -> None:
    compose = _rendered_casdoor_compose()

    assert f'traefik.http.routers.{CASDOOR_SERVICE}.rule: "Host(`auth.example.com`)"' in compose
    assert f'traefik.http.services.{CASDOOR_SERVICE}.loadbalancer.server.port: "8000"' in compose
    assert '      - "127.0.0.1:8000:8000"\n' in compose
    assert f"      - {CASDOOR_SERVICE}-data:/files\n" in compose
    assert f"    depends_on:\n      {POSTGRES_SERVICE}:\n        condition: service_started\n" in compose
    # The named volume lands in the top-level volumes block.
    assert f"  {CASDOOR_SERVICE}-data:\n" in compose


def test_casdoor_render_omits_the_block_without_a_plan_and_stays_deterministic() -> None:
    compose_off = _render_compose_file(build_shared_core_plan(STACK, (), {}), {}, {}).compose_file
    assert "casdoor" not in compose_off.lower()

    rendered_first = _render_compose_file(_casdoor_plan(), {}, {})
    rendered_second = _render_compose_file(_casdoor_plan(), {}, {})
    assert rendered_first == rendered_second


def test_casdoor_render_honors_the_image_pair_env_override() -> None:
    compose = _rendered_casdoor_compose(
        casdoor_env={"CASDOOR_IMAGE": "registry.example.local/idp/casdoor", "CASDOOR_IMAGE_TAG": "v4.20.0"}
    )

    assert "    image: registry.example.local/idp/casdoor:v4.20.0\n" in compose
    assert f"{DEFAULT_CASDOOR_IMAGE}:{DEFAULT_CASDOOR_IMAGE_TAG}" not in compose


def test_casdoor_render_publishes_its_env_specs_to_the_right_services() -> None:
    rendered = _render_compose_file(_casdoor_plan(), {}, {})
    env_specs = {spec.variable.name: spec for spec in rendered.env_specs}

    admin = env_specs["CASDOOR_INIT_ADMIN_PASSWORD"]
    assert admin.owner == "shared-core-casdoor"
    assert admin.target_services == (CASDOOR_SERVICE,)
    assert admin.required is True
    assert admin.variable.sensitive is True
    assert admin.variable.value == _shared_core_generated_secret(f"{CASDOOR_SERVICE}-admin-password")

    # The casdoor allocation password targets BOTH Postgres (role init) and
    # casdoor (DSN expansion), so the pair can never diverge between services.
    allocation = env_specs[CASDOOR_PASSWORD_ENV]
    assert allocation.owner == "shared-core-postgres"
    assert allocation.target_services == (POSTGRES_SERVICE, CASDOOR_SERVICE)
    assert allocation.variable.source == "openmerge-me-casdoor-postgres-password"


# --- upgrade ------------------------------------------------------------------


class FakeRegistry:
    def __init__(self, *, digests: dict[str, str | None] | None = None, tags: dict[str, tuple[str, ...]] | None = None) -> None:
        self.digests = digests or {}
        self.tags = tags or {}

    def _key(self, ref: Any) -> str:
        return f"{ref.registry}/{ref.repository}"

    def manifest_digest(self, ref: Any) -> str | None:
        return self.digests.get(f"{self._key(ref)}:{ref.tag}")

    def list_tags(self, ref: Any) -> tuple[str, ...] | None:
        return self.tags.get(self._key(ref))


class FakeProbe:
    def __init__(self, *, images: dict[str, str] | None = None) -> None:
        self.images = images or {}

    def service_image(self, service_name: str) -> str | None:
        return self.images.get(service_name)

    def container_id_for_service(self, service_name: str) -> str | None:
        return None

    def exec(
        self,
        container_id: str,
        argv: Sequence[str],
        env: Mapping[str, str] = {},
        timeout_seconds: int = 60,
    ) -> tuple[int, str, str] | None:
        return None

    def list_container_names(self) -> tuple[str, ...]:
        return ()


CASDOOR_REPO = "registry-1.docker.io/casbin/casdoor"


def _bump_state_dir(tmp_path: Path, pin_tag: str | None = None) -> Path:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    if pin_tag is not None:
        write_casdoor_image_pin(
            state_dir,
            CasdoorImagePin(
                format_version=STATE_FORMAT_VERSION,
                image=DEFAULT_CASDOOR_IMAGE,
                tag=pin_tag,
                updated_at="2026-12-09T00:00:00+00:00",
            ),
        )
    return state_dir


def test_casdoor_effective_pin_resolves_state_pin_over_env_over_default(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"

    effective = casdoor_effective_pin(casdoor_env={}, state_dir=state_dir)
    assert effective == {"image": DEFAULT_CASDOOR_IMAGE, "tag": DEFAULT_CASDOOR_IMAGE_TAG, "source": "default"}

    effective = casdoor_effective_pin(casdoor_env={"CASDOOR_IMAGE_TAG": "v4.30.0"}, state_dir=state_dir)
    assert effective["tag"] == "v4.30.0"
    assert effective["source"] == "env"

    write_casdoor_image_pin(
        state_dir,
        CasdoorImagePin(
            format_version=STATE_FORMAT_VERSION,
            image="registry.example.local/idp/casdoor",
            tag="v4.31.0",
            updated_at="2026-12-09T00:00:00+00:00",
        ),
    )
    effective = casdoor_effective_pin(casdoor_env={"CASDOOR_IMAGE_TAG": "v4.30.0"}, state_dir=state_dir)
    assert effective["image"] == "registry.example.local/idp/casdoor"
    assert effective["tag"] == "v4.31.0"
    assert effective["source"] == "state-pin"
    assert effective["updated_at"] == "2026-12-09T00:00:00+00:00"


def test_casdoor_tag_sort_key_orders_releases_and_rejects_non_semver() -> None:
    tags = ["v4.35.1", "v4.34.0", "v4.35.0"]
    assert sorted(tags, key=lambda tag: casdoor_tag_sort_key(tag) or (0, 0, 0, 0, ())) == [
        "v4.34.0",
        "v4.35.0",
        "v4.35.1",
    ]

    assert casdoor_tag_sort_key("latest") is None
    assert casdoor_tag_sort_key("v4") is None
    assert casdoor_tag_sort_key("v4.35") is None
    # Suffixed tags DO match: a plain release outranks any qualifier of the
    # same version, and purely numeric qualifier segments compare numerically
    # (measured: a mixed segment like "rc10" falls back to lexicographic order,
    # so "rc10" < "rc9" — the drift report only surfaces plain vX.Y.Z tags).
    suffixed = casdoor_tag_sort_key("v4.35.0-stable")
    plain = casdoor_tag_sort_key("v4.35.0")
    assert suffixed is not None and plain is not None
    assert suffixed < plain
    rc_10 = casdoor_tag_sort_key("v4.35.0-rc.10")
    rc_9 = casdoor_tag_sort_key("v4.35.0-rc.9")
    assert rc_10 is not None and rc_9 is not None
    assert rc_10 > rc_9


def test_casdoor_image_pin_document_round_trips_at_mode_0600(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    assert load_casdoor_image_pin(state_dir) is None

    pin = CasdoorImagePin(
        format_version=STATE_FORMAT_VERSION,
        image=DEFAULT_CASDOOR_IMAGE,
        tag="v4.36.0",
        updated_at="2026-12-09T00:00:00+00:00",
    )
    write_casdoor_image_pin(state_dir, pin)

    path = state_dir / "casdoor-image-pin.json"
    assert path.exists()
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert load_casdoor_image_pin(state_dir) == pin


def test_apply_casdoor_image_pin_to_env_rewrites_the_pair(tmp_path: Path) -> None:
    state_dir = _bump_state_dir(tmp_path, "v4.36.0")

    env = {"CASDOOR_IMAGE_TAG": "v4.30.0"}
    assert apply_casdoor_image_pin_to_env(casdoor_env=dict(env), state_dir=tmp_path / "missing") == env

    effective = apply_casdoor_image_pin_to_env(casdoor_env=dict(env), state_dir=state_dir)
    assert effective["CASDOOR_IMAGE"] == DEFAULT_CASDOOR_IMAGE
    assert effective["CASDOOR_IMAGE_TAG"] == "v4.36.0"


def test_resolve_casdoor_bump_plan_gates_the_transition(tmp_path: Path) -> None:
    desired = resolve_desired_state(_desired_env())
    registry = FakeRegistry(
        digests={
            f"{CASDOOR_REPO}:v4.36.0": FAKE_SHA_B,
            f"{CASDOOR_REPO}:v5.0.0": FAKE_SHA_A,
        }
    )

    plan = resolve_casdoor_bump_plan(
        desired_state=desired,
        casdoor_env={},
        state_dir=_bump_state_dir(tmp_path),
        registry=registry,
        target_tag="v4.36.0",
        allow_major=False,
    )
    assert plan == {
        "image": DEFAULT_CASDOOR_IMAGE,
        "previous_pin_source": "default",
        "previous_tag": DEFAULT_CASDOOR_IMAGE_TAG,
        "registry_digest": FAKE_SHA_B,
        "target_tag": "v4.36.0",
    }

    with pytest.raises(UpgradeError, match="no Casdoor shared-core service"):
        resolve_casdoor_bump_plan(
            desired_state=resolve_desired_state(_desired_env(CASDOOR_ENABLED="0")),
            casdoor_env={},
            state_dir=_bump_state_dir(tmp_path / "off"),
            registry=registry,
            target_tag="v4.36.0",
            allow_major=False,
        )

    with pytest.raises(UpgradeError, match="not a Casdoor release tag"):
        resolve_casdoor_bump_plan(
            desired_state=desired,
            casdoor_env={},
            state_dir=_bump_state_dir(tmp_path),
            registry=registry,
            target_tag="latest",
            allow_major=False,
        )

    with pytest.raises(UpgradeError, match="no manifest"):
        resolve_casdoor_bump_plan(
            desired_state=desired,
            casdoor_env={},
            state_dir=_bump_state_dir(tmp_path),
            registry=registry,
            target_tag="v4.99.0",
            allow_major=False,
        )

    with pytest.raises(UpgradeError, match="--allow-major"):
        resolve_casdoor_bump_plan(
            desired_state=desired,
            casdoor_env={},
            state_dir=_bump_state_dir(tmp_path),
            registry=registry,
            target_tag="v5.0.0",
            allow_major=False,
        )

    major = resolve_casdoor_bump_plan(
        desired_state=desired,
        casdoor_env={},
        state_dir=_bump_state_dir(tmp_path),
        registry=registry,
        target_tag="v5.0.0",
        allow_major=True,
    )
    assert major["target_tag"] == "v5.0.0"
    assert set(major) == {"image", "previous_pin_source", "previous_tag", "registry_digest", "target_tag"}


def test_apply_casdoor_pin_writes_document_and_clears_shared_core_hash(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    desired = resolve_desired_state(_desired_env())
    persist_install_scaffold(state_dir, _desired_env(), desired)
    applied = load_state_dir(state_dir).applied_state
    assert applied is not None
    write_applied_checkpoint(
        state_dir,
        AppliedStateCheckpoint(
            format_version=applied.format_version,
            desired_state_fingerprint=applied.desired_state_fingerprint,
            completed_steps=applied.completed_steps,
            compose_artifact_hashes={
                desired.shared_core.network_name: ComposeArtifactHashState(
                    service_id=desired.shared_core.network_name,
                    rendered_compose_sha256="c" * 64,
                ),
                "wizard-stack-moodle": ComposeArtifactHashState(
                    service_id="wizard-stack-moodle",
                    rendered_compose_sha256="d" * 64,
                ),
            },
            lifecycle_checkpoint_contract_version=applied.lifecycle_checkpoint_contract_version,
        ),
    )

    pin = apply_casdoor_pin(
        state_dir=state_dir,
        plan={"image": DEFAULT_CASDOOR_IMAGE, "target_tag": "v4.36.0", "registry_digest": FAKE_SHA_B},
        desired_state=desired,
    )

    assert pin.tag == "v4.36.0"
    assert load_casdoor_image_pin(state_dir) == pin
    assert oct((state_dir / "casdoor-image-pin.json").stat().st_mode & 0o777) == "0o600"
    updated = load_state_dir(state_dir).applied_state
    assert updated is not None
    # Only the shared-core compose hash is cleared; other packs stay noop-skippable.
    assert desired.shared_core.network_name not in updated.compose_artifact_hashes
    assert "wizard-stack-moodle" in updated.compose_artifact_hashes


def test_drift_report_casdoor_section_tracks_registry_newest(tmp_path: Path) -> None:
    desired = resolve_desired_state(_desired_env())
    registry = FakeRegistry(
        digests={f"{CASDOOR_REPO}:v4.35.0": FAKE_SHA_B},
        tags={CASDOOR_REPO: ("v4.34.0", "v4.35.0", "v4.36.0", "latest")},
    )
    probe = FakeProbe(images={"wizard-stack-shared-casdoor": f"casbin/casdoor:v4.35.0@{FAKE_SHA_A}"})

    report = build_upgrade_drift_report(
        desired_state=desired,
        litellm_env={},
        state_dir=tmp_path / "state",
        registry=registry,
        probe=probe,
    )

    casdoor = report["casdoor"]
    assert casdoor["pin_source"] == "default"
    assert casdoor["current_image"] == DEFAULT_CASDOOR_IMAGE
    assert casdoor["current_tag"] == DEFAULT_CASDOOR_IMAGE_TAG
    assert casdoor["newest_release_tag"] == "v4.36.0"
    assert casdoor["bump_available"] is True
    assert casdoor["major_bump"] is False
    assert casdoor["running_digest"] == FAKE_SHA_A
    assert casdoor["current_digest"] == FAKE_SHA_B

    by_service = {entry["service_name"]: entry for entry in report["images"]}
    assert by_service["wizard-stack-shared-casdoor"]["drift"] == "digest_stale"

    assert {
        "service_name": "wizard-stack-shared-casdoor",
        "pack": "shared-core",
        "component": "casdoor",
    } in managed_service_candidates(desired)


def test_drift_report_omits_casdoor_section_when_disabled(tmp_path: Path) -> None:
    report = build_upgrade_drift_report(
        desired_state=resolve_desired_state(_desired_env(CASDOOR_ENABLED="0")),
        litellm_env={},
        state_dir=tmp_path / "state",
        registry=FakeRegistry(),
        probe=FakeProbe(),
    )

    assert report["casdoor"] is None


# --- lifecycle changes ---------------------------------------------------------


def _applied_checkpoint(desired: DesiredState, completed_steps: tuple[str, ...]) -> AppliedStateCheckpoint:
    return AppliedStateCheckpoint(
        format_version=1,
        desired_state_fingerprint=desired.fingerprint(),
        completed_steps=completed_steps,
    )


_BASE_COMPLETED = ("preflight", "dokploy_bootstrap", "networking", "shared_core")


def _classify(existing_values: dict[str, str], requested_values: dict[str, str]) -> LifecyclePlan:
    existing_raw = _raw({"STACK_NAME": "wizard-stack", **existing_values})
    requested_raw = _raw({"STACK_NAME": "wizard-stack", **requested_values})
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)
    # ADR 0029: the Access phase is always applicable, so a converged
    # checkpoint names it even when the box never had OTP emails.
    completed = (*_BASE_COMPLETED, "cloudflare_access")
    return classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=_applied_checkpoint(existing_desired, completed),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )


@pytest.mark.parametrize(
    ("key", "old_value", "new_value"),
    [
        ("CASDOOR_IMAGE", DEFAULT_CASDOOR_IMAGE, "registry.example.local/idp/casdoor"),
        ("CASDOOR_IMAGE_TAG", DEFAULT_CASDOOR_IMAGE_TAG, "v4.36.0"),
    ],
)
def test_modify_casdoor_image_pair_change_reruns_shared_core_only(key: str, old_value: str, new_value: str) -> None:
    # The image pair is resolved at render time, so the image keys alone must
    # not touch networking — only the shared_core compose re-render.
    plan = _classify({"ROOT_DOMAIN": "example.com", key: old_value}, {"ROOT_DOMAIN": "example.com", key: new_value})

    assert plan.mode == "modify"
    assert plan.phases_to_run == ("shared_core",)
    assert plan.start_phase == "shared_core"


@pytest.mark.parametrize("key", ["CASDOOR_ENABLED", "CASDOOR_SUBDOMAIN"])
def test_modify_casdoor_identity_keys_rerun_networking_access_and_shared_core(key: str) -> None:
    old_value = "0" if key == "CASDOOR_ENABLED" else "auth"
    new_value = "1" if key == "CASDOOR_ENABLED" else "login"
    plan = _classify(
        {"ROOT_DOMAIN": "example.com", key: old_value, "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com"},
        {"ROOT_DOMAIN": "example.com", key: new_value, "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com"},
    )

    assert plan.mode == "modify"
    assert plan.phases_to_run == ("networking", "shared_core", "cloudflare_access")
    assert plan.start_phase == "networking"


def test_modify_casdoor_projection_only_drift_schedules_shared_core() -> None:
    # A box installed before ADR 0020 converges the identity provider on a
    # plain modify with zero env changes: the ONLY diff is the new plan
    # projection appearing in the requested desired state.
    requested_raw = _desired_env()
    requested_desired = resolve_desired_state(requested_raw)
    assert requested_desired.shared_core.casdoor is not None
    # The stored desired state predates ADR 0020: same env, no casdoor projection.
    existing_desired = replace(
        requested_desired,
        shared_core=replace(requested_desired.shared_core, casdoor=None),
    )
    assert existing_desired.shared_core.casdoor is None

    plan = classify_modify_request(
        existing_raw=requested_raw,
        existing_desired=existing_desired,
        existing_applied=_applied_checkpoint(
            existing_desired, (*_BASE_COMPLETED, "cloudflare_access")
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert plan.raw_equivalent is True
    assert plan.desired_equivalent is False
    assert plan.phases_to_run == ("shared_core",)
    assert plan.start_phase == "shared_core"


def test_casdoor_shared_config_env_key_contract() -> None:
    # Rung E widened the set: every seed-lane input re-runs shared_core, where
    # the seed lane converges the corresponding Casdoor row.
    assert _CASDOOR_SHARED_CONFIG_ENV_KEYS == {
        "CASDOOR_ENABLED",
        "CASDOOR_IMAGE",
        "CASDOOR_IMAGE_TAG",
        "CASDOOR_SUBDOMAIN",
        "CASDOOR_SMTP_HOST",
        "CASDOOR_SMTP_PORT",
        "CASDOOR_SMTP_USERNAME",
        "CASDOOR_SMTP_PASSWORD",
        "CASDOOR_SMTP_FROM_ADDRESS",
        "CASDOOR_GOOGLE_CLIENT_ID",
        "CASDOOR_GOOGLE_CLIENT_SECRET",
        "CASDOOR_GITHUB_CLIENT_ID",
        "CASDOOR_GITHUB_CLIENT_SECRET",
        "CASDOOR_REQUIRE_MFA",
        # ADR 0020 front-door addendum: the one-line posture flip re-runs the
        # seed (app rows carry the signin-session pair under it).
        "CASDOOR_FRONT_DOOR",
        # ADR 0020 directive addendum: the door-off LiteLLM login opt-in is a
        # seed-lane input (it gates the app-litellm row) with a shared-core
        # render consumer and an Access-gate consequence.
        "LITELLM_SSO_ENABLED",
    }
    # The human admin password rides the seed's server-wins doctrine: after the
    # first seed it lives in Casdoor, so DOKPLOY_ADMIN_PASSWORD never forces a
    # reseed pass.
    assert "DOKPLOY_ADMIN_PASSWORD" not in _CASDOOR_SHARED_CONFIG_ENV_KEYS


# --- networking -----------------------------------------------------------------


def test_public_hostnames_include_the_casdoor_console_hostname() -> None:
    desired = resolve_desired_state(_desired_env())

    hostnames = _public_hostnames(desired)

    assert hostnames["casdoor"] == "auth.example.com"
    assert hostnames["dokploy"] == "dokploy.example.com"


def test_public_hostnames_reject_casdoor_hostname_collision() -> None:
    desired = resolve_desired_state(_desired_env())
    colliding = replace(desired, hostnames={**desired.hostnames, "idp": "auth.example.com"})

    with pytest.raises(CloudflareError, match="collides with the 'idp' hostname"):
        _public_hostnames(colliding)


def test_public_hostnames_omit_casdoor_when_the_service_is_disabled() -> None:
    desired = resolve_desired_state(_desired_env(CASDOOR_ENABLED="0"))

    assert "casdoor" not in _public_hostnames(desired)


def test_public_hostnames_publish_the_casdoor_console_alongside_the_litellm_admin() -> None:
    """ADR 0029: the Access gate is gone, but the DNS lane still publishes
    both identity surfaces — casdoor rides desired hostnames, the LiteLLM
    admin hostname is injected by the planner."""
    raw = _desired_env(CLOUDFLARE_ACCESS_OTP_EMAILS="owner@example.com")
    desired = resolve_desired_state(raw)

    hostnames = _public_hostnames(
        desired,
        litellm_admin_hostname=resolve_litellm_admin_hostname(
            raw_env=raw, desired_state=desired
        ),
    )

    assert hostnames["casdoor"] == "auth.example.com"
    assert hostnames["litellm-admin"] == "litellm.example.com"

    disabled_raw = _desired_env(CASDOOR_ENABLED="0")
    disabled = resolve_desired_state(disabled_raw)
    disabled_hostnames = _public_hostnames(
        disabled,
        litellm_admin_hostname=resolve_litellm_admin_hostname(
            raw_env=disabled_raw, desired_state=disabled
        ),
    )
    assert "casdoor" not in disabled_hostnames
    assert disabled_hostnames["litellm-admin"] == "litellm.example.com"



