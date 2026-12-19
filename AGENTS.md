# Dokploy Wizard — Agent Operational Guide

## Project Overview

Dokploy Wizard is a Python-first installer that stands up a real self-hosted stack on a single fresh Ubuntu VPS: Dokploy as the control plane, Cloudflare as DNS-only ingress (every wizard hostname is an unproxied grey A on the box's IPv4 and Traefik mints its own TLS — ADR 0029), optional Tailscale host access, and opinionated application packs including Moodle, DocuSeal, SeaweedFS, FileX, Gitea, and Coder. The wizard supports full lifecycle operations: install, modify, rerun, inspect-state, and uninstall. The root-level README carries the stack shape; [docs/HISTORY.md](docs/HISTORY.md) carries the eras and the open ledger.

This guide covers day-to-day commands, secret handling, testing, and safety rules. For bin-level wrapper details, see [bin/AGENTS.md](bin/AGENTS.md).

## Local Commands

Use these commands from the repo root on a machine that already has the code and an env file.

### Guided first-run install

```bash
./bin/dokploy-wizard install
```

### Env-file install (non-interactive)

```bash
./bin/dokploy-wizard install --env-file ./.install.env --non-interactive
```

### Inspect state

```bash
./bin/dokploy-wizard inspect-state --env-file ./.install.env --state-dir .dokploy-wizard-state
```

### Modify / rerun

```bash
./bin/dokploy-wizard modify --env-file ./.install.env --non-interactive
```

`modify` is convergence-first: an unchanged box answers `"mode": "noop"` in
seconds. Side effects that live inside a phase's apply (e.g. the Gitea
identity roster) converge with `--force-phase <phase>`, which folds one
already-completed phase into the plan for one real pass; the remote helper
forwards the same flag. Template-content-only changes (a Coder `main.tf`
edit with no state delta) plan out of a plain modify — ship them with
`modify --force-phase coder` and verify on a fresh throwaway workspace
before updating anyone's daily (ADR 0019, 2026-12-12).

### Sync identities

```bash
./bin/dokploy-wizard sync-identities --env-file ./.install.env --state-dir .dokploy-wizard-state
```

`sync-identities` runs the coder phase's identity lanes (FileX pre-stand, Gitea
pre-flight spring + claim ledger, LiteLLM user upsert) standalone, with no
Dokploy client. The coder phase installs the pair as on-host systemd units
(`dokploy-wizard-identity.timer`, ledger type `coder_identity_timer`) that run
this command every 5 minutes, so new Coder users get working accounts without
any wizard pass. `dokploy-wizard-remote sync-identities` forwards the same run
with a fresh bundle upload.

### Tailnet claim (sign in once, ADR 0037)

```bash
./bin/dokploy-wizard tailscale-claim --env-file ./.install.env            # mint: browser sign-in
./bin/dokploy-wizard tailscale-claim --env-file ./.install.env --check    # verify/repair, no browser
```

The claim lane opens Tailscale's own sign-in page in a wizard-owned browser
(pinned origins, disclosure first) and mints the wizard's least-privilege
OAuth client, repairs the policy tags, sweeps stale device rows, and writes
`TAILSCALE_OAUTH_CLIENT_ID/SECRET` (plus an optional `--rotate-auth-key`
reusable 90d key) into the env file (0600, atomic). The pair is
`OPERATOR_ONLY_ENV_KEYS`: scrubbed from every remote upload, stripped from
state, invisible to the plan diff — the box never sees it. Operator-side
only: needs the optional `[claim]` extra (`uv sync --extra claim` +
`playwright install chromium`). The TUI's network rows carry the same lane
as a **Claim & configure (browser)…** button.

### Claim gateway (PIN-gated links, ADR 0038)

```bash
./bin/dokploy-wizard claim-gateway --env-file ./.install.env --check   # readiness, no tunnel
./bin/dokploy-wizard claim-gateway --env-file ./.install.env          # publish + wait
```

For providers whose credentials exist only behind a **browser login** (no
device pairing): the lane starts a loopback claim hub, publishes it through
the vendored, checksum-pinned `borealBytes/cf-pin` (`vendor/cf-pin/`,
`PIN.json` — drift fails the suite), and prints one link per provider under
one random `*.trycloudflare.com` URL — e.g. `…/contabo/`. The visitor
passes Cloudflare's email + one-time-PIN gate (recipient defaults to
`CLAIM_GATEWAY_EMAIL`, then `WIZARD_ALERT_EMAIL`; both scrubbed from the box
bundle), fills the small form, and the wizard drives the product API
headlessly from there (measured: Keycloak token endpoint at
auth.contabo.com — `api.contabo.com/v1/public/token` is an nginx 404;
secret rotation via `PUT /v1/users/client/secret` (the old secret dies on
return); invites via `POST /v1/users` — the invitee's password never
transits our lane, Contabo emails it). Env write-back is one atomic 0600
pass; receipts never carry secrets. Quick tunnels are rate-limited (429 a
few per minute), the URL changes every restart, and a fresh hostname takes
**up to ~10 minutes to resolve at the edge** (measured — the connector and
origin are healthy the whole time; poll, don't assume); `--host` opts into a
named tunnel (stable URL, `cf-pin login` device pairing first).
Operator-side: needs `cf` on PATH (and `cloudflared`, which cf-pin
downloads on first use); the box sees nothing. Next adapters (OpenRouter,
NVIDIA developer portal, OpenCode, GitHub/Codespaces) are `ProviderFlow`
registrations, not architecture.

Every claim lane is now **two doors** (ADR 0041): a paste/manual door, and
a **sign-in door** that asks only for a normal login. The human types the
provider's email+password (plus an optional 2FA code, or a link pasted from
a login email) into the form; the wizard replays it at the provider's own
pages **on the Codespace** (Playwright is `--extra claim` there; the build
pre-installs chromium's system libs, the binary self-installs on first door use
with progress lines, and a libs-missing launch self-repairs via
`playwright install-deps`; the install is serialized against the kiosk's own
through one shared flock, `browser_profile.install_lock` (ADR 0042 drive 8)), harvests the
credential from the logged-in session — Contabo READS the client pair off
the API Access card and sets the API password on the card's own form,
NVIDIA/OpenCode harvest past masked rows clicking the page's own create
button — and proves it at the provider's endpoint before any write. The
ladder: provider-native handshake (OpenRouter PKCE, cf device flow) beats
replay; replay beats the social wall; an undrivable wall is a named refusal
pointing at the kiosk noVNC hand-off. The desktop is the Wayland hybrid (ADR 0042, default since 2026-12-19: Hyprland headless + wayvnc/noVNC + hypruse MCP gives the AGENT hands on the seat — the checkbox click stops being human-only; Playwright still drives every page; at a cloud IP the bot-check wall holds a human-tick window inside the door itself rather than refusing). Doors run on a worker thread (hub
status `running`, the dialog rides a 3 s refresh page, progress streams to
the claim lane log). Profiles persist at `~/.dokploy-wizard/playwright-<slug>`
— outside the bundle, so a fresh Codespace asks for the password once more.
All first-cut selectors are TODO-MEASURE guesses; a failure embeds the
page's own headings/buttons so each fix is one line.

### Web installer (TUI parity twin, ADR 0039)

```bash
./bin/dokploy-wizard web --env-file ./.install.env                    # loopback page
./bin/dokploy-wizard web --env-file ./.install.env --publish          # PIN-gated link (cf-pin)
./bin/dokploy-wizard web --check                                      # preflight, no server
```

One browser page whose options are **one-to-one with the TUI by construction**:
`SCREEN_SPECS` in `tui/plan.py` is the option surface — the Textual screens
build widgets from it, the page is generated from it, and
`tests/unit/test_webui_parity.py` fails if either front-end gains an option
the other lacks (AST-scans each screen's `collect()` writes against the spec
keys, in both directions, and asserts the rendered page carries every control).
Stdlib-only (`webui/`): single page, POST→collect→303 PRG (first submit wins),
per-process token + loopback/tunnel Host gate; long lanes (run, status, device
pairing, tailnet claim) run on worker threads through the same engine entry
points the TUI's Run screen uses, and the page polls `GET /api/log?lane=X&since=N`
— **no SSE**: quick tunnels buffer responses (ADR 0038). `--publish` reuses the
cf-pin gateway wholesale (same PIN gate, same caveats); the gate probe refuses
a publish that answers 200 (ungated). Dry run writes
`install-<domain>-<stamp>-web.env`; uninstall keeps the CLI's typed
confirmation gate (`collect_confirmation_lines`).

The 12-17 pass (ADR 0039 addendum) made both UIs **simple by default**: every
option carries an `advanced` flag in the spec, one checkbox reveals the expert
knobs, and both front-ends hide advanced controls by CSS/class, never by
removing them (a simple submit still carries every answer). The top of the
page lists previous configs — `.install*.env` files beside the env file — and
loading one flips the pass to **update** (the simple view drives that with one
Update checkbox; the advanced verb radio wins when it names a verb beyond
install/modify). Claims (Contabo, OpenRouter, NVIDIA, OpenCode — each verifies
the key against the provider's own API before writing; OpenRouter also offers a
**zero-paste sign-in door** — a full OAuth PKCE round where the approved key
returns over `/{slug}/callback` and writes itself, ADR 0038 12-18 addendum) open as **in-page
dialogs** on the installer origin at `/gateway/…`: the same `ClaimHub` router
the published gateway uses, mounted in-process, write-back folded into the
plan and the env file by `claim_gateway/gateway_writeback`. The TUI's twins:
the same gating, the same profiles dropdown, and a loopback claim pop-up
(`GatewayClaimScreen`) that opens the hub's form in the operator's browser.

A published page rides a flaky gate: the quick tunnel can expire the PIN session
seconds after login and answers an unauthenticated POST with a bare 401 (no
re-PIN redirect; upstream cloudflare/cloudflared#1752). The page hides that —
submits are fetch-routed, answers live in a sessionStorage draft, and the re-PIN
opens in a small popup (or a blocked-popup fallback navigation) that posts back
and replays the clicked action on the untouched page; a keepalive ping rides
while the tab is open and raises a "re-pass the PIN" bar when the session dies.
The claim pop-over dialog is ~90% of the viewport. `--host` named mode is the
durable lane when that matters.

The Codespaces lane (ADR 0040) skips the gate entirely: `.devcontainer/devcontainer.json`
syncs the branch and serves `web --port 8765 --bind 0.0.0.0` (postStart's
daemon is `setsid`-detached — `nohup` alone eats the lifecycle runner's
process-group kill and the port answers 502), the **private**
forwarded port authenticates as the operator's GitHub login, and the port
is `onAutoForward: "openBrowser"` — the installer opens itself as one tab
per attach (one port carries it; the earlier storm was multi-port opens
plus clicked `localhost` links, which a browser editor answers with
`?ew=true` editor windows — a browser has no localhost). The
`postAttachCommand` banner script
(`tools/codespace-attach.sh`: a pure echo — `code --command` workbench calls
were the real `?ew=true` window spawner (each call routes into a client
window, and an unready workbench ANSWERS BY SPAWNING ONE, correction 3);
the clean room is declarative via `customizations.vscode.settings`, and the
banner prints the forwarded
`https://{CODESPACE_NAME}-8765.app.github.dev/` — one click, one wizard
tab, in either editor) is the second door.
The codespace also self-provisions OpenCode on boot (CLI + the DEDICATED
CLI keys, ADR 0040 addendum 2026-12-18): the pinned installer runs once when
no binary answers (same pin as the Coder workspace template,
`templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf` — assignments
on the bash end of the pipe), links into `~/.local/bin`, and the claim
lanes' dedicated keys merge into opencode's own `auth.json`:
`OPENCODE_GO_CLI_API_KEY` → `opencode-go` (pasted second key — OpenCode
forbids key creation by API) and `OPENROUTER_CLI_API_KEY` → `openrouter`
(claim form mints it via OpenRouter's create endpoint; seeded whenever
present, with or without the Go key). The shared LiteLLM pair is NEVER
seeded (say()s so when it exists alone); the new pair joins the box-bundle
scrub and redaction. 0600 atomic, an existing entry is never clobbered —
codespace-guarded, idempotent, never fatal.
The default `.devcontainer/devcontainer.json` **is the kiosk** — the ADR
0042 Wayland hybrid since the 12-19 box confirmation (it replaced the ADR
0040 desktop-lite/X11 stack, which parks with the headless twin at
`.devcontainer/parked/`, two levels deep: below Codespaces' one-level config
discovery, test-pinned, one file-move from reviving). Hyprland runs headless
(software GL; on the Codespaces VM its Hyper-V synthetic card answers instead
of vkms — same output name), wayvnc + websockify serve noVNC on 6080, and
that ONE auto-opened tab is passwordless by decision, because GitHub's
private-port login is the real gate and a second password guards nothing.
The kiosk is the project's own Playwright chromium in `--app=` mode
(chromeless; the deb is a snap stub in containers), and the web daemon
carries `WAYLAND_DISPLAY`, so the ADR 0041 sign-in doors drive a VISIBLE
Chromium on that seat — this is rung 4: a Contabo bot-check gets its one
human tick while the door HOLDS the page open, and `cf_clearance` then rides
the box profile. The boot is SELF-INSTRUMENTED: lifecycle stages dispatch to
`.devcontainer/desktop/lifecycle.sh` (the bare ubuntu base has no python3 —
the lane apt-bootstraps its own and binds the evidence server as its first
act), postStart runs `.devcontainer/desktop/boot.sh` synchronously with a
dated heartbeat, and `GET https://{box}-8766.app.github.dev/build.log`
answers with the whole transcript — kernel/vkms forensics, every apt rc, the
seat verdict — with nothing but the codespace token, from ANY state of the
boot. Hyprland 0.57 parses Lua configs (`desktop/hyprland.lua`), mints its
own instance signature (discovered, not preset), and the seat is
Wayland-only (libseat `noop`; no X, no seatd — both walls, measured). The Host gate
learned `--allow-host` and the `{CODESPACE_NAME}-{port}.github.dev` pattern
(12-17 measured: codespace ports ride the plain `github.dev` parent; the
older `app.github.dev` shapes stay allowed for older boxes); the PIN mailbox
prefills from GitHub `/user/emails` when the token
has scope (repo-scoped default tokens quietly opt out). The **portable
bundle** makes the codespace disposable: **Download bundle** packs every
`.install*.env`, sibling `*.ssh_ed25519*` keys, and (default, one-checkbox
opt-out) the state dir into one zip — optionally a real AES-256 archive
(`core/bundle.py`, format `dokploy-wizard-bundle/1`: traversal refusal, 0600
writes, 64 MB cap; the pyzipper dep is the documented carve-out from
page-generation-stdlib) — served from token-gated `GET /export.zip`;
**Upload & import** is multipart (the browser's own `fetch(FormData)` shape
— the parser that finally fixed the since-`41a8fb4` token-gate 403 on every
real click). Lane logs + the open overlay persist under `<state dir>/webui/lanes/`:
a paused container reopens to its own story, with a dead run rendered
"interrupted — rerun converges" instead of amnesia. The TUI carries the twin
buttons (export writes beside the env file; import takes a typed path).

### Upgrade (drift check / gated LiteLLM pin bump)

```bash
./bin/dokploy-wizard upgrade --env-file ./.install.env --check
./bin/dokploy-wizard upgrade --env-file ./.install.env --litellm v1.84.0-stable --non-interactive --confirm-file fixtures/upgrade.confirm
./bin/dokploy-wizard upgrade --env-file ./.install.env --refresh-pins
```

`upgrade --check` is read-only. Apply snapshots state + dumps shared-core Postgres, writes the
`litellm-image-pin.json` state pin (which outranks `LITELLM_IMAGE_TAG` on every later pass), and
reuses the modify flow. Majors (bump or downgrade) need `--allow-major`. The remote helper mirrors
this: `./bin/dokploy-wizard-remote upgrade --host <host> --password <password> --env-file ./.install.env
[--check | --litellm <tag> --confirm-file <file>]`.

### Supply chain, telemetry, and backups (ADRs 0032-0034)

`upgrade --refresh-pins [--age-days N]` runs the digest lane: every pinned tag is probed, drift
observed, and a new digest auto-adopts only after holding unchanged for the quiet period (default
3 days) through the snapshot+modify apply — no typed confirmation, one receipt mail per adoption,
`IMAGE_PIN_AUTO_ADOPT=false` observes forever. The `dokploy-wizard-pins.timer` pair runs it daily;
`state/image-pins.json` is the store and render sites read it (`image:tag@digest`).

```bash
./bin/dokploy-wizard security                        # read-only posture dump (on the box)
./bin/dokploy-wizard-remote verify-jail --host <host> ...  # live ban proof (TEST-NET source, self-cleaning)
./bin/dokploy-wizard snapshot --env-file ./.install.env --status   # ADR 0034 roster + GFS prune plan
./bin/dokploy-wizard snapshot --env-file ./.install.env --now      # take one whole-VM snapshot
./bin/dokploy-wizard contabo-claim --env-file ./.install.env [--check]  # ADR 0037 addendum: verify the
    # four CONTABO_API_* values + pin CONTABO_INSTANCE_ID from the VPS_HOST IP match (operator-side)
```

The snapshot lane needs `SNAPSHOT_PROVIDER=contabo` + the five `CONTABO_*` keys in the env file
(panel-minted, token-scoped; see docs/deployment.md). `contabo-claim` is the operator-side
preflight for that lane — Contabo has no credential-minting API, so the first
Create press on a brand-new account stays human (the ADR 0041 sign-in door READS
the pair off the API Access card and sets the API password itself once it exists)
and the verb proves everything after it; unlike the Tailscale OAuth pair these credentials ride
to the box (the snapshot timer runs there), so the pin is a plain env key the next upload carries. The alert lane is opt-in via
`WIZARD_ALERT_EMAIL` and rides the shared-core Postfix relay. All three verbs forward through the
remote helper.

### Uninstall

```bash
./bin/dokploy-wizard uninstall --retain-data --non-interactive --confirm-file fixtures/retain.confirm
./bin/dokploy-wizard uninstall --destroy-data --non-interactive --confirm-file fixtures/destroy.confirm
```

## Remote Deployment

To deploy to a fresh remote VPS, use the remote helper:

```bash
./bin/dokploy-wizard-remote install \
  --host <host> \
  --password <password> \
  --env-file ./.install.env
```

Remote modify/rerun (the env file may be positional; it carries host and
password, and the remote wizard always runs non-interactively — do not pass
`--non-interactive`, that flag is local-CLI-only and the remote parser
rejects it):

```bash
./bin/dokploy-wizard-remote modify ./.install.env
```

The remote helper requires `paramiko`, and the shim execs `python3` directly. On
machines where the system interpreter lacks paramiko, invoke it through the project
venv: `uv run ./bin/dokploy-wizard-remote …`.

### Agent runtime guidance (persistent SSH lane)

Box work rides ONE multiplexed SSH lane, not one connection per command:

```bash
SSHOPTS="-o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
  -o ControlMaster=auto -o ControlPath=/tmp/dwbox-%r@%h-%p -o ControlPersist=60m \
  -i <env-stem>.ssh_ed25519"
ssh $SSHOPTS root@<host> '<many commands>'   # first call opens the master; all later calls reuse it
```

- The cage jails tcp/22 on the public interface, and the jail does NOT apply to
  `tailscale0` (measured 2026-12-16): prefer the node's 100.x tailnet address
  for the master, the public IP only for bootstrap and tailscale-down recovery.
- Never loop-probe port 22 while banned — reuse the master instead; when no
  master exists, wait the ban out in a background shell, not by retrying.
- Treat `tailscale up` as radioactive on a live node: re-auth requires the
  ORIGINAL reusable auth key and every non-default flag restated (or
  `--reset`); a spent single-use key logs the node out mid-session
  (measured 2026-12-16 — the node went NeedsLogin and the tailnet lane died
  under us). On a hosted (headscale) net the key needs an explicit
  `--expiration` at mint — headscale v0.29.8 defaults to 1 h and the
  re-auth dies on `authkey expired` hours later (measured 2026-12-17, ADR
  0036 addendum; the wizard's key lane mints 10 years and self-heals).
- Tag a node once at registration via `TAILSCALE_TAGS` + a
  reusable key; never improvise tag changes over a live link.
- Close deliberately with `ssh -O exit` when a lane's work is done.

### Agent runtime guidance (timeouts)

Remote `proof`, `install`, and `modify` runs are long. A cold first install on a
fresh VPS routinely takes 10-20 minutes (Docker image pulls dominate) and can
take up to 60 minutes on slow links. Agents must NOT cancel or retry these
commands on a short tool timeout: pass a timeout of at least 3,600,000 ms, or
run the command in the background and wait for the completion notification. A
`still running ... waiting for output` progress line means the wizard is
healthy, not stuck. Re-running an interrupted install is safe but wasteful; if
a run failed at the Dokploy bootstrap health check, remove the half-built
bootstrap on the host first (`docker service rm dokploy dokploy-postgres`,
then `docker rm -f` the draining task containers and `docker volume rm` the
`dokploy` and `dokploy-postgres` volumes) before retrying. Leaving the old
Postgres volume behind looks like a hang: the reinstalled bootstrap gets a new
password, the surviving volume keeps the old one, and Dokploy crash-loops on
`password authentication failed for user "dokploy"` while the wizard waits on
its health check. A port-3000 preflight rejection means the old services were
not fully removed.

A coder-phase push that dies on `Failed to install .../docker ...: Failed
instances ... net::ERR_CONNECTION_TIMED_OUT` (registry.terraform.io) is an
upstream flake measured twice on the reference box: rerun the same
`modify --force-phase coder` once before investigating — the provisioner
reuses the locked provider versions on a good pass. If instead a push HANGS
with NO job logs, suspect your template's HCL before the network: coder
turns a parse failure into a silent init stall (measured: an hour of
"registry flake" that was one missing paren plus a heredoc nested inside
string interpolation, invalid at the image's terraform 1.17.2 pin). Pre-gate
template changes with the pinned binary in the coder container —
`terraform init && terraform validate` on the uploaded dir costs seconds and
catches it immediately. A version whose import got canceled is burned:
same-name pushes answer "already exists" (there is no delete verb; recover
a stuck job with `PATCH /api/v2/templateversions/<id>/cancel`); since ADR
0019's tombstone addendum the wizard fails the phase loudly in this state
instead of no-op'ing, and a clean re-push means changing template content
because version names are content-derived.

What the helper does:

1. Packages the repo.
2. Uploads the repo plus `.install.env` to the remote host.
3. Runs the wizard install non-interactively.
4. Reruns the same install for a noop proof.
5. Runs `inspect-state`.
6. Collects remote state and logs locally.

The helper targets a single fresh host. It authenticates over SSH with the
ADR 0030 ladder: the deploy key saved beside the env file (`.install.env` ⇒
`.install.ssh_ed25519`) first, the root password as fallback while the box
still accepts it. Until the first install converges the lane you must pass
`--password` (or `VPS_ROOT_PASSWORD` in the env file); after that the
password becomes optional and stored-key/unattended runs work. It is not
designed for orchestrating more than one host at a time.

### Proof command (verification-first)

The preferred operator path for fresh-VPS validation is `proof`:

```bash
./bin/dokploy-wizard-remote proof \
  --host <host> \
  --password <password> \
  --env-file ./.install.env
```

What the proof flow does:

1. Packages the repo.
2. Uploads the repo plus `.install.env` to the remote host.
3. Runs the wizard install non-interactively.
4. Runs service verification for all enabled services.
5. Runs `inspect-state`.
6. Collects remote state and logs locally.

By default, proof does **not** run a second install pass. It is verification-first: install once, verify services, inspect state. Use `--strict-idempotency` when you want an explicit double-install check that asserts unchanged healthy services stay no-op.

```bash
./bin/dokploy-wizard-remote proof \
  --host <host> \
  --password <password> \
  --env-file ./.install.env \
  --strict-idempotency
```

## On-Box And Local CLIs

Prefer these real CLIs over ad-hoc HTTP when driving or verifying deployed
services. **CLI-first is law (ADR 0027)**: wherever a target product has a
first-party CLI for the operation needed — installer code included — its
CLI is the interaction lane, not hand-rolled HTTP; a call site that stays
on the API must cite a measured gap (bootstrap, missing verb, missing
runtime). Availability and shapes below were measured on the reference box
(2026-12-10, Dokploy CLI 2026-12-12).

- **`coder`** — the authoritative binary is `/opt/coder` *inside* the coder
  container, and the wizard drives it with `CODER_URL=http://127.0.0.1:3000`
  (the container's own listener) plus `CODER_SESSION_TOKEN`, so no interactive
  `coder login` is needed:
  ```bash
  docker exec -e CODER_URL=http://127.0.0.1:3000 -e CODER_SESSION_TOKEN=<token> \
    <coder-container> /opt/coder restart --yes <workspace-name>   # also: stop, start, templates push, versions
  ```
  Mutating subcommands (`stop`, `start`, `restart`) prompt and die on `EOF`
  when stdin is not a tty — always pass `--yes`. At the v2.40.1 pin the
  other flag shapes moved too: `create` auto-approves with `-y` (not
  `--yes`) and its `-var` token parses as a shorthand cluster — rely on
  variable defaults or `--var-json`; `templates versions latest` is gone
  (list versions through `GET /api/v2/organizations/coder/templates`,
  which returns a BARE list, then `GET /api/v2/templates/<uuid>/versions`). A workspace stuck in
  `stopping` with a log-less running job is recovered by restarting the
  coder server container (see ADR 0019's stop-wedge ladder) — do NOT
  `docker rm -f` the workspace container, that strands the handshake. `workspaces ls` has no
  `--output json` flag at the pinned version, and the raw
  `POST /api/v2/workspaces/{id}/stop|start` endpoints measured 404 at the
  pin — drive lifecycle through the CLI, not hand-rolled API calls.
  A host-side `coder` CLI exists (`/usr/local/bin`, v2.38.5) but the box pins
  v2.39.4 — use the in-container copy for anything parse-sensitive. Get the
  token from the login recipe below; the wizard's own state dir does not store it.
  Workspace boot completion must be probed by env-file **mtime** (the
  `/home/coder` volume persists across rebuilds — existence of a 06:34 file
  proves nothing at 07:47); first boot runs a real apt/toolchain stage for
  several minutes, and restarting or `docker rm -f`-ing mid-boot strands the
  stop handshake (see ADR 0019's stop-wedge ladder).
  For interactive troubleshooting inside a workspace, the same invocation
  gives a real PTY — `/opt/coder ssh <workspace>` (and `code-server`'s
  terminal for the human path) — instead of nested `docker exec` quoting.
- **Coder API from the host (the 401 trap)** — login is
  `POST https://127.0.0.1/api/v2/users/login` (the Dokploy 443 edge) with
  `Host: <coder hostname>` and body `{"email","password"}`; the returned
  `session_token` rides a `Coder-Session-Token` header. The same credentials
  posted to bare `http://127.0.0.1:3000` from the host return 401, and the
  v1 `login_type`/`username` shapes are rejected. Mirror `_coder_login` and
  `_coder_request` in `src/dokploy_wizard/dokploy/coder.py`.
- **`filex`** — the image ships a real CLI (`docker exec <filex> filex …`);
  `filex settings reseed --all` writes env over the stored settings when the
  DB drifted from the compose. Gotcha (box-measured 2026-12-14): the
  env-managed OIDC provider discovers its issuer AT STARTUP and a failed
  fetch degrades to password-only login SILENTLY — `oidc: SSO disabled until
  restart` in the logs, login form reverted, health green. A CA or issuer
  change needs a container restart, not just an env edit; the start route is
  `/api/auth/oidc/start` (not `/login`, which 404s).
- **`gitea`** — run it inside the gitea container
  (`docker exec <gitea-container> gitea admin auth list`). On Gitea 28.4 the
  compose `environment:` block is inert for OAuth sources and the admin API's
  auth routes 404, so the in-container CLI is the only trusted identity lane
  (ADR 0020). `tea` (v0.16.0, `~/.local/bin/tea`) covers API-side reads —
  repos, users, orgs — once a token exists.
- **`casdoor` CLI** (operator-side, optional) — `casdoor/casdoor-cli`
  (v1.1.0) is good for human verification (`casdoor users list --owner
  <stack-org> -o json`) after a `casdoor login` with a dedicated password-grant
  application under built-in. The product lane is NOT it: `CasdoorClient` in
  `src/dokploy_wizard/casdoor/client.py` stays authoritative because the image
  ships no CLI (a downloaded binary would be the timer's first third-party
  supply chain), the CLI needs its own application row + secret, and it
  re-wraps the same endpoints whose traps our client already documents
  (ADR 0020 addendum, 2026-12-10).
- **`cf`** — the official Cloudflare CLI (v1.0.0-beta.28, `~/.local/bin/cf`)
  for verifying zone records and Access policies the wizard creates (the
  tunnel verbs are operator-only legacy since ADR 0029 B6). Authenticate with `cf auth` or `CLOUDFLARE_API_TOKEN`. Wrangler is
  only needed for Workers projects, not for wizard flows. Measured 2026-12-12
  (ADR 0027 cf-audit addendum): tunnel/dns/ssl/zone/access-app/IdP verbs exist
  but app-scoped Access policy CRUD has no cf verb (`... applications
  policies` is make-reusable only; `cf schema` answers "Schema not found"),
  there is no `cf api` passthrough, and no `--json`/`--output` flag anywhere
  (piped output = `result_info:` header + JSON array). So the wizard's
  networking lane stays on the API — cf is the operator lane. Discover verbs
  with `cf cli search` (anonymous queries only; the CLI blocks exploratory
  --help chains).
- **`dokploy`** — the official Dokploy CLI (`npx -y @dokploy/cli`, bin
  `dokploy`; v0.30.7 box-measured) is the operator terminal lane for the
  control plane (ADR 0026): `dokploy project all`, `compose one`,
  `application logs`, `domain all`, with `--json` everywhere. Auth is
  `DOKPLOY_URL` + **`DOKPLOY_AUTH_TOKEN`** (the README's `DOKPLOY_API_KEY`
  is wrong). The wizard does not persist its API key, so mint an operator
  key with our login dance: `POST /api/auth/sign-in/email` (from outside
  Cloudflare it 403s without a browser-ish `user-agent` and
  `origin`/`referer` headers), `GET /api/auth/get-session` for the active
  org id, then `POST /api/user.createApiKey` with **`rateLimitEnabled:false`**
  (better-auth's per-key default is 10 req/24h). Hygiene: the CLI can
  create/delete keys but cannot list them (list is session-cookie-only) —
  capture the key id at creation. **Product lanes now speak this CLI**
  (ADR 0027 CLI-first, landed 2026-12-12): the wizard's post-bootstrap
  Dokploy calls are `dokploy --json` subprocesses via
  `DokployCliApiClient` + `make_token_client` (`DOKPLOY_WIZARD_TRANSPORT`
  ∈ auto|cli|rest; auto prefers the CLI). The host-prereq lane installs
  nodejs+npm + the pinned global CLI where no binary answers; REST
  survives only at bootstrap (sign-up + first key — the CLI takes a
  token, it cannot mint one from the admin password) and at measured gaps
  (presence-only booleans cannot carry false; `schedule list` keys on
  `--id`; compose enumeration via `project all`). Hygiene stays: ad-hoc resources
  created through the CLI are invisible to the ownership ledger (ADR 0006)
  and uninstall will not clean them, so lifecycle writes belong to the
  wizard, whether the wizard speaks CLI or API.
- **`paramiko`** — a declared project dependency (`pyproject.toml`); the
  remote helper and all box probes need it, and the bin shims exec `python3`
  directly. On machines whose system interpreter lacks paramiko, run through
  the project venv: `HOME=/home/clay uv run python3 …`. Connect probes with
  `allow_agent=False, look_for_keys=False`, and reach the box's https URLs
  through a direct-tcpip channel to `127.0.0.1` on the box.

## .install.env

`.install.env` is the working operator env file. It stays at repo root and contains flat `key=value` pairs for credentials, domains, pack flags, and model provider settings.

Important:

- Keep `.install.env` at mode `0600` because it contains passwords and API keys.
- The remote helper copies it explicitly to the remote host during upload.
- Runtime-only values (internal sidecar URLs, generated Dokploy API keys) are synthesized later during deployment and stored in the state directory, not written back into `.install.env`.

## Secrets

Treat all credentials as sensitive. Follow these rules:

- Redact secrets in logs, screenshots, and pasted output. Replace passwords, tokens, and keys with `<REDACTED>`.
- Keep `.install.env` at `chmod 0600`.
- Do not log passwords or raw API keys in CI output, issue comments, or chat transcripts.
- Wizard-generated values (SeaweedFS keys, LiteLLM virtual keys, Dokploy API keys) are stored in the state directory. Rotate them through operator action, not silent reinstall.

## Testing

Run the full test suite before committing changes:

```bash
pytest -q
ruff check .
mypy .
```

Focused modules that matter most:

```bash
pytest tests/unit/test_filex_pack.py -q
pytest tests/unit/test_gitea_pack.py -q
pytest tests/test_cli.py -q
```

## Safety

The wizard performs real destructive operations on real hosts. Follow these safety practices:

- Always use `--confirm-file` for uninstall. Never skip confirmation.
- Run `inspect-state` before modify operations to understand current state.
- The ownership ledger is the uninstall authority. Do not manually remove Docker volumes or networks outside the wizard.
- This is a fresh-host workflow, not a migration framework. Do not run it against hosts with existing unmanaged Dokploy or Docker workloads unless you understand the collision risk.
- Test changes on a disposable VPS before running against production targets.

## Decision Records (ADRs)

Every significant decision lives as an ADR in
[docs/decisions/](docs/decisions/README.md) — status, reasoning, and the
commits that implemented it. Read the index before changing doctrine.
Behavior-changing work lands **with** an ADR: new decisions get a number,
superseded ones get a status annotation, never a rewrite. Plans of record
(the full design docs with measured facts and verification checklists) live
in `docs/plans/` and cite ADR numbers instead of restating them.

Operating rules, in the same commit as the change they describe — not a
later documentation pass:

- **Update as you go.** When a session measures a fact that changes doctrine
  (a pin moves, an endpoint 404s, a version flips behavior), append the
  dated addendum to the affected ADR *and* update the
  `docs/decisions/README.md` index (status lines, pending notes) in the same
  commit. An addendum is appended, never a rewrite of accepted text.
- **Scrub PII from recorded evidence.** ADRs, plans, and code comments quote
  roles and shapes, not identities: no operator emails, workspace logins,
  phone numbers, host IPs, or secret values. Say "the reference box" or
  "the stack admin" instead of naming the person or the address; show a
  password as a shape (`dw-<32 hex>`), never verbatim.
- **Keep the docs current.** `README.md`, `docs/TOUR.md`, and
  `docs/deployment.md` describe the box in present tense; the repo's past
  belongs only to `docs/HISTORY.md` and the ADRs (ADR 0031). A behavior
  change updates the current-state shape on the right page in the same
  commit, re-verifies the claims it touches (commands actually run, routes
  actually probed, versions still the pins), and re-shots any captured
  surface through the studio (`screenshots/ && make shot SHOT=<id>`). The
  tour's gallery block is generated by `screenshots/tour_gallery.py` —
  regenerate it, never hand-edit it.

## See Also

- [docs/decisions/](docs/decisions/README.md) — the ADR index: why the stack
  is the way it is, and what each pending decision waits on.
- [docs/deployment.md](docs/deployment.md) — the operator path: env seeding,
  the proof flow, first-login SSH key lane, day-2 commands, recovery.
- [docs/TOUR.md](docs/TOUR.md) · [docs/HISTORY.md](docs/HISTORY.md) — the
  per-app walkthrough with the full gallery; the eras and the open ledger.
- [bin/AGENTS.md](bin/AGENTS.md) — bin shim pattern, wrapper naming, and remote helper conventions.
