# ruff: noqa: E501
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from dokploy_wizard.core.planner import build_shared_core_plan
from dokploy_wizard.networking import (
    CloudflareAccessApplication,
    CloudflareAccessIdentityProvider,
    CloudflareAccessPolicy,
    CloudflareCertificatePack,
    CloudflareDnsRecord,
    CloudflareTunnel,
    reconcile_cloudflare_access,
    reconcile_networking,
)
from dokploy_wizard.networking.edge_https import EDGE_HTTPS_FILENAME
from dokploy_wizard.state import (
    DesiredState,
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
    resolve_desired_state,
)


@dataclass
class FakeCloudflareBackend:
    existing_tunnel: CloudflareTunnel | None = None
    access_provider: CloudflareAccessIdentityProvider | None = None
    access_apps: dict[str, CloudflareAccessApplication] = field(default_factory=dict)
    access_policies: dict[str, CloudflareAccessPolicy] = field(default_factory=dict)
    deleted_access_providers: list[str] = field(default_factory=list)
    dns_record_updates: list[tuple[str, str, str, str, bool]] = field(default_factory=list)
    dns_records: dict[str, CloudflareDnsRecord] = field(default_factory=dict)
    dns_deletions: list[tuple[str, str]] = field(default_factory=list)
    update_tunnel_configuration_calls: list[tuple[str, str, tuple[dict[str, object], ...]]] = field(
        default_factory=list
    )

    def validate_account_access(self, account_id: str) -> None:
        del account_id

    def validate_zone_access(self, zone_id: str) -> None:
        del zone_id

    def resolve_zone_id(self, account_id: str, zone_name: str) -> str | None:
        del account_id
        return f"resolved-{zone_name}"

    def get_tunnel(self, account_id: str, tunnel_id: str) -> CloudflareTunnel | None:
        del account_id
        if self.existing_tunnel is not None and self.existing_tunnel.tunnel_id == tunnel_id:
            return self.existing_tunnel
        return None

    def find_tunnel_by_name(self, account_id: str, tunnel_name: str) -> CloudflareTunnel | None:
        del account_id
        if self.existing_tunnel is not None and self.existing_tunnel.name == tunnel_name:
            return self.existing_tunnel
        return None

    def create_tunnel(self, account_id: str, tunnel_name: str) -> CloudflareTunnel:
        del account_id
        tunnel = CloudflareTunnel(tunnel_id="created-tunnel", name=tunnel_name)
        self.existing_tunnel = tunnel
        return tunnel

    def delete_tunnel(self, account_id: str, tunnel_id: str) -> None:
        del account_id, tunnel_id
        return None

    def get_tunnel_token(self, account_id: str, tunnel_id: str) -> str:
        del account_id
        return f"token-{tunnel_id}"

    def get_tunnel_configuration(
        self, account_id: str, tunnel_id: str
    ) -> tuple[dict[str, object], ...]:
        del account_id, tunnel_id
        return ()

    def update_tunnel_configuration(
        self, account_id: str, tunnel_id: str, ingress: tuple[dict[str, object], ...]
    ) -> None:
        self.update_tunnel_configuration_calls.append((account_id, tunnel_id, ingress))

    def list_dns_records(
        self,
        zone_id: str,
        *,
        hostname: str,
        record_type: str | None,
        content: str | None,
    ) -> tuple[CloudflareDnsRecord, ...]:
        del zone_id, record_type
        record = self.dns_records.get(hostname.lower())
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
        self.dns_record_updates.append((zone_id, record_id, hostname, content, proxied))
        return CloudflareDnsRecord(
            record_id=record_id,
            name=hostname,
            record_type=record_type,
            content=content,
            proxied=proxied,
        )

    def delete_dns_record(self, zone_id: str, *, record_id: str) -> None:
        self.dns_deletions.append((zone_id, record_id))
        for hostname, record in list(self.dns_records.items()):
            if record.record_id == record_id:
                del self.dns_records[hostname]

    def list_certificate_packs(self, zone_id: str) -> tuple[CloudflareCertificatePack, ...]:
        del zone_id
        return ()

    def order_advanced_certificate_pack(
        self, zone_id: str, *, hosts: tuple[str, ...]
    ) -> CloudflareCertificatePack:
        del zone_id, hosts
        raise AssertionError("advanced certificate ordering is not expected in this test")

    def get_access_identity_provider(
        self, account_id: str, provider_id: str
    ) -> CloudflareAccessIdentityProvider | None:
        del account_id
        if self.access_provider is not None and self.access_provider.provider_id == provider_id:
            return self.access_provider
        return None

    def find_access_identity_provider_by_name(
        self, account_id: str, name: str
    ) -> CloudflareAccessIdentityProvider | None:
        del account_id
        if self.access_provider is not None and self.access_provider.name == name:
            return self.access_provider
        return None

    def create_access_identity_provider(
        self, account_id: str, name: str
    ) -> CloudflareAccessIdentityProvider:
        del account_id
        self.access_provider = CloudflareAccessIdentityProvider(
            provider_id="otp-provider-1",
            name=name,
            provider_type="onetimepin",
        )
        return self.access_provider

    def get_access_application(
        self, account_id: str, app_id: str
    ) -> CloudflareAccessApplication | None:
        del account_id
        return next((item for item in self.access_apps.values() if item.app_id == app_id), None)

    def find_access_application_by_domain(
        self, account_id: str, domain: str
    ) -> CloudflareAccessApplication | None:
        del account_id
        return self.access_apps.get(domain)

    def create_access_application(
        self,
        account_id: str,
        *,
        name: str,
        domain: str,
        allowed_identity_provider_ids: tuple[str, ...],
    ) -> CloudflareAccessApplication:
        del account_id
        app = CloudflareAccessApplication(
            app_id=f"app-{domain}",
            name=name,
            domain=domain,
            app_type="self_hosted",
            allowed_identity_provider_ids=allowed_identity_provider_ids,
        )
        self.access_apps[domain] = app
        return app

    def get_access_policy(
        self, account_id: str, app_id: str, policy_id: str
    ) -> CloudflareAccessPolicy | None:
        del account_id, policy_id
        return self.access_policies.get(app_id)

    def find_access_policy_by_name(
        self, account_id: str, app_id: str, name: str
    ) -> CloudflareAccessPolicy | None:
        del account_id, name
        return self.access_policies.get(app_id)

    def create_access_policy(
        self,
        account_id: str,
        *,
        app_id: str,
        name: str,
        emails: tuple[str, ...],
    ) -> CloudflareAccessPolicy:
        del account_id
        policy = CloudflareAccessPolicy(
            policy_id=f"policy-{app_id}",
            app_id=app_id,
            name=name,
            decision="allow",
            emails=emails,
        )
        self.access_policies[app_id] = policy
        return policy

    def delete_access_application(self, account_id: str, app_id: str) -> None:
        del account_id
        for domain, app in list(self.access_apps.items()):
            if app.app_id == app_id:
                del self.access_apps[domain]
                self.access_policies.pop(app_id, None)

    def delete_access_identity_provider(self, account_id: str, provider_id: str) -> None:
        del account_id
        self.deleted_access_providers.append(provider_id)

    def delete_access_policy(self, account_id: str, app_id: str, policy_id: str) -> None:
        del account_id, policy_id
        self.access_policies.pop(app_id, None)



def test_litellm_admin_access_planned_without_optional_packs() -> None:
    backend = FakeCloudflareBackend(
        existing_tunnel=CloudflareTunnel(tunnel_id="tunnel-123", name="wizard-stack-tunnel")
    )
    raw_env = _raw_env()
    desired_state = _desired_state()

    access_phase = reconcile_cloudflare_access(
        dry_run=True,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )
    networking_phase = reconcile_networking(
        dry_run=False,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )

    assert [item.hostname for item in access_phase.result.applications] == ["litellm.example.com"]
    assert [item.hostname for item in access_phase.result.policies] == ["litellm.example.com"]
    assert access_phase.result.policies[0].emails == ("owner@example.com",)
    assert any(
        "http://wizard-stack-shared-litellm:4000" in note for note in access_phase.result.notes
    )
    assert any("https://litellm.example.com" in note for note in access_phase.result.notes)
    assert any("302/401/403" in note for note in access_phase.result.notes)
    # An Access application on a hostname with no DNS record and no tunnel rule is a
    # gate in front of nothing, so the admin hostname is published like any other.
    assert "litellm.example.com" in {
        record.hostname for record in networking_phase.result.dns_records
    }
    _, _, ingress = backend.update_tunnel_configuration_calls[0]
    assert "litellm.example.com" in {rule.get("hostname") for rule in ingress}


def test_litellm_admin_access_uses_configured_subdomain() -> None:
    backend = FakeCloudflareBackend()

    phase = reconcile_cloudflare_access(
        dry_run=True,
        raw_env=_raw_env({"LITELLM_ADMIN_SUBDOMAIN": "ai-admin"}),
        desired_state=_desired_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )

    assert [item.hostname for item in phase.result.applications] == ["ai-admin.example.com"]
    assert any("https://ai-admin.example.com" in note for note in phase.result.notes)


def test_litellm_admin_access_falls_back_to_dokploy_admin_email() -> None:
    backend = FakeCloudflareBackend()

    phase = reconcile_cloudflare_access(
        dry_run=True,
        raw_env=_raw_env({"DOKPLOY_ADMIN_EMAIL": "owner@example.com"}),
        desired_state=_desired_state(cloudflare_access_otp_emails=()),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )

    assert [item.hostname for item in phase.result.applications] == ["litellm.example.com"]
    assert phase.result.policies[0].emails == ("owner@example.com",)


def test_litellm_admin_access_rejects_hostname_collisions() -> None:
    backend = FakeCloudflareBackend()

    with pytest.raises(Exception, match="collides with an existing desired hostname"):
        reconcile_cloudflare_access(
            dry_run=True,
            raw_env=_raw_env({"LITELLM_ADMIN_SUBDOMAIN": "dokploy"}),
            desired_state=_desired_state(),
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            backend=backend,
        )


def test_litellm_admin_access_rejects_invalid_subdomain() -> None:
    backend = FakeCloudflareBackend()

    with pytest.raises(Exception, match="must be a single DNS label"):
        reconcile_cloudflare_access(
            dry_run=True,
            raw_env=_raw_env({"LITELLM_ADMIN_SUBDOMAIN": "admin.ops"}),
            desired_state=_desired_state(),
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            backend=backend,
        )


def _raw_env(overrides: dict[str, str] | None = None) -> RawEnvInput:
    values = {
        "CLOUDFLARE_ACCOUNT_ID": "account-123",
        "CLOUDFLARE_API_TOKEN": "token-123",
        "CLOUDFLARE_ZONE_ID": "zone-123",
        "ROOT_DOMAIN": "example.com",
                "VPS_HOST": "203.0.113.9",
        "STACK_NAME": "wizard-stack",
    }
    if overrides is not None:
        values.update(overrides)
    return RawEnvInput(
        format_version=1,
        values=values,
    )


def _desired_state(*, cloudflare_access_otp_emails: tuple[str, ...] = ("owner@example.com",)) -> DesiredState:
    return DesiredState(
        format_version=1,
        stack_name="wizard-stack",
        root_domain="example.com",
        dokploy_url="https://dokploy.example.com",
        dokploy_api_url=None,
        enable_tailscale=False,
        tailscale_hostname=None,
        tailscale_enable_ssh=False,
        tailscale_tags=(),
        tailscale_subnet_routes=(),
        cloudflare_access_otp_emails=cloudflare_access_otp_emails,
        enabled_features=(),
        selected_packs=(),
        enabled_packs=(),
        hostnames={"dokploy": "dokploy.example.com"},
        seaweedfs_access_key=None,
        seaweedfs_secret_key=None,
        shared_core=build_shared_core_plan(stack_name="wizard-stack", enabled_packs=()),
    )


def test_networking_prunes_owned_dns_record_for_de_exposed_hostname() -> None:
    backend = FakeCloudflareBackend(
        existing_tunnel=CloudflareTunnel(tunnel_id="tunnel-123", name="wizard-stack-tunnel"),
        dns_records={
            "s3.example.com": CloudflareDnsRecord(
                record_id="dns-s3",
                name="s3.example.com",
                record_type="CNAME",
                content="tunnel-123.cfargotunnel.com",
                proxied=True,
            ),
            "filex.example.com": CloudflareDnsRecord(
                record_id="dns-filex",
                name="filex.example.com",
                record_type="CNAME",
                content="tunnel-123.cfargotunnel.com",
                proxied=True,
            ),
        },
    )
    raw_env = RawEnvInput(
        format_version=1,
        values={
            "CLOUDFLARE_API_TOKEN": "token",
            "CLOUDFLARE_ACCOUNT_ID": "account-1",
            "CLOUDFLARE_ZONE_ID": "zone-1",
        },
    )
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "VPS_HOST": "203.0.113.9",
                "PACKS": "seaweedfs,filex",
            },
        )
    )
    ledger = OwnershipLedger(
        format_version=1,
        resources=(
            OwnedResource(
                resource_type="cloudflare_dns_record",
                resource_id="dns-s3",
                scope="zone:zone-1:s3.example.com",
            ),
            OwnedResource(
                resource_type="cloudflare_dns_record",
                resource_id="dns-filex",
                scope="zone:zone-1:filex.example.com",
            ),
        ),
    )

    phase = reconcile_networking(
        dry_run=False,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=ledger,
        backend=backend,
    )

    assert backend.dns_deletions == [("zone-1", "dns-s3")]
    assert any("Deleted stale DNS record for 's3.example.com'" in note for note in phase.result.notes)
    # filex.example.com is desired; the record for it stays (and gets re-planned
    # through the create/update path, never pruned).
    assert all(hostname != "filex.example.com" for hostname, _ in backend.dns_deletions)


def test_networking_keeps_repointed_stale_dns_record() -> None:
    backend = FakeCloudflareBackend(
        existing_tunnel=CloudflareTunnel(tunnel_id="tunnel-123", name="wizard-stack-tunnel"),
        dns_records={
            "s3.example.com": CloudflareDnsRecord(
                record_id="dns-s3",
                name="s3.example.com",
                record_type="CNAME",
                content="origin.example.net",
                proxied=False,
            )
        },
    )
    raw_env = RawEnvInput(
        format_version=1,
        values={
            "CLOUDFLARE_API_TOKEN": "token",
            "CLOUDFLARE_ACCOUNT_ID": "account-1",
            "CLOUDFLARE_ZONE_ID": "zone-1",
        },
    )
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "VPS_HOST": "203.0.113.9",
                "PACKS": "seaweedfs",
            },
        )
    )
    ledger = OwnershipLedger(
        format_version=1,
        resources=(
            OwnedResource(
                resource_type="cloudflare_dns_record",
                resource_id="dns-s3",
                scope="zone:zone-1:s3.example.com",
            ),
        ),
    )

    phase = reconcile_networking(
        dry_run=False,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=ledger,
        backend=backend,
    )
    # Prune matches by the LEDGER'S RECORD ID, so the repointed record is
    # found — and the content guard refuses to delete it: an operator who
    # repointed the name keeps their record while the ledger entry drops
    # (the row is absent from the rebuilt ledger either way).
    assert backend.dns_deletions == []
    assert backend.dns_records["s3.example.com"].content == "origin.example.net"
    assert any(
        "no longer points at this tunnel; left in place" in note
        for note in phase.result.notes
    )


def _edge_inputs(*, packs: str | None = None) -> tuple[RawEnvInput, DesiredState]:
    raw_env = RawEnvInput(
        format_version=1,
        values={
            "CLOUDFLARE_API_TOKEN": "token",
            "CLOUDFLARE_ACCOUNT_ID": "account-1",
            "CLOUDFLARE_ZONE_ID": "zone-1",
        },
    )
    values = {"STACK_NAME": "s", "ROOT_DOMAIN": "example.com"}
    if packs is not None:
        values["PACKS"] = packs
    desired_state = resolve_desired_state(RawEnvInput(format_version=1, values=values))
    return raw_env, desired_state


def _traefik_home(tmp_path: Path) -> Path:
    (tmp_path / "traefik.yml").write_text(
        "entryPoints:\n"
        "  web:\n"
        "    address: :80\n"
        "  websecure:\n"
        "    address: :443\n",
        encoding="utf-8",
    )
    (tmp_path / "dynamic").mkdir()
    return tmp_path


def test_networking_writes_traefik_edge_https(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(
        existing_tunnel=CloudflareTunnel(tunnel_id="tunnel-123", name="wizard-stack-tunnel"),
    )
    raw_env, desired_state = _edge_inputs(packs="coder,filex")
    home = _traefik_home(tmp_path)
    restarts: list[str] = []

    def restart(service: str) -> bool:
        restarts.append(service)
        return True

    phase = reconcile_networking(
        dry_run=False,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
        traefik_dir=home,
        restart_traefik=restart,
    )

    content = (home / "dynamic" / EDGE_HTTPS_FILENAME).read_text(encoding="utf-8")
    # Every wizard login surface is redirected; the zone is never modified.
    assert "wizard-edge-https-dokploy-example-com:" in content
    assert "wizard-edge-https-filex-example-com:" in content
    assert "wizard-edge-https-coder-example-com:" in content
    # Coder workspace wildcard hosts must keep the option of plain HTTP.
    assert "*.example.com" not in content
    # Traefik v3: Header (v2's HeadersRegexp was removed and fails open).
    assert "Header(`X-Forwarded-Proto`, `http`)" in content
    assert "redirectScheme:" in content
    assert (home / "traefik.yml").read_text(encoding="utf-8").count("forwardedHeaders:") == 1
    assert restarts == ["dokploy-traefik"]
    assert not hasattr(backend, "always_use_https_calls")
    assert any("HTTPS-edge redirect drop-in" in note for note in phase.result.notes)


def test_networking_edge_https_second_pass_is_noop(tmp_path: Path) -> None:
    raw_env, desired_state = _edge_inputs(packs="coder,filex")
    backend = FakeCloudflareBackend(
        existing_tunnel=CloudflareTunnel(tunnel_id="tunnel-123", name="wizard-stack-tunnel"),
    )
    home = _traefik_home(tmp_path)

    reconcile_networking(
        dry_run=False,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
        traefik_dir=home,
        restart_traefik=lambda _svc: True,
    )
    static_first = (home / "traefik.yml").read_bytes()
    dropin_first = (home / "dynamic" / EDGE_HTTPS_FILENAME).read_bytes()
    phase = reconcile_networking(
        dry_run=False,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
        traefik_dir=home,
        # No change on the second pass, so Traefik must not be restarted again.
        restart_traefik=lambda _svc: False,
    )

    assert (home / "traefik.yml").read_bytes() == static_first
    assert (home / "dynamic" / EDGE_HTTPS_FILENAME).read_bytes() == dropin_first
    assert any("already trusts forwarded headers" in note for note in phase.result.notes)
    assert any("is up to date" in note for note in phase.result.notes)


def test_networking_dry_run_only_plans_the_https_edge(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(
        existing_tunnel=CloudflareTunnel(tunnel_id="tunnel-123", name="wizard-stack-tunnel"),
    )
    raw_env, desired_state = _edge_inputs(packs="coder,filex")
    home = _traefik_home(tmp_path)

    phase = reconcile_networking(
        dry_run=True,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
        traefik_dir=home,
        restart_traefik=lambda _svc: True,
    )

    assert not (home / "dynamic" / EDGE_HTTPS_FILENAME).exists()
    assert "forwardedHeaders" not in (home / "traefik.yml").read_text(encoding="utf-8")
    assert any(
        "Would add forwardedHeaders.trustedIPs" in note for note in phase.result.notes
    )
    assert any(
        "Would write the Traefik HTTPS-edge redirect drop-in" in note
        for note in phase.result.notes
    )


def test_networking_warns_when_traefik_not_installed(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(
        existing_tunnel=CloudflareTunnel(tunnel_id="tunnel-123", name="wizard-stack-tunnel"),
    )
    raw_env, desired_state = _edge_inputs(packs="coder,filex")

    phase = reconcile_networking(
        dry_run=False,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
        traefik_dir=tmp_path / "not-installed",
        restart_traefik=lambda _svc: True,
    )

    # The redirect is hardening, not core: a missing Traefik warns once, never fails.
    assert phase.result.outcome == "applied"
    warning = [note for note in phase.result.notes if note.startswith("WARNING")]
    assert len(warning) == 1
    assert "no Traefik install" in warning[0]
    assert not (tmp_path / "not-installed").exists()


def _door_document(state_dir: Path, *, shipped: bool) -> None:
    from dokploy_wizard.state import write_casdoor_clients
    from dokploy_wizard.state.models import CasdoorClientRecord, CasdoorClientsDocument

    write_casdoor_clients(
        state_dir,
        CasdoorClientsDocument(
            format_version=1,
            updated_at="2026-12-10T00:00:00+00:00",
            clients=(
                CasdoorClientRecord(
                    surface="litellm",
                    app_name="app-litellm",
                    client_id="lcid",
                    client_secret="lcsec",
                    redirect_uris=("https://litellm.example.com/sso/callback",),
                ),
            ),
            litellm_sso_shipped=shipped,
        ),
    )


def _door_desired_state(*, otp_emails: tuple[str, ...] = ("owner@example.com",)) -> DesiredState:
    return DesiredState(
        format_version=1,
        stack_name="wizard-stack",
        root_domain="example.com",
        dokploy_url="https://dokploy.example.com",
        dokploy_api_url=None,
        enable_tailscale=False,
        tailscale_hostname=None,
        tailscale_enable_ssh=False,
        tailscale_tags=(),
        tailscale_subnet_routes=(),
        cloudflare_access_otp_emails=otp_emails,
        casdoor_front_door=True,
        enabled_features=(),
        selected_packs=(),
        enabled_packs=(),
        hostnames={"dokploy": "dokploy.example.com"},
        seaweedfs_access_key=None,
        seaweedfs_secret_key=None,
        shared_core=build_shared_core_plan(
            "wizard-stack", (), {"ROOT_DOMAIN": "example.com"}
        ),
    )


def _owned_litellm_access_ledger() -> OwnershipLedger:
    from dokploy_wizard.networking.planner import (
        ACCESS_APPLICATION_RESOURCE_TYPE,
        ACCESS_POLICY_RESOURCE_TYPE,
    )

    return OwnershipLedger(
        format_version=1,
        resources=(
            OwnedResource(
                resource_type=ACCESS_APPLICATION_RESOURCE_TYPE,
                resource_id="app-litellm-id",
                scope="account:account-123:access-app:litellm.example.com",
            ),
            OwnedResource(
                resource_type=ACCESS_POLICY_RESOURCE_TYPE,
                resource_id="policy-litellm-id",
                scope="account:account-123:access-policy:litellm.example.com",
            ),
        ),
    )


def test_front_door_takes_the_litellm_access_gate_out(tmp_path: Path) -> None:
    _door_document(tmp_path, shipped=True)
    backend = FakeCloudflareBackend(
        access_apps={
            "litellm.example.com": CloudflareAccessApplication(
                app_id="app-litellm-id",
                name="LiteLLM Admin protected",
                domain="litellm.example.com",
                app_type="self_hosted",
                allowed_identity_provider_ids=(),
            )
        },
        access_policies={
            "app-litellm-id": CloudflareAccessPolicy(
                policy_id="policy-litellm-id",
                app_id="app-litellm-id",
                name="Allow LiteLLM Admin",
                decision="allow",
                emails=("owner@example.com",),
            )
        },
    )

    phase = reconcile_cloudflare_access(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_door_desired_state(),
        ownership_ledger=_owned_litellm_access_ledger(),
        backend=backend,
        state_dir=tmp_path,
    )

    # Correction 12: with the door shipped NO exposed hostname stays gated —
    # the console target drops too, and nothing new is created.
    assert phase.result.applications == ()
    assert phase.result.outcome == "applied"
    assert "litellm.example.com" not in backend.access_apps  # the owned app came out
    assert "app-litellm-id" not in backend.access_policies  # and its policy with it
    assert any(
        "the LiteLLM login now rides the Casdoor door" in note for note in phase.result.notes
    )


def test_unshipped_sso_keeps_the_access_gate(tmp_path: Path) -> None:
    _door_document(tmp_path, shipped=False)
    backend = FakeCloudflareBackend()

    phase = reconcile_cloudflare_access(
        dry_run=True,
        raw_env=_raw_env(),
        desired_state=_door_desired_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
        state_dir=tmp_path,
    )

    # The gate only comes down AFTER the replacement login ships: seeding the
    # row is not enough (a dead SSO exchange with the OTP down is a lockout).
    assert [item.hostname for item in phase.result.applications] == [
        "litellm.example.com",
        "auth.example.com",
    ]


def test_front_door_removes_a_stale_unowned_gate(tmp_path: Path) -> None:
    # Box-measured shape: a real Access app over the admin hostname with ZERO
    # ledger entries (operator-made or predecessor) and no OTP emails in the
    # env. The door directive still reaches it: the hostname is wizard-
    # published, and a stale gate only hides the door.
    _door_document(tmp_path, shipped=True)
    backend = FakeCloudflareBackend(
        access_apps={
            "litellm.example.com": CloudflareAccessApplication(
                app_id="app-manual-id",
                name="hand-made gate",
                domain="litellm.example.com",
                app_type="self_hosted",
                allowed_identity_provider_ids=(),
            )
        },
    )

    phase = reconcile_cloudflare_access(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_door_desired_state(otp_emails=()),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
        state_dir=tmp_path,
    )

    assert "litellm.example.com" not in backend.access_apps
    assert phase.result.outcome == "applied"
    assert any("not wizard-owned" in note for note in phase.result.notes)


def test_front_door_takes_the_console_gate_and_provider_out(tmp_path: Path) -> None:
    # Correction 12: the console's adopted gate (app + policy + OTP provider,
    # all ledger rows) comes out when the door ships; Access guards nothing
    # we expose.
    from dokploy_wizard.networking.planner import (
        ACCESS_APPLICATION_RESOURCE_TYPE,
        ACCESS_OTP_PROVIDER_RESOURCE_TYPE,
        ACCESS_POLICY_RESOURCE_TYPE,
    )

    _door_document(tmp_path, shipped=True)
    backend = FakeCloudflareBackend(
        access_provider=CloudflareAccessIdentityProvider(
            provider_id="otp-provider-id",
            name="One-time PIN login",
            provider_type="onetimepin",
        ),
        access_apps={
            "auth.example.com": CloudflareAccessApplication(
                app_id="app-console-id",
                name="Casdoor protected",
                domain="auth.example.com",
                app_type="self_hosted",
                allowed_identity_provider_ids=(),
            )
        },
        access_policies={
            "app-console-id": CloudflareAccessPolicy(
                policy_id="policy-console-id",
                app_id="app-console-id",
                name="Allow Casdoor",
                decision="allow",
                emails=("owner@example.com",),
            )
        },
    )
    ledger = OwnershipLedger(
        format_version=1,
        resources=(
            OwnedResource(
                resource_type=ACCESS_APPLICATION_RESOURCE_TYPE,
                resource_id="app-console-id",
                scope="account:account-123:access-app:auth.example.com",
            ),
            OwnedResource(
                resource_type=ACCESS_POLICY_RESOURCE_TYPE,
                resource_id="policy-console-id",
                scope="account:account-123:access-policy:auth.example.com",
            ),
            OwnedResource(
                resource_type=ACCESS_OTP_PROVIDER_RESOURCE_TYPE,
                resource_id="otp-provider-id",
                scope="account:account-123:access-otp-provider",
            ),
        ),
    )

    phase = reconcile_cloudflare_access(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_door_desired_state(),
        ownership_ledger=ledger,
        backend=backend,
        state_dir=tmp_path,
    )

    assert phase.result.outcome == "applied"
    assert phase.result.applications == ()
    assert backend.access_apps == {}
    assert backend.access_policies == {}
    assert backend.deleted_access_providers == ["otp-provider-id"]
    assert any("OTP provider" in note for note in phase.result.notes)


def test_front_door_takes_an_unowned_console_gate_out(tmp_path: Path) -> None:
    # The stale-wall path reaches the console hostname too: an app merely
    # PRESENT on a wizard-published hostname comes out when the door ships.
    _door_document(tmp_path, shipped=True)
    backend = FakeCloudflareBackend(
        access_apps={
            "auth.example.com": CloudflareAccessApplication(
                app_id="app-handmade",
                name="hand-made gate",
                domain="auth.example.com",
                app_type="self_hosted",
                allowed_identity_provider_ids=(),
            )
        },
    )

    phase = reconcile_cloudflare_access(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_door_desired_state(otp_emails=()),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
        state_dir=tmp_path,
    )

    assert backend.access_apps == {}
    assert phase.result.outcome == "applied"
    assert any(
        "not wizard-owned" in note and "auth.example.com" in note
        for note in phase.result.notes
    )


def test_no_emails_and_no_gate_stays_skipped(tmp_path: Path) -> None:
    # The widened applicability must not turn a clean box into a mutation:
    # no emails, no app anywhere on the hostname -> plain skipped.
    _door_document(tmp_path, shipped=True)
    backend = FakeCloudflareBackend()

    phase = reconcile_cloudflare_access(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_door_desired_state(otp_emails=()),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
        state_dir=tmp_path,
    )

    assert phase.result.outcome == "skipped"


# ---------------------------------------------------------------------------
# Direct (grey-cloud) DNS lane — ADR 0020 addendum 2026-12-13 (defect twelve)
# ---------------------------------------------------------------------------

_HEADSCALE_ENV = {
    "STACK_NAME": "wizard-stack",
    "ROOT_DOMAIN": "example.com",
    "CLOUDFLARE_ACCOUNT_ID": "account-123",
    "CLOUDFLARE_API_TOKEN": "token-123",
    "CLOUDFLARE_ZONE_ID": "zone-123",
    "PACKS": "headscale",
    "VPS_HOST": "203.0.113.9",
}


def _headscale_state() -> DesiredState:
    return resolve_desired_state(
        RawEnvInput(format_version=1, values=_HEADSCALE_ENV)
    )


def _backend_with_dns_records(records: dict[str, CloudflareDnsRecord]) -> FakeCloudflareBackend:
    return FakeCloudflareBackend(
        existing_tunnel=CloudflareTunnel(tunnel_id="tunnel-123", name="wizard-stack-tunnel"),
        dns_records=records,
    )


def test_headscale_hostname_gets_grey_a_instead_of_tunnel_cname() -> None:
    backend = _backend_with_dns_records({})
    phase = reconcile_networking(
        dry_run=False,
        raw_env=RawEnvInput(format_version=1, values=_HEADSCALE_ENV),
        desired_state=_headscale_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )
    headscale = next(
        record
        for record in phase.result.dns_records
        if record.hostname == "headscale.example.com"
    )
    assert headscale.action == "create"
    assert headscale.content == "203.0.113.9"
    assert headscale.proxied is False
    created = backend.dns_records["headscale.example.com"]
    assert created.record_type == "A"
    assert created.proxied is False


def test_direct_lane_never_fabricates_a_proxy_cname() -> None:
    backend = _backend_with_dns_records({})
    reconcile_networking(
        dry_run=False,
        raw_env=RawEnvInput(format_version=1, values=_HEADSCALE_ENV),
        desired_state=_headscale_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )
    assert (
        backend.dns_records["headscale.example.com"].content == "203.0.113.9"
    )  # the box IP — NOT <tunnel>.cfargotunnel.com


def test_direct_lane_adopts_grey_a_and_survives_rerun() -> None:
    grey = CloudflareDnsRecord(
        record_id="daa898",
        name="headscale.example.com",
        record_type="A",
        content="203.0.113.9",
        proxied=False,
    )
    backend = _backend_with_dns_records({"headscale.example.com": grey})
    env = RawEnvInput(format_version=1, values=_HEADSCALE_ENV)
    phase = reconcile_networking(
        dry_run=False,
        raw_env=env,
        desired_state=_headscale_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )
    adopted = next(
        record
        for record in phase.result.dns_records
        if record.hostname == "headscale.example.com"
    )
    assert adopted.action == "reuse_existing"
    # The ledger row written by the adopt pass must satisfy the owned path,
    # or the next pass hard-fails the ledger guard.
    ledger = OwnershipLedger(
        format_version=1,
        resources=(
            OwnedResource(
                resource_type="cloudflare_dns_record",
                resource_id=adopted.record_id,
                scope="zone:zone-123:headscale.example.com",
            ),
        ),
    )
    again = reconcile_networking(
        dry_run=False,
        raw_env=env,
        desired_state=_headscale_state(),
        ownership_ledger=ledger,
        backend=backend,
    )
    stable = next(
        record
        for record in again.result.dns_records
        if record.hostname == "headscale.example.com"
    )
    assert stable.action == "reuse_owned"
    assert backend.dns_record_updates == []  # never re-Proxied, never rewritten


def test_direct_lane_retargets_stale_tunnel_cname() -> None:
    stale = CloudflareDnsRecord(
        record_id="dns-old",
        name="headscale.example.com",
        record_type="CNAME",
        content="9191959d-0e4c-4e5d-a583-f17e1575151b.cfargotunnel.com",
        proxied=True,
    )
    backend = _backend_with_dns_records({"headscale.example.com": stale})
    phase = reconcile_networking(
        dry_run=False,
        raw_env=RawEnvInput(format_version=1, values=_HEADSCALE_ENV),
        desired_state=_headscale_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )
    record = next(
        record
        for record in phase.result.dns_records
        if record.hostname == "headscale.example.com"
    )
    assert record.action == "update_existing"
    assert backend.dns_record_updates == [
        ("zone-123", "dns-old", "headscale.example.com", "203.0.113.9", False)
    ]


def test_direct_lane_refuses_to_overwrite_foreign_record() -> None:
    foreign = CloudflareDnsRecord(
        record_id="dns-foreign",
        name="headscale.example.com",
        record_type="TXT",
        content="v=spf1 -all",
        proxied=False,
    )
    backend = _backend_with_dns_records({"headscale.example.com": foreign})
    with pytest.raises(Exception, match="foreign|unproxied A"):
        reconcile_networking(
            dry_run=False,
            raw_env=RawEnvInput(format_version=1, values=_HEADSCALE_ENV),
            desired_state=_headscale_state(),
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            backend=backend,
        )


def test_direct_lane_requires_ipv4_vps_host() -> None:
    backend = _backend_with_dns_records({})
    env_values = dict(_HEADSCALE_ENV, VPS_HOST="box.example.com")
    with pytest.raises(Exception, match="VPS_HOST"):
        reconcile_networking(
            dry_run=False,
            raw_env=RawEnvInput(format_version=1, values=env_values),
            desired_state=_headscale_state(),
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            backend=backend,
        )


def test_prune_deletes_owned_direct_a_record_by_ledger_id() -> None:
    grey = CloudflareDnsRecord(
        record_id="dns-headscale",
        name="headscale.example.com",
        record_type="A",
        content="203.0.113.9",
        proxied=False,
    )
    backend = _backend_with_dns_records({"headscale.example.com": grey})
    reconcile_networking(
        dry_run=False,
        raw_env=RawEnvInput(format_version=1, values=_HEADSCALE_ENV),
        desired_state=_desired_state(),  # headscale no longer enabled
        ownership_ledger=OwnershipLedger(
            format_version=1,
            resources=(
                OwnedResource(
                    resource_type="cloudflare_dns_record",
                    resource_id="dns-headscale",
                    scope="zone:zone-123:headscale.example.com",
                ),
            ),
        ),
        backend=backend,
    )
    assert ("zone-123", "dns-headscale") in backend.dns_deletions
