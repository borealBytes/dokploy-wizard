# ADR 0039: the web form's collect lane mirrors every TUI collect() rule,
# tested without a socket.

from __future__ import annotations

from pathlib import Path
from typing import Any

from dokploy_wizard.tui.plan import Collaborator, InstallPlan, TailnetRow
from dokploy_wizard.webui.form import apply_form, confirmation_prompts, redirect_for


def _form(**fields: Any) -> dict[str, list[str]]:
    """Encode like the browser: scalars as one-item lists, bools as presence."""
    out: dict[str, list[str]] = {}
    for key, value in fields.items():
        if value is True:
            out[key] = ["true"]
        elif value is False or value is None:
            continue
        elif isinstance(value, list):
            out[key] = [str(item) for item in value]
        else:
            out[key] = [str(value)]
    return out


def _page(**overrides: Any) -> dict[str, list[str]]:
    base: dict[str, Any] = {
        "action": "collect",
        "token": "t",
        "mode": "install",
        "traffic_mode": "remote",
        "snapshot_verb": "status",
        "uninstall_mode": "retain",
        "private_network": "headscale",
        "row_count": "1",
        "tailnet0id": "headscale",
        "tailnet0mode": "hosted",
        "tailnet0cp": True,
        "tailnet0label": "Hosted tailnet",
        "tailnet0hostname": "",
        "tailnet0key": "",
        "tailnet0tags": "",
        "pack-seaweedfs": True,
        "pack-coder": True,
        "pack-gitea": True,
        "host": "203.0.113.10",
        "ssh_user": "root",
        "ssh_password": "",
        "remote_path": "/root/dokploy-wizard",
        "env_path": ".install.env",
        "root_domain": "example.com",
        "stack_name": "",
        "dokploy_subdomain": "dokploy",
        "dokploy_admin_email": "admin@example.com",
        "dokploy_admin_password": "",
        "cloudflare_token": "",
        "cloudflare_account_id": "",
        "cloudflare_zone_id": "",
        "ai_default_api_key": "",
        "alert_email": "",
        "contabo_client_id": "",
        "contabo_client_secret": "",
        "contabo_username": "",
        "contabo_password": "",
    }
    base.update(overrides)
    return _form(**base)


def test_apply_form_writes_every_simple_option() -> None:
    plan = InstallPlan()
    action = apply_form(
        plan,
        _page(
            mode="proof",
            strict_idempotency=True,
            root_domain="EXAMPLE.com",
            dokploy_admin_password="typed",
            cloudflare_token="cf",
            cloudflare_account_id="acct",
            alert_email="ops@example.com",
            ai_default_api_key="sk-key",
            snapshot_opt_out=True,
            contabo_client_id="cid",
        ),
    )
    assert action == "collect"
    assert plan.mode == "proof"
    assert plan.strict_idempotency is True
    assert plan.root_domain == "example.com"  # lowercased, like the TUI
    assert plan.dokploy_admin_password == "typed"
    assert plan.cloudflare_token == "cf"
    assert plan.alert_email == "ops@example.com"
    assert plan.ai_default_api_key == "sk-key"
    assert plan.snapshot_opt_out is True
    assert plan.contabo_client_id == "cid"


def test_blank_secrets_never_erase_hydrated_values(tmp_path: Path) -> None:
    plan = InstallPlan(
        ssh_password="rootpw",
        cloudflare_token="cf",
        dokploy_admin_password="adm",
        ai_default_api_key="sk",
        contabo_client_secret="sec",
        contabo_password="pw",
    )
    apply_form(plan, _page(ssh_password="", cloudflare_token="", dokploy_admin_password=""))
    assert plan.ssh_password == "rootpw"
    assert plan.cloudflare_token == "cf"
    assert plan.dokploy_admin_password == "adm"
    assert plan.ai_default_api_key == "sk"
    apply_form(plan, _page(ssh_password="rotted", cloudflare_token="new-cf"))
    assert plan.ssh_password == "rotted"
    assert plan.cloudflare_token == "new-cf"


def test_empty_answers_fall_back_to_the_documented_defaults() -> None:
    plan = InstallPlan(ssh_user="root", remote_path="/opt/x", dokploy_subdomain="panel")
    apply_form(plan, _page(ssh_user="", remote_path="", dokploy_subdomain=""))
    assert plan.ssh_user == "root"
    assert plan.remote_path == "/root/dokploy-wizard"
    assert plan.dokploy_subdomain == "dokploy"


def test_pack_set_rebuilds_and_headscale_rides_the_hosted_row() -> None:
    plan = InstallPlan(packs={"seaweedfs", "coder", "gitea", "headscale", "moodle"})
    apply_form(
        plan,
        _page(
            **{"pack-seaweedfs": True, "pack-coder": False, "pack-gitea": False,
               "pack-moodle": False, "pack-filex": False, "pack-docuseal": False,
               "pack-matrix": False}
        ),
    )
    assert plan.packs == {"seaweedfs", "headscale"}  # hosted row keeps headscale
    plan2 = InstallPlan(packs={"seaweedfs", "headscale"})
    plan2.private_network = "tailscale"
    apply_form(
        plan2,
        _page(
            private_network="tailscale",
            row_count="1",
            tailnet0id="ts",
            tailnet0mode="join",
            tailnet0cp=True,
            **{"pack-seaweedfs": True},
        ),
    )
    assert "headscale" not in plan2.packs  # no hosted row -> no headscale


def test_network_radio_change_resets_rows_and_carries_typed_credentials() -> None:
    plan = InstallPlan()
    plan.set_tailnets(
        [
            TailnetRow(
                net_id="headscale",
                mode="hosted",
                label="Hosted tailnet",
                control_plane=True,
                ssh_users="root,admin",  # unrendered knob (ADR 0036)
                policy_json='{"a":1}',
            )
        ]
    )
    apply_form(plan, _page(private_network="both"))
    modes = sorted(row.mode for row in plan.tailnets)
    assert modes == ["hosted", "join"]
    hosted = next(row for row in plan.tailnets if row.mode == "hosted")
    assert hosted.ssh_users == "root,admin"  # carried by index, not dropped
    assert hosted.policy_json == '{"a":1}'


def test_row_edits_and_add_remove_actions() -> None:
    plan = InstallPlan()
    plan.set_tailnets([TailnetRow(net_id="a", mode="join", control_plane=True)])
    apply_form(
        plan,
        _page(
            private_network="tailscale",
            action="add-hosted",
            row_count="1",
            tailnet0id="a",
            tailnet0mode="join",
            tailnet0cp=True,
            tailnet0key="tskey-1",
        ),
    )
    assert [row.mode for row in plan.tailnets] == ["join", "hosted"]
    assert plan.tailnets[1].net_id == "headscale"
    apply_form(
        plan,
        _page(
            private_network="tailscale",
            action="remove-0",
            row_count="2",
            tailnet0id="a",
            tailnet0mode="join",
            tailnet0cp=True,
            tailnet0key="tskey-1",
            tailnet1id="headscale",
            tailnet1mode="hosted",
            tailnet1cp=True,
        ),
    )
    assert [row.net_id for row in plan.tailnets] == ["headscale"]


def test_blank_row_key_keeps_the_hydrated_auth_key() -> None:
    plan = InstallPlan()
    plan.set_tailnets(
        [TailnetRow(net_id="ts", mode="join", control_plane=True, auth_key="tskey-keep")]
    )
    plan.private_network = "tailscale"
    apply_form(
        plan,
        _page(
            private_network="tailscale",
            row_count="1",
            tailnet0id="ts",
            tailnet0mode="join",
            tailnet0cp=True,
            tailnet0key="",
        ),
    )
    assert plan.tailnets[0].auth_key == "tskey-keep"


def test_add_join_avoids_taken_ids() -> None:
    plan = InstallPlan()
    plan.private_network = "tailscale"
    plan.set_tailnets([TailnetRow(net_id="tailnet", mode="join", control_plane=True)])
    apply_form(
        plan,
        _page(
            private_network="tailscale",
            action="add-join",
            row_count="1",
            tailnet0id="tailnet",
            tailnet0mode="join",
            tailnet0cp=True,
        ),
    )
    assert [row.net_id for row in plan.tailnets] == ["tailnet", "tailnet-2"]


def test_roster_add_and_replace_and_remove() -> None:
    plan = InstallPlan()
    apply_form(
        plan, _page(action="add-collaborator", collaborators="Ana", collaborator_password="pw")
    )
    assert plan.collaborators == [Collaborator(login="ana", password="pw")]
    apply_form(plan, _page(action="add-collaborator", collaborators="ana"))
    assert plan.collaborators == [Collaborator(login="ana", password="")]
    apply_form(plan, _page(action="remove-collaborator"))
    assert plan.collaborators == []


def test_confirmation_prompts_mirror_the_tui_gate() -> None:
    plan = InstallPlan(root_domain="example.com")
    plan.uninstall_mode = "retain"
    assert len(confirmation_prompts(plan)) == 1
    plan.uninstall_mode = "destroy"
    prompts = confirmation_prompts(plan)
    assert len(prompts) == 3 and "example-com" in prompts[2]


# -- ADR 0039 12-17 pass: the Update checkbox, the view toggle, the profiles lane --


def test_update_checkbox_drives_mode_and_advanced_is_view_state() -> None:
    # mypy keeps literal-narrowing of ``plan.mode``/``plan.advanced`` across
    # the mutating apply_form calls (attribute refinements are not reset by
    # function calls), which makes a later different verb read as unreachable
    # — these helpers hand back the declared types and keep the asserts honest.
    def mode_of(target: InstallPlan) -> str:
        return target.mode

    def advanced_of(target: InstallPlan) -> bool:
        return target.advanced

    plan = InstallPlan()
    apply_form(plan, _page(page_epoch="1", mode="install", update_mode=True, advanced=True))
    assert mode_of(plan) == "modify"
    assert advanced_of(plan) is True
    apply_form(plan, _page(page_epoch="1", mode="install", update_mode=False, advanced=True))
    assert mode_of(plan) == "install"
    apply_form(plan, _page(mode="install", advanced=False))
    assert advanced_of(plan) is False
    # unticked with the box absent entirely still means fresh install
    apply_form(plan, _page(page_epoch="1", mode="modify", update_mode=False))
    assert mode_of(plan) == "install"


def test_the_advanced_radio_outranks_the_update_checkbox() -> None:
    plan = InstallPlan()
    apply_form(plan, _page(mode="proof", update_mode=True))
    assert plan.mode == "proof"
    apply_form(plan, _page(mode="uninstall", update_mode=True))
    assert plan.mode == "uninstall"
    # but install/modify on the radio are only the checkbox's display state
    apply_form(plan, _page(page_epoch="1", mode="modify", update_mode=False))
    assert plan.mode == "install"


def test_profile_actions_do_not_second_guess_the_mode() -> None:
    plan = InstallPlan(mode="snapshot")
    apply_form(plan, _page(action="load-profile", mode="install", update_mode=True))
    assert plan.mode == "snapshot"  # the loader sets the verb; collect defers
    apply_form(plan, _page(action="new-profile", mode="install"))
    assert plan.mode == "snapshot"
    # the profiles select itself writes no plan attribute
    assert not hasattr(plan, "profile")


def test_native_submit_wins_over_the_hidden_collect_default() -> None:
    """The codespace-drive regression (ADR 0039 12-18, corrected same day).

    A real browser posts BOTH the hidden ``action=collect`` default and the
    clicked button's value — and Chromium orders the entries by DOCUMENT
    position, not "submitter last" (measured against the live page: the old
    DOM put the hidden after every button, so the posted pairs were
    ``[save, collect]`` and a last-wins read STILL resolved to a silent
    collect). Precedence is layout-proof: any concrete verb beats the
    default; among several concrete verbs the last wins.
    """
    # the real browser's order with the hidden AFTER the button (old DOM)
    plan = InstallPlan()
    action = apply_form(plan, _page(action=["save", "collect"], root_domain="example.com"))
    assert action == "save"

    # and the order with the hidden FIRST (new DOM, render.py pins it)
    plan_b = InstallPlan()
    assert apply_form(plan_b, _page(action=["collect", "save"])) == "save"

    # any named verb beats the hidden default, not just save/run
    plan2 = InstallPlan()
    action2 = apply_form(plan2, _page(action=["collect", "add-collaborator"]))
    assert action2 == "add-collaborator"

    # the refresh button posts the default twice: still a plain collect
    plan_c = InstallPlan()
    assert apply_form(plan_c, _page(action=["collect", "collect"])) == "collect"

    # single-value posts (unit-test shape, draft-replay shape) keep working
    plan3 = InstallPlan()
    assert apply_form(plan3, _page(action="run")) == "run"
    assert apply_form(plan3, _page()) == "collect"


def test_lane_backed_actions_redirect_to_their_screen() -> None:
    """The 12-18 drive: a pair click dumped the operator at the page top and
    the consent link streamed below the fold — the PRG redirect now carries
    the anchor of the screen that owns the lane."""
    assert redirect_for("pair") == "/#screen-cloudflare"
    assert redirect_for("pair-recheck") == "/#screen-cloudflare"
    assert redirect_for("claim-0") == "/#screen-network"
    assert redirect_for("run") == "/#screen-review"
    assert redirect_for("status") == "/#screen-review"
    # plain writes keep the top-of-page landing (the flash lives there)
    assert redirect_for("save") == "/"
    assert redirect_for("export-bundle") == "/"
    assert redirect_for("collect") == "/"
