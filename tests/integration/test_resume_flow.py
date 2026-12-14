# pyright: reportMissingImports=false

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from dokploy_wizard.cli import run_install_flow
from dokploy_wizard.networking import (
    CloudflareAccessApplication,
    CloudflareDnsRecord,
)
from dokploy_wizard.packs.headscale import HeadscaleError, HeadscaleResourceRecord
from dokploy_wizard.state import load_state_dir

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"


@dataclass
class FakeDokployBackend:
    healthy_before_install: bool = True
    healthy_after_install: bool = True
    install_calls: int = 0

    def is_healthy(self) -> bool:
        return (
            self.healthy_before_install if self.install_calls == 0 else self.healthy_after_install
        )

    def install(self) -> None:
        self.install_calls += 1


@dataclass
class FakeCloudflareBackend:
    dns_records: dict[str, CloudflareDnsRecord] = field(default_factory=dict)
    access_apps: dict[str, CloudflareAccessApplication] = field(default_factory=dict)
    deleted_access_providers: list[str] = field(default_factory=list)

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

    def delete_access_identity_provider(self, account_id: str, provider_id: str) -> None:
        del account_id
        self.deleted_access_providers.append(provider_id)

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
            resource_id="resume-headscale-service",
            resource_name=resource_name,
        )
        return self.existing_service

    def check_health(self, *, service: HeadscaleResourceRecord, url: str) -> bool:
        del service, url
        return self.health_ok


def test_resume_uses_persisted_phase_prefix_after_failure(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    networking_backend = FakeCloudflareBackend()
    failing_headscale = FakeHeadscaleBackend(health_ok=False)

    try:
        run_install_flow(
            env_file=FIXTURES_DIR / "headscale.env",
            state_dir=state_dir,
            dry_run=False,
            bootstrap_backend=FakeDokployBackend(),
            networking_backend=networking_backend,
            headscale_backend=failing_headscale,
        )
    except HeadscaleError:
        pass
    else:
        raise AssertionError("Expected the first install attempt to fail during headscale health.")

    loaded_after_failure = load_state_dir(state_dir)
    assert loaded_after_failure.applied_state is not None
    assert loaded_after_failure.applied_state.completed_steps == (
        "preflight",
        "dokploy_bootstrap",
        "networking",
        "shared_core",
    )

    successful_headscale = FakeHeadscaleBackend(health_ok=True)
    summary = run_install_flow(
        env_file=FIXTURES_DIR / "headscale.env",
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=FakeDokployBackend(),
        networking_backend=networking_backend,
        headscale_backend=successful_headscale,
    )

    loaded_after_resume = load_state_dir(state_dir)
    assert summary["lifecycle"]["mode"] == "resume"
    assert summary["lifecycle"]["start_phase"] == "headscale"
    assert summary["networking"]["outcome"] == "already_present"
    assert summary["headscale"]["outcome"] == "applied"
    assert successful_headscale.create_calls == 1
    assert loaded_after_resume.applied_state is not None
    assert loaded_after_resume.applied_state.completed_steps == (
        "preflight",
        "dokploy_bootstrap",
        "networking",
        "shared_core",
        "headscale",
        "cloudflare_access",  # ADR 0029 teardown lane, always LAST
    )
