# 0034 — Provider-swappable VPS snapshots (Contabo first)

- **Status:** Accepted (2026-12-15)
- **Date:** 2026-12-15
- **Amends:** —
- **Relates to:** 0027 (CLI-first — this lane's tooling ruling), 0005 (the pin-and-hash rails the downloaded binary rides), 0033 (snapshot failures alert by mail), 0024 (the provider snapshot as artifact, prior note), 0003 (why per-pack backup lanes were never the answer)

## Context

The data plane had no backup. The upgrade apply dumps shared-core Postgres
(ADR 0005) and offsite object-storage buckets exist, but the rsync lane is
future work — nothing scheduled anything, and the review said the box's
most valuable artifact is its own past.

Contabo's paid "Auto Backup" add-on turned out to be only *their
scheduler*: the manual snapshot slots — count is plan-dependent, the panel
shows yours — are free and API/CLI-scriptable through the first-party
`cntb` tool. The box can schedule its own whole-VM rollback points at no
additional cost, and restore is a provider operation, not a wizard one.

## Decision

A `snapshots/` package with a `SnapshotProvider` protocol; Contabo is the
first implementation and the rest are future work of the same shape.

- **GFS pruning is the provider-agnostic core** (`plan_pruning`): keep the
  3 most-recent dailies + the oldest ≥ 7 d + the oldest ≥ 14 d — a
  reachable restore ~2.5 weeks back in ≤ 5 slots, sized to fit the
  smallest plan. Quota discipline is delete-before-create; the newest
  snapshot is never prunable (the rotation can shed everything but now).
- **The Contabo provider drives `cntb`**, CLI-first per ADR 0027: the
  official tool covers every operation needed (snapshot
  list/create/delete/rollback, `-o json` everywhere, env-var auth via the
  viper prefix `CNTB`), so no REST lane is justified at the measured gap.
  The downloaded-binary objection from the Casdoor CLI ruling (ADR 0020
  addendum) does not apply: this **is** the provider lane's product
  surface — the box already calls the provider's API either way, and the
  question was only whether to speak it through their tool or hand-rolled
  HTTP. ADR 0005's rails make it a supply-chain object: v1.7 version pin,
  GPL-3.0 (executed as a subprocess, not linked), linux-amd64 verified at
  sha256 `9ac98e6c384dcc47074d2e8c46316a49d1440f1baaaa1a7dd27e8147ecf312a8`
  against the release checksums before first exec.
- **Credentials ride `.install.env`** (`CONTABO_API_CLIENT_ID`,
  `CONTABO_API_CLIENT_SECRET`, `CONTABO_API_USERNAME`,
  `CONTABO_API_PASSWORD`, `CONTABO_INSTANCE_ID`), passed to `cntb` through
  the verified `CNTB_OAUTH2-*` env keys (dashes live; viper registers no dash replacer) — never argv, where every `ps`
  could read them. deployment.md carries the token-scoped advice: mint a
  snapshot-scope API credential in the panel, not the whole-account key.
  `SNAPSHOT_PROVIDER` selects the provider; unset leaves the lane dark.
- **The box schedules itself:** a systemd timer pair
  `dokploy-wizard-snapshot` (`OnBootSec=10min`, `OnUnitActiveSec=24h`)
  invokes `dokploy-wizard snapshot --automatic` on the identity-timer
  pattern. Failures mail through the ADR 0033 alert lane. Operator verbs:
  `snapshot --now`, `snapshot --status`.

## Semantics (stated honestly)

- **Live snapshots are crash-consistent, not app-coordinated.** Postgres
  replays WAL and recovers; crash-consistency is exactly what it is
  designed for. The upgrade lane's `pg_dumpall` remains the logical
  backup — this is the rollback point, not the export.
- **Same-datacenter.** The lane defends against bad changes, not against
  datacenter death; the offsite object-storage rsync stays on the open
  ledger (docs/HISTORY.md).
- **Restore is a whole-VM atomic time machine**: databases, state dir,
  and certificates roll back together, so a restore never leaves
  cross-surface skew for the wizard to reconcile by hand.

## Consequences

- Five new env keys and one downloaded binary enter the secret/supply-
  chain budget; the hash pin and the checksum verification are the price
  of CLI-first here, paid up front.
- Slot counts vary by plan, so the GFS roster is written to fit ≤ 5 and
  the prune plan is what the CLI asserts — a plan with more slots enjoys
  the same floor, not a different ceiling.
- Provider-specific behavior hides behind the protocol; the second
  provider is where the interface earns its keep (honest risk: the first
  may under-ask).
- A restored box is an older box: whatever the world changed in between,
  the next convergence pass reconciles (cage, pins, ledger all ride the
  state that rolled back with it).

## Implementation

- (landing this branch — sha pending)
- Lanes: `snapshots/` (protocol, `plan_pruning`, `contabo` provider
  driving `cntb`), the CLI verbs, the timer-pair render on the
  identity-timer pattern, `.install.env` keys + deployment.md rows, and
  alert-lane integration for failures.
