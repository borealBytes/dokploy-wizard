"""Operator-side Contabo claim lane (ADR 0037 follow-up to ADR 0034).

Contabo cannot mint its own API credentials over the API — they exist only
because a human pressed "Add API key" in the panel — so this lane is not the
tailscale lane's browser story: it is the plain-API half that removes the
lane's two remaining manual steps anyway.

* Verifies the four panel-minted ``CONTABO_API_*`` credentials work (one
  ``cntb get instances`` doubles as the auth probe and the inventory read).
* Pins ``CONTABO_INSTANCE_ID`` by resolving ``VPS_HOST`` against the account
  inventory — the exact IP-match the provider does lazily at snapshot time,
  run once up front so the receipt says which instance the box's snapshots
  will manage *before* anyone waits for a timer to find out.

Unlike the Tailscale OAuth pair, the Contabo credentials DO ride to the box:
the snapshot timer runs there (ADR 0034), so nothing here joins
``OPERATOR_ONLY_ENV_KEYS``. Only the binary differs: the operator-side verb
must not demand root, so it installs the pinned ``cntb`` under the user's
``~/.local/bin`` whenever ``/usr/local/bin/cntb`` is absent or off-pin.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from dokploy_wizard.snapshots.base import (
    CONTABO_API_ENV_KEYS,
    CONTABO_INSTANCE_ENV_KEY,
    SnapshotProviderError,
)
from dokploy_wizard.snapshots.contabo import (
    CNTB_PATH,
    CNTB_VERSION,
    CntbProvider,
    InstanceInfo,
    Runner,
    match_instance_by_ip,
)


class ContaboClaimError(RuntimeError):
    """A named refusal: what is missing and where to get it."""


@dataclass(frozen=True)
class ContaboClaimReceipt:
    instance_id: str
    name: str
    region: str
    primary_ip: str
    pinned_preexisting: bool
    verified_pin: bool
    notes: tuple[str, ...] = field(default_factory=tuple)

    def redacted_lines(self) -> tuple[str, ...]:
        lines = [
            f"contabo claim: credentials verified against the account inventory "
            f"({self.instance_id} — {self.name or '?'} @ {self.region or '?'}, "
            f"{self.primary_ip or 'no-ipv4'})"
        ]
        if self.pinned_preexisting:
            verb = "already pinned"
            if self.verified_pin:
                verb += " (and confirmed in the inventory)"
            else:
                verb += " (not visible to these credentials — left as-is)"
            lines.append(f"  instance: {verb}: {self.instance_id}")
        else:
            lines.append(
                f"  instance: pinned from the VPS_HOST IP match: {self.instance_id}"
            )
        for note in self.notes:
            lines.append(f"  note: {note}")
        return tuple(lines)


def _version_ok(binary: str, runner: Runner) -> bool:
    try:
        probe = runner([binary, "version"], capture_output=True, text=True)
    except OSError:
        return False
    return probe.returncode == 0 and f"v{CNTB_VERSION}" in str(probe.stdout or "")


def ensure_operator_cntb(
    *, runner: Runner | None = None, home: Path | None = None
) -> tuple[str, str]:
    """Resolve a pinned ``cntb`` for operator-side use; ``(path, receipt)``.

    Reuse beats re-mint: an on-pin binary at the box path (a root run of the
    snapshot verb left one) or at the user path is used as-is. Otherwise the
    pinned tarball is checksum-verified into ``<home>/.local/bin`` — never
    ``/usr/local/bin``, because claiming must not require sudo. A stale
    ``/usr/local/bin/cntb`` off the pin gets a note, not a sudo-escalated
    overwrite: the user-owned copy is authoritative for this lane.
    """
    from dokploy_wizard.snapshots.contabo import install_cntb

    runner = runner or subprocess.run
    user_target = str(
        (home if home is not None else Path.home()) / ".local" / "bin" / "cntb"
    )
    notes: list[str] = []
    if os.path.exists(CNTB_PATH):
        if _version_ok(CNTB_PATH, runner):
            return CNTB_PATH, f"reusing pinned cntb at {CNTB_PATH}"
        notes.append(
            f"{CNTB_PATH} is not the pinned v{CNTB_VERSION}; using a user-owned copy"
        )
    if os.path.exists(user_target) and _version_ok(user_target, runner):
        receipt = f"reusing pinned cntb at {user_target}"
        if notes:
            receipt = f"{' ; '.join(notes)} — {receipt}"
        return user_target, receipt
    target_dir = str(Path(user_target).parent)
    os.makedirs(target_dir, exist_ok=True)
    ready, receipt = install_cntb(runner=runner, target=user_target)
    if not ready:
        raise ContaboClaimError(f"cntb is not usable and could not be installed: {receipt}")
    if notes:
        receipt = f"{' ; '.join(notes)} — {receipt}"
    return user_target, receipt


def missing_credentials(env_values: Mapping[str, str]) -> tuple[str, ...]:
    """The CONTABO_API_* keys absent from the env file (claim pre-flight)."""
    return tuple(key for key in CONTABO_API_ENV_KEYS if not (env_values.get(key) or "").strip())


def run_contabo_claim(
    *,
    env_values: Mapping[str, str],
    runner: Runner | None = None,
    binary: str | None = None,
) -> ContaboClaimReceipt:
    """Verify the credential set and resolve the instance pin (no env writes).

    ``binary`` overrides the cntb resolution (tests, or an operator who
    already keeps the CLI elsewhere on PATH). Raises ``ContaboClaimError``
    for missing credentials, a missing ``VPS_HOST`` selector, an inventory
    that does not answer to the credentials, or an ambiguous match.
    """
    runner = runner or subprocess.run
    missing = [key for key in CONTABO_API_ENV_KEYS if not (env_values.get(key) or "").strip()]
    if missing:
        raise ContaboClaimError(
            f"missing {', '.join(missing)} — mint the API pair in the Contabo panel "
            "(my.contabo.com → API Access; the credentials are panel-only, the API "
            "cannot mint them) and add them to the env file"
        )
    vps_ip = (env_values.get("VPS_HOST") or "").strip()
    if not vps_ip:
        raise ContaboClaimError(
            "VPS_HOST is unset — the box's IPv4 is the selector that picks the "
            "right instance out of the account inventory"
        )
    provider = CntbProvider(
        client_id=env_values[CONTABO_API_ENV_KEYS[0]].strip(),
        client_secret=env_values[CONTABO_API_ENV_KEYS[1]].strip(),
        username=env_values[CONTABO_API_ENV_KEYS[2]].strip(),
        password=env_values[CONTABO_API_ENV_KEYS[3]].strip(),
        instance_id="",
        vps_ip=vps_ip,
        binary=binary or CNTB_PATH,
        runner=runner,
    )
    try:
        rows: tuple[InstanceInfo, ...] = provider.probe_account()
    except SnapshotProviderError as error:
        raise ContaboClaimError(f"credential probe failed: {error}") from error
    pinned = (env_values.get(CONTABO_INSTANCE_ENV_KEY) or "").strip()
    notes: list[str] = []
    if pinned:
        row = next((item for item in rows if item.instance_id == pinned), None)
        if row is not None:
            return ContaboClaimReceipt(
                instance_id=pinned,
                name=row.name,
                region=row.region,
                primary_ip=row.primary_ip,
                pinned_preexisting=True,
                verified_pin=True,
                notes=tuple(notes),
            )
        notes.append(
            "the pinned id is not in the account inventory these credentials see "
            "(wrong account? revoked key?); the pin was left as-is"
        )
        return ContaboClaimReceipt(
            instance_id=pinned,
            name="",
            region="",
            primary_ip="",
            pinned_preexisting=True,
            verified_pin=False,
            notes=tuple(notes),
        )
    row, why = match_instance_by_ip(rows, vps_ip)
    if row is None:
        raise ContaboClaimError(why or "instance discovery failed")
    return ContaboClaimReceipt(
        instance_id=row.instance_id,
        name=row.name,
        region=row.region,
        primary_ip=row.primary_ip,
        pinned_preexisting=False,
        verified_pin=False,
        notes=tuple(notes),
    )
