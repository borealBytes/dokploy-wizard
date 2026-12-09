# 0009. One stack password for humans across all surfaces

- **Status:** Accepted (extended by 0016)
- **Decided:** 2026-10-14/2026-11-18/19 (retro-captured 2026-12-09)
- **Implementing commits:** `5317f7d`, `3b3bf4b`, `3fad887`

## Context

Every surface added its own secret (Gitea account password, OpenCode serve
password, Hermes webapp password) and the operator could not remember nor
rotate them independently. The lesson from the workspace bake: a second
distinct secret is one more thing to lose.

## Decision

`DOKPLOY_ADMIN_PASSWORD` is **the** human credential: Gitea workspace accounts
sign in with the stack admin password (real email as login id), the OpenCode
serve password is seeded from it, the Hermes webapp uses it, and the lane
seeds all create-time passwords with it. Gotchas learned the hard way and
pinned in code: Gitea's admin-create must explicitly clear the must-change
flag (`3fad887`), and env values are verbatim — no quote stripping
(`parse_env_file`), so secrets stay unquoted and are compared exactly.

## Consequences

- One rotation ceremony for a human; per-person divergence (0016) is opt-in,
  declared in the env file, and align-oracle enforced.
- Machine accounts were retired outright rather than given passwords (0013),
  shrinking the problem.
