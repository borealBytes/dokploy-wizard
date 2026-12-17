# mypy: ignore-errors
# ruff: noqa: E501
# pyright: reportMissingImports=false, reportArgumentType=false, reportOptionalMemberAccess=false

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from dokploy_wizard.lifecycle.drift import LifecycleDriftError, validate_preserved_phases
from dokploy_wizard.networking import CloudflareDnsRecord
from dokploy_wizard.packs.docuseal.models import (
    DocuSealBootstrapState,
    DocuSealHealthState,
    DocuSealManagedResource,
    DocuSealResult,
)
from dokploy_wizard.packs.seaweedfs.models import (
    SeaweedFsHealthCheck,
    SeaweedFsManagedResource,
    SeaweedFsResult,
)
from dokploy_wizard.state import (
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
    ensure_litellm_generated_keys,
    resolve_desired_state,
)
from dokploy_wizard.tailscale.models import TailscaleNodeStatus

_UNUSED_BACKEND = cast(Any, object())


def _validate(
    *,
    raw_env: RawEnvInput,
    desired_state: Any,
    ownership_ledger: OwnershipLedger,
    preserved_phases: tuple[str, ...],
    state_dir: Any = None,
    bootstrap_backend: Any = _UNUSED_BACKEND,
    tailscale_backend: Any = _UNUSED_BACKEND,
    networking_backend: Any = _UNUSED_BACKEND,
    shared_core_backend: Any = _UNUSED_BACKEND,
    headscale_backend: Any = _UNUSED_BACKEND,
    matrix_backend: Any = _UNUSED_BACKEND,
    seaweedfs_backend: Any = _UNUSED_BACKEND,
    coder_backend: Any = _UNUSED_BACKEND,
    moodle_backend: Any | None = None,
    docuseal_backend: Any | None = None,
    tailscale_netns_backend: Any = None,
) -> Any:
    return validate_preserved_phases(
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=ownership_ledger,
        preserved_phases=preserved_phases,
        state_dir=state_dir,
        bootstrap_backend=bootstrap_backend,
        tailscale_backend=tailscale_backend,
        networking_backend=networking_backend,
        shared_core_backend=shared_core_backend,
        headscale_backend=headscale_backend,
        matrix_backend=matrix_backend,
        seaweedfs_backend=seaweedfs_backend,
        coder_backend=coder_backend,
        moodle_backend=moodle_backend,
        docuseal_backend=docuseal_backend,
        tailscale_netns_backend=tailscale_netns_backend,
    )


def test_validate_preserved_phases_still_rejects_cloudflare_access_drift_when_owned_resources_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "openmerge",
                "ROOT_DOMAIN": "openmerge.me",
                "VPS_HOST": "203.0.113.9",
                "CLOUDFLARE_ACCESS_OTP_EMAILS": "admin@example.com",
            },
        )
    )
    raw_env = RawEnvInput(
        format_version=1,
        values={"STACK_NAME": "openmerge", "ROOT_DOMAIN": "openmerge.me", "VPS_HOST": "203.0.113.9"},
    )
    ownership_ledger = OwnershipLedger(
        format_version=1,
        resources=(
            OwnedResource(
                resource_type="cloudflare_access_application",
                resource_id="app-litellm-admin",
                scope="account:account-123:access-app:litellm.openmerge.me",
            ),
        ),
    )

    monkeypatch.setattr(
        "dokploy_wizard.lifecycle.drift.reconcile_cloudflare_access",
        lambda **_: SimpleNamespace(
            result=SimpleNamespace(
                outcome="plan_only",
                otp_provider=SimpleNamespace(action="reuse_existing"),
                applications=(SimpleNamespace(action="create"),),
                policies=(SimpleNamespace(action="create"),),
            )
        ),
    )

    with pytest.raises(LifecycleDriftError, match="cloudflare_access"):
        _validate(
            raw_env=raw_env,
            desired_state=desired_state,
            ownership_ledger=ownership_ledger,
            preserved_phases=("cloudflare_access",),
        )


def test_validate_preserved_phases_rejects_invalid_shared_core_postgres_allocations() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "openmerge",
                "ROOT_DOMAIN": "openmerge.me",
                "VPS_HOST": "203.0.113.9",
                "ENABLE_MATRIX": "true",
                "MATRIX_SUBDOMAIN": "matrix.openmerge.me",
            },
        )
    )
    shared_core_backend = SimpleNamespace(
        get_network=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared"
        ),
        find_network_by_name=lambda resource_name: None,
        create_network=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_postgres_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-postgres"
        ),
        find_postgres_service_by_name=lambda resource_name: None,
        create_postgres_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_redis_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-redis"
        ),
        find_redis_service_by_name=lambda resource_name: None,
        create_redis_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_litellm_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-litellm"
        ),
        find_litellm_service_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_litellm_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        # ADR 0020: Casdoor is shared-core, so a converged box's backend resolves
        # the identity-provider service alongside the rest of the lane.
        get_casdoor_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-casdoor"
        ),
        find_casdoor_service_by_name=lambda resource_name: None,
        create_casdoor_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        validate_postgres_allocations=lambda allocations: False,
    )

    with pytest.raises(LifecycleDriftError, match="Shared-core Postgres allocations are not ready"):
        _validate(
            raw_env=RawEnvInput(
                format_version=1, values={"STACK_NAME": "openmerge", "ROOT_DOMAIN": "openmerge.me", "VPS_HOST": "203.0.113.9"}
            ),
            desired_state=desired_state,
            ownership_ledger=OwnershipLedger(
                format_version=1,
                resources=(
                    OwnedResource(
                        resource_type="shared_core_network",
                        resource_id="net-1",
                        scope="stack:openmerge:shared-network",
                    ),
                    OwnedResource(
                        resource_type="shared_core_postgres",
                        resource_id="pg-1",
                        scope="stack:openmerge:shared-postgres",
                    ),
                    OwnedResource(
                        resource_type="shared_core_redis",
                        resource_id="redis-1",
                        scope="stack:openmerge:shared-redis",
                    ),
                    OwnedResource(
                        resource_type="shared_core_litellm",
                        resource_id="litellm-1",
                        scope="stack:openmerge:shared-litellm",
                    ),
                    OwnedResource(
                        resource_type="shared_core_casdoor",
                        resource_id="casdoor-1",
                        scope="stack:openmerge:shared-casdoor",
                    ),
                ),
            ),
            preserved_phases=("shared_core",),
            shared_core_backend=shared_core_backend,
        )


def test_litellm_rerun_preserves_keys_and_ownership(tmp_path: Path) -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "openmerge",
                "ROOT_DOMAIN": "openmerge.me",
                "VPS_HOST": "203.0.113.9",
            },
        )
    )
    first_keys = ensure_litellm_generated_keys(tmp_path)
    second_keys = ensure_litellm_generated_keys(tmp_path)
    shared_core_backend = SimpleNamespace(
        get_network=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared"
        ),
        find_network_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_network=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_postgres_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-postgres"
        ),
        find_postgres_service_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_postgres_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_redis_service=lambda resource_id: None,
        find_redis_service_by_name=lambda resource_name: None,
        create_redis_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_mail_relay_service=lambda resource_id: None,
        find_mail_relay_service_by_name=lambda resource_name: None,
        create_mail_relay_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_litellm_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-litellm"
        ),
        find_litellm_service_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_litellm_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        # ADR 0020: the identity provider is part of the preserved shared-core
        # lane on any ROOT_DOMAIN box, so the rerun probe resolves it too.
        get_casdoor_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-casdoor"
        ),
        find_casdoor_service_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_casdoor_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        validate_postgres_allocations=lambda allocations: allocations
        == (
            desired_state.shared_core.litellm.postgres,
            desired_state.shared_core.casdoor.postgres,
        ),
        validate_litellm_config=lambda *, desired_state: desired_state.shared_core.litellm is not None,
        validate_litellm_virtual_keys=lambda: True,
    )

    assert second_keys == first_keys

    report = _validate(
        raw_env=RawEnvInput(
            format_version=1,
            values={"STACK_NAME": "openmerge", "ROOT_DOMAIN": "openmerge.me", "VPS_HOST": "203.0.113.9"},
        ),
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(
            format_version=1,
            resources=(
                OwnedResource(
                    resource_type="shared_core_network",
                    resource_id="net-1",
                    scope="stack:openmerge:shared-network",
                ),
                OwnedResource(
                    resource_type="shared_core_postgres",
                    resource_id="pg-1",
                    scope="stack:openmerge:shared-postgres",
                ),
                OwnedResource(
                    resource_type="shared_core_litellm",
                    resource_id="litellm-1",
                    scope="stack:openmerge:shared-litellm",
                ),
                OwnedResource(
                    resource_type="shared_core_casdoor",
                    resource_id="casdoor-1",
                    scope="stack:openmerge:shared-casdoor",
                ),
            ),
        ),
        preserved_phases=("shared_core",),
        shared_core_backend=shared_core_backend,
    )

    assert len(report.entries) == 1
    assert report.entries[0].phase == "shared_core"
    assert report.entries[0].status == "ok"


def test_validate_preserved_phases_rejects_stale_litellm_shared_core_config() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "openmerge",
                "ROOT_DOMAIN": "openmerge.me",
                "VPS_HOST": "203.0.113.9",
                "ENABLE_CODER": "true",
                "AI_DEFAULT_API_KEY": "shared-key",
                "AI_DEFAULT_BASE_URL": "https://models.example.com/v1",
            },
        )
    )
    shared_core_backend = SimpleNamespace(
        get_network=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared"
        ),
        find_network_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_network=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_postgres_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-postgres"
        ),
        find_postgres_service_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_postgres_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_redis_service=lambda resource_id: None,
        find_redis_service_by_name=lambda resource_name: None,
        create_redis_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_mail_relay_service=lambda resource_id: None,
        find_mail_relay_service_by_name=lambda resource_name: None,
        create_mail_relay_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_litellm_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-litellm"
        ),
        find_litellm_service_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_litellm_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        # ADR 0020: the shared-core probe lane now includes the IdP service.
        get_casdoor_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-casdoor"
        ),
        find_casdoor_service_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_casdoor_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        validate_postgres_allocations=lambda allocations: True,
        validate_litellm_config=lambda **_: False,
    )

    with pytest.raises(LifecycleDriftError, match="LiteLLM config no longer matches"):
        _validate(
            raw_env=RawEnvInput(
                format_version=1,
                values={
                    "STACK_NAME": "openmerge",
                    "ROOT_DOMAIN": "openmerge.me",
                "VPS_HOST": "203.0.113.9",
                    "ENABLE_CODER": "true",
                    "AI_DEFAULT_API_KEY": "shared-key",
                    "AI_DEFAULT_BASE_URL": "https://models.example.com/v1",
                },
            ),
            desired_state=desired_state,
            ownership_ledger=OwnershipLedger(
                format_version=1,
                resources=(
                    OwnedResource(
                        resource_type="shared_core_network",
                        resource_id="net-1",
                        scope="stack:openmerge:shared-network",
                    ),
                    OwnedResource(
                        resource_type="shared_core_postgres",
                        resource_id="pg-1",
                        scope="stack:openmerge:shared-postgres",
                    ),
                    OwnedResource(
                        resource_type="shared_core_litellm",
                        resource_id="litellm-1",
                        scope="stack:openmerge:shared-litellm",
                    ),
                    OwnedResource(
                        resource_type="shared_core_casdoor",
                        resource_id="casdoor-1",
                        scope="stack:openmerge:shared-casdoor",
                    ),
                ),
            ),
            preserved_phases=("shared_core",),
            shared_core_backend=shared_core_backend,
        )


def test_validate_preserved_phases_rejects_stale_litellm_virtual_keys() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "openmerge",
                "ROOT_DOMAIN": "openmerge.me",
                "VPS_HOST": "203.0.113.9",
                "ENABLE_CODER": "true",
                "AI_DEFAULT_API_KEY": "shared-key",
                "AI_DEFAULT_BASE_URL": "https://models.example.com/v1",
            },
        )
    )
    shared_core_backend = SimpleNamespace(
        get_network=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared"
        ),
        find_network_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_network=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_postgres_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-postgres"
        ),
        find_postgres_service_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_postgres_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_redis_service=lambda resource_id: None,
        find_redis_service_by_name=lambda resource_name: None,
        create_redis_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_mail_relay_service=lambda resource_id: None,
        find_mail_relay_service_by_name=lambda resource_name: None,
        create_mail_relay_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        get_litellm_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-litellm"
        ),
        find_litellm_service_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_litellm_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        # ADR 0020: the shared-core probe lane now includes the IdP service.
        get_casdoor_service=lambda resource_id: SimpleNamespace(
            resource_id=resource_id, resource_name="openmerge-shared-casdoor"
        ),
        find_casdoor_service_by_name=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        create_casdoor_service=lambda resource_name: SimpleNamespace(
            resource_id=resource_name, resource_name=resource_name
        ),
        validate_postgres_allocations=lambda allocations: True,
        validate_litellm_config=lambda **_: True,
        validate_litellm_virtual_keys=lambda: False,
    )

    with pytest.raises(LifecycleDriftError, match="LiteLLM virtual keys no longer match"):
        _validate(
            raw_env=RawEnvInput(
                format_version=1,
                values={
                    "STACK_NAME": "openmerge",
                    "ROOT_DOMAIN": "openmerge.me",
                "VPS_HOST": "203.0.113.9",
                    "ENABLE_CODER": "true",
                    "AI_DEFAULT_API_KEY": "shared-key",
                    "AI_DEFAULT_BASE_URL": "https://models.example.com/v1",
                },
            ),
            desired_state=desired_state,
            ownership_ledger=OwnershipLedger(
                format_version=1,
                resources=(
                    OwnedResource(
                        resource_type="shared_core_network",
                        resource_id="net-1",
                        scope="stack:openmerge:shared-network",
                    ),
                    OwnedResource(
                        resource_type="shared_core_postgres",
                        resource_id="pg-1",
                        scope="stack:openmerge:shared-postgres",
                    ),
                    OwnedResource(
                        resource_type="shared_core_litellm",
                        resource_id="litellm-1",
                        scope="stack:openmerge:shared-litellm",
                    ),
                    OwnedResource(
                        resource_type="shared_core_casdoor",
                        resource_id="casdoor-1",
                        scope="stack:openmerge:shared-casdoor",
                    ),
                ),
            ),
            preserved_phases=("shared_core",),
            shared_core_backend=shared_core_backend,
        )


def _direct_drift_dns_backend(*, ledger_ids: dict[str, str]) -> SimpleNamespace:
    """A zone holding exactly the grey A records the ledger names."""

    def list_dns_records(zone_id, *, hostname, record_type, content):
        del zone_id, record_type, content
        record_id = ledger_ids.get(hostname)
        if record_id is None:
            return ()
        return (
            CloudflareDnsRecord(
                record_id=record_id,
                name=hostname,
                record_type="A",
                content="203.0.113.9",
                proxied=False,
            ),
        )

    return SimpleNamespace(
        validate_account_access=lambda account_id: None,
        validate_zone_access=lambda zone_id: None,
        resolve_zone_id=lambda account_id, zone_name: "zone-123",
        list_dns_records=list_dns_records,
        create_dns_record=lambda zone_id, **kwargs: CloudflareDnsRecord(
            record_id="dns-new",
            name=kwargs["hostname"],
            record_type=kwargs.get("record_type", "CNAME"),
            content=kwargs["content"],
            proxied=kwargs["proxied"],
        ),
        update_dns_record=lambda zone_id, **kwargs: CloudflareDnsRecord(
            record_id=kwargs["record_id"],
            name=kwargs["hostname"],
            record_type=kwargs.get("record_type", "CNAME"),
            content=kwargs["content"],
            proxied=kwargs["proxied"],
        ),
        delete_dns_record=lambda zone_id, *, record_id: None,
        delete_tunnel=lambda account_id, tunnel_id: None,
    )


def _direct_drift_ledger(*, with_tunnel: bool) -> OwnershipLedger:
    rows = [
        OwnedResource(
            resource_type="cloudflare_dns_record",
            resource_id="dns-1",
            scope="zone:zone-123:dokploy.openmerge.me",
        ),
        OwnedResource(
            resource_type="cloudflare_dns_record",
            resource_id="dns-2",
            scope="zone:zone-123:headscale.openmerge.me",
        ),
        OwnedResource(
            resource_type="cloudflare_dns_record",
            resource_id="dns-3",
            scope="zone:zone-123:litellm.openmerge.me",
        ),
        # ADR 0020: the IdP hostname is wizard-owned DNS too.
        OwnedResource(
            resource_type="cloudflare_dns_record",
            resource_id="dns-4",
            scope="zone:zone-123:auth.openmerge.me",
        ),
        # ADR 0029 B6: the zone wildcard is managed on every apply.
        OwnedResource(
            resource_type="cloudflare_dns_record",
            resource_id="dns-5",
            scope="zone:zone-123:*.openmerge.me",
        ),
    ]
    if with_tunnel:
        rows.append(
            OwnedResource(
                resource_type="cloudflare_tunnel",
                resource_id="tunnel-123",
                scope="account:account-123",
            )
        )
    return OwnershipLedger(format_version=1, resources=rows)


DIRECT_LEDGER_IDS = {
    "dokploy.openmerge.me": "dns-1",
    "headscale.openmerge.me": "dns-2",
    "litellm.openmerge.me": "dns-3",
    "auth.openmerge.me": "dns-4",
    "*.openmerge.me": "dns-5",
}


def test_validate_preserved_phases_flags_pending_tunnel_retirement() -> None:
    """ADR 0029: a tunnel row in the ledger is drift even when every grey A
    converges — the retirement lane still has work to do, and a preserved
    phase must resume until the proxy era is gone."""
    raw_env = _networking_drift_raw_env()
    desired_state = resolve_desired_state(raw_env)

    with pytest.raises(LifecycleDriftError, match="tunnel-era retirement still pending"):
        _validate(
            raw_env=raw_env,
            desired_state=desired_state,
            ownership_ledger=_direct_drift_ledger(with_tunnel=True),
            preserved_phases=("networking",),
            networking_backend=_direct_drift_dns_backend(ledger_ids=DIRECT_LEDGER_IDS),
        )


def test_validate_preserved_phases_accepts_converged_direct_dns() -> None:
    """Every wizard hostname reads back as owned grey-A reuse and no tunnel
    row remains: the direct-ingress steady state is drift-free."""
    raw_env = _networking_drift_raw_env()
    desired_state = resolve_desired_state(raw_env)

    _validate(
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=_direct_drift_ledger(with_tunnel=False),
        preserved_phases=("networking",),
        networking_backend=_direct_drift_dns_backend(ledger_ids=DIRECT_LEDGER_IDS),
    )


def _networking_drift_raw_env() -> RawEnvInput:
    return RawEnvInput(
        format_version=1,
        values={
            "STACK_NAME": "openmerge",
            "ROOT_DOMAIN": "openmerge.me",
            "VPS_HOST": "203.0.113.9",
            "CLOUDFLARE_ACCOUNT_ID": "account-123",
            "CLOUDFLARE_ZONE_ID": "zone-123",
            "ENABLE_HEADSCALE": "true",
        },
    )


def _docuseal_plan_only_result(initialized: bool | None) -> SimpleNamespace:
    return SimpleNamespace(
        result=DocuSealResult(
            outcome="plan_only",
            enabled=True,
            hostname="docuseal.openmerge.me",
            service=DocuSealManagedResource("reuse_owned", "svc-docuseal", "openmerge-docuseal"),
            persistent_data=DocuSealManagedResource(
                "reuse_owned", "vol-docuseal", "openmerge-docuseal-data"
            ),
            bootstrap_state=DocuSealBootstrapState(
                initialized=initialized,
                secret_key_base_secret_ref="openmerge-docuseal-secret-key-base",
            ),
            health_state=DocuSealHealthState(
                url="https://docuseal.openmerge.me/up", path="/up", passed=None
            ),
            config=None,
            notes=(),
        )
    )


def _docuseal_drift_raw_env() -> RawEnvInput:
    return RawEnvInput(
        format_version=1,
        values={
            "STACK_NAME": "openmerge",
            "ROOT_DOMAIN": "openmerge.me",
                "VPS_HOST": "203.0.113.9",
            "ENABLE_DOCUSEAL": "true",
        },
    )


def test_validate_preserved_phases_accepts_docuseal_dry_run_unknown_bootstrap_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dry-run lane reports ``initialized=None`` (unknown), which is not drift.

    The probe compared the field truthily, so the unknown read as 'not
    initialized' and every noop-classified modify resumed from 'docuseal'
    forever (third masked probe bug measured on the box, after the tunnel
    ingress and virtual-key ones). An explicit False still drifts.
    """
    monkeypatch.setattr(
        "dokploy_wizard.lifecycle.drift.reconcile_docuseal",
        lambda **_: _docuseal_plan_only_result(None),
    )
    raw_env = _docuseal_drift_raw_env()
    docuseal_backend = SimpleNamespace(check_health=lambda *, service, url: True)

    _validate(
        raw_env=raw_env,
        desired_state=resolve_desired_state(raw_env),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        preserved_phases=("docuseal",),
        docuseal_backend=docuseal_backend,
    )


def test_validate_preserved_phases_rejects_docuseal_bootstrap_state_not_initialized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "dokploy_wizard.lifecycle.drift.reconcile_docuseal",
        lambda **_: _docuseal_plan_only_result(False),
    )
    raw_env = _docuseal_drift_raw_env()
    docuseal_backend = SimpleNamespace(check_health=lambda *, service, url: True)

    with pytest.raises(LifecycleDriftError, match="bootstrap state is not initialized"):
        _validate(
            raw_env=raw_env,
            desired_state=resolve_desired_state(raw_env),
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            preserved_phases=("docuseal",),
            docuseal_backend=docuseal_backend,
        )


def test_validate_preserved_phases_rejects_unhealthy_preserved_seaweedfs_and_coder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "openmerge",
                "ROOT_DOMAIN": "openmerge.me",
                "VPS_HOST": "203.0.113.9",
                "ENABLE_SEAWEEDFS": "true",
                "SEAWEEDFS_ACCESS_KEY": "key",
                "SEAWEEDFS_SECRET_KEY": "secret",
                "ENABLE_CODER": "true",
            },
        )
    )
    monkeypatch.setattr(
        "dokploy_wizard.lifecycle.drift.reconcile_seaweedfs",
        lambda **_: SimpleNamespace(
            result=SeaweedFsResult(
                outcome="already_present",
                enabled=True,
                hostname="s3.openmerge.me",
                service=SeaweedFsManagedResource("reuse_owned", "svc-sea", "openmerge-seaweedfs"),
                persistent_data=SeaweedFsManagedResource(
                    "reuse_owned", "vol-sea", "openmerge-seaweedfs-data"
                ),
                access_key="key",
                health_check=SeaweedFsHealthCheck(
                    url="https://s3.openmerge.me/status", passed=None
                ),
                notes=(),
            )
        ),
    )
    monkeypatch.setattr(
        "dokploy_wizard.lifecycle.drift.reconcile_coder",
        lambda **_: SimpleNamespace(
            result=SimpleNamespace(
                outcome="already_present",
                service=SimpleNamespace(
                    action="reuse_owned",
                    resource_id="svc-coder",
                    resource_name="openmerge-coder",
                ),
                persistent_data=SimpleNamespace(
                    action="reuse_owned",
                    resource_id="vol-coder",
                    resource_name="openmerge-coder-data",
                ),
                health_check=SimpleNamespace(url="https://coder.openmerge.me/healthz"),
            )
        ),
    )
    sea_backend = SimpleNamespace(check_health=lambda *, service, url: False)
    coder_backend = SimpleNamespace(check_health=lambda *, service, url: False)

    with pytest.raises(LifecycleDriftError, match="SeaweedFS health check no longer passes"):
        _validate(
            raw_env=RawEnvInput(
                format_version=1, values={"STACK_NAME": "openmerge", "ROOT_DOMAIN": "openmerge.me", "VPS_HOST": "203.0.113.9"}
            ),
            desired_state=desired_state,
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            preserved_phases=("seaweedfs",),
            seaweedfs_backend=sea_backend,
        )

    with pytest.raises(LifecycleDriftError, match="Coder health check no longer passes"):
        _validate(
            raw_env=RawEnvInput(
                format_version=1, values={"STACK_NAME": "openmerge", "ROOT_DOMAIN": "openmerge.me", "VPS_HOST": "203.0.113.9"}
            ),
            desired_state=desired_state,
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            preserved_phases=("coder",),
            coder_backend=coder_backend,
        )


def test_preserved_access_probe_is_state_dir_aware(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ADR 0020 correction 10 addendum: the dry-run probe must receive the
    # state dir or a door box re-plans the litellm gate it no longer wants —
    # every modify then resumes the access phase forever (box-measured).
    from pathlib import Path as _P

    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "openmerge",
                "ROOT_DOMAIN": "openmerge.me",
                "VPS_HOST": "203.0.113.9",
                "CLOUDFLARE_ACCESS_OTP_EMAILS": "admin@example.com",
                "CASDOOR_FRONT_DOOR": "1",
            },
        )
    )
    raw_env = RawEnvInput(
        format_version=1,
        values={"STACK_NAME": "openmerge", "ROOT_DOMAIN": "openmerge.me", "VPS_HOST": "203.0.113.9"},
    )
    captured: dict[str, Any] = {}

    def _fake(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(
            result=SimpleNamespace(
                outcome="skipped",
                otp_provider=None,
                applications=(),
                policies=(),
            )
        )

    monkeypatch.setattr(
        "dokploy_wizard.lifecycle.drift.reconcile_cloudflare_access", _fake
    )

    report = _validate(
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        preserved_phases=("cloudflare_access",),
        state_dir=_P(tmp_path),
    )

    assert report.entries[0].status == "ok"
    assert captured["state_dir"] == _P(tmp_path)

def test_preserved_access_probe_resumes_pending_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ADR 0020 correction 12, re-shaped by ADR 0029: the dry-run probe now
    # answers 'plan_only' when a teardown is pending — the preserved phase
    # is not healthy and the modify must resume it (else gates would never
    # come out). 'applied' no longer exists on a dry run: creation is gone.
    from dokploy_wizard.lifecycle.drift import LifecycleDriftError

    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "openmerge",
                "ROOT_DOMAIN": "openmerge.me",
                "VPS_HOST": "203.0.113.9",
                "CLOUDFLARE_ACCESS_OTP_EMAILS": "admin@example.com",
            },
        )
    )
    raw_env = RawEnvInput(
        format_version=1,
        values={"STACK_NAME": "openmerge", "ROOT_DOMAIN": "openmerge.me", "VPS_HOST": "203.0.113.9"},
    )
    monkeypatch.setattr(
        "dokploy_wizard.lifecycle.drift.reconcile_cloudflare_access",
        lambda **_: SimpleNamespace(
            result=SimpleNamespace(
                outcome="plan_only",
                otp_provider=None,
                applications=(),
                policies=(),
                notes=("would come out",),
            )
        ),
    )

    with pytest.raises(LifecycleDriftError, match="cloudflare_access"):
        _validate(
            raw_env=raw_env,
            desired_state=desired_state,
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            preserved_phases=("cloudflare_access",),
        )


# -- namespace-lane live health probe (ADR 0036 open item, landed) ------------------


class _HostedLaneProvisioner:
    """One namespace lane whose status socket either answers or stays silent."""

    def __init__(self, *, online: bool, ssh_enabled: bool | None = None) -> None:
        self.status_calls = 0
        self._status = (
            TailscaleNodeStatus(
                hostname="st-hosted",
                online=True,
                login_name=None,
                ipv4="100.64.0.1",
                ipv6=None,
                ssh_enabled=ssh_enabled,
            )
            if online
            else None
        )

    def ensure(self, **kwargs: object) -> TailscaleNodeStatus:
        raise AssertionError(f"dry run must not ensure: {kwargs}")

    def refresh(self, **kwargs: object) -> None:
        raise AssertionError(f"dry run must not refresh: {kwargs}")

    def status(self, *, net_id: str, hostname: str) -> TailscaleNodeStatus | None:
        del net_id, hostname
        self.status_calls += 1
        return self._status

    def teardown(self, *, net_id: str) -> None:
        del net_id
        raise AssertionError("dry run must not tear down")


def _hosted_only_posture() -> tuple[RawEnvInput, Any]:
    raw_env = RawEnvInput(
        format_version=1,
        values={
            "STACK_NAME": "st",
            "ROOT_DOMAIN": "example.com",
            "VPS_HOST": "203.0.113.9",
            "ENABLE_HEADSCALE": "true",
            "TAILNETS": "hosted",
            "TAILNET_HOSTED_MODE": "hosted",
            "TAILNET_HOSTED_HOSTNAME": "st-hosted",
            "TAILNET_HOSTED_AUTH_KEY": "pak-abc123",
        },
    )
    return raw_env, resolve_desired_state(raw_env)


def _hosted_ledger() -> OwnershipLedger:
    return OwnershipLedger(
        format_version=1,
        resources=(
            OwnedResource(
                resource_type="tailscale_node",
                resource_id="st-hosted@hosted",
                scope="stack:st:tailscale:hosted",
            ),
        ),
    )


def test_preserved_tailscale_phase_flags_an_offline_namespace_lane() -> None:
    raw_env, desired_state = _hosted_only_posture()
    provisioner = _HostedLaneProvisioner(online=False)
    with pytest.raises(LifecycleDriftError, match="hosted") as excinfo:
        _validate(
            raw_env=raw_env,
            desired_state=desired_state,
            ownership_ledger=_hosted_ledger(),
            preserved_phases=("tailscale",),
            tailscale_netns_backend=provisioner,
        )
    entries = cast(Any, excinfo.value).report.entries
    assert entries[0].status == "drift"
    assert "offline" in entries[0].detail
    assert provisioner.status_calls == 1


def test_preserved_tailscale_phase_accepts_an_online_namespace_lane() -> None:
    raw_env, desired_state = _hosted_only_posture()
    report = _validate(
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=_hosted_ledger(),
        preserved_phases=("tailscale",),
        tailscale_netns_backend=_HostedLaneProvisioner(online=True),
    )
    assert [entry.status for entry in report.entries] == ["ok"]


def test_namespace_lane_without_a_provisioner_keeps_the_ledger_proof() -> None:
    # The probe needs the provisioner; without it the dry-run carries the plan
    # alone, so a hosted-only box stays as green as it was before the probe.
    raw_env, desired_state = _hosted_only_posture()
    report = _validate(
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=_hosted_ledger(),
        preserved_phases=("tailscale",),
    )
    assert [entry.status for entry in report.entries] == ["ok"]


def test_preserved_tailscale_phase_flags_an_ssh_pref_drift() -> None:
    # The ENABLE_SSH toggle round-trips; the ⚠️ it used to skip — a live
    # lane whose RunSSH pref misses the toggle — now reads as drift, and the
    # apply converges it with an explicit --ssh re-up (no re-auth).
    raw_env, desired_state = _hosted_only_posture()
    provisioner = _HostedLaneProvisioner(online=True, ssh_enabled=True)
    with pytest.raises(LifecycleDriftError, match="hosted") as excinfo:
        _validate(
            raw_env=raw_env,
            desired_state=desired_state,
            ownership_ledger=_hosted_ledger(),
            preserved_phases=("tailscale",),
            tailscale_netns_backend=provisioner,
        )
    entries = cast(Any, excinfo.value).report.entries
    assert entries[0].status == "drift"
    assert "SSH prefs drifted" in entries[0].detail


def test_preserved_tailscale_phase_accepts_matching_ssh_prefs() -> None:
    raw_env, desired_state = _hosted_only_posture()
    report = _validate(
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=_hosted_ledger(),
        preserved_phases=("tailscale",),
        tailscale_netns_backend=_HostedLaneProvisioner(online=True, ssh_enabled=False),
    )
    assert [entry.status for entry in report.entries] == ["ok"]
