# 0039. Web installer as the TUI's parity twin, generated from SCREEN_SPECS

Date: 2026-12-17
Status: Accepted
Relates to: [0035](0035-tui-2e-installer.md) (the env-builder doctrine this extends), [0036](0036-multi-tailnet-model.md) (the policy-knob carry promise kept here), [0038](0038-claim-gateway-vendored-cf-pin.md) (the cf-pin gateway `--publish` reuses), [0037](0037-tailnet-claim-and-configure-lane.md) (the claim disclosure this single-sources), [0030](0030-ssh-key-ladder.md), [0029](0029-cloudflare-dns-only-edge.md) (the device-pairing seam this shares)

## Context

The TUI (ADR 0035) proved the plan-first shape: screens are a front-end over
`InstallPlan`, never a second engine. The operator asked for the same installer
in a browser — "same exact options, one-to-one, so updates stay synced" — and
to surface it through the ADR 0038 gateway: one PIN-gated link, install from
anywhere. "One-to-one" is only real if a test enforces it; a prose rule rots
the first time a field is added to one front-end and not the other.

## Decision

**The option surface is data.** `tui/plan.py` gains `SCREEN_SPECS`: nine
`ScreenSpec`s in wizard order, each carrying its title and its `OptionSpec`s —
label, control kind, choices (+ display labels), hint key, owned actions, and
for composite widgets the row-field specs (tailnet rows, the collaborator
roster) and the carried-but-unrendered attributes (`ssh_users`, `policy_json`).
The Textual screens now build their widgets **from the specs** (labels, radio
choices, hints — `HintInput.from_spec`, `_radio_from_spec`, `_hint_option`),
and the web page is **generated from** the same list. Neither front-end owns a
question the other cannot ask.

**The parity test is the rule.** `tests/unit/test_webui_parity.py` enforces it
in three directions: (1) an AST walk of `app.py` extracts, per screen, every
`InstallPlan` attribute its `collect()` actually writes (`self.plan.x =`,
`self.plan.set_tailnets(...)`, `setattr(self.plan, "<literal>", …)`) and
asserts it equals that screen's spec keys — add a widget that writes a new
attribute without a spec, or a spec the screen never collects, and CI fails;
(2) the rendered web page must carry a control for every spec key — by form
name, with row-scoped names identical to the TUI widget ids
(`tailnet{index}id` … `tailnet{index}ssh`), every catalog pack as `pack-<name>`,
the roster inputs, the add/remove/claim actions; (3) the same answers through
the web collect lane must produce byte-identical `env_lines()` to the same
answers hand-set on the plan (the TUI's contract), and no secret value may
ever appear in the rendered HTML — only shapes from `masked_env_lines`, which
moved from `tui/app.py` into `tui/plan.py` so both UIs share the masking rule.

**The web front-end is stdlib-only.** `webui/` adds no dependency: one page,
one POST endpoint, Post/Redirect/Get (refresh cannot repost a verb — first
submit wins, same rule as the claim hub). Long lanes (Run, status, device
pairing, tailnet claim) execute on worker threads feeding log lanes the page
polls at `GET /api/log?lane=…&since=N`; **no SSE** — quick tunnels were
measured to buffer responses (ADR 0038), so a 1-second poll is the transport.
Secrets render as password inputs with never a value echoed, blank = keep the
hydrated value verbatim (every TUI collect rule mirrored, including
`root_domain` lowercasing, the default fallbacks, and the pack set rebuilding
with `headscale` riding the hosted row rather than a checkbox).

**Collect semantics match at the edges too.** The network radio keeps its ADR
0036 preset semantics on the web: a changed radio in a POST reseeds the rows
and carries the typed credentials from the matching-mode prior row — and the
carry now includes `ssh_users`/`policy_json`, which the TUI's `_read_rows`
also carries by index again. The 0036 promise ("a TUI re-save never silently
drops policy knobs") had quietly stopped being true the moment rows grew
widgets; the parity contract caught it, and the same rule now holds in both
front-ends (addendum on 0036).

**Verbs run through the engine's doors, unchanged.** The Run lane calls
`remote.main(plan.remote_argv())` / `run_install_flow(...)` exactly as the TUI
RunScreen does; the inspect-state status pass rides after install/proof/modify
success; uninstall keeps the typed confirmation validated by
`collect_confirmation_lines` — the CLI's own loader — before anything runs.
Dry run writes the same timestamped artifact with a UI-provenance suffix
(`install-<domain>-<stamp>-web.env` vs `-tui.env`): `dry_run_env_path` gained
a `source` parameter, defaulted to keep the TUI byte-stable.

**`dokploy-wizard web` serves loopback; `--publish` borrows the gateway.**
`claim_gateway.cfpin.publish` + `probe_gate` are reused as-is: same vendored
checksum-pinned cf-pin, same one-time PIN to `CLAIM_GATEWAY_EMAIL` →
`WIZARD_ALERT_EMAIL`, same measured caveats (429 cooldown between publishes,
URL rotates on every restart, fresh hostnames can take ~10 min to resolve at
the edge). A 200 at the gate means unauthenticated and refuses to call it
ready. Before the tunnel: the server answers only loopback `Host` headers,
and every POST must carry the process token — a DNS-rebinding form while the
quick URL sits in an inbox. Pairing (Cloudflare device flow) and the tailnet
claim lane run on the operator's machine — the server IS the operator's
machine — with the same `DeviceFlowObserver` (extracted from the TUI, regexes
and all) and the claim disclosure single-sourced into
`tailscale/claim.py::CLAIM_DISCLOSURE`, rendered markup-free in the TUI and
HTML-escaped on the web.

## Consequences

- The web installer cannot drift from the TUI unnoticed: the rule is a test
  file, not a paragraph, and it fails in both directions.
- One more shared surface lives in `tui/plan.py` (specs, masking) and two new
  shared seams (`cf_pairing.py`, `CLAIM_DISCLOSURE`); the TUI got slightly
  thinner, not fatter.
- The web lane is one-operator, in-process state by design — no session
  store, no cookies, no history. Multiple tabs race each other's collects;
  the PRG + token keep that honest (403 on stale tokens, not silent mixes).
- Deferred: re-shooting the gallery (ADR 0031) with a browser capture of the
  page; a TUI button for the claim-gateway lane itself; the OpenRouter/NVIDIA
  provider adapters (ADR 0038) are untouched by this slice.
