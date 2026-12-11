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

## Addendum 2 (2026-12-11, from-zero pass 3): the real procedures, the tolerant
loop, and the tailnet logout the loop needs

The first field test of the physical teardown (reference box, pass 3) died
exactly where doctrine should learn, and the ledger's resumability held:

- **`compose.remove` is not the procedure — `compose.DELETE` is.** The addendum
  1 text said "remove" on the strength of the client's method name, never a
  route table. A box probe with the wizard's own token answered 404 for
  `.remove`, `/compose/delete`, and REST `DELETE /api/compose/{id}`, and 200 +
  the full row for `POST /api/compose.delete`. `project.remove` and
  `schedule.delete` measured real in the same pass. The auth shape matters
  too: the token lane rides the **`x-api-key`** header (a `Bearer` spelling
  401s everything, controls included — the probe that first "proved" the
  route wrong was authenticated wrong).
- **404s are ambiguous, and the convergence needle depends on the route
  being proven.** A route-level miss answers bare `{"code":"NOT_FOUND"}` with
  no `data.path`; a missing row at the real route answers the same 404
  **with** `data.path`. The uninstall lane treats any 404 as already-gone,
  which is only safe because the route strings are now box-proven — with a
  wrong procedure the lane would converge silently forever, so the needle
  keeps `endpoint-unavailable` (session lane's 404 mapping) in its
  convergence set with that caveat written at the call site.
- **One flaky lane must not strand its siblings.** The deletion loop now
  attempts every planned deletion, keeps failed rows in the ledger (rows
  drop per-SUCCESSFUL deletion, so the retry pass resumes exactly at the
  failure — pass 3 proved the ledger intact and resumable), tolerates the
  quiescence survivors that failed lanes leave running, and raises one
  aggregate `uninstall completed with N failed resource(s)` after the
  reclaim sweep, carrying both the per-row errors and the backend's
  teardown notes.
- **`tailscale down` is not enough for destroy-data.** It stops the node but
  leaves it AUTHENTICATED, and pass 3 measured the consequence: the from-zero
  reinstall refused adoption ("existing unowned Tailscale node") and both
  proofs died in the tailnet phase — the loop can never terminate without the
  logout. destroy-data now runs `tailscale logout` after `down` and notes it;
  retain keeps the registration, which is exactly what the retained ledger's
  adoption lane re-claims.

Five more unit tests cover the lesson: one failing compose lane still
attempts every sibling and retains exactly its own row in the written
ledger; destroy-data logs out (down+logout, receipted); retain does not.

## Addendum 3 (2026-12-11, from-zero pass 4): the tunnel delete races the
drain, and the probe project must not outlive the stack

Pass 4 ran the addendum-2 loop end to end and came back with two residuals,
both now fixed in the same lane class:

- **Cloudflare answers the tunnel DELETE with 400 + code 1022 ("active
  connections") when the cloudflared replica is still draining** — which the
  compose lane just guaranteed. The delete side now retries on 1022 with a
  bounded linear backoff (6 attempts) and only surfaces the error when the
  connections refuse to die; 404 still converges, other codes still fail
  fast.
- **The qualification lane's `*-dokploy-wizard-auth-probe` project is
  install-GC'd, not ledger-owned** — by design every install removes prior
  probe projects before creating its own, so an uninstall silently left the
  probe container running, tripped the quiescence wait, and polluted the
  leftover gate (and the next networking pass stacked yet another probe on
  top). Uninstall now drives the same delete lane — compose children first,
  then the project row, token client falling back to the session client —
  once before the first ledger row, receipted in `teardown_notes` when it
  removes anything.
- The aggregate-failure path proved itself: pass 4's uninstall reported both
  residuals with receipts (tailnet logout, coder workspace teardown) and
  retained the tunnel row for the retry pass — no pass-3-style stranding.
- **Destroy-data now buries the Dokploy bootstrap too.** Pass 4's leftover
  gate had to excuse `dokploy`, `dokploy-postgres`, and `dokploy-traefik` —
  the first things the wizard ever installed — because no ledger row and no
  reclaim lane covered them. The destroy branch of the reclaim sweep now
  runs the manual lane AGENTS.md documents (services, force-remove the
  draining tasks and the Traefik sidecar by name, then the two bootstrap
  volumes) and reports it under `reclaimed_docker_state.bootstrap`. Retain
  mode keeps the bootstrap untouched — a retained stack re-adopts into it.

Four more unit tests: retry-then-converge, bounded-and-loud, no-retry-on-403,
and the probe cleaner (once-per-uninstall, note-not-strand on failure, and the
session-lane row parse + compose-then-project order).

## Addendum 4 (2026-12-11, from-zero pass 5): the quiescence wait ends in a
force-removal lane, not a raise

Pass 5 proved the addendum-3 retry math was right and the substrate wrong:
Dokploy's `compose.delete` consumes the row but does NOT guarantee the
instances stop — the cloudflared and auth-probe containers ran 50+ minutes
past their rows (and the token-lane `project.all` rows carry `composes=[]`,
so the GC enumerated the project without ever seeing the child to delete).
A live cloudflared replica means the tunnel's 1022 retries can never
converge: connections don't close on a container the daemon still runs.
The ledger's claim was already discharged when the row was accepted, so the
survivors are orphaned daemon state and the convergent move is
`docker rm -f` — which is what `_await_stack_quiescence` now does after its
drain window, with a short re-wait. Force-removed names are receipted in
`reclaimed_docker_state.containers` and the teardown notes. A raise now
means the daemon itself refused the removal (or the containers stood pat
past the grace), which genuinely needs an operator. The tunnel retry pass
converges behind this lane: the drain is real by the time the second
attempt lands.

Addendum (2026-12-11, fresh-proof box): pass 4's 6-attempt 1022 ladder was
measured too short — two consecutive `proof --fresh` teardowns lost the
tunnel DELETE after the full 225s window, Cloudflare holding a force-killed
replica's connections for minutes, not seconds. The ledger-retry pass did
its designed job both times (the residuals were the *only* failures), but a
known-minutes-lag oracle deserves a ladder that spans it: the backoff now
steps 30s × attempt (six attempts, ~7.5 min ceiling), and the ledger-retry
remains the last resort, not the expected path.

Same-day follow-up (third measurement, 2026-12-11): the widened 6x30s
ladder also lost the race against a freshly force-killed cloudflared
(812s uninstall, single 1022 residual, retry pass clean in 93s once
expired). The expiry lag measured three independent times is ~15 minutes
for a live replica; the ladder now spans it — ten attempts on 30s steps,
a ~13.6-minute in-pass ceiling — with the ledger-retry pass unchanged as
the last resort. The empirical shape stands: waits converge the race for
natural teardowns (connections already gone), retries own it for force-
kills.

Addendum (2026-12-11, cold cycle 8): the widened 10x30 s ladder still lost
attempt 1 to residual 1022s (1711.7 s) — the fourth independent measurement
of the ~15-min force-kill expiry, and evidence the ceiling is Cloudflare-side
rather than a backoff we can tune past. The 600 s-cooldown retry converged in
12.2 s, the third same-day sub-minute confirmation (93 s, 9.6 s, 12.2 s). The
doctrine stands: uninstall retry-on-cooldown IS the force-kill recovery; no
manual docker surgery.
