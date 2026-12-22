"""The claim hub: loopback origin server, one path per provider (ADR 0038).

cf-pin publishes exactly one origin per tunnel, so "reuse the tunnel, different
link per provider" is a routing decision made HERE, not at Cloudflare: the hub
binds 127.0.0.1:0, registers a ``ProviderFlow`` per slug, and the single
published URL grows one child path per provider. The email+PIN gate at the
edge is the access control; past the gate the visitor sees the forms below,
nothing else (there is no directory and no way to list what is not registered).

Stdlib only (http.server + urllib form parsing — deliberately not ``cgi``,
removed in newer Pythons). Every dynamic string is HTML-escaped; submitted
secret fields are never echoed back into any page or receipt line. The
ADR 0041 sign-in doors that once lived here were rolled back by ADR 0043;
what remains is the paste lane, the OpenRouter OAuth hand-off, and the
walkthroughs that tell a human exactly where each value is minted.
"""

from __future__ import annotations

import base64
import hashlib
import html
import secrets
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlencode

from dokploy_wizard.claim_gateway.walkthroughs import WALKTHROUGH_DIR, WALKTHROUGHS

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
            f' value="{value}" autocomplete=current-password'
            if self.kind == "password"
            else f' value="{value}"'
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
class PkceLane:
    """OAuth PKCE sign-in config (ADR 0038 OpenRouter addendum).

    Providers exist whose ONLY zero-paste credential path is a login: the
    hub therefore drives a full PKCE round itself — the verifier and state
    live HERE (never in the URL), the browser half is the provider's own
    sign-in page, and ``exchange`` (code, verifier) -> key string runs on
    the callback, so the key lands in the env file without anyone pasting.
    """

    authorize_base: str  # provider's authorize endpoint, https-pinned
    exchange: Callable[[str, str], str]
    env_key: str  # where the minted key is written
    provider_label: str = ""  # button copy ("Sign in to <label>")
    label_field: str = "label"  # form field naming the new key
    label_param: str = "key_label"  # the provider's prefill param
    label_default: str = "dokploy-wizard"
    env_key_cli: str = ""  # second target: the dedicated opencode-CLI key
    cli_field: str = "issue_cli"  # form checkbox selecting the second target


@dataclass(frozen=True)
class ProviderFlow:
    """One provider's claim half: fields to collect, then the handler.

    A flow with ``pkce`` gains the hub's sign-in lane: POSTing the form with
    ``lane=signin`` starts the OAuth round (the provider mints the key at its
    own sign-in page), ``/{slug}/callback`` finishes it, and ``/{slug}/restart``
    reopens the lane for a second key — no secret ever passes through a
    textarea. ``lane=verify`` (or no lane field at all) keeps the plain
    paste semantics, so programmatic callers never trip an OAuth round.

    Every flow's slug may carry a walkthrough (ADR 0043): the hub renders
    ``walkthroughs.WALKTHROUGHS[slug]`` as a numbered "How to get these
    values" section under the fields, with step pictures served from the
    hub's own ``/assets/`` lane (so the same relative paths work on the
    published tunnel and the installer mount).
    """

    slug: str
    title: str
    blurb: str
    fields: tuple[FormField, ...]
    handler: Callable[[Mapping[str, str]], ClaimOutcome]
    pkce: PkceLane | None = None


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
    "fieldset.wt{border:1px solid #ddd;border-radius:.5rem;margin:.8rem 0;padding:.6rem 1rem}"
    "fieldset.wt legend{font-size:.85rem;color:#444;padding:0 .35rem}"
    "fieldset.wt img{display:block;max-width:100%;border:1px solid #ddd;"
    "border-radius:.4rem;margin:.4rem 0}"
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
            '<div class=card><a href="./{slug}/"><b>{title}</b></a>'
            ' <span class="badge {cls}">{status}</span>'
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
        "<p>Claim lanes available over this PIN-gated tunnel:</p>"
        + "".join(cards)
        + "<p><small>The wizard is listening on the other end; every key is proven"
        " at the provider's own API before a single config line is written.</small></p>",
    )


def _walkthrough_html(flow: ProviderFlow) -> str:
    """The ADR 0043 guidance section: numbered steps, the provider URL as a
    real anchor, and the (optional) redacted picture served from /assets/.
    Relative asset paths keep working on the published tunnel and on the
    installer's /gateway/ mount alike, because the form's own URL is the
    directory that resolves them."""
    w = WALKTHROUGHS.get(flow.slug)
    if w is None:
        return ""
    items: list[str] = []
    for step in w.steps:
        text = html.escape(step.text)
        if step.url:
            label = html.escape(step.link_label or step.url)
            link = (
                f'<a href="{html.escape(step.url, quote=True)}"'
                f" target=_blank rel=noopener>{label}</a>"
            )
            text = text.replace("LINK", f" {link} ", 1) if "LINK" in step.text else f"{text} {link}"
        img = ""
        if step.image:
            src = html.escape(f"assets/{flow.slug}/{step.image}", quote=True)
            img = f'<img src="{src}" alt="" loading="lazy">'
        items.append(f"<li>{text}{img}</li>")
    return (
        f"<fieldset class=wt><legend>{html.escape(w.title)}</legend>"
        f"<p>{html.escape(w.intro)}</p><ol>" + "".join(items) + "</ol></fieldset>"
    )


def _form_page(flow: ProviderFlow, error: str = "") -> bytes:
    banner = f"<p class=card>⚠️ {html.escape(error)}</p>" if error else ""
    rows = "".join(f.render() for f in flow.fields)
    # one explicit door per capability the flow declares; a lone Continue
    # remains for flows without an OAuth lane (programmatic lanes included).
    # Attribute values stay unquoted — they are the two fixed lane words,
    # never data.
    if flow.pkce is not None:
        name = html.escape(flow.pkce.provider_label or flow.title)
        submit = (
            "<p>"
            f"<button class=btn type=submit name=lane value=signin>Sign in to {name}</button> "
            "<button class=btn type=submit name=lane value=verify>Verify a pasted key</button>"
            "</p>"
        )
    else:
        submit = "<p><button class=btn type=submit>Continue</button></p>"
    return _page(
        flow.title,
        f"<p>{html.escape(flow.blurb)}</p>{banner}"
        f"<form method=post action=./>{rows}{_walkthrough_html(flow)}{submit}</form>"
        "<p><small>Over TLS to the Cloudflare edge and an encrypted tunnel to the"
        " wizard; the PIN gate already proved who you are.</small></p>",
    )


def _done_page(flow: ProviderFlow, outcome: ClaimOutcome) -> bytes:
    lines = "".join(f"<li>{html.escape(line)}</li>" for line in outcome.receipts)
    again = (
        '<p><a href="./restart">Use this lane again</a> — e.g. to mint the second '
        "(CLI) key. The first key stays written wherever it landed.</p>"
        if flow.pkce is not None
        else ""
    )
    return _page(
        flow.title,
        f"<p>✅ Received — the wizard has the rest. Close this tab.</p><ul>{lines}</ul>{again}",
    )


def _pkce_page(flow: ProviderFlow, authorize_url: str) -> bytes:
    url = html.escape(authorize_url, quote=True)
    return _page(
        flow.title,
        f"<p>{html.escape(flow.blurb)}</p>"
        f'<p class=card><a class=btn href="{url}" target=_blank rel=noopener>'
        "Sign in at the provider (new tab)</a></p>"
        "<p>The provider shows its own sign-in; approve there and the wizard "
        "receives the fresh key at its own callback address — the key never "
        "passes through a textarea, and this page never sees your password.</p>"
        "<p><small>The one-time code behind the link is single-use and expires "
        "in ~10 minutes. Closed the tab too soon? Start a fresh round below.</"
        "small></p>"
        '<p><a href="./">back to the form</a></p>',
    )


def mount_from_headers(headers: Any, *, suffix: str = "") -> str:
    """Absolute origin prefix for OAuth callbacks, from the request headers.

    The published lane arrives through the tunnel (Host = the trycloudflare
    name, X-Forwarded-Proto = https); the installer mount arrives on the
    codespace/loopback Host the gate already allowed — the same header the
    rebinding gate trusted, so no second trust decision happens here. No
    host header, no callback URL: the hub then offers only the headless
    paste lane. (``headers`` is a ``http.client.HTTPMessage`` or a plain
    dict — both answer ``get`` case-appropriately for our two lookups.)
    """
    host = headers.get("host") or headers.get("Host") or ""
    if not host:
        return ""
    proto = (
        (headers.get("x-forwarded-proto") or headers.get("X-Forwarded-Proto") or "")
        .split(",", 1)[0]
        .strip()
        .lower()
    )
    if proto not in ("http", "https"):
        loopback = {"127.0.0.1", "localhost", "::1", "[::1]"}
        proto = "http" if host.split(":")[0] in loopback else "https"
    return f"{proto}://{host}{suffix}"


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
        # in-flight PKCE rounds: slug -> {verifier, state, env_key}
        self._pkce: dict[str, dict[str, str]] = {}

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

    def handle(
        self, command: str, path: str, body: str | None, *, mount: str = ""
    ) -> tuple[int, bytes]:
        """Pure request lane: (method, path, form body) -> (status, html).

        The standalone hub and the web installer's mount (ADR 0039: claim
        overlays under ``/gateway/`` on the installer origin) both drive this
        one router, so a lane cannot exist on one mount and not the other.
        ``mount`` is the absolute origin prefix (``https://host`` or
        ``https://host/gateway``) used to build OAuth callback URLs.
        """
        query = path.split("?", 1)[1] if "?" in path else ""
        path = path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return 200, _index_page(tuple(self.flows.values()), self.statuses())
        if path.startswith("/assets/"):
            return self._asset(path)
        slug, _, rest = path.lstrip("/").partition("/")
        flow = self.flows.get(slug)
        if flow is None:
            return 404, _page("Not found", "<p>No such lane.</p>")
        if rest == "callback" and flow.pkce is not None:
            return self._pkce_callback(flow, query)
        if rest == "restart" and flow.pkce is not None:
            with self._lock:
                self._statuses[slug] = "pending"
                self._outcomes.pop(slug, None)
                self._errors.pop(slug, None)
                self._pkce.pop(slug, None)
            return 200, _form_page(flow)
        if rest and rest != "":
            return 404, _page("Not found", "<p>No such lane.</p>")
        if command == "POST":
            with self._lock:
                if self._statuses[slug] == "done":
                    existing = self._outcomes[slug]
                    return 200, _done_page(flow, existing)  # refresh never re-mints
            values = {k: v[0] for k, v in parse_qs(body or "", keep_blank_values=True).items()}
            lane = (values.get("lane") or "").strip()
            # a pressed door always wins; a raw POST without a lane field keeps
            # the old paste semantics, so programmatic callers cannot trip an
            # OAuth round by accident
            if lane == "signin" and flow.pkce is not None:
                return self._pkce_start(flow, values, mount)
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

    # -- PKCE lane (ADR 0038 OpenRouter addendum) ------------------------------------

    def _pkce_start(
        self, flow: ProviderFlow, values: Mapping[str, str], mount: str
    ) -> tuple[int, bytes]:
        pkce = flow.pkce
        assert pkce is not None
        verifier = secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        state = secrets.token_urlsafe(16)
        label = (values.get(pkce.label_field) or "").strip() or pkce.label_default
        wants_cli = bool((values.get(pkce.cli_field) or "").strip())
        env_key = pkce.env_key_cli if wants_cli and pkce.env_key_cli else pkce.env_key
        with self._lock:
            self._pkce[flow.slug] = {"verifier": verifier, "state": state, "env_key": env_key}
        params: dict[str, str] = {
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            pkce.label_param: label,
            "state": state,
        }
        if mount:
            params["callback_url"] = f"{mount}/{flow.slug}/callback"
        url = f"{pkce.authorize_base}?{urlencode(params)}"
        return 200, _pkce_page(flow, url)

    def _pkce_callback(self, flow: ProviderFlow, query: str) -> tuple[int, bytes]:
        pkce = flow.pkce
        assert pkce is not None
        params = {k: v[0] for k, v in parse_qs(query or "").items()}
        with self._lock:
            pending = self._pkce.pop(flow.slug, None)
            done = self._outcomes.get(flow.slug) if self._statuses[flow.slug] == "done" else None
        if done is not None:
            return 200, _done_page(flow, done)  # a replayed callback must not re-mint
        code = params.get("code", "")
        if not code or pending is None or params.get("state", "") != pending["state"]:
            return 200, _form_page(
                flow,
                "the sign-in hand-off was refused (expired, replayed, or started "
                "elsewhere) — submit the form to start a fresh round",
            )
        try:
            key = pkce.exchange(code, pending["verifier"])
        except Exception as exc:  # noqa: BLE001 - the request thread must answer
            return 200, _form_page(flow, f"the provider refused the exchange: {exc}")
        target = pending.get("env_key", pkce.env_key)
        outcome = ClaimOutcome(
            ok=True,
            receipts=(
                f"signed in: a fresh key was minted on your account and stored as "
                f"{target} (the plaintext reached the wizard over this callback only)",
            ),
            env_updates={target: key},
        )
        self._record(flow.slug, outcome)
        return 200, _done_page(flow, outcome)

    def _asset(self, path: str) -> tuple[int, bytes]:
        """GET /assets/<slug>/<file.png> — walkthrough pictures only.

        The surface is deliberately tiny: the slug must be a registered flow
        with a walkthrough, the name must be a bare .png, and the file must
        resolve UNDER the package's walkthrough/<slug>/ directory (the
        traversal guard is a resolve-and-compare, not a regex trust). PNG is
        the only media type because the studio emits PNG; adding another
        means adding the type HERE, not trusting a suffix blob.
        """
        import re as _re

        rel = path.removeprefix("/assets/")
        slug, _, name = rel.partition("/")
        if (
            slug not in WALKTHROUGHS
            or slug not in self.flows
            or not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.png", name)
        ):
            return 404, _page("Not found", "<p>No such asset.</p>")
        root = (WALKTHROUGH_DIR / slug).resolve()
        target = (root / name).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return 404, _page("Not found", "<p>No such asset.</p>")
        return 200, target.read_bytes()

    def _route(self, request: BaseHTTPRequestHandler, body: str | None) -> None:
        code, payload = self.handle(
            request.command, request.path, body, mount=mount_from_headers(request.headers)
        )
        kind = (
            "image/png"
            if request.path.split("?", 1)[0].startswith("/assets/")
            else ("text/html; charset=utf-8")
        )
        self._send(request, code, payload, content_type=kind)

    @staticmethod
    def _send(
        request: BaseHTTPRequestHandler,
        code: int,
        payload: bytes,
        *,
        content_type: str = "text/html; charset=utf-8",
    ) -> None:
        request.send_response(code)
        request.send_header("Content-Type", content_type)
        request.send_header("Content-Length", str(len(payload)))
        request.send_header("Cache-Control", "no-store")
        request.end_headers()
        request.wfile.write(payload)
