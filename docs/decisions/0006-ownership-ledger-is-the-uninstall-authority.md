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

## Addendum (2026-12-11): deletion must be physical — the ledger was lying about teardown

From-zero loop pass 2 on the reference box measured the gap this doctrine
leaves open. `uninstall --destroy-data` returned rc=0, wrote
`state_cleared: true`, listed sixteen compose-backed resources as deleted —
and minutes later every container, volume, and network still ran. The
production backend (`ShellUninstallBackend`) had implemented only the
tailscale/Access/timer lanes; Dokploy-backed rows (packs, shared-core,
coder) fell through silently, and the volume/network reclaim ran seconds
after the "deletions", so every item reported `skipped` (still in use) and
nothing failed. Earlier zero-state iterations validated the ledger's
bookkeeping, not the daemon: each one ran on a freshly re-imaged VPS, so
the physical teardown path had never executed end-to-end. The next
install's live-drift gate caught it exactly as designed — still-running
containers blocked the install as unowned runtime.

The correction, in the order doctrine demands:

- Every compose-backed row now goes through Dokploy's `compose.remove` —
  token lane when the persisted key answers, session lane (admin pair,
  which always outlives a generated key) otherwise; a 404 from either lane
  means already-gone upstream and converges. One call per distinct compose
  id, whatever number of `:service`/`:data` rows name it.
- The executor waits for stack-prefixed containers to vanish before the
  reclaim sweep (240 s budget): `compose.remove` answers before the daemon
  lets go, and survivors fail the run loudly, by name. The ledger is
  already cleared at that point, so a silent pass here would hand the next
  install a puzzling drift-gate rejection instead of this run's honest
  failure.
- Coder compose removal does not reach its children: workspace containers
  are provider-made, survive their server's project, and keep the
  workspace NAME — the next install would adopt a corpse. Uninstall now
  deletes every workspace on the wizard PAT (after the front-door flip the
  password door can be welded shut), stopping and deleting through the
  in-container CLI, with a `coder-`-prefixed daemon sweep as the belt when
  the API door is unreachable.
- The Cloudflare lane got the same honesty: tunnel rows and their DNS
  records (and any OTP provider) go through `delete_tunnel` /
  `delete_dns_record` / `delete_access_identity_provider`, 404 converges —
  a stack's zone footprint leaves with the stack.
- When no Dokploy lane can be built at all (fixtures; a box without the
  admin pair), rows are reported as dropped **without host confirmation**
  in the result's `teardown_notes` rather than claimed as deleted — and on
  any box with a daemon, the quiescence wait still catches the stragglers.

Ten unit tests cover the lanes: dedupe across sibling rows, coder hook
ordering, warn-not-claim, scope parsing for zone/account rows, drain-then
return, loud survivors, missing-CLI skip, and notes propagation through
the result payload.
