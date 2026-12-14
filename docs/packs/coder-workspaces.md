# Coder workspaces — the pack in depth

Coder gets one seeded Ubuntu + VS Code template — Hermes Desktop — and a
first default workspace. The default workspace keeps a stable name
(`<root-token>-workspace`, derived from the Coder hostname): an earlier
date-stamped name made every post-midnight rerun mint a second full Hermes
stack. On the first pass after the fix, an existing legacy date-stamped
workspace on the default template is adopted by rename, and leftover
wizard-created dated duplicates are pruned — dated names on templates the
wizard did not seed are left alone.

On first successful bootstrap the wizard provisions the initial Coder admin,
pushes the seeded template, and creates a default workspace for the operator.

| Template | What it provides |
|---|---|
| `ubuntu-vscode-hermes-desktop` | Ubuntu + VS Code with `curl`, `git`, `wget`, `btop`, `zellij`, OpenCode Web, the community Hermes WebUI, and the official Hermes Desktop webapp as its own tile |

This is the only template the wizard seeds. The five predecessors it grew out
of (`ubuntu-vscode`, `ubuntu-vscode-opencode-web`, `ubuntu-vscode-kdense-byok`,
`ubuntu-vscode-hermes`, `ubuntu-vscode-opencode-hermes-pi`) are retired on the
next pass, and any live workspace still riding one is re-based onto the
survivor first: the workspace id survives, so the home volume — everything
under `/home` — comes with it. Removed templates are retired automatically on
the next wizard rerun or modify; workspaces still on a retired template are
migrated in place before the delete.

Every wizard-managed template installs the OpenCode CLI and the Pi coding
agent (`@earendil-works/pi-coding-agent`) and pre-seeds OpenCode, Pi, and VS
Code Copilot BYOK with the full alias list resolved from the wizard-managed
LiteLLM gateway, so agents are pre-wired on first boot instead of waiting for
manual provider setup. The tool set: `curl`, `git`, `wget`, `btop`,
`opencode`, `pi`, `zellij`, `gh` (GitHub CLI), `tea` (Gitea CLI), `wrangler`
(Cloudflare CLI), and `fuse3` for the storage mounts below.

## Tiles are click-through, and no human secret lives in a workspace

ADR 0019, box-proven. The OpenCode web tile carries no serve password
(loopback bind + `share = "owner"` means the Coder session is the gate,
exactly what VS Code Web has always relied on), and the Hermes Desktop
webapp's basic-auth pair is a per-workspace machine secret — issuer-derived at
boot, stored 0600 on the home volume, never typed, never shared. The Desktop
tile opens with no sign-in of its own: the gateway binds `127.0.0.1`, declares
no public hostname (upstream ties a declared public URL to a second login
flow), and a loopback forwarder presents the tile port to Coder's proxy and
hands the browser the gateway's stored credential the way the Desktop app
itself would. The perimeter is: no published port, `127.0.0.1` bind,
`share = "owner"` on the Coder app — the page carries the credential to
exactly the browsers Coder has already authenticated (ADR 0029 retired the
Access front this once sat behind). The same pass gives `tea` and the git
credential store a per-(user, workspace) Gitea API token, so CLI work is born
signed in.

A brand-new browser on a brand-new workspace arrives switcher-ready: the
composer's agent switcher is a browser-local preference, and the wizard's tile
front seeds it at first load (the content-security policy forces the seed to
ride as a same-origin `/dw-seed.js`), so Plan and Build sit a click apart from
birth — no settings tour, and the flip is remembered by that browser alone.

Sudo is passwordless for everyone, stated as doctrine: the trust boundary is
the Coder session (→ Casdoor), and the workspace is the person's own
single-tenant machine. If you want typed elevation on your own box,
`WORKSPACE_SUDO_PASSWORD=1` flips sudoers and sets the account password at
boot — and that opt-in is the *only* way the stack password ever re-enters a
workspace bake (with the flag off, grep for it finds nothing anywhere).

## Declared collaborator passwords

Per-person login passwords are declarable with
`CODER_COLLABORATOR_PASSWORD_<LOGIN>` (the login uppercased, `-` spelled `_`,
the value used verbatim — no quoting rules). A declared person gets that exact
password on Coder, Gitea, FileX, and the LiteLLM gateway, seeded before their
first login and re-aligned on every wizard pass or timer run: the declaration
is the authority, so a person who changes their Coder password gets the
declared one back on the next five-minute pass. Undeclared people are
untouched — they keep the stack default until they change it themselves, and
the wizard never fights them. The align is a repair, not a brute-force reset:
each surface is probed first (Coder as-user login, Gitea basic auth, FileX
login), and only rows that actually refuse the declared secret are rewritten.
A declared login that matches no Coder user produces a warning note instead of
a silent miss, and the admin account ignores these keys (its password is
`DOKPLOY_ADMIN_PASSWORD`).

## LiteLLM child keys and the model-access policy

Each workspace mints its own LiteLLM child key at boot (named
`<login>-<workspace>` from the wizard's issuer key), so spend attributes per
person and machine. Operator model access on those minted keys is opt-in for
new users: `ALLOW_LITELLM_MODELS_FOR_NEW_USERS` grants every owner the
operator's models, `ALLOWED_LITELLM_ADDITIONAL_USERS` names specific Coder
logins, and the seeded admin is always exempt. A denied owner still gets a
personal key — scoped to one sentinel model the gateway does not deploy — so
boot stays healthy and inference fails honestly at the gateway instead of
falling back to the shared template key. Flipping the policy reruns
`shared_core` and `coder`: the reconcile sweep re-scopes existing minted keys
admin-side (no workspace reboot needed), and future boots mint under the fresh
policy. Details in [../litellm-gateway.md](../litellm-gateway.md).

## Storage surfaces: `~/private`, `~/shared`, `~/shared-<folder>`

When the FileX pack is enabled, every workspace gets its storage surfaces: a
personal folder at **`~/private`** — mounted automatically for everyone
including the admin, created on first use, and nobody else browses it — plus
the team folders you are member of: **`~/shared`** (FileX's team storage
`Shared` — the pack renames a pre-doctrine `Files` row in place, ADR 0018) and
one **`~/shared-<folder>`** per extra shared folder. Every one of them is an
rclone FUSE mount over FileX's own S3 door, behaving as a window onto the
storage, never a clone of it — file names are always visible, content is
fetched on first open, and a disk-backed hot cache on the home volume keeps
only recently touched files (defaults: 10 G cap, 48 h idle eviction, raisable
at runtime with `shared-cache [dir] 20G`). The mounts, their supervisor, and
the helpers bootstrap themselves in the background at workspace start: any
failure (account, network, FUSE) logs to `/tmp/filex-shared.log` and leaves
the mount points plain folders — a workspace never loses its boot over a
mount. A wizard `modify` that changes the template also brings the default
workspace onto the new active template version (`coder update`), so pushed
changes land in running workspaces on the same pass.

**Shared folders are opt-in, per person, per folder** (ADR 0018):
`FILEX_SHARED_FOLDERS=Shared:team,lab:scientists` maps each FileX team folder
to the FileX group that gates it (default `Shared:team`; an entry without a
colon takes its folder name as its group; the team storage keeps its
historical mount point `~/shared` — the mount maps the `Shared` and legacy
`Files` names alike — any extra folder `lab` gets `~/shared-lab`). The wizard
keeps every configured folder and group in existence, and seeds the deployer
admin as the group's **only initial member** — everyone else keeps `~/shared`
only after the operator puts them on the group, and the checkbox is Casdoor's:
a person whose org row carries the gate group joins the FileX group of the
same name on the identity pass (ADR 0018, measured 2026-12-10). A non-member
gets an honest plain folder and a lane note (`shared-lab: not a member of
'scientists'; skipped`); the FileX S3 door enforces the same boundary for APIs
and the web UI, where a non-member's key cannot even list the bucket. Personal
storage is not policy: the private mount needs no checkbox because the account
*is* the gate.

Attribution is per **(user, workspace)**: each workspace mints its own FileX
S3 key labeled `<login>-<workspace>`, owned by the workspace owner's own FileX
account (created lazily at first boot with the stack password — the same
credential they sign the rest of the stack in with, and a declared
collaborator password when one exists, ADR 0016). The rclone remote is
configured with `provider = Other` deliberately: rclone's AWS-provider path
computes a flexible checksum from a seekable body and never sends the PUT to
FileX's door (measured on the box), while the Other provider signs plain PUTs
the door accepts, catalogues under the key's owner, and snapshots on
overwrite. File rows therefore record the person, the label names the machine,
and `shared-versions [<dir>] <path>` lists or `--restore <id>` rolls back
history (on any mount, personal included — the version catalogue is FileX's
own, not a bucket feature). A manually created FileX account with the same
name keeps its own secret — the mount then skips instead of resetting a
human's password. Every workspace, the admin's included, rides the same rules.

No service account carries this lane. The automation credential is an
**admin-scoped API token on the deployer's own FileX account** (label
`workspace-provisioner`, persisted at `filex-provisioner.json` (0600) in the
state directory): FileX grants `/api/admin` delegation to signed-in sessions
or admin-scoped tokens only, so the scope — not a bot — is what the lane
requires, and the token is the only credential baked into the template —
workspace scripts immediately trade down to the owner's own credentials, which
never carry admin. (The `wizard-provisioner` service account that used to
carry this lane is dead: the pass that proves the replacement alive deletes
the bot. See [filex.md](filex.md).)

## Workspace-app hostnames

Browser-facing Coder apps route as `*.<root-domain>` by default
(`CODER_WILDCARD_SUBDOMAIN`), and the `*.coder.<root-domain>` native shape is
fully supported — both are plain grey A records, and the wildcard certificate
for the app lane is declared and minted by the box over DNS-01 (the
`Host(*.<root>)` rule, the `letsencrypt-dns` resolver, and the
`CF_DNS_API_TOKEN` Traefik-env lane are all in
[../ingress-and-cage.md](../ingress-and-cage.md), fixes 9 and 10). Hermes and
OpenCode Web are path-based Coder apps — the house style — so wildcard app
routing is optional for what ships.

## Operational notes measured on the box

The pinned-binary gotchas (mutating CLI verbs need `--yes`; the silent
terraform init stall on an HCL parse failure; the burned-version tombstone;
the stop-wedge ladder) live in the repo `AGENTS.md` and ADR 0019's addenda —
read them before driving a workspace by hand. The workspace home directory
lives on a per-workspace Docker volume; control-plane state lives in
shared-core Postgres.
