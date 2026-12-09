# 0020. Casdoor is the identity provider, as a shared-core service

- **Status:** Proposed → **Accepted with commit D**
- **Decided:** 2026-12-08 (owner decision; landscape measured same day)
- **Implementing commit:** ladder **D** on `feature/casdoor-idp`
- **Extends:** 0003, 0005; related: 0018, 0021, 0022

## Context

Decisive criteria (owner): one admin page for users; **tag-swap security
upgrades**; Apache-2.0; small footprint; multi-admin. The landscape:
Keycloak 38.3k stars / Authelia 29.9k / authentik 26.6k / Casdoor 15.1k /
Zitadel 15.7k / Logto 15.0k. Chosen over Zitadel despite fewer stars:
56 MB image, **auto schema migration at boot** (vs init→setup→stepwise
ritual), no license tiers, UI CSV import, and every surface we run (Coder,
Gitea, FileX, DocuSeal) speaks OIDC natively.

## Decision

Casdoor is a **shared-core service** (the LiteLLM precedent, 0003): one
compose service in `<stack>-shared` on the shared Postgres (new `casdoor`
database — the existing per-service provisioning lane is already one call
away), on hostname `auth.<root-domain>`, pinned and gated exactly like
everything else (0005: pin file, `upgrade --casdoor`, dump-before-apply —
`pg_dumpall` already captures it). The ordering rule is the whole point:
**Dokploy → Casdoor → everything else** — fresh installs are *born
federated*: shared-core applies before every pack, so Coder/Gitea/FileX are
created with their OIDC clients already in hand; zero retrofit on new boxes.
**Dokploy stays local-auth** (break-glass anchor; speaks no OIDC at our pin):
an IdP outage can never take the anchor's login. Seed: org = stack-derived,
signup **OFF** (`org.allowSignup=false`, the S-5 finding), admin MFA-first
(S-6), SMTP via Cloudflare Email Sending, optional IP allowlist; Google AND
GitHub as upstream providers (add-by-Gmail/GitHub-ID, login everywhere;
passwordless social-only mode allowed). Provisioner credentials land in
state (`casdoor-provisioner.json`), ledger rows `casdoor_app/db/seed` (0006);
destroy-data drops the identity store — every session dies — documented loudly.

## Consequences

- The crown jewel consolidates: one CVE surface to patch by tag-swap, one
  admin page, one roster. Break-glass local passwords survive on every
  surface through the whole migration (0022).
- LiteLLM UI SSO (Enterprise feature, free ≤5 users at the pin) rides as
  default-OFF `LITELLM_SSO_ENABLED=1` — the align lane (0016/0017) remains
  the free default; claim-mapping caveats measured before the flip.
- The old identity provider question is closed: the answer is not "Coder's
  users page" (a workspace tool wearing an IdP costume).
