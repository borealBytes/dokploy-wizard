# Dokploy Wizard

Dokploy Wizard is a Python-first installer for standing up a real self-hosted
stack on a fresh Ubuntu VPS: Dokploy as the control plane, Cloudflare as a
DNS provider (nothing more), opt-in Tailscale host access, and a set of
opinionated application packs. Public ingress lands directly on the box: every
wizard hostname resolves to an unproxied grey-cloud A record on `VPS_HOST`
(ADR 0029), TLS terminates in Dokploy's Traefik on Let's Encrypt certificates,
and the host itself carries the perimeter — a UFW + DOCKER-USER + fail2ban
cage — because with grey cloud the whole box is exposed, not just :443.
Identity has one home: Casdoor is the shared-core provider every pack
federates against (ADR 0020), and one flag makes it the box's single login
experience. This is not a scaffold or a mock planner: it performs real
deployment, real rerun/modify/uninstall flows, validated on fresh-VPS rebuilds
and an in-place reference box ([how we prove it](docs/validation.md)).

## What it installs

- **Dokploy** as the deployment control plane
- **Cloudflare DNS** — every wizard hostname is an unproxied grey A record on
  the box's IPv4; Traefik mints its own TLS (HTTP-01 per hostname, plus a
  DNS-01 wildcard for workspace-app hosts). A host cage (UFW + DOCKER-USER +
  fail2ban) is the perimeter the proxy used to provide
- **Cloudflare Access** OTP — retired. Identity is Casdoor's job; the
  `cloudflare_access` phase survives as a teardown lane that sheds tunnel-era
  gates (ADR 0029), and a stack's zone footprint leaves with the stack
- **Tailscale** for opt-in private/admin host access
- **Shared Core**: PostgreSQL, Redis, a Postfix mail relay, the LiteLLM AI
  gateway, and the Casdoor identity provider
- **Application packs**: Moodle, DocuSeal, SeaweedFS (S3-compatible storage),
  FileX (web file manager with a bundled ONLYOFFICE editing sidecar on its own
  hostname), Gitea (rootless, repos on its own volume, LFS in a wizard-owned
  bucket), and Coder with a single seeded Ubuntu + VS Code workspace template
  (Hermes Desktop). `filex`/`gitea` imply `seaweedfs`. Optional packs also
  cover Headscale (self-hosted tailnet control plane) and Matrix (a Synapse
  homeserver). The AI-advisor and Nextcloud Files packs this repo once shipped
  were removed in code; uninstall still cleans their ledger entries for older
  boxes that ran them.

## The box, in seven screens

Every frame came off a live box via the screenshot studio in
[`screenshots/`](screenshots/README.md) — real URLs, real logins, fail-closed
auth checks — redacted deterministically. The full tour and complete gallery:
[docs/TOUR.md](docs/TOUR.md) (index: [screenshots/TOUR.md](screenshots/TOUR.md)).

The stack has exactly one password prompt: Coder, FileX, Gitea, LiteLLM,
Matrix, Headscale, and Moodle all bounce unauthenticated visitors to the same
Casdoor screen — and Coder offers nothing else, one button. Dokploy stays
local (the break-glass anchor; the door needs an anchor that is not the door);
DocuSeal's free image is the one measured gap — its SAML lane lives in the
private Pro image, so its login stays local (ADR 0020 addendum; the optional
Access front it could once ride is retired with ADR 0029).

| The Casdoor sign-in — the stack's only password prompt | Coder's login page under the door |
|---|---|
| ![Casdoor login](screenshots/door/door-login.png) | ![Coder login — Casdoor only](screenshots/coder/coder-login.png) |
| ![FileX](screenshots/filex/filex-files.png) | ![Gitea home](screenshots/gitea/gitea-home.png) |
| ![OpenCode Web in the workspace](screenshots/coder/coder-workspace-opencode.png) | ![Hermes Desktop in the workspace](screenshots/coder/coder-workspace-hermes.png) |

One Coder workspace per person: Ubuntu, VS Code (code-server), a baked
toolchain, the agent desk — OpenCode's Web UI and Hermes Desktop — every model
behind the person's own LiteLLM key; files on versioned object storage with
in-browser editing; git welded to the same door.

Every service is an ordinary Dokploy project on the box's own engine —
inspectable, restartable by hand. Day 2 has a terminal lane too: the official
dokploy CLI (ADR 0026) reads back the exact roster the wizard owns, and since
ADR 0027 the wizard itself drives that same CLI post-bootstrap — REST survives
only where a token must first be minted and at measured flag-shape gaps
(`DOKPLOY_WIZARD_TRANSPORT` ∈ auto|cli|rest).

| The Day-2 roster, straight from the official CLI |
|---|
| ![dokploy CLI project all](screenshots/day2/cli-dokploy.png) |

> Frame pending re-shoot: this capture predates the direct-ingress cutover and
> still lists the retired `cloudflared` row (ADR 0029). The command is current.

## The architecture, in one paragraph

A pass resolves an env file into a desired state (stack name, hostnames, pack
selection, secrets), runs preflight against the host, bootstraps Dokploy and
mints (or reuses) its API key, converges the zone — grey A records, the
`*.<root>` wildcard, and the mail-gated SPF/DMARC TXT trio — plus the Traefik
direct-edge posture, then applies Shared Core (Postgres, Redis, Postfix,
LiteLLM with its model-sync sidecar, Casdoor — so every later pack is born
federated), then each enabled pack in phase order, closing on the
always-applicable Access teardown sweep. Packs deploy as ordinary Dokploy
compose projects; the coder phase also installs the on-host systemd identity
timer. Uninstall is ledger-driven physical teardown — the ownership ledger
(ADR 0006) is the sole uninstall authority — with a quiescence wait that fails
loudly on survivors. Deep dives: [ingress and the host
cage](docs/ingress-and-cage.md) · [the unified
door](docs/identity-and-door.md) · [the LiteLLM
gateway](docs/litellm-gateway.md) · [validation](docs/validation.md).

## Quick start

```bash
cp .install.env.example .install.env   # or .install-min.env.example for the lean proof shape
chmod 0600 .install.env                # it holds the one operator password
$EDITOR .install.env
./bin/dokploy-wizard install --env-file ./.install.env --non-interactive
```

Guided first run (no env file yet): `./bin/dokploy-wizard install` prompts for
domains, credentials, and pack selection, writes a reusable env file, and runs
the same flow. From a laptop against a fresh VPS, the remote helper packages
the repo, uploads it plus `.install.env`, installs, verifies every enabled
service, runs `inspect-state`, and collects state and logs locally — see the
[validation deep dive](docs/validation.md) for the proof flow, its
`--strict-idempotency` mode, and the lower-level harness:

```bash
./bin/dokploy-wizard-remote proof --host <ip> --password <pw> --env-file ./.install.env
```

### Required keys

A non-interactive install is fully described by these keys — everything else
is optional, defaulted, or wizard-generated:

| Key | Notes |
|---|---|
| `ROOT_DOMAIN` | Zone apex; every hostname and the default `STACK_NAME` derive from it |
| `VPS_HOST` | The box's IPv4 — not a hostname (the planner raises): every grey A record resolves to it (ADR 0029); the remote helper reads it as the default `--host` |
| `VPS_ROOT_PASSWORD` | Remote-helper only: stands in for `--password`; plan-neutral either way |
| `CLOUDFLARE_API_TOKEN` | Zone DNS Edit on the target zone is all a converged box needs — Cloudflare's whole job is the grey A records; hand-made tokens stay authoritative forever. `CLOUDFLARE_ACCOUNT_ID` is required on this lane; `CLOUDFLARE_ZONE_ID` is API-resolved when unset |
| `CLOUDFLARE_BOOTSTRAP` | The tokenless door (ADR 0029 B5): `1` opts an interactive install into the cf-CLI device flow that mints the `{stack}-wizard` zone-scoped token (Zone Read + DNS Edit) at state `cloudflare/token` (0600, ledgered). Once minted it OUTRANKS any env value, every pass verifies it (rotate-on-stale), uninstall revokes by value, and non-interactive runs never prompt |
| `DOKPLOY_ADMIN_EMAIL` / `DOKPLOY_ADMIN_PASSWORD` | The one operator password every surface shares |
| `PACKS` | Comma list from `moodle,docuseal,seaweedfs,filex,gitea,coder,matrix,headscale`; `filex`/`gitea` imply `seaweedfs`; each pack also honors its `ENABLE_*` flag, with `ENABLE_GITEA` deprecated and unread one release later |
| `CASDOOR_*` block | The door is default ON (`CASDOOR_ENABLED=0` is the minimal-box opt-out). SMTP contract = host + from-address, credentials OPTIONAL: the default lane is the internal postfix relay on submission :587, SASL-free, planned even with no mail pack. Social sign-in (`CASDOOR_GOOGLE_*`/`_GITHUB_*`) links by verified email; `CASDOOR_REQUIRE_MFA=1` adds an Email/TOTP factor; `CASDOOR_FRONT_DOOR=1` (default OFF) welds every surface to the one form — mechanics in [the door deep dive](docs/identity-and-door.md) |
| `CF_ACME_STAGING` | Cutover-only flip (ADR 0029): while on, both ACME resolvers ride the Let's Encrypt staging directory and the box ships the staging trust bundle; one `modify` pass carries the whole cutover, and flipping it off converges the production issuer |
| `HOST_SWAP_PERCENT` / `HOST_SWAP_MAX_GB` | OOM insurance (ADR 0028): every real pass converges `/swapfile` to a percentage of the host's RAM — 50% default, 16 GB cap, grow-only, `0` disables. `HOST_CAGE_DISABLE=true` is the debug hatch that leaves firewall, fail2ban, and Docker daemon posture untouched |
| `ONLYOFFICE_SUBDOMAIN` | The FileX pack's editing-sidecar hostname (default `office`) — one of the per-pack `*_SUBDOMAIN` overrides |

Everything else — `STACK_NAME`, `TZ`, the hostname overrides, the
`ENABLE_TAILSCALE` host-access set, `OUTBOUND_SMTP_*`, collaborator passwords,
`FILEX_SHARED_FOLDERS`, `WORKSPACE_SUDO_PASSWORD`, the `HERMES_*` knobs,
`DOCKER_USERNAME`/`DOCKER_PAT`, the `LITELLM_MODEL_SYNC_*` tuning, and the
image-pair overrides (state pins outrank env) — is documented in the examples
and per-pack deep dives; the `HOST_*` probe declarations are plan-neutral by
construction. Two retirement notes: `CLOUDFLARE_ACCESS_OTP_EMAILS` survives
only as a legacy field the teardown lane reads — setting it provisions
nothing; clearing it on an Access-era box triggers the sweep — and
`CLOUDFLARE_TUNNEL_TOKEN`/`NAME` are ignored on every pass, with one
inspect-state INFO line for each (ADR 0029 B6).

## Lifecycle

```bash
./bin/dokploy-wizard modify --env-file ./.install.env --non-interactive [--force-phase coder]
./bin/dokploy-wizard inspect-state --env-file ./.install.env --state-dir .dokploy-wizard-state
./bin/dokploy-wizard sync-identities --env-file ./.install.env --state-dir .dokploy-wizard-state
./bin/dokploy-wizard upgrade --env-file ./.install.env --check
./bin/dokploy-wizard upgrade --env-file ./.install.env --litellm v1.84.0-stable --non-interactive --confirm-file fixtures/upgrade.confirm
./bin/dokploy-wizard uninstall --retain-data  --non-interactive --confirm-file fixtures/retain.confirm
./bin/dokploy-wizard uninstall --destroy-data --non-interactive --confirm-file fixtures/destroy.confirm
```

- **`modify` is convergence-first.** An unchanged box answers `"mode": "noop"`
   in seconds; side effects that live inside a phase's apply (the Gitea
   identity roster; a Coder `main.tf` edit with no state delta) converge with
   `--force-phase <phase>` — one already-completed phase, one real pass. The
   remote helper forwards the same flags.
- **`sync-identities`** runs the identity lanes standalone (FileX pre-stand,
   Gitea spring + claim ledger, LiteLLM user upsert). The coder phase installs
   the on-host systemd pair (`dokploy-wizard-identity.timer`) that runs it
   every 5 minutes, so a new Coder user has working Gitea and FileX accounts
   within minutes, no wizard pass.
- **`upgrade` is gated.** `--check` is read-only drift (running digests vs
   registry digests — floating `:latest` labels lie). Applying a tag snapshots
   state, `pg_dumpall`s the shared core, writes the state pin that outranks
   env on every later pass, and reuses the modify flow; majors need
   `--allow-major`, rollback is the inverse against the snapshot.
- **Uninstall is the confirm-file law.** Always `--confirm-file`; retain or
   destroy, ledger-scoped, quiescence-verified. Generated values (Dokploy API
   key, SeaweedFS secrets, LiteLLM virtual keys, lane tokens, image pins) are
   state-backed at 0600 — rotate through operator action, not silent reinstall.

What a person joining does to the box — one org row, then the timer
reconciles every identity surface before the first login — is the door story:
[docs/identity-and-door.md](docs/identity-and-door.md#what-converges-when-a-person-joins).

## The login matrix

Measured on the proven box; paths are the real login routes (`/login` on
Dokploy, for example, is a 404 page — the form is served at `/`):

| Surface | Sign-in route | Credential model |
|---|---|---|
| Dokploy | `https://dokploy.<root-domain>/` | admin email + stack password, then API key. **Local form is the anchor, by doctrine**: the control-plane API path must work while the door is down; the cage fronts :80/:443 and raw :3000 never answers off-box |
| Casdoor | `https://auth.<root-domain>/login/<org>` — the org-scoped page (bare `/login` defaults to the built-in org and answers user-not-found for member accounts) | the stack's one password prompt under the front door; plus an Email/TOTP factor when `CASDOOR_REQUIRE_MFA` |
| Coder | `https://coder.<root-domain>/login` | under the door, **welded**: `CODER_DISABLE_PASSWORD_AUTH` ships only after every roster row reads the `oidc` login type, and the page offers a single OIDC option — no email form, no password field |
| Gitea | `https://gitea.<root-domain>/user/login` | `<login>` or real email + stack password; under the door the page answers `303 → /user/oauth2/casdoor` — a zero-click bounce; basic auth unchanged for the API and git-over-HTTPS |
| FileX | `https://filex.<root-domain>/admin/login` | admin email + stack password; `?local=1` keeps the break-glass form when the page auto-bounces |
| ONLYOFFICE | `https://office.<root-domain>` (no login page) | none — JWT on every hop; opens only from an authenticated FileX editor session |
| DocuSeal | `https://docuseal.<root-domain>/sign_in` | admin email + stack password — the one measured gap: the free image ships no omniauth/saml gem (SAML is the private Pro image), so it stays local-auth |
| LiteLLM | `https://litellm.<root-domain>/ui/login` | admin email + stack password, or the Casdoor button when `LITELLM_SSO_ENABLED=1` (ships with the door; `/fallback/login` keeps the form; the wizard's master-key lane never logs in) |
| Moodle | `https://moodle.<root-domain>/login/index.php` | the login button 302s into Casdoor; the issuer rows live in Moodle's own database (the API *is* the rows). What stays Moodle's own is its internal auth — courses, roles, its admin: federated login, application-internal identity, not "non-federated" |
| Matrix | `https://matrix.<root-domain>` — no local login page: `/login` is a 404 and the welcome page defers to the spec SSO redirect, which 302s into Casdoor with the wizard client and PKCE | MXIDs are the door's login names (`claims.user_id = preferred_username`). Protocol federation (server-to-server) is Synapse's default and untouched — the door note is about the login lane only |
| Headscale | no web UI: the CLI speaks the unix socket and an API key; node registration is a per-registration 302 into the door with PKCE | claim-mapped nodes (`preferred_username`). The edge must be DNS-only — Cloudflare's proxy hop drops the TS2021 upgrade POST |
| SeaweedFS | (internal-only `<stack>-s3.internal`) | access key + secret key, wizard-generated or env-provided; never published — re-exposure needs an identity story |

With **`CASDOOR_FRONT_DOOR=1`** (default OFF) those door notes become live
behavior: the flag moves where a human types, not what break-glass exists.
Casdoor's app rows carry the real single-login pair (`enableSigninSession` +
`enableAutoSignin`) so its portal is a launcher of deep-link tiles that never
asks twice; Coder converts and welds in one pass (ADR 0020 correction 21);
the one password is typed at Casdoor and lives in Casdoor while the surfaces
keep it as break-glass, not as a front entrance. Full per-surface mechanics:
[docs/identity-and-door.md](docs/identity-and-door.md).

## The AI gateway, briefly

LiteLLM is always installed as core infrastructure — the single internal AI
passthrough in Shared Core, beside Postgres, Redis, Postfix, and Casdoor:
services call LiteLLM, LiteLLM calls the upstream providers. The operator env
file stays flat; the wizard reads provider keys and generates the nested
config, with strict precedence — the pinned `local-model.internal/unsloth-active`
alias when a private OpenAI-compatible endpoint is configured (legacy values
spelling `local/unsloth-active` resolve to it), the resolved `AI_DEFAULT_*`
route first-boot for OpenCode Go or NVIDIA, then explicit `alias=target` pairs
(wildcards rejected) for OpenRouter. At least one of
`LITELLM_OPENROUTER_API_KEY`, `LITELLM_OPENCODE_GO_API_KEY`,
`LITELLM_NVIDIA_API_KEY` (+ `_BASE_URL`), or `LITELLM_LOCAL_BASE_URL` turns it
into a real gateway; none configured still installs the machinery idle.
Services receive wizard-managed virtual keys — `dokploy-ai`, `coder-hermes`,
and the `coder-workspace-issuer` whose child keys (`<login>-<workspace>`,
deterministic) each workspace mints for itself — generated once, stable across
reruns, stored in the state directory, not written back into
`.install.env`. OpenCode Web inherits wizard-managed LiteLLM defaults through
the shared Coder AI gateway env rather than a dedicated key record. Every wizard-managed template installs the OpenCode CLI and the Pi coding agent
and pre-seeds OpenCode, Pi, and Copilot BYOK with the live alias list, so agents
are pre-wired on first boot. The public `litellm.<root-domain>` admin URL is
supposed to be guarded, not publicly healthy: anonymous checks answer the
door's `302` on SSO boxes or LiteLLM's own `401`/`403`, never an
unauthenticated `200`, and the QA harness proves ingress, internal readiness
through `docker run --rm --network …`, and the `tailscale ssh` admin path.

### Model autosync

A sidecar (`<stack-name>-shared-litellm-sync`) polls every configured
upstream's catalog and registers new models as `sync/<source>-<model-id>`
deployments through the admin API — OpenRouter's leaderboard-curated top paid
and `:free` picks, OpenCode Go's whole live catalog, NVIDIA's chat-probed free
set, and your own endpoint's `/v1/models` under `sync/<host>-*` (a tailnet
vLLM box is named for the machine that answers). Aliases and admin-UI
additions are never touched; only wizard-tagged `sync/...` deployments prune;
`general_settings.store_model_in_db` survives restarts; consumer key
allowlists refresh each cycle, so new models are callable without a rerun.
`LITELLM_MODEL_SYNC_ENABLED=0` disables the sidecar and
`LITELLM_MODEL_SYNC_INTERVAL_MINUTES` (min 5) sets the cadence;
`AI_DEFAULT_MODEL_PATTERN` publishes a stable `sync/default-chat` alias the
sidecar retargets from the live catalog, so upstream renames cost a sync cycle
instead of a reinstall. The free tier's ≤5-user cap is documented policy — no
license, ever; the group claim is the growth lever. Probe mechanics, cost
data, and every knob: [docs/litellm-gateway.md](docs/litellm-gateway.md).

## The packs, in depth

- [Coder workspaces](docs/packs/coder-workspaces.md) — one template,
  click-through tiles, declared collaborator passwords, `~/private` +
  group-gated `~/shared` over the S3 door, app hosts on the wildcard
- [FileX](docs/packs/filex.md) — the single `Shared` team storage, the
  ONLYOFFICE sidecar, the admin-scope lane token, versioned attribution
- [Gitea](docs/packs/gitea.md) — the CLI-authoritative roster, the zero-click
  door bounce, private by default

Headscale, Matrix, and Moodle ride the door deep dive; their pack wiring
follows the same ledger discipline.

## Project layout, checks, and caveats

- `src/dokploy_wizard/cli.py` — lifecycle entrypoint; `networking/`,
  `dokploy/`, `casdoor/`, `packs/`, `tailscale/` — the deployment backends;
  `templates/` — Coder template assets; `tests/` — the coverage.
- Local checks: `pytest -q`, `ruff check .`, `mypy .`; focused favorites:
  `tests/unit/test_filex_pack.py`, `tests/unit/test_gitea_pack.py`,
  `tests/test_cli.py`.
- This is a **fresh-host** workflow, not a general migration framework; test
  on a disposable VPS first. The ownership ledger is the uninstall authority
  — do not hand-remove Docker volumes or networks outside the wizard, and
  ad-hoc resources created through the Dokploy CLI are invisible to the
  ledger and uninstall will not clean them.
- Dokploy's panel stays public at `dokploy.<root-domain>` with local-auth
  doctrine; a door-side login for Dokploy is still owed (ADR 0020), and the
  retired Access lane is not coming back to fill that hole. The door's
  remaining box measurements live as the §H ledger in
  `docs/plans/casdoor-front-door-workspec.md`.
- Next: public S3 re-exposure once there is an identity story; Dokploy behind
  the door once a machine-auth control path is safe; `*.coder.<root-domain>`
  as the app-host default (the fee-free off-tunnel TLS shipped with ADR 0029 —
  only the default flip is left).

## Summary

Dokploy Wizard installs a real, stateful self-hosted stack: Dokploy
bootstrapped, grey-A ingress with the box holding its own TLS and perimeter,
one identity door, application packs that reconcile their own rosters, and
model consumers routed through a gateway that attributes every call to a
person and a machine — built around a real fresh-VPS proof workflow and
intended as the baseline for repeatable full rebuilds.
