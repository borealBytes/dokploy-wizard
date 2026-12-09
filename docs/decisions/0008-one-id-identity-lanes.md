# 0008. One-ID identity lanes: the Coder roster pre-stands every surface

- **Status:** Accepted (roster authority revised by 0021)
- **Decided:** 2026-11-18/23 (retro-captured 2026-12-09)
- **Implementing commits:** `c4ce7d6`, `e69c264`, `ebca77c`, `0afd5a0`, `6f5b6ec`, `54801d4`, `c53771a`

## Context

A person created in Coder must not find Gitea/FileX/LiteLLM missing an
account — or holding a *different* email (confusing the admin list) or a
legacy twin account. And the fix must never be manual per-surface entry.

## Decision

One roster read (live Coder users, real emails; deleted treated as absent —
measured unqueryable at the pin) feeds three lanes: **Gitea** (spring missing
accounts with `must_change_password: False` — a pending change turns every
basic-auth call into 403, measured), **FileX** (email-first adopt-or-create;
a username owned by another email is a manual account and keeps its meaning),
**LiteLLM** (upsert as `internal_user`; the deployer alone rides
`proxy_admin`). Wizard-sprung accounts are claimed in the ledger (0006);
flips ride the claim, never a guess. A host **systemd timer** runs the exact
same lanes every 5 minutes (`sync-identities` — the standalone twin), so new
users get accounts without any wizard pass. Each lane fails alone: identity
convenience must never take a coder pass down. Session hygiene: the login the
lane mints is logged out (POST first, DELETE fallback — measured: DELETE
alone is 404 at the pin) because `/users/login` mints a persistent session
per call.

## Consequences

- Deleted-user disable / return re-enable is claim-ledger doctrine (0006),
  not a live diff.
- Personal-password rule: the boot lane re-syncs the admin login only — a
  person's rotated gateway password survives (measured on the box); drift
  re-sync covers the rest. Extended to declared passwords in 0016.
- 0021 pivots the roster authority to Casdoor; the lanes, claims, and timer
  semantics ride.
