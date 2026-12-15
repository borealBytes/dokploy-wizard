# 0032 — Supply-chain digest pins with quiet-period auto-adoption

- **Status:** Accepted (2026-12-15)
- **Date:** 2026-12-15
- **Amends:** 0005 (the digest rails generalize from the two gated services to every wizard-managed image)
- **Relates to:** 0033 (adoption receipts ride the alert lane), 0024 (bake asserts against the same digests), 0019 (why the Terraform pin is report-only)

## Context

The 2026-12-15 security review found floating tags where ADR 0005's rails
said there should be digests: `:latest` on docuseal, seaweedfs, and the
postfix relay, plus an unpinned workspace base in the Terraform template.
Probed tonight — the reference box's running images against the registry —
the floating references resolve to `docuseal/docuseal:3.4.3`,
`chrislusf/seaweedfs:4.57`, and `boky/postfix:v5.2.1-debian`, each
digest-matched against the running image, and the workspace base to
`codercom/enterprise-base:ubuntu`.

The operator's standing requirement (ADR 0005, restated 2026-12-08) rules
out the obvious fix: no pin that demands a manual bump-and-test ritual. A
pin that costs an operator afternoon every quarter decays into drift by
sheer inertia — and a drifted pin is worse than an honest float. The answer
is to automate the bump-and-test itself: pin what runs, observe the
registry, adopt only what has proven stable.

## Decision

Every wizard-managed compose image is digest-pinned at render time. The
pin file `state/image-pins.json` records content, not hope: **first
observation pins the RUNNING digest** — the bytes that passed today's
tests, not whatever the tag happens to serve.

- **Observation** runs on `upgrade --check` (report) and daily via
  `upgrade --refresh-pins` — a systemd timer pair on the same lane as the
  coder identity timer. The pass compares the registry digest of the
  pinned tag against the pin; drift is recorded, never applied inline.
- **Quiet-period adoption.** The old digest holds until the new one has
  been seen UNCHANGED for the quiet period (default 3 days). The window
  exists to ride out the yank-a-malicious-push period — a bad push is
  normally withdrawn or superseded within days. After the quiet period the
  adoption goes through the existing snapshot + health-gated upgrade apply
  — the same transaction a manual bump runs, `pg_dumpall` and all — and
  the box mails one receipt line through the ADR 0033 alert lane.
- **Same-tag digest movement is a supply-chain adoption; TAG movement
  stays explicit.** `upgrade --litellm` / `upgrade --casdoor` remain the
  gated tag lanes of 0005, untouched.
- **Brake:** `IMAGE_PIN_AUTO_ADOPT=false` keeps observing and reporting
  forever but never adopts.
- **Terraform is different:** the template's workspace-base pin is static
  and `--check` reports it only — template versions are content-derived
  (ADR 0019), so an adoption there is a template re-push, not an in-place
  pin write.

## Consequences

- One-time task restart per pack when the digests first land: the ref
  string changes, the bytes do not; the restart is the entire cost.
- Adoption rides the upgrade apply, so acme storage and the pin roster are
  covered by the same state snapshot as everything else the apply touches.
- A registry outage degrades to keep-current-pin: observation failure is
  never apply failure.
- The quiet period buys a yank window, not an audit: a compromise that
  stands for three quiet days adopts exactly like a good fix does. The
  mitigation is the receipt (what was adopted is always readable, and
  re-pinning the old digest is one command) — stated cost, not defect.
- One more resident lane on the box: the observe timer pair.

## Implementation

- Lanes: the compose renders resolve through `state/image-pins.json`;
  `upgrade --refresh-pins [--age-days N]` is the observe+adopt command,
  `upgrade --check` grows the observation report, and the timer pair
  `dokploy-wizard-pins.{service,timer}` (OnBootSec=30min, OnUnitActiveSec=24h)
  runs the daily pass on the identity-timer pattern. The auto-catalog covers
  the compose images that floated; gitea/filex/onlyoffice ship source-pinned
  digests and a guard test keeps them out of the auto lane.
- (landed: fd15829)
