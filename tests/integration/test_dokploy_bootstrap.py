# pyright: reportMissingImports=false

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from dokploy_wizard import cli
from dokploy_wizard.cli import run_install_flow
from dokploy_wizard.dokploy import (
    DokployBootstrapAuthError,
    DokployBootstrapAuthResult,
    DokployCoderBackend,
    DokployDocuSealBackend,
    DokployMoodleBackend,
    DokploySeaweedFsBackend,
    DokploySharedCoreBackend,
)
from dokploy_wizard.dokploy import coder as coder_module
from dokploy_wizard.dokploy import seaweedfs as seaweedfs_module
from dokploy_wizard.dokploy import shared_core as shared_core_module
from dokploy_wizard.networking import (
    CloudflareAccessApplication,
    CloudflareDnsRecord,
)
from dokploy_wizard.packs.docuseal import DocuSealBootstrapState
from dokploy_wizard.packs.headscale import HeadscaleResourceRecord
from dokploy_wizard.packs.seaweedfs import internal_s3_hostname
from dokploy_wizard.state import (
    RAW_INPUT_FILE,
    STATE_DOCUMENT_FILES,
    AppliedStateCheckpoint,
    ComposeArtifactHashState,
    RawEnvInput,
    StateValidationError,
    ensure_litellm_generated_keys,
    load_state_dir,
    resolve_desired_state,
    write_applied_checkpoint,
)
from dokploy_wizard.verification import ServiceVerificationResult
from tests.unit.fake_dokploy import FakeDokployApiClient
from tests.unit.test_docuseal_pack import FakeDokployDocuSealApiClient
from tests.unit.test_litellm_shared_core import _FakeLiteLLMAdminApi
from tests.unit.test_moodle_pack import FakeDokployMoodleApiClient

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"


@dataclass
class FakeDokployBackend:
    healthy_before_install: bool
    healthy_after_install: bool
    install_calls: int = 0
    ensure_public_route_calls: int = 0

    def is_healthy(self) -> bool:
        if self.install_calls == 0:
            return self.healthy_before_install
        return self.healthy_after_install

    def install(self) -> None:
        self.install_calls += 1

    def ensure_public_route(self) -> None:
        self.ensure_public_route_calls += 1


@dataclass
class FakeCloudflareBackend:
    dns_records: dict[str, CloudflareDnsRecord] | None = None
    ordered_certificate_hosts: list[tuple[str, ...]] = field(default_factory=list)
    create_dns_calls: int = 0
    access_apps: dict[str, CloudflareAccessApplication] = field(default_factory=dict)

    def validate_account_access(self, account_id: str) -> None:
        return None

    def validate_zone_access(self, zone_id: str) -> None:
        return None

    def list_dns_records(
        self,
        zone_id: str,
        *,
        hostname: str,
        record_type: str,
        content: str | None,
    ) -> tuple[CloudflareDnsRecord, ...]:
        if self.dns_records is None:
            self.dns_records = {}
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
        if self.dns_records is None:
            self.dns_records = {}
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
        if self.dns_records is None:
            self.dns_records = {}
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
        del account_id
        return self.access_apps.get(domain)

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


def _auth_required_raw_env() -> RawEnvInput:
    return RawEnvInput(
        format_version=1,
        values={
            "STACK_NAME": "guided-stack",
            "ROOT_DOMAIN": "example.com",
            "VPS_HOST": "203.0.113.9",
            "DOKPLOY_SUBDOMAIN": "dokploy",
            "DOKPLOY_ADMIN_EMAIL": "admin@example.com",
            "DOKPLOY_ADMIN_PASSWORD": "secret-123",
            "ENABLE_HEADSCALE": "true",
        },
    )


def _auth_email_only_raw_env() -> RawEnvInput:
    return RawEnvInput(
        format_version=1,
        values={
            "STACK_NAME": "openmerge",
            "ROOT_DOMAIN": "openmerge.me",
            "VPS_HOST": "203.0.113.9",
            "DOKPLOY_SUBDOMAIN": "dokploy",
            "DOKPLOY_ADMIN_EMAIL": "admin@example.com",
            "ENABLE_HEADSCALE": "true",
            "PACKS": "seaweedfs,coder",
            "SEAWEEDFS_ACCESS_KEY": "seaweed-access",
            "SEAWEEDFS_SECRET_KEY": "seaweed-secret",
        },
    )


def test_install_dry_run_produces_plan_without_writing_state(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    backend = FakeDokployBackend(healthy_before_install=False, healthy_after_install=False)
    networking_backend = FakeCloudflareBackend()

    summary = run_install_flow(
        env_file=FIXTURES_DIR / "cloudflare-valid.env",
        state_dir=state_dir,
        dry_run=True,
        bootstrap_backend=backend,
        networking_backend=networking_backend,
    )

    assert summary["bootstrap"]["outcome"] == "plan_only"
    assert summary["networking"]["outcome"] == "plan_only"
    assert summary["state_status"] == "fresh"
    assert not state_dir.exists()
    assert backend.install_calls == 0


def test_install_non_dry_run_persists_scaffold_and_marks_bootstrap_steps(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    backend = FakeDokployBackend(healthy_before_install=False, healthy_after_install=True)
    networking_backend = FakeCloudflareBackend()

    summary = run_install_flow(
        env_file=FIXTURES_DIR / "cloudflare-valid.env",
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=backend,
        networking_backend=networking_backend,
        headscale_backend=FakeHeadscaleBackend(),
    )

    loaded_state = load_state_dir(state_dir)

    assert summary["bootstrap"]["outcome"] == "applied"
    assert backend.install_calls == 1
    assert backend.ensure_public_route_calls == 1
    assert loaded_state.raw_input is not None
    assert loaded_state.desired_state is not None
    assert loaded_state.applied_state is not None
    assert loaded_state.ownership_ledger is not None
    assert loaded_state.applied_state.completed_steps == (
        "preflight",
        "dokploy_bootstrap",
        "networking",
        "shared_core",
        "headscale",
        # ADR 0029: the teardown-only Access phase is always applicable and
        # always LAST.
        "cloudflare_access",
    )
    # 7 stack resources plus the LiteLLM admin, Casdoor, and B6 zone-wildcard
    # DNS records. ADR 0029: the Cloudflare Tunnel row is gone from the ledger.
    assert len(loaded_state.ownership_ledger.resources) == 10
    assert summary["networking"]["outcome"] == "applied"
    assert summary["shared_core"]["outcome"] == "applied"
    assert summary["headscale"]["outcome"] == "applied"


def test_install_reuses_existing_matching_state_and_detects_already_present(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    first_backend = FakeDokployBackend(healthy_before_install=False, healthy_after_install=True)
    second_backend = FakeDokployBackend(healthy_before_install=True, healthy_after_install=True)
    first_networking_backend = FakeCloudflareBackend()

    headscale_backend = FakeHeadscaleBackend()
    run_install_flow(
        env_file=FIXTURES_DIR / "cloudflare-valid.env",
        state_dir=state_dir,
        dry_run=False,
        bootstrap_backend=first_backend,
        networking_backend=first_networking_backend,
        headscale_backend=headscale_backend,
    )
    second_networking_backend = FakeCloudflareBackend(
        dns_records={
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
            # The first pass published the LiteLLM admin hostname, so the rerun has to
            # see it as an existing record or the ownership ledger fails closed.
            "litellm.example.com": CloudflareDnsRecord(
                record_id="dns-litellm.example.com",
                name="litellm.example.com",
                record_type="A",
                content="203.0.113.9",
                proxied=False,
            ),
            # ADR 0020: the first pass also published the Casdoor hostname, so
            # the rerun has to see it as an existing record too.
            "auth.example.com": CloudflareDnsRecord(
                record_id="dns-auth.example.com",
                name="auth.example.com",
                record_type="A",
                content="203.0.113.9",
                proxied=False,
            ),
            # ADR 0029 B6: the managed zone wildcard rides the same posture.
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
        bootstrap_backend=second_backend,
        networking_backend=second_networking_backend,
        headscale_backend=headscale_backend,
    )

    assert summary["state_status"] == "existing"
    assert summary["bootstrap"]["outcome"] == "already_present"
    assert summary["networking"]["outcome"] == "already_present"
    assert summary["headscale"]["outcome"] == "already_present"
    assert second_backend.install_calls == 0
    assert second_backend.ensure_public_route_calls == 2


def test_install_auth_failure_leaves_fresh_scaffold_on_disk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_dir = tmp_path / "state"
    env_file = tmp_path / "install.env"
    raw_env = _auth_required_raw_env()

    class FakeAuthClient:
        def __init__(self, *, base_url: str) -> None:
            assert base_url == "http://127.0.0.1:3000"

        def ensure_api_key(
            self, *, admin_email: str, admin_password: str, key_name: str = "dokploy-wizard"
        ) -> DokployBootstrapAuthResult:
            del admin_email, admin_password, key_name
            raise DokployBootstrapAuthError("no working auth endpoint")

    monkeypatch.setattr(cli, "collect_host_facts", lambda _: object())
    monkeypatch.setattr(
        cli,
        "_prepare_install_host_prerequisites",
        lambda **kwargs: (kwargs["host_facts"], {}),
    )
    monkeypatch.setattr(cli, "run_preflight", lambda *_: object())
    monkeypatch.setattr(cli, "_qualify_dokploy_mutation_auth", lambda **_: None)
    monkeypatch.setattr(cli, "validate_preserved_phases", lambda **_: None)
    monkeypatch.setattr(
        cli,
        "execute_lifecycle_plan",
        lambda **_: (_ for _ in ()).throw(AssertionError("execute_lifecycle_plan should not run")),
    )
    monkeypatch.setattr(cli, "DokployBootstrapAuthClient", FakeAuthClient)

    with pytest.raises(DokployBootstrapAuthError, match="no working auth endpoint"):
        run_install_flow(
            env_file=env_file,
            state_dir=state_dir,
            dry_run=False,
            raw_env=raw_env,
            bootstrap_backend=FakeDokployBackend(True, True),
        )

    loaded_state = load_state_dir(state_dir)

    assert state_dir.exists()
    assert sorted(path.name for path in state_dir.iterdir()) == sorted(
        [*STATE_DOCUMENT_FILES, "litellm-generated-keys.json"]
    )
    assert loaded_state.raw_input is not None
    assert loaded_state.desired_state is not None
    assert loaded_state.applied_state is not None
    assert loaded_state.ownership_ledger is not None
    assert loaded_state.applied_state.completed_steps == ()
    assert "DOKPLOY_API_KEY" not in loaded_state.raw_input.values


def test_install_auth_success_refreshes_persisted_target_state_before_execution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_dir = tmp_path / "state"
    env_file = tmp_path / "install.env"
    raw_env = _auth_required_raw_env()

    class FakeAuthClient:
        def __init__(self, *, base_url: str) -> None:
            assert base_url == "http://127.0.0.1:3000"

        def ensure_api_key(
            self, *, admin_email: str, admin_password: str, key_name: str = "dokploy-wizard"
        ) -> DokployBootstrapAuthResult:
            assert admin_email == "admin@example.com"
            assert admin_password == "secret-123"
            assert key_name.startswith("dokploy-wizard")
            return DokployBootstrapAuthResult(
                api_key="dokp-key-123",
                api_url="http://127.0.0.1:3000",
                admin_email=admin_email,
                organization_id="org-1",
                used_sign_up=False,
                auth_path="/api/auth/sign-in/email",
                session_path="/api/user.session",
            )

    monkeypatch.setattr(cli, "collect_host_facts", lambda _: object())
    monkeypatch.setattr(
        cli,
        "_prepare_install_host_prerequisites",
        lambda **kwargs: (kwargs["host_facts"], {}),
    )
    monkeypatch.setattr(cli, "run_preflight", lambda *_: object())
    monkeypatch.setattr(cli, "_qualify_dokploy_mutation_auth", lambda **_: None)
    monkeypatch.setattr(cli, "validate_preserved_phases", lambda **_: None)
    monkeypatch.setattr(cli, "execute_lifecycle_plan", lambda **_: {"state_status": "fresh"})
    monkeypatch.setattr(cli, "DokployBootstrapAuthClient", FakeAuthClient)
    monkeypatch.setattr(
        cli,
        "DokployApiClient",
        lambda *, api_url, api_key, **kwargs: type(
            "_ValidDokployClient",
            (),
            {
                "__init__": lambda self: None,
                "list_projects": lambda self: (),
                "ai_providers_all": lambda self: (),
            },
        )(),
    )

    summary = run_install_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        raw_env=raw_env,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=FakeCloudflareBackend(),
    )

    loaded_state = load_state_dir(state_dir)
    persisted_raw_input = json.loads((state_dir / RAW_INPUT_FILE).read_text(encoding="utf-8"))

    assert summary["state_status"] == "fresh"
    assert loaded_state.raw_input is not None
    assert loaded_state.desired_state is not None
    assert loaded_state.applied_state is not None
    assert loaded_state.raw_input.values["DOKPLOY_API_KEY"] == "dokp-key-123"
    assert loaded_state.raw_input.values["DOKPLOY_API_URL"] == "http://127.0.0.1:3000"
    assert loaded_state.desired_state.dokploy_api_url == "http://127.0.0.1:3000"
    assert loaded_state.applied_state.completed_steps == ()
    assert persisted_raw_input["values"]["DOKPLOY_API_KEY"] == "dokp-key-123"
    assert "DOKPLOY_API_KEY=dokp-key-123" in env_file.read_text(encoding="utf-8")


def test_install_auth_rejects_missing_admin_password_for_env_file_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_dir = tmp_path / "state"
    env_file = tmp_path / "install.env"
    raw_env = _auth_email_only_raw_env()

    monkeypatch.setattr(cli, "collect_host_facts", lambda _: object())
    monkeypatch.setattr(
        cli,
        "_prepare_install_host_prerequisites",
        lambda **kwargs: (kwargs["host_facts"], {}),
    )
    monkeypatch.setattr(cli, "run_preflight", lambda *_: object())
    monkeypatch.setattr(cli, "validate_preserved_phases", lambda **_: None)

    with pytest.raises(StateValidationError, match="DOKPLOY_ADMIN_PASSWORD"):
        run_install_flow(
            env_file=env_file,
            state_dir=state_dir,
            dry_run=False,
            raw_env=raw_env,
            bootstrap_backend=FakeDokployBackend(True, True),
            networking_backend=FakeCloudflareBackend(),
        )


def test_install_rejects_partial_existing_state(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "raw-input.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "values": {
                    "STACK_NAME": "core-low-stack",
                    "ROOT_DOMAIN": "example.com",
                    "VPS_HOST": "203.0.113.9",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(
        StateValidationError,
        match="expected raw input, desired state, applied state, and ownership ledger",
    ):
        run_install_flow(
            env_file=FIXTURES_DIR / "cloudflare-valid.env",
            state_dir=state_dir,
            dry_run=False,
            bootstrap_backend=FakeDokployBackend(False, True),
            networking_backend=FakeCloudflareBackend(),
        )


@dataclass
class _FullStackClients:
    shared_core: FakeDokployApiClient
    moodle: FakeDokployMoodleApiClient
    docuseal: FakeDokployDocuSealApiClient
    seaweedfs: FakeDokployApiClient
    coder: FakeDokployApiClient


@dataclass
class _FullStackBackends:
    shared_core: DokploySharedCoreBackend
    moodle: DokployMoodleBackend
    docuseal: DokployDocuSealBackend
    seaweedfs: DokploySeaweedFsBackend
    coder: DokployCoderBackend


def test_full_stack_second_deploy_proof_rerun_skips_targeted_service_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    env_file = tmp_path / "full-stack.env"
    raw_env = _full_stack_raw_env()
    networking_backend = FakeCloudflareBackend()

    clients, first_backends, service_names = _build_full_stack_backends(
        raw_env=raw_env,
        state_dir=state_dir,
        monkeypatch=monkeypatch,
    )
    first_summary = run_install_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        raw_env=raw_env,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=networking_backend,
        shared_core_backend=first_backends.shared_core,
        seaweedfs_backend=first_backends.seaweedfs,
        coder_backend=first_backends.coder,
    )

    assert first_summary["shared_core"]["outcome"] == "applied"
    assert first_summary["moodle"]["outcome"] == "applied"
    assert first_summary["docuseal"]["outcome"] == "applied"
    assert first_summary["seaweedfs"]["outcome"] == "applied"
    assert first_summary["coder"]["outcome"] == "applied"
    assert _mutation_counts(clients, service_names) == {
        "shared_core": (1, 1, 1),
        "moodle": (1, 1, 1),
        "docuseal": (1, 1, 1),
        "seaweedfs": (1, 1, 1),
        "coder": (1, 1, 1),
    }

    _persist_missing_compose_hashes(
        state_dir=state_dir,
        clients=clients,
        service_names=service_names,
    )
    loaded_state = load_state_dir(state_dir)
    assert loaded_state.applied_state is not None
    assert set(loaded_state.applied_state.compose_artifact_hashes) >= set(
        service_names.values()
    )
    _rewind_applied_steps(
        state_dir,
        completed_steps=("preflight", "dokploy_bootstrap", "networking"),
    )

    second_clients_before = _mutation_counts(clients, service_names)
    _, second_backends, _ = _build_full_stack_backends(
        raw_env=raw_env,
        state_dir=state_dir,
        monkeypatch=monkeypatch,
        clients=clients,
    )
    second_summary = run_install_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        raw_env=raw_env,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=networking_backend,
        shared_core_backend=second_backends.shared_core,
        seaweedfs_backend=second_backends.seaweedfs,
        coder_backend=second_backends.coder,
    )
    second_clients_after = _mutation_counts(clients, service_names)

    assert {
        "shared_core",
        "moodle",
        "docuseal",
        "seaweedfs",
        "coder",
    }.issubset(set(second_summary["lifecycle"]["phases_to_run"]))
    assert second_summary["shared_core"]["outcome"] == "already_present"
    assert second_summary["moodle"]["outcome"] == "already_present"
    assert second_summary["docuseal"]["outcome"] == "already_present"
    assert second_summary["seaweedfs"]["outcome"] == "already_present"
    assert second_summary["coder"]["outcome"] == "already_present"
    assert _mutation_deltas(second_clients_before, second_clients_after) == {
        "shared_core": (0, 0, 0),
        "moodle": (0, 0, 0),
        "docuseal": (0, 0, 0),
        "seaweedfs": (0, 0, 0),
        "coder": (0, 0, 0),
    }


def test_full_stack_deploy_rerun_only_redeploys_service_with_changed_compose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    env_file = tmp_path / "full-stack-modify.env"
    initial_raw_env = _full_stack_raw_env()
    modified_raw_env = _full_stack_raw_env(CODER_SUBDOMAIN="studio")
    networking_backend = FakeCloudflareBackend()

    clients, first_backends, service_names = _build_full_stack_backends(
        raw_env=initial_raw_env,
        state_dir=state_dir,
        monkeypatch=monkeypatch,
    )
    run_install_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        raw_env=initial_raw_env,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=networking_backend,
        shared_core_backend=first_backends.shared_core,
        seaweedfs_backend=first_backends.seaweedfs,
        coder_backend=first_backends.coder,
    )

    _persist_missing_compose_hashes(
        state_dir=state_dir,
        clients=clients,
        service_names=service_names,
    )
    mutation_counts_before = _mutation_counts(clients, service_names)
    _, modify_backends, _ = _build_full_stack_backends(
        raw_env=modified_raw_env,
        state_dir=state_dir,
        monkeypatch=monkeypatch,
        clients=clients,
    )
    monkeypatch.setattr(
        "dokploy_wizard.dokploy.shared_core._can_connect_as_allocation",
        lambda container_name, allocation: True,
    )
    modify_summary = cli.run_modify_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        raw_env=modified_raw_env,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=networking_backend,
        shared_core_backend=modify_backends.shared_core,
        seaweedfs_backend=modify_backends.seaweedfs,
        coder_backend=modify_backends.coder,
    )
    mutation_counts_after = _mutation_counts(clients, service_names)

    assert "coder" in modify_summary["lifecycle"]["phases_to_run"]
    assert modify_summary["shared_core"]["outcome"] == "already_present"
    assert modify_summary["moodle"]["outcome"] == "already_present"
    assert modify_summary["docuseal"]["outcome"] == "already_present"
    assert modify_summary["seaweedfs"]["outcome"] == "already_present"
    assert modify_summary["coder"]["outcome"] == "already_present"
    assert _mutation_deltas(mutation_counts_before, mutation_counts_after) == {
        "shared_core": (0, 0, 0),
        "moodle": (0, 0, 0),
        "docuseal": (0, 0, 0),
        "seaweedfs": (0, 0, 0),
        "coder": (0, 1, 1),
    }


def test_full_stack_deploy_rerun_redeploys_unhealthy_service_instead_of_skipping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    env_file = tmp_path / "full-stack-unhealthy.env"
    raw_env = _full_stack_raw_env()
    networking_backend = FakeCloudflareBackend()

    clients, first_backends, service_names = _build_full_stack_backends(
        raw_env=raw_env,
        state_dir=state_dir,
        monkeypatch=monkeypatch,
    )
    run_install_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        raw_env=raw_env,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=networking_backend,
        shared_core_backend=first_backends.shared_core,
        seaweedfs_backend=first_backends.seaweedfs,
        coder_backend=first_backends.coder,
    )

    _persist_missing_compose_hashes(
        state_dir=state_dir,
        clients=clients,
        service_names=service_names,
    )
    _rewind_applied_steps(
        state_dir,
        completed_steps=("preflight", "dokploy_bootstrap", "networking"),
    )
    mutation_counts_before = _mutation_counts(clients, service_names)
    _, unhealthy_backends, _ = _build_full_stack_backends(
        raw_env=raw_env,
        state_dir=state_dir,
        monkeypatch=monkeypatch,
        clients=clients,
        unhealthy_services={"coder"},
    )
    rerun_summary = run_install_flow(
        env_file=env_file,
        state_dir=state_dir,
        dry_run=False,
        raw_env=raw_env,
        bootstrap_backend=FakeDokployBackend(True, True),
        networking_backend=networking_backend,
        shared_core_backend=unhealthy_backends.shared_core,
        seaweedfs_backend=unhealthy_backends.seaweedfs,
        coder_backend=unhealthy_backends.coder,
    )
    mutation_counts_after = _mutation_counts(clients, service_names)

    assert rerun_summary["coder"]["outcome"] == "already_present"
    assert _mutation_deltas(mutation_counts_before, mutation_counts_after) == {
        "shared_core": (0, 0, 0),
        "moodle": (0, 0, 0),
        "docuseal": (0, 0, 0),
        "seaweedfs": (0, 0, 0),
        "coder": (0, 1, 1),
    }


def _full_stack_raw_env(**overrides: str) -> RawEnvInput:
    values = {
        "STACK_NAME": "wizard-stack",
        "ROOT_DOMAIN": "example.com",
        "VPS_HOST": "203.0.113.9",
        "HOST_OS_ID": "ubuntu",
        "HOST_OS_VERSION_ID": "24.04",
        "HOST_CPU_COUNT": "4",
        "HOST_MEMORY_GB": "8",
        "HOST_DISK_GB": "100",
        "HOST_DOCKER_INSTALLED": "true",
        "HOST_DOCKER_DAEMON_REACHABLE": "true",
        "HOST_PORT_80_IN_USE": "false",
        "HOST_PORT_443_IN_USE": "false",
        "HOST_PORT_3000_IN_USE": "false",
        "HOST_ENVIRONMENT": "local",
        "DOKPLOY_BOOTSTRAP_HEALTHY": "true",
        "DOKPLOY_API_URL": "https://dokploy.example.com/api",
        "DOKPLOY_API_KEY": "api-key-123",
        "DOKPLOY_ADMIN_EMAIL": "admin@example.com",
        "DOKPLOY_ADMIN_PASSWORD": "secret-123",
        "CLOUDFLARE_API_TOKEN": "token-123",
        "CLOUDFLARE_ACCOUNT_ID": "account-123",
        "CLOUDFLARE_ZONE_ID": "zone-123",
        "CLOUDFLARE_ACCESS_OTP_EMAILS": "admin@example.com",
        "ENABLE_MOODLE": "true",
        "ENABLE_DOCUSEAL": "true",
        "ENABLE_CODER": "true",
        "ENABLE_SEAWEEDFS": "true",
        "AI_DEFAULT_API_KEY": "shared-ai-key",
        "AI_DEFAULT_BASE_URL": "https://models.example.com/v1",
        "SEAWEEDFS_ACCESS_KEY": "seaweed-access",
        "SEAWEEDFS_SECRET_KEY": "seaweed-secret",
    }
    values.update(overrides)
    return RawEnvInput(format_version=1, values=values)


def _build_full_stack_backends(
    *,
    raw_env: RawEnvInput,
    state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    clients: _FullStackClients | None = None,
    unhealthy_services: set[str] | None = None,
) -> tuple[_FullStackClients, _FullStackBackends, dict[str, str]]:
    desired_state = resolve_desired_state(raw_env)
    generated_keys = ensure_litellm_generated_keys(state_dir)
    unhealthy = unhealthy_services or set()
    service_names = {
        "shared_core": desired_state.shared_core.network_name,
        "moodle": f"{desired_state.stack_name}-moodle",
        "docuseal": f"{desired_state.stack_name}-docuseal",
        "seaweedfs": f"{desired_state.stack_name}-seaweedfs",
        "coder": f"{desired_state.stack_name}-coder",
    }
    moodle_allocation = _shared_allocation(desired_state=desired_state, pack_name="moodle")
    docuseal_allocation = _shared_allocation(desired_state=desired_state, pack_name="docuseal")
    coder_allocation = _shared_allocation(desired_state=desired_state, pack_name="coder")
    assert desired_state.shared_core.postgres is not None
    assert moodle_allocation.postgres is not None
    assert docuseal_allocation.postgres is not None
    assert coder_allocation.postgres is not None
    assert desired_state.seaweedfs_access_key is not None
    assert desired_state.seaweedfs_secret_key is not None

    if clients is None:
        clients = _FullStackClients(
            shared_core=FakeDokployApiClient(),
            moodle=FakeDokployMoodleApiClient(),
            docuseal=FakeDokployDocuSealApiClient(),
            seaweedfs=FakeDokployApiClient(),
            coder=FakeDokployApiClient(),
        )

    monkeypatch.setattr(coder_module, "_local_https_health_check", lambda url: True)
    monkeypatch.setattr(coder_module, "_public_https_health_check", lambda url: True)
    monkeypatch.setattr(
        coder_module,
        "_wait_for_public_https_health",
        lambda url: True,
    )
    monkeypatch.setattr(
        coder_module,
        "_coder_container_name",
        lambda service_name: f"{desired_state.stack_name}-coder-container",
    )
    monkeypatch.setattr(coder_module, "_wait_for_coder_bootstrap_api_ready", lambda hostname: None)
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: True)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module,
        "_list_templates",
        lambda **kwargs: tuple(
            {"name": template_name} for template_name in coder_module._required_template_names()
        ),
    )
    monkeypatch.setattr(
        coder_module,
        "_list_workspaces",
        lambda **kwargs: (coder_module._default_workspace_name(desired_state.hostnames["coder"]),),
    )
    monkeypatch.setattr(
        shared_core_module,
        "_find_container_name",
        lambda resource_name: f"{resource_name}-container",
    )
    monkeypatch.setattr(
        seaweedfs_module,
        "_docker_container_is_up",
        lambda service_name: (
            service_name != service_names["seaweedfs"] or "seaweedfs" not in unhealthy
        ),
    )

    shared_core_backend = DokploySharedCoreBackend(
        api_url="https://dokploy.example.com/api",
        api_key="api-key-123",
        stack_name=desired_state.stack_name,
        plan=desired_state.shared_core,
        litellm_env=dict(raw_env.values),
        allocation_provisioner=lambda allocations: None,
        litellm_generated_keys=generated_keys,
        litellm_admin_api=_FakeLiteLLMAdminApi({"status": "connected", "db": "connected"}),
        state_dir=state_dir,
        client=clients.shared_core,
    )
    monkeypatch.setattr(
        shared_core_backend,
        "_shared_core_runtime_ready_for_noop",
        lambda: "shared_core" not in unhealthy,
    )
    monkeypatch.setattr(shared_core_backend, "_wait_for_shared_core_containers", lambda: None)

    moodle_backend = DokployMoodleBackend(
        api_url="https://dokploy.example.com/api",
        api_key="api-key-123",
        stack_name=desired_state.stack_name,
        hostname=desired_state.hostnames["moodle"],
        admin_email=raw_env.values["DOKPLOY_ADMIN_EMAIL"],
        admin_password=raw_env.values["DOKPLOY_ADMIN_PASSWORD"],
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        postgres=moodle_allocation.postgres,
        state_dir=state_dir,
        client=cast(Any, clients.moodle),
    )
    monkeypatch.setattr(
        moodle_backend,
        "ensure_application_ready",
        lambda: ("Moodle already initialized.",),
    )
    monkeypatch.setattr(moodle_backend, "check_health", lambda *, service, url: True)

    docuseal_backend = DokployDocuSealBackend(
        api_url="https://dokploy.example.com/api",
        api_key="api-key-123",
        stack_name=desired_state.stack_name,
        hostname=desired_state.hostnames["docuseal"],
        admin_email=raw_env.values["DOKPLOY_ADMIN_EMAIL"],
        admin_password=raw_env.values["DOKPLOY_ADMIN_PASSWORD"],
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        postgres=docuseal_allocation.postgres,
        state_dir=state_dir,
        client=cast(Any, clients.docuseal),
    )
    monkeypatch.setattr(
        docuseal_backend,
        "ensure_application_ready",
        lambda *, secret_key_base_secret_ref: (
            DocuSealBootstrapState(
                initialized=True,
                secret_key_base_secret_ref=secret_key_base_secret_ref,
            ),
            ("DocuSeal already initialized.",),
        ),
    )
    monkeypatch.setattr(
        docuseal_backend,
        "_verify_current_application",
        lambda: _verification_result(
            service_name=service_names["docuseal"],
            passed="docuseal" not in unhealthy,
            detail="DocuSeal runtime ready.",
        ),
    )
    monkeypatch.setattr(docuseal_backend, "check_health", lambda *, service, url: True)
    monkeypatch.setattr(cli, "_build_moodle_backend", lambda **kwargs: moodle_backend)
    monkeypatch.setattr(cli, "_build_docuseal_backend", lambda **kwargs: docuseal_backend)

    seaweedfs_backend = DokploySeaweedFsBackend(
        api_url="https://dokploy.example.com/api",
        api_key="api-key-123",
        state_dir=state_dir,
        stack_name=desired_state.stack_name,
        hostname=internal_s3_hostname(desired_state.stack_name),
        access_key=desired_state.seaweedfs_access_key,
        secret_key=desired_state.seaweedfs_secret_key,
        client=clients.seaweedfs,
    )
    monkeypatch.setattr(seaweedfs_backend, "check_health", lambda *, service, url: True)

    coder_backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="api-key-123",
        stack_name=desired_state.stack_name,
        hostname=desired_state.hostnames["coder"],
        wildcard_hostname=desired_state.hostnames["coder-wildcard"],
        admin_email=raw_env.values["DOKPLOY_ADMIN_EMAIL"],
        admin_password=raw_env.values["DOKPLOY_ADMIN_PASSWORD"],
        postgres_service_name=desired_state.shared_core.postgres.service_name,
        postgres=coder_allocation.postgres,
        hermes_model=raw_env.values.get("HERMES_MODEL", "unsloth-active"),
        ai_default_base_url=raw_env.values["AI_DEFAULT_BASE_URL"],
        ai_default_api_key=generated_keys.virtual_keys["coder-hermes"],
        state_dir=state_dir,
        client=clients.coder,
    )
    monkeypatch.setattr(coder_backend, "ensure_application_ready", lambda: ("Coder ready.",))
    monkeypatch.setattr(
        coder_backend,
        "_verify_current_compose_application",
        lambda: _verification_result(
            service_name=service_names["coder"],
            passed="coder" not in unhealthy,
            detail="Coder bootstrap artifacts ready.",
            tier="bootstrap",
        ),
    )
    monkeypatch.setattr(coder_backend, "check_health", lambda *, service, url: True)

    return clients, _FullStackBackends(
        shared_core=shared_core_backend,
        moodle=moodle_backend,
        docuseal=docuseal_backend,
        seaweedfs=seaweedfs_backend,
        coder=coder_backend,
    ), service_names


def _shared_allocation(*, desired_state: Any, pack_name: str) -> Any:
    allocation = next(
        item for item in desired_state.shared_core.allocations if item.pack_name == pack_name
    )
    assert allocation.postgres is not None
    return allocation


def _rewind_applied_steps(state_dir: Path, *, completed_steps: tuple[str, ...]) -> None:
    loaded_state = load_state_dir(state_dir)
    assert loaded_state.applied_state is not None
    applied_state = loaded_state.applied_state
    write_applied_checkpoint(
        state_dir,
        AppliedStateCheckpoint(
            format_version=applied_state.format_version,
            desired_state_fingerprint=applied_state.desired_state_fingerprint,
            completed_steps=completed_steps,
            compose_artifact_hashes=dict(applied_state.compose_artifact_hashes),
            lifecycle_checkpoint_contract_version=(
                applied_state.lifecycle_checkpoint_contract_version
            ),
        ),
    )


def _persist_missing_compose_hashes(
    *, state_dir: Path, clients: _FullStackClients, service_names: dict[str, str]
) -> None:
    loaded_state = load_state_dir(state_dir)
    assert loaded_state.applied_state is not None
    applied_state = loaded_state.applied_state
    compose_hashes = dict(applied_state.compose_artifact_hashes)
    rendered_compose_by_service = {
        service_names["shared_core"]: clients.shared_core.compose_files_by_name[
            service_names["shared_core"]
        ],
        service_names["moodle"]: (
            clients.moodle.last_create_compose_file or clients.moodle.last_update_compose_file
        ),
        service_names["docuseal"]: (
            clients.docuseal.last_create_compose_file
            or clients.docuseal.last_update_compose_file
        ),
        service_names["seaweedfs"]: clients.seaweedfs.compose_files_by_name[
            service_names["seaweedfs"]
        ],
        service_names["coder"]: clients.coder.compose_files_by_name[service_names["coder"]],
    }
    for service_name, rendered_compose in rendered_compose_by_service.items():
        if service_name in compose_hashes:
            continue
        assert rendered_compose is not None
        compose_hashes[service_name] = ComposeArtifactHashState.from_rendered_compose(
            service_id=service_name,
            rendered_compose=rendered_compose,
        )
    write_applied_checkpoint(
        state_dir,
        AppliedStateCheckpoint(
            format_version=applied_state.format_version,
            desired_state_fingerprint=applied_state.desired_state_fingerprint,
            completed_steps=applied_state.completed_steps,
            compose_artifact_hashes=compose_hashes,
            lifecycle_checkpoint_contract_version=applied_state.lifecycle_checkpoint_contract_version,
        ),
    )


def _mutation_counts(
    clients: _FullStackClients, service_names: dict[str, str]
) -> dict[str, tuple[int, int, int]]:
    shared_counts = clients.shared_core.mutation_counts(service_names["shared_core"])
    seaweed_counts = clients.seaweedfs.mutation_counts(service_names["seaweedfs"])
    coder_counts = clients.coder.mutation_counts(service_names["coder"])
    return {
        "shared_core": (shared_counts.create, shared_counts.update, shared_counts.deploy),
        "moodle": (
            clients.moodle.create_compose_calls,
            clients.moodle.update_compose_calls,
            clients.moodle.deploy_calls,
        ),
        "docuseal": (
            clients.docuseal.create_compose_calls,
            clients.docuseal.update_compose_calls,
            clients.docuseal.deploy_calls,
        ),
        "seaweedfs": (seaweed_counts.create, seaweed_counts.update, seaweed_counts.deploy),
        "coder": (coder_counts.create, coder_counts.update, coder_counts.deploy),
    }


def _mutation_deltas(
    before: dict[str, tuple[int, int, int]], after: dict[str, tuple[int, int, int]]
) -> dict[str, tuple[int, int, int]]:
    return {
        service_name: (
            counts[0] - before[service_name][0],
            counts[1] - before[service_name][1],
            counts[2] - before[service_name][2],
        )
        for service_name, counts in after.items()
    }


def _verification_result(
    *,
    service_name: str,
    passed: bool,
    detail: str,
    tier: Literal["app", "bootstrap", "downstream"] = "app",
) -> ServiceVerificationResult:
    return ServiceVerificationResult(
        service_name=service_name,
        tier=tier,
        status="pass" if passed else "fail",
        detail=detail,
    )
