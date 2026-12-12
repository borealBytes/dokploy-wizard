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

- [ ] Adapter lands with the same test battery green and a box proof pass
      exercising the migrated lanes.
- [ ] Each migrated call site cites the CLI verb; each surviving API call
      cites its exception number.
