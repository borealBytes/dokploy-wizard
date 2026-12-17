# 0036 — Multi-tailnet model (per-network control plane, namespace-local nodes)

- **Status:** Accepted (2026-12-16)
- **Date:** 2026-12-16
- **Amends:** —
- **Relates to:** 0029 (the cage whose per-interface posture this refines), 0030 (the beside-the-env-file key lane this extends to per-net key files), 0035 (the TUI whose network screen becomes a row list), 0027 (CLI-first — the hosted lane mints preauth keys through the headscale container's own CLI), 0020 (identity doctrine: the state-doc fingerprint stays key-blind)

## Context

A box may live on **more than one WireGuard network at once**: the
self-hosted headscale tailnet the stack itself runs (pack), and one or more
existing Tailscale-account tailnets the operator belongs to. The operator
asked for exactly this — hosted, joined, or both, "add as many as you want"
— plus a per-network control-plane toggle (SSH :22, Dokploy panel :3000,
report :8124) with at least one network on, and the join key for the hosted
tailnet saved like the deploy key (0600 file lane, not the env doc).

Two facts make the naive shape impossible:

- **One host `tailscaled` answers to one control plane.** A second `tailscale
  up` against another tracker replaces the first enrollment. Multiple
  tailnets on one box mean multiple daemons.
- **A blanket `ufw allow in on tailscale0` is all-or-nothing.** The per-network
  "control plane accessible" toggle has to be *plumbing*, not a wish.

Measured while proving this feature on the reference box (2026-12-16): a
one-shot SaaS auth key is **consumed by the first login** — re-running
`tailscale up` with the spent key flips the node to NeedsLogin and kills the
tailnet lane mid-session (`tailscale up` is radioactive on a live node; the
AGENTS rule). Registration with `--advertise-tags=tag:…` fails "invalid or
not permitted" when the tag is absent from the tailnet ACL, and service-view
hosting requires tagged nodes — the key must be minted **reusable** and the
tag must pre-exist.

## Decision

**Env vocabulary.** `TAILNETS=<id>[,<id>…]` plus per-net keys
`TAILNET_<ID>_MODE|LABEL|CONTROL_PLANE|HOSTNAME|AUTH_KEY|TAGS|SUBNET_ROUTES|ENABLE_SSH`
(ids map 1:1: `work-net` → `TAILNET_WORK_NET_*`). **Order is load-bearing:
the first `join` entry owns the host daemon** (the `tailscale0` lane, exactly
today's behavior). Modes:

- `join` — enroll in a tailnet that already exists. The first join net rides
  the host daemon; **every additional net runs a namespace-local
  `tailscaled`** so two control planes never fight over one daemon state.
- `hosted` — the box runs its own headscale server (the pack, unchanged) and
  joins that tailnet with a namespace-local node of its own, like any client
  except the control plane is a container on this box. **v1 allows at most
  one hosted net** (the pack is a single server) and requires the pack
  enabled.

**Namespace lane** (`tailscale/netns.py`). For a net `X`: netns `dw-X`, veth
`v-<tok>h` (host) ↔ `ts0` (inside), tun `dw<tok>`, `<tok>` = first 6 hex of
sha256(X) — **names derive from the id alone, so a list reorder never moves a
node's plumbing**. Addressing `169.254.<B>.0/30` (B = token-derived,
multiple of 4, 4..248): host side `.1`, netns side `.2`. An on-boot systemd
unit runs an idempotent setup script (netns + veth + MASQUERADE + forward,
then the DNAT set) and the netns `tailscaled` (`--statedir/--socket/
--tun-name` all per-net). The reconciler writes the unit, `systemctl
enable --now`, and drives `tailscale --socket=… up` through the same
retry/verify lane the host daemon uses.

**The control-plane toggle IS the plumbing.** When a net carries the control
plane, the setup script installs (and the unit re-installs) in-netns DNAT
rules for the management trio (22, 3000, 8124) from the node's tailnet
address onto the veth host address, and the cage adds `ufw allow in on
<veth>`; the script is **delete-then-add for all three ports**, so flipping
the toggle off converges the stale doors away on the next apply. Without the
toggle nothing is DNAT-ed and the cage gets guarded `ufw insert 1 deny …
port {22,3000,8124}` trios instead — on the netns veth, and on `tailscale0`
when the host-daemon network has the toggle off. At least one network must
carry the control plane (`StateValidationError`), or the box locks its
operator out.

**Key lane.** A join net's auth key may arrive via env or via
`<state-dir>/tailnet-keys/<id>.key` (0600, read back every pass — the
deploy-key-beside-the-env-file discipline, ADR 0030). The hosted net's
preauth key is **minted once through the headscale container's own CLI**
(`docker exec … headscale preauthkeys create --user … --reusable`, table
output as parse fallback for CLIs without `--format json`; the user is
created first because headscale has no implicit users) and lands in the same
key lane. `auth_key` never enters the desired-state document: the
fingerprint stays key-blind exactly like the legacy single-key design, so a
rotation never phantom-plans.

**Legacy compatibility.** Absent `TAILNETS`, the resolver synthesizes one
`join` net (`net_id=tailscale`) from the legacy `ENABLE_TAILSCALE`/
`TAILSCALE_*` block; carrying legacy *value* keys alongside `TAILNETS` is an
error (one format per file). State docs written before this ADR (no
`tailnets` key) synthesize the same list on load, so a converged box shows
**no phantom delta** across the upgrade (test-enforced). The
`enable_tailscale`/`tailscale_*` mirror fields stay populated and are
validated to describe the first join net, so every pre-0036 reader keeps
working. An *empty* `tailnets=()` remains a legal manual construction (the
mirrors alone are truth), keeping hand-built fixtures valid.

**Classifier.** Any `TAILNETS`/`TAILNET_<ID>_*` delta is supported-mutable
and replans the tailscale phase (prefix-passed like the collaborator roster,
ADR 0019); a hosted-only posture still schedules the tailscale phase (no
join, so the mirror flag is false — the phase owns the netns lane). Rotating
one net's key re-plans tailscale only.

**TUI.** The four-way radio stays as a **preset selector**; the rows are
truth (`effective_tailnets()`). Hydration turns the legacy block *and* the
pack flags into rows, so re-running the TUI over a live box rewrites it onto
the list model without dropping a network; the writer emits list keys and
pops the legacy block. A network-screen row can be added/removed; changing
the radio reseeds rows and carries typed credentials across.

## Consequences

- ✅ One box can sit on a personal tailnet, a work tailnet, and its own
  hosted tailnet at once, each with its own visibility of the management
  ports; the single-tailnet box keeps the exact pre-0036 lane (host daemon,
  blanket `tailscale0` allow) — legacy tests pass unchanged.
- ✅ Secrets follow the one rule the repo already teaches: 0600 files, never
  the state doc, never logs.
- ✅ Tailscale SSH (`ENABLE_SSH`) is honored on **every lane**: each net's
  toggle rides that lane's `tailscale up` with the flag named explicitly, a
  LIVE lane converges it by a prefs-only re-`up`, and a control-plane net
  yields its `:22` DNAT to the node's own `daemon-sshd` while the toggle is
  on (addendum 2026-12-17). With the toggle off, netns nodes keep the older
  story: control-plane SSH through the DNAT-ed host sshd (the cage allows
  the veth). The control-plane-side prerequisite — SSH rules in the net's
  policy — is no longer something the wizard cannot mint: on a hosted net it
  owns the policy document outright and pushes the ssh rule itself (addendum
  "the headscale policy lane lands", which also names the one session-level
  proof still pending on a human-joined device).
- ✅ Live drift check (drift.py) verifies the host-daemon lane's owned reuse
  AND probes every namespace lane's live health through the provisioner's
  status socket: a lane that went offline — or answers under another name —
  reports `drift`, the phase folds back into the plan, and the apply
  re-claims it in place (addendum 2026-12-17).
- ✅ Flipping the control-plane toggle for the **host-daemon** net on a live
  box changes ufw posture, and the cage now sees it: `cage_drift()` reads the
  posture per interface (blanket allow vs the management deny trio), and the
  ADR 0029 cage lane is plan-neutral, so any real pass — dry runs report,
  mutation passes converge — lands the new posture without
  `--force-phase preflight` (addendum 2026-12-17).
- ✅ The remote helper's pull-back lands as `collect-state`: one tar of the
  whole state dir (snapshots excluded by default; `tailnet-keys/` included,
  modes preserved) plus the wizard-owned systemd journals, unpacked under
  `<env-stem>.collect/` beside the env file. `install` and `proof` run it
  best-effort at the end of a successful pass; a failed collect is a
  progress line, never a red pass.
- ✅ Box proof (2026-12-16, same-day third pass): the switch-over env
   (`TAILNETS=tailscale,hosted`) converges end to end — the tailscale phase
   FINISHED live on the reference box, the host node registered to the SaaS
   tailnet with `tag:dokploy`, and the hosted node rides its own namespace
   daemon (`openmerge-me-hosted`, `100.64.0.x`, online in the box's own
   headscale). The lane needed the three stacked netns fixes and the two
   headscale/tailscale pin findings in the addenda below; the console
   cleanup (ghost rows, ACL tag, reusable key) landed via the ADR 0037
   claim lane, which retired the hand-minted client in the same sitting.

## Verification checklist

- Model/resolver/validator/env-round-trip/legacy-synthesis/cage-posture/
  classifier: `tests/unit/test_tailnets.py` (18 tests, incl. no-phantom-delta
  on pre-0036 docs and the key-blind fingerprint).
- Names determinism + root injection, setup-script delete-then-add (the
  toggle-off convergence), unit render, provisioner ensure/status/teardown
  against a fake runner, key mint (JSON → table fallback, user creation,
  0600 file lane): `tests/unit/test_tailnet_netns.py`.
- Multi-lane reconcile (3 nets, per-net ledger scopes
  `stack:<name>:tailscale:<id>`, vanished-lane teardown, dry-run plans
  without a provisioner, missing-key error naming its own env field,
  key-file lane, legacy mirrors alone): same file.
- TUI: the pilot happy path now writes the list model
  (`TAILNETS=headscale`), and the rewritten contract tests cover
  multi-net writes, per-row validation, and the all-cp-off error.
- Netns live-health probe (addendum 2026-12-17): the dry-run reports a lane's
  real socket health (online/offline/silent), a lane that is already up
  converges by refresh (re-render + re-posture, restart only on a byte
  change), and the veth firewall lands before the online shortcut —
  `tests/unit/test_tailnet_netns.py`. Drift entries for both verdicts and for
  the no-provisioner case: `tests/unit/test_lifecycle_drift.py`.
- ENABLE_SSH convergence (addendum 2026-12-17): every `up` names `--ssh`
  explicitly (fresh join and prefs-only re-`up`), a live lane re-`up`s only on
  a proven `RunSSH` mismatch (silent prefs never re-auth a lane), the DNAT set
  carves `:22` out when the toggle is on (plan rows and rendered script
  agree), and both drift verdicts (mismatch flags, match and unknown pass) are
  covered — `tests/unit/test_tailnet_netns.py`,
  `tests/unit/test_lifecycle_drift.py`.
- Cage posture drift (addendum 2026-12-17): the interface probes match the
  reference box's verbatim `ufw status` (both the blanket-allow and the
  per-port deny shapes, v4 and v6), the guard greps that shape and not the
  numbered one, and a toggle flip / a missing veth allow each surface as drift
  lines — `tests/unit/test_tailnets.py`, `tests/unit/test_host_cage.py`.
- Host-lane drift lane (addendum): dry-run plans the re-claim, apply
  re-claims in place and re-keys the ledger row, failed re-claim names
  the stale rows — `tests/unit/test_tailnet_netns.py`
  (`test_host_lane_drift_*`). `collect-state`: command shape, sidecar
  default, and a full pull-back round-trip incl. the 0600 key member —
  `tests/test_remote_cli.py` / `tests/test_remote_transport.py`.
- Box (proved 2026-12-16): reference box env flipped to the list model,
  `modify` converged the netns unit, the key lane file, the DNAT/ufw posture
  per toggle, and the tailscale0 reuse guard (the existing host node rode
  the lane untouched, no re-enrollment). The hosted join's path there is the
  three-plus-two findings in the addenda below.

## Addendum — 2026-12-16 (box proof, first pass: the drift lane and the pull-back)

The switch-over modify against `TAILNETS=tailscale,hosted` landed the
networking and headscale phases (the box now runs its own headscale server
on its published hostname) and then stopped on the tailscale phase — on a
guard this ADR had inherited from the single-tailnet design, not on the new
namespace code. Measured on the box:

- The ledger row says `resource_id: <desired-name>`; the live daemon's self
  is `<desired-name>-2`. The suffix is control's auto-uniquify: the
  spent-key re-registration (the incident this ADR's Context already
  records) dropped the device row, and the re-registration collided with
  **two offline ghost rows** still holding the name. The old
  equality guard ("ledger says the node exists, but the backend could not
  find it") turned that recoverable state into a hard stop — the box could
  never converge again from its own most-likely failure mode.
- The guard is now a **drift lane**: a ledger row that the daemon no longer
  answers to falls through to apply, where `tailscale up` re-claims the
  hostname in place on the same tailnet identity (the reuse short-circuit
  still spares healthy boxes any `up` at all). Dry runs return a
  `plan_only` with action `update` and a re-claim note, so the drift probe
  reports `drift` — the truth — instead of crashing the read. When the
  re-claim cannot land (a ghost row still holds the name) the error names
  the admin-console cleanup. **Re-claim requires the reusable key** — the
  ADR's existing rule, now load-bearing for recovery, not just hygiene. A
  hostname edit on a live box converges through the same lane.
- The pull-back open item lands with it as the `collect-state` verb (whole
  state dir incl. `tailnet-keys/`, modes preserved, wizard-unit journals,
  `<env-stem>.collect/` sidecar; best-effort at the end of install/proof),
  retiring the "collect the key files manually" caveat.

Remaining for the ⏳ flip (operator console, measured list): delete the two
offline ghost device rows, add the device tag to the tailnet ACL, mint a
REUSABLE key into the env — then rerun the same `modify` and verify the
netns unit, the minted preauth key file, and the per-toggle DNAT/ufw
posture.

## Implementing commits

This ADR lands with the engine + TUI + docs commit (ADR 0031/0036
doctrine: behavior change and its record in one pass); the drift lane and
`collect-state` land with the addendum commit.

## Addendum 2026-12-16 (from-zero, second attempt — the guard was lying locally)

The console-cleanup list above is done (all three `openmerge*` device rows
removed, `tagOwners["tag:dokploy"]` added to the policy, OAuth pair in the
env file), and two corrections this pass earned the right to overwrite
earlier reads:

- **The env auth key was never spent.** The refusal that started the ghost
  chase was tags-only (`requested tags [tag:dokploy] are invalid or not
  permitted`) — the key itself is reusable-valid (proven by the passes that
  did register). "Spent key" was a wrong read of the first incident; the
  reusable requirement stands (it is what makes the re-claim lane work), but
  the key here was fine all along.
- **The daemon's cached `Self` is what the adoption guard actually saw.**
  After the tailnet rows were deleted, the next pass STILL died on
  `Refusing to adopt existing unowned Tailscale node 'openmerge'` — because
  a NeedsLogin `tailscaled` keeps answering `tailscale status --json` with
  the OLD `Self.HostName` (box-measured: `BackendState: NeedsLogin`, `Self`
  still `openmerge`, NodeID of a row that no longer exists). The ghost was
  local, not remote. `find_node_by_name` now requires an ONLINE self — an
  offline cached Self is exactly what the re-claim lane re-authenticates
  (regression: `test_find_node_by_name_ignores_offline_cached_self`).
- **Device deletion lives on the cookie lane now.** The v2
  `/devices/{id}` family (numeric, nodeId, FQDN, IP) is 404 on this control
  plane; the console's own `DELETE /admin/api/public/device/<numericId>`
  (cookie, in-page fetch) took all three rows with 200s. The ghost sweep is
  therefore a step of the ADR 0037 claim moment, not of the bearer lane —
  measured contracts and the full list are there, not duplicated here.
- **Operator-only scrub is box-proven**: the re-uploaded `.install.env` on
  the box carries zero `TAILSCALE_OAUTH*` lines at mode 600 while the
  wizard still plans the tailscale row off the auth key (ADR 0037).

## Addendum 2026-12-16 (hosted-net mint, headscale v0.29.8 CLI)

The next pass cleared the adoption guard and died one step later, on the
HOSTED net's own mint — three CLI-shape facts at the pin, all box-measured
against the live container:

- `preauthkeys create --user` **parses as uint**: passing the login answers
  `strconv.ParseUint: parsing "openmerge-me-node": invalid syntax`. The lane
  now resolves login → numeric id through `users list` first (the name-
  accepting behaviour is a newer CLI; the fix rides both eras).
- Structured output is **`-o json`**; `--format json` answers
  `unknown flag` at this pin (it is the older flag shape — the lane tries
  both, then the table).
- The table is pipe-separated **behind ANSI colour codes**, and the login
  sits under the legacy `Username` header with `Name` empty — the fallback
  matcher strips ANSI and takes the row containing the exact cell, id from
  column zero. The `-o json` payload puts the login under `name` and the
  preauth secret under lowercase `key` (both parsed now).

## Addendum 2026-12-16 (crash-residue adoption — the guard refused the box its OWN join)

The next two passes died on `Refusing to adopt existing unowned Tailscale
node 'openmerge'` with the tailnet GHOST-FREE and the daemon HEALTHY.
Box state explained it: the earlier pass had run the host-lane `tailscale
up` (registration landed: Running, online, `tag:dokploy`) and then died in
the same phase at the hosted-lane mint — before the phase checkpoint wrote
the ledger row. The re-run therefore saw an online name-collision with no
owned row and the guard, designed for foreign joins, refused forever.

- The collision branch now falls through to apply instead of raising: the
  collision can only be THIS box's own daemon (the backend resolves status
  from the local daemon Self), an online self is exactly what the re-claim
  lane re-authorizes, and apply's healthy short-circuit costs the pass no
  `up` and no key spend at all. The receipt carries an adoption note and
  the ledger row re-lands. (Regression:
  `test_online_unowned_self_is_adopted_not_refused`.)
- A foreign-tailnet join still fails where it always did — at `up`/key
  time, loudly — and the uninstall comment in the destroy-data lane was
  corrected: the logout there is tailnet hygiene (destroyed rows must not
  leave claimed devices), not a refusal workaround.

## Addendum 2026-12-16 (the namespace unit's flag — a test that pinned the bug)

The hosted lane's unit came up `activating (auto-restart)` forever: the
template wrote `--tun-name=dw…`, and tailscaled 1.106's flag is **`--tun`**
(its usage dump, captured from the unit's journal, lists `-tun string` and
no `--tun-name`), so the daemon exited `2/INVALIDARGUMENT` in a loop and
`tailscale up` for the hosted net found no socket. The render test had been
asserting the wrong flag verbatim — a unit-test pinning its own bug — so
the fix and the corrected assertion land together, with the journal quote
as the witness.

## Addendum 2026-12-16 (the hosted join's silence — three layered netns kills)

The namespace lane was healthy (daemon up, tun attached) but the hosted
`tailscale up` blocked forever and the node sat at `NeedsLogin` with an
**empty AuthURL** — silent, not refused. Three stacked causes, each hidden
behind the previous, all box-measured on the reference box:

- **The host's FORWARD chain drops the lane.** Ubuntu noble ships
  `DEFAULT_FORWARD_POLICY="DROP"` and ufw enforces it. Traffic from the
  namespace traverses FORWARD, not INPUT — so the ufw 443 ALLOW lines never
  apply to it however many are added. `iptables -L FORWARD` counted
  exactly the namespace's SYNs against the DROP policy. The setup script
  now owns an idempotent per-lane pair: ACCEPT on `-i <veth_host>` plus the
  conntrack reply leg on `-o <veth_host>`.
- **A netns has no usable DNS.** The netns inherits the host's
  `/etc/resolv.conf`, whose systemd-resolved stub points at the HOST
  loopback (127.0.0.53) — unreachable from inside a fresh namespace. The
  script now provisions `/etc/netns/<ns>/resolv.conf` (from
  `/run/systemd/resolve/resolv.conf`, the real upstream list, falling back
  to 1.1.1.1/9.9.9.9) and bind-mounts it into an already-existing netns
  behind a `cmp -s` guard, so re-runs converge without piling up mounts.
- **Nothing answers a link-local source.** The netns spoke to upstream DNS
  with its `169.254.x.2` transit address, unmasqueraded — the VPS uplink
  never replies to a link-local source, so resolution went out and died
  back (a UDP `nc -zuv` happily reports a send even when the world ignores
  it). The setup script now adds host-side
  `POSTROUTING -s <transit>/30 -o <default-dev> -j MASQUERADE` — the egress
  device read from the host's own route, not hardcoded. Receipt after all
  three landed: `curl` from inside the netns answers `404` on the box's own
  edge (headscale's `/machine` GET shape) and `301` on the open internet —
  the exact pre-state was `000` on both.
- **Hygiene: `tailscale up` gains `--timeout=120s` in both lanes.** The
  flag exists at the 1.106 pin (box-measured). Without it an unreachable
  control plane hangs a pass for 80+ minutes on a silent wait; with it the
  pass fails loudly at two minutes and the phase's own error names the net.
- **tailscaled refuses link-local transit by design.** With masquerade and
  FORWARD solved, netcheck from the netns still answered `UDP: false,
  IPv4: (no addr found)` while DERPs measured 4 ms — the daemon's netmon
  drops interfaces whose only address is `169.254/16` (RFC 3927 link-local)
  and defers login forever under a `network-status: the network is down`
  health flag. The transit /30 moved a byte over: **`169.253.<B>.0/30`**
  (IANA legacy-use, effectively unassigned), with the setup script sweeping
  the legacy `169.254` masq/DNAT rules out of both the host and the netns
  so already-provisioned lanes renumber in place.
- **headscale v0.29.8 mints preauth keys with an implicit `--expiration
  1h`** (box-measured: both early keys' `expiration` fields are their
  `created_at + 3600 s`). "Mint once, reuse forever" was quietly false: a
  re-auth hours later died as `authkey expired` even though the key read as
  reusable. The lane now mints with an explicit `--expiration 87600h` (10
  years) AND probes the stored key against `preauthkeys list -o json` every
  pass — the server masks the secret (`hskey-auth-<prefix>-***`) but
  carries the absolute expiry, which is exactly enough to answer
  alive/expired without ever reading a secret back. An expired or
  server-lost key transparently re-mints into the same 0600 file lane.
  (Regressions: `test_ensure_hosted_key_remints_when_the_stored_key_expired`,
  `test_ensure_hosted_key_keeps_a_live_stored_key`.)
- **DNAT adds gained a `-C` guard**: netns nat rules survive unit restarts,
  so the old plain `-A` piled one more copy of every public-port door on
  every `ExecStartPre`. (The management-port while-delete loops were already
  idempotent; the adds were not.)

## Addendum — 2026-12-17 (the two open items, closed on box evidence)

Both ⚠️ lines from Consequences are now ✅, and the box itself supplied the
proof that the second one was not hypothetical.

- **The netns live-health probe.** `reconcile_tailscale(dry_run=True)` now
  takes the namespace provisioner and, for every netns lane, reads the lane's
  OWN status socket (`tailscale --socket=/run/dokploy-wizard-tailnet/<id>/…
  status --json`). A silent socket, an unreadable one, or a `Self.HostName`
  that answers under another name all read as `online: false`; the drift entry
  names the net ids and says the apply re-claims them in place, so the phase
  folds back into the plan instead of waiting for the next apply to notice.
  A missing binary is an OFFLINE lane, not a crash (the probe swallows
  `OSError`): the drift check must be able to report the wreck. Without a
  provisioner wired the dry-run carries the plan alone — the pre-addendum
  behavior — so the ledger rows remain the proof there.
  (`tests/unit/test_tailnet_netns.py::test_dry_run_with_a_provisioner_probes_live_netns_health`,
  `tests/unit/test_lifecycle_drift.py::test_preserved_tailscale_phase_flags_an_offline_namespace_lane`.)
- **A live lane now converges instead of being skipped.** The apply path used
  to return the moment a lane answered online, which meant the setup script
  and unit stopped re-rendering while the lane stayed healthy. The reference
  box shows what that costs: its live transit had moved to `169.253.60.1/30`
  while the on-disk `/usr/lib/dokploy-wizard/tailnet/hosted/setup.sh` still
  carried the pre-fix `169.254` addressing — one `systemctl restart` away
  from a node parked back on the range tailscaled's netmon refuses. The lane
  now gets a `refresh()` on the online path: files re-render, the veth
  firewall posture re-applies, and the daemon restarts ONLY when a rendered
  byte actually moved, so steady-state passes never blink the node. The
  hosted key probe (the expiry self-heal) rides the same pass.
- **The veth posture landed before the online shortcut.** Same early return
  also skipped the ufw half of `ensure()`, which is why the reference box —
  `TAILNET_HOSTED_CONTROL_PLANE=true`, lane online for days — had no
  `Anywhere on v-4ca5c7h ALLOW` row in `ufw status` at all. The posture is
  now applied before the shortcut, so a lane that joined under any earlier
  posture still converges the firewall.
- **The deny guard was matching a listing ufw never prints.** The pre-fix
  guard grepped `'<port>/tcp[[:space:]].*DENY IN[[:space:]]+<iface>$'`, but
  `ufw status` puts the interface in the **To** column and prints the plain
  action without `IN`. Measured on the box (2026-12-17, scratch rule on an
  unused port, inserted and deleted):

  ```text
  8123/tcp on tailscale0     DENY        Anywhere
  8123/tcp (v6) on tailscale0 DENY        Anywhere (v6)
  ```

  So the guard never matched, and every cage re-apply inserted a fresh copy of
  the trio — a rule pile-up on exactly the interface the toggle controls. The
  guard and the drift probe now share one pattern
  (`^<port>/tcp( \(v6\))? on <iface>( \(v6\))?\s+DENY`; `\s` is the GNU-grep
  twin of `[[:space:]]`, so the same string serves both).
- **The toggle flip needs no forced preflight.** `converge_host_cage()` runs
  on every real pass (ADR 0029, plan-neutral by construction), so the fix is
  in the probe, not the planner: `cage_drift()` now derives the expected
  posture per interface — blanket allow where the net carries the control
  plane, the management trio denied where it does not — and reports a stale
  row of the wrong kind as drift (`tailscale0 management deny missing for
  22, 3000, 8124`, `v-<tok>h interface allow missing`). A dry run prints it,
  the next real pass fixes it. Hosted-only boxes are covered too: the
  namespace veths are checked whether or not a host daemon exists.
  (`tests/unit/test_host_cage.py::test_cage_drift_flags_a_stale_blanket_allow_after_the_toggle_moves`,
  `::test_cage_drift_flags_a_namespace_lane_missing_its_veth_allow`.)
- Still open, unchanged in status: `ENABLE_SSH` reaches `tailscale up` on the
  first join net only. *(Closed the same day — see the ENABLE_SSH addendum
  below.)*

## Addendum — 2026-12-17 (the last ⚠️: ENABLE_SSH on every lane)

The ⚠️ line was stale in its mechanism and right in its consequence, and the
box settled both. What was actually true: each netns lane already passed
`--ssh` to its `tailscale up` **at join time**, but nothing ever reached a
LIVE lane — `refresh()` re-rendered files and never re-`up`ped, so flipping
`TAILNET_<ID>_ENABLE_SSH` on a converged box changed nothing; and the host
daemon's reuse path short-circuited the same way.

- **`tailscale up` on a registered node moves prefs without re-registering**
  (box-measured 2026-12-17): `up --ssh --hostname=… --login-server=…` on the
  live hosted lane flipped the pref (`RunSSH` in `tailscale debug prefs`) and
  the node stayed `Running` — no re-auth, no key touched. But the CLI
  **refuses to run unless every non-default flag is named**, so a later bare
  re-`up` after an enabled toggle would have wedged the lane. The wizard now
  always names the flag (`--ssh=true/--ssh=false`, both lanes; the explicit
  false doubles as the toggle-off convergence), and the prefs re-`up` names
  the full current flag set while carrying **no auth key** — a re-up must
  never look like a re-auth, because a spent one-shot key is exactly the
  ADR's measured re-auth trap. The convergence therefore acts only on a
  PROVEN mismatch: unreadable prefs (`debug prefs` silent) leave the node
  alone, and the drift probe reads `None` as not-drift.
- **The `:22` DNAT is a door that must yield.** A control-plane netns net
  DNATs tailnet-arriving `:22` to the host sshd — PREROUTING intercepts
  before local delivery, so the node's own `daemon-sshd` never sees a
  connection while the rule stands. `lane_dnat_ports()` carves `22` out of
  the DNAT set when the net carries `ENABLE_SSH` (the plan rows say the same:
  `dnat_ports: [3000, 8124]`), and the script's existing delete-then-add
  sweep converges a stale `:22` rule away on the same pass. Toggle off and
  the door returns, box-measured in both directions on the reference box
  (`ip netns exec dw-hosted iptables -t nat -S PREROUTING` went 22-less and
  back, node `Running` throughout).
- **What the wizard cannot mint: the net's SSH rules.** With the toggle on,
  tailscaled itself reported `Tailscale SSH enabled, but access controls
  don't allow anyone to access this device` — headscale v0.29.8 ships its
  default policy with **no `ssh` section**, and the pack renders no policy
  file, so a hosted net needs SSH rules before sessions check. That is the
  net's control plane speaking, same as SaaS ACLs on the join side; the
  plumbing is now honest, the policy lane (a wizard-managed headscale
  policy file, mirroring the SaaS `tagOwners` repair) is a named follow-up.
- The dry-run probe reports `ssh_enabled` on every lane row (from
  `tailscale debug prefs`, host daemon included), and the drift check flags
  a bool-vs-desired mismatch — so a toggle flip is visible to `--dry-run`
  and converges on the next real pass, no forced phase.
  (`tests/unit/test_tailnet_netns.py`,
  `tests/unit/test_lifecycle_drift.py::test_preserved_tailscale_phase_flags_an_ssh_pref_drift`.)

## Addendum — 2026-12-17 (the headscale policy lane lands; one honest caveat)

The follow-up the ENABLE_SSH addendum named — "headscale ships no ssh rules;
a wizard-managed policy lane is owed" — is now code. The wizard **owns** the
hosted net's policy document and converges it on every real tailscale pass.

What was measured at the v0.29.8 pin (live, reference box):

- The CLI lane is `headscale policy get/check/set` (distroless-safe: exec the
  binary, stage the document with `docker cp`). `set` stores in the database
  and only works when the config enum is the literal **`database`** — file
  mode answers `update is disabled for modes other than 'database'`, and
  `HEADSCALE_POLICY_MODE=db` is rejected as `no supported policy mode found`,
  so the pack renders `HEADSCALE_POLICY_MODE: database` (a content-only
  change: it rolled out with `--force-phase headscale` twice, ADR 0019's
  rule for rendered-byte changes, because the env-keyed plan stays noop).
- The v2 ssh-rule schema is stricter than the official model suggested: the
  fields are `src`/`dst`/`users` (no `hosts`, no `dstPorts`); ports ride tag
  aliases (`tag:x:22`) but tagless dsts take **no** port suffix; `*` and bare
  hostnames are invalid dsts; `user@host` dsts restrict `src` to that same
  user (useless for the wizard); `users: ["*"]` is rejected; and a tagged
  src may not target `autogroup:member`. `policy check` is a real validator
  and even enforces that tag dsts exist on nodes — which is why the lane
  pushes **after** the node joins in the same pass.
- The document: explicit accept-all `acls` (an operator who once gains a
  policy must not suddenly lose today's default-everything reachability),
  `tagOwners` mapping every advertised tag to `@all` (the hosted mirror of
  the SaaS claim lane's repair), and — only while a hosted net carries
  `ENABLE_SSH` — one ssh rule: `@all` may reach member devices as `root`.
- Converge is compare-first: `get -o json` compared as parsed data, so key
  order is not drift and a settled net skips the set. On the box the lane
  was proven in both directions, and the flip back **reclaimed a manually
  edited policy without complaint** — the doc is the wizard's.

The honest caveat, measured and named: on the reference box — a tailnet
whose only user is the preauth robot — every shape of ssh rule compiled to
**zero** netmap `SSHPolicy` (checked via status after a full unit restart;
no compile errors in the server log; explicit-user and autogroup srcs alike).
The document is stored and served; what remains unproven is the
session-check path, which needs a human user in the net — and that lane
(Casdoor OIDC sign-in) already exists on this box. A second device signing
in through the front door is the pending proof; if headscale's principal
mapping skips preauth-only users, that is headscale's bug to fix, and the
wizard's document shape is what its source says to send. The lane therefore
lands as: policy converged + stored (proven), session check on a human-joined
device (named, pending).

## Addendum — 2026-12-17 (the policy lane gets its customization knobs)

The follow-up the policy-lane addendum left named — "an operator knob for
who SSH can reach, and a passthrough for a hand-written document" — is now
code, and it lands on the resolved `Tailnet` model, not on new machinery:

- `TAILNET_<ID>_SSH_USERS` (csv; default `root`) sets the OS users the
  wizard's ssh rule admits. Everything about the lane is unchanged — the
  rule shape, the compare-first converge, the push-after-join — only the
  `users` list is the operator's instead of a hardcoded `["root"]`. An
  empty value means the default (the server rejects `users: []` exactly as
  it rejects `"*"`).
- `TAILNET_<ID>_POLICY_JSON` is the escape hatch: a full policy document in
  the env file, which the lane converges **instead of** the generated one.
  Deliberately an override of the *content*, not of the *ownership*: the
  wizard still compares against the server, still runs `policy check`
  before `policy set`, and still re-asserts the operator's document on
  every pass — a drifted server gets the operator's doc back, not the
  wizard's. It must parse as a JSON object (a named refusal before the
  server's parse error is ever reached); anything the vendored v2 parser
  rejects (see the schema notes above) fails `policy check` loudly.
- Both knobs sit on `Tailnet` (`ssh_users` / `policy_json`), so they join
  the state document only when non-default (pre-0036 docs round-trip
  byte-identical), hydrate back out of the env writer, and pass through the
  TUI row losslessly — the network screen does not render them, but a TUI
  re-save no longer drops a hand-set key.
- The plan gate needs no new rule: every `TAILNET_*` key already folds the
  tailscale phase on change, so flipping a knob re-pushes on the next plain
  modify, exactly like `ENABLE_SSH`.

Regressions: `tests/unit/test_tailnets.py` (defaults, csv dedup+sort, env
round-trip, state-document round-trip), `tests/unit/test_tailnet_netns.py`
(knob lands in the rule, override replaces the document but still skips on
agreement, the two named refusals, and the reconciler wiring end to end).

Live proof on the reference box the same day, in order: adding `_SSH_USERS`
alongside the `ENABLE_SSH` toggle folded the phase through a plain modify
and the server's stored rule answered `users: ["root", "ubuntu"]`; adding
`_POLICY_JSON` (an operator document with a `check` rule and a `checkPeriod`
the generated document never emits) replaced the wizard's doc outright —
content override, ENABLE_SSH notwithstanding; a forced re-pass answered
`"policy": "unchanged"` (the compare-first lane skips the set for operator
docs too); dropping all three keys restored the generated acls-only
document, the `:22` DNAT, and `RunSSH: false` — the box back to its original
posture.

## Addendum — 2026-12-17 (the session-check proof ran headlessly; the caveat moved, not closed)

The pending proof above — "a session check needs a human device in the
net" — was run the same night without a human: the OIDC join was driven
end to end over HTTP from the box (a throwaway `tailscaled` in userspace
mode, Casdoor form login against `app-built-in` with `type:"login"`, the
register→authorize→callback chain, and the confirm POST — which is
CSRF-gated: the confirm GET sets a `headscale_register_confirm` cookie and
the POST must resend it as a form field). The human user row and its
device landed in the net. Result, measured: **the hosted node's netmap
still carries ZERO SSHPolicy rules — and so does the human device's own**
— while `policy get` serves exactly the stored document (shapes tried:
`@all` and explicit `admin@` sources; both devices' netmaps; unit restarts
between). So the zero is NOT the preauth-only-user artifact the first
addendum suspected; it reproduces upstream issue #3149 ("tailscale debug
netmap shows SSHPolicy of { rules: null }") at the v0.29.8 pin. What the
lane guarantees stays what the addendum above claimed — the wizard's
document is validated, stored, and served by the server, reclaimed on
drift — and the session check now waits on headscale's netmap path, not on
an operator's browser. Cleanup verified: proof device logged out and
deleted (`headscale nodes delete --force -i <id>` — the flag is
`--identifier`, uint), userspace daemon and /etc/hosts edits gone, the
wizard force-phase reclaimed its own acls-only document. The one residue
is the `admin` user row in the net — inert, and honest to leave: it is
exactly what a human's first OIDC join creates.

## Addendum — 2026-12-17 (ADR 0039): the carry promise, kept

The screen comment promised that the advanced policy knobs (`ssh_users`,
`policy_json`) survive a TUI re-save "carried raw so a TUI re-save never
silently drops keys an operator set in the env file by hand". Once the network
screen grew row widgets, that stopped being true: `_read_rows` rebuilt every
`TailnetRow` from widgets and dropped the two unrendered fields on each
collect. The ADR 0039 parity contract caught it. Both front-ends now carry
them by index again — the TUI from the prior row it re-mounts over, the web
form from the prior `effective_tailnets()` entry — and the preset-reseed path
(carried credentials on a radio change) carries them too, matched by mode.
Regression-pinned in `tests/unit/test_webui_form.py`.
