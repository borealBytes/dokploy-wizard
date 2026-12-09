# 0021. Surface flips, roster pivot, and silent password carryover

- **Status:** Proposed → **Accepted with commit F**
- **Decided:** 2026-12-08/09 (all five owner questions resolved)
- **Implementing commit:** ladder **F** on `feature/casdoor-idp`
- **Revises:** 0008 (roster authority)

## Context

Casdoor (0020) seeds first; the retrofit question is for **existing** boxes
(prod included): flipping four surfaces without surprising anyone.

## Decision

- Legacy retrofit: one env line per surface flips the OIDC provider; local
  passwords stay enabled through one full usage cycle (rollback = remove the
  provider env). Auto-link semantics (does Casdoor's email claim merge onto
  the existing surface account?) is a first-measure item on the reference box.
- The identity lanes' roster source **pivots from Coder to Casdoor org
  users** (same login→email shape; Coder becomes one more adopting surface,
  `login_type: password` until first OIDC login flips it). Timer, claims,
  and lane doctrine (0008) are unchanged.
- **Silent password carryover**: importing the existing roster sets each
  person's Casdoor password to the stack password they already have —
  nothing surprises anyone (mailson's exact password carries; he sees zero
  change).
- LiteLLM SSO flag stays default-OFF (0020); `/fallback/login` break-glass
  ships with the feature.

## Consequences

- Prod cutover (GO #2) is a `modify` with one env line per surface — the
  same code path proven on the reference box (0026).
- Deprovision semantics become Casdoor-first: disable in Casdoor → lanes
  disable everywhere (claim-ledger doctrine carries over).
