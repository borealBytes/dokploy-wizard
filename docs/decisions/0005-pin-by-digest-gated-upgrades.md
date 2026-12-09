# 0005. Images pinned by digest; upgrades are gated commands, not drift

- **Status:** Accepted
- **Decided:** 2026-11-17/18 (retro-captured 2026-12-09)
- **Implementing commits:** `0d3ac80`, `42683e7`

## Context

Floating tags make an install non-reproducible and turn a security patch day
into an unplanned migration. The owner's requirement, restated Dec 8:
**"easy upgrades"** is a decisive criterion — tag-swap, not surgery.

## Decision

Every stack image is pinned by tag **and sha256 digest** (`pin images to
vX.Y.Z by digest`). `dokploy-wizard upgrade --check` is a read-only drift
report; applying a pin bump (`upgrade --litellm <tag>`) requires a confirm
file, snapshots state, and dumps the shared-core Postgres with `pg_dumpall`
before touching anything. Major-version bumps (either direction) need an
explicit `--allow-major`. The state pin file outranks any env hint on later
passes, so a bump sticks until the next deliberate bump.

## Consequences

- A running box is always *at* a known digest set; `inspect-state` reports it.
- New core services must inherit the same rails (Casdoor's `upgrade
  --casdoor` gate is commit D of 0020 for exactly this reason).
- Re-bake tooling (0025) can assert bundle contents against the same digests.
