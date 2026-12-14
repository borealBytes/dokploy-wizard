# ruff: noqa: E501
"""Cloudflare API-backend scope diagnostics for the ADR 0029 direct lane.

The tunnel-era scope matrix collapsed: the surviving verbs are zone DNS
(list/create/update/delete), the retirement deletes (tunnel, Access apps/
policies/provider), and the two scope validators. What still matters here is
that every permission failure surfaces as an OPERATOR-READABLE scope message
before anything is mutated, and that the tunnel delete survives the measured
cloudflared-drain race (error 1022).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dokploy_wizard.core.planner import build_shared_core_plan
from dokploy_wizard.networking import CloudflareDnsRecord
from dokploy_wizard.networking.cloudflare import (
    _TUNNEL_DELETE_ATTEMPTS,
    CloudflareApiBackend,
    CloudflareError,
)
from dokploy_wizard.networking.planner import reconcile_networking
from dokploy_wizard.state import (
    DesiredState,
    OwnershipLedger,
    RawEnvInput,
    resolve_desired_state,
)


def _raw_env(**overrides: str) -> RawEnvInput:
    values = {
        "CLOUDFLARE_ACCOUNT_ID": "account-123",
        "CLOUDFLARE_API_TOKEN": "token-123",
        "CLOUDFLARE_ZONE_ID": "zone-123",
        "ROOT_DOMAIN": "example.com",
        "STACK_NAME": "wizard-stack",
        "VPS_HOST": "203.0.113.9",
        "DOKPLOY_ADMIN_EMAIL": "ops@example.com",
    }
    values.update(overrides)
    return RawEnvInput(format_version=1, values=values)


def _desired_state() -> DesiredState:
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
        cloudflare_access_otp_emails=(),
        enabled_features=("dokploy", "headscale"),
        selected_packs=(),
        enabled_packs=(),
        hostnames={
            "dokploy": "dokploy.example.com",
            "headscale": "headscale.example.com",
        },
        seaweedfs_access_key=None,
        seaweedfs_secret_key=None,
        shared_core=build_shared_core_plan("wizard-stack", ()),
    )


def _api_backend(**overrides: str) -> CloudflareApiBackend:
    return CloudflareApiBackend(_raw_env(**overrides))


# -- scope validators ----------------------------------------------------------


def test_networking_rejects_zone_scope_before_planning_dns(tmp_path: Path) -> None:
    backend = _api_backend(CLOUDFLARE_MOCK_ZONE_OK="false")
    with pytest.raises(CloudflareError, match="zone for DNS"):
        reconcile_networking(
            dry_run=False,
            raw_env=_raw_env(),
            desired_state=_desired_state(),
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            backend=backend,
            traefik_dir=tmp_path,
            restart_traefik=lambda _s: True,
        )


def test_account_scope_is_not_touched_without_a_tunnel_row(tmp_path: Path) -> None:
    # The ADR 0029 token shape is ZONE-scoped. A converged (or fresh) box has
    # no tunnel row, so the account validator must never fire — a 403-capable
    # mock that raises unconditionally proves the call is absent.
    class NoAccountScope(CloudflareApiBackend):
        def validate_account_access(self, account_id: str) -> None:
            raise AssertionError("account scope must not be probed without a tunnel row")

    backend = NoAccountScope(
        _raw_env(CLOUDFLARE_MOCK_ACCOUNT_OK="true", CLOUDFLARE_MOCK_ZONE_OK="true")
    )
    phase = reconcile_networking(
        dry_run=False,
        raw_env=_raw_env(),
        desired_state=_desired_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
        traefik_dir=tmp_path,
        restart_traefik=lambda _s: True,
    )
    assert phase.result.outcome == "applied"  # fresh grey-A records created


def test_account_scope_error_names_the_retirement_lane() -> None:
    backend = _api_backend(CLOUDFLARE_MOCK_ACCOUNT_OK="false")
    with pytest.raises(CloudflareError, match="account"):
        backend.validate_account_access("account-123")


# -- DNS write shapes ----------------------------------------------------------


def test_cloudflare_api_backend_patches_grey_a_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retarget is a PATCH on the existing id: type flips to A, proxied off."""
    backend = _api_backend()
    calls: list[dict[str, object]] = []

    def fake_request_json(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {
            "result": {
                "content": "203.0.113.9",
                "id": "dns-dokploy",
                "name": "dokploy.example.com",
                "proxied": False,
                "type": "A",
            }
        }

    monkeypatch.setattr(backend, "_request_json", fake_request_json)

    record = backend.update_dns_record(
        "zone-123",
        record_id="dns-dokploy",
        hostname="dokploy.example.com",
        content="203.0.113.9",
        proxied=False,
        record_type="A",
    )

    assert record.record_id == "dns-dokploy"
    assert calls == [
        {
            "method": "PATCH",
            "path": "/zones/zone-123/dns_records/dns-dokploy",
            "body": {
                "content": "203.0.113.9",
                "name": "dokploy.example.com",
                "proxied": False,
                "type": "A",
            },
        }
    ]


def test_cloudflare_api_backend_creates_unproxied_a(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _api_backend()
    calls: list[dict[str, object]] = []

    def fake_request_json(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {
            "result": {
                "content": "203.0.113.9",
                "id": "dns-new",
                "name": "dokploy.example.com",
                "proxied": False,
                "type": "A",
            }
        }

    monkeypatch.setattr(backend, "_request_json", fake_request_json)

    record = backend.create_dns_record(
        "zone-123",
        hostname="dokploy.example.com",
        content="203.0.113.9",
        proxied=False,
        record_type="A",
    )

    assert record == CloudflareDnsRecord(
        record_id="dns-new",
        name="dokploy.example.com",
        record_type="A",
        content="203.0.113.9",
        proxied=False,
    )
    assert calls[0]["method"] == "POST"
    assert calls[0]["body"] == {
        "content": "203.0.113.9",
        "name": "dokploy.example.com",
        "proxied": False,
        "type": "A",
    }


# -- Access teardown reads ------------------------------------------------------


def test_find_access_application_by_domain_reads_the_bare_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _api_backend()

    def fake_request_json(**kwargs: object) -> dict[str, object]:
        assert kwargs["path"] == "/accounts/account-123/access/apps"
        return {
            "success": True,
            "result": [
                {
                    "id": "app-1",
                    "name": "gate",
                    "domain": "dokploy.example.com",
                    "type": "self_hosted",
                }
            ],
        }

    monkeypatch.setattr(backend, "_request_json", fake_request_json)

    app = backend.find_access_application_by_domain("account-123", "dokploy.example.com")

    assert app is not None
    assert app.app_id == "app-1"


# -- desired-state contract ------------------------------------------------------


def test_resolve_desired_state_keeps_access_opt_in_without_explicit_emails() -> None:
    # The recipient list stays an opt-in field: unset means empty, and the
    # teardown-only phase reports skipped without touching the Access API.
    desired_state = resolve_desired_state(_raw_env())
    assert desired_state.cloudflare_access_otp_emails == ()

    opted_in = resolve_desired_state(
        _raw_env(CLOUDFLARE_ACCESS_OTP_EMAILS="admin@example.com")
    )
    assert opted_in.cloudflare_access_otp_emails == ("admin@example.com",)


# -- Pass-4 field lesson: the tunnel delete races the cloudflared drain -----


def test_delete_tunnel_retries_active_connections_then_converges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dokploy_wizard.networking import cloudflare as cloudflare_module

    backend = _api_backend()
    attempts: list[str] = []
    sleeps: list[float] = []

    def _fake_request_json(**kwargs: object) -> dict[str, object]:
        attempts.append(str(kwargs["path"]))
        if len(attempts) < 3:
            raise CloudflareError(
                'Cloudflare API request failed with HTTP 400. {"success":false,'
                '"errors":[{"code":1022,"message":"This tunnel has active connections.'
                ' Please stop all cloudflared replicas, or wait a few minutes for'
                ' connections to close, then try again."}],"messages":[],"result":null}'
            )
        return {"success": True, "result": {}}

    monkeypatch.setattr(backend, "_request_json", _fake_request_json)
    monkeypatch.setattr(cloudflare_module, "_sleep", sleeps.append)

    backend.delete_tunnel("account-123", "tunnel-123")

    assert attempts == ["/accounts/account-123/cfd_tunnel/tunnel-123"] * 3
    # Backoff grows per attempt; the sleeper is data, not wall-clock.
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0]


def test_delete_tunnel_retries_are_bounded_and_still_loud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dokploy_wizard.networking import cloudflare as cloudflare_module

    backend = _api_backend()
    attempts: list[int] = []

    def _always_busy(**kwargs: object) -> dict[str, object]:
        attempts.append(1)
        raise CloudflareError(
            'Cloudflare API request failed with HTTP 400. {"errors":[{"code":1022,'
            '"message":"This tunnel has active connections."}]}'
        )

    monkeypatch.setattr(backend, "_request_json", _always_busy)
    monkeypatch.setattr(cloudflare_module, "_sleep", lambda seconds: None)

    with pytest.raises(CloudflareError, match="1022"):
        backend.delete_tunnel("account-123", "tunnel-123")
    assert len(attempts) == _TUNNEL_DELETE_ATTEMPTS


def test_delete_tunnel_does_not_retry_other_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dokploy_wizard.networking import cloudflare as cloudflare_module

    backend = _api_backend()
    attempts: list[int] = []

    def _forbidden(**kwargs: object) -> dict[str, object]:
        attempts.append(1)
        raise CloudflareError("Cloudflare API request failed with HTTP 403.")

    monkeypatch.setattr(backend, "_request_json", _forbidden)
    monkeypatch.setattr(cloudflare_module, "_sleep", lambda seconds: None)

    with pytest.raises(CloudflareError, match="HTTP 403"):
        backend.delete_tunnel("account-123", "tunnel-123")
    assert len(attempts) == 1
