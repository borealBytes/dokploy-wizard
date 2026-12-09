# 0025. openmerge.me is the reference box; two-path validation; showmeseewhy frozen

- **Status:** Proposed → **Accepted with commit A** (process decision, effective now)
- **Decided:** 2026-12-09 (owner directive)
- **Implementing:** the branch's whole validation strategy

## Context

The original plan wanted a disposable scratch VPS. The owner bought a real
box instead (openmerge.me, `«box-ip»`, Contabo) and directed: make it
the reference — prove the ladder **in place** first (because that is exactly
what showmeseewhy will one day face), then wipe and reinstall repeatedly
until fresh installs are boring. Prod (showmeseewhy, «prod-ip»,
probe-verified distinct) stays frozen until a separate GO #2.

## Decision

Two complementary paths, both on the same box:
1. **Install today's main** (pre-Casdoor) → the box mirrors prod's shape
   (same packs, same admin, same provider keys — deliberately; verified
   file audit + probe 2026-12-09).
2. **The ladder in place:** commits A→J applied as successive
   `modify`/`upgrade` increments, troubleshooting each rung as real branch
   commits.
3. **Wipe and redo:** `uninstall --destroy-data`, fresh `install` (with
   `--image-bundle` once J lands), repeat until the cold install is one
   boring command with empty notes and measured time in `docs/verification.md`.
4. Optional per-cycle: rerun the ladder on the reinstalled box — fresh
   end-state ≡ in-place end-state, forever.
Env file: `VPS_HOST`/`ROOT_DOMAIN`/`TAILSCALE_HOSTNAME` are the only
intended diffs; the shared root password is an acknowledged owner decision
(S-3), the active CF token is the zone-scoped one (line-38 after the
2026-12-09 swap; the ex-line-37 token is dead at Cloudflare, re-issue later).

## Consequences

- The six-phase code audit of the finished branch is the last gate before
  GO #1 (openmerge.me lives as the reference box).
- GO #2 (showmeseewhy cutover) remains a separate decision on separate
  evidence; mailson's usage must not hiccup through it.
