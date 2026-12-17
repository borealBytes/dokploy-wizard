from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest


class FakeTransport:
    def __init__(
        self,
        *,
        failures: dict[str, str] | None = None,
        record_upload_text: list[str] | None = None,
    ) -> None:
        self.failures = failures or {}
        self.record_upload_text = record_upload_text
        self.created_directories: list[str] = []
        self.uploads: list[tuple[str, str]] = []
        self.chmod_calls: list[tuple[str, int]] = []
        self.commands: list[tuple[str, str]] = []
        self.pty_calls: list[tuple[str, bool]] = []

    def ensure_dir(self, remote_path: str) -> None:
        self.created_directories.append(remote_path)

    def upload(self, local_path: Path, remote_path: str) -> None:
        self.uploads.append((str(local_path), remote_path))
        if self.record_upload_text is not None:
            # snapshot NOW: scrubbed env copies are temp files and vanish
            # the moment upload_bundle returns.
            self.record_upload_text.append(local_path.read_text(encoding="utf-8", errors="replace"))

    def chmod(self, remote_path: str, mode: int) -> None:
        self.chmod_calls.append((remote_path, mode))

    def run(self, subcommand: str, command: str, *, pty: bool = False) -> None:
        self.commands.append((subcommand, command))
        self.pty_calls.append((subcommand, pty))
        failure = self.failures.get(subcommand)
        if failure is not None:
            raise RuntimeError(failure)


class SilentChannel:
    def __init__(self, *, running_polls: int = 3) -> None:
        self.running_polls = running_polls
        self.polls = 0

    def exit_status_ready(self) -> bool:
        self.polls += 1
        return self.polls > self.running_polls

    def recv_ready(self) -> bool:
        return False

    def recv_stderr_ready(self) -> bool:
        return False

    def recv_exit_status(self) -> int:
        return 0


@pytest.fixture
def remote_transport_subject() -> ModuleType:
    return importlib.import_module("dokploy_wizard.remote_transport")


@pytest.fixture
def repo_archive(tmp_path: Path) -> Path:
    archive = tmp_path / "repo.tar.gz"
    archive.write_bytes(b"fake-archive")
    return archive


@pytest.fixture
def install_env_file(tmp_path: Path) -> Path:
    install_env = tmp_path / ".install.env"
    install_env.write_text("ROOT_DOMAIN=example.com\n", encoding="utf-8")
    return install_env


@pytest.fixture
def make_fake_transport() -> Any:
    def _make(
        *,
        failures: dict[str, str] | None = None,
        record_upload_text: list[str] | None = None,
    ) -> FakeTransport:
        return FakeTransport(failures=failures, record_upload_text=record_upload_text)

    return _make


def _build_session(subject: ModuleType, *, transport: FakeTransport) -> Any:
    return subject.RemoteTransportSession(
        transport=transport,
        remote_root="/root/dokploy-wizard",
    )


def _build_session_with_progress(
    subject: ModuleType,
    *,
    transport: FakeTransport,
    progress: list[str],
) -> Any:
    return subject.RemoteTransportSession(
        transport=transport,
        remote_root="/root/dokploy-wizard",
        progress_callback=progress.append,
    )


def test_upload_records_remote_path_and_env_chmod(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
    repo_archive: Path,
    install_env_file: Path,
) -> None:
    transport = make_fake_transport()
    session = _build_session(remote_transport_subject, transport=transport)

    session.upload_bundle(repo_archive=repo_archive, install_env_file=install_env_file)

    assert transport.created_directories == ["/root/dokploy-wizard"]
    assert transport.uploads == [
        (str(repo_archive), "/root/dokploy-wizard/repo.tar.gz"),
        (str(install_env_file), "/root/dokploy-wizard/.install.env"),
    ]
    assert transport.chmod_calls == [("/root/dokploy-wizard/.install.env", 0o600)]


def test_upload_bundle_scrubs_operator_only_keys(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
    repo_archive: Path,
    install_env_file: Path,
) -> None:
    # ADR 0037: the OAuth pair is operator-only. The box must receive the
    # env file WITHOUT those lines, and the scrub copy must not survive the
    # upload (no stray 0600 files in /tmp).
    install_env_file.write_text(
        "VPS_HOST=box.example\n"
        "TAILSCALE_OAUTH_CLIENT_ID=kid\n"
        "TAILSCALE_OAUTH_CLIENT_SECRET=tskey-client-kid-secret\n"
        "PACKS=dokploy\n",
        encoding="utf-8",
    )
    seen: list[str] = []
    transport = make_fake_transport(record_upload_text=seen)
    session = _build_session(remote_transport_subject, transport=transport)

    session.upload_bundle(
        repo_archive=repo_archive,
        install_env_file=install_env_file,
        redact_env_keys=["TAILSCALE_OAUTH_CLIENT_ID", "TAILSCALE_OAUTH_CLIENT_SECRET"],
    )

    assert len(seen) == 2  # archive then env — and only ONE temp copy
    env_payload = seen[1]
    assert "TAILSCALE_OAUTH" not in env_payload
    assert "VPS_HOST=box.example" in env_payload and "PACKS=dokploy" in env_payload
    assert transport.chmod_calls == [("/root/dokploy-wizard/.install.env", 0o600)]


def test_paramiko_ssh_exception_is_wrapped_redacted_and_closes_client(
    remote_transport_subject: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "SuperSecretPassword123!"
    clients: list[Any] = []

    class FakeSSHException(Exception):
        pass

    class FakeAutoAddPolicy:
        pass

    class FakeSSHClient:
        def __init__(self) -> None:
            self.closed = False
            clients.append(self)

        def set_missing_host_key_policy(self, _policy: Any) -> None:
            return None

        def connect(self, **_kwargs: Any) -> None:
            raise FakeSSHException(f"bad auth with password={secret}")

        def close(self) -> None:
            self.closed = True

    monkeypatch.setitem(
        sys.modules,
        "paramiko",
        SimpleNamespace(
            SSHClient=FakeSSHClient,
            AutoAddPolicy=FakeAutoAddPolicy,
            SSHException=FakeSSHException,
        ),
    )

    with pytest.raises(RuntimeError) as excinfo:
        remote_transport_subject.ParamikoRemoteTransport.connect(
            hostname="127.0.0.1",
            username="root",
            password=secret,
            remote_root="/root/dokploy-wizard",
        )

    message = str(excinfo.value)
    assert "SSH connection failed for root@127.0.0.1:22" in message
    assert secret not in message
    assert "<REDACTED>" in message
    assert clients[0].closed is True


def test_proof_runs_install_verify_inspect_in_order(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
) -> None:
    transport = make_fake_transport()
    session = _build_session(remote_transport_subject, transport=transport)

    session.run_proof()

    assert [subcommand for subcommand, _command in transport.commands] == [
        "mutate-install",
        "verify-services",
        "inspect-state",
    ]
    assert [command for _subcommand, command in transport.commands] == [
        (
            "PYTHONUNBUFFERED=1 ./bin/dokploy-wizard install --env-file "
            "/root/dokploy-wizard/.install.env "
            "--state-dir /root/dokploy-wizard/state --non-interactive"
        ),
        (
            "PYTHONUNBUFFERED=1 PYTHONPATH=./src${PYTHONPATH:+:$PYTHONPATH} python3 -m "
            "dokploy_wizard.service_verification_runner --env-file "
            "/root/dokploy-wizard/.install.env --state-dir /root/dokploy-wizard/state"
        ),
        (
            "PYTHONUNBUFFERED=1 ./bin/dokploy-wizard inspect-state --env-file "
            "/root/dokploy-wizard/.install.env "
            "--state-dir /root/dokploy-wizard/state"
        ),
    ]


def test_proof_emits_progress_for_each_remote_command(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
) -> None:
    progress: list[str] = []
    transport = make_fake_transport()
    session = _build_session_with_progress(
        remote_transport_subject,
        transport=transport,
        progress=progress,
    )

    session.run_proof()

    assert len(progress) == 6
    assert progress[0] == "starting remote command: mutate-install"
    assert progress[1].startswith("completed remote command: mutate-install (")
    assert progress[2] == "starting remote command: verify-services"
    assert progress[3].startswith("completed remote command: verify-services (")
    assert progress[4] == "starting remote command: inspect-state"
    assert progress[5].startswith("completed remote command: inspect-state (")


def test_strict_proof_runs_second_install_after_verification(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
) -> None:
    transport = make_fake_transport()
    session = _build_session(remote_transport_subject, transport=transport)

    session.run_proof(strict_idempotency=True)

    assert [subcommand for subcommand, _command in transport.commands] == [
        "mutate-install",
        "verify-services",
        "assert-strict-idempotency",
        "inspect-state",
    ]
    assert transport.commands[2][1] == (
        "PYTHONUNBUFFERED=1 ./bin/dokploy-wizard install --env-file "
        "/root/dokploy-wizard/.install.env "
        "--state-dir /root/dokploy-wizard/state --non-interactive"
    )


def test_fresh_strict_proof_runs_second_install_after_verification(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
) -> None:
    transport = make_fake_transport()
    session = _build_session(remote_transport_subject, transport=transport)

    session.run_proof(
        fresh=True,
        confirm_file=Path("fixtures/destroy.confirm"),
        strict_idempotency=True,
    )

    assert [subcommand for subcommand, _command in transport.commands] == [
        "mutate-uninstall-destroy-data",
        "mutate-install",
        "verify-services",
        "assert-strict-idempotency",
        "inspect-state",
    ]


def test_redacts_password_from_failures(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
) -> None:
    secret = "SuperSecretPassword123!"
    transport = make_fake_transport(failures={"mutate-install": f"remote stderr leaked {secret}"})
    session = _build_session(remote_transport_subject, transport=transport)

    with pytest.raises(remote_transport_subject.RemoteCommandFailure) as excinfo:
        session.run_proof(password=secret)

    message = str(excinfo.value)
    assert secret not in message
    assert "<redacted>" in message


def test_remote_command_failure_reports_subcommand_without_secrets(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
) -> None:
    secret = "SuperSecretPassword123!"
    transport = make_fake_transport(
        failures={
            "inspect-state": f"inspect-state exploded with password={secret}",
        }
    )
    session = _build_session(remote_transport_subject, transport=transport)

    with pytest.raises(remote_transport_subject.RemoteCommandFailure) as excinfo:
        session.run_proof(password=secret)

    message = str(excinfo.value)
    assert "inspect-state" in message
    assert secret not in message


def test_fresh_proof_runs_destroy_uninstall_before_proof(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
) -> None:
    transport = make_fake_transport()
    session = _build_session(remote_transport_subject, transport=transport)

    session.run_proof(fresh=True, confirm_file=Path("fixtures/destroy.confirm"))

    assert [subcommand for subcommand, _command in transport.commands] == [
        "mutate-uninstall-destroy-data",
        "mutate-install",
        "verify-services",
        "inspect-state",
    ]
    assert [command for _subcommand, command in transport.commands] == [
        (
            "PYTHONUNBUFFERED=1 ./bin/dokploy-wizard uninstall --state-dir "
            "/root/dokploy-wizard/state "
            "--destroy-data --non-interactive --confirm-file "
            "/root/dokploy-wizard/fixtures/destroy.confirm"
        ),
        (
            "PYTHONUNBUFFERED=1 ./bin/dokploy-wizard install --env-file "
            "/root/dokploy-wizard/.install.env "
            "--state-dir /root/dokploy-wizard/state --non-interactive"
        ),
        (
            "PYTHONUNBUFFERED=1 PYTHONPATH=./src${PYTHONPATH:+:$PYTHONPATH} python3 -m "
            "dokploy_wizard.service_verification_runner --env-file "
            "/root/dokploy-wizard/.install.env --state-dir /root/dokploy-wizard/state"
        ),
        (
            "PYTHONUNBUFFERED=1 ./bin/dokploy-wizard inspect-state --env-file "
            "/root/dokploy-wizard/.install.env "
            "--state-dir /root/dokploy-wizard/state"
        ),
    ]


def test_verify_services_command_uses_unquoted_pythonpath_assignment(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
) -> None:
    transport = make_fake_transport()
    session = _build_session(remote_transport_subject, transport=transport)

    session.run_proof()

    verify_command = dict(transport.commands)["verify-services"]
    assert verify_command.startswith(
        "PYTHONUNBUFFERED=1 PYTHONPATH=./src${PYTHONPATH:+:$PYTHONPATH} "
    )
    assert "python3 -m dokploy_wizard.service_verification_runner" in verify_command


def test_proof_lifecycle_commands_run_python_unbuffered(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
) -> None:
    transport = make_fake_transport()
    session = _build_session(remote_transport_subject, transport=transport)

    session.run_proof(strict_idempotency=True)

    assert all(
        command.startswith("PYTHONUNBUFFERED=1 ")
        for _subcommand, command in transport.commands
    )


def test_verify_service_failures_bubble_through_proof(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
) -> None:
    transport = make_fake_transport(
        failures={
            "verify-services": (
                '{"entries":[{"detail":"DOCUSEAL_SMTP_PASSWORD=<REDACTED>",'
                '"service_id":"docuseal","status":"fail"}],"status":"fail"}'
            )
        }
    )
    session = _build_session(remote_transport_subject, transport=transport)

    with pytest.raises(remote_transport_subject.RemoteCommandFailure) as excinfo:
        session.run_proof(password="SuperSecretPassword123!")

    message = str(excinfo.value)
    assert "verify-services" in message
    assert "<REDACTED>" in message


def test_remote_failures_redact_dokploy_env_payload_values(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
) -> None:
    sentinel = "SECRET_TEST_MOODLE_SMTP_VALUE"
    transport = make_fake_transport(
        failures={
            "inspect-state": (
                "Dokploy API failed with env payload:\n"
                "# dokploy-wizard-env marker=dokploy-wizard owner=moodle "
                "key=MOODLE_SMTP_PASSWORD fingerprint=sha256:abc123\n"
                f"MOODLE_SMTP_PASSWORD={sentinel}"
            )
        }
    )
    session = _build_session(remote_transport_subject, transport=transport)

    with pytest.raises(remote_transport_subject.RemoteCommandFailure) as excinfo:
        session.run_proof(password="SuperSecretPassword123!")

    message = str(excinfo.value)
    assert "inspect-state" in message
    assert sentinel not in message
    assert "MOODLE_SMTP_PASSWORD=<REDACTED>" in message
    assert "fingerprint=sha256:abc123" in message


def test_verbose_stream_buffer_redacts_multiline_env_payload_and_password(
    remote_transport_subject: ModuleType,
) -> None:
    password = "SuperSecretPassword123!"
    env_secret = "SECRET_TEST_MOODLE_SMTP_VALUE"
    docker_pat = "ghp_SECRETTESTDOCKERPATVALUE"
    output: list[tuple[str, str, str]] = []
    buffer = remote_transport_subject._StreamLineBuffer(
        subcommand="mutate-install",
        stream_name="stdout",
        callback=lambda subcommand, stream_name, line: output.append(
            (subcommand, stream_name, line)
        ),
        password=password,
    )

    buffer.feed(
        b"# dokploy-wizard-env marker=dokploy-wizard owner=moodle "
        b"key=MOODLE_SMTP_PASSWORD fingerprint=sha256:abc123\n"
    )
    buffer.feed(f"MOODLE_SMTP_PASSWORD={env_secret}\n".encode())
    buffer.feed(f"password={password}\nDOCKER_PAT={docker_pat}\n".encode())

    rendered = "\n".join(line for _subcommand, _stream_name, line in output)
    assert env_secret not in rendered
    assert password not in rendered
    assert docker_pat not in rendered
    assert "MOODLE_SMTP_PASSWORD=<REDACTED>" in rendered
    assert "password=<REDACTED>" in rendered
    assert "DOCKER_PAT=<REDACTED>" in rendered


def test_verbose_stream_outputs_heartbeat_for_silent_remote_command(
    remote_transport_subject: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output: list[tuple[str, str, str]] = []
    monotonic_values = iter([0.0, 0.5, 1.0])
    monkeypatch.setattr(remote_transport_subject.time, "monotonic", lambda: next(monotonic_values))
    monkeypatch.setattr(remote_transport_subject.time, "sleep", lambda _seconds: None)
    transport = remote_transport_subject.ParamikoRemoteTransport(
        client=object(),
        remote_root="/root/dokploy-wizard",
        verbose=True,
        output_callback=lambda subcommand, stream_name, line: output.append(
            (subcommand, stream_name, line)
        ),
        heartbeat_interval=0.5,
    )

    exit_status, stdout_text, stderr_text = transport._stream_command_output(
        SilentChannel(running_polls=2),
        subcommand="mutate-install",
    )

    assert exit_status == 0
    assert stdout_text == ""
    assert stderr_text == ""
    assert output == [
        (
            "mutate-install",
            "progress",
            "still running mutate-install (0s elapsed, waiting for output)",
        ),
        (
            "mutate-install",
            "progress",
            "still running mutate-install (1s elapsed, waiting for output)",
        ),
    ]


def test_run_proof_allocates_pty_for_installs_when_env_opts_into_device_flow(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
    repo_archive: Path,
    tmp_path: Path,
) -> None:
    env_file = tmp_path / ".install.env"
    env_file.write_text(
        "ROOT_DOMAIN=example.com\nCLOUDFLARE_BOOTSTRAP=true\n", encoding="utf-8"
    )
    transport = make_fake_transport()
    session = _build_session(remote_transport_subject, transport=transport)
    session.upload_bundle(repo_archive=repo_archive, install_env_file=env_file)

    session.run_proof(strict_idempotency=True)

    # The install commands must run on a TTY so the cf device flow will fire
    # (the wizard trusts that lane only when the operator can SEE the code);
    # the rest of the proof stays on the plain exec lane.
    assert transport.pty_calls == [
        ("mutate-install", True),
        ("verify-services", False),
        ("assert-strict-idempotency", True),
        ("inspect-state", False),
    ]


def test_run_proof_keeps_installs_off_pty_when_env_carries_token(
    remote_transport_subject: ModuleType,
    make_fake_transport: Any,
    repo_archive: Path,
    tmp_path: Path,
) -> None:
    env_file = tmp_path / ".install.env"
    env_file.write_text(
        "ROOT_DOMAIN=example.com\nCLOUDFLARE_BOOTSTRAP=1\nCLOUDFLARE_API_TOKEN=dummy\n",
        encoding="utf-8",
    )
    transport = make_fake_transport()
    session = _build_session(remote_transport_subject, transport=transport)
    session.upload_bundle(repo_archive=repo_archive, install_env_file=env_file)

    session.run_proof()

    assert all(not pty for _, pty in transport.pty_calls)


def test_device_flow_env_probe_tolerates_missing_file(remote_transport_subject: ModuleType) -> None:
    assert remote_transport_subject._install_env_requests_device_flow(None) is False
    assert (
        remote_transport_subject._install_env_requests_device_flow(Path("/no/such/env"))
        is False
    )


def test_paramiko_transport_passes_get_pty_flag(remote_transport_subject: ModuleType) -> None:
    recorded: list[tuple[str, bool]] = []

    class _Channel:
        def recv_exit_status(self) -> int:
            return 0

    class _Stream:
        channel = _Channel()

        def read(self) -> bytes:
            return b""

    class _Client:
        def exec_command(
            self, command: str, *, get_pty: bool = False
        ) -> tuple[None, _Stream, _Stream]:
            recorded.append((command, get_pty))
            return None, _Stream(), _Stream()

    transport = remote_transport_subject.ParamikoRemoteTransport(
        client=_Client(),
        remote_root="/root/dokploy-wizard",
    )

    transport.run("mutate-install", "true", pty=True)
    transport.run("verify-services", "true")

    assert recorded == [
        ("cd /root/dokploy-wizard && true", True),
        ("cd /root/dokploy-wizard && true", False),
    ]


def test_session_download_text_passes_through(tmp_path: Path) -> None:
    from dokploy_wizard.remote_transport import RemoteTransportSession

    class Downloader(FakeTransport):
        def __init__(self) -> None:
            super().__init__()
            self.downloaded: list[str] = []

        def download_text(self, remote_path: str) -> str | None:
            self.downloaded.append(remote_path)
            return "PRIVATE" if remote_path.endswith("id_ed25519") else None

    downloader = Downloader()
    session = RemoteTransportSession(transport=cast(Any, downloader), remote_root="/r")
    assert session.download_text("/r/state/ssh/id_ed25519") == "PRIVATE"
    assert session.download_text("/r/state/ssh/id_ed25519.pub") is None
    bare = RemoteTransportSession(transport=cast(Any, FakeTransport()), remote_root="/r")
    assert bare.download_text("/anything") is None
    # The collect-state lane: a transport without the binary download
    # method surfaces as False, never as AttributeError.
    assert bare.download_file("/r/.collect.tar.gz", tmp_path / "blob.tgz") is False


def test_session_download_file_passes_through(tmp_path: Path) -> None:
    from dokploy_wizard.remote_transport import RemoteTransportSession

    class FileDownloader(FakeTransport):
        def __init__(self) -> None:
            super().__init__()
            self.files: list[tuple[str, str]] = []

        def download_file(self, remote_path: str, local_path: Path) -> None:
            self.files.append((remote_path, str(local_path)))
            Path(local_path).write_bytes(b"tar-bytes")

    downloader = FileDownloader()
    session = RemoteTransportSession(transport=cast(Any, downloader), remote_root="/r")
    blob = tmp_path / "collect.tar.gz"
    assert session.download_file("/r/.collect.tar.gz", blob) is True
    assert blob.read_bytes() == b"tar-bytes"
    assert downloader.files == [("/r/.collect.tar.gz", str(blob))]


def test_load_deploy_key_reads_ed25519_openssh_pem(tmp_path: Path) -> None:
    import paramiko  # type: ignore[import-untyped]
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        NoEncryption,
        PrivateFormat,
        PublicFormat,
    )

    from dokploy_wizard.remote_transport import _load_deploy_key

    priv = Ed25519PrivateKey.generate()
    pem = priv.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption())
    key_path = tmp_path / "box.ssh_ed25519"
    key_path.write_bytes(pem)
    key_path.chmod(0o600)

    loaded = _load_deploy_key(paramiko, key_path)

    assert isinstance(loaded, paramiko.Ed25519Key)
    # cryptography's OpenSSH public form is the `ssh-ed25519 <b64>` text
    # line; paramiko carries the same base64 blob on get_base64().
    openssh_line = priv.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH)
    assert loaded.get_base64() == openssh_line.split(b" ")[1].decode()


def test_load_deploy_key_rejects_garbage(tmp_path: Path) -> None:
    import paramiko

    from dokploy_wizard.remote_transport import _load_deploy_key

    junk = tmp_path / "box.ssh_ed25519"
    junk.write_text("not a key\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="could not load SSH deploy key"):
        _load_deploy_key(paramiko, junk)
