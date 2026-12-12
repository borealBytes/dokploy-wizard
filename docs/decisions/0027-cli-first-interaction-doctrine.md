# 0027 — CLI-first: where a product has a real CLI, its CLI is the interaction lane

- Status: Accepted
- Date: 2026-12-12 (04:55 box time)
- Deciders: operator (directive) + Codex
- Related: ADR 0026 (supersedes its "the CLI is not a product lane"
  clause), ADR 0020 (casdoor-cli exception), ADR 0006, ADR 0023

## Context

Operator directive after ADR 0026 measured the official `dokploy` CLI
against the box: "update things to use the dokploy command line tools
instead of api … law for all things we interact with that have a command
line tool, avoid direct api calls whenever possible." This makes the
preference universal and lifts it from operator hygiene into the product
lane. The same night's probes had already lived by it in spirit (the
`gitea` in-container CLI is the only trusted identity lane, ADR 0020's
measured addendum; `cf` replaced hand-rolled REST for Access/zone
verification) — the DokployClient HTTP surface was the main lane not yet
on board.

## Decision

- **Every interaction — installer code, agent probes, operator recipes —
  prefers the target product's first-party CLI** for the operation it
  needs, shelling out (in-container or via `npx`) rather than hand-rolling
  HTTP. For Dokploy this means a subprocess adapter over
  `@dokploy/cli --json` replaces `DokployClient`'s direct REST calls.
- **Documented measured exceptions** (the law is "whenever possible," and
  these are the measured impossibilities):
  1. **Dokploy bootstrap** (first sign-up/sign-in + first API key): the
     CLI authenticates with a token only — it cannot create the first
     key from the admin password. Bootstrap stays on the REST lane, and
     the CLI lane starts after a key exists.
  2. **Runtime availability**: the Dokploy CLI needs Node; a cold host
     has none. The installer's apt lane (ADR 0023 territory) installs
     `nodejs` so later passes have the CLI; bootstrap itself (exception
     1) runs before any host runtime exists.
  3. **Casdoor**: the shared-core image ships no CLI, and `casdoor-cli`
     is a third-party binary needing its own application row and secret —
     for the 5-minute timer lane it is a supply-chain liability, so
     `CasdoorClient` stays the product lane there (ADR 0020 addendum,
     measured reasons unchanged).
  4. **Capabilities the CLI lacks**: where a verb is missing (measured,
     not assumed — see the Dokploy key-list gap), the API stays with a
     one-line comment naming the gap.
- **Test shape**: the CLI adapter takes an injected `run_fn` (subprocess
  callable), mirroring the current injectable `request_fn`; fakes return
  the CLI's `--json` payloads.

## Consequences

- The CLI's generated surface becomes a tracked dependency on the Dokploy
  version pin (ADR 0005 discipline): the migration records the exact CLI
  verbs per call site, and the upgrade checklist re-verifies them.
- Less hand-rolled HTTP and fewer header traps in our code; the CLI's own
  auth env (`DOKPLOY_AUTH_TOKEN`) replaces our retry/cookie plumbing for
  the runtime lanes (bootstrap keeps the existing lane, so the
  better-auth rate-limit and header lessons stay written down).
- Migration order (tonight): Dokploy runtime lanes (post-bootstrap), then
  a measured audit of Cloudflare calls against `cf`'s actual verb
  coverage before any switch; Gitea and Coder already comply.

## Verification Plan

- [x] Adapter lands with the same test battery green and a box proof pass
      exercising the migrated lanes.
- [x] Each migrated call site cites the CLI verb; each surviving API call
      cites its exception number.

Measured receipts (2026-12-12, reference box — closes the plan):
proof #1 (196.8s) fired the nodejs+npm remediation exactly as designed;
proof #2 (45.6s) passed with `dokploy_cli: pass` at the prereq gate; the
full lifecycle then ran end-to-end on the box (fresh install 775s from
zero → destroy-data uninstall, ledger retry converging on the Cloudflare
edge-session flake → modify pass, exit 0). During that modify pass an
exec-wrapper on the pinned binary captured **28 wizard-spawned
subprocess argvs** — project reads, compose create/update/env lanes, ai
reads — direct evidence the migrated lanes speak the CLI on a real
mutation pass, not just the noop gate (wrapper removed after; battery at
land: 1435 passed, ruff, mypy clean).

## Addendum (2026-12-12, implementation slice — Dokploy token lane)

The first migration landed the same night as the doctrine. Measured shape:

- `DokployCliApiClient(DokployApiClient)` overrides only `_request_json`:
  (METHOD, path) → CLI verb via a pinned `_VERBS` table; JSON body →
  flat `--flag value` argv; token rides `DOKPLOY_URL` + `DOKPLOY_AUTH_TOKEN`
  env (never argv); `--json` appended; the CLI's response is the REST
  procedure's response byte-for-byte, so every parent parser, session
  fallback, and normalization is inherited unchanged.
- **Measured gap 1 — presence-only booleans**: `--enabled`-style flags
  cannot carry *false* at 0.30.7 (no `--no-x`, no `--x false` acceptance).
  A false on a boolean flag raises `_NotCliRepresentable` and the call
  transparently rides the inherited REST lane — CLI-preferred, not
  CLI-or-die; the exception names the exact gap.
- **Measured gap 2 — `schedule list` keys on `--id`** (the compose id),
  mirroring the REST query `?id=<composeId>&scheduleType=compose`.
- Enumeration gap carried from 0026: compose rosters read via
  `project all` (no `compose all` verb exists).
- The installer grew a **nodejs+npm runtime lane** (host_prereqs): the
  official CLI is Node code, so a host missing the CLI gets
  `apt-get install nodejs npm && npm install -g @dokploy/cli@<pin>`.
  The prereq probe uses the same candidate resolver as the transport
  factory (global `dokploy` binary, then pinned `npx -y`), so hosts that
  already have either pay zero apt cost; the check is a hard fail that
  remediation closes, and the noop gate now also requires CLI-ready.
- `make_token_client` factory at every construction site:
  `DOKPLOY_WIZARD_TRANSPORT` ∈ {auto (default), cli, rest}; auto prefers
  the CLI and falls back to REST when no pinned binary answers (hosts
  predating the runtime lane, or `rest` forced for debugging). The test
  suite seals `rest` via an autouse conftest fixture so the pre-CLI
  corpus keeps its injected-fake seams; the CLI transport carries its own
  fake-runner coverage (test_dokploy_cli_client.py, 11 tests).
- Battery at land: pytest 1435 passed / ruff clean / mypy clean; live
  box calls through the same CLI already verified in 0026's addendum
  (`project all --json` returned the wizard project).

Verification Plan status: call-site table + test battery — done;
the box proof exercising migrated lanes runs against the reference box
this night (expect the nodejs lane to fire once, then all runtime lanes
to speak CLI).

## Addendum (2026-12-12, cf verb audit — the Cloudflare lane's turn)

Measured against `cf` 1.0.0-beta.28 with a live API token (anonymous help
queries; one authenticated `zones list` read to prove non-interactive
token auth works via `CLOUDFLARE_API_TOKEN`):

- **Verb coverage — our lane's shapes that DO exist**: `cf tunnels
  create|get|list|edit|delete`, `cf tunnels token get`,
  `cf tunnels config get|update` (the PUT-configuration lane),
  `cf dns records create|get|list|edit|delete|batch`,
  `cf ssl certificate-packs create|get|list|edit|delete` (the
  cert-order lane), `cf zones list|get`,
  `cf zero-trust access applications create|get|list|update|delete`,
  `cf zero-trust identity-providers create|get|list|update|delete`.
- **Measured gap (exception 4)**: app-scoped Access POLICY CRUD —
  our `_resolve_access_policy`/teardown lane's
  `POST/GET/DELETE /access/apps/{id}/policies` — has NO cf verbs:
  `cf zero-trust access applications policies` exposes only
  `make-reusable`, and `cf schema zero-trust access applications
  policies create|list` answers "Schema not found". The `cf access`
  group itself is utilities-only (curl/login/tcp/token). No `cf api`
  passthrough exists ("Unknown command: api"), so the policy sub-lane
  cannot be expressed in the CLI at this version.
- **Machine output gap**: no `--json`/`--output` flag anywhere (grep of
  global and leaf helps: zero); piped output is a `result_info:` header
  line followed by a JSON array — parseable but an undocumented shape,
  unlike dokploy's explicit `--json` contract.
- Verdict: a cf migration slice would split the one networking client
  into CLI-covered (tunnels/dns/ssl/zones/apps/idps) and API-exempt
  (app-scoped policies) halves against an undocumented output shape.
  The lane stays on the API — same class of reasoning that keeps
  casdoor on `CasdoorClient` — and `cf` remains the operator verify
  lane. Re-audit when `cf` grows `access applications policies` CRUD
  or a machine-output flag; the gateway/tunnel era may flip this.
