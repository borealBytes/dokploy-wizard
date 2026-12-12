# 0028 — Host swap convergence: percent-of-RAM OOM insurance on every pass

- **Status:** Accepted (2026-12-12)
- **Date:** 2026-12-12
- **Amends:** —
- **Relates to:** 0020 (the Full Pack Set memory gate that surfaced it), 0025 (reference box)

## Context

The roster-verification pass (ADR 0020 addendum, same night) hit the preflight
wall the moment `matrix` joined the enabled packs on the reference box: the
Full Pack Set profile (matrix+coder) requires 12 GB and the box — sold as
12 GB — reports MemTotal 11.68 GiB, which `_read_memory_gb` floor-divides to
**11**. The gate missed on the floor, not on silicon. Two facts fell out of
that rejection:

1. The operator's declared-fact lane (`HOST_MEMORY_GB`) existed, but the
   modify classifier treated adding it as an *unmodeled change* and refused
   the pass outright — the very key preflight reads was un-modify-able.
2. The box had **zero swap** on 11.68 GiB of RAM running Dokploy, Coder,
   LiteLLM, Postgres, Redis, Gitea, FileX, ONLYOFFICE, DocuSeal, the tunnel,
   and now Matrix, Headscale, and Moodle. The profiles size the PLAN; nothing
   protected the RUNTIME when memory got tight — an idle-since-morning app
   gets OOM-killed instead of paging out.

## Decision

- **The wizard converges `/swapfile` on every real pass** (install, rerun,
  modify — including the noop ones). `src/dokploy_wizard/host_swap.py`:
  `converge_host_swap(raw_env, host_facts, dry_run, backend)` runs right
  after host-fact collection, before preflight, so the insurance is up
  before any phase pulls images.
- **Size is a percentage of RAM**: `HOST_SWAP_PERCENT` (default **50**),
  `HOST_SWAP_MAX_GB` (default **16**) caps it so a 128 GB host doesn't waste
  half its disk on insurance it will never cash. `0` disables the lane.
  `target = max(1, min(max_gb, memory_gb * percent // 100))`.
- **Grow-only.** Existing active swap at or above the target is a no-op: the
  lane never shrinks, churns, or swaps off vendor-partition swap. Below
  target with `/swapfile` active it swaps off, re-fallocates (dd fallback on
  fallocate-refusing filesystems), `chmod 600`, `mkswap`, `swapon`, and
  ensures one `/etc/fstab` line.
- **Insurance, not anchor.** Non-Ubuntu hosts and mock-mode runs skip;
  privilege or command failures report `outcome=failed` with a loud note in
  the pass summary (`summary["host_swap"]`) and the pass continues. The next
  pass retries.
- **Plan-neutral by construction.** The lane re-runs every pass and reads
  the env fresh, so `HOST_SWAP_*` deltas are not changes any phase must
  model; the classifier ignores them alongside the probe overrides.
  The same classifier fix lets `HOST_MEMORY_GB` and friends ride a modify —
  a probe override declares the MACHINE, not the stack, and the preflight
  reads it fresh every pass anyway (`_PREFLIGHT_PROBE_ENV_KEYS`,
  `_HOST_SWAP_ENV_KEYS` in `lifecycle/changes.py`).
- The Full Pack Set memory gate itself is **unchanged**: it protects runtime
  performance (a 4 GB box with swap still thrashes matrix+coder), and
  `HOST_MEMORY_GB` remains the honest lane for sold-RAM-vs-floor artifacts.
  Swap is the cliff insurance; the profile is the slope.

## Consequences

- Fresh Ubuntu boxes get swap sized to the machine at install time, with no
  operator action; opting out is `HOST_SWAP_PERCENT=0`.
- The reference box's hand-made 4 GB file (the night before this ADR) is
  adopted and grown to the declared-fact target (6 GB with
  `HOST_MEMORY_GB=12`) on the next modify — same path, same
  fstab line, no orphan.
- `inspect-state` / the flow summary carries `host_swap` with the outcome,
  target, and actions taken, so the insurance is visible, not folklore.

## Verification (pending, reference box same night)

- [x] Classifier: `HOST_MEMORY_GB`/`HOST_SWAP_*` additions plan as noop /
      ride a real modify without an unmodeled-change rejection (unit).
- [x] Sizing, grow-only, recipe, dd fallback, fstab idempotence, mock skip,
      non-Ubuntu skip, privilege-failure note (unit).
- [x] Box: the roster `modify` (`PACKS` + `headscale,matrix,moodle`) ran the
      lane: the hand-made 4 GB file was adopted and grown to the 6 GB target
      (`HOST_MEMORY_GB=12` declared; measured `/swapfile` 6,442,450,944 bytes
      at pass time, `swapon --show` active, exactly one
      `/etc/fstab` line). The summary row is captured on the relaunched pass
      (the first one aborted at the matrix pack — ADR 0020 box receipt).
