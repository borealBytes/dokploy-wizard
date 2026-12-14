# Gitea — the git pack, in depth

Gitea is self-hosted git hosting running the official **rootless** image,
digest-pinned so a rerun can never swap the binary under the ledger. Enable
it with `gitea` in `PACKS` (it implies `seaweedfs`; the legacy
`ENABLE_GITEA=true` flag is a deprecated one-release alias that stamps a
warning). The hostname moves with `GITEA_SUBDOMAIN`. The wizard wires:

- service + one data volume holding both roots (`/var/lib/gitea` and
  `/etc/gitea`), exposed at `gitea.<root-domain>` on the direct edge
- a per-pack database and role on the shared-core Postgres
  (`<stack>_gitea`, password ref `<stack>-gitea-postgres-password`)
- LFS objects and issue attachments redirected to a wizard-owned `gitea`
  bucket on the stack's SeaweedFS gateway, so the repo volume stays small and
  backup-friendly — the bucket is created (never versioned; Gitea tracks
  object identity itself) through the same loopback SigV4 lane the FileX pack
  rides
- install-lock config rendered entirely from environment for the base keys:
  registration is off, the built-in SSH server listens on `2222` inside the
  overlay network only (git-over-HTTPS rides the public route; publishing SSH
  to the host is an operator choice), and the wizard's `~/shared` mount and
  FileX stay independent services
- private by default, opt-in public: `DEFAULT_USER_VISIBILITY: private` means
  people see only their own visibility options, `DEFAULT_PRIVATE` starts every
  fresh repo private, and `DISABLE_ANONYMOUS_ACCESS` leaves logged-out web
  with nothing to browse — the explore page renders a closed listing and a
  private repo or profile answers a plain 404 (box-measured on the deployed
  Gitea 28.4). A repo or profile the owner makes public stays public — the
  point is that nothing leaks before the owner chooses, not that the box is
  hermetic. Accounts that predate the default — and the CLI-seeded deployer
  row, which the admin create leaves public regardless of the option
  (measured) — are flipped to private once by the gitea phase, and the flip
  (or a failed admin list read that skips it) is logged; manual accounts the
  wizard does not own are never touched
- a `GITEA_SECRET_KEY` derived per stack and kept out of the compose file

## The CLI is the authoritative lane

On Gitea 28.4 the compose `environment:` block is inert for OAuth sources —
the env-to-ini transform turns `GITEA__openid-connect__casdoor__KEY` into
literal `casdoor__KEY` keys inside an unknown ini section, and the login page
stayed bare — and the admin API's auth routes 404. The in-container admin CLI
(`docker exec <gitea> gitea admin auth list|add-oauth|update-oauth`) is
therefore the sole owner of the federated provider row (ADR 0020), the same
CLI the account seed rides. The two real `[service]` keys that hide the
password form and the passkey button do render as env under the front door;
the nine openid-connect keys stop rendering once the CLI lane stands, so the
provider row has exactly one writer. `tea` (v0.16.x in the workspace bake)
covers API-side reads for humans once a token exists.

## The provisioner rides the deployer's account

Gitea's login lane rides the deployer's own account: the login is derived from
the admin email (the same derivation the Coder first-user lane uses), the
account is admin, and its password is the stack admin password — pinned
through the in-container CLI on every pass (an install-locked Gitea exposes no
signup path). Its single API token is minted over the loopback edge with basic
auth and persisted at `gitea-provisioner.json` (0600) in the state directory;
every later pass verifies the token against `/api/v1/user` and only re-mints
when it no longer authenticates — the CLI create tolerating "already taken" is
what lets a lost state document converge. The token is what the identity lane
(workspace-boot account springing and deleted-user disable) drives the API
with. The previous generation's `dokploy-wizard` service account is deleted
once the replacement token proves alive; an account that still owns
repositories survives the pass with a visible warning rather than a surprise
purge. The account page shows the people and nobody else.

## Identity lanes: spring, claim, weld, disable

People sign in with their Coder login or their real Coder email — which IS
the account's email: the workspace boot lane creates the account as `<login>`
with the real email primary, verified on the spot (measured on the admin API),
so it works as a login identifier from the first second — and the stack admin
password (`DOKPLOY_ADMIN_PASSWORD`), the same credential the Dokploy, Coder,
DocuSeal, and FileX web logins use, so an operator holds exactly one password
per box. That password re-syncs through the admin API on every boot. The real
email is itself the wizard-ownership marker: an existing account under a
different email is manual, and the lane never resets a human's secret;
pre-fix accounts carrying the old `<login>@coder.wizard.local` primary are
migrated in place. The coder phase keeps a roster of wizard-sprung usernames
at `gitea-identities.json` (0600) — the durable ownership signal Coder's API
cannot give back for deleted users — so deleting a user disables exactly their
account and never a manual one.

Under the door, the person's first federated login lands **straight on the
dashboard** — no account-linking hoop. The identity timer pre-creates the
`external_login_user` row (the "weld"), keyed to Casdoor's `sub` in both
shapes the IdP can present (correction 20), and the door proof at the edge is
a zero-click bounce: `GET /user/login` answers `303 → /user/oauth2/casdoor`,
not a button page. Password basic auth — the API and git-over-HTTPS — is
independent of the form and keeps working. The Gitea
`LINK_EXISTING_USER_BY_EMAIL` keystone stays documented PENDING-BOX (no CLI
flag at 28.4, compose keys inert); until it flips, a legacy account's first
SSO sign-in follows Gitea's default link flow.

Access for the whole stack is a group map, and the teams page is the receipt:
the org carries one write-team for the `<org>/gitea` group's members, and the
OIDC source's `--group-team-map` — with the removal flag on — re-asserts it
every login, adding AND taking away.

## The demo seed and the per-workspace keys

The same boot lane seeds each person's account with one private
`wizard-demo` repository — adopt-or-create, so a repo that already stands
(even one its owner opened to the world) rides untouched; the seed push lands
only in an empty repo and rides the workspace's own SSH key. Deploy keys are
per (user, workspace), titled by the pair — push over SSH, nothing shared.
Commits authored in the workspace land with the person, over their workspace
key.

The service attaches to the shared-core overlay, so Coder workspaces can clone
over `http://<stack>-gitea:3000` without leaving the host.
