"""The portable operator bundle (ADR 0040): configs, keys, and state in one zip.

A Codespace is disposable; the bundle is the artifact that survives it. One
zip carries every ``.install*.env`` config beside the current env file, the
deploy keys they minted (``.install*.ssh_ed25519*`` siblings), and — by
default — the wizard state directory. Optionally it is a real
password-protected zip (AES-256 via pyzipper, readable by 7-Zip/Keka/the
wizard itself; note Windows Explorer speaks only legacy ZipCrypto, so a
cipher-capable unzipper opens the encrypted lane).

The allowlist is deliberately narrow: nothing outside the env-file
neighbourhood and the state dir is ever read or written, imports refuse
absolute paths and traversal (zip-slip) loudly, and every written file is
0600 — the same hygiene the env file itself carries. ``manifest.json`` names
the format so a future wizard can refuse or migrate an old bundle.
"""

from __future__ import annotations

import fnmatch
import io
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pyzipper  # type: ignore[import-untyped]  # no py.typed marker upstream

BUNDLE_FORMAT = "dokploy-wizard-bundle/1"
MANIFEST_NAME = "manifest.json"

# the zip is built in-memory and POSTed whole; a state dir that outgrows this
# is a state dir with something unexpected in it
MAX_BUNDLE_BYTES = 64_000_000

# name shapes the import lane will write; anything else in the zip is skipped
_ENV_SHAPE = re.compile(r"^\.install.*\.env$|^install-.*\.env$")
_KEY_SHAPE = re.compile(r"^\S+\.ssh_ed25519(\.pub)?$")
_STATE_ROOT = ".dokploy-wizard-state"


class BundleError(RuntimeError):
    """A named refusal: unreadable, wrong password, or hostile archive."""


@dataclass
class UnpackResult:
    """What an import actually did (receipts for the log lane, never secrets)."""

    written: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    includes_state: bool = False

    def receipt(self) -> str:
        state = " + state" if self.includes_state else ""
        skipped = f" ({len(self.skipped)} unrecognised entries skipped)" if self.skipped else ""
        return f"imported {len(self.written)} file(s){state}{skipped}"


def collect_members(
    env_path: Path, *, include_state: bool, state_dir: Path | None = None
) -> list[Path]:
    """Every file the bundle may carry, from the env file's neighbourhood.

    Mirrors ``profile_candidates``: the configs are exactly the files the
    wizard itself would have written, matched by name shape, never a secret
    scan of the whole disk.
    """
    root = env_path.parent
    members: list[Path] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_file():
            continue
        name = entry.name
        if _ENV_SHAPE.match(name) or _KEY_SHAPE.match(name):
            members.append(entry)
    if include_state:
        state = state_dir if state_dir is not None else root / _STATE_ROOT
        if state.is_dir():
            for path in sorted(state.rglob("*")):
                if path.is_file():
                    members.append(path)
    return members


def _arcname(member: Path, env_root: Path, state_root: Path) -> str:
    """Repository-relative name; state rides under its own top-level dir."""
    try:
        return member.relative_to(env_root).as_posix()
    except ValueError:
        pass
    try:
        return (Path(_STATE_ROOT) / member.relative_to(state_root)).as_posix()
    except ValueError as error:  # pragma: no cover - collect_members keeps this honest
        raise BundleError(f"{member} is outside the bundle allowlist") from error


def pack(env_path: Path, *, include_state: bool = True, state_dir: Path | None = None) -> bytes:
    """Build the bundle zip (unencrypted; encrypt on write, not here)."""
    members = collect_members(env_path, include_state=include_state, state_dir=state_dir)
    if not members:
        raise BundleError("nothing to bundle: no .install*.env beside the current config")
    root = env_path.parent
    state = state_dir if state_dir is not None else root / _STATE_ROOT
    manifest = {
        "format": BUNDLE_FORMAT,
        "created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "includes_state": include_state,
        "files": sorted(_arcname(m, root, state) for m in members),
    }
    buf = io.BytesIO()
    with pyzipper.AESZipFile(buf, "w", compression=pyzipper.ZIP_DEFLATED) as zip_file:
        zip_file.writestr(MANIFEST_NAME, json.dumps(manifest, indent=2) + "\n")
        for member in members:
            arcname = _arcname(member, root, state)
            try:
                data = member.read_bytes()
            except OSError as error:
                raise BundleError(f"cannot read {arcname}: {error}") from error
            zip_file.writestr(arcname, data)
    blob = buf.getvalue()
    if len(blob) > MAX_BUNDLE_BYTES:
        raise BundleError(f"bundle is {len(blob)} bytes — over the {MAX_BUNDLE_BYTES} cap")
    return blob


def encrypt(blob: bytes, password: str) -> bytes:
    """Re-pack a plain bundle as an AES-256 password-protected zip."""
    try:
        source = pyzipper.AESZipFile(io.BytesIO(blob))
    except pyzipper.BadZipFile as error:
        raise BundleError("the bundle is not a readable zip") from error
    buf = io.BytesIO()
    with (
        source,
        pyzipper.AESZipFile(
            buf, "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES
        ) as out,
    ):
        out.setpassword(password.encode("utf-8"))
        for info in source.infolist():
            out.writestr(info.filename, source.read(info.filename))
    return buf.getvalue()


def _safe_arcname(name: str) -> str | None:
    """Normalise a zip entry name; refuse traversal and absolute paths."""
    cleaned = name.replace("\\", "/").lstrip("/")
    if not cleaned or cleaned != os.path.normpath(cleaned) or ".." in Path(cleaned).parts:
        return None
    return cleaned


def _importable(arcname: str) -> bool:
    if arcname == MANIFEST_NAME:
        return False
    top, _, rest = arcname.partition("/")
    if top == _STATE_ROOT:
        return bool(rest)
    # single-segment files: only the config/key shapes are importable
    return rest == "" and (_ENV_SHAPE.match(top) is not None or _KEY_SHAPE.match(top) is not None)


def _write_member(dest: Path, data: bytes) -> None:
    """Atomic 0600 write — the hygiene every key file already carries."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".bundle-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def unpack(
    blob: bytes, *, dest_dir: Path, password: str = "", state_dir: Path | None = None
) -> UnpackResult:
    """Write an imported bundle beside ``env_path``-shaped roots; validate first.

    ``dest_dir`` is the env-file neighbourhood; state lands under
    ``state_dir`` (default ``dest_dir/.dokploy-wizard-state``). Existing files
    are replaced (import means import), extra local files survive.
    """
    try:
        source = pyzipper.AESZipFile(io.BytesIO(blob))
    except pyzipper.BadZipFile as error:
        raise BundleError("not a readable zip — a plain zip works too") from error
    if password:
        source.setpassword(password.encode("utf-8"))
    result = UnpackResult()
    state = state_dir if state_dir is not None else dest_dir / _STATE_ROOT
    with source:
        for info in source.infolist():
            if info.is_dir():
                continue
            arcname = _safe_arcname(info.filename)
            if arcname is None:
                raise BundleError(f"refusing unsafe path in the bundle: {info.filename!r}")
            try:
                # read by ZipInfo, not by the normalised name: a hostile
                # archive can carry "/etc/x" where "etc/x" is the safe name
                data = source.read(info)
            except (RuntimeError, pyzipper.BadZipFile, KeyError) as error:
                message = str(error)
                if "password" in message.lower():
                    raise BundleError(
                        "the bundle is encrypted — type the password you set on export"
                    ) from error
                raise BundleError(f"cannot read {arcname}: {message}") from error
            if arcname == MANIFEST_NAME:
                _check_manifest(data)
                continue
            if not _importable(arcname):
                result.skipped.append(arcname)
                continue
            if arcname.split("/", 1)[0] == _STATE_ROOT:
                target = state / arcname.removeprefix(_STATE_ROOT + "/")
                result.includes_state = True
            else:
                target = dest_dir / arcname
            _write_member(target, data)
            result.written.append(arcname)
    if not result.written:
        raise BundleError("the bundle held no .install*.env or state — nothing imported")
    return result


def _check_manifest(data: bytes) -> None:
    try:
        manifest = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"the bundle manifest is unreadable: {error}") from error
    if not isinstance(manifest, dict) or manifest.get("format") != BUNDLE_FORMAT:
        got = manifest.get("format") if isinstance(manifest, dict) else "?"
        raise BundleError(f"unsupported bundle format {got!r} (expected {BUNDLE_FORMAT!r})")


def bundle_filename(env_path: Path, *, encrypted: bool) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    suffix = "-protected" if encrypted else ""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", env_path.stem.lstrip(".") or "env").strip("-.")
    return f"wizard-bundle-{stem}{suffix}-{stamp}.zip"


def looks_like_bundle(name: str) -> bool:
    """Upload-side sniff: only the loose shape is required, never the prefix."""
    return fnmatch.fnmatch(name.lower(), "*.zip")
