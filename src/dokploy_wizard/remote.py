# pyright: reportIncompatibleMethodOverride=false

"""Remote lifecycle CLI contract for dokploy-wizard."""

from __future__ import annotations

import argparse
import json
import posixpath
import shlex
import sys
import tarfile
import tempfile
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

from dokploy_wizard.host_ssh import HostSshError, public_key_fingerprint
from dokploy_wizard.operator_keys import OPERATOR_ONLY_ENV_KEYS
from dokploy_wizard.packs.catalog import iter_pack_catalog
from dokploy_wizard.remote_transport import (
    ParamikoRemoteTransport,
    RemoteCommandFailure,
    RemoteTransportSession,
    _load_deploy_key,
)
from dokploy_wizard.state import StateValidationError, parse_env_file, resolve_desired_state
from dokploy_wizard.verification import redact_text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dokploy-wizard-remote",
        description=(
            "Run remote lifecycle commands against a target host. Defaults assume deployment "
            "under /root/dokploy-wizard using .install.env. Fresh mode is destructive and "
            "confirm-file-gated."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    install_parser = subparsers.add_parser(
        "install",
        help="install the wizard-managed stack on a remote host",
        description=(
            "Upload the repo and run install on the remote host. Defaults: --user root, "
            "--remote-path /root/dokploy-wizard, --env-file .install.env. --fresh is destructive "
            "and requires --confirm-file before any remote action."
        ),
    )
    _add_remote_common_arguments(install_parser)
    _add_fresh_arguments(install_parser)

    modify_parser = subparsers.add_parser(
        "modify",
        help="run modify against a remote host",
        description=(
            "Upload the repo and run modify remotely. Defaults: --user root, --remote-path "
            "/root/dokploy-wizard, --env-file .install.env. --fresh is destructive and requires "
            "--confirm-file before any remote action."
        ),
    )
    _add_remote_common_arguments(modify_parser)
    _add_fresh_arguments(modify_parser)
    modify_parser.add_argument(
        "--force-phase",
        choices=(
            "networking",
            "shared_core",
            "seaweedfs",
            "headscale",
            "tailscale",
            "matrix",
            "moodle",
            "docuseal",
            "filex",
            "gitea",
            "coder",
            "cloudflare_access",
        ),
        help="forward --force-phase to the remote modify run (re-apply one converged phase)",
    )

    upgrade_parser = subparsers.add_parser(
        "upgrade",
        help="run upgrade against a remote host",
        description=(
            "Upload the repo and run upgrade remotely. --check reports image drift only. "
            "Applying a --litellm tag bump runs non-interactively and requires --confirm-file. "
            "Defaults: --user root, --remote-path /root/dokploy-wizard, --env-file .install.env."
        ),
    )
    _add_remote_common_arguments(upgrade_parser)
    upgrade_parser.add_argument(
        "--check",
        action="store_true",
        help="print the remote drift report without snapshot or apply",
    )
    upgrade_parser.add_argument(
        "--litellm",
        metavar="TAG",
        help="apply this LiteLLM image tag as the new state-backed pin",
    )
    upgrade_parser.add_argument(
        "--allow-major",
        action="store_true",
        help="permit a LiteLLM major-version change (bump or downgrade)",
    )
    upgrade_parser.add_argument(
        "--casdoor",
        metavar="TAG",
        help="apply this Casdoor image tag as the new state-backed pin",
    )
    upgrade_parser.add_argument(
        "--refresh-pins",
        action="store_true",
        help="run the ADR 0032 digest observe/adopt pass remotely",
    )
    upgrade_parser.add_argument(
        "--age-days",
        type=int,
        default=3,
        help="quiet period (days) a drifted digest must hold before adoption",
    )
    upgrade_parser.add_argument(
        "--confirm-file",
        type=Path,
        help="path to a typed confirmation file used for the remote apply step",
    )

    snapshot_parser = subparsers.add_parser(
        "snapshot",
        help="run a whole-VM snapshot pass or read snapshot status remotely",
        description=(
            "Upload the repo and drive the ADR 0034 snapshot lane remotely. "
            "Defaults: --user root, --remote-path /root/dokploy-wizard, --env-file .install.env."
        ),
    )
    _add_remote_common_arguments(snapshot_parser)
    snapshot_verb = snapshot_parser.add_mutually_exclusive_group(required=True)
    snapshot_verb.add_argument("--now", action="store_true", help="run one snapshot pass")
    snapshot_verb.add_argument("--status", action="store_true", help="list snapshots + prune plan")
    snapshot_verb.add_argument(
        "--automatic", action="store_true", help="timer mode (lane off is a silent 0)"
    )

    verify_jail_parser = subparsers.add_parser(
        "verify-jail",
        help="prove the traefik jail ban path live on the remote box",
        description=(
            "Upload the repo and run the ADR 0033 live ban proof remotely. The proof "
            "binds a TEST-NET address, never the operator. Defaults: --user root, "
            "--remote-path /root/dokploy-wizard, --env-file .install.env."
        ),
    )
    _add_remote_common_arguments(verify_jail_parser)
    verify_jail_parser.add_argument("--url", help="probe target (default: the LiteLLM /v1 lane)")

    security_parser = subparsers.add_parser(
        "security",
        help="print the remote box's cage/telemetry posture",
        description=(
            "Upload the repo and print the ADR 0033 posture dump remotely (read-only). "
            "Defaults: --user root, --remote-path /root/dokploy-wizard, --env-file .install.env."
        ),
    )
    _add_remote_common_arguments(security_parser)

    sync_identities_parser = subparsers.add_parser(
        "sync-identities",
        help="run identity reconciliation remotely",
        description=(
            "Upload the repo and reconcile FileX/Gitea/LiteLLM accounts against the live "
            "Coder roster remotely. Same lanes as the coder phase; also what the host "
            "identity timer runs every few minutes. Defaults: --user root, --remote-path "
            "/root/dokploy-wizard, --env-file .install.env."
        ),
    )
    _add_remote_common_arguments(sync_identities_parser)

    uninstall_parser = subparsers.add_parser(
        "uninstall",
        help="run uninstall against a remote host",
        description=(
            "Run uninstall remotely. Defaults: --user root, --remote-path /root/dokploy-wizard, "
            "--env-file .install.env. Use --confirm-file for destructive confirmation flows."
        ),
    )
    _add_remote_common_arguments(uninstall_parser)
    uninstall_parser.add_argument(
        "--fresh",
        action="store_true",
        help="invalid for uninstall; provided only so the CLI can reject it clearly",
    )
    uninstall_mode = uninstall_parser.add_mutually_exclusive_group()
    uninstall_mode.add_argument(
        "--retain-data",
        action="store_true",
        help="remove wizard-managed resources while retaining data-bearing resources",
    )
    uninstall_mode.add_argument(
        "--destroy-data",
        action="store_true",
        help="remove all wizard-managed resources, including data-bearing resources",
    )
    uninstall_parser.add_argument(
        "--confirm-file",
        type=Path,
        help="path to a typed confirmation file used for destructive remote actions",
    )

    inspect_parser = subparsers.add_parser(
        "inspect-state",
        help="inspect remote wizard state",
        description=(
            "Inspect remote state without lifecycle mutation. Defaults: --user root, "
            "--remote-path /root/dokploy-wizard, --env-file .install.env."
        ),
    )
    _add_remote_common_arguments(inspect_parser)

    collect_parser = subparsers.add_parser(
        "collect-state",
        help="pull the remote state dir + wizard logs down for local inspection",
        description=(
            "Read-only pull-back: tars the box's state dir (upgrade snapshots excluded by "
            "default — they hold pg_dumpall payloads) plus the wizard-owned systemd journals, "
            "and unpacks both under --out (default: <env-stem>.collect beside the env file, "
            "the same sidecar convention as the deploy key). The bundle carries private keys: "
            "keep the directory to yourself."
        ),
    )
    _add_remote_common_arguments(collect_parser)
    collect_parser.add_argument(
        "--out",
        type=Path,
        help="local destination directory (default: <env-stem>.collect beside the env file)",
    )
    collect_parser.add_argument(
        "--include-snapshots",
        action="store_true",
        help="also pull state/snapshots (upgrade snapshots + pg dumps; can be large)",
    )

    proof_parser = subparsers.add_parser(
        "proof",
        help="run remote proof flow",
        description=(
            "Run the remote proof flow. By default this installs once, runs service verification, "
            "and then captures inspect-state. Use --strict-idempotency to rerun install as an "
            "explicit unchanged-healthy idempotency check. Defaults: --user root, --remote-path "
            "/root/dokploy-wizard, --env-file .install.env. --fresh is destructive and requires "
            "--confirm-file before any remote action."
        ),
    )
    _add_remote_common_arguments(proof_parser)
    _add_fresh_arguments(proof_parser)
    proof_parser.add_argument(
        "--strict-idempotency",
        action="store_true",
        help=(
            "rerun install after the verification phase to assert the unchanged healthy stack "
            "stays no-op"
        ),
    )

    parser.epilog = (
        "Lifecycle commands: install, modify, uninstall, upgrade, inspect-state, proof, "
        "sync-identities. Read-only pull-back: collect-state. Remote defaults: "
        "/root/dokploy-wizard and .install.env."
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate_args(parser, args)
    _validate_runtime_args(parser, args)

    reporter = _RemoteProgressReporter(
        verbose=args.verbose,
        password=args.password,
        stream=sys.stderr,
    )
    started = time.monotonic()
    reporter.progress(f"starting remote {args.command}")

    try:
        if args.command in {
            "install",
            "modify",
            "uninstall",
            "upgrade",
            "proof",
            "sync-identities",
            "snapshot",
            "verify-jail",
            "security",
            "collect-state",
        }:
            _require_local_env_file(args.env_file)
    except (OSError, ValueError) as error:
        print(_redact_runtime_message(str(error), password=args.password), file=sys.stderr)
        reporter.finish(args.command, exit_code=1, started=started)
        return 1

    try:
        reporter.progress(
            f"connecting to {args.user}@{args.host}:22 path={args.remote_path}"
        )
        connect_started = time.monotonic()
        deploy_key = _deploy_key_path(args.env_file)
        transport = ParamikoRemoteTransport.connect(
            hostname=args.host,
            username=args.user,
            password=args.password,
            remote_root=str(args.remote_path),
            verbose=args.verbose,
            output_callback=reporter.remote_output,
            key_path=deploy_key if deploy_key.is_file() else None,
        )
        connect_elapsed = time.monotonic() - connect_started
        reporter.progress(f"connected over SSH ({connect_elapsed:.1f}s)")
    except (OSError, RuntimeError, ValueError) as error:
        print(_redact_runtime_message(str(error), password=args.password), file=sys.stderr)
        reporter.finish(args.command, exit_code=1, started=started)
        return 1

    session = RemoteTransportSession(
        transport=transport,
        remote_root=str(args.remote_path),
        progress_callback=reporter.progress,
    )
    exit_code = 1

    try:
        if args.command in {
            "install",
            "modify",
            "uninstall",
            "upgrade",
            "proof",
            "sync-identities",
            "snapshot",
            "verify-jail",
            "security",
        }:
            _upload_remote_bundle(args=args, session=session, reporter=reporter)
            _extract_remote_bundle(session=session, password=args.password)
        if args.command == "snapshot":
            _run_remote_command(
                session=session,
                subcommand="snapshot",
                command=_build_snapshot_command(
                    session,
                    now=args.now,
                    status=args.status,
                    automatic=args.automatic,
                ),
                password=args.password,
            )
            exit_code = 0
            return exit_code
        if args.command == "verify-jail":
            _run_remote_command(
                session=session,
                subcommand="verify-jail",
                command=_build_verify_jail_command(session, url=args.url),
                password=args.password,
            )
            exit_code = 0
            return exit_code
        if args.command == "security":
            _run_remote_command(
                session=session,
                subcommand="security",
                command=_build_security_command(session),
                password=args.password,
            )
            exit_code = 0
            return exit_code
        if args.command == "install":
            if args.fresh:
                remote_confirm_path = _upload_confirm_file(
                    session=session,
                    confirm_file=args.confirm_file,
                    reporter=reporter,
                )
                _run_remote_command(
                    session=session,
                    subcommand="uninstall",
                    command=_build_uninstall_command(
                        session,
                        destroy_data=True,
                        remote_confirm_path=remote_confirm_path,
                    ),
                    password=args.password,
                )
            _print_expected_service_urls(
                reporter,
                _resolve_expected_service_url_links(args.env_file),
            )
            _run_remote_command(
                session=session,
                subcommand="install",
                command=_build_install_command(session),
                password=args.password,
            )
            _host_ssh_first_login(args=args, session=session, reporter=reporter)
            _best_effort_collect(args=args, session=session, reporter=reporter)
            exit_code = 0
            return exit_code
        if args.command == "modify":
            if args.fresh:
                remote_confirm_path = _upload_confirm_file(
                    session=session,
                    confirm_file=args.confirm_file,
                    reporter=reporter,
                )
                _run_remote_command(
                    session=session,
                    subcommand="uninstall",
                    command=_build_uninstall_command(
                        session,
                        destroy_data=True,
                        remote_confirm_path=remote_confirm_path,
                    ),
                    password=args.password,
                )
            _print_expected_service_urls(
                reporter,
                _resolve_expected_service_url_links(args.env_file),
            )
            _run_remote_command(
                session=session,
                subcommand="modify",
                command=_build_modify_command(session, force_phase=args.force_phase),
                password=args.password,
            )
            _host_ssh_first_login(args=args, session=session, reporter=reporter)
            exit_code = 0
            return exit_code
        if args.command == "sync-identities":
            _run_remote_command(
                session=session,
                subcommand="sync-identities",
                command=_build_sync_identities_command(session),
                password=args.password,
            )
            exit_code = 0
            return exit_code
        if args.command == "uninstall":
            remote_confirm_path = _upload_confirm_file(
                session=session,
                confirm_file=args.confirm_file,
                reporter=reporter,
            )
            _run_remote_command(
                session=session,
                subcommand="uninstall",
                command=_build_uninstall_command(
                    session,
                    destroy_data=args.destroy_data,
                    remote_confirm_path=remote_confirm_path,
                ),
                password=args.password,
            )
            exit_code = 0
            return exit_code
        if args.command == "inspect-state":
            _run_remote_command(
                session=session,
                subcommand="inspect-state",
                command=_build_inspect_state_command(session),
                password=args.password,
            )
            exit_code = 0
            return exit_code
        if args.command == "collect-state":
            destination = _collect_remote_state(
                session=session,
                out_dir=_default_collect_dir(args.env_file, explicit=args.out),
                include_snapshots=args.include_snapshots,
            )
            reporter.progress(f"collected remote state into {destination}")
            exit_code = 0
            return exit_code
        if args.command == "upgrade":
            upgrade_confirm_path: str | None = (
                _upload_confirm_file(
                    session=session,
                    confirm_file=args.confirm_file,
                    reporter=reporter,
                )
                if (args.litellm is not None or getattr(args, "casdoor", None) is not None)
                and not args.check
                else None
            )
            _run_remote_command(
                session=session,
                subcommand="upgrade",
                command=_build_upgrade_command(
                    session,
                    check=args.check,
                    litellm_tag=args.litellm,
                    casdoor_tag=getattr(args, "casdoor", None),
                    refresh_pins=bool(getattr(args, "refresh_pins", False)),
                    age_days=int(getattr(args, "age_days", 3) or 3),
                    allow_major=args.allow_major,
                    remote_confirm_path=upgrade_confirm_path,
                ),
                password=args.password,
            )
            _host_ssh_first_login(args=args, session=session, reporter=reporter)
            exit_code = 0
            return exit_code

        assert args.command == "proof"
        if args.fresh:
            _upload_confirm_file(
                session=session,
                confirm_file=args.confirm_file,
                reporter=reporter,
            )
        _print_expected_service_urls(
            reporter,
            _resolve_expected_service_url_links(args.env_file),
        )
        session.run_proof(
            password=args.password,
            fresh=args.fresh,
            confirm_file=args.confirm_file,
            strict_idempotency=args.strict_idempotency,
        )
        _host_ssh_first_login(args=args, session=session, reporter=reporter)
        _best_effort_collect(args=args, session=session, reporter=reporter)
        exit_code = 0
        return exit_code
    except (OSError, RemoteCommandFailure, RuntimeError, StateValidationError, ValueError) as error:
        print(_redact_runtime_message(str(error), password=args.password), file=sys.stderr)
        if args.command in {"install", "modify", "proof", "upgrade"}:
            # ADR 0030 salvage (measured on the first from-zero proof,
            # 2026-12-16): a failed mutating pass may already have run the
            # host-SSH key lane, which disables password login MID-pass.
            # Without the fetch-now, the operator is locked out while the
            # only credential that still works is the open session they
            # arrived with. Best-effort: salvage must never mask the failure.
            try:
                _host_ssh_first_login(
                    args=args, session=session, reporter=reporter, refresh_existing=True
                )
            except Exception as salvage_error:  # noqa: BLE001 - failure is already reported
                reporter.progress(
                    f"deploy-key salvage on the failed pass did not complete: {salvage_error}"
                )
        return 1
    finally:
        transport.close()
        reporter.progress("closed SSH connection")
        reporter.finish(args.command, exit_code=exit_code, started=started)



def _deploy_key_path(env_file: Path) -> Path:
    """ADR 0030 convention: `.install.env` ⇒ `.install.ssh_ed25519` beside it."""

    stem = env_file.name.removesuffix(".env")
    return env_file.parent / f"{stem}.ssh_ed25519"


def _host_ssh_first_login(
    *,
    args: argparse.Namespace,
    session: RemoteTransportSession,
    reporter: "_RemoteProgressReporter",
    refresh_existing: bool = False,
) -> None:
    """Fetch the box-generated deploy key once and verify it from the WAN.

    The wizard pass already installed, loopback-verified, and (on success)
    disabled password login. This lane owns the two things only the operator
    side can do: hold the private half and prove the WAN path authenticates
    with it. A failed WAN verification rolls the drop-in back over the live
    password session — no pass can lock out the credential it arrived with.

    ``refresh_existing`` re-fetches even when a local copy exists: a failing
    pass on a rebuilt box is exactly the moment the saved key belongs to the
    OLD box (ADR 0030 addendum, measured on the first from-zero proof).
    """

    key_path = _deploy_key_path(args.env_file)
    remote_key = posixpath.join(session.remote_state_dir, "ssh", "id_ed25519")
    if key_path.is_file() and not refresh_existing:
        # Fetch-once doctrine, amended 2026-12-16: a provider-side reinstall
        # rotates the box's keypair and the saved sidecar silently belongs to
        # the old machine. Compare fingerprints before skipping — same box,
        # same key is the only state that stays untouched.
        remote_pub = session.download_text(remote_key + ".pub")
        local_pub = key_path.with_name(key_path.name + ".pub")
        same = False
        try:
            if remote_pub is not None and local_pub.is_file():
                same = public_key_fingerprint(remote_pub.strip()) == public_key_fingerprint(
                    local_pub.read_text(encoding="utf-8").strip()
                )
        except HostSshError:
            same = False
        if same:
            return
        refresh_existing = True
    private = session.download_text(remote_key)
    if private is None:
        return
    public = session.download_text(remote_key + ".pub")
    try:
        fingerprint = public_key_fingerprint((public or "").strip())
    except HostSshError as exc:
        reporter.progress(f"host SSH deploy key fetch skipped: {exc}")
        return
    reporter.progress(
        f"fetched the host SSH deploy key (fingerprint {fingerprint}); verifying from this machine"
    )
    verify_path = key_path
    incoming: Path | None = None
    if key_path.is_file():
        # Refresh over an existing copy: prove the freshly fetched private
        # half authenticates, not the stale file the laptop already holds.
        import os
        import tempfile

        handle, name = tempfile.mkstemp(prefix="dw-deploy-verify-")
        with os.fdopen(handle, "w") as fh:
            fh.write(private)
        os.chmod(name, 0o600)
        verify_path = Path(name)
        incoming = verify_path
    try:
        verified = _wan_key_login_works(
            host=args.host, user=args.user, key_path=verify_path, private=private
        )
    finally:
        if incoming is not None:
            incoming.unlink(missing_ok=True)
    if verified:
        _write_deploy_key_pair(key_path=key_path, private=private, public=public)
        reporter.progress(
            f"root password login is OFF; deploy key saved at {key_path} (0600). "
            "From here on this helper authenticates by key."
        )
        return
    arrived_by = getattr(getattr(session, "transport", None), "auth_method", None) or getattr(
        session, "auth_method", "password"
    )
    if arrived_by != "key":
        _run_remote_command(
            session=session,
            subcommand="host-ssh-rollback",
            command=_build_host_ssh_rollback_command(session),
            password=args.password,
        )
        reporter.progress(
            "WAN key verification FAILED: password login restored via host-ssh --rollback; "
            "the lane will retry the cutover on the next pass."
        )
    else:
        reporter.progress(
            "WAN key verification FAILED on a key-authenticated session (unexpected); "
            "the drop-in stays and password login stays off — recover via the VPS console."
        )


def _wan_key_login_works(*, host: str, user: str, key_path: Path, private: str) -> bool:
    import paramiko  # type: ignore[import-untyped]

    key_file = key_path
    tmp: Path | None = None
    if not key_file.is_file():
        import tempfile

        handle, name = tempfile.mkstemp(prefix="dw-deploy-")
        import os

        with os.fdopen(handle, "w") as fh:
            fh.write(private)
        os.chmod(name, 0o600)
        tmp = Path(name)
        key_file = tmp
    try:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            hostname=host,
            port=22,
            username=user,
            pkey=_load_deploy_key(paramiko, key_file),
            allow_agent=False,
            look_for_keys=False,
            timeout=10,
        )
        client.close()
        return True
    except Exception:  # noqa: BLE001 - any auth-path failure means "not verified"
        return False
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _write_deploy_key_pair(*, key_path: Path, private: str, public: str | None) -> None:
    key_path.write_text(private if private.endswith("\n") else private + "\n", encoding="utf-8")
    key_path.chmod(0o600)
    if public:
        pub = key_path.with_name(key_path.name + ".pub")
        text = public if public.endswith("\n") else public + "\n"
        pub.write_text(text, encoding="utf-8")
        pub.chmod(0o644)


def _build_host_ssh_rollback_command(session: RemoteTransportSession) -> str:
    return _with_unbuffered_python(
        _shell_join(
            [
                "./bin/dokploy-wizard",
                "host-ssh",
                "--state-dir",
                session.remote_state_dir,
                "--rollback",
            ]
        )
    )


def _add_remote_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "positional_env_file",
        nargs="?",
        type=Path,
        metavar="ENV_FILE",
        help=(
            "install env file path; equivalent to --env-file and can provide VPS_HOST "
            "and VPS_ROOT_PASSWORD"
        ),
    )
    parser.add_argument("--host", help="target host or IP address")
    parser.add_argument("--password", help="target user password")
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=True,
        help="stream remote stdout/stderr live with command labels",
    )
    parser.add_argument(
        "--quiet-remote-output",
        dest="verbose",
        action="store_false",
        help="suppress live remote stdout/stderr stream lines",
    )
    parser.add_argument(
        "--user",
        default="root",
        help="remote SSH username (default: root)",
    )
    parser.add_argument(
        "--remote-path",
        type=Path,
        default=Path("/root/dokploy-wizard"),
        help="remote repo path (default: /root/dokploy-wizard)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(".install.env"),
        action=_EnvFileAction,
        help="install env file relative to the repo root (default: .install.env)",
    )
    parser.set_defaults(_env_file_flag_provided=False)


def _add_fresh_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="DESTRUCTIVE: rebuild remote path from scratch; requires --confirm-file",
    )
    parser.add_argument(
        "--confirm-file",
        type=Path,
        help="typed confirmation file required for destructive fresh mode",
    )


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    _normalize_remote_env_file(parser, args)
    command = getattr(args, "command", None)
    if command == "uninstall" and getattr(args, "fresh", False):
        parser.error("--fresh is not supported for uninstall.")
    if command in {"install", "modify", "proof"} and getattr(args, "fresh", False):
        if getattr(args, "confirm_file", None) is None:
            parser.error(
                "--fresh is destructive and requires --confirm-file before any remote action."
            )
    if command == "uninstall":
        if not (getattr(args, "retain_data", False) or getattr(args, "destroy_data", False)):
            parser.error("uninstall requires either --retain-data or --destroy-data.")
        if getattr(args, "confirm_file", None) is None:
            parser.error(
                "uninstall requires --confirm-file for non-interactive remote confirmation."
            )
    if (
        command == "upgrade"
        and getattr(args, "litellm", None) is not None
        and not getattr(args, "check", False)
    ):
        # --check never applies anything, so a read-only drift run must not
        # demand the apply-time confirm file.
        if getattr(args, "confirm_file", None) is None:
            parser.error(
                "upgrade --litellm runs non-interactively and requires --confirm-file."
            )


def _validate_runtime_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    _hydrate_remote_connection_args(parser, args)
    if not getattr(args, "host", None):
        parser.error("--host is required or VPS_HOST must be set in the selected env file.")
    if not getattr(args, "password", None):
        # ADR 0030: a converged box needs only the deploy key. The password
        # stops being mandatory exactly where the key starts existing.
        env_file = Path(getattr(args, "env_file", Path(".install.env")))
        key_path = _deploy_key_path(env_file)
        if not key_path.is_file():
            parser.error(
                "--password is required for remote SSH authentication (or "
                "VPS_ROOT_PASSWORD in the env file) until the ADR 0030 deploy "
                f"key lands at {key_path}"
            )


class _EnvFileAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[str] | None,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        setattr(namespace, "_env_file_flag_provided", True)


def _normalize_remote_env_file(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    positional_env_file = getattr(args, "positional_env_file", None)
    flag_env_file = getattr(args, "env_file", Path(".install.env"))
    flag_provided = getattr(args, "_env_file_flag_provided", False)
    if positional_env_file is not None and flag_provided:
        if _normalized_cli_path(positional_env_file) != _normalized_cli_path(flag_env_file):
            parser.error(
                "positional env file and --env-file refer to different paths; provide only one."
            )
    if positional_env_file is not None:
        args.env_file = positional_env_file


def _hydrate_remote_connection_args(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    needs_host = not getattr(args, "host", None)
    needs_password = not getattr(args, "password", None)
    if not needs_host and not needs_password:
        return
    try:
        values = parse_env_file(args.env_file).values
    except FileNotFoundError:
        parser.error(f"install env file does not exist: {args.env_file}")
    except OSError as error:
        parser.error(_redact_runtime_message(str(error), password=getattr(args, "password", None)))
    except StateValidationError as error:
        parser.error(_redact_runtime_message(str(error), password=getattr(args, "password", None)))

    if needs_host:
        env_host = _configured_env_value(values, "VPS_HOST")
        if env_host is not None:
            args.host = env_host
    if needs_password:
        env_password = _configured_env_value(values, "VPS_ROOT_PASSWORD")
        if env_password is not None:
            args.password = env_password


def _configured_env_value(values: dict[str, str], key: str) -> str | None:
    value = values.get(key)
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def _normalized_cli_path(path: Path) -> Path:
    expanded = path.expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    return expanded.resolve(strict=False)


def _require_local_env_file(env_file: Path) -> None:
    if not env_file.exists():
        raise FileNotFoundError(f"install env file does not exist: {env_file}")
    if not env_file.is_file():
        raise FileNotFoundError(f"install env file is not a regular file: {env_file}")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _upload_remote_bundle(
    *,
    args: argparse.Namespace,
    session: RemoteTransportSession,
    reporter: "_RemoteProgressReporter",
) -> None:
    started = time.monotonic()
    reporter.progress("creating repo archive for upload")
    with tempfile.TemporaryDirectory(prefix="dokploy-wizard-remote-") as temp_dir:
        archive_path = Path(temp_dir) / "repo.tar.gz"
        _create_repo_archive(repo_root=_repo_root(), destination=archive_path)
        reporter.progress(
            "uploading repo archive and install env file "
            f"to {session.remote_root} (env contents redacted)"
        )
        session.upload_bundle(
            repo_archive=archive_path,
            install_env_file=args.env_file,
            redact_env_keys=sorted(OPERATOR_ONLY_ENV_KEYS),
        )
    elapsed = time.monotonic() - started
    reporter.progress(f"uploaded remote bundle ({elapsed:.1f}s)")


def _extract_remote_bundle(*, session: RemoteTransportSession, password: str | None) -> None:
    _run_remote_command(
        session=session,
        subcommand="extract-repo",
        command=_build_extract_command(session),
        password=password,
    )


def _upload_confirm_file(
    *,
    session: RemoteTransportSession,
    confirm_file: Path,
    reporter: "_RemoteProgressReporter | None" = None,
) -> str:
    remote_confirm_path = _remote_path(session.remote_root, confirm_file)
    remote_confirm_dir = posixpath.dirname(remote_confirm_path)
    started = time.monotonic()
    if reporter is not None:
        reporter.progress(f"uploading confirmation file to {remote_confirm_path}")
    if remote_confirm_dir:
        session.transport.ensure_dir(remote_confirm_dir)
    session.transport.upload(confirm_file, remote_confirm_path)
    session.transport.chmod(remote_confirm_path, 0o600)
    if reporter is not None:
        elapsed = time.monotonic() - started
        reporter.progress(f"uploaded confirmation file ({elapsed:.1f}s)")
    return remote_confirm_path


def _build_extract_command(session: RemoteTransportSession) -> str:
    return _shell_join(
        [
            "tar",
            "-xzf",
            session.remote_archive_path,
            "-C",
            session.remote_root,
        ]
    )


def _default_collect_dir(env_file: Path, *, explicit: Path | None = None) -> Path:
    """The collect artifact rides the ADR 0030 sidecar convention:
    `.install.env` ⇒ `.install.collect/` beside it."""
    if explicit is not None:
        return explicit
    stem = env_file.name.removesuffix(".env")
    return env_file.parent / f"{stem}.collect"


def _build_collect_state_command(
    session: RemoteTransportSession, *, staging_tar: str, include_snapshots: bool
) -> str:
    """One bash line: the state tar (upgrade-snapshot payloads optional)
    plus the wizard-owned systemd journal lane, packed as staging_tar.

    The journal lane never fails the collect: a box without journald or
    without wizard units lands an empty (or absent) log file, and the
    state dir — the artifact that matters — still comes home."""
    exclude = "" if include_snapshots else " --exclude=./snapshots"
    journal_lane = (
        "for u in $(systemctl list-unit-files --no-legend --plain 'dokploy-wizard*' "
        "| awk '{print $1}'); do journalctl -u \"$u\" -n 2000 --no-pager --utc; done"
    )
    return (
        "set -e; "
        "stg=$(mktemp -d); "
        f"tar -czf \"$stg/state.tar.gz\"{exclude} -C {shlex.quote(session.remote_state_dir)} . ; "
        "mkdir -p \"$stg/logs\"; "
        f"{{ {journal_lane}; }} > \"$stg/logs/wizard-journal.txt\" 2>/dev/null || true; "
        f"tar -czf {shlex.quote(staging_tar)} -C \"$stg\" state.tar.gz logs; "
        "rm -rf \"$stg\""
    )


def _collect_remote_state(
    *,
    session: RemoteTransportSession,
    out_dir: Path,
    include_snapshots: bool,
) -> Path:
    """Pull the remote state dir + wizard logs down and unpack them locally.

    Member modes ride through the data filter, so the 0600 key lane stays
    0600 on this side too; the out dir itself goes 0700 because it now
    holds the box's private halves (ssh keys, tailnet-keys/)."""
    staging_tar = posixpath.join(session.remote_root, ".dokploy-wizard-collect.tar.gz")
    session.run_command(
        subcommand="collect-state",
        command=_build_collect_state_command(
            session, staging_tar=staging_tar, include_snapshots=include_snapshots
        ),
    )
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="dw-collect-") as tmp_dir:
            blob = Path(tmp_dir) / "collect.tar.gz"
            if not session.download_file(staging_tar, blob):
                msg = "remote transport cannot download files (collect-state needs paramiko)"
                raise RuntimeError(msg)
            with tarfile.open(blob, "r:gz") as archive:
                archive.extractall(out_dir, filter="data")
        state_bundle = out_dir / "state.tar.gz"
        if state_bundle.is_file():
            state_dir = out_dir / "state"
            with tarfile.open(state_bundle, "r:gz") as archive:
                archive.extractall(state_dir, filter="data")
            state_bundle.unlink()
        out_dir.chmod(0o700)
        meta = {
            "collected_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source": f"{session.remote_state_dir} (snapshots "
            f"{'included' if include_snapshots else 'excluded'})",
        }
        (out_dir / "collect-meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    finally:
        session.run_command(
            subcommand="collect-state-cleanup",
            command=f"rm -f {shlex.quote(staging_tar)}",
        )
    return out_dir


def _best_effort_collect(
    *,
    args: argparse.Namespace,
    session: RemoteTransportSession,
    reporter: "_RemoteProgressReporter",
) -> None:
    """A converged pass must never turn red over its artifact pull-back:
    the state is applied, the logs streamed; this only fetches copies."""
    try:
        destination = _collect_remote_state(
            session=session,
            out_dir=_default_collect_dir(args.env_file),
            include_snapshots=False,
        )
    except Exception as error:  # noqa: BLE001 - the pass already succeeded
        reporter.progress(
            "remote state collection did not complete: "
            f"{_redact_runtime_message(str(error), password=args.password)}"
        )
        return
    reporter.progress(f"collected remote state into {destination}")


def _build_install_command(session: RemoteTransportSession) -> str:
    return _with_unbuffered_python(
        _shell_join(
            [
                "./bin/dokploy-wizard",
                "install",
                "--env-file",
                session.remote_install_env_path,
                "--state-dir",
                session.remote_state_dir,
                "--non-interactive",
            ]
        )
    )


def _build_modify_command(
    session: RemoteTransportSession,
    *,
    force_phase: str | None = None,
) -> str:
    command = [
        "./bin/dokploy-wizard",
        "modify",
        "--env-file",
        session.remote_install_env_path,
        "--state-dir",
        session.remote_state_dir,
        "--non-interactive",
    ]
    if force_phase is not None:
        command.extend(["--force-phase", force_phase])
    return _with_unbuffered_python(_shell_join(command))


def _build_sync_identities_command(session: RemoteTransportSession) -> str:
    return _with_unbuffered_python(
        _shell_join(
            [
                "./bin/dokploy-wizard",
                "sync-identities",
                "--env-file",
                session.remote_install_env_path,
                "--state-dir",
                session.remote_state_dir,
            ]
        )
    )


def _build_uninstall_command(
    session: RemoteTransportSession,
    *,
    destroy_data: bool,
    remote_confirm_path: str,
) -> str:
    command = [
        "./bin/dokploy-wizard",
        "uninstall",
        "--state-dir",
        session.remote_state_dir,
        "--destroy-data" if destroy_data else "--retain-data",
        "--non-interactive",
        "--confirm-file",
        remote_confirm_path,
    ]
    return _with_unbuffered_python(_shell_join(command))


def _build_inspect_state_command(session: RemoteTransportSession) -> str:
    return _with_unbuffered_python(
        _shell_join(
            [
                "./bin/dokploy-wizard",
                "inspect-state",
                "--env-file",
                session.remote_install_env_path,
                "--state-dir",
                session.remote_state_dir,
            ]
        )
    )


def _build_upgrade_command(
    session: RemoteTransportSession,
    *,
    check: bool,
    litellm_tag: str | None,
    allow_major: bool,
    remote_confirm_path: str | None,
    casdoor_tag: str | None = None,
    refresh_pins: bool = False,
    age_days: int = 3,
) -> str:
    command = [
        "./bin/dokploy-wizard",
        "upgrade",
        "--env-file",
        session.remote_install_env_path,
        "--state-dir",
        session.remote_state_dir,
        "--non-interactive",
    ]
    if check:
        command.append("--check")
    if litellm_tag is not None:
        command.extend(["--litellm", litellm_tag])
    if casdoor_tag is not None:
        command.extend(["--casdoor", casdoor_tag])
    if refresh_pins:
        command.append("--refresh-pins")
        command.extend(["--age-days", str(age_days)])
    if allow_major:
        command.append("--allow-major")
    if remote_confirm_path is not None:
        command.extend(["--confirm-file", remote_confirm_path])
    return _with_unbuffered_python(_shell_join(command))


def _build_snapshot_command(
    session: RemoteTransportSession, *, now: bool, status: bool, automatic: bool
) -> str:
    command = [
        "./bin/dokploy-wizard",
        "snapshot",
        "--env-file",
        session.remote_install_env_path,
        "--state-dir",
        session.remote_state_dir,
    ]
    if now:
        command.append("--now")
    elif status:
        command.append("--status")
    else:
        command.append("--automatic")
    return _with_unbuffered_python(_shell_join(command))


def _build_verify_jail_command(session: RemoteTransportSession, *, url: str | None) -> str:
    command = ["./bin/dokploy-wizard", "verify-jail", "--env-file", session.remote_install_env_path]
    if url:
        command.extend(["--url", url])
    return _with_unbuffered_python(_shell_join(command))


def _build_security_command(session: RemoteTransportSession) -> str:
    return _with_unbuffered_python(
        _shell_join(
            [
                "./bin/dokploy-wizard",
                "security",
                "--state-dir",
                session.remote_state_dir,
            ]
        )
    )


def _run_remote_command(
    *,
    session: RemoteTransportSession,
    subcommand: str,
    command: str,
    password: str | None,
) -> None:
    session.run_command(subcommand=subcommand, command=command, password=password)


_LABEL_OVERRIDES = {"onlyoffice": "ONLYOFFICE"}


def _resolve_expected_service_url_links(env_file: Path) -> tuple[tuple[str, str], ...]:
    desired_state = resolve_desired_state(parse_env_file(env_file))
    links: list[tuple[str, str]] = [("Dokploy", _user_facing_url(desired_state.dokploy_url))]
    # Derived from the catalog, never a hand-maintained copy: the roster grew
    # (ADR 0020 addendum) and a hand list went stale the very night it was
    # supposed to announce the new surfaces. Labeling: the pack's own prompt
    # label for its primary hostname (key == pack name), an override for the
    # one brand-spelled sidecar (ONLYOFFICE), title-case for anything else.
    for pack in iter_pack_catalog():
        for entry in pack.hostnames:
            hostname = desired_state.hostnames.get(entry.key)
            if not hostname:
                continue
            if hostname.startswith("*."):
                continue  # wildcard route (coder apps): a route, not a service URL
            if entry.key in _LABEL_OVERRIDES:
                label = _LABEL_OVERRIDES[entry.key]
            elif entry.key == pack.name:
                label = pack.prompt_label
            else:
                label = entry.key.title()
            links.append((label, _user_facing_url(f"https://{hostname}")))
    return tuple(links)


def _user_facing_url(url: str) -> str:
    return f"{url.rstrip('/')}/"


def _print_expected_service_urls(
    reporter: "_RemoteProgressReporter",
    links: tuple[tuple[str, str], ...],
) -> None:
    reporter.progress("expected service URLs:")
    for label, url in links:
        reporter.progress(f"  {label}: {url}")


def _remote_path(remote_root: str, path: Path) -> str:
    if path.is_absolute():
        return path.as_posix()
    return posixpath.join(remote_root.rstrip("/") or "/", path.as_posix())


def _shell_join(arguments: Sequence[str]) -> str:
    return " ".join(shlex.quote(argument) for argument in arguments)


def _with_unbuffered_python(command: str) -> str:
    return f"PYTHONUNBUFFERED=1 {command}"


def _redact_runtime_message(message: str, *, password: str | None) -> str:
    if password:
        message = message.replace(password, "<redacted>")
    return redact_text(message)


class _RemoteProgressReporter:
    def __init__(self, *, verbose: bool, password: str | None, stream: TextIO) -> None:
        self.verbose = verbose
        self.password = password
        self.stream = stream
        self._redact_next_remote_assignment: dict[tuple[str, str], bool] = {}

    def progress(self, message: str) -> None:
        print(f"[remote] {self._redact(message)}", file=self.stream)

    def remote_output(self, subcommand: str, stream_name: str, line: str) -> None:
        if not self.verbose:
            return
        line = self._redact_remote_output_line(subcommand, stream_name, line)
        print(
            f"[remote:{subcommand}:{stream_name}] {self._redact(line)}",
            file=self.stream,
        )

    def finish(self, command: str, *, exit_code: int, started: float) -> None:
        elapsed = time.monotonic() - started
        status = "completed" if exit_code == 0 else "failed"
        self.progress(f"remote {command} {status} ({elapsed:.1f}s)")

    def _redact(self, message: str) -> str:
        return _redact_runtime_message(message, password=self.password)

    def _redact_remote_output_line(
        self,
        subcommand: str,
        stream_name: str,
        line: str,
    ) -> str:
        key = (subcommand, stream_name)
        if self._redact_next_remote_assignment.get(key, False):
            self._redact_next_remote_assignment[key] = False
            if _looks_like_env_assignment(line):
                env_key = line.split("=", 1)[0]
                return f"{env_key}=<REDACTED>"
        if line.startswith("# dokploy-wizard-env"):
            self._redact_next_remote_assignment[key] = True
        return line


def _looks_like_env_assignment(line: str) -> bool:
    key, separator, _value = line.partition("=")
    return bool(separator and key and key.replace("_", "").isalnum())


def _create_repo_archive(*, repo_root: Path, destination: Path) -> None:
    with tarfile.open(destination, "w:gz") as archive:
        for path in sorted(repo_root.rglob("*")):
            relative = path.relative_to(repo_root)
            if _should_skip(relative):
                continue
            archive.add(path, arcname=relative.as_posix(), recursive=False)


def _should_skip(relative: Path) -> bool:
    parts = relative.parts
    if not parts:
        return False
    if parts[0] in {
        ".git",
        ".venv",
        "venv",
        "env",
        "build",
        "dist",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".dokploy-wizard-state",
    }:
        return True
    if parts[0] == ".sisyphus" and len(parts) > 1 and parts[1] == "evidence":
        return True
    if _is_secret_env_artifact(relative.name):
        return True
    if relative.suffix == ".swp":
        return True
    return any(part == "__pycache__" for part in parts)


def _is_secret_env_artifact(name: str) -> bool:
    sensitive_env_files = {".install.env", ".fresh-vps-validation.env"}
    if name in sensitive_env_files:
        return True
    backup_suffixes = {"bak", "backup", "old", "orig", "save", "tmp"}
    return any(
        name == f"{env_name}.{suffix}"
        for env_name in sensitive_env_files
        for suffix in backup_suffixes
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
