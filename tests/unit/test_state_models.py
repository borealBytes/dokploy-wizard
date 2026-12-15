# pyright: reportMissingImports=false

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dokploy_wizard.state import (
    PACK_STATE_DOCUMENT_FILES,
    STATE_DOCUMENT_FILES,
    AppliedStateCheckpoint,
    DesiredState,
    RawEnvInput,
    StateValidationError,
    clear_state_documents,
    parse_env_file,
    resolve_desired_state,
)


def test_clear_state_documents_removes_pack_documents_too(tmp_path: Path) -> None:
    """Full teardown erases every document, not just the core four.

    Measured on the zero-state loop: a destroy-mode uninstall reported
    state_cleared=true while a stale gitea-provisioner.json survived (its
    dead token then poisoned the next from-zero install's identity lane).
    """

    names = [*STATE_DOCUMENT_FILES, *PACK_STATE_DOCUMENT_FILES, "inspection-snapshot.json"]
    for name in names:
        (tmp_path / name).write_text("{}", encoding="utf-8")
    unrelated = tmp_path / "compose-artifacts.json"
    unrelated.write_text("{}", encoding="utf-8")

    clear_state_documents(tmp_path)

    assert not any((tmp_path / name).exists() for name in names)
    assert unrelated.exists()


def test_clear_state_documents_removes_the_deploy_key_dir(tmp_path: Path) -> None:
    """ADR 0030: the state dir's ssh/ sibling document set dies with the state.

    The uninstall lane parks a copy OUTSIDE the state dir BEFORE the clear;
    a bare clear (no park) must still erase the private key.
    """

    key_dir = tmp_path / "ssh"
    key_dir.mkdir()
    (key_dir / "id_ed25519").write_text("PRIVATE\n", encoding="utf-8")
    (tmp_path / "host-ssh.json").write_text("{}", encoding="utf-8")

    clear_state_documents(tmp_path)

    assert not key_dir.exists()
    assert not (tmp_path / "host-ssh.json").exists()


def test_desired_state_resolution_is_deterministic(tmp_path: Path) -> None:
    env_a = tmp_path / "a.env"
    env_b = tmp_path / "b.env"

    env_a.write_text(
        "\n".join(
            [
                "STACK_NAME=my-stack",
                "ROOT_DOMAIN=example.com",
                "ENABLE_DOCUSEAL=true",
                "ENABLE_MATRIX=true",
                "CLOUDFLARE_ACCESS_OTP_EMAILS=owner@example.com,Owner@Example.COM,owner@example.com",
                "ENABLE_MOODLE=false",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env_b.write_text(
        "\n".join(
            [
                "ENABLE_MATRIX=true",
                "CLOUDFLARE_ACCESS_OTP_EMAILS=owner@example.com",
                "ENABLE_DOCUSEAL=true",
                "ROOT_DOMAIN=example.com",
                "STACK_NAME=my-stack",
                "ENABLE_MOODLE=false",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    desired_a = resolve_desired_state(parse_env_file(env_a))
    desired_b = resolve_desired_state(parse_env_file(env_b))

    assert desired_a.to_dict() == desired_b.to_dict()
    assert desired_a.fingerprint() == desired_b.fingerprint()
    assert desired_a.selected_packs == ("docuseal", "matrix")
    assert desired_a.enabled_packs == ("docuseal", "matrix")
    assert desired_a.hostnames["docuseal"] == "docuseal.example.com"
    assert desired_a.dokploy_api_url is None
    assert desired_a.cloudflare_access_otp_emails == ("owner@example.com",)
    assert desired_a.shared_core.network_name == "my-stack-shared"
    assert desired_a.shared_core.postgres is not None
    assert desired_a.shared_core.redis is not None
    assert [allocation.pack_name for allocation in desired_a.shared_core.allocations] == [
        "docuseal",
        "matrix",
    ]


def test_explicitly_disabled_dependency_is_not_silently_reenabled() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "my-stack",
                "ROOT_DOMAIN": "example.com",
                "PACKS": "moodle,matrix,seaweedfs,coder",
                "ENABLE_HEADSCALE": "false",
                "ENABLE_TAILSCALE": "false",
                "SEAWEEDFS_ACCESS_KEY": "seaweed-access",
                "SEAWEEDFS_SECRET_KEY": "seaweed-secret",
            },
        )
    )

    assert desired_state.selected_packs == ("coder", "matrix", "moodle", "seaweedfs")
    assert desired_state.enabled_packs == ("coder", "matrix", "moodle", "seaweedfs")
    assert "headscale" not in desired_state.hostnames
    assert [allocation.pack_name for allocation in desired_state.shared_core.allocations] == [
        "coder",
        "matrix",
        "moodle",
    ]


def test_models_round_trip_through_json() -> None:
    raw_input = RawEnvInput(
        format_version=1,
        values={
            "STACK_NAME": "my-stack",
            "ROOT_DOMAIN": "example.com",
        },
    )
    desired_state = DesiredState(
        format_version=1,
        stack_name="my-stack",
        root_domain="example.com",
        dokploy_url="https://dokploy.example.com",
        dokploy_api_url="https://dokploy.example.com",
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
        shared_core=resolve_desired_state(raw_input).shared_core,
    )
    applied_state = AppliedStateCheckpoint(
        format_version=1,
        desired_state_fingerprint=desired_state.fingerprint(),
        completed_steps=("preflight", "networking", "shared_core"),
    )

    raw_round_trip = RawEnvInput.from_dict(json.loads(json.dumps(raw_input.to_dict())))
    desired_round_trip = DesiredState.from_dict(json.loads(json.dumps(desired_state.to_dict())))
    applied_round_trip = AppliedStateCheckpoint.from_dict(
        json.loads(json.dumps(applied_state.to_dict()))
    )

    assert raw_round_trip == raw_input
    assert desired_round_trip == desired_state
    assert applied_round_trip == applied_state


def test_dokploy_api_config_requires_paired_url_and_key() -> None:
    with pytest.raises(StateValidationError, match="DOKPLOY_API_URL and DOKPLOY_API_KEY"):
        resolve_desired_state(
            RawEnvInput(
                format_version=1,
                values={
                    "STACK_NAME": "my-stack",
                    "ROOT_DOMAIN": "example.com",
                    "DOKPLOY_API_URL": "https://dokploy.example.com",
                },
            )
        )


def test_dokploy_api_url_is_resolved_into_desired_state() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "my-stack",
                "ROOT_DOMAIN": "example.com",
                "DOKPLOY_API_URL": "https://dokploy.example.com/",
                "DOKPLOY_API_KEY": "dokp-key-123",
            },
        )
    )

    assert desired_state.dokploy_api_url == "https://dokploy.example.com"


def test_desired_state_accepts_legacy_missing_or_null_tailscale_ssh_flag() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "my-stack",
                "ROOT_DOMAIN": "example.com",
            },
        )
    )
    payload = desired_state.to_dict()

    missing_payload = dict(payload)
    missing_payload.pop("tailscale_enable_ssh")
    null_payload = {**payload, "tailscale_enable_ssh": None}
    string_false_payload = {**payload, "tailscale_enable_ssh": "false"}
    string_true_payload = {**payload, "tailscale_enable_ssh": "true"}
    redacted_payload = {**payload, "tailscale_enable_ssh": "<REDACTED>"}

    assert DesiredState.from_dict(missing_payload).tailscale_enable_ssh is False
    assert DesiredState.from_dict(null_payload).tailscale_enable_ssh is False
    assert DesiredState.from_dict(string_false_payload).tailscale_enable_ssh is False
    assert DesiredState.from_dict(string_true_payload).tailscale_enable_ssh is True
    assert DesiredState.from_dict(redacted_payload).tailscale_enable_ssh is False
