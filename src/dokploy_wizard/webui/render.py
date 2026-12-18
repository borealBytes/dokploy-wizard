"""The web installer's page, generated from ``SCREEN_SPECS`` (ADR 0039).

Pure functions only — no server, no I/O. ``render_page`` walks the same
option specs the Textual screens walk, so the front-ends cannot offer
different questions; the parity test renders this page and asserts every
spec key appears with the right control kind, and that secret values never
ride the response body. Stdlib + the shared hint/plan model, nothing else.

The 12-17 pass adds the simple/advanced split: every option whose spec says
``advanced`` renders inside a ``div.adv`` that CSS hides unless the page was
asked for advanced mode. Hidden inputs still submit — the simple view never
silently drops an answer. Gateway actions (claim lanes) open an in-page
``<dialog>`` with an iframe into the hub mounted at ``/gateway/`` on this
same origin, so a claim cannot navigate the operator off the half-filled form.
"""

from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from dokploy_wizard.tailscale import claim as tailnet_claim
from dokploy_wizard.tui.hints import HINTS
from dokploy_wizard.tui.plan import (
    SCREEN_SPECS,
    FieldError,
    InstallPlan,
    OptionSpec,
    RowFieldSpec,
    masked_env_lines,
    screen_spec,
)
from dokploy_wizard.verification import redact_text

LANE_RUN = "run"
LANE_PAIR = "pair"
LANE_CLAIM = "claim"
LANE_GATEWAY = "gateway"


@dataclass
class LaneView:
    """One log lane as the page sees it (rendered once; JS does the polling)."""

    state: str = "idle"  # idle | running | done
    lines: tuple[str, ...] = ()
    rc: int | None = None
    label: str = ""


@dataclass(frozen=True)
class PageState:
    """Everything ``render_page`` shows besides the plan itself."""

    token: str
    flash: tuple[str, str] | None = None  # (kind, message)
    errors: Sequence[FieldError] = ()
    lanes: Mapping[str, LaneView] = field(default_factory=dict)
    profiles: Sequence[str] = ()  # discovered .install*.env file names
    current_profile: str = ""  # selected option (the env file's name)
    overlay: str = ""  # gateway slug the dialog should show open
    export_url: str = ""  # set once a bundle export is in flight (ADR 0040)
    export_note: str = ""  # the download label (name, size, cipher)


_CSS = """
body { font: 15px/1.5 system-ui, sans-serif; margin: 0; background: #10141a; color: #e6e9ee; }
main { max-width: 860px; margin: 0 auto; padding: 24px 16px 64px; }
h1 { font-size: 20px; margin: 0 0 4px; }
.sub { color: #8b94a3; margin: 0 0 20px; font-size: 13px; }
section { border: 1px solid #2a313c; border-radius: 8px; padding: 14px 18px; margin: 0 0 18px; }
h2 { font-size: 16px; margin: 0 0 10px; }
h3 { font-size: 14px; margin: 14px 0 6px; color: #aab3c0; }
label { display: block; font-weight: 600; margin: 10px 0 2px; }
input[type=text], input[type=password], input[type=email], select {
  width: 100%; box-sizing: border-box; padding: 7px 9px; border-radius: 6px;
  border: 1px solid #2a313c; background: #171c24; color: inherit;
}
small.hint { display: block; color: #8b94a3; font-size: 12px; margin: 3px 0 0; }
.checks { margin: 10px 0 2px; }
.checks-inline { display: inline; font-weight: 400; margin-right: 14px; }
.check label { display: inline; font-weight: 400; }
.row { border-left: 3px solid #2a313c; padding: 4px 0 8px 14px; margin: 14px 0; }
.row-head { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }
.row-head b { color: #cfd6e0; }
button { border: 0; border-radius: 6px; padding: 8px 14px; margin: 12px 6px 0 0;
  background: #2a313c; color: inherit; cursor: pointer; font-size: 14px; }
button.primary { background: #2f6feb; }
button.success { background: #238636; }
button.danger { background: #b62324; }
button:disabled { opacity: .5; cursor: default; }
.flash { border-radius: 8px; padding: 10px 14px; margin: 0 0 18px; border: 1px solid; }
.flash.ok { border-color: #238636; }
.flash.error { border-color: #b62324; }
.notice { background: #1c2330; border: 1px solid #3d4a63; border-radius: 8px;
  padding: 10px 14px; margin: 0 0 18px; color: #dbe2ec; }
#gate-bar { display: flex; gap: 12px; align-items: center; }
#gate-bar button { margin: 0; padding: 6px 12px; }
.errors { color: #ff9c9c; font-size: 13px; margin: 8px 0 0; padding: 0 0 0 18px; }
pre.log, pre.env { background: #0b0e13; border: 1px solid #2a313c; border-radius: 6px;
  padding: 10px; overflow: auto; max-height: 420px; font: 12.5px/1.45 ui-monospace, monospace;
  white-space: pre-wrap; }
ul.roster { margin: 8px 0 0; padding-left: 20px; color: #aab3c0; }
.lane { margin: 14px 0 0; }
.lane summary { cursor: pointer; color: #aab3c0; }
footer { color: #8b94a3; font-size: 12px; margin-top: 26px; }
a { color: #7aa2f7; }
/* simple/advanced split (ADR 0039 12-17 pass): hidden by CSS, never removed
   from the form — a simple submit still carries every advanced value.
   !important so inline styles on widgets (inline-block buttons) can't beat
   the hide; advanced mode re-shows each widget with its natural display. */
.adv { display: none !important; }
body.advanced .adv { display: block !important; }
body.advanced button.adv { display: inline-block !important; }
#f-advanced label { font-weight: 700; }
/* the claim pop-over is the ~90% screen the operator asked for (ADR 0039
   12-17 second pass): the hub page inside is light, so the frame carries the
   white while the chrome stays dark */
dialog { border: 1px solid #2a313c; border-radius: 10px; background: #10141a; color: #e6e9ee;
  width: min(1280px, 92vw); height: 90vh; padding: 0; }
dialog::backdrop { background: rgba(4, 6, 10, .72); }
dialog iframe { border: 0; width: 100%; height: calc(100% - 52px); background: #fff; }
dialog .bar { display: flex; gap: 8px; justify-content: flex-end; padding: 10px 12px; }
/* the portable bundle lane (ADR 0040): password + state toggle + export on
   one row, file picker + import on the next, the download anchor after */
.bundle { margin-top: 14px; border-top: 1px solid #2a313c; padding-top: 2px; }
.bundle h3 { margin: 10px 0 2px; }
.bundle-row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin-top: 8px; }
.bundle-row input[type=password], .bundle-row input[type=file] { flex: 1 1 240px; }
.bundle-row button { margin: 0; }
.bundle-row label { margin: 0; font-weight: 400; }
a.button-link { display: inline-block; margin-top: 10px; padding: 8px 14px;
  border: 1px solid #238636; border-radius: 6px; background: #12261a;
  color: #7ee2a1; text-decoration: none; font-weight: 600; }
"""

# no SSE: quick tunnels buffer responses (ADR 0038), so the page polls the
# log endpoint and repaints lanes in place
_JS = """
const POLL_MS = 1000;
function pollLane(name, panel) {
  const pre = panel.querySelector("pre.log");
  let cursor = Number(panel.dataset.cursor || "0");
  const timer = setInterval(async () => {
    let data;
    try {
      const resp = await fetch("/api/log?lane=" + encodeURIComponent(name) + "&since=" + cursor);
      if (!resp.ok) return;
      data = await resp.json();
    } catch (e) { return; }
    for (const line of data.lines) {
      pre.textContent += (pre.textContent ? "\\n" : "") + line;
    }
    if (data.lines.length) pre.scrollTop = pre.scrollHeight;
    cursor = data.cursor;
    panel.dataset.cursor = String(cursor);
    if (data.state === "done") {
      clearInterval(timer);
      panel.dataset.running = "false";
      document.querySelectorAll("button.run, button.status").forEach(b => b.disabled = false);
      if (name === "pair" || name === "claim" || name === "gateway") location.reload();
    }
  }, POLL_MS);
}
function wireAdvanced() {
  const toggle = document.querySelector("input[name=advanced]");
  if (!toggle) return;
  const apply = () => document.body.classList.toggle("advanced", toggle.checked);
  toggle.addEventListener("change", apply);
  apply();
}
function wireDialog() {
  const dialog = document.getElementById("gateway-dialog");
  if (!dialog) return;
  dialog.querySelectorAll("button[data-close]").forEach(b =>
    b.addEventListener("click", () => dialog.close()));
}
/* Gate tolerance (ADR 0038 2026-12-17 addendum). A --allowed-mail quick
   tunnel expires the PIN session seconds after login (cloudflare/cloudflared
   #1752) and answers an unauthenticated POST with a bare 401 — GETs get the
   re-PIN redirect, POSTs do not. So every click goes through fetch: a bounce
   stashes the answers and the clicked action in sessionStorage, the reload
   re-passes the PIN, the fresh page restores the form and re-POSTs the click
   once. The draft rides sessionStorage only: tab-scoped, never persisted. */
const DRAFT_KEY = "dw-draft";
const PENDING_KEY = "dw-pending";
const FLASH_KEY = "dw-flash-once";
function installerForm() {
  return document.getElementById("installer");
}
function pairsOf(fd) {
  const pairs = [];
  for (const [name, value] of fd.entries()) pairs.push([name, String(value)]);
  return pairs;
}
function formBody(form, submitter) {
  const fd = new FormData(form, submitter || undefined);
  fd.delete("token");  // postInstaller always stamps the live page's token
  return fd;
}
function stashDraft(form, submitter) {
  try {
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify(pairsOf(formBody(form, submitter))));
  } catch (e) { /* private mode: the bounce costs a retype, not a crash */ }
}
function clearStash() {
  try {
    sessionStorage.removeItem(DRAFT_KEY);
    sessionStorage.removeItem(PENDING_KEY);
  } catch (e) { /* nothing to clear */ }
}
function applyDraft() {
  let pairs;
  try { pairs = JSON.parse(sessionStorage.getItem(DRAFT_KEY) || "null"); }
  catch (e) { return; }
  const form = installerForm();
  if (!pairs || !form) return;
  const wanted = new Map(pairs);
  for (const el of form.elements) {
    const name = el.name;
    if (!name || name === "token" || el.type === "submit") continue;
    if (el.type === "file") continue;  // a bounced upload cannot restash itself
    if (el.type === "checkbox" || el.type === "radio") {
      el.checked = wanted.get(name) === (el.value || "true");
    } else if (wanted.has(name)) {
      el.value = wanted.get(name);
    }
  }
}
function gateNote(text) {
  const note = document.createElement("div");
  note.className = "notice";
  note.textContent = text;
  document.querySelector("main").prepend(note);
}
function gateBounced(resp) {
  if (!resp) return true;  // cross-origin gate redirect surfacing as a fetch error
  if (resp.status === 401) return true;  // the gate's bare "Unauthorized"
  return !resp.url.startsWith(location.origin + "/");
}
async function postInstaller(fd) {
  const form = installerForm();
  const token = form && form.querySelector("input[name=token]");
  fd.set("token", token ? token.value : "");
  try {
    // x-dw-fetch: the server answers this lane with JSON {redirect, flash}
    // instead of a bare 303 — fetch would otherwise follow the redirect and
    // swallow the one-shot flash page whole (codespace fix, 12-18)
    return await fetch("/", {method: "POST", body: fd, headers: {"x-dw-fetch": "1"}});
  } catch (e) {
    return null;
  }
}
async function consumeFlash(resp) {
  // the flash the discarded 303 page would have carried: stash, reload,
  // paint once (showStashedFlash), forget forever. The answer also names
  // WHERE to land: lane-backed actions return "/#screen-..." so the log
  // lane with the consent link is on screen, not below the fold.
  if (!resp || !resp.ok) return "/";
  let j = null;
  try { j = await resp.json(); } catch (e) { return "/"; }  // gate HTML: no flash
  if (j && j.flash) {
    try { sessionStorage.setItem(FLASH_KEY, JSON.stringify(j.flash)); } catch (e) {}
  }
  const to = j && typeof j.redirect === "string" ? j.redirect : "/";
  return to.startsWith("/") ? to : "/";
}
function showStashedFlash() {
  let f = null;
  try { f = JSON.parse(sessionStorage.getItem(FLASH_KEY) || "null"); } catch (e) {}
  if (!f || !f.message) return;
  try { sessionStorage.removeItem(FLASH_KEY); } catch (e) {}
  const div = document.createElement("div");
  div.className = "flash " + (f.kind === "error" ? "error" : "ok");
  div.textContent = f.message;
  document.querySelector("main").prepend(div);
}
function goTo(to) {
  // The 12-18 drive: an anchor landing spot is a SAME-DOCUMENT navigation —
  // the browser scrolls instead of reloading, and the reload is what paints
  // the flash and starts the lane pollers. So a same-page target becomes an
  // explicit hash-set + reload; anything else navigates normally.
  const target = new URL(to, location.href);
  if (target.origin === location.origin && target.pathname === location.pathname
      && target.search === location.search) {
    location.hash = target.hash;   // the URL the reload will land on
    location.reload();
  } else {
    location.href = to;
  }
}
async function retryPending() {
  let pending;
  try { pending = JSON.parse(sessionStorage.getItem(PENDING_KEY) || "null"); }
  catch (e) { return; }
  if (!pending) return;
  try { sessionStorage.removeItem(PENDING_KEY); } catch (e) {}
  const fd = new FormData();
  for (const [name, value] of pending.pairs) fd.append(name, value);
  const resp = await postInstaller(fd);
  if (!gateBounced(resp)) {
    const to = await consumeFlash(resp);
    if (resp.ok) clearStash();
    goTo(to);
    return;
  }
  if (pending.tries < 2) {
    try {
      sessionStorage.setItem(PENDING_KEY,
        JSON.stringify({pairs: pending.pairs, tries: pending.tries + 1}));
    } catch (e) {}
    openRePin();  // re-pass in the small window; the retry fires on the ping-back
    return;
  }
  const action = new URLSearchParams(pending.pairs).get("action") || "your button";
  const button = document.querySelector('button[name=action][value="' + action + '"]');
  gateNote("The secure link re-challenged twice and the click did not land — " +
    "your answers are restored; click \u201c" +
    (button ? button.textContent.trim() : action) + "\u201d again.");
  showGateBar();
}
/* Re-PIN without leaving the page (ADR 0038 12-17 second pass): the PIN pass
   opens in a small popup over the installer, so a gate lapse never navigates
   the operator off the half-filled form and never re-presents the click as
   lost. The popup finishes login.tailscale-style — email, code — posts
   "dw-pinned" back, closes itself, and the opener replays the stashed click
   (or plain-reloads when nothing was pending). Popup blocked degrades to the
   original same-tab lane. */
const IS_REPIN = window.name === "dw-repin" && !!window.opener && window.opener !== window;
if (IS_REPIN) {
  try { window.opener.postMessage("dw-pinned", "*"); } catch (e) {}
  window.close();
}
function openRePin() {
  const popup = window.open("/", "dw-repin", "width=460,height=640");
  if (!popup) { location.href = "/"; return; }  // blocked: fall back to the old lane
  showGateBar();
}
function showGateBar() {
  let bar = document.getElementById("gate-bar");
  if (bar) return;
  bar = document.createElement("div");
  bar.id = "gate-bar";
  bar.className = "notice";
  const strong = document.createElement("b");
  strong.textContent = "The secure link wants a fresh PIN.";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.textContent = "Re-pass now";
  btn.addEventListener("click", openRePin);
  const tail = document.createElement("span");
  tail.textContent = " A small window opens; your answers stay exactly as they are.";
  bar.append(strong, btn, tail);
  document.querySelector("main").prepend(bar);
}
window.addEventListener("message", ev => {
  if (ev.origin !== location.origin || ev.data !== "dw-pinned") return;
  const bar = document.getElementById("gate-bar");
  if (bar) bar.remove();
  if (sessionStorage.getItem(PENDING_KEY)) {
    retryPending();  // the bounced click replays itself
  } else {
    location.reload();  // session-only lapse (open dialog or idle tab): refresh in place
  }
});
function wireInstaller(form) {
  form.addEventListener("submit", ev => {
    stashDraft(form, ev.submitter);
    if (!window.fetch) return;  // no fetch: native POST, gate bounces as before
    ev.preventDefault();
    const fd = formBody(form, ev.submitter);
    postInstaller(fd).then(async resp => {
      if (gateBounced(resp)) {
        try {
          sessionStorage.setItem(PENDING_KEY,
            JSON.stringify({pairs: pairsOf(fd), tries: 1}));
        } catch (e) {}
        openRePin();  // PIN in the popup; the fresh page replays this click
        return;
      }
      const to = await consumeFlash(resp);
      if (resp.ok) clearStash();  // answer landed: the server owns them now
      goTo(to);  // our own 4xx keeps the draft: the fresh page restores
    });
  });
}
function wireDialogFrame() {
  // an expired gate turns the dialog's own GET into a challenge: the iframe
  // lands cross-origin (login page) or blank (framing refused) — in both
  // cases the PIN belongs in the popup lane, not crammed inside the dialog
  const dialog = document.getElementById("gateway-dialog");
  const frame = dialog && dialog.querySelector("iframe");
  if (!frame) return;
  const probe = () => {
    let href = "";
    try { href = frame.contentWindow.location.href; }
    catch (e) { showGateBar(); return; }  // cross-origin: challenged inside the frame
    if (!href.startsWith(location.origin + "/gateway/")) { showGateBar(); return; }
    try {
      // the gate's bare 401 is same-origin text/plain — the only hub page
      // without markup is that bounce; the form and the receipt both render
      const body = frame.contentWindow.document.body;
      if (body && body.textContent.trim() === "Unauthorized") showGateBar();
    } catch (e) { /* cross-origin again: already covered by the href test */ }
  };
  frame.addEventListener("load", probe);
  if (dialog.dataset.open === "true") setTimeout(probe, 4000);  // error pages may not fire load
}
document.addEventListener("DOMContentLoaded", () => {
  if (IS_REPIN) return;  // the popup closed itself; nothing to wire
  showStashedFlash();
  applyDraft();
  wireAdvanced();
  wireDialog();
  wireDialogFrame();
  const form = installerForm();
  if (form) wireInstaller(form);
  retryPending();
  setInterval(() => {
    // keep-warm; any answer failure means the gate session is gone — say so
    // passively (the bar is a button, not a hijack: never reload mid-typing)
    fetch("/api/keepalive").then(resp => {
      if (resp.status === 401) showGateBar();
    }).catch(() => showGateBar());
  }, 30000);
  const dialog = document.getElementById("gateway-dialog");
  if (dialog && dialog.dataset.open === "true") dialog.showModal();
  document.querySelectorAll(".lane[data-running='true']").forEach(panel => {
    pollLane(panel.dataset.lane, panel);
  });
});
"""


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _hint_html(spec: OptionSpec | RowFieldSpec) -> str:
    hint = HINTS.get(spec.hint, "") if spec.hint else ""
    return f'<small class="hint">{_esc(hint)}</small>' if hint else ""


def _wrap(spec: OptionSpec | RowFieldSpec, inner: str) -> str:
    """Advanced controls ride a div.adv; CSS shows them only in advanced mode.

    Inline ``display:block`` would beat the class rule for labels/checkbox
    rows, so the wrapper is always a div and the simple view is always CSS.
    """
    if not spec.advanced:
        return inner
    return f'<div class="adv">{inner}</div>'


def _radio_html(name: str, spec: OptionSpec | RowFieldSpec, current: str) -> str:
    choices = tuple(spec.choices)
    labels = spec.shown_labels
    parts: list[str] = []
    for value, label in zip(choices, labels, strict=True):
        checked = " checked" if value == current else ""
        parts.append(
            f'<label class="checks-inline"><input type="radio" name="{_esc(name)}" '
            f'value="{_esc(value)}"{checked}> {_esc(label)}</label>'
        )
    return f'<div class="checks">{"".join(parts)}</div>'


def _input_html(name: str, kind: str, value: str) -> str:
    if kind == "password":
        ph = "unchanged (blank = keep)" if value else ""
        return (
            f'<input type="password" name="{_esc(name)}" autocomplete="off" "'
            f' placeholder="{_esc(ph)}">'
        )
    return f'<input type="text" name="{_esc(name)}" value="{_esc(value)}">'


def _check_html(name: str, checked: bool, label: str) -> str:
    mark = " checked" if checked else ""
    return (
        f'<div class="check"><label><input type="checkbox" name="{_esc(name)}" '
        f'value="true"{mark}> {_esc(label)}</label></div>'
    )


def _action_html(spec: OptionSpec) -> str:
    """One button per declared action; gateway-* open the in-page overlay."""
    hint = _hint_html(spec)
    note = f'<small class="hint">{_esc(spec.note)}</small>' if spec.note else ""
    parts = []
    for action in spec.actions or (spec.key,):
        label = spec.label
        variant = "primary"
        if action == "pair-recheck":
            label = "Approved already? Finish the mint"
            variant = "success"
        elif action.startswith("gateway-"):
            label = spec.label
            variant = "success"
        parts.append(
            f'<button class="{variant}" name="action" value="{_esc(action)}">{_esc(label)}</button>'
        )
    return "".join(parts) + hint + note


def _profiles_html(state: PageState) -> str:
    spec = screen_spec("mode").option("profile")
    options = ['<option value="__new__">New config (blank form)</option>']
    for name in state.profiles:
        selected = " selected" if name == state.current_profile else ""
        options.append(f'<option value="{_esc(name)}"{selected}>{_esc(name)}</option>')
    hint = _hint_html(spec)
    return (
        '<label for="f-profile">Config</label>'
        f'<select name="profile" id="f-profile">{"".join(options)}</select>'
        '<button class="success" name="action" value="load-profile">Load selected config</button>'
        f'<button name="action" value="new-profile">Start new config</button>{hint}'
    )


def _bundle_html(state: PageState) -> str:
    """The ADR 0040 bundle lane, rendered inside the Config section.

    Export answers with a download anchor (the zip is a GET away, token
    riding the query); import is a file box — the browser ships it
    multipart, which is the shape do_POST now actually parses.
    """
    spec = screen_spec("mode").option("bundle")
    anchor = ""
    if state.export_url:
        anchor = (
            f'<a class="button-link" href="{_esc(state.export_url)}">'
            f"Save {_esc(state.export_note)}</a>"
        )
    return (
        '<div class="bundle">'
        f"<h3>{_esc(spec.label)}</h3>"
        '<div class="bundle-row">'
        '<input type="password" name="bundle_password" autocomplete="off"'
        ' placeholder="zip password (optional)">'
        '<label class="checks-inline"><input type="checkbox" name="bundle_state"'
        ' value="true" checked> include wizard state</label>'
        '<button class="success" name="action" value="export-bundle">Download bundle…</button>'
        "</div>"
        '<div class="bundle-row">'
        '<input type="file" name="bundle_file" accept=".zip,application/zip">'
        '<button name="action" value="import-bundle">Upload &amp; import…</button>'
        "</div>"
        f"{anchor}{_hint_html(spec)}</div>"
    )


def _simple_field(plan: InstallPlan, spec: OptionSpec) -> str:
    if spec.kind == "profiles":
        return ""  # rendered by the profiles lane above the sections
    current = str(getattr(plan, spec.key, ""))
    head = f'<label for="f-{_esc(spec.key)}">{_esc(spec.label)}</label>'
    if spec.kind == "radio":
        body = _radio_html(spec.key, spec, current)
    elif spec.kind == "check":
        head = ""
        body = _check_html(spec.key, bool(getattr(plan, spec.key)), spec.label)
    elif spec.kind == "check-mode":
        head = ""
        body = _check_html("update_mode", plan.mode == "modify", spec.label)
    elif spec.kind == "password":
        body = _input_html(spec.key, "password", current)
    else:
        body = _input_html(spec.key, "text", current)
    return _wrap(spec, f"{head}{body}{_hint_html(spec)}")


def _network_fields(plan: InstallPlan, spec: OptionSpec) -> str:
    rows = plan.effective_tailnets()
    parts = [f"<h3>{_esc(spec.label)}</h3>"]
    if spec.note:
        parts.append(f'<small class="hint">{_esc(spec.note)}</small>')
    for index, row in enumerate(rows):
        parts.append('<div class="row">')
        claim = (
            f'<button class="success" name="action" value="claim-{index}">'
            "Claim &amp; configure (browser)…</button>"
            if row.mode == "join"
            else ""
        )
        remove = (
            f'<button class="danger adv" name="action" value="remove-{index}">'
            "Remove</button>"
        )
        parts.append(
            '<div class="row-head"><b>'
            f"{_esc(row.label or row.net_id)} ({_esc(row.mode)})</b>"
            f"<span>{claim}{remove}</span></div>"
        )
        if row.mode == "hosted":
            parts.append(
                '<small class="hint">Hosted by the box (headscale): the key is '
                "minted on apply — nothing to fill.</small>"
            )
        for field_spec in spec.row_fields:
            name = f"tailnet{index}{field_spec.name}"
            inner = str(getattr(row, field_spec.key, ""))
            if field_spec.kind == "radio":
                widget = _radio_html(name, field_spec, inner)
            elif field_spec.kind == "check":
                widget = _check_html(name, bool(getattr(row, field_spec.key)), "yes")
            elif field_spec.kind == "password":
                widget = _input_html(name, "password", inner)
            else:
                widget = _input_html(name, "text", inner)
            label = f'<label>{_esc(field_spec.label)}</label>'
            parts.append(_wrap(field_spec, label + widget + _hint_html(field_spec)))
        parts.append("</div>")
    add = (
        '<p><button name="action" value="add-join">+ joined network</button>'
        '<button name="action" value="add-hosted">+ hosted tailnet</button></p>'
    )
    parts.append(f'<div class="adv">{add}</div>')
    parts.append(f'<input type="hidden" name="row_count" value="{len(rows)}">')
    return "".join(parts)


def _packs_fields(plan: InstallPlan, spec: OptionSpec) -> str:
    parts: list[str] = [_hint_html(spec)]
    for name, label in zip(spec.choices, spec.shown_labels, strict=True):
        parts.append(_check_html(f"pack-{name}", name in plan.packs, label))
    if spec.note:
        parts.append(f'<small class="hint">{_esc(spec.note)}</small>')
    return "".join(parts)


def _roster_fields(plan: InstallPlan, spec: OptionSpec) -> str:
    parts = [_hint_html(spec)]
    for field_spec in spec.row_fields:
        parts.append(f'<label>{_esc(field_spec.label)}</label>')
        parts.append(
            _input_html(
                field_spec.name,
                "password" if field_spec.kind == "password" else "text",
                "",  # roster inputs never echo passwords; logins reset per add
            )
        )
        parts.append(_hint_html(field_spec))
    parts.append(
        '<button class="success" name="action" value="add-collaborator">Add person</button>'
        '<button class="danger" name="action" value="remove-collaborator">Remove last</button>'
    )
    if plan.collaborators:
        items = "".join(
            "<li>{} — {}</li>".format(
                _esc(person.login),
                "stack password" if not person.password else "password set",
            )
            for person in plan.collaborators
        )
        parts.append(f'<ul class="roster">{items}</ul>')
    else:
        parts.append(
            '<small class="hint">No collaborators yet — they can also be added later '
            "with modify.</small>"
        )
    return "".join(parts)


def _review_fields(plan: InstallPlan, spec: OptionSpec, lanes: Mapping[str, LaneView]) -> str:
    parts: list[str] = []
    preview_lines = masked_env_lines(plan.build_raw_env().values)
    parts.append(f'<pre class="env">{_esc(chr(10).join(preview_lines))}</pre>')
    parts.append(f'<pre class="env">$ {_esc(plan.argv_preview())}</pre>')
    if plan.mode == "uninstall":
        parts.append("<h3>Uninstall confirmation (typed, mirrors the CLI gate)</h3>")
        for index, prompt in enumerate(_confirmation_prompts(plan)):
            parts.append(f"<label>{_esc(prompt)}</label>")
            parts.append(f'<input type="text" name="confirm-line-{index}" value="">')
    parts.append("<p>")
    parts.append('<button class="success" name="action" value="save">Save .install.env</button>')
    parts.append(
        f'<button class="primary run" name="action" value="run"'
        f'{" disabled" if _lane_running(lanes) else ""}>Save &amp; Run</button>'
    )
    parts.append(
        f'<button class="status" name="action" value="status"'
        f'{" disabled" if not _status_ready(lanes) else ""}>Show box status</button>'
    )
    parts.append("</p>")
    if spec.note:
        parts.append(f'<small class="hint">{_esc(spec.note)}</small>')
    return "".join(parts)


def _lane_running(lanes: Mapping[str, LaneView]) -> bool:
    lane = lanes.get(LANE_RUN)
    return lane is not None and lane.state == "running"


def _status_ready(lanes: Mapping[str, LaneView]) -> bool:
    lane = lanes.get(LANE_RUN)
    return lane is not None and lane.state == "done" and lane.rc == 0


def _confirmation_prompts(plan: InstallPlan) -> tuple[str, ...]:
    """The exact prompts the TUI's confirmation modal asks (ADR 0035 gate)."""
    stack = plan.resolved_stack_name
    if plan.uninstall_mode == "destroy":
        return (
            "1/3 — acknowledge this is destructive",
            "2/3 — state the destroy-data intent",
            f"3/3 — destroy intent plus the environment '{stack}'",
        )
    return (f"the confirmation: uninstall intent, retain data, '{stack}'",)


def _lane_panel_html(name: str, view: LaneView) -> str:
    if view.state == "idle":
        return ""
    running = "true" if view.state == "running" else "false"
    label = _esc(view.label or name)
    body = _esc("\n".join(redact_text(line) for line in view.lines))
    extra = f"rc={view.rc}" if view.rc is not None and view.state == "done" else ""
    tail = f' data-rc="{extra}"' if extra else ""
    return (
        f'<details class="lane" id="lane-{name}" open data-lane="{name}" '
        f'data-running="{running}" data-cursor="{len(view.lines)}"{tail}>'
        f"<summary>{label} ({_esc(view.state)})</summary>"
        f'<pre class="log">{body}</pre></details>'
    )


def _overlay_html(slug: str, state: PageState) -> str:
    del state
    if not slug:
        return ""
    return (
        f'<dialog id="gateway-dialog" data-open="true" data-slug="{_esc(slug)}">'
        f'<div class="bar"><button name="action" value="load-profile" form="installer">'
        'Reload config from disk</button><button data-close type="button">Close</button></div>'
        f'<iframe src="/gateway/{_esc(slug)}/" title="claim lane"></iframe></dialog>'
    )


def render_page(
    plan: InstallPlan,
    state: PageState,
    *,
    heading: str = "dokploy-wizard — web installer",
) -> str:
    """One page, one form: every screen of the spec, in the spec's order."""
    errors = tuple(plan.validate()) + tuple(state.errors)
    by_screen: dict[str, list[FieldError]] = {}
    for error in errors:
        by_screen.setdefault(error.screen, []).append(error)

    advanced = bool(plan.advanced)
    parts: list[str] = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{_esc(heading)}</title>",
        f"<style>{_CSS}</style></head>",
        f'<body{" class=\"advanced\"" if advanced else ""}><main>',
        f"<h1>{_esc(heading)}</h1>",
        '<p class="sub">the same options as the TUI, generated from the same spec '
        "(ADR 0039) — the form talks to the wizard on this machine</p>",
    ]
    if state.flash is not None:
        kind, message = state.flash
        parts.append(f'<div class="flash {kind}">{_esc(message)}</div>')
    parts.append('<form id="installer" method="post" action="/">')
    # The refresh-default hidden goes FIRST, before every button: browsers
    # list the clicked submitter's entry at its document position, so a
    # trailing default silently shadowed every real click until the 12-18
    # codespace drive (form.apply_form's precedence fix is the belt).
    parts.append('<input type="hidden" name="action" value="collect">')
    parts.append(f'<input type="hidden" name="token" value="{_esc(state.token)}">')
    # every real page POST carries this marker: it is what lets the collect
    # lane tell an UNticked checkbox (key absent) from a hand-built form body
    parts.append('<input type="hidden" name="page_epoch" value="1">')
    # profiles lane: top of the page, first section, before any question
    parts.append('<section id="screen-profiles"><h2>Config</h2>')
    parts.append(_profiles_html(state))
    parts.append(_bundle_html(state))
    parts.append("</section>")
    for screen in SCREEN_SPECS:
        parts.append(f'<section id="screen-{_esc(screen.name)}">')
        parts.append(f"<h2>{_esc(screen.title)}</h2>")
        for spec in screen.options:
            if spec.kind in ("text", "password", "check", "radio", "check-mode"):
                parts.append(_simple_field(plan, spec))
            elif spec.kind == "action":
                parts.append(_action_html(spec))
            elif spec.kind in ("profiles", "bundle"):
                continue  # rendered at the top (the select lane and the bundle row)
            elif spec.kind == "rows":
                parts.append(_network_fields(plan, spec))
            elif spec.kind == "packs":
                parts.append(_packs_fields(plan, spec))
            elif spec.kind == "roster":
                parts.append(_roster_fields(plan, spec))
            elif spec.kind == "review":
                parts.append(_review_fields(plan, spec, state.lanes))
        screen_errors = by_screen.get(screen.name, ())
        if screen_errors:
            items = "".join(
                f"<li>{_esc(error.field)}: {_esc(error.message)}</li>" for error in screen_errors
            )
            parts.append(f'<ul class="errors">{items}</ul>')
        parts.append("</section>")
    # claim lane renders after the network section so the disclosure lands next
    # to the row its button came from (ADR 0037 copy, single-sourced)
    claim_lane = state.lanes.get(LANE_CLAIM, LaneView())
    if claim_lane.state != "idle":
        disclosure = _esc(tailnet_claim.CLAIM_DISCLOSURE)
        panel = _lane_panel_html(LANE_CLAIM, claim_lane)
        parts.append(
            f'<section id="claim-disclosure"><h2>Claim &amp; configure your tailnet</h2>'
            f"<p>{disclosure}</p>{panel}</section>"
        )
    parts.append('<p><button name="action" value="collect">Validate &amp; refresh</button></p>')
    parts.append("</form>")
    parts.append(_overlay_html(state.overlay, state))
    run_view = state.lanes.get(LANE_RUN, LaneView())
    parts.append(_lane_panel_html(LANE_RUN, run_view))
    # gateway receipts live outside the dialog so they survive its close
    parts.append(
        _lane_panel_html(LANE_GATEWAY, state.lanes.get(LANE_GATEWAY, LaneView()))
    )
    parts.append(
        "<footer>generated from <code>tui/plan.py</code> SCREEN_SPECS — option parity "
        "with the TUI is enforced by the test suite. Unsaved edits live in this process "
        "only; the env file is written on Save or Save &amp; Run.</footer>"
    )
    parts.append(f"<script>{_JS}</script></main></body></html>")
    return "".join(parts)
