"""Multi-tailnet model (ADR 0036).

A box may live on more than one WireGuard network at once, and each network
declares whether the control plane (SSH :22, Dokploy panel :3000, report
:8124) answers on it — at least one network must, or there is no way back
into the box.

Two modes exist:

- ``join`` — enroll in a tailnet that already exists. The FIRST join network
  owns the host ``tailscaled`` (the ``tailscale0`` interface, today's lane);
  every additional join network gets a namespace-local ``tailscaled`` so the
  host daemon never has to answer to two control planes at once.
- ``hosted`` — this box runs its own headscale server (the pack) and joins
  that tailnet with a namespace-local node of its own, exactly like any other
  client joining, except the control plane is a container on this box. v1
  allows at most one hosted network (the pack is a single server).

Env vocabulary: ``TAILNETS=<id>[,<id>...]`` (order is load-bearing: the first
``join`` entry owns the host daemon) plus per-net keys ``TAILNET_<ID>_MODE/
_LABEL/_CONTROL_PLANE/_HOSTNAME/_AUTH_KEY/_TAGS/_SUBNET_ROUTES/_ENABLE_SSH``.
When ``TAILNETS`` is absent the resolver synthesizes one entry from the
legacy ``ENABLE_TAILSCALE``/``TAILSCALE_*`` block so every existing env file
and state document means exactly what it meant before (ADR 0036
compatibility). A join network's auth key may also arrive through the key
file lane — ``tailnet-keys/<id>.key`` under the state directory — mirroring
the deploy-key-beside-the-env-file rule: the secret lives in a 0600 file,
not in logs or in the desired-state document (whose fingerprint is therefore
key-blind, exactly like the legacy single-key design).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dokploy_wizard.state.models import Tailnet
from dataclasses import dataclass

NET_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
TAILNET_MODES = ("join", "hosted")
MANAGEMENT_PORTS: tuple[int, ...] = (22, 3000, 8124)
LEGACY_TAILNET_ID = "tailscale"
LEGACY_TAILSCALE_VALUE_KEYS = (
    "TAILSCALE_AUTH_KEY",
    "TAILSCALE_HOSTNAME",
    "TAILSCALE_ENABLE_SSH",
    "TAILSCALE_TAGS",
    "TAILSCALE_SUBNET_ROUTES",
)


def _fail(message: str) -> None:
    # Lazy import: state.models imports this module, so importing back at
    # module load time would be a cycle.
    from dokploy_wizard.state.models import StateValidationError

    raise StateValidationError(message)


def env_field_for(net_id: str, suffix: str) -> str:
    """``personal`` + ``MODE`` -> ``TAILNET_PERSONAL_MODE`` (ids map 1:1 onto env keys)."""
    return f"TAILNET_{net_id.upper().replace('-', '_')}_{suffix}"


def normalize_net_id(raw_id: str) -> str:
    net_id = raw_id.strip().lower()
    if not NET_ID_PATTERN.match(net_id):
        _fail(
            f"Tailnet id {raw_id!r} must match {NET_ID_PATTERN.pattern} "
            "(lowercase letters, digits, inner dashes)."
        )
    return net_id


def parse_bool(values: dict[str, str], key: str, default: bool) -> bool:
    raw = values.get(key)
    if raw is None or raw.strip() == "":
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    _fail(f"Invalid boolean value for '{key}': {raw!r}.")
    return default


def parse_csv(values: dict[str, str], key: str, *, prefix: str | None = None) -> tuple[str, ...]:
    raw = values.get(key) or ""
    items = tuple(sorted({item.strip() for item in raw.split(",") if item.strip()}))
    if prefix is not None:
        invalid = [item for item in items if not item.startswith(prefix)]
        if invalid:
            _fail(f"{key} entries must start with '{prefix}', found {invalid}.")
    return items


def resolve_tailnets(values: dict[str, str], *, stack_name: str) -> tuple[Tailnet, ...]:
    """Resolve the tailnet list from raw env values into ``Tailnet`` entries."""
    from dokploy_wizard.state.models import Tailnet

    raw_list = (values.get("TAILNETS") or "").strip()
    if raw_list == "":
        return _legacy_tailnet(values, stack_name=stack_name)
    ids: list[str] = []
    for item in raw_list.split(","):
        if item.strip() == "":
            continue
        net_id = normalize_net_id(item)
        if net_id in ids:
            _fail(f"TAILNETS lists id {net_id!r} more than once.")
        ids.append(net_id)
    if not ids:
        _fail("TAILNETS is set but lists no network ids.")
    carried = sorted(key for key in LEGACY_TAILSCALE_VALUE_KEYS if (values.get(key) or "").strip())
    if carried:
        _fail(
            f"{carried} cannot be combined with TAILNETS — the per-net "
            "TAILNET_<ID>_* keys replace the legacy TAILSCALE_* block."
        )
    tailnets = []
    for net_id in ids:
        mode_key = env_field_for(net_id, "MODE")
        mode = (values.get(mode_key) or "join").strip().lower()
        if mode not in TAILNET_MODES:
            _fail(f"Invalid {mode_key}={mode!r}; expected one of {TAILNET_MODES}.")
        label = (values.get(env_field_for(net_id, "LABEL")) or "").strip() or net_id
        control_plane = parse_bool(values, env_field_for(net_id, "CONTROL_PLANE"), True)
        hostname = (values.get(env_field_for(net_id, "HOSTNAME")) or "").strip()
        if not hostname:
            hostname = f"{stack_name}-{net_id}"
        subnet_routes = parse_csv(values, env_field_for(net_id, "SUBNET_ROUTES"))
        invalid_routes = [item for item in subnet_routes if "/" not in item]
        if invalid_routes:
            _fail(
                f"{env_field_for(net_id, 'SUBNET_ROUTES')} entries must be CIDR routes, "
                f"found {invalid_routes}."
            )
        tailnets.append(
            Tailnet(
                net_id=net_id,
                mode=mode,
                label=label,
                control_plane=control_plane,
                hostname=hostname,
                auth_key=(values.get(env_field_for(net_id, "AUTH_KEY")) or "").strip() or None,
                tags=parse_csv(values, env_field_for(net_id, "TAGS"), prefix="tag:"),
                subnet_routes=subnet_routes,
                enable_ssh=parse_bool(values, env_field_for(net_id, "ENABLE_SSH"), False),
                ssh_users=parse_csv(values, env_field_for(net_id, "SSH_USERS")) or ("root",),
                policy_json=(
                    (values.get(env_field_for(net_id, "POLICY_JSON")) or "").strip() or None
                ),
            )
        )
    result = tuple(tailnets)
    # The two key-only invariants run at the resolver, so every caller (the
    # env path, the TUI preview, the cage posture) rejects them identically;
    # the pack-dependency rule needs DesiredState and runs from post_init.
    validate_tailnet_set(result, enabled_packs=None)
    return result


def _legacy_tailnet(values: dict[str, str], *, stack_name: str) -> tuple[Tailnet, ...]:
    """Synthesize the list the legacy ENABLE_TAILSCALE/TAILSCALE_* block means.

    The legacy block requires TAILSCALE_HOSTNAME/KEY via the existing
    validator; the hostname may legitimately be absent until that validator
    runs, so the synthesized hostname falls back to the same derivation the
    new keys use.
    """
    from dokploy_wizard.state.models import Tailnet

    if not parse_bool(values, "ENABLE_TAILSCALE", False):
        return ()
    hostname = (values.get("TAILSCALE_HOSTNAME") or "").strip() or f"{stack_name}-tailscale"
    return (
        Tailnet(
            net_id=LEGACY_TAILNET_ID,
            mode="join",
            label="Tailscale",
            control_plane=True,
            hostname=hostname,
            auth_key=(values.get("TAILSCALE_AUTH_KEY") or "").strip() or None,
            tags=parse_csv(values, "TAILSCALE_TAGS", prefix="tag:"),
            subnet_routes=parse_csv(values, "TAILSCALE_SUBNET_ROUTES"),
            enable_ssh=parse_bool(values, "TAILSCALE_ENABLE_SSH", False),
        ),
    )


def validate_tailnet_set(
    tailnets: tuple[Tailnet, ...], *, enabled_packs: tuple[str, ...] | None
) -> None:
    """Cross-entry rules for a resolved list (ADR 0036 invariants).

    ``enabled_packs=None`` runs only the key-only rules (the resolver lane,
    which cannot see the pack selection); pass the real tuple for the full
    contract.
    """
    if not tailnets:
        return
    hosted = [net for net in tailnets if net.mode == "hosted"]
    if len(hosted) > 1:
        _fail(
            "Only one hosted tailnet is supported (the headscale pack is a "
            f"single server); found {sorted(net.net_id for net in hosted)}."
        )
    if hosted and enabled_packs is not None and "headscale" not in enabled_packs:
        _fail(
            f"Hosted tailnet '{hosted[0].net_id}' requires the headscale pack "
            "(ENABLE_HEADSCALE=true or headscale in PACKS)."
        )
    if not any(net.control_plane for net in tailnets):
        _fail(
            "At least one tailnet must carry the control plane (SSH, panel, "
            "report) or the box locks its operator out."
        )


@dataclass(frozen=True)
class CagePosture:
    """What the host cage must render for a resolved tailnet posture."""

    tailscale_enabled: bool
    tailscale0_control_plane: bool
    tailnet_ifaces: tuple[tuple[str, bool], ...]


def cage_posture(values: dict[str, str], *, stack_name: str) -> CagePosture:
    """Derive the per-interface ufw posture from raw env values (ADR 0036).

    ``tailscale0`` is the host-daemon interface: it exists when a join
    network owns the host daemon (the first join entry), and it carries the
    management trio only when that network's toggle is on. Every other
    network reaches the host through its namespace lane's veth, which is
    named deterministically from the id.
    """
    from dokploy_wizard.tailscale.netns import net_names

    tailnets = resolve_tailnets(values, stack_name=stack_name)
    if not tailnets:
        return CagePosture(False, True, ())
    primary = next((net for net in tailnets if net.mode == "join"), None)
    ifaces = tuple(
        (net_names(net.net_id).veth_host, net.control_plane)
        for net in tailnets
        if primary is None or net.net_id != primary.net_id
    )
    return CagePosture(
        tailscale_enabled=primary is not None,
        tailscale0_control_plane=True if primary is None else primary.control_plane,
        tailnet_ifaces=ifaces,
    )


def tailnet_env_lines(tailnets: tuple[Tailnet, ...]) -> dict[str, str]:
    """Render the resolved list back into env keys (the TUI's writer lane)."""
    values: dict[str, str] = {}
    if not tailnets:
        return values
    values["TAILNETS"] = ",".join(net.net_id for net in tailnets)
    for net in tailnets:
        prefix = f"TAILNET_{net.net_id.upper().replace('-', '_')}_"
        values[f"{prefix}MODE"] = net.mode
        if net.label and net.label != net.net_id:
            values[f"{prefix}LABEL"] = net.label
        values[f"{prefix}CONTROL_PLANE"] = "true" if net.control_plane else "false"
        if net.hostname:
            values[f"{prefix}HOSTNAME"] = net.hostname
        if net.auth_key:
            values[f"{prefix}AUTH_KEY"] = net.auth_key
        if net.tags:
            values[f"{prefix}TAGS"] = ",".join(net.tags)
        if net.subnet_routes:
            values[f"{prefix}SUBNET_ROUTES"] = ",".join(net.subnet_routes)
        if net.enable_ssh:
            values[f"{prefix}ENABLE_SSH"] = "true"
        if net.ssh_users != ("root",):
            values[f"{prefix}SSH_USERS"] = ",".join(net.ssh_users)
        if net.policy_json is not None:
            values[f"{prefix}POLICY_JSON"] = net.policy_json
    return values
