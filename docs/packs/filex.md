# FileX — the file pack, in depth

FileX is a single-binary web file manager (browse, upload, share) that stores
its files in the SeaweedFS bucket the wizard owns. Enable it with `filex` in
`PACKS`; it implies `seaweedfs`. Hostnames move with `FILEX_SUBDOMAIN` and
`ONLYOFFICE_SUBDOMAIN`. The wizard wires:

- service + data volume, exposed at `filex.<root-domain>`
- a `filex` bucket with prefix `files` seeded as the default storage on first
  boot, with native object versioning turned on so overwrites and deletes are
  recoverable
- admin login using the same Dokploy admin email + password as Dokploy and
  Coder
- a `FILEX_SECRET_KEY` derived per stack and kept out of the compose file
- each Coder user's own account (role `user`), created lazily at workspace
  first boot, plus per-(user, workspace) S3 keys and a `read,write` helper
  token — everything a person does through `~/shared` is theirs, not the
  lane's

The FileX environment is a first-boot seed: once the bucket, storage record,
and admin account exist in FileX's own database, operator edits inside FileX
win and the wizard does not overwrite them. (Box-measured companion note, from
the repo `AGENTS.md`: the env-managed OIDC provider discovers its issuer at
startup and a failed fetch degrades to password-only login *silently* — a CA
or issuer change needs a container restart, not just an env edit; the start
route is `/api/auth/oidc/start`.)

## The team storage is `Shared` (the product renamed it)

FileX folders *are* storages. The pack seeds and keeps the team storage under
the name **`Shared`**, and Coder workspaces mount it at `~/shared` — one
bucket, one identity map, no sync daemon. Boxes built before the doctrine
carry the old capitalization `Files`: the pass PATCH-renames the legacy row in
place (data and version history untouched, ADR 0018's addendum); a rename the
server refuses converges to a note telling you to rename it in the FileX UI.
The workspace mount maps the `Shared` and legacy `Files` names alike, so a
half-renamed box never loses its drive. Personal storage follows the same
naming doctrine: one `Private-<login>` storage per person with exactly one
owner grant — the uniform posture, chip on every row alike.

## The editing sidecar: ONLYOFFICE on its own hostname

The pack ships an ONLYOFFICE DocumentServer sidecar on its own hostname,
`office.<root-domain>`, served at the root. FileX refuses an editor frame on
its own origin (its config guard crash-looped the same-origin design the first
time — measured), and docservice does not mount its statics under a subpath
anyway, so the sidecar gets a clean origin instead of a pinned prefix. JWT is
enforced between the app and the sidecar on a deterministic per-stack secret,
recorded at `filex-office-jwt.json` (0600) in the state directory; the editing
round-trip lands as ordinary versions in the same versioned bucket. The pass
verifies the sidecar the way the box taught us: container-up first (the image
is gigabyte class, the wait belongs to the pull), then `/healthcheck` behind
the edge, then the JWT record — and it records nothing until the gate passes.
The sidecar has no login page of its own: it opens only from an authenticated
FileX editor session, and the frame carries the JWT.

## The automation lane rides an admin-scoped token

No service account lives inside FileX. The automation lane is an admin-scoped
API token on the deployer's own admin account (label `workspace-provisioner`,
persisted at `filex-provisioner.json` (0600) in the state directory): FileX
grants `/api/admin` delegation to signed-in sessions or admin-scoped tokens
only, so the scope — not a bot — is what the lane requires. Coder workspaces
ride this token to materialize owner accounts and mint their keys; if the
state document is lost, the next pass label-matches the server-side token row,
deletes it, and mints a replacement (tokens show exactly once at creation).
The `wizard-provisioner` bot that used to carry this lane is deleted in the
same pass that proves the replacement alive — the account list shows humans
only. Everything below the lane (owner accounts, their tokens) is a plain
user.

## The S3 door, and what it does with attribution

The service attaches to the shared-core overlay network, so workspaces reach
it (and its S3 door at `{url}/s3`, bucket = the storage name `Shared`) by
service DNS without leaving the host. The S3 door feeds FileX's own catalogue:
an external write appears in the file index immediately, owned by the account
the writing S3 key belongs to, and — with version-on-overwrite on — an
overwrite snapshots the previous content into the version catalogue before
replacing it. So `~/shared` writes are attributed through the named
per-(user, workspace) keys: the file row names the person, the key label names
the workspace, and `shared-versions` (FileX's `/api/ai/versions` door — the S3
protocol's own `?versions` sub-resource is answered `501` on this door) lists
and restores history. FileX's audit table covers only its REST doors;
protocol-door writes carry no audit row, which is exactly why the per-(user,
workspace) keys exist.

The same bucket speaks S3 and WebDAV to official desktop and mobile clients
with the user's own key, and storage isolation holds from the outside too: a
signed-in roster user sees exactly two mounts in the storage list — the team
`Shared` bucket and their own `Private-<login>` — and no one else's private
folder appears anywhere in the page. A non-member's key cannot even list the
team bucket: the same group boundary as the workspace mount, enforced at the
door.

## SeaweedFS underneath

SeaweedFS provides the S3-compatible object storage, internal-only. The
wizard wires the service + data volume, a generated access key + secret key in
guided mode, and an internal-only S3 route on `<stack>-s3.internal` (a Traefik
Host rule on the box's own edge, reachable from cluster containers and from
the host through the loopback edge). The endpoint is deliberately not
published on a public hostname: this deployment has no S3 identity layer (the
gateway itself is anonymous-by-default), so an open `s3.<root-domain>` bucket
would be an abuse magnet for anyone who finds it. On boxes that ran the
earlier public route, the next modify pass rebinds the service onto the
internal hostname and the stale-record pruner takes out the old
`s3.<root-domain>` DNS record. Re-exposing S3 publicly is a future item that
needs an identity/auth story first.
