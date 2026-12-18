# ADR 0040: the portable bundle — pack allowlist, AES round-trips, and the
# import lane's zip-slip / format refusals.

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from dokploy_wizard.core import bundle

STATE_FILES = {
    ".dokploy-wizard-state/install.env": "DOKPLOY_API_KEY=dw-generated\n",
    ".dokploy-wizard-state/image-pins.json": '{"pins": {}}',
    ".dokploy-wizard-state/ledger.json": '{"owned": []}',
}


@pytest.fixture()
def stack_home(tmp_path: Path) -> Path:
    """A fake operator neighbourhood: configs, keys, state, and noise."""
    home = tmp_path / "repo"
    home.mkdir()
    (home / ".install.env").write_text("ROOT_DOMAIN=main.example\n", encoding="utf-8")
    (home / ".install-previous.env").write_text("ROOT_DOMAIN=old.example\n", encoding="utf-8")
    (home / ".install.ssh_ed25519").write_text("PRIVATE KEY MATERIAL\n", encoding="utf-8")
    (home / ".install.ssh_ed25519.pub").write_text("ssh-ed25519 AAAA pub\n", encoding="utf-8")
    (home / "README.md").write_text("not a config\n", encoding="utf-8")
    for name, body in STATE_FILES.items():
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return home


def _manifest(blob: bytes) -> dict[str, Any]:
    with zipfile.ZipFile(io.BytesIO(blob)) as zip_file:
        loaded = json.loads(zip_file.read(bundle.MANIFEST_NAME))
    assert isinstance(loaded, dict)
    return loaded


def test_pack_carries_configs_keys_and_state(stack_home: Path) -> None:
    blob = bundle.pack(stack_home / ".install.env", include_state=True)
    names = set(_manifest(blob)["files"])
    assert names == {
        ".install.env",
        ".install-previous.env",
        ".install.ssh_ed25519",
        ".install.ssh_ed25519.pub",
        ".dokploy-wizard-state/install.env",
        ".dokploy-wizard-state/image-pins.json",
        ".dokploy-wizard-state/ledger.json",
    }


def test_pack_can_leave_state_behind(stack_home: Path) -> None:
    blob = bundle.pack(stack_home / ".install.env", include_state=False)
    names = _manifest(blob)["files"]
    assert not any(str(name).startswith(".dokploy-wizard-state") for name in names)
    assert ".install.env" in names


def test_pack_refuses_an_empty_neighbourhood(tmp_path: Path) -> None:
    with pytest.raises(bundle.BundleError, match="nothing to bundle"):
        bundle.pack(tmp_path / ".install.env", include_state=True)


def test_roundtrip_plain(stack_home: Path, tmp_path: Path) -> None:
    blob = bundle.pack(stack_home / ".install.env", include_state=True)
    dest = tmp_path / "fresh"
    result = bundle.unpack(blob, dest_dir=dest)
    prev = (dest / ".install-previous.env").read_text(encoding="utf-8")
    assert prev == "ROOT_DOMAIN=old.example\n"
    assert (dest / ".dokploy-wizard-state" / "image-pins.json").is_file()
    assert result.includes_state
    assert "unrecognised" not in result.receipt()
    # the hygiene rule: a written key stays 0600
    assert (dest / ".install.ssh_ed25519").stat().st_mode & 0o777 == 0o600


def test_roundtrip_encrypted_and_wrong_password_refuses(stack_home: Path, tmp_path: Path) -> None:
    blob = bundle.encrypt(bundle.pack(stack_home / ".install.env", include_state=True), "hunter2")
    dest = tmp_path / "fresh"
    with pytest.raises(bundle.BundleError, match="encrypted"):
        bundle.unpack(blob, dest_dir=dest)  # no password offered
    with pytest.raises(bundle.BundleError, match="password"):
        bundle.unpack(blob, dest_dir=dest, password="wrong-one")
    result = bundle.unpack(blob, dest_dir=dest, password="hunter2")
    assert result.written
    assert (dest / ".install.env").read_text(encoding="utf-8").startswith("ROOT_DOMAIN=main")


def test_import_refuses_traversal_and_absolute_paths(stack_home: Path, tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zip_file:
        zip_file.writestr(bundle.MANIFEST_NAME, json.dumps({"format": bundle.BUNDLE_FORMAT}))
        zip_file.writestr("../../etc/passwd", "root:x:0:0\n")
    with pytest.raises(bundle.BundleError, match="unsafe path"):
        bundle.unpack(buf.getvalue(), dest_dir=tmp_path / "out")

    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w") as zip_file:
        zip_file.writestr(bundle.MANIFEST_NAME, json.dumps({"format": bundle.BUNDLE_FORMAT}))
        zip_file.writestr("/etc/shadow", "x\n")
    # an absolute entry normalises to relative — but a dot-segment still dies
    with pytest.raises(bundle.BundleError, match="no \\.install"):
        bundle.unpack(buf2.getvalue(), dest_dir=tmp_path / "out2")


def test_import_checks_the_bundle_format(stack_home: Path, tmp_path: Path) -> None:
    blob = bundle.pack(stack_home / ".install.env", include_state=True)
    buf2 = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(blob)) as source, zipfile.ZipFile(buf2, "w") as out:
        for info in source.infolist():
            if info.filename == bundle.MANIFEST_NAME:
                out.writestr(info.filename, json.dumps({"format": "dokploy-wizard-bundle/99"}))
            else:
                out.writestr(info.filename, source.read(info.filename))
    with pytest.raises(bundle.BundleError, match="dokploy-wizard-bundle/99"):
        bundle.unpack(buf2.getvalue(), dest_dir=tmp_path / "out2")


def test_import_skips_extra_entries(stack_home: Path, tmp_path: Path) -> None:
    blob = bundle.pack(stack_home / ".install.env", include_state=False)
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(blob)) as source, zipfile.ZipFile(buf, "w") as out:
        for info in source.infolist():
            out.writestr(info.filename, source.read(info.filename))
        out.writestr("notes.txt", "curiosity")
    result = bundle.unpack(buf.getvalue(), dest_dir=tmp_path / "out")
    assert result.skipped == ["notes.txt"]
    assert "skipped" in result.receipt()
    assert not (tmp_path / "out" / "notes.txt").exists()


def test_bundle_filename_is_header_safe(stack_home: Path) -> None:
    name = bundle.bundle_filename(stack_home / ".install (copy).env", encrypted=True)
    assert name.startswith("wizard-bundle-install-copy-protected-")
    assert name.endswith(".zip")
    assert '"' not in name
