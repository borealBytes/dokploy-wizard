# ruff: noqa: E501
"""ADR 0029 B5: cf-CLI device-flow bootstrap, state docs, ledger, teardown.

FakeRunFn-driven: no network, no cf binary on the test box (same seal as
test_dokploy_cli_client.py). The JSON fixtures carry the measured 1.1.0
output shape: an optional ``result_info:`` line ahead of the payload.
"""

from __future__ import annotations

import json
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from dokploy_wizard.networking.cf_bootstrap import (
    API_TOKEN_RESOURCE_TYPE,
    CfBootstrapError,
    CfCli,
    destroy_bootstrap_token,
    ensure_cloudflare_bootstrap_token,
    load_cloudflare_state,
    with_cloudflare_state,
)
from dokploy_wizard.state import OwnedResource, OwnershipLedger, RawEnvInput, load_state_dir
from dokploy_wizard.state.store import (
    CLOUDFLARE_STATE_DIRNAME,
    OWNERSHIP_LEDGER_FILE,
    write_ownership_ledger,
)

ROOT = "root.test"

RESULT_INFO = 'result_info: {"count":1,"page":1,"per_page":20}\n'

ZONE_ROW = {
    "id": "zone-abc123",
    "name": ROOT,
    "status": "active",
    "account": {"id": "acct-9", "name": "Stack Account"},
}

GROUPS = [
    {"id": "g-read", "name": "Zone Read", "uuid": "uuid-zone-read"},
    {"id": "g-dnsr", "name": "DNS Read", "uuid": "uuid-dns-read"},
    {"id": "g-dns", "name": "DNS Write", "uuid": "uuid-dns-edit"},
    {"id": "g-member", "name": "Member", "uuid": "uuid-member"},
]

CREATE_RESPONSE = {"id": "tok-1", "status": "active", "value": "cfut_secretvalue"}


def _verify_response(status: str) -> str:
    # Measured cf@1.1.0: the CLI prints the UNWRAPPED result.
    return json.dumps({"id": "tok-1", "status": status})


class FakeCfRun:
    """Queue-free dispatcher: answers by verb path (argv up to the first flag).

    A verb's response may be a LIST: successive calls pop from it and the
    last entry sticks — the shape the session-probe tests need (a call that
    fails BEFORE the device login and succeeds after it).
    """

    def __init__(self, responses: Mapping[str, Any]) -> None:
        self.responses = dict(responses)
        self.calls: list[tuple[list[str], dict[str, str], float]] = []
        self._cursors: dict[str, int] = {}

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> str:
        words: list[str] = []
        for token in list(argv)[1:]:
            if token.startswith("--"):
                break
            words.append(token)
        verb = " ".join(words)
        self.calls.append((list(argv), dict(env), timeout))
        if verb not in self.responses:
            raise AssertionError(f"unexpected cf call: {words} / {argv}")
        response = self.responses[verb]
        if isinstance(response, list):
            index = self._cursors.get(verb, 0)
            self._cursors[verb] = index + 1
            response = response[index] if index < len(response) else response[-1]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, str):
            return response
        return json.dumps(response)

    def verbs(self) -> list[str]:
        out = []
        for argv, _env, _timeout in self.calls:
            words: list[str] = []
            for token in argv[1:]:
                if token.startswith("--"):
                    break
                words.append(token)
            out.append(" ".join(words))
        return out

    def call_for(self, verb: str) -> tuple[list[str], dict[str, str]]:
        for argv, env, _timeout in self.calls:
            joined = " ".join(argv[1:])
            if joined.startswith(verb):
                return argv, env
        raise AssertionError(f"no call for '{verb}'; saw {[c[0] for c in self.calls]}")


class FakeDeviceRun:
    def __init__(self, *, raise_error: Exception | None = None) -> None:
        self.calls: list[tuple[list[str], dict[str, str], float]] = []
        self._raise = raise_error

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> str:
        self.calls.append((list(argv), dict(env), timeout))
        if self._raise is not None:
            raise self._raise
        return ""


def _cli(
    responses: Mapping[str, Any],
    *,
    device: FakeDeviceRun | None = None,
    api_token: str | None = None,
) -> tuple[CfCli, FakeCfRun, FakeDeviceRun]:
    run = FakeCfRun(responses)
    device_run = device or FakeDeviceRun()
    cli = CfCli(
        run_fn=run,
        device_run_fn=device_run,
        base_env={
            "PATH": "/usr/local/bin",
            "HOME": "/root",
            # The traps: an exported token must never ride into the child env
            # implicitly, and telemetry must be pinned off at the call site.
            "CLOUDFLARE_API_TOKEN": "ambient-leak",
        },
        api_token=api_token,
    )
    return cli, run, device_run


def _seed_state(
    state_dir: Path,
    *,
    token: str = "cfut_oldtoken",
    token_id: str = "tok-old",
    account_id: str = "acct-9",
    zone_id: str = "zone-abc123",
) -> None:
    directory = state_dir / CLOUDFLARE_STATE_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "token").write_text(f"{token}\n", encoding="utf-8")
    (directory / "config.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "token_id": token_id,
                "token_name": "wizard-stack-wizard",
                "account_id": account_id,
                "zone_id": zone_id,
                "minted_at": "2026-12-14T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )


def _env_values(**overrides: str) -> dict[str, str]:
    values = {"STACK_NAME": "wizard-stack"}
    values.update(overrides)
    return values


def _ensure(
    state_dir: Path,
    cli: CfCli,
    *,
    env_values: Mapping[str, str],
    interactive: bool = True,
    dry_run: bool = False,
) -> Any:
    return ensure_cloudflare_bootstrap_token(
        cli=cli,
        state_dir=state_dir,
        stack_name="wizard-stack",
        root_domain=ROOT,
        env_values=env_values,
        interactive=interactive,
        dry_run=dry_run,
    )


# -- parsing ---------------------------------------------------------------------


def test_persist_cloudflare_state_seals_the_directory(tmp_path: Path) -> None:
    """Review nit (2026-12-14): the dir shipped 0755 while files are 0600."""

    from dokploy_wizard.networking.cf_bootstrap import (
        MintedToken,
        persist_cloudflare_state,
    )

    minted = MintedToken(
        token="tok-secret",
        token_id="tok-1",
        name="stack-wizard",
        account_id="acct-1",
        zone_id="zone-1",
    )
    persist_cloudflare_state(tmp_path, minted)
    directory = tmp_path / "cloudflare"
    assert directory.is_dir()
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / "token").stat().st_mode & 0o777 == 0o600

    # An existing 0755 dir (a box mid-upgrade) is re-sealed on the next write.
    directory.chmod(0o755)
    persist_cloudflare_state(tmp_path, minted)
    assert directory.stat().st_mode & 0o777 == 0o700


def test_result_info_line_is_stripped_before_parsing() -> None:
    cli, run, _device = _cli({"zones list": RESULT_INFO + json.dumps([ZONE_ROW])})
    zones = cli.zones_list(ROOT)

    assert zones == [ZONE_ROW]
    assert run.verbs() == ["zones list"]


def test_empty_array_after_result_info_is_an_answer_not_a_failure() -> None:
    cli, _run, _device = _cli({"zones list": RESULT_INFO + "[]"})
    assert cli.zones_list(ROOT) == []

    with pytest.raises(CfBootstrapError, match="no zone named"):
        from dokploy_wizard.networking.cf_bootstrap import discover_zone

        discover_zone(cli, ROOT)


def test_unparseable_output_raises_typed_error() -> None:
    cli, _run, _device = _cli({"accounts list": "✗ request failed silently"})
    with pytest.raises(CfBootstrapError, match="no parseable JSON"):
        cli.accounts_list()


# -- verify → reuse ----------------------------------------------------------------


def test_valid_state_token_is_reused_without_device_login(tmp_path: Path) -> None:
    _seed_state(tmp_path)
    cli, run, device = _cli({"user tokens verify": _verify_response("active")})

    outcome = _ensure(tmp_path, cli, env_values=_env_values(CLOUDFLARE_BOOTSTRAP="1"))

    assert outcome.action == "reused"
    assert outcome.ledger_changed is False
    assert device.calls == []
    argv, env = run.call_for("user tokens verify")
    assert argv == ["cf", "user", "tokens", "verify"]
    # The stored token authenticates the verify call — not the ambient leak.
    assert env["CLOUDFLARE_API_TOKEN"] == "cfut_oldtoken"
    assert env["CF_SEND_TELEMETRY"] == "false"


def test_env_token_box_without_state_docs_is_untouched(tmp_path: Path) -> None:
    cli, run, device = _cli({})

    outcome = _ensure(
        tmp_path, cli, env_values=_env_values(CLOUDFLARE_API_TOKEN="token-123")
    )

    assert outcome.action == "none"
    assert run.calls == []
    assert device.calls == []
    assert (tmp_path / CLOUDFLARE_STATE_DIRNAME).exists() is False


def test_missing_credentials_non_interactive_names_the_bootstrap_option(tmp_path: Path) -> None:
    cli, _run, _device = _cli({})

    with pytest.raises(CfBootstrapError, match="CLOUDFLARE_BOOTSTRAP=1") as error:
        _ensure(tmp_path, cli, env_values=_env_values(), interactive=False)

    assert "device flow" in str(error.value)


def test_opt_in_without_terminal_still_fails_actionably(tmp_path: Path) -> None:
    cli, _run, _device = _cli({})

    with pytest.raises(CfBootstrapError, match="needs a terminal"):
        _ensure(
            tmp_path,
            cli,
            env_values=_env_values(CLOUDFLARE_BOOTSTRAP="1"),
            interactive=False,
        )


# -- fresh device-flow mint ------------------------------------------------------


_NO_SESSION = CfBootstrapError("cf CLI request failed: not logged in")


def _mint_responses() -> dict[str, Any]:
    # The fresh-box shape: NO usable session, so the two probe calls die
    # before the device login and answer the mint's discovery after it.
    return {
        "zones list": [_NO_SESSION, RESULT_INFO + json.dumps([ZONE_ROW])],
        "user tokens permission-groups list": [_NO_SESSION, json.dumps(GROUPS)],
        "user tokens create": CREATE_RESPONSE,
    }


def test_capable_existing_session_mints_without_a_consent_screen(
    tmp_path: Path,
) -> None:
    # The B7 availability lesson: an operator who logged in with the
    # wizard's scopes at their leisure owes the install no second
    # approval - the wizard verifies capability, not provenance.
    cli, run, device = _cli(
        {
            "zones list": RESULT_INFO + json.dumps([ZONE_ROW]),
            "user tokens permission-groups list": json.dumps(GROUPS),
            "user tokens create": CREATE_RESPONSE,
        }
    )

    outcome = _ensure(
        tmp_path, cli, env_values=_env_values(CLOUDFLARE_BOOTSTRAP="true")
    )

    assert outcome.action == "minted"
    assert device.calls == []
    assert "no new consent screen" in outcome.notes[0]
    assert run.verbs().count("user tokens permission-groups list") == 2  # probe + mint


def test_a_session_blind_to_the_zone_reconsents_before_the_mint(
    tmp_path: Path,
) -> None:
    # The exact session the burn box carried after the scope experiments:
    # user-api-tokens.write opens the catalog, but without zone:read the
    # zone lookup answers an EMPTY list - an answer meaning 'look
    # elsewhere', i.e. the consent is still owed.
    cli, run, device = _cli(
        {
            "zones list": [RESULT_INFO + "[]", RESULT_INFO + json.dumps([ZONE_ROW])],
            "user tokens permission-groups list": json.dumps(GROUPS),
            "user tokens create": CREATE_RESPONSE,
        }
    )

    outcome = _ensure(
        tmp_path, cli, env_values=_env_values(CLOUDFLARE_BOOTSTRAP="1")
    )

    assert outcome.action == "minted"
    assert len(device.calls) == 1
    assert "cf device flow" in outcome.notes[0]


def test_fresh_device_flow_mints_persists_and_ledgers(tmp_path: Path) -> None:
    cli, run, device = _cli(_mint_responses())

    outcome = _ensure(
        tmp_path, cli, env_values=_env_values(CLOUDFLARE_BOOTSTRAP="true")
    )

    assert outcome.action == "minted"
    assert outcome.account_id == "acct-9"
    assert outcome.zone_id == "zone-abc123"
    assert outcome.token_id == "tok-1"
    assert outcome.ledger_changed is True

    # The device login owns the session: token AND account pin unset, the
    # --force beats the logged-in no-op trap, --no-browser fits a headless
    # box, and telemetry is pinned off.
    argv, env, timeout = device.calls[0]
    assert argv == [
        "cf",
        "auth",
        "login",
        "--device",
        "--no-browser",
        "--force",
        "--scopes",
        "zone:read",
        "--scopes",
        "user:read",
        "--scopes",
        "user-api-tokens.write",
    ]
    assert "CLOUDFLARE_API_TOKEN" not in env
    assert "CLOUDFLARE_ACCOUNT_ID" not in env
    assert env["CF_SEND_TELEMETRY"] == "false"
    assert timeout >= 300

    # Account is read off the ZONE payload — no accounts-list dependency.
    assert "accounts list" not in run.verbs()

    create_argv, create_env = run.call_for("user tokens create")
    assert create_argv[:4] == ["cf", "user", "tokens", "create"]
    assert create_argv[create_argv.index("--name") + 1] == "wizard-stack-wizard"
    policies = json.loads(create_argv[create_argv.index("--policies") + 1])
    assert policies == [
        {
            "effect": "allow",
            "permission_groups": [
                {"id": "uuid-zone-read"},
                {"id": "uuid-dns-read"},
                {"id": "uuid-dns-edit"},
            ],
            "resources": {"com.cloudflare.api.account.zone.zone-abc123": "*"},
        }
    ]
    # User lane: no account pin needed — the zone-context resource carries
    # the reach and the session identity carries the ownership.
    assert "CLOUDFLARE_ACCOUNT_ID" not in create_env

    # State docs: cloudflare/token 0600 + config.json 0600 beside it.
    token_path = tmp_path / CLOUDFLARE_STATE_DIRNAME / "token"
    config_path = tmp_path / CLOUDFLARE_STATE_DIRNAME / "config.json"
    assert token_path.read_text(encoding="utf-8").strip() == "cfut_secretvalue"
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config["token_id"] == "tok-1"
    assert config["zone_id"] == "zone-abc123"
    assert config["account_id"] == "acct-9"
    assert config["minted_at"]

    # Exact B5 ledger row.
    ledger_payload = json.loads((tmp_path / OWNERSHIP_LEDGER_FILE).read_text(encoding="utf-8"))
    assert ledger_payload["resources"] == [
        {
            "resource_id": "tok-1",
            "resource_type": API_TOKEN_RESOURCE_TYPE,
            "scope": "account:acct-9:api-token:wizard-stack-wizard",
        }
    ]


def test_permission_group_discovery_failure_lists_the_live_names(tmp_path: Path) -> None:
    moved = [
        {"id": "g-read", "name": "Zone Read", "uuid": "uuid-zone-read"},
        {"id": "g-dnsr", "name": "DNS Read", "uuid": "uuid-dns-read"},
        {"id": "g-bill", "name": "Billing", "uuid": "uuid-billing"},
    ]
    responses = _mint_responses()
    responses["user tokens permission-groups list"] = json.dumps(moved)
    cli, run, _device = _cli(responses)

    with pytest.raises(CfBootstrapError, match="no entry for DNS Write") as error:
        _ensure(tmp_path, cli, env_values=_env_values(CLOUDFLARE_BOOTSTRAP="1"))

    assert "Billing" in str(error.value)
    assert "user tokens create" not in run.verbs()


def test_denied_device_consent_raises_typed_error(tmp_path: Path) -> None:
    device = FakeDeviceRun(raise_error=CfBootstrapError("cf device login exited with status 1"))
    cli, _run, _device = _cli(_mint_responses(), device=device)

    with pytest.raises(CfBootstrapError, match="device login"):
        _ensure(tmp_path, cli, env_values=_env_values(CLOUDFLARE_BOOTSTRAP="1"))

    assert (tmp_path / CLOUDFLARE_STATE_DIRNAME).exists() is False


# -- rotate-on-stale ---------------------------------------------------------------


def test_stale_state_token_rotates_destroys_and_rewrites_the_row(
    tmp_path: Path,
) -> None:
    _seed_state(tmp_path)
    write_ownership_ledger(
        tmp_path,
        OwnershipLedger(
            format_version=1,
            resources=(
                OwnedResource(
                    resource_type=API_TOKEN_RESOURCE_TYPE,
                    resource_id="tok-old",
                    scope="account:acct-9:api-token:wizard-stack-wizard",
                ),
                OwnedResource(
                    resource_type="cloudflare_dns_record",
                    resource_id="dns-1",
                    scope="zone:zone-abc123:dokploy.root.test",
                ),
            ),
        ),
    )
    cli, run, device = _cli(
        {
            "user tokens verify": _verify_response("inactive"),
            **_mint_responses(),
            "user tokens delete tok-old": {"id": "tok-old"},
        }
    )

    outcome = _ensure(
        tmp_path, cli, env_values=_env_values(CLOUDFLARE_BOOTSTRAP="1")
    )

    assert outcome.action == "rotated"
    assert outcome.ledger_changed is True
    assert len(device.calls) == 1  # fresh consent to mint the replacement

    # DESTROY BEFORE MINT (run #7's leak lesson): the delete of tok-old rides
    # ahead of the create of tok-1 in the call order.
    verbs = run.verbs()
    assert verbs.index("user tokens delete tok-old") < verbs.index("user tokens create")

    # The replacement took the state docs...
    stored = load_cloudflare_state(tmp_path)
    assert stored is not None
    assert stored.token == "cfut_secretvalue"
    # ...the old token was destroyed BY ID with the login session (the CLI
    # has no revoke verb, and the token cannot delete itself - measured)...
    delete_argv, delete_env = run.call_for("user tokens delete")
    assert delete_argv[:5] == ["cf", "user", "tokens", "delete", "tok-old"]
    assert "--force" in delete_argv  # the CLI prompts without it, box-measured
    assert "CLOUDFLARE_API_TOKEN" not in delete_env  # session authority
    # ...and the ledger carries exactly one token row, now for the new id.
    ledger = load_state_dir(tmp_path).ownership_ledger
    assert ledger is not None
    rows = [r for r in ledger.resources if r.resource_type == API_TOKEN_RESOURCE_TYPE]
    assert [(r.resource_id, r.scope) for r in rows] == [
        ("tok-1", "account:acct-9:api-token:wizard-stack-wizard")
    ]
    # The DNS row rode the rebuild untouched.
    assert any(r.resource_type == "cloudflare_dns_record" for r in ledger.resources)


def test_stale_token_rotates_on_env_authority_without_new_consent(
    tmp_path: Path,
) -> None:
    _seed_state(tmp_path)
    cli, run, device = _cli(
        {
            "user tokens verify": "not json at all — the CLI died on 401",
            "zones list": json.dumps([ZONE_ROW]),
            "user tokens permission-groups list": json.dumps(GROUPS),
            "user tokens create": CREATE_RESPONSE,
            # Measured shape: a hand-made account-lane env token 403s against
            # /user/tokens/; the session on the box is the delete authority.
            "user tokens delete tok-old": [
                CfBootstrapError("cf CLI request failed: [9109] Unauthorized"),
                {"id": "tok-old"},
            ],
        }
    )

    outcome = _ensure(
        tmp_path,
        cli,
        env_values=_env_values(CLOUDFLARE_API_TOKEN="env-mint-token"),
    )

    assert outcome.action == "rotated"
    assert device.calls == []  # env token was the mint authority
    _argv, env = run.call_for("user tokens create")
    assert env["CLOUDFLARE_API_TOKEN"] == "env-mint-token"
    assert any("Deleted the superseded" in note for note in outcome.notes)

    # The delete retried: first on the standing env token (refused), then on
    # the session - the exact authority ladder of _destroy_superseded_token.
    deletes = [
        (argv, call_env)
        for argv, call_env, _timeout in run.calls
        if "user tokens delete tok-old" in " ".join(argv)
    ]
    assert len(deletes) == 2
    assert deletes[0][1]["CLOUDFLARE_API_TOKEN"] == "env-mint-token"
    assert "CLOUDFLARE_API_TOKEN" not in deletes[1][1]


def test_stale_token_without_mint_authority_fails_actionably(tmp_path: Path) -> None:
    _seed_state(tmp_path)
    cli, _run, _device = _cli({"user tokens verify": _verify_response("invalid")})

    with pytest.raises(CfBootstrapError, match="no authority to mint"):
        _ensure(tmp_path, cli, env_values=_env_values(), interactive=False)


def test_stale_token_on_dry_run_reports_the_pending_rotation(tmp_path: Path) -> None:
    _seed_state(tmp_path)
    cli, run, _device = _cli({"user tokens verify": _verify_response("suspended")})

    outcome = _ensure(
        tmp_path, cli, env_values=_env_values(CLOUDFLARE_BOOTSTRAP="1"), dry_run=True
    )

    assert outcome.action == "stale"
    assert outcome.ledger_changed is False
    assert run.verbs() == ["user tokens verify"]


# -- consumption overlay ------------------------------------------------------------


def test_state_docs_outrank_env_values(tmp_path: Path) -> None:
    _seed_state(tmp_path)
    raw_env = RawEnvInput(
        format_version=1,
        values={
            "CLOUDFLARE_API_TOKEN": "env-token",
            "CLOUDFLARE_ACCOUNT_ID": "env-account",
        },
    )

    overlaid = with_cloudflare_state(raw_env, state_dir=tmp_path)

    assert overlaid.values["CLOUDFLARE_API_TOKEN"] == "cfut_oldtoken"
    assert overlaid.values["CLOUDFLARE_ACCOUNT_ID"] == "acct-9"
    assert overlaid.values["CLOUDFLARE_ZONE_ID"] == "zone-abc123"
    # The source document is never mutated.
    assert raw_env.values["CLOUDFLARE_API_TOKEN"] == "env-token"


def test_planner_prefers_the_state_token_over_the_env_token(tmp_path: Path) -> None:
    # Wiring proof: the token that reaches the Traefik DNS-01 lane — and
    # therefore the coder wildcard — is the state-dir mint, not the env value.
    from dokploy_wizard.networking import reconcile_networking
    from tests.unit.test_networking_planner import (
        FakeCloudflareBackend,
        _desired_state,
        _raw_env,
        _traefik_home,
    )

    _seed_state(tmp_path)
    (tmp_path / "traefik").mkdir()
    traefik: list[str] = []

    class FakeTraefikEnvClient:
        def read_traefik_env(self) -> str:
            return ""

        def write_traefik_env(self, env: str) -> None:
            traefik.append(env)

        def settings_healthy(self) -> bool:
            return True

    overlaid = with_cloudflare_state(
        _raw_env({"CLOUDFLARE_API_TOKEN": "env-token", "CLOUDFLARE_ZONE_ID": "env-zone"}),
        state_dir=tmp_path,
    )
    phase = reconcile_networking(
        dry_run=False,
        raw_env=overlaid,
        desired_state=_desired_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=FakeCloudflareBackend(),
        traefik_dir=_traefik_home(tmp_path / "traefik"),
        dokploy_client=FakeTraefikEnvClient(),
    )

    assert phase.result.account_id == "acct-9"
    assert phase.result.zone_id == "zone-abc123"
    assert traefik == ["CF_DNS_API_TOKEN=cfut_oldtoken"]


# -- uninstall lane ------------------------------------------------------------------


def test_destroy_lane_converges_on_already_gone_and_drops_state_docs(tmp_path: Path) -> None:
    _seed_state(tmp_path)
    cli, run, _device = _cli(
        {
            # Measured already-deleted shape on DELETE /user/tokens/<id>.
            "user tokens delete tok-old": CfBootstrapError(
                "cf CLI request failed with status 1: "
                "[1003] token not found · 404 Not Found"
            )
        }
    )

    note = destroy_bootstrap_token(tmp_path, cli=cli)

    assert "already gone" in note
    run.call_for("user tokens delete")
    assert (tmp_path / CLOUDFLARE_STATE_DIRNAME / "token").exists() is False


def test_destroy_lane_never_mistakes_a_dead_authority_for_a_gone_token(
    tmp_path: Path,
) -> None:
    # Error 1000 (Invalid API Token) means the AUTHORITY died, not that the
    # target is gone - the delete-by-id model separates the two, and the
    # marker set follows: docs stay, the pass fails actionably.
    _seed_state(tmp_path)
    cli, _run, _device = _cli(
        {"user tokens delete tok-old": CfBootstrapError('APIError {"code":1000}')}
    )

    with pytest.raises(CfBootstrapError, match="could not be destroyed"):
        destroy_bootstrap_token(tmp_path, cli=cli)

    assert (tmp_path / CLOUDFLARE_STATE_DIRNAME / "token").exists() is True


def test_destroy_lane_reports_a_real_failure_and_keeps_the_docs(tmp_path: Path) -> None:
    _seed_state(tmp_path)
    cli, _run, _device = _cli(
        {"user tokens delete tok-old": CfBootstrapError("connection refused")}
    )

    with pytest.raises(CfBootstrapError, match="connection refused"):
        destroy_bootstrap_token(tmp_path, cli=cli)

    assert (tmp_path / CLOUDFLARE_STATE_DIRNAME / "token").exists() is True


def test_uninstall_backend_executes_the_token_lane() -> None:
    from dokploy_wizard.uninstall.executor import ShellUninstallBackend
    from dokploy_wizard.uninstall.planner import PlannedDeletion

    notes_seen: list[str] = []

    def teardown(resource: OwnedResource) -> str:
        assert resource.resource_type == API_TOKEN_RESOURCE_TYPE
        return "Revoked the wizard-minted Cloudflare API token."

    backend = ShellUninstallBackend(
        RawEnvInput(format_version=1, values={"STACK_NAME": "wizard-stack"}),
        cf_token_teardown=teardown,
    )
    backend.delete(
        PlannedDeletion(
            resource=OwnedResource(
                resource_type=API_TOKEN_RESOURCE_TYPE,
                resource_id="tok-1",
                scope="account:acct-9:api-token:wizard-stack-wizard",
            ),
            phase="networking",
            policy="retain_safe",
        )
    )
    notes_seen.extend(backend.teardown_notes)

    assert notes_seen == ["Revoked the wizard-minted Cloudflare API token."]

    # Without the lane the row still leaves the ledger, receipted honestly.
    quiet = ShellUninstallBackend(RawEnvInput(format_version=1, values={"STACK_NAME": "x"}))
    quiet.delete(
        PlannedDeletion(
            resource=OwnedResource(
                resource_type=API_TOKEN_RESOURCE_TYPE,
                resource_id="tok-1",
                scope="account:acct-9:api-token:wizard-stack-wizard",
            ),
            phase="networking",
            policy="retain_safe",
        )
    )
    assert any("without host confirmation" in note for note in quiet.teardown_notes)


def test_uninstall_plan_orders_the_token_after_its_dns_rows() -> None:
    from dokploy_wizard.uninstall.planner import build_uninstall_plan

    ledger = OwnershipLedger(
        format_version=1,
        resources=(
            OwnedResource(
                resource_type=API_TOKEN_RESOURCE_TYPE,
                resource_id="tok-1",
                scope="account:acct-9:api-token:wizard-stack-wizard",
            ),
            OwnedResource(
                resource_type="cloudflare_dns_record",
                resource_id="dns-1",
                scope="zone:zone-abc123:dokploy.root.test",
            ),
        ),
    )
    from tests.unit.test_networking_planner import _desired_state

    plan = build_uninstall_plan(
        raw_input=RawEnvInput(format_version=1, values={"STACK_NAME": "wizard-stack"}),
        desired_state=_desired_state(
            hostnames={"dokploy": "dokploy.root.test"},
        ),
        ownership_ledger=ledger,
        destroy_data=True,
    )

    ordered = [deletion.resource.resource_type for deletion in plan.deletions]
    assert ordered == ["cloudflare_dns_record", API_TOKEN_RESOURCE_TYPE]
    assert all(deletion.policy == "retain_safe" for deletion in plan.deletions)


# -- ADR 0029 B6: inspect-state credential lane --------------------------------


def _seed_state_docs(
    tmp_path: Path,
    *,
    token: str = "cfut_secretvalue",
    config: dict[str, Any] | None = None,
) -> Path:
    directory = tmp_path / CLOUDFLARE_STATE_DIRNAME
    directory.mkdir(parents=True)
    (directory / "token").write_text(f"{token}\n", encoding="utf-8")
    payload = {
        "format_version": 1,
        "token_id": "tok-1",
        "token_name": "wizard-stack-wizard",
        "account_id": "acct-1",
        "zone_id": "zone-1",
        "minted_at": "2026-12-14T00:00:00+00:00",
    }
    (directory / "config.json").write_text(
        json.dumps(payload if config is None else config), encoding="utf-8"
    )
    return directory


def test_inspect_lane_reports_state_docs_without_echoing_the_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dokploy_wizard.networking import cf_bootstrap

    _seed_state_docs(tmp_path)
    monkeypatch.setattr(cf_bootstrap, "cf_binary_present", lambda: True)
    monkeypatch.setattr(
        CfCli,
        "token_status",
        lambda self, token: "active" if token == "cfut_secretvalue" else "invalid",
    )

    section = cf_bootstrap.inspect_credential_lane(tmp_path, env_token_present=True)

    assert section["credential_lane"] == "state-docs"
    assert section["state_docs"] == {"present": True, "minted_at": "2026-12-14T00:00:00+00:00"}
    assert section["credential_id"] == "tok-1"
    assert section["account_id"] == "acct-1"
    assert section["zone_id"] == "zone-1"
    assert section["verify_status"] == "active"
    # The stored value never rides out of the lane.
    assert "cfut_secretvalue" not in json.dumps(section)


def test_inspect_lane_says_unavailable_when_the_cf_binary_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dokploy_wizard.networking import cf_bootstrap

    _seed_state_docs(tmp_path)
    monkeypatch.setattr(cf_bootstrap, "cf_binary_present", lambda: False)

    section = cf_bootstrap.inspect_credential_lane(tmp_path, env_token_present=False)

    assert section["verify_status"] == "unavailable: cf CLI not installed"


def test_inspect_lane_survives_unreadable_state_docs(tmp_path: Path) -> None:
    from dokploy_wizard.networking import cf_bootstrap

    _seed_state_docs(tmp_path, config={"token_id": "tok-1"})  # account/zone fields missing

    section = cf_bootstrap.inspect_credential_lane(tmp_path, env_token_present=False)

    assert section["state_docs"] == {"present": True, "status": "unreadable"}
    assert section["verify_status"] == "unreadable"


def test_inspect_lane_reports_a_bare_env_file_box(tmp_path: Path) -> None:
    from dokploy_wizard.networking import cf_bootstrap

    section = cf_bootstrap.inspect_credential_lane(tmp_path, env_token_present=True)

    assert section["credential_lane"] == "env-file"
    assert section["state_docs"] == {"present": False}
    assert "verify_status" not in section
