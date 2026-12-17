"""The stdlib HTTP app behind the web installer (ADR 0039).

One page, one shared ``InstallPlan``, POST → collect → dispatch, Post/Redirect/Get
so a refresh never reposts a verb (first submit wins, like the claim hub). Long
lanes — Run, status, device pairing, tailnet claim — execute on worker threads
feeding log lanes the page polls through ``GET /api/log``; no SSE, because
quick tunnels buffer responses (measured, ADR 0038). The verbs themselves run
through the same engine entry points the TUI's Run screen uses
(``remote.main`` / ``run_install_flow``): the web is a front-end, never a
second implementation.

Loopback-bound, single operator: every POST must carry the process token
(CSRF-shaped), and the Host header must name loopback or the published tunnel
(DNS-rebinding guard while a quick URL sits in an inbox).
"""

from __future__ import annotations

import contextlib
import html
import json
import secrets
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from dokploy_wizard.networking.cf_bootstrap import (
    CfBootstrapError,
    CfCli,
    login_for_mint,
    mint_zone_wizard_token,
)
from dokploy_wizard.tailscale import claim as tailnet_claim
from dokploy_wizard.tui.cf_pairing import DeviceFlowObserver
from dokploy_wizard.tui.plan import InstallPlan
from dokploy_wizard.uninstall.confirm import (
    UninstallConfirmationError,
    collect_confirmation_lines,
)
from dokploy_wizard.verification import redact_text
from dokploy_wizard.webui import form as webui_form
from dokploy_wizard.webui.render import (
    LANE_CLAIM,
    LANE_PAIR,
    LANE_RUN,
    LaneView,
    PageState,
    render_page,
)

# modes whose success leads into a read-only inspect-state status pass
_STATUS_MODES = frozenset({"install", "proof", "modify"})

_MAX_BODY_BYTES = 1_000_000


class _Lane:
    """One worker lane's state: lines, lifecycle, exit code (lock-guarded)."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.state = "idle"
        self.lines: list[str] = []
        self.rc: int | None = None

    def log(self, line: str) -> None:
        for part in str(line).splitlines() or [""]:
            self.lines.append(part)

    def view(self, *, redact: bool = True) -> LaneView:
        lines = tuple(
            (redact_text(line) if redact else line) for line in self.lines
        )
        return LaneView(state=self.state, lines=lines, rc=self.rc, label=self.label)

    def reset(self) -> None:
        self.state = "running"
        self.lines = []
        self.rc = None


class _LaneWriter:
    """File-like newline splitter feeding a lane (the TUI _RunWriter shape)."""

    def __init__(
        self, lane: _Lane, collect: list[str] | None = None, *, echo: bool = True
    ) -> None:
        self._lane = lane
        self._collect = collect
        self._echo = echo
        self._buffer = ""

    def write(self, text: str) -> int:
        if self._collect is not None:
            self._collect.append(text)
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            if line.strip() and self._echo:
                self._lane.log(line)
        return len(text)

    def flush(self) -> None:
        rest = self._buffer.strip()
        self._buffer = ""
        if rest and self._echo:
            self._lane.log(rest)

    def isatty(self) -> bool:
        return False


class WebInstallerServer:
    """Serves the installer page for one plan; owns the worker lanes."""

    def __init__(self, plan: InstallPlan, *, host: str = "127.0.0.1", port: int = 0) -> None:
        self.plan = plan
        self.token = secrets.token_urlsafe(24)
        self._lock = threading.RLock()
        self._flash: tuple[str, str] | None = None
        self._lanes = {
            LANE_RUN: _Lane("run"),
            LANE_PAIR: _Lane("device pairing"),
            LANE_CLAIM: _Lane("tailnet claim"),
        }
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._bind_host = host
        self._bind_port = port
        self.public_host: str | None = None  # set once a tunnel names it
        self.on_origin: Callable[[int], None] | None = None  # publish hook (real port)

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> int:
        server = ThreadingHTTPServer((self._bind_host, self._bind_port), _make_handler(self))
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        port = server.server_address[1]
        if self.on_origin is not None:
            self.on_origin(port)
        return port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("server not started")
        return self._server.server_address[1]

    @property
    def url(self) -> str:
        return f"http://{self._bind_host}:{self.port}/"

    # -- request surface ---------------------------------------------------------

    def page(self) -> str:
        """Render the whole installer; consumes any pending flash (once)."""
        with self._lock:
            flash, self._flash = self._flash, None
            lanes = {name: lane.view() for name, lane in self._lanes.items()}
            return render_page(self.plan, PageState(token=self.token, flash=flash, lanes=lanes))

    def log_snapshot(self, lane_name: str, since: int) -> dict[str, Any]:
        with self._lock:
            lane = self._lanes.get(lane_name)
            if lane is None:
                return {"lines": [], "cursor": 0, "state": "gone", "rc": None}
            return {
                "lines": [redact_text(line) for line in lane.lines[since:]],
                "cursor": len(lane.lines),
                "state": lane.state,
                "rc": lane.rc,
            }

    def set_flash(self, kind: str, message: str) -> None:
        with self._lock:
            self._flash = (kind, message)

    def handle_post(self, form: Mapping[str, Sequence[str]]) -> tuple[int, str]:
        """Returns (status, message). 303 everywhere keeps refresh safe."""
        with self._lock:
            if (form.get("token") or [""]) != [self.token]:
                return 403, "stale page: reload and try again (the token changed)"
            action = webui_form.apply_form(self.plan, form)
            flash = self._dispatch(action, form)
            if flash is not None:
                self._flash = flash
            return 303, "/"

    # -- action dispatch (runs under the state lock) --------------------------------

    def _dispatch(
        self, action: str, form: Mapping[str, Sequence[str]]
    ) -> tuple[str, str] | None:
        if action == "save":
            return self._save()
        if action == "run":
            return self._run(form)
        if action == "status":
            lane = self._lanes[LANE_RUN]
            if lane.state == "done" and lane.rc == 0:
                self._start_status_pass()
                return None
            return ("error", "nothing to read back yet: a finished run comes first")
        if action in ("pair", "pair-recheck"):
            return self._start_pair(recheck=action == "pair-recheck")
        if action.startswith("claim-"):
            return self._start_claim(action)
        return None  # collect / row & roster edits: the redirect re-renders

    def _validation_flash(self) -> tuple[str, str] | None:
        errors = tuple(self.plan.validate())
        if not errors:
            return None
        first = "; ".join(f"{e.screen}/{e.field}: {e.message}" for e in errors[:3])
        more = f" (+{len(errors) - 3} more)" if len(errors) > 3 else ""
        return ("error", f"{len(errors)} validation problem(s): {first}{more}")

    def _save(self) -> tuple[str, str] | None:
        problems = self._validation_flash()
        if problems is not None:
            return problems
        path = self.plan.write_env_file()
        return ("ok", f"wrote {path} (0600)")

    def _run(self, form: Mapping[str, Sequence[str]]) -> tuple[str, str] | None:
        problems = self._validation_flash()
        if problems is not None:
            return problems
        if self._lanes[LANE_RUN].state == "running":
            return ("error", "a run is already in flight — watch the log lane below")
        if self.plan.dry_run:
            artifact = self.plan.write_dry_run_env(source="web")
            return ("ok", f"dry run: wrote {artifact} (0600) — nothing executed")
        if self.plan.mode == "uninstall":
            confirmed = self._confirmation(form)
            if confirmed is not None:
                return confirmed
        env_path = self.plan.write_env_file()
        self._begin_run()
        return ("ok", f"wrote {env_path} (0600) — the run lane is live below")

    def _confirmation(self, form: Mapping[str, Sequence[str]]) -> tuple[str, str] | None:
        """The typed gate, validated by the CLI's own loader (ADR 0035)."""
        prompts = webui_form.confirmation_prompts(self.plan)
        lines = tuple(
            (form.get(f"confirm-line-{index}") or [""])[0].strip()
            for index in range(len(prompts))
        )
        if not all(lines):
            return ("error", "Every confirmation line must be typed.")
        path = self.plan.uninstall_confirm_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "\n".join(
            [
                f"# Uninstall ({self.plan.uninstall_mode}) confirmation for "
                f"{self.plan.resolved_stack_name}",
                *lines,
            ]
        ) + "\n"
        path.write_text(body, encoding="utf-8")
        path.chmod(0o600)
        try:
            collect_confirmation_lines(
                non_interactive=True,
                confirm_file=path,
                mode=self.plan.uninstall_mode,
                environment=self.plan.resolved_stack_name,
            )
        except UninstallConfirmationError as error:
            path.unlink(missing_ok=True)
            return ("error", str(error))
        self.plan.uninstall_confirm_path = path
        return None

    # -- worker lanes ---------------------------------------------------------------

    def _start_lane(
        self, name: str, fn: Callable[[_Lane], int], *, busy: str
    ) -> tuple[str, str] | None:
        lane = self._lanes[name]
        if lane.state == "running":
            return ("error", busy)
        lane.reset()
        threading.Thread(target=self._drive, args=(lane, fn), daemon=True).start()
        return None

    def _drive(self, lane: _Lane, fn: Callable[[_Lane], int]) -> None:
        try:
            rc = fn(lane)
        except Exception as error:  # noqa: BLE001 - the lane shows the failure
            lane.log(redact_text(str(error)))
            rc = 1
        with self._lock:
            lane.rc = rc
            lane.state = "done"

    def _begin_run(self) -> None:
        lane = self._lanes[LANE_RUN]
        lane.reset()
        threading.Thread(
            target=self._drive, args=(lane, self._execute_run), daemon=True
        ).start()

    def _execute_run(self, lane: _Lane) -> int:
        """Mirrors the TUI RunScreen._execute: same argv, same entry points."""
        plan = self.plan
        if plan.traffic_mode == "remote":
            lane.log(f"$ {plan.argv_preview()}")
        else:
            lane.log(
                f"$ dokploy-wizard install --env-file {plan.env_path} "
                "(local engine, in-process)"
            )
        writer = _LaneWriter(lane)
        rc = 1
        try:
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                if plan.traffic_mode == "remote":
                    from dokploy_wizard import remote

                    rc = remote.main(plan.remote_argv())
                else:
                    from dokploy_wizard.cli import run_install_flow

                    summary = run_install_flow(
                        env_file=plan.env_path,
                        state_dir=plan.state_dir,
                        dry_run=False,
                        raw_env=plan.build_raw_env(),
                        prompt_for_memory_shortfall=False,
                        enforce_live_run_contamination_check=True,
                    )
                    print(json.dumps(summary, indent=2, sort_keys=True))
                    rc = 0
        except SystemExit as exit_error:  # argparse rejections surface as codes
            code = exit_error.code
            rc = code if isinstance(code, int) else (0 if code is None else 2)
        except Exception as error:  # noqa: BLE001 - the lane shows the failure
            writer.flush()
            lane.log(redact_text(str(error)))
        finally:
            writer.flush()
        hints: tuple[str, ...] = ()
        if rc == 0 and plan.mode in ("install", "proof"):
            hints = (
                f"rerun any time: dokploy-wizard web --env-file {plan.env_path}",
                "the deploy key beside the env file owns SSH now (ADR 0030): "
                "the root password became optional",
            )
        status_rc: int | None = None
        if rc == 0 and plan.mode in _STATUS_MODES:
            status_rc = self._status_pass(lane)
        lane.log(f"exit code {rc}")
        for hint in hints:
            lane.log(hint)
        return status_rc if status_rc is not None else rc

    def _start_status_pass(self) -> None:
        lane = self._lanes[LANE_RUN]
        lane.state = "running"  # keep the page polling; lines keep appending
        threading.Thread(target=self._append_status, args=(lane,), daemon=True).start()

    def _append_status(self, lane: _Lane) -> None:
        rc = self._status_pass(lane)
        with self._lock:
            lane.rc = rc
            lane.state = "done"

    def _inspect_argv(self) -> list[str]:
        plan = self.plan
        if plan.traffic_mode == "remote":
            argv = ["inspect-state", str(plan.env_path)]
            if plan.host:
                argv += ["--host", plan.host]
            if plan.ssh_password:
                argv += ["--password", plan.ssh_password]
            return argv + ["--user", plan.ssh_user, "--remote-path", plan.remote_path]
        return [
            "inspect-state",
            "--env-file",
            str(plan.env_path),
            "--state-dir",
            str(plan.state_dir),
        ]

    def _status_pass(self, lane: _Lane) -> int:
        """The read-only inspect-state pass (the TUI's status button, same verbs)."""
        out: list[str] = []
        writer = _LaneWriter(lane, collect=out, echo=False)
        err = _LaneWriter(lane)
        lane.log("")
        lane.log("box status (inspect-state, read-only)")
        rc = 1
        try:
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(err):
                if self.plan.traffic_mode == "remote":
                    from dokploy_wizard import remote

                    rc = remote.main(self._inspect_argv())
                else:
                    from dokploy_wizard import cli

                    rc = cli.main(self._inspect_argv())
        except SystemExit as exit_error:
            code = exit_error.code
            rc = code if isinstance(code, int) else (0 if code is None else 2)
        except Exception as error:  # noqa: BLE001
            writer.flush()
            err.flush()
            lane.log(redact_text(str(error)))
            return rc
        writer.flush()
        err.flush()
        if rc == 0:
            self._render_status(lane, "".join(out))
        else:
            lane.log("no persisted state to read (a teardown answer, not a failure)")
        return rc

    def _render_status(self, lane: _Lane, raw: str) -> None:
        try:
            payload = json.loads(raw[raw.index("{") : raw.rindex("}") + 1])
        except ValueError:
            for line in raw.splitlines():
                if line.strip():
                    lane.log(line)
            return
        hostnames = payload.get("hostnames")
        packs = payload.get("enabled_packs")
        if isinstance(packs, list) and packs:
            lane.log(f"  packs: {', '.join(sorted(str(pack) for pack in packs))}")
        if isinstance(hostnames, dict):
            for name in sorted(hostnames):
                value = str(hostnames[name])
                url = value if value.startswith("http") else f"https://{value}"
                lane.log(f"  {name}: {url}")
        dokploy = payload.get("dokploy_url")
        if isinstance(dokploy, str):
            lane.log(f"  dokploy (control plane): {dokploy}")
        drift = payload.get("live_drift")
        if isinstance(drift, dict) and drift:
            changed = drift.get("changed") or drift.get("drifted") or drift
            lane.log(f"  live drift: {json.dumps(changed, sort_keys=True)[:160]}")

    # -- pairing / claim lanes ---------------------------------------------------------

    def _start_pair(self, *, recheck: bool) -> tuple[str, str] | None:
        if not recheck and not self.plan.root_domain:
            return ("error", "fill the root domain first — the token is zone-scoped")
        return self._start_lane(
            LANE_PAIR,
            lambda lane: self._execute_pair(lane, recheck=recheck),
            busy="a pairing pass is already in flight",
        )

    def _execute_pair(self, lane: _Lane, *, recheck: bool) -> int:
        """The device flow through the same seam the TUI pairing screen uses."""
        lane.log("checking the cf session…" if recheck else "starting the device flow…")
        observer = DeviceFlowObserver()
        cli = CfCli(device_run_fn=_make_device_run(lane, observer))
        if not recheck:
            login_for_mint(cli, self.plan.root_domain)
        minted = mint_zone_wizard_token(
            cli,
            stack_name=self.plan.resolved_stack_name,
            root_domain=self.plan.root_domain,
        )
        with self._lock:
            self.plan.cloudflare_token = minted.token
            self.plan.cloudflare_account_id = minted.account_id
            self.plan.cloudflare_zone_id = minted.zone_id
        lane.log(
            f"token minted (shape <{len(minted.token)} chars>), account id discovered, "
            "zone pinned — the Cloudflare section shows the new values"
        )
        return 0

    def _start_claim(self, action: str) -> tuple[str, str] | None:
        try:
            index = int(action.removeprefix("claim-"))
        except ValueError:
            return ("error", f"malformed claim action {action!r}")
        rows = self.plan.effective_tailnets()
        if not (0 <= index < len(rows)):
            return ("error", "the row changed under the button — reload and retry")
        if rows[index].mode != "join":
            return ("error", "only joined networks claim a credential (hosted rows mint their own)")
        return self._start_lane(
            LANE_CLAIM,
            lambda lane: self._execute_claim(lane, index),
            busy="a claim pass is already in flight",
        )

    def _execute_claim(self, lane: _Lane, index: int) -> int:
        """Mirrors the TUI TailscaleClaimScreen: disclosure first, receipts only."""
        plan = self.plan
        row = plan.effective_tailnets()[index]
        stack_name = plan.resolved_stack_name or "stack"
        receipt, oauth = tailnet_claim.run_claim(
            env_values=dict(plan.build_raw_env().values),
            tags=tuple(tag.strip() for tag in row.tags.split(",") if tag.strip()),
            hostname=row.hostname or f"{stack_name}-{row.net_id}",
            session_factory=_claim_session_factory(),
            on_status=lambda message: lane.log(message),
            mint_auth_key=True,
        )
        key = tailnet_claim.take_minted_key(receipt)
        with self._lock:
            rows = plan.effective_tailnets()
            target = next(
                (item for item in rows if item.net_id == row.net_id and item.mode == row.mode),
                None,
            )
            if target is not None and key:
                target.auth_key = key
            plan.set_tailnets(rows)
            if oauth is not None:
                plan.extra.update(oauth.as_env())
        lane.log(
            "claim complete: the auth key landed in its row and the OAuth pair rides "
            "the env file"
        )
        return 0


def _claim_session_factory() -> tailnet_claim.ConsoleSessionFactory:
    def factory(status: tailnet_claim.StatusFn) -> tailnet_claim.ConsoleLane:
        # deferred: the claim lane needs the optional [claim] extra, the rest
        # of the page must not import it
        from dokploy_wizard.tailscale.console_browser import make_session_factory

        return make_session_factory()(status)

    return factory


def _pair_prompt_text(observer: DeviceFlowObserver) -> str:
    text = f"consent link: {observer.url}"
    if observer.code:
        text += f" — one-time code: {observer.code}"
    text += " (approve it in any browser; keep API Tokens Write ticked — see the warning above)"
    return text


def _make_device_run(
    lane: _Lane, observer: DeviceFlowObserver
) -> Callable[[Sequence[str], Mapping[str, str], float], str]:
    """Stream ``cf auth login --device`` into the lane (the TUI PairingScreen shape)."""

    def device_run(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> str:
        proc = subprocess.Popen(  # noqa: S603
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=dict(env),
        )
        captured: list[str] = []
        assert proc.stderr is not None
        try:
            for line in proc.stderr:
                captured.append(line)
                had = bool(observer.url and observer.code)
                observer.feed(line)
                if not had and (observer.url or observer.code):
                    lane.log(_pair_prompt_text(observer))
            try:
                returncode = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise CfBootstrapError(
                    "the cf device flow timed out (the CLI self-caps at 5 minutes); "
                    "approve the consent card faster or use the paste-a-token lane."
                ) from None
        finally:
            pass
        if returncode != 0:
            tail = "".join(captured).strip()[-400:]
            raise CfBootstrapError(f"cf device login exited {returncode}: {tail}")
        return ""

    return device_run


# -- request handler ---------------------------------------------------------------


def _plain_page(message: str) -> bytes:
    return (
        "<!doctype html><meta charset=utf-8><p>"
        + html.escape(message)
        + '</p><p><a href="/">back to the installer</a></p>'
    ).encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    server_version = "dokploy-wizard-web/1"

    def __init__(self, *args: object, app: WebInstallerServer, **kwargs: object) -> None:
        self._app = app
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    # -- plumbing
    def log_message(self, fmt: str, *args: object) -> None:
        del fmt, args  # quiet: the lanes are the logs

    def _send(self, code: int, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(code)
        if body:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _host_allowed(self) -> bool:
        header = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        allowed = {"127.0.0.1", "localhost", "::1"}
        if self._app.public_host:
            allowed.add(self._app.public_host)
        return header in allowed

    # -- routes
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/favicon.ico":
            self._send(204, b"")
            return
        if not self._host_allowed():
            self._send(
                403,
                _plain_page(
                    "wrong Host header — this installer answers loopback or the "
                    "published tunnel only"
                ),
            )
            return
        if parsed.path == "/":
            self._send(200, self._app.page().encode("utf-8"))
            return
        if parsed.path == "/api/log":
            query = parse_qs(parsed.query)
            lane = (query.get("lane") or [""])[0]
            try:
                since = int((query.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            payload = self._app.log_snapshot(lane, since)
            self._send(200, json.dumps(payload).encode("utf-8"), "application/json")
            return
        self._send(404, _plain_page("not found"))

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_allowed():
            self._send(
                403,
                _plain_page(
                    "wrong Host header — this installer answers loopback or the "
                    "published tunnel only"
                ),
            )
            return
        length = int(self.headers.get("Content-Length") or "0")
        if length > _MAX_BODY_BYTES:
            self._send(413, _plain_page("form body too large"))
            return
        raw = self.rfile.read(length).decode("utf-8", "replace")
        form = parse_qs(raw, keep_blank_values=True)
        status, location = self._app.handle_post(form)
        if status == 303:
            self.send_response(303)
            self.send_header("Location", location)
            self.end_headers()
            return
        self._send(status, _plain_page(location))


def _make_handler(app: WebInstallerServer) -> type[_Handler]:
    class Handler(_Handler):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, app=app, **kwargs)

    return Handler
