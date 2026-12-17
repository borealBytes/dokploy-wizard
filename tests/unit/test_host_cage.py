# mypy: ignore-errors
# ADR 0029 B3: the cage renders are the contract — package-state gate.

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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
    AlertConfig,
    cage_files,
    docker_user_drop_rule,
    prove_traefik_jail,
    render_daemon_posture,
    render_fail2ban_defaults,
    render_fail2ban_jails,
    render_fail2ban_traefik_filter,
    render_goaccess_conf,
    render_logrotate_traefik,
    render_report_httpd_unit,
    render_report_service_unit,
    render_report_timer_unit,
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
from tests.unit.test_tailnets import BOX_UFW_STATUS, BOX_UFW_STATUS_BLANKET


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
    # ADR 0033: the rule functions take the binary — both families are driven
    # through the same idempotent -C/-A pair, v6 guarded by binary presence.
    assert '"$1" -C DOCKER-USER' in rendered
    assert '|| "$1" -A DOCKER-USER' in rendered
    assert "! -i lo" in rendered
    assert "--ctorigdstport 3000" in rendered
    assert "#!/bin/sh" in rendered
    assert "drop_raw_panel iptables" in rendered
    assert "drop_raw_panel ip6tables" in rendered
    assert "command -v ip6tables" in rendered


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
        # ADR 0033 report lane: static viewer over the cage's own log.
        "/etc/systemd/system/dokploy-wizard-report.service": "0644",
        "/etc/systemd/system/dokploy-wizard-report.timer": "0644",
        "/etc/systemd/system/dokploy-wizard-report-httpd.service": "0644",
        # box-measured: goaccess needs the positional Traefik recipe, not
        # the auto-JSON mode (its key set is Traefik-specific).
        "/var/lib/dokploy-wizard/goaccess.conf": "0644",
        APT_AUTO_UPGRADES_PATH: "0644",
        "/etc/apt/apt.conf.d/52unattended-upgrades-local": "0644",
        # daemon.json is merged in place, not a rendered CageFile
    }
    assert DOCKER_DAEMON_JSON_PATH not in files
    # ADR 0033 alert lane: only ships when an operator mail target exists.
    alert = AlertConfig(email="ops@example.invalid", sender="bot@example.invalid")
    with_alert = {f.path: f.mode for f in cage_files(tailscale_enabled=False, alert=alert)}
    assert with_alert["/usr/local/bin/dokploy-wizard-alert"] == "0755"
    assert with_alert["/etc/cron.d/dokploy-wizard-alert"] == "0644"
    cron = next(
        f.content for f in cage_files(tailscale_enabled=False, alert=alert)
        if f.path == "/etc/cron.d/dokploy-wizard-alert"
    )
    assert "*/15 * * * * root /usr/local/bin/dokploy-wizard-alert --check" in cron
    # Heartbeat is opt-in, and when on it rides the daily cron line.
    heartbeat_cron = next(
        f.content
        for f in cage_files(
            tailscale_enabled=False,
            alert=AlertConfig(
                email="ops@example.invalid", sender="bot@example.invalid", heartbeat=True
            ),
        )
        if f.path == "/etc/cron.d/dokploy-wizard-alert"
    )
    assert "--heartbeat" in heartbeat_cron
    assert "--heartbeat" not in cron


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


# -- ADR 0033: capped full-traffic log ---------------------------------------

def test_logrotate_bounds_the_unfiltered_log_by_size_not_by_filter() -> None:
    rendered = render_logrotate_traefik()
    assert "hourly" in rendered
    assert "maxsize 64M" in rendered
    assert "rotate 6" in rendered
    assert "compress" in rendered
    # ADR 0033: client IPs are personal data; the file re-creates 0600.
    assert "create 0600 root root" in rendered


# -- ADR 0033: report lane renders -------------------------------------------

def test_report_units_ship_catchup_timer_and_ufw_scoped_bind() -> None:
    service = render_report_service_unit()
    assert "Type=oneshot" in service
    assert "/usr/bin/goaccess" in service
    assert "--no-global-config --config-file=/var/lib/dokploy-wizard/goaccess.conf" in service
    assert "--output=/var/lib/dokploy-wizard/report/index.html" in service
    timer = render_report_timer_unit()
    assert "OnBootSec=2min" in timer
    assert "OnUnitInactiveSec=1h" in timer
    assert "WantedBy=timers.target" in timer
    httpd = render_report_httpd_unit()
    assert "/usr/bin/busybox httpd -f -p 8124" in httpd
    assert "-h /var/lib/dokploy-wizard/report" in httpd
    # busybox httpd takes -u USER[:GRP]; a -g flag prints usage and dies
    # (box-measured crash-loop), and the tailnet story depends on the
    # PUBLIC bind — never narrow it to loopback or the tailnet loses too.
    assert "-u nobody:nogroup" in httpd
    assert "-g" not in httpd
    assert "Restart=on-failure" in httpd
    # Public reach is denied by ABSENCE of a ufw allow, not by a bind drop:
    # the tailnet blanket allow still reaches it. Assert the bind stays public.
    assert "-p 127.0.0.1" not in httpd


# -- ADR 0033: alert script invariants ----------------------------------------

def _alert() -> str:
    from dokploy_wizard.host_cage import render_alert_script

    return render_alert_script(
        AlertConfig(email="ops@example.invalid", sender="relay@example.invalid")
    )


def test_alert_script_is_bash_valid_and_edge_triggered() -> None:
    import subprocess

    rendered = _alert()
    subprocess.run(["bash", "-n"], input=rendered, text=True, check=True)
    assert "ops@example.invalid" in rendered
    assert "relay@example.invalid" in rendered
    assert "__EMAIL__" not in rendered and "__SENDER__" not in rendered
    # edge trigger + both transitions + opt-in heartbeat + explicit-send lane
    assert "last-red" in rendered
    assert "[ALL CLEAR]" in rendered
    assert "[ALERT]" in rendered
    assert "--heartbeat" in rendered
    assert '"$mode" = "--send"' in rendered
    # mail rides the relay container; no host MTA assumption anywhere.
    # Selector is the `<stack>-shared-postfix` service-name SUFFIX (box-
    # measured: the bare `service=postfix` label filter matched nothing —
    # the planner names it after the stack — so every mail skipped silently).
    assert '*shared-postfix)' in rendered
    assert 'com.docker.compose.service' in rendered
    assert "'label=com.docker.compose.service=postfix'" not in rendered
    assert "/usr/sbin/sendmail -t -i" in rendered
    # cert truth reads the ACME store, not a rendered host list. The dynamic/
    # path is the one Dokploy's bundled Traefik actually uses (box-measured);
    # the bare path rides as a fallback candidate, and the probe picks at
    # runtime rather than trusting a single baked location.
    assert '"/etc/dokploy/traefik/dynamic/acme.json"' in rendered
    assert '"/etc/dokploy/traefik/acme.json"' in rendered
    assert "for candidate in" in rendered
    assert "notAfter" in rendered
    # the Dokploy-bundled Traefik writes no notAfter JSON field, so the leaf
    # certificate is the expiry oracle (base64(PEM) -> ssl decode).
    assert "_test_decode_cert" in rendered
    assert "-----BEGIN CERTIFICATE-----" in rendered
    # no mail-flood primitives: sends only sit at the three mode branches
    # (heartbeat x2, edge-trigger x2, explicit --send)
    assert rendered.count("send_mail ") <= 5
    assert "flock" in rendered


# -- ADR 0033: live jail proof ------------------------------------------------

class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _FakeJailRunner:
    """Fake subprocess for the jail proof.

    ``banned_ip`` is who the jail status shows as banned; ``log_client_host``
    is who the access-log tail says the freshest 401 came from. Keeping them
    apart models the box-measured docker MASQUERADE rewrite: the proof binds
    one address, the edge LOGS another, and the ban must follow the log.
    """

    def __init__(
        self,
        *,
        banned: bool,
        chain: bool,
        banned_ip: str = "198.51.100.10",
        log_client_host: str = "198.51.100.10",
    ) -> None:
        self.banned = banned
        self.chain = chain
        self.banned_ip = banned_ip
        self.log_client_host = log_client_host
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *argv: str, **kwargs: object) -> _Proc:
        cmd = tuple(argv[0] if len(argv) == 1 and isinstance(argv[0], list) else argv)
        self.calls.append(cmd)
        joined = " ".join(cmd)
        if cmd[:3] == ("ip", "route", "get"):
            return _Proc(stdout="1.1.1.1 via 10.0.0.1 dev eth0 src 10.0.0.5\n")
        if cmd[:2] == ("ip", "addr"):
            return _Proc()
        if cmd[:2] == ("fail2ban-client", "status"):
            if self.banned:
                body = f"  |- Currently banned:\t1\n  |- {self.banned_ip}\n"
            else:
                body = "  |- Currently banned:\t0\n"
            return _Proc(stdout=body)
        if cmd[:3] == ("iptables", "-S", "DOCKER-USER"):
            jump = "-A DOCKER-USER -j f2b-traefik\n" if self.chain else ""
            return _Proc(stdout="-N DOCKER-USER\n" + jump)
        if cmd[:2] == ("fail2ban-client", "set"):
            return _Proc()
        if cmd[0] == "tail":
            # A real Traefik JSON failure line: DownstreamStatus gates it,
            # ClientHost names the subject the jail will ban.
            return _Proc(
                stdout=(
                    '{"ClientHost":"unrelated.scanner","DownstreamStatus":200}\n'
                    '{"ClientHost":"' + self.log_client_host + '","DownstreamStatus":401,'
                    '"DownstreamContentSize":15,"requestPath":"/v1/chat/completions"}\n'
                )
            )
        raise AssertionError(f"unexpected command: {joined}")


def test_prove_jail_follows_the_log_subject_when_docker_rewrites_the_bind() -> None:
    """Box-measured: MASQUERADE turns the bind into the bridge gateway, and
    the jail bans THAT. The proof must learn the arrival from the log, pass
    on the ban of the REWRITTEN subject, and clean up both addresses."""
    runner = _FakeJailRunner(
        banned=True,
        chain=True,
        banned_ip="172.18.0.1",
        log_client_host="172.18.0.1",
    )
    proven, receipts = prove_traefik_jail(
        url="https://litellm.example.invalid/v1/chat/completions",
        sleeper=lambda _s: None,
        runner=runner,
        poster=lambda _url, _ip: 401,
    )
    assert proven is True
    assert any("172.18.0.1" in r and "docker NAT rewrote the bind" in r for r in receipts)
    assert any("ban of 172.18.0.1 live in jail" in r for r in receipts)
    unbans = [c for c in runner.calls if c[:4] == ("fail2ban-client", "set", "traefik", "unbanip")]
    assert {c[4] for c in unbans} == {"198.51.100.10", "172.18.0.1"}


def test_prove_jail_passes_only_on_ban_plus_chain() -> None:
    runner = _FakeJailRunner(banned=True, chain=True)
    proven, receipts = prove_traefik_jail(
        url="https://litellm.example.invalid/v1/chat/completions",
        sleeper=lambda _s: None,
        runner=runner,
        poster=lambda _url, _ip: 401,
    )
    assert proven is True
    assert any("statuses {401: 21}" in r for r in receipts)
    assert any("f2b-traefik jump" in r for r in receipts)
    cleanup = [c for c in runner.calls if c[:2] == ("fail2ban-client", "set")]
    assert cleanup
    assert cleanup[0][:5] == (
        "fail2ban-client", "set", "traefik", "unbanip", "198.51.100.10"
    )
    assert ("ip", "addr", "del", "198.51.100.10/32", "dev", "eth0") in runner.calls


def test_prove_jail_reports_ban_without_chain_as_unproven() -> None:
    runner = _FakeJailRunner(banned=True, chain=False)
    proven, receipts = prove_traefik_jail(
        url="https://litellm.example.invalid/v1/chat/completions",
        sleeper=lambda _s: None,
        runner=runner,
        poster=lambda _url, _ip: 403,
    )
    assert proven is False
    assert any("NO f2b-traefik jump" in r for r in receipts)


def test_prove_jail_cleans_up_even_without_ban() -> None:
    runner = _FakeJailRunner(banned=False, chain=False)
    proven, _receipts = prove_traefik_jail(
        url="https://litellm.example.invalid/v1/chat/completions",
        sleeper=lambda _s: None,
        runner=runner,
        poster=lambda _url, _ip: 401,
        poll_limit=2,
    )
    assert proven is False
    assert ("ip", "addr", "del", "198.51.100.10/32", "dev", "eth0") in runner.calls
    assert any(c[:2] == ("fail2ban-client", "set") for c in runner.calls)


def test_prove_jail_fails_loudly_when_nothing_is_ban_eligible() -> None:
    """Box-measured lesson: Ubuntu curl 8.5 has no --local-ip, so the first
    live proof fired 21 usage-errors and looked like an unresponsive jail.
    A proof whose traffic earns no 401/403 must say exactly that."""
    runner = _FakeJailRunner(banned=False, chain=False)
    seen: list[str] = []

    def poster(_url: str, _ip: str) -> int:
        seen.append("shot")
        return 405

    proven, receipts = prove_traefik_jail(
        url="https://litellm.example.invalid/v1/chat/completions",
        sleeper=lambda _s: None,
        runner=runner,
        poster=poster,
    )
    assert proven is False
    assert len(seen) == 21
    assert any("ban-eligible" in r for r in receipts)
    assert any("no 401/403" in r for r in receipts)
    # Cleanup still runs (the address never leaks).
    assert ("ip", "addr", "del", "198.51.100.10/32", "dev", "eth0") in runner.calls


def test_goaccess_conf_is_the_measured_positional_recipe() -> None:
    rendered = render_goaccess_conf()
    assert "date-format %Y-%m-%d" in rendered
    assert "time-format %H:%M:%S" in rendered
    # Positional template: every Traefik key in schema order, %^ skipping
    # what is not plotted, the timestamp split as %dT%tZ (measured against
    # goaccess 1.8.1 on the reference box).
    assert '"ClientHost":"%h"' in rendered
    assert '"DownstreamStatus":"%s"' in rendered
    assert '"time":"%dT%tZ"' in rendered
    import json

    template = rendered.split("log-format ", 1)[1].strip()
    parsed = json.loads(template)
    assert list(parsed) == [
        "ClientAddr", "ClientHost", "ClientPort", "ClientUsername",
        "DownstreamContentSize", "DownstreamStatus", "Duration",
        "OriginContentSize", "OriginDuration", "OriginStatus", "Overhead",
        "RequestAddr", "RequestContentSize", "RequestCount", "RequestHost",
        "RequestMethod", "RequestPath", "RequestPort", "RequestProtocol",
        "RequestScheme", "RetryAttempts", "RouterName", "ServiceAddr",
        "ServiceName", "ServiceURL", "StartLocal", "StartUTC", "TLSCipher",
        "TLSVersion", "entryPointName", "level", "msg", "time",
    ]


# -- ADR 0033 cert-expiry posture: leaf-PEM decode (the Dokploy Traefik build
# carries no notAfter JSON field; the certificate is the only oracle) --------

# Deterministic self-signed fixtures. `soon` expires ~5 days after the 2026-12-15
# capture (always < the 30-day warn window, and stays flagged once it lapses);
# `far` expires in 2031 (always clear). Both branches hold against wall-clock for
# years, so the test never flakes on the calendar.
_SOON_CERT_B64 = (
    "LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCk1JSUJqVENDQVRPZ0F3SUJBZ0lVSkwydzBD"
    "SkNkNlJVYnZFMnBjcnNDWDNxUFcwd0NnWUlLb1pJemowRUF3SXcKSERFYU1CZ0dBMVVFQXd3"
    "UmMyOXZiaTVsZUdGdGNHeGxMblJsYzNRd0hoY05Nall4TWpFMU1qTXlPREV3V2hjTgpNall4"
    "TWpJd01qTXlPREV3V2pBY01Sb3dHQVlEVlFRRERCRnpiMjl1TG1WNFlXMXdiR1V1ZEdWemRE"
    "QlpNQk1HCkJ5cUdTTTQ5QWdFR0NDcUdTTTQ5QXdFSEEwSUFCQk5MMCt2U2pxVnFLMWR2S2Jl"
    "MlNyWU40Qm9VS1loTkR3MXEKcDA0eHBFSG9yUXk1alQzWmM1NEFUNS8xUHZ3bEdaU0l3QXZ2"
    "STRJM2lTV01KQnVuc2ppalV6QlJNQjBHQTFVZApEZ1FXQkJSc2VOR0NsS2FjU3p3SDBHZDRV"
    "cTZ2WDVNQTBUQWZCZ05WSFNNRUdEQVdnQlJzZU5HQ2xLYWNTendICjBHZDRVcTZ2WDVNQTBU"
    "QVBCZ05WSFJNQkFmOEVCVEFEQVFIL01Bb0dDQ3FHU000OUJBTUNBMGdBTUVVQ0lRQ3IKcGxL"
    "bWNlS1l1eG81aXJsMDlqK1krRlhOSlY5WkFKQnFmczVXcFgyTWZBSWdEbVg4NWJma0RZT2tk"
    "T3BXZ3BjVQpZejQvbDFGK0FnSktpajNzUjFGWFplZz0KLS0tLS1FTkQgQ0VSVElGSUNBVEUt"
    "LS0tLQo="
)
_FAR_CERT_B64 = (
    "LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCk1JSUJqRENDQVRHZ0F3SUJBZ0lVWTZBNTB3"
    "aytYbFFrWU9Xbkg0QlhvTENZbzY4d0NnWUlLb1pJemowRUF3SXcKR3pFWk1CY0dBMVVFQXd3"
    "UVptRnlMbVY0WVcxd2JHVXVkR1Z6ZERBZUZ3MHlOakV5TVRVeU16STRNVEJhRncwegpNVEV4"
    "TVRreU16STRNVEJhTUJzeEdUQVhCZ05WQkFNTUVHWmhjaTVsZUdGdGNHeGxMblJsYzNRd1dU"
    "QVRCZ2NxCmhrak9QUUlCQmdncWhrak9QUU1CQndOQ0FBUVRTOVByMG82bGFpdFhieW0zdGtx"
    "MkRlQWFGQ21JVFE4TmFxZE8KTWFSQjZLME11WTA5MlhPZUFFK2Y5VDc4SlJtVWlNQUw3eU9D"
    "TjRrbGpDUWJwN0k0bzFNd1VUQWRCZ05WSFE0RQpGZ1FVYkhqUmdwU21uRXM4QjlCbmVGS3Vy"
    "MStUQU5Fd0h3WURWUjBqQkJnd0ZvQVViSGpSZ3BTbW5FczhCOUJuCmVGS3VyMStUQU5Fd0R3"
    "WURWUjBUQVFIL0JBVXdBd0VCL3pBS0JnZ3Foa2pPUFFRREFnTkpBREJHQWlFQXMyemcKaTVL"
    "clZxbHA3eElNc0ZtcmVDQS8waHlLZVp1RUNlY1lyWk41VmtZQ0lRQ2J5b2NKNFdXQitjeEFB"
    "amtrV2RCcQpWR1I1eW9kaW91dWUxU1hETVUxZWlRPT0KLS0tLS1FTkQgQ0VSVElGSUNBVEUt"
    "LS0tLQo="
)


def _acme_doc_with_certs(*cert_b64: str) -> str:
    import json as _json

    certs = [
        {
            "domain": {"main": "host%d.example.test" % n, "sans": []},
            "certificate": blob,
        }
        for n, blob in enumerate(cert_b64)
    ]
    return _json.dumps({"letsencrypt": {"Certificates": certs}})


def test_security_cert_lines_flags_expiry_from_the_leaf_certificate(tmp_path: Path) -> None:
    """The `security` verb reads real expiries with no notAfter JSON field."""
    from dokploy_wizard.cli import _security_cert_lines

    store = tmp_path / "acme.json"
    store.write_text(_acme_doc_with_certs(_SOON_CERT_B64, _FAR_CERT_B64), encoding="utf-8")
    text = "\n".join(_security_cert_lines(str(store)))
    assert "host0.example.test" in text
    assert "renewing?" in text.split("host1")[0]  # soon -> flagged
    assert "renewing?" not in text.split("host1")[1]  # far -> clear


def test_security_cert_lines_still_honors_a_json_notafter(tmp_path: Path) -> None:
    """A build that DOES carry the JSON field is read without a cert decode."""
    import json as _json

    from dokploy_wizard.cli import _security_cert_lines

    store = tmp_path / "acme.json"
    store.write_text(
        _json.dumps(
            {
                "letsencrypt": {
                    "Certificates": [
                        {
                            "domain": {"main": "a.example.test"},
                            "notAfter": "2020-01-01T00:00:00Z",
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    assert "a.example.test" in "\n".join(_security_cert_lines(str(store)))


def test_security_cert_lines_reports_empty_and_unreadable(tmp_path: Path) -> None:
    from dokploy_wizard.cli import _security_cert_lines

    assert _security_cert_lines(str(tmp_path / "nope.json")) == [
        "  acme store unreadable (no certs yet?)"
    ]
    empty = tmp_path / "empty.json"
    empty.write_text('{"letsencrypt": {"Certificates": []}}', encoding="utf-8")
    assert _security_cert_lines(str(empty)) == ["  (no certificates in the store yet)"]


def test_alert_script_probes_the_dynamic_acme_path_first() -> None:
    """The rendered script tries the dynamic path, then the legacy one."""
    from dokploy_wizard.host_cage import (
        ALERT_ACME_JSON_CANDIDATES,
        AlertConfig,
        render_alert_script,
    )

    assert ALERT_ACME_JSON_CANDIDATES[0].endswith("/dynamic/acme.json")
    rendered = render_alert_script(
        AlertConfig(email="ops@example.invalid", sender="relay@example.invalid")
    )
    dynamic_pos = rendered.find("/etc/dokploy/traefik/dynamic/acme.json")
    legacy_pos = rendered.find('"/etc/dokploy/traefik/acme.json"')
    assert -1 < dynamic_pos < legacy_pos  # dynamic candidate comes first


def test_apply_cage_creates_file_parents_before_teeing() -> None:
    """Fresh-host regression (first from-zero TUI proof, 2026-12-16): the
    goaccess conf lives under /var/lib/dokploy-wizard, which only older boxes
    carry. tee without a parent died at the cage lane on a clean reinstall —
    every cage file write must create its parent first."""
    backend = UbuntuAptHostPrerequisiteBackend(_raw_env({"HOST_CAGE_DISABLE": "false"}))
    seen: list[str] = []

    backend._run_privileged_command = (
        lambda command, *, failure_detail, input_text=None: seen.append(" ".join(command))
    )  # type: ignore[method-assign]
    backend.apply_cage()
    parent = "install -m 0755 -d /var/lib/dokploy-wizard"
    write = "tee /var/lib/dokploy-wizard/goaccess.conf"
    assert parent in seen, seen
    assert seen.index(parent) < seen.index(write), seen


# -- per-interface tailnet posture in the drift probe (ADR 0036) --------------------

_BASE_ENV = {"STACK_NAME": "st", "ROOT_DOMAIN": "example.com", "HOST_CAGE_DISABLE": "false"}


class _UfwListing:
    """Seals every cage probe except the ufw listing the posture check reads."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, backend: Any, status: str) -> None:
        import subprocess as subprocess_module

        from dokploy_wizard.host_cage import TRAEFIK_ACCESS_LOG_PATH

        self.status = status
        monkeypatch.setattr(backend, "_run_capture", lambda command: self.status)
        monkeypatch.setattr(backend, "_path_matches_rendered", lambda *a, **k: True)
        monkeypatch.setattr(backend, "_daemon_posture_current", lambda: True)

        class Result:
            returncode = 0
            stdout = TRAEFIK_ACCESS_LOG_PATH + "\n"

        monkeypatch.setattr(subprocess_module, "run", lambda *a, **k: Result())


def test_cage_drift_flags_a_stale_blanket_allow_after_the_toggle_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dokploy_wizard.tailscale.netns import net_names

    veth = net_names("hosted").veth_host
    backend = UbuntuAptHostPrerequisiteBackend(
        _raw_env(
            {
                **_BASE_ENV,
                "ENABLE_HEADSCALE": "true",
                "TAILNETS": "personal,hosted",
                "TAILNET_PERSONAL_AUTH_KEY": "tskey-p",
                "TAILNET_PERSONAL_HOSTNAME": "box-p",
                "TAILNET_PERSONAL_CONTROL_PLANE": "false",
                "TAILNET_HOSTED_MODE": "hosted",
                "TAILNET_HOSTED_CONTROL_PLANE": "true",
            }
        )
    )
    listing = _UfwListing(monkeypatch, backend, BOX_UFW_STATUS_BLANKET)
    # The box still carries the blanket allow the pre-flip posture rendered,
    # and has never learned the namespace lane's veth allow — the exact lag
    # ADR 0036 flagged as an open item, now visible to the plan-neutral cage
    # lane on every real pass instead of waiting on a forced preflight.
    assert set(backend.cage_drift()) == {
        "tailscale0 management deny missing for 22, 3000, 8124",
        f"{veth} interface allow missing",
    }
    listing.status = BOX_UFW_STATUS
    assert backend.cage_drift() == ()


def test_cage_drift_flags_a_namespace_lane_missing_its_veth_allow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dokploy_wizard.tailscale.netns import net_names

    backend = UbuntuAptHostPrerequisiteBackend(
        _raw_env(
            {
                **_BASE_ENV,
                "ENABLE_HEADSCALE": "true",
                "TAILNETS": "hosted",
                "TAILNET_HOSTED_MODE": "hosted",
                "TAILNET_HOSTED_CONTROL_PLANE": "true",
            }
        )
    )
    _UfwListing(monkeypatch, backend, BOX_UFW_STATUS_BLANKET)
    veth = net_names("hosted").veth_host
    # Reference-box shape: the lane is live and control-plane, yet the cage
    # never learned the veth allow because the old probe only knew tailscale0.
    assert backend.cage_drift() == (f"{veth} interface allow missing",)


def test_cage_drift_still_flags_the_legacy_missing_allow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = UbuntuAptHostPrerequisiteBackend(
        _raw_env(
            {
                **_BASE_ENV,
                "ENABLE_TAILSCALE": "true",
                "TAILSCALE_AUTH_KEY": "tskey-x",
                "TAILSCALE_HOSTNAME": "box-1",
            }
        )
    )
    _UfwListing(monkeypatch, backend, BOX_UFW_STATUS)
    assert "tailscale0 interface allow missing" in backend.cage_drift()
