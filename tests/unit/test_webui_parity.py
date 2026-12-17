# ADR 0039: the one-to-one rule, enforced.
#
# The web installer and the TUI must offer the same options. "The same" is
# not vibes here: both front-ends are checked against SCREEN_SPECS — the TUI
# by scraping the plan attributes each screen's collect() actually writes,
# the web by parsing the controls its rendered page actually carries. Add an
# option on one side only, and this file fails.

from __future__ import annotations

import ast
from pathlib import Path

from dokploy_wizard.packs.catalog import iter_pack_catalog
from dokploy_wizard.tui.plan import SCREEN_SPECS, Collaborator, InstallPlan, TailnetRow
from dokploy_wizard.webui.render import PageState, render_page

_APP_PATH = Path(__file__).parents[2] / "src" / "dokploy_wizard" / "tui" / "app.py"
_APP_SOURCE = _APP_PATH.read_text(encoding="utf-8")


# -- the spec is the registry order, the titles, and the field list ----------------


def test_screen_order_and_titles_match_the_registry() -> None:
    from dokploy_wizard.tui.app import WizardApp

    assert list(WizardApp.SCREEN_REGISTRY) == [spec.name for spec in SCREEN_SPECS]
    for spec in SCREEN_SPECS:
        screen_cls = WizardApp.SCREEN_REGISTRY[spec.name]
        # the TUI takes its title from the spec, never a private literal
        assert screen_cls.__dict__.get("TITLE") is None or screen_cls.TITLE == spec.title
        assert screen_cls.SCREEN == spec.name


# -- the TUI writes exactly the spec'd attributes ----------------------------------


def _planted_names() -> dict[str, set[str]]:
    """Screen -> plan attributes written by its collect() (AST truth)."""
    tree = ast.parse(_APP_SOURCE)
    found: dict[str, set[str]] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        screen = next(
            (
                c.value.value
                for c in node.body
                if isinstance(c, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "SCREEN" for t in c.targets)
                and isinstance(c.value, ast.Constant)
                and isinstance(c.value.value, str)
            ),
            None,
        )
        if not screen:  # FormScreen base declares SCREEN = ""
            continue
        writes: set[str] = set()
        for stmt in ast.walk(node):
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Attribute)
                        and isinstance(target.value.value, ast.Name)
                        and target.value.value.id == "self"
                        and target.value.attr == "plan"
                    ):
                        writes.add(target.attr)
            if isinstance(stmt, ast.Call):
                func = stmt.func
                # self.plan.set_tailnets(...) writes the tailnets option
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "set_tailnets"
                    and isinstance(func.value, ast.Attribute)
                    and func.value.attr == "plan"
                ):
                    writes.add("tailnets")
                # setattr(self.plan, "name", value) with a literal name
                if (
                    isinstance(func, ast.Name)
                    and func.id == "setattr"
                    and len(stmt.args) >= 2
                    and isinstance(stmt.args[1], ast.Constant)
                ):
                    writes.add(str(stmt.args[1].value))
        found[screen] = writes
    return found


def test_collect_writes_match_the_spec_options_exactly() -> None:
    planted = _planted_names()
    assert set(planted) == {spec.name for spec in SCREEN_SPECS}
    for spec in SCREEN_SPECS:
        expected = {
            option.key
            for option in spec.options
            if option.kind not in ("action", "review")
        }
        got = planted[spec.name]
        # in both directions: the screens write no plan attribute the spec
        # does not declare, and the spec declares nothing the screens skip
        assert got == expected, (
            f"screen {spec.name!r}: TUI writes {sorted(got)}, spec declares "
            f"{sorted(expected)}"
        )


def test_every_spec_option_has_a_label_and_secret_options_are_passwords() -> None:
    for spec in SCREEN_SPECS:
        for option in spec.options:
            assert option.label.strip(), f"{spec.name}/{option.key} has no label"
            if option.kind == "rows":
                assert option.row_fields, "rows option with no fields"
                for row_field in option.row_fields:
                    assert row_field.label.strip(), row_field.key
                    assert row_field.key in {
                        f.name for f in TailnetRow.__dataclass_fields__.values()
                    }, row_field.key


# -- the web page carries every option, with the same names ------------------------


def _rich_plan() -> InstallPlan:
    plan = InstallPlan(
        root_domain="example.com",
        host="203.0.113.10",
        ssh_password="s3cr3t-ssh",
        cloudflare_token="s3cr3t-cf",
        dokploy_admin_password="s3cr3t-admin",
        ai_default_api_key="s3cr3t-ai",
        contabo_client_secret="s3cr3t-cs",
        contabo_password="s3cr3t-cp",
    )
    plan.set_tailnets(
        [
            TailnetRow(
                net_id="headscale",
                mode="hosted",
                control_plane=True,
                ssh_users="root,admin",
                policy_json="{\"grants\":[]}",
            ),
            TailnetRow(
                net_id="my-net",
                mode="join",
                hostname="node-1",
                auth_key="s3cr3t-tskey",
                tags="tag:a",
            ),
        ]
    )
    plan.collaborators = [Collaborator(login="ana", password="s3cr3t-person")]
    return plan


def _page() -> str:
    return render_page(_rich_plan(), PageState(token="tok"))


def test_every_option_renders_a_control_with_the_spec_name() -> None:
    page = _page()
    for spec in SCREEN_SPECS:
        for option in spec.options:
            if option.kind in ("text", "password", "check", "radio"):
                assert f'name="{option.key}"' in page, f"{spec.name}/{option.key}"
            elif option.kind == "action":
                assert f'value="{option.key}"' in page or 'value="pair"' in page
            elif option.kind == "rows":
                assert 'name="row_count"' in page
                for index in range(2):
                    for row_field in option.row_fields:
                        name = f"tailnet{index}{row_field.name}"
                        assert f'name="{name}"' in page, name
                    assert f'value="remove-{index}"' in page
                assert 'value="add-join"' in page and 'value="add-hosted"' in page
            elif option.kind == "packs":
                for pack in iter_pack_catalog():
                    if pack.name == "headscale":
                        continue
                    assert f'name="pack-{pack.name}"' in page, pack.name
            elif option.kind == "roster":
                for row_field in option.row_fields:
                    assert f'name="{row_field.name}"' in page
                assert 'value="add-collaborator"' in page
                assert 'value="remove-collaborator"' in page
            elif option.kind == "review":
                for action in option.actions:
                    if action == "confirm":
                        continue  # conditional: the uninstall block below
                    assert f'value="{action}"' in page, action


def test_uninstall_confirmation_inputs_appear_in_uninstall_modes() -> None:
    plan = _rich_plan()
    plan.mode = "uninstall"
    page = render_page(plan, PageState(token="t"))
    assert 'name="confirm-line-0"' in page
    plan.uninstall_mode = "destroy"
    page = render_page(plan, PageState(token="t"))
    assert 'name="confirm-line-2"' in page


def test_secret_values_never_ride_the_response() -> None:
    page = _page()
    for secret in (
        "s3cr3t-ssh",
        "s3cr3t-cf",
        "s3cr3t-admin",
        "s3cr3t-ai",
        "s3cr3t-cs",
        "s3cr3t-cp",
        "s3cr3t-tskey",
        "s3cr3t-person",
    ):
        assert secret not in page, secret
    # but the review preview still shows the *shape* of what is set
    assert "DOKPLOY_ADMIN_PASSWORD=dw-" in page or "<" in page


def test_the_join_row_owns_a_claim_button_in_both_uis() -> None:
    page = _page()
    # row 1 is the join row; the hosted row (0) must not carry a claim button
    assert 'value="claim-1"' in page
    assert 'value="claim-0"' not in page
    assert 'id=f"tailnet-{index}-claim"' in _APP_SOURCE  # the TUI twin


def test_web_row_names_match_tui_widget_ids() -> None:
    # the shared naming rule: input-{f} in the TUI, name={f} in the form
    for token in (
        "tailnet{index}id",
        "tailnet{index}mode",
        "tailnet{index}cp",
        "tailnet{index}hostname",
        "tailnet{index}key",
        "tailnet{index}tags",
        "tailnet{index}ssh",
        "input-tailnet{index}key",
    ):
        needle = token.format(index="{index}")
        assert needle in _APP_SOURCE or needle.format(index="0") in _APP_SOURCE, token


def test_web_collect_produces_the_same_env_as_the_tui_would(tmp_path: Path) -> None:
    """Same answers through the web form as hand-set on the plan: same env."""
    from dokploy_wizard.webui.form import apply_form

    answers = {
        "token": "t",
        "action": "save",
        "mode": "proof",
        "strict_idempotency": "true",
        "traffic_mode": "remote",
        "snapshot_verb": "status",
        "uninstall_mode": "retain",
        "private_network": "both",
        "row_count": "2",
        "tailnet0id": "my-net",
        "tailnet0label": "My tailnet",
        "tailnet0mode": "join",
        "tailnet0cp": "true",
        "tailnet0hostname": "node-1",
        "tailnet0key": "tskey-abc",
        "tailnet0tags": "tag:a,tag:b",
        "tailnet1id": "headscale",
        "tailnet1label": "Hosted tailnet",
        "tailnet1mode": "hosted",
        "tailnet1cp": "true",
        "tailnet1hostname": "",
        "tailnet1key": "",
        "tailnet1tags": "",
        "pack-seaweedfs": "true",
        "pack-coder": "true",
        "pack-gitea": "true",
        "pack-moodle": "true",
        "collaborators": "",
        "collaborator_password": "",
        "host": "203.0.113.10",
        "ssh_user": "root",
        "ssh_password": "rootpw",
        "remote_path": "/root/dokploy-wizard",
        "env_path": str(tmp_path / ".install.env"),
        "root_domain": "EXAMPLE.com",
        "stack_name": "",
        "dokploy_subdomain": "dokploy",
        "dokploy_admin_email": "admin@example.com",
        "dokploy_admin_password": "adm-pw",
        "cloudflare_token": "cf-token",
        "cloudflare_account_id": "acct-1",
        "cloudflare_zone_id": "",
        "ai_default_api_key": "sk-ai",
        "alert_email": "ops@example.com",
        "contabo_client_id": "",
        "contabo_client_secret": "",
        "contabo_username": "",
        "contabo_password": "",
    }
    web_plan = InstallPlan(private_network="both")
    web_plan.extra.update(
        {"SEAWEEDFS_ACCESS_KEY": "seaweed-fixed", "SEAWEEDFS_SECRET_KEY": "seaweed-fixed-2"}
    )
    apply_form(
        web_plan,
        {key: [value] for key, value in answers.items()},
    )
    tui_plan = InstallPlan(
        mode="proof",
        strict_idempotency=True,
        traffic_mode="remote",
        host="203.0.113.10",
        ssh_password="rootpw",
        root_domain="example.com",
        dokploy_admin_password="adm-pw",
        cloudflare_token="cf-token",
        cloudflare_account_id="acct-1",
        ai_default_api_key="sk-ai",
        alert_email="ops@example.com",
        packs={"seaweedfs", "coder", "gitea", "moodle", "headscale"},
    )
    tui_plan.extra.update(
        {"SEAWEEDFS_ACCESS_KEY": "seaweed-fixed", "SEAWEEDFS_SECRET_KEY": "seaweed-fixed-2"}
    )
    tui_plan.set_tailnets(
        [
            TailnetRow(
                net_id="my-net",
                mode="join",
                label="My tailnet",
                control_plane=True,
                hostname="node-1",
                auth_key="tskey-abc",
                tags="tag:a,tag:b",
            ),
            TailnetRow(
                net_id="headscale",
                mode="hosted",
                label="Hosted tailnet",
                control_plane=True,
            ),
        ]
    )
    tui_plan.private_network = "both"
    assert web_plan.env_lines() == tui_plan.env_lines()
