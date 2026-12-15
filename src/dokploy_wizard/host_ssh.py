# ruff: noqa: E501
"""ADR 0030: root SSH converges to key-only login after the first session.

The remote helper historically authenticated with the root PASSWORD, and the
box kept ``PasswordAuthentication yes`` for it — the one finding ADR 0029's
cage left standing (2,454 sshd failures/day counted live on the burn box,
all absorbed by the jail). This lane ends that: the wizard generates an
ed25519 deploy keypair on the box, installs the public half into
``/root/.ssh/authorized_keys`` as a single managed line, VERIFIES key login
from the box's own loopback, and only then writes the sshd drop-in that
disables password login. The helper later fetches the private half exactly
once and re-verifies the claim from the WAN — a failed WAN verification
rolls the drop-in back over the still-open password session, so no pass can
lock the operator out of a box it can still reach.

Measured rails and doctrine:

* the loopback self-test runs as root against 127.0.0.1 with ``BatchMode=yes``
  (key-only by construction) and ``StrictHostKeyChecking=accept-new`` —
  authentication is sshd's decision, identical for the loop and the WAN, and
  fail2ban's ignoredefault (127.0.0.0/8) means the self-test cannot self-ban;
* ``sshd -t`` gates every drop-in write BEFORE the reload (a bad render can
  never eat the session), and the reload is the graceful socket-activatable
  ``systemctl reload ssh`` — the operator's live session survives the flip;
* the drop-in sorts as ``99-`` so provider drop-ins (cloud-init's ``50-``)
  resolve first-wins per option; the box's post-disable truth is an
  ``sshd -T`` receipt, printed by the pass, not an assumption;
* the lane is plan-neutral like the cage (every real pass re-converges),
  honors the shared HOST_CAGE_DISABLE brake and its narrower
  SSH_KEY_DISABLE=0 opt-out, and SURVIVES uninstall (the key is the
  operator's; uninstall copies the deploy key out of the state dir first and
  the cage-style note explains how to restore password login);
* recovery if the deploy key is lost with password login disabled: VPS
  provider console -> re-add the key or delete the drop-in. Documented in
  ADR 0030.

The public half is not a secret and rides the state document so later passes
re-anchor ``authorized_keys`` without the private key ever leaving the box
before the fetch.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Protocol

from dokploy_wizard.state.store import HOST_SSH_KEY_DIRNAME, HOST_SSH_STATE_FILE

ROOT_SSH_DIR = "/root/.ssh"
ROOT_AUTHORIZED_KEYS_PATH = "/root/.ssh/authorized_keys"
SSHD_DROPIN_PATH = "/etc/ssh/sshd_config.d/01-dokploy-wizard.conf"
# The burn box measured (2026-12-14): the Ubuntu cloud image ships a provider
# `50-cloud-init.conf: PasswordAuthentication yes` and sshd resolves an option
# by FIRST match across the Include glob — a drop-in sorting after `50-` can
# never flip that option (the image's own 60-cloudimg "no" is shadowed the
# same way). `01-` ranks ours in front; nothing in the image sorts earlier,
# and an operator who wants to outrank us writes `00-`.
LEGACY_SSHD_DROPIN_PATH = "/etc/ssh/sshd_config.d/99-dokploy-wizard.conf"
MANAGED_KEY_COMMENT = "dokploy-wizard"
STATE_SSH_KEY_NAME = "id_ed25519"
STATE_SSH_DIRNAME = HOST_SSH_KEY_DIRNAME
# Where an uninstall parks the deploy key when the state dir is about to go.
TEARDOWN_KEY_DEST_DIRNAME = "host-ssh"

SSHD_DROPIN_CONTENT = (
    "# Managed by dokploy-wizard (ADR 0030). Deleting this file and running\n"
    "# 'systemctl reload ssh' restores password authentication.\n"
    "# Sorts as 01- on purpose: sshd first-matches, and the provider image\n"
    "# carries a 50-cloud-init.conf that would otherwise win.\n"
    "PermitRootLogin prohibit-password\n"
    "PasswordAuthentication no\n"
)

class HostSshError(RuntimeError):
    """Host SSH lane failure (bad key material, rejected sshd config)."""


@dataclass(frozen=True)
class HostSshState:
    """The ``host-ssh.json`` document: the lane's memory of the deploy key."""

    format_version: int
    source: Literal["generated"]
    fingerprint: str
    public_key_line: str
    installed_at: str
    verified_at: str | None
    password_login_disabled_at: str | None

    def to_payload(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "source": self.source,
            "fingerprint": self.fingerprint,
            "public_key_line": self.public_key_line,
            "installed_at": self.installed_at,
            "verified_at": self.verified_at,
            "password_login_disabled_at": self.password_login_disabled_at,
        }


def load_host_ssh_state(state_dir: Path) -> HostSshState | None:
    path = state_dir / HOST_SSH_STATE_FILE
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return HostSshState(
            format_version=int(payload["format_version"]),
            source="generated",
            fingerprint=str(payload["fingerprint"]),
            public_key_line=str(payload["public_key_line"]),
            installed_at=str(payload["installed_at"]),
            verified_at=_opt_str(payload.get("verified_at")),
            password_login_disabled_at=_opt_str(payload.get("password_login_disabled_at")),
        )
    except KeyError:
        return None


def write_host_ssh_state(state_dir: Path, state: HostSshState) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / HOST_SSH_STATE_FILE
    path.write_text(json.dumps(state.to_payload(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _opt_str(value: Any) -> str | None:
    return str(value) if value is not None else None


def public_key_fingerprint(public_key_line: str) -> str:
    """OpenSSH MD5-style fingerprint (matches ``ssh-keygen -l -E md5``)."""

    parts = public_key_line.split()
    if len(parts) < 2 or not parts[0].startswith("ssh-") and not parts[0].startswith("ecdsa-"):
        raise HostSshError(f"not an OpenSSH public key line: {public_key_line[:40]!r}")
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except Exception as exc:  # noqa: BLE001 - base64 error taxonomy is broad
        raise HostSshError(f"public key blob is not base64: {exc}") from exc
    digest = hashlib.md5(blob).hexdigest()
    return "MD5:" + ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def is_managed_authorized_key_line(line: str) -> bool:
    """True for lines this lane owns: our trailing comment (any suffix)."""

    comment = line.split()[-1] if line.split() else ""
    return comment == MANAGED_KEY_COMMENT or comment.startswith(f"{MANAGED_KEY_COMMENT}@")


def install_managed_line(existing: str | None, public_key_line: str) -> tuple[str, bool]:
    """Return (new_content, changed): managed line replaced, foreign lines kept."""

    wanted = f"{public_key_line.strip()} {MANAGED_KEY_COMMENT}"
    lines = [raw for raw in (existing or "").splitlines() if not is_managed_authorized_key_line(raw)]
    lines.append(wanted)
    content = "\n".join(lines).rstrip("\n") + "\n"
    return content, content != (existing or "")


class SshLaneBackend(Protocol):
    """Everything the lane needs from the host (subprocess-backed in prod)."""

    def cage_disabled(self) -> bool: ...

    def ssh_lane_disabled(self) -> bool: ...

    def read_authorized_keys(self) -> str | None: ...

    def write_authorized_keys(self, content: str) -> None: ...

    def read_dropin(self) -> str | None: ...

    def write_dropin(self, content: str) -> None: ...

    def remove_dropin(self) -> None: ...

    def read_legacy_dropin(self) -> str | None: ...

    def remove_legacy_dropin(self) -> None: ...

    def sshd_config_valid(self) -> bool: ...

    def reload_ssh(self) -> None: ...

    def generate_deploy_key(self, private_key_path: Path) -> str:
        """Create the keypair (0600) and return its OpenSSH public line."""
        ...

    def key_login_selftest(self, private_key_path: Path) -> bool:
        """Root key-only ssh to 127.0.0.1; True only on BatchMode success."""
        ...


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def converge_host_ssh(
    *,
    state_dir: Path,
    backend: SshLaneBackend,
    dry_run: bool = False,
    clock: Callable[[], str] = _utc_now_iso,
) -> dict[str, Any]:
    """Converge the root-SSH lane; returns the ``host_ssh`` summary block.

    Runs on EVERY real pass (plan-neutral, cage-style). A box with the lane
    already converged re-verifies the loopback claim and repairs drift
    (managed line gone, drop-in stale) without touching timestamps a human
    would notice.
    """

    if backend.cage_disabled() or backend.ssh_lane_disabled():
        return {
            "outcome": "disabled",
            "notes": [
                "host SSH lane is braked by env (HOST_CAGE_DISABLE / SSH_KEY_DISABLE / "
                "HOST_PREREQ_HOST_SSH_READY)."
            ],
        }

    state = load_host_ssh_state(state_dir)
    key_path = state_dir / STATE_SSH_DIRNAME / STATE_SSH_KEY_NAME
    notes: list[str] = []

    if state is None:
        if dry_run:
            return {"outcome": "dry_run", "notes": ["first pass would generate the deploy key and disable root password login."]}
        if not key_path.exists():
            public_line = backend.generate_deploy_key(key_path)
            fingerprint = public_key_fingerprint(public_line)
            content, _ = install_managed_line(backend.read_authorized_keys(), public_line)
            backend.write_authorized_keys(content)
            state = HostSshState(
                format_version=1,
                source="generated",
                fingerprint=fingerprint,
                public_key_line=public_line.strip(),
                installed_at=clock(),
                verified_at=None,
                password_login_disabled_at=None,
            )
            write_host_ssh_state(state_dir, state)
            notes.append(f"Generated the deploy keypair at {key_path} (0600) and installed its public half.")
            if backend.key_login_selftest(key_path):
                state = _disable_password_login(backend, state_dir, state, clock, notes)
            else:
                notes.append(
                    "Loopback key verification FAILED: root password login stays enabled and the "
                    "drop-in was not written — the box cannot lock itself out on a bad key."
                )
            return {
                "outcome": "converged" if state.password_login_disabled_at else "installed",
                "fingerprint": state.fingerprint,
                "password_login_disabled": state.password_login_disabled_at is not None,
                "notes": notes,
            }
        # Keypair exists but the document does not (state dir was pruned):
        # rebuild the document from the public half that must be at hand.
        public_line = _public_from_private(backend, key_path)
        state = HostSshState(
            format_version=1,
            source="generated",
            fingerprint=public_key_fingerprint(public_line),
            public_key_line=public_line.strip(),
            installed_at=clock(),
            verified_at=None,
            password_login_disabled_at=None,
        )
        write_host_ssh_state(state_dir, state)
        notes.append("Rebuilt the host-ssh document from the existing deploy keypair.")

    # Convergence on a box that already has a document.
    changed_line = False
    content, changed_line = install_managed_line(backend.read_authorized_keys(), state.public_key_line)
    if changed_line:
        if dry_run:
            notes.append(f"dry-run: would re-anchor the managed line in {ROOT_AUTHORIZED_KEYS_PATH}.")
        else:
            backend.write_authorized_keys(content)
            notes.append(f"Re-anchored the managed line in {ROOT_AUTHORIZED_KEYS_PATH} (it had drifted).")

    expected_dropin = state.password_login_disabled_at is not None
    current_dropin = backend.read_dropin()
    if expected_dropin and current_dropin != SSHD_DROPIN_CONTENT:
        if dry_run:
            notes.append(f"dry-run: would rewrite {SSHD_DROPIN_PATH}.")
        else:
            backend.write_dropin(SSHD_DROPIN_CONTENT)
            if backend.sshd_config_valid():
                backend.reload_ssh()
                notes.append(f"Repaired the drop-in at {SSHD_DROPIN_PATH}.")
            else:
                backend.remove_dropin()
                notes.append(
                    f"sshd rejected the config with the drop-in present; removed {SSHD_DROPIN_PATH} "
                    "and LEFT PASSWORD LOGIN ENABLED (rollback beat reload)."
                )
                state = _mark_enabled(state_dir, state)
    elif not expected_dropin and current_dropin is not None and current_dropin != SSHD_DROPIN_CONTENT:
        notes.append(f"An unmanaged file already occupies {SSHD_DROPIN_PATH}; the lane leaves it alone.")

    if not dry_run and state.password_login_disabled_at is not None:
        # Migration seam: boxes that converged under the pre-measurement `99-`
        # sort name shed that file here. The path is namespaced by OUR name
        # (`<sort>-dokploy-wizard.conf`), so any file sitting on it is lane
        # lineage — including an older render of our own content, which is
        # exactly what the burn box measured.
        if backend.read_legacy_dropin() is not None:
            backend.remove_legacy_dropin()

    if not dry_run and key_path.exists():
        if backend.key_login_selftest(key_path):
            if state.verified_at is None:
                state = HostSshState(**{**state.__dict__, "verified_at": clock()})
                write_host_ssh_state(state_dir, state)
        elif expected_dropin:
            notes.append(
                "KEY LOGIN CURRENTLY FAILS while password login is disabled: the box is "
                "reachable from the VPS provider console; delete the drop-in to restore passwords."
            )
        else:
            notes.append("Loopback key verification still fails; password login remains enabled.")

    outcome = "noop" if not changed_line and not notes else "reapplied"
    if dry_run and notes:
        outcome = "dry_run"
    return {
        "outcome": outcome,
        "fingerprint": state.fingerprint,
        "password_login_disabled": state.password_login_disabled_at is not None,
        "notes": notes,
    }


def _disable_password_login(
    backend: SshLaneBackend,
    state_dir: Path,
    state: HostSshState,
    clock: Callable[[], str],
    notes: list[str],
) -> HostSshState:
    backend.write_dropin(SSHD_DROPIN_CONTENT)
    if not backend.sshd_config_valid():
        backend.remove_dropin()
        notes.append(
            f"sshd -t rejected the drop-in render; {SSHD_DROPIN_PATH} was removed and password "
            "login stays enabled — investigate sshd_config overrides before retrying."
        )
        return state
    backend.reload_ssh()
    stamp = clock()
    updated = HostSshState(
        **{**state.__dict__, "verified_at": stamp, "password_login_disabled_at": stamp}
    )
    write_host_ssh_state(state_dir, updated)
    notes.append(
        f"Root password login disabled ({SSHD_DROPIN_PATH}); the loopback key test passed. "
        "Copy the private key next to the env file the helper uses and it will authenticate by key."
    )
    return updated


def _mark_enabled(state_dir: Path, state: HostSshState) -> HostSshState:
    updated = HostSshState(**{**state.__dict__, "password_login_disabled_at": None})
    write_host_ssh_state(state_dir, updated)
    return updated


def rollback_password_login(
    *,
    state_dir: Path,
    backend: SshLaneBackend,
    clock: Callable[[], str] = _utc_now_iso,
) -> dict[str, Any]:
    """Restore password login (helper calls this when WAN key verify fails)."""

    state = load_host_ssh_state(state_dir)
    removed = backend.read_dropin() is not None
    legacy_mine = backend.read_legacy_dropin() is not None
    if removed or legacy_mine:
        backend.remove_dropin()
        if legacy_mine:
            backend.remove_legacy_dropin()
        backend.reload_ssh()
    if state is not None and state.password_login_disabled_at is not None:
        state = HostSshState(**{**state.__dict__, "password_login_disabled_at": None})
        write_host_ssh_state(state_dir, state)
    return {
        "outcome": "rolled-back" if (removed or legacy_mine) else "already-enabled",
        "notes": ["Password authentication for root is enabled again (drop-in removed, ssh reloaded)."]
        if removed
        else ["No drop-in was present; password login was already enabled."],
    }


def preserve_host_ssh_key_on_teardown(state_dir: Path) -> Path | None:
    """Uninstall safety net: copy the deploy key out before the state dir dies.

    Returns the destination directory, or None when there was nothing to park.
    """

    key_dir = state_dir / STATE_SSH_DIRNAME
    if not key_dir.is_dir():
        return None
    dest = state_dir.parent / TEARDOWN_KEY_DEST_DIRNAME
    dest.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for name in (STATE_SSH_KEY_NAME, f"{STATE_SSH_KEY_NAME}.pub"):
        src = key_dir / name
        if src.is_file():
            dst = dest / name
            dst.write_bytes(src.read_bytes())
            dst.chmod(0o600 if name == STATE_SSH_KEY_NAME else 0o644)
            copied.append(name)
    return dest if copied else None


def _public_from_private(backend: SshLaneBackend, private_key_path: Path) -> str:
    probe = getattr(backend, "public_from_private", None)
    if probe is None:
        raise HostSshError("backend cannot recover the public half from the deploy key")
    return str(probe(private_key_path))


def host_ssh_inspection_section(state_dir: Path, backend: SshLaneBackend | None = None) -> dict[str, Any]:
    """inspect-state block: document posture plus the two live truths."""

    state = load_host_ssh_state(state_dir)
    section: dict[str, Any] = {"deploy_key_present": (state_dir / STATE_SSH_DIRNAME / STATE_SSH_KEY_NAME).exists()}
    if state is None:
        section["lane"] = "never-converged"
        return section
    section.update(
        {
            "fingerprint": state.fingerprint,
            "installed_at": state.installed_at,
            "verified_at": state.verified_at,
            "password_login_disabled_at": state.password_login_disabled_at,
        }
    )
    if backend is not None:
        section["dropin_present"] = backend.read_dropin() == SSHD_DROPIN_CONTENT
        authorized = backend.read_authorized_keys() or ""
        section["authorized_key_line_present"] = any(
            is_managed_authorized_key_line(line) for line in authorized.splitlines()
        )
    return section
