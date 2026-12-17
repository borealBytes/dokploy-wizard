"""Contabo snapshot provider: the first-party ``cntb`` CLI (ADR 0034, CLI-first ADR 0027).

Facts verified against contabo/cntb **v1.7** (source at the tag plus the
release asset itself, checked 2026-12-15):

* Global persistent flag ``-o json`` (``cmd/root.go``). ``get snapshots`` and
  ``delete snapshot`` validate the output format; ``create snapshot`` ignores
  it and prints the new snapshotId as one plain-text line
  (``fmt.Printf("%v\\n", resp.Data[0].SnapshotId)`` in ``cmd/snapshots/create.go``),
  so id parsing accepts both shapes.
* ``cntb -o json get snapshots <instanceId>`` prints ``json.Marshal(resp.Data)``
  — a top-level JSON array of rows with the official model fields
  ``snapshotId`` / ``name`` / ``createdDate`` (ISO 8601). Parsing stays
  lenient about an optional ``{"data": [...]}`` envelope and key aliases.
* Credentials ride viper env vars: ``viper.SetEnvPrefix("cntb")`` +
  ``AutomaticEnv()`` and viper v1.9.0's ``mergeWithEnvPrefix`` upper-case
  ``cntb_<flagname>`` with **no dash-to-underscore replacer registered**, so
  the verified keys are the dashed flag designations:
  ``CNTB_OAUTH2-CLIENTID``, ``CNTB_OAUTH2-CLIENT-SECRET``, ``CNTB_OAUTH2-USER``,
  ``CNTB_OAUTH2-PASSWORD`` (``CNTB_OAUTH2-TOKENURL`` has a working default).
  Underscore aliases are passed alongside as cheap insurance should a future
  cntb register an env replacer.
* Release pin: the v1.7 linux amd64 asset's sha256 was taken from the
  release's ``checksums.txt`` (and re-measured on the downloaded tarball).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from dokploy_wizard.snapshots.base import (
    PruningPlan,
    SnapshotInfo,
    SnapshotProvider,
    SnapshotProviderError,
    derive_shape,
    parse_snapshot_cap,
    plan_pruning,
    read_max_snapshots,
    snapshot_name,
    write_max_snapshots,
)

CNTB_VERSION = "1.7"
CNTB_SHA256_LINUX_AMD64 = "9ac98e6c384dcc47074d2e8c46316a49d1440f1baaaa1a7dd27e8147ecf312a8"
CNTB_URL = (
    f"https://github.com/contabo/cntb/releases/download/v{CNTB_VERSION}"
    f"/cntb_v{CNTB_VERSION}_linux_amd64.tar.gz"
)
CNTB_PATH = "/usr/local/bin/cntb"

# Env keys verified from cmd/root.go at tag v1.7 + viper v1.9.0 semantics.
CNTB_ENV_CLIENT_ID = "CNTB_OAUTH2-CLIENTID"
CNTB_ENV_CLIENT_SECRET = "CNTB_OAUTH2-CLIENT-SECRET"
CNTB_ENV_USER = "CNTB_OAUTH2-USER"
CNTB_ENV_PASSWORD = "CNTB_OAUTH2-PASSWORD"
# Underscore aliases (insurance only; cntb v1.7 reads the dashed keys above).
CNTB_ENV_CLIENT_ID_ALT = "CNTB_OAUTH2_CLIENTID"
CNTB_ENV_CLIENT_SECRET_ALT = "CNTB_OAUTH2_CLIENT_SECRET"
CNTB_ENV_USER_ALT = "CNTB_OAUTH2_USER"
CNTB_ENV_PASSWORD_ALT = "CNTB_OAUTH2_PASSWORD"

# Injectable command runner: same call shape as subprocess.run with
# capture_output=True, text=True (argv list, never a shell).
Runner = Callable[..., subprocess.CompletedProcess[str]]

REDACTION = "<redacted>"


def _tail(text: object, limit: int = 400) -> str:
    """Last ``limit`` chars of ``text`` (error-message bodies, stderr)."""
    flat = str(text or "").strip()
    return flat[-limit:]


# ---------------------------------------------------------------------------
# Installer
# ---------------------------------------------------------------------------


def install_cntb(*, runner: Runner = subprocess.run, target: str | None = None) -> tuple[bool, str]:
    """Ensure the pinned ``cntb`` binary stands at ``target`` (mode 0755).

    Idempotent and fully routed through ``runner`` (no shell): a matching
    version output short-circuits to a skip; otherwise the tarball is
    downloaded with ``curl``, its sha256 is verified **before** extraction,
    and ``tar`` + ``install`` do the rest. Returns ``(ready, receipt)`` where
    ``ready`` means "the pinned binary is in place after this call" — a skip
    counts as ready, a download/checksum/extract/install failure does not.

    ``target`` defaults to the box-side ``/usr/local/bin/cntb`` (the snapshot
    timer runs as root); the operator-side claim lane passes a user-owned
    path so the verb never needs sudo (ADR 0037 follow-up).
    """
    target = target if target is not None else CNTB_PATH
    if os.path.exists(target):
        try:
            probe = runner([target, "version"], capture_output=True, text=True)
        except OSError:
            probe = None
        if (
            probe is not None
            and probe.returncode == 0
            and f"v{CNTB_VERSION}" in str(probe.stdout or "")
        ):
            return True, f"already present: cntb v{CNTB_VERSION} at {target}"

    with tempfile.TemporaryDirectory(prefix="dokploy-wizard-cntb-") as tmp:
        tmpdir = Path(tmp)
        tarball = tmpdir / "cntb.tar.gz"
        download = runner(
            ["curl", "-fsSL", "--output", str(tarball), CNTB_URL],
            capture_output=True,
            text=True,
        )
        if download.returncode != 0:
            tail = _tail(download.stderr)
            return False, f"cntb download failed (rc={download.returncode}): {tail}"

        digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
        if digest != CNTB_SHA256_LINUX_AMD64:
            return False, (
                f"cntb tarball failed checksum for {CNTB_URL}: "
                f"expected {CNTB_SHA256_LINUX_AMD64}, got {digest}"
            )

        extract = runner(
            ["tar", "-xzf", str(tarball), "-C", tmp],
            capture_output=True,
            text=True,
        )
        if extract.returncode != 0:
            return False, f"cntb extract failed (rc={extract.returncode}): {_tail(extract.stderr)}"

        install = runner(
            ["install", "-m", "0755", str(tmpdir / "cntb"), target],
            capture_output=True,
            text=True,
        )
        if install.returncode != 0:
            return False, f"cntb install failed (rc={install.returncode}): {_tail(install.stderr)}"

    return True, f"installed cntb v{CNTB_VERSION} at {target} (sha256 verified)"


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------


def _rows(payload: object) -> list[object]:
    """Unwrap provider JSON into row objects, accepting envelope variants."""
    for _ in range(4):  # bounded: tolerate nesting without looping forever
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            payload = payload.get("data") or payload.get("items") or payload.get("rows") or []
            continue
        return []
    return payload if isinstance(payload, list) else []


def _parse_created_at(row: Mapping[str, object]) -> datetime | None:
    for key in ("createdDate", "createdAt", "created_date", "created_at"):
        raw = row.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _row_id(row: Mapping[str, object]) -> str:
    for key in ("snapshotId", "id", "uuid"):
        value = row.get(key)
        if value:
            return str(value)
    return ""


def _parse_snapshot_rows(text: str) -> tuple[SnapshotInfo, ...]:
    """Lenient snapshot-list parse: one bad row never kills the whole pass."""
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return ()
    rows: list[SnapshotInfo] = []
    for row in _rows(payload):
        if not isinstance(row, dict):
            continue
        snapshot_id = _row_id(row)
        created_at = _parse_created_at(row)
        if not snapshot_id or created_at is None:
            continue
        rows.append(
            SnapshotInfo(id=snapshot_id, name=str(row.get("name") or ""), created_at=created_at)
        )
    rows.sort(key=lambda s: (s.created_at, s.id), reverse=True)
    return tuple(rows)


def _parse_created_id(text: str) -> str:
    """New snapshot id from create output.

    cntb v1.7 prints the bare id as one plain line even with ``-o json``
    (create.go bypasses the output formatter); JSON shapes are accepted too
    so a future release that starts honouring the flag needs no change here.
    """
    stripped = text.strip()
    if not stripped:
        return ""
    try:
        payload = json.loads(stripped)
    except ValueError:
        payload = None
    if payload is not None:
        if isinstance(payload, str):
            return payload
        for row in _rows(payload):
            if isinstance(row, dict):
                snapshot_id = _row_id(row)
                if snapshot_id:
                    return snapshot_id
        return ""
    if any(sep in stripped for sep in ("\n", " ", "\t")) or stripped.startswith(("{", "[")):
        return ""
    return stripped


@dataclass(frozen=True)
class InstanceInfo:
    """One row of ``cntb get instances`` (official model, lenient read).

    The Contabo claim lane (ADR 0037 follow-up) verifies credentials and pins
    ``CONTABO_INSTANCE_ID`` with the same rows the provider's lazy discovery
    uses, so both read through :func:`parse_instance_rows`.
    """

    instance_id: str
    name: str
    region: str
    ips: tuple[str, ...]

    @property
    def primary_ip(self) -> str:
        return self.ips[0] if self.ips else ""

    def inventory_note(self) -> str:
        return f"{self.instance_id} ({self.name or '?'}, {self.primary_ip or 'no-ipv4'})"


def parse_instance_rows(payload: object) -> tuple[InstanceInfo, ...]:
    """``get instances`` output → rows; tolerates an envelope and junk rows.

    Live-measured against cntb v1.7 on the reference account (2026-12-17):
    the region arrives as ``region`` (code) + ``regionName`` (label), and the
    primary IPv4 rides **both** top-level ``ipv4`` and ``ipConfig.v4.ip``.
    The official model's ``regionLocation``/``regionCode`` aliases are read
    too — leniency costs nothing and pins the documented shape.
    """
    rows: list[InstanceInfo] = []
    for row in _rows(payload):
        if not isinstance(row, dict):
            continue
        instance = str(row.get("instanceId") or "")
        if not instance:
            continue
        name = str(row.get("name") or "")
        region = str(
            row.get("regionName")
            or row.get("regionLocation")
            or row.get("region")
            or row.get("regionCode")
            or ""
        )
        ipconfig = row.get("ipConfig") or {}
        v4 = ipconfig.get("v4") or {} if isinstance(ipconfig, dict) else {}
        primary = str(v4.get("ip") or "") if isinstance(v4, dict) else ""
        extras = [
            str(item.get("ip") or "")
            for item in (row.get("additionalIps") or [])
            if isinstance(item, dict)
        ]
        ips = [str(row["ipv4"])] if row.get("ipv4") else []
        ips += [primary] if primary and primary not in ips else []
        ips += [ip for ip in extras if ip and ip not in ips]
        rows.append(
            InstanceInfo(
                instance_id=instance,
                name=name,
                region=region,
                ips=tuple(ips),
            )
        )
    return tuple(rows)


def match_instance_by_ip(
    rows: Sequence[InstanceInfo], vps_ip: str
) -> tuple[InstanceInfo | None, str | None]:
    """The one row carrying ``vps_ip``; ``(None, why)`` when it is not one row."""
    matches = [row for row in rows if vps_ip in row.ips]
    if len(matches) == 1:
        return matches[0], None
    seen = ", ".join(row.inventory_note() for row in rows) or "none visible to these credentials"
    if not matches:
        return None, (
            f"no Contabo instance carries VPS_HOST {vps_ip}; account "
            f"holds: {seen}. Set CONTABO_INSTANCE_ID to pin the right one."
        )
    return None, (
        f"several Contabo instances carry VPS_HOST {vps_ip}; "
        f"set CONTABO_INSTANCE_ID to disambiguate. Account holds: {seen}."
    )


class CntbProvider:
    """``SnapshotProvider`` speaking to the pinned ``cntb`` CLI (no shell)."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        username: str,
        password: str,
        instance_id: str = "",
        vps_ip: str = "",
        binary: str = CNTB_PATH,
        runner: Runner = subprocess.run,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._username = username
        self._password = password
        # Empty means "discover from the account inventory by VPS_HOST" —
        # resolved lazily on the first call and cached. The reference account
        # holds two instances, so the box IP is the selector, not row count.
        self._instance_id = instance_id
        self._vps_ip = vps_ip
        self._binary = binary
        self._runner = runner
        # Values that must never surface in error text.
        self._secrets = tuple(v for v in (client_id, client_secret, username, password) if v)

    def _ensure_instance_id(self) -> str:
        if self._instance_id:
            return self._instance_id
        if not self._vps_ip:
            raise SnapshotProviderError(
                "cannot discover the Contabo instance: VPS_HOST is unset and "
                "CONTABO_INSTANCE_ID is not pinned"
            )
        row, why = match_instance_by_ip(self.probe_account(), self._vps_ip)
        if row is None:
            raise SnapshotProviderError(why or "instance discovery failed")
        self._instance_id = row.instance_id
        return self._instance_id

    def probe_account(self) -> tuple[InstanceInfo, ...]:
        """``get instances`` rows — doubles as the credential auth probe."""
        text = self._run(["get", "instances"])
        try:
            payload: object = json.loads(text or "[]")
        except ValueError:
            payload = []
        return parse_instance_rows(payload)

    def _scrub(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, REDACTION)
        return text

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            {
                CNTB_ENV_CLIENT_ID: self._client_id,
                CNTB_ENV_CLIENT_SECRET: self._client_secret,
                CNTB_ENV_USER: self._username,
                CNTB_ENV_PASSWORD: self._password,
                CNTB_ENV_CLIENT_ID_ALT: self._client_id,
                CNTB_ENV_CLIENT_SECRET_ALT: self._client_secret,
                CNTB_ENV_USER_ALT: self._username,
                CNTB_ENV_PASSWORD_ALT: self._password,
            }
        )
        return env

    def _run(self, args: Sequence[str]) -> str:
        argv = [self._binary, "-o", "json", *args]
        try:
            result = self._runner(argv, capture_output=True, text=True, env=self._env())
        except OSError as exc:
            msg = f"cntb {' '.join(args)} could not run: {exc} (is {self._binary} installed?)"
            raise SnapshotProviderError(self._scrub(msg)) from exc
        if result.returncode != 0:
            msg = (
                f"cntb {' '.join(args)} failed (rc={result.returncode}): "
                f"{_tail(result.stderr) or _tail(result.stdout)}"
            )
            raise SnapshotProviderError(self._scrub(msg))
        return str(result.stdout or "")

    def list_snapshots(self) -> tuple[SnapshotInfo, ...]:
        return _parse_snapshot_rows(self._run(["get", "snapshots", self._ensure_instance_id()]))

    def create_snapshot(self, *, name: str, description: str) -> str:
        out = self._run(
            [
                "create",
                "snapshot",
                self._ensure_instance_id(),
                "--name",
                name,
                "--description",
                description,
            ]
        )
        return _parse_created_id(out)

    def delete_snapshot(self, snapshot_id: str) -> None:
        self._run(["delete", "snapshot", self._ensure_instance_id(), snapshot_id])


# ---------------------------------------------------------------------------
# Pass orchestration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SnapshotPassReceipt:
    """What one automatic snapshot pass did."""

    created: str | None
    deleted: tuple[str, ...]
    kept: tuple[str, ...]
    notes: list[str]


def _prune(
    provider: SnapshotProvider,
    snapshots: Sequence[SnapshotInfo],
    *,
    now: datetime,
    daily_keep: int,
    weekly_anchor_days: tuple[int, ...],
    notes: list[str],
    max_snapshots: int | None = None,
) -> tuple[str, ...]:
    """Delete the pruning plan's deletes, newest-never-deleted guard on top."""
    if not snapshots:
        return ()
    newest = max(snapshots, key=lambda s: (s.created_at, s.id))
    plan: PruningPlan = plan_pruning(
        snapshots,
        now=now,
        daily_keep=daily_keep,
        weekly_anchor_days=weekly_anchor_days,
        max_snapshots=max_snapshots,
    )
    deleted: list[str] = []
    for snap in plan.delete:
        if snap.id == newest.id:
            notes.append(f"prune guard: refused to delete the newest snapshot '{snap.id}'")
            continue
        try:
            provider.delete_snapshot(snap.id)
        except SnapshotProviderError as exc:
            notes.append(f"delete '{snap.id}' failed: {exc}")
            continue
        deleted.append(snap.id)
    return tuple(deleted)


def run_snapshot_pass(
    provider: SnapshotProvider,
    *,
    now: datetime,
    daily_keep: int = 3,
    weekly_anchor_days: tuple[int, ...] = (7, 14),
    max_slots: int | None = None,
    quota_path: Path | None = None,
) -> SnapshotPassReceipt:
    """One automatic pass: prune, create today's snapshot, enforce the shape.

    Delete-first keeps the provider quota safe: the freshest slots make room
    before the new snapshot is requested. A failed create gets exactly one
    retry after a second prune pass (the provider may count an in-progress
    snapshot differently). After a successful create the provider is listed
    once more and pruned again so the GFS shape holds even when the provider
    rounded our age math differently. Every delete batch runs under the
    newest-never-deleted guard so a pass can never remove the box's only
    restore point.
    """
    notes: list[str] = []
    deleted: list[str] = []

    cap = max_slots if max_slots is not None else (
        read_max_snapshots(quota_path) if quota_path is not None else None
    )
    if cap is not None:
        daily_keep, weekly_anchor_days = derive_shape(cap)
    # Pruning BEFORE the create reserves the new snapshot's slot: the
    # roster must sit at cap-1 so the create lands inside the quota.
    pre_create_target = None if cap is None else max(cap - 1, 0)

    before = provider.list_snapshots()
    deleted.extend(
        _prune(
            provider,
            before,
            now=now,
            daily_keep=daily_keep,
            weekly_anchor_days=weekly_anchor_days,
            notes=notes,
            max_snapshots=pre_create_target,
        )
    )

    created: str | None = None
    name = snapshot_name(now)
    description = f"dokploy-wizard automatic snapshot {name}"

    def _create() -> str | None:
        new_id = provider.create_snapshot(name=name, description=description)
        if not new_id:
            notes.append("create succeeded but the CLI output carried no parseable snapshot id")
        return new_id or None

    failed_once = False
    try:
        created = _create()
    except SnapshotProviderError as exc:
        notes.append(f"create failed: {exc}")
        failed_once = True
        learned = parse_snapshot_cap(str(exc))
        if learned is not None and learned != cap:
            # Quiet-machinery adaptation: the provider just told us its real
            # quota (measured 402: 'Total snapshots exceed the total max
            # limit of 2 snapshots'). Persist, re-tune, and let the retry
            # prune through the honest number.
            cap = learned
            daily_keep, weekly_anchor_days = derive_shape(cap)
            pre_create_target = max(cap - 1, 0)
            if quota_path is not None:
                write_max_snapshots(quota_path, cap)
            notes.append(
                f"learned the provider slot cap ({cap}) from the quota error; "
                "shape re-tuned and the number persisted"
            )

    if failed_once:
        # Single retry through the quota-safe door: prune again, then create.
        notes.append("retrying create after a second prune pass")
        again = provider.list_snapshots()
        deleted.extend(
            _prune(
                provider,
                again,
                now=now,
                daily_keep=daily_keep,
                weekly_anchor_days=weekly_anchor_days,
                notes=notes,
                max_snapshots=pre_create_target,
            )
        )
        try:
            created = _create()
        except SnapshotProviderError as exc:
            notes.append(f"create retry failed: {exc}")

    kept: tuple[str, ...] = ()
    try:
        after = provider.list_snapshots()
    except SnapshotProviderError as exc:
        notes.append(f"post-pass list failed: {exc}")
        survivors = set(deleted)
        kept = tuple(s.id for s in before if s.id not in survivors)
    else:
        deleted_after = _prune(
            provider,
            after,
            now=now,
            daily_keep=daily_keep,
            weekly_anchor_days=weekly_anchor_days,
            notes=notes,
            max_snapshots=cap,
        )
        deleted.extend(deleted_after)
        pruned_now = set(deleted_after)
        kept = tuple(s.id for s in after if s.id not in pruned_now)

    if created is None and not failed_once:
        notes.append("no snapshot id captured this pass")

    return SnapshotPassReceipt(created=created, deleted=tuple(deleted), kept=kept, notes=notes)


# ---------------------------------------------------------------------------
# systemd units (mirrors the coder identity-timer pair, ADR 0019/0034)
# ---------------------------------------------------------------------------

SNAPSHOT_TIMER_NAME = "dokploy-wizard-snapshot"


def render_snapshot_units(*, env_file: Path, state_dir: Path, repo_src: Path) -> tuple[str, str]:
    """Render the (service, timer) unit texts for the snapshot backup pair.

    Shape copied from ``_identity_timer_unit_texts``: ``ConditionPathExists``
    keeps a vanished env file from spamming the journal, the module invocation
    over ``PYTHONPATH`` rides whichever checkout produced the unit, and the
    pass runs daily and nice'd-down. 10 minutes after boot gives the stack's
    own services time to settle; 24h keeps one snapshot per day.
    """
    service = (
        "[Unit]\n"
        "Description=Dokploy Wizard VPS snapshot backup pass (Contabo, ADR 0034)\n"
        f"ConditionPathExists={env_file}\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"Environment=PYTHONPATH={repo_src}\n"
        f"ExecStart=/usr/bin/python3 -m dokploy_wizard snapshot --automatic "
        f"--env-file {env_file} --state-dir {state_dir}\n"
        "Nice=10\n"
    )
    timer = (
        "[Unit]\n"
        "Description=Dokploy Wizard VPS snapshot backup timer (ADR 0034)\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=10min\n"
        "OnUnitActiveSec=24h\n"
        "AccuracySec=5min\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service, timer
