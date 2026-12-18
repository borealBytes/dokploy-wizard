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

## Addendum — the same-day redesign (2026-12-17, operator-drive feedback)

The first live drive of the published page came back as a UX spec, and the
spec is now doctrine for both front-ends (the parity rule survived it
untouched — simple/advanced is a shared *presentation* layer, the flag lives
in the spec, both UIs hide advanced controls, never remove them, so a simple
submit still carries every answer):

- **Simple view by default**, one `Advanced options` checkbox on the mode
  screen reveals the expert knobs (`InstallPlan.advanced` is view state,
  never an env key). The simple page asks: config, update?, which box, root
  domain + admin pair, the pairing button, one network row, packs, people,
  claims, review.
- **Config profiles dropdown** (the operator picked "scan existing
  `.install*.env`" over a profiles dir or live-box reads): `profile_candidates()`
  globs `.install*`/`install*` + `*.env` in the env file's directory and the
  working directory, newest first, by NAME shape only — never a secret scan.
  `load-profile` adopts the file through `InstallPlan.from_env_file` + a new
  `adopt()` (in-place field copy) and **switches the verb to modify** — loading
  a previous config means updating that stack. `new-profile` resets to defaults.
  Nothing on disk is touched by either.
- **The Update checkbox replaces the verb radio in the simple view** (the
  label "Verb" is gone). The advanced radio keeps the engine's verbs with
  modify shown as "update (modify in place)". Precedence, mirrored in
  `webui.form._collect_mode` and `ModeScreen.collect`: the radio wins when it
  names anything beyond install/modify; otherwise the checkbox decides. An
  unchecked checkbox posts NO key, so the page carries a hidden `page_epoch`
  marker — with it, absence means unticked; without it (hand-built bodies)
  the radio answers directly. Installing on a provisioned box stays honest
  through the engine's contamination refusal, and the checkbox hint says so
  rather than hiding the teeth.
- **Identity asks only the root domain** in simple view; stack name and the
  dokploy subdomain are derived and live advanced. The admin pair got the
  copy the operator asked for: *this becomes the password you log into every
  service with*, and the email names itself as the sign-in-everywhere account.
- **Packs**: `DEFAULT_PACKS` is now the day-four set the operator named —
  SeaweedFS, FileX, Gitea, Coder — and the picker renders the spec's
  `choices` order, defaults FIRST (the parity test pins the exact order,
  the labels, and the set-minus-headscale against the pack catalog).
  Matrix/Moodle/DocuSeal ride unticked.
- **Networks deduped**: the private-network quick-shape radio was the rows
  lane answering the same question twice — it is advanced-only now. A hosted
  row renders a "minted on apply — nothing to fill" note and no inputs; a
  joined row's claim button is the simple view's whole interface; every row
  knob (ids, modes, paste-a-key, tags, SSH, add/remove) is advanced.
- **Dry run appears once** — the review checkbox (the action button that
  duplicated it is gone); Save still writes the env file itself.
- **Pairing, the 404 that wasn't**: the printed `oauth2/device/verify` URL is
  cf's own bare consent page (302 → dash, alive). The real bug was the missing
  one-time code, and the code is real output drift: cf CLI 1.0.0-beta.28
  prints the URL bare on its own line, the prompt `and enter the code:` on its
  own line, and the **code on the NEXT line** (measured); the old same-line
  regex silently matched nothing, and the web lane re-logged the link per
  stderr line. `DeviceFlowObserver` is now a line-spanning state machine
  accepting both shapes (inline + next-line, pinned by tests), and the web
  pair lane logs ONE complete consent line via the observer's update callback.
  A "Already approved — mint now" button landed on both front-ends
  (web `pair-recheck`, TUI `PairingScreen(recheck=True)`) for the case where
  consent was granted but the mint never started.
- **Claims became in-page pop-overs, not navigations.** `ClaimHub` grew a pure
  router — `handle(command, path, body) -> (status, html)` — plus an
  `on_outcome(slug, outcome)` callback fired once per slug, and
  `url_for(slug)`; the standalone service and the web installer mount the
  SAME flows through it. The web page mounts the hub at `/gateway/` on the
  installer origin: gateway actions open a `<dialog>` with an iframe, the
  Hub's relative links (`./<slug>/`, form `action=./`) keep the iframe inside
  the prefix, and the outcome callback folds the write-back through
  `claim_gateway.gateway_writeback.apply_outcome_to_plan` — the four
  `CONTABO_API_*` keys map onto plan fields, every other key rides `extra`,
  and the plan's env file gets the same atomic 0600 upsert the published
  gateway does. The dialog's bar offers "Reload config from disk" for the
  published-gateway case. The TUI opens the same hub on loopback
  (`WizardApp.claim_hub` + `GatewayClaimScreen`): browser out, receipts in.
- **The provider claims landed** (ADR 0038's "registrations, not
  architecture"), each VERIFYING with the provider's own answer before any
  write, measured 2026-12-17 against live accounts:
  OpenRouter `GET https://openrouter.ai/api/v1/key` → 200
  `{"data": {"label", "is_provisioning_key", …}}`, foreign key → 401;
  minting via `POST /api/v1/keys` requires the body field **`name`**
  (measured 400 `Invalid request field: name`) and a *provisioning* key —
  ordinary keys answer `is_provisioning_key: false`, so "create new" refuses
  with that named gap rather than guessing. NVIDIA verifies
  `GET {base}/models` on `https://integrate.api.nvidia.com/v1` (200, base
  pinned to `LITELLM_NVIDIA_BASE_URL`, trailing slash normalized); the org
  key-mint API (`api.nvidia.in/nim-iam/...`) rides the portal's interactive
  JWT, not the bearer shape — verify/paste only, gap stated on the receipt.
  OpenCode Zen `GET https://opencode.ai/zen/v1/models` → 200 (the
  `/api/zen/...` guess 404s), receipt counts the models the key can see.
  Write-back keys: `LITELLM_OPENROUTER_API_KEY`, `LITELLM_NVIDIA_API_KEY`
  (+`_BASE_URL`), `LITELLM_OPENCODE_GO_API_KEY` — the same names the env
  files already carry, so a claimed key re-emits on every later pass.
- **`claim-gateway --check` stays offline-capable**: `DEFAULT_PROVIDERS` is
  still `("contabo",)`; the extra slugs in `OVERLAY_PROVIDERS` are only
  constructed when an operator opens an overlay, and every provider HTTP
  happens inside a flow handler behind a `http` seam the tests fake.
- **The Tailscale claim did not move in-page, and cannot**: the sign-in that
  bounced the operator was login.tailscale.com's own session (its console
  forbids framing — X-Frame-Options), not our page losing state; that lane
  stays a window on the operator's machine with receipts in the log lane.
  The Contabo claim + second-user invite is part of the default flow (the
  ops section's first control in simple view), and the hint tells the truth
  about ordering: the overlay drives the SAVED config, so Save first if you
  just pasted credentials.
- Parity machinery updated to the new kinds: `NON_COLLECTING_KINDS =
  {action, review, profiles}`; `check-mode` writes the same `mode` attribute
  its radio twin owns; the mode screen's collect set gained `advanced`; the
  web page's control-existence test now walks `actions` per action option and
  pins the `update_mode` checkbox, the `profile` select, and both
  load/new buttons.

## Addendum — 2026-12-17 (gate-bounce recovery: the page never loses an answer)

The operator's first drive through `--publish` ended on a bare **"Unauthorized"**
after clicking *Load selected config*. Diagnosis (full measurements in ADR 0038's
same-day addendum): the protected quick tunnel's PIN session lapses within
seconds of login (upstream `cloudflare/cloudflared#1752`), and while a GET
re-challenges politely, an unauthenticated POST gets a bare 401 with no redirect
— so the first click after the session ages out bounced to the edge's plain-text
page. Loopback reproduction against the real env neighbourhood loaded all four
configs fine; our lane was never the bug.

Shipped on the page side (`render.py`/`server.py`, same commit):

* **Fetch-routed submits.** Every installer submit goes through `fetch` instead
  of native navigation; the PRG is replaced by a post-success `location` hop.
  A bounce is recognised precisely — bare 401, cross-origin redirect, or a fetch
  network error; our own 4xx pages (token gate, Host gate) are never treated as
  bounces and never clear the draft.
* **Draft + pending in `sessionStorage`.** Answers are stashed on every submit
  (tab-scoped, never persisted) and restored on the next page load — before the
  advanced toggle is applied, so the simple/advanced view comes back as left.
  The clicked action is re-posted **once** automatically right after the re-PIN
  (token re-stamped from the live page, so a restarted server cannot pin a stale
  token in); a second bounce degrades to a note naming the button to click,
  never to lost input.
* **Keep-warm ping.** The page pings `GET /api/keepalive` (tiny JSON, loopback
  or tunnel Host gate, no token) every 45 s while open — some slide-on-activity
  sessions never expire under it, and it costs nothing where they do.
* **Pinned by tests** (webui lanes file): markers ship in the document, the
  keepalive contract, and the 401-reservation rule — the wizard answers 403 to
  a stale token, so any 401 the operator sees is the gate, and the page's
  bounce test stays honest.

**Second pass, same day (the operator's own words: “I'm not doing that
again”).** The first drive proved the diagnosis: the recovery lane worked
(nothing was lost, the click re-posted) but it still yanked the tab to the
PIN page mid-form. The PIN now never touches the page — the challenge opens
in a small popup named `dw-repin`, posts `dw-pinned` back, and the click
replays on the untouched form; a gate challenge landing *inside* the claim
dialog (the iframe's GET or the hub's POST hit a dead session) surfaces the
same bar instead of the edge's bare text inside the pop-over. The dialog grew
to the ~90% screen (90vh) the operator described. The keep-warm ping tightened
to 30 s and now reports — any failed ping raises the bar, never a surprise
reload mid-typing.

The TUI is unaffected (no edge in the lane). When a durable published link is
the requirement, `--host` named mode remains the answer: the account's Access
session outlives a form fill there, and none of this machinery is load-bearing
on loopback.

### Addendum (2026-12-18): the first real browser found the first-wins bug

Both front-ends had only ever been driven by test harnesses that post one
`action` field per request. A real browser does not: the form carries a
trailing hidden `action=collect` (the Validate-&-refresh default), and a
native submit posts BOTH that hidden value and the clicked button's value —
with the submitter's entry appended last, per the form-default construction
order in the HTML spec. `apply_form` read `values[0]`, so every real-browser
Save/Run/row-button click resolved to `collect`: 303 back, page re-rendered,
plan quietly rewritten, and nothing ever written to disk. The measured tell
on the codespace drive: POST answered 303, no flash rendered, and the export
bundle stayed at the two-entry baseline forever. `apply_form` now reads the
LAST `action` entry (the submitter wins, spec-guaranteed position); a
single-value post behaves exactly as before, so the draft-replay lane and
every existing test stand. Regression pinned in
`tests/unit/test_webui_form.py`. The unit tests could not catch this because
they encoded their own form discipline — the browser was the missing test.

## Addendum — 2026-12-18: the fetch lane was eating its own receipts

The codespace drive caught a flaw the published-tunnel drive could not see:
`wireInstaller`'s fetch POST follows the PRG 303 **inside fetch**, and the
redirected page — the one carrying the one-shot flash ("wrote .install.env
(0600)", the validation list, the dry-run artifact) — is discarded unread.
Every button click looked silently ignored, and a Save refused by
validation looked identical to one that never reached the server. Fix,
found via the X-DW-Fetch header: the fetch lane now answers
`{"redirect": "/", "flash": {"kind","message"} | null}` (200, JSON, flash
consumed server-side so nothing re-renders it), and the page re-stashes it
under `dw-flash-once` and paints it once after the reload — same one-shot
doctrine, now client-side, same draft-restore semantics, native (no-fetch)
submits unchanged. Three regression tests + a JS pin; discovered while
driving ADR 0040's box (the banner's `?ew=true` finding is recorded there,
correction 3).

### Same-day correction: the action read is PRECEDENCE, not position

The addendum above (and the drive before it) reasoned that the spec appends
the submitter's entry last and "fixed" first-wins into last-wins. The live
box then showed a Save click still resolving to a silent collect: Chromium
lists the clicked button's entry at its **document position** (the
"append submitter" step only covers a submitter with no listed entry — a
rendered submit button is listed in the tree walk, and our hidden
`action=collect` default sat AFTER every button, so the posted pairs read
`[save, collect]`). Neither first-wins nor last-wins is layout-safe.
`apply_form` now resolves by PRECEDENCE: any concrete verb beats the
`collect` default; among concrete verbs the last wins — and `render.py`
moves the hidden default to the top of the form (position pin in
test_webui_server). Two tests pin both orders plus the double-collect
refresh case. The fetch-lane flash fix above stands independent of this.

**12-18 second drive — the redirect carries an anchor, and the pair buttons
tell the truth.** Two operator-visible fixes from the same session. (1) A
`pair` click PRG'd to `/`, dumping the page at the top while the consent link
streamed into the Cloudflare section's log lane **below the fold** — the flow
looked dead. `form.redirect_for(action)` now names the landing spot for every
lane-backed action (`pair`/`pair-recheck` → `#screen-cloudflare`, run/status →
`#screen-review`, `claim-*` → `#screen-network`); the native 303 Location and
the fetch lane's JSON `redirect` field both carry it, and the page follows it.
Plain writes keep the top-of-page landing where the flash lives. (2) The
pairing copy promised a manual recheck step that the happy path doesn't need:
once consent lands, the running pass mints the token **by itself** (the recheck
button exists only for a pass whose approval arrived after the flow's own 5-min
cap or a page reload). Both UIs now read "Sign in with Cloudflare (one-time
code)" / "Approved already? Finish the mint", the note says approval finishes
the mint automatically, and the hint carries the same truth — pinned by a
keyword pin in `test_tui_hints`.

## Addendum (2026-12-18) — the anchor redirect must RELOAD (the Pair "nothing happens")

The anchor addendum above shipped a real bug the same day's drive caught:
assigning `location.href` to a same-page target with a hash is a
**same-document navigation** — Chromium scrolls, it does NOT reload, and
the reload is precisely what paints the one-shot flash and starts the lane
pollers. Pair answered 303→`#cloudflare`, the fetch lane assigned the URL,
the page didn't move (already there), and the consent line arrived to no
listener — "nothing happens." The page gained a `goTo()` helper: a
same-origin/same-path target becomes hash-set + explicit
`location.reload()`, anything else navigates; both fetch lanes (submit +
pending retry) route through it, pinned by the JS pin
(`location.reload()`, two `goTo(to);` call sites).
