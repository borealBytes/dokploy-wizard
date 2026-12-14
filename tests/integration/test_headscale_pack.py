# ruff: noqa: E501
# pyright: reportMissingImports=false

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from dokploy_wizard.cli import run_install_flow
from dokploy_wizard.core import SharedCoreResourceRecord
from dokploy_wizard.dokploy import (
    DokployComposeRecord,
    DokployComposeSummary,
    DokployCreatedProject,
    DokployDeployResult,
    DokployEnvironmentSummary,
    DokployHeadscaleBackend,
    DokployProjectSummary,
)
from dokploy_wizard.networking import (
    CloudflareAccessApplication,
    CloudflareDnsRecord,
)
from dokploy_wizard.packs.headscale import HeadscaleError, HeadscaleResourceRecord
from dokploy_wizard.state import RawEnvInput, load_state_dir

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"


@dataclass
class FakeDokployBackend:
    healthy_before_install: bool
    healthy_after_install: bool
    install_calls: int = 0

    def is_healthy(self) -> bool:
        if self.install_calls == 0:
            return self.healthy_before_install
        return self.healthy_after_install

    def install(self) -> None:
        self.install_calls += 1


@dataclass
class FakeCloudflareBackend:
    dns_records: dict[str, CloudflareDnsRecord] = field(default_factory=dict)
    access_apps: dict[str, CloudflareAccessApplication] = field(default_factory=dict)

    def validate_account_access(self, account_id: str) -> None:
        del account_id

    def validate_zone_access(self, zone_id: str) -> None:
        del zone_id

    def ensure_always_use_https(self, zone_id: str) -> bool:
        if not hasattr(self, "always_use_https_calls"):
            self.always_use_https_calls: list[str] = []
        self.always_use_https_calls.append(zone_id)
        return False

    def list_dns_records(
        self,
        zone_id: str,
        *,
        hostname: str,
        record_type: str,
        content: str | None,
    ) -> tuple[CloudflareDnsRecord, ...]:
        del zone_id, record_type
        record = self.dns_records.get(hostname)
        if record is None:
            return ()
        if content is not None and record.content != content:
            return ()
        return (record,)

    def create_dns_record(
        self,
        zone_id: str,
        *,
        hostname: str,
        content: str,
        proxied: bool,
        record_type: str = "CNAME",
    ) -> CloudflareDnsRecord:
        del zone_id
        record = CloudflareDnsRecord(
            record_id=f"dns-{hostname}",
            name=hostname,
            record_type=record_type,
            content=content,
            proxied=proxied,
        )
        self.dns_records[hostname] = record
        return record
    def update_dns_record(
        self,
        zone_id: str,
        *,
        record_id: str,
        hostname: str,
        content: str,
        proxied: bool,
        record_type: str = "CNAME",
    ) -> CloudflareDnsRecord:
        del zone_id
        record = CloudflareDnsRecord(
            record_id=record_id,
            name=hostname,
            record_type=record_type,
            content=content,
            proxied=proxied,
        )
        self.dns_records[hostname] = record
        return record

    def find_access_application_by_domain(
        self, account_id: str, domain: str
    ) -> CloudflareAccessApplication | None:
        del account_id
        return self.access_apps.get(domain)

@dataclass
class FakeSharedCoreBackend:
    network: SharedCoreResourceRecord | None = None
    postgres: SharedCoreResourceRecord | None = None
    litellm: SharedCoreResourceRecord | None = None
    casdoor: SharedCoreResourceRecord | None = None

    def get_network(self, resource_id: str) -> SharedCoreResourceRecord | None:
        if self.network is not None and self.network.resource_id == resource_id:
            return self.network
        return None

    def find_network_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        if self.network is not None and self.network.resource_name == resource_name:
            return self.network
        return None

    def create_network(self, resource_name: str) -> SharedCoreResourceRecord:
        self.network = SharedCoreResourceRecord(
            resource_id="shared-network-1",
            resource_name=resource_name,
        )
        return self.network

    def get_postgres_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        if self.postgres is not None and self.postgres.resource_id == resource_id:
            return self.postgres
        return None

    def find_postgres_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        if self.postgres is not None and self.postgres.resource_name == resource_name:
            return self.postgres
        return None

    def create_postgres_service(self, resource_name: str) -> SharedCoreResourceRecord:
        self.postgres = SharedCoreResourceRecord(
            resource_id="shared-postgres-1",
            resource_name=resource_name,
        )
        return self.postgres

    def get_redis_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        del resource_id
        return None

    def find_redis_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        del resource_name
        return None

    def create_redis_service(self, resource_name: str) -> SharedCoreResourceRecord:
        raise AssertionError(f"Headscale should not provision redis: {resource_name}")

    def get_mail_relay_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        del resource_id
        return None

    def find_mail_relay_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        del resource_name
        return None

    def create_mail_relay_service(self, resource_name: str) -> SharedCoreResourceRecord:
        raise AssertionError(f"Headscale should not provision mail relay: {resource_name}")

    def get_litellm_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        if self.litellm is not None and self.litellm.resource_id == resource_id:
            return self.litellm
        return None

    def find_litellm_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        if self.litellm is not None and self.litellm.resource_name == resource_name:
            return self.litellm
        return None

    def create_litellm_service(self, resource_name: str) -> SharedCoreResourceRecord:
        self.litellm = SharedCoreResourceRecord(
            resource_id="shared-litellm-1",
            resource_name=resource_name,
        )
        return self.litellm

    def get_casdoor_service(self, resource_id: str) -> SharedCoreResourceRecord | None:
        if self.casdoor is not None and self.casdoor.resource_id == resource_id:
            return self.casdoor
        return None

    def find_casdoor_service_by_name(self, resource_name: str) -> SharedCoreResourceRecord | None:
        if self.casdoor is not None and self.casdoor.resource_name == resource_name:
            return self.casdoor
        return None

    def create_casdoor_service(self, resource_name: str) -> SharedCoreResourceRecord:
        self.casdoor = SharedCoreResourceRecord(
            resource_id="shared-casdoor-1",
            resource_name=resource_name,
        )
        return self.casdoor


@dataclass
class FakeHeadscaleBackend:
    existing_service: HeadscaleResourceRecord | None = None
    health_ok: bool = True
    create_calls: int = 0

    def get_service(self, resource_id: str) -> HeadscaleResourceRecord | None:
        if self.existing_service is not None and self.existing_service.resource_id == resource_id:
            return self.existing_service
        return None

    def find_service_by_name(self, resource_name: str) -> HeadscaleResourceRecord | None:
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
    ) -> HeadscaleResourceRecord:
        del hostname, secret_refs
        self.create_calls += 1
        self.existing_service = HeadscaleResourceRecord(
            resource_id="headscale-service-1",
            resource_name=resource_name,
        )
        return self.existing_service

    def check_health(self, *, service: HeadscaleResourceRecord, url: str) -> bool:
        del service, url
        return self.health_ok


@dataclass
class FakeDokployApiClient:
    projects: list[DokployProjectSummary] = field(default_factory=list)
    create_project_calls: int = 0
    create_compose_calls: int = 0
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
        return DokployComposeRecord(compose_id=compose_id, name="wizard-stack-headscale")

    def deploy_compose(
        self, *, compose_id: str, title: str | None, description: str | None
    ) -> DokployDeployResult:
        del title, description
        self.deploy_calls += 1
        return DokployDeployResult(success=True, compose_id=compose_id, message="queued")


def test_install_reconciles_headscale_and_persists_runtime_ledger(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    summary = run_install_flow(
        env_file=FIXTURES_DIR / "headscale.env",
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=FakeCloudflareBackend(),
        shared_core_backend=FakeSharedCoreBackend(),
        headscale_backend=FakeHeadscaleBackend(),
    )

    loaded_state = load_state_dir(state_dir)

    assert summary["shared_core"]["outcome"] == "applied"
    assert summary["headscale"]["outcome"] == "applied"
    assert summary["headscale"]["hostname"] == "headscale.example.com"
    assert summary["headscale"]["service"]["resource_name"] == "headscale-stack-headscale"
    assert summary["headscale"]["health_check"]["passed"] is True
    assert loaded_state.applied_state is not None
    assert loaded_state.applied_state.completed_steps == (
        "preflight",
        "dokploy_bootstrap",
        "networking",
        "shared_core",
        "headscale",
        "cloudflare_access",  # ADR 0029 teardown lane, always LAST
    )
    assert loaded_state.ownership_ledger is not None
    assert {
        (resource.resource_type, resource.scope)
        for resource in loaded_state.ownership_ledger.resources
    } == {
        ("cloudflare_dns_record", "zone:zone-123:dokploy.example.com"),
        ("cloudflare_dns_record", "zone:zone-123:*.example.com"),  # ADR 0029 B6 managed wildcard
        ("cloudflare_dns_record", "zone:zone-123:litellm.example.com"),
        ("cloudflare_dns_record", "zone:zone-123:auth.example.com"),
        ("cloudflare_dns_record", "zone:zone-123:headscale.example.com"),
        ("shared_core_network", "stack:headscale-stack:shared-network"),
        ("shared_core_postgres", "stack:headscale-stack:shared-postgres"),
        ("shared_core_litellm", "stack:headscale-stack:shared-litellm"),
        ("shared_core_casdoor", "stack:headscale-stack:shared-casdoor"),
        ("headscale_service", "stack:headscale-stack:headscale"),
    }


def test_install_reconciles_headscale_via_dokploy_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_dir = tmp_path / "state"
    client = FakeDokployApiClient()
    monkeypatch.setattr(
        "dokploy_wizard.dokploy.headscale._http_health_check",
        lambda url: url == "https://headscale.example.com/health",
    )
    monkeypatch.setattr(
        "dokploy_wizard.dokploy.headscale._docker_container_is_up",
        lambda service_name: service_name == "headscale-stack-headscale",
    )

    summary = run_install_flow(
        env_file=FIXTURES_DIR / "headscale.env",
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=FakeCloudflareBackend(),
        shared_core_backend=FakeSharedCoreBackend(),
        headscale_backend=DokployHeadscaleBackend(
            api_url="https://dokploy.example.com",
            api_key="dokp-key-123",
            state_dir=state_dir,
            stack_name="headscale-stack",
            hostname="headscale.example.com",
            client=client,
        ),
    )

    loaded_state = load_state_dir(state_dir)
    assert summary["headscale"]["outcome"] == "applied"
    assert summary["headscale"]["service"]["resource_id"] == "dokploy-compose:cmp-1:headscale"
    assert client.create_project_calls == 1
    assert client.create_compose_calls == 1
    assert client.deploy_calls == 1
    assert loaded_state.ownership_ledger is not None
    assert (
        "headscale_service",
        "stack:headscale-stack:headscale",
    ) in {
        (resource.resource_type, resource.scope)
        for resource in loaded_state.ownership_ledger.resources
    }


def test_install_rerun_reuses_owned_headscale_service(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    headscale_backend = FakeHeadscaleBackend()
    shared_core_backend = FakeSharedCoreBackend()
    run_install_flow(
        env_file=FIXTURES_DIR / "headscale.env",
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=FakeCloudflareBackend(),
        shared_core_backend=shared_core_backend,
        headscale_backend=headscale_backend,
    )

    summary = run_install_flow(
        env_file=FIXTURES_DIR / "headscale.env",
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=FakeCloudflareBackend(
            # ADR 0029 steady state: every wizard hostname is an unproxied
            # grey A on the box IPv4 (rerun must answer already_present).
            dns_records={
                "litellm.example.com": CloudflareDnsRecord(
                    record_id="dns-litellm.example.com",
                    name="litellm.example.com",
                    record_type="A",
                    content="203.0.113.9",
                    proxied=False,
                ),
                "dokploy.example.com": CloudflareDnsRecord(
                    record_id="dns-dokploy.example.com",
                    name="dokploy.example.com",
                    record_type="A",
                    content="203.0.113.9",
                    proxied=False,
                ),
                "headscale.example.com": CloudflareDnsRecord(
                    record_id="dns-headscale.example.com",
                    name="headscale.example.com",
                    record_type="A",
                    content="203.0.113.9",
                    proxied=False,
                ),
                "auth.example.com": CloudflareDnsRecord(
                    record_id="dns-auth.example.com",
                    name="auth.example.com",
                    record_type="A",
                    content="203.0.113.9",
                    proxied=False,
                ),
            },
        ),
        shared_core_backend=shared_core_backend,
        headscale_backend=headscale_backend,
    )

    assert summary["headscale"]["outcome"] == "already_present"
    assert summary["headscale"]["service"]["action"] == "reuse_owned"
    # ADR 0020 roster pass: reuse CONVERGES (see the matrix twin) — the
    # service is re-applied every reconcile; the noop guard keeps steady
    # state at a hash check.
    assert headscale_backend.create_calls == 3


def test_install_skips_headscale_when_explicitly_disabled(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    summary = run_install_flow(
        env_file=FIXTURES_DIR / "headscale.env",
        state_dir=state_dir,
        dry_run=False,
        raw_env=RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "headscale-stack",
                "ROOT_DOMAIN": "example.com",
                "VPS_HOST": "203.0.113.9",
                "ENABLE_HEADSCALE": "false",
                "HOST_OS_ID": "ubuntu",
                "HOST_OS_VERSION_ID": "24.04",
                "HOST_CPU_COUNT": "2",
                "HOST_MEMORY_GB": "4",
                "HOST_DISK_GB": "40",
                "HOST_DOCKER_INSTALLED": "true",
                "HOST_DOCKER_DAEMON_REACHABLE": "true",
                "HOST_PORT_80_IN_USE": "false",
                "HOST_PORT_443_IN_USE": "false",
                "HOST_PORT_3000_IN_USE": "false",
                "HOST_ENVIRONMENT": "local",
                "DOKPLOY_BOOTSTRAP_HEALTHY": "true",
                "CLOUDFLARE_API_TOKEN": "token-123",
                "CLOUDFLARE_ACCOUNT_ID": "account-123",
                "CLOUDFLARE_ZONE_ID": "zone-123",
            },
        ),
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=FakeCloudflareBackend(),
        shared_core_backend=FakeSharedCoreBackend(),
        headscale_backend=FakeHeadscaleBackend(),
    )

    loaded_state = load_state_dir(state_dir)

    assert summary["headscale"]["outcome"] == "not_run"
    assert loaded_state.ownership_ledger is not None
    assert all(
        resource.resource_type != "headscale_service"
        for resource in loaded_state.ownership_ledger.resources
    )


def test_install_fails_when_headscale_health_check_does_not_pass(tmp_path: Path) -> None:
    with pytest.raises(HeadscaleError, match="health check failed"):
        run_install_flow(
            env_file=FIXTURES_DIR / "headscale.env",
            state_dir=tmp_path / "state",
            dry_run=False,
            bootstrap_backend=FakeDokployBackend(True, True),
            networking_backend=FakeCloudflareBackend(),
            shared_core_backend=FakeSharedCoreBackend(),
            headscale_backend=FakeHeadscaleBackend(health_ok=False),
        )
