"""The claim hub: loopback origin server, one path per provider (ADR 0038).

cf-pin publishes exactly one origin per tunnel, so "reuse the tunnel, different
link per provider" is a routing decision made HERE, not at Cloudflare: the hub
binds 127.0.0.1:0, registers a ``ProviderFlow`` per slug, and the single
published URL grows one child path per provider. The email+PIN gate at the
edge is the access control; past the gate the visitor sees the forms below,
nothing else (there is no directory and no way to list what is not registered).

Stdlib only (http.server + urllib form parsing — deliberately not ``cgi``,
removed in newer Pythons). Every dynamic string is HTML-escaped; submitted
secret fields are never echoed back into any page or receipt line.
"""

from __future__ import annotations

import html
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

Status = str  # "pending" | "done" | "failed"


@dataclass(frozen=True)
class FormField:
    name: str
    label: str
    kind: str = "text"  # "text" | "password" | "checkbox" | "email"
    help: str = ""
    default: str = ""

    def render(self) -> str:
        # secret fields never pre-fill: defaults belong to the terminal, not the HTML
        value = html.escape("" if self.kind == "password" else self.default, quote=True)
        if self.kind == "checkbox":
            checked = " checked" if self.default in ("1", "true", "on") else ""
            return (
                f"<label class=row><input type=checkbox name={html.escape(self.name, quote=True)}"
                f" value=on{checked}> {html.escape(self.label)}</label>"
            )
        if self.kind == "password":
            typ = "password"
        elif self.kind == "email":
            typ = "email"
        else:
            typ = "text"
        hint = f"<small>{html.escape(self.help)}</small>" if self.help else ""
        prefill = (
            f" value=\"{value}\" autocomplete=current-password"
            if self.kind == "password"
            else f" value=\"{value}\""
        )
        return (
            "<label class=row>"
            f"<span>{html.escape(self.label)}</span>"
            f"<input type={typ} name={html.escape(self.name, quote=True)}"
            f"{prefill}>"
            f"{hint}</label>"
        )


@dataclass(frozen=True)
class ClaimOutcome:
    """What a provider handler returns after driving the headless half.

    ``env_updates`` is the write-back proposal (env key -> new value); the
    service layer applies it to the operator env file, not the request thread.
    """

    ok: bool
    receipts: tuple[str, ...] = ()
    error: str = ""
    env_updates: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderFlow:
    """One provider's browser half: fields to collect, then headless drive."""

    slug: str
    title: str
    blurb: str
    fields: tuple[FormField, ...]
    handler: Callable[[Mapping[str, str]], ClaimOutcome]


_PAGE_CSS = (
    "body{font-family:system-ui,sans-serif;max-width:38rem;margin:3rem auto;padding:0 1rem;"
    "color:#1a1a1a}h1{font-size:1.3rem}.row{display:block;margin:.6rem 0}"
    ".row span{display:block;font-size:.85rem;color:#444}input[type=text],input[type=password],"
    "input[type=email]{width:100%;padding:.45rem;box-sizing:border-box}.card{border:1px solid #ddd;"
    "border-radius:.5rem;padding:1rem 1.2rem;margin:.8rem 0}a{text-decoration:none}"
    ".badge{font-size:.75rem;border-radius:1rem;padding:.15rem .55rem;background:#eee}"
    ".done{background:#d8f5dd}.failed{background:#fde0e0}.btn{background:#1a1a1a;color:#fff;"
    "border:0;border-radius:.4rem;padding:.5rem 1.1rem;cursor:pointer}"
    "small{display:block;color:#666}ol{padding-left:1.2rem}"
)


def _page(title: str, body: str) -> bytes:
    return (
        "<!doctype html><meta charset=utf-8>"
        f"<title>{html.escape(title)}</title><style>{_PAGE_CSS}</style>"
        f"<h1>{html.escape(title)}</h1>{body}".encode()
    )


def _index_page(flows: tuple[ProviderFlow, ...], statuses: Mapping[str, str]) -> bytes:
    cards: list[str] = []
    for flow in flows:
        status = statuses.get(flow.slug, "pending")
        cls = {"done": "done", "failed": "failed"}.get(status, "")
        cards.append(
            "<div class=card><a href=\"./{slug}/\"><b>{title}</b></a>"
            " <span class=\"badge {cls}\">{status}</span>"
            "<p>{blurb}</p></div>".format(
                slug=html.escape(flow.slug, quote=True),
                title=html.escape(flow.title),
                blurb=html.escape(flow.blurb),
                status=status,
                cls=cls,
            )
        )
    return _page(
        "dokploy-wizard claim gateway",
        "<p>Sign-in lanes available over this PIN-gated tunnel:</p>"
        + "".join(cards)
        + "<p><small>The wizard is listening on the other end; each lane finishes"
        " headlessly once you submit.</small></p>",
    )


def _form_page(flow: ProviderFlow, error: str = "") -> bytes:
    banner = f"<p class=card>⚠️ {html.escape(error)}</p>" if error else ""
    rows = "".join(f.render() for f in flow.fields)
    return _page(
        flow.title,
        f"<p>{html.escape(flow.blurb)}</p>{banner}"
        f"<form method=post action=./>{rows}"
        "<p><button class=btn type=submit>Continue</button></p></form>"
        "<p><small>Over TLS to the Cloudflare edge and an encrypted tunnel to the"
        " wizard; the PIN gate already proved who you are.</small></p>",
    )


def _done_page(flow: ProviderFlow, outcome: ClaimOutcome) -> bytes:
    lines = "".join(f"<li>{html.escape(line)}</li>" for line in outcome.receipts)
    return _page(
        flow.title,
        f"<p>✅ Received — the wizard has the rest. Close this tab.</p><ul>{lines}</ul>",
    )


class ClaimHub:
    """Threaded loopback server holding the per-slug claim state.

    ``on_outcome`` (optional) fires once per slug when the first submission is
    recorded — the web installer uses it to apply env write-backs synchronously
    instead of owning the claim-gateway service's wait loop.
    """

    def __init__(
        self,
        flows: tuple[ProviderFlow, ...],
        *,
        on_outcome: Callable[[str, ClaimOutcome], None] | None = None,
    ) -> None:
        if not flows:
            raise ValueError("claim hub needs at least one provider flow")
        self.flows = {flow.slug: flow for flow in flows}
        self._on_outcome = on_outcome
        self._events = {slug: threading.Event() for slug in self.flows}
        self._lock = threading.Lock()
        self._statuses: dict[str, str] = {slug: "pending" for slug in self.flows}
        self._outcomes: dict[str, ClaimOutcome] = {}
        self._errors: dict[str, str] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> int:
        hub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802
                hub._route(self, body=None)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
                hub._route(self, body=raw)

            def log_message(self, fmt: str, *args: object) -> None:
                pass  # the hub's stdout noise belongs to the lane, not the server

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        port = int(self._server.server_address[1])
        return port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # -- urls ------------------------------------------------------------------

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("claim hub not started")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def url_for(self, slug: str) -> str:
        """The one provider's form URL on this hub (loopback mounts, ADR 0039)."""
        return f"{self.base_url}/{slug}/"

    # -- state -------------------------------------------------------------

    def statuses(self) -> dict[str, str]:
        with self._lock:
            return dict(self._statuses)

    def outcome(self, slug: str) -> ClaimOutcome | None:
        with self._lock:
            return self._outcomes.get(slug)

    def wait(self, slug: str, timeout: float) -> bool:
        return self._events[slug].wait(timeout)

    def _record(self, slug: str, outcome: ClaimOutcome) -> None:
        first = False
        with self._lock:
            if slug not in self._outcomes:
                first = True
                self._outcomes[slug] = outcome
                self._statuses[slug] = "done" if outcome.ok else "failed"
                self._errors[slug] = outcome.error
            # first submission wins; a refresh-POST must not re-mint
        if first:
            self._events[slug].set()  # the claim-gateway service's wait lane
            if self._on_outcome is not None:
                self._on_outcome(slug, outcome)

    # -- routing -----------------------------------------------------------

    def handle(self, command: str, path: str, body: str | None) -> tuple[int, bytes]:
        """Pure request lane: (method, path, form body) -> (status, html).

        The standalone hub and the web installer's mount (ADR 0039: claim
        overlays under ``/gateway/`` on the installer origin) both drive this
        one router, so a lane cannot exist on one mount and not the other.
        """
        path = path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return 200, _index_page(tuple(self.flows.values()), self.statuses())
        slug, _, rest = path.lstrip("/").partition("/")
        if rest and rest != "":
            return 404, _page("Not found", "<p>No such lane.</p>")
        flow = self.flows.get(slug)
        if flow is None:
            return 404, _page("Not found", "<p>No such lane.</p>")
        if command == "POST":
            with self._lock:
                if self._statuses[slug] == "done":
                    existing = self._outcomes[slug]
                    return 200, _done_page(flow, existing)  # refresh never re-mints
            values = {k: v[0] for k, v in parse_qs(body or "", keep_blank_values=True).items()}
            try:
                outcome = flow.handler(values)
            except Exception as exc:  # noqa: BLE001 - the request thread must answer
                outcome = ClaimOutcome(ok=False, error=f"{type(exc).__name__}: {exc}")
            self._record(slug, outcome)
            if outcome.ok:
                return 200, _done_page(flow, outcome)
            return 200, _form_page(flow, outcome.error or "refused")
        with self._lock:
            status = self._statuses[slug]
            error = self._errors.get(slug, "")
            done = self._outcomes.get(slug)
        if status == "done" and done is not None:
            return 200, _done_page(flow, done)
        if status == "failed":
            return 200, _form_page(flow, error or "the last attempt was refused")
        return 200, _form_page(flow)

    def _route(self, request: BaseHTTPRequestHandler, body: str | None) -> None:
        code, payload = self.handle(request.command, request.path, body)
        self._send(request, code, payload)

    @staticmethod
    def _send(request: BaseHTTPRequestHandler, code: int, payload: bytes) -> None:
        request.send_response(code)
        request.send_header("Content-Type", "text/html; charset=utf-8")
        request.send_header("Content-Length", str(len(payload)))
        request.send_header("Cache-Control", "no-store")
        request.end_headers()
        request.wfile.write(payload)
