# 0026 — The official Dokploy CLI is the operator terminal lane; the wizard stays the only writer

- Status: Accepted — product-lane clause amended same day by ADR 0027
  (CLI-first): the wizard's post-bootstrap Dokploy calls move to the CLI; the
  ledger-authority and key-hygiene findings stand.
- Date: 2026-12-12 (04:40 box time, after the ADR 0025 reference-box work)
- Deciders: operator + Codex
- Related: ADR 0006 (ownership ledger as uninstall authority), ADR 0005
  (pin, then document the trap), ADR 0023 (hardening ships in the
  installer), ADR 0020 (casdoor-cli precedent: operator-side verification
  tool ≠ product lane)

## Context

Dokploy shipped an official CLI (`@dokploy/cli`, bin `dokploy`,
github.com/Dokploy/cli): 449 commands auto-generated from the Dokploy
OpenAPI spec, covering every API endpoint. Operators asking "what does the
box think right now" had no terminal answer besides raw curl against the
tRPC surface or `docker exec` spelunks, and our own probes had to
hand-roll login + key creation. Before adopting anything into doctrine it
got box-measured, not README-believed.

Measured (v0.30.7, `npx -y @dokploy/cli`, against the reference box):

- Auth is `DOKPLOY_URL` + **`DOKPLOY_AUTH_TOKEN`** — the README's
  `DOKPLOY_API_KEY` spelling is wrong/outdated; the binary answers
  "No configuration found" until you use `AUTH_TOKEN`.
- The API key itself is not persisted by the wizard (it's minted per pass
  from the admin login and lives only in memory), so the operator recipe
  is our own login dance: `POST /api/auth/sign-in/email`,
  `GET /api/auth/get-session` (for the active organization id), then
  `POST /api/user.createApiKey` with **`rateLimitEnabled:false`** — the
  better-auth per-key default is 10 requests/24h, which exhausts a
  limiter-on key before the first useful list (the same trap the wizard's
  own key already documents). From *outside* Cloudflare, the login POST
  403s without a browser-ish `user-agent` + `origin`/`referer` headers;
  with them it passes.
- `dokploy project all --json` then returned the wizard project verbatim
  (`openmerge-me`, description `Managed by dokploy-wizard`) — the whole
  read surface works with the minted key.
- Hygiene trap: the CLI can **create** and **delete** API keys but cannot
  **list** them (`user --help` shows `create-api-key`, `delete-api-key`,
  and no list verb; the list endpoint is session-cookie-only). A
  key created from the terminal is invisible until you remember its id —
  capture the id at creation or delete it from the UI.
- The generator reads Dokploy's OpenAPI spec, so **the CLI's command
  surface tracks the server version**; a pin (or at least a version note)
  is warranted for anything scripted, exactly like the coder/gitea pins.

## Decision

- The `dokploy` CLI is the blessed **operator/terminal and agent-verification
  lane**: inspect-state cross-checks, "is the service actually running",
  redeploy nudges, log hunting, and scripted read-backs all prefer it over
  hand-rolled curl.
- **The wizard remains the only lifecycle writer.** The ownership ledger
  (ADR 0010) is the uninstall authority and state (ADR 0013) is the source
  of truth; a compose, app, or domain created ad-hoc through the CLI is a
  resource the ledger never learns about and uninstall will never clean.
  The same doctrine already governs `casdoor-cli` (ADR 0020): a fine tool
  for humans, never a product lane. `DokployClient`/`DokployApiClient`
  stay authoritative for the wizard's own calls — the CLI is not
  shelled-out from installer code.
- The verified key-mint recipe lives in AGENTS.md so no session re-derives
  the header and rate-limit traps.

## Consequences

- Operators get a real terminal story for the control plane, with the
  same "measure, then pin, then document the trap" discipline applied to
  coder, gitea, and casdoor before it.
- Mutation-by-CLI stays an explicitly opt-in act of devolution: the wizard
  will see the drift on the next pass and reconcile or fail per the
  existing ledger rules.
- Version coupling is a known cost: an upstream Dokploy API change can
  move the command surface; CI does not test the CLI, only the documented
  recipe's API endpoints.

## Verification Plan

- [x] CLI version/auth env names measured against the box (`AUTH_TOKEN`,
      not `API_KEY`), with a screenshot-grade evidence trail: key minted
      via login+createApiKey, `project all --json` returned the wizard
      project. (2026-12-12 box)
- [x] AGENTS.md recipe and guardrails landed in the same commit. (2026-12-12)
