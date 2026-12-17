# The guided tour — Dokploy Wizard, surface by surface

The deep-dive companion to [the README](../README.md): what a deployed box
looks like, app by app, in the shape it ships today. Every image was captured
from a live box by the screenshot studio in
[`screenshots/`](../screenshots/README.md) and redacted deterministically
(every rendered pixel of the real root domain, the deployer login, and the
deployer email gets a character-precise blur; captions spell it
`«your-domain»`). `make all` on any proven box reproduces the gallery — no
mocks, no staging screenshots. For the operator path: [deployment](deployment.md).
For why each decision was made: the [ADRs](decisions/README.md). For how the
stack got here: [history](HISTORY.md).

## The host layers

Four things run under the apps, converging on every real pass (mechanics and
brakes: [deployment.md](deployment.md) · [ingress and cage](ingress-and-cage.md)):

- **The edge.** Every wizard hostname is an unproxied grey A record on the
  box's IPv4; Traefik mints its own Let's Encrypt certificates (HTTP-01 per
  hostname, a DNS-01 wildcard for workspace-app hosts). Cloudflare's whole
  job is DNS (ADR 0029).
- **The cage.** UFW + DOCKER-USER + fail2ban (sshd and panel jails) is the
  perimeter for a box whose :80/:443 face the world: :22 rate
  governed, the panel's raw :3000 never answering off-box.
  `HOST_CAGE_DISABLE=true` is the debug hatch.
- **The SSH lane.** The box generates its own ed25519 deploy keypair,
  loopback-tests it, and flips root to key-only — with a WAN re-verify and a
  rollback if the door would close. The private key lands beside your env
  file (ADR 0030). `SSH_KEY_DISABLE=true` retires the lane.
- **The swap.** `/swapfile` converges to 50% of RAM (16 GB cap, grow-only)
  as OOM insurance (ADR 0028). `HOST_SWAP_PERCENT=0` disables.

## The control plane

Login at `https://dokploy.<root-domain>/` (the form is served at the root path).

![Dokploy login](../screenshots/dokploy/dokploy-login.png)

After login, on the dashboard: every wizard service is a Dokploy project —
inspect and restart it by hand whenever you like.

![Dokploy projects](../screenshots/dokploy/dokploy-projects.png)

Dokploy keeps its own local login by doctrine: the control-plane API path
must work while the door is down — the anchor is not the door (ADR 0020).

## One password prompt for the whole box

With `CASDOOR_FRONT_DOOR=1` every surface except Dokploy bounces
unauthenticated visitors to `auth.<root-domain>` — one username (plain: the
page already knows the org and Casdoor prefixes it for you), one password,
and the whole stack opens.

![Door login](../screenshots/door/door-login.png)

After sign-in, Casdoor's portal: deep-link tiles per surface, minted from the
application rows the wizard seeds — one launcher, nothing behind it but the
org.

![Door portal](../screenshots/door/door-portal.png)

Three purpose groups, and the member list IS the access list: add yourself to
enable a surface, remove yourself to disable it — one org chart, no per-app
checkboxes.

![Door groups](../screenshots/door/door-groups.png)

One human, all memberships visible in one column — the same three strings an
OIDC callback carries as the `groups` claim.

![Door user groups](../screenshots/door/door-user-groups.png)

## Coder — one template, one workspace per person

Login at `https://coder.<root-domain>/login` — the same email and password as
every other surface.

![Coder login](../screenshots/coder/coder-login.png)

The wizard seeds one template and one default workspace; the dev box boots in
seconds.

![Coder dashboard](../screenshots/coder/coder-dashboard.png)

App tiles ride the workspace, per-person and pre-authenticated: OpenCode,
Hermes, Gitea, FileX, DocuSeal — each at
`<app>--<workspace>--<user>.coder.<root-domain>`, one DNS-01 wildcard cert
covering them all (ADR 0029 addendum). The template is plain Terraform; the
wizard bakes the box topology into it at plan time.

![Coder app tiles](../screenshots/coder/coder-tiles.png)

![Coder template Terraform](../screenshots/coder/coder-template-terraform.png)

Users page: the primary deployer account plus a joined second person — each
gets their own identity lane. Workspace settings are the day-2 knobs: update
policy first; schedule and TTL controls sit alongside.

![Coder users](../screenshots/coder/coder-users.png)

![Coder schedule settings](../screenshots/coder/coder-schedule.png)

Inside a workspace: Ubuntu, VS Code (code-server), a baked toolchain
(ADR 0019), the agent desk — OpenCode's Web UI and Hermes Desktop — every
model behind the person's own LiteLLM key, `~/private` and the group-gated
`~/shared` mounted over the S3 door.

![OpenCode Web in the workspace](../screenshots/coder/coder-workspace-opencode.png)

![Hermes Desktop in the workspace](../screenshots/coder/coder-workspace-hermes.png)

## A second person joins — one row, everything else converges

Under the door a person IS a Casdoor org row: the deployer adds one line on
the door's users page — login, email, password. The seed pins the row's `id`
to `<org>/<login>` so every consumer's identity key resolves from the first
token (ADR 0020 correction 20).

![Walkthrough Casdoor user](../screenshots/walkthrough/walkthrough-casdoor-user.png)

Everything downstream is the timer's job: the on-host identity pass, on a
five-minute cadence, springs the Gitea account (welded to the OIDC identity —
the person never meets a link screen), the FileX account and private storage,
and the LiteLLM user. Minutes after the row was typed, the door offers one
sign-in option and the person is inside.

![Walkthrough login](../screenshots/walkthrough/walkthrough-login.png)

One workspace per person, from the one seeded template; the workspace lane is
the human's own click.

![Walkthrough workspace](../screenshots/walkthrough/walkthrough-workspace.png)

The Gitea landing proves the weld: first federated login goes straight to the
dashboard — the external-identity row exists before the click, not after a
linking hoop. And the sprung account is fully the person's: real email as the
verified primary, own login name. The workspace boot only claims and adopts —
it never resets a personal password.

![Walkthrough Gitea dashboard](../screenshots/walkthrough/walkthrough-gitea-dashboard.png)

![Walkthrough Gitea profile](../screenshots/walkthrough/walkthrough-gitea-profile.png)

## Gitea — git welded to the same door

Login at `https://gitea.<root-domain>/user/login`; the account page is
`/user/settings`. A workspace owner wakes up to a Gitea account already
theirs: login name, real email primary and verified. Emails are managed
identities — the boot lane converges legacy rows into them.

![Gitea profile](../screenshots/gitea/gitea-profile.png)

![Gitea identities](../screenshots/gitea/gitea-identities.png)

One deploy key pair per (user, workspace), titled by the pair — push over
SSH, nothing shared. Commits authored in the workspace land with the person,
over their workspace key.

![Gitea keys](../screenshots/gitea/gitea-keys.png)

![Gitea repo commits](../screenshots/gitea/gitea-repo-commits.png)

Every account on the box, listed: the people and nobody else — the wizard
provisions under the deployer's own login, so there is no service account to
audit. Access is a group map, and the teams page is the receipt: the org
carries one write-team for the `gitea` group's members, and the OIDC source's
GroupTeamMap — with the removal flag on — re-asserts it every login, adding
AND taking away.

![Gitea provisioner](../screenshots/gitea/gitea-provisioner.png)

![Gitea access team](../screenshots/gitea/gitea-access-team.png)

Team Git, self-hosted — the pack provisions itself, the wizard keeps its
admin hat in a state file, and repos are private by default: a logged-out
visitor meets a 404 on the wizard-seeded repo, with no listing and no page.

![Gitea home](../screenshots/gitea/gitea-home.png)

![Gitea logged out](../screenshots/gitea/gitea-logged-out.png)

## FileX — `~/shared`, versions, and office editing

Workspace A writes into `~/shared` — an ordinary file write over the FUSE
mount. Workspace B sees the same bytes seconds later: one bucket, one
identity map, no sync daemon.

![Shared write](../screenshots/shared/shared-write.png)

![Shared seen from B](../screenshots/shared/shared-seen-b.png)

FileX login at `https://filex.<root-domain>/admin/login` — under the front
door there is no local form: the page bounces straight to the one password
prompt (`?local=1` keeps the break-glass form).

![FileX login](../screenshots/filex/filex-login.png)

`~/shared` is FileX: versioned objects on SeaweedFS S3, mounted over rclone
FUSE. Open a document: FileX previews it inline, and Edit mounts the
ONLYOFFICE canvas in a frame on its own hostname — one sidecar per box, JWT
on every hop, no login of its own.

![FileX files](../screenshots/filex/filex-files.png)

![FileX office edit](../screenshots/filex/filex-office-edit.png)

Every write becomes a FileX version with its own Restore — mounts, snapshots,
and editor saves all land in the same pane, as the same person. Two people
edit the same file; FileX keeps every version and every author.

![FileX office versions](../screenshots/filex/filex-office-versions.png)

![FileX versions](../screenshots/filex/filex-versions.png)

The same bucket speaks S3 and WebDAV — official desktop and mobile clients
connect with the user's own key. S3 keys are per (user, workspace): the label
names both, and the mount dies with the workspace, not the person.

![FileX connect](../screenshots/filex/filex-connect.png)

![FileX S3 keys](../screenshots/filex/filex-s3keys.png)

The people page carries humans only — the provisioner lane rides an
admin-scope token on the admin itself, so no service account exists. Storage
is isolated from the other side of the glass: signed in as a roster user (not
the admin), the storage list carries exactly two mounts — the team `Shared`
bucket and the user's own `Private-*` — and no one else's private folder
appears anywhere.

![FileX people](../screenshots/filex/filex-people.png)

![FileX user isolation](../screenshots/filex/nina-view.png)

## LiteLLM — one gateway, spend by name

Login at `https://litellm.<root-domain>/ui/login`. Model autosync registers
provider models as `sync/*` deployments — including a tailnet vLLM box named
for the host that serves it.

![LiteLLM login](../screenshots/litellm/litellm-login.png)

![LiteLLM models](../screenshots/litellm/litellm-models.png)

Every app gets its own virtual key — `coder-hermes`, `dokploy-ai` — plus one
minted per (user, workspace), spend tracked per key. A key carries its model
allow-list; the team plan grants it, the box enforces it. Request logs key
every completion to the app and person that issued it.

![LiteLLM keys](../screenshots/litellm/litellm-keys.png)

![LiteLLM key detail](../screenshots/litellm/litellm-key-detail.png)

![LiteLLM usage](../screenshots/litellm/litellm-usage.png)

![LiteLLM logs](../screenshots/litellm/litellm-logs.png)

New-user policy is a stack knob: models off by default, grants explicit, the
admin exempt. Every joined human is an `internal_user` here and everywhere;
the deployer is the only `proxy_admin`.

![LiteLLM users](../screenshots/litellm/litellm-users.png)

![LiteLLM internal user](../screenshots/litellm/litellm-internal-user.png)

The claim-named team, pre-created by the wizard: a row whose id IS the group
claim string (`<org>/litellm`), so the `groups` claim joins to it on every
authenticated pass and the group's member list stays the single access truth.

![LiteLLM group team](../screenshots/litellm/litellm-group-team.png)

Mechanics, cost data, and every knob: [the gateway deep dive](litellm-gateway.md).

## Moodle — the course site behind the one door

`https://moodle.<root-domain>/login/index.php` — the login button 302s into
Casdoor. Issuer provisioning has no admin CLI and no webservice, so the rows
ARE the API: the pack writes the issuer, endpoint, and claim-map rows on the
shared Postgres. What stays Moodle's own is its internal auth — courses,
roles, its admin: federated login, application-internal identity.

![Moodle login](../screenshots/moodle/moodle-login.png)

## Matrix — the homeserver behind the one door

`https://matrix.<root-domain>` has no local login page (`/login` is a 404):
the welcome page defers to the spec SSO redirect, which 302s into Casdoor
with the wizard client and PKCE. MXIDs are the door's login names
(`claims.user_id = preferred_username`). Protocol federation
(server-to-server) is Synapse's default and untouched — the door note is
about the login lane only.

![Matrix login](../screenshots/matrix/matrix-login.png)

## Headscale — the tailnet control plane behind the one door

No web UI: the CLI speaks the unix socket and an API key; node registration
is a per-registration 302 into the door with PKCE, and nodes are claim-mapped
by `preferred_username`. The edge must be DNS-only — the Cloudflare proxy hop
drops the TS2021 upgrade POST. The OIDC client itself is wizard-managed end
to end, secret included.

![Headscale OIDC registration](../screenshots/headscale/headscale-oidc.png)

## DocuSeal — forms and signatures (the measured gap)

Login at `https://docuseal.<root-domain>/sign_in` — the one surface that
keeps a local password form: the free self-hosted image ships no
omniauth/saml gem (SAML lives in the private Pro image), so the stack
password is the credential here (ADR 0020 roster addendum). The wizard
bootstraps the deployer account; the pack carries forms, submissions, and the
audit trail.

![DocuSeal login](../screenshots/docuseal/docuseal-login.png)

![DocuSeal forms](../screenshots/docuseal/docuseal-forms.png)

## The tailnet

The box may live on more than one WireGuard network at once (ADR 0036).
`ENABLE_TAILSCALE=true` is the single-net shape: the box joins your tailnet
for private host access, and private model servers become reachable. The
`TAILNETS=` list is the multi-net shape: additional joins and the box's own
hosted headscale tailnet each run a namespace-local node, and every network
carries its own control-plane toggle (SSH, panel, report) — at least one on.
A tailnet
vLLM/Ollama endpoint is a first-class sync source: models register under the
serving host's name.

![Tailscale status](../screenshots/tailnet/tailscale-status.png)

![Local model sync](../screenshots/tailnet/local-model-sync.png)

## Day 2, from the terminal

`modify` re-runs the whole convergence loop — an unchanged box answers in
seconds, `mode: noop`. `upgrade --check` is read-only: it tells you when the
pinned image drifted and what the bump would touch. Uninstall is
ledger-scoped: it removes what it owns, and a confirm file stands between
you and a typo. The official dokploy CLI reads back the exact roster the
wizard owns — every service an ordinary compose project on the box's own
engine (ADR 0026).

![Modify noop](../screenshots/day2/cli-modify-noop.png)

![Upgrade check](../screenshots/day2/cli-upgrade-check.png)

![Uninstall](../screenshots/day2/cli-uninstall.png)

![dokploy CLI project all](../screenshots/day2/cli-dokploy.png)

### The TUI: the whole lifecycle behind one form

For the everyday pass without an env file open in another window,
`dokploy-wizard tui` (ADR 0035; per-screen walkthrough in [tui.md](tui.md))
collects the same answers with a
where-to-get-it hint under every field, mints the Cloudflare zone token
through the device flow in-pane, and runs the chosen verb through the
remote helper's own code path — with the live log streaming into the
screen and the typed uninstall confirmation kept exactly as strict as the
flag's.

![TUI review](../screenshots/tui/tui-review.png)

## The unified door — mechanics

`CASDOOR_FRONT_DOOR=1` (default **OFF**) turns Casdoor from a shared login
everyone federates against into the box's single login experience
(ADR 0020's front-door addendum). Flag off, every surface keeps its password
form and its SSO button side by side. Flag on, every surface except Dokploy
bounces unauthenticated visitors to `auth.<root-domain>`, and one sign-in
opens the whole box. The flag is part of the desired state, so flipping it is
drift by construction: the classifier folds `shared_core` plus every
applicable federated pack into one plan.

### One tenant, one org, no open door

- One stack is one tenant is one Casdoor organization, named for the stack
  and displayed as the root domain. `built-in` is only the sign-in home — the
  form door the seed lane itself rides — never where people live.
- Consumers get per-surface application rows: `app-coder`, `app-filex`,
  `app-gitea`, `app-matrix`, `app-headscale`, `app-moodle`, plus
  `app-litellm` only when `LITELLM_SSO_ENABLED=1`. A row's `organization`
  field is its login scope (the server normalizes every app owner to `admin`
  — measured at the pin), and the rows exist before their packs deploy:
  Dokploy → Casdoor → everything else, so fresh installs are born federated.
- No self-signup, ever: the rows carry `enableSignUp: false` +
  `disableSelfSignup: true`, Gitea ships registration off, and Coder's JIT
  can only mint a person the door already vouches for. Every person arrives
  through a wizard lane.
- Groups are the access list. People live in the org, and three purpose
  groups — `team`, `gitea`, `litellm` — gate the shared surfaces (rung K,
  below; ADR 0020 correction 15). FileX's team storage carries an `editor`
  grant for the `team` group (the default spec `Shared:team`), and a person
  whose org row carries the gate group joins the same-named FileX group on
  the identity pass. Membership is the only checkbox.

```mermaid
graph TB
    B["person's browser"] --> CF["Cloudflare DNS — grey A, unproxied"]
    N["tailnet node login — one daemon per network (ADR 0036)"] -->|grey-cloud direct| EDGE["Traefik edge — HTTPS-only"]
    CF --> EDGE
    EDGE --> DP["Dokploy — local auth, the anchor"]
    EDGE --> CD["Coder"]
    EDGE --> FX["FileX"]
    EDGE --> GT["Gitea"]
    EDGE --> LT["LiteLLM"]
    EDGE --> MTX["Matrix"]
    EDGE --> HS["Headscale"]
    EDGE --> MD["Moodle"]
    EDGE --> AU["Casdoor — auth.#lt;root-domain#gt;, the one door"]
    CD -.->|"OIDC · app-coder"| AU
    FX -.->|"OIDC · app-filex"| AU
    GT -.->|"OIDC · app-gitea"| AU
    LT -.->|"OIDC · app-litellm, optional"| AU
    MTX -.->|"OIDC · app-matrix"| AU
    HS -.->|"OIDC · app-headscale"| AU
    MD -.->|"OIDC · app-moodle"| AU
    AU --> PG[("shared-core Postgres")]
    CD --> PG
    GT --> PG
    LT --> PG
    DP -->|"API control plane"| CD
    FX -->|"S3 door"| SW[("SeaweedFS")]
    GT -->|"LFS"| SW
```

### The door, surface by surface

- **Coder.** The compose ships `CODER_DISABLE_PASSWORD_AUTH`, and the pack
  defers that key until two facts hold together: the wizard's own long-lived
  API-token document exists in the state dir (label `dokploy-wizard`, minted
  over the still-live password session and rotating over itself after that —
  automation never depends on the door being reachable) **and** the owner's
  row answers `login_type: oidc`. An account born with a password answers an
  OIDC callback with "Incorrect login type", and the disable flag 403s the
  password endpoint for everyone including the owner — so welding the form
  before the rows convert would trap the human outside the box they own.
  Every coder pass converts casdoor-roster rows still typed `password` to
  `oidc` on the shared database and re-applies the compose in the same pass:
  the flag ships with the conversion, and the identity timer re-runs the
  conversion every tick, so a reverted row never keeps the form alive for
  long (the pin has no single-shot conversion API — the wizard mirrors the
  handshake's own completion write; ADR 0020 correction 21).
  `CODER_OIDC_IGNORE_EMAIL_VERIFIED` rides as belt-and-braces. The image is
  pinned at `v2.40.1`, the compose carries the token ceiling explicitly at
  2160h, and 2.40's built-in default GitHub provider is floored via
  `CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE` — why, at ADR 0020
  corrections 4–6. `coder login` survives the door: it rides the browser
  flow, never the password endpoint.
- **FileX.** `FILEX_OIDC_AUTO_REDIRECT` makes the login page start the OIDC
  flow itself — a client-side bounce, no loop on refusals, skipped after
  sign-out. `?local=1` still reaches the password form and
  `FILEX_AUTH_DRIVERS` keeps `local` in the list: break-glass survives the
  door, and so does the workspace-boot sign-in that mints S3 keys. The
  env-managed provider discovers its issuer at startup, so a CA or issuer
  change needs a container restart, not just an env edit.
- **Gitea.** The two real `[service]` keys hide the password form and the
  passkey button, and Gitea's built-in single-provider auto-login 302s
  `/user/login` at the `casdoor` source — hardcoded behavior with no key of
  its own, and killing the passkey button is what unblocks it. The nine
  compose `openid-connect` keys are provably inert at 28.4, so the door
  renders only the CLI-owned provider row. Password basic auth (API,
  git-over-HTTPS) is independent of the form and keeps working (ADR 0020).
- **Matrix (Synapse).** The provider rides the compose as `SYNAPSE_*` env
  overrides of `homeserver.yaml` (the docs' own env-override lane — no
  rendered file to diff), the callback is Synapse's fixed
  `/_synapse/oidc/callback`, and the exchange endpoints pin to the same
  `/api`-prefixed spellings the LiteLLM block documents (the plausible
  `/login/oauth/*` answers are the Casdoor SPA shell at HTTP 200).
  `claims.user_id = preferred_username` is the one-ID keystone: a door login
  becomes the MXID itself (`@nina:matrix.<root-domain>`), and
  `bypass_confirmation` skips the link screen because there is nothing to
  link against. Under the front door `disable_password_login` welds the
  welcome-page password lane; the admin API lanes ride access tokens and are
  untouched.
- **Headscale.** First-class OIDC (`oidc.issuer` + the versioned
  `/oidc/2.4.0/callback`), claim-mapped by `preferred_username` read from the
  signed id_token, `except_attrs` so a first-time door identity can register
  a node instead of bouncing on an ACL that cannot exist yet. Under the front
  door `disable_regular_user_access` closes the pre-shared-key lane — the CLI
  rides the unix socket and the admin API key, which the door does not touch.
- **Moodle.** The odd one: there is no OIDC env block — issuer provisioning
  has no admin CLI and no webservice, so **the rows are the API**
  (`mdl_oauth2_issuer` + one `mdl_oauth2_endpoint` per `<type>_endpoint` +
  `mdl_oauth2_user_field_mapping`, measured against the pinned branch). The
  pack writes them on the shared Postgres over the same psql lane the Coder
  login-type conversion uses: `requireconfirmation=0` is the silent
  link/create rule, the claim map reads the `userinfo` response (never the
  id_token — MDL-75039 is open), and the callback is Moodle's fixed
  `/admin/oauth2callback.php`. Plugin enablement appends `oauth2` to
  `$CFG->auth` (guarded, idempotent), and under the front door the manual
  password form hides (`showloginform=0`, break-glass one `cfg.php` away).
- **DocuSeal.** The one **measured gap**: the free image ships no
  omniauth/saml gem (SAML arrives only in the private Pro image,
  license-checked; no OIDC lane), so DocuSeal keeps its local password login
  — the stack password is the credential (ADR 0020 roster addendum).
- **Casdoor itself.** Consumer app rows carry the real single-login pair
  (`enableSigninSession` + `enableAutoSignin`) and each row's `homepageUrl`
  points at its own surface, so the portal at `auth.<root-domain>` is a
  launcher of deep-link tiles that never asks twice: on the second surface
  the live session skips both the form and the "continue as" picker. The
  door's own form — password, plus an Email/TOTP second factor when
  `CASDOOR_REQUIRE_MFA=1`, social buttons where declared — is always open.
  It is the door.
- **LiteLLM.** The per-person model-access gate is the key lane, not the
  door: every joined human is an `internal_user` with an allow-listed child
  key of their own. UI SSO ships **with** the door
  (`LITELLM_SSO_ENABLED=1`): the app row, its fixed `/sso/callback` redirect,
  and the `GENERIC_*` compose keys render on the same pass. The adopted row
  carries `user_id` = the `preferred_username` claim and the `proxy_admin`
  role, and signing claims survive exactly the case-sensitive whitelist of
  correction 13. The wizard's master-key lane never logs in at all — the
  door cannot touch it.
- **Dokploy.** Local auth, unchanged, by doctrine: the door needs an anchor
  that is not the door (ADR 0020).

First login through the door, then the second surface that does not ask
again:

```mermaid
sequenceDiagram
    autonumber
    actor P as Person (browser)
    participant CD as Coder
    participant AU as Casdoor - the door
    participant FX as FileX
    P->>CD: visit the coder hostname, no session
    Note over CD: one way in — the password form is gone<br/>(the coder pass converts the rows and ships the<br/>flag in the same pass), GitHub default floored
    CD->>AU: redirect to the door, app-coder, PKCE code flow
    P->>AU: password (plus Email/TOTP factor when CASDOOR_REQUIRE_MFA)
    AU->>CD: auth code at /api/v2/users/oidc/callback
    Note over CD: first login JIT-creates the row, session set —<br/>only an org row could ever produce that code
    P->>FX: visit the filex hostname
    FX->>AU: FILEX_OIDC_AUTO_REDIRECT starts the flow, no form shown
    Note over AU: enableSigninSession + enableAutoSignin —<br/>live session, no form, no continue-as picker
    AU->>FX: auth code at /api/auth/oidc/callback
    Note over FX: adopted by the verified email — inside, nothing typed
```

### What converges when a person joins

Under the door, an org row is where a person starts: a declared
`CODER_COLLABORATOR_PASSWORD_*` line carries it into the organization inside
the timer cadence (passwords live in Casdoor from then on; reruns never reset
them), and the IdP's own admin page is where the directory lives — one admin
page was the criterion that chose Casdoor. From that one row, the on-host
systemd pair the coder phase installs (`dokploy-wizard-identity.timer`,
ledger row `coder_identity_timer`) runs `sync-identities` every 5 minutes and
converges everything downstream with no wizard pass at all:

- **Gitea** — the account pre-stands with the real email primary and
  verified, the claim roster (`gitea-identities.json`) records wizard
  ownership, and the login weld inserts the `external_login_user` row keyed
  to the Casdoor `sub` — the person's first federated login lands on the
  dashboard, no account-linking hoop (ADR 0020 correction 14; the timer
  re-welds within its cadence, admin included).
- **FileX** — the account pre-stands, a `Private-<login>` storage
  materializes with exactly one owner grant (ADR 0018's uniform posture),
  and gate-group membership mirrors from the org row's `groups` claim.
- **LiteLLM** — an `internal_user` row under the stack's new-user policy:
  models off by default, grants explicit, the admin exempt.
- **Coder** — the first login through the door JITs the row
  (`CODER_OIDC_ALLOW_SIGNUPS` defaults on); every other surface merely
  adopts a row that already exists.
- **Workspace** — the boot lane claims and adopts (never resetting a human's
  secret), mints the per-(user, workspace) S3 key and the LiteLLM child key,
  and mounts `~/private` plus the group-gated shared drives.

On a federated box the lanes read the roster from the org, not from Coder:
presence in the org *is* the deprovision signal — remove the person and the
next pass disables exactly the accounts the wizard sprung, never a manual
one. Any Casdoor failure falls back to the Coder roster with one honest
note; an identity convenience never takes the pass down.

```mermaid
graph LR
    L["laptop — connect client<br/>S3 or WebDAV, the user's own key"]
    D["second device —<br/>the same two drives"]
    W["Coder workspace — rclone FUSE<br/>~/private · ~/shared over the S3 door"]
    FX["FileX — storage rows and version catalogue"]
    PR["Private-#lt;login#gt; storage<br/>one owner grant: this person alone"]
    SH["Shared storage<br/>editor grant: the team group"]
    SW[("SeaweedFS bucket — versioning on")]
    L --> FX
    D --> FX
    W --> FX
    FX --> PR
    FX --> SH
    PR --> SW
    SH --> SW
```

### The groups ARE the access list

Rung K (ADR 0020 correction 15) makes the operator sentence literal: *a
group for each thing, named for the thing, whose member list IS the access
list.* Three purpose groups ride the front-door seed, and the Casdoor console
becomes the single access UI — add yourself to enable a thing, remove yourself
to disable it, and the org page reads as one clean org chart (internal handles
stable, human labels converge on drift):

| Claim string | Console label | What it unlocks | Enforcement at the pin |
|---|---|---|---|
| `<org>/team` | FileX Shared Folder | `~/shared` mount + every workspace's shared drive | FileX RBAC editor grant on the same-named storage group (ADR 0018's mirror lane, on the identity pass) |
| `<org>/gitea` | Gitea Access | write membership in `<org>-shared`'s `Members` team | the OIDC source's `--group-team-map` (nested exact-claim JSON) + `--group-team-map-removal` — Gitea re-asserts the map on every login, adding AND taking away |
| `<org>/litellm` | LiteLLM APIs | gateway team binding, and through it model access | `general_settings.litellm_jwtauth.team_ids_jwt_field: groups`; the wizard pre-creates the team whose `team_id` IS the claim string (LiteLLM never auto-creates one from a claim) |

The semantics that make this safe to leave alone:

- **Members are written at creation only** — the deployer and declared
  collaborators, once. A deliberate removal afterwards is permanent truth,
  surviving the 5-minute identity timer; only the display label converges.
- **The claim carries the column verbatim.** The id_token's `groups` array is
  the user row's own `groups` column, `"<org>/<name>"` strings, and both
  sync doors match per element exactly — no splitting, no fuzzy mapping.
- **A new joiner starts group-less.** The admin — or the person themselves,
  in the console — grants membership, and the lanes carry it within a pass or
  a login: FileX mount on the next identity pass, Gitea team on the next
  login, LiteLLM binding on the next session.
- **Coder is the documented tier exception**: group-to-role sync is Premium
  at the pin, so the account itself remains the unit of workspace access —
  stated, not silently skipped.

```mermaid
graph LR
    U["Casdoor org row<br/>groups: [org/team, org/gitea, org/litellm]"]
    U -->|"identity pass mirror"| C1["FileX storage group"]
    U -->|"login-time sync"| C2["Gitea org team"]
    U -->|"jwtauth claim read"| C3["LiteLLM team binding"]
    C1 --> A1["~/shared editor mount<br/>+ workspace drives"]
    C2 --> A2["#lt;org#gt;-shared / Members<br/>write"]
    C3 --> A3["model access through<br/>the claim-named team"]
```

### Gallery — every frame the studio ships

<!-- GALLERY-START -->

The complete capture set, by area (playbook-defined, deterministically
redacted — see [the studio README](../screenshots/README.md)). `make all` on
any proven box regenerates them end to end; `make door-verify` asserts the
front door before the camera ever fires. This block is generated by
`python3 screenshots/tour_gallery.py` — do not hand-edit it.

#### The front door (Casdoor)

![door-groups.png](../screenshots/door/door-groups.png)

![door-login.png](../screenshots/door/door-login.png)

![door-portal.png](../screenshots/door/door-portal.png)

![door-user-groups.png](../screenshots/door/door-user-groups.png)

#### Dokploy — the anchor and the plain-Docker floor

![dokploy-docker.png](../screenshots/dokploy/dokploy-docker.png)

![dokploy-login.png](../screenshots/dokploy/dokploy-login.png)

![dokploy-projects.png](../screenshots/dokploy/dokploy-projects.png)

![dokploy-swarm.png](../screenshots/dokploy/dokploy-swarm.png)

#### Coder — the one-option login and the workspace

![coder-dashboard.png](../screenshots/coder/coder-dashboard.png)

![coder-login.png](../screenshots/coder/coder-login.png)

![coder-schedule.png](../screenshots/coder/coder-schedule.png)

![coder-template-terraform.png](../screenshots/coder/coder-template-terraform.png)

![coder-tiles.png](../screenshots/coder/coder-tiles.png)

![coder-users.png](../screenshots/coder/coder-users.png)

![coder-workspace-hermes.png](../screenshots/coder/coder-workspace-hermes.png)

![coder-workspace-opencode-plan-build.png](../screenshots/coder/coder-workspace-opencode-plan-build.png)

![coder-workspace-opencode.png](../screenshots/coder/coder-workspace-opencode.png)

![coder-workspace-tea.png](../screenshots/coder/coder-workspace-tea.png)

#### A new person, start to finish

![walkthrough-casdoor-user.png](../screenshots/walkthrough/walkthrough-casdoor-user.png)

![walkthrough-gitea-dashboard.png](../screenshots/walkthrough/walkthrough-gitea-dashboard.png)

![walkthrough-gitea-profile.png](../screenshots/walkthrough/walkthrough-gitea-profile.png)

![walkthrough-login.png](../screenshots/walkthrough/walkthrough-login.png)

![walkthrough-workspace.png](../screenshots/walkthrough/walkthrough-workspace.png)

#### Gitea — git hosting welded to the door

![gitea-access-team.png](../screenshots/gitea/gitea-access-team.png)

![gitea-home.png](../screenshots/gitea/gitea-home.png)

![gitea-identities.png](../screenshots/gitea/gitea-identities.png)

![gitea-keys.png](../screenshots/gitea/gitea-keys.png)

![gitea-logged-out.png](../screenshots/gitea/gitea-logged-out.png)

![gitea-profile.png](../screenshots/gitea/gitea-profile.png)

![gitea-provisioner.png](../screenshots/gitea/gitea-provisioner.png)

![gitea-repo-commits.png](../screenshots/gitea/gitea-repo-commits.png)

#### FileX — files, versions, office editing

![filex-connect.png](../screenshots/filex/filex-connect.png)

![filex-files.png](../screenshots/filex/filex-files.png)

![filex-login.png](../screenshots/filex/filex-login.png)

![filex-office-edit.png](../screenshots/filex/filex-office-edit.png)

![filex-office-versions.png](../screenshots/filex/filex-office-versions.png)

![filex-people.png](../screenshots/filex/filex-people.png)

![filex-s3keys.png](../screenshots/filex/filex-s3keys.png)

![filex-versions.png](../screenshots/filex/filex-versions.png)

![nina-view.png](../screenshots/filex/nina-view.png)

![omar-view.png](../screenshots/filex/omar-view.png)

#### LiteLLM — the model gateway

![litellm-group-team.png](../screenshots/litellm/litellm-group-team.png)

![litellm-internal-user.png](../screenshots/litellm/litellm-internal-user.png)

![litellm-key-detail.png](../screenshots/litellm/litellm-key-detail.png)

![litellm-keys.png](../screenshots/litellm/litellm-keys.png)

![litellm-login.png](../screenshots/litellm/litellm-login.png)

![litellm-logs.png](../screenshots/litellm/litellm-logs.png)

![litellm-models.png](../screenshots/litellm/litellm-models.png)

![litellm-usage.png](../screenshots/litellm/litellm-usage.png)

![litellm-users.png](../screenshots/litellm/litellm-users.png)

#### Matrix — the homeserver behind the one door

![matrix-login.png](../screenshots/matrix/matrix-login.png)

#### Headscale — the tailnet control plane behind the one door

![headscale-oidc.png](../screenshots/headscale/headscale-oidc.png)

#### Moodle — the course site behind the one door

![moodle-login.png](../screenshots/moodle/moodle-login.png)

#### DocuSeal — forms and signatures (the measured gap)

![docuseal-forms.png](../screenshots/docuseal/docuseal-forms.png)

![docuseal-login.png](../screenshots/docuseal/docuseal-login.png)

#### ~/shared — the two-person file story

![shared-seen-b.png](../screenshots/shared/shared-seen-b.png)

![shared-write.png](../screenshots/shared/shared-write.png)

#### The tailnet

![local-model-sync.png](../screenshots/tailnet/local-model-sync.png)

![tailscale-status.png](../screenshots/tailnet/tailscale-status.png)

#### Day-2 from the terminal

![cli-dokploy.png](../screenshots/day2/cli-dokploy.png)

![cli-modify-noop.png](../screenshots/day2/cli-modify-noop.png)

![cli-uninstall.png](../screenshots/day2/cli-uninstall.png)

![cli-upgrade-check.png](../screenshots/day2/cli-upgrade-check.png)

<!-- GALLERY-END -->
