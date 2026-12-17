# ADR 0035: the TUI plan is the env-builder contract, tested without a UI.

from __future__ import annotations

from pathlib import Path

import pytest

from dokploy_wizard.state.env import parse_env_file, resolve_desired_state
from dokploy_wizard.tui.hints import HINTS
from dokploy_wizard.tui.plan import Collaborator, InstallPlan, TailnetRow


def _plan(**overrides: object) -> InstallPlan:
    plan = InstallPlan(
        root_domain="example.com",
        host="203.0.113.10",
        ssh_password="rootpw",
        cloudflare_token="cf-token",
        cloudflare_account_id="acct-1",
        dokploy_admin_password="pw-1",
        alert_email="ops@example.com",
        ai_default_api_key="sk-ai",
    )
    plan.extra["SEAWEEDFS_ACCESS_KEY"] = "seaweed-fixed"
    plan.extra["SEAWEEDFS_SECRET_KEY"] = "seaweed-secret-fixed"
    for key, value in overrides.items():
        setattr(plan, key, value)
    return plan


# -- the parity contract ---------------------------------------------------------


def test_plan_builds_the_guided_flow_env_shape() -> None:
    """Same answers as the guided flow -> same env mapping, key for key."""
    plan = _plan()
    plan.collaborators = [Collaborator(login="ana", password="pw"), Collaborator(login="bo")]
    values = plan.build_raw_env().values
    assert values == {
        "STACK_NAME": "example-com",
        "ROOT_DOMAIN": "example.com",
        "DOKPLOY_SUBDOMAIN": "dokploy",
        "DOKPLOY_ADMIN_EMAIL": "admin@example.com",
        "DOKPLOY_ADMIN_PASSWORD": "pw-1",
        "ENABLE_HEADSCALE": "true",
        "ENABLE_TAILSCALE": "false",
        # ADR 0036: the default answer ("hosted tailnet") writes the list
        # model, not the legacy block.
        "TAILNETS": "headscale",
        "TAILNET_HEADSCALE_MODE": "hosted",
        "TAILNET_HEADSCALE_LABEL": "Hosted tailnet",
        "TAILNET_HEADSCALE_CONTROL_PLANE": "true",
        "TAILNET_HEADSCALE_HOSTNAME": "example-com-headscale",
        "CLOUDFLARE_API_TOKEN": "cf-token",
        "CLOUDFLARE_ACCOUNT_ID": "acct-1",
        "PACKS": "coder,filex,gitea,seaweedfs",
        "SEAWEEDFS_ACCESS_KEY": "seaweed-fixed",
        "SEAWEEDFS_SECRET_KEY": "seaweed-secret-fixed",
        "AI_DEFAULT_API_KEY": "sk-ai",
        "WIZARD_ALERT_EMAIL": "ops@example.com",
        "VPS_HOST": "203.0.113.10",
        "VPS_ROOT_PASSWORD": "rootpw",
        "CODER_COLLABORATOR_PASSWORD_ANA": "pw",
        "CODER_COLLABORATOR_PASSWORD_BO": "",  # declared -> stack password (ADR 0016)
    }


def test_write_and_reparses_through_the_real_env_reader(tmp_path: Path) -> None:
    """The TUI writer's output must parse with the wizard's own parser."""
    plan = _plan(env_path=tmp_path / ".install.env")
    path = plan.write_env_file()
    reparsed = parse_env_file(path)
    assert reparsed.values == plan.build_raw_env().values
    assert path.stat().st_mode & 0o777 == 0o600


# -- defaults ---------------------------------------------------------------------


def test_default_pack_selection_is_the_shipped_example() -> None:
    assert sorted(_plan().packs) == ["coder", "filex", "gitea", "seaweedfs"]


def test_admin_password_generates_once_and_survives_rebuild() -> None:
    plan = _plan(dokploy_admin_password="")
    first = plan.build_raw_env().values["DOKPLOY_ADMIN_PASSWORD"]
    assert first.startswith("dw-")
    assert plan.build_raw_env().values["DOKPLOY_ADMIN_PASSWORD"] == first


def test_seaweedfs_credentials_mint_once_per_selection(tmp_path: Path) -> None:
    plan = _plan()
    plan.extra.pop("SEAWEEDFS_ACCESS_KEY")
    plan.extra.pop("SEAWEEDFS_SECRET_KEY")
    first = plan.build_raw_env().values
    second = plan.build_raw_env().values  # rerun over the same plan: no re-mint
    assert first["SEAWEEDFS_ACCESS_KEY"] == second["SEAWEEDFS_ACCESS_KEY"]
    assert first["SEAWEEDFS_ACCESS_KEY"].startswith("seaweed-")


# -- hydration ----------------------------------------------------------------------


def test_round_trip_keeps_unmodeled_keys_verbatim(tmp_path: Path) -> None:
    source = tmp_path / ".install.env"
    source.write_text(
        "ROOT_DOMAIN=example.com\n"
        "STACK_NAME=example-com\n"
        "DOKPLOY_ADMIN_EMAIL=admin@example.com\n"
        "DOKPLOY_ADMIN_PASSWORD=pw-1\n"
        "ENABLE_HEADSCALE=true\n"
        "ENABLE_TAILSCALE=false\n"
        "CLOUDFLARE_API_TOKEN=cf-token\n"
        "CLOUDFLARE_ACCOUNT_ID=acct-1\n"
        "PACKS=coder,gitea,seaweedfs\n"
        "SEAWEEDFS_ACCESS_KEY=seaweed-fixed\n"
        "SEAWEEDFS_SECRET_KEY=seaweed-secret-fixed\n"
        "CASDOOR_SMTP_HOST=mail.example.com\n"  # a key the TUI has no widget for
        "VPS_HOST=203.0.113.10\n",
        encoding="utf-8",
    )
    plan = InstallPlan.from_env_file(source)
    assert plan.root_domain == "example.com"
    assert plan.packs == {"seaweedfs", "coder", "gitea", "headscale"}
    assert plan.host == "203.0.113.10"
    rebuilt = plan.build_raw_env().values
    assert rebuilt["CASDOOR_SMTP_HOST"] == "mail.example.com"  # never dropped
    assert "headscale" not in rebuilt["PACKS"]  # headscale rides the flag
    assert rebuilt["ENABLE_HEADSCALE"] == "true"


def test_legacy_deprecated_flag_coerces_into_packs(tmp_path: Path) -> None:
    source = tmp_path / ".install.env"
    source.write_text(
        "ROOT_DOMAIN=example.com\nENABLE_HEADSCALE=false\nENABLE_TAILSCALE=false\n"
        "ENABLE_GITEA=true\nCLOUDFLARE_API_TOKEN=t\nCLOUDFLARE_ACCOUNT_ID=a\n"
        "DOKPLOY_ADMIN_PASSWORD=p\n",
        encoding="utf-8",
    )
    plan = InstallPlan.from_env_file(source)
    assert "gitea" in plan.packs
    values = plan.build_raw_env().values
    assert "gitea" in values["PACKS"]
    assert "ENABLE_GITEA" not in values  # deprecated alias does not come back


# -- validation -----------------------------------------------------------------------


def test_bare_install_plan_names_every_missing_field() -> None:
    plan = InstallPlan()
    screens = {error.screen for error in plan.validate()}
    assert screens == {"target", "identity", "cloudflare"}
    fields = {error.field for error in plan.validate()}
    assert {"host", "ssh_password", "root_domain", "cloudflare_token"} <= fields


def test_contabo_lane_is_all_four_or_silence() -> None:
    plan = _plan(contabo_client_id="id", contabo_client_secret="secret")
    assert any(error.field == "contabo" for error in plan.validate())
    full = _plan(
        contabo_client_id="id",
        contabo_client_secret="secret",
        contabo_username="sub@example.com",
        contabo_password="pw",
    )
    assert not any(error.field == "contabo" for error in full.validate())
    values = full.build_raw_env().values
    assert values["CONTABO_API_CLIENT_ID"] == "id"
    assert "SNAPSHOT_AUTO_BACKUP" not in values
    opted_out = _plan(
        contabo_client_id="id",
        contabo_client_secret="secret",
        contabo_username="sub@example.com",
        contabo_password="pw",
        snapshot_opt_out=True,
    )
    assert opted_out.build_raw_env().values["SNAPSHOT_AUTO_BACKUP"] == "false"


def test_tailscale_network_swaps_the_flag_block() -> None:
    plan = _plan(private_network="tailscale")
    plan.tailnets = [
        TailnetRow(
            net_id="tailscale",
            mode="join",
            hostname="openmerge",
            auth_key="tskey-1",
            tags="tag:box",
            enable_ssh=True,
        )
    ]
    assert not plan.screen_errors("network")
    values = plan.build_raw_env().values
    assert values["ENABLE_HEADSCALE"] == "false"
    assert values["ENABLE_TAILSCALE"] == "true"
    # ADR 0036: the list keys are the writer; the legacy block never rides.
    assert "TAILSCALE_AUTH_KEY" not in values
    assert values["TAILNETS"] == "tailscale"
    assert values["TAILNET_TAILSCALE_AUTH_KEY"] == "tskey-1"
    assert values["TAILNET_TAILSCALE_HOSTNAME"] == "openmerge"
    assert values["TAILNET_TAILSCALE_ENABLE_SSH"] == "true"
    assert values["TAILNET_TAILSCALE_TAGS"] == "tag:box"


def test_tailscale_without_a_key_is_a_network_error() -> None:
    plan = _plan(private_network="tailscale")
    assert any(
        error.field == "tailnet-0-auth-key" for error in plan.screen_errors("network")
    )


def test_multiple_tailnets_one_hosted_write_the_list_model() -> None:
    # ADR 0036: two joined nets + the box's own hosted net; the control
    # plane rides exactly one of them.
    plan = _plan(private_network="both")
    plan.tailnets = [
        TailnetRow(net_id="personal", mode="join", hostname="box-a", auth_key="tskey-1"),
        TailnetRow(net_id="work", mode="join", hostname="box-b", auth_key="tskey-2"),
        TailnetRow(
            net_id="headscale", mode="hosted", hostname="box-h", control_plane=False
        ),
    ]
    assert not plan.screen_errors("network")
    values = plan.build_raw_env().values
    assert values["TAILNETS"] == "personal,work,headscale"
    assert values["ENABLE_TAILSCALE"] == "true"  # mirror of "has a join"
    assert values["ENABLE_HEADSCALE"] == "true"  # the pack flag
    assert values["TAILNET_WORK_AUTH_KEY"] == "tskey-2"
    assert values["TAILNET_HEADSCALE_MODE"] == "hosted"
    assert values["TAILNET_HEADSCALE_CONTROL_PLANE"] == "false"
    resolved = resolve_desired_state(plan.build_raw_env())
    assert [net.net_id for net in resolved.tailnets] == ["personal", "work", "headscale"]


def test_all_control_planes_off_is_a_network_error() -> None:
    plan = _plan(private_network="both")
    plan.tailnets = [
        TailnetRow(net_id="a", mode="join", hostname="h", auth_key="k", control_plane=False),
        TailnetRow(net_id="b", mode="hosted", control_plane=False),
    ]
    assert any(
        "control plane" in error.message for error in plan.screen_errors("network")
    )


def test_collaborator_login_rules() -> None:
    plan = _plan()
    plan.collaborators = [Collaborator(login="bad name"), Collaborator(login="ana")]
    assert any("alphanumeric" in error.message for error in plan.screen_errors("collaborators"))
    plan.collaborators = [Collaborator(login="ana"), Collaborator(login="ANA")]
    assert any("Duplicate" in error.message for error in plan.screen_errors("collaborators"))
    plan.collaborators = [Collaborator(login="bo-smith")]
    assert Collaborator(login="bo-smith").env_key == "CODER_COLLABORATOR_PASSWORD_BO_SMITH"


def test_local_traffic_mode_only_installs_in_v1() -> None:
    plan = _plan(mode="modify", traffic_mode="local")
    assert any(error.screen == "mode" for error in plan.validate())


def test_valid_plan_advances_every_screen() -> None:
    plan = _plan()
    for screen in ("mode", "target", "identity", "cloudflare", "network", "packs"):
        assert plan.can_advance(screen), (screen, plan.screen_errors(screen))


# -- remote argv (helper parity surface) -------------------------------------------------


def test_remote_argv_verbs() -> None:
    plan = _plan(env_path=Path("/tmp/.install.env"))
    assert plan.remote_argv() == [
        "install",
        "/tmp/.install.env",
        "--host",
        "203.0.113.10",
        "--password",
        "rootpw",
        "--user",
        "root",
        "--remote-path",
        "/root/dokploy-wizard",
    ]
    plan.mode = "proof"
    plan.strict_idempotency = True
    argv = plan.remote_argv()
    assert argv[0] == "proof" and "--strict-idempotency" in argv
    plan.mode = "snapshot"
    plan.snapshot_verb = "now"
    assert "--now" in plan.remote_argv()
    plan.mode = "uninstall"
    plan.uninstall_mode = "destroy"
    assert "--destroy-data" in plan.remote_argv()


def test_key_only_modify_argv_has_no_password() -> None:
    plan = _plan(mode="modify", ssh_password="")
    argv = plan.remote_argv()
    assert "--password" not in argv
    assert plan.build_raw_env().values.get("VPS_ROOT_PASSWORD") is None


# -- the where-to-get-it discipline -------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    [
        "mode",
        "traffic_mode",
        "host",
        "ssh_user",
        "ssh_password",
        "root_domain",
        "dokploy_admin_email",
        "dokploy_admin_password",
        "cloudflare_token",
        "cloudflare_account_id",
        "cloudflare_pairing",
        "private_network",
        "tailscale_auth_key",
        "packs",
        "collaborators",
        "ai_default_api_key",
        "alert_email",
        "contabo",
        "strict_idempotency",
        "snapshot_verb",
        "uninstall_mode",
    ],
)
def test_every_required_field_has_a_hint(field: str) -> None:
    assert HINTS[field].strip() != ""


def test_validation_fields_have_hints() -> None:
    """Every field validate() can flag owns a hint line — no naked prompts."""
    plan = InstallPlan()
    plan.collaborators = [Collaborator(login="bad name")]
    plan.contabo_client_id = "half-a-set"
    for error in plan.validate():
        assert error.field in HINTS, f"missing hint for {error.field}"


def test_argv_preview_masks_the_password_but_argv_keeps_it() -> None:
    plan = _plan(env_path=Path("/tmp/.install.env"))
    assert plan.argv_preview().startswith("dokploy-wizard-remote install /tmp/.install.env")
    assert "rootpw" not in plan.argv_preview()
    assert "<6 chars>" in plan.argv_preview()
    assert "rootpw" in " ".join(plan.remote_argv())  # the engine still gets the real value


# -- dry-run artifact ---------------------------------------------------------------------

from datetime import UTC, datetime  # noqa: E402

_STAMP = datetime(2026, 12, 15, 19, 30, 20, tzinfo=UTC)


def test_dry_run_name_carries_domain_timestamp_and_provenance(tmp_path: Path) -> None:
    plan = _plan(env_path=tmp_path / ".install.env")
    path = plan.dry_run_env_path(now=_STAMP)
    assert path.name == "install-example.com-20261215T193020Z-tui.env"
    assert path.parent == tmp_path  # beside the env path, never over it


def test_dry_run_writes_the_same_env_and_touches_nothing_else(tmp_path: Path) -> None:
    plan = _plan(env_path=tmp_path / ".install.env")
    path = plan.write_dry_run_env(now=_STAMP)
    assert not (tmp_path / ".install.env").exists()  # the live env stays untouched
    assert path.stat().st_mode & 0o777 == 0o600
    reparsed = parse_env_file(path)
    assert reparsed.values == plan.build_raw_env().values
    head = path.read_text(encoding="utf-8").splitlines()[0]
    assert head.startswith("# written by dokploy-wizard tui (dry run) at 2026-12-15T19:30:20")


def test_both_networks_shape_survives_the_modifier(tmp_path: Path) -> None:
    """The proof box runs headscale AND tailscale; neither may be dropped."""
    source = tmp_path / ".install.env"
    source.write_text(
        "ROOT_DOMAIN=example.com\nENABLE_HEADSCALE=true\nENABLE_TAILSCALE=true\n"
        "TAILSCALE_AUTH_KEY=tskey-1\nTAILSCALE_HOSTNAME=box\nTAILSCALE_ENABLE_SSH=false\n"
        "CLOUDFLARE_API_TOKEN=t\nCLOUDFLARE_ACCOUNT_ID=a\nDOKPLOY_ADMIN_PASSWORD=p\n"
        "PACKS=coder\nAI_DEFAULT_BASE_URL=https://gateway.example.test/v1\n",
        encoding="utf-8",
    )
    plan = InstallPlan.from_env_file(source)
    assert plan.private_network == "both"
    values = plan.build_raw_env().values
    assert values["ENABLE_HEADSCALE"] == "true"
    assert values["ENABLE_TAILSCALE"] == "true"
    assert values["AI_DEFAULT_BASE_URL"] == "https://gateway.example.test/v1"
    assert "headscale" not in values["PACKS"]  # rides the flag, as everywhere


def test_both_networks_is_valid_everywhere_it_must_be() -> None:
    plan = _plan(private_network="both")
    plan.tailnets = [
        TailnetRow(net_id="tailscale", mode="join", hostname="box", auth_key="tskey-1"),
        TailnetRow(net_id="headscale", mode="hosted"),
    ]
    assert not plan.screen_errors("network")
    values = plan.build_raw_env().values
    assert values["ENABLE_HEADSCALE"] == "true" and values["ENABLE_TAILSCALE"] == "true"
    assert values["TAILNETS"] == "tailscale,headscale"
    assert values["TAILNET_TAILSCALE_AUTH_KEY"] == "tskey-1"
