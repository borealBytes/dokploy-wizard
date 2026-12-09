# 0014. Plans of record live in docs/plans; merges ride box proof

- **Status:** Accepted
- **Decided:** 2026-11-17/19 (retro-captured 2026-12-09)
- **Implementing commits:** `876d301`, `30d1ee3`, `8e947c3`, `f47dffe`

## Context

The project's hardest lessons arrived when a plan's assumption met a real
box ("record what the test box measured, not what the plan assumed" —
`4a1c4ee`). Decisions scattered across chat history rot; measured facts
without a location rot worse.

## Decision

Every feature line gets a **plan of record** file in `docs/plans/` (the
authoritative design doc: decisions, measured facts, migration, verification
checklist). Zero-state loop iterations and box proofs are appended to it as
dated outcome records. The README gallery (39+ redacted captures, Git LFS)
is reshoot-captured against the current box state; screenshots are evidence,
not decoration. The decisions themselves — the *why* — are ADRs (this
directory); a plan cites ADRs and defers to them on status.

## Consequences

- "A code-only shared-core change has no rollout path" (`48c2903`) — the
  docs record is part of the change, not an afterthought.
- The casdoor line's plan of record: `docs/plans/casdoor-idp-pack.md`
  (seven addenda, verification checklist 1–25).
- New decision records are REQUIRED for behavior changes (index says how).
