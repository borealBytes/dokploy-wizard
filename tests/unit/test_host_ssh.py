# mypy: ignore-errors
"""ADR 0030: the root-SSH lane converges fresh boxes to key-only login.

The fake backend IS the contract: the lane must never disable password login
before a loopback key verification passes, must re-anchor its managed
authorized_keys line, and must beat a rejected sshd config with a rollback.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dokploy_wizard.host_ssh import (
    HOST_SSH_STATE_FILE,
    SSHD_DROPIN_CONTENT,
    HostSshState,
    converge_host_ssh,
    host_ssh_inspection_section,
    install_managed_line,
    is_managed_authorized_key_line,
    load_host_ssh_state,
    preserve_host_ssh_key_on_teardown,
    public_key_fingerprint,
    rollback_password_login,
    write_host_ssh_state,
)

# Real ed25519 line; fingerprint vector verified against
# `ssh-keygen -l -E md5 -f k.pub` (ADR 0030 rails).
PUBLIC_LINE = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGUMjqW2nd9O7HPK6m2ZWP/yj6hAGoAvhMX6T8C89NzB"
)
EXPECTED_FP = "MD5:93:7b:c4:27:d0:9f:33:60:77:7b:dd:8c:6e:cb:69:bc"


class FakeSshBackend:
    def __init__(
        self,
        *,
        cage_disabled: bool = False,
        lane_disabled: bool = False,
        selftest_ok: bool = True,
        sshd_valid: bool = True,
        public_line: str = PUBLIC_LINE,
    ) -> None:
        self._cage_disabled = cage_disabled
        self._lane_disabled = lane_disabled
        self.selftest_ok = selftest_ok
        self.sshd_valid = sshd_valid
        self.public_line = public_line
        self.authorized: str | None = None
        self.dropin: str | None = None
        self.legacy_dropin: str | None = None
        self.reloads = 0
        self.generated = 0
        self.selftests = 0

    def cage_disabled(self) -> bool:
        return self._cage_disabled

    def ssh_lane_disabled(self) -> bool:
        return self._lane_disabled

    def read_authorized_keys(self):
        return self.authorized

    def write_authorized_keys(self, content: str) -> None:
        self.authorized = content

    def read_dropin(self):
        return self.dropin

    def write_dropin(self, content: str) -> None:
        self.dropin = content

    def remove_dropin(self) -> None:
        self.dropin = None

    def read_legacy_dropin(self):
        return self.legacy_dropin

    def remove_legacy_dropin(self) -> None:
        self.legacy_dropin = None

    def sshd_config_valid(self) -> bool:
        return self.sshd_valid

    def reload_ssh(self) -> None:
        self.reloads += 1

    def generate_deploy_key(self, private_key_path: Path) -> str:
        self.generated += 1
        private_key_path.parent.mkdir(parents=True, exist_ok=True)
        private_key_path.write_bytes(b"PRIVATE")
        private_key_path.with_name(private_key_path.name + ".pub").write_text(
            self.public_line + "\n", encoding="utf-8"
        )
        return self.public_line

    def public_from_private(self, private_key_path: Path) -> str:
        return self.public_line

    def key_login_selftest(self, private_key_path: Path) -> bool:
        self.selftests += 1
        return self.selftest_ok


def _clock() -> callable:
    counter = {"n": 0}

    def tick() -> str:
        counter["n"] += 1
        return f"2026-12-14T00:0{counter['n']}:00+00:00"

    return tick


def _converge(tmp_path: Path, backend: FakeSshBackend, **kwargs):
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    kwargs.setdefault("clock", _clock())
    return converge_host_ssh(state_dir=state_dir, backend=backend, **kwargs)


# -- pure renders -----------------------------------------------------------


def test_fingerprint_matches_ssh_keygen_md5_vector() -> None:
    assert public_key_fingerprint(PUBLIC_LINE) == EXPECTED_FP
    assert public_key_fingerprint(PUBLIC_LINE + " some comment") == EXPECTED_FP


def test_managed_line_detection() -> None:
    assert is_managed_authorized_key_line(PUBLIC_LINE + " dokploy-wizard")
    assert is_managed_authorized_key_line(PUBLIC_LINE + " dokploy-wizard@box")
    assert not is_managed_authorized_key_line(PUBLIC_LINE + " clay@laptop")
    assert not is_managed_authorized_key_line(PUBLIC_LINE)


def test_install_managed_line_keeps_foreign_lines_and_idempotence() -> None:
    content, changed = install_managed_line(
        "ssh-rsa AAAAforeign operator@laptop\n", PUBLIC_LINE
    )
    assert changed
    assert "operator@laptop" in content
    assert content.splitlines()[-1] == f"{PUBLIC_LINE} dokploy-wizard"
    again, changed_again = install_managed_line(content, PUBLIC_LINE)
    assert not changed_again
    assert again == content
    blank, changed_blank = install_managed_line(None, PUBLIC_LINE)
    assert changed_blank
    assert blank == f"{PUBLIC_LINE} dokploy-wizard\n"


# -- brakes and dry-run ------------------------------------------------------


@pytest.mark.parametrize(
    ("cage", "lane"),
    [(True, False), (False, True), (True, True)],
)
def test_brakes_report_disabled(tmp_path: Path, cage: bool, lane: bool) -> None:
    backend = FakeSshBackend(cage_disabled=cage, lane_disabled=lane)
    result = _converge(tmp_path, backend)
    assert result["outcome"] == "disabled"
    assert backend.generated == 0


def test_dry_run_first_pass_promises_without_writing(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    result = _converge(tmp_path, backend, dry_run=True)
    assert result["outcome"] == "dry_run"
    assert backend.generated == 0
    assert backend.authorized is None
    assert not (tmp_path / "state" / HOST_SSH_STATE_FILE).exists()


# -- fresh convergence -------------------------------------------------------


def test_fresh_pass_disables_password_login_and_records(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    backend.authorized = "ssh-rsa AAAAforeign operator@laptop\n"
    result = _converge(tmp_path, backend)
    assert result["outcome"] == "converged"
    assert result["password_login_disabled"] is True
    assert result["fingerprint"] == EXPECTED_FP
    assert backend.generated == 1
    assert backend.dropin == SSHD_DROPIN_CONTENT
    assert backend.reloads == 1
    assert "operator@laptop" in backend.authorized
    assert "dokploy-wizard" in backend.authorized
    state_dir = tmp_path / "state"
    key = state_dir / "ssh" / "id_ed25519"
    assert key.is_file()
    doc = json.loads((state_dir / HOST_SSH_STATE_FILE).read_text())
    assert doc["fingerprint"] == EXPECTED_FP
    assert doc["public_key_line"] == PUBLIC_LINE
    assert doc["verified_at"] == doc["password_login_disabled_at"]
    mode = (state_dir / HOST_SSH_STATE_FILE).stat().st_mode & 0o777
    assert mode == 0o600


def test_fresh_pass_keeps_password_when_selftest_fails(tmp_path: Path) -> None:
    backend = FakeSshBackend(selftest_ok=False)
    result = _converge(tmp_path, backend)
    assert result["outcome"] == "installed"
    assert result["password_login_disabled"] is False
    assert backend.dropin is None
    assert backend.reloads == 0
    assert any("Loopback key verification FAILED" in note for note in result["notes"])
    doc = load_host_ssh_state(tmp_path / "state")
    assert doc is not None and doc.password_login_disabled_at is None


def test_fresh_pass_rolls_back_when_sshd_rejects_render(tmp_path: Path) -> None:
    backend = FakeSshBackend(sshd_valid=False)
    result = _converge(tmp_path, backend)
    assert result["outcome"] == "installed"
    assert backend.dropin is None
    assert backend.reloads == 0
    assert any("sshd -t rejected" in note for note in result["notes"])


# -- convergence on a documented box ------------------------------------------


def _converged(tmp_path: Path, backend: FakeSshBackend) -> dict:
    result = _converge(tmp_path, backend)
    assert result["outcome"] == "converged"
    return result


def test_second_pass_is_noop(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    before = backend.authorized
    result = _converge(tmp_path, backend)
    assert result["outcome"] == "noop"
    assert result["notes"] == []
    assert backend.authorized == before
    assert backend.generated == 1


def test_drifted_authorized_line_is_reanchored(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    backend.authorized = "ssh-rsa AAAAforeign operator@laptop\n"
    result = _converge(tmp_path, backend)
    assert result["outcome"] == "reapplied"
    assert "dokploy-wizard" in backend.authorized
    assert any("Re-anchored" in note for note in result["notes"])


def test_stale_dropin_is_repaired_and_reloaded(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    backend.dropin = "# someone edited me\n"
    reloads_before = backend.reloads
    result = _converge(tmp_path, backend)
    assert backend.dropin == SSHD_DROPIN_CONTENT
    assert backend.reloads == reloads_before + 1
    assert any("Repaired the drop-in" in note for note in result["notes"])


def test_rejected_sshd_config_beats_the_reload(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    backend.dropin = None  # human deleted it
    backend.sshd_valid = False
    result = _converge(tmp_path, backend)
    assert backend.dropin is None
    assert result["password_login_disabled"] is False
    doc = load_host_ssh_state(tmp_path / "state")
    assert doc is not None and doc.password_login_disabled_at is None
    assert any("rollback beat reload" in note for note in result["notes"])


def test_foreign_dropin_content_is_left_alone(tmp_path: Path) -> None:
    backend = FakeSshBackend(selftest_ok=False)
    _converge(tmp_path, backend)  # doc exists, password login still on
    backend.dropin = "PermitRootLogin no\n"
    result = _converge(tmp_path, backend)
    assert backend.dropin == "PermitRootLogin no\n"
    assert any("unmanaged" in note for note in result["notes"])


def test_key_failure_after_disable_points_at_the_console(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    backend.selftest_ok = False
    result = _converge(tmp_path, backend)
    assert result["password_login_disabled"] is True
    assert any("VPS provider console" in note for note in result["notes"])


def test_document_rebuilt_from_existing_keypair(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    (tmp_path / "state" / HOST_SSH_STATE_FILE).unlink()  # state dir pruned
    backend.authorized = None
    result = _converge(tmp_path, backend)
    assert any("Rebuilt the host-ssh document" in note for note in result["notes"])
    doc = load_host_ssh_state(tmp_path / "state")
    assert doc is not None and doc.fingerprint == EXPECTED_FP
    assert "dokploy-wizard" in backend.authorized


def test_dry_run_on_drifted_box_reports_without_writing(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    backend.authorized = None
    backend.dropin = "stale\n"
    result = _converge(tmp_path, backend, dry_run=True)
    assert result["outcome"] == "dry_run"
    assert backend.authorized is None
    assert backend.dropin == "stale\n"


# -- rollback, preserve, inspection, loader -----------------------------------


def test_rollback_restores_password_login_and_doc(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    result = rollback_password_login(state_dir=tmp_path / "state", backend=backend, clock=_clock())
    assert result["outcome"] == "rolled-back"
    assert backend.dropin is None
    doc = load_host_ssh_state(tmp_path / "state")
    assert doc is not None and doc.password_login_disabled_at is None


def test_rollback_without_dropin_reports_already_enabled(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    result = rollback_password_login(state_dir=tmp_path / "state", backend=backend, clock=_clock())
    assert result["outcome"] == "already-enabled"
    assert backend.reloads == 0


def test_preserve_parks_key_before_teardown(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    dest = preserve_host_ssh_key_on_teardown(tmp_path / "state")
    assert dest == tmp_path / "host-ssh"
    parked = dest / "id_ed25519"
    assert parked.is_file()
    assert (dest / "id_ed25519.pub").is_file()
    assert parked.stat().st_mode & 0o777 == 0o600


def test_preserve_without_key_dir_is_none(tmp_path: Path) -> None:
    assert preserve_host_ssh_key_on_teardown(tmp_path / "state") is None


def test_inspection_section_never_converged(tmp_path: Path) -> None:
    section = host_ssh_inspection_section(tmp_path / "state")
    assert section == {"deploy_key_present": False, "lane": "never-converged"}


def test_inspection_section_reports_live_truths(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    section = host_ssh_inspection_section(tmp_path / "state", backend)
    assert section["deploy_key_present"] is True
    assert section["fingerprint"] == EXPECTED_FP
    assert section["dropin_present"] is True
    assert section["authorized_key_line_present"] is True


def test_loader_tolerates_junk(tmp_path: Path) -> None:
    path = tmp_path / HOST_SSH_STATE_FILE
    path.write_text("{ not json", encoding="utf-8")
    assert load_host_ssh_state(tmp_path) is None
    path.write_text('{"format_version": 1}', encoding="utf-8")
    assert load_host_ssh_state(tmp_path) is None


def test_write_then_load_roundtrips(tmp_path: Path) -> None:
    state = HostSshState(
        format_version=1,
        source="generated",
        fingerprint=EXPECTED_FP,
        public_key_line=PUBLIC_LINE,
        installed_at="T0",
        verified_at="T1",
        password_login_disabled_at="T1",
    )
    write_host_ssh_state(tmp_path, state)
    loaded = load_host_ssh_state(tmp_path)
    assert loaded == state


def test_legacy_99_dropin_of_our_content_is_migrated_away(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    backend.legacy_dropin = SSHD_DROPIN_CONTENT  # a pre-measurement box
    result = _converge(tmp_path, backend)
    assert backend.legacy_dropin is None
    assert backend.dropin == SSHD_DROPIN_CONTENT
    assert result["outcome"] == "noop"


def test_older_render_at_the_legacy_path_is_migrated(tmp_path: Path) -> None:
    """The burn-box case: 99- carries the pre-rename comment block."""

    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    backend.legacy_dropin = SSHD_DROPIN_CONTENT.replace(
        "# Sorts as 01- on purpose: sshd first-matches, and the provider image\n"
        "# carries a 50-cloud-init.conf that would otherwise win.\n",
        "",
    )
    _converge(tmp_path, backend)
    assert backend.legacy_dropin is None


def test_rollback_removes_our_legacy_dropin_too(tmp_path: Path) -> None:
    backend = FakeSshBackend()
    _converged(tmp_path, backend)
    backend.dropin = None  # only the legacy file still disables passwords
    backend.legacy_dropin = SSHD_DROPIN_CONTENT
    reloads_before = backend.reloads
    result = rollback_password_login(state_dir=tmp_path / "state", backend=backend, clock=_clock())
    assert result["outcome"] == "rolled-back"
    assert backend.legacy_dropin is None
    assert backend.reloads == reloads_before + 1
