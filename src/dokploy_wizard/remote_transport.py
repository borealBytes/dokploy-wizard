from __future__ import annotations

import posixpath
import shlex
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from dokploy_wizard.verification import redact_text

if TYPE_CHECKING:
    import paramiko  # type: ignore[import-untyped]


ProgressCallback = Callable[[str], None]
RemoteOutputCallback = Callable[[str, str, str], None]
REMOTE_OUTPUT_HEARTBEAT_INTERVAL_SECONDS = 30.0


def _redact_secret(value: str, password: str | None) -> str:
    if password is not None and password != "":
        value = value.replace(password, "<redacted>")
    return redact_text(value)


def _scrub_env_file(env_file: Path, keys: Sequence[str]) -> Path:
    """ADR 0037: a copy of the operator env file without the operator-only
    credential lines, uploaded to the box in place of the original so those
    secrets never land on the VPS filesystem. Key matching is on the exact
    ``KEY=`` prefix, line structure otherwise preserved."""
    banned = {key for key in keys if key}
    kept = [
        line
        for line in env_file.read_text(encoding="utf-8").splitlines(keepends=True)
        if line.partition("=")[0].strip() not in banned
    ]
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=".env", delete=False
    )
    try:
        handle.writelines(kept)
    finally:
        handle.close()
    Path(handle.name).chmod(0o600)
    return Path(handle.name)


# Must match cf_bootstrap._BOOTSTRAP_TRUTHY; duplicated to keep this module
# free of the networking import chain (the proof layer stays transport-only).
_BOOTSTRAP_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _install_env_requests_device_flow(env_path: Path | None) -> bool:
    """True when the uploaded env opts into the B5 device flow.

    Opted-in (CLOUDFLARE_BOOTSTRAP truthy) AND no CLOUDFLARE_API_TOKEN: that
    combination makes the remote install run the blocking cf device login,
    which the wizard only trusts on a TTY — so the transport must allocate a
    PTY for the install commands.
    """
    if env_path is None:
        return False
    opt_in = False
    has_token = False
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key == "CLOUDFLARE_BOOTSTRAP":
            opt_in = value.lower() in _BOOTSTRAP_TRUTHY
        elif key == "CLOUDFLARE_API_TOKEN":
            has_token = value != ""
    return opt_in and not has_token


class RemoteCommandFailure(RuntimeError):
    """Raised when a remote lifecycle command fails."""

    def __init__(
        self,
        *,
        subcommand: str,
        error: BaseException,
        password: str | None = None,
    ) -> None:
        details = _redact_secret(str(error), password)
        super().__init__(f"remote command failed for {subcommand}: {details}")
        self.subcommand = subcommand


class RemoteTransport(Protocol):
    def ensure_dir(self, remote_path: str) -> None: ...

    def upload(self, local_path: Path, remote_path: str) -> None: ...

    def download_text(self, remote_path: str) -> str | None: ...

    def download_file(self, remote_path: str, local_path: Path) -> None: ...

    def chmod(self, remote_path: str, mode: int) -> None: ...

    def run(self, subcommand: str, command: str, *, pty: bool = False) -> None: ...


class RemoteTransportSession:
    def __init__(
        self,
        transport: RemoteTransport,
        remote_root: str,
        *,
        progress_callback: ProgressCallback | None = None,
    ) -> None:
        self.transport = transport
        self.remote_root = remote_root.rstrip("/") or "/"
        self.remote_archive_path = posixpath.join(self.remote_root, "repo.tar.gz")
        self.remote_install_env_path = posixpath.join(self.remote_root, ".install.env")
        self.remote_state_dir = posixpath.join(self.remote_root, "state")
        self.progress_callback = progress_callback
        self.local_install_env_path: Path | None = None

    def download_text(self, remote_path: str) -> str | None:
        downloader = getattr(self.transport, "download_text", None)
        if downloader is None:
            return None
        result = downloader(remote_path)
        return result if isinstance(result, str) else None

    def download_file(self, remote_path: str, local_path: Path) -> bool:
        # bool return: transports without a binary lane (the old text-only
        # fakes) must surface as "no download", not as an AttributeError.
        downloader = getattr(self.transport, "download_file", None)
        if downloader is None:
            return False
        downloader(remote_path, local_path)
        return True

    def upload_bundle(
        self,
        repo_archive: Path,
        install_env_file: Path,
        *,
        redact_env_keys: Sequence[str] = (),
    ) -> None:
        self.transport.ensure_dir(self.remote_root)
        self.transport.upload(repo_archive, self.remote_archive_path)
        env_source = install_env_file
        scrubbed: Path | None = None
        if redact_env_keys:
            scrubbed = _scrub_env_file(install_env_file, redact_env_keys)
            env_source = scrubbed
        try:
            self.transport.upload(env_source, self.remote_install_env_path)
        finally:
            if scrubbed is not None:
                scrubbed.unlink(missing_ok=True)
        self.local_install_env_path = install_env_file
        self.transport.chmod(self.remote_install_env_path, 0o600)

    def run_proof(
        self,
        password: str | None = None,
        *,
        fresh: bool = False,
        confirm_file: Path | None = None,
        strict_idempotency: bool = False,
    ) -> None:
        commands: list[tuple[str, str]] = []
        if fresh:
            if confirm_file is None:
                raise ValueError("confirm_file is required when fresh=True")
            remote_confirm_path = self._remote_path(confirm_file)
            commands.append(
                (
                    "mutate-uninstall-destroy-data",
                    self._build_uninstall_destroy_command(remote_confirm_path),
                )
            )

        commands.extend(
            [
                ("mutate-install", self._build_install_command()),
                ("verify-services", self._build_verify_services_command()),
            ]
        )

        if strict_idempotency:
            commands.append(("assert-strict-idempotency", self._build_install_command()))

        commands.append(("inspect-state", self._build_inspect_state_command()))

        # ADR 0029 B5: a credential-less bootstrap install runs the cf device
        # flow, and the wizard only trusts that lane on a TTY (the operator
        # must SEE the URL + one-time code). Allocating a PTY for the install
        # commands is therefore decided from the uploaded env file: opted in
        # and no API token means consent is coming. The stream layer already
        # tolerates the PTY's CRLF translation, and stderr merges into the
        # same channel — the code prints as a live stream line.
        install_needs_tty = _install_env_requests_device_flow(self.local_install_env_path)
        tty_subcommands = frozenset({"mutate-install", "assert-strict-idempotency"})
        for subcommand, command in commands:
            self.run_command(
                subcommand=subcommand,
                command=command,
                password=password,
                pty=install_needs_tty and subcommand in tty_subcommands,
            )

    def run_command(
        self,
        *,
        subcommand: str,
        command: str,
        password: str | None = None,
        pty: bool = False,
    ) -> None:
        self._emit_progress(f"starting remote command: {subcommand}")
        started = time.monotonic()
        try:
            self.transport.run(subcommand, command, pty=pty)
        except RemoteCommandFailure:
            elapsed = time.monotonic() - started
            self._emit_progress(f"failed remote command: {subcommand} ({elapsed:.1f}s)")
            raise
        except Exception as error:
            elapsed = time.monotonic() - started
            self._emit_progress(f"failed remote command: {subcommand} ({elapsed:.1f}s)")
            raise RemoteCommandFailure(
                subcommand=subcommand,
                error=error,
                password=password,
            ) from error
        elapsed = time.monotonic() - started
        self._emit_progress(f"completed remote command: {subcommand} ({elapsed:.1f}s)")

    def _emit_progress(self, message: str) -> None:
        if self.progress_callback is not None:
            self.progress_callback(message)

    def _build_install_command(self) -> str:
        return self._with_unbuffered_python(
            self._shell_join(
                [
                    "./bin/dokploy-wizard",
                    "install",
                    "--env-file",
                    self.remote_install_env_path,
                    "--state-dir",
                    self.remote_state_dir,
                    "--non-interactive",
                ]
            )
        )

    def _build_verify_services_command(self) -> str:
        return " ".join(
            [
                "PYTHONUNBUFFERED=1",
                "PYTHONPATH=./src${PYTHONPATH:+:$PYTHONPATH}",
                self._shell_join(
                    [
                        "python3",
                        "-m",
                        "dokploy_wizard.service_verification_runner",
                        "--env-file",
                        self.remote_install_env_path,
                        "--state-dir",
                        self.remote_state_dir,
                    ]
                ),
            ]
        )

    def _build_inspect_state_command(self) -> str:
        return self._with_unbuffered_python(
            self._shell_join(
                [
                    "./bin/dokploy-wizard",
                    "inspect-state",
                    "--env-file",
                    self.remote_install_env_path,
                    "--state-dir",
                    self.remote_state_dir,
                ]
            )
        )

    def _build_uninstall_destroy_command(self, remote_confirm_path: str) -> str:
        return self._with_unbuffered_python(
            self._shell_join(
                [
                    "./bin/dokploy-wizard",
                    "uninstall",
                    "--state-dir",
                    self.remote_state_dir,
                    "--destroy-data",
                    "--non-interactive",
                    "--confirm-file",
                    remote_confirm_path,
                ]
            )
        )

    def _shell_join(self, arguments: list[str]) -> str:
        return " ".join(shlex.quote(argument) for argument in arguments)

    def _with_unbuffered_python(self, command: str) -> str:
        return f"PYTHONUNBUFFERED=1 {command}"

    def _remote_path(self, path: Path) -> str:
        remote_path = path.as_posix()
        if path.is_absolute():
            return remote_path
        return posixpath.join(self.remote_root, remote_path)


class ParamikoRemoteTransport:
    def __init__(
        self,
        client: "paramiko.SSHClient",
        remote_root: str,
        *,
        verbose: bool = False,
        output_callback: RemoteOutputCallback | None = None,
        password: str | None = None,
        heartbeat_interval: float = REMOTE_OUTPUT_HEARTBEAT_INTERVAL_SECONDS,
    ) -> None:
        self.client = client
        self.remote_root = remote_root.rstrip("/") or "/"
        self.verbose = verbose
        self.output_callback = output_callback
        self.password = password
        self.heartbeat_interval = heartbeat_interval
        # "key" | "password" — set by connect(); tests default to password.
        self.auth_method = "password"

    @classmethod
    def connect(
        cls,
        *,
        hostname: str,
        username: str,
        password: str | None,
        remote_root: str,
        verbose: bool = False,
        output_callback: RemoteOutputCallback | None = None,
        port: int = 22,
        timeout: float = 10,
        key_path: Path | None = None,
    ) -> "ParamikoRemoteTransport":
        """Connect with the ADR 0030 auth ladder: deploy key first, password last.

        A readable ``key_path`` is tried before the password so a converged
        box needs no password at all; with a password still supplied the
        fallback keeps half-converged boxes (and pre-cutover inventories)
        working. The agent env is never consulted (allow_agent/look_for_keys
        stay off — the helper authenticates with EXACTLY what the operator
        passed, measured behavior since the PTY lane landed).
        """

        try:
            import paramiko
        except ModuleNotFoundError as error:  # pragma: no cover - depends on env setup
            raise RuntimeError("paramiko is required for remote transport") from error

        pkey = None
        if key_path is not None and key_path.is_file():
            pkey = _load_deploy_key(paramiko, key_path)
        attempts: list[tuple[str, dict[str, object]]] = []
        if pkey is not None:
            attempts.append(("key", {"pkey": pkey}))
        if password is not None:
            attempts.append(("password", {"password": password}))
        if not attempts:
            msg = (
                "no SSH credential: no password and no deploy key at "
                f"{key_path if key_path is not None else '(none given)'}"
            )
            raise RuntimeError(msg)

        last_error: Exception | None = None
        for method, secret_kwargs in attempts:
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            try:
                client.connect(
                    hostname=hostname,
                    port=port,
                    username=username,
                    allow_agent=False,
                    look_for_keys=False,
                    timeout=timeout,
                    **secret_kwargs,
                )
            except paramiko.SSHException as error:
                client.close()
                last_error = error
                continue
            except Exception:
                client.close()
                raise
            transport = cls(
                client=client,
                remote_root=remote_root,
                verbose=verbose,
                output_callback=output_callback,
                password=password,
            )
            transport.auth_method = method
            return transport
        details = _redact_secret(str(last_error), password) if last_error else "no attempts"
        raise RuntimeError(
            f"SSH connection failed for {username}@{hostname}:{port}: {details}"
        )

    def ensure_dir(self, remote_path: str) -> None:
        self._exec(f"mkdir -p {shlex.quote(remote_path)}")

    def upload(self, local_path: Path, remote_path: str) -> None:
        sftp = self.client.open_sftp()
        try:
            sftp.put(str(local_path), remote_path)
        finally:
            sftp.close()

    def download_text(self, remote_path: str) -> str | None:
        try:
            sftp = self.client.open_sftp()
        except OSError:
            return None
        try:
            with sftp.open(remote_path, "r") as handle:
                raw = handle.read()
            text: str = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            return text
        except (FileNotFoundError, IOError, OSError):
            return None
        finally:
            sftp.close()

    def download_file(self, remote_path: str, local_path: Path) -> None:
        sftp = self.client.open_sftp()
        try:
            sftp.get(remote_path, str(local_path))
        finally:
            sftp.close()

    def chmod(self, remote_path: str, mode: int) -> None:
        sftp = self.client.open_sftp()
        try:
            sftp.chmod(remote_path, mode)
        finally:
            sftp.close()

    def run(self, subcommand: str, command: str, *, pty: bool = False) -> None:
        self._exec(command, in_remote_root=True, subcommand=subcommand, pty=pty)

    def close(self) -> None:
        self.client.close()

    def _exec(
        self,
        command: str,
        *,
        in_remote_root: bool = False,
        subcommand: str = "remote",
        pty: bool = False,
    ) -> None:
        remote_command = command
        if in_remote_root:
            remote_command = f"cd {shlex.quote(self.remote_root)} && {command}"
        _stdin, stdout, stderr = self.client.exec_command(remote_command, get_pty=pty)
        if self.verbose and self.output_callback is not None:
            exit_status, stdout_text, stderr_text = self._stream_command_output(
                stdout.channel,
                subcommand=subcommand,
            )
            if exit_status == 0:
                return
            details = (
                stderr_text.strip()
                or stdout_text.strip()
                or f"remote command exited with status {exit_status}"
            )
            raise RuntimeError(details)

        exit_status = stdout.channel.recv_exit_status()
        if exit_status == 0:
            return

        stderr_text = stderr.read().decode("utf-8", errors="replace").strip()
        stdout_text = stdout.read().decode("utf-8", errors="replace").strip()
        details = stderr_text or stdout_text or f"remote command exited with status {exit_status}"
        raise RuntimeError(details)

    def _stream_command_output(
        self,
        channel: Any,
        *,
        subcommand: str,
    ) -> tuple[int, str, str]:
        stdout_buffer = _StreamLineBuffer(
            subcommand=subcommand,
            stream_name="stdout",
            callback=self.output_callback,
            password=self.password,
        )
        stderr_buffer = _StreamLineBuffer(
            subcommand=subcommand,
            stream_name="stderr",
            callback=self.output_callback,
            password=self.password,
        )
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        started = time.monotonic()
        next_heartbeat_at = started + self.heartbeat_interval

        while not channel.exit_status_ready():
            drained = self._drain_channel(
                channel,
                stdout_buffer=stdout_buffer,
                stderr_buffer=stderr_buffer,
                stdout_parts=stdout_parts,
                stderr_parts=stderr_parts,
            )
            if drained:
                next_heartbeat_at = time.monotonic() + self.heartbeat_interval
            else:
                now = time.monotonic()
                if now >= next_heartbeat_at:
                    self._emit_heartbeat(subcommand=subcommand, elapsed=now - started)
                    next_heartbeat_at = now + self.heartbeat_interval
                time.sleep(0.1)

        self._drain_channel(
            channel,
            stdout_buffer=stdout_buffer,
            stderr_buffer=stderr_buffer,
            stdout_parts=stdout_parts,
            stderr_parts=stderr_parts,
        )
        exit_status = channel.recv_exit_status()
        stdout_buffer.flush()
        stderr_buffer.flush()
        return exit_status, "".join(stdout_parts), "".join(stderr_parts)

    def _emit_heartbeat(self, *, subcommand: str, elapsed: float) -> None:
        if self.output_callback is not None:
            self.output_callback(
                subcommand,
                "progress",
                f"still running {subcommand} ({elapsed:.0f}s elapsed, waiting for output)",
            )

    def _drain_channel(
        self,
        channel: Any,
        *,
        stdout_buffer: "_StreamLineBuffer",
        stderr_buffer: "_StreamLineBuffer",
        stdout_parts: list[str],
        stderr_parts: list[str],
    ) -> bool:
        drained = False
        while channel.recv_ready():
            data = channel.recv(4096)
            if not data:
                break
            stdout_parts.append(stdout_buffer.feed(data))
            drained = True
        while channel.recv_stderr_ready():
            data = channel.recv_stderr(4096)
            if not data:
                break
            stderr_parts.append(stderr_buffer.feed(data))
            drained = True
        return drained


class _StreamLineBuffer:
    def __init__(
        self,
        *,
        subcommand: str,
        stream_name: str,
        callback: RemoteOutputCallback | None,
        password: str | None,
    ) -> None:
        self.subcommand = subcommand
        self.stream_name = stream_name
        self.callback = callback
        self.password = password
        self._pending = ""
        self._redact_next_assignment = False

    def feed(self, data: bytes) -> str:
        text = data.decode("utf-8", errors="replace")
        self._pending += text
        while "\n" in self._pending:
            line, self._pending = self._pending.split("\n", 1)
            self._emit(line.rstrip("\r"))
        return text

    def flush(self) -> None:
        if self._pending:
            self._emit(self._pending.rstrip("\r"))
            self._pending = ""

    def _emit(self, line: str) -> None:
        if self.callback is not None:
            if self._redact_next_assignment and _looks_like_env_assignment(line):
                key = line.split("=", 1)[0]
                line = f"{key}=<REDACTED>"
                self._redact_next_assignment = False
            else:
                self._redact_next_assignment = False
            if line.startswith("# dokploy-wizard-env"):
                self._redact_next_assignment = True
            self.callback(
                self.subcommand,
                self.stream_name,
                _redact_secret(line, self.password),
            )


def _looks_like_env_assignment(line: str) -> bool:
    key, separator, _value = line.partition("=")
    return bool(separator and key and key.replace("_", "").isalnum())


def _load_deploy_key(paramiko: Any, key_path: Path) -> Any:
    """Load the deploy key with whatever type it is (the lane emits ed25519)."""

    last: Exception | None = None
    for load in (
        paramiko.Ed25519Key.from_private_key_file,
        paramiko.RSAKey.from_private_key_file,
        paramiko.ECDSAKey.from_private_key_file,
    ):
        try:
            return load(str(key_path))
        except Exception as exc:  # noqa: BLE001 - paramiko raises per-type noise
            last = exc
    msg = f"could not load SSH deploy key {key_path}: {last}"
    raise RuntimeError(msg)
