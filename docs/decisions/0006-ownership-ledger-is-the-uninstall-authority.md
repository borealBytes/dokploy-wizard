# 0006. The ownership ledger is the uninstall authority

- **Status:** Accepted
- **Decided:** 2026-11-19 (retro-captured 2026-12-09)
- **Implementing commits:** `ef15642`, `80dd116`, `143401f`

## Context

Uninstall must remove what the wizard made and *only* that. Gitea's admin
list cannot tell a wizard account from a manual one once emails carry real
values, and Coder deleted users are unqueryable at the pin (measured) — so
"list and diff" cannot be the authority.

## Decision

Every host resource the wizard creates is a **ledger row**
(`ownership-ledger.json` + per-surface documents like
`gitea-identities.json`). The ledger is the single uninstall authority:
`uninstall --retain-data` / `--destroy-data` act on rows, never on live-list
scans. Claims survive deletion while the row exists to be re-enabled or
audited, and untrack claims that exist nowhere (operator teardown is not a
drift signal). Network/volume reclaim is scoped to the stack prefix; full
teardown erases every state document, not a hand-picked subset.

## Consequences

- Manual Docker volumes/networks outside the ledger are outside the wizard —
  documented safety rule, not a bug.
- Anything that converges records inside a phase (identity lanes, timer rows,
  mid-apply claims) must fold them into the ledger rebuild (`apply_time_owned_resources`).
- Destroy-data semantics extend to identity stores (0020: the casdoor DB).
