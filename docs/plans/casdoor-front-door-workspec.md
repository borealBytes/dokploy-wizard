# Casdoor as the single front door — rung-G work spec (fact-checked 2026-12-10)

**Status: implemented on this branch** (flag `CASDOOR_FRONT_DOOR`, default OFF;
see the same-day ADR 0020 addendum for the shipped shape). The §H ledger below
is what still rides on the reference box after the flag deploys. Flip state
(2026-12-10, corrections 1–8 in ADR 0020): FileX through-the-door login is
browser-proven, Gitea's form-hide pair is live and probe-measured, and the
Coder flip converged on the `me`-scoped mint plus the domain unpin. The box
silently moved to Coder **v2.40.1** (compose rendered `:latest`), so the pack
now pins it, ships the 2160h token ceiling 2.40 demands, and floors 2.40's
built-in default GitHub provider; `CODER_DISABLE_PASSWORD_AUTH` additionally
waits until every casdoor-roster row reads the `oidc` login type — the coder
pass converts password-born rows itself (correction 21), since the
"Incorrect login type" bounce at the callback is the box-measured trap this
gate prevents.

Question verified: every app except Dokploy bounces unauthenticated visitors to
the Casdoor door, and after ONE sign-in the person lands inside with no
app-local username/password form. Local admin break-glass stays everywhere.

All statements below are checked against (a) this repo's code, (b) the pinned
upstream artifacts at their exact tags/versions, or (c) marked **PENDING-BOX**
(measure on the reference box before merging rung G).

Pins under review: Casdoor `v4.35.0`, Coder `v2.40.1` (`CODER_IMAGE_TAG`
default — the pack moved off `:latest` and off v2.39.4 after the box's
redeploy forced the question, ADR 0020 correction 4), FileX `v0.61.2`,
Gitea `v28.4.0` (image `gitea/gitea:28.4.0-rootless`), LiteLLM
`v1.83.14-stable` (`DEFAULT_LITELLM_IMAGE_TAG`, shared_core.py:101).

---

## Verdict table for the five claims

| # | Claim | Verdict at the pins |
|---|---|---|
| 1 | Coder: OIDC JIT + primary/only OIDC login via `--single`/`--disable-password-login`; CLI login survives; wizard email+password lane breaks | **Capability YES, flag names WRONG.** The real key is `CODER_DISABLE_PASSWORD_AUTH` (flag `--disable-password-auth`); no `--single`, no `--disable-password-login` exists. JIT is ON by default (`CODER_OIDC_ALLOW_SIGNUPS` defaults `true` at 2.39.4). `coder login` (pure browser `/authorize` hop, no password API) survives OIDC-only — YES. The wizard's `_coder_login` breaks **403 for everyone including owners** — YES (source-verified, see A). Long-lived PAT alternative exists — YES. |
| 2 | FileX: auto-redirect key + bearer-token story | **CORRECT.** `FILEX_OIDC_AUTO_REDIRECT=true` exists at tag v0.61.2 (docs/SSO.md config table), `?local=1` still reaches the password form, and no loop on refusals. WebDAV/S3 clients authenticate with a password **or an API/S3 token in the same field** (docs/WEBDAV.md at the pin); mounts ride lane-minted S3 keypairs, not the login form. Button label is NOT an env key — it's the stored setting `branding.sso_label` (Admin → Branding), confirming ADR 0020's "no button-text env key" note with the actual lane named. |
| 3 | LiteLLM: generic OIDC, redirect-URI + claim demands, email_verified blockage | **Generic OIDC YES; email_verified does NOT block — the premise's worry is refuted at this pin, replaced by a hidden license cliff.** ui_sso.py@v1.83.14 contains zero email-verification enforcement; JIT upsert creates the user row (default `internal_user`). Redirect URI is fixed `<PROXY_BASE_URL>/sso/callback`; `GENERIC_USER_ID_ATTRIBUTE` falls back to `preferred_username` when unset. The ≤5-user free tier counts **all DB user rows**, not SSO users — the align-lane roster alone trips it (PENDING-BOX confirm). | **DECIDED 2026-12-14:** no license purchase, ever (operator); the ≤5-user free cap is accepted policy and the growth lever is the group claim, not money. License cliff probe retired.
| 4 | Gitea: hide the password form via `LOGIN_OAUTH_AUTO_REDIRECT`/`DISABLE_FORM_AUTH` | **WRONG key names; capability YES via different keys, and zero-click bounce exists as built-in behavior with no key at all.** v28.4.0's app.example.ini contains neither key (`DISABLE_FORM_AUTH` is Woodpecker's). The key is `[service] ENABLE_PASSWORD_SIGNIN_FORM = false`; the zero-click auto-redirect is hardcoded in `performAutoLoginOAuth2` and fires **only when exactly one OAuth2 source exists AND password form, OpenID signin, passkey auth and SSPI are all off** (passkeys default ON — the trade-off is real). Also: the compose `GITEA__openid-connect__casdoor__*` keys are provably inert for two compounding reasons (see D). |
| 5 | Casdoor: portal with app tiles + "apps bounce automatically" | **CORRECT, with one repo bug.** The user's Home page (`/`) lists the organization's applications as tiles and opens each tile's **Home URL** with `?silentSignin=1` (SSO docs). "Automatic bounce" is a per-app auto-redirect (FileX/Gitea/Coder keys above) riding the shared Casdoor session; on the Casdoor side the levers are `enableSigninSession` + `enableAutoSignin` (skips the "continue as" picker). The `"affiliates"` phantom field and the stack-origin `homepageUrl` named here as repo bugs were SHIPPED FIXES in the correction-15 era (payload now sends `enableSigninSession`/`enableAutoSignin` + per-surface homepage; `"affiliates" not in body` is test-pinned). |

---

## A. Coder v2.39.4 — verified facts (source, tag `v2.39.4`)

- `CODER_DISABLE_PASSWORD_AUTH=true` → `POST /api/v2/users/login`: password is
  compared first, then **403 "Password authentication is disabled."** for ALL
  users including owners (`coderd/userauth.go` postLogin, line ~599). The flag
  also hides the form UI (`login-type` endpoint reports
  `Enabled: !DisablePasswordAuth`, userauth.go:814).
- JIT: `CODER_OIDC_ALLOW_SIGNUPS` (flag `--oidc-allow-signups`) **defaults
  true** at 2.39.4 (docs/reference/cli/server index) — first OIDC login
  creates the account automatically; nothing to add.
- Email verification is STRICTER than the repo's code comment assumes:
  `email_verified` is required to be **true**, and a **missing claim counts as
  unverified** → 403 "Email not verified" page unless
  `CODER_OIDC_IGNORE_EMAIL_VERIFIED=true` (userauth.go, `emailVerified :=
  false; hasVerifiedClaim…; if !emailVerified && !IgnoreEmailVerified →
  RenderStaticErrorPage`). Merged claims = id_token ∪ userinfo response
  (Coder hits userinfo unless `CODER_OIDC_IGNORE_USERINFO`).
- **Casdoor nuance that decides the flag:** at v4.35.0 the userinfo endpoint
  returns `email_verified` **only bundled with the `Email` whitelist entry,
  and the tokenFields whitelist keys are case-sensitive Go field names**
  (`"Name"`, `"Email"`, `"Groups"`… — object/user.go GetUserInfo). seed.py:247
  sends lowercase `["name","email","groups"]`, which does not match
  `"Email"` → userinfo likely omits email/email_verified → **Coder's default
  check can 403 our own seeded people.** Either fix tokenFields casing (add
  `"Email"`, `"DisplayName"`, `"Groups"` per-app, and confirm the id_token
  builder's own casing at the box) or set
  `CODER_OIDC_IGNORE_EMAIL_VERIFIED=true` on the coder compose render.
  PENDING-BOX: inspect `CODER_LOG_FILTER=".*got oidc claims.*"` output.
- Zero-click bounce URL: `GET /api/v2/users/oidc/callback` with no `code`
  302s to the IdP (ExtractOAuth2: "Any route that does not have a code URL
  parameter will be redirected"), and honors `?redirect=<path>`. With the
  flag set, Coder's `/login` shows a single OIDC button (no auto-redirect);
  for a true bounce, edge-302 `coder.<root>/` → that route, or accept one
  branded click. PENDING-BOX: confirm.
- `coder login` (CLI): browser-only flow to `/authorize` (cli/login.go) — the
  CLI never touches the password endpoint, so it **keeps working under
  OIDC-only** (one extra click on the login page; `--no-browser` prints the
  URL). Headless users can also browse `/cli-auth` to mint a session token.
- **Wizard replacement lane (required before the flip):** long-lived API
  tokens exist and are the sanctioned path — UI, REST, or `coder tokens
  create --name <n> --user <u>` (v2.17+), with scopes (`--scope`).
  Measured-compatible header spelling stays `Coder-Session-Token`
  (measured, v2.39.4). ⚠ `CODER_MAX_TOKEN_LIFETIME` caps any PAT — the deploy
  must leave it unset (default) or the wizard token needs a re-mint cadence.
  Bootstrap ordering: a fresh box must render `CODER_DISABLE_PASSWORD_AUTH`
  only **after** the first-user + token-mint pass (two-pass converge, the
  LiteLLM-SSO pattern), because first-user creation and `_coder_login` ride
  passwords; also `POST /api/v2/users` with `login_type=password` is rejected
  while disabled (cusers.go:517) → identity-lane creates must switch to
  `oidc`/`none` login types once flipped. PENDING-BOX: exact behavior of
  `POST /api/v2/users/first` with a password under the flag.
- Align lane: `PUT /api/v2/users/{id}/password` (admin, empty
  old_password) has **no DisablePasswordAuth gate** (users.go) → survives the
  flip; only the login-probe oracle breaks (replace with the PUT itself or a
  token check).
- `POST /api/v2/users/logout` stays the session-teardown verb (measured).

## B. FileX v0.61.2 — verified facts (docs at tag v0.61.2)

- **Auto-redirect key:** `FILEX_OIDC_AUTO_REDIRECT=true` — "makes the login
  page start the OIDC flow straight away instead of showing the password
  form; `?local=1` still reaches the form." No-loop protection on every
  refusal page; skipped inside frames and after sign-outs (the signed_out
  page does not re-trigger).
- Break-glass math: keep `FILEX_AUTH_DRIVERS=local,oidc` (as today). The
  password form stays functional but humans never see it (they land past it
  via AUTO_REDIRECT); operator escape is
  `https://files.<root>/admin/login?local=1` (or `drive/login`). Even
  SSO-only mode keeps a bootstrap-admin recovery door at
  `/admin/login?local=1` — but we stay `local,oidc`, so the align oracle and
  pack probe (both `POST /api/auth/login` email+password) stay green.
- Env → stored settings: the flip lands on first start; later env changes
  need `filex settings reseed <key>` + restart (measured pattern in
  ADR 0020's addendum). Adding `FILEX_OIDC_AUTO_REDIRECT` to the render is
  the same two-line change as the original flip.
- **Bearer story holds:** WEBDAV.md at the pin — the password field accepts
  the account password **or** a FileX API token (password tried first, then
  token); API keys are always accepted regardless of `FILEX_AUTH_DRIVERS`
  ("the API-token driver is always on"); S3-door credentials are separately
  minted access/secret pairs (`<login>-<workspace>`) — the ADR 0018 addendum
  box proof. SSO-ing the web door therefore cannot break rclone/WebDAV/sync
  mounts. One dependency to keep: the workspace-boot lane signs in at
  `/api/auth/login` (main.tf step 2) to mint those S3 keys — that requires
  `local` + a synced password, i.e. exactly why `local` stays in the driver
  list. A future SSO-only FileX must mint via the admin route
  (`POST /api/admin/ai-tokens` documented; the S3-key admin equivalent is
  PENDING-BOX).
- Cosmetic: SSO button label = stored setting `branding.sso_label`
  (Admin → Branding, ≤60 chars). No env key at the pin — the ADR's gallery
  note resolves: click it in the UI or fold it into the branding seed lane.
- Sign-out option unlocked: `FILEX_OIDC_LOGOUT` default is `idp`
  (RP-initiated). We ship `local`; flipping to `idp` needs Casdoor to accept
  the post-logout redirect (PENDING-BOX — v4.35.0's Application struct has
  `backchannelLogoutUri` but no `formPostLogout` list; check whether
  `post_logout_redirect_uri` validates against `redirectUris`; FileX wants
  `…/admin/login?signed_out=1` and `…/drive/login?signed_out=1` or `/*`).

## C. LiteLLM v1.83.14-stable — verified facts (source at the tag)

- Generic OIDC UI sign-in exists (NOT Google-only): `GENERIC_CLIENT_ID/
  SECRET`, `GENERIC_AUTHORIZATION_ENDPOINT`, `GENERIC_TOKEN_ENDPOINT`,
  `GENERIC_USERINFO_ENDPOINT`, `GENERIC_CLIENT_USE_PKCE` (ui_sso.py:776),
  `GENERIC_SCOPE`, `GENERIC_STATE_PARAMETER` (leave unset with PKCE).
  Routes `/sso/key/generate` → IdP → `/sso/callback`; redirect URI is fixed
  **`<PROXY_BASE_URL>/sso/callback`** (register exactly that on the Casdoor
  `app-litellm` row — seed_config already seeds that callback).
  Debug pair `/sso/debug/login|callback` gated by `ENABLE_SSO_DEBUG` exists
  at the pin (ui_sso.py:3684/3734).
- Claims: response is read as a dict; `GENERIC_USER_ID_ATTRIBUTE`
  (**default `preferred_username` — set it explicitly**, ui_sso.py:456),
  `GENERIC_USER_EMAIL_ATTRIBUTE` (default `email`),
  `GENERIC_USER_DISPLAY_NAME_ATTRIBUTE`; dot-paths supported. Adoption of
  existing rows also matches by email, so align-lane rows (`user_id=login`)
  are found via the email attribute (PENDING-BOX confirm with
  `ENABLE_SSO_DEBUG` capture).
- **email_verified does NOT block user creation at this pin** — the string
  appears nowhere in the generic SSO path (only an id_token-signature
  comment). JIT upsert (`upsert_sso_user`) creates the row on first login
  with role `internal_user` by default. The claim-missing worry that forced
  FileX's `TRUST_EMAIL` is a FileX-specific thing (FileX verifies the
  id_token itself); it does not apply here.
- ⚠ **License cliff is a user-COUNT, not a feature wall:** non-premium +
  `GENERIC_CLIENT_ID` set → the proxy 403s once
  `litellm_usertable.count() > 5` (ui_sso.py:349–370). The align lane
  creates one internal user per person (plus dashboard rows) — a 6-person
  roster turns UI SSO into a purchase **even with zero SSO users**. Count
  the DB rows before flipping; treat Enterprise (or deleting orphan
  dashboard keys) as part of the flip decision.
- Break-glass: `/fallback/login` serves DB-password logins while SSO is on
  (documented + present at the pin's code); the master-key API lane the
  wizard uses never touches login at all — unaffected by anything here.
- Gap in the repo today: the seed side supports `LITELLM_SSO_ENABLED`
  (seed_config.py:71) but **no GENERIC_* rendering exists yet** in
  shared_core's compose — the plan's two-pass converge (seed → re-render →
  redeploy) is still to be written as part of rung G.

## D. Gitea v28.4.0 — verified facts (app.example.ini + source at the tag)

- Password-form key: **`[service] ENABLE_PASSWORD_SIGNIN_FORM = false`**
  (app.example.ini line ~866 at the tag): "Show the password sign-in form…
  otherwise, only show OAuth2 or passkey login methods." `POST /user/login`
  answers 403 while off (auth.go SignInPost). `LOGIN_OAUTH_AUTO_REDIRECT`
  and `DISABLE_FORM_AUTH` do **not** exist at this pin.
- Zero-click bounce (no key): `performAutoLoginOAuth2` 302s `/user/login` to
  `/user/oauth2/<DisplayName>` when the enabled-source count is exactly 1
  AND `EnablePasswordSignInForm`, `EnableOpenIDSignIn` (default **false**),
  `EnablePasskeyAuth` (default **true**), and SSPI are all off. So: render
  `GITEA__service__ENABLE_PASSWORD_SIGNIN_FORM='false'` and (decision)
  `GITEA__service__ENABLE_PASSKEY_AUTHENTICATION='false'` — passkeys on
  keeps a button page instead of a bounce. The bounce path uses the source
  name; the CLI-lane name `casdoor` matches the seed-registered lowercase
  callback URI. `?redirect_to=` is passed through by the bounce — the edge
  can preserve deep links.
- These are plain `[service]` keys — env-to-ini works for them (the pack
  already ships `GITEA__service__DISABLE_REGISTRATION`).
- **The compose openid-connect block is doubly dead**: (1) hyphens/dots in
  env-to-ini section names must be written `_0X2D_`/`_0X2E_` (documented +
  implemented at the tag, modules/setting/config_env.go) — the pack's
  `GITEA__openid-connect__casdoor__*` spelling produces the unknown-section
  junk the box measured; (2) modern Gitea login sources are **database
  rows** — the admin CLI lane is the version-stable door (already the
  pack's doctrine) and PENDING-BOX must confirm whether any correctly
  escaped ini section is even ingested. Recommendation: drop the nine
  `GITEA__openid-connect__casdoor__*` compose keys (and their classifier
  entries) in favor of the CLI lane + documented env keys.
- ⚠ **Migration keystone gap:** `gitea admin auth add-oauth` at v28.4.0 has
  NO flags for link-existing-user-by-email, auto-provision, or
  username/email claim mapping (full flag list checked: name, provider,
  key, secret, auto-discover-url, custom urls, icon, skip-local-2fa,
  scopes, claim-gating + group flags only). `LINK_EXISTING_USER_BY_EMAIL`
  and Auto-Provision therefore currently sit at DB defaults — the plan's
  keystone needs either one admin-UI click on the source, a one-time SQL
  flip on the `oauth2_provider` row, or a new lane. PENDING-BOX: with the
  keystone OFF, exercise a legacy-email first SSO sign-in and record which
  account-linking flow the person sees (password-confirm link vs error).
- Wizard lanes safe: password **basic auth is independent of the form**
  (controlled by `[service] ENABLE_BASIC_AUTHENTICATION`, default true, and
  its doc note says disabling it is what kills password-basic — hiding the
  form does not). The provisioner `Authorization: Token` lane and minted
  workspace tokens are unaffected. Gitea break-glass for a human = flip the
  two env keys + restart, or a PAT basic-auth; there is no `?local=1`
  escape at this pin.

## E. Casdoor v4.35.0 — verified facts (source at the tag + SSO docs)

- Portal tiles: the signed-in user's Home (`/`) lists the organization's
  applications (docs Screenshot "Casdoor home page with the applications of
  the organization"); a tile opens the app's **Home URL** with
  `?silentSignin=1`. Repo fixes: `homepageUrl` must carry the **surface**
  URL (today every app row gets `config.origin`), and third-party apps
  ignore `silentSignin` — fine: each app's own auto-redirect (A–D) does the
  silent bounce. Built-in-org admins don't see the list (operator note).
- Picker/auto-signin: without Auto-signin, an already-signed-in person
  clicking a second app sees the "continue as <user>?" picker. The levers
  are `enableSigninSession` (must be on first) then `enableAutoSignin`
  (both real fields at the tag, application.go:142–143). seed.py today sets
  `enableAutoSignin: bool(social_rows)` and never sets
  `enableSigninSession` → rung G sets both true for consumer rows under the
  front-door flag.
- **Dead field:** `"affiliates"` (seed.py:254) is not on the v4.35.0
  Application struct (nor Organization) — silently ignored; remove or
  replace with a comment. Cross-surface single-login works via the shared
  session cookie + the two flags above.
- `email_verified` rides the userinfo response bundled with `"Email"`
  (see A) — a tokenFields casing decision.
- Sign-out: Casdoor documents single sign-out (`/api/sso-logout`) and
  RP-initiated logout; the v4 Application struct has no
  `formPostLogout` list — post-logout redirect validation is PENDING-BOX
  (drives FileX's `FILEX_OIDC_LOGOUT=idp` flip and the ADR's "register
  post-logout URIs" precondition).
- The door itself keeps its password form always (it IS the door): the
  seed's `/api/login` form lane (client.py) is unaffected by everything in
  this spec.

---

## F. Email+password inventory — every wizard lane and what the flip does to it

Lanes that authenticate **email+password** to a surface, and the effect of
disabling the password FORM (per-app) vs disabling password AUTH (Coder
flag / FileX drivers list):

| Lane | Where | Hides form (front door) | Password auth disabled for everyone |
|---|---|---|---|
| Coder admin login (bootstrap, verify, template push token) | `dokploy/coder.py:547,1026` (`_coder_login` → `POST /api/v2/users/login`) | survives (endpoint lives on) | **BREAKS (403, all users)** → move to stored PAT |
| Coder first-user | `coder.py:1394` (`POST /api/v2/users/first`) | survives | creation with a password is suspect; must land before the flag (PENDING-BOX) |
| Coder collaborator align **probe** | `coder.py:1763` (`_coder_login`) | survives | **BREAKS** → replace oracle with the admin `PUT /users/{id}/password` (verified ungated) |
| Coder align PATCH | `coder.py:1786` | survives | survives (no gate on the route) |
| FileX admin login probe (pack verify) | `dokploy/filex.py:961` (`POST /api/auth/login`) | survives (local stays in drivers) | breaks only if `local` is dropped from `FILEX_AUTH_DRIVERS` |
| FileX align oracle | `coder.py:1927` (`_filex_login_matches`) | survives | same as above (strike-burn doctrine applies) |
| FileX workspace-boot sign-in (S3-key mint) | `templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf:785` | survives | breaks for passwordless people → mount lane note, fail-safe, and admin-mint fallback later |
| Gitea align probe (password basic) + PATCH | `coder.py:1805,1866` | survives (basic ≠ form) | breaks only with `ENABLE_BASIC_AUTHENTICATION=false` — keep default |
| Gitea provisioner / workspace tokens | `Authorization: Token` lane (`coder.py:1527`, gitea.py, template mints) | unaffected | unaffected |
| Casdoor seed sign-in (form door, built-in app) | `casdoor/client.py:92` (`/api/login`) | unaffected (IdP form always on) | n/a — this IS the door |
| LiteLLM | `litellm/admin.py` — master-key Bearer only; `/v2/login` never called by the wizard | unaffected | unaffected; human `/fallback/login` keeps DB-password break-glass |
| Dokploy | API key + local admin (`bootstrap_auth.py`) | outside the federation by doctrine (0020) | outside |

**Break-glass that survives everywhere under the front door:** Dokploy local
admin (the anchor); Casdoor's own password/OTP/MFA door; FileX `?local=1`
password form (local driver kept); Gitea password **basic-auth** (API +
git-over-HTTPS) and the two-key env flip for the form; Coder — NO human form
once disabled (recovery = unset the flag + restart, `coder server
create-admin-user` if needed, exactly as documented) mitigated by the
wizard's stored PAT and Casdoor TOTP; LiteLLM `/fallback/login`.

## G. Per-app change list (the rung-G diff shape)

Gate: one new synthesized flip group (e.g. `CASDOOR_FRONT_DOOR=1`, default
OFF, folded through `_FEDERATED_*_ENV_KEYS` per surface) so the whole
posture is one operator env line and reversible.

1. **Coder (pack render + client):** add
   `CODER_DISABLE_PASSWORD_AUTH=true`; add
   `CODER_OIDC_IGNORE_EMAIL_VERIFIED=true` (belt-and-braces — the
   userinfo/tokenFields casing fix alone may suffice; measure first); keep
   `CODER_OIDC_ALLOW_SIGNUPS` unset (default true = JIT); add
   `CODER_MAX_TOKEN_LIFETIME` awareness. **Before rendering:** mint a
   wizard PAT (label `dokploy-wizard`) via `POST /api/v2/users/{me}/pattern`
   with the still-live password session, store as
   `coder-wizard-token.json` beside the other state docs, rotate like every
   mint; `_coder_login` callers switch to the stored token (keep the login
   call as the fallback while the flag is off, so pre-flip boxes are
   unchanged). Optional zero-click: Dokploy edge rule or compose-side
   redirect of `/` → `/api/v2/users/oidc/callback?redirect=/` (measure).
2. **FileX:** extend `FILEX_OIDC_ENV_ORDER` + `_FILEX_FEDERATED_ENV_KEYS`
   with `FILEX_OIDC_AUTO_REDIRECT=true` (values in
   `casdoor/clients.py:federated_surface_values`; compose render unchanged
   otherwise). Keep `FILEX_AUTH_DRIVERS=local,oidc`, keep
   `FILEX_OIDC_TRUST_EMAIL=true`. Decide `FILEX_OIDC_LOGOUT` after the
   post-logout measurement; gallery pass: set `branding.sso_label`
   ("Continue with Casdoor"). PROBE GOTCHA (battery-measured): the bounce is
   CLIENT-side — `FILEX_OIDC_AUTO_REDIRECT` ships in the SPA payload, so
   curling `/login` answers 404 (not a route; not evidence of a broken door)
   and the meaningful edge observation is `GET /` → 302 into the app shell
   with `?local=1` still serving. Browser proof (the real gate) already
   landed: root lands on the Casdoor picker with no click on local.
3. **Gitea:** render `GITEA__service__ENABLE_PASSWORD_SIGNIN_FORM='false'`
   (+ decide `ENABLE_PASSKEY_AUTHENTICATION` off for the zero-click
   bounce); DELETE the nine `GITEA__openid-connect__casdoor__*` compose keys
   and their `_GITEA_FEDERATED_ENV_KEYS` entries (CLI lane is the source of
   truth); close the keystone gap: set link-existing-by-email (and the
   auto-provision decision) on the `casdoor` source row via a documented
   one-time admin-UI click or a lane that SQL-flips
   `oauth2_provider.is_link_existing_user_by_email`, recorded as a
   box-measured note.
4. **Casdoor seed:** consumer app rows get `enableSigninSession: true` +
   `enableAutoSignin: true` and a per-surface `homepageUrl`
   (`https://coder.<root>` etc.) so portal tiles deep-link; drop the dead
   `"affiliates"` key; revisit `tokenFields` casing (`["DisplayName",
   "Email", "Groups"]`) against the live id_token + userinfo outputs;
   (optional, if LOGOUT→idp) register post-logout redirect URIs.
5. **LiteLLM (when `LITELLM_SSO_ENABLED=1` flips):** render
   `GENERIC_CLIENT_ID/SECRET` (from `casdoor-clients.json`, two-pass
   converge), `GENERIC_AUTHORIZATION_ENDPOINT`/`TOKEN_ENDPOINT`/
   `USERINFO_ENDPOINT` from issuer discovery
   (`https://auth.<root>/login/oauth/authorize`, `/api/login/oauth/access_token`,
   `/api/userinfo` — pin the exact trio from the discovery document, don't
   hand-write), `PROXY_BASE_URL=https://litellm.<root>`,
   `GENERIC_CLIENT_USE_PKCE=true`, `GENERIC_SCOPE="openid profile email"`,
   `GENERIC_USER_ID_ATTRIBUTE="sub"` (or the claim the debug flow proves
   immutable; adopt-by-email lands on align-lane rows anyway) and
   `GENERIC_USER_EMAIL_ATTRIBUTE="email"`. Count DB users vs the 5-user
   free cliff BEFORE flipping; state the Enterprise decision explicitly.
6. **Dokploy:** nothing — stays local-auth (0020), the anchor.

## H. Measurements still owed on the reference box (fence before rung-G merge)

1. Coder: `POST /api/v2/users/login` with correct creds under
   `CODER_DISABLE_PASSWORD_AUTH=true` (expect 403 "Password authentication
   is disabled"); `/api/v2/users/first` and `POST /api/v2/users`
   (`login_type=password`) behavior under the flag; PAT mint + reuse via
   `Coder-Session-Token`; `/api/v2/users/logout` on a PAT (expect 404-ish —
   must NOT delete the PAT; verify). MEASURED PORTION (corrections 1–4):
   the mint is `POST /api/v2/users/me/keys/tokens` `{token_name,lifetime_ns}`
   (201, box), `/pattern` 404s at the pin, the lifetime gate is 168h by
   default in 2.40 (400 message recorded), and the one-time owner
   login-type conversion at the OIDC callback is a REQUIRED browser step
   before the disable flag may ship (the wizard gate waits for it). The
   ceiling race is also measured (correction 5): Dokploy's deploy is async,
   so the mint waits on `GET /api/v2/users/me/keys/tokens/tokenconfig` until
   the RUNNING server can hold the 30-day ask.
   STILL OWED: 403-under-flag confirmation, PAT-reuse as session for the
   lane's verbs (template push, secrets). LOGOUT-ON-PAT MEASURED (correction
   8): POST `/users/logout` riding a PAT answers 200 and DELETES the key —
   the identity timer's own cleanup was killing each fresh mint. The lane is
   now a self-healing ladder (three-way liveness probe; recovery over the
   password door; loud fail behind the welded one) and logs out only sessions
   the wizard created.
2. Coder OIDC with the CURRENT lowercase `tokenFields`: capture
   `CODER_LOG_FILTER=".*got oidc claims.*"`; does a seeded person's first
   OIDC login land (userinfo email_verified present?) — then decide the
   casing fix vs the IGNORE flag. Same capture confirms `preferred_username`
   shape for JIT usernames.
3. FileX: `FILEX_OIDC_AUTO_REDIRECT=true` behavior (bounce, `?local=1`,
   refusal no-loop, signed_out no-restart); Casdoor `post_logout_redirect_
   uri` acceptance at v4.35.0 (enables the `LOGOUT=idp` decision);
   `branding.sso_label` effect.
4. Gitea: with the two `[service]` keys off and one source — confirm
   `/user/login` 302s to `/user/oauth2/casdoor` (and `?redirect_to=`
   passthrough); legacy-email first-SSO behavior with the keystone still
   unset (which link flow appears); admin-UI keystone click → adoption on
   the deployer's existing row; env `_0X2D_` probe (does an escaped
   `[openid-connect.casdoor]` ini section do ANYTHING at 28.4 — expect no,
   record it).
5. Casdoor: portal tile list renders for an org user (with fixed
   homepageUrl); picker skip with `enableSigninSession+enableAutoSignin`;
   tokenFields casing on both id_token and userinfo.
6. LiteLLM: `ENABLE_SSO_DEBUG` round-trip against Casdoor (claim shapes,
   row adoption onto the align-lane `user_id`), and the >5-user 403 gate
   reproduced deliberately.
7. IdP-down drill at the front door (expect: FileX `?local=1` works, Gitea
   shows redirect-but-failing (no form), Coder shows the button page that
   dead-ends, Dokploy unaffected) — the honest degraded-UX note lands in
   docs/verification.md next to checklist 9.

### H.1 Verdicts after the conversion + weld (reference box, 2026-12-10, ADR 0020 correction 9)

**Rollout refresh (2026-12-14, ADR 0020 addendum):** the weld is LIVE on
the box (`CODER_DISABLE_PASSWORD_AUTH=true` in the container env, token doc
`password_door_shipped=true`); the Gitea bounce is box-verified at the edge
(`303 -> /user/oauth2/casdoor`); the internal-relay mail row is seeded
`Active` and the relay is inbox-proven. The rows below stay as written —
this is the dated proof they were waiting for.

- Item 1 CLOSED with a status-word correction: under the shipped
  `CODER_DISABLE_PASSWORD_AUTH=true`, `POST /api/v2/users/login` answers
  **401 "Incorrect email or password."** for the owner's CORRECT password —
  the rejection is total, but the flag fails the credential lookup rather
  than answering a dedicated 403. The login page renders only the one
  `Sign in with Casdoor` link. The conversion recipe that worked (and the
  two legs it needs) is in correction 9: POST `convert-login` (field
  `to_type`) → plant `coder_oauth_convert_jwt` → `GET` the callback route
  with `?oidc_merge_state=<state_string>` — the authorize leg rides the
  callback path itself; there is no separate authorize route at the pin.
  After the conversion the owner's every login is the Casdoor hop, the PAT
  rides all wizard verbs (batteries §4–§5 green), and the plan-time oracle
  (`password_door_shipped` on the token doc + the modify fold) now ships the
  flag from a plain `modify` the pass after the watchdog sees `oidc`.
- Item 5 partially CLOSED by the same pass: the picker skip is proven for
  the owner (single-bounce authorize→callback on a warm Casdoor session,
  no picker interstitial), and every app row answers
  `enableSigninSession=True enableAutoSignin=True` with per-surface
  `homepageUrl` (battery §8).
- Item 3 CLOSED for the bounce half (battery §6: FileX root 302s to
  `/admin/` and `?local=1` break-glass holds); the logout-URI and
  `sso_label` probes remain owed with rung G's branding pass.

### H.2 The LiteLLM door (ADR 0020 shipped addendum, same day)

- §G.5's hand-write warning EARNED its keep: the guessed
  `/login/oauth/token` + `/login/oauth/userinfo` spellings answer **HTTP 200
  with the SPA shell** (Casdoor `static_filter` rewrites unknown paths), and
  the discovery document's `/api/login/oauth/access_token` + `/api/userinfo`
  are the real routes (401 JSON twins measured live). The render ships the
  discovery values.
- Item 6 CLOSED by the direct render instead of the `ENABLE_SSO_DEBUG`
  round-trip: claim pair pinned to our tokenFields (`name`/`email`, `sub`
  never issued — the §G.5 `"sub"` guess is moot), PKCE S256 (same exchange
  the coder hop rides), fixed `/sso/callback` redirect pinned via
  `PROXY_BASE_URL`. The browser E2E (button → Casdoor → adopted row, no form)
  rides the next box convergence.
- License gate MEASURED before the flip, per the directive: 4 DB rows
  (three people + master user), all three people adopt-by-email; and
  `/user/list` at the pin answers a paginated envelope — count probes must
  read `total`, not `len()`.

### H.3 The pass ladder, run on the reference box (converged 2026-12-10)

Four plain `modify`s, zero `--force-phase`, to steady state:

1. `"mode": "modify"`, folded `shared_core` (row-missing branch): the seed
   issued `app-litellm`, the post-seed re-apply rendered the block (compose
   + live container: 9 `GENERIC_*` vars + `AUTO_REDIRECT_UI_LOGIN_TO_SSO`),
   and the clients document marked `litellm_sso_shipped: true`. First
   `docker exec env` probe raced the task roll — inspect the task, not just
   the timing.
2. `"mode": "resume"` full-pass (correct across the code boundary): the
   stale, operator-era gate over `litellm.openmerge.me` came out with the
   not-wizard-owned note; the console gate at `auth.openmerge.me` was
   ADOPTED into the ledger (app + policy + OTP provider) — the directive's
   "console keeps its own Access app" is now enforced ownership, not luck.
3. Exposed correction 10's addendum bug: the drift probe was state_dir-
   blind, so every modify resumed `cloudflare_access` forever. Fixed and
   test-pinned the same day.
4. `"mode": "noop"`, `phases_to_run: []`, 20.8s — converged.

Browser proof at the door: `litellm.openmerge.me/ui/login` carries no form
(`input[type=password]` absent) and client-side bounces to
`auth.openmerge.me`, meeting the console's Access-OTP page — the exact
chain the directive prescribes. Keyless `/user/list` answers a bare 401
(was a 302 Access hop); console stays 302-gated. The human E2E (OTP →
Casdoor sign-in → land in the UI as the align-lane row, user count still 4)
is the operator's to walk.

## I. The two operational risks (unchanged doctrine, now with specifics)

- **Casdoor is a single point of LOGIN failure (not of session failure).**
  Everything in this spec removes typed fallbacks from the human path while
  existing sessions keep working. Mitigations already shipped or specced:
  Dokploy anchor; FileX `?local=1` + local driver; Gitea basic-auth +
  env-flip recovery; Coder unset-flag recovery + `create-admin-user`
  (measured docs text says exactly "unset, restart, then
  create-admin-user"); LiteLLM `/fallback/login` + master key; the wizard's
  own lanes move from passwords to long-lived tokens so **automation never
  depends on the door being reachable** (Casdoor's failed-login freeze and
  the FileX 5-strike lockout also stop mattering to the timer once align
  oracles stop typing passwords at Coder).
- **Sign-out is not unified — Casdoor centralizes sign-in only.**
  Per-surface sessions end independently today (ADR 0020's gap list, which
  this pass strengthens): with `FILEX_OIDC_LOGOUT=local` even FileX leaves
  the IdP session alive; flipping it to `idp` (now the docs-default) ends
  FileX+Casdoor but not Coder/Gitea/LiteLLM. Casdoor's `/api/sso-logout`
  exists upstream (docs) but no consumer at our pins calls it — do NOT
  promise SLO in the gallery pass; document "close every tab, then sign out
  at auth.<root>" as the complete logout, and keep
  `cookieExpireInHours`/session-duration hygiene on the IdP rows as the
  practical bound.

## J. Claims from the brief that are WRONG at the pinned versions (summary)

- Coder flag names `--single` / `--disable-password-login`: **wrong** —
  `CODER_DISABLE_PASSWORD_AUTH` (`--disable-password-auth`).
- Gitea `LOGIN_OAUTH_AUTO_REDIRECT` / `DISABLE_FORM_AUTH`: **wrong** —
  v28.4.0 uses `[service] ENABLE_PASSWORD_SIGNIN_FORM` plus a built-in,
  keyless single-provider auto-redirect gated on passkey/OpenID/SSPI being
  off too.
- "LiteLLM might block user creation without email_verified": **wrong at
  v1.83.14** — no verification check in the generic path; the real blocker
  is the >5-user license gate (user-COUNT, DB-wide).
- FileX "always renders its own login page with an SSO button": **wrong** —
  `FILEX_OIDC_AUTO_REDIRECT` bounces automatically (with `?local=1`
  escape); and its button label has a setting (`branding.sso_label`), just
  not an env key.
- ADR-0020's app-row `"affiliates"` mechanism: **wrong at v4.35.0** — the
  field no longer exists on the row; the single-login story rests on the
  shared session + `enableSigninSession`/`enableAutoSignin` (and per-app
  auto-redirect), which DO exist.

---

## §H update (same day, pre-deploy measurements)

- Measurement #2 CLOSED at the tag source: Casdoor v4.35.0 **does** bundle
  `email_verified` with the (lowercase) `email` userinfo field, and the value
  follows the user row's `emailVerified` — which the product's
  `_desired_person` body seeds `true` (verified live on the reference box for
  both test people). The `CODER_OIDC_IGNORE_EMAIL_VERIFIED=true` render under
  the front-door flag stays as belt-and-braces, not as a required fix; no
  tokenFields casing change ships in v1.
- Measurement #11 CLOSED at the tag source: Gitea 28.4's auto-bounce gate
  reads `ProviderList()` (any login provider), and the OAuth2 source's
  `source_link` column is the literal `"oauth"` at the pin (provider name
  rides only the callback path) — so an OpenID provider row would also count
  toward the bounce, and the CLI update lane is
  `gitea admin auth update-oauth --id <id> --source-link casdoor …`.
- Still owed live after the flag deploys: #1 (Coder no-`code` 302), #4–#6,
  #12–#14.

- First-flip correction (box, same day): §A/§G's `POST /users/{me}/pattern`
  is newer-Coder; at the pin the mint is `POST /users/{user}/keys/tokens`
  with `token_name` + nanosecond `lifetime`, and the capability door is
  `GET /users/auth` (password.enabled), not the per-user `login-type`.
  Implemented exactly so; see the ADR 0020 correction note.

## K. Rung K — group-driven entitlements (SHIPPED 2026-12-11, box verdicts pending)

The operator's doctrine, in their words: *"a group for each thing, named for
the thing, whose member list IS the access list; adding or removing yourself
enables or disables it."* Tonight's measurements settled every contract the
rung needs; none of it is speculative.

**The three groups** (all under the stack organization; display names are the
human labels, internal names stay stable):

| internal name | displayName | gates | enforcement at the pin |
|---|---|---|---|
| `team` | `FileX Shared Folder` | FileX `Shared` mount + workspace mounts | already live — FileX RBAC, casdoor→FileX mirror lane (ADR 0018) |
| `gitea` | `Gitea Access` | org-team membership in Gitea | Gitea OIDC source `--group-claim-name groups` + `--group-team-map`, applied each login (add AND remove of synced teams) |
| `litellm` | `LiteLLM APIs` | gateway team membership (and through it, model access) | LiteLLM `general_settings.litellm_jwtauth.team_ids_jwt_field: groups` — reads the claim every SSO login and joins the matching team; the wizard pre-creates team_id = the claim string |

**Measured contracts this session (all box- or source-verified):**
- Casdoor accepts group names WITH SPACES (`add-group` round-trip at the pin);
  membership's ONLY storage is the user row's `groups` column as
  `"<org>/<name>"` strings — the `group` table has no users column, and the
  UI's member list is a reverse join. Writes ride `get-user` (GET with
  `id=<org>/<login>` — the client's owner/name params are wrong at v4 and get
  fixed in this rung) + `update-user` with CSRF.
- The `groups` claim value form is the stored `"<org>/<name>"` (same column);
  first live login must confirm and the verdict lands here.
- Gitea 28.4: no `admin auth link` verb (the login weld is the DB-row lane
  shipped as ADR 0020 correction 14); team sync flags exist on
  `add-oauth`/`update-oauth` (`--group-claim-name`, `--group-team-map`,
  `--admin-group`, `--restricted-group` per the pin's CLI docs); the map's
  JSON shape is read from the pin source at implementation, not guessed.
- LiteLLM docs at the pin: teams are NOT auto-created from claims — a claim
  value with no matching team_id is skipped, so the wizard seeds the team
  (POST /team/new, team_id = `"<org>/litellm"`, models = the configured list)
  before anyone's login can bind to it.

**Semantics the operator gets:**
- Groups are created + display names converged by the casdoor seed (drift
  only); initial members = the deployer admin + declared collaborators,
  written at CREATION only — a manual removal afterwards is permanent truth,
  never re-added by a rerun (that is what makes "remove yourself to disable"
  survivable against the 5-minute timer).
- FileX mount: mirror lane unchanged. Gitea: org + write team ensured by the
  gitea phase; group membership governs the team at every login. LiteLLM:
  team join on login; the existing user-level allow-list keeps its ADR 0016
  semantics (the group is additive power, not a regression).
- Coder stays the honest exception: group→role sync is Premium at the pin,
  so the account itself remains the unit of workspace access (documented,
  not silently skipped).

**Deferred within K:** `ui_access_mode: restricted_sso_group` (LiteLLM UI
hard-gate on the group — one config key, but it can lock the admin out when
mis-valued; lands with its own measured checkbox). SMTP batch and the phone
checklists stay on their own lines.

**Status (2026-12-11): code landed.** Seed creates the three groups with
members at creation (labels converge on drift, removals stick); the gitea
phase ensures `<stack>-shared` + `Members` and rides the three sync flags on
add AND update; the renderer emits `litellm_jwtauth` only when
`GENERIC_CLIENT_ID` is present; the shared-core identity lane pre-creates the
team whose id is the claim string. The nested-map shape and per-element exact
matching are settled from the pin's source (ADR 0020 correction 15).

**§K box-verdict table (first deploy + first live login after this line
ships):**

| verdict | question | state |
|---|---|---|
| claim strings | does a live id_token carry `groups: ["<org>/gitea", "<org>/litellm", "<org>/team"]` verbatim | **PASS (2026-12-11, pass 6)** — the Gitea sync below is the claim proof end to end; note the built-in app's own `/api/oauth/userinfo` reads None: that endpoint answers per the *requesting* application's claim list, consumer app rows carry the Groups whitelist (correction 13) |
| Gitea sync | first group member login lands in `<stack>-shared.Members`; leaving the group + re-login removes (removal flag) | **PASS for add (2026-12-11, pass 6)** — team row created (corrections 18+19), browser-proven first login landed `clayton\|Members\|openmerge-me-shared` in the Gitea DB; removal leg rides a future group-leave test |
| config shape | does the rendered `litellm_jwtauth` survive proxy startup at v1.83.14 | **RESOLVED** — pass 4 crash-looped on `enabled` (correction 16); pass 5 armed it and hit the free-tier enterprise wall (correction 17): final shape is the parameter-only dict, flag deferred |
| jwtauth scope | does team-binding fire on browser SSO sessions at v1.83.14, or API-JWT calls only | **DEFERRED** — at the free tier the lane cannot arm without a `LITELLM_LICENSE` (correction 17); the claim-named team row keeps the pair warm for the flip |
| group API | `/api/update-group?id=<org>/<name>` accepts the live-row-echoed body like org/app updates (columns trap) | **PASS (2026-12-11, pass 6)** — all three group rows read back status ok with displayNames ('FileX Shared Folder', 'Gitea Access', 'LiteLLM APIs') and the full three-person rosters |
| LiteLLM team | `<org>/litellm` row present after shared-core pass; models = live roster; alias drift converges | **PASSING since pass 5** — "Created LiteLLM team 'openmerge-me/litellm' (LiteLLM APIs)" receipted in the install notes; `team/list` re-confirmed against the pass-6 install |

**§K/§H addendum (2026-12-11, walkthrough shoot):** the §K table's weld
assumption held only for seed-created people — ADR 0020 correction 20 shows
the OIDC `sub` rides the stored user `id`, which `AddUser` UUIDs for
console-born rows, and the id cannot be renamed afterwards ("The ID is
immutable."). The weld lane therefore keys on the stored id column and
welds every candidate shape (uuid + formula), the capture prop pins `id` +
`emailVerified` at creation with an emailVerified-only repair for stale
rows, and the studio's door lanes fill the PLAIN login name everywhere
(the org-known pages auto-prefix — correction 20's door-fill note). The
shoot re-built its fixtures after the pass-6 rebuild wiped storage:
shared-act.txt v1/v2 through the two persons' FUSE mounts (the demo
workspace's mount lane lands minutes after boot — mtime-probe, don't
panic; and v2 only lands once demo holds the `team` gate group — ADR 0020
correction 20's addendum: the vfs cache retries every 5 min and heals by
itself), and the .docx seeded through `upload-office-seed.mjs`, whose login
now races the client-side FileX→door bounce (sampling visible DOM at
domcontentloaded sees the pre-bounce page).

**2026-12-11, ADR 0020 correction 21 — the conversion errand is gone.** The
owner-visible symptom (`Coder shows email/password again`, door button
erroring) traced to the deferral never lifting: the owner's row was born
`password` and the only server-side conversion at the pin is the
`convert-login` browser two-step (the `login-type` route is GET-only, 405 on
writes; `coder users` has no `update`), which no pass had automated. The
pack now mirrors that handshake's completion write directly:
`_convert_coder_door_login_types` retypes casdoor-roster rows still
`password` to `oidc` via psql on shared-postgres (username OR email, one
batched UPDATE), in the coder pass before the re-apply decision and again
on every identity-timer tick. The document is re-measured from `/users/me`
so `CODER_DISABLE_PASSWORD_AUTH` ships in the same pass that converts, and
the password-align lane spares non-`password` rows instead of re-PUTting a
dead hash. **Verdict CLOSED the same evening (reference box):** the
shipping pass converted the owner row and fired the weld (its crash at the
secret upsert — an exec into the dying task, empty stderr — taught the
`_wait_for_password_door_welded` capability-door roll-oracle); the gated
second pass converged clean ("every roster identity already linked", secrets
synced); the note-hygiene third pass answered zero conversion notes and the
psql `UPDATE 0` command-tag artifact is now dropped. Fresh-context browser
receipts (run twice): the login page carries 0 email and 0 password inputs
with the single "Sign in with Casdoor" option; signing in lands on
`/workspaces`; `/users/me` reports `login_type=oidc`; `authmethods` answers
`password.enabled=false`; a direct password POST is `403 Password
authentication is disabled`. The gallery re-shot end to end through the
strict door lanes (`make all`, every coder shot door-only, demo prop torn
down after), and `screenshots/Makefile` gained `make door-verify` — the
repeatable form-gone assertion for any future box.

## Batch note (2026-12-14): mail + verdict refresh

- **SMTP batch executed on the internal relay** (no CF Email Sending creds):
  `CASDOOR_SMTP_HOST=<stack>-shared-postfix:587`, SASL-free; unauthenticated
  relays are now a valid `_build_smtp` posture and the planner plans postfix
  for casdoor even with no mail pack. Box receipts (bounce→SPF→`250 sent`)
  and the demotion of Email Sending to a RELAYHOST fallback live in ADR 0020's
  same-day addendum.
- Row 2 (FileX): auto-redirect PROVEN browser-side post-restart (the silent
  staging-CA degradation was fixed as ADR 0029 rollout fix 8).
- Row 3 (LiteLLM): license decision recorded above; no further box probe.
- Row 5: the two repo bugs were already fixed in correction-15 (pins exist).
