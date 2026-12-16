from __future__ import annotations

import importlib
import io
import subprocess
import tarfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI = REPO_ROOT / "bin" / "dokploy-wizard-remote"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(CLI), *args],
        check=False,
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
    )


def import_remote_cli_module() -> ModuleType:
    try:
        return importlib.import_module("dokploy_wizard.remote")
    except ModuleNotFoundError as exc:
        assert False, f"expected dokploy_wizard.remote module for remote CLI contract: {exc}"


class _FakeRemoteTransport:
    def __init__(self, *, output_callback: Any | None) -> None:
        self.output_callback = output_callback
        self.closed = False

    def ensure_dir(self, _remote_path: str) -> None:
        return None

    def upload(self, _local_path: Path, _remote_path: str) -> None:
        return None

    def chmod(self, _remote_path: str, _mode: int) -> None:
        return None

    def run(self, subcommand: str, _command: str, *, pty: bool = False) -> None:
        if self.output_callback is not None:
            self.output_callback(subcommand, "stdout", f"{subcommand} streamed")

    def close(self) -> None:
        self.closed = True


def _write_remote_env(tmp_path: Path, *, packs: str) -> Path:
    env_file = tmp_path / "install.env"
    env_file.write_text(
        "\n".join(
            [
                "ROOT_DOMAIN=openmerge.me",
                f"PACKS={packs}",
                "AI_DEFAULT_PROVIDER=openrouter",
                "AI_DEFAULT_MODEL=deepseek/deepseek-v4.1-flash:free",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return env_file


def _patch_successful_remote_run(
    monkeypatch: pytest.MonkeyPatch,
    remote_cli: ModuleType,
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def fake_connect(**kwargs: Any) -> _FakeRemoteTransport:
        captured["verbose"] = kwargs["verbose"]
        return _FakeRemoteTransport(output_callback=kwargs["output_callback"])

    monkeypatch.setattr(remote_cli.ParamikoRemoteTransport, "connect", fake_connect)
    monkeypatch.setattr(remote_cli, "_upload_remote_bundle", lambda **_kwargs: None)
    monkeypatch.setattr(remote_cli, "_extract_remote_bundle", lambda **_kwargs: None)
    return captured


def test_help_lists_expected_subcommands() -> None:
    assert CLI.exists(), f"expected remote CLI wrapper at {CLI}"

    result = run_cli("--help")

    assert result.returncode == 0
    assert "install" in result.stdout
    assert "modify" in result.stdout
    assert "uninstall" in result.stdout
    assert "upgrade" in result.stdout
    assert "inspect-state" in result.stdout
    assert "proof" in result.stdout
    assert "sync-identities" in result.stdout
    assert result.stderr == ""


def test_build_sync_identities_command_targets_remote_state() -> None:
    remote_cli = import_remote_cli_module()
    session = remote_cli.RemoteTransportSession(
        transport=object(),
        remote_root="/root/dokploy-wizard",
    )

    command = remote_cli._build_sync_identities_command(session)

    assert "sync-identities" in command
    assert "--env-file /root/dokploy-wizard/.install.env" in command
    assert "--state-dir /root/dokploy-wizard/state" in command


def test_build_modify_command_forwards_force_phase() -> None:
    remote_cli = import_remote_cli_module()
    session = remote_cli.RemoteTransportSession(
        transport=object(),
        remote_root="/root/dokploy-wizard",
    )

    command = remote_cli._build_modify_command(session, force_phase="coder")

    assert "--force-phase coder" in command

    plain = remote_cli._build_modify_command(session)

    assert "--force-phase" not in plain


def test_remote_parser_defaults_match_contract() -> None:
    remote_cli = import_remote_cli_module()

    parser = remote_cli.build_parser()
    install_args = parser.parse_args(["install", "--host", "example.com"])
    modify_args = parser.parse_args(["modify", "--host", "example.com"])
    proof_args = parser.parse_args(["proof", "--host", "example.com"])
    strict_proof_args = parser.parse_args(
        ["proof", "--host", "example.com", "--strict-idempotency"]
    )

    assert install_args.user == "root"
    assert str(install_args.remote_path) == "/root/dokploy-wizard"
    assert str(install_args.env_file) == ".install.env"
    assert install_args.verbose is True

    assert modify_args.user == "root"
    assert str(modify_args.remote_path) == "/root/dokploy-wizard"
    assert str(modify_args.env_file) == ".install.env"
    assert modify_args.verbose is True

    assert proof_args.user == "root"
    assert str(proof_args.remote_path) == "/root/dokploy-wizard"
    assert str(proof_args.env_file) == ".install.env"
    assert proof_args.verbose is True
    assert proof_args.strict_idempotency is False
    assert strict_proof_args.strict_idempotency is True


@pytest.mark.parametrize(
    "subcommand",
    ["install", "modify", "uninstall", "upgrade", "inspect-state", "proof"],
)
def test_remote_parser_accepts_verbose_for_each_subcommand(subcommand: str) -> None:
    remote_cli = import_remote_cli_module()

    parser = remote_cli.build_parser()
    args = parser.parse_args([subcommand, "--host", "example.com", "--verbose"])

    assert args.verbose is True


@pytest.mark.parametrize(
    "subcommand",
    ["install", "modify", "uninstall", "upgrade", "inspect-state", "proof"],
)
def test_remote_parser_accepts_quiet_remote_output_for_each_subcommand(
    subcommand: str,
) -> None:
    remote_cli = import_remote_cli_module()

    parser = remote_cli.build_parser()
    args = parser.parse_args([subcommand, "--host", "example.com", "--quiet-remote-output"])

    assert args.verbose is False


def test_remote_stream_lines_are_shown_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="moodle")
    captured = _patch_successful_remote_run(monkeypatch, remote_cli)

    exit_code = remote_cli.main(
        [
            "install",
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
        ]
    )

    stderr = capsys.readouterr().err
    assert exit_code == 0
    assert captured["verbose"] is True
    assert "[remote:install:stdout] install streamed" in stderr


def test_quiet_remote_output_suppresses_stream_lines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="moodle")
    captured = _patch_successful_remote_run(monkeypatch, remote_cli)

    exit_code = remote_cli.main(
        [
            "install",
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
            "--quiet-remote-output",
        ]
    )

    stderr = capsys.readouterr().err
    assert exit_code == 0
    assert captured["verbose"] is False
    assert "[remote:install:stdout]" not in stderr


@pytest.mark.parametrize("subcommand", ["install", "modify", "proof"])
def test_successful_lifecycle_prints_expected_service_urls_for_enabled_service_links(
    subcommand: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="docuseal,matrix,moodle,coder")
    _patch_successful_remote_run(monkeypatch, remote_cli)

    exit_code = remote_cli.main(
        [
            subcommand,
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
        ]
    )

    stderr = capsys.readouterr().err
    assert exit_code == 0
    assert "[remote] expected service URLs:" in stderr
    assert "ready for use" not in stderr
    dokploy_link = stderr.index("[remote]   Dokploy: https://dokploy.openmerge.me/")
    coder_link = stderr.index("[remote]   Coder: https://coder.openmerge.me/")
    docuseal_link = stderr.index("[remote]   DocuSeal: https://docuseal.openmerge.me/")
    moodle_link = stderr.index("[remote]   Moodle: https://moodle.openmerge.me/")
    # Links print in catalog order (ADR 0020 addendum: a hand list went stale
    # the night it was supposed to announce the new surfaces).
    matrix_link = stderr.index("[remote]   Matrix: https://matrix.openmerge.me/")
    # ADR 0020 addendum: matrix joined the catalog-driven printer (the hand
    # list dated from when it had "no link slot"). The coder wildcard route
    # stays unlisted — a route, not a service URL.
    assert dokploy_link < matrix_link < moodle_link < docuseal_link < coder_link
    assert "*.openmerge.me" not in stderr


@pytest.mark.parametrize(
    ("subcommand", "remote_command"),
    [
        ("install", "install"),
        ("modify", "modify"),
        ("proof", "mutate-install"),
    ],
)
def test_lifecycle_prints_expected_service_urls_before_long_mutation(
    subcommand: str,
    remote_command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="docuseal,matrix")
    _patch_successful_remote_run(monkeypatch, remote_cli)

    exit_code = remote_cli.main(
        [
            subcommand,
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
        ]
    )

    stderr = capsys.readouterr().err
    assert exit_code == 0
    assert stderr.count("[remote] expected service URLs:") == 1
    assert "ready for use" not in stderr
    url_notice = stderr.index("[remote] expected service URLs:")
    dokploy_link = stderr.index("[remote]   Dokploy: https://dokploy.openmerge.me/")
    started_mutation = stderr.index(f"[remote] starting remote command: {remote_command}")
    assert url_notice < dokploy_link < started_mutation


def test_successful_lifecycle_expected_service_urls_omits_disabled_pack_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="moodle")
    _patch_successful_remote_run(monkeypatch, remote_cli)

    exit_code = remote_cli.main(
        [
            "install",
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
        ]
    )

    stderr = capsys.readouterr().err
    assert exit_code == 0
    assert "[remote] expected service URLs:" in stderr
    assert "ready for use" not in stderr
    assert "[remote]   Dokploy: https://dokploy.openmerge.me/" in stderr
    assert "[remote]   Moodle: https://moodle.openmerge.me/" in stderr
    assert "Coder:" not in stderr
    assert "DocuSeal:" not in stderr


@pytest.mark.parametrize(
    "subcommand",
    ["install", "modify", "uninstall", "upgrade", "inspect-state", "proof"],
)
def test_each_remote_subcommand_has_help(subcommand: str) -> None:
    assert CLI.exists(), f"expected remote CLI wrapper at {CLI}"

    result = run_cli(subcommand, "--help")

    assert result.returncode == 0
    assert result.stderr == ""


def test_missing_host_fails_without_echoing_password(tmp_path: Path) -> None:
    assert CLI.exists(), f"expected remote CLI wrapper at {CLI}"

    password = "super-secret-password"
    env_file = tmp_path / "install.env"
    env_file.write_text(f"VPS_ROOT_PASSWORD={password}\n", encoding="utf-8")

    result = run_cli("install", "--env-file", str(env_file))

    assert result.returncode != 0
    assert "host" in result.stderr.lower()
    assert password not in result.stderr


@pytest.mark.parametrize("subcommand", ["install", "modify", "proof", "upgrade"])
def test_lifecycle_commands_accept_positional_env_file(subcommand: str) -> None:
    remote_cli = import_remote_cli_module()
    parser = remote_cli.build_parser()

    args = parser.parse_args([subcommand, "./.install-min.env"])
    remote_cli._validate_args(parser, args)

    assert str(args.env_file) == ".install-min.env"


def test_runtime_args_derive_host_and_password_from_positional_env_file(tmp_path: Path) -> None:
    remote_cli = import_remote_cli_module()
    env_file = tmp_path / "install.env"
    env_file.write_text(
        "VPS_HOST=env.example.com\nVPS_ROOT_PASSWORD=env-secret-password\n",
        encoding="utf-8",
    )
    parser = remote_cli.build_parser()
    args = parser.parse_args(["modify", str(env_file)])

    remote_cli._validate_args(parser, args)
    remote_cli._validate_runtime_args(parser, args)

    assert args.env_file == env_file
    assert args.host == "env.example.com"
    assert args.password == "env-secret-password"


def test_positional_env_connect_failure_is_clean_and_redacted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote_cli = import_remote_cli_module()
    secret = "secret-test-password"
    env_file = tmp_path / "install.env"
    env_file.write_text(
        f"VPS_HOST=127.0.0.1\nVPS_ROOT_PASSWORD={secret}\n",
        encoding="utf-8",
    )

    def fail_connect(**_kwargs: object) -> object:
        raise RuntimeError(f"authentication failed with password={secret}")

    monkeypatch.setattr(remote_cli.ParamikoRemoteTransport, "connect", fail_connect)

    exit_code = remote_cli.main(["modify", str(env_file), "--verbose"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "[remote] starting remote modify" in captured.err
    assert "connecting to root@127.0.0.1:22" in captured.err
    assert "Traceback" not in captured.err
    assert secret not in captured.err
    assert "<REDACTED>" in captured.err


def test_explicit_host_and_password_override_env_file_values(tmp_path: Path) -> None:
    remote_cli = import_remote_cli_module()
    env_file = tmp_path / "install.env"
    env_file.write_text(
        "VPS_HOST=env.example.com\nVPS_ROOT_PASSWORD=env-secret-password\n",
        encoding="utf-8",
    )
    parser = remote_cli.build_parser()
    args = parser.parse_args(
        [
            "proof",
            str(env_file),
            "--host",
            "flag.example.com",
            "--password",
            "flag-secret-password",
        ]
    )

    remote_cli._validate_args(parser, args)
    remote_cli._validate_runtime_args(parser, args)

    assert args.host == "flag.example.com"
    assert args.password == "flag-secret-password"


def test_positional_env_file_conflicts_with_different_env_file_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    remote_cli = import_remote_cli_module()
    positional_env = tmp_path / "positional.env"
    flag_env = tmp_path / "flag.env"
    parser = remote_cli.build_parser()
    args = parser.parse_args(["install", str(positional_env), "--env-file", str(flag_env)])

    with pytest.raises(SystemExit):
        remote_cli._validate_args(parser, args)

    captured = capsys.readouterr()
    assert "positional env file and --env-file refer to different paths" in captured.err


def test_install_help_surfaces_fresh_flag() -> None:
    assert CLI.exists(), f"expected remote CLI wrapper at {CLI}"

    result = run_cli("install", "--help")

    assert result.returncode == 0
    assert "--fresh" in result.stdout
    assert result.stderr == ""


def test_proof_help_surfaces_strict_idempotency_flag() -> None:
    assert CLI.exists(), f"expected remote CLI wrapper at {CLI}"

    result = run_cli("proof", "--help")

    assert result.returncode == 0
    assert "--strict-idempotency" in result.stdout
    assert result.stderr == ""


def test_uninstall_rejects_fresh_flag() -> None:
    assert CLI.exists(), f"expected remote CLI wrapper at {CLI}"

    result = run_cli("uninstall", "--host", "example.com", "--fresh")

    assert result.returncode != 0
    assert "fresh" in result.stderr.lower()


def test_fresh_requires_confirm_file() -> None:
    assert CLI.exists(), f"expected remote CLI wrapper at {CLI}"

    result = run_cli("install", "--host", "example.com", "--fresh")

    assert result.returncode != 0
    assert "confirm-file" in result.stderr.lower()
    assert "fresh" in result.stderr.lower()
    assert "connection" not in result.stderr.lower()


def test_fresh_is_not_applicable_to_uninstall() -> None:
    assert CLI.exists(), f"expected remote CLI wrapper at {CLI}"

    result = run_cli(
        "uninstall",
        "--host",
        "example.com",
        "--fresh",
        "--destroy-data",
    )

    assert result.returncode != 0
    assert "fresh" in result.stderr.lower()
    assert "uninstall" in result.stderr.lower()


def test_fresh_validation_errors_redact_password() -> None:
    assert CLI.exists(), f"expected remote CLI wrapper at {CLI}"

    password = "super-secret-password"
    result = run_cli(
        "install",
        "--host",
        "example.com",
        "--password",
        password,
        "--fresh",
    )

    assert result.returncode != 0
    assert "confirm-file" in result.stderr.lower()
    assert password not in result.stderr


def test_missing_env_file_verbose_fails_cleanly_without_traceback_or_password() -> None:
    assert CLI.exists(), f"expected remote CLI wrapper at {CLI}"

    password = "super-secret-password"
    result = run_cli(
        "proof",
        "--host",
        "example.com",
        "--password",
        password,
        "--env-file",
        "/tmp/does-not-exist",
        "--verbose",
    )

    assert result.returncode != 0
    assert "install env file does not exist: /tmp/does-not-exist" in result.stderr
    assert "[remote] starting remote proof" in result.stderr
    assert "[remote] remote proof failed" in result.stderr
    assert "Traceback" not in result.stderr
    assert password not in result.stderr


def test_create_repo_archive_excludes_local_env_backups(tmp_path: Path) -> None:
    remote_cli = import_remote_cli_module()
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / "keep.txt").write_text("safe\n", encoding="utf-8")
    (repo_root / ".install.env.example").write_text("safe-example\n", encoding="utf-8")
    (repo_root / ".install.env.bak").write_text("secret\n", encoding="utf-8")
    (repo_root / ".install.env.swp").write_text("secret\n", encoding="utf-8")
    (repo_root / ".fresh-vps-validation.env.backup").write_text("secret\n", encoding="utf-8")

    archive_path = tmp_path / "repo.tar.gz"
    remote_cli._create_repo_archive(repo_root=repo_root, destination=archive_path)

    with tarfile.open(archive_path, "r:gz") as archive:
        members = set(archive.getnames())

    assert "keep.txt" in members
    assert ".install.env.example" in members
    assert ".install.env.bak" not in members
    assert ".install.env.swp" not in members
    assert ".fresh-vps-validation.env.backup" not in members


def test_runtime_error_redaction_masks_env_payload_values() -> None:
    remote_cli = import_remote_cli_module()
    password = "super-secret-password"
    sentinel = "SECRET_TEST_MOODLE_SMTP_VALUE"

    message = remote_cli._redact_runtime_message(
        (
            f"ssh failed with {password}\n"
            "# dokploy-wizard-env marker=dokploy-wizard owner=moodle "
            "key=MOODLE_SMTP_PASSWORD fingerprint=sha256:def456\n"
            f"MOODLE_SMTP_PASSWORD={sentinel}"
        ),
        password=password,
    )

    assert password not in message
    assert sentinel not in message
    assert "MOODLE_SMTP_PASSWORD=<REDACTED>" in message
    assert "fingerprint=sha256:def456" in message


def test_verbose_progress_output_redacts_password_env_payload_and_docker_pat() -> None:
    remote_cli = import_remote_cli_module()
    password = "super-secret-password"
    env_secret = "SECRET_TEST_MOODLE_SMTP_VALUE"
    docker_pat = "ghp_SECRETTESTDOCKERPATVALUE"
    stream = io.StringIO()
    reporter = remote_cli._RemoteProgressReporter(
        verbose=True,
        password=password,
        stream=stream,
    )

    reporter.progress(f"connecting with password={password}")
    reporter.remote_output(
        "mutate-install",
        "stdout",
        "# dokploy-wizard-env marker=dokploy-wizard owner=moodle "
        "key=MOODLE_SMTP_PASSWORD fingerprint=sha256:def456",
    )
    reporter.remote_output(
        "mutate-install",
        "stdout",
        f"MOODLE_SMTP_PASSWORD={env_secret}",
    )
    reporter.remote_output("mutate-install", "stderr", f"DOCKER_PAT={docker_pat}")

    output = stream.getvalue()
    assert password not in output
    assert env_secret not in output
    assert docker_pat not in output
    assert "MOODLE_SMTP_PASSWORD=<REDACTED>" in output
    assert "DOCKER_PAT=<REDACTED>" in output


def test_non_verbose_progress_output_suppresses_remote_stream_lines() -> None:
    remote_cli = import_remote_cli_module()
    stream = io.StringIO()
    reporter = remote_cli._RemoteProgressReporter(
        verbose=False,
        password="super-secret-password",
        stream=stream,
    )

    reporter.remote_output("mutate-install", "progress", "still running mutate-install")
    reporter.remote_output("mutate-install", "stdout", "normal install output")

    assert stream.getvalue() == ""


class _RecordingRemoteTransport(_FakeRemoteTransport):
    """Fake transport that also captures every command sent to the host."""

    def __init__(self) -> None:
        super().__init__(output_callback=None)
        self.commands: list[tuple[str, str]] = []
        self.pty_calls: list[tuple[str, bool]] = []

    def run(self, subcommand: str, command: str, *, pty: bool = False) -> None:
        self.commands.append((subcommand, command))
        self.pty_calls.append((subcommand, pty))


def _patch_recording_remote_run(
    monkeypatch: pytest.MonkeyPatch,
    remote_cli: ModuleType,
) -> _RecordingRemoteTransport:
    transport = _RecordingRemoteTransport()

    monkeypatch.setattr(
        remote_cli.ParamikoRemoteTransport,
        "connect",
        lambda **_kwargs: transport,
    )
    monkeypatch.setattr(remote_cli, "_upload_remote_bundle", lambda **_kwargs: None)
    monkeypatch.setattr(remote_cli, "_extract_remote_bundle", lambda **_kwargs: None)
    return transport


def test_remote_upgrade_check_builds_read_only_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="moodle,coder")
    transport = _patch_recording_remote_run(monkeypatch, remote_cli)

    exit_code = remote_cli.main(
        [
            "upgrade",
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
            "--check",
        ]
    )

    assert exit_code == 0
    assert [subcommand for subcommand, _ in transport.commands] == ["upgrade"]
    command = transport.commands[0][1]
    assert "./bin/dokploy-wizard upgrade" in command
    assert "--check" in command
    assert "--non-interactive" in command
    assert "--litellm" not in command
    assert "--confirm-file" not in command


def test_remote_upgrade_apply_passes_tag_allow_major_and_uploaded_confirm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="moodle,coder")
    confirm_file = tmp_path / "upgrade.confirm"
    confirm_file.write_text("upgrade the stack\n", encoding="utf-8")
    transport = _patch_recording_remote_run(monkeypatch, remote_cli)

    exit_code = remote_cli.main(
        [
            "upgrade",
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
            "--litellm",
            "v1.84.0-stable",
            "--allow-major",
            "--confirm-file",
            str(confirm_file),
        ]
    )

    assert exit_code == 0
    command = transport.commands[0][1]
    assert "--litellm" in command and "v1.84.0-stable" in command
    assert "--allow-major" in command
    assert "--check" not in command
    # The confirmation file is uploaded and referenced by its remote path.
    assert f"--confirm-file {confirm_file}" in command


def test_remote_upgrade_litellm_requires_confirm_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="moodle,coder")

    with pytest.raises(SystemExit) as exit_info:
        remote_cli.main(
            [
                "upgrade",
                "--host",
                "example.com",
                "--password",
                "super-secret-password",
                "--env-file",
                str(env_file),
                "--litellm",
                "v1.84.0-stable",
            ]
        )

    assert exit_info.value.code == 2
    assert "--confirm-file" in capsys.readouterr().err


def test_deploy_key_path_derives_from_the_env_file() -> None:
    """ADR 0030 convention: the key lives beside the env file it unlocks."""

    remote_cli = import_remote_cli_module()
    from pathlib import Path as _Path

    assert remote_cli._deploy_key_path(_Path("/x/.install.env")) == _Path(
        "/x/.install.ssh_ed25519"
    )
    assert remote_cli._deploy_key_path(_Path("/opt/y.proof.env")) == _Path(
        "/opt/y.proof.ssh_ed25519"
    )


def test_build_host_ssh_rollback_command_targets_remote_state() -> None:
    remote_cli = import_remote_cli_module()
    session = remote_cli.RemoteTransportSession(
        transport=object(),
        remote_root="/root/dokploy-wizard",
    )

    command = remote_cli._build_host_ssh_rollback_command(session)

    assert "host-ssh" in command
    assert "--rollback" in command
    assert "--state-dir /root/dokploy-wizard/state" in command


# -- failed-pass deploy-key salvage (ADR 0030 addendum, 2026-12-16) ----------

_SALVAGE_PUB = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHl2G3dV5TTRtDJ0zQ0FBv1oCQXK3"
    "hYq4m2T0Fgqz5jQ dokploy-wizard-deploy\n"
)


RemoteCommandFailure = importlib.import_module(
    "dokploy_wizard.remote_transport"
).RemoteCommandFailure


class _FailingInstallTransport(_RecordingRemoteTransport):
    """Records commands, dies on the mutating pass, serves the box's key pair."""

    def __init__(self, *, fail_subcommand: str) -> None:
        super().__init__()
        self.fail_subcommand = fail_subcommand

    def run(self, subcommand: str, command: str, *, pty: bool = False) -> None:
        super().run(subcommand, command, pty=pty)
        if subcommand == self.fail_subcommand:
            raise RemoteCommandFailure(f"remote command failed for {subcommand}")

    def download_text(self, remote_path: str) -> str | None:
        if remote_path.endswith("ssh/id_ed25519"):
            return "NEW-BOX-PRIVATE\n"
        if remote_path.endswith("ssh/id_ed25519.pub"):
            return _SALVAGE_PUB
        return None


def _patch_salvage_remote_run(
    monkeypatch: pytest.MonkeyPatch,
    remote_cli: ModuleType,
    *,
    fail_subcommand: str,
) -> _FailingInstallTransport:
    transport = _FailingInstallTransport(fail_subcommand=fail_subcommand)
    monkeypatch.setattr(
        remote_cli.ParamikoRemoteTransport,
        "connect",
        lambda **_kwargs: transport,
    )
    monkeypatch.setattr(remote_cli, "_upload_remote_bundle", lambda **_kwargs: None)
    monkeypatch.setattr(remote_cli, "_extract_remote_bundle", lambda **_kwargs: None)
    return transport


def test_failed_install_salvages_deploy_key_while_password_session_is_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="moodle")
    _patch_salvage_remote_run(monkeypatch, remote_cli, fail_subcommand="install")
    monkeypatch.setattr(remote_cli, "_wan_key_login_works", lambda **_kwargs: True)

    exit_code = remote_cli.main(
        [
            "install",
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
        ]
    )

    assert exit_code == 1
    key_path = tmp_path / "install.ssh_ed25519"
    assert key_path.read_text(encoding="utf-8") == "NEW-BOX-PRIVATE\n"
    assert key_path.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "install.ssh_ed25519.pub").read_text(encoding="utf-8") == _SALVAGE_PUB


def test_salvage_verifies_the_fetched_key_not_a_stale_local_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="moodle")
    key_path = tmp_path / "install.ssh_ed25519"
    key_path.write_text("OLD-BOX-PRIVATE\n", encoding="utf-8")
    key_path.chmod(0o600)
    _patch_salvage_remote_run(monkeypatch, remote_cli, fail_subcommand="install")

    verified_paths: list[str] = []

    def fake_wan_login(*, key_path: Path, **_kwargs: Any) -> bool:
        verified_paths.append(Path(key_path).read_text(encoding="utf-8"))
        return True

    monkeypatch.setattr(remote_cli, "_wan_key_login_works", fake_wan_login)

    exit_code = remote_cli.main(
        [
            "install",
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
        ]
    )

    assert exit_code == 1
    # the fetched key is proven from a temp file, never the stale local copy
    assert verified_paths == ["NEW-BOX-PRIVATE\n"]
    assert key_path.read_text(encoding="utf-8") == "NEW-BOX-PRIVATE\n"


def test_failed_uninstall_does_not_run_deploy_key_salvage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="moodle")
    confirm_file = tmp_path / "destroy.confirm"
    confirm_file.write_text("destroy\n", encoding="utf-8")
    _patch_salvage_remote_run(monkeypatch, remote_cli, fail_subcommand="uninstall")
    monkeypatch.setattr(remote_cli, "_wan_key_login_works", lambda **_kwargs: True)

    exit_code = remote_cli.main(
        [
            "uninstall",
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
            "--destroy-data",
            "--confirm-file",
            str(confirm_file),
        ]
    )

    assert exit_code == 1
    assert not (tmp_path / "install.ssh_ed25519").exists()


def test_first_login_refreshes_the_sidecar_when_the_box_key_rotated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Success paths must heal a stale sidecar (provider reinstall rotates
    the keypair; ADR 0030 addendum, measured 2026-12-16)."""
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="moodle")
    key_path = tmp_path / "install.ssh_ed25519"
    key_path.write_text("OLD-BOX-PRIVATE\n", encoding="utf-8")
    key_path.chmod(0o600)
    old_pub = key_path.with_name("install.ssh_ed25519.pub")
    old_pub.write_text(_SALVAGE_PUB.replace("z5jQ", "z5jR"), encoding="utf-8")
    _patch_salvage_remote_run(monkeypatch, remote_cli, fail_subcommand="never")

    verified: list[str] = []

    def fake_wan_login(*, key_path: Path, **_kwargs: Any) -> bool:
        verified.append(Path(key_path).read_text(encoding="utf-8"))
        return True

    monkeypatch.setattr(remote_cli, "_wan_key_login_works", fake_wan_login)

    exit_code = remote_cli.main(
        [
            "modify",
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
        ]
    )

    assert exit_code == 0
    assert verified == ["NEW-BOX-PRIVATE\n"]
    assert key_path.read_text(encoding="utf-8") == "NEW-BOX-PRIVATE\n"
    assert old_pub.read_text(encoding="utf-8") == _SALVAGE_PUB


def test_first_login_leaves_a_matching_sidecar_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="moodle")
    key_path = tmp_path / "install.ssh_ed25519"
    key_path.write_text("NEW-BOX-PRIVATE\n", encoding="utf-8")
    key_path.chmod(0o600)
    key_path.with_name("install.ssh_ed25519.pub").write_text(_SALVAGE_PUB, encoding="utf-8")
    transport = _patch_salvage_remote_run(monkeypatch, remote_cli, fail_subcommand="never")
    monkeypatch.setattr(
        remote_cli,
        "_wan_key_login_works",
        lambda **_kwargs: pytest.fail("same key must not re-verify"),
    )

    exit_code = remote_cli.main(
        [
            "modify",
            "--host",
            "example.com",
            "--password",
            "super-secret-password",
            "--env-file",
            str(env_file),
        ]
    )

    assert exit_code == 0
    assert key_path.read_text(encoding="utf-8") == "NEW-BOX-PRIVATE\n"
    assert all(sub != "host-ssh-rollback" for sub, _ in transport.commands)


def _collect_fixture_bytes(*, exclude_ok: bool) -> bytes:
    """A collect.tar.gz in the wire shape: state.tar.gz (with a 0600 key
    lane member) + logs/wizard-journal.txt."""
    del exclude_ok
    import io

    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w:gz") as bundle:
        doc = b'{"format_version": 1}\n'
        info = tarfile.TarInfo("./desired-state.json")
        info.size = len(doc)
        info.mode = 0o644
        bundle.addfile(info, io.BytesIO(doc))
        keydir = tarfile.TarInfo("./tailnet-keys")
        keydir.type = tarfile.DIRTYPE
        keydir.mode = 0o700
        bundle.addfile(keydir)
        key = b"tskey-from-the-box\n"
        keyinfo = tarfile.TarInfo("./tailnet-keys/hosted.key")
        keyinfo.size = len(key)
        keyinfo.mode = 0o600
        bundle.addfile(keyinfo, io.BytesIO(key))
    outer = io.BytesIO()
    with tarfile.open(fileobj=outer, mode="w:gz") as bundle:
        raw = inner.getvalue()
        info = tarfile.TarInfo("state.tar.gz")
        info.size = len(raw)
        info.mode = 0o600
        bundle.addfile(info, io.BytesIO(raw))
        logdir = tarfile.TarInfo("logs")
        logdir.type = tarfile.DIRTYPE
        logdir.mode = 0o755
        bundle.addfile(logdir)
        journal = b"journal line one\n"
        info = tarfile.TarInfo("logs/wizard-journal.txt")
        info.size = len(journal)
        info.mode = 0o644
        bundle.addfile(info, io.BytesIO(journal))
    return outer.getvalue()


class _CollectingTransport(_FakeRemoteTransport):
    def __init__(self, *, output_callback: Any | None, payload: bytes) -> None:
        super().__init__(output_callback=output_callback)
        self.payload = payload
        self.commands: list[tuple[str, str]] = []
        self.downloads: list[str] = []

    def run(self, subcommand: str, command: str, *, pty: bool = False) -> None:
        self.commands.append((subcommand, command))

    def download_file(self, remote_path: str, local_path: Path) -> None:
        self.downloads.append(remote_path)
        Path(local_path).write_bytes(self.payload)


def test_collect_state_pulls_state_and_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_cli = import_remote_cli_module()
    env_file = _write_remote_env(tmp_path, packs="coder")
    payload = _collect_fixture_bytes(exclude_ok=True)

    captured: dict[str, _CollectingTransport] = {}

    def fake_connect(**kwargs: Any) -> _CollectingTransport:
        captured["transport"] = _CollectingTransport(
            output_callback=kwargs["output_callback"], payload=payload
        )
        return captured["transport"]

    monkeypatch.setattr(remote_cli.ParamikoRemoteTransport, "connect", fake_connect)
    out = tmp_path / "collected"

    rc = remote_cli.main(
        [
            "collect-state",
            "--host",
            "example.com",
            "--password",
            "pw",
            "--env-file",
            str(env_file),
            "--out",
            str(out),
        ]
    )

    assert rc == 0
    assert (out / "state" / "desired-state.json").is_file()
    key = out / "state" / "tailnet-keys" / "hosted.key"
    assert key.read_text() == "tskey-from-the-box\n"
    assert key.stat().st_mode & 0o777 == 0o600  # the file lane stays a file lane
    assert (out / "logs" / "wizard-journal.txt").read_text() == "journal line one\n"
    assert (out / "collect-meta.json").is_file()
    assert out.stat().st_mode & 0o777 == 0o700
    assert not (out / "state.tar.gz").exists()  # intermediate unpacked and pruned
    transport = captured["transport"]
    commands = {sub: command for sub, command in transport.commands}
    assert "--exclude=./snapshots" in commands["collect-state"]
    assert commands["collect-state-cleanup"].startswith("rm -f ")
    assert transport.downloads == ["/root/dokploy-wizard/.dokploy-wizard-collect.tar.gz"]


def test_collect_state_command_shape(tmp_path: Path) -> None:
    remote_cli = import_remote_cli_module()
    session = remote_cli.RemoteTransportSession(
        transport=object(),
        remote_root="/root/dokploy-wizard",
    )
    lean = remote_cli._build_collect_state_command(
        session, staging_tar="/root/.collect.tgz", include_snapshots=False
    )
    assert "--exclude=./snapshots" in lean
    assert "-C /root/dokploy-wizard/state ." in lean
    assert "journalctl -u" in lean
    assert "systemctl list-unit-files" in lean
    full = remote_cli._build_collect_state_command(
        session, staging_tar="/root/.collect.tgz", include_snapshots=True
    )
    assert "--exclude" not in full


def test_collect_state_default_out_is_the_env_sidecar(tmp_path: Path) -> None:
    remote_cli = import_remote_cli_module()
    out = remote_cli._default_collect_dir(tmp_path / ".install-openmergeme.env")
    assert out == tmp_path / ".install-openmergeme.collect"
    explicit = remote_cli._default_collect_dir(
        tmp_path / ".install.env", explicit=tmp_path / "elsewhere"
    )
    assert explicit == tmp_path / "elsewhere"


def test_collect_state_verb_is_listed_in_help() -> None:
    result = run_cli("--help")
    assert "collect-state" in result.stdout
