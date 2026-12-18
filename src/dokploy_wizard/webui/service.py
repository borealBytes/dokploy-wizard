"""The ``web`` verb: serve the installer, optionally through cf-pin (ADR 0039).

Local mode answers on loopback. ``--publish`` reuses the whole ADR 0038
gateway machinery — the checksum-pinned vendored ``cf-pin up`` process, the
one-time-PIN gate, the quick-tunnel caveats — pointed at the installer page
instead of the claim hub, so the same operator story works from any browser:
open the link, pass the PIN from the allowlisted mailbox, install.

ADR 0040 adds the Codespaces lane: ``--bind 0.0.0.0`` plus the preview-Host
allowlist derived from ``CODESPACE_NAME`` make the port-forwarded private
preview URL (``https://{codespace}-{port}.app.github.dev``) a first-class
entry — GitHub login is the gate there, so no PIN and no tunnel. When the
codespace's own ``GITHUB_TOKEN`` can name an email, the PIN/alert recipient
prefills from it (best effort: a repo-scoped token says nothing, quietly).
And when the boot runs inside the codespace, it self-provisions OpenCode
(ADR 0040 addendum, 2026-12-18): the pinned CLI when no binary answers, and
the DEDICATED CLI keys (never the shared LiteLLM pair) merged into
opencode's own auth store — best effort again, lines in the boot log
instead of failures.

The page mutates only the in-process plan; the env file lands on Save, and
verbs run here, on the operator's machine, exactly where ``dokploy-wizard tui``
would have run them.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from dokploy_wizard.claim_gateway.cfpin import (
    CfPinError,
    PublishedTunnel,
    probe_gate,
    publish,
)
from dokploy_wizard.claim_gateway.providers import (
    ENV_OPENCODE_CLI_KEY,
    ENV_OPENCODE_KEY,
    ENV_OPENROUTER_CLI_KEY,
    ENV_OPENROUTER_KEY,
)
from dokploy_wizard.claim_gateway.service import resolve_emails
from dokploy_wizard.claim_gateway.vendored import tooling_notes, verify_vendor_manifest
from dokploy_wizard.state.env import parse_env_file
from dokploy_wizard.state.models import StateValidationError
from dokploy_wizard.tui.plan import InstallPlan
from dokploy_wizard.webui.server import WebInstallerServer


class WebInstallerError(RuntimeError):
    """A named refusal before the page is up."""


def build_plan(env_file: Path | None) -> InstallPlan:
    """Hydrate from the operator's env file when one exists; start fresh otherwise."""
    if env_file is None:
        return InstallPlan()
    if env_file.exists():
        return InstallPlan.from_env_file(env_file)
    return InstallPlan(env_path=env_file)


def preflight_problems(env_file: Path | None, emails: Sequence[str]) -> tuple[str, ...]:
    """Everything ``--check`` reports, no socket, no process."""
    problems = list(verify_vendor_manifest())
    values = dict(parse_env_file(env_file).values) if env_file and env_file.exists() else {}
    if not resolve_emails(emails, values):
        problems.append(
            "no gate addresses: pass --email or set CLAIM_GATEWAY_EMAIL "
            "(WIZARD_ALERT_EMAIL works too) — only --publish needs them"
        )
    return tuple(problems)


def _flush_print(text: str) -> None:
    print(text, flush=True)  # the link banner must reach the terminal before the wait


def github_account_emails(token: str) -> list[Mapping[str, object]]:
    """``GET /user/emails`` — the prefill source (raises on any refusal).

    A codespace's default GITHUB_TOKEN is repo-scoped and 403s here; the
    caller treats that as "no suggestion", never as an error worth a trace.
    """
    request = urllib.request.Request(  # noqa: S310 - fixed https host
        "https://api.github.com/user/emails",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "dokploy-wizard",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        payload = json.load(response)
    if not isinstance(payload, list):
        raise ValueError("unexpected /user/emails shape")
    return [item for item in payload if isinstance(item, dict)]


def _prefill_email_from_github(
    plan: InstallPlan,
    env: Mapping[str, str],
    say: Callable[[str], None],
    *,
    fetch: Callable[[str], list[Mapping[str, object]]] = github_account_emails,
) -> None:
    """Suggest the PIN/alert mailbox when the codespace can name it (ADR 0040)."""
    token = env.get("GITHUB_TOKEN", "")
    if not (env.get("CODESPACE_NAME") and token):
        return
    if plan.extra.get("CLAIM_GATEWAY_EMAIL") or plan.extra.get("WIZARD_ALERT_EMAIL"):
        return  # a configured mailbox beats a suggestion
    try:
        rows = fetch(token)
    except Exception:  # noqa: BLE001 - a missing suggestion is never fatal
        say("note: GitHub gave this codespace no email to prefill (token scope) — "
            "type the PIN recipient if you publish")
        return
    verified = [row for row in rows if row.get("verified")]
    pick = next((row for row in verified if row.get("primary")), verified[0] if verified else None)
    email = str(pick.get("email", "")) if pick else ""
    if not email:
        return
    plan.extra.setdefault("CLAIM_GATEWAY_EMAIL", email)
    plan.extra.setdefault("WIZARD_ALERT_EMAIL", email)
    say(f"prefilled the PIN/alert mailbox from GitHub: {email}")


# -- ADR 0040 addendum (2026-12-18): the codespace self-provisions OpenCode ------
#
# The Coder workspace template ships the same pinned OpenCode
# (templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf,
# `local.opencode_version`); this constant and the installer shape below move
# in lockstep with it — bump both ends deliberately. The template's f17b
# lesson applies verbatim here: the VERSION/OPENCODE_INSTALL_DIR assignments
# MUST ride the bash end of the pipe or the pin silently no-ops. A test
# asserts the two pins stay equal.

OPENCODE_VERSION = "2.2.5"

# hard ceiling on the installer subprocess (the v2 payload is a few tens of
# MB; past this the boot declares failure and moves on)
_OPENCODE_INSTALLER_TIMEOUT = 180
_OPENCODE_LINK_TIMEOUT = 30
# the provider ids verified against a real auth store (2026-12-18):
# {"opencode-go": {"type": "api", "key": "…"}} — the naive "opencode" id is
# the legacy spelling (our own _canonical_ai_default_provider already
# aliases it); presence under either id counts as "the operator chose one".
_OPENCODE_AUTH_PROVIDER = "opencode-go"
_OPENCODE_AUTH_LEGACY = "opencode"
# what to seed, in order: provider id, optional legacy alias, then the env
# names tried. DEDICATED keys only (operator correction, 12-18: "a separate
# key for both — not the one we pushed to LiteLLM"): the claim lanes store
# OPENCODE_GO_CLI_API_KEY (pasted — OpenCode mints no personal key by API)
# and OPENROUTER_CLI_API_KEY (minted through the same create endpoint).
# OpenRouter rides whenever its key exists at all — with Go or alone.
_OPENCODE_SEEDS: tuple[tuple[str, str | None, tuple[str, ...]], ...] = (
    (_OPENCODE_AUTH_PROVIDER, _OPENCODE_AUTH_LEGACY, (ENV_OPENCODE_CLI_KEY,)),
    ("openrouter", None, (ENV_OPENROUTER_CLI_KEY,)),
)
# shared keys named ONLY to say "you have the stack key but no CLI key" —
# never seeded, so the isolation the operator asked for cannot rot silently
_OPENCODE_SHARED_HINTS = (ENV_OPENCODE_KEY, ENV_OPENROUTER_KEY)

# test seam: (argv, timeout) -> process result; production streams (never
# captures) output so the installer's progress rides the boot log
RunCommand = Callable[[Sequence[str], int], "subprocess.CompletedProcess[str]"]


def _run_argv(argv: Sequence[str], timeout: int) -> subprocess.CompletedProcess[str]:
    """Default subprocess seam: no capture, no raise-on-nonzero, hard timeout."""
    return subprocess.run(list(argv), check=False, text=True, timeout=timeout)  # noqa: S603


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _opencode_auth_path(home: Path, env: Mapping[str, str]) -> Path:
    """Where opencode keeps its credential store: ``$XDG_DATA_HOME/opencode/
    auth.json``, defaulting to ``~/.local/share/opencode/auth.json``
    (location and 0600 mode verified against a real store, 2026-12-18)."""
    data_home = env.get("XDG_DATA_HOME", "").strip()
    base = Path(data_home) if data_home else home / ".local" / "share"
    return base / "opencode" / "auth.json"


def _env_file_values(env_file: Path | None) -> Mapping[str, str]:
    """Env-file answers, read like ``build_plan``: tolerant — a missing or
    unparseable file simply means "no answer". The file is the authority
    because the claim lanes write the file, not the process env."""
    if env_file is None or not env_file.exists():
        return {}
    try:
        return parse_env_file(env_file).values
    except (StateValidationError, OSError):
        return {}


def _lookup_key(names: Sequence[str], *sources: Mapping[str, str]) -> str:
    """First non-blank answer for any of ``names``, source by source."""
    for source in sources:
        for name in names:
            key = source.get(name, "").strip()
            if key:
                return key
    return ""


def _atomic_write_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _seed_opencode_auth(
    home: Path,
    env: Mapping[str, str],
    env_file: Path | None,
    say: Callable[[str], None],
) -> None:
    """Merge the wizard-captured DEDICATED CLI keys into opencode's own auth
    store, the exact shape ``opencode auth login`` writes. Never clobbers an
    entry the operator already made, never touches a store it cannot parse,
    and never seeds the shared LiteLLM keys (operator rule, 12-18 — the CLI
    and the proxy revoke independently)."""
    values = _env_file_values(env_file)
    seeds: list[tuple[str, str]] = []
    for provider, alias, names in _OPENCODE_SEEDS:
        key = _lookup_key(names, values, env)
        if key:
            seeds.append((provider, key))
            continue
        shared = _lookup_key(_OPENCODE_SHARED_HINTS, values, env)
        if shared:
            # dedicated key absent but the stack has one: say exactly that,
            # so the isolation rule cannot rot into a silent no-op
            say(
                f"opencode: no dedicated CLI key for {provider} — the shared "
                f"stack key is deliberately NOT seeded (claim form: the "
                f"\"separate key for the opencode CLI\" field)"
            )
        # no key anywhere for this provider: quiet skip
    if not seeds:
        return
    path = _opencode_auth_path(home, env)
    store: dict[str, object] = {}
    if path.exists():
        try:
            loaded: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            say(f"opencode: {path} is not valid JSON — leaving the operator's store untouched")
            return
        if not isinstance(loaded, dict):
            say(f"opencode: {path} is not a JSON object — leaving it untouched")
            return
        store = loaded
    wrote: list[str] = []
    for provider, key in seeds:
        alias = next((a for p, a, _ in _OPENCODE_SEEDS if p == provider), None)
        held = next((name for name in (provider, alias) if name and name in store), None)
        if held is not None:
            say(f"opencode: the auth store already carries a {held!r} entry — it wins (no rewrite)")
            continue
        store[provider] = {"type": "api", "key": key}
        wrote.append(provider)
    if not wrote:
        return
    try:
        _atomic_write_json(path, store)
    except OSError as error:
        say(
            f"opencode: could not write {path} ({error.strerror or error}) "
            "— no saved keys this boot"
        )
        return
    say(f"opencode: saved CLI keys to {path} (providers: {', '.join(wrote)})")


def _install_codespace_opencode(
    home: Path,
    say: Callable[[str], None],
    *,
    run: RunCommand,
) -> None:
    install_dir = home / ".opencode" / "bin"
    # the assignments ride the BASH end of the pipe — on the curl end they
    # configure curl and the pin no-ops (template f17b, measured there);
    # ~/.opencode/bin is the installer's own default, named for determinism
    pipeline = (
        "curl -fsSL https://opencode.ai/v2/install"
        f" | OPENCODE_INSTALL_DIR={install_dir} VERSION={OPENCODE_VERSION} bash"
    )
    try:
        result = run(["bash", "-c", pipeline], _OPENCODE_INSTALLER_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        say(f"opencode: the installer could not run ({error}) — continuing without the CLI")
        return
    if result.returncode != 0:
        say(
            f"opencode: the installer exited {result.returncode} — continuing without the "
            "CLI (the auth-store step still runs)"
        )
        return
    say(f"opencode: installed the CLI (pin {OPENCODE_VERSION}) into {install_dir}")
    binary = install_dir / "opencode"
    if not _is_executable(binary):
        say(f"opencode: the installer exited clean but no binary answered at {binary}")
        return
    # the codespace terminal has ~/.local/bin on PATH; bridge it with a plain
    # ln (the lifecycle user owns both ends — no sudo anywhere in this lane)
    link_dir = home / ".local" / "bin"
    with contextlib.suppress(OSError):
        link_dir.mkdir(parents=True, exist_ok=True)
    try:
        linked = (
            run(["ln", "-sf", str(binary), str(link_dir / "opencode")], _OPENCODE_LINK_TIMEOUT)
            .returncode == 0
        )
    except (OSError, subprocess.SubprocessError):
        linked = False
    if linked:
        say(f"opencode: linked into {link_dir} (on the codespace terminal PATH)")
    else:
        say(f"opencode: could not link into {link_dir} — call {binary} directly")


def _provision_codespace_opencode(
    env: Mapping[str, str],
    env_file: Path | None,
    say: Callable[[str], None],
    *,
    run: RunCommand | None = None,
    which: Callable[[str], str | None] | None = None,
) -> None:
    """Self-provision OpenCode when the web verb boots inside a codespace
    (ADR 0040 addendum, 2026-12-18): install the pinned CLI when no binary
    answers, then seed the wizard-captured Zen key into opencode's own auth
    store. Idempotent and never fatal — every failure prints a line and the
    installer page boots regardless. The seams resolve at CALL time (not as
    default args bound at def time), so test monkeypatches reach them."""
    runner = _run_argv if run is None else run
    lookup = shutil.which if which is None else which
    home_name = env.get("HOME", "") if env.get("CODESPACE_NAME") else ""
    if not home_name:
        return  # the single guard: not a codespace (a mapping without HOME cannot name one)
    home = Path(home_name)
    pinned = (home / ".opencode" / "bin" / "opencode", home / ".local" / "bin" / "opencode")
    if lookup("opencode") is not None or any(_is_executable(candidate) for candidate in pinned):
        say("opencode: a CLI already answers — skipping the install step")
    else:
        _install_codespace_opencode(home, say, run=runner)
    _seed_opencode_auth(home, env, env_file, say)


def run_web_installer(
    *,
    env_file: Path | None,
    port: int = 0,
    publish_link: bool = False,
    emails: Sequence[str] = (),
    tunnel_host: str | None = None,
    bind: str = "127.0.0.1",
    allow_hosts: Sequence[str] = (),
    environment: Mapping[str, str] | None = None,  # test seam for CODESPACE_* env
    github_fetch: Callable[[str], list[Mapping[str, object]]] = github_account_emails,
    opencode_run: RunCommand = _run_argv,  # test seam for the codespace OpenCode subprocesses
    publish_fn: Callable[..., PublishedTunnel] = publish,
    probe_fn: Callable[[str], bool | None] = probe_gate,
    say: Callable[[str], None] = _flush_print,
    wait: Callable[[float], None] | None = None,  # test seam for the keep-alive wait
    on_ready: Callable[[WebInstallerServer], None] | None = None,  # test seam
) -> int:
    env = os.environ if environment is None else environment
    plan = build_plan(env_file)
    _prefill_email_from_github(plan, env, say, fetch=github_fetch)
    codespace_name = env.get("CODESPACE_NAME", "")
    server = WebInstallerServer(
        plan,
        host=bind,
        port=port,
        allow_hosts=allow_hosts,
        codespace_name=codespace_name,
    )
    resolved_emails: tuple[str, ...] = ()
    if publish_link:
        problems = list(verify_vendor_manifest())
        if problems:
            raise WebInstallerError("; ".join(problems))
        values = dict(parse_env_file(env_file).values) if env_file and env_file.exists() else {}
        for key in ("CLAIM_GATEWAY_EMAIL", "WIZARD_ALERT_EMAIL"):
            # a codespace GitHub prefill counts as an answer for the gate
            if not values.get(key) and plan.extra.get(key):
                values[key] = plan.extra[key]
        resolved_emails = resolve_emails(emails, values)
        if not resolved_emails:
            raise WebInstallerError(
                "no gate addresses: pass --email or set CLAIM_GATEWAY_EMAIL "
                "(WIZARD_ALERT_EMAIL works too)"
            )
        for note in tooling_notes():
            say(f"preflight note: {note}")

    port = server.start()
    # AFTER the bind: the page must answer even while a cold-boot OpenCode
    # install chews its 180 s budget (a codespace that 502s for three minutes
    # looks broken; booting fast and saying "install failed" looks honest)
    _provision_codespace_opencode(env, env_file, say, run=opencode_run)
    tunnel: PublishedTunnel | None = None
    stop_wait = threading.Event()
    prior = signal.getsignal(signal.SIGTERM)

    def _on_term(signum: int, frame: object) -> None:
        del signum, frame
        stop_wait.set()

    try:
        signal.signal(signal.SIGTERM, _on_term)
    except ValueError:
        prior = signal.SIG_DFL  # not the main thread: leave defaults alone
    try:
        if publish_link:
            say(f"publishing installer http://127.0.0.1:{port} through cf-pin …")
            tunnel = publish_fn(f"http://127.0.0.1:{port}", resolved_emails, host=tunnel_host)
            server.public_host = tunnel.host
            gated = probe_fn(tunnel.base_url)
            if gated is False:
                raise CfPinError(
                    "the gate did not answer at "
                    f"{tunnel.base_url} (200 straight from origin: unprotected)"
                )
            say("")
            say("=" * 64)
            say(f"  installer: {tunnel.base_url}/")
            say(f"  gate: one-time PIN to {', '.join(resolved_emails)} (single use, 10 min)")
            say("=" * 64)
            if gated is None:
                say(
                    "note: the fresh quick hostname does not resolve at the edge yet "
                    "(measured up to ~10 minutes) — the connector is up, retry shortly"
                )
            say("the link dies with this process; quick-tunnel URLs change on every republish")
            say("waiting at the install page — Ctrl-C stops the tunnel …")
        elif codespace_name:
            # the ADR 0040 lane: the private preview port IS the door — GitHub
            # login authenticates it, so no PIN, no tunnel, no #1752 bounce
            say(f"web installer on {server.url}")
            # GitHub routes codespace ports on the plain github.dev parent
            # today (measured 12-17); the legacy hosts stay for older boxes
            say(
                f"codespace preview: https://{codespace_name}-{port}.github.dev/ "
                "(your GitHub login is the gate)"
            )
            say("waiting at the install page — Ctrl-C stops the server")
        else:
            say(f"web installer on {server.url}")
            say("Ctrl-C stops the server; the env file is written on Save only")
        if on_ready is not None:
            on_ready(server)
        if wait is not None:
            wait(0.2)
        else:
            stop_wait.wait()
        return 0
    except KeyboardInterrupt:
        say("stopping …")
        return 0
    finally:
        if prior not in (None, signal.SIG_DFL):
            with contextlib.suppress(ValueError):
                signal.signal(signal.SIGTERM, prior)
        server.stop()
        if tunnel is not None:
            tunnel.stop()
