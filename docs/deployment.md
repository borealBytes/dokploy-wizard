# Deployment

The operator's path end to end: what to have, what to seed, how to deploy,
what the box becomes, and how to recover. The README carries the pitch; the
per-app behavior lives in the [tour](TOUR.md); the past lives in
[HISTORY.md](HISTORY.md).

## Prerequisites

| What | Detail |
|---|---|
| A fresh Ubuntu 24.04 VPS | This is a fresh-host workflow, not a migration framework; test on a disposable box before anything you care about |
| Root SSH to it, ports 22/80/443 reachable | :80 must answer from anywhere — ACME HTTP-01 mints the box's own TLS, and the cage verifies its panel rule by iptables probe plus a live ban proof; :3000 must be free — the Dokploy bootstrap health check holds it |
| One Cloudflare zone, its API token in hand | Cloudflare is DNS-only here: every wizard hostname is an unproxied grey A on the box's IPv4 (ADR 0029). Zone DNS Edit is all a converged box needs — or ship no token at all and let the cf-CLI device flow mint one (below) |
| The repo on the operator machine | The remote helper needs `paramiko` (a declared dependency). Where the system interpreter lacks it, run the shim through the project venv: `uv run ./bin/dokploy-wizard-remote …` |
| Optional: a Tailscale auth key | Only for the admin host-access lane (`ENABLE_TAILSCALE`, below); the headscale pack manages its own OIDC client end to end and needs nothing from you |
| Optional: AI provider keys | At least one of OpenRouter / OpenCode Go / NVIDIA / a private OpenAI-compatible endpoint turns LiteLLM from idle machinery into a live gateway |

## Seed the env file

```bash
cp .install.env.example .install.env   # full pack list — or .install-min.env.example for the lean proof shape
chmod 0600 .install.env               # it holds the one operator password
```

### Required for a non-interactive install

| Key | Notes |
|---|---|
| `ROOT_DOMAIN` | Zone apex; every hostname and the default `STACK_NAME` derive from it |
| `VPS_HOST` | The box's IPv4 — not a hostname (the planner raises): every grey A record resolves to it; the remote helper reads it as the default `--host` |
| `CLOUDFLARE_API_TOKEN` | Hand-made lane: Zone Read + DNS Edit suffices. `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_ZONE_ID` are optional overrides — the pair is API-resolved from the root domain when unset (the account id rides inside the zone payload; ADR 0029 addendum) |
| …or `CLOUDFLARE_BOOTSTRAP=1` | Tokenless lane (ADR 0029 B5): the interactive cf-CLI device flow mints a zone-scoped `{stack}-wizard` token (Zone Read, DNS Read, DNS Write — the account-token mint lane 403s to OAuth sessions, cf#433/#616), consents once in a browser, stores it at state `cloudflare/token` (0600, ledgered). Once minted it OUTRANKS any env value, every pass verifies it (rotate-on-stale), uninstall revokes it by value, and non-interactive runs never prompt |
| `DOKPLOY_ADMIN_EMAIL` / `DOKPLOY_ADMIN_PASSWORD` | The one operator password every surface shares |
| `PACKS` | Comma list from `moodle,docuseal,seaweedfs,filex,gitea,coder,matrix,headscale`; `filex`/`gitea` imply `seaweedfs`; each pack also honors its `ENABLE_*` flag (with `ENABLE_GITEA` deprecated) |

The Casdoor door is **default ON** — `CASDOOR_ENABLED=0` is the minimal-box
opt-out. The mail contract is host + from-address with credentials OPTIONAL:
the default lane is the internal postfix relay on submission :587, SASL-free,
planned even with no mail pack.

### Conditional / optional

| Key | When |
|---|---|
| `VPS_ROOT_PASSWORD` | Remote-helper only, and only for the FIRST session — see the SSH lane below; plan-neutral either way |
| `ENABLE_TAILSCALE=true` + `TAILSCALE_AUTH_KEY` + `TAILSCALE_HOSTNAME` | Admin host access; optional `TAILSCALE_ENABLE_SSH` / `_TAGS` / `_SUBNET_ROUTES`. (The headscale pack's door login uses its own wizard-managed OIDC client — file-sourced secret, nothing to seed) |
| `OUTBOUND_SMTP_*` | An external relay instead of the internal postfix lane |
| `LITELLM_OPENROUTER_API_KEY`, `LITELLM_OPENCODE_GO_API_KEY`, `LITELLM_NVIDIA_API_KEY` (+`_BASE_URL`), `LITELLM_LOCAL_BASE_URL` | At least one makes the gateway live; none still installs it idle. Tuning: `LITELLM_MODEL_SYNC_*`, `AI_DEFAULT_MODEL_PATTERN` |
| `CODER_COLLABORATOR_PASSWORD_<LOGIN>` | Declared joiners; the password lands in Casdoor and is never reset |
| `CASDOOR_FRONT_DOOR=1` | Welds every surface to the one form (default OFF); `CASDOOR_REQUIRE_MFA=1` adds the Email/TOTP factor; `CASDOOR_GOOGLE_*` / `CASDOOR_GITHUB_*` link social sign-in by verified email |
| `CF_ACME_STAGING=1` | Cutover-only flip: both resolvers ride Let's Encrypt staging; one `modify` carries the swap, in either direction (ADR 0029) |
| `HOST_SWAP_PERCENT` / `HOST_SWAP_MAX_GB` | OOM insurance (ADR 0028): every real pass converges `/swapfile` to a percent of RAM — 50% default, 16 GB cap, grow-only, `0` disables |
| `WIZARD_ALERT_EMAIL` | Enables the alert lane (ADR 0033): edge-triggered `[ALERT]` / `[ALL CLEAR]` mail on disk ≥90%, pending SECURITY updates, firewall/jail/docker down, or certs <30d from expiry (read from `acme.json`, not DNS). `WIZARD_ALERT_FROM` overrides the sender — it defaults to the relay's own `CASDOOR_SMTP_FROM_ADDRESS` so the relay never rejects the message; `WIZARD_ALERT_HEARTBEAT=true` adds the daily one-line posture dump |
| `IMAGE_PIN_AUTO_ADOPT=false` | Digest pins keep observing, never adopt (ADR 0032): quiet-period auto-adoption of drifted digests (default 3 quiet days) is the behavior this brakes; `upgrade --refresh-pins --age-days N` tunes the window per run |
| `CONTABO_API_CLIENT_ID` / `CONTABO_API_CLIENT_SECRET` / `CONTABO_API_USERNAME` / `CONTABO_API_PASSWORD` / `CONTABO_INSTANCE_ID` | Whole-VM snapshots (ADR 0034): the box schedules the provider's **free manual snapshot slots** (count is plan-dependent — the panel shows yours). Credential shape (measured on the 2026 new panel): the account Client ID + Client Secret (Access & Security page) **plus a dedicated sub-user** (Users → Create user → Full access, 2FA *not* forced, invoice mail off, verify its email, set its password at first login) — `CONTABO_API_USERNAME` is the sub-user's address. The legacy per-account API-password entry is gone (the page's Send-link is a login reset) and the IAM client rejects client_credentials, so the sub-user is the only MFA-safe lane; the wizard passes the five values to `cntb` via `CNTB_OAUTH2-*` env (viper upper-cases the flag names and keeps the dashes), never argv; the lane DEFAULTS ON when the five keys exist (provider inferred; `SNAPSHOT_AUTO_BACKUP=false` opts out, `SNAPSHOT_PROVIDER` pins a name explicitly, `SNAPSHOT_MAX_SLOTS` pins the quota by hand) |
| `*_SUBDOMAIN` (e.g. `ONLYOFFICE_SUBDOMAIN`, default `office`) | Per-pack hostname overrides |
| `DOCKER_USERNAME` / `DOCKER_PAT` | Private-image mirrors |
| `WORKSPACE_SUDO_PASSWORD`, `FILEX_SHARED_FOLDERS`, `HERMES_*` | Workspace convenience, shared-drive seeds, Hermes knobs |

### Generated by the wizard — state-backed, never written back to the env file

Dokploy API key · zone token (bootstrap lane) · SeaweedFS access/secret keys ·
LiteLLM virtual keys (`dokploy-ai`, `coder-hermes`, the
`coder-workspace-issuer` and its per-workspace children) · ONLYOFFICE JWT ·
Casdoor app-client secrets · Coder wizard token · Gitea admin token +
provisioner claim · image pins. All at 0600 under the state dir; rotate
through operator action, not silent reinstall.

## Deploy

```mermaid
sequenceDiagram
    actor O as Operator laptop
    participant B as Fresh VPS (Ubuntu 24.04)
    participant CF as Cloudflare DNS
    O->>B: proof — upload repo + .install.env (key or password)
    Note over B: host_prereqs: cage up, swap to RAM% (ADR 0028/0029),<br/>deploy keypair + key-only flip (ADR 0030)
    B->>B: Dokploy bootstrap :3000 + admin + API key
    B->>CF: grey A records, *.<root> wildcard, mail TXT trio
    B->>B: shared core (Postgres, Redis, Postfix, LiteLLM, Casdoor),<br/>then packs in phase order
    O->>B: verify services, inspect-state
    O->>O: collect state + logs locally
    O->>B: second proof pass — expect mode noop
```

On-box (repo already on the VPS) or from the laptop against a fresh box —
the latter is the proven path:

```bash
./bin/dokploy-wizard-remote proof --host <ip> --password '<pw>' --env-file ./.install.env
```

The proof flow packages the repo, uploads it plus the env file, installs
non-interactively, verifies every enabled service, runs `inspect-state`, and
collects state and logs locally. It does NOT run a second install by default;
add `--strict-idempotency` to assert an unchanged box answers noop. A cold
first install routinely takes 10–20 minutes (image pulls dominate), up to an
hour on slow links — never kill it on a short timeout; a `still running …
waiting for output` line means healthy, not stuck.

## The first login flips SSH to key-only

While the box still accepts passwords, the helper connects with the one you
pass (ADR 0030):

1. the box generates its own ed25519 deploy keypair under state `ssh/` (0600),
2. a managed `authorized_keys` line (comment `dokploy-wizard`) is added —
   replace, not append, so a reinstalled stack leaves no key behind,
3. the loopback self-test gates the flip: root MUST answer key auth on
   `127.0.0.1` before the door closes,
4. the drop-in `01-dokploy-wizard.conf` sets `PasswordAuthentication no` +
   `PermitRootLogin without-password` (an `sshd -t` check precedes the reload
   — the box never reloads on a config sshd won't boot),
5. the helper re-verifies over the WAN, then saves the private key beside the
   env file (`.install.env` ⇒ `.install.ssh_ed25519`, 0600) and the public
   key beside it,
6. every later run connects key-first; `--password` becomes optional.

A legacy `99-` drop-in is migrated (name-matched, so a hand-edited file at
our path is still ours). Rollback removes the drop-in, reloads, and removes
the managed line — the cage can close the door but never lock out the owner.
Uninstall parks the keypair to `<state-parent>/host-ssh/` so an operator can
still reach a box they're tearing down. Brakes: `SSH_KEY_DISABLE=true` retires
the lane; the cage brake `HOST_CAGE_DISABLE=true` retires both (a cage
without a key is still root-password SSH on a box whose :22 is the whole
world). **Recovery if the door closes:** the VPS console — the image's own
`50-cloud-init.conf` already answers `PasswordAuthentication yes`, so removing
`/etc/ssh/sshd_config.d/01-dokploy-wizard.conf` and reloading is enough (sshd
first-matches in filename order — that is exactly why ours sorts first), or
append your key to `/root/.ssh/authorized_keys`. Then rerun the install (the
flip is convergent) or `host-ssh --rollback`.

## Day 2

| Command | What it does |
|---|---|
| `modify --env-file .install.env` | Convergence-first: an unchanged box answers `"mode": "noop"` in seconds; drift re-applies exactly the dirty phases |
| `modify --force-phase coder` | Folds one already-completed phase into the plan for one real pass — for apply-side side effects (the identity roster, template-content-only changes). The remote helper forwards the same flag |
| `inspect-state` | Renders the ledger, phase outcomes, and service roster |
| `sync-identities` | Runs the identity lanes standalone (no Dokploy client). The coder phase installs the on-host systemd pair (`dokploy-wizard-identity.timer`) that runs it every 5 minutes — a new Coder user has working Gitea/FileX/LiteLLM identities within minutes, no wizard pass |
| `upgrade --check` | Read-only drift: running digests vs registry digests (floating `:latest` labels lie). Apply snapshots state + `pg_dumpall`s the shared core, writes the state pin that outranks env forever, and reuses the modify flow; majors need `--allow-major`; rollback is the inverse against the snapshot |
| `upgrade --refresh-pins [--age-days N]` | The digest-pin observe pass (ADR 0032): compares registry digests of the pinned tags, records drift, and auto-adopts once a new digest has stood unchanged for the quiet period (default 3 days) — through the same snapshot+health-gated apply; the `dokploy-wizard-pins.timer` pair runs it daily on the identity-timer pattern, and each adoption mails one receipt line |
| `security` | Read-only edge posture: the cage (v4+v6), both jails, the access-log tailer, the report and alert lanes, and the live pin roster (ADR 0033) |
| `verify-jail` | The standing ban-path proof (ADR 0033): fires 21 POSTs at the LiteLLM `/v1` lane from TEST-NET-2 `198.51.100.10` (RFC 5737 — never a real client) bound to the default-route iface, so the request arrives as a stranger (loopback+tailnet are ignoreip'd); asserts the ban AND the `f2b-traefik` jump in DOCKER-USER, always unbans and removes the address, prints receipts |
| `snapshot --now` / `snapshot --status` | Whole-VM rollback points (ADR 0034): take one on demand / show the provider's roster, the plan's slot cap once learned (`max_snapshots`), and the next pass's prune plan; the GFS shape adapts to the cap (full: 3 dailies + oldest ≥7d + oldest ≥14d; cap ≤3: daily tier only; newest never pruned) and the pre-create prune reserves the new snapshot's slot; the `dokploy-wizard-snapshot` timer runs `snapshot --automatic` every 24h and failures mail through the alert lane |
| `uninstall --retain-data\|--destroy-data --confirm-file f` | Ledger-driven physical teardown — the ownership ledger (ADR 0006) is the sole uninstall authority. Always `--confirm-file`; never hand-remove volumes the ledger owns; ad-hoc CLI-created resources are invisible to it |
| `collect-state` | Pulls the remote state dir + logs down for local inspection |

The remote mirror covers the lifecycle directly —
`./bin/dokploy-wizard-remote {install, modify, upgrade, sync-identities,
uninstall, inspect-state, proof}` — plus the ops verbs
`{snapshot, verify-jail, security}`, with `upgrade --check` /
`--litellm|--casdoor <tag> --confirm-file` / `--refresh-pins [--age-days N]`
on the remote side too, and the proof flow
collecting state and logs locally at the end.

**The quiet machinery speaks by mail.** With `WIZARD_ALERT_EMAIL` set, a
digest-pin adoption (ADR 0032) sends one receipt line, and snapshot
failures (ADR 0034) plus the alert lane's own red/green transitions
(ADR 0033) arrive as edge-triggered `[ALERT]` / `[ALL CLEAR]` pairs —
nothing between transitions. All of it rides the shared-core relay
container via `docker exec <postfix> sendmail`: no new listener, no new
package, and failures land in syslog and state `mail.err` instead of
raising a wizard pass.

## State directory

The box's state dir (default `/root/dokploy-wizard/state` under the remote
helper; `--state-dir` locally) is the whole memory of the install:

| Artifact | Role |
|---|---|
| `raw-input.json` | The env values the converged pass ran on — the modify classifier compares against it (it is PII-bearing: host, emails, declared logins) |
| `desired-state.json` / `applied-state.json` / `plan.json` | The plan and its result |
| `ownership-ledger.json` | The sole uninstall authority (ADR 0006) |
| `host-cage.json` / `host-swap.json` / `host-ssh.json` | Outcomes of the three host convergence lanes, each with its rollback facts |
| `ssh/` | The deploy keypair (0600/0644) — mirrored beside your env file |
| `casdoor/` (seed, groups, coder-collaborators, identity reweld) | Door provisioning facts |
| `headscale/casdoor-ts-oauth-client.json` | The headscale OIDC client secret the wizard fully manages (0600) |
| `gitea-provisioner.json`, `filex-provisioner.json`, `filex-office-jwt.json`, `casdoor-clients.json`, `litellm-generated-keys.json`, `seaweedfs-generated-secrets.json`, `casdoor-provisioner.json`, `coder-wizard-token.json`, `litellm-image-pin.json`, `casdoor-image-pin.json` | Generated credentials and version pins — the pins outrank env on every later pass |
| `image-pins.json` | The ADR 0032 digest-pin roster: the running digest first observed for every wizard-managed image, registry-drift records, and the quiet-period adoption log the mail receipts quote |
| `idempotency.json`, `inspection-snapshot.json`, `self-check.json` | Proof-run records |
| `logs/` | The run logs `collect-state` mirrors down |

The report lane writes **outside** the state dir:
`/var/lib/dokploy-wizard/report/` is goaccess-generated static HTML
(ADR 0033) — regenerable at any time, safe to delete, served on `:8124` to
loopback and the tailnet only.

## Failure lanes

- **A run died at the Dokploy bootstrap health check** — remove the half-built
  bootstrap first (`docker service rm dokploy dokploy-postgres`, then `docker
  rm -f` the draining task containers and `docker volume rm dokploy
  dokploy-postgres`), or the surviving volume's old password crash-loops the
  reinstall while the wizard waits; a port-3000 preflight rejection means the
  old services were not fully removed.
- **Removing a `CODER_COLLABORATOR_PASSWORD_*` line raises the plan
  classifier** — the per-surface retire lane is owed (ADR 0008 addendum);
  delete the matching keys from the box's state `raw-input.json` and rerun.
- **A coder push dies on a registry timeout** (`registry.terraform.io`) —
  upstream flake, measured twice: rerun the same `modify --force-phase coder`
  once before investigating. A push that HANGS with no job logs is your
  template's HCL, not the network: a parse failure becomes a silent init
  stall. Pre-gate with the pinned binary — `terraform init && terraform
  validate` on the uploaded dir costs seconds. A version whose import was
  canceled is burned (no delete verb at the pin): changing template content
  re-pushes, and the wizard fails loudly rather than no-op'ing (ADR 0019
  tombstone addendum).
- **Your operator IP vanishes from SSH** mid-session — the sshd jail is alive
  (the cage ships fail2ban); the ban expires, or wait it out from the VPS
  console. Retrying a transient connect error once is safe; the wizard is
  convergent.
- **A workspace stuck in `stopping` with a log-less running job** — restart
  the coder server container (ADR 0019's stop-wedge ladder); do NOT
  `docker rm -f` the workspace container, that strands the handshake.
