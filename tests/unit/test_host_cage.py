# mypy: ignore-errors
# ADR 0029 B3: the cage renders are the contract — package-state gate.

from __future__ import annotations

import json

import pytest

from dokploy_wizard.host_cage import (
    APT_AUTO_UPGRADES_PATH,
    CAGE_SERVICE_UNIT_PATH,
    DOCKER_DAEMON_JSON_PATH,
    DOCKER_USER_SCRIPT_PATH,
    FAILO2BAN_DEFAULTS_PATH,
    FAILO2BAN_JAILS_PATH,
    FAILO2BAN_TRAEFIK_FILTER_PATH,
    LOGROTATE_TRAEFIK_PATH,
    cage_files,
    docker_user_drop_rule,
    render_daemon_posture,
    render_fail2ban_defaults,
    render_fail2ban_jails,
    render_fail2ban_traefik_filter,
    render_logrotate_traefik,
    ufw_edge_commands,
    ufw_pre_enable_commands,
)
from dokploy_wizard.host_prereqs import (
    HostPrerequisiteCheck,
    UbuntuAptHostPrerequisiteBackend,
    assess_host_prerequisites,
    remediate_host_prerequisites,
)
from dokploy_wizard.preflight import HostFacts
from dokploy_wizard.state import RawEnvInput


def _raw_env(values: dict[str, str]) -> RawEnvInput:
    return RawEnvInput(format_version=1, values=values)


def _host_facts() -> HostFacts:
    return HostFacts(
        distribution_id="ubuntu",
        version_id="24.04",
        cpu_count=4,
        memory_gb=8,
        disk_gb=100,
        disk_path="/var/lib/docker",
        docker_installed=True,
        docker_daemon_reachable=True,
        ports_in_use=(),
        environment_classification="cloud",
        hostname="cage-box",
    )


class _AssessFake:
    def __init__(self, cage_drift: tuple[str, ...]) -> None:
        self.cage_drift_value = cage_drift
        self.calls: list[object] = []

    def package_installed(self, package_name: str) -> bool:
        return True

    def docker_daemon_reachable(self) -> bool:
        return True

    def install_packages(self, package_names) -> None:
        self.calls.append(package_names)

    def bootstrap_docker_engine(self) -> None:
        self.calls.append("docker")

    def ensure_docker_daemon(self) -> None:
        self.calls.append("daemon")

    def dokploy_cli_ready(self) -> bool:
        return True

    def install_dokploy_cli(self) -> None:
        self.calls.append("dokploy-cli")

    def cf_cli_ready(self) -> bool:
        return True

    def install_cf_cli(self) -> None:
        self.calls.append("cf-cli")

    def cage_disabled(self) -> bool:
        return False

    def cage_drift(self) -> tuple[str, ...]:
        return self.cage_drift_value

    def apply_cage(self) -> None:
        self.calls.append("cage")


# -- ordering: lockout safety is the whole point -----------------------------

def test_ufw_pre_enable_ordering_allows_before_enable() -> None:
    commands = ufw_pre_enable_commands(tailscale_enabled=True)
    text = [" ".join(command) for command in commands]
    assert text == [
        "ufw allow 22/tcp",
        "ufw limit 22/tcp",
        "ufw allow in on tailscale0",
        "ufw --force enable",
    ]
    # allow-before-enable: enable must be LAST of the pre-enable block
    assert text[-1] == "ufw --force enable"


def test_ufw_pre_enable_without_tailscale_skips_interface_allow() -> None:
    text = [" ".join(command) for command in ufw_pre_enable_commands(tailscale_enabled=False)]
    assert "ufw allow in on tailscale0" not in text


def test_ufw_edge_allows_cover_http3() -> None:
    text = [" ".join(command) for command in ufw_edge_commands()]
    assert text == ["ufw allow 80/tcp", "ufw allow 443/tcp", "ufw allow 443/udp"]


# -- fail2ban: the traps the campaign measured must be fixed in the render ---

def test_fail2ban_defaults_override_the_nftables_lane() -> None:
    rendered = render_fail2ban_defaults()
    assert "banaction = ufw[kill-mode=ss]" in rendered
    assert "backend = systemd" in rendered
    assert "ignoreip = 127.0.0.0/8 ::1 100.64.0.0/10" in rendered
    assert "dbpurgeage" in rendered


def test_fail2ban_jails_carry_the_journalmatch_fix_and_docker_user_chain() -> None:
    rendered = render_fail2ban_jails(tailscale_enabled=True)
    assert "journalmatch = _SYSTEMD_UNIT=ssh.service" in rendered
    assert "chain=DOCKER-USER" in rendered
    assert "100.64.0.0/10" in rendered  # tailnet note so the door is never banned
    rendered_off = render_fail2ban_jails(tailscale_enabled=False)
    assert "100.64.0.0/10" not in rendered_off.split("[traefik]")[0]


def test_fail2ban_jails_ship_finite_bantimes() -> None:
    rendered = render_fail2ban_jails(tailscale_enabled=False)
    assert "maxretry = 5" in rendered  # sshd
    assert "maxretry = 20" in rendered  # edge: 401/403 chatter needs headroom
    assert "bantime = 1h" in rendered


def test_traefik_jail_pins_the_file_backend() -> None:
    # Rollout-measured (B4 pass 2-4): the [DEFAULT] backend=systemd bled into
    # the traefik jail — a journal reader never sees wizard-access.log, so
    # the jail stayed dark while every file looked alive.
    section = render_fail2ban_jails(tailscale_enabled=False).split("[traefik]")[1]
    assert "backend  = polling" in section


def test_cage_drift_flags_a_traefik_jail_that_is_not_tailing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess as subprocess_module

    from dokploy_wizard.host_cage import TRAEFIK_ACCESS_LOG_PATH

    backend = UbuntuAptHostPrerequisiteBackend(_raw_env({"HOST_CAGE_DISABLE": "false"}))
    def fake_capture(command: tuple[str, ...]) -> str:
        return "Status: active\n22/tcp LIMIT\n80/tcp\n443/tcp\n443/udp\n"

    monkeypatch.setattr(backend, "_run_capture", fake_capture)
    monkeypatch.setattr(backend, "_path_matches_rendered", lambda *a, **k: True)
    monkeypatch.setattr(backend, "_daemon_posture_current", lambda: True)

    class Result:
        returncode = 0
        stdout = "No file is currently monitored\n"

    monkeypatch.setattr(subprocess_module, "run", lambda *a, **k: Result())
    drift = backend.cage_drift()
    assert "traefik jail is not tailing the edge access log" in drift

    class Tailing(Result):
        stdout = TRAEFIK_ACCESS_LOG_PATH + "\n"

    monkeypatch.setattr(subprocess_module, "run", lambda *a, **k: Tailing())
    assert backend.cage_drift() == ()


def test_traefik_filter_matches_v3_json_fields() -> None:
    rendered = render_fail2ban_traefik_filter()
    assert "ClientHost" in rendered
    assert "DownstreamStatus" in rendered
    assert "(401|403)" in rendered


def test_logrotate_reopens_traefik_via_sigusr1() -> None:
    rendered = render_logrotate_traefik()
    assert "/etc/dokploy/traefik/dynamic/wizard-access.log" in rendered
    assert "kill -USR1" in rendered
    # the Go template must ship literal (the rollout caught an escaped twin)
    assert "'{{.State.Pid}}'" in rendered


def test_path_mode_compare_is_numeric_not_stringish(tmp_path) -> None:
    """The rollout false-negative: oct() slices must never be compared
    against '0644'-style strings with mismatched lengths."""
    import os

    from dokploy_wizard.host_prereqs import UbuntuAptHostPrerequisiteBackend

    backend = UbuntuAptHostPrerequisiteBackend(_raw_env({"HOST_CAGE_DISABLE": "true"}))
    target = tmp_path / "artifact"
    target.write_text("body\n")
    os.chmod(target, 0o644)
    assert backend._path_matches_rendered(str(target), "body\n", mode="0644")
    os.chmod(target, 0o755)
    assert not backend._path_matches_rendered(str(target), "body\n", mode="0644")
    assert backend._path_matches_rendered(str(target), "body\n", mode="0755")


# -- DOCKER-USER: the raw :3000 drop on the post-DNAT path -------------------

def test_docker_user_drop_rule_argv_is_exact() -> None:
    assert docker_user_drop_rule() == (
        "iptables",
        "-C",
        "DOCKER-USER",
        "-p",
        "tcp",
        "-m",
        "conntrack",
        "--ctorigdstport",
        "3000",
        "!",
        "-i",
        "lo",
        "-j",
        "DROP",
    )


def test_docker_user_script_is_idempotent_and_excludes_loopback() -> None:
    files = {f.path: f.content for f in cage_files(tailscale_enabled=False)}
    rendered = files[DOCKER_USER_SCRIPT_PATH]
    assert "iptables -C DOCKER-USER" in rendered
    assert "|| iptables -A DOCKER-USER" in rendered
    assert "! -i lo" in rendered
    assert "--ctorigdstport 3000" in rendered
    assert "#!/bin/sh" in rendered


def test_cage_service_unit_runs_after_docker() -> None:
    files = {f.path: f.content for f in cage_files(tailscale_enabled=False)}
    rendered = files[CAGE_SERVICE_UNIT_PATH]
    assert "After=docker.service" in rendered
    assert f"ExecStart={DOCKER_USER_SCRIPT_PATH}" in rendered
    assert "WantedBy=multi-user.target" in rendered


def test_cage_file_paths_and_modes() -> None:
    files = {f.path: f.mode for f in cage_files(tailscale_enabled=False)}
    assert files == {
        FAILO2BAN_DEFAULTS_PATH: "0644",
        FAILO2BAN_JAILS_PATH: "0644",
        FAILO2BAN_TRAEFIK_FILTER_PATH: "0644",
        LOGROTATE_TRAEFIK_PATH: "0644",
        DOCKER_USER_SCRIPT_PATH: "0755",
        CAGE_SERVICE_UNIT_PATH: "0644",
        APT_AUTO_UPGRADES_PATH: "0644",
        "/etc/apt/apt.conf.d/52unattended-upgrades-local": "0644",
        # daemon.json is merged in place, not a rendered CageFile
    }
    assert DOCKER_DAEMON_JSON_PATH not in files


# -- daemon posture: merge, never clobber ------------------------------------

def test_daemon_posture_preserves_operator_keys_and_sorts() -> None:
    rendered = render_daemon_posture({"iptables": True, "bip": "192.168.100.1/24"})
    payload = json.loads(rendered)
    assert payload == {
        "bip": "192.168.100.1/24",
        "iptables": True,
        # swarm-corrected (measured at rollout): live-restore TRUE refuses
        # dockerd to start on a swarm box — the posture states it false.
        "live-restore": False,
        "userland-proxy": False,
    }
    # merge is stable: re-merging the result changes nothing
    assert render_daemon_posture(payload) == rendered


def test_apply_cage_orders_edge_allows_before_daemon_surgery() -> None:
    """The rollout incident: a failed docker restart between enable and the
    80/443 allows left the box default-deny on its own edge."""
    backend = UbuntuAptHostPrerequisiteBackend(_raw_env({"HOST_CAGE_DISABLE": "false"}))
    seen: list[str] = []

    def record(command, *, failure_detail, input_text=None):
        seen.append(" ".join(command))

    backend._run_privileged_command = record  # type: ignore[method-assign]
    backend.apply_cage()
    joined = "\n".join(seen)
    enable_at = seen.index("ufw --force enable")
    edge_at = seen.index("ufw allow 80/tcp")
    daemon_prefix = "tee " + DOCKER_DAEMON_JSON_PATH
    daemon_at = next(i for i, line in enumerate(seen) if line.startswith(daemon_prefix))
    assert enable_at < edge_at < daemon_at, joined
    assert "ufw allow 443/udp" in seen


# -- forced env hooks (test/CI seams) ----------------------------------------

def test_forced_cage_false_reports_drift_and_true_reports_pass() -> None:
    drifted = UbuntuAptHostPrerequisiteBackend(
        _raw_env({"HOST_PREREQ_HOST_CAGE_READY": "false"})
    )
    assert drifted.cage_drift() == ("forced drift (HOST_PREREQ_HOST_CAGE_READY)",)
    ready = UbuntuAptHostPrerequisiteBackend(_raw_env({"HOST_PREREQ_HOST_CAGE_READY": "true"}))
    assert ready.cage_drift() == ()
    disabled = UbuntuAptHostPrerequisiteBackend(_raw_env({"HOST_CAGE_DISABLE": "true"}))
    assert disabled.cage_drift() == ()


def test_cage_drift_blocks_the_noop_answer_and_remediation_applies_cage() -> None:
    backend = _AssessFake(("ufw is not enabled", "fail2ban is not running"))
    result = assess_host_prerequisites(host_facts=_host_facts(), backend=backend)
    assert result.outcome == "missing_prerequisites"
    cage_check = next(c for c in result.checks if c.name == "host_cage")
    assert isinstance(cage_check, HostPrerequisiteCheck)
    assert cage_check.status == "fail"
    assert "ufw is not enabled" in cage_check.detail
    assert any("host cage" in note for note in result.notes)

    remediate_host_prerequisites(assessment=result, backend=backend)
    assert backend.calls[-1] == "cage"


def test_converged_cage_keeps_the_noop_answer() -> None:
    backend = _AssessFake(())
    result = assess_host_prerequisites(host_facts=_host_facts(), backend=backend)
    assert result.outcome == "noop"


# -- the always-on convergence lane ------------------------------------------

def test_converge_lane_noop_when_cage_converged() -> None:
    from dokploy_wizard.host_prereqs import converge_host_cage

    summary = converge_host_cage(
        raw_env=_raw_env({"HOST_PREREQ_HOST_CAGE_READY": "true"}),
        backend_factory=lambda env: _AssessFake(()),
    )
    assert summary == {"outcome": "noop", "drift": []}


def test_converge_lane_applies_on_drift_and_reports_after_state() -> None:
    from dokploy_wizard.host_prereqs import converge_host_cage

    backend = _AssessFake(("ufw is not enabled",))
    converge_calls: list[str] = []

    def apply():
        backend.cage_drift_value = ()
        converge_calls.append("cage")

    backend.apply_cage = apply  # type: ignore[method-assign]
    summary = converge_host_cage(
        raw_env=_raw_env({"HOST_PREREQ_FAIL2BAN_INSTALLED": "true",
                          "HOST_PREREQ_UNATTENDED_UPGRADES_INSTALLED": "true"}),
        backend_factory=lambda env: backend,
    )
    assert summary == {"outcome": "applied", "drift": []}
    assert converge_calls == ["cage"]


def test_converge_lane_respects_the_disable_brake() -> None:
    from dokploy_wizard.host_prereqs import converge_host_cage

    summary = converge_host_cage(
        raw_env=_raw_env({"HOST_CAGE_DISABLE": "true"}),
        backend_factory=lambda env: UbuntuAptHostPrerequisiteBackend(env),
    )
    assert summary == {"outcome": "disabled", "drift": []}


def test_converge_lane_dry_run_reports_without_touching() -> None:
    from dokploy_wizard.host_prereqs import converge_host_cage

    backend = _AssessFake(("fail2ban is not running",))
    summary = converge_host_cage(
        raw_env=_raw_env({"STACK_NAME": "x"}), dry_run=True, backend_factory=lambda env: backend
    )
    assert summary["outcome"] == "dry_run"
    assert summary["drift"] == ["fail2ban is not running"]
    assert backend.calls == []
