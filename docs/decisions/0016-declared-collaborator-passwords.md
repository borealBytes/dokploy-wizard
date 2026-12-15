# 0016. Declared collaborator passwords (Phase A lane)

- **Status:** **Accepted** (ladder rung A, `feature/casdoor-idp`)
- **Decided:** 2026-12-08 (owner decision, Q resolved)
- **Implementing commit:** ladder **A** on `feature/casdoor-idp`
- **Extends:** 0009

## Context

A named collaborator (measured on prod: `mailsonoliveira`) may need a
password *of their own*, not the shared stack one, and four surfaces must
agree on it forever. Manual per-surface fixes drift (the November incident:
FileX and Gitea fixed by hand, and the timer would happily have left them
fixed anyway because lanes are create-only today).

## Decision

New env keys `CODER_COLLABORATOR_PASSWORD_<LOGIN>` (login uppercased,
`-`→`_`, value verbatim like every secret here). The identity lanes
thread a `collaborator_passwords` map: **create-time** seed is
declared-or-stack-password; **drift-align** runs only for declared people on
existing accounts, through oracles chosen per surface's lockout behavior
(measured):
- Coder: as-user login test + logout (session-leak doctrine) → on failure,
  admin `PUT /api/v2/users/{id}/password` with `force:true` (measured: no old
  password needed by an admin).
- Gitea: stateless basic-auth `GET /api/v1/user` → admin PATCH (no lockout oracle needed).
- FileX: login oracle consumes exactly one strike **only while drifted**
  (measured: locked at 5); PATCH on failure; success resets strikes.
- LiteLLM: `password_locked` on the assignment — declared rows always
  re-upsert; everyone else keeps the drift-only personal-password rule (0008).

A declared key matching no roster login emits a warning note (typo catcher).

## Consequences

- Undeclared behavior is byte-identical to today (zero-action for them).
- The map is the break-glass alignment story under Casdoor (0021): surfaces
  keep working local-passwords while identities federate.
- Proof: prop with a quote-hostile password, `sync-identities` expect zero
  notes, break one surface deliberately, next pass heals (PENDING-VPS).

## Addendum — the roster keys are modify-mutable (2026-12-15)

The first apply that carried the full operator env file taught the modify
guard a rule it was missing: because the roster is dynamic (one
`CODER_COLLABORATOR_PASSWORD_<LOGIN>` key per person), the literal-key
allowlist saw the pair as unknown mutable keys and refused the plan. The
guard now matches the prefix (the constant lives in `core.models` next to
the parser's contract), and any roster change — rotation, a new person's
key, a deletion — folds the coder phase, where the identity lane converges
declared passwords the same way `sync-identities` does on its timer.
Rotation never needed a rerun; the guard just hadn't been told.
