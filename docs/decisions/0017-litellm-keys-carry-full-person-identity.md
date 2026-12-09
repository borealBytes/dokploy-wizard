# 0017. Every LiteLLM key carries the identity tuple (user/team/metadata)

- **Status:** **Accepted** (ladder rung A, `feature/casdoor-idp`)
- **Decoded:** 2026-12-08 (owner ask — measured against the prod DB)
- **Implementing commit:** ladder **A** on `feature/casdoor-idp`
- **Completes:** 0010

## Context

Measured on prod's `LiteLLM_VerificationToken`: the three wizard service keys
carry `user_id NULL`; twelve dashboard keys are anonymous orphans under
`default_user_id`; and **zero** person keys exist at all — the template
predates the mint lane, so all AI traffic rode the shared baked key with no
person on it. The owner's eyes were right: keys must say who.

## Decision

The identity tuple is mandatory on every key the wizard touches:
1. **Person keys** (`coder-<login>-<workspace>`): mint carries `user_id`,
   the owner email (`casdoor_user=<email>` from the workspace owner data),
   team, and the existing metadata; the admin-side sweep **backfills
   user_id/team_id/metadata on any managed key missing them, no reboot**.
2. **Service keys**: `metadata.service=<name>` + owners attribution +
   `user_id` set to the deployer for keys acting on their behalf — the UI
   never shows a nameless wizard key again.
3. **Orphan report**: unmanaged anonymous dashboard keys are reported for
   owner decision (delete or adopt); chosen deletions ride the ledger (0006).
4. Same group doctrine as 0010/0011: keys → team → access group, users →
   team membership, lane-converged drift-only. Casdoor groups become the
   team source later (0021) without touching keys.

## Consequences

- Verification: after one workspace start per person, the UI Keys table shows
  the User column populated (checklist 19–21, screenshot in the gallery).
- The sweep spares what it cannot attribute (policy for an anonymous key is
  a guess; guessing revokes real users).
