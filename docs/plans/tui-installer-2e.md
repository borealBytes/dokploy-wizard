# TUI 2E installer/modifier — plan of record

Captured 2026-12-15. A first-class **terminal user interface** that turns the
wizard's env-file + remote-helper surface into a guided, keyboard-driven app:
ask the operator the key questions (telling them *where to get each answer*),
mint the Cloudflare credential through a click-and-come-back device flow, let
them pick packs and seed collaborators, write a real `.install.env`, and then
run install / proof / modify / upgrade / snapshot — **everything
`dokploy-wizard-remote` can do, in a nice 2E.**

Status: **implemented (v1)** — see the build addendum at the bottom.
Originally **design**, captured the same day it landed. Implementation
shipped as ADR 0035 (new optional runtime dependency + a new surface). This file cites ADR numbers instead of restating
their reasoning; it is the execution plan, not the decision record.

## What "first-class" means here (and what it is not)

- **Real 2E, not a prettier `input()`.** Multi-screen, keyboard + mouse, a
  progress pane that streams the actual remote run, validation before you can
  continue, and a review screen that shows the exact `.install.env` and command
  before anything mutates the box.
- **It drives the existing engine, it is not a second one.** The screens only
  *build the env mapping and call the same code paths the CLI already uses*
  (`run_install_flow` locally; the `remote.py` verbs over SSH). No logic forks.
  If a behavior exists in `install --env-file`/`proof`/`modify`, the TUI gets it
  for free by assembling the same `RawEnvInput` and the same connection args.
- **Opt-in dependency, graceful absence.** The box installs the *same* wheel, so
  the TUI framework is an **extra** (`pip install dokploy-wizard[tui]`), never a
  hard requirement. `dokploy-wizard tui` without it prints the one-line install
  hint and the existing plain `install` guided flow keeps working exactly as
  today. The TUI is a laptop-side front-end; the box always runs
  `--non-interactive` and never needs it.
- **Parity is the contract.** For every `remote.py` verb there is a TUI path or
  an explicit "not yet, here's the command" — see the parity table. A verb that
  the helper has but the TUI hides is a bug to file, not a design choice.

## Decision: Textual (the extra), not curses/urwid/blessed/prompt-toolkit

Researched 2026-12-15 against current (2026) practice. The landscape:

| Library | Type | Why not / why |
|---|---|---|
| **Textual** (+ Rich) | app framework, CSS-styled, reactive, async workers, first-class `Pilot` tests | **chosen** — the only Python option with layout, theming, live workers, and a testing story strong enough for CI; dark/light + `$primary/$error/$success` palette out of the box |
| prompt-toolkit | line/REPL toolkit | right for a one-line prompt, wrong for a multi-pane app with a log pane |
| urwid | mature widget toolkit | callback model, hand-rolled styling; more code for less polish |
| blessed / raw ANSI | terminal primitives | we'd rebuild layout + theming by hand (this is where the current prompts live) |

Textual's async `Worker` is what makes the **streaming install log** natural
(`run_worker(...)` tailing the remote progress reporter into a `Log`), and its
`Input`/`Checkbox`/`RadioButton`/`Select` cover the form screens without custom
widgets. The `.tcss` stylesheet keeps the wizard's look consistent and tweakable
in one file.

Cost, honestly: a runtime dep (textual → rich → platformdirs/linkify/tree-sitter
for markdown, the usual tree). Mitigated by **optional extra**; core wheel stays
paramiko/bcrypt/pexpect only.

## Screen flow

The happy path (install on a fresh box). Each screen owns a slice of the
shared `InstallPlan`; `Next` runs that slice's validators, and a red border
with the reason blocks advance (never a silent allow).

```mermaid
flowchart LR
    Mode["1 · Mode<br/>install · modify · upgrade<br/>snapshot · inspect · uninstall"]
    Conn["2 · Target box<br/>IP · user · password/key<br/>(remote modes)"]
    CF["3 · Cloudflare<br/>token · device-mint · none<br/>pairing screen (URL+code)"]
    Core["4 · Identity<br/>root domain · stack<br/>dokploy subdomain/admin"]
    Net["5 · Private network<br/>headscale · tailscale · none"]
    Packs["6 · Packs<br/>checkboxes, defaults on<br/>(casdoor/litellm locked-on)"]
    Collab["7 · Collaborators<br/>add users + passwords<br/>(ADR 0016 roster keys)"]
    Ops["8 · Optional ops<br/>Contabo snapshots · AI keys<br/>alert email"]
    Review["9 · Review<br/>the .install.env + command<br/>Edit jumps back"]
    Run["10 · Run<br/>live progress → result"]
    Mode --> Conn --> CF --> Core --> Net --> Packs --> Collab --> Ops --> Review --> Run
    Run -. modify/upgrade skip 1-2, read state .-> Mode
```

Local install (no remote box) collapses screen 2 away and runs the flow
in-process with the same screens 3–10.

### The "where do I get it" discipline

Every field carries a one-line provenance hint under it (Textual `Input`
description / a tooltip on the row), never a naked prompt. The canonical set:

| Field | Hint shown |
|---|---|
| Cloudflare API token | *Dash → My Profile → API Tokens → Create, Zone·DNS·Edit — or let me mint one next screen* |
| Root domain | *the zone in your Cloudflare account, e.g. `example.com` — the wizard creates every record* |
| Box IP | *your VPS provider's IPv4 for this host (`VPS_HOST`); :22/:80/:443 must be reachable* |
| Root password | *only until first login flips SSH to key-only (ADR 0030); the key is saved beside your env file* |
| Dokploy admin email/password | *the control-plane login; password is used once to sign in and mint the API key, then lives in state* |
| Tailscale auth key | *Tailscale admin → Keys, reusable + the tags you want this host to carry* |
| AI provider key | *optional — LiteLLM can install with no upstream; add a key later with `modify`* |
| Contabo client id/secret + sub-user | *the panel's API client pair + a dedicated sub-user (ADR 0034); the instance is auto-discovered, no id to type* |
| `CODER_COLLABORATOR_PASSWORD_<login>` | *seeded at create-time for named people (ADR 0016); blank = the stack password; only declared people are drift-aligned* |

### The Cloudflare pairing screen (screen 3, "mint it for me")

The exact interaction the ask calls for — pop the link, let them do it in a
browser, come back, hit Enter — built on the ADR 0029 B5 device lane
(`cf auth login --device --no-browser --force --scopes …`, URL+code on stderr,
CLI caps at 300 s):

1. TUI spawns the device login in a worker; a panel renders
   **https://dash.cloudflare.com/oauth2/device/verify** (as a clickable OSC-8
   hyperlink where supported) and the **one-time code**, big and copyable.
2. A short, boxed reminder: *"on the consent screen, keep **API Tokens Write**
   ticked under Sensitive scopes — unchecking it 403s the mint."* (this is the
   one checkbox deployment.md documents and screenshots).
3. It **waits for Enter** (re-poll / "still waiting, n s left" state), then
   verifies the mint through `cf user tokens verify` before advancing. On a
   timeout or an un-ticked consent it re-offers: retry the flow, paste a
   hand-made token, or skip Cloudflare (DNS-by-hand) and converge records on the
   next `modify`.
4. A hand-made token lane sits beside it (paste a `cfut_`/API token + optional
   account/zone id; both are auto-resolved from the zone payload — ADR 0029
   addendum — so only the token is truly required).

The TUI reuses `cf_bootstrap` (its `CfCli` + `session_can_mint`/`mint_zone_wizard_token`)
rather than re-implementing the CLI dance, so the state-token-mints-once and
outranks-env posture is identical to the headless path.

### Pack picker (screen 6)

Checkboxes seeded from `packs/catalog.py`, **defaults preselected to the shipped
set**, with a lock on the always-on core so the operator sees what they cannot
turn off:

| Control | Initial state | Note |
|---|---|---|
| Casdoor (front door) | 🔒 on | shared core, `CASDOOR_ENABLED=0` only via edit |
| LiteLLM (AI gateway) | 🔒 on | shared core (provider keys optional, screen 8) |
| SeaweedFS (object storage) | ☑ on | Gitea/FileX ride its bucket (dependency expansion) |
| Coder (workspaces) | ☑ on | needs Postgres (shared core) |
| Gitea (git + identity) | ☑ on | rides SeaweedFS |
| Headscale (self-hosted tailnet) | ☐ off | shown; mutually informed by screen 5's private-network choice |
| Matrix | ☐ off | |
| Moodle | ☐ off | |
| DocuSeal | ☐ off | |
| FileX | ☐ off | needs SeaweedFS (auto-selects it) |

Each row expands (`→`) to the subdomain it will publish (default `name.<root>`,
overridable inline via the `*_SUBDOMAIN` keys) and its extra requirements, so a
pack that needs a key the operator hasn't given can surface a
"you'll be prompted for X" badge instead of a late failure. Toggles map to
`PACKS` (CSV of selected catalog names) plus the `ENABLE_*=false` hard-disables,
exactly what `apply_prompt_selection` produces — reused, not re-derived.

### Collaborators (screen 7)

A repeatable add-row list (login + optional password + optional
email/role note) that writes `CODER_COLLABORATOR_PASSWORD_<LOGIN>` per person
(login upper-cased, `-`→`_`, per ADR 0016's env-key rules). "Seed with the stack
password" leaves the value empty (the declared-or-stack-password rule). The
screen is where "set up extra users at the beginning" lives; on `modify` it reads
the current roster and shows drift, matching `sync-identities`.

### Review + Run (screens 9–10)

- **Review** renders the would-be `.install.env` (secrets masked to length +
  shape, `dw-<32 hex>` style, per the repo's PII rule) and the exact command,
  and every line is an `Edit` jump back to its screen. It states, in plain
  terms, what will be created (hostnames it will add to the zone; that existing
  unrelated records are left alone — the ADR 0029 zone-etiquette table).
- **Run** calls the same entry point the CLI does. For remote modes it opens the
  `remote.py` session and pumps the `_RemoteProgressReporter` lines
  (already password/env-redacted) into a `Log` widget with an elapsed-time
  header and a **do-not-close** note (*"10–20 min cold; the progress lines mean
  it's healthy, not stuck"*). On finish it prints the service-URL list (the
  helper's `_resolve_expected_service_url_links`), the key-only-SSH transition,
  and the env file path it wrote.

## Parity table (the acceptance checklist)

| `remote.py` verb | TUI path | Notes |
|---|---|---|
| `install` | ✅ Run (mode=install) | fresh box, password→key lane shown |
| `proof` | ✅ Run, "verify after install" toggle | service verification + optional strict-idempotency second pass |
| `modify` | ✅ Mode=modify | convergence-first; noop answer rendered as-is; `--force-phase` a picker |
| `upgrade` | ✅ Mode=upgrade | `--check` read-only view; gated `--litellm/--casdoor` bump with a typed confirm-file equivalent; `--refresh-pins` |
| `snapshot --status/--now` | ✅ Mode=snapshot | roster + plan cap + prune preview |
| `verify-jail` | ✅ button on the post-run/snapshot screens | live ban proof, receipts into the log |
| `security` | ✅ Mode=security (or a "posture" tab) | pretty table over the read-only dump |
| `sync-identities` | ✅ from the Collaborators screen | run the identity lanes standalone |
| `inspect-state` | ✅ Mode=inspect | structured view of the collected state |
| `uninstall` | ✅ Mode=uninstall | the **typed** multi-line destroy/retain confirmation reproduced, not softened; shows the ledger the teardown will honor |

Auth transport parity: the ADR 0030 ladder (deploy key beside the env file,
`<env-stem>.ssh_ed25519`, password fallback only until the key exists) is reused
verbatim — the TUI never invents its own SSH handling.

## Testability (no untested UI)

Textual's `Pilot` runs headless, so CI drives the screens without a terminal:

- `screens/` logic unit tests via `run_test()`: `pilot.click` through a happy
  install, assert the produced `InstallPlan` env mapping equals a golden dict
  (keys, `PACKS`, roster, masked secret shapes — never verbatim secrets).
- a **parity test**: given the same answers, the TUI's `InstallPlan.build_env()`
  and a hand-written `.install.env` resolve to the same `RawEnvInput` after
  `parse`+`apply_prompt_selection` (the contract "the TUI is just an env builder"
  enforced in code).
- CF pairing: worker + `--no-browser` mocked at the `CfCli` seam (the same seam
  the existing `cf_bootstrap` tests already stub), assert URL/code render and the
  un-ticked-consent/timeout branches re-offer the three choices.
- Dev-only deps grow by `textual` + `pytest-asyncio` (asyncio_mode=auto); runtime
  core stays paramiko/bcrypt/pexpect; `textual` rides the `tui` extra.

## Build order (small, independently-shippable commits)

1. **ADR 0035** + the `tui` extra in `pyproject.toml` + a `tui` subcommand that
   errors politely with no framework. (No behavior change to existing paths.)
2. `InstallPlan` (the shared, framework-free env-builder model) + parity test vs
   a golden env file. Pure logic, no UI.
3. Textual app shell: App + CSS + the mode/target/identity screens + review,
   driven by `Pilot`. Static run (prints the env + command, doesn't execute).
4. Pack picker + collaborators (wire to `apply_prompt_selection` + the ADR 0016
   key encoding) + their Pilot tests.
5. Cloudflare pairing screen over the `cf_bootstrap` seam + its branches.
6. Run: local `run_install_flow` in a worker; then the remote verbs + progress
   streaming. Modify/upgrade/snapshot/inspect/uninstall modes.
7. Polish: OSC-8 links, secret-shape masking on review, a "paste env file to
   modify" fast path, docs/TOUR + README pointers, and a screenshot added to the
   tour (a `terminal:` playbook shot of the TUI).

## Open questions (for the operator, before build)

- **Default landing verb.** Bare `dokploy-wizard` (and bare `-remote`) opens the
  TUI when stdout is a TTY and `textual` is installed, else the current help?
- **Local vs remote-first.** The ask leads with the remote-helper parity (laptop
  → fresh VPS), so remote-first with local install as a mode; confirm that's the
  priority for screen ordering.
- **Scope of v1.** Ship install+proof+modify+upgrade+snapshot+uninstall
  together, or install/modify/proof first and the ops verbs as a fast follow?
- **`pexpect` today** already exists (used by the remote PTY for the live device
  flow). The TUI's own device-mint can reuse it or the `cf_bootstrap`
  no-browser seam — pick one to avoid two PTY paths.

## Build addendum (2026-12-15): v1 landed

The plan's build-order steps 1–6 shipped as one commit — the shell was only
coherent as a whole tree. `dokploy-wizard tui`:
mode → target → identity → cloudflare → network → packs → collaborators →
ops → review, plus the pairing modal, the typed-uninstall modal, and a
streaming Run screen that drives `remote.main` (remote lane) or
`run_install_flow` (local install) — the engine's own entry points, not a
re-implementation. The parity table is enforced in code:
`tests/unit/test_tui_plan.py` asserts `build_raw_env()` equals the guided
flow's env shape, hydration keeps unmodeled keys verbatim, and
`remote_argv()` matches the helper's verbs; `tests/unit/test_tui_app.py`
drives every screen headless (Pilot), including the device-flow stderr parse
and the uninstall gate end to end.

Follow-ups, unchanged from the table: `upgrade` (pin report + confirm-file
step), `verify-jail`, `security`, `sync-identities`, and `inspect-state` as
TUI fast-lanes. Two Textual traps measured on the build, recorded so the
next rider skips them: `RadioSet` exposes `pressed_button` (not
`active_button`), and `[link=https://…]` markup needs the URL quoted — an
unquoted `:` raises `MarkupError` at render.
