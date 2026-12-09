# 0015. The demo user is a capture prop with an owner and a teardown

- **Status:** Accepted
- **Decided:** 2026-11-19/23 (retro-captured 2026-12-09)
- **Implementing commits:** `1da7ba3`, `c53771a`, `0afd5a0`

## Context

Gallery screenshots and second-person proofs need a *second person* on a
one-person stack. Permanent demo accounts would poison the roster and the
identity ledger.

## Decision

The demo user is a **prop**: the studio's script seeds it before the shoot
and tears it down after, with a durable audit trail in the plan. Identity
lanes claim and release it exactly like any person (`c53771a`: 120s
timer-only seeding, clean teardown). This is why the ledger *untracks*
claims whose accounts exist nowhere (`0afd5a0`) — operator teardown of a prop
is not drift.

## Consequences

- Second-person flows (drift align, prop SSO, group gating) can be proven on
  any box including the reference box, without permanent litter.
- Commit A's proof uses precisely this pattern (declared-password prop with a
  quote-hostile password).
