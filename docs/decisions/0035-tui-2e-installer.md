# 0035 — First-class TUI 2E installer (Textual, opt-in extra)

- **Status:** Accepted (2026-12-15)
- **Date:** 2026-12-15
- **Amends:** —
- **Relates to:** 0030 (the key-lane the Run screen rides unchanged), 0029 B5 (the cf-CLI device flow the pairing screen surfaces), 0016 (the collaborator roster the picker writes), 0034 (four Contabo keys — nothing to type for the instance), 0027 (CLI-first — the Run screen drives `remote.main`, not a re-implementation)

## Context

The env file + remote helper is the complete surface, but the 2E is a text
file and a flag list. A new operator must read deployment.md to learn which
of ~50 keys matter, the guided `input()` flow asks bare prompts with no
where-to-get-it hints, its pack questions cover only four packs, it has no
collaborator screen, and the Cloudflare pairing (ADR 0029 B5) is a blocking
CLI print the operator has to notice. The operator asked for a first-class
terminal UI: one that asks the key questions, says where every key comes
from, pops the pairing link and waits, writes a real `.install.env`, and can
do everything `dokploy-wizard-remote` can do.

Researched the 2026 Python-TUI landscape: prompt-toolkit is the right tool
for a line prompt, not a multi-pane app; urwid predates async and styling;
blessed is raw ANSI. **Textual** (the rich-based app framework) is the only
Python option with real layout + theming + async workers (a streaming
install log is `run_worker` + a `Log`) + a headless test harness (`Pilot`)
that keeps the UI in CI rather than excused from it.

## Decision

A `dokploy-wizard tui` subcommand running a Textual app, shipped as an
**optional `[tui]` extra** — and a strict rule that the TUI is an
**env-builder and driver over the existing engine, never a second one**:

- The screens only ever mutate a framework-free `InstallPlan`
  (`tui/plan.py`) and call the code the CLI already calls:
  `apply_prompt_selection` for the pack result, the `_write_reusable_env_file`
  shape for the env file, and `remote.main(argv)` for every remote verb.
  A parity test asserts the plan's `build_raw_env()` equals a golden
  `parse_env_file()` of the same answers — the "no second implementation"
  rule is enforced in code, not in review comments.
- **Optional extra, not a core dependency.** The box installs the same wheel
  and always runs `--non-interactive`; it never imports textual. Core
  dependencies stay bcrypt/paramiko/pexpect. `dokploy-wizard tui` without
  the extra prints the one-line install hint and exits 2; the plain guided
  flow is untouched and stays the scripted path.
- **Remote-first, everyday verbs first** (operator's call): install, proof,
  modify, snapshot, uninstall land first; upgrade, verify-jail, security,
  sync-identities, and inspect-state follow in the same build.
- **One Cloudflare device-mint path.** The pairing screen injects a custom
  `device_run_fn` into `CfCli` (the seam `cf_bootstrap` already exists to
  take) so the URL + one-time code render in a widget as the CLI polls, and
  the mint reuses `session_can_mint`/`mint_zone_wizard_token` verbatim. No
  pexpect, no second PTY stack.
- The env file remains the source of truth: the TUI writes a real
  `.install.env` (0600) and hands it to the same lanes, so post-TUI
  operator workflows (reruns with a text editor, `inspect-state`) are
  unchanged. Hydrating an existing env file back into the plan carries
  every unknown key verbatim in `extra` — the modifier cannot silently
  drop keys it does not model.

## Consequences

- One optional runtime dependency (textual → rich and friends) gated behind
  an extra; dev installs it so the Pilot tests run in the normal suite.
- The TUI's look is CSS-in-one-file and its behavior is screen-level unit
  tests; a Textual API bump is contained to `tui/app.py` (plan.py is UI-free).
- Uninstall confirmation keeps its teeth: the Run screen reproduces the
  typed confirmation and the confirm-file gate rather than softening it
  into an OK button.
- Parity with the remote helper is a tracked checklist (the plan doc's
  table), so a verb the helper gains and the TUI hides is a visible gap.

Full design, screen flow, hint table, build order, and the parity checklist:
[`docs/plans/tui-installer-2e.md`](../plans/tui-installer-2e.md).

## Addendum (2026-12-15, build day): dry-run artifact, the status pass, and the both-lane shape

Three things the first real drives surfaced, landed the same day:

- **Dry-run artifact.** The review screen's dry-run checkbox writes
  `install-<domain>-<UTC timestamp>-tui.env` (0600, header comment naming the
  run) beside the env path and executes nothing. The name itself is the
  provenance: domain, timestamp, and TUI origin, so a directory of candidate
  envs stays legible and the live `.install.env` is never clobbered by an
  experiment.
- **Status pass.** Success on install/proof/modify leads into a read-only
  `inspect-state` pass — remote lane through `remote.main`, local through
  `cli.main` — rendering the applied roster (packs, every hostname as a URL,
  the control-plane login, drift if any) straight into the same log, plus a
  re-runnable *Show box status* button. The operator sees what the box **is**
  after the verb, not what the plan hoped; after a teardown the pass reports
  "no persisted state to read" as the polite non-failure it is.
- **Both-lane shape.** The engine accepts `ENABLE_HEADSCALE` and
  `ENABLE_TAILSCALE` true at once (the reference box runs both), but the
  single-choice private-network model would have silently dropped one on any
  modifier re-emit. The radio gained the honest fourth label —
  *headscale + tailscale* — parsed from such env files and re-emitted intact.
  A modifier that cannot represent a state loses it silently; this one now
  says it out loud.

## Addendum (2026-12-16, from-zero proof): the TUI installed a blank box and filmed itself

The reference box's reinstalled twin (bare ubuntu-24.04 via the public Contabo
API, deploy key pre-registered as an ssh-key secret) was taken to a converged
stack by the REAL app: headless Textual Pilot, `InstallPlan` hydrated from the
live env, the genuine RunScreen, `remote.main proof` underneath, and the screen
exported to SVG every 15 seconds — 57 frames, assembled into
`screenshots/tui/tui-proof-install.{gif,mp4}`.

Measured: ~22-minute cold install to exit 0 (pulls dominate); the follow-up
modify converged in 40s; 7 packs + shared core, 18 containers healthy, every
published hostname live (200/302). The TUI's env rewrite round-tripped the live
0600 file with every key intact.

A from-zero pass is where fresh-host bugs go to die, and it killed two: the
cage-parent miss (ADR 0033 addendum) and the Moodle first-boot source-copy race
— the entrypoint fills the docroot while the wizard is already talking to the
container, `admin/cli/` lands before `lib/` in copy order, so `install.php` can
exist and still die on a half-copied require, leaving partial tables plus the
upgrade lock. The lane now gates on a settled, complete tree (two identical
require-probes) and retries once from a clean slate on race signatures (schema,
config.php, dataroot — the exact manual ladder that measured RC=0 the first
time). The key-lane gap it also caught (password disabled mid-pass, key fetched
only on success) is fixed in ADR 0030's same-day addendum.

Two inspection items classified benign: headscale is absent BY DESIGN (the pack
rides the private-network answer; the tailscale choice skips it, and the legacy
`PACKS` line naming it was rewritten out); the 12-entry drift roster after the
first inspect is Dokploy's task-hash runtime-name churn — label-backed,
uninstall-safe, cosmetic ledger freshness.

## Addendum — 2026-12-16 (multi-tailnet rows, ADR 0036)

The network screen's single tailscale field group was replaced by the ADR
0036 row list: the four-way radio stays as a **preset selector** and the
rows are truth. Hydration turns a legacy `TAILSCALE_*` block *and* the pack
flags into rows so re-running the TUI over a live box rewrites it onto the
list model without dropping a network; the writer emits `TAILNETS=` plus the
per-net keys and always pops the legacy block. The pilot happy path now
writes the list model (`TAILNETS=headscale`), and the screen's rows section
mounts through an awaited `remove_children()` re-render (Textual prunes on
the message pump — mounting over pending removals raises `DuplicateIds`,
caught by the pilot test the day the rows landed).
