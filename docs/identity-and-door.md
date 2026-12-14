# The identity layer and the front door (the ADR 0020 story)

Operator's version of ADR 0020: what Casdoor is on this box, what the front
door flag changes, how a person becomes real on every surface, and how mail
gets out. The design doc with the measured facts and the 1–25 verification
checklist is [`plans/casdoor-idp-pack.md`](plans/casdoor-idp-pack.md); the
front-door fact-check at the pins is
[`plans/casdoor-front-door-workspec.md`](plans/casdoor-front-door-workspec.md);
the surface-by-surface walkthrough with captures lives in
[TOUR.md — The unified door](TOUR.md#the-unified-door--one-identity-for-the-whole-stack).

## Casdoor as shared core

Casdoor ships as shared-core infrastructure: one compose service in
`<stack>-shared` on the shared-core Postgres — a dedicated `casdoor` database
— published at `auth.<root-domain>`. It is installed before every pack, so
fresh installs are *born federated*: the pack OIDC clients exist before the
packs deploy. Dokploy itself stays local-auth as the break-glass anchor — the
door needs an anchor that is not the door.

The service is default ON; `CASDOOR_ENABLED=0` is the opt-out for minimal
boxes, and `CASDOOR_SUBDOMAIN` overrides the `auth` hostname root. The image
is pinned exactly like LiteLLM: the state-backed pin
`casdoor-image-pin.json` outranks `CASDOOR_IMAGE`/`CASDOOR_IMAGE_TAG` env, and
rotation rides `upgrade --casdoor v4.x.y` (majors need `--allow-major`; apply
snapshots the state directory and `pg_dumpall`s the shared core first — that
dump already covers the `casdoor` database).

## What the seed converges

Every fresh install seeds the org named for the stack and one admin from
`DOKPLOY_ADMIN_EMAIL`: bcrypt-stored, email verified, password taken from
`DOKPLOY_ADMIN_PASSWORD` at seed time — afterwards the password lives in
Casdoor and no rerun resets it. One OIDC client is created per enabled surface
(Coder, Gitea, FileX, Matrix, Headscale, Moodle, plus the LiteLLM admin when
`LITELLM_SSO_ENABLED=1`), each PKCE code-flow, each with its fixed callback
(Coder's `/api/v2/users/oidc/callback`, Synapse's
`/_synapse/client/oidc/callback`, Headscale's **unversioned** `/oidc/callback`
— the `/oidc/2.4.0/callback` spelling answers 404 because that path shipped
without a version in 2021 — Moodle's `/admin/oauth2callback.php`, LiteLLM's
fixed `/sso/callback`). Self-signup is OFF: accounts arrive through the
wizard's lanes, not the open door. Casdoor has no static API tokens upstream,
so the seed lane honestly rides the same login door humans use — it signs in as
the image's built-in admin over `/api/login` and converges everything inside
that session.

What the server ends up carrying is recorded beside the pin:
`casdoor-clients.json` holds each surface's server-won credentials plus the
cert fingerprint baseline that a lost data volume would break, and
`casdoor-provisioner.json` records the built-in admin's init password.
`modify` re-converges: SMTP, social, and MFA env edits re-run the shared-core
lane and refresh the rows; human passwords do not get reset.

## Groups are the access list

Rung K (ADR 0020 correction 15) makes the operator sentence literal: *a group
for each thing, named for the thing, whose member list IS the access list.*
Three purpose groups ride the front-door seed, and the Casdoor console becomes
the single access UI — add a person to enable a thing, remove them to disable
it, and the org page reads as one clean org chart:

| Claim string | Console label | What it unlocks | Enforcement at the pin |
|---|---|---|---|
| `<org>/team` | FileX Shared Folder | `~/shared` mount + every workspace's shared drive | FileX RBAC editor grant on the same-named storage group (ADR 0018's mirror lane, on the identity pass) |
| `<org>/gitea` | Gitea Access | write membership in the access org's `Members` team | the OIDC source's `--group-team-map` (nested exact-claim JSON) + `--group-team-map-removal` — Gitea re-asserts the map on every login, adding AND taking away |
| `<org>/litellm` | LiteLLM APIs | gateway team binding, and through it model access | `general_settings.litellm_jwtauth.team_ids_jwt_field: groups`; the wizard pre-creates the team whose `team_id` IS the claim string (LiteLLM never auto-creates one from a claim) |

The semantics that make this safe to leave alone:

- **Members are written at creation only** — the deployer and declared
  collaborators, once. A deliberate removal afterwards is permanent truth,
  surviving the 5-minute identity timer; only the display label converges.
- **The claim carries the column verbatim.** The id_token's `groups` array is
  the user row's own `groups` column, `"<org>/<name>"` strings, and both sync
  doors match per element exactly — no splitting, no fuzzy mapping.
- **A new joiner starts group-less.** The admin — or the person themselves, in
  the console — grants membership, and the lanes carry it within a pass or a
  login: FileX mount on the next identity pass, Gitea team on the next login,
  LiteLLM binding on the next session.
- **Coder is the documented tier exception**: group-to-role sync is Premium at
  the pin, so the account itself remains the unit of workspace access —
  stated, not silently skipped.

## The front door (`CASDOOR_FRONT_DOOR=1`, default OFF)

The flag turns the shared session into the box's single login experience. It
is part of the desired state, so flipping it is drift by construction: the
classifier folds `shared_core` plus every applicable federated pack into one
plan. Surface stance, per the box-validated rollout (2026-12-12 flip,
2026-12-13 closure):

- **Coder** — the compose additionally renders `CODER_DISABLE_PASSWORD_AUTH`
  (deferred until the wizard's API token exists **and** every casdoor-roster
  account reads the `oidc` login type — the coder pass converts password-born
  rows itself, on the shared database, and ships the flag in that same pass,
  so the deferral never waits on a human browser step; closing the password
  door on an unconverted account would trap its owner, and the wizard keeps
  the form visible while any roster row is still unconverted),
  `CODER_OIDC_IGNORE_EMAIL_VERIFIED` (belt-and-braces: the verified claim
  rides the lowercase `email` userinfo field at the tag read), and
  `CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE` to floor the GitHub button
  that 2.40 ships as a built-in default (the sibling `CODER_EXTERNAL_AUTH_*`
  spelling is deliberately unrendered — it crashes the server at this pin,
  upstream coder/coder#32721; the second key returns when the upstream fix
  ships). So the login page offers exactly one way in; `coder login` rides the
  browser flow, never the password endpoint. The coder image ships pinned
  (`CODER_IMAGE`/`CODER_IMAGE_TAG`, default `ghcr.io/coder/coder:v2.40.1`)
  with an explicit 90-day token ceiling because 2.40 silently cut it to 168h.
- **FileX** — `FILEX_OIDC_AUTO_REDIRECT` starts the flow itself (client-side
  bounce, no loop on refusals, skipped after sign-out); the `?local=1` query
  still reaches its password form — break-glass stays.
- **Gitea** — the two real `[service]` keys hide the password sign-in form and
  the passkey button, and Gitea's built-in single-provider auto-login bounces
  `/user/login` straight at the `casdoor` source (measured: `303 →
  /user/oauth2/casdoor` — a zero-click bounce, not a button page; killing the
  passkey button is what unblocks it). The nine compose `openid-connect` keys
  are provably inert at 28.4, so the door stops rendering them and the
  in-container CLI stays sole owner of the provider row. Password basic auth
  (API, git-over-HTTPS) is independent of the form.
- **Matrix / Headscale / Moodle** — see [packs/](packs/) and
  [TOUR.md](TOUR.md): Synapse welds its welcome-page password lane
  (`disable_password_login`; the admin API lanes ride access tokens),
  Headscale closes the pre-shared-key lane
  (`disable_regular_user_access`; the CLI rides the unix socket and admin API
  key), Moodle hides the manual form (`showloginform=0`, break-glass one
  `cfg.php` away) with its issuer rows written to Moodle's own database — the
  API *is* the rows.
- **LiteLLM** — ships **with** the door: app row + `GENERIC_*` render,
  `/ui/login` → `/sso/key/generate` → Casdoor → `/sso/callback`;
  `/fallback/login` and the master-key lane survive beside it (the wizard's
  master-key lane never logs in at all — the door cannot touch it).
- **Dokploy** — none. The anchor keeps its local form, by doctrine.
- **DocuSeal** — the one measured gap: the free image ships no omniauth/saml
  gem at all (SAML arrives only with the private Pro image, configured
  UI-only, and there is no OIDC lane), so it stays local-auth — recorded in
  ADR 0020's roster addendum with box receipts. The optional Access front it
  could once rode retired with ADR 0029; the free front is the box's cage and
  HTTPS edge.

The seed's app rows carry the real single-login pair (`enableSigninSession` +
`enableAutoSignin`) and each tile's `homepageUrl` points at its surface, so
`auth.<root-domain>` becomes a launcher that never asks twice. The wizard's
own Coder lane moves from passwords to a long-lived API token
(`coder-wizard-token.json`, label `dokploy-wizard`, minted over the still-live
password session and rotating over its own token after that — automation
never depends on the door being reachable; visible and rotatable like every
other mint), and the collaborator password-align lane goes silent on the
server's own capability signal — the login oracle no longer exists.

**Affiliates-era lessons** (workspec §J, shipped as correction-15 payload
pins): the `"affiliates"` app field this lane used to send is not on the
v4.35.0 row — silently dropped, and the single-login story actually rests on
the shared session plus `enableSigninSession`/`enableAutoSignin` and per-app
auto-redirect; and the app rows' `homepageUrl` once pointed at the door
instead of the surface, which is what made the portal look polite but useless.
Both repo bugs were fixed with the payload test-pinned (`"affiliates" not in
body` is an assertion now). Sign-out is not unified: the door centralizes
sign-in only, and per-surface sessions end on their own — the complete logout
is close-every-tab, then sign out at `auth.<root-domain>` (workspec §I).

## What converges when a person joins

The one flow that ties the stack together: the operator adds a person — on a
front-door box that means one row in the Casdoor org (flag off, the same flow
starts at Coder's users page) — and the identity surfaces reconcile
themselves. The on-host systemd pair the coder phase installs
(`dokploy-wizard-identity.timer`, ledger type `coder_identity_timer`) runs
`sync-identities` every 5 minutes: it pre-stands that person's accounts in
Gitea, FileX, and the gateway within minutes, before the first login, and
welds the Gitea login link (the `external_login_user` row) so the first
federated sign-in lands straight on the dashboard. The workspace boot lane
then claims and adopts; it never stomps a personal password. No manual
account creation on four systems, no shared bot account. New people arrive
group-less: entitlement groups are added by choice (console, self-service),
never by surprise.

```mermaid
sequenceDiagram
    autonumber
    actor Op as Operator (browser)
    participant CD as Coder
    participant TM as Identity timer (systemd, every 5 min)
    participant TF as Workspace boot
    participant GT as Gitea
    participant FX as FileX
    participant LT as LiteLLM
    Op->>CD: sign in (stack admin email + password)
    Op->>CD: Users → add person (real email)
    Note over TM,LT: sync-identities — accounts exist before first login
    TM->>CD: GET /api/v2/users (the roster)
    TM->>GT: create missing account <login>, real email primary + verified
    TM->>FX: create account by real email (stack seed password)
    TM->>LT: POST /user → internal_user <login> (+ budget from stack policy)
    Op->>CD: start their workspace
    CD->>TF: terraform apply (volume + agent)
    Note over TF,LT: workspace boot — claim and adopt, no account surprise
    TF->>GT: claim the pre-stood account, re-enable if the person returned
    TF->>GT: password re-sync only for the deployer's own login
    TF->>FX: per-(user, workspace) S3 key minted
    TF->>LT: POST /key/generate → child key "<login>-<workspace>"
    TF->>FX: ~/shared mounted over the S3 door (rclone FUSE)
    Op->>GT: same person signs in with their own email and password
```

On a federated box (ADR 0020's roster pivot) the same lanes read the roster
from the Casdoor organization instead of Coder, and presence in the org *is*
the deprovision signal: remove the person and the next pass disables exactly
the accounts the wizard sprung, never a manual one (the claim roster lives in
the state directory as `gitea-identities.json`). Any Casdoor failure falls
back to the Coder roster with one honest note — an identity convenience never
takes the pass down. The flow above is exactly what a `CASDOOR_ENABLED=0` box
runs, and what a federated box falls back to.

The weld deserves its own line, because it is the part every other product
gets wrong: Casdoor signs `sub` from the user row's stored `id` column, and
rows created through the console without an explicit id carry a random UUID —
so the wizard's seed pins the row's `id` to `<org>/<login>` (correction 20),
the weld keys on the id column, and it welds **both** shapes (formula id and
adopted UUID) for every roster row. Without the weld, an existing account
meets its first federated login at `/user/link_account` — whose only
affordance at this pin is a button that re-runs the same unlinked flow. The
Gitea `LINK_EXISTING_USER_BY_EMAIL` keystone remains documented PENDING-BOX:
the CLI carries no flag for it at 28.4 and the compose keys are provably
inert, so until an admin-UI click or a SQL lane flips the source row, a legacy
account's first SSO sign-in follows Gitea's default link flow.

## The mail relay, and how the door gets mail out

Invites and password resets ride an SMTP provider row built from
`CASDOOR_SMTP_*`. The contract is host + from-address; credentials are
**optional** — the default, box-proven (2026-12-14) lane is the stack's own
postfix relay: `CASDOOR_SMTP_HOST=<stack>-shared-postfix`,
`CASDOOR_SMTP_PORT=587` (the default), no SASL. An unauthenticated submission
lane on the shared overlay is a valid posture, not missing config, and the
planner plans the relay whenever `CASDOOR_SMTP_HOST` is set even with no mail
pack enabled — the provider row can never point at a service that was never
deployed. The architecture is: apps → internal postfix → one egress decision.

The hygiene story, because it took a bounce to learn: the first probe delivered
through the box's outbound :25 and reached the recipient's external MX —
egress was never the problem — but the recipient's mail handler bounced
`5.7.26 Cannot forward emails that are not authenticated`: the zone had zero
TXT records, no SPF at all. The same day the networking phase published the
trio (apex + mail SPF, `_dmarc` `p=none`) — the three records now planned in
the managed DNS set ([ingress-and-cage.md](ingress-and-cage.md)) — and the next
probe answered `status=sent (250 sent)` through the same relay. Cloudflare
Email Sending is demoted to a fallback: if the free-lane reputation roars, a
credentialed provider rides the same env pair (`CASDOOR_SMTP_USERNAME` /
`CASDOOR_SMTP_PASSWORD`, and postfix's own relayhost) — one credential set
fixes egress for every pack at once. A product footnote from the verification:
Casdoor v4's console *Email Test* button is built-in-org-scoped and denies our
stack-org admin, while the real lanes (invites, resets) read the same provider
row and deliver; the relay is separately proven end to end.

`CASDOOR_REQUIRE_MFA=1` requires an Email/TOTP second factor org-wide at
sign-in; `CASDOOR_GOOGLE_CLIENT_ID`/`CASDOOR_GOOGLE_CLIENT_SECRET` and
`CASDOOR_GITHUB_CLIENT_ID`/`CASDOOR_GITHUB_CLIENT_SECRET` add optional social
sign-in linked by verified email. Collaborator passwords declared with
`CODER_COLLABORATOR_PASSWORD_*` are carried into the org as normal verified
users, so the roster is complete before anyone's first sign-in. Boxes that
still carry an Access-era gate on the IdP console shed it through the ledger:
the teardown lane sweeps it out (ADR 0029).

## Pending, stated plainly

The door's remaining box measurements live as the §H ledger in
[`plans/casdoor-front-door-workspec.md`](plans/casdoor-front-door-workspec.md);
the LiteLLM free-tier policy (the ≤5-user cap as documented truth, no license
ever, the group claim as the growth lever) is recorded in
[litellm-gateway.md](litellm-gateway.md).
