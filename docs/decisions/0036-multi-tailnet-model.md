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
- ⚠️ Tailscale SSH (`ENABLE_SSH`) is honored on the **host-daemon lane
  only**; netns nodes get control-plane SSH through the DNAT-ed host sshd
  (the cage allows the veth), and the unit does not run the `tailscale` SSH
  fork inside the namespace. Documented gap, not a silent break: the field
  round-trips but only the first join net's value reaches `tailscale up`.
- ⚠️ Live drift check (drift.py) verifies the host-daemon lane's owned
  reuse; netns lanes are proved by the phase's own apply/verify, and a
  live netns-health drift probe is an open item.
- ⚠️ Flipping the control-plane toggle for the **host-daemon** net on a live
  box changes ufw posture through the cage, which renders in the host-prereq
  lane: run the modify with the cage re-applying (`--force-phase preflight`)
  or the netns lanes will converge while `tailscale0`'s blanket allow lags.
  The netns-side toggle needs no such help (the setup script + provisioner
  re-render ufw during the tailscale phase itself).
- ✅ The remote helper's pull-back lands as `collect-state`: one tar of the
  whole state dir (snapshots excluded by default; `tailnet-keys/` included,
  modes preserved) plus the wizard-owned systemd journals, unpacked under
  `<env-stem>.collect/` beside the env file. `install` and `proof` run it
  best-effort at the end of a successful pass; a failed collect is a
  progress line, never a red pass.
- ⏳ Box proof mid-pass (first attempt 2026-12-16, addendum below): the
  headscale server and the networking lane are LIVE on the reference box;
  the namespace lane waits on a rerun after operator console work (delete
  the stale duplicate device rows, add the device tag to the ACL, mint a
  REUSABLE key).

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
- Host-lane drift lane (addendum): dry-run plans the re-claim, apply
  re-claims in place and re-keys the ledger row, failed re-claim names
  the stale rows — `tests/unit/test_tailnet_netns.py`
  (`test_host_lane_drift_*`). `collect-state`: command shape, sidecar
  default, and a full pull-back round-trip incl. the 0600 key member —
  `tests/test_remote_cli.py` / `tests/test_remote_transport.py`.
- Box (mid-pass, same ledger as the 0035 from-zero proof): flip the reference
  box env onto the join + `hosted` list, run `modify`, and verify the
  netns unit, the preauth key file, the DNAT/ufw posture per toggle, and the
  tailscale0 reuse guard (no re-enrollment of the existing node).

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
