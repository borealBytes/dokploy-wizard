# ADR 0040 addendum (2026-12-18): the codespace web boot self-provisions
# OpenCode — the pinned CLI when no binary answers, and the wizard-captured
# DEDICATED CLI keys (OPENCODE_GO_CLI_API_KEY / OPENROUTER_CLI_API_KEY, never
# the shared LiteLLM pair) merged into opencode's own auth store.
# Codespace-guarded, idempotent, never fatal; the subprocess and PATH seams
# keep every test off the network.

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import pytest

from dokploy_wizard.tui.plan import InstallPlan
from dokploy_wizard.webui import service
from dokploy_wizard.webui.service import (
    OPENCODE_VERSION,
    _provision_codespace_opencode,
)

_ROOT = Path(__file__).resolve().parents[2]
_CLI_KEY = "oc_sk_test_0123456789abcdef"
_OR_KEY = "sk-or-test-0123456789abcdef"


class _Run:
    """The run seam: records (argv, timeout), may run an effect or raise;
    commands whose argv[0] is in ``fail_commands`` report exit code 1."""

    def __init__(
        self,
        returncode: int = 0,
        effect: Callable[[list[str]], None] | None = None,
        raise_error: Exception | None = None,
        fail_commands: Sequence[str] = (),
    ) -> None:
        self.calls: list[tuple[list[str], int]] = []
        self._returncode = returncode
        self._effect = effect
        self._raise_error = raise_error
        self._fail_commands = set(fail_commands)

    def __call__(self, argv: Sequence[str], timeout: int) -> subprocess.CompletedProcess[str]:
        command = list(argv)
        self.calls.append((command, timeout))
        if self._effect is not None:
            self._effect(command)
        if self._raise_error is not None:
            raise self._raise_error
        failed = bool(command) and command[0] in self._fail_commands
        return subprocess.CompletedProcess(command, 1 if failed else self._returncode)


def _codespace(home: Path, **extra: str) -> dict[str, str]:
    return {"CODESPACE_NAME": "calm-fork-a1b2c3", "HOME": str(home), **extra}


def _no_binary(_name: str) -> str | None:
    return None


def _env_file(tmp_path: Path, body: str) -> Path:
    path = tmp_path / ".install.env"
    path.write_text(body, encoding="utf-8")
    return path


def _auth_path(home: Path) -> Path:
    return home / ".local" / "share" / "opencode" / "auth.json"


# -- the guard ------------------------------------------------------------------


def test_outside_a_codespace_it_is_a_full_no_op(tmp_path: Path) -> None:
    recorder = _Run()
    sayed: list[str] = []
    home = tmp_path / "home"
    _provision_codespace_opencode(
        {"HOME": str(home)},
        _env_file(tmp_path, _key_line()),
        sayed.append,
        run=recorder,
        which=_no_binary,
    )
    assert recorder.calls == []
    assert sayed == []
    assert not _auth_path(home).exists()


def test_a_codespace_environment_without_home_stays_quiet(tmp_path: Path) -> None:
    # the shape the pre-existing webui tests pass: CODESPACE_NAME, no HOME —
    # the guard must no-op so no test or odd boot ever reaches the installer
    recorder = _Run()
    sayed: list[str] = []
    _provision_codespace_opencode(
        {"CODESPACE_NAME": "calm-fork-a1b2c3"},
        _env_file(tmp_path, _key_line()),
        sayed.append,
        run=recorder,
        which=_no_binary,
    )
    assert recorder.calls == []
    assert sayed == []


# -- the install step -------------------------------------------------------------


def test_install_skipped_when_path_lookup_finds_a_binary(tmp_path: Path) -> None:
    recorder = _Run()
    _provision_codespace_opencode(
        _codespace(tmp_path / "home"),
        _env_file(tmp_path, _key_line()),
        lambda _line: None,
        run=recorder,
        which=lambda name: "/usr/local/bin/opencode",
    )
    assert recorder.calls == []  # no installer, no ln — the CLI already answers


def test_install_skipped_when_a_pinned_home_holds_the_binary(tmp_path: Path) -> None:
    home = tmp_path / "home"
    binary = home / ".opencode" / "bin" / "opencode"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    recorder = _Run()
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, _key_line()),
        lambda _line: None,
        run=recorder,
        which=_no_binary,
    )
    assert recorder.calls == []
    # the configure step still runs on the skip path: the key lands regardless
    assert json.loads(_auth_path(home).read_text(encoding="utf-8"))["opencode-go"]["key"] == (
        "oc_sk_test_0123456789abcdef"
    )


def test_installer_runs_once_with_the_pin_on_the_bash_end(tmp_path: Path) -> None:
    recorder = _Run()
    _provision_codespace_opencode(
        _codespace(tmp_path / "home"),
        _env_file(tmp_path, _key_line()),
        lambda _line: None,
        run=recorder,
        which=_no_binary,
    )
    assert len(recorder.calls) == 1  # ln skipped: the fake installer created no binary
    argv, timeout = recorder.calls[0]
    assert argv[:2] == ["bash", "-c"]
    pipeline = argv[2]
    head, separator, tail = pipeline.partition("|")
    assert separator == "|"
    # the template's f17b lesson: the pin rides the BASH end or it no-ops
    assert "VERSION=" not in head
    assert "VERSION=2.2.5 bash" in tail
    assert "OPENCODE_INSTALL_DIR=" in tail
    assert "https://opencode.ai/v2/install" in head
    assert timeout == 180


def test_the_pin_matches_the_coder_workspace_template() -> None:
    # the two OpenCode pins are one decision — this test keeps them one line
    template = _ROOT / "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    assert f'opencode_version = "{OPENCODE_VERSION}"' in template.read_text(encoding="utf-8")


def test_installer_failure_is_a_line_not_an_abort(tmp_path: Path) -> None:
    home = tmp_path / "home"
    for recorder in (_Run(returncode=1), _Run(raise_error=OSError("no bash"))):
        sayed: list[str] = []
        _provision_codespace_opencode(
            _codespace(home),
            _env_file(tmp_path, _key_line()),
            sayed.append,
            run=recorder,
            which=_no_binary,
        )
        assert any("installer" in line.lower() for line in sayed), sayed
        # the configure step does not depend on the install step
        assert json.loads(_auth_path(home).read_text(encoding="utf-8"))["opencode-go"]["key"] == (
            "oc_sk_test_0123456789abcdef"
        )
        _auth_path(home).unlink()


def test_symlink_rides_after_a_succinct_install(tmp_path: Path) -> None:
    home = tmp_path / "home"
    binary = home / ".opencode" / "bin" / "opencode"

    def grow(command: list[str]) -> None:
        if command[0] == "bash":
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text("#!/bin/sh\n", encoding="utf-8")
            binary.chmod(0o755)

    recorder = _Run(effect=grow)
    sayed: list[str] = []
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, _key_line()),
        sayed.append,
        run=recorder,
        which=_no_binary,
    )
    assert len(recorder.calls) == 2
    argv, _timeout = recorder.calls[1]
    assert argv == ["ln", "-sf", str(binary), str(home / ".local" / "bin" / "opencode")]
    assert (home / ".local" / "bin").is_dir()  # the link dir exists even though ln was faked
    assert any("linked" in line for line in sayed), sayed


def test_a_failing_link_is_only_a_line(tmp_path: Path) -> None:
    home = tmp_path / "home"
    binary = home / ".opencode" / "bin" / "opencode"
    # ~/.local/bin as a plain FILE: makedirs skips it (suppress) and a real
    # ln would die ENOTDIR — and the ln is pinned to fail through the seam
    (home / ".local" / "bin").parent.mkdir(parents=True)
    (home / ".local" / "bin").write_text("not a directory", encoding="utf-8")

    def grow(command: list[str]) -> None:
        if command[0] == "bash":
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text("#!/bin/sh\n", encoding="utf-8")
            binary.chmod(0o755)

    recorder = _Run(effect=grow, fail_commands=("ln",))
    sayed: list[str] = []
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, _key_line()),
        sayed.append,
        run=recorder,
        which=_no_binary,
    )
    assert len(recorder.calls) == 2  # the ln was still attempted
    assert any("could not link" in line for line in sayed), sayed
    # the flow rode on: the auth store was still seeded
    assert json.loads(_auth_path(home).read_text(encoding="utf-8"))["opencode-go"]["key"] == (
        _CLI_KEY
    )


# -- the configure step -----------------------------------------------------------


def _key_line(name: str = "OPENCODE_GO_CLI_API_KEY") -> str:
    return f"{name}={_CLI_KEY}"


def test_auth_json_created_0600_with_the_captured_key(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, f"# captured by the claim lane\n{_key_line()}\n"),
        lambda _line: None,
        run=_Run(),
        which=_no_binary,
    )
    auth = _auth_path(home)
    assert auth.stat().st_mode & 0o777 == 0o600
    assert json.loads(auth.read_text(encoding="utf-8")) == {
        "opencode-go": {"type": "api", "key": _CLI_KEY}
    }


def test_xdg_data_home_moves_the_store(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _provision_codespace_opencode(
        _codespace(home, XDG_DATA_HOME=str(tmp_path / "xdg")),
        _env_file(tmp_path, _key_line()),
        lambda _line: None,
        run=_Run(),
        which=_no_binary,
    )
    assert (tmp_path / "xdg" / "opencode" / "auth.json").exists()
    assert not _auth_path(home).exists()


def test_the_dedicated_key_resolves_from_file_then_environment(tmp_path: Path) -> None:
    # the env-file name (claim lane territory)
    home = tmp_path / "home-a"
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, _key_line()),
        lambda _line: None,
        run=_Run(),
        which=_no_binary,
    )
    assert json.loads(_auth_path(home).read_text(encoding="utf-8"))["opencode-go"]["key"] == (
        _CLI_KEY
    )
    # and with no env file at all, the (injected) process environment answers
    home_b = tmp_path / "home-b"
    _provision_codespace_opencode(
        _codespace(home_b, OPENCODE_GO_CLI_API_KEY="oc_sk_from_process_env"),
        tmp_path / "missing.env",
        lambda _line: None,
        run=_Run(),
        which=_no_binary,
    )
    assert json.loads(_auth_path(home_b).read_text(encoding="utf-8"))["opencode-go"]["key"] == (
        "oc_sk_from_process_env"
    )


def test_an_invalid_env_file_is_no_answer_not_a_crash(tmp_path: Path) -> None:
    home = tmp_path / "home"
    sayed: list[str] = []
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, "lowercase keys are invalid\nnot-an-env-line\n"),
        sayed.append,
        run=_Run(),
        which=_no_binary,
    )
    assert not _auth_path(home).exists()


def test_no_key_anywhere_is_a_quiet_skip(tmp_path: Path) -> None:
    home = tmp_path / "home"
    sayed: list[str] = []
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, "ROOT_DOMAIN=example.com\n"),
        sayed.append,
        run=_Run(),
        which=_no_binary,
    )
    assert not _auth_path(home).exists()
    assert not any("auth" in line or "Zen" in line for line in sayed), sayed


def test_an_existing_entry_is_never_clobbered(tmp_path: Path) -> None:
    home = tmp_path / "home"
    auth = _auth_path(home)
    auth.parent.mkdir(parents=True)
    store = {
        "openai": {"type": "oauth", "refresh": "rt", "access": "at"},
        "opencode-go": {"type": "api", "key": "operator-owned-key"},
    }
    auth.write_text(json.dumps(store), encoding="utf-8")
    sayed: list[str] = []
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, _key_line()),
        sayed.append,
        run=_Run(),
        which=_no_binary,
    )
    assert json.loads(auth.read_text(encoding="utf-8")) == store
    assert any("wins" in line for line in sayed), sayed


def test_the_legacy_provider_id_counts_as_an_existing_entry(tmp_path: Path) -> None:
    home = tmp_path / "home"
    auth = _auth_path(home)
    auth.parent.mkdir(parents=True)
    auth.write_text(json.dumps({"opencode": {"type": "api", "key": "operator-owned-key"}}))
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, _key_line()),
        lambda _line: None,
        run=_Run(),
        which=_no_binary,
    )
    assert json.loads(auth.read_text(encoding="utf-8")) == {
        "opencode": {"type": "api", "key": "operator-owned-key"}
    }


def test_a_merge_preserves_every_other_provider(tmp_path: Path) -> None:
    home = tmp_path / "home"
    auth = _auth_path(home)
    auth.parent.mkdir(parents=True)
    oauth = {"type": "oauth", "refresh": "rt", "access": "at", "expires": 1}
    auth.write_text(json.dumps({"openai": oauth}), encoding="utf-8")
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, _key_line()),
        lambda _line: None,
        run=_Run(),
        which=_no_binary,
    )
    assert json.loads(auth.read_text(encoding="utf-8")) == {
        "openai": oauth,
        "opencode-go": {"type": "api", "key": _CLI_KEY},
    }


def test_a_corrupt_store_is_left_byte_for_byte_untouched(tmp_path: Path) -> None:
    home = tmp_path / "home"
    auth = _auth_path(home)
    auth.parent.mkdir(parents=True)
    auth.write_bytes(b"{ not json at all")
    sayed: list[str] = []
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, _key_line()),
        sayed.append,
        run=_Run(),
        which=_no_binary,
    )
    assert auth.read_bytes() == b"{ not json at all"
    assert any("not valid JSON" in line for line in sayed), sayed


def test_a_non_object_store_is_left_untouched(tmp_path: Path) -> None:
    home = tmp_path / "home"
    auth = _auth_path(home)
    auth.parent.mkdir(parents=True)
    auth.write_text("[1, 2]", encoding="utf-8")
    sayed: list[str] = []
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, _key_line()),
        sayed.append,
        run=_Run(),
        which=_no_binary,
    )
    assert auth.read_text(encoding="utf-8") == "[1, 2]"
    assert any("not a JSON object" in line for line in sayed), sayed


# -- the wiring in run_web_installer -----------------------------------------------


def test_run_web_installer_provisions_right_after_the_prefill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    captured: dict[str, object] = {}

    def fake_prefill(
        _plan: InstallPlan,
        _env: Mapping[str, str],
        _say: Callable[[str], None],
        *,
        fetch: object,
    ) -> None:
        del fetch
        seen.append("prefill")

    def fake_provision(
        env: Mapping[str, str],
        env_file: Path | None,
        _say: Callable[[str], None],
        *,
        run: object,
    ) -> None:
        del run
        seen.append("provision")
        captured["env"] = dict(env)
        captured["env_file"] = env_file

    monkeypatch.setattr(service, "_prefill_email_from_github", fake_prefill)
    monkeypatch.setattr(service, "_provision_codespace_opencode", fake_provision)
    code = service.run_web_installer(
        env_file=tmp_path / ".install.env",
        port=0,
        environment=_codespace(tmp_path / "home"),
        say=lambda _line: None,
        wait=lambda _seconds: None,
    )
    assert code == 0
    assert seen == ["prefill", "provision"]  # the sibling step, same position doctrine
    assert captured["env"] == _codespace(tmp_path / "home")
    assert captured["env_file"] == tmp_path / ".install.env"


def test_run_web_installer_threads_the_run_seam_to_the_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # end-to-end through the verb: with the PATH lookup faked empty, the real
    # provisioning runs and every subprocess lands in the seam — no network
    recorder = _Run()
    monkeypatch.setattr("shutil.which", lambda name: None)
    home = tmp_path / "home"
    code = service.run_web_installer(
        env_file=_env_file(tmp_path, _key_line()),
        port=0,
        environment=_codespace(home),
        say=lambda _line: None,
        wait=lambda _seconds: None,
        opencode_run=recorder,
    )
    assert code == 0
    assert recorder.calls[0][0][0] == "bash"  # the installer, through the seam
    assert json.loads(_auth_path(home).read_text(encoding="utf-8"))["opencode-go"]["key"] == (
        _CLI_KEY
    )


def test_the_wiring_line_follows_the_prefill_line() -> None:
    # grep-style pin: the call sits in run_web_installer, after the prefill
    source = Path(service.__file__).read_text(encoding="utf-8")
    body = source[source.index("def run_web_installer") :]
    assert body.index("_prefill_email_from_github(") < body.index("_provision_codespace_opencode(")


# -- dedicated keys only (operator correction, 12-18) ------------------------------


def test_the_shared_litellm_key_is_never_seeded_and_says_so(tmp_path: Path) -> None:
    home = tmp_path / "home"
    sayed: list[str] = []
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, "LITELLM_OPENCODE_GO_API_KEY=oc_sk_shared\n"),
        sayed.append,
        run=_Run(),
        which=_no_binary,
    )
    assert not _auth_path(home).exists()
    assert any("deliberately NOT seeded" in line for line in sayed), sayed


def test_openrouter_seeds_alone_and_together(tmp_path: Path) -> None:
    # OpenRouter rides with Go or alone — independent doors (operator 12-18)
    home_a = tmp_path / "home-a"
    _provision_codespace_opencode(
        _codespace(home_a),
        _env_file(tmp_path, f"OPENROUTER_CLI_API_KEY={_OR_KEY}\n" + _key_line()),
        lambda _line: None,
        run=_Run(),
        which=_no_binary,
    )
    assert json.loads(_auth_path(home_a).read_text(encoding="utf-8")) == {
        "opencode-go": {"type": "api", "key": _CLI_KEY},
        "openrouter": {"type": "api", "key": _OR_KEY},
    }
    home_b = tmp_path / "home-b"
    _provision_codespace_opencode(
        _codespace(home_b),
        _env_file(tmp_path, f"OPENROUTER_CLI_API_KEY={_OR_KEY}\n"),
        lambda _line: None,
        run=_Run(),
        which=_no_binary,
    )
    assert json.loads(_auth_path(home_b).read_text(encoding="utf-8")) == {
        "openrouter": {"type": "api", "key": _OR_KEY}
    }


def test_clobber_rules_are_per_provider(tmp_path: Path) -> None:
    # an operator-owned opencode-go entry blocks ONLY that provider; the
    # OpenRouter key still lands in the same atomic write
    home = tmp_path / "home"
    auth = _auth_path(home)
    auth.parent.mkdir(parents=True)
    auth.write_text(json.dumps({"opencode-go": {"type": "api", "key": "mine"}}), encoding="utf-8")
    sayed: list[str] = []
    _provision_codespace_opencode(
        _codespace(home),
        _env_file(tmp_path, f"{_key_line()}\nOPENROUTER_CLI_API_KEY={_OR_KEY}\n"),
        sayed.append,
        run=_Run(),
        which=_no_binary,
    )
    assert json.loads(auth.read_text(encoding="utf-8")) == {
        "opencode-go": {"type": "api", "key": "mine"},
        "openrouter": {"type": "api", "key": _OR_KEY},
    }
    assert any("wins" in line for line in sayed), sayed
