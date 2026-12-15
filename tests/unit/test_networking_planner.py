# ruff: noqa: E501
# ADR 0029 B4: direct grey-cloud DNS, tunnel/Access retirement, Traefik direct edge.
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from dokploy_wizard.core.models import SharedCorePlan
from dokploy_wizard.core.planner import build_shared_core_plan
from dokploy_wizard.networking import (
    CloudflareAccessApplication,
    CloudflareDnsRecord,
    reconcile_cloudflare_access,
    reconcile_networking,
)
from dokploy_wizard.networking.cloudflare import CloudflareError
from dokploy_wizard.networking.edge_https import (
    EDGE_HTTPS_FILENAME,
    TRAEFIK_STATIC_FILENAME,
)
from dokploy_wizard.networking.planner import _resolve_credentials
from dokploy_wizard.state import (
    DesiredState,
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
)

BOX_IP = "203.0.113.9"
TUNNEL_TARGET = "tunnel-123.cfargotunnel.com"


@dataclass
class FakeCloudflareBackend:
    # name -> records (the direct lane reads ALL records under a name)
    dns_records: dict[str, list[CloudflareDnsRecord]] = field(default_factory=dict)
    access_apps: dict[str, CloudflareAccessApplication] = field(default_factory=dict)
    account_scope_ok: bool = True
    dns_updates: list[tuple[str, str, str, bool, str]] = field(default_factory=list)
    dns_creates: list[tuple[str, str, bool, str]] = field(default_factory=list)
    dns_deletions: list[str] = field(default_factory=list)
    tunnel_deletions: list[str] = field(default_factory=list)
    deleted_access_apps: list[str] = field(default_factory=list)
    deleted_access_policies: list[tuple[str, str]] = field(default_factory=list)
    deleted_access_providers: list[str] = field(default_factory=list)

    def validate_account_access(self, account_id: str) -> None:
        if not self.account_scope_ok:
            raise CloudflareError("403 Could not route")

    def validate_zone_access(self, zone_id: str) -> None:
        del zone_id

    def resolve_zone_id(self, account_id: str, zone_name: str) -> str | None:
        self.zone_id_calls.append(account_id)
        return f"resolved-{zone_name}"

    zone_id_calls: list[str] = field(default_factory=list)
    zone_pair_calls: list[str] = field(default_factory=list)
    account_by_zone_calls: list[str] = field(default_factory=list)
    zone_with_account: tuple[str, str] | None = ("zone-derived", "account-derived")
    account_for_zone: str = "account-derived"

    def resolve_zone_with_account(self, zone_name: str) -> tuple[str, str] | None:
        self.zone_pair_calls.append(zone_name)
        return self.zone_with_account

    def resolve_account_id_for_zone(self, zone_id: str) -> str:
        self.account_by_zone_calls.append(zone_id)
        return self.account_for_zone

    def list_dns_records(
        self,
        zone_id: str,
        *,
        hostname: str,
        record_type: str | None,
        content: str | None,
    ) -> tuple[CloudflareDnsRecord, ...]:
        del zone_id
        records = self.dns_records.get(hostname.lower(), [])
        if record_type is not None:
            records = [r for r in records if r.record_type == record_type]
        if content is not None:
            records = [r for r in records if r.content == content]
        return tuple(records)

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
        self.dns_records.setdefault(hostname.lower(), []).append(record)
        self.dns_creates.append((hostname, content, proxied, record_type))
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
        self.dns_updates.append((hostname, record_id, content, proxied, record_type))
        record = CloudflareDnsRecord(
            record_id=record_id,
            name=hostname,
            record_type=record_type,
            content=content,
            proxied=proxied,
        )
        self.dns_records[hostname.lower()] = [record]
        return record

    def delete_dns_record(self, zone_id: str, *, record_id: str) -> None:
        del zone_id
        self.dns_deletions.append(record_id)
        for name, records in self.dns_records.items():
            self.dns_records[name] = [r for r in records if r.record_id != record_id]

    def delete_tunnel(self, account_id: str, tunnel_id: str) -> None:
        del account_id
        self.tunnel_deletions.append(tunnel_id)
        events = getattr(self, "tunnel_events", None)  # set by the ordering test
        if events is not None:
            events.append(f"tunnel-delete:{tunnel_id}")

    def find_access_application_by_domain(
        self, account_id: str, domain: str
    ) -> CloudflareAccessApplication | None:
        del account_id
        return self.access_apps.get(domain)

    def delete_access_application(self, account_id: str, app_id: str) -> None:
        del account_id
        self.deleted_access_apps.append(app_id)
        for domain, app in list(self.access_apps.items()):
            if app.app_id == app_id:
                del self.access_apps[domain]

    def delete_access_policy(self, account_id: str, app_id: str, policy_id: str) -> None:
        del account_id
        self.deleted_access_policies.append((app_id, policy_id))

    def delete_access_identity_provider(self, account_id: str, provider_id: str) -> None:
        del account_id
        self.deleted_access_providers.append(provider_id)


@dataclass
class FakeDokployProjects:
    """Dokploy client seam for the connector-retirement lane (ADR 0029 B6).

    ``events`` is shared with the Cloudflare fake so the ordering doctrine
    (connector BEFORE tunnel delete, error 1022) stays observable.
    """

    composes: list[tuple[str, str]]  # (compose_id, name)
    events: list[str] = field(default_factory=list)

    def list_projects(self) -> tuple[Any, ...]:
        from dokploy_wizard.dokploy.client import (
            DokployComposeSummary,
            DokployEnvironmentSummary,
            DokployProjectSummary,
        )

        env = DokployEnvironmentSummary(
            environment_id="env-1",
            name="Production",
            is_default=True,
            composes=tuple(
                DokployComposeSummary(compose_id=compose_id, name=name, status=None)
                for compose_id, name in self.composes
            ),
        )
        return (
            DokployProjectSummary(project_id="proj-1", name="wizard-stack", environments=(env,)),
        )

    def delete_compose(self, *, compose_id: str, delete_volumes: bool = False) -> None:
        # The compose carried a volume-less connector; volumes ride anyway
        # (the API requires the flag, ADR 0027) — assert the call shape.
        assert delete_volumes is True
        self.composes = [item for item in self.composes if item[0] != compose_id]
        self.events.append(f"compose-delete:{compose_id}")


def _raw_env(overrides: dict[str, str] | None = None) -> RawEnvInput:
    values = {
        "CLOUDFLARE_ACCOUNT_ID": "account-123",
        "CLOUDFLARE_API_TOKEN": "token-123",
        "CLOUDFLARE_ZONE_ID": "zone-123",
        "ROOT_DOMAIN": "example.com",
        "VPS_HOST": BOX_IP,
        "STACK_NAME": "wizard-stack",
        "DOKPLOY_ADMIN_EMAIL": "ops@example.com",
    }
    if overrides is not None:
        values.update(overrides)
    return RawEnvInput(format_version=1, values=values)


def _desired_state(
    *,
    hostnames: dict[str, str] | None = None,
    enabled_packs: tuple[str, ...] = (),
    cloudflare_access_otp_emails: tuple[str, ...] = (),
    litellm: bool = False,
    shared_core_values: dict[str, str] | None = None,
    shared_core: SharedCorePlan | None = None,
) -> DesiredState:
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
        selected_packs=enabled_packs,
        enabled_packs=enabled_packs,
        hostnames=hostnames or {"dokploy": "dokploy.example.com"},
        seaweedfs_access_key=None,
        seaweedfs_secret_key=None,
        shared_core=(
            shared_core
            if shared_core is not None
            else _shared_core(
                enabled_packs=enabled_packs, litellm=litellm, values=shared_core_values
            )
        ),
    )


def _shared_core(
    *,
    enabled_packs: tuple[str, ...],
    litellm: bool,
    values: dict[str, str] | None = None,
) -> SharedCorePlan:
    from dataclasses import replace

    plan = build_shared_core_plan(
        stack_name="wizard-stack", enabled_packs=enabled_packs, values=values or {}
    )
    if not litellm:
        # The builder always ships a LiteLLM plan; hostname-focused tests opt
        # out so the published record set is exactly what the test names.
        plan = replace(plan, litellm=None)
    return plan


def _restart_recorder(restarts: list[str]) -> Callable[[str], bool]:
    """A restart_traefik callback that records the service names it saw."""

    def _restart(service: str) -> bool:
        restarts.append(service)
        return True

    return _restart


def _traefik_home(tmp_path: Path) -> Path:
    (tmp_path / "dynamic").mkdir(exist_ok=True)
    (tmp_path / TRAEFIK_STATIC_FILENAME).write_text(
        "entryPoints:\n  web:\n    address: :80\n", encoding="utf-8"
    )
    return tmp_path


def _cname(name: str, content: str = TUNNEL_TARGET, *, proxied: bool = True) -> CloudflareDnsRecord:
    return CloudflareDnsRecord(
        record_id=f"dns-{name}", name=name, record_type="CNAME", content=content, proxied=proxied
    )


def _grey_a(name: str, content: str = BOX_IP) -> CloudflareDnsRecord:
    return CloudflareDnsRecord(
        record_id=f"dns-{name}", name=name, record_type="A", content=content, proxied=False
    )


def _ledger(*resources: OwnedResource) -> OwnershipLedger:
    return OwnershipLedger(format_version=1, resources=resources)


TUNNEL_ROW = OwnedResource(
    resource_type="cloudflare_tunnel", resource_id="tunnel-123", scope="account:account-123"
)


def _dns_row(name: str, record_id: str | None = None) -> OwnedResource:
    return OwnedResource(
        resource_type="cloudflare_dns_record",
        resource_id=record_id or f"dns-{name}",
        scope=f"zone:zone-123:{name}",
    )


# -- DNS: the grey-A lane is the only DNS lane ---------------------------------


def test_every_hostname_gets_a_grey_a_on_the_box(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend()
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(
            hostnames={
                "dokploy": "dokploy.example.com",
                "gitea": "gitea.example.com",
                "headscale": "headscale.example.com",
            }
        ),
        ownership_ledger=_ledger(),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert phase.result.outcome == "applied"
    # ADR 0029 B6: the zone wildcard is part of the managed set on every apply.
    assert sorted(phase.dns_resource_ids) == [
        "*.example.com",
        "dokploy.example.com",
        "gitea.example.com",
        "headscale.example.com",
    ]
    for record in phase.result.dns_records:
        assert record.action == "create"
        assert record.content == BOX_IP
        assert record.proxied is False
    assert all(create[3] == "A" for create in backend.dns_creates)


def test_tunnel_cnames_are_retargeted_not_recreated(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(
        dns_records={"dokploy.example.com": [_cname("dokploy.example.com")]}
    )
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(_dns_row("dokploy.example.com")),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    record = phase.result.dns_records[0]
    assert record.action == "update_existing"
    assert record.record_id == "dns-dokploy.example.com"
    assert backend.dns_updates == [("dokploy.example.com", "dns-dokploy.example.com", BOX_IP, False, "A")]
    assert any("Retargeted" in note for note in phase.result.notes)


def test_correct_grey_a_converges_to_reuse_owned(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(
        dns_records={
            "dokploy.example.com": [_grey_a("dokploy.example.com")],
            "*.example.com": [_grey_a("*.example.com")],
        }
    )
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(_dns_row("dokploy.example.com")),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert phase.result.outcome == "already_present"
    assert phase.result.dns_records[0].action == "reuse_owned"
    assert backend.dns_updates == [] and backend.dns_creates == []


def test_manual_grey_a_is_adopted_into_the_ledger(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(
        dns_records={"dokploy.example.com": [_grey_a("dokploy.example.com")]}
    )
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert phase.result.dns_records[0].action == "reuse_existing"
    assert any("Adopted" in note for note in phase.result.notes)


def test_ledger_row_re_pointed_when_zone_holds_a_different_grey_a(tmp_path: Path) -> None:
    moved = CloudflareDnsRecord(
        record_id="dns-moved", name="dokploy.example.com", record_type="A", content=BOX_IP, proxied=False
    )
    backend = FakeCloudflareBackend(dns_records={"dokploy.example.com": [moved]})
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(_dns_row("dokploy.example.com", record_id="dns-stale")),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert phase.dns_resource_ids["dokploy.example.com"] == "dns-moved"
    assert any("Re-pointed the ledger row" in note for note in phase.result.notes)


def test_foreign_record_is_a_hard_error_unless_the_hostname_is_optional(tmp_path: Path) -> None:
    foreign = CloudflareDnsRecord(
        record_id="dns-foreign",
        name="dokploy.example.com",
        record_type="MX",
        content="mail.example.com",
        proxied=False,
    )
    backend = FakeCloudflareBackend(dns_records={"dokploy.example.com": [foreign]})
    with pytest.raises(CloudflareError, match="foreign record"):
        reconcile_networking(
            dry_run=False,
            raw_env=_raw_env(),
            desired_state=_desired_state(),
            ownership_ledger=_ledger(),
            backend=backend,
            traefik_dir=_traefik_home(tmp_path),
            restart_traefik=lambda _s: True,
        )

    # The coder wildcard degrades instead: the zone's external neighbors win.
    wildcard_backend = FakeCloudflareBackend(
        dns_records={
            "*.coder.example.com": [
                _cname("*.coder.example.com", "elsewhere.example.net", proxied=False)
            ]
        }
    )
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(
            hostnames={
                "dokploy": "dokploy.example.com",
                "coder": "coder.example.com",
                "coder-wildcard": "*.coder.example.com",
            },
            enabled_packs=("coder",),
        ),
        ownership_ledger=_ledger(),
        backend=wildcard_backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert phase.result.outcome == "applied"
    assert "coder-wildcard" not in phase.dns_resource_ids
    assert any("Skipped optional DNS" in note for note in phase.result.notes)


def test_direct_ingress_requires_an_ipv4_vps_host(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend()
    with pytest.raises(CloudflareError, match="VPS_HOST"):
        reconcile_networking(
            dry_run=False,
            raw_env=_raw_env({"VPS_HOST": "box.example.net"}),
            desired_state=_desired_state(),
            ownership_ledger=_ledger(),
            backend=backend,
            traefik_dir=_traefik_home(tmp_path),
            restart_traefik=lambda _s: True,
        )


def test_vps_host_move_retargets_the_owned_record(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(
        dns_records={"dokploy.example.com": [_grey_a("dokploy.example.com", "203.0.113.1")]}
    )
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(_dns_row("dokploy.example.com")),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    # A grey A that is ours (ledger id) but points at the OLD box: wrong shape
    # for this target, and a single owned record — retarget it.
    assert phase.result.dns_records[0].action == "update_existing"
    assert backend.dns_updates[0][2] == BOX_IP


def test_prune_deletes_owned_records_for_de_exposed_hostnames(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(
        dns_records={
            "s3.example.com": [_grey_a("s3.example.com")],
            "dokploy.example.com": [_grey_a("dokploy.example.com")],
        }
    )
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(
            _dns_row("s3.example.com"), _dns_row("dokploy.example.com")
        ),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert backend.dns_deletions == ["dns-s3.example.com"]
    assert any("Deleted stale DNS record" in note for note in phase.result.notes)


def test_prune_leaves_records_the_operator_repurposed(tmp_path: Path) -> None:
    repurposed = CloudflareDnsRecord(
        record_id="dns-s3",
        name="s3.example.com",
        record_type="CNAME",
        content="other.example.net",
        proxied=False,
    )
    backend = FakeCloudflareBackend(
        dns_records={"s3.example.com": [repurposed], "dokploy.example.com": [_grey_a("dokploy.example.com")]}
    )
    reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(_dns_row("s3.example.com"), _dns_row("dokploy.example.com")),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert backend.dns_deletions == []


def test_dry_run_plans_creates_without_writing(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend()
    phase = reconcile_networking(
        dry_run=True,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert phase.result.outcome == "plan_only"
    assert backend.dns_creates == []
    assert phase.dns_resource_ids == {}


# -- tunnel-era retirement ------------------------------------------------------


def test_owned_tunnel_row_retires_connector_first_then_tunnel(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(
        dns_records={
            "dokploy.example.com": [_grey_a("dokploy.example.com")],
            "*.example.com": [_grey_a("*.example.com")],
        }
    )
    events: list[str] = []
    connector = FakeDokployProjects([("compose-77", "wizard-stack-cloudflared")], events)
    backend.tunnel_events = events  # type: ignore[attr-defined]
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(TUNNEL_ROW, _dns_row("dokploy.example.com")),
        backend=backend,
        dokploy_client=connector,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    # Connector FIRST: the connector's live WS connections make Cloudflare
    # refuse the tunnel delete (error 1022) — the ordering the uninstaller
    # learned, observable through the shared event log.
    assert events == ["compose-delete:compose-77", "tunnel-delete:tunnel-123"]
    assert connector.composes == []
    assert phase.result.outcome == "applied"  # retirement counts as a real change
    assert any("retiring the Cloudflare Tunnel lane" in note for note in phase.result.notes)
    assert any("retired from the box" in note for note in phase.result.notes)
    assert "account_cloudflare_tunnel_scope_validated" in phase.result.validation_checks


def test_no_tunnel_row_costs_no_account_calls(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(
        dns_records={
            "dokploy.example.com": [_grey_a("dokploy.example.com")],
            "*.example.com": [_grey_a("*.example.com")],
        },
        account_scope_ok=False,  # the ADR 0029 zone-scoped token shape
    )
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(_dns_row("dokploy.example.com")),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert phase.result.outcome == "already_present"
    assert backend.tunnel_deletions == []


def test_dry_run_retirement_only_plans(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(
        dns_records={"dokploy.example.com": [_grey_a("dokploy.example.com")]}
    )
    phase = reconcile_networking(
        dry_run=True,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(TUNNEL_ROW, _dns_row("dokploy.example.com")),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert backend.tunnel_deletions == []
    assert any(
        "Would retire the tunnel-era connector compose" in note
        for note in phase.result.notes
    )
    assert any("Would delete the wizard-owned Cloudflare Tunnel" in note for note in phase.result.notes)


def test_ledger_builder_drops_tunnel_rows_on_rebuild() -> None:
    from dokploy_wizard.networking import build_networking_ledger

    ledger = build_networking_ledger(
        existing_ledger=_ledger(TUNNEL_ROW, _dns_row("gone.example.com")),
        zone_id="zone-123",
        dns_resource_ids={"dokploy.example.com": "dns-dokploy.example.com"},
    )
    types = {resource.resource_type for resource in ledger.resources}
    assert "cloudflare_tunnel" not in types
    assert "gone.example.com" not in {resource.scope for resource in ledger.resources}


# -- Access: teardown-only -------------------------------------------------------


def _app(domain: str, app_id: str = "app-1") -> CloudflareAccessApplication:
    return CloudflareAccessApplication(
        app_id=app_id, name="gate", domain=domain, app_type="self_hosted", allowed_identity_provider_ids=()
    )


def test_converged_access_lane_is_cheap_and_skipped(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend(account_scope_ok=False)
    phase = reconcile_cloudflare_access(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(),
        backend=backend,
    )
    assert phase.result.outcome == "skipped"
    assert phase.result.applications == ()
    assert phase.result.otp_provider is None
    assert backend.deleted_access_apps == []


def test_owned_access_rows_and_provider_come_out() -> None:
    backend = FakeCloudflareBackend()
    ledger = _ledger(
        OwnedResource(
            resource_type="cloudflare_access_application",
            resource_id="app-1",
            scope="account:account-123:access-app:dokploy.example.com",
        ),
        OwnedResource(
            resource_type="cloudflare_access_otp_provider",
            resource_id="provider-1",
            scope="account:account-123:access-otp-provider",
        ),
    )
    phase = reconcile_cloudflare_access(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=ledger,
        backend=backend,
    )
    assert phase.result.outcome == "applied"
    assert backend.deleted_access_apps == ["app-1"]
    assert backend.deleted_access_providers == ["provider-1"]
    assert "ADR 0029" in " ".join(phase.result.notes)


def test_stale_operator_gate_over_a_wizard_hostname_is_removed() -> None:
    backend = FakeCloudflareBackend(
        access_apps={"dokploy.example.com": _app("dokploy.example.com", "app-stale")}
    )
    # The stale sweep is reachable for any box with an OTP-era trace:
    phase = reconcile_cloudflare_access(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(cloudflare_access_otp_emails=("owner@example.com",)),
        ownership_ledger=_ledger(),  # NO rows — the correction-12 case
        backend=backend,
    )
    assert backend.deleted_access_apps == ["app-stale"]
    assert phase.result.outcome == "applied"


def test_zone_token_with_owned_rows_refuses_to_silently_drop_the_ledger() -> None:
    backend = FakeCloudflareBackend(account_scope_ok=False)
    phase = reconcile_cloudflare_access(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(
            OwnedResource(
                resource_type="cloudflare_access_application",
                resource_id="app-1",
                scope="account:account-123:access-app:dokploy.example.com",
            )
        ),
        backend=backend,
    )
    assert phase.result.outcome == "skipped"
    assert any("account scope" in note for note in phase.result.notes)
    assert backend.deleted_access_apps == []


def test_access_ledger_builder_purges_every_access_row() -> None:
    from dokploy_wizard.networking import build_access_ledger

    ledger = build_access_ledger(
        existing_ledger=_ledger(
            OwnedResource(
                resource_type="cloudflare_access_policy",
                resource_id="p1",
                scope="account:account-123:access-policy:dokploy.example.com",
            ),
            _dns_row("dokploy.example.com"),
        ),
        account_id="account-123",
        provider_resource_id=None,
        application_resource_ids={},
        policy_resource_ids={},
    )
    assert [resource.resource_type for resource in ledger.resources] == ["cloudflare_dns_record"]


# -- litellm admin + casdoor ride the same lane ----------------------------------


def test_litellm_admin_hostname_rides_the_same_grey_lane(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend()
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env({"LITELLM_ADMIN_SUBDOMAIN": "gateway-admin"}),
        desired_state=_desired_state(litellm=True),
        ownership_ledger=_ledger(),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    # The admin hostname is NOT in desired hostnames; the planner publishes it
    # itself, unproxied like everything else.
    assert "gateway-admin.example.com" in phase.dns_resource_ids
    assert all(record.proxied is False for record in phase.result.dns_records)
    assert all(record.action == "create" for record in phase.result.dns_records)


# -- edge wiring ------------------------------------------------------------------


def test_networking_patches_the_direct_edge(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend()
    home = _traefik_home(tmp_path)
    (home / "dynamic" / EDGE_HTTPS_FILENAME).write_text("legacy\n", encoding="utf-8")
    restarts: list[str] = []
    reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(),
        backend=backend,
        traefik_dir=home,
        restart_traefik=_restart_recorder(restarts),
    )
    static = (home / TRAEFIK_STATIC_FILENAME).read_text(encoding="utf-8")
    assert "email: ops@example.com" in static
    assert "to: websecure" in static
    assert "wizard-access.log" in static
    assert not (home / "dynamic" / EDGE_HTTPS_FILENAME).exists()
    assert restarts == ["dokploy-traefik"]


def test_acme_staging_flag_flows_to_the_resolver(tmp_path: Path) -> None:
    from dokploy_wizard.networking.edge_https import ACME_STAGING_CA_URL

    backend = FakeCloudflareBackend()
    home = _traefik_home(tmp_path)
    reconcile_networking(
        dry_run=False,
        raw_env=_raw_env({"CF_ACME_STAGING": "true"}),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(),
        backend=backend,
        traefik_dir=home,
        restart_traefik=lambda _s: True,
    )
    assert ACME_STAGING_CA_URL in (home / TRAEFIK_STATIC_FILENAME).read_text(encoding="utf-8")


def test_missing_traefik_warns_but_networking_still_applies(tmp_path: Path) -> None:
    backend = FakeCloudflareBackend()
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=_ledger(),
        backend=backend,
        traefik_dir=tmp_path / "not-installed",
        restart_traefik=lambda _s: True,
        dokploy_client=_TraefikEnvProbe(),
    )
    assert phase.result.outcome == "applied"
    warnings = [note for note in phase.result.notes if note.startswith("WARNING")]
    assert len(warnings) == 1


class _TraefikEnvProbe:
    """Dokploy settings-env triple (ADR 0029 fix 9) with recorded calls."""

    def __init__(self, initial: str = "PATH=/usr/bin") -> None:
        self.current = initial
        self.written: list[str] = []
        self.healthy = True

    def read_traefik_env(self) -> str:
        return self.current

    def write_traefik_env(self, env: str) -> None:
        self.written.append(env)
        self.current = env

    def settings_healthy(self) -> bool:
        return self.healthy


def test_traefik_dns_token_sync_is_silent_when_already_current() -> None:
    from dokploy_wizard.networking.edge_https import sync_traefik_dns_token

    probe = _TraefikEnvProbe(initial="PATH=/usr/bin\nCF_DNS_API_TOKEN=tok-1")
    notes = sync_traefik_dns_token(probe, "tok-1")
    assert probe.written == []
    assert "no recreate" in notes[0] and not notes[0].startswith("WARNING")


def test_traefik_dns_token_sync_rotates_and_keeps_foreign_lines() -> None:
    from dokploy_wizard.networking.edge_https import sync_traefik_dns_token

    probe = _TraefikEnvProbe(initial="PATH=/usr/bin\nCF_DNS_API_TOKEN=old\nHOSTNAME=dokploy-traefik")
    notes = sync_traefik_dns_token(probe, "new", poll_interval_seconds=0)
    assert notes[0].startswith("Wrote")
    lines = probe.written[0].splitlines()
    assert "PATH=/usr/bin" in lines and "HOSTNAME=dokploy-traefik" in lines
    assert lines[-1] == "CF_DNS_API_TOKEN=new"  # exactly one token line, at the end


def test_traefik_dns_token_sync_dry_run_and_health_fail_loud() -> None:
    from dokploy_wizard.networking.edge_https import sync_traefik_dns_token

    probe = _TraefikEnvProbe()
    notes = sync_traefik_dns_token(probe, "tok", dry_run=True)
    assert probe.written == [] and notes[0].startswith("Would write")

    probe.healthy = False
    notes = sync_traefik_dns_token(probe, "tok", poll_attempts=2, poll_interval_seconds=0)
    assert notes[0].startswith("WARNING")


# -- B6 managed set: zone wildcard + mail TXT lane -----------------------------

SPF = f"v=spf1 ip4:{BOX_IP} -all"


def _txt(name: str, content: str) -> CloudflareDnsRecord:
    return CloudflareDnsRecord(
        record_id=f"dns-{name}-txt", name=name, record_type="TXT", content=content, proxied=False
    )


def _dns_txt_row(name: str) -> OwnedResource:
    return OwnedResource(
        resource_type="cloudflare_dns_record",
        resource_id=f"dns-{name}-txt",
        scope=f"zone:zone-123:{name}:TXT",
    )


def _mail_state(**overrides: Any) -> DesiredState:
    # The mail relay lane plans on ROOT_DOMAIN (core/planner); enabling the
    # moodle pack is what makes the relay planned, which gates the TXT trio.
    # The Casdoor hostname is stripped so the managed A set stays exactly the
    # names the tests name (its own publish lane is tested where it lives).
    from dataclasses import replace

    core = replace(
        build_shared_core_plan(
            stack_name="wizard-stack",
            enabled_packs=("moodle",),
            values={"ROOT_DOMAIN": "example.com"},
        ),
        casdoor=None,
        litellm=None,
    )
    return _desired_state(shared_core=core, **overrides)


def _steady_direct_backend() -> FakeCloudflareBackend:
    return FakeCloudflareBackend(
        dns_records={
            "dokploy.example.com": [_grey_a("dokploy.example.com")],
            "*.example.com": [_grey_a("*.example.com")],
        }
    )


def _steady_direct_ledger() -> OwnershipLedger:
    return _ledger(_dns_row("dokploy.example.com"), _dns_row("*.example.com"))


def test_managed_dns_specs_render_the_b6_set() -> None:
    from dokploy_wizard.networking import (
        DMARC_TXT_CONTENT,
        managed_dns_specs,
        spf_txt_content,
    )

    specs = managed_dns_specs(raw_env=_raw_env(), desired_state=_mail_state())
    assert [(spec.name, spec.record_type) for spec in specs] == [
        ("dokploy.example.com", "A"),
        ("*.example.com", "A"),
        ("example.com", "TXT"),
        ("mail.example.com", "TXT"),
        ("_dmarc.example.com", "TXT"),
    ]
    by_key = {(spec.name, spec.record_type): spec for spec in specs}
    assert by_key[("*.example.com", "A")].optional is True
    assert by_key[("example.com", "TXT")].content == spf_txt_content(BOX_IP)
    assert by_key[("mail.example.com", "TXT")].content == SPF
    assert by_key[("_dmarc.example.com", "TXT")].content == DMARC_TXT_CONTENT
    assert len({spec.ledger_key for spec in specs}) == len(specs)


def test_no_mail_plan_costs_no_txt_specs() -> None:
    from dokploy_wizard.networking import managed_dns_specs

    specs = managed_dns_specs(raw_env=_raw_env(), desired_state=_desired_state())
    assert [spec.record_type for spec in specs] == ["A", "A"]


def test_coder_wildcard_hostname_does_not_duplicate_the_managed_wildcard() -> None:
    from dokploy_wizard.networking import managed_dns_specs

    state = _desired_state(
        hostnames={"dokploy": "dokploy.example.com", "coder-wildcard": "*.example.com"},
        enabled_packs=("coder",),
    )
    specs = managed_dns_specs(raw_env=_raw_env(), desired_state=state)
    wildcards = [spec for spec in specs if spec.name == "*.example.com"]
    assert len(wildcards) == 1
    assert wildcards[0].optional is True
    assert len({spec.ledger_key for spec in specs}) == len(specs)


def test_mail_txt_trio_is_created_and_a_manual_wildcard_is_adopted(tmp_path: Path) -> None:
    from dokploy_wizard.networking import DMARC_TXT_CONTENT

    backend = FakeCloudflareBackend(
        dns_records={
            "dokploy.example.com": [_grey_a("dokploy.example.com")],
            "*.example.com": [_grey_a("*.example.com")],
        }
    )
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_mail_state(),
        ownership_ledger=_ledger(_dns_row("dokploy.example.com")),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert backend.dns_creates == [
        ("example.com", SPF, False, "TXT"),
        ("mail.example.com", SPF, False, "TXT"),
        ("_dmarc.example.com", DMARC_TXT_CONTENT, False, "TXT"),
    ]
    assert sorted(phase.dns_resource_ids) == [
        "*.example.com",
        "_dmarc.example.com:TXT",
        "dokploy.example.com",
        "example.com:TXT",
        "mail.example.com:TXT",
    ]
    assert any("Adopted the existing grey A record for '*.example.com'" in note for note in phase.result.notes)


def test_txt_lane_retargets_owned_wrong_content_and_adopts_the_exact_match(tmp_path: Path) -> None:
    from dokploy_wizard.networking import DMARC_TXT_CONTENT

    backend = FakeCloudflareBackend(
        dns_records={
            "dokploy.example.com": [_grey_a("dokploy.example.com")],
            "*.example.com": [_grey_a("*.example.com")],
            "example.com": [_txt("example.com", "v=spf1 -all")],
            "mail.example.com": [_txt("mail.example.com", SPF)],
        }
    )
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_mail_state(),
        ownership_ledger=_ledger(
            _dns_row("dokploy.example.com"),
            _dns_row("*.example.com"),
            _dns_txt_row("example.com"),
        ),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    # A moved box rewrites our own SPF in place; an operator-placed exact
    # match is adopted, not recreated; only the never-published name creates.
    assert backend.dns_updates == [("example.com", "dns-example.com-txt", SPF, False, "TXT")]
    assert backend.dns_creates == [("_dmarc.example.com", DMARC_TXT_CONTENT, False, "TXT")]
    actions = {(record.hostname, record.action) for record in phase.result.dns_records}
    assert ("example.com", "update_existing") in actions
    assert ("mail.example.com", "reuse_existing") in actions
    assert any("Adopted the existing TXT record for 'mail.example.com'" in note for note in phase.result.notes)
    assert phase.result.outcome == "applied"


def test_foreign_txt_on_a_mail_policy_name_is_a_hard_error(tmp_path: Path) -> None:
    backend = _steady_direct_backend()
    backend.dns_records["example.com"] = [
        _txt("example.com", "v=spf1 include:_spf.other.example -all")
    ]
    with pytest.raises(CloudflareError, match="foreign TXT"):
        reconcile_networking(
            dry_run=False,
            raw_env=_raw_env(),
            desired_state=_mail_state(),
            ownership_ledger=_steady_direct_ledger(),
            backend=backend,
            traefik_dir=_traefik_home(tmp_path),
            restart_traefik=lambda _s: True,
        )


def test_prune_takes_a_stale_wizard_txt_row_and_spares_a_repurposed_one(tmp_path: Path) -> None:
    backend = _steady_direct_backend()
    backend.dns_records["mail.example.com"] = [_txt("mail.example.com", SPF)]
    backend.dns_records["example.com"] = [
        CloudflareDnsRecord(
            record_id="dns-old-spf",
            name="example.com",
            record_type="TXT",
            content="look up our mail policy",
            proxied=False,
        )
    ]
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        # No mail pack this pass: the relay is gone, so its SPF TXT is stale.
        desired_state=_desired_state(),
        ownership_ledger=_ledger(
            _dns_row("dokploy.example.com"),
            _dns_row("*.example.com"),
            _dns_txt_row("mail.example.com"),
            OwnedResource(
                resource_type="cloudflare_dns_record",
                resource_id="dns-old-spf",
                scope="zone:zone-123:example.com:TXT",
            ),
        ),
        backend=backend,
        traefik_dir=_traefik_home(tmp_path),
        restart_traefik=lambda _s: True,
    )
    assert backend.dns_deletions == ["dns-mail.example.com-txt"]
    assert any("Deleted stale DNS record for 'mail.example.com'" in note for note in phase.result.notes)
    assert any("no longer a wizard policy record" in note for note in phase.result.notes)


def test_module_gone_no_cloudflared_lane_remains() -> None:
    # ADR 0029 B6: the tunnel-era module and every import of it are gone; the
    # grep-style guard keeps them from creeping back.
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[2]
    grep = subprocess.run(
        ["grep", "-rn", "cloudflared", "src/dokploy_wizard", "--include=*.py"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    survivors = [
        line
        for line in grep.stdout.splitlines()
        # Comments and the compose-NAME constant may remember the era; an
        # import or a module attribute may not.
        if "import" in line.split(":", 2)[2] or "cloudflared.py" in line
    ]
    assert survivors == []
    assert not (root / "src/dokploy_wizard/dokploy/cloudflared.py").exists()
    result = subprocess.run(
        [sys.executable, "-c", "import dokploy_wizard.dokploy.cloudflared"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "No module named" in result.stderr


# -- credential resolution without an explicit account id ----------------------


def test_resolve_credentials_derives_account_and_zone_from_the_root_domain() -> None:
    """Box-measured 2026-12-15: the zone payload carries account.id, so the
    env file needs no CLOUDFLARE_ACCOUNT_ID at all."""
    backend = FakeCloudflareBackend()
    creds = _resolve_credentials(
        _raw_env({"CLOUDFLARE_ACCOUNT_ID": "", "CLOUDFLARE_ZONE_ID": ""}),
        _desired_state(),
        backend,
    )
    assert (creds.account_id, creds.zone_id) == ("account-derived", "zone-derived")
    assert backend.zone_pair_calls == ["example.com"]
    assert backend.zone_id_calls == [] and backend.account_by_zone_calls == []


def test_resolve_credentials_derives_account_when_zone_is_explicit() -> None:
    backend = FakeCloudflareBackend()
    creds = _resolve_credentials(
        _raw_env({"CLOUDFLARE_ACCOUNT_ID": ""}), _desired_state(), backend
    )
    assert (creds.account_id, creds.zone_id) == ("account-derived", "zone-123")
    assert backend.account_by_zone_calls == ["zone-123"]
    assert backend.zone_pair_calls == []


def test_resolve_credentials_explicit_account_keeps_the_disambiguating_lane() -> None:
    backend = FakeCloudflareBackend()
    creds = _resolve_credentials(
        _raw_env({"CLOUDFLARE_ZONE_ID": ""}), _desired_state(), backend
    )
    assert (creds.account_id, creds.zone_id) == ("account-123", "resolved-example.com")
    assert backend.zone_id_calls == ["account-123"]
    assert backend.zone_pair_calls == [] and backend.account_by_zone_calls == []


def test_resolve_credentials_full_explicit_pair_makes_no_calls() -> None:
    backend = FakeCloudflareBackend()
    creds = _resolve_credentials(_raw_env(), _desired_state(), backend)
    assert (creds.account_id, creds.zone_id) == ("account-123", "zone-123")
    assert not backend.zone_id_calls and not backend.zone_pair_calls


def test_resolve_credentials_no_zone_found_keeps_the_old_words() -> None:
    backend = FakeCloudflareBackend(zone_with_account=None)
    with pytest.raises(CloudflareError, match="could not find a matching zone"):
        _resolve_credentials(
            _raw_env({"CLOUDFLARE_ACCOUNT_ID": "", "CLOUDFLARE_ZONE_ID": ""}),
            _desired_state(),
            backend,
        )


def test_resolve_zone_with_account_parses_payload_and_flags_ambiguity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dokploy_wizard.networking.cloudflare import CloudflareApiBackend

    backend = CloudflareApiBackend(_raw_env())
    payloads: list[dict[str, Any]] = []

    def fake_request(*, method: str, path: str, params: Any = None) -> dict[str, Any]:
        del method, params
        assert path == "/zones"
        return payloads.pop(0)

    monkeypatch.setattr(backend, "_request_json", fake_request)

    payloads.append({"result": [{"name": "example.com", "id": "z1", "account": {"id": "a1"}}]})
    assert backend.resolve_zone_with_account("example.com") == ("z1", "a1")

    payloads.append(
        {
            "result": [
                {"name": "example.com", "id": "z1", "account": {"id": "a1"}},
                {"name": "example.com", "id": "z2", "account": {"id": "a2"}},
            ]
        }
    )
    with pytest.raises(CloudflareError, match="CLOUDFLARE_ACCOUNT_ID"):
        backend.resolve_zone_with_account("example.com")

    payloads.append({"result": [{"name": "example.com", "id": "z1"}]})
    with pytest.raises(CloudflareError, match="missing its account id"):
        backend.resolve_zone_with_account("example.com")
