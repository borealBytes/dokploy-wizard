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

## Addendum (2026-12-14): retiring an identity — the resurrection order, measured live

The burn box carried two capture props (ADR 0015 lineage) that had been
declared as collaborators (ADR 0016 env rows), so retirement meant a real
per-user cascade for the first time. Measured shapes, in the order that
survives contact with the 5-minute identity timer:

1. **The spring claims FROM the ledger.** The Gitea pre-stand spring reads
   `gitea-identities.json` and ensures every claimed username exists — so
   deleting the product accounts *without* clearing the ledger resurrects
   them on the next lane run (measured: a manual delete + one
   `sync-identities` pass = both props back in Gitea, Casdoor, and LiteLLM).
   **Retirement order: stop the timer, clear the ledger row, then delete the
   accounts** — the ADR-0015 "untrack claims that exist nowhere" convergence
   is real, but only if the spring cannot re-legitimize the name first.
2. The per-surface verbs that worked: Gitea `gitea admin user delete
   --username <login> --purge` (in-container CLI, ADR 0020's lane); LiteLLM
   `POST /user/delete` with master-key auth and body `{"user_ids":[...]}`
   (the singular `user_id` shape is rejected — measured); Casdoor v4
   `get-user?id=<org>/<name>` (the `owner=`+`name=` query pair is refused by
   the router) — and when `delete-user` echoes `status:ok, data:"Unaffected"`
   for a row that demonstrably exists, the product storage lane (SQL DELETE
   against the casdoor `user` table) plus a container restart (cache) is the
   retire path. FileX keeps local users in `/data/instance.sqlite`; the CLI
   ships no delete verb (`admin` covers passwords only), so the storage lane
   is a copy → prune `users` + by-id dependents → restore while the container
   is stopped.
3. What remains after retirement is correct residue: audit-log receipts of
   the prop's creation survive (they are history, not roster), and the
   stack-scoped `built-in/admin` / `prebuilds` / `guest` /
   `default_user_id` accounts are product-internal, not people.

A first-class `retire-identity <login>` verb (the ordered version of all of
this, ledger-first) is the natural next rung if props become routine; today
the recipe lives here.
