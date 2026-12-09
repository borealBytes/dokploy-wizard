# 0007. Convergence-first modify; `--force-phase` for side effects

- **Status:** Accepted
- **Decided:** 2026-11-19 (retro-captured 2026-12-09)
- **Implementing commits:** `a503a88`, `a503a88`/modify-flow tests, `1c4e16f`

## Context

Rerunning the installer against a healthy box must be boring — that is what
makes repeated proofs cheap and interrupts survivable. But some side effects
live *inside* a phase's apply (the Gitea roster, key reconciliation) and a
pure noop would starve them.

## Decision

`modify` is convergence-first: an unchanged box answers `"mode": "noop"` in
seconds. Re-running an interrupted install is safe by design (adopt-or-create
everywhere; `install-retry ignores the ephemeral docker auth pair`). When an
operator needs a real pass over an already-completed phase, `--force-phase
<phase>` folds exactly that one phase into the plan for one real pass — and
the remote helper forwards the same flag.

## Consequences

- Every phase must be idempotent to re-apply; `--strict-idempotency` in the
  proof flow asserts unchanged healthy services stay no-op.
- Notes are the audit channel: lanes report what they aligned, repaired, or
  spared (and *why* they skipped — an honest skip note beats a silent one).
- This doctrine is what makes the two-path validation (0026) possible at all.
