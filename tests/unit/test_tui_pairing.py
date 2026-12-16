"""The cf lane behind the TUI's pairing screen (ADR 0035, ADR 0027 CLI-first).

The TUI never reimplements these: it calls ``login_for_mint`` and
``mint_zone_wizard_token`` directly. The traps pinned here are the ones the
first live drives measured — the device code prints on *stderr*, a leftover
capable session must not demand a second consent, and the minted secret rides
only the create response.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from dokploy_wizard.networking import cf_bootstrap
from dokploy_wizard.networking.cf_bootstrap import (
    CfBootstrapError,
    CfCli,
    login_for_mint,
    mint_zone_wizard_token,
)


def _script(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-cf.sh"
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    return script


class TestDefaultDeviceRun:
    def test_code_and_url_stream_through_and_zero_exit_is_empty(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        script = _script(
            tmp_path,
            "echo 'To request access, visit: https://dash.cloudflare.com/oauth2"
            "/device/verify' >&2\n"
            "echo 'and enter the code: WDJB-XSGT-QKLM' >&2\n"
            "echo 'profile banner on stdout is discarded' ",
        )
        out = cf_bootstrap._default_device_run([str(script)], {}, 10.0)
        assert out == ""
        err = capsys.readouterr().err
        assert "device/verify" in err
        assert "WDJB-XSGT-QKLM" in err
        assert "stdout is discarded" not in err

    def test_denied_consent_raises_with_the_status(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        script = _script(tmp_path, "echo denied >&2\nexit 1")
        with pytest.raises(CfBootstrapError, match="exited with status 1"):
            cf_bootstrap._default_device_run([str(script)], {}, 10.0)

    def test_a_stalled_poll_is_killed_not_hung(self, tmp_path: Path) -> None:
        # stderr closes but the process keeps polling forever: the wait cap is
        # what bounds this lane (the real cf keeps stderr open and dies on its
        # own ~300s consent cap first)
        script = _script(tmp_path, "exec 2>&-\nsleep 30")
        with pytest.raises(CfBootstrapError, match="timed out"):
            cf_bootstrap._default_device_run([str(script)], {}, 0.2)
        # proc.kill() + raise guarantees the child is reaped


class TestLoginForMint:
    def test_a_capable_leftover_session_skips_the_consent_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cf_bootstrap, "session_can_mint", lambda cli, domain: True)
        device_calls: list[Sequence[str]] = []

        def device(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> str:
            device_calls.append(argv)
            return ""

        cli = CfCli(run_fn=lambda argv, env, timeout: "", device_run_fn=device)
        assert login_for_mint(cli, "example.com") is False
        assert device_calls == []

    def test_an_incapable_session_runs_the_device_login(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cf_bootstrap, "session_can_mint", lambda cli, domain: False)
        device_calls: list[Sequence[str]] = []

        def device(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> str:
            device_calls.append(argv)
            return ""

        cli = CfCli(run_fn=lambda argv, env, timeout: "", device_run_fn=device)
        assert login_for_mint(cli, "example.com") is True
        assert len(device_calls) == 1
        assert "--device" in device_calls[0]


class TestMintZoneWizardToken:
    @staticmethod
    def _run(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> str:
        verb = " ".join(argv)
        if "zones list" in verb:
            return json.dumps(
                {
                    "result_info": {},
                    "result": [
                        {
                            "id": "zone-1",
                            "name": "example.com",
                            "account": {"id": "acct-1"},
                        }
                    ],
                }
            )
        if "permission-groups" in verb or "permission groups" in verb:
            return json.dumps(
                {
                    "result": [
                        {"uuid": "g-zone-read", "name": "Zone Read"},
                        {"uuid": "g-dns-read", "name": "DNS Read"},
                        {"uuid": "g-dns-edit", "name": "DNS Write"},
                    ]
                }
            )
        if "tokens create" in verb:
            return json.dumps({"success": True, "result": {"id": "tok-1", "value": "cfut_secret"}})
        raise AssertionError(f"unexpected argv: {verb}")

    def test_mint_is_zone_scoped_and_carries_the_secret(self) -> None:
        cli = CfCli(run_fn=self._run, base_env={})
        minted = mint_zone_wizard_token(cli, stack_name="example-com", root_domain="example.com")
        assert minted.token == "cfut_secret"
        assert minted.token_id == "tok-1"
        assert minted.account_id == "acct-1"
        assert minted.zone_id == "zone-1"
        assert minted.name == "example-com-wizard"

    def test_a_create_response_without_the_secret_fails_loudly(self) -> None:
        def run(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> str:
            verb = " ".join(argv)
            if "tokens create" in verb:
                return json.dumps({"id": "tok-1"})  # no value: the mint is incomplete
            return self._run(argv, env, timeout)

        cli = CfCli(run_fn=run, base_env={})
        with pytest.raises(CfBootstrapError, match="did not carry the secret"):
            mint_zone_wizard_token(cli, stack_name="example-com", root_domain="example.com")

    def test_a_renamed_permission_group_aborts_the_mint(self) -> None:
        def run(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> str:
            if "permission" in " ".join(argv):
                return json.dumps({"result": [{"uuid": "x", "name": "Zones Read Only"}]})
            return self._run(argv, env, timeout)

        cli = CfCli(run_fn=run, base_env={})
        with pytest.raises(CfBootstrapError, match="no entry for Zone Read"):
            mint_zone_wizard_token(cli, stack_name="example-com", root_domain="example.com")


if sys.platform == "win32":  # pragma: no cover - the lane is POSIX subprocess-shaped
    pytest.skip(allow_module_level=True)
