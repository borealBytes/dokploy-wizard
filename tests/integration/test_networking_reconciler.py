# pyright: reportMissingImports=false

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest

from dokploy_wizard import cli
from dokploy_wizard.cli import run_install_flow
from dokploy_wizard.networking import (
    CloudflareAccessApplication,
    CloudflareDnsRecord,
    CloudflareError,
)
from dokploy_wizard.packs.coder import CoderResourceRecord
from dokploy_wizard.packs.headscale import HeadscaleResourceRecord
from dokploy_wizard.packs.moodle import MoodleResourceRecord
from dokploy_wizard.preflight import HostFacts, PreflightCheck, PreflightReport, ResourceProfile
from dokploy_wizard.state import OwnedResource, load_state_dir
from tests.integration.test_matrix_pack import FakeMatrixBackend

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
class FakeCoderBackend:
    existing_service: CoderResourceRecord | None = None
    existing_data: CoderResourceRecord | None = None
    # Protocol member the engine harvests after the coder apply; the fake
    # installs no host units.
    apply_time_owned_resources: tuple[OwnedResource, ...] = ()

    def get_service(self, resource_id: str) -> CoderResourceRecord | None:
        if self.existing_service is not None and self.existing_service.resource_id == resource_id:
            return self.existing_service
        return None

    def find_service_by_name(self, resource_name: str) -> CoderResourceRecord | None:
        if (
            self.existing_service is not None
            and self.existing_service.resource_name == resource_name
        ):
            return self.existing_service
        return None

    def create_service(self, **kwargs: object) -> CoderResourceRecord:
        resource_name = str(kwargs["resource_name"])
        self.existing_service = CoderResourceRecord(
            resource_id="coder-service-1",
            resource_name=resource_name,
        )
        return self.existing_service

    def update_service(self, **kwargs: object) -> CoderResourceRecord:
        return self.create_service(**kwargs)

    def get_persistent_data(self, resource_id: str) -> CoderResourceRecord | None:
        if self.existing_data is not None and self.existing_data.resource_id == resource_id:
            return self.existing_data
        return None

    def find_persistent_data_by_name(self, resource_name: str) -> CoderResourceRecord | None:
        if self.existing_data is not None and self.existing_data.resource_name == resource_name:
            return self.existing_data
        return None

    def create_persistent_data(self, resource_name: str) -> CoderResourceRecord:
        self.existing_data = CoderResourceRecord(
            resource_id="coder-data-1",
            resource_name=resource_name,
        )
        return self.existing_data

    def check_health(self, *, service: CoderResourceRecord, url: str) -> bool:
        del service, url
        return True

    def ensure_application_ready(self) -> tuple[str, ...]:
        return ()


@dataclass
class FakeCloudflareBackend:
    account_ok: bool = True
    zone_ok: bool = True
    dns_records: dict[str, CloudflareDnsRecord] = field(default_factory=dict)
    access_apps: dict[str, CloudflareAccessApplication] = field(default_factory=dict)
    deleted_access_providers: list[str] = field(default_factory=list)
    create_dns_calls: int = 0
    ordered_certificate_hosts: list[tuple[str, ...]] = field(default_factory=list)

    def validate_account_access(self, account_id: str) -> None:
        if not self.account_ok:
            raise CloudflareError("account scope validation failed")

    def validate_zone_access(self, zone_id: str) -> None:
        if not self.zone_ok:
            raise CloudflareError("zone scope validation failed")

    def list_dns_records(
        self,
        zone_id: str,
        *,
        hostname: str,
        record_type: str,
        content: str | None,
    ) -> tuple[CloudflareDnsRecord, ...]:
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
        self.create_dns_calls += 1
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

    def ensure_always_use_https(self, zone_id: str) -> bool:
        if not hasattr(self, "always_use_https_calls"):
            self.always_use_https_calls: list[str] = []
        self.always_use_https_calls.append(zone_id)
        return False

    def find_access_application_by_domain(
        self, account_id: str, domain: str
    ) -> CloudflareAccessApplication | None:
        return self.access_apps.get(domain)

    def delete_access_identity_provider(self, account_id: str, provider_id: str) -> None:
        del account_id
        self.deleted_access_providers.append(provider_id)

@dataclass
class FakeHeadscaleBackend:
    existing_service: HeadscaleResourceRecord | None = None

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
        self.existing_service = HeadscaleResourceRecord(
            resource_id="headscale-service-1",
            resource_name=resource_name,
        )
        return self.existing_service

    def check_health(self, *, service: HeadscaleResourceRecord, url: str) -> bool:
        del service, url
        return True


def test_install_non_dry_run_reconciles_networking_and_persists_ledger(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    bootstrap_backend = FakeDokployBackend(healthy_before_install=True, healthy_after_install=True)
    networking_backend = FakeCloudflareBackend()

    summary = run_install_flow(
        env_file=FIXTURES_DIR / "cloudflare-valid.env",
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=bootstrap_backend,
        networking_backend=networking_backend,
        headscale_backend=FakeHeadscaleBackend(),
    )

    loaded_state = load_state_dir(state_dir)
    assert summary["networking"]["outcome"] == "applied"
    # ADR 0029: the first pass publishes grey A records — no tunnel is created.
    assert all(record["proxied"] is False and record["content"] == "203.0.113.9"
               for record in summary["networking"]["dns_records"])
    # dokploy, headscale, the LiteLLM admin hostname, the Casdoor IdP
    # hostname (ADR 0020: auth.<ROOT_DOMAIN> ships on every ROOT_DOMAIN box),
    # and the B6 zone wildcard (workspace-app hosts are single labels, so
    # *.<ROOT_DOMAIN> is managed on every apply).
    assert networking_backend.create_dns_calls == 5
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
        ("cloudflare_dns_record", "zone:zone-123:litellm.example.com"),
        ("cloudflare_dns_record", "zone:zone-123:headscale.example.com"),
        ("cloudflare_dns_record", "zone:zone-123:auth.example.com"),
        ("cloudflare_dns_record", "zone:zone-123:*.example.com"),
        ("shared_core_network", "stack:wizard-stack:shared-network"),
        ("shared_core_postgres", "stack:wizard-stack:shared-postgres"),
        ("shared_core_litellm", "stack:wizard-stack:shared-litellm"),
        ("shared_core_casdoor", "stack:wizard-stack:shared-casdoor"),
        ("headscale_service", "stack:wizard-stack:headscale"),
    }


def test_install_rerun_uses_ledger_owned_networking_resources(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    bootstrap_backend = FakeDokployBackend(healthy_before_install=True, healthy_after_install=True)
    first_networking_backend = FakeCloudflareBackend()
    headscale_backend = FakeHeadscaleBackend()
    run_install_flow(
        env_file=FIXTURES_DIR / "cloudflare-valid.env",
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=bootstrap_backend,
        networking_backend=first_networking_backend,
        headscale_backend=headscale_backend,
    )

    second_networking_backend = FakeCloudflareBackend(
        # ADR 0029 steady state: every wizard hostname is an unproxied grey A
        # on the box IPv4, so the rerun finds every ledger row in place.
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
                # ADR 0020's direct-DNS lane is now the ONLY lane.
                record_type="A",
                content="203.0.113.9",
                proxied=False,
            ),
            # ADR 0020: the first pass created a record for the Casdoor IdP
            # hostname too, so the rerun must find it owned in the zone.
            "auth.example.com": CloudflareDnsRecord(
                record_id="dns-auth.example.com",
                name="auth.example.com",
                record_type="A",
                content="203.0.113.9",
                proxied=False,
            ),
            # ADR 0029 B6: same posture for the managed zone wildcard.
            "*.example.com": CloudflareDnsRecord(
                record_id="dns-*.example.com",
                name="*.example.com",
                record_type="A",
                content="203.0.113.9",
                proxied=False,
            ),
        },
    )

    summary = run_install_flow(
        env_file=FIXTURES_DIR / "cloudflare-valid.env",
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=bootstrap_backend,
        networking_backend=second_networking_backend,
        headscale_backend=headscale_backend,
    )

    assert summary["networking"]["outcome"] == "already_present"
    assert {record["action"] for record in summary["networking"]["dns_records"]} == {"reuse_owned"}
    assert second_networking_backend.create_dns_calls == 0


def test_install_applies_access_only_for_the_litellm_admin_hostname(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    env_file = tmp_path / "access.env"
    env_file.write_text(
        "\n".join(
            [
                "STACK_NAME=wizard-stack",
                "ROOT_DOMAIN=example.com",
                "VPS_HOST=203.0.113.9",
                "DOKPLOY_BOOTSTRAP_MOCK_API_KEY=dokp-test-key",
                "ENABLE_MATRIX=true",
                "CLOUDFLARE_ACCESS_OTP_EMAILS=owner@example.com,ops@example.com",
                "HOST_OS_ID=ubuntu",
                "HOST_OS_VERSION_ID=24.04",
                "HOST_CPU_COUNT=6",
                "HOST_MEMORY_GB=12",
                "HOST_DISK_GB=150",
                "HOST_DOCKER_INSTALLED=true",
                "HOST_DOCKER_DAEMON_REACHABLE=true",
                "HOST_PORT_80_IN_USE=false",
                "HOST_PORT_443_IN_USE=false",
                "HOST_PORT_3000_IN_USE=false",
                "HOST_ENVIRONMENT=local",
                "DOKPLOY_BOOTSTRAP_HEALTHY=true",
                "CLOUDFLARE_API_TOKEN=token-123",
                "CLOUDFLARE_ACCOUNT_ID=account-123",
                "CLOUDFLARE_ZONE_ID=zone-123",
                "CLOUDFLARE_MOCK_ACCOUNT_OK=true",
                "CLOUDFLARE_MOCK_ZONE_OK=true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    backend = FakeCloudflareBackend()
    matrix_backend = FakeMatrixBackend()

    summary = run_install_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=backend,
        headscale_backend=FakeHeadscaleBackend(),
        matrix_backend=matrix_backend,
    )

    loaded_state = load_state_dir(state_dir)
    # ADR 0029: even an OTP-era env converges to a retired lane — the phase
    # sweeps, finds no wizard-owned or stale app, and reports skipped.
    assert summary["cloudflare_access"]["outcome"] == "skipped"
    assert summary["cloudflare_access"]["applications"] == []
    assert loaded_state.applied_state is not None
    assert loaded_state.applied_state.completed_steps == (
        "preflight",
        "dokploy_bootstrap",
        "networking",
        "shared_core",
        "matrix",
        "cloudflare_access",
    )
    assert loaded_state.ownership_ledger is not None
    # The Access ledger rows leave with the lane and never come back.
    assert not any(
        resource.resource_type.startswith("cloudflare_access")
        for resource in loaded_state.ownership_ledger.resources
    )


def test_install_keeps_pack_hostnames_out_of_access_while_public_by_dns_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _HealthyFakeMoodleBackend:
        def __init__(self) -> None:
            self._service: MoodleResourceRecord | None = None

        def get_service(self, resource_id: str) -> MoodleResourceRecord:
            return MoodleResourceRecord(resource_id=resource_id, resource_name=resource_id)

        def find_service_by_name(self, resource_name: str) -> MoodleResourceRecord | None:
            return self._service

        def create_service(self, *, resource_name: str, **kwargs: object) -> MoodleResourceRecord:
            self._service = MoodleResourceRecord(
                resource_id=resource_name, resource_name=resource_name
            )
            return self._service

        def update_service(
            self, *, resource_name: str, **kwargs: object
        ) -> MoodleResourceRecord:
            return self.create_service(resource_name=resource_name, **kwargs)

        def get_persistent_data(self, resource_id: str) -> MoodleResourceRecord:
            return MoodleResourceRecord(resource_id=resource_id, resource_name=resource_id)

        def find_persistent_data_by_name(self, resource_name: str) -> MoodleResourceRecord | None:
            return self._service

        def create_persistent_data(self, resource_name: str) -> MoodleResourceRecord:
            self._service = MoodleResourceRecord(
                resource_id=resource_name, resource_name=resource_name
            )
            return self._service

        def check_health(self, *, service: MoodleResourceRecord, url: str) -> bool:
            return True

        def ensure_application_ready(self) -> tuple[str, ...]:
            return ()

    monkeypatch.setattr(
        cli,
        "_build_moodle_backend",
        lambda **kwargs: cast(Any, _HealthyFakeMoodleBackend()),
    )
    state_dir = tmp_path / "state"
    env_file = tmp_path / "access-matrix-moodle.env"
    env_file.write_text(
        "\n".join(
            [
                "STACK_NAME=wizard-stack",
                "ROOT_DOMAIN=example.com",
                "VPS_HOST=203.0.113.9",
                "DOKPLOY_BOOTSTRAP_MOCK_API_KEY=dokp-test-key",
                "ENABLE_MATRIX=true",
                "ENABLE_MOODLE=true",
                "MOODLE_SUBDOMAIN=moodle",
                "CLOUDFLARE_ACCESS_OTP_EMAILS=owner@example.com,ops@example.com",
                "HOST_OS_ID=ubuntu",
                "HOST_OS_VERSION_ID=24.04",
                "HOST_CPU_COUNT=4",
                "HOST_MEMORY_GB=12",
                "HOST_DISK_GB=150",
                "HOST_DOCKER_INSTALLED=true",
                "HOST_DOCKER_DAEMON_REACHABLE=true",
                "HOST_PORT_80_IN_USE=false",
                "HOST_PORT_443_IN_USE=false",
                "HOST_PORT_3000_IN_USE=false",
                "HOST_ENVIRONMENT=local",
                "DOKPLOY_BOOTSTRAP_HEALTHY=true",
                "CLOUDFLARE_API_TOKEN=token-123",
                "CLOUDFLARE_ACCOUNT_ID=account-123",
                "CLOUDFLARE_ZONE_ID=zone-123",
                "CLOUDFLARE_MOCK_ACCOUNT_OK=true",
                "CLOUDFLARE_MOCK_ZONE_OK=true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    backend = FakeCloudflareBackend()
    matrix_backend = FakeMatrixBackend()

    summary = run_install_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=backend,
        headscale_backend=FakeHeadscaleBackend(),
        matrix_backend=matrix_backend,
    )

    dns_hostnames = [item["hostname"] for item in summary["networking"]["dns_records"]]
    assert "moodle.example.com" in dns_hostnames
    assert "matrix.example.com" in dns_hostnames
    # ADR 0029: nothing is gated — identity is Casdoor's, not Access's.
    assert summary["cloudflare_access"]["applications"] == []
    assert summary["cloudflare_access"]["outcome"] == "skipped"


def test_install_includes_coder_root_and_no_fee_wildcard_dns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "install.env"
    state_dir = tmp_path / "state"
    env_file.write_text(
        "\n".join(
            [
                "STACK_NAME=wizard-stack",
                "ROOT_DOMAIN=example.com",
                "VPS_HOST=203.0.113.9",
                "ENABLE_CODER=true",
                "CLOUDFLARE_API_TOKEN=token-123",
                "CLOUDFLARE_ACCOUNT_ID=account-123",
                "CLOUDFLARE_ZONE_ID=zone-123",
                "CLOUDFLARE_MOCK_ACCOUNT_OK=true",
                "CLOUDFLARE_MOCK_ZONE_OK=true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    backend = FakeCloudflareBackend()
    monkeypatch.setattr(
        cli,
        "_prepare_install_host_prerequisites",
        lambda **_: (None, None),
    )
    monkeypatch.setattr(
        cli,
        "_run_preflight_report",
        lambda **_: PreflightReport(
            host_facts=HostFacts(
                distribution_id="ubuntu",
                version_id="24.04",
                cpu_count=8,
                memory_gb=16,
                disk_gb=200,
                disk_path="/var/lib/docker",
                docker_installed=True,
                docker_daemon_reachable=True,
                ports_in_use=(),
                environment_classification="local",
                hostname="test-host",
            ),
            required_profile=ResourceProfile(
                name="Recommended",
                minimum_vcpu=4,
                minimum_memory_gb=8,
                minimum_disk_gb=100,
            ),
            checks=(PreflightCheck(name="preflight", status="pass", detail="ok"),),
            advisories=(),
        ),
    )
    monkeypatch.setattr(cli, "_ensure_dokploy_api_auth", lambda **kwargs: kwargs["raw_env"])
    monkeypatch.setattr(cli, "_qualify_dokploy_mutation_auth", lambda **kwargs: None)

    summary = run_install_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=backend,
        headscale_backend=FakeHeadscaleBackend(),
        coder_backend=FakeCoderBackend(),
    )

    dns_hostnames = [item["hostname"] for item in summary["networking"]["dns_records"]]

    assert "coder.example.com" in dns_hostnames
    assert "*.example.com" in dns_hostnames
    assert backend.ordered_certificate_hosts == []


def test_install_fails_closed_when_zone_scope_is_wrong(tmp_path: Path) -> None:
    with pytest.raises(CloudflareError, match="zone scope validation failed"):
        run_install_flow(
            env_file=FIXTURES_DIR / "cloudflare-valid.env",
            state_dir=tmp_path / "state",
            dry_run=False,
            bootstrap_backend=FakeDokployBackend(True, True),
            networking_backend=FakeCloudflareBackend(zone_ok=False),
            headscale_backend=FakeHeadscaleBackend(),
        )
