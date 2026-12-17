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

- (landed: fd15829)
- Lanes: `snapshots/` (protocol, `plan_pruning`, `contabo` provider
  driving `cntb`), the CLI verbs, the timer-pair render on the
  identity-timer pattern, `.install.env` keys + deployment.md rows, and
  alert-lane integration for failures.

## Addendum — credential minting measured (2026-12-15, first key import)

Panel-minting walkthrough proved out against the live IAM. Facts worth
pinning: the legacy ``iam.contabo.cloud`` host is retired (NXDOMAIN); the
token endpoint is Keycloak at ``auth.contabo.com/auth/realms/contabo/...``,
which is exactly what the pinned cntb v1.7 bakes as its default — no
``CNTB_OAUTH2-TOKENURL`` override needed. The panel exposes Client ID and
Client Secret directly on Security & Access (no generation ceremony), but
the grant cntb uses is **password** grant: the API password is a separate
value set through the "Send Link" email — an email-link OTP the operator
must redeem once; there is no API path to set it without a panel session.
Discriminating which credential is wrong is measurable from one probe:
``invalid_client`` = wrong secret, ``invalid_grant`` = client good, password
missing/rot. Verification lane as designed: with the five keys present the
next real pass installs cntb (pinned digest) + the snapshot timer pair, and
``snapshot --status`` answers from the live API — it correctly reported
``invalid_grant`` on the box while the panel password was still unset.

## Addendum — the lane is live; sub-user is the real minting path (2026-12-15, evening)

The addendum above named the panel Send-Link as the irreducible operator
step; the evening disproved that for the *new* console. Measured: the legacy
panel URL now serves the new panel itself (no way back), and its Access &
Security Send-link is a plain **login-password reset** (the mail came from
auth.contabo.com, subject "Reset your Contabo password") — completing it
would rotate the operator's panel login, not mint an API credential.
client_credentials is rejected outright ("Client not enabled to retrieve
service account"), and cntb v1.7 has no OTP parameter, so the password
grant demands an MFA-exempt password the new console no longer offers the
primary user. The lane's real minting path is a **sub-user**: Users →
Create user → Full access (the creation flow's restricted-permissions
branch offers no endpoint-scoped role; scoping can follow via Roles),
"Force User To Setup 2FA" left OFF, invoice mail off; verify the sub-user
email, set its password at first login, and the standard password grant
answers 200. The sub-user's email + password replace the primary pair in
CONTABO_API_USERNAME/PASSWORD — the client ID/secret stay account-wide.
Lane proof after the swap, all on the reference box: ``snapshot --status``
answered the live roster, ``--now`` created the dated snapshot (visible
provider-side), and the nightly pass stays quiet on success by design —
mail rides failure only. The first pass adds a second same-day slot (the
pass creates today's snapshot unconditionally); the newest-never-deleted
guard and the daily-keep shape make that harmless.

## Addendum — measured slot cap, quota-adaptive shape, auto-backup default (2026-12-15, night)

The plan-dependent slot count is now a measured fact, not a panel lookup:
the reference box's plan (a V95-era Cloud VPS 20 SSD; the 2026 catalog
successor is the 2-slot Cloud VPS 6, V154) answers HTTP **402** — body
`Total snapshots exceed the total max limit of 2 snapshots` — on the third
create. There is no quota endpoint (`snapshot-quota` and friends 404); the
ladder is only visible in `compute/instances/{id}/products/available`,
where each upgradable product carries its own `snapshots` count
(1 / 2 / 3 / 3 / 3 / 3 across the SSD cloud line, 5 for VPS Plus, 0 for
Storage VPS).

The lane now *learns* instead of guessing. A 402 whose message parses
(`limit of (\d+) snapshot`) sets the cap mid-pass: the GFS shape is
re-derived (`derive_shape`: >=5 -> 3 dailies + 7d/14d anchors, 4 -> 3 +
7d, <=3 -> daily tier only, sized to the cap), the number persists to
`snapshot-quota.json` (mode 0600, in the state dir), and the single retry
prunes through the honest number — the same pass that hit the wall
converges on the other side of it, no alert, no operator round trip. Once
persisted, the pre-create prune targets **cap-1** so the new snapshot's
slot is reserved before the create, and the post-pass prune re-checks
against the full cap; `plan_pruning`'s `max_snapshots` argument demotes a
stale oversized shape's oldest keeps, with the newest-never-deleted guard
still on top. `SNAPSHOT_MAX_SLOTS` (env) outranks everything learned.

The lane also flips from opt-in to **default-on**: `resolve_provider`
infers the provider from a vendor hostname signature (the box's own
hostname carried no domain, so in practice the trigger is credential
presence — you do not mint Contabo credentials for a Hetzner box; a
partial `CONTABO_*` set still raises) and `SNAPSHOT_AUTO_BACKUP=false`
(`0`/`no`/`off` accepted) is the opt-out brake, honored even next to an
explicit provider. The coder phase's timer-pair gate resolves through the
same function, and a misconfigured lane degrades to a note, not a failed
phase. Both new keys join the ops-lane ignore-set, so flipping them never
dirties a modify plan. Operator env files shed what the lane no longer
needs: the zone ID (the planner resolves it from token + root domain) and
the root-password key (the ADR 0030 deploy-key sidecar is now the proven
auth lane); the account ID stays — the planner hard-requires it.

## Addendum — the instance id is discovered, not typed (2026-12-15)

The accepted text listed five env keys. The fifth — `CONTABO_INSTANCE_ID` —
does not need to be one. Measured on the reference account: the password
grant's token already answers `GET /v1/compute/instances` (and the pinned
`cntb -o json get instances` rides the same endpoint, its tarball sha
unchanged at `9ac98e6c…312a8`), and each row carries
`ipConfig.v4.ip` plus `additionalIps[].ip`. The account holds **two**
running instances — the reference box (US-east) and a second EU box — so
"the only row" is not a selector; matching `VPS_HOST` against the row IPs
is. The lane therefore derives the instance lazily on first call and caches
it.

Consequences, landed this commit:

- The **required** Contabo credential set is now **four keys** (client id,
  client secret, username, password). `CONTABO_INSTANCE_ID` survives as an
  **optional pin**: set, it short-circuits discovery entirely — the escape
  hatch for an account where two instances share an address, or where the
  box to snapshot is not `VPS_HOST`.
- `base.py` splits the key tuple: `CONTABO_API_ENV_KEYS` (the four required)
  vs `CONTABO_ENV_KEYS` (the full watch set — inference trigger and ops-lane
  ignore list, still every key plan-neutral present-or-not). The factory
  now also threads `VPS_HOST` into the provider as `vps_ip`.
- Discovery is **loud on every non-unique answer**: no `VPS_HOST` and no
  pin → raise; no row carries the box IP → raise naming the whole
  inventory; several rows carry it → raise and ask for the pin. It never
  guesses a box.

The operator's env files shed `CONTABO_INSTANCE_ID`; the panel walkthrough
in deployment.md drops the "copy the numeric id from the URL" step to match.

## Addendum — the claim lane verifies and pins up front (2026-12-17)

ADR 0037's owed `contabo-claim` follow-up landed as the plain-API half (no
browser — Contabo's panel click is unrecoverable by API, the measured
client-only minting story above is why): `dokploy-wizard contabo-claim
--env-file f [--check]` runs one `cntb get instances` as both auth probe and
inventory read, applies this ADR's own IP-match rule to resolve `VPS_HOST`,
and writes `CONTABO_INSTANCE_ID` into the env file — the discovery above,
made explicit before a timer needs it. An existing pin is verified, never
re-derived; an unverifiable pin is kept with a note. The credentials stay
box-side (the snapshot timer runs there, per the original design), and the
operator-side binary moves to a user-owned checksum install when
`/usr/local/bin` is not writable — the verb never demands sudo. Full shape,
receipts, and the remaining panel-click backlog: ADR 0037, addendum
"the owed `contabo-claim` lane lands — as the plain half".
