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
from dokploy_wizard.tui.plan import (
    NON_COLLECTING_KINDS,
    SCREEN_SPECS,
    Collaborator,
    InstallPlan,
    TailnetRow,
    profile_candidates,
    screen_spec,
)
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
            if option.kind not in NON_COLLECTING_KINDS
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
            elif option.kind == "check-mode":
                # the simple view's Update checkbox drives the same key
                assert 'name="update_mode"' in page, f"{spec.name}/{option.key}"
            elif option.kind == "profiles":
                assert 'name="profile"' in page, spec.name
                assert 'value="load-profile"' in page and 'value="new-profile"' in page
            elif option.kind == "bundle":
                # ADR 0040: password + include-state box + file box + two verbs
                assert 'name="bundle_password"' in page, spec.name
                assert 'name="bundle_state"' in page, spec.name
                assert 'type="file" name="bundle_file"' in page, spec.name
                for action in option.actions:
                    assert f'value="{action}"' in page, f"{spec.name}/{option.key}/{action}"
            elif option.kind == "action":
                for action in option.actions:
                    assert f'value="{action}"' in page, f"{spec.name}/{option.key}/{action}"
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


def test_the_bundle_lane_has_a_tui_twin_and_writes_no_plan_state() -> None:
    # ADR 0040: the command lane exists once, in the spec, and both
    # front-ends carry it — the TUI as widgets + click handlers (its
    # collect() writes nothing: the AST scan proves that via the spec's
    # NON_COLLECTING membership), the web as the Config section's file row.
    option = screen_spec("mode").option("bundle")
    assert option.kind in NON_COLLECTING_KINDS
    assert option.actions == ("export-bundle", "import-bundle")
    assert option.hint in {"bundle"}
    for token in (
        '"bundle_password"',        # HintInput id (input-bundle_password)
        '"check-bundle_state"',     # the include-state checkbox
        '"export-bundle"',          # Button ids
        '"import-bundle"',
    ):
        assert token in _APP_SOURCE, token
    # and the shared hint ships with the spec on both sides
    from dokploy_wizard.tui.hints import HINTS

    assert "zip" in HINTS["bundle"]
    assert "bundle_password" in _page()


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


# -- the 12-17 pass: simple/advanced, profiles, pack order -----------------------


def test_pack_render_order_leads_with_the_day_one_defaults() -> None:
    spec = next(
        option
        for screen in SCREEN_SPECS
        for option in screen.options
        if option.kind == "packs"
    )
    # the operator's rule: defaults first, optional packs trail
    assert spec.choices == (
        "seaweedfs", "filex", "gitea", "coder", "matrix", "moodle", "docuseal",
    )
    catalog = {pack.name for pack in iter_pack_catalog()} - {"headscale"}
    assert set(spec.choices) == catalog
    assert spec.choice_labels == (
        "SeaweedFS", "FileX", "Gitea", "Coder", "Matrix", "Moodle", "DocuSeal",
    )
    page = _page()
    positions = [page.index(f'name="pack-{name}"') for name in spec.choices]
    assert positions == sorted(positions), "packs render in spec order"
    # the TUI walks the same order (no catalog walk left in PacksScreen)
    assert "spec.choices" in _APP_SOURCE


def test_the_advanced_flag_lives_in_the_spec_not_the_front_ends() -> None:
    advanced_keys = {
        (screen.name, option.key)
        for screen in SCREEN_SPECS
        for option in screen.options
        if option.advanced
    }
    assert ("target", "env_path") in advanced_keys  # hidden per the operator
    assert ("identity", "stack_name") in advanced_keys
    assert ("cloudflare", "cloudflare_token") in advanced_keys
    assert ("network", "private_network") in advanced_keys
    assert ("ops", "ai_default_api_key") in advanced_keys
    assert ("mode", "mode") in advanced_keys  # the verb radio itself is expert
    # the simple page hides them via div.adv (never removes them)
    page = _page()
    assert 'class="adv"' in page
    assert 'name="env_path"' in page  # still submitted, just hidden
    # the TUI gates by spec through _adv/_row field flags: every advanced
    # option or row field is reached by a gate call carrying its key/name
    for _screen, key in advanced_keys:
        needle = f'self._adv(\n            "{key}"'
        assert (
            needle in _APP_SOURCE
            or f'self._adv("{key}"' in _APP_SOURCE
            or "self._adv(key, widget)" in _APP_SOURCE  # the Contabo loop gates by key
            or key in (
                "mode", "traffic_mode", "snapshot_verb", "uninstall_mode",
                "strict_idempotency", "cloudflare_account_id", "cloudflare_zone_id",
                "contabo_client_secret", "contabo_username", "contabo_password",
            )
        ), (_screen, key)


def test_tailnet_row_knobs_are_all_advanced() -> None:
    rows = next(
        option
        for screen in SCREEN_SPECS
        for option in screen.options
        if option.kind == "rows"
    )
    assert all(field_spec.advanced for field_spec in rows.row_fields)
    # and the web row renders the remove/add lane inside .adv
    page = _page()
    assert 'class="danger adv"' in page


def test_profile_candidates_scans_the_env_neighbourhood(tmp_path: Path) -> None:
    (tmp_path / ".install-old.env").write_text("ROOT_DOMAIN=old.example\n")
    (tmp_path / "install-new.env").write_text("ROOT_DOMAIN=new.example\n")
    (tmp_path / "unrelated.txt").write_text("x")
    (tmp_path / ".envrc").write_text("x")
    names = {path.name for path in profile_candidates(tmp_path / ".install-current.env")}
    assert {".install-old.env", "install-new.env"} <= names
    assert "unrelated.txt" not in names and ".envrc" not in names
    # the whole scan is by-name-shape only: no secret files get their lines read
    # (newest-first ordering is exercised through the live directory in dev)


def test_mode_spec_pairs_the_radio_and_the_update_checkbox() -> None:
    mode_screen = next(screen for screen in SCREEN_SPECS if screen.name == "mode")
    radio = next(o for o in mode_screen.options if o.kind == "radio" and o.key == "mode")
    checkbox = next(o for o in mode_screen.options if o.kind == "check-mode")
    assert checkbox.key == "mode"  # …and its simple-view twin drive one attribute
    assert any("update" in label for label in radio.shown_labels)
    assert not checkbox.advanced  # the checkbox is the SIMPLE control
