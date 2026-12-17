# ADR 0034 + 0037 follow-up: the operator-side Contabo claim lane — the
# plain-API half that verifies the panel-minted credential set and pins
# CONTABO_INSTANCE_ID by resolving VPS_HOST against the account inventory.

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dokploy_wizard.snapshots import claim as claim_module
from dokploy_wizard.snapshots import contabo as contabo_module
from dokploy_wizard.snapshots.claim import (
    ContaboClaimError,
    ensure_operator_cntb,
    run_contabo_claim,
)

PASSWORD = "dw-contabo-password"

INSTANCES = [
    {
        "instanceId": 203712111,
        "name": "vmi-owf",
        "region": "EU",
        "regionName": "Germany",
        "ipConfig": {"v4": {"ip": "203.0.113.7"}},
        "additionalIps": [{"ip": "203.0.113.9"}],
    },
    {
        "instanceId": 200000001,
        "name": "vmi-old",
        "regionCode": "EU",
        "ipConfig": {"v4": {"ip": "198.51.100.4"}},
    },
]


def _values(**extra: str) -> dict[str, str]:
    base = {
        "CONTABO_API_CLIENT_ID": "dw-client",
        "CONTABO_API_CLIENT_SECRET": "dw-secret",
        "CONTABO_API_USERNAME": "dw-user",
        "CONTABO_API_PASSWORD": PASSWORD,
        "VPS_HOST": "203.0.113.7",
    }
    base.update(extra)
    return base


class FakeCntb:
    """Records argv; answers version + `get instances` from canned data."""

    def __init__(
        self,
        *,
        instances: object = None,
        version: str = "cntb version v1.7",
        instances_rc: int = 0,
        instances_stderr: str = "",
    ) -> None:
        self.calls: list[list[str]] = []
        self.instances_stdout = (
            json.dumps(INSTANCES if instances is None else instances)
            if not isinstance(instances, str)
            else instances
        )
        self.version = version
        self.instances_rc = instances_rc
        self.instances_stderr = instances_stderr
        self.seen_env: list[dict[str, str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        env = kwargs.get("env") or {}
        if isinstance(env, dict):
            self.seen_env.append(env)
        if argv[-1] == "version":
            return subprocess.CompletedProcess(argv, 0, stdout=self.version, stderr="")
        if argv[1:2] == ["-o"]:
            return subprocess.CompletedProcess(
                argv,
                self.instances_rc,
                stdout=self.instances_stdout if self.instances_rc == 0 else "",
                stderr=self.instances_stderr,
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


def test_claim_resolves_the_instance_carrying_vps_host() -> None:
    fake = FakeCntb()
    receipt = run_contabo_claim(env_values=_values(), binary="cntb", runner=fake)
    assert receipt.instance_id == "203712111"
    assert receipt.name == "vmi-owf"
    assert receipt.region == "Germany"
    assert receipt.primary_ip == "203.0.113.7"
    assert receipt.pinned_preexisting is False
    # The probe IS the auth check: exactly one cntb call, pinned output form.
    assert fake.calls == [["cntb", "-o", "json", "get", "instances"]]
    # And the credentials rode the env, not argv (no secret in the command).
    assert fake.seen_env[0]["CNTB_OAUTH2-PASSWORD"] == PASSWORD


def test_claim_matches_the_measured_top_level_ipv4_field() -> None:
    # cntb v1.7 (reference account, live): the primary address rides BOTH
    # top-level `ipv4` and `ipConfig.v4.ip`; a row carrying only the former
    # must still match (measured keys: region/regionName/ipv4/dataCenter).
    rows = [{"instanceId": 7, "name": "c", "ipv4": "203.0.113.7", "regionName": "Germany"}]
    receipt = run_contabo_claim(
        env_values=_values(), binary="cntb", runner=FakeCntb(instances=rows)
    )
    assert receipt.instance_id == "7"
    assert receipt.primary_ip == "203.0.113.7"
    assert receipt.region == "Germany"


def test_claim_matches_an_additional_ip() -> None:
    receipt = run_contabo_claim(
        env_values=_values(VPS_HOST="203.0.113.9"), binary="cntb", runner=FakeCntb()
    )
    assert receipt.instance_id == "203712111"


def test_claim_verifies_an_existing_pin() -> None:
    # The pin wins over the IP match (a box may legitimately NAT off another
    # row's address); the receipt reports the pinned row's real shape.
    receipt = run_contabo_claim(
        env_values=_values(CONTABO_INSTANCE_ID="200000001"), binary="cntb", runner=FakeCntb()
    )
    assert receipt.instance_id == "200000001"
    assert receipt.pinned_preexisting is True
    assert receipt.verified_pin is True
    assert receipt.region == "EU"  # regionCode fallback when regionLocation is absent


def test_claim_keeps_an_unverifiable_pin_with_a_note() -> None:
    receipt = run_contabo_claim(
        env_values=_values(CONTABO_INSTANCE_ID="999"), binary="cntb", runner=FakeCntb()
    )
    assert receipt.instance_id == "999"
    assert receipt.pinned_preexisting is True
    assert receipt.verified_pin is False
    assert [note for note in receipt.notes if "not in the account inventory" in note]
    # The refusal lines never carry a secret.
    assert all(PASSWORD not in line for line in receipt.redacted_lines())


def test_claim_names_missing_credentials() -> None:
    values = _values()
    del values["CONTABO_API_PASSWORD"]
    with pytest.raises(ContaboClaimError, match="CONTABO_API_PASSWORD") as excinfo:
        run_contabo_claim(env_values=values, binary="cntb", runner=FakeCntb())
    assert "my.contabo.com" in str(excinfo.value)


def test_claim_requires_the_ip_selector() -> None:
    values = _values()
    del values["VPS_HOST"]
    with pytest.raises(ContaboClaimError, match="VPS_HOST is unset"):
        run_contabo_claim(env_values=values, binary="cntb", runner=FakeCntb())


def test_claim_ambiguity_lists_the_inventory_not_secrets() -> None:
    dupes = [
        {"instanceId": 1, "name": "a", "ipConfig": {"v4": {"ip": "203.0.113.7"}}},
        {"instanceId": 2, "name": "b", "ipConfig": {"v4": {"ip": "203.0.113.7"}}},
    ]
    with pytest.raises(ContaboClaimError, match="several Contabo instances") as excinfo:
        run_contabo_claim(env_values=_values(), binary="cntb", runner=FakeCntb(instances=dupes))
    assert "1 (a, 203.0.113.7), 2 (b, 203.0.113.7)" in str(excinfo.value)
    assert PASSWORD not in str(excinfo.value)


def test_claim_probe_failure_is_scrubbed() -> None:
    fake = FakeCntb(instances_rc=1, instances_stderr=f"invalid password {PASSWORD}")
    with pytest.raises(ContaboClaimError, match="credential probe failed") as excinfo:
        run_contabo_claim(env_values=_values(), binary="cntb", runner=fake)
    assert PASSWORD not in str(excinfo.value)
    assert "<redacted>" in str(excinfo.value)


def test_claim_tolerates_a_garbage_payload() -> None:
    with pytest.raises(ContaboClaimError, match="no Contabo instance carries"):
        run_contabo_claim(
            env_values=_values(), binary="cntb", runner=FakeCntb(instances="not json")
        )


# -- operator-side binary resolution ------------------------------------------------


class FakeInstaller(FakeCntb):
    """FakeCntb plus a curl/tar/install that really moves bytes on disk."""

    def __init__(self, *, tarball: bytes, version: str = "cntb version v1.7") -> None:
        super().__init__(version=version)
        self.tarball = tarball

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if argv[0] == "curl":
            Path(argv[argv.index("--output") + 1]).write_bytes(self.tarball)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[0] == "tar":
            (Path(argv[argv.index("-C") + 1]) / "cntb").write_bytes(self.tarball)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[0] == "install":
            source, target = argv[3], argv[4]
            Path(target).write_bytes(Path(source).read_bytes())
            Path(target).chmod(0o755)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return super().__call__(argv, **kwargs)


def test_ensure_reuses_an_on_pin_system_binary(tmp_path: Path, monkeypatch: Any) -> None:
    system = tmp_path / "usr-local-bin-cntb"
    system.write_text("#!/bin/sh\n")
    monkeypatch.setattr(claim_module, "CNTB_PATH", str(system))
    fake = FakeCntb()
    path, receipt = ensure_operator_cntb(runner=fake, home=tmp_path / "home")
    assert path == str(system)
    assert "reusing pinned cntb" in receipt
    # Reuse means NO download: only the version probe ran.
    assert [call[0] for call in fake.calls] == [str(system)]


def test_ensure_installs_user_owned_off_the_pin_system_copy(
    tmp_path: Path, monkeypatch: Any
) -> None:
    system = tmp_path / "usr-local-bin-cntb"
    system.write_text("#!/bin/sh\n")
    monkeypatch.setattr(claim_module, "CNTB_PATH", str(system))
    tarball = b"fake-cntb-bytes"
    monkeypatch.setattr(
        contabo_module, "CNTB_SHA256_LINUX_AMD64", hashlib.sha256(tarball).hexdigest()
    )
    fake = FakeInstaller(tarball=tarball, version="cntb version v1.5")
    home = tmp_path / "home"
    path, receipt = ensure_operator_cntb(runner=fake, home=home)
    assert path == str(home / ".local" / "bin" / "cntb")
    assert Path(path).read_bytes() == tarball  # install really landed
    assert "not the pinned" in receipt  # the stale system copy is named, not touched
    # The install target is the LAST argument of the install call — never /usr/local/bin.
    install = next(call for call in fake.calls if call[0] == "install")
    assert install[-1] == path
    assert install[-1] != str(system)


def test_ensure_reuses_an_on_pin_user_copy(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(claim_module, "CNTB_PATH", str(tmp_path / "absent"))
    user = tmp_path / "home" / ".local" / "bin" / "cntb"
    user.parent.mkdir(parents=True)
    user.write_text("#!/bin/sh\n")
    fake = FakeCntb()
    path, _receipt = ensure_operator_cntb(runner=fake, home=tmp_path / "home")
    assert path == str(user)
    assert not [call for call in fake.calls if call[0] == "curl"]


# -- CLI wiring ----------------------------------------------------------------


def test_contabo_claim_verb_writes_the_pin(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    from dokploy_wizard import cli

    env = tmp_path / ".install.env"
    env.write_text(
        "CONTABO_API_CLIENT_ID=dw-client\nCONTABO_API_CLIENT_SECRET=dw-secret\n"
        "CONTABO_API_USERNAME=dw-user\nCONTABO_API_PASSWORD=dw-contabo-password\n"
        "VPS_HOST=203.0.113.9\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(claim_module, "CNTB_PATH", str(tmp_path / "absent"))
    user = tmp_path / "home" / ".local" / "bin" / "cntb"
    user.parent.mkdir(parents=True)
    user.write_text("#!/bin/sh\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(subprocess, "run", FakeCntb())

    code = cli.main(["contabo-claim", "--env-file", str(env)])
    assert code == 0
    out = capsys.readouterr().out
    assert "203712111" in out
    assert PASSWORD not in out
    body = env.read_text(encoding="utf-8")
    assert "CONTABO_INSTANCE_ID=203712111" in body
    assert env.stat().st_mode & 0o777 == 0o600


def test_contabo_claim_check_writes_nothing(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    from dokploy_wizard import cli

    env = tmp_path / ".install.env"
    original = (
        "CONTABO_API_CLIENT_ID=dw-client\nCONTABO_API_CLIENT_SECRET=dw-secret\n"
        "CONTABO_API_USERNAME=dw-user\nCONTABO_API_PASSWORD=dw-contabo-password\n"
        "VPS_HOST=203.0.113.7\n"
    )
    env.write_text(original, encoding="utf-8")
    monkeypatch.setattr(claim_module, "CNTB_PATH", str(tmp_path / "absent"))
    user = tmp_path / "home" / ".local" / "bin" / "cntb"
    user.parent.mkdir(parents=True)
    user.write_text("#!/bin/sh\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(subprocess, "run", FakeCntb())

    code = cli.main(["contabo-claim", "--env-file", str(env), "--check"])
    assert code == 0
    assert "check only" in capsys.readouterr().out
    assert env.read_text(encoding="utf-8") == original
