# The TUI — guided installs from the terminal

`dokploy-wizard tui` is the guided front door for the installer: it asks every
question the env file would otherwise require, tells you **where each answer
comes from** while you type it, and then drives the same engine you would run
by hand — the very `remote.main` / `run_install_flow` entry points behind
`bin/dokploy-wizard-remote` and `bin/dokploy-wizard` (ADR 0035). It is an
env-builder and driver, never a second implementation.

```bash
uv run dokploy-wizard tui                       # from scratch
uv run dokploy-wizard tui --env-file ./.install.env   # modify what a box runs
```

The `[tui]` extra carries Textual; without it the subcommand exits with an
install hint. Hydrating from an existing env file means nothing is lost:
every key the TUI has no widget for rides along verbatim in the plan's
`extra` and is re-emitted on save — including the provider keys, SMTP lines,
and the `TZ`/heartbeat shapes no screen owns. An env file that runs headscale
**and** tailscale at once re-presents as *headscale + tailscale* rather than
silently dropping one.

## The screens

Nine steps in interview order; breadcrumb in the header, the source of every
value under each field. The frames below are generated, not staged —
`screenshots/tui/render.py` (its header has the command) shoots each real
screen through Textual's own test harness with synthetic data.

### 1 — Mode

What this run is: install, proof, modify, snapshot, or uninstall — with
snapshot's `--status` / `--now` and uninstall's *retain* / *destroy* radios
appearing right here, both defaulted to the safe answer until you
deliberately flip them.

![mode](../screenshots/tui/tui-mode.png)

### 2 — Target

Where the box lives: local (install only) or remote over SSH; host, user, the
root password (optional once a deploy key sits beside the env file — ADR
0030), and the upload path. The password is masked everywhere it is echoed.

![target](../screenshots/tui/tui-target.png)

### 3 — Identity

Root domain, admin email, timezone, and the Dokploy admin password — with
the password's hint saying exactly what it is good for: used once at
bootstrap to sign in and mint the API key, after which the stored value
rides every later pass.

![identity](../screenshots/tui/tui-identity.png)

### 4 — Cloudflare

The two Cloudflare answers that gate everything else: account id and zone id
(the hint walks you there: Dash → any account page → the API section on the
right rail, and the zone's own overview page for its id), plus the API
token. Prefer the device flow: leave the token
empty and the next screen does the pairing and mints a zone-scoped wizard
token for you — the same mint a human would do by hand, least-privilege by
construction.

![cloudflare](../screenshots/tui/tui-cloudflare.png)

### 5 — Pairing (when minting)

The `cf` CLI's device flow, live: the URL and one-time code are parsed from
the CLI's own stream, printed as soon as they arrive, and kept if the format
shifts. The yellow warning is the one mistake measured on the reference box:
un-ticking **API Tokens Write** on the consent card 403s the mint. The screen
blocks while the CLI polls — the UI thread stays free, *Reopen the link* and
*Already approved — mint now* both work while waiting, and Cancel kills the
child. When consent lands, the minted token is filled into the plan and never
echoed verbatim.

![pairing](../screenshots/tui/tui-pairing.png)

### 6 — Private network

The ADR 0036 row list: the radio picks a *preset* (headscale-only,
tailscale-only, none, both — the honest fourth shape the reference box
actually runs), the rows are the truth. Each row edits its own mode,
hostname, tags, and key; **Claim & configure (browser)…** on a joined row
runs the ADR 0037 claim lane in-pane — a disclosure panel first (pinned
origins, what gets minted, where the secret lives, how to revoke), then one
sign-in and the wizard fills the row's auth key itself, no pasting. The
paste lane stays: type or hydrate a `TAILNET_<ID>_AUTH_KEY` and the button
never has to be touched. The hostname hint says why the name matters.

![network](../screenshots/tui/tui-network.png)

### 7 — Packs

Multi-select with the catalog's own implication rules visible (filex and
gitea pull seaweedfs; matrix + coder is the Full Pack Set gate).

![packs](../screenshots/tui/tui-packs.png)

### 8 — Collaborators

The Coder identity roster: a login, an optional per-person password (empty
rides the stack password), add/remove rows. This is the same list the engine
seeds through the coder phase's identity lanes.

![collaborators](../screenshots/tui/tui-collaborators.png)

### 9 — Ops

The day-2 answers: snapshot provider and the Contabo keys it needs, the
alert email (it rides the box's own Postfix relay), and the AI default
provider/model/key for LiteLLM.

![ops](../screenshots/tui/tui-ops.png)

### Review

The whole `.install.env` rendered before anything touches disk — secrets
shown as shapes (`dw-<token>`, `<13 chars>`), the exact command about to run
beneath it with the password masked. **Save .install.env** writes the file at
0600 and stops; **Save & Run** writes it and hands off to the engine.

The **Dry run** checkbox changes what the buttons do: instead of touching the
live env file or any box, it writes a timestamped artifact beside it —

    install-<domain>-<UTC timestamp>-tui.env
    install-openmerge.me-20261215T193020Z-tui.env

— the name itself is the provenance: domain, run time, TUI origin. Same keys,
same 0600, same redaction-free verbatim values, a header comment naming the
run. Diff it, review it, or hand it to the real command it previews.

![review](../screenshots/tui/tui-review.png)

### Uninstall confirmation

For uninstall runs the engine's own rule gates the button: the exact typed
lines (three for destroy, two for retain), verified by `collect_confirmation_lines`
— the same function the CLI calls. A weak phrase is the engine's own error,
not a TUI paraphrase, and the typed confirmations are written to a confirm
file that rides the upload.

![confirm](../screenshots/tui/tui-confirm.png)

### Run and results

Execution is a modal that blocks the *screen*, never the *UI thread*: the
engine's output streams into the log as it happens (line-buffered on a worker
thread), progress stays readable, Cancel kills the child, and the exit code
is the run's truth — `0` on the command bar.

When install/proof/modify succeed, the run leads straight into the box
status: the engine's own read-only `inspect-state` pass (same lane the CLI
uses), rendered from the applied state as a roster — every pack, every
hostname as a clickable URL, the control-plane login, and any live drift:

    box status (inspect-state, read-only)
      packs: casdoor, coder, docuseal, filex, gitea, headscale, matrix, seaweedfs
      casdoor:  https://auth.example.com
      coder:    https://coder.example.com
      ...
      dokploy (control plane): https://dokploy.example.com

That is *what the box is*, not what the plan hoped. **Show box status** re-runs
the pass any time; after a teardown the pass answers "no persisted state to
read" — the honest post-teardown answer, not a failure.

![run](../screenshots/tui/tui-run.png)

## From-zero install, start to finish

The full cold-box story, entirely inside the TUI:

1. Buy the VPS, point a domain (or its nameservers) at Cloudflare.
2. `uv run dokploy-wizard tui` → mode *install*, fill the target with the
   box's IPv4 and root password, identity with your domain.
3. Cloudflare screen: leave the token empty, hit *Pair & mint* — approve the
   device code in your browser (keep **API Tokens Write** ticked), and the
   zone-scoped wizard token is filled in without ever round-tripping the
   dashboard.
4. Pick the network lane and packs; add collaborators; fill the snapshot and
   alert answers if you want them day one.
5. Review; tick *dry run* once if you want the artifact to read first — then
   **Save & Run**.
6. Watch the install stream (a cold install is 10–20 minutes; Docker pulls
   dominate. The screen is healthy, not stuck), then read the status roster
   when it lands.
7. From here the deploy key beside the env file owns SSH — the password
   became optional the moment the first install converged.

`docs/deployment.md` has the same flow's CLI-shaped commands and the recovery
ladders (half-built bootstrap, registry flakes) that apply identically here.

## Box-proven from zero (2026-12-16)

The reinstalled reference twin — bare ubuntu-24.04 from the provider API — went
to a converged stack through this exact Run screen, filmed by the app itself: a
headless Pilot session on the real `InstallPlan` + real remote lane, exporting
the live screen every 15 seconds.

![TUI proof timelapse](../screenshots/tui/tui-proof-install.gif)

Phases roll past as the install works (a cold pass is dominated by Docker
pulls — the elapsed line is the proof it is healthy, not stuck):

![phases](../screenshots/tui/tui-proof-phases.png)
![status](../screenshots/tui/tui-proof-status.png)

The numbers: ~22-minute from-zero install to exit 0, seven packs plus shared
core, 18 containers healthy at inspect-state, every published hostname answering
200/302 from the WAN, and a follow-up modify that converged in 40 seconds. The
full pass history (two fresh-host bugs it caught, both fixed the same day) is
in the ADR 0035 addendum; the MP4 of the same run sits beside the GIF.

## Keybindings

- `ctrl+q` quit (confirmed), `ctrl+p` command palette
- `tab` / `shift+tab` move between fields, `enter` activates buttons
- every screen: **Continue** advances, **Back** returns without losing values

## Parity

| remote verb | TUI v1 |
| --- | --- |
| install / proof | ✅ full flow, dry run available, status pass after success |
| modify | ✅ full flow + status pass |
| snapshot (`--status`, `--now`) | ✅ |
| uninstall (`--retain-data` / `--destroy-data`) | ✅ engine-owned typed confirmation + confirm file, key-preserve hint after success |
| bare `inspect-state` | the status pass is this verb; a dedicated screen is pending |
| modify `--force-phase`, upgrade, verify-jail, security, sync-identities | CLI for now — the table fills as each gets a screen (ADR 0035) |
