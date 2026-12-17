"""The vendored cf-pin dependency: location, manifest, and drift check (ADR 0038).

cf-pin is not a pip package upstream (it is a stdlib-only script in a skill
repo), so the dependency is vendored under ``vendor/cf-pin`` with the sha256
of every file recorded in ``PIN.json`` — the same checksum-pin doctrine the
Contabo lane applies to the ``cntb`` tarball, applied to tracked bytes
instead of a download. A drifted tree is a hard refusal: the tested script
must be the executed script.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import sys
from pathlib import Path

VENDOR_ROOT = Path(__file__).resolve().parents[3] / "vendor" / "cf-pin"
PIN_FILE = VENDOR_ROOT / "PIN.json"
SCRIPT = VENDOR_ROOT / "cf-pin"

# Escape hatch for operators who maintain their own cf-pin checkout; an
# absolute path to the executable script or CLI (same shape as
# DOKPLOY_WIZARD_TRANSPORT's "explicit wins" rule).
CFPIN_OVERRIDE_ENV = "DOKPLOY_WIZARD_CFPIN"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_pin_manifest(pin_file: Path | None = None) -> dict[str, object]:
    """Parse ``PIN.json``; raises ``ValueError`` when unreadable or malformed."""
    path = pin_file if pin_file is not None else PIN_FILE
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ValueError(f"missing vendored pin manifest: {path}") from error
    except json.JSONDecodeError as error:
        raise ValueError(f"vendored pin manifest is not valid JSON: {path}") from error
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise ValueError(f"vendored pin manifest malformed: {path}")
    return manifest


def verify_vendor_manifest(root: Path | None = None) -> list[str]:
    """Return a problem per drifted/missing vendored file; empty means in-pin."""
    base = root if root is not None else VENDOR_ROOT
    try:
        manifest = load_pin_manifest(base / "PIN.json")
    except ValueError as error:
        return [str(error)]
    problems: list[str] = []
    files_obj = manifest.get("files")
    assert isinstance(files_obj, dict)
    files = files_obj
    for name, entry in sorted(files.items()):
        target = base / name
        if not isinstance(entry, dict) or "sha256" not in entry:
            problems.append(f"PIN.json entry malformed: {name}")
            continue
        if not target.exists():
            problems.append(f"vendored file missing: {target}")
            continue
        digest = _sha256(target)
        if digest != entry["sha256"]:
            problems.append(
                f"vendored file off-pin: {name} "
                f"(sha256 {digest}, expected {entry['sha256']})"
            )
    return problems


def script_path() -> Path:
    """The executable that IS the dependency (vendored copy unless overridden)."""
    override = (os.environ.get(CFPIN_OVERRIDE_ENV) or "").strip()
    if override:
        path = Path(override).expanduser()
        if not path.exists():
            raise FileNotFoundError(f"{CFPIN_OVERRIDE_ENV} points nowhere: {path}")
        return path.resolve()
    if not SCRIPT.exists():
        raise FileNotFoundError(f"vendored cf-pin missing: {SCRIPT}")
    return SCRIPT


def cfpin_command(args: list[str]) -> list[str]:
    """Full argv for a cf-pin call. The vendored script is stdlib-only, so
    running it through the interpreter we are already in is the portable lane
    (no reliance on the shebang, PATH, or the exec bit)."""
    script = script_path()
    if script.suffix == ".py" or script.name == "cf-pin":
        return [sys.executable, str(script), *args]
    return [str(script), *args]


def tooling_notes() -> list[str]:
    """Operator-machine availability notes — informational, never refusals.

    cf-pin's own ``ensure_tools`` fills what it can (it downloads
    ``cloudflared``, and installs ``cf`` via global npm when the machine
    allows it); this lane just says so before the tunnel attempt instead of
    mid-stack-trace.
    """
    notes: list[str] = []
    if shutil.which("cf") is None:
        notes.append(
            "the `cf` CLI is not on PATH — cf-pin installs it with "
            "`npm install --global cf` (needs write access to the npm global "
            "dir) or run vendor/cf-pin/install.sh once"
        )
    if shutil.which("cloudflared") is None and not (
        Path.home() / ".local" / "bin" / "cloudflared"
    ).exists():
        notes.append(
            "cloudflared not found; cf-pin will download the latest release "
            "into ~/.local/bin on first use"
        )
    return notes


def preflight() -> list[str]:
    """Manifest drift (refusals) + tooling availability (notes), together."""
    return verify_vendor_manifest() + tooling_notes()


def shlex_join(cmd: list[str]) -> str:
    """For receipts that quote the command."""
    return shlex.join(cmd)
