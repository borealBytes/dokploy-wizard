"""The web installer's page, generated from ``SCREEN_SPECS`` (ADR 0039).

Pure functions only — no server, no I/O. ``render_page`` walks the same
option specs the Textual screens walk, so the front-ends cannot offer
different questions; the parity test renders this page and asserts every
spec key appears with the right control kind, and that secret values never
ride the response body. Stdlib + the shared hint/plan model, nothing else.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from dokploy_wizard.packs.catalog import iter_pack_catalog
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


_CSS = """
body { font: 15px/1.5 system-ui, sans-serif; margin: 0; background: #10141a; color: #e6e9ee; }
main { max-width: 860px; margin: 0 auto; padding: 24px 16px 64px; }
h1 { font-size: 20px; margin: 0 0 4px; }
.sub { color: #8b94a3; margin: 0 0 20px; font-size: 13px; }
section { border: 1px solid #2a313c; border-radius: 8px; padding: 14px 18px; margin: 0 0 18px; }
h2 { font-size: 16px; margin: 0 0 10px; }
h3 { font-size: 14px; margin: 14px 0 6px; color: #aab3c0; }
label { display: block; font-weight: 600; margin: 10px 0 2px; }
input[type=text], input[type=password], input[type=email] {
  width: 100%; box-sizing: border-box; padding: 7px 9px; border-radius: 6px;
  border: 1px solid #2a313c; background: #171c24; color: inherit;
}
small.hint { display: block; color: #8b94a3; font-size: 12px; margin: 3px 0 0; }
.checks { margin: 10px 0 2px; }
.checks label { display: inline; font-weight: 400; margin-right: 14px; }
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
.errors { color: #ff9c9c; font-size: 13px; margin: 8px 0 0; padding: 0 0 0 18px; }
pre.log, pre.env { background: #0b0e13; border: 1px solid #2a313c; border-radius: 6px;
  padding: 10px; overflow: auto; max-height: 420px; font: 12.5px/1.45 ui-monospace, monospace;
  white-space: pre-wrap; }
ul.roster { margin: 8px 0 0; padding-left: 20px; color: #aab3c0; }
.lane { margin: 14px 0 0; }
.lane summary { cursor: pointer; color: #aab3c0; }
footer { color: #8b94a3; font-size: 12px; margin-top: 26px; }
a { color: #7aa2f7; }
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
      if (name === "pair" || name === "claim") location.reload();
    }
  }, POLL_MS);
}
document.addEventListener("DOMContentLoaded", () => {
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


def _radio_html(name: str, spec: OptionSpec | RowFieldSpec, current: str) -> str:
    choices = tuple(spec.choices)
    labels = tuple(spec.choice_labels) or choices
    parts: list[str] = []
    for value, label in zip(choices, labels, strict=True):
        checked = " checked" if value == current else ""
        parts.append(
            f'<label class="checks-inline"><input type="radio" name="{_esc(name)}" '
            f'value="{_esc(value)}"{checked}> {_esc(label)}</label>'
        )
    return f'<div class="checks">{"".join(parts)}</div>'


def _input_html(name: str, kind: str, value: str, *, placeholder: str = "") -> str:
    if kind == "password":
        ph = placeholder or ("unchanged (blank = keep)" if value else "")
        return (
            f'<input type="password" name="{_esc(name)}" autocomplete="off"'
            f' placeholder="{_esc(ph)}">'
        )
    return f'<input type="text" name="{_esc(name)}" value="{_esc(value)}">'


def _check_html(name: str, checked: bool, label: str) -> str:
    mark = " checked" if checked else ""
    return (
        f'<div class="check"><label><input type="checkbox" name="{_esc(name)}" '
        f'value="true"{mark}> {_esc(label)}</label></div>'
    )


def _simple_field(plan: InstallPlan, spec: OptionSpec) -> str:
    current = str(getattr(plan, spec.key, ""))
    head = f"<label for=\"f-{_esc(spec.key)}\">{_esc(spec.label)}</label>"
    if spec.kind == "radio":
        body = _radio_html(spec.key, spec, current)
    elif spec.kind == "check":
        head = ""
        body = _check_html(spec.key, bool(getattr(plan, spec.key)), spec.label)
    elif spec.kind == "password":
        body = _input_html(spec.key, "password", current)
    else:
        body = _input_html(spec.key, "text", current)
    return f"{head}{body}{_hint_html(spec)}"


def _network_fields(plan: InstallPlan, spec: OptionSpec) -> str:
    preset = screen_spec("network").option("private_network")
    parts = [
        f"<label>{_esc(preset.label)}</label>",
        _radio_html("private_network", preset, plan.private_network),
        _hint_html(preset),
    ]
    rows = plan.effective_tailnets()
    parts.append(f"<h3>{_esc(spec.label)}</h3>")
    for index, row in enumerate(rows):
        parts.append('<div class="row">')
        claim = (
            f'<button name="action" value="claim-{index}">Claim &amp; configure (browser)…</button>'
            if row.mode == "join"
            else ""
        )
        parts.append(
            '<div class="row-head"><b>'
            f"{_esc(row.label or row.net_id)} ({_esc(row.mode)})</b>"
            f'<span>{claim}<button name="action" value="remove-{index}">Remove</button>'
            "</span></div>"
        )
        for field_spec in spec.row_fields:
            name = f"tailnet{index}{field_spec.name}"
            current = str(getattr(row, field_spec.key, ""))
            parts.append(f"<label>{_esc(field_spec.label)}</label>")
            if field_spec.kind == "radio":
                parts.append(_radio_html(name, field_spec, current))
            elif field_spec.kind == "check":
                parts.append(_check_html(name, bool(getattr(row, field_spec.key)), "yes"))
            elif field_spec.kind == "password":
                parts.append(_input_html(name, "password", current))
            else:
                parts.append(_input_html(name, "text", current))
            parts.append(_hint_html(field_spec))
        parts.append("</div>")
    parts.append(
        '<p><button name="action" value="add-join">+ joined network</button>'
        '<button name="action" value="add-hosted">+ hosted tailnet</button></p>'
    )
    parts.append(f'<input type="hidden" name="row_count" value="{len(rows)}">')
    return "".join(parts)


def _packs_fields(plan: InstallPlan, spec: OptionSpec) -> str:
    parts: list[str] = [_hint_html(spec)]
    for pack in iter_pack_catalog():
        if pack.name == "headscale":
            continue  # owned by the private-network screen, as in the guided flow
        parts.append(_check_html(f"pack-{pack.name}", pack.name in plan.packs, pack.prompt_label))
    if spec.note:
        parts.append(f'<small class="hint">{_esc(spec.note)}</small>')
    return "".join(parts)


def _roster_fields(plan: InstallPlan, spec: OptionSpec) -> str:
    parts = [_hint_html(spec)]
    for field_spec in spec.row_fields:
        parts.append(f"<label>{_esc(field_spec.label)}</label>")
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
    dry_run = screen_spec("review").option("dry_run")
    parts.append(_check_html("dry_run", plan.dry_run, dry_run.label))
    parts.append(_hint_html(dry_run))
    preview_lines = masked_env_lines(plan.build_raw_env().values)
    parts.append(f'<pre class="env">{_esc(chr(10).join(preview_lines))}</pre>')
    parts.append(f'<pre class="env">$ {_esc(plan.argv_preview())}</pre>')
    if plan.mode == "uninstall":
        parts.append("<h3>Uninstall confirmation (typed, mirrors the CLI gate)</h3>")
        for index, prompt in enumerate(_confirmation_prompts(plan)):
            parts.append(f"<label>{_esc(prompt)}</label>")
            parts.append(f'<input type="text" name="confirm-line-{index}" value="">')
    parts.append('<p>')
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
        f"<pre class=\"log\">{body}</pre></details>"
    )


def _lane_pairing_html(lanes: Mapping[str, LaneView]) -> str:
    return _lane_panel_html(LANE_PAIR, lanes.get(LANE_PAIR, LaneView()))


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

    parts: list[str] = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{_esc(heading)}</title>",
        f"<style>{_CSS}</style></head><body><main>",
        f"<h1>{_esc(heading)}</h1>",
        '<p class="sub">the same options as the TUI, generated from the same spec '
        "(ADR 0039) — the form talks to the wizard on this machine</p>",
    ]
    if state.flash is not None:
        kind, message = state.flash
        parts.append(f'<div class="flash {kind}">{_esc(message)}</div>')
    parts.append('<form method="post" action="/">')
    parts.append(f'<input type="hidden" name="token" value="{_esc(state.token)}">')
    for screen in SCREEN_SPECS:
        parts.append(f'<section id="screen-{_esc(screen.name)}">')
        parts.append(f"<h2>{_esc(screen.title)}</h2>")
        for spec in screen.options:
            if spec.kind in ("text", "password", "check", "radio"):
                parts.append(_simple_field(plan, spec))
            elif spec.kind == "action":
                hint = HINTS.get(spec.hint, "") if spec.hint else ""
                parts.append(
                    f'<button class="success" name="action" value="pair">{_esc(spec.label)}'
                    "</button>"
                    + (f'<small class="hint">{_esc(hint)}</small>' if hint else "")
                    + _lane_pairing_html(state.lanes)
                )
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
    # claim lane renders under the network screen so the disclosure lands next
    # to the row its button came from (ADR 0037 copy, single-sourced)
    claim_lane = state.lanes.get(LANE_CLAIM, LaneView())
    if claim_lane.state != "idle":
        disclosure = _esc(tailnet_claim.CLAIM_DISCLOSURE)
        panel = _lane_panel_html(LANE_CLAIM, claim_lane)
        parts.append(
            f'<section id="claim-disclosure"><h2>Claim &amp; configure your tailnet</h2>'
            f'<p>{disclosure}</p>{panel}</section>'
        )
    parts.append('<input type="hidden" name="action" value="collect">')
    parts.append('<p><button name="action" value="collect">Validate &amp; refresh</button></p>')
    parts.append("</form>")
    run_view = state.lanes.get(LANE_RUN, LaneView())
    parts.append(_lane_panel_html(LANE_RUN, run_view))
    parts.append(
        "<footer>generated from <code>tui/plan.py</code> SCREEN_SPECS — option parity "
        "with the TUI is enforced by the test suite. Unsaved edits live in this process "
        "only; the env file is written on Save or Save &amp; Run.</footer>"
    )
    parts.append(f"<script>{_JS}</script></main></body></html>")
    return "".join(parts)
