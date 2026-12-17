# 0020. Casdoor is the identity provider, as a shared-core service

- **Status:** **Accepted** (ladder rungs D and E, `feature/casdoor-idp`; on-box proof pending PENDING-VPS)
- **Box verification: CLOSED 2026-12-13** — every roster door walked on the reference box; see the final addendum.
- **Decided:** 2026-12-08 (owner decision; landscape measured same day)
- **Implementing commit:** ladder **D** on `feature/casdoor-idp`
- **Extends:** 0003, 0005; related: 0018, 0021, 0022

## Context

Decisive criteria (owner): one admin page for users; **tag-swap security
upgrades**; Apache-2.0; small footprint; multi-admin. The landscape:
Keycloak 38.3k stars / Authelia 29.9k / authentik 26.6k / Casdoor 15.1k /
Zitadel 15.7k / Logto 15.0k. Chosen over Zitadel despite fewer stars:
56 MB image, **auto schema migration at boot** (vs init→setup→stepwise
ritual), no license tiers, UI CSV import, and every surface we run (Coder,
Gitea, FileX, DocuSeal) speaks OIDC natively.

## Decision

Casdoor is a **shared-core service** (the LiteLLM precedent, 0003): one
compose service in `<stack>-shared` on the shared Postgres (new `casdoor`
database — the existing per-service provisioning lane is already one call
away), on hostname `auth.<root-domain>`, pinned and gated exactly like
everything else (0005: pin file, `upgrade --casdoor`, dump-before-apply —
`pg_dumpall` already captures it). The ordering rule is the whole point:
**Dokploy → Casdoor → everything else** — fresh installs are *born
federated*: shared-core applies before every pack, so Coder/Gitea/FileX are
created with their OIDC clients already in hand; zero retrofit on new boxes.
**Dokploy stays local-auth** (break-glass anchor; speaks no OIDC at our pin):
an IdP outage can never take the anchor's login. Seed: org = stack-derived,
signup **OFF** (`org.allowSignup=false`, the S-5 finding), admin MFA-first
(S-6), SMTP via Cloudflare Email Sending, optional IP allowlist; Google AND
GitHub as upstream providers (add-by-Gmail/GitHub-ID, login everywhere;
passwordless social-only mode allowed). Provisioner credentials land in
state (`casdoor-provisioner.json`), ledger rows `casdoor_app/db/seed` (0006);
destroy-data drops the identity store — every session dies — documented loudly.

## Consequences

- The crown jewel consolidates: one CVE surface to patch by tag-swap, one
  admin page, one roster. Break-glass local passwords survive on every
  surface through the whole migration (0022).
- LiteLLM UI SSO (Enterprise feature, free ≤5 users at the pin) rides as
  default-OFF `LITELLM_SSO_ENABLED=1` — the align lane (0016/0017) remains
  the free default; claim-mapping caveats measured before the flip.
- The old identity provider question is closed: the answer is not "Coder's
  users page" (a workspace tool wearing an IdP costume).

## Implementation notes (rung D, 2026-12-09)

Measured corrections and additions; the Decision text above stands, this
section only annotates.

- Beego's production runmode spelling is `pro`, not the `prod` the Decision
  text assumed: the compose service renders `runmode: "pro"`.
- The env contract is Casdoor's documented minimal trio `driverName` /
  `dataSourceName` / `dbName`, with the DSN's `dbname` parameter duplicated in
  `dbName` (DeepWiki/docker docs, Dec 2026). The camelCase env names are
  literal — Casdoor reads them by exact name — and `httpport` is lowercase:
  the image's own HEALTHCHECK reads `${httpport:-8000}`.
- Pin baseline `v4.35.0`, measured live on the Docker Hub tag list 2026-12-09
  (the v4 line has shipped since 2026-09-01).
- The readiness probe reuses the image's built-in healthcheck endpoint
  `/api/health` (alpine + curl, measured from the upstream Dockerfile).
- The runtime volume mounts at `/files` because the standard image's WORKDIR
  is `/`; first-measure item: whether Casdoor writes runtime artifacts
  anywhere else.
- `upgrade --casdoor` mirrors the `--litellm` gate: state pin
  (`casdoor-image-pin.json`) > env > built-in default, and majors (bump or
  downgrade) need `--allow-major`. The pre-apply snapshot's `pg_dumpall` is
  cluster-wide, so the `casdoor` database is covered — the verification
  checklist will assert it.
- The auth hostname rides the shared publish lane: DNS record, edge HTTPS, and
  tunnel ingress. On OTP boxes the console gets its own Cloudflare Access app
  using Cloudflare's own email OTP — no chicken-and-egg with the IdP.
- Dokploy stays local-auth exactly as decided.

### Rung E addendum (seed lane, 2026-12-09)

- Casdoor has **no static API tokens** (documented Dec 2026), so the seed lane
  signs in as the image's built-in admin over the same `/api/login` form door a
  human uses — the built-in app (`app-built-in`) is the only OAuth client that
  predates seeding. The init password is the deterministic derived secret the
  compose renders, shared with state via `casdoor-provisioner.json`.
- The human admin is seeded from `DOKPLOY_ADMIN_EMAIL`/`DOKPLOY_ADMIN_PASSWORD`
  inside the session; per-surface client credentials are derived per surface
  (the `dw-sha256` lane) with **server-wins adoption**: the values Casdoor
  carries are the values recorded in `casdoor-clients.json`, and only redirect
  URIs converge wizard-ward.
- `passwordType: bcrypt` with Casdoor hashing the plaintext it receives, so
  reseeds never double-hash — and the lane **never re-sends a human password**
  once the account exists; rotations live in Casdoor.
- Org `enableSignup` is False (S-5): accounts arrive through the wizard's
  lanes, not the open door.
- The SMTP provider is seeded from `CASDOOR_SMTP_*` — Cloudflare Email Sending
  compatible: any SMTP host works.
- Google and GitHub ride as org-owned OAuth providers, plus per-app
  `providers` rows with rule `Last` (social buttons after password login,
  never replacing it).
- `CASDOOR_REQUIRE_MFA` wires the org's `enableMfa` with Required Email/TOTP
  items (S-6).
- The cert fingerprint is recorded in `casdoor-clients.json`; a changed
  fingerprint surfaces as a loud WARNING note — this ADR's lost-volume
  assertion, caught at apply instead of as a token-not-found ticket.
- Collaborator passwords declared via `CODER_COLLABORATOR_PASSWORD_*` are
  carried into the org as normal verified users (`login@<root-domain>`), so
  the roster is complete before the first sign-in.
- Every `/api` path spelling in `client.py` is PENDING-VPS checklist 5–8 —
  the first box pass confirms or amends; the lane refuses to guess silently.

### Rung F addendum — the box-measured contract (openmerge.me, v4.35.0, 2026-12-09)

The seed lane ran against the live pin for the first time; several rung-E
PENDING-VPS guesses were wrong and are corrected in `client.py`/`seed.py`
(the code comments carry the per-field evidence). Where a claim above
conflicts with this list, **this list wins**:

- **Ids.** Every row id is `owner/name`. Orgs are addressed `admin/<name>`
  (org rows carry no `id` field — the id exists only in the query). The
  server **normalizes every application's owner to `admin` on add** (a body
  owner of `<org>` is silently rewritten), so consumer apps read back at
  `admin/app-<surface>` like the built-in; the login/signup scope is the
  row's `organization` field, which is what the add-user gate checks.
- **Updates key on the query** (`?id=owner/name`) with the full live row as
  body. Delete routes reject empty bodies (`invalid JSON: unexpected end of
  JSON input`). The org row's `applications` list is **computed** — client
  writes to it are dropped, so the link is owned by the app rows, not the
  org row.
- **`update-user` needs `columns`.** Without the `columns` query the route
  answers "ok" and applies NOTHING (measured twice). The field-suffixed
  route `/api/update-user/<field>` does not exist at the pin.
  `set_user_field` and `update_user` now always send the columns list.
- **Passwords are stored verbatim.** With `passwordType: bcrypt` Casdoor
  treats the `password` field as the finished hash — the rung-E note above
  ("Casdoor hashes the plaintext it receives") was the wrong guess, and the
  first human login on the box proved it (`wrong-password`, account
  frozen). The lane now seeds real bcrypt digests (12 rounds).
  `get-user` masks the field as `***`, so storage shape is never observable
  through the API — only through a login.
- **Failed-login freeze is time-based and in-memory**: 3 strikes →
  "wait for 15 minutes", the counter lives nowhere on the user row. Seed
  lanes must not retry passwords casually.
- **Schema moves at v4**: signup lives on the application (`enableSignUp:
  False` + `disableSelfSignup: True`, replacing the E note's org
  `enableSignup`); there is no org `enableMfa` — Required-rule `mfaItems`
  ARE the enforcement; password policy is `passwordOptions`; app keys are
  `clientId`/`clientSecret` (lowercase d); `signinMethods` is a list of
  `{name, displayName, rule}` objects with the email method spelled
  `"Verification code"`; per-app social rows carry the full provider object.
  The Email provider has no `user` field (username rides `clientId`) and no
  `enable` bool (`state: "Active"`).
- **Ordering is doctrine**: applications before users — Casdoor refuses
  add-user into an organization no application names yet ("users can only
  be added after an application is created in it").

Idempotency was proven on the box: a second and third pass report
`already_present` with only the admin note, no writes.

**FileX SSO (F part 3).** The flip is pure env — no settings API, no CLI:
FileX v0.61.2 reads the provider from `FILEX_AUTH_DRIVERS=local,oidc` plus
`FILEX_OIDC_*` (docs/SSO.md at the pin; the legacy `FILEX_AUTH_OIDC_*`
prefix is accepted upstream too). The callback URI was MEASURED, not copied:
`/api/auth/oidc/callback` answers 400 demanding code/state while sibling
spellings 404 — the seed lane registers exactly that URI. `TRUST_EMAIL=true`
is deliberate: our IdP's id_token carries no `email_verified` (tokenFields
are name/email/groups) and every address it speaks was wizard-seeded.
`LOGOUT=local` until the app row registers post-logout redirect URIs. The
env seeds a STORED setting on first start; the settings CLI exposes
`reseed --all` (measured: it rewrites stored rows and prints "Restart filex
for the settings read at start to apply"). The flip itself rides BOOT-TIME
env — proven on the box: after the compose redeploy the OIDC routes served
302 with the adopted client and `/api/auth/methods` answered
`{"password":true,"sso":[{"id":"oidc"}]}` (break-glass intact; a wrong local
password is 401, not 404). No manual reseed was needed. Env-key drift folds
the filex phase either way (classifier `_FILEX_FEDERATED_ENV_KEYS`).
One cosmetic first-measure left: the SSO entry carries an empty label
(`FILEX_OIDC_*` exposes no button-text key at the pin; the UI likely falls
back to the provider id — decide during the gallery pass).

**Roster pivot (F part 2).** On federated boxes the identity lanes read the
roster from the Casdoor organization, not Coder: `_casdoor_identity_pass`
(carried by both the coder phase and `sync-identities`) signs in with the
provisioner document, converges the seed — so `CODER_COLLABORATOR_PASSWORD_*`
carryover still lands within the timer cadence — and returns the org's
login→email map. Presence in the org *is* the deprovision signal; the
claim-ledger doctrine is unchanged, only its source moved. Any Casdoor
failure (or a `CASDOOR_ENABLED=0` box) falls back to the Coder roster with
one honest note — an identity convenience never takes the pass down.

## Addendum (2026-12-10): casdoor-cli evaluated — operator tool, not a runtime lane

`casdoor/casdoor-cli` (v1.1.0, Nov 2026) was weighed as the Casdoor driver, in
the posture gitea/tea, `gh`, `cf`, and the coder CLI occupy. Decision: document
it for humans; keep `CasdoorClient` as the product lane. The measurements that
settled it:

- **Supply chain.** The gitea and coder CLIs are runtime-shelled because they
  ship *inside* the service images the wizard already pins; tea and cf are
  operator-local verifiers, never product dependencies. Casdoor's image carries
  no CLI, so casdoor-cli would be the first downloaded third-party binary the
  wizard must fetch, checksum, and pin on the box — and the identity timer
  runs `/usr/bin/python3 -m dokploy_wizard` stdlib-only, which the client was
  built to fit.
- **Auth surface.** The CLI always talks through an *application*: password
  grant (needs the grant enabled + a client secret in state) or client
  credentials (an app identity that then needs admin rights). The lane already
  authenticates through the built-in app's form door with the provisioner
  document — zero new seed rows, measured at the pin.
- **Capability.** It wraps the same REST endpoints (`casdoor api update-user`
  is literally our call), adds no verb we lack, and its fetch-modify-save
  `update` re-implements the merge-live-row pattern our client documents as
  box-measured traps (columns-on-update-user, admin/<name> org keys, the
  built-in add-user gate). A three-commit project re-encoding those traps
  under our v4.35.0 pin is an unverified layer over verified ground.

Operator recipe (box-side, after enabling the `password` grant on a dedicated
`casdoor-cli` application under built-in):
`casdoor login --endpoint http://127.0.0.1:8000 --organization built-in
--username admin --client-id <id> --client-secret <secret>`, then
`casdoor users list --owner <stack-org> -o json`. Revisit when the CLI matures
(checklist: pin it against the image then) or when a verb lands that the REST
lane lacks.

## Addendum (2026-12-10): front-door evaluation archived; claim-emission pending first login

The "Casdoor as the single front door for every app except Dokploy" idea was
fact-checked at the pins and archived as
[docs/plans/casdoor-front-door-workspec.md](../plans/casdoor-front-door-workspec.md)
(rung-G candidate, gated behind a `CASDOOR_FRONT_DOOR` flag; key names for
Coder/FileX/Gitea form-hides corrected there, plus the LiteLLM free-tier
user-row cliff). Box-measured today, on the seed's own app rows: consumer
`tokenFields` ship lowercase `["name", "email", "groups"]` and person rows
carry `emailVerified: true` (the product's `_desired_person` body; the ad-hoc
test people were brought to parity). Whether v4.35.0 therefore emits
`email_verified` in the id_token rides on the FIRST federated person login —
checklist 11's moment; if Coder answers "email not verified", the doctrine
already names the fix (`CODER_OIDC_IGNORE_EMAIL_VERIFIED=true`, see the
clients.py comment block). Also on record: the compose
`GITEA__openid-connect__casdoor__*` keys are provably inert at 28.4 (env-to-ini
needs `_0X2D_` escapes and sources are DB rows anyway — the in-container CLI
lane stays authoritative), and seed.py's `"affiliates"` app field is a no-op
drop at v4.35.0.

## Addendum (2026-12-10, later same day): the front door ships behind `CASDOOR_FRONT_DOOR`

The rung-G evaluation above is implemented. `CASDOOR_FRONT_DOOR` (default
OFF; lenient truthy parse, like its siblings) is part of `DesiredState`, so
flipping it is drift by construction: the classifier folds `shared_core` plus
every applicable federated pack into one plan, and the fingerprint moves with
the state doc. What the flag renders:

- **Coder** adds `CODER_DISABLE_PASSWORD_AUTH` and
  `CODER_OIDC_IGNORE_EMAIL_VERIFIED` to the OIDC block. The email-verified
  pair ships immediately (belt-and-braces: the claim rides the lowercase
  `email` userinfo field carrying the row's `emailVerified`, product rows
  seed true); the password-disable key **defers** until the wizard's API-token
  document exists in state — the flag 403s `POST /api/v2/users/login` for
  everyone including owners at v2.39.4, and a render ordering that deployed
  the flag before the first mint would lock the lane that owns the mint.
- **FileX** adds `FILEX_OIDC_AUTO_REDIRECT=true` (docs at v0.61.2); the
  `?local=1` query still reaches the password form, so break-glass stays.
  `FILEX_AUTH_DRIVERS` keeps `local` in the list for the same reason.
- **Gitea** stops rendering the nine provably-inert
  `GITEA__openid-connect__casdoor__*` keys and renders the two REAL [service]
  keys instead: `ENABLE_PASSWORD_SIGNIN_FORM=false` and
  `ENABLE_PASSKEY_AUTHENTICATION=false`. Passkeys must go with the form:
  `EnablePasskeyAuth` defaults true, its button blocks the built-in
  `performAutoLoginOAuth2` bounce, and the bounce is what makes the door
  single-click. The in-container CLI lane remains the only source of truth
  for the provider row (28.4 measurement, above).
- **Casdoor app rows** carry the mechanism that actually exists at v4.35.0:
  `enableSigninSession` + `enableAutoSignin` (the `"affiliates"` field the
  rung-E row sent is silently dropped — it is removed from the body, not
  gated). Each row's `homepageUrl` points at its surface's own origin (the
  first callback's scheme+host), so the portal tile deep-links INTO the app
  instead of back at the door.

The wizard's own Coder credential moves with the door. `coder-wizard-token.json`
(a 0600 state document) holds a personal API token labeled `dokploy-wizard`,
minted over the still-live password session via
`POST /api/v2/users/{login}/pattern` (the same verb `coder tokens create`
rides) with a 30-day lifetime under the server's default max. On the pass
that first mints, `ensure_application_ready` re-applies the compose right
there — the flag and the token land in the SAME modify — waits for bootstrap
readiness again, and continues on the token. Inside the 7-day window the lane
rotates over its own token (the password door is gone post-flip and must
never be needed again); the align lane falls silent on the server's own
capability door (`GET /api/v2/users/login-type`), because a lane whose only
signal is a refused login must not PUT the roster when every refusal is the
flag. `sync-identities` and the verification lane prefer the stored token
when one exists, which also makes the 5-minute timer immune to the flip.
Dokploy itself stays local-auth: the door needs an anchor that is not the
door.

Pending box measurements live as the ledger in the work spec's §H.

### Box-measured correction (same day, first flip attempt)

The first `CASDOOR_FRONT_DOOR=1` modify crashed exactly where doctrine says
crashes are cheap: before any Coder render, phase-fenced, flag still deferred
(nothing locked). Two endpoint claims above were WRONG at the pin and are now
code-verified at the tag:

- The PAT mint is `POST /api/v2/users/{user}/keys/tokens` (coderd/apikey.go +
  the router's `/keys` subtree); `/pattern` is NEWER Coder and answered the
  404 that failed the pass. Request spelling per codersdk/apikey.go:
  `token_name` and `lifetime` as Go-duration **nanoseconds**. Token names are
  unique per user (409 on collision), so rotation is list→DELETE→POST.
- The unauthenticated capability door is `GET /api/v2/users/auth`
  (userauth.go:814: `password.enabled = !DisablePasswordAuth`). The nearby
  `/users/{user}/login-type` is per-user, needs a session, and answers
  a different question — a lane that may have lost the password door cannot
  interrogate it. Align-lane semantics are unchanged.

### Box-measured correction 2 (first owner OIDC login): the email-domain pin unpins

The owner's first through-the-door login reached the Coder callback with a
live code and came back "Unauthorized email": the rung-F synthesis pins
`CODER_OIDC_EMAIL_DOMAIN` to the stack root, and the human's IdP email lives
on the operator's mail domain. Under `CASDOOR_FRONT_DOOR` the pin stops
rendering — the door itself (self-signup OFF, every person arrives through a
wizard lane) is the admission control, and a double-lock that traps the
owner is not defense, it is an outage. Flag-off boxes keep the pin exactly
as shipped.

### Box-measured correction 3 (first flip, second attempt): mint self-scoped at `me`

`UserParam` 404s a plain member addressing any login but its own — the mint
addresses `/api/v2/users/me/keys/tokens`, which is exactly the permission
boundary a personal-token mint needs anyway. The list route (no
`include_all`) answers only the caller's own tokens at the pin, so the
retire-before-create lane cannot shadow another user's same-name token.
Also under this flip: `CODER_OIDC_EMAIL_DOMAIN` stops rendering (correction 2)
and FileX's through-the-door login was proven by hand in a browser.

### Box-measured correction 4 (second flip): the box moved to 2.40.1, and 2.40 has opinions

Three facts landed at once while the second flip converged on the reference
box (2026-12-10):

1. **The pin moved under us.** The coder compose rendered
   `ghcr.io/coder/coder:latest`; the redeploy inside the flip pulled latest
   and the running box is now **v2.40.1** (buildinfo measured) with its DB
   migrated. Every pack image is pinned; coder now joins them —
   `CODER_IMAGE`/`CODER_IMAGE_TAG` env keys, default
   `ghcr.io/coder/coder:v2.40.1`, blank counts as unset, tag spellings ride
   verbatim (digests included). A deliberate bump is a coder-phase modify.
2. **2.40 cut the PAT ceiling.** The mint's 30-day lifetime answered 400 —
   "lifetime must be less than 168h0m0s" — because 2.40 defaults
   `max-token-lifetime` to 168h (`tokenconfig` max measured at
   604800000000000ns). The render now ships `CODER_MAX_TOKEN_LIFETIME` and
   `CODER_MAX_ADMIN_TOKEN_LIFETIME` at 2160h explicitly, so the ceiling can
   never silently move again and a person can still mint a laptop token
   longer than a weekend.
3. **The GitHub button was Coder, not Casdoor.** The container carried ZERO
   `CODER_GITHUB_*` env, yet logged "injecting default github external auth
   provider" and authmethods answered `github.enabled=true,
   default_provider_configured=true`: 2.40 ships a built-in Coder-managed
   GitHub app. Two deployment values own it at the tag
   (codersdk/deployment.go) — `CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE`
   (the login-page button; userAuthMethods gates on `GithubOAuth2Config !=
   nil`) and `CODER_EXTERNAL_AUTH_GITHUB_DEFAULT_PROVIDER_ENABLE` (the
   injected provider row). Under CASDOOR_FRONT_DOOR both render false: the
   door shows exactly one way in.

And the flip's own screenshot taught the deferral gate its second half: an
account that was BORN with a password answers the OIDC callback with
"Incorrect login type" — Coder refuses to silently re-type an account. Since
`CODER_DISABLE_PASSWORD_AUTH` 403s `postLogin` for everyone including owners
(userauth.go at the tag), welding the password door before the one-time
browser conversion would trap the human owner outside the box they own. The
wizard token document now records the owner's `login_type` (read from
`GET /api/v2/users/me` over the mint session, watchdog-refreshed once per
pass while it still says `password`), and the disable flag renders only for
an `oidc` owner. The conversion is the operator's one browser step of this
feature line — JIT-created people (the door's own roster) never carry the
legacy type and never see the trap.

### Box-measured correction 5 (second flip, third attempt): the redeploy is async — wait on the oracle

The re-mint still 400'd after the ceiling shipped in the compose, because
Dokploy deploys ASYNCHRONOUSLY: the coder phase applied the new compose,
handed Dokploy the deploy, and minted against the OLD container still
enforcing the 168h default. The lane now blocks on the server's own oracle —
`GET /api/v2/users/me/keys/tokens/tokenconfig` — until the RUNNING server's
`max_token_lifetime` can hold the ask (transport hiccups during the roll are
transient; a ceiling that never lifts fails loud with the number actually
enforced). Same-pass convergence restored: apply, wait, mint, re-apply.

### Box-measured correction 6 (second flip, crash-loop addendum): one of the two GitHub env spellings is poison at this pin

Correction 4's second half was wrong, and the box paid for it in a boot loop:
`CODER_EXTERNAL_AUTH_GITHUB_DEFAULT_PROVIDER_ENABLE` — the documented spelling
for the injected-provider half — makes `coder server` EXIT at startup with
"parse number". Upstream issue #32721 (open, Backlog): the env reader in
cli/server.go parses every `CODER_EXTERNAL_AUTH_*` variable as a numbered
provider (`CODER_EXTERNAL_AUTH_<N>_*`) and Atoi's the first segment, so ANY
value of the documented flag crashes boot — only the CLI flag or YAML key
works, which a compose env contract cannot ship. The render keeps only the
half that owns the user-visible problem:
`CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE=false` (verified at the tag:
`getGithubOAuth2ConfigParams` answers nil params when the default is off, so
`GithubOAuth2Config` — and with it the login-page button and
`authmethods.github.enabled` — never exists). The residual injected
external-auth provider is git-token plumbing no login page shows; re-add the
second key when the upstream fix ships (or Coder renames the env).

### Box-measured correction 7 (post-flip battery): the seed's update gate could not deliver its own new fields

The battery read `enableSigninSession=False` + bare-origin `homepageUrl` on
all three app rows AFTER two seeded passes — the rows were right, the lane
was silent: the reconcile gate re-PUT an existing app only when redirect
URIs or the token-plumbing triple drifted, so a pre-door row that already
matched there never received the door's fields (signin session, auto-signin,
deep-link homepage, signup pair). The compared set is now every CONFIG key
the payload sends — credentials stay server-wins, and a fully-matched row is
still a noop (test-pinned both ways). Delivered by
`dokploy-wizard-remote modify --force-phase shared_core`.

### Box-measured correction 8 (the PAT mystery): `/users/logout` riding a personal API key DELETES the key

The post-mint battery flaked: the document's PAT 401ed everywhere minutes
after a clean mint, the token list answered `null` (the row is gone; an empty
list answers `null`, not `[]`, at v2.40.1), the container had never restarted,
and the document's mtime was the mint's own instant read in local time — a
rewrite never happened. The culprit was the wizard itself: the identity timer's
session-leak cleanup logged out whatever session the pass rode, and logout with
a personal API key is key DELETION, not session close. Throwaway-token
experiment on the reference box, 2026-12-10: mint → `/users/me` 200 →
`POST /users/logout` 200 → `/users/me` 401 → the row is absent from the list.
The first timer pass after any mint therefore killed that mint, and every later
run (and the battery) inherited the corpse.

The lane is now a credential ladder (test-pinned): `_resolve_coder_session`
probes the stored token with `GET /api/v2/users/me` before trusting it, and the
probe answers THREE ways — a login type when accepted, `""` only on
401/403/404 (the server deletes a revoked key rather than marking it), and
`None` on 5xx/transport, which must never read as revocation (a routine async
Dokploy roll would otherwise trigger a recovery mint riding the same blip;
correction 5's patient tokenconfig poller stays the oracle inside the mint).
A deleted document heals over the still-open password door — the disposable
login session is handed back for the caller's finally-clause — and a deleted
token behind the welded door fails LOUD with the operator recipe, because the
lane has no third way in. The lane's finally now disposes ONLY login sessions
the wizard created, never the API token. Two side effects for free: the
five-minute timer runs the whole ladder (probe, recovery mint, watchdog
rewrite), so a door box is self-sustaining between modifies; and the liveness
probe doubles as the once-per-pass while-unconverted watchdog, so the probe
budget did not grow.

### Box-measured correction 9 (the conversion and the weld): 401 not 403, state-on-the-callback, and the noop plan that could not see its own flip

Three facts from landing the human step on the reference box (2026-12-10):

1. **The weld answers 401, not 403.** The doctrine text (and the model
   docstring) said `CODER_DISABLE_PASSWORD_AUTH` 403s `POST /api/v2/users/login`
   for everyone. Measured with the flag live and the owner's real password:
   `401 {"message":"Incorrect email or password."}` — Coder fails the
   credential lookup instead of raising a status, so the welded door reads
   identical to a wrong password at the API edge (the UI difference is the
   vanished form: the login page renders exactly the one `Sign in with
   Casdoor` link). The rejection is total; only the status word was wrong.

2. **The conversion is a two-leg dance whose second leg rides the CALLBACK
   route with `oidc_merge_state`.** At v2.40.1 `POST /api/v2/users/{user}/convert-login`
   (the verb is POST; `PUT` 405s and the field is `to_type`, not the SDK-doc'd
   `login_type`) answers 201 with a `convert-…` `state_string` and a
   `coder_oauth_convert_jwt` cookie (HttpOnly, 5 min, SameSite=Lax). The next
   leg is `GET /api/v2/users/oidc/callback?oidc_merge_state=<state_string>` —
   NOT a separate authorize route (there is none; `httpmw.ExtractOAuth2` runs
   both legs on the callback path: without `code` it plants the state cookie
   from the `oidc_merge_state` query param and 307s to the IdP, and the
   returned callback converts only when the received state matches the cookie
   JWT's `claims.State`). Hitting the callback bare (or carrying `?state=` on
   the return leg, which the callback ignores) regenerates a random state and
   bounces "Incorrect login type" — twice misdiagnosed as a CSRF or cookie
   problem. Both cookie and query param must be planted inside the five-minute
   window; a PAT-header request needs no CSRF at all (all login-page cookies
   are HttpOnly, so the browser-side dance needs the real UI or this recipe).

3. **A plain modify could not see the flip it was waiting for.** With the doc
   answered `oidc` by the correction-8 watchdog (the timer pass did it
   unbidden at 22:42 — the self-sustaining loop working exactly as sold), the
   next modify still planned `phases_to_run: []`: the synthesized
   `CODER_DISABLE_PASSWORD_AUTH` is not an env-ledger key, so the env-ledger
   oracle never sees the drift and the ADR's own promise — "the pass after the
   conversion ships the flag" — silently required `--force-phase coder`. The
   token document now carries `password_door_shipped`, set by the coder pass
   that renders the flag into a Dokploy-accepted compose and inherited across
   token rotations; the modify planner folds the coder phase into any plan
   (noop included) whenever the deferral has lifted but the flag has not
   shipped. The fold costs exactly one pass, and the same-pass mint re-apply
   keeps its behavior: on a fresh install the owner is still password-typed
   when the re-apply renders, so the flag rides the post-conversion modify.

## Operator directive (2026-12-10, latest): LiteLLM's login moves through the door too

Asked whether the Access-OTP posture generalizes, the operator ruled: **every
surface that carries a publicly exposed login goes through the Casdoor door —
Dokploy alone keeps its own login** (0001's anchor stands, and it is the ONLY
exception). LiteLLM today answers with Cloudflare Access as its admin-UI login;
under the directive that gate comes down (Access's only remaining job in the
stack is the opportunistic email-OTP wrapper, and the Casdoor console's own
Access app — the crown jewel sits in front of the door, so the door cannot
guard it without chicken-and-egg). Implementation rides the already-wired
`LITELLM_SSO_ENABLED` flag: render the `GENERIC_*` set from
`casdoor-clients.json` per workspec §H.5 (two-pass converge), adopt-by-email
onto the align-lane user rows, and remove the `litellm` Access application +
policy when the door owns the hostname — with the measured >5-DB-user license
cliff counted BEFORE the flip ships, and `/fallback/login` staying as the
break-glass ADR 0021 promised.

## Addendum (2026-12-10, latest): the LiteLLM door ships — rendered SSO block, ordered teardown, one hook

Implemented at `v1.83.14-stable` / Casdoor `v4.35.0`, box-measured on the
reference box the same day:

- **The GENERIC_* render (workspec §G.5).** `federated_surface_values` emits
  the SSO block for the `litellm` surface whenever the clients document
  carries its row, and the row exists whenever `LITELLM_SSO_ENABLED=1` **or**
  the front door ships (the directive). The endpoint trio is the discovery
  document's — the naive `/login/oauth/token` and `/login/oauth/userinfo`
  spellings answer **HTTP 200 with Casdoor's SPA shell** (`static_filter`
  rewrites every unknown path to the frontend), so a hand-write exchanges
  HTML for JSON and only fails at first login, not at boot:
  `/api/login/oauth/access_token` and `/api/userinfo` are the real routes
  (measured: `401 invalid_client` / `401 login-required` JSON on those, HTML
  200 on the twins). PKCE on, scope `"openid profile email"`, and the claim
  pair answers our own tokenFields: `GENERIC_USER_ID_ATTRIBUTE="name"`,
  `GENERIC_USER_EMAIL_ATTRIBUTE="email"` — the workspec's `"sub"` guess is
  moot since `sub` is not issued.
- **SSO-only is the door; the flag alone stays additive.**
  `AUTO_REDIRECT_UI_LOGIN_TO_SSO=true` ships ONLY under
  `CASDOOR_FRONT_DOOR`: the built login page reads it through the discovery
  endpoint and client-side-redirects `/ui/login` before the username/password
  form ever renders (measured at
  `discovery_endpoints/ui_discovery_endpoints.py:24` at the pin).
  `LITELLM_SSO_ENABLED` alone keeps the form beside the SSO button — the
  door-off boxes stay selective opt-ins. `UI_USERNAME`/`UI_PASSWORD` stay in
  the compose regardless: the `/v2/login` endpoint lives behind the hidden
  form, so the basic-auth lane is the documented break-glass (its
  `/fallback/login` twin is ADR 0021's).
- **The Access teardown is shipped-ordered, ledger-scoped.** The gate over
  the admin hostname comes down only when the clients document reports
  `litellm_sso_shipped` — True once a shared-core pass rendered the block
  into a Dokploy-accepted compose. A seeded-but-unrendered row must NOT drop
  the OTP: a dead exchange with the gate down is a lockout, not a login
  change. Teardown deletes exactly the ledger-owned policy then application
  (an app the wizard did not create is never touched) and the Access ledger
  rebuild drops the entries.
- **Correction 9's blindness repeats one service over — the fold chain.**
  The GENERIC_* lines are synthesized from state, not env-ledger keys, so the
  planner cannot see either delivery; the modify hook now walks the whole
  chain in one place: row-MISSING-or-unshipped → fold `shared_core` (a box
  seeded before this directive shipped has no row and no env key to schedule
  the seed — box-proven on the first converge attempt, pure noop; the fold
  covers both, and the render marks the doc); shipped-and-Access-app-owned →
  fold `cloudflare_access` (the teardown rebuilds the ledger). The seed pass that issues a fresh row
  re-applies its own compose in-phase (post-seed `refresh_compose`), so
  existing boxes deliver in one modify; fresh installs keep the two-pass
  converge (the in-process compose early-returns before the seed exists) —
  the doctrine workspec §G.5 sold.
- **License cliff counted BEFORE the flip (the directive's gate):** four DB
  rows at the count — three align-lane people plus the master user — under
  the ≤5 free-tier wall, and the three people ADOPT by email instead of
  JIT-adding (verified email parity on every row). Also measured at the pin:
  `/user/list` answers a PAGINATED ENVELOPE (`{users,total,page,…}`), not a
  bare list — a row-count probe that reads `len(response)` silently counts 5
  forever. First-measure note for future lanes.

### Box-measured correction 10 (pass 2, before it ran): the gate was real and the ledger was empty

The shipped doctrine above said the Access teardown "rides the ledger, so an
app the wizard did not create is never touched." The reference box then
proved the harder case: `litellm.openmerge.me` wore a real Access gate
(302 to the OTP challenge, kid live), the ownership ledger held **zero**
`access-*` entries (the env never carried `CLOUDFLARE_ACCESS_OTP_EMAILS` —
the app is operator-era), and no OTP emails means `cloudflare_access` was
not even an APPLICABLE phase — the fold could never schedule its own
teardown. A stale wall in front of the door that nobody owns would outlive
every modify forever.

Two changes land with this correction:

1. **Applicability widened:** a door box with a planned LiteLLM adds
   `cloudflare_access` to the applicable set even with no OTP emails. The
   phase stays cheap (skips with zero side effects on a clean box), and
   because it sits LAST in `PHASE_ORDER`, a same-target modify resumes
   exactly that one phase from the existing checkpoint — the convergence
   needs no fold at all on this shape, and lands on pure noop after.
2. **Stale-app teardown:** when the door-owns-login oracle fires and the
   ledger names nothing, the teardown probes the domain; an app merely
   PRESENT there is deleted (Cloudflare cascades its policies) with a note
   saying it was not wizard-owned. The license to touch it is the hostname
   itself: DNS and tunnel ingress for the admin host are wizard-owned, and
   the directive's subject is that hostname's login. Owned teardown keeps
   its policy-then-app order; the unowned path deletes only what it finds
   on exactly that domain.

Pass ladder on the reference box after the correction: pass 1 (fold
shared_core) issued the row, rendered the GENERIC_* block (9 vars +
`AUTO_REDIRECT_UI_LOGIN_TO_SSO` inline, discovery-pinned endpoints), the
rolling task picked it up (first env probe raced the roll — inspect the
task, not just `docker exec` timing), and the clients document marked
`litellm_sso_shipped: true`. Pass 2 (resume, one phase) takes the stale
gate out. Pass 3 must answer pure noop.

### Correction 10, addendum (pass 3): the drift probe was oracle-blind — door boxes resumed the Access phase forever

Pass 2 converged the provider (stale gate gone, console gate adopted into the
ledger at `access-app:auth.openmerge.me`), and the checkpoint completed with
`cloudflare_access`. Pass 3 still refused pure noop: `resume
phases_to_run: ["cloudflare_access"]`, reason *"Preserved phase drift
detected"*. Cause: the drift validator's dry-run Access probe calls
`reconcile_cloudflare_access` WITHOUT `state_dir`, so on a door box the
shipped-SSO oracle reads False, the probe re-plans the litellm gate the box
no longer wants, and the action set says `create` — permanent drift, permanent
single-phase resume every pass. Fixed by threading `state_dir` through
`validate_preserved_phases` → `_validate_phase` → the probe (and the engine's
preserved-phase mirror); test-pinned that the probe now receives it. Box
answer owed: the next modify must finally read `"mode": "noop"`.

### Correction 11: the workspace tea lane minted at the wrong door — CLI auto-auth never landed

The directive that a person's workspace be born signed in to `tea` shipped in
the template's identity lane, but the box proved the last step dead: the
workspace's `/tmp/gitea-identity.log` records `gitea token mint refused
(HTTP 405); cli auto-auth skipped`, the binary is absent, and
`~/.config/tea/` never appears. Cause: the lane POSTs `/api/v1/users/tokens`
— the *app-token* family, 405 for this shape at Gitea 28.4 — while the
proven gitea-phase minter (and every working token in the stack) uses the
*username-scoped* route `POST /api/v1/users/{login}/tokens`, which 201s with
the raw secret in `sha1`. Fixed: the lane now mints through the username
door with **admin basic** (the deployer's login, whose password the gitea
phase pins every pass), so a person's personal-password drift can never
starve it; a 409 stale row is replaced **by name** (the route's delete key is
the name, and a raw token shows exactly once at creation). Box answer owed:
after a coder-phase push + workspace rebuild, `tea repos list` must work
with zero setup, and the operator's private-repo + team-collaborator battery
must go all green.

### Correction 12: no exposed endpoint keeps a Cloudflare gate — the console joins the door

Pass 2 adopted the operator-era Access app over `auth.openmerge.me` because
the doctrine then read "the console keeps its own Access app". The operator
has now overridden that clause by direct experience: walking the door, both
LiteLLM and Gitea (which correctly auto-forwards to Casdoor) presented the
Cloudflare one-time-PIN page *in front of* the identity system they were
supposed to be logging into — "we should not be using Cloudflare Access for
any of our endpoints here that we're exposing."

Doctrine, replacement clause: on a front-door box whose LiteLLM SSO has
actually shipped (same oracle as correction 10 — the gate only comes down
once the replacement login works), **every wizard-published hostname rides
Casdoor's own login; Access gates nothing**. The wizard-owned console app,
its policy, and the OTP provider come out on the next pass, ledger-riding
like the LiteLLM gate did (an unowned app merely present on a published
hostname still gets the stale-wall delete). Pre-door boxes keep the full
gate set — the OTP lane remains the lockout insurance *until* the door is
real, and Dokploy (excluded from the door by the original directive) remains
outside both.

Convergence pin: the drift probe's dry-run Access reconcile can now answer
`"applied"` — meaning a teardown is pending — and the preserved-phase
validator treats exactly that as drift, resuming the one phase. Without the
rule, correction 12's own gates would never come out on a same-code modify.

### Correction 13: the userinfo whitelist is case-sensitive Go field names — the door's claim pair was stripped to nothing

The operator's first real LiteLLM login rode the door but landed as `role=
internal_user_viewer, user_id=unknown`, and the DB gained a fifth row with
an empty user_id — the license wall, touched by the wizard's own smoke.
Reading Casdoor's `GetUserInfo` at the pin explained it: the response is
whitelisted by `application.tokenFields` with **case-sensitive Go field
names** — `"Name"`, `"Email"`, `"Groups"`. The seed shipped lowercase, so
the whitelist matched nothing and the userinfo answered bare `sub/iss/aud`.
Worse, the OIDC `name` claim is the DISPLAY name at this pin; the login
travels as `preferred_username`. So LiteLLM read an empty user-id, adopted
nobody, and minted a viewer ghost. Three changes land together:

- seed tokenFields → `["Name","Email","Groups"]` (the existing config-drift
  fixpoint propagates it to live app rows — no reseed ceremony);
- the LiteLLM claim pair → `preferred_username` + `email`;
- the workspace tea lane moves to the PUBLIC hostname (the compose DNS name
  produced `url: https://openmerge-me-gitea`, a hop that speaks neither TLS
  nor the credential store's key), and the duplicate-name mint now replaces
  on **400** — the username-scoped door's actual answer at Gitea 28.4, not
  the 409 the gitea phase documents.

Also measured on the way: writing junk into `application.scopes` turns
authorize itself into "Invalid scope" — the column validates the OIDC
scope-words and empty means the standard set. The seed does not send
`scopes` and never should. Coder never broke because it reads the full
`JWT`-format id_token, where tokenFields play no role.

Correction 13b (same day, box-measured): the tea release has **no versionless
download pointer** — assets carry the version (`tea-0.16.0-linux-amd64`), so
both guessed `/latest/...` routes 404'd and the workspace booted without the
CLI a second time. The lane now derives the newest linux-amd64 URL from
`gitea.com/api/v1/repos/gitea/tea/releases/latest` (self-upgrading) with the
full v0.16.0 URL as the fallback origin. The workspace token also moved to
`all:all` scopes: the minted narrower set (`write:repository`, `read:user`)
answered 403 on the first repo read-back — tea must read what it writes, and
the token is the user's own credential on the user's own workspace.

### Correction 14: the login weld is a DB row, not a browser page — Gitea 28.4 offers no CLI verb and the mobile link page is a dead loop

A provisioned account meeting its first federated login bounces to
`/user/link_account`, whose only affordance on mobile is a button that re-runs
the same unlinked flow forever (no password form renders), and the CLI has no
`link` verb at this pin (`admin auth` only adds/updates/deletes sources —
help-measured). Reading the pin's source settled the mechanism: an OIDC login
resolves a person by the `external_login_user` row keyed
`(external_id, login_source_id)`, and `external_id` is the Casdoor `sub` claim
— verbatim `"<org>/<login>"`, the same string the user row's `groups` column
already carries. So the wizard welds it directly in the shared-core Postgres:
`weld_casdoor_login_links(stack_name=...)` runs the roster of the Casdoor
organization through a guarded INSERT-SELECT (missing account or missing
source inserts nothing; composite PK + NOT EXISTS make reruns silent), called
from the gitea phase apply AND from the identity lane every timer cadence —
which is what makes NEW Casdoor users welded within minutes, no browser hoop,
admin included by construction. Verified end-to-end on the reference box the
night of 2026-12-10: three welded rows, and a headless Casdoor bounce landed
on the Gitea dashboard. Same-night lane fixes folded here: the workspace
token mints with Gitea's one and only full-access scope word, `all` (the
GitHub-flavored `all:all` is not a scope and 400s at the username-scoped
door), and the tea config switched to 0.16's `logins:` LIST schema — the
legacy `giteas:` map parses to zero logins there and every tea command
answered "no available login" (config.go at v0.16.0 is the contract).

### Correction 15: rung K ships the group contract — Gitea's map is nested JSON with exact claim strings, and both doors need their rows pre-created

The group-driven line implemented with every shape pinned from source at the
pins (Gitea v28.4.0 `services/auth/source/oauth2` + `cmd/admin_auth_oauth.go`,
LiteLLM v1.83.14 docs at the tag), and three contracts turned out sharper than
the workspec draft assumed:

- **The Gitea group-team map is one nested JSON string** —
  `{"<claim value>": {"<org>": ["<Team>"]}}` — passed whole to
  `--group-team-map`; claim arrays are matched **per element, exactly** (no
  slash-splitting), so the map key must be verbatim `"<org>/<name>"`, the same
  string the user row's `groups` column stores and the `groups` claim carries.
  A key of just `gitea` would sync nothing and warn silently.
- **Neither door auto-creates the row the claim names.** Gitea skips (warns)
  orgs or teams missing from the map, so the gitea phase ensures the
  `<stack>-shared` org and its `Members` write-authorized team through the
  provisioner token BEFORE the source lane flags them. LiteLLM skips unknown
  `team_id`s at auth time, so the shared-core identity lane pre-creates the
  team whose id IS the claim string (`"<org>/litellm"`, models from the live
  deployment roster) — `ensure_group_team` converges alias and model drift,
  and NEVER seeds members: the claim's job is the joining, the group's member
  list stays the single access truth.
- **Sync flags are pass-every-pass, not diff-once.** `update-oauth` applies a
  flag only when set, so the wizard re-sends `--group-claim-name`,
  `--group-team-map`, and `--group-team-map-removal` (the explicit take-away
  half — logins re-assert AND revoke team membership) on every pass;
  convergence by repetition, no state to lose.
- **Members land at creation only.** The seed creates each purpose group with
  the deployer + declared collaborators written through the `columns=Groups`
  lane on that first pass and afterwards converges only the human label
  (`displayName`) — a deliberate removal in the console is permanent truth and
  survives the 5-minute timer, which is what makes "remove yourself to
  disable it" real. Group writes ride `/api/get-group`, `/api/add-group`, and
  the query-id-keyed `/api/update-group?id=<org>/<name>` family (update
  mirrors the measured org/app shape; the box re-verifies on first deploy).
- **Coder is the documented tier exception**: group→role sync is Premium at
  the pin, so the account remains the unit of workspace access — stated in
  the workspec, not silently skipped.

The renderer's `litellm_jwtauth` block (`team_ids_jwt_field: groups`) emits
only when `GENERIC_CLIENT_ID` is in the env, keeping pre-door stacks on
plain sk- auth; sk- keys are unaffected either way because the JWT lane only
claims bearer tokens it can parse. Two verdicts ride the next box deploy and
land in the workspec's §K table: the exact claim strings on a first live
login, and whether jwtauth team-binding fires on browser SSO sessions or only
API-JWT calls at this pin.

### Correction 16: the jwtauth block has no `enabled` member — the docs-era shape crash-looped the proxy at the pin

From-zero pass 4 (the first cold install with rung K aboard) died in
`shared_core` readiness: LiteLLM restart-looped on
`ValueError: Invalid arguments provided: enabled` — at v1.83.14 the block is
splatted into `LiteLLM_JWTAuth(**general_settings["litellm_jwtauth"])`, whose
constructor rejects unknown members, so any extra key inside the dict is a
**startup** failure, not an ignored field. The pin's canonical shape is the
sibling flag `general_settings.enable_jwt_auth: true` plus a parameter-only
`litellm_jwtauth` dict; pass 4's traceback also proved the startup initializer
fires on the dict's mere presence. The renderer now emits exactly that pair
(correction 15's prose survives; this fixes the member inside the block). The
lesson generalizes: for any pin whose config lands as `**kwargs` into a
validating constructor, "documented example" is a hypothesis and the first
cold boot is the verdict — which is precisely what the from-zero loop is for.

### Correction 17: `enable_jwt_auth` is free-tier poison — the dict rides as intent, the flag waits for a license

From-zero pass 5 measured what correction 16's fix unmasked: with
`general_settings.enable_jwt_auth: true` the v1.83.14 **free-tier** proxy
answers every admin-API request — even a master-key `key/list` — with 401
`"JWT Auth is an enterprise only feature"`. The second cold install died at
`shared_core` readiness on exactly that wall, while the first install had
sailed past it only because the casdoor client row (and thus the render gate)
did not exist yet on that pass. Decision: the renderer emits the
parameter-only `litellm_jwtauth` dict and NO sibling flag. The wizard's group
lane still pre-creates the `<org>/litellm` team and names the claim field, so
the day a `LITELLM_LICENSE` lands the enforcement is one key away; until
then, LiteLLM access control stays on the lanes the free tier honors (the
model-access roster and per-user virtual keys). The §K enforcement row is
re-told accordingly: deferred, not failed.

### Correction 18: Gitea's team POST is strict-binding — a stray user-option field is a 400, not an ignore

Pass 5 created the access organization cleanly but the paired team POST
answered HTTP 400: Gitea's JSON binding rejects unknown fields, and the
payload carried `can_create_repositories` — a user-option field that is not
on the team option. The payload is now the canonical quartet (`name`,
`description`, `authorize`, `includes_all_repositories`) and the failure note
receipts the first 160 chars of the response body, so the next proof reads
the reason off the install output instead of a box visit. Adjacent
measurement: the pass-5 "user does not exist" collaborator 422s were not a
lane bug — the reference env simply never declared
`CODER_COLLABORATOR_PASSWORD_*`, so the (unit-tested) carry-in had nothing
to seed. The env now declares the two loop users; pass 6 is the box verdict.

### Correction 18 addendum (same day, from-zero pass 6): the body named the real field

Pass 6's receipted failure body read `"no permission specified"` — and the
pinned source (modules/structs/org_team.go, CreateTeamOption) settles it:
the access level is spelled **`permission`** at v28.4.0; the older
`authorize` key is simply unknown to this option, and unknown fields are
**silently ignored** (so the pass-4 payload's `can_create_repositories` was
innocent — the correction's strict-binding guess was wrong, the diagnosis
lane is what the note exists for). The payload now posts the v28.4 quartet:
`name`, `description`, `permission: "write"`, `includes_all_repositories`.

### Correction 19 (2026-12-11, pass-6 §K verdicts): two pin facts the lane evidence pinned down

- **Gitea v28.4.0's DB layout moved the org model:** there is no
  `organization` table — an org is a `"user"` row with `type=1` (members
  table `org_user`), `team.org_id` points at that user row, and the display
  column is `user.name` (no `username`). Any read-side membership query
  written against the pre-refactor schema silently returns nothing; the §K
  verdict harness now speaks the new shape.
- **The door's human entry point is `/login/<organization>`, not `/login`:**
  on the built-in portal the form defaults to the built-in org and answers
  `user-not-found (built-in/<name>)` for member accounts (the response body
  itself names the org path). Service bounces always carry the org, so only
  the *typed* URL differs — README and studio now use the org-scoped page.

With that, the §K verdict table closed green on the reference box: claim
strings carry (Gitea synced the deployer into the mapped team at first
login — the sync is the claim proof); group rows, display names, and member
rosters all read back ok; the LiteLLM claim-named team row exists with the
dict-only render booting clean (enforcement row stays DEFERRED with the
license, correction 17).

### Correction 20 (2026-12-11, walkthrough shoot): Casdoor signs `sub` from the stored user id — weld on the column, not the formula

The §K close's weld claim was too broad as written: the formula-keyed weld
looked green because every row it ever welded had arrived through the
wizard's seed, which pins the person row's `id` to `"<org>/<login>"`
(`_desired_person`). Casdoor at v4.35.0 signs the OIDC `sub` claim from
exactly that stored `id` column, and `AddUser` — the console's Add-user
path, and any raw `/api/add-user` POST whose body omits `id`, which is what
the capture prop (and any human operator) does — mints a random UUID for the
row (`GenerateIdForNewUser` in object/user.go). A console-created person
therefore carries a UUID subject, the formula-keyed weld misses them, and
their first Gitea login lands in the `/user/link_account` dead loop. Box
receipts from the walkthrough fix: the prop row's stored id read
`30e1fee7-…` while weld rows inserted under both `<org>/<login>` and
`<login>` missed the callback lookup the whole time — `sub` was the UUID.

Two rules come out of it —

- **Weld on the stored id.** `weld_casdoor_login_links` now reads
  `coalesce(id,'')||name||email` from the casdoor `"user"` table and inserts
  a weld row for EVERY candidate shape (stored id and the formula, deduped):
  seeded users see one row, console users get the row that resolves their
  first login.
- **The id is born fixed.** `update-user` with `columns=Id` answers
  `"The ID is immutable."` (receipted; the localized `The %s is immutable.`
  template), so no rename lane exists — re-welding the actual subject is the
  repair, which is exactly what the rule above provides. Creators that want
  the formula shape (wizard seed, capture prop) must send `id` plus
  `emailVerified: true` at add-user time; the prop's repair lane now only
  lifts `emailVerified`.

Adjacent door-fill fact from the same shoot (it belongs here, nowhere
else): Casdoor auto-prefixes the entered username on EVERY page that already
knows the org — the OIDC `/login/oauth/authorize` page and
`/login/<organization>` alike — so a qualified `<org>/<user>` there submits
`<org>/<org>/<user>` and answers `user-not-found`. Only the bare `/login`
portal needs the qualification. Studio rule: always fill the PLAIN login
name and never sign in at the bare portal (the casdoor lane goes to
`/login/<org>` for the same reason).

Same-shoot addendum, the entitlement half of the walkthrough: the prop row
starts creation-only (rung K), and the two-person FileX act proves what
happens when the gate group arrives LATE. Without `team` membership the
person's workspace S3 key cannot write `Shared` — and the error envelope
misleads: rclone reads the missing grant as a missing bucket, and FileX
answers the auto-CreatedBucket with `403 AccessDenied: buckets map to filex
storages and are created by an administrator, not over S3` (v4-pin, box
receipted 09:42/47/52 retries every 5 min). Joining `<org>/team` in Casdoor
is the one checkbox: the identity pass syncs the group membership on its
next tick and the same uploads land as versions. The capture prop therefore
joins the gate group as the FINAL seed step (after the creation-only row
shot), and the studio's fixture lane documents the retry-wait: the vfs cache
heals by itself, the mount needs no restart.

### Correction 21 (2026-12-11): the login-type conversion is a DB lane, not
### a browser errand — and the deferral was the whole bug

The reported live failure: the Coder login page still showed the
email/password form next to the Casdoor button, and using the button
answered an error. Box-measured: the owner's coder row still carried
`login_type=password`, `GET /api/v2/users/authmethods` still answered
`password.enabled=true`, and the compose never carried
`CODER_DISABLE_PASSWORD_AUTH`. So the form had not *reverted* — it had
never been removed: the deferral (correction 5's doctrine) lifted only when
the token document read `owner_login_type=oidc`, and that flip had been
designed as a one-time *human browser* step nobody had taken. The honest
verdict on the earlier "it worked" claim: the studio capture fell back to
the local password form when the door landed on the still-open login page,
so the evidence photographed the deferral, not the weld.

What the pin actually offers (all box- or source-measured at v2.40.1,
receipted against the tag):

- `GET /api/v2/users/{user}/login-type` is the whole route — `PATCH` and
  `PUT` on it both answer 405. There is no admin write.
- `coder users` has no `update` subcommand; the CLI cannot convert either.
- The only server-side conversion is `POST /api/v2/users/{user}/convert-login`
  with `{to_type, password}` (`userauth.go` `postConvertLoginType`): it
  issues an OAuth state JWT (`oidc_convert_state`) and *completes only by
  riding that state through the OIDC callback* — a browser two-step, not a
  headless call. Its completion write is `db.UpdateUserLoginType`: a
  system-restricted `UPDATE users SET login_type = 'oidc'` that leaves the
  password hash in place.

The wizard therefore performs that write itself. `_convert_coder_door_login_types`
runs one batched `UPDATE users ... SET login_type='oidc' ... WHERE
login_type='password' AND (username OR email matches the casdoor roster)`
against `<stack_underscored>_coder` through the shared-postgres container —
the identical psql channel the Gitea weld rides (`_weld_psql`), matching on
username *or* email so a JIT row and a legacy row converge the same way,
people outside the org untouched. In the coder pass it runs after the token
mint and before the re-apply decision; `_refresh_coder_token_login_type`
then re-reads `/users/me` and mirrors the live answer onto the document, so
the deferral lifts from the rows' real state and the same-pass re-apply
ships `CODER_DISABLE_PASSWORD_AUTH` — install and upgrade both land welded
in one pass. The password-align lane now reads the row's login type from
`GET /api/v2/users` and spares non-`password` rows (their probe 401s
"Incorrect login type" forever, and a lane that read that as drift would
re-PUT a dead hash every pass). And the lock the user asked for is the
cadence itself: `sync_stack_identities` — the five-minute timer — runs the
same conversion, so a row that ever drifts back to `password` re-converts
within one tick and the next coder pass re-welds the form away.

Fail-safe shape unchanged: no shared-postgres container, no coder database,
or an unreadable `/users/me` yields honest notes and keeps the password
form *visible* — the deferral errs toward the human being able to log in,
never toward trapping them. The correction-5 sentence "convert in a browser
once" is superseded here, its reasoning (flag-before-conversion traps the
owner; callback-before-conversion bounces) stands.

Same-deploy addendum, the race the shipping pass taught (2026-12-11): the
first correction-21 `modify --force-phase coder` reached the re-apply, the
compose really changed, Dokploy rolled the service asynchronously — and the
pass died one lane later at the hermes-secrets upsert, whose in-container
CLI exec landed on the dying task and reported an *empty* stderr
("Unable to Coder sync secret 'hermes-model':"). `/healthz` rode the old
task, so the bootstrap wait proved nothing about the new one. The lane now
gates the shipping pass on the capability door itself:
`_wait_for_password_door_welded` polls `GET /users/authmethods` until the
RUNNING server answers `password.enabled=false` — old task true, welded
task false, misses read as true — and raises rather than building on a
half-welded server. The studio mirror of the same lesson: under
`CASDOOR_FRONT_DOOR` the coder capture lane refuses the password-form
fallback outright (that silent fallback is exactly what photographed the
un-converted page for weeks and called it green).

Receipt from the same deploy, lane hygiene: psql answers the batched
`UPDATE ... RETURNING` with its affected-count command tag on its own line,
so the converged third pass initially noted a converted login named
'update 0'. Coder usernames never carry spaces; the lane now drops
`<verb> <count>` lines. The weld notes otherwise behaved exactly as
designed: the shipping pass converted the owner's row (its note rode the
crashed output), the gated second pass answered "every roster identity
already linked" and synced the secrets lanes clean.

Fresh-install addendum (2026-12-11, `proof --fresh` on the reference box):
the cold run died in the coder phase — "the wizard's Coder API token is
gone on the server side and the password lane to re-mint it failed ()",
empty parens because `_CoderHTTPError` carried only a keyword status and
the 403 body was empty. The trace named a real hole in correction 21:
`_federated_oidc_values` deferred the flag on the *document's*
`owner_login_type`, but a document is a file and a weld is a server fact.
`destroy-data` rebuilt Coder's database under a state directory that
survived, so a stale owner-oidc + shipped claim rendered
`CODER_DISABLE_PASSWORD_AUTH` into the NEW server's first apply: the box
booted welded, the stale token 401ed, and the password lane to re-mint
died on the very door the flag had just closed — no lane in, no token,
self-locked. The deferral now live-verifies the shipped claim against the
unauthenticated capability door (`_coder_password_auth_enabled`): a claim
the running server does not honor is dropped for that render and cleared
from the document, so the pass re-mints over the open password door, the
conversion re-runs, and the same-pass re-apply re-earns the weld — one
pass, both cold and warm. The re-apply's shipping decision is computed
BEFORE the apply (a post-apply re-check would probe mid-roll, read the
old task as un-welded, and clear the claim just written — churning an
extra redeploy every pass forever). `_CoderHTTPError` messages now always
name the status and any server detail, so the next empty-body 403
diagnoses itself. Two regression tests pin both faces: a stale claim
strips and self-clears, a live-confirmed weld keeps the noop.

Settle addendum (2026-12-11, fourth proof pass on the reference box): the
from-zero install finally converted, re-applied, marked the document, and
passed the weld gate — and the door-verify still found the password form
back. The box's own records told why: the compose update is *queued*
async in Dokploy (standalone-compose deploys, one job per update), and the
FIRST apply's job — packaging, still running — landed ~40 seconds after
the welded one and re-opened the door, while Dokploy's stored content
correctly carried the flag (DB row welded, on-disk compose one revision
behind, running container un-welded). A single flip at the capability
door is therefore not "shipped"; it is "shipped until the queue drains".
The gate now holds a settle window: after the first disabled answer the
door must stay welded for 90s straight; a flip back re-runs a deploy of
the STORED content (bounded re-arms — the content already carries the
flag, the repair is order, not payload) and the window restarts; a
regress with a spent budget fails the pass loudly. Two tests pin the
trailing-deploy survival and the spent-budget raise.

Reorder addendum (2026-12-11, same box, the repair pass): the settle window
shipped one build too eager — `door_shipping` was computed BEFORE the owed
check, and on the stale-claim path the owed check's own render is exactly
what live-verifies and strips the flag; the decision then read "not
shipping" and skipped the settle gate on precisely the pass that re-welds.
(The repair pass welded for real at 20:18Z — deploy log, container env,
`password.enabled=false` — with the gate sitting it out, proving the order
wrong by omission.) The decision now evaluates AFTER the owed check, where
the cleared claim makes the render honest, and the gate reports its
re-arms back into the pass notes — telemetry the fifth pass will have to
answer for: the install's gate window observed 90s of `enabled:false`
while no deploy log, no stored content, and no container env carried the
flag anywhere in that window. The next cold proof either re-creates that
anomaly with receipts attached or can't produce it at all.

Run-7 addendum (2026-12-11, seventh cold proof — the form stayed open on a
GREEN install): the settle-window theory was incomplete, and the box kept
the receipt. The state directory survived a force-killed teardown, so the
coder phase began riding the DEAD stored token (the liveness probe hit the
still-booting server, returned transient, and the ladder rides on transient
by design); the re-mint that followed recorded `minted = document is None`
— False, because a document existed, from a server that no longer did; and
the owed check's own render live-rejected the stale shipped claim, so the
strip and the strip's absence-of-flag answer landed in the same breath the
check asked the question. The block never entered, the conversion note
printed anyway (pssql needs no token), and the pass reported healthy with
the password form open. Three fixes, one commit: the owed check re-renders
once after a missing flag — a claim IT cleared leaves the flag on the next
render and the debt survives the render that paid the interest; a pass that
flipped rows latches (`_door_rows_converted`), because the DB flip is the
stronger fact over the document's claim, which the box showed can lag by a
pass when the mint rode in through the password lane; and the secrets exec
lane re-resolves the container and retries on `is not running` — the eighth
receipt (repair pass 2): the settle gate verified the weld, then Dokploy
swapped the task container between the name resolution and the exec, and
an otherwise-converged pass exited 1. The repair pass 2 deploy (20:58:49Z
log, container env flag, `password.enabled=false`) proves the block itself
fires the moment the claim reads false — which is exactly what the fixed
cold-install path now guarantees within the installing pass.

### Correction 22 (2026-12-11, proof run 8): the cold install creates the
### coder compose *in-process* — the weld re-apply must re-push a render that
### changed after the create

The run-7 replay found its compose already in Dokploy's listing. A true cold
install (fully rebuilt box) instead creates the service inside the installing
process, and that create-time render is un-welded BY DEFINITION: the
deferral holds `CODER_DISABLE_PASSWORD_AUTH` back until the token document
exists, and at create time none does. The in-process guard in
`_apply_compose_render` treated every later apply call as a repeat of the
create and returned early, which swallowed the re-apply entirely: the pass
marked `password_door_shipped` on a flagless compose (the mark writes
whenever the fresh render *would* carry the flag, even if the push it
followed was skipped), then the weld gate waited 600 s on a server that was
never restarted, and the install died in the coder phase with the password
form wide open. The corrective `modify` fell into the same hole from the
other side: the pass's first noop-guard push returned `applied`, which sets
the in-process marker mid-pass, so the weld re-apply early-returned again —
the deploy landed (a second coder deploy log) but carried the un-flagged
render the guard had just pushed, and the stored compose never gained the
line the run-3-era boxes always had.

The fix, same commit as this correction: the backend records the exact
render its last in-process push delivered, and the guard keeps short-circuit
only while the new render is byte-identical to it; a render that gained the
flag after the create re-pushes inside the installing pass and the claim
lands behind a real deploy. The locator-FOUND path (modify on a box Dokploy
already hosts) keeps the checkpointed noop-guard lane untouched — Dokploy's
stored text carries its own decorations, so render equivalence cannot decide
that lane's noop. The regression test replays run 8 end to end: create
un-welded, mint + conversion mid-pass, and the LAST compose update Dokploy
receives carries the weld with the shipped claim behind it.

Teardown telemetry from the same cycle (0006): the attempt-1 uninstall died
on residual 1022s — the fourth measurement of the ~15-min force-kill
expiry — and the cooldown retry converged in 12.2 s, the third same-day
sub-minute confirmation of the ledger-retry doctrine.

### Addendum (2026-12-12, third-gen rebuild): the gate stands between install and first modify

A full-lifecycle night — cold install from a zero-state box, destroy-data
uninstall, modify — measured the two-pass converge's window from the fresh
side. The install's `cloudflare_access` phase creates the Access app + OTP
policy over the door hostname exactly as correction 10 predicts (the SSO
oracle is false at plan time — the block has not shipped into the compose
yet), and no later pass runs in the same invocation, so the gate stays UP
on the just-installed box: a brand-new browser context hitting any
door-backed surface bounces at `*.cloudflareaccess.com`'s email-OTP
challenge, and a headless lane has no mailbox. The nightly gallery seed met
exactly that wall.

The remediation is the designed lane, not manual Cloudflare surgery: the
next `modify` — the remote helper forwards `--force-phase
cloudflare_access` for a targeted pass — runs with the oracle now true and
the wizard takes its own gate down: app and policy over the door and the
admin hostnames, plus the wizard-owned OTP provider (policy-then-app, the
ledger-scoped correction 10 lane). All five removals reported in the pass
receipt, independently verified absent on the operator CLI lane afterward.

Corollary for operator runbooks: any door-backed automation that drives a
fresh browser context must run after the first post-install modify, or it
is testing the Access wall, not the door.

### Addendum (2026-12-12, closing the optional-app roster): Matrix, Headscale, and Moodle take their app rows; DocuSeal is the measured gap

Operator directive: every optional app gets the door. The three that could
speak OIDC now do; the one that could not is recorded honestly.

- **Matrix (Synapse)** federates through the docker env-override lane
  (`SYNAPSE_<PATH>` replaces the same-named yaml key — no rendered
  homeserver.yaml to diff), the callback pinned to Synapse's fixed
  `/_synapse/oidc/callback`, `claims.user_id = preferred_username` so the
  door's login name IS the MXID localpart (the one-ID doctrine, rung F
  style), `bypass_confirmation: true` (the door is the sole identity
  source; there is nothing to confirm linking against), and
  `disable_password_login` under the front door. The exchange endpoints
  reuse the correction-13-verified `/api`-prefixed spellings; the plausible
  `/login/oauth/token` answers are the SPA shell at HTTP 200 and are NOT
  used. Synapse stays `matrixdotorg/synapse:latest` (no pin yet — see
  pending).
- **Headscale** federates through its first-class `oidc:` config, rendered
  as `HEADSCALE_OIDC_*` env overrides (single-underscore nesting per the
  headscale env docs; box to measure), callback `oidc.redirect_uri` =
  `<public>/oidc/2.4.0/callback` (the versioned route literal from the
  docs), `map_users_by_claims_claim: preferred_username` +
  `map_users_from_id_token: true` (claim read from the signed id_token, no
  userinfo round trip), `except_attrs: true` so a first-time door identity
  registers a node instead of bouncing on a not-yet-existing ACL, and
  `disable_regular_user_access` under the front door (the pre-shared
  OIDC_KEY lane stops answering; the CLI rides the socket and the admin API
  key, untouched).
- **Moodle** carries NO compose env — measured (MOODLE_405_STABLE source):
  OAuth2 issuer provisioning has **no admin CLI and no webservice**; the
  rows ARE the API: `mdl_oauth2_issuer` (no JSON columns — the
  `endpoints`-JSON layout is the never-shipped MDL-39593 proposal), one
  `mdl_oauth2_endpoint` row per `<type>_endpoint`, and
  `mdl_oauth2_user_field_mapping` (externalfield matched against the
  USERINFO response only; id_token claims are never read — MDL-75039 open).
  The callback is `/admin/oauth2callback.php` (OAuth2::callback_url; the
  plausible `/auth/oauth2/callback.php` 404s on every branch 3.4→5.3).
  The pack lane writes the rows over the same psql-on-shared-postgres weld
  the coder login-type conversion uses: guarded insert + converge update
  (server-wins on the credential pair), `requireconfirmation=0` (silent
  email-link / instant confirmed account, no SMTP round),
  `showonloginpage=2` (LOGINONLY) + `loginpagename` "Sign in with Casdoor",
  append-only `$CFG->auth` update, and `showloginform=0` under the front
  door (break-glass one `cfg.php` away). The lane is a loud-note
  fail-open, not a failed pass — the password lane still works and the next
  pass retries.
- **DocuSeal is the roster's measured gap.** The free `docuseal/docuseal`
  image (v3.4.2) ships **no omniauth and no ruby-saml gem** — SSO is not
  disabled, it is absent; the login view's SSO partial is a 0-byte file.
  SAML arrives only with the private Pro image (`ee.docuseal.com`, license
  server over 443), configured UI-only (encrypted `saml_configs` DB row,
  no env, no API, no user endpoints), with matching by pre-existing email.
  The free feature request (docusealco/docuseal#436) is open with no
  maintainer commitment. DocuSeal keeps local password auth; the optional
  Cloudflare Access gate is the practical free front. No `app-docuseal` row
  is seeded (the seed emits rows only for surfaces that can consume them).

Box-verification checklist (reference box, same night): `PACKS` gains
`headscale,matrix,moodle`; one `modify` converges — expect app-matrix /
app-headscale / app-moodle rows in the portal, three recomposed composes,
the Moodle issuer SQL applied (login page button renders; `showloginform`
follows the flag), Synapse answering `/_synapse/oidc/auth` with a door
redirect, and Headscale 302ing its callback path to the door. Screenshots
land with the gallery refresh.

#### Box receipt, first roster pass (2026-12-12, partial)

The pass cleared the preflight that had rejected the same env an hour
earlier (declared `HOST_MEMORY_GB`; see ADR 0028) and converged
headscale — container up, phase green. Matrix deployed and then
**crash-looped**, and its first real boot measured a compose-lane trap
no fixture had caught: Dokploy's compose deployment **tokenizes a
string-form `command:` into argv**, so the Synapse container received
`sh -c 'if'` with the rest of the migrate-config guard as positional
arguments, and dash died on a bare `if` — `Syntax error: end of file
unexpected (expecting "then")`, exit 2, restart loop, health check
rightly failing. The renderer now ships the guard as a single-element
flow list (`command: ['if …; then …; fi && exec /start.py']`), keeping
the whole script in one argv slot; pinned by unit test with the trap
documented at the call site. The pass also measured a **second, subtler
defect**: the headscale and matrix composes deployed WITHOUT their OIDC
blocks although the seed had issued all seven clients minutes earlier.
The five pack twins re-read `casdoor-clients.json` at render time only
`if not self._oidc_env` — but on an already-seeded box the build-time
snapshot is non-empty (it carries coder/gitea/filex rows) yet lacks the
NEWLY enabled surface, so the guard never fired and the door silently
dropped from the render. All five twins now re-read the seed document on
EVERY render and let it win, with the snapshot as fallback only while
the document carries nothing for the surface (injected values in unit
tests keep standing); pinned by regression tests on two twins. A **third
defect** surfaced on the relaunch: even with both fixes aboard, the pass
still did not touch the deployed compose — the reconcilers'
`reuse_owned` branch was get-and-validate only, a pre-ADR-0020 shape
from when a compose never changed after creation. Both matrix and
headscale reconcilers now converge on reuse: every reconcile re-applies
the service through the backend, where the compose-noop guard keeps
steady state at a hash check plus a container look and redeploys exactly
when the rendered bytes (or the container) moved — the same call their
own `reuse_existing` branches already make. The flip turns three
previously-zero-create test doctrine lines into positive assertions.
And the onion had a **fourth layer**: with the re-apply finally in place,
a box-side probe rendered the SAME doorless compose the box had — the
gitea front-door branch ends in `return values` (to keep the inert nine
off the wire), and the roster commit appended the matrix and headscale
blocks BELOW it, so under `CASDOOR_FRONT_DOOR=1` every surface federated
after gitea was silently dead code — the true root of the doorless
composes, and the reason headscale's roster-4 redeploy still shipped
without its OIDC env. The early return became an if/else fall-through;
the regression test calls the chokepoint with FOUR surfaces enabled at
once under the front door, because the file's established
single-pack-per-call test culture is exactly what hid an ordering bug.
(Moodle's issuer lane reads the seed document directly and was never in
this path's line of fire.)
The moodle phase never ran (the pass
aborted at matrix); the relaunch carries the fix. Headscale's door
callback and the full portal re-shoot stay open on the checklist until
the green pass lands.

Roster-5 box receipts, second entry (defect five — INVENTED PRODUCT
SURFACES; the directive that caught it: research docs before fixing).
The fall-through fix shipped and the box pass finally proved half the
theory — headscale REDEPLOYED with its door env (deployment row
20:27:44Z, eight `HEADSCALE_OIDC_*` keys live in the container) — yet
`/oidc/2.4.0/callback` answered 404 and Matrix stayed doorless AGAIN.
Four parallel doc-research passes (element-hq/synapse, juanfont/
headscale, casdoor, dokploy, all source-verified at the shipped tags)
found the real failure class, under all of our assumptions:

- **Synapse has no env-config lane.** The official image consumes a
  fixed env allowlist; `SYNAPSE_<PATH>` overrides never existed (the
  env-driven mode was deprecated v1.1.0 and REMOVED v1.11.0, 2020),
  unknown `SYNAPSE_*` vars are silently ignored, and
  `disable_password_login` names no option at all (the real key is
  `password_config.enabled`). Worse: the image ENTRYPOINT is
  `/start.py` with no shell, and the COMPOSE SPEC (not Dokploy) shell-
  lexes string commands — so even the fixed `command:` needed an
  explicit `entrypoint: ["sh","-c"]`. The door now rides the ONLY
  supported lane: the boot script generates the base config, rewrites
  a wizard-rendered drop-in from container env (secrets included, via
  `$` expansion — the compose text stays secret-clean), and Synapse
  runs over both `--config-path`s (documented shallow merge). The
  provider block also moved to the CURRENT mapping module
  (`JinjaOidcMappingProvider` templates; `claims:` is dead config at
  the pin) and forces `user_profile_method: userinfo_endpoint` — with
  `openid` in scopes Synapse maps id_token-only, and Casdoor's default
  JWT format names the login `name` there; `/api/userinfo` is where
  `preferred_username` natively lives.
- **Seven of eight Headscale keys were phantoms.** At v0.29.8 the real
  viper surface is issuer/client_id/client_secret (+ `scope` SINGULAR
  — and env lists are SPACE-separated: viper→cast splits on whitespace,
  a JSON array arrives as one bogus element). `oidc.enabled` never
  existed (issuer presence enables the provider);
  `map_users_by_claims_claim` never existed (users have keyed on
  iss+sub since 0.15, username comes from `preferred_username`
  natively); `except_attrs` died with 0.16; `disable_regular_user_access`
  never lived anywhere — the front-door gate is `oidc.allowed_domains`.
  The callback has been UNVERSIONED `/oidc/callback` since the feature
  shipped (2021) — `/oidc/2.4.0/callback` was our own artifact (headscale
  versions are 0.x), and the measured 400 on the bare GET is the
  documented missing-code/state route-live signature. Two real traps
  also surfaced: `email_verified_required` defaults TRUE and Casdoor
  only flips `emailVerified` after a code verification (casdoor#2568),
  so the render ships it false until the SMTP batch; and userinfo
  omits `email_verified` entirely when false.
- **Dokploy has no dedupe to blame.** `compose.update` is an
  unconditional DB write; every deploy/redeploy call always creates a
  deployment row (in-memory FIFO queue, no content hash anywhere) — so
  the silent Matrix pass means the calls never fired for that app, and
  the string→argv tokenization is compose-spec behavior reproduced
  identically on plain `docker compose`.
- **Casdoor's side verified clean**: the three pinned endpoints match
  the discovery doc, nonce IS echoed (Synapse's authlib check passes),
  `tokenFields` title-case spellings are the userinfo whitelist, and
  the seed's `responseTypes` row is inert at v4 (grantTypes replaced it;
  ours passes).

Doctrine correction that follows: the roster's contract tests pinned
OUR constants against OUR catalog — self-consistent fiction passed.
Every product-surface assertion in the new tests cites the product's
source or docs (tagged versions), and both images are now PINNED —
matrixdotorg/synapse:v1.167.0, headscale/headscale:v0.29.8 (Docker Hub
tag 200-probes at writing time) — because the entire defect class was
behavior the docs pinned to a version we claimed to follow while
running `:latest`.
Roster-6 box receipts (defect six — the re-apply the cache ate). Roster6
finally proved the reconciler doctrine landed — the DB received NOTHING
for matrix again while headscale redeployed at 21:32:44Z with the REAL
key set live in the container (inspect-measured: issuer, singular scope,
email-verified false, PKCE, allowed-domains, server_url) and the pinned
v0.29.8 image. The matrix asymmetry was NOT the reconciler: both reuse
branches call `create_service`, the guard's stored hash (pre-door,
4-env-spec) could not match the new render, and verification fails on a
Restarting container — every documented input said APPLY. The culprit
was one line inside the backend: `_find_compose_locator` parks a merely
FOUND locator in `_applied_locator`, and `_ensure_compose_applied`
short-circuited on the locator ALONE. The reconciler resolves
persistent-data before the service, and the data lookup pollutes the
cache, so every matrix re-apply after the original create was swallowed
in-process — the DB compose has been frozen at its create-time bytes
since 16:23Z while three passes dutifully reported health failures.
Coder's lane had learned this exact lesson on proof run 8 (its comment
still says so: the short-circuit must gate on `_created_in_process`,
"THIS process applied it"), and the filex/gitea/moodle/seaweedfs/
docuseal lanes all carry the `and self._created_in_process` condition —
but the matrix template was cut before the lesson propagated, and head-
scale/cloudflared survive only because their `_ensure` never short-circuits
on the cache at all. Fix: matrix's short-circuit now mirrors the family
(`and self._created_in_process`), with a regression test that replays the
reconciler's EXACT order (data lookup → data create → service create) —
the pre-existing test called `create_service` first with a clean cache
and could never have seen it, the fifth defect's same self-consistent-
fiction signature. A force-phase matrix pass carries the fix.

Roster-7 box receipts (defect seven — compose ate my dollars). The cache
fix landed and the box finally REDEPLOYED matrix (rows 22:40:51Z + a
CLI-minted retry at 01:02Z — the first redeploy hit a stale-libnetwork
attach race, a plain retry converged, Dokploy's queue doc says nothing
else could dedupe it), Synapse v1.167.0 booted our lane, the drop-in
appeared in /data, and two config errors remained, both one measure from
product truth: `oidc_providers.<item 0>: 'idp_name' is a required
property` (we shipped idp_id and skipped the sibling REQUIRED label),
and `Config is missing macaroon_secret_key` — whose cause generalizes:
**compose-spec interpolation runs on EVERY service value, command
included.** Our boot script's bare `$POSTGRES_USER` was interpolated by
compose at deploy time against the PROJECT env context (where the wizard
payload defines only the CASDOOR pair) — unset names arrived as EMPTY
STRINGS before the shell ever ran. Dokploy doubles `$` to `$$` in its
own injected labels for exactly this reason; our command lane now does
the same, so `$` reaches the BOOT shell (whose env provably carries every
name — inspect-measured) and no secret value can leak into the on-disk
compose by interpolation. Doctrine, third time: the compose file is not
static data — anything in it that looks like `${VAR}`/`$VAR` is a live
reference, and the only literal is `$$`. The CLI hygiene measured on the
retry (rides ADR 0027's lane): compose verbs take camelCase flags
(`--composeId`), `--json` rides LAST, the minted key returns top-level
`key` with NO `dt_` prefix at the pinned CLI, org rides under
`metadata.organizationId`, and the on-host API lane is
`http://127.0.0.1:3000` (TLS to the edge fails SAN verification, not
worth a flag). Operator hygiene: the retry minted five throwaway API
keys (rate-limit disabled, ids captured where printed); the key list is
session-cookie-only, so delete the strays from the Dokploy UI at leisure.

Roster-8 box receipts (defect eight — the gate was the lie, three
layers). The $$ fix reached the box (deployment row 01:09:49Z) and the
pass REPORTED MATRIX HEALTHY — while Synapse was crash-looping. Layers,
in the order the box peeled them: (1) the phase gate's fast path is
`_docker_container_is_up`, and a crash-looper flips through `Up (health:
starting)` between restart attempts — the blip was the pass; the gate is
now the served endpoint or Docker's own `(healthy)` verdict, with a
180-second first-boot grace (Synapse prepares the schema before it
binds); `_docker_container_is_up` survives ONLY where a moved container
should force a re-apply (the noop guard's look), never as health. (2)
The healthcheck baked into our compose ran `wget` — the slim image ships
neither wget nor curl (exit 127 in the health log); it rides python3
now, the one interpreter the image guarantees. (3) The real crash was
`psycopg2: could not translate host name openmerge-me-shared-postgres`
— our door-era render had silently dropped what every DB-consuming
pack's render ships: the external `shared` overlay join (gitea's
compose is the pattern of record: `networks: [default,
dokploy-network, shared]` + top-level externals, name
`{stack}-shared`), where the shared-core postgres answers at that
alias. The matrix render never had the join from birth — every earlier
pass was too busy crash-looping on something shallower to discover it,
and the blip-gate kept even that pass from ever being RED. (4) With the
route question probed straight: matrix's compose carries ZERO traefik
labels, git-blame-verified from initial import — every matrix URL ever
asked answered Traefik's bare 404 because no router was ever declared,
and the blip-gate never probed the endpoint to find out. The render now
ships the headscale pattern of record verbatim (websecure entrypoint,
Host rule, tls, loadbalancer port 8008). Doctrine: a health gate that
can be satisfied by a process state instead of a served answer is not a
gate — a pack render that consumes shared core must OWN its network
join, verified against a pack that works, not against its own test
fixtures — and a pack with a public hostname must OWN its edge router,
verified against a pack that answers.

Roster-9 box receipts (defect nine — the collation clause). Roster-9 ran
HONEST: the gate held its 180-second grace and the phase went RED while
Synapse crashed one layer deeper — `IncorrectDatabaseSetup: Database has
incorrect collation 'en_US.utf8'. Should be 'C'`, read straight off the
pinned container's `check_database` (collation and ctype both hard-
required; `allow_unsafe_locale` the only opt-out). Root cause was never
matrix-specific: both of shared-core's database-creation sites rendered
`CREATE DATABASE <name> OWNER <user>;` with no locale clause, so every
pack DB inherited the cluster's en_US.utf8 (measured: all seven on the
box) — only Synapse is strict about it, and it checks BEFORE schema
prep, so the empty matrix database cost no data. Both lanes now create
with `TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C'`
(the recipe from Synapse's own docs/postgres.md; C is deterministic
byte-order and safe for every consumer — Moodle's hard requirement is
the UTF8 encoding, which the clause preserves). The lane stays
non-destructive: locale cannot be ALTERed, so an existing wrong-collation
database is an operator repair, not a silent drop — on the box the
wizard-owned, empty `openmerge_me_matrix` gets a one-shot DROP so the
reconciler re-provisions it correct. Doctrine: a per-pack symptom can
have a shared-core root cause — chase the crash to the deepest layer
before deciding where the fix lives, and never let a creation-time
constraint ride on a cluster default.

Roster-10..12 addendum (2026-12-13) — the doors proved, and defect ten.
Matrix closed first: container healthy, `/_matrix/client/versions` 200
through the edge, the login document advertises `m.login.sso →
oidc-casdoor`, and the spec route
`/_matrix/client/v3/login/sso/redirect?redirectUrl=…&provider=oidc-casdoor`
302s to Casdoor carrying the wizard client, the registered callback, PKCE
S256 and a nonce (our invented `/_synapse/client/oidc/auth` 404s — the
products answer to their own documented shapes, and only those). Moodle
proved the same way on its REAL hostname (moodle.<domain>): issuer row
enabled with the login label, auth stack `email,oauth2`,
`showloginform=0`, the button rendered — days of "never installed" were a
wrong-hostname probe.

Defect ten (headscale node login) root-caused with pinned source and a
throwaway tailscale node: the Noise handshake is an HTTP/1.1 upgrade POST,
and the hop that kills it is CLOUDFLARE, not Traefik. Every `POST /ts2021`
arriving through the proxied record 500'd with noise.go's "no upgrade
header" warning; forced HTTP/1.1 to the same Traefik, headscale answered at
the noise layer (400 on the deliberately-malformed body — the header
arrived), while an ALPN-h2 hop reproduces the 500 (HTTP/2 forbids the
Upgrade field; traefik/traefik#12609 open). The pinned community doc says
the same about Cloudflare Proxy AND Tunnel outright (issue 1468), so the
pack's node login CANNOT work while its hostname is proxied — grey DNS-only
(ADR 0029) is the product fix, not a label. Two traps died with the
measurement: a `loadbalancer.server.scheme=h2c` label is exactly backwards
for this pack (it strips the header at the backend hop), and the embedded
DERP server is not even on — the pack ships Tailscale's public DERP map, so
no udp/3478 obligation exists.

Defect eleven (same walk, one layer deeper): the callback 401'd "authenticated
principal does not match any allowed domain" — `oidc.allowed_domains` pinned
to the zone domain locks out every casdoor principal whose real email lives
elsewhere, and the stack admin's casdoor row carries their work address.
Casdoor login (org membership) IS the front door; the allowlist re-checked
it with a weaker key and stranded the only admin, so the env is gone from
the render (tests pin its absence, stale state included).

The walk doubled as the ADR 0029 rehearsal, and it paid: with the headscale
record proxied, every wizard hostname sat in Let's Encrypt's
authorization-failure 429 backoff (the ACME challenge cannot traverse the
Cloudflare hop; Traefik's default resolver had been trying since import —
every "self-signed edge" curl receipt tonight was the TRAEFIK DEFAULT CERT,
no LE cert had EVER issued); one grey A record + `docker restart
dokploy-traefik` later, Let's Encrypt issued within minutes — the
grey-cloud cutover IS the cert fix, measured on the box. The tailscale
node's control-key fetch aborts x509 on the default cert even though its
Noise dial demotes cert errors to a log line, so the direct edge needs the
real certificate the grey record makes possible. Recorded shape of the
v0.29.8 flow for the playbook: GET `/register/<authID>` 302s to the
provider carrying `state_<state[:6]>` and `nonce_<nonce[:6]>` cookies
(Path=/oidc/callback, Secure, SameSite=Lax); the callback consumes both and
lands on the node-confirmation interstitial. Scanners reached the grey
hostname within seconds of the swap. cf-CLI lesson for the B5 lane:
`cf dns records list --name` needs the FQDN, not the label.

### Addendum (2026-12-13, roster-13/14 — headscale answers on direct DNS, defect twelve)

The same walk hit a wizard-made wall before the gate did: the planner gave
**every** public hostname a proxied tunnel CNAME, and a proxied record can
never serve headscale's node login (defect ten). Deleting the ledgered
record by hand answered the honest wall "Ownership ledger says DNS record
exists, but Cloudflare no longer agrees" — ADR 0006's guard doing its job.
The rehearsal (cf CLI: drop the CNAME, place a grey A → first Let's Encrypt
cert in minutes) is recorded in the plan doc; this addendum is the fix that
makes the shape converge instead of fight.

- `_direct_ingress_hostnames` is the one set of hostnames that must resolve
  direct — today only headscale's, for the upgrade-POST reason; ADR 0029's
  100 MB body-cap case folds into the same lane when ingress goes fully
  direct. The CNAME lane excludes them at the call site.
- `_reconcile_direct_dns` expects an unproxied A record on `VPS_HOST` (the
  pack's own env key — no new surface): creates it when absent, **adopts**
  a manually placed grey A into the ledger (the rehearsal's record),
  retargets a record still wearing one of our tunnel CNAMEs (the proxy-era
  shape), and raises on anything foreign rather than overwriting it.
  Re-running against a new box address re-points the record itself, since
  the value is `VPS_HOST`.
- The backend `create_dns_record`/`update_dns_record` grew `record_type`
  (default `"CNAME"` — the whole CNAME lane is byte-identical); `proxied`
  was already parameterized.
- Prune now matches owned records by the **ledger record id** with an
  unfiltered listing — a retargeted record keeps its id while changing
  type/content, and a CNAME-filtered lookup would strand an owned A record
  undeletable. Owned A records pass the delete guard; foreign content still
  stays in place.
- Tests (`test_networking_planner.py`): grey-A create never fabricates a
  proxy CNAME; adopt of a placed grey A + convergence on the next pass
  (owned-path reuse, zero rewrites); stale tunnel CNAME retarget; foreign
  record refusal; `VPS_HOST` must be an IPv4; prune deletes an owned A by
  ledger id. Six new pins, 1483 total.
- The headscale record STAYS grey even after ADR 0029 flips the rest —
  node login can never cross the proxy — which is exactly why the lane
  exists as a set and not a boolean.

### Addendum (2026-12-13, roster-15 — the campaign closes: every door walked, checklist green)

The last two unproven surfaces went to box truth the same day the direct-DNS
lane (defect twelve, `fd0cb87`) rolled out:

- **Headscale node login, end to end.** A throwaway tailscale node (fresh
  container, TS2021 direct to the grey record) took the whole ride:
  `register/hskey-authreq-…` → 302 into Casdoor carrying PKCE S256 + nonce →
  form login → `/oidc/callback` 303 → the confirm interstitial (hidden field
  `headscale_register_confirm`; the input renders name/type/value in that
  order — match the tag) → POST → `Node registered / Registered as
  <deployer>`, node online at a tailnet IP, claim-mapped to the door login in
  `nodes list`. The roster-5 line "callback stays open on the checklist" is
  closed by this receipt.
- **Moodle button.** With a sesskey riding its own session (a fresh-sesskey
  probe answers Moodle's 404 error page — the honest trap), the issuer button
  302s to the door with the wizard client and the callback at
  `/admin/oauth2callback.php`.
- **Ledger convergence.** The first forced networking pass re-pointed the
  stale CNAME-era ledger row to the rehearsal grey A (`Re-pointed the ledger
  row…`), the second pass converged silently (owned reuse, zero rewrites),
  and the headscale container env finally shed `oidc.allowed_domains`
  (defect eleven's receipt).
- **Gallery.** All 61 playbook frames re-shot against the verified box;
  matrix-login re-pointed at the homeserver's only real human login lane
  (the spec SSO redirect — `/login` is a 404 on modern Synapse); portal,
  groups, and user frames recaptured logged-in through the door.

What ADR 0020 leaves open is now nothing: the door is the login on every
surface that can carry it, DocuSeal remains the recorded measured gap, and
the ingress questions moved to ADR 0029 (proposed) with the cage shipping
first.


## Addendum (2026-12-14): the SMTP batch rode the INTERNAL relay; no new credentials

The planned `CASDOOR_SMTP_*` batch had been scoped against Cloudflare Email
Sending. Executed instead through the shared-core postfix hop (boky/postfix,
already deployed for moodle/docuseal): `CASDOOR_SMTP_HOST=<stack>-shared-postfix`,
port 587, **no SASL** — the seed now treats host+from-address as the contract
and credentials as optional (an unauthenticated internal relay is a valid
posture, not missing config), and the planner plans the relay when
`CASDOOR_SMTP_HOST` is set even with no mail pack enabled, so the provider
row can never point at a service that was never deployed.

Measured receipts on the reference box (operator address redacted):
- Probe 1 delivered THROUGH Contabo on outbound :25 (reached the recipient's
  external MX and took an SMTP-level 550 — egress is NOT blocked; no
  provider ticket needed), but the recipient (Cloudflare Email Routing)
  bounced `5.7.26 Cannot forward emails that are not authenticated` — the
  zone had **zero TXT records: no SPF at all**.
- Hygiene published the same day via zone API: apex + `mail.` SPF
  (`v=spf1 ip4:<box> -all`) and `_dmarc` `p=none`.
- Probe 3: `status=sent (250 2.0.0 Ok)` through the same relay — lane proven.
  The three TXT records are the first non-A records the stack needs; owning
  them in the networking phase (zone hygiene upserts) is carried to the
  direct-ingress ladder (B6 list).
- Cloudflare Email Sending is DEMOTED to a future fallback: if the free-lane
  reputation roars, it rides the same env pair as postfix's RELAYHOST — one
  credentials set fixes egress for every pack at once. The lane architecture
  is: apps → internal postfix → one egress decision.

Also recorded from the operator (user decision, no probe): **LiteLLM will not
buy a license** — the free tier's ≤5-user cap is accepted policy; if the
roster ever outgrows it the lever is the Casdoor app's group claim, not money.
And the workspec's two seed bugs (`"affiliates"` phantom field, `homepageUrl`
pointing at the door instead of the surface) shipped earlier in the
correction-15 era with payload pins; the workspec verdict table was refreshed
in the same batch as this addendum.

### Addendum (2026-12-14, rollout verification): weld live, gitea bounced, relay row Active — receipts

Same-day box receipts for the batch landed above:

- **Coder weld VERIFIED-LIVE**: container env carries
  `CODER_DISABLE_PASSWORD_AUTH=true`; the wizard token document reads
  `owner_login_type=oidc`, `password_door_shipped=true`; the PAT answers 200
  against `/api/v2/users/` (the conversion the deferral gate demanded had
  already happened on an earlier pass — the gate, not the operator, shipped
  it).
- **Gitea door VERIFIED-LIVE**: `GET /user/login` at the edge answers
  `303 -> /user/oauth2/casdoor` — the zero-click bounce, not a button page.
- **Mail row VERIFIED**: the seeded provider row reads back over the REST
  lane exactly as rendered (`owner=admin`, `smtp-dokploy-wizard`,
  host = the shared postfix service, port 587, `state=Active`, clientId
  empty = no SASL). A product footnote while checking: Casdoor v4's own
  console *Email Test* (`/api/send-test-email`) denies for our global admin
  (enforcer log: `subOwner=<stack org>, subName=<admin>, result=deny,
  nomatch`) — the test BUTTON is built-in-org-scoped, while the real lanes
  (invites, resets) read the same provider row; the relay itself is
  separately proven end-to-end (postfix `status=sent`, operator inbox).

## Addendum (2026-12-14) — casdoor's login throttle is a product default; the ask retracted

The ADR-0030 security review initially flagged "no login rate limit at the
casdoor form" as a finding. Retracted same-day with receipts: Casdoor v4
ships its own sign-in lockout, measured live on the reference box. Three
wrong passwords produce escalating `you have N remaining chances` messages;
the fourth and fifth answer `wrong password or code too many times, please
wait` and the freeze ran ~15 minutes before a correct login cleared. The
lockout is **IP-scoped** (the freeze caught the provisioner login from the
same source IP while it was counting for the operator user), it applies per
application row but fires for every app that shares the source, and it is
active **even with the app fields at their defaults** (`failedSigninLimit:
-1`, `failedSigninFrozenTime: -1` on both the built-in and our app rows).
Probe caution for future measurements: the counter survives correct logins
during the window, and a stale "too many times" answer is the product
behaving, not a breakage. No installer throttle lane is warranted; the
Traefik jail (0029) and casdoor's own counter are the two layers.

## Addendum 2026-12-17 (the fresh-box first flip — the weld ate its own token)

The from-zero proof (ADR 0036's box, Coder's database brand new) measured
the first-flip ordering this ADR had only ever run on a converted box:

- The first coder pass renders the OIDC provider but DEFERS
  `CODER_DISABLE_PASSWORD_AUTH` (no token document yet — the lane's own
  gate), mints the document over the open password door, then the
  same-pass ship-the-flag re-apply restarts Coder welded. **The welded
  boot invalidates the just-minted document: a PAT minted from a password
  session carries `LoginType=password`, and once password auth is off the
  server rejects the key itself** (`401 "API key is invalid"`, measured on
  the reference box 2026-12-17). The lane fails LOUD, as designed.
- The prescribed heal works through the env file, no UI: flip
  `CASDOOR_FRONT_DOOR=0`, run one pass (door opens, lane re-mints over the
  proven-live password login — 201 measured), flip back to `1`, run again
  (identity rows convert, the flag re-ships).
- Control experiment pinning the cause: a PAT minted on the un-welded
  server SURVIVES a plain `docker restart` of the coder container (200
  after) — it is the WELDED boot that kills password-derived keys, not the
  restart itself.
- Receipt (same box, same day): the door-off pass re-mints the document;
  the identity pass re-types the owner row to `oidc`; the next
  `CASDOOR_FRONT_DOOR=1` pass ships the flag in the same pass as the
  conversion (the ADR's own correction 21) and the document then SURVIVES
  the welded boot — `GET /users/me` answers 200 over the stored token,
  `CODER_DISABLE_PASSWORD_AUTH=true` and the lifetime ceiling render in
  the container, and the wizard completes the pass green. No code change
  was owed: the deferral gate + loud failure + env-flip heal is the
  designed shape; what this proof adds is the fresh-box sequence pinned
  above. A box whose first flip dies this way is one modify away from the
  door, not one UI visit.
