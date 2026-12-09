# 0003. Shared core: one Postgres/Redis/Postfix owned by the stack

- **Status:** Accepted
- **Decided:** 2026-11-17 (retro-captured 2026-12-09)
- **Implementing commits:** `7b106d4`, `96920c3` (and the `build_shared_core_plan` lane)

## Context

Eight-plus packs each wanting a database turns a $12 VPS into an OOM victim
and makes backups a scavenger hunt. Something has to be deliberately shared.

## Decision

One `<stack>-shared` compose application owns Postgres, Redis, Postfix, and
LiteLLM. Packs get a **database + role allocation** inside the shared Postgres
(`SharedPostgresAllocation`), never their own server. LiteLLM is core
infrastructure, not a pack — "always installed as core infrastructure" —
setting the precedent that a shared service can be born before any consumer.

## Consequences

- Every pack's DB string is synthesized at plan time; a pack's uninstall drops
  its database and role, not the server.
- The upgrade path's `pg_dumpall` snapshot covers every pack DB *and* any
  future core database for free (this is why Casdoor rides the same server —
  0020 — and needs no new backup lane).
- One shared `managed_by=dokploy-wizard` marker convention distinguishes
  wizard-owned records (teams, keys, folders) from operator-made ones; the
  reconciler refuses to mutate unmarked records silently.
