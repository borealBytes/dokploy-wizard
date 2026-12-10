# 0018. `~/private` for everyone; `~/shared` group-gated, opt-in, default OFF

- **Status:** **Accepted** (ladder rung B, `feature/casdoor-idp`)
- **Decided:** 2026-12-08 (owner: rejected `~/home` — path doubling)
- **Implementing commit:** ladder **B** on `feature/casdoor-idp`
- **Extends:** 0012

## Context

`~/shared` today mounts the whole bucket for everyone (single-folder flatness,
no opt-in), and the seeded admin has no personal mount. Storage doctrine from
the Casdoor review: every access surface is a checkbox someone manages
explicitly (the S-5 signup lesson generalized).

## Decision

- `~/private` — per-person rclone scope, **automatic for everyone including
  the admin**, created on first use; nobody browses another person's private
  scope (FileX per-user scoping is the boundary, already how accounts work).
- `~/shared[-<name>]` — group-gated mounts, config `FILEX_SHARED_FOLDERS`;
  **opt-in, default OFF**, the admin is the sole initial member of every
  group, and membership is the checkbox (Casdoor-managed from commit E).
- Group existence is FileX-native today (measured: `/api/admin/groups`
  exists), so commit B ships independent of Casdoor.

## Consequences

- A fresh box shows no shared mounts at all until the operator checks the
  box — "we share on purpose" is the posture.
- Group→folder convergence rides the identity lanes (0008 doctrine).

## Addendum (2026-12-10) — the FileX admin surface is measured; `Shared` +
## `Private-<login>` become the naming doctrine

The rung-B lane was written against guessed routes. The reference box closed
checklist items 12–13's API side by measurement against the pinned build:

- **Folders are storages.** `/api/admin/folders` is a 404; the surface is
  `GET/POST /api/admin/storages` (bare JSON array). A folder rename is
  `PATCH /api/admin/storages/{id} {"name":…}` — in place, bytes and version
  history untouched (measured: the pre-rename default storage flipped
  `Files`→`Shared` with its two files and their history intact). `PUT` is
  405. The pack therefore renames the legacy row instead of forking a second
  one, and fresh deploys seed correctly via compose
  `FILEX_DEFAULT_STORAGE_NAME: "Shared"`.
- **RBAC gates grants.** `PATCH {rbac_enabled: true}` per storage; the grant
  endpoint answers 409 until it is on. Grants live on
  `POST /api/files/permissions` with a storage-URI path and a level enum:
  `{"path": "Shared://", "group_id": N, "level": "editor"}` (levels
  viewer|editor|owner — the enum came from the frontend i18n keys; the route
  family came from the Go binary's embedded strings, since there is no
  OpenAPI endpoint). The read side is `GET /api/admin/grants`.
  `/api/admin/groups` wraps rows that expose only `member_count`;
  membership is `POST /api/admin/groups/{id}/members {"user_ids":[…]}`,
  idempotent at this pin.
- **Naming doctrine (owner decision):** the team folder is `Shared`
  (default spec `Shared:team`, admin seeded as the group's first member and
  granted `editor` at the root). Every roster person gets a
  **`Private-<login>`** storage — same bucket `filex`, prefix
  `private/<login>` — RBAC on, `owner` granted to that person alone. Same
  bucket means bucket-level versioning and `FILEX_VERSIONS_ON_OVERWRITE`
  apply to private exactly as they do to shared: history parity by
  construction, not by duplicated config.
- **Placement:** the private lane runs in the coder phase's FileX identity
  sync (pre-stand, ledger, align — the same pass that already knows the
  roster), every 5 minutes through the identity timer. It is inert without
  the S3 backend triple, which the CLI now resolves exactly as the filex
  pack does. The workspace boot lane mounts what the lane provisions:
  `~/private` tries `Private-<login>` first, `~/shared` maps `Shared` (and
  the legacy `Files` name).

Consequence: the operator never touches the FileX UI to wire storage; group
membership (and future Casdoor→FileX group sync) is the only checkbox.

The same day's box pass also cost a mount wedge worth recording: restarting
the FileX service (a compose-level change) made the S3 door answer
`InvalidAccessKeyId` for a few minutes while its key cache rebuilt, and the
running rclone mounts died on the 403 storm. A dead FUSE endpoint still
passes `mountpoint -q`, so the supervisor judged the mount healthy forever
and every remount attempt died on fusermount3 "Permission denied". The
supervisor now health-checks each mountpoint with a bounded `stat`, lazily
detaches a dead one, and remounts it on the next 15s cycle; the rclone
launches also carry `--timeout 30s` so upstream hangs surface as errors
instead of infinite FUSE stalls. Versioning posture measured alongside:
the bucket's versioning is on (`versioning_enabled: true` in the pack's own
state), so mount-path overwrites keep their prior bytes as bucket versions;
FileX's version *catalog* (what the UI history and `shared-versions` show)
is populated by FileX's own upload path (`FILEX_VERSIONS_ON_OVERWRITE=1`,
where `=0` is documented in the binary as "an overwrite destroys the prior
bytes with no snapshot"). Both `Shared` and `Private-<login>` sit on the
same versioned bucket, so both postures are identical by construction.

## Addendum (2026-12-10, second box pass): creds trap, revoke shapes, chip meaning

Three facts measured on the reference box while healing a wedged private
storage, now encoded in both folder lanes:

- **Door keys are not backend keys.** A storage row's `config.access_key` /
  `secret_key` must be the SeaweedFS-generated pair from the state file,
  never a FileX-minted door key (`FLXM…`). The wrong pair reads back as
  `last_sync_state: "failed"` and the door answers LIST with a misleading
  `InvalidAccessKeyId` (the *door* key is valid; the row's *backend* creds
  are not). The cure is measured: `PATCH /api/admin/storages/{id}` with the
  FULL `config` object (PATCH accepts it), then
  `POST /api/admin/storages/{id}/sync` (202, background). Both lanes now do
  exactly this whenever a row of theirs reports `failed` — the failure mode
  that silently starves the FUSE mounts and the UI upload path.
- **Creates carry `mount_path: "/"`.** A storage POSTed without it lands
  mounted at `""`, which is a different surface than the UI-created rows.
- **Grant revoke is kind-scoped.** `DELETE /api/files/permissions/{id}`
  carries USER-kind grants, `DELETE /api/files/permissions/groups/{id}`
  carries GROUP-kind ones; the ids live in separate per-kind tables (the
  admin grants list exposes `id` + `kind` side by side), and the wrong
  shape answers 404 `{"error":"grant not found"}`.

**The sidebar "Shared" chip is access-derived, not an i18n of the name.**
The frontend builds it from `GET /api/files/manager/shared-with-me`, whose
`storages` array lists every storage that carries a grant row *visible to
the caller — self-grants included*. It has nothing to do with
`rbac_enabled` (measured: chip gone the moment the last grant row is
revoked, flag untouched). A FileX **admin** bypasses the grant table
entirely — with zero grants the admin listed, door-wrote, and FUSE-wrote
the private prefix — so the private lane now keeps an admin person's row
**grant-free** (chip-free) and seeds the owner grant only for non-admin
people, pruning any foreign grant off the row. For non-admin people the
chip on their own `Private-<login>` row is a FileX UI artifact of the
self-grant their mount needs; the privacy story remains the grant table
alone.

## Addendum (2026-12-10, third pass): uniform owner grants — chip on every private row

The chip-free admin posture from the second-pass addendum is **superseded by
owner decision** the same day, after a zero-grant probe with a throwaway
non-admin account (created, exercised, deleted; `DELETE
/api/admin/users/{id}` confirmed): a non-admin with no grant row on an
rbac-on storage reaches **nothing** (empty shared-with-me, no storage in
the sidebar), and turning RBAC off instead opens every private row to every
user — a worse leak. The owner grant is therefore the only safe door for a
person's own private row, and the chip it triggers is inseparable from
having access on this FileX build. Rather than let the deployer admin's row
look different from every collaborator's, the lane now converges EVERY
person — admin included — onto the identical posture: exactly one owner
grant at the private root, foreign grants pruned. Consequence accepted:
every `Private-<login>` row carries the sidebar "Shared" chip, uniformly;
read it as FileX's (poor) label for "this row carries access rules — and
only one person is on them." The grant table remains the privacy contract.

Wiring lesson from the same pass: the standalone `sync_stack_identities`
twin (what the host identity timer and `dokploy-wizard-remote
sync-identities` run) was NOT passing the SeaweedFS backend triple into
the FileX identity lane, so on timer passes the private lane ran **inert**
— and because an inert lane and a converged lane both answer with zero
notes, the gap was invisible until the uniform-posture flip turned
"no notes" into "must show a grant note." Identity lanes must fail or
speak: the handler now resolves the triple from state exactly as the
coder-phase builder does, and both pass-through points are pinned by
tests.
