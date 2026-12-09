# 0012. FileX on owned SeaweedFS replaces the Nextcloud+OnlyOffice pack

- **Status:** Accepted
- **Decided:** 2026-11-18/19 (retro-captured 2026-12-09)
- **Implementing commits:** `96920c3`, `1ee15ce`, `446b522`, `ca1abb3`, `561a7d1`

## Context

Nextcloud is a second universe to operate on a one-box stack. The owner chose
"own your storage" (Dec 8 review echoes it): storage should be an S3 bucket
the stack owns, and documents should edit through the thin client that can.

## Decision

SeaweedFS (S3) ships as owned storage — de-exposed, reachable only inside the
stack. FileX is the file UI on those buckets, its provisioner token owned by
the state ledger; `~/shared` in every workspace is the bucket mounted at boot
(`2fd6715`). Nextcloud + its bundled OnlyOffice were retired outright
(BREAKING). Office editing returns as a **sidecar**: ONLYOFFICE served on its
own hostname, reached through the FileX lane — a document opens through
FileX's versioned storage, never through a second DAV stack. FileX service
account retired; humans log in (0009).

## Consequences

- Versioned storage is the single file truth: the Sites/static-publish flow
  (0023) uses the same buckets, and `~/shared`'s group-gating (0018) is a
  FileX-groups feature, not a new service.
- The editor's frame routes needed a two-layer fix (launcher routed on the
  office hostname; routers bound explicitly) — measured facts pinned in
  code comments, per project doctrine.
- Login throttles are per-account (FileX: locked at 5 failed strikes) —
  align oracles must not burn strikes needlessly (0016 design rule).
