# pyright: reportMissingImports=false

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from dokploy_wizard.state import OwnershipLedger, RawEnvInput, resolve_desired_state
from dokploy_wizard.state.models import DesiredState
from dokploy_wizard.tailscale import (
    TAILSCALE_NODE_RESOURCE_TYPE,
    CommandResult,
    ShellTailscaleBackend,
    TailscaleError,
    TailscaleManagedResource,
    build_tailscale_ledger,
    reconcile_tailscale,
)


@dataclass
class FakeRunner:
    commands: list[list[str]] = field(default_factory=list)
    up_applied: bool = False

    def __call__(self, command: list[str]) -> CommandResult:
        self.commands.append(command)
        if command[:2] == ["tailscale", "version"]:
            return CommandResult(returncode=0, stdout="1.78.0\n", stderr="")
        if command[:2] == ["tailscale", "up"]:
            self.up_applied = True
            return CommandResult(returncode=0, stdout="", stderr="")
        if command[:3] == ["tailscale", "status", "--json"]:
            if not self.up_applied:
                return CommandResult(returncode=1, stdout="", stderr="not connected")
            return CommandResult(
                returncode=0,
                stdout='{"Self":{"HostName":"wizard-admin","Online":true,"LoginName":"user@example.com"}}',
                stderr="",
            )
        if command[:3] == ["tailscale", "ip", "-4"]:
            return CommandResult(returncode=0, stdout="100.64.0.10\n", stderr="")
        if command[:3] == ["tailscale", "ip", "-6"]:
            return CommandResult(returncode=0, stdout="fd7a:115c:a1e0::10\n", stderr="")
        return CommandResult(returncode=0, stdout="", stderr="")


def test_find_node_by_name_ignores_offline_cached_self() -> None:
    # Box-measured 2026-12-16 (from-zero rerun): after an uninstall logout —
    # and after the tailnet-side device rows were deleted out from under it —
    # `tailscale status --json` still answered NeedsLogin with the OLD Self
    # hostname. The adoption guard must not read that daemon residue as an
    # unowned live node, or the re-registration can never claim the name.
    raw_env = _tailscale_raw_env()
    runner = FakeRunner()
    stale = (
        '{"BackendState":"NeedsLogin","HaveNodeKey":true,'
        '"Self":{"HostName":"wizard-admin","Online":false}}'
    )

    def needs_login(command: list[str]) -> CommandResult:
        if command[:3] == ["tailscale", "status", "--json"] and not runner.up_applied:
            return CommandResult(returncode=0, stdout=stale, stderr="")
        return runner(command)

    backend = ShellTailscaleBackend(raw_env, runner=needs_login)
    assert backend.find_node_by_name("wizard-admin") is None

    phase = reconcile_tailscale(
        dry_run=False,
        raw_env=raw_env,
        desired_state=_tailscale_desired_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )
    assert phase.result.outcome == "applied"
    assert any(command[:2] == ["tailscale", "up"] for command in runner.commands)


def test_online_unowned_self_is_adopted_not_refused() -> None:
    # Box-measured 2026-12-16 (from-zero): a pass that ran the host-lane
    # `tailscale up` and then died later in the same phase (the hosted-lane
    # mint) left a RUNNING daemon answering as the desired hostname while the
    # ownership ledger carried no tailscale row at all. The old guard refused
    # the box's own join forever; the re-claim posture re-authorizes the same
    # identity with the wizard's reusable key and re-lands the ledger row.
    raw_env = _tailscale_raw_env()
    runner = FakeRunner(up_applied=True)  # daemon already answers, online
    backend = ShellTailscaleBackend(raw_env, runner=runner)

    phase = reconcile_tailscale(
        dry_run=False,
        raw_env=raw_env,
        desired_state=_tailscale_desired_state(),
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )
    assert phase.result.outcome == "applied"
    assert any("adopted" in note for note in phase.result.notes)
    # apply()'s healthy short-circuit means the live join needs no `up` at
    # all — the key stays unspent; re-auth happens only when the node drifts.
    assert not any(command[:2] == ["tailscale", "up"] for command in runner.commands)
    assert phase.node_resource_id == "wizard-admin"  # ledger row rewritten


def _tailscale_raw_env(**overrides: str) -> RawEnvInput:
    values = {
        "STACK_NAME": "wizard-stack",
        "ROOT_DOMAIN": "example.com",
        "ENABLE_TAILSCALE": "true",
        "TAILSCALE_AUTH_KEY": "tskey-auth-123",
        "TAILSCALE_HOSTNAME": "wizard-admin",
        "TAILSCALE_MOCK_INSTALLED": "true",
    }
    values.update(overrides)
    return RawEnvInput(format_version=1, values=values)


def _tailscale_desired_state(**overrides: str) -> DesiredState:
    return resolve_desired_state(_tailscale_raw_env(**overrides))


def test_resolve_desired_state_supports_tailscale_config() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_TAILSCALE": "true",
                "TAILSCALE_AUTH_KEY": "tskey-auth-123",
                "TAILSCALE_HOSTNAME": "wizard-admin",
                "TAILSCALE_ENABLE_SSH": "true",
                "TAILSCALE_TAGS": "tag:admin,tag:ops",
                "TAILSCALE_SUBNET_ROUTES": "10.0.0.0/24,10.1.0.0/24",
            },
        )
    )

    assert desired_state.enable_tailscale is True
    assert desired_state.tailscale_hostname == "wizard-admin"
    assert desired_state.tailscale_enable_ssh is True
    assert desired_state.tailscale_tags == ("tag:admin", "tag:ops")
    assert desired_state.tailscale_subnet_routes == ("10.0.0.0/24", "10.1.0.0/24")


def test_resolve_desired_state_rejects_tailscale_config_when_disabled() -> None:
    with pytest.raises(ValueError, match="ENABLE_TAILSCALE=true"):
        resolve_desired_state(
            RawEnvInput(
                format_version=1,
                values={
                    "STACK_NAME": "wizard-stack",
                    "ROOT_DOMAIN": "example.com",
                    "TAILSCALE_HOSTNAME": "wizard-admin",
                },
            )
        )


def test_reconcile_tailscale_skips_when_disabled() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
            },
        )
    )

    phase = reconcile_tailscale(
        dry_run=True,
        raw_env=RawEnvInput(
            format_version=1, values={"STACK_NAME": "wizard-stack", "ROOT_DOMAIN": "example.com"}
        ),
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=ShellTailscaleBackend(
            RawEnvInput(
                format_version=1,
                values={"STACK_NAME": "wizard-stack", "ROOT_DOMAIN": "example.com"},
            )
        ),
    )

    assert phase.result.outcome == "skipped"


def test_shell_tailscale_backend_applies_and_verifies_with_fake_runner() -> None:
    raw_env = _tailscale_raw_env()
    desired_state = _tailscale_desired_state()
    runner = FakeRunner()
    backend = ShellTailscaleBackend(raw_env, runner=runner)

    phase = reconcile_tailscale(
        dry_run=False,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )

    assert phase.result.outcome == "applied"
    assert phase.result.status is not None
    assert phase.result.status.hostname == "wizard-admin"
    assert phase.result.status.ipv4 == "100.64.0.10"
    assert any(command[:2] == ["tailscale", "up"] for command in runner.commands)


def test_shell_tailscale_backend_starts_stopped_daemon_before_up() -> None:
    # Regression (measured on a from-zero rerun): the package can be present
    # while tailscaled is stopped, and `tailscale up` then dies with
    # "failed to connect to local tailscaled". The apply path must start the
    # unit itself instead of blaming the binary.
    raw_env = _tailscale_raw_env()

    @dataclass
    class StoppedDaemonRunner:
        commands: list[list[str]] = field(default_factory=list)
        daemon_started: bool = False
        up_applied: bool = False

        def __call__(self, command: list[str]) -> CommandResult:
            self.commands.append(command)
            if command[:3] == ["systemctl", "is-active", "--quiet"]:
                return CommandResult(
                    returncode=0 if self.daemon_started else 3, stdout="", stderr=""
                )
            if command[:2] == ["systemctl", "start"]:
                self.daemon_started = True
                return CommandResult(returncode=0, stdout="", stderr="")
            if command[:2] == ["tailscale", "up"]:
                self.up_applied = True
                return CommandResult(returncode=0, stdout="", stderr="")
            if command[:3] == ["tailscale", "status", "--json"]:
                if not (self.up_applied and self.daemon_started):
                    return CommandResult(
                        returncode=1, stdout="", stderr="could not connect to tailsd"
                    )
                return CommandResult(
                    returncode=0,
                    stdout='{"Self":{"HostName":"wizard-admin","Online":true}}',
                    stderr="",
                )
            if command[:3] == ["tailscale", "ip", "-4"]:
                return CommandResult(returncode=0, stdout="100.64.0.10\n", stderr="")
            if command[:3] == ["tailscale", "ip", "-6"]:
                return CommandResult(returncode=0, stdout="fd7a:115c:a1e0::10\n", stderr="")
            return CommandResult(returncode=0, stdout="", stderr="")

    runner = StoppedDaemonRunner()
    backend = ShellTailscaleBackend(raw_env, runner=runner)

    resource = backend.apply(
        resource_name="wizard-admin",
        auth_key="tskey-auth-123",
        enable_ssh=False,
        tags=(),
        subnet_routes=(),
    )

    assert resource.resource_name == "wizard-admin"
    assert ["systemctl", "start", "tailscaled"] in runner.commands
    # The start must precede the first status probe and the `up`.
    start_index = runner.commands.index(["systemctl", "start", "tailscaled"])
    assert start_index < next(
        i for i, c in enumerate(runner.commands) if c[:2] == ["tailscale", "up"]
    )


def test_shell_tailscale_backend_waits_for_delayed_online_status() -> None:
    raw_env = _tailscale_raw_env(
        TAILSCALE_STATUS_RETRY_ATTEMPTS="3",
        TAILSCALE_STATUS_RETRY_INTERVAL_SECONDS="0",
    )

    @dataclass
    class DelayedOnlineRunner:
        commands: list[list[str]] = field(default_factory=list)
        up_applied: bool = False
        status_checks_after_up: int = 0

        def __call__(self, command: list[str]) -> CommandResult:
            self.commands.append(command)
            if command[:2] == ["tailscale", "version"]:
                return CommandResult(returncode=0, stdout="1.78.0\n", stderr="")
            if command[:2] == ["tailscale", "up"]:
                self.up_applied = True
                return CommandResult(returncode=0, stdout="", stderr="")
            if command[:3] == ["tailscale", "status", "--json"]:
                if not self.up_applied:
                    return CommandResult(returncode=1, stdout="", stderr="not connected")
                self.status_checks_after_up += 1
                online = self.status_checks_after_up >= 2
                return CommandResult(
                    returncode=0,
                    stdout=(
                        '{"Self":{"HostName":"wizard-admin","Online":'
                        + ("true" if online else "false")
                        + ',"LoginName":"user@example.com"}}'
                    ),
                    stderr="",
                )
            if command[:3] == ["tailscale", "ip", "-4"]:
                return CommandResult(returncode=0, stdout="100.64.0.10\n", stderr="")
            if command[:3] == ["tailscale", "ip", "-6"]:
                return CommandResult(returncode=0, stdout="fd7a:115c:a1e0::10\n", stderr="")
            return CommandResult(returncode=0, stdout="", stderr="")

    runner = DelayedOnlineRunner()
    backend = ShellTailscaleBackend(raw_env, runner=runner)

    resource = backend.apply(
        resource_name="wizard-admin",
        auth_key="tskey-auth-123",
        enable_ssh=False,
        tags=(),
        subnet_routes=(),
    )

    assert resource.resource_name == "wizard-admin"
    assert runner.status_checks_after_up == 2


def test_shell_tailscale_backend_raises_explicit_error_when_binary_missing() -> None:
    raw_env = _tailscale_raw_env()

    def runner(command: list[str]) -> CommandResult:
        raise FileNotFoundError(command[0])

    backend = ShellTailscaleBackend(raw_env, runner=runner)

    with pytest.raises(
        TailscaleError,
        match=(
            "tailscale command could not be executed because the tailscale "
            "binary was not found on PATH"
        ),
    ):
        backend.get_status("wizard-admin")


def test_reconcile_tailscale_installs_on_fresh_host_when_probe_hits_missing_binary() -> None:
    raw_env = _tailscale_raw_env(TAILSCALE_MOCK_INSTALLED="false")
    desired_state = _tailscale_desired_state(TAILSCALE_MOCK_INSTALLED="false")

    @dataclass
    class FreshHostRunner:
        commands: list[list[str]] = field(default_factory=list)
        installed: bool = False
        up_applied: bool = False

        def __call__(self, command: list[str]) -> CommandResult:
            self.commands.append(command)
            if command[:3] == ["tailscale", "status", "--json"]:
                if not self.installed:
                    raise FileNotFoundError("tailscale")
                if not self.up_applied:
                    return CommandResult(returncode=1, stdout="", stderr="not connected")
                return CommandResult(
                    returncode=0,
                    stdout=(
                        '{"Self":{"HostName":"wizard-admin","Online":true,'
                        '"LoginName":"user@example.com"}}'
                    ),
                    stderr="",
                )
            if command[:2] == ["sh", "-c"]:
                self.installed = True
                return CommandResult(returncode=0, stdout="", stderr="")
            if command[:2] == ["tailscale", "version"]:
                return CommandResult(returncode=0, stdout="1.78.0\n", stderr="")
            if command[:2] == ["tailscale", "up"]:
                self.up_applied = True
                return CommandResult(returncode=0, stdout="", stderr="")
            if command[:3] == ["tailscale", "ip", "-4"]:
                return CommandResult(returncode=0, stdout="100.64.0.10\n", stderr="")
            if command[:3] == ["tailscale", "ip", "-6"]:
                return CommandResult(returncode=0, stdout="fd7a:115c:a1e0::10\n", stderr="")
            return CommandResult(returncode=0, stdout="", stderr="")

    runner = FreshHostRunner()
    backend = ShellTailscaleBackend(raw_env, runner=runner)

    phase = reconcile_tailscale(
        dry_run=False,
        raw_env=raw_env,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )

    assert phase.result.outcome == "applied"
    assert phase.result.status is not None
    assert phase.result.status.hostname == "wizard-admin"
    assert any(command[:2] == ["sh", "-c"] for command in runner.commands)
    assert any(command[:2] == ["tailscale", "up"] for command in runner.commands)


def test_shell_tailscale_backend_raises_install_failure_with_stderr() -> None:
    raw_env = _tailscale_raw_env(TAILSCALE_MOCK_INSTALLED="false")

    def runner(command: list[str]) -> CommandResult:
        if command[:2] == ["sh", "-c"]:
            return CommandResult(returncode=1, stdout="", stderr="curl: install failed")
        return CommandResult(returncode=0, stdout="", stderr="")

    backend = ShellTailscaleBackend(raw_env, runner=runner)

    with pytest.raises(
        TailscaleError, match="tailscale install command failed: curl: install failed"
    ):
        backend.apply(
            resource_name="wizard-admin",
            auth_key="tskey-auth-123",
            enable_ssh=False,
            tags=(),
            subnet_routes=(),
        )


def test_shell_tailscale_backend_raises_install_error_when_binary_still_missing() -> None:
    raw_env = _tailscale_raw_env(TAILSCALE_MOCK_INSTALLED="false")

    def runner(command: list[str]) -> CommandResult:
        if command[:2] == ["sh", "-c"]:
            return CommandResult(returncode=0, stdout="", stderr="")
        if command[:2] == ["tailscale", "version"]:
            raise FileNotFoundError("tailscale")
        return CommandResult(returncode=0, stdout="", stderr="")

    backend = ShellTailscaleBackend(raw_env, runner=runner)

    with pytest.raises(
        TailscaleError,
        match=(
            "tailscale install command reported success but the tailscale binary "
            "was not found on PATH afterward"
        ),
    ):
        backend.apply(
            resource_name="wizard-admin",
            auth_key="tskey-auth-123",
            enable_ssh=False,
            tags=(),
            subnet_routes=(),
        )


def test_shell_tailscale_backend_raises_install_verification_failure_with_stderr() -> None:
    raw_env = _tailscale_raw_env(TAILSCALE_MOCK_INSTALLED="false")

    def runner(command: list[str]) -> CommandResult:
        if command[:2] == ["sh", "-c"]:
            return CommandResult(returncode=0, stdout="", stderr="")
        if command[:2] == ["tailscale", "version"]:
            return CommandResult(returncode=1, stdout="", stderr="permission denied")
        return CommandResult(returncode=0, stdout="", stderr="")

    backend = ShellTailscaleBackend(raw_env, runner=runner)

    with pytest.raises(
        TailscaleError, match="tailscale install verification failed: permission denied"
    ):
        backend.apply(
            resource_name="wizard-admin",
            auth_key="tskey-auth-123",
            enable_ssh=False,
            tags=(),
            subnet_routes=(),
        )


def test_shell_tailscale_backend_raises_up_failure_with_stderr() -> None:
    raw_env = _tailscale_raw_env()

    def runner(command: list[str]) -> CommandResult:
        if command[:2] == ["tailscale", "up"]:
            return CommandResult(returncode=1, stdout="", stderr="auth rejected")
        return CommandResult(returncode=0, stdout="", stderr="")

    backend = ShellTailscaleBackend(raw_env, runner=runner)

    with pytest.raises(TailscaleError, match="tailscale up failed: auth rejected"):
        backend.apply(
            resource_name="wizard-admin",
            auth_key="tskey-auth-123",
            enable_ssh=False,
            tags=(),
            subnet_routes=(),
        )


def test_shell_tailscale_backend_rejects_invalid_status_json() -> None:
    raw_env = _tailscale_raw_env()

    def runner(command: list[str]) -> CommandResult:
        if command[:3] == ["tailscale", "status", "--json"]:
            return CommandResult(returncode=0, stdout="not-json", stderr="")
        return CommandResult(returncode=0, stdout="", stderr="")

    backend = ShellTailscaleBackend(raw_env, runner=runner)

    with pytest.raises(TailscaleError, match="tailscale status --json returned invalid JSON"):
        backend.get_status("wizard-admin")


def test_shell_tailscale_backend_requires_self_object() -> None:
    raw_env = _tailscale_raw_env()

    def runner(command: list[str]) -> CommandResult:
        if command[:3] == ["tailscale", "status", "--json"]:
            return CommandResult(returncode=0, stdout='{"BackendState":"Running"}', stderr="")
        return CommandResult(returncode=0, stdout="", stderr="")

    backend = ShellTailscaleBackend(raw_env, runner=runner)

    with pytest.raises(TailscaleError, match="did not contain a Self object"):
        backend.get_status("wizard-admin")


def test_shell_tailscale_backend_requires_valid_hostname() -> None:
    raw_env = _tailscale_raw_env()

    def runner(command: list[str]) -> CommandResult:
        if command[:3] == ["tailscale", "status", "--json"]:
            return CommandResult(
                returncode=0,
                stdout='{"Self":{"HostName":"","Online":true}}',
                stderr="",
            )
        return CommandResult(returncode=0, stdout="", stderr="")

    backend = ShellTailscaleBackend(raw_env, runner=runner)

    with pytest.raises(TailscaleError, match="did not contain a valid hostname"):
        backend.get_status("wizard-admin")


def test_reconcile_tailscale_raises_when_post_apply_verification_fails() -> None:
    raw_env = _tailscale_raw_env()
    desired_state = _tailscale_desired_state()

    @dataclass
    class FakeBackend:
        def get_node(self, resource_id: str) -> TailscaleManagedResource | None:
            del resource_id
            return None

        def find_node_by_name(self, resource_name: str) -> TailscaleManagedResource | None:
            del resource_name
            return None

        def apply(
            self,
            *,
            resource_name: str,
            auth_key: str,
            enable_ssh: bool,
            tags: tuple[str, ...],
            subnet_routes: tuple[str, ...],
        ) -> TailscaleManagedResource:
            del auth_key, enable_ssh, tags, subnet_routes
            return TailscaleManagedResource(
                action="create",
                resource_id=resource_name,
                resource_name=resource_name,
            )

        def get_status(self, resource_name: str) -> None:
            del resource_name
            return None

        def disconnect(self) -> None:
            return None

    backend = FakeBackend()

    with pytest.raises(
        TailscaleError,
        match="no online node answers to that name",  # the ghost-row hint (ADR 0036)
    ):
        reconcile_tailscale(
            dry_run=False,
            raw_env=raw_env,
            desired_state=desired_state,
            ownership_ledger=OwnershipLedger(format_version=1, resources=()),
            backend=backend,
        )


def test_build_tailscale_ledger_persists_narrow_scope() -> None:
    updated = build_tailscale_ledger(
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        stack_name="wizard-stack",
        node_resource_id="wizard-admin",
    )

    assert updated.resources[0].resource_type == TAILSCALE_NODE_RESOURCE_TYPE
    assert updated.resources[0].scope == "stack:wizard-stack:tailscale"
