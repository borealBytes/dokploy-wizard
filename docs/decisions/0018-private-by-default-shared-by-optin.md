# 0018. `~/private` for everyone; `~/shared` group-gated, opt-in, default OFF

- **Status:** **Accepted** (ladder rung B, `feature/casdoor-idp`)
- **Decided:** 2026-12-08 (owner: rejected `~/home` — path doubling)
- **Implementing commit:** ladder **B** on `feature/casdoor-idp`
- **Extends:** 0012

## Context

`~/shared` today mounts the whole bucket for everyone (single-folder flatness,
no opt-in), and the seeded admin has no personal mount. Storage doctrine from
the Casdoor review: every access surface is a checkbox someone manages
explicitly (the S-5 signup lesson generalized).

## Decision

- `~/private` — per-person rclone scope, **automatic for everyone including
  the admin**, created on first use; nobody browses another person's private
  scope (FileX per-user scoping is the boundary, already how accounts work).
- `~/shared[-<name>]` — group-gated mounts, config `FILEX_SHARED_FOLDERS`;
  **opt-in, default OFF**, the admin is the sole initial member of every
  group, and membership is the checkbox (Casdoor-managed from commit E).
- Group existence is FileX-native today (measured: `/api/admin/groups`
  exists), so commit B ships independent of Casdoor.

## Consequences

- A fresh box shows no shared mounts at all until the operator checks the
  box — "we share on purpose" is the posture.
- Group→folder convergence rides the identity lanes (0008 doctrine).
