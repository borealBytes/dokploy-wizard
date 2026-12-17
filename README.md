# Dokploy Wizard

Dokploy Wizard is a Python-first installer for standing up a real self-hosted
stack on a fresh Ubuntu VPS. Dokploy is the control plane; every wizard service
is an ordinary Dokploy project on the box's own engine — inspectable,
restartable by hand. Cloudflare is DNS-only: every hostname is an unproxied
grey A record on the box's IPv4 and Traefik mints its own Let's Encrypt
certificates (ADR 0029), so the host itself carries the perimeter — a UFW +
DOCKER-USER + fail2ban cage. Identity has one home: Casdoor is the shared-core
provider every pack federates against, and one flag (`CASDOOR_FRONT_DOOR=1`)
makes it the box's single login experience (ADR 0020). Every model call rides
the LiteLLM gateway, attributed to a person and a machine. This is not a
scaffold or a mock planner: it performs real deployment, real
rerun/modify/uninstall flows, validated on fresh-VPS rebuilds and an in-place
reference box ([how we prove it](docs/validation.md)).

## What lands on a box

| Layer | What ships | Notes |
|---|---|---|
| Control plane | **Dokploy** | bootstrapped, admin account, API key; panel keeps its local login — the door needs an anchor that is not the door |
| Edge | **Cloudflare DNS + Traefik TLS** | grey A per hostname, `*.<root>` + `*.coder.<root>` wildcards, mail SPF/DMARC TXT trio; HTTP-01 per hostname + DNS-01 for workspace-app hosts |
| Perimeter | **host cage** | UFW + DOCKER-USER (v4+v6 drops) + fail2ban (sshd and panel jails); system-default headers incl. HSTS 2y; full-traffic JSON access log feeding the jail, a zero-idle static traffic report, and edge-triggered mail alerts (ADR 0033); the panel's raw :3000 never answers off-box; `HOST_CAGE_DISABLE=true` is the debug hatch |
| Host lanes | **swap + SSH key** | `/swapfile` converges to 50% of RAM (ADR 0028); root SSH becomes key-only after the first session, deploy key saved beside your env file (ADR 0030) |
| Shared core | **Postgres, Redis, Postfix relay, LiteLLM, Casdoor** | one core, per-pack allocations; every later pack is born federated; the mail relay ships SASL-free on :587 |
| AI gateway | **LiteLLM + model autosync** | provider keys from env, wizard-managed virtual keys, `sync/*` deployments registered from live catalogs — [deep dive](docs/litellm-gateway.md) |
| Packs | **Moodle · DocuSeal · SeaweedFS · FileX · Gitea · Coder · Matrix · Headscale** | `filex`/`gitea` imply `seaweedfs`; FileX carries an ONLYOFFICE editing sidecar on its own hostname; Coder seeds one Ubuntu + VS Code template (Hermes Desktop) and the on-host identity timer; optional tailnet access (join and/or box-hosted, ADR 0036) rides the `TAILNETS` list, with credentials via the sign-in-once claim lane (ADR 0037) or a pasted reusable key |
| Supply chain | **digest-pinned images, quiet-period auto-adopt** | every wizard-managed image pinned to the digest it runs on; registry drift adopts after three quiet days through the snapshot+health-gated apply — one receipt email per adoption (ADR 0032) |
| Backups | **provider-swappable VPS snapshots** | Contabo first: the box schedules its own free manual snapshot slots via the first-party CLI — whole-VM crash-consistent rollback points, GFS roster in ≤5 slots (ADR 0034) |
| Day 2 | **official dokploy CLI** | the operator's terminal lane, and the wizard's own post-bootstrap transport (ADR 0026/0027) |

## The architecture

```mermaid
graph TB
    B["browser"] --> CF["Cloudflare DNS — grey A, unproxied"]
    CF --> EDGE["Traefik :443 — Let's Encrypt per hostname"]
    CAGE["host cage: UFW + DOCKER-USER + fail2ban"] -.- EDGE
    EDGE --> DP["Dokploy — local auth, the anchor"]
    EDGE --> AU["Casdoor — the one door"]
    EDGE --> APPS["Coder · FileX · Gitea · LiteLLM · Moodle · Matrix · Headscale · DocuSeal"]
    APPS -.->|"OIDC / SAML"| AU
    DP -->|"CLI / API"| APPS
    AU --> PG[("shared-core Postgres")]
    APPS --> PG
    APPS -.->|"S3"| SW[("SeaweedFS")]
```

A pass resolves the env file into a desired state, runs preflight, bootstraps
Dokploy, converges the zone and the Traefik direct-edge posture, applies
Shared Core, then each enabled pack in phase order. Uninstall is ledger-driven
physical teardown — the ownership ledger (ADR 0006) is the sole uninstall
authority, with a quiescence wait that fails loudly on survivors.

## The stack, in six frames

Every frame comes off a live box via the screenshot studio in
[`screenshots/`](screenshots/README.md) — real URLs, real logins, fail-closed
auth checks — redacted deterministically.

| The Casdoor sign-in — the stack's one password prompt | Coder's login under the door |
|---|---|
| ![Casdoor login](screenshots/door/door-login.png) | ![Coder login](screenshots/coder/coder-login.png) |
| ![FileX files](screenshots/filex/filex-files.png) | ![Gitea home](screenshots/gitea/gitea-home.png) |
| ![OpenCode Web in the workspace](screenshots/coder/coder-workspace-opencode.png) | ![The Day-2 roster from the official CLI](screenshots/day2/cli-dokploy.png) |

Full tour, every surface: [docs/TOUR.md](docs/TOUR.md).

## Quickstart

```bash
cp .install.env.example .install.env   # or .install-min.env.example for the lean proof shape
chmod 0600 .install.env                # it holds the one operator password
$EDITOR .install.env
./bin/dokploy-wizard install --env-file ./.install.env --non-interactive
```

Guided first run (no env file yet): `./bin/dokploy-wizard install` prompts for
domains, credentials, and pack selection, writes a reusable env file, and runs
the same flow. The same first run also ships as a first-class terminal app:
`./bin/dokploy-wizard tui` (optional extra: `uv sync --extra tui` /
`pip install 'dokploy-wizard[tui]'`) asks every question with a where-to-get-it
hint, pairs the Cloudflare device flow in-pane, writes the same `.install.env`
(0600), and runs install / proof / modify / snapshot / uninstall through the
remote helper's own code — a front-end over the engine, never a second one
(ADR 0035). The per-screen walkthrough, the dry-run env artifact, and the
post-run box-status pass live in [docs/tui.md](docs/tui.md). From a laptop
against a fresh VPS, the remote helper packages
the repo, uploads it plus `.install.env`, installs, verifies every enabled
service, runs `inspect-state`, and collects state and logs locally:

```bash
./bin/dokploy-wizard-remote proof --host <ip> --password <pw> --env-file ./.install.env
```

A non-interactive install is fully described by a handful of keys —
`ROOT_DOMAIN`, `VPS_HOST`, `CLOUDFLARE_API_TOKEN` (account and zone IDs are
auto-resolved from the zone payload; or `CLOUDFLARE_BOOTSTRAP=1` to let the
cf-CLI device flow mint the zone token — one browser consent, one checkbox to
leave ticked), `DOKPLOY_ADMIN_EMAIL` / `DOKPLOY_ADMIN_PASSWORD`, and `PACKS`.
The Casdoor door is default ON; everything else is optional, defaulted, or
wizard-generated (always state-backed at 0600, never written back to your env
file). On a **Contabo** VPS, four more keys — the API client pair plus a
dedicated [second (sub-user) account](docs/deployment.md#contabo-the-second-account-automated-snapshots)
(instance id auto-discovered) —
turn on automated whole-VM snapshots (ADR 0034); other providers keep manual
provider images today, and the lane is provider-swappable by design. Full
seeding table, the five-step easy path, both Cloudflare lanes, the zone-collision
rules, and the first-login SSH mechanics:
[docs/deployment.md](docs/deployment.md).

## Where you sign in

| Surface | Route | Credential model |
|---|---|---|
| Dokploy | `dokploy.<root>/` | admin email + stack password; local form is the anchor by doctrine |
| Casdoor | `auth.<root>/login/<org>` | the stack's one password prompt; Email/TOTP factor with `CASDOOR_REQUIRE_MFA` |
| Coder | `coder.<root>/login` | welded under the door: a single OIDC option, no password field |
| Gitea | `gitea.<root>/user/login` | zero-click `303 → /user/oauth2/casdoor` under the door; basic auth stays for API and git |
| FileX | `filex.<root>/admin/login` | auto-bounce to the door; `?local=1` keeps break-glass |
| ONLYOFFICE | `office.<root>` | no login page — JWT on every hop, opens from an authenticated FileX session |
| DocuSeal | `docuseal.<root>/sign_in` | the one measured gap: local stack-password login (the free image ships no SAML gem) |
| LiteLLM | `litellm.<root>/ui/login` | stack password, or the Casdoor button with the door; `/fallback/login` keeps the form |
| Moodle | `moodle.<root>/login/index.php` | login button 302s into Casdoor; courses and roles stay Moodle's own |
| Matrix | `matrix.<root>` | no local page: the spec SSO redirect 302s into Casdoor; MXIDs are the door's login names |
| Headscale | CLI + API key on the unix socket | node registration 302s into the door with PKCE; claim-mapped nodes |
| SeaweedFS | `<stack>-s3.internal` (not published) | access key + secret key; re-exposure needs an identity story |

With the front door ON, every bounce above lands on the same form and the
portal becomes a launcher of deep-link tiles that never asks twice —
per-surface mechanics: [docs/identity-and-door.md](docs/identity-and-door.md).

## Lifecycle

| Command | What it does |
|---|---|
| `modify` | Convergence-first: an unchanged box answers `"mode": "noop"` in seconds; `--force-phase <phase>` folds one completed phase into the plan for one real pass |
| `inspect-state` | The ledger, phase outcomes, and service roster |
| `sync-identities` | The identity lanes standalone; the coder phase installs the systemd timer that runs it every 5 minutes, so new Coder users get working accounts with no wizard pass |
| `upgrade --check` | Read-only drift (running digests vs registry digests); apply snapshots state, dumps the shared core, and pins by digest — majors need `--allow-major` |
| `uninstall --retain-data\|--destroy-data` | Ledger-scoped teardown; always `--confirm-file`, never skip confirmation |

Generated values (Dokploy API key, SeaweedFS secrets, LiteLLM virtual keys,
image pins) live in the state directory at 0600 — rotate through operator
action, not silent reinstall.

## Docs map

| Page | For |
|---|---|
| [docs/deployment.md](docs/deployment.md) | the operator path: prerequisites, env seeding, proof flow, first-login SSH key lane, day-2 commands, state dir, recovery lanes |
| [docs/TOUR.md](docs/TOUR.md) | the walkthrough: one section per app and per host layer, with the full 63-frame gallery |
| [docs/HISTORY.md](docs/HISTORY.md) | the repo's memory: eras, the pack graveyard, the open ledger of what is owed |
| [docs/ingress-and-cage.md](docs/ingress-and-cage.md) · [docs/identity-and-door.md](docs/identity-and-door.md) · [docs/litellm-gateway.md](docs/litellm-gateway.md) | deep dives: the edge, the door, the gateway |
| [docs/security-monitoring.md](docs/security-monitoring.md) | the box's own dashboard + alarm: the GoAccess edge report, edge-triggered posture mail, the `security` / `verify-jail` verbs — no new daemon or SaaS |
| [docs/validation.md](docs/validation.md) | how claims get proven on a real box |
| [docs/packs/](docs/packs/) | per-pack depth: coder-workspaces, filex, gitea |
| [docs/decisions/](docs/decisions/README.md) | the why, one ADR per decision |
| [screenshots/README.md](screenshots/README.md) | the studio: re-shoot any frame with `make shot SHOT=…` |
| [AGENTS.md](AGENTS.md) · [CONTRIBUTORS.md](CONTRIBUTORS.md) | day-to-day commands and secret rules; the machinery behind the scenes |

## Checks and caveats

- Local checks: `pytest -q`, `ruff check .`, `mypy .`; focused favorites:
  `tests/unit/test_filex_pack.py`, `tests/unit/test_gitea_pack.py`,
  `tests/test_cli.py`.
- This is a **fresh-host** workflow, not a general migration framework; test
  on a disposable VPS first.
- The ownership ledger is the uninstall authority — do not hand-remove Docker
  volumes or networks outside the wizard, and ad-hoc resources created
  through the Dokploy CLI are invisible to the ledger and uninstall will not
  clean them.
