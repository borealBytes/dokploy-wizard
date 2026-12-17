# ADR 0036: the multi-tailnet model — resolver, validators, state docs, cage
# posture, and the modify classifier. All UI-free.

from __future__ import annotations

import json

import pytest

from dokploy_wizard.host_cage import (
    tailnet_management_deny_commands,
    ufw_pre_enable_commands,
    ufw_status_has_iface_allow,
    ufw_status_has_iface_deny,
)
from dokploy_wizard.lifecycle import LifecyclePlan, classify_modify_request
from dokploy_wizard.lifecycle.changes import applicable_phases_for
from dokploy_wizard.state.env import resolve_desired_state
from dokploy_wizard.state.models import (
    AppliedStateCheckpoint,
    DesiredState,
    OwnershipLedger,
    RawEnvInput,
    StateValidationError,
    Tailnet,
)
from dokploy_wizard.tailnets import (
    cage_posture,
    env_field_for,
    normalize_net_id,
    resolve_tailnets,
    tailnet_env_lines,
)

BASE = {"ROOT_DOMAIN": "example.com", "STACK_NAME": "wizard-stack"}


def _raw(values: dict[str, str]) -> RawEnvInput:
    return RawEnvInput(format_version=1, values=dict(values))


# -- resolver ------------------------------------------------------------------------


def test_legacy_block_synthesizes_one_join_net() -> None:
    nets = resolve_tailnets(
        {
            **BASE,
            "ENABLE_TAILSCALE": "true",
            "TAILSCALE_AUTH_KEY": "tskey-x",
            "TAILSCALE_HOSTNAME": "box-1",
            "TAILSCALE_TAGS": "tag:dokploy",
        },
        stack_name="wizard-stack",
    )
    assert len(nets) == 1
    net = nets[0]
    assert (net.net_id, net.mode, net.control_plane) == ("tailscale", "join", True)
    assert (net.hostname, net.auth_key, net.tags) == ("box-1", "tskey-x", ("tag:dokploy",))


def test_disabled_legacy_synthesizes_nothing() -> None:
    assert resolve_tailnets(dict(BASE), stack_name="wizard-stack") == ()


def test_list_format_order_and_defaults() -> None:
    nets = resolve_tailnets(
        {
            **BASE,
            "TAILNETS": "personal,work-net,hosted",
            "TAILNET_PERSONAL_AUTH_KEY": "tskey-p",
            "TAILNET_WORK_NET_MODE": "join",
            "TAILNET_WORK_NET_CONTROL_PLANE": "false",
            "TAILNET_HOSTED_MODE": "hosted",
            "ENABLE_HEADSCALE": "true",
        },
        stack_name="wizard-stack",
    )
    assert [net.net_id for net in nets] == ["personal", "work-net", "hosted"]
    # Order is load-bearing but never changes identity: ids derive their own
    # env field names, and the hostname default rides the id.
    assert nets[1].hostname == "wizard-stack-work-net"
    assert nets[2].mode == "hosted"
    assert nets[2].control_plane is True
    assert nets[0].control_plane is True  # default on: the lockout guard
    assert env_field_for("work-net", "AUTH_KEY") == "TAILNET_WORK_NET_AUTH_KEY"


def test_duplicate_id_and_bad_mode_and_bad_bool_fail() -> None:
    with pytest.raises(StateValidationError, match="more than once"):
        resolve_tailnets({**BASE, "TAILNETS": "a,a"}, stack_name="s")
    with pytest.raises(StateValidationError, match="Invalid TAILNET_A_MODE"):
        resolve_tailnets({**BASE, "TAILNETS": "a", "TAILNET_A_MODE": "bridge"}, stack_name="s")
    with pytest.raises(StateValidationError, match="Invalid boolean"):
        resolve_tailnets(
            {**BASE, "TAILNETS": "a", "TAILNET_A_CONTROL_PLANE": "maybe"}, stack_name="s"
        )
    with pytest.raises(StateValidationError, match="must match"):
        normalize_net_id("Bad ID")


def test_carried_legacy_value_keys_are_rejected() -> None:
    with pytest.raises(StateValidationError, match="cannot be combined with TAILNETS"):
        resolve_tailnets({**BASE, "TAILNETS": "a", "TAILSCALE_HOSTNAME": "old"}, stack_name="s")


def test_validation_rules_from_the_list_format() -> None:
    base = {**BASE, "ENABLE_HEADSCALE": "true"}
    with pytest.raises(StateValidationError, match="At least one tailnet"):
        resolve_tailnets(
            base
            | {
                "TAILNETS": "a,b",
                "TAILNET_A_MODE": "join",
                "TAILNET_A_AUTH_KEY": "k",
                "TAILNET_A_CONTROL_PLANE": "false",
                "TAILNET_B_MODE": "hosted",
                "TAILNET_B_CONTROL_PLANE": "false",
            },
            stack_name="s",
        )
    with pytest.raises(StateValidationError, match="requires the headscale pack"):
        _resolve({**BASE, "TAILNETS": "h", "TAILNET_H_MODE": "hosted"})
    with pytest.raises(StateValidationError, match="Only one hosted"):
        resolve_tailnets(
            {
                **BASE,
                "ENABLE_HEADSCALE": "true",
                "TAILNETS": "h1,h2",
                "TAILNET_H1_MODE": "hosted",
                "TAILNET_H2_MODE": "hosted",
            },
            stack_name="s",
        )
    with pytest.raises(StateValidationError, match="CIDR routes"):
        resolve_tailnets(
            {**BASE, "TAILNETS": "a", "TAILNET_A_SUBNET_ROUTES": "10.0.0.0/24,10.1"},
            stack_name="s",
        )


# -- env writer round-trip -------------------------------------------------------------


def test_env_lines_round_trip_through_the_resolver() -> None:
    nets = resolve_tailnets(
        {
            **BASE,
            "ENABLE_HEADSCALE": "true",
            "TAILNETS": "personal,hosted",
            "TAILNET_PERSONAL_AUTH_KEY": "tskey-p",
            "TAILNET_PERSONAL_TAGS": "tag:dokploy,tag:web",
            "TAILNET_PERSONAL_LABEL": "My tailnet",
            "TAILNET_HOSTED_MODE": "hosted",
            "TAILNET_HOSTED_SUBNET_ROUTES": "10.77.0.0/16",
        },
        stack_name="wizard-stack",
    )
    values = tailnet_env_lines(nets)
    again = resolve_tailnets(
        {**BASE, "ENABLE_HEADSCALE": "true", **values}, stack_name="wizard-stack"
    )
    assert [net.to_dict() for net in again] == [net.to_dict() for net in nets]
    assert values["TAILNETS"] == "personal,hosted"  # order preserved


# -- state documents ---------------------------------------------------------------


def _resolve(values: dict[str, str]) -> DesiredState:
    return resolve_desired_state(_raw(values))


def test_desired_state_round_trips_tailnets_key_blind() -> None:
    state = _resolve(
        {
            **BASE,
            "ENABLE_HEADSCALE": "true",
            "TAILNETS": "personal,hosted",
            "TAILNET_PERSONAL_AUTH_KEY": "tskey-p",
            "TAILNET_PERSONAL_HOSTNAME": "box-p",
            "TAILNET_HOSTED_MODE": "hosted",
            "TAILNET_HOSTED_CONTROL_PLANE": "false",
        }
    )
    payload = json.loads(json.dumps(state.to_dict()))
    restored = DesiredState.from_dict(payload)
    assert restored.to_dict() == state.to_dict()
    assert restored.fingerprint() == state.fingerprint()
    # The join secret never enters the document: rotating the key cannot
    # move the fingerprint (the legacy single-key design, kept).
    for net in payload["tailnets"]:
        assert "auth_key" not in net
    rotated = _resolve(
        {
            **BASE,
            "ENABLE_HEADSCALE": "true",
            "TAILNETS": "personal,hosted",
            "TAILNET_PERSONAL_AUTH_KEY": "tskey-ROTATED",
            "TAILNET_PERSONAL_HOSTNAME": "box-p",
            "TAILNET_HOSTED_MODE": "hosted",
            "TAILNET_HOSTED_CONTROL_PLANE": "false",
        }
    )
    assert rotated.fingerprint() == state.fingerprint()


def test_legacy_doc_without_the_key_synthesizes_the_same_list() -> None:
    state = _resolve(
        {
            **BASE,
            "ENABLE_TAILSCALE": "true",
            "TAILSCALE_AUTH_KEY": "tskey-x",
            "TAILSCALE_HOSTNAME": "box-1",
        }
    )
    payload = state.to_dict()
    del payload["tailnets"]  # a document written before ADR 0036
    restored = DesiredState.from_dict(payload)
    # No phantom delta for a converged box: the legacy mirrors synthesize
    # an equivalent list (auth_key never rides the doc, so it is None on
    # the synthesis side and excluded from the comparison by design).
    assert restored.to_dict() == state.to_dict()
    assert restored.fingerprint() == state.fingerprint()


def test_mirror_drift_is_rejected() -> None:
    state = _resolve(
        {
            **BASE,
            "ENABLE_TAILSCALE": "true",
            "TAILSCALE_AUTH_KEY": "tskey-x",
            "TAILSCALE_HOSTNAME": "box-1",
        }
    )
    payload = state.to_dict()
    payload["tailscale_hostname"] = "other-name"
    with pytest.raises(StateValidationError, match="must mirror"):
        DesiredState.from_dict(payload)
    from dataclasses import replace

    with pytest.raises(StateValidationError, match="must mirror"):
        replace(state, tailscale_hostname="other-name")


def _hosted_only_state() -> DesiredState:
    return _resolve(
        {
            **BASE,
            "ENABLE_HEADSCALE": "true",
            "TAILNETS": "hosted",
            "TAILNET_HOSTED_MODE": "hosted",
        }
    )


def test_hosted_only_posture_keeps_the_phase_and_disables_the_mirror() -> None:
    state = _hosted_only_state()
    assert state.enable_tailscale is False  # mirror: "has a join"
    assert "tailscale" in applicable_phases_for(state)
    assert state.tailnets[0].hostname == "wizard-stack-hosted"


# -- cage posture ----------------------------------------------------------------


def test_cage_posture_legacy_join_is_tailscale0_allow() -> None:
    posture = cage_posture(
        {
            **BASE,
            "ENABLE_TAILSCALE": "true",
            "TAILSCALE_HOSTNAME": "box-1",
            "TAILSCALE_AUTH_KEY": "k",
        },
        stack_name="s",
    )
    assert posture.tailscale_enabled is True
    assert posture.tailscale0_control_plane is True
    assert posture.tailnet_ifaces == ()


def test_cage_posture_splits_lanes_per_toggle() -> None:
    from dokploy_wizard.tailscale.netns import net_names

    posture = cage_posture(
        {
            **BASE,
            "ENABLE_HEADSCALE": "true",
            "TAILNETS": "personal,quiet,hosted",
            "TAILNET_PERSONAL_AUTH_KEY": "k",
            "TAILNET_QUIET_CONTROL_PLANE": "false",
            "TAILNET_HOSTED_MODE": "hosted",
            "TAILNET_HOSTED_CONTROL_PLANE": "false",
        },
        stack_name="s",
    )
    assert posture.tailscale_enabled is True
    assert posture.tailscale0_control_plane is True  # first join carries it
    # The non-host-daemon nets appear as their veth endpoints, toggles intact.
    assert posture.tailnet_ifaces == (
        (net_names("quiet").veth_host, False),
        (net_names("hosted").veth_host, False),
    )


def _deny_shells(commands: tuple[tuple[str, ...], ...]) -> list[str]:
    return [cmd[2] for cmd in commands if cmd[:2] == ("sh", "-c")]


def test_ufw_pre_enable_renders_the_per_interface_posture() -> None:
    commands = ufw_pre_enable_commands(
        tailscale_enabled=True,
        tailscale0_control_plane=False,
        tailnet_ifaces=(("v-aaa111h", True), ("v-bbb222h", False)),
    )
    flat = [tuple(cmd) for cmd in commands]
    assert ("ufw", "allow", "in", "on", "tailscale0") not in flat
    assert ("ufw", "allow", "in", "on", "v-aaa111h") in flat
    assert ("ufw", "allow", "in", "on", "v-bbb222h") not in flat
    shells = _deny_shells(commands)
    # tailscale0 and v-bbb222h each get the guarded trio.
    assert len(shells) == 6
    assert any(r"on tailscale0( \(v6\))?\s+DENY" in s for s in shells)
    assert any(r"on v-bbb222h( \(v6\))?\s+DENY" in s for s in shells)
    # Box-measured (ADR 0036 addendum): `ufw status` prints the interface in
    # the To column — `22/tcp on tailscale0     DENY   Anywhere` — so a guard
    # written as `DENY IN … <iface>$` never matched and re-inserted the trio
    # on every apply.
    assert not any("DENY IN[[:space:]]+" in s for s in shells)
    assert all("ufw insert 1 deny" in s for s in shells)
    # Lockout-safe ordering survives: enable lands last.
    assert flat[-1] == ("ufw", "--force", "enable")


def test_ufw_pre_enable_legacy_call_shape_is_unchanged() -> None:
    commands = ufw_pre_enable_commands(tailscale_enabled=True)
    assert ("ufw", "allow", "in", "on", "tailscale0") in commands
    assert not _deny_shells(commands)


def test_deny_commands_are_port_scoped_guarded_inserts() -> None:
    rules = tailnet_management_deny_commands(iface="v-xyz999h")
    assert len(rules) == 3
    for port, rule in zip((22, 3000, 8124), rules, strict=True):
        assert rule[0:2] == ("sh", "-c")
        assert f"port {port} proto tcp" in rule[2]
        assert "ufw insert 1 deny" in rule[2]


# The reference box's own ``ufw status`` (2026-12-17), quoted verbatim apart
# from whitespace: the interface rides the To column, and the plain listing
# prints ``DENY`` where ``ufw status numbered`` prints ``DENY IN``. Both the
# apply guard and the drift probe must match THIS shape.
BOX_UFW_STATUS = """Status: active

To                         Action      From
--                         ------      ----
22/tcp                     LIMIT       Anywhere
22/tcp on tailscale0       DENY        Anywhere
3000/tcp on tailscale0     DENY        Anywhere
8124/tcp on tailscale0     DENY        Anywhere
8124/tcp (v6) on tailscale0 DENY        Anywhere (v6)
Anywhere on v-4ca5c7h      ALLOW       Anywhere
80/tcp                     ALLOW       Anywhere
443/tcp                    ALLOW       Anywhere
443/udp                    ALLOW       Anywhere
"""

BOX_UFW_STATUS_BLANKET = """Status: active

To                         Action      From
--                         ------      ----
22/tcp                     LIMIT       Anywhere
Anywhere on tailscale0     ALLOW       Anywhere
Anywhere (v6) on tailscale0 ALLOW       Anywhere (v6)
80/tcp                     ALLOW       Anywhere
443/tcp                    ALLOW       Anywhere
443/udp                    ALLOW       Anywhere
"""


def test_iface_probes_match_the_measured_ufw_rendering() -> None:
    for port in (22, 3000, 8124):
        assert ufw_status_has_iface_deny(BOX_UFW_STATUS, "tailscale0", port)
    assert not ufw_status_has_iface_deny(BOX_UFW_STATUS_BLANKET, "tailscale0", 22)
    assert not ufw_status_has_iface_deny(BOX_UFW_STATUS, "tailscale1", 22)
    assert ufw_status_has_iface_allow(BOX_UFW_STATUS_BLANKET, "tailscale0")
    assert not ufw_status_has_iface_allow(BOX_UFW_STATUS, "tailscale0")


def test_deny_guard_greps_the_measured_shape_not_the_numbered_one() -> None:
    # One shape, two consumers: the guard that decides whether to insert must
    # match what the drift probe parses, or every cage re-apply would pile a
    # fresh deny trio on the box (the pre-fix guard's `DENY IN … <iface>$` read
    # `ufw status numbered` off a plain `ufw status` and never matched).
    for rule in tailnet_management_deny_commands(iface="tailscale0"):
        guard = rule[2].split("||")[0]
        assert "on tailscale0" in guard
        assert r"\s+DENY" in guard
        assert "DENY IN" not in guard


# -- modify classifier ---------------------------------------------------------------


def _plan_for(existing: dict[str, str], requested: dict[str, str]) -> LifecyclePlan:
    existing_raw, requested_raw = _raw(existing), _raw(requested)
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)
    return classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=("preflight", "dokploy_bootstrap", "networking", "shared_core",
                             "tailscale"),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )


def test_control_plane_toggle_flip_replans_the_tailscale_phase() -> None:
    existing = {
        **BASE,
        "ENABLE_TAILSCALE": "true",
        "TAILSCALE_AUTH_KEY": "tskey-x",
        "TAILSCALE_HOSTNAME": "box-1",
    }
    requested = {
        **BASE,
        "ENABLE_HEADSCALE": "true",
        "TAILNETS": "tailscale,hosted",
        "TAILNET_TAILSCALE_AUTH_KEY": "tskey-x",
        "TAILNET_TAILSCALE_HOSTNAME": "box-1",
        "TAILNET_TAILSCALE_CONTROL_PLANE": "false",
        "TAILNET_HOSTED_MODE": "hosted",
    }
    plan = _plan_for(existing, requested)
    assert plan.mode == "modify"
    assert not any("Unsupported" in reason for reason in plan.reasons)
    assert "tailscale" in plan.phases_to_run
    assert "headscale" in plan.phases_to_run


def test_rotating_a_join_key_still_replans_tailscale_only() -> None:
    existing = {
        **BASE,
        "TAILNETS": "personal",
        "TAILNET_PERSONAL_AUTH_KEY": "tskey-old",
        "TAILNET_PERSONAL_HOSTNAME": "box-p",
    }
    requested = dict(existing, TAILNET_PERSONAL_AUTH_KEY="tskey-new")
    plan = _plan_for(existing, requested)
    assert plan.mode == "modify"
    # The standing Access sweep folds behind every real modify (ADR 0029).
    assert plan.phases_to_run == ("tailscale", "cloudflare_access")


# -- policy-lane knobs (ADR 0036 addendum) -----------------------------------------


def test_per_net_policy_knobs_resolve_default_and_round_trip() -> None:
    nets = resolve_tailnets(
        {
            **BASE,
            "ENABLE_HEADSCALE": "true",
            "TAILNETS": "hosted",
            "TAILNET_HOSTED_MODE": "hosted",
        },
        stack_name="wizard-stack",
    )
    (plain,) = nets
    # The stored default mirrors the documented one, and both knobs stay out
    # of the env writer and the state document when untouched.
    assert plain.ssh_users == ("root",) and plain.policy_json is None
    assert "TAILNET_HOSTED_SSH_USERS" not in tailnet_env_lines(nets)
    assert "ssh_users" not in plain.to_dict() and "policy_json" not in plain.to_dict()

    nets = resolve_tailnets(
        {
            **BASE,
            "ENABLE_HEADSCALE": "true",
            "TAILNETS": "hosted",
            "TAILNET_HOSTED_MODE": "hosted",
            "TAILNET_HOSTED_SSH_USERS": "admin,root,admin",
            "TAILNET_HOSTED_POLICY_JSON": '{"acls": [{"action": "accept", "src": ["*"],'
            ' "dst": ["*:*"]}]}',
        },
        stack_name="wizard-stack",
    )
    (knobbed,) = nets
    assert knobbed.ssh_users == ("admin", "root")  # csv lane: dedup + sorted
    assert json.loads(str(knobbed.policy_json))["acls"]
    values = tailnet_env_lines(nets)
    assert values["TAILNET_HOSTED_SSH_USERS"] == "admin,root"
    again = resolve_tailnets(
        {**BASE, "ENABLE_HEADSCALE": "true", **values}, stack_name="wizard-stack"
    )
    assert [net.to_dict() for net in again] == [net.to_dict() for net in nets]
    # The state document carries both knobs verbatim and rebuilds equal.
    doc = json.loads(json.dumps(knobbed.to_dict()))
    assert Tailnet.from_dict(doc) == knobbed
