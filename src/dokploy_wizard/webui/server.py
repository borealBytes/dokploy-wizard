"""The stdlib HTTP app behind the web installer (ADR 0039).

One page, one shared ``InstallPlan``, POST → collect → dispatch, Post/Redirect/Get
so a refresh never reposts a verb (first submit wins, like the claim hub). Long
lanes — Run, status, device pairing, tailnet claim — execute on worker threads
feeding log lanes the page polls through ``GET /api/log``; no SSE, because
quick tunnels buffer responses (measured, ADR 0038). The verbs themselves run
here, on the operator's machine, through the same engine entry points the TUI's
Run screen uses (``remote.main`` / ``run_install_flow``): the web is a
front-end, never a second implementation.

Loopback-bound, single operator: every POST must carry the process token
(CSRF-shaped), and the Host header must name loopback, the published tunnel,
an ``--allow-host`` name, or this Codespace's preview pattern (the ADR 0040
DNS-rebinding guard while a quick URL sits in an inbox). The 12-17 pass adds
the bundle lane (``core/bundle.py`` — the one pyzipper carve-out to the
page-generation-stdlib rule) and lane persistence: log lines and the open
overlay survive a paused container, and a lane that died mid-run comes back
as "interrupted — rerun converges", not as amnesia.
"""

from __future__ import annotations

import contextlib
import html
import json
import re
import secrets
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from email import message_from_bytes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from dokploy_wizard.claim_gateway.gateway_writeback import apply_outcome_to_plan
from dokploy_wizard.claim_gateway.hub import ClaimHub, ClaimOutcome, mount_from_headers
from dokploy_wizard.claim_gateway.service import OVERLAY_PROVIDERS, build_flows
from dokploy_wizard.core import bundle
from dokploy_wizard.networking.cf_bootstrap import (
    CfBootstrapError,
    CfCli,
    login_for_mint,
    mint_zone_wizard_token,
)
from dokploy_wizard.tailscale import claim as tailnet_claim
from dokploy_wizard.tui.cf_pairing import DeviceFlowObserver
from dokploy_wizard.tui.plan import InstallPlan, profile_candidates
from dokploy_wizard.uninstall.confirm import (
    UninstallConfirmationError,
    collect_confirmation_lines,
)
from dokploy_wizard.verification import redact_text
from dokploy_wizard.webui import form as webui_form
from dokploy_wizard.webui.render import (
    LANE_CLAIM,
    LANE_GATEWAY,
    LANE_PAIR,
    LANE_RUN,
    LaneView,
    PageState,
    render_page,
)

# modes whose success leads into a read-only inspect-state status pass
_STATUS_MODES = frozenset({"install", "proof", "modify"})

# provider slugs the in-page claim overlays mount (ADR 0039 12-17 pass); the
# flows snapshot the plan's env at first open — Save first, then claim
GATEWAY_SLUGS: tuple[str, ...] = OVERLAY_PROVIDERS

_MAX_BODY_BYTES = 1_000_000
# a bundle upload rides the same POST lane: the pack cap is the honest limit
_MAX_IMPORT_BYTES = bundle.MAX_BUNDLE_BYTES + 64_000

# rehydrate reads at most this many tail lines per lane (the story, not the tape)
_LANE_PERSIST_CAP = 4000
_INTERRUPTED_NOTE = (
    "— interrupted: the installer process restarted (container paused?). "
    "Your answers and files survived — click Run again; reruns converge."
)

# Host suffixes a Codespace forwards private ports under (ADR 0040); the port
# in ``{codespace}-{port}.`` may differ from ours (Ports panel adds extras).
# 12-17 measured: a new codespace routes ports on the PLAIN ``github.dev``
# parent (the editor itself lives at ``{codespace}.github.dev``); the older
# ``app.github.dev`` still answers 404-for-no-listener on the same box, so
# every shape stays allowed. The per-process token gate is the real
# write-door either way; this list only picks which Hosts may knock.
_CODESPACE_DOMAINS = (
    "github.dev",
    "app.github.dev",
    "preview.app.github.dev",
    "githubpreview.dev",
    "preview.github.dev",
)


class _LaneStore:
    """Log-lane persistence under ``<state dir>/webui/lanes`` (ADR 0040).

    Lines append as they are logged (already redacted at the boundary), lane
    states ride ``lanes.json``. Any OSError disables the store quietly — a
    read-only state dir must never take the page down.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        self.broken = False

    def append(self, name: str, line: str) -> None:
        if self.broken:
            return
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with self._lock, (self.root / f"{name}.log").open("a", encoding="utf-8") as sink:
                sink.write(line + "\n")
        except OSError:
            self.broken = True

    def save_index(self, payload: Mapping[str, Any]) -> None:
        if self.broken:
            return
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.root / "lanes.json.tmp"
            tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            tmp.chmod(0o600)
            tmp.replace(self.root / "lanes.json")
        except OSError:
            self.broken = True

    def load_index(self) -> dict[str, Any]:
        try:
            loaded = json.loads((self.root / "lanes.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return loaded if isinstance(loaded, dict) else {}

    def truncate(self, name: str) -> None:
        """A lane's fresh run starts its persisted story from zero too."""
        if self.broken:
            return
        try:
            (self.root / f"{name}.log").unlink(missing_ok=True)
        except OSError:
            self.broken = True

    def read_lines(self, name: str) -> list[str]:
        try:
            text = (self.root / f"{name}.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        return text.splitlines()[-_LANE_PERSIST_CAP:]


class _Lane:
    """One worker lane's state: lines, lifecycle, exit code (lock-guarded)."""

    def __init__(
        self,
        label: str,
        on_log: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
    ) -> None:
        self.label = label
        self.state = "idle"
        self.lines: list[str] = []
        self.rc: int | None = None
        self._on_log = on_log
        self._on_reset = on_reset

    def log(self, line: str) -> None:
        for part in str(line).splitlines() or [""]:
            self.lines.append(part)
            if self._on_log is not None:
                self._on_log(part)

    def view(self, *, redact: bool = True) -> LaneView:
        lines = tuple(
            (redact_text(line) if redact else line) for line in self.lines
        )
        return LaneView(state=self.state, lines=lines, rc=self.rc, label=self.label)

    def reset(self) -> None:
        self.state = "running"
        self.lines = []
        self.rc = None
        if self._on_reset is not None:
            self._on_reset()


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

    def __init__(
        self,
        plan: InstallPlan,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        allow_hosts: Sequence[str] = (),
        codespace_name: str = "",
    ) -> None:
        self.plan = plan
        self.token = secrets.token_urlsafe(24)
        self._lock = threading.RLock()
        self._flash: tuple[str, str] | None = None
        self._store = _LaneStore(Path(plan.state_dir) / "webui" / "lanes")
        self._lanes = {
            name: _Lane(
                label, on_log=self._lane_sink(name), on_reset=self._lane_reset(name)
            )
            for name, label in (
                (LANE_RUN, "run"),
                (LANE_PAIR, "device pairing"),
                (LANE_CLAIM, "tailnet claim"),
                (LANE_GATEWAY, "claim form"),
            )
        }
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._bind_host = host
        self._bind_port = port
        self.public_host: str | None = None  # set once a tunnel names it
        self.on_origin: Callable[[int], None] | None = None  # publish hook (real port)
        # the in-page claim hub mounts lazily: the flows snapshot the env at
        # first open, and ``claim-gateway --check``-style offline starts must
        # not pay provider construction costs (ADR 0038 registrations)
        self._hub: ClaimHub | None = None
        self._overlay = ""  # gateway slug the dialog shows open (view state)
        # ADR 0040: the portable bundle buffer (filename, zip bytes, label)
        self._export: tuple[str, bytes, str] | None = None
        self._allow_hosts = frozenset(
            h.strip().lower() for h in allow_hosts if h.strip()
        )
        self._codespace_re: re.Pattern[str] | None = None
        if codespace_name.strip():
            domains = "|".join(re.escape(d) for d in _CODESPACE_DOMAINS)
            self._codespace_re = re.compile(
                rf"{re.escape(codespace_name.strip())}-\d+\.(?:{domains})"
            )

    # -- lifecycle -------------------------------------------------------------

    def _lane_sink(self, name: str) -> Callable[[str], None]:
        """Redacted append-through for one lane (secrets stay out of the file)."""

        def write(line: str) -> None:
            self._store.append(name, redact_text(line))

        return write

    def _lane_reset(self, name: str) -> Callable[[], None]:
        def clear() -> None:
            self._store.truncate(name)

        return clear

    def start(self) -> int:
        self.rehydrate_lanes()
        server = ThreadingHTTPServer((self._bind_host, self._bind_port), _make_handler(self))
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        port = server.server_address[1]
        if self.on_origin is not None:
            self.on_origin(port)
        return port

    def rehydrate_lanes(self) -> None:
        """Come back to the story, not the blank page (ADR 0040).

        A paused container kills the worker threads; the persisted tail says
        which lane was mid-run. That lane renders as done with an explicit
        interrupted marker — convergence-first rerun makes the second click
        cheap, and an honest verdict beats a silent reset.
        """
        index = self._store.load_index()
        lanes = index.get("lanes")
        if not isinstance(lanes, dict):
            return
        overlay = index.get("overlay")
        if isinstance(overlay, str) and overlay in GATEWAY_SLUGS:
            self._overlay = overlay
        with self._lock:
            for name, lane in self._lanes.items():
                meta = lanes.get(name)
                if not isinstance(meta, dict):
                    continue
                state = str(meta.get("state") or "")
                if state not in ("running", "done"):
                    continue
                lane.lines = self._store.read_lines(name)
                lane.state = "done"
                rc = meta.get("rc")
                lane.rc = rc if isinstance(rc, int) else None
                if state == "running":
                    lane.log(_INTERRUPTED_NOTE)  # the marker rides the file too
                    lane.rc = None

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
        shown = self._bind_host
        if shown in ("0.0.0.0", "::", "::0", ""):
            shown = "127.0.0.1"  # a wildcard bind still answers on loopback
        return f"http://{shown}:{self.port}/"

    def host_allowed(self, header: str) -> bool:
        """The DNS-rebinding gate: loopback, the tunnel, --allow-host names,
        and this Codespace's own preview pattern (ADR 0040)."""
        header = header.lower()
        allowed = {"127.0.0.1", "localhost", "::1", *self._allow_hosts}
        if self.public_host:
            allowed.add(self.public_host.lower())
        if header in allowed:
            return True
        return self._codespace_re is not None and self._codespace_re.fullmatch(header) is not None

    # -- request surface ---------------------------------------------------------

    def page(self) -> str:
        """Render the whole installer; consumes any pending flash (once)."""
        with self._lock:
            flash, self._flash = self._flash, None
            lanes = {name: lane.view() for name, lane in self._lanes.items()}
            profiles = [path.name for path in profile_candidates(self.plan.env_path)]
            export_url = f"/export.zip?token={self.token}" if self._export else ""
            export_note = self._export[2] if self._export else ""
            return render_page(
                self.plan,
                PageState(
                    token=self.token,
                    flash=flash,
                    lanes=lanes,
                    profiles=profiles,
                    current_profile=self.plan.env_path.name,
                    overlay=self._overlay,
                    export_url=export_url,
                    export_note=export_note,
                ),
            )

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

    def pop_flash(self) -> tuple[str, str] | None:
        """Take the pending flash without rendering it: the fetch lane gets
        the answer as JSON (ADR 0039 flash-once, codespace fix 12-18) and the
        page re-paints it client-side after the reload."""
        with self._lock:
            flash, self._flash = self._flash, None
            return flash

    def handle_post(
        self,
        form: Mapping[str, Sequence[str]],
        files: Mapping[str, tuple[str, bytes]] | None = None,
    ) -> tuple[int, str]:
        """Returns (status, message). 303 everywhere keeps refresh safe."""
        with self._lock:
            if (form.get("token") or [""]) != [self.token]:
                return 403, "stale page: reload and try again (the token changed)"
            action = webui_form.apply_form(self.plan, form)
            flash = self._dispatch(action, form, files or {})
            if flash is not None:
                self._flash = flash
            self._persist_index()
            return 303, webui_form.redirect_for(action)

    def export_payload(self) -> tuple[str, bytes] | None:
        with self._lock:
            if self._export is None:
                return None
            return self._export[0], self._export[1]

    def _persist_index(self) -> None:
        """Lane states + open overlay ride lanes.json (lock held by callers)."""
        self._store.save_index(
            {
                "overlay": self._overlay,
                "lanes": {
                    name: {"state": lane.state, "rc": lane.rc}
                    for name, lane in self._lanes.items()
                },
            }
        )

    # -- action dispatch (runs under the state lock) --------------------------------

    def _dispatch(
        self,
        action: str,
        form: Mapping[str, Sequence[str]],
        files: Mapping[str, tuple[str, bytes]],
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
        if action == "load-profile":
            return self._load_profile(form)
        if action == "new-profile":
            return self._new_profile()
        if action == "export-bundle":
            return self._export_bundle(form)
        if action == "import-bundle":
            return self._import_bundle(form, files)
        self._overlay = ""  # any plain pass closes the pop-up state
        if action.startswith("gateway-"):
            return self._open_overlay(action.removeprefix("gateway-"))
        return None  # collect / row & roster edits: the redirect re-renders

    # -- profiles lane (ADR 0039 12-17 pass) -----------------------------------------

    def _load_profile(
        self, form: Mapping[str, Sequence[str]]
    ) -> tuple[str, str] | None:
        selected = (form.get("profile") or [""])[0].strip()
        if selected in ("", "__new__"):
            # the overlay's "reload config" lane: re-read the file this page
            # already points at (a claim wrote keys into it)
            path = self.plan.env_path
        else:
            candidates = {p.name: p for p in profile_candidates(self.plan.env_path)}
            if selected not in candidates:
                return (
                    "error",
                    f"config {selected!r} is no longer a .install*.env file beside "
                    "the current one — refresh to see the list",
                )
            path = candidates[selected]
        if not path.is_file():
            return ("error", f"no config to load at {path} yet")
        try:
            loaded = InstallPlan.from_env_file(path)
        except Exception as error:  # noqa: BLE001 - report, never crash the page
            return ("error", f"could not load {path.name}: {redact_text(str(error))}")
        loaded.advanced = self.plan.advanced  # view state survives the load
        if loaded.mode in ("install", "modify"):
            # the operator rule: loading a previous config means you are
            # updating that stack, not stamping a fresh install onto it
            loaded.mode = "modify"
        self.plan.adopt(loaded)
        verb = "update" if self.plan.mode == "modify" else self.plan.mode
        return ("ok", f"loaded {path.name} — the pass is an {verb}; its saved values "
                      "are in the form")

    def _new_profile(self) -> tuple[str, str]:
        blank = InstallPlan(env_path=self.plan.env_path)
        blank.advanced = self.plan.advanced
        self.plan.adopt(blank)
        return ("ok", "started a new config — fresh defaults, install verb; nothing "
                      "on disk was touched")

    # -- portable bundle lane (ADR 0040) ------------------------------------------

    def _export_bundle(self, form: Mapping[str, Sequence[str]]) -> tuple[str, str]:
        password = (form.get("bundle_password") or [""])[0]
        # the checkbox posts only when ticked; a hand-built body (no page
        # marker) keeps the include-state default — the bundle's whole point
        page_ruled = "page_epoch" not in form
        include_state = bool(form.get("bundle_state")) or page_ruled
        try:
            blob = bundle.pack(
                self.plan.env_path, include_state=include_state, state_dir=self.plan.state_dir
            )
            if password:
                blob = bundle.encrypt(blob, password)
        except bundle.BundleError as error:
            return ("error", str(error))
        name = bundle.bundle_filename(self.plan.env_path, encrypted=bool(password))
        cipher = " · AES-256" if password else " · unencrypted — add a password?"
        note = f"{name} — {len(blob):,} bytes{cipher}"
        self._export = (name, blob, note)
        return ("ok", f"bundle ready ({note}) — use the download link in the Config section")

    def _import_bundle(
        self, form: Mapping[str, Sequence[str]], files: Mapping[str, tuple[str, bytes]]
    ) -> tuple[str, str]:
        upload = files.get("bundle_file")
        if upload is None or not upload[1]:
            return ("error", "choose the bundle .zip in the file box first")
        try:
            result = bundle.unpack(
                upload[1],
                dest_dir=self.plan.env_path.parent,
                password=(form.get("bundle_password") or [""])[0],
                state_dir=self.plan.state_dir,
            )
        except bundle.BundleError as error:
            return ("error", redact_text(str(error)))
        return (
            "ok",
            f"{result.receipt()} — pick a loaded config in the dropdown to adopt it",
        )

    # -- in-page claim gateway (ADR 0038 flows on the ADR 0039 origin) -----------------

    def _ensure_hub(self) -> ClaimHub:
        """Build the mounted hub once, from the plan's env as saved (lock held)."""
        if self._hub is None:
            env_snapshot = dict(self.plan.build_raw_env().values)
            self._hub = ClaimHub(
                tuple(build_flows(GATEWAY_SLUGS, env_snapshot)),
                on_outcome=self._on_gateway_outcome,
                on_progress=self._on_gateway_progress,
            )
        return self._hub

    def _on_gateway_progress(self, slug: str, line: str) -> None:
        """Door progress (ADR 0041): one more line on the claim lane."""
        with self._lock:
            lane = self._lanes[LANE_GATEWAY]
            lane.log(f"{slug}: {line}")
            self._persist_index()

    def gateway_http(
        self, command: str, path: str, body: str | None, *, mount: str = ""
    ) -> tuple[int, bytes]:
        """Serve ``/gateway/...`` through the same router the published hub uses."""
        with self._lock:
            hub = self._ensure_hub()
        sub = path.removeprefix("/gateway") or "/"
        return hub.handle(command, sub, body, mount=f"{mount}/gateway" if mount else "")

    def _open_overlay(self, slug: str) -> tuple[str, str] | None:
        if slug not in GATEWAY_SLUGS:
            return ("error", f"no claim lane is mounted for {slug!r}")
        with self._lock:
            self._ensure_hub()
            lane = self._lanes[LANE_GATEWAY]
            lane.reset()
            lane.log(
                f"{slug}: waiting for the pop-up form — submit it and the receipts "
                "land here (Save first if you just pasted values: the form uses "
                "the saved config)"
            )
            self._overlay = slug
        return None

    def _on_gateway_outcome(self, slug: str, outcome: ClaimOutcome) -> None:
        """Write-back for the mounted hub, fired once per slug (lock reentry ok)."""
        with self._lock:
            lane = self._lanes[LANE_GATEWAY]
            for receipt in outcome.receipts:
                lane.log(f"{slug}: {receipt}")
            if not outcome.ok:
                lane.log(f"{slug}: refused — {outcome.error}")
                lane.rc, lane.state = 1, "done"
                self._persist_index()
                self._flash = (
                    "error",
                    f"{slug} claim was refused — the log lane says why",
                )
                return
            for line in apply_outcome_to_plan(self.plan, outcome):
                lane.log(f"{slug}: {line}")
            lane.rc, lane.state = 0, "done"
            self._persist_index()
            self._flash = (
                "ok",
                f"{slug} claim landed. Close the pop-up — the fields above hold "
                "the new values (receipts in the claim-form lane)",
            )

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
            self._persist_index()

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
            self._persist_index()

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
    """Stream ``cf auth login --device`` into the lane (the TUI PairingScreen shape).

    The observer fires on its own update callback, so the consent line is
    logged exactly once with its code (the first web pass logged the link per
    stderr line and never showed the code — the 12-17 pairing fix).
    """

    def device_run(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> str:
        logged = _LoggedFlag()

        def publish(_code: str) -> None:
            # one line, complete: only once url AND code are both known
            if observer.url and observer.code and not logged.get():
                logged.set()
                lane.log(_pair_prompt_text(observer))

        observer.on_update = publish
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
                observer.feed(line)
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
        if observer.url and not logged.get():
            # build printed the link without a code line: still show what we have
            lane.log(_pair_prompt_text(observer))
        return ""

    return device_run


class _LoggedFlag:
    """Tiny nonlocal holder so the publish closure can log at most once."""

    def __init__(self) -> None:
        self._done = False

    def get(self) -> bool:
        return self._done

    def set(self) -> None:
        self._done = True


# -- request handler ---------------------------------------------------------------


def _plain_page(message: str) -> bytes:
    return (
        "<!doctype html><meta charset=utf-8><p>"
        + html.escape(message)
        + '</p><p><a href="/">back to the installer</a></p>'
    ).encode("utf-8")


def _split_multipart(
    content_type: str, raw: bytes
) -> tuple[dict[str, list[str]], dict[str, tuple[str, bytes]]]:
    """Browser-shaped form parse (ADR 0040): fetch(FormData) is ALWAYS multipart.

    The stdlib email module speaks MIME as well as it speaks headers; feeding
    it the request's Content-Type as a synthesized message is the documented
    binary-safe recipe. Text parts become form fields; parts with a real
    filename become uploads. (Until this existed the page's own fetch submits
    — multipart since 41a8fb4 — fell through parse_qs and died on the token
    gate: a 403 that no urlencoded test client could ever reproduce.)
    """
    header = b"Content-Type: " + content_type.encode("utf-8", "replace") + b"\r\n\r\n"
    message = message_from_bytes(header + raw)
    fields: dict[str, list[str]] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        name = part.get_param("name", header="content-disposition")
        if not isinstance(name, str) or not name:
            continue
        raw_payload = part.get_payload(decode=True)
        payload = raw_payload if isinstance(raw_payload, bytes) else b""
        filename = part.get_filename()
        if isinstance(filename, str) and filename:
            files[name] = (filename, payload)
        else:
            fields.setdefault(name, []).append(payload.decode("utf-8", "replace"))
    return fields, files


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
        return self._app.host_allowed(header)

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
                    "wrong Host header — this installer answers loopback, the "
                    "published tunnel, or an allowed Codespace host only"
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
        if parsed.path == "/api/keepalive":
            # gate keep-warm: any authenticated GET may slide the tunnel
            # session; harmless when there is no gate (ADR 0038 addendum)
            self._send(200, b'{"ok": true}', "application/json")
            return
        if parsed.path == "/export.zip":
            self._send_export(parse_qs(parsed.query))
            return
        if parsed.path == "/gateway" or parsed.path.startswith("/gateway/"):
            # self.path, not parsed.path: the PKCE callback's ?code=&state=
            # die with the query string, and a query-less callback is a dead
            # sign-in (12-18)
            code, body = self._app.gateway_http(
                "GET", self.path, None, mount=mount_from_headers(self.headers)
            )
            self._send(code, body)
            return
        self._send(404, _plain_page("not found"))

    def _send_export(self, query: Mapping[str, list[str]]) -> None:
        """The bundle download (ADR 0040): token-gated, attachment-shaped.

        log_message stays suppressed, so the token in the query never lands
        in any transcript. The buffer lives until the next export: a dead
        link says so instead of serving a stale zip with a fresh name.
        """
        if (query.get("token") or [""]) != [self._app.token]:
            self._send(403, _plain_page("stale page: reload and export again"))
            return
        payload = self._app.export_payload()
        if payload is None:
            self._send(404, _plain_page("no export in flight — click Download bundle again"))
            return
        name, blob = payload
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Content-Length", str(len(blob)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(blob)

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_allowed():
            self._send(
                403,
                _plain_page(
                    "wrong Host header — this installer answers loopback, the "
                    "published tunnel, or an allowed Codespace host only"
                ),
            )
            return
        length = int(self.headers.get("Content-Length") or "0")
        content_type = self.headers.get("Content-Type") or ""
        limit = (
            _MAX_IMPORT_BYTES
            if content_type.startswith("multipart/form-data")
            else _MAX_BODY_BYTES
        )
        if length > limit:
            self._send(413, _plain_page("form body too large"))
            return
        raw = self.rfile.read(length)
        if self.path.split("?", 1)[0].startswith("/gateway"):
            # the pop-up's own POST lane: same Host gate as above, hub answers
            # HTML directly (no token: it is the hub's first-submit-wins rule,
            # and no 303: the iframe must show the receipt, not the page)
            code, body = self._app.gateway_http(
                "POST",
                self.path,
                raw.decode("utf-8", "replace"),
                mount=mount_from_headers(self.headers),
            )
            self._send(code, body)
            return
        if content_type.startswith("multipart/form-data"):
            # the real page posts this shape (fetch + FormData): fields and
            # uploads, parsed binary-safe
            form, files = _split_multipart(content_type, raw)
        else:
            form = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
            files = {}
        status, location = self._app.handle_post(form, files)
        if status == 303 and (self.headers.get("X-DW-Fetch") or "") == "1":
            # the page's fetch lane: a bare 303 would let fetch swallow the
            # one-shot flash page whole. Hand the message over as JSON and
            # let the reload paint it (render.py re-stashes + re-injects).
            flash = self._app.pop_flash()
            self._send(
                200,
                json.dumps(
                    {
                        "redirect": location,
                        "flash": None
                        if flash is None
                        else {"kind": flash[0], "message": flash[1]},
                    }
                ).encode("utf-8"),
                "application/json",
            )
            return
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
