# Casdoor Identity Pack — Plan

**Worktree:** `/run/media/clay/Data/.local/share/opencode/worktree/82f48d/casdoor` (detached at `3637745` = origin/main; branch `feature/casdoor-idp` when implementing).
**Goal:** Replace "borrow Coder's users page + sync passwords everywhere" with a single identity portal (Casdoor) as the source of truth for people, wired into every surface. Decisive criteria (owner, Dec 8): one admin page for users; **tag-swap security upgrades** ("easy upgrades" is the requirement); Apache-2.0; small footprint; multi-admin-capable for a small team.

**Production policy (owner, Dec 8):** showmeseewhy is FROZEN — build and prove everything on a **disposable second VPS** (cheap Hetzner/Contabo minimum plan, tailnet-joined, full wizard install from scratch — which also re-validates the clean-install path). Nothing touches the live box until an explicit, separate go decision; the manual FileX/Gitea password fixes made today are the only production drift. Phase A's `sync-identities` roll to prod is likewise deferred, not implied.

## Decision record (measured 2026-12-08)

- Landscape stars today: Keycloak 38,288 / Authelia 29,865 / authentik 26,602 / **Casdoor 15,056** / Zitadel 15,740 / Logto 15,037. Chose **Casdoor** over Zitadel: image 56 MB compressed (232 MB unpacked ≈ Zitadel's 227 MB), **auto schema migration at startup** ("Casdoor updates its database schema on its own when it starts" — official docs; vs Zitadel's init→setup-job→deploy ritual and stepwise upgrade paths), no license-gated tiers, UI CSV import, LDAP/RADIUS servers as future bonus.
- Casdoor runs on **our shared-core Postgres** (official support: MySQL, PostgreSQL, SQLite, …) → no new DB container.
- Surface federation support confirmed: FileX docs ("delegate login to any OIDC-compliant IdP — Keycloak, Authentik, Auth0, Okta, Dex"); Gitea native `openid-connect`; Coder OIDC (login_type measured: both users are `password`, other type is `oidc`). LiteLLM: generic-OIDC UI SSO exists (corrected 2026-12-08 — see addendum matrix: Enterprise feature, free ≤5 users), so it ships as an optional flag, not the default. Dokploy stays local (break-glass).
- Owner decisions: initial deployer account **seeded by the wizard from `.install.env`**; every other person created **in Casdoor** (console UI or wizard CLI); the deployer's own login also becomes Casdoor-managed; multiple admins must be trivially added later.

## Today's measured facts (implement against these)

- Coder v2.39.4 `PUT /api/v2/users/{id}/password` by an admin session sets another user's password **without the old password** (all three bodies reached the "New password cannot match old" validation → authz passed).
- FileX `PATCH /api/admin/users/{id}` with `{"password": ...}` → `200 {"ok":true}` (used today to fix mailsonoliveira).
- FileX login throttle is per-account: "3 attempts left; the account is locked at failed attempt 5" — every wrong-password probe consumes strikes; design oracles accordingly.
- `parse_env_file` does **no quote stripping**: value after `=` is verbatim (matters for passwords containing `"`).
- Identity timer lanes are create-only today (`_sync_filex_identities`: "A person whose account already stands changes nothing here"); personal-password rule shipped in `6f5b6ec` (workspace boot re-syncs admin login only).

## Phase A — collaborator-password lane (small PR, ship first)

Keeps every surface aligned **today**, and becomes the LiteLLM/Dokploy-island glue + break-glass alignment under Casdoor.

- New env keys: `CODER_COLLABORATOR_PASSWORD_<LOGIN>` (login uppercased, `-`→`_`; value verbatim). Example: `CODER_COLLABORATOR_PASSWORD_MAILSONOLIVEIRA=Sd!>a2N"Ctei+!7`.
- New helper `parse_collaborator_passwords(values, roster) -> dict[login, str]` in `dokploy/coder.py`.
- Thread `collaborator_passwords: Mapping[str, str]` through: `sync_stack_identities`, `DokployCoderBackend._sync_filex_identities` / `_sync_gitea_identities` / `_sync_litellm_identities`, `_prestand_gitea_identities`, `_sync_filex_identities`, `_litellm_identity_lane` (assign `password = declared or stack_password` at create time).
- Drift align (only for declared people, only on existing accounts):
  - Coder: as-user login test (`POST /api/v2/users/login`, then `_coder_logout` — session-leak doctrine from `54801d4`); on failure → measured `PUT …/password` `{user_id, old_password:"", password, confirm_password, force:true}` + note.
  - Gitea: basic-auth `GET /api/v1/user` (login, declared); on failure → `PATCH /api/v1/admin/users/{login} {"password": declared}` (gitea basic auth is stateless — no lockout oracle needed; verify gitea lockout behavior on the scratch VPS).
  - FileX: login test (oracle consumes a lockout strike only while drifted; PATCH to declared on failure; success resets strikes).
  - LiteLLM: `ensure_user_identities` gains a per-assignment `password_locked: bool` — locked (declared) rows always re-upsert; others keep the drift-only rule (unchanged).
  - Notes: emit one line per align action ("Aligned FileX password for 'x' to the declared collaborator password."); zero-action for undeclared logins (behavior identical to today).
- Env-file warning note when a `CODER_COLLABORATOR_PASSWORD_*` key matches no roster login (typo catcher).
- Tests: parser (case, dash, empty), each lane (declared-seed / declared-drift / undeclared-passthrough), CLI `sync-identities` wiring. Green gates: `pytest -q; ruff check .; mypy .`.
- Scratch-VPS proof (prod untouched): on the fresh disposable install, create a demo collaborator prop (the `c53771a` pattern), give them a `CODER_COLLABORATOR_PASSWORD_*` key with a quote-hostile password, run `./bin/dokploy-wizard-remote sync-identities --host <scratch> …`, expect zero align notes, then break one surface deliberately and watch it heal next pass. (Applying mailson's real key on showmeseewhy waits for the go decision.)

## Phase B — Casdoor (shared-core service)

### Topology — shared-core service, not a pack (owner decision, Dec 8: “one of the first things set up, so we start using it right away”)

- **Placement: a shared-core service**, alongside Postgres, Redis, Postfix, and LiteLLM — the exact precedent LiteLLM already set (“always installed as core infrastructure… not a pack you opt into”). Consequence worth stating: **fresh installs are born federated.** shared-core applies before every pack, so the Coder/Gitea/FileX apps are created with their OIDC client id/secret already in hand — no retrofit pass on new boxes; “cutover” remains only the honest story for existing boxes (prod included).
- `CASDOOR_ENABLED` flag kept but **inverted in meaning**: default ON (opt-out documented for minimal boxes); on existing boxes a plain `modify` converges it in, like any other shared-core addition.
- One compose service inside `<stack>-shared`: `casbin/casdoor:<pin>`, `depends_on` shared-core Postgres (healthy), config via env: `driverName=postgres`, `dataSourceName=` **new database `casdoor` inside the shared-core Postgres server** (created in the same step that provisions each pack's database+role — the provisioning lane already does one per service; casdoor is just another), `httpPort=8000`, `runmode=pro` (beego spelling; measured at rung D), origin `https://auth.<root-domain>` (core hostname, tunnel route table gains `auth`).
- **Image pin discipline** like LiteLLM: `casdoor-image-pin.json` state file; generalize the upgrade gate — `upgrade --casdoor v3.x.y` mirrors `--litellm` (drift `--check`, snapshot, major bump needs `--allow-major`). Measured today: the upgrade apply already dumps shared-core Postgres with **`pg_dumpall`** (README's own upgrade section), so the new casdoor DB is captured by the existing snapshot path automatically — this becomes a verification assertion, not a code change. This is the security-patch story: one command bumps + restarts; schema self-migrates at boot.
- Ledger: `casdoor_app`, `casdoor_db`, `casdoor_seed` resource rows, tracked within the shared-core lifecycle → uninstall authority unchanged (drop DB, delete app). **destroy-data scope now includes the identity store**: everyone holds no valid session afterward, documented loudly.
- **Timing (the owner rule: everything except Dokploy rides Casdoor)**:
  1. **Dokploy bootstrap** — local auth only, deliberately NOT federated: it's the break-glass anchor (and speaks no OIDC at our pin).
  2. **shared-core compose up**: Postgres/Redis/Postfix healthy → **casdoor next** (`depends_on` postgres; schema self-migrates at boot).
  3. **Casdoor seed step** (same phase, after healthy): org, root admin, OIDC clients (`coder`, `gitea`, `filex`, +`litellm` when its flag is on), SMTP, roster import — client id/secrets written to state dir (`casdoor-clients.json`).
  4. **LiteLLM env render**: because LiteLLM shares the phase, `LITELLM_SSO_ENABLED=1` makes shared-core apply a two-step converge — deploy, seed casdoor clients, re-render litellm env with the client pair, redeploy once; after that it's noop, and with the flag off it's a single step exactly like today.
  5. **Every pack after** (coder, gitea, filex, …): each app is CREATED with its OIDC env pointing at the already-live, already-seeded Casdoor — SSO buttons exist at first render, zero retrofit on fresh boxes (pack phase ordering already guarantees this; no phase-order code change needed).
  6. **Identity lanes/timer**: first `sync-identities` pass reads the Casdoor roster from hour zero.
  Net: Casdoor is the first authenticated thing standing; Dokploy is the one honest exception, by design, so an IdP outage can never take the anchor's login with it.

  ```mermaid
  flowchart LR
    D["1. Dokploy bootstrap<br/>(local auth ONLY — the anchor)"] --> SC["2. shared-core up<br/>Postgres · Redis · Postfix"]
    SC --> C["3. Casdoor up + seeded<br/>org · admin · coder/gitea/filex<br/>(+litellm) clients"]
    C --> L["4. LiteLLM render<br/>(SSO env if flag on —<br/>two-step converge)"]
    C --> P["5. EVERY pack applies after<br/>Coder · Gitea · FileX · …<br/>born with OIDC env pointing at<br/>a live, seeded Casdoor"]
    P --> T["6. Identity lanes/timer<br/>read the Casdoor roster"]
    style D fill:#8b0000,color:#fff
    style C fill:#1a6b1a,color:#fff
  ```
  In one sentence: **Dokploy → Casdoor → everything else.** The red box is deliberately outside the federation (break-glass anchor, no OIDC at its pin); the green box precedes every consumer, so no surface is ever created that has to wait for, or be retrofitted to, the IdP.

### Seed flow (idempotent get-or-create, via Casdoor REST API)

New `CasdoorClient` (client credentials via a **service/application account** with a client_id/secret issued at bootstrap — pattern of `gitea-provisioner.json`; store as `casdoor-provisioner.json` in state dir):

1. Organization `<stack>` (display: root domain): bcrypt password storage, verified-email policy ON for admin-created users, password complexity policy.
2. Cert keypair (Casdoor generates; keep the data volume, assert on it post-deploy so a lost cert doesn't silently mint a new one).
3. Admin human user from `DOKPLOY_ADMIN_EMAIL` (login derived from email; email **verified**; `passwordType=bcrypt`; password = `DOKPLOY_ADMIN_PASSWORD` at seed; *subsequent changes live in Casdoor* — the boot-lane re-sync for this login becomes casdoor-owned, documented).
4. Applications (OIDC clients): `coder`, `gitea`, `filex` — redirect URIs to each surface's callback, PKCE, `response_type=code`, scopes `openid profile email`, `affiliate`/SSO enabled so one login spans surfaces; per-app sign-in page config (password + TOTP; passkeys optional later).
5. SMTP provider from new env keys (`CASDOOR_SMTP_*`) — wire to Cloudflare Email Sending (already own the domain) so invites/resets work.
6. Optional: IP allowlist to `100.64.0.0/10` + operator egress for the console; force-MFA toggle `CASDOOR_REQUIRE_MFA=1` for admins (post-Contabo doctrine: the crown jewel gets 2FA first).

### Upstream social providers — Google/Gmail and GitHub (owner ask, Dec 8): "add them by their Gmail (or GitHub) ID and they log in with it everywhere"

- **Mechanism**: register a Web-application OAuth client in Google Cloud Console (redirect `https://auth.<root-domain>/callback`), env keys `CASDOOR_GOOGLE_CLIENT_ID/SECRET`, add it as the org's upstream provider. Docs confirm 70+ providers built in and Google's `email_verified` claim is honored — Google-verified emails satisfy our **verified-email adoption doctrine at every surface**, so the Gmail lane strengthens, not weakens, the one-ID rule.
- **The flow the owner described is supported**: admin pre-creates the person with their Gmail address as email (password left empty) → person clicks **Sign in with Google** at `auth.<root>` → Casdoor links the provider identity to the existing account → Coder/Gitea/FileX/LiteLLM all adopt by that verified email. Per-person modes: **password-only**, **Google-only** (no password anywhere — Phase-A declared-password key simply not required for these people; the align-lane skips them), or **both** (Google linked, password kept as fallback).
- **First-measure item (decides seed ordering, scratch)**: Casdoor's exact rule when a social login's verified email matches a pre-created account — auto-link vs "confirm and link" vs create-duplicate. Measured before commit E; the fallback if auto-link is off is the admin-initiated invite link (Casdoor ships email-link passwordless sign-in per its docs, so a Google-only person never needs a password even in the strictest mode).
- **Security posture, stated plainly**: for Google-only people, *Gmail ownership = stack ownership* (Google-account takeover becomes the new crown-jewel vector; recovery-email hygiene is theirs, not ours). Mitigations we keep on our side of the fence: admin can unlink any provider identity in the console; the seeded admin (password + TOTP) is never Google-only; `CASDOOR_REQUIRE_MFA` still covers the console itself.
- **Gmail aliasing**: Google reports the account's canonical address (dots/`+tags` are aliasing at send time, not separate accounts) — the lane lowercases and adopts whatever Google returns; the exact claim value is in the same first-measure pass.
- Gallery gains: `casdoor-google-button.png` (the sign-in page choice), `casdoor-person-google-linked.png` (provider identity row), and verification step 22: Gmail-only prop signs into Coder → creates workspace → **never sees a seeded password anywhere**.
- **GitHub rides the identical lane** (owner: "same with GitHub — have those paths built in"): Casdoor's built-in GitHub provider, env keys `CASDOOR_GITHUB_CLIENT_ID/SECRET`, same redirect, same auto-link-by-verified-email measure item, same passwordless modes. For a person whose developer identity *is* their GitHub account, that's the natural seed key: add them by GitHub username + verified email, they click **Sign in with GitHub**, and every surface adopts by email. The provider list is symmetric config — Google and GitHub enabled together, per-person whichever they link.
- **Built-in consequence inside the workspace — `gh` becomes the third auto-auth CLI, measured path**: Casdoor **stores provider access tokens for linked accounts** (with refresh), so the lane can hand a GitHub-linked person's workspace a `gh`-usable token the same way commit C hands them their Gitea token — `gh auth login` never typed. This is flagged **measure-first, promise-second**: GitHub OAuth app token scopes + refreshability decide it on scratch; the fallback is honest and one command (`gh auth login`, browser hop, already-logged-in GitHub).
- **OpenCode web (and the Hermes webapp tile) auth gets fixed in this pass — measured today**: the tiles' basic-auth gate is baked with the **stack admin password** (`coder.py:539` → `OPENCODE_SERVER_PASSWORD = self._admin_password`, "one operator credential, not a second secret to lose"). A shared crown-jewel secret sitting in every collaborator's workspace file is exactly the posture the Contabo incident argued against.
- **The OpenCode tile goes fully click-through (owner's ideal, and it's the simple one)**: `opencode serve` already binds `127.0.0.1` and the tile is a `share = "owner"` subdomain app — the Coder proxy enforces the person's session *before* anything reaches port 4096, and the only process that can hit the bare localhost port is the person's own workspace (single-tenant by design; measured: each workspace container holds one user). So the serve password is pure friction theater for this surface: **remove the baked secret entirely → click OpenCode → lands logged in**, no prompt, no token dance. Identity chain: Gmail/GitHub → Casdoor → Coder session → tile. If the app's share setting ever widens to teammates, the proxy's ACL (not localhost basic auth) is what governs them anyway.
- **Hermes WebUI (Community) — DEPRECATED (owner decision, Dec 8)**. The whole surface goes in commit G's cleanup pass: the `hermes_webui` tile, the `nesquena/hermes-webui` clone+proxy lane (port 8788), its README table row, and any gallery shots. The **official Hermes Desktop (Web)** tile is the single Hermes surface — which it was always meant to be (the webapp-and-follow-ons plan called it "the primary chat tile").
- **One doctrine for all workspace tiles, now complete** (owner: session-in = logged-in, "just like VS Code Web"): **Coder session is the only human-facing gate; per-app secrets, when an app's architecture demands them, are machine-held and injected — never human-typed, never baked from the admin password.** Concretely: **VS Code Web** — already this (code-server trusts loopback; the proxy enforces the session). **OpenCode** — baked password deleted; `share = "owner"` + loopback bind means the gate adds nothing but friction (see above). **Hermes Desktop (Web)** — the official webapp's sign-in is fail-closed by its own architecture (measured: non-loopback host requires an auth provider; loopback-only gives an unusable one-use link), but the template already fronts port 9120 with its **own loopback front** proxying to the internal 9121 listener. Fix: the front **auto-injects** the basic-auth pair on proxied requests and the pair becomes a **machine secret generated per workspace at boot** (file at `~/.local/share/dokploy/`, no human ever sees or types it). Click the tile → real tab → logged in, no form — the redirecting-frame problem the tile comment describes disappears because there is no form to redirect. Verification 24's grep-assert stands, now covering all three: admin password appears in **zero** workspace files.
- **Passwordless sudo: already shipped, now made doctrine (measured on both live workspaces)**: `/etc/sudoers.d/nopasswd` → `coder ALL=(ALL) NOPASSWD:ALL`. This is why a Google-only person hits zero password walls inside their workspace: the trust boundary is the **Coder session** (→ Casdoor → Gmail/GitHub), not Unix — the workspace is their single-user machine, exactly the Codespaces/Gitpod posture. README states this once, plainly; the boot-time `sudo apt-get` lanes (fuse3, openssh-client) depend on it and will keep doing so.
- **Sudo: passwordless for everyone is the answer (owner simplification, Dec 8)** — keep the measured base-image behavior (`coder ALL=(ALL) NOPASSWD:ALL`) as the *shipped policy* for all person-kinds, documented as doctrine rather than inherited accident. The trust boundary is the Coder session (→ Casdoor → Gmail/GitHub/password); inside a single-tenant machine the person demonstrably owns through Coder, a sudo password is ceremony with a drift vector. The stack-password-as-sudo-password mechanism (lane writes password to Coder user metadata → boot `chpasswd` + sudoers flip, boot lanes go `sudo -S`) stays specced as a **default-OFF toggle** (`WORKSPACE_SUDO_PASSWORD=1`) for anyone who wants typed credentials on their own box — build the plumbing only if a real need appears, not by default.
  - Rejected alternative (owner floated, Dec 8, for the record): *set-a-password-on-first-sudo* (e.g. `passwd -e coder` forcing a change at first use). Declined because a locally-set password is unmanaged — Casdoor never learns it, the align-lane can't rotate it, offboarding can't revoke it — which is the mailson disease (local credential drift) this whole feature exists to cure.
- **Federated sudo — sudo verified against Casdoor itself (owner asked Dec 8; right idea, wrong layer)**: three workable routes exist — `pam_http` POSTing to Casdoor's REST `/api/login` via a tiny internal validator; `pam_ldap` against Casdoor's built-in LDAP server (bind semantics at our pin: measure); and `pam_oauth2` for a zero-typed-password browser flow through Google/GitHub. **Declined for the workspace** on a structural argument, not a taste one: the workspace is the person's single-tenant machine and they own it through Coder itself (can read shadow, rewrite sudoers, stop the container and edit the disk) — a PAM gate they can dismantle is theater, and it would trade that for a hard availability dependency (Casdoor down → can't `apt install` on your own box) plus two mechanisms for two person-kinds. **The owner's session-check refinement (Dec 8) is the correct form of the idea**: the gate already IS "they're logged in" — the workspace terminal exists only inside the owner's Coder session (→ Casdoor), so the check happens at the door, not per-command. For an *explicit* elevation gesture, an optional askpass-ticket helper (~30 lines: verify live Casdoor session, print `verified: <login> via Casdoor`, hand sudo a 15-min ticket — sudo's own timestamp UX, plus the affordance) ships as a default-OFF knob in commit C's family. **Endorsed as the Phase C candidate for the prod HOST**, and named precisely: not PAM-password-check but **short-lived OpenSSH certificates minted from a Casdoor authentication** (Teleport-style: click → cert valid N hours → host access *is* the session, passwordless, clock-revocable) — the industry shape of "prove you're the user by being logged in", and strictly better than the pam_* routes for a shared host.
  - One wrinkle, solved at the same spot: the boot lanes run `sudo apt-get` non-interactively and today lean on NOPASSWD. When the password exists, those ~3 call sites become `echo "$STACK_PASSWORD" | sudo -S -p '' …` — the script already has the value (it just chpasswd'd it). Failsafes unchanged: every privileged step logs and exits, nothing takes a workspace down.
  - Verification 25 (toggle variant, exercised even though default OFF): with `WORKSPACE_SUDO_PASSWORD=1`, password-mode prop's sudo prompt accepts their stack password, rejects wrong, follows a Casdoor rotation after reboot; social-only prop and default-OFF workspaces: `sudo` never prompts. Grep assert both: the **admin's** password appears nowhere in either workspace.
- Verification 23: GitHub-only prop signs in at every surface; `gh --version` present; token path measured (auto or one-liner, either documented honestly). Verification 24: two props' workspaces — A's OpenCode tile does not authenticate with B's password; admin password absent from workspace files (`grep` assert on the boot artifact).

### Surface wiring (with local-login fallback everywhere)

- **Coder:** OIDC via compose env (`CODER_OIDC_ISSUER_URL`, client id/secret, provider name, scopes). Migration detail: link existing users by verified email (flag: `link_existing_idp`-equivalent; measure at pin — Coder OIDC links by email claim when user exists). Workspace boot lanes (main.tf claim code) keep working unchanged (they key off email + provisioner token).
- **Gitea:** `openid-connect` provider in app.ini env; **`LINK_EXISTING_USER_BY_EMAIL=true`** so an existing row adopts the OIDC identity (mailson's on prod, the prop collaborator's on scratch) — verified in scratch proof (this is the migration keystone).
- **FileX:** enable SSO → OIDC via its settings API (exact settings path to measure at pin — the admin UI does it today; our one-ID doctrine already runs on verified email, so OIDC-created/linked accounts inherit the same rows; `Source` column flips Local → SSO).
- **LiteLLM:** unchanged API lane by default; assignment password = declared env password (Phase A). **Optional flag `LITELLM_SSO_ENABLED=1`** registers a fourth Casdoor application (callback `<proxy>/sso/callback` — LiteLLM's fixed path) and sets `GENERIC_CLIENT_ID/SECRET`, `GENERIC_AUTHORIZATION_ENDPOINT`, `GENERIC_TOKEN_ENDPOINT`, `GENERIC_USERINFO_ENDPOINT`, `PROXY_BASE_URL`, `GENERIC_CLIENT_USE_PKCE=true`, `GENERIC_SCOPE="openid profile email"`. Three measured caveats decide the default:
  1. **License cliff:** SSO is Enterprise; free only while ≤5 users (v1.76.0+; our pin qualifies). A small team that grows past five turns UI SSO into a purchase — the align-lane never does. Default OFF, flip is one env line when we choose.
  2. **Identity mapping:** LiteLLM looks users up by `GENERIC_USER_ID_ATTRIBUTE` (docs warn: must be unique-and-never-changes; unset defaults to `preferred_username`). We must measure what Casdoor puts in `sub` (uuid vs username) on the scratch box and either (a) point the attribute at a claim that equals our existing `user_id` (login) so SSO logins land **on** the API-created row (spend history, virtual keys preserved), or (b) accept first-login-provisions-a-new-user and adjust the lane to stop creating internal users when SSO is on. Measure with `ENABLE_SSO_DEBUG=true` (its own proof screenshot).
  3. Break-glass ships with the feature: `/fallback/login` works with local passwords even under SSO — matches our doctrine exactly.
- **LiteLLM SSO role model (docs-verified 2026-12-08 — the owner's "each person sees just their own keys" wish is native behavior):**
  - `GENERIC_USER_ROLE_ATTRIBUTE` (dot-paths supported, e.g. `"claims.role"`) points at a claim carrying the role; allowed values are exactly `proxy_admin`, `proxy_admin_viewer`, `internal_user`, `internal_user_viewer`. **The claim role takes precedence over the DB role on every login** — Casdoor groups become the authority.
  - Default for SSO-arrived users is `internal_user`, which in the UI sees **only their own virtual keys and their own spend** — the lane-minted `<login>-<workspace>` keys show up on their Keys page and nowhere else. The `proxy_admin_viewer` tier is the owner's "just view things" role (sees all keys/spend, cannot manage); `ui_access_mode: "admin_only"` locks UI entry to admin/viewer roles, and `ui_access_mode: {type: restricted_sso_group, sso_group_jwt_field: groups}` locks entry by group claim.
  - Team auto-join: `litellm_jwtauth.team_ids_jwt_field: "groups"` adds SSO users to LiteLLM teams whose `team_id` matches a claim value (teams are **not** auto-created — the lane creates them first, drift-only doctrine). Personal key creation can be gated per role via `key_generation_settings.personal_key_generation.allowed_user_roles`.
  - Wiring plan: the `litellm` Casdoor app gets a per-user role claim (admin gets `proxy_admin`, `litellm-viewers` group gets `proxy_admin_viewer`, everyone else lands `internal_user`); exact Casdoor claim shape (groups claim name, custom token attributes per app) is on the first-measure list; proof step: prop user SSO-logs into the UI, sees own two minted keys, cannot see the admin's keys; viewer-role user sees all read-only.
- **Dokploy:** unchanged local admin (break-glass).
- Rollback per surface = remove the provider env; local passwords still work (never disabled during migration).

### Identity lane pivot

- `sync_stack_identities` roster source flips from Coder `/api/v2/users` to **Casdoor org users** (login → email map, same shape; Coder becomes one more surface to adopt/create, via its admin API, `login_type: password` until a person's first OIDC login flips them).
- Timer semantics unchanged (`dokploy-wizard-identity.timer` still runs `sync-identities` every 5 min; it just reads the new roster authority). `--force-phase` and ledger behavior unchanged.
- Deprovision: disable in Casdoor → lane disables Gitea/Coder accounts (claim-ledger doctrine carries over; FileX disables via its users API). Delete stays operator-only, mirroring today.

### Validation & lifecycle

- Service verification: `GET /.well-known/openid-configuration` == 200; token-exchange smoke with the coder app's credentials (client_credentials or code flow stub); console reachable (303→login); all folded into `proof` + `inspect-state` (new "casdoor" state section: pin, apps, org user count, redacted secrets).
- Modify: drift check = image tag vs pin, app list vs desired, org user count, cert presence.
- Uninstall: retain-data keeps `casdoor` DB dumped to state dir before drop (same pattern as LiteLLM key snapshot).

## Migration (scratch-first; prod cutover deferred to the go decision)

Steps 1-4 run exactly as written **on the disposable VPS** with prop users; on showmeseewhy the same sequence replays later, with the real roster:

1. Phase A deploy (no behavior change for anyone; mailson gets the declared-password key).
2. `CASDOOR_ENABLED=1` → modify: deploys casdoor, seeds org + **clayton** (deployer) and imports existing roster (coder roster read → create casdoor humans with same emails; set each person's casdoor password to their current stack password — or generate + email link; choice at implement time, default: same-password carryover so nothing surprises anyone).
3. Flip providers per surface (one env line each), people log in, `Source` becomes SSO as identities link by email. Mailson's verified row (we hold his exact password today) carries the same string into Casdoor → zero visible change for him.
4. Local fallbacks stay on through one full usage cycle; optional hardening flip later (`CASDOOR_DISABLE_SURFACE_LOCAL=1` per surface, post-p1).

## Phase C (later, out of scope here)

- `dokploy-wizard users add <email> [--generate-password]` → Casdoor API (one credential everywhere via SSO; email invite).
- Multiple admins: add humans in Casdoor with admin role (console-native, no wizard work).
- Thin FastAPI "wizard panel" for env-keys/upgrades/self-run (`upgrade` verb behind confirm-token) — the non-identity wish list from today's discussion.
- Passkeys enforcement; LDAP server mode for any future surface that only speaks LDAP.
- **LiteLLM SSO license decision point:** flip `LITELLM_SSO_ENABLED=1` while ≤5 users (free, one env line + the debug-flow proof) and revisit at the sixth user — buy Enterprise, or stay on the free align-lane (fully functional, one extra password for that person only).

## Risks & mitigations

- Casdoor CVE history is real → tag-swap cadence exists *because* upgrades are trivial; pin + gate + dump-before-apply.
- Surface lockout during drift tests (FileX strikes) → align-oracle ordering: PATCH first attempt only after failed login, success resets counter; cap notes.
- Gitea/Coder email-link behavior at pins → measured in the same PR via scratch-VPS proof before merge (facts go in code comments, project doctrine).
- Single-maintainer-company dynamics → 56 MB image + SQL dump = fork-and-pin is cheap; ledger owns every artifact.
- Crown-jewel consolidation → break-glass local admin on every surface survives all phases; MFA-on-admin first; tailnet+tunnel only (Contabo 22-block stays).

## Build sequence — ONE branch, ONE PR (owner decision, 2026-12-08)

**Testing constraint (Dec 8 evening):** the build runs **offline-only** — `pytest -q; ruff check .; mypy .`, unit fixtures, and template HCL review. **No calls to showmeseewhy** (prod VPS must stay untouched and healthy through the owner's class tonight; not even read-only probes, and no modify/proof). Every scratch-VPS proof step in this document is marked **PENDING-VPS** at commit time and gets executed as a block later, when the disposable second VPS exists. The verification checklist (1–25) is the test plan for that block; the go decision sits behind it.

Branch `feature/casdoor-idp` from main, shipped as a **single big PR**. The ladder below is a **commit** ladder: each rung is an atomic commit (bisect/review still follow the old PR boundaries), every commit passes `pytest -q; ruff check .; mypy .`, and the scratch-VPS gates stay exactly where they were — they just fire per-commit instead of per-PR. The one real trade-off, accepted: review surface is large, so the commit messages carry the reasoning and the README/verification docs land with the code they describe.

**Prereq (updated Dec 9 — superseded by the seventh addendum):** the disposable-VPS acquisition is replaced by **openmerge.me (`«box-ip»`)**, which serves as both validation and reference box via the two-path loop (in-place ladder → repeated fresh reinstalls). Remaining file blocker before any remote run: openmerge.me's `CLOUDFLARE_ZONE_ID` + zone grant on the API token. Same SSH posture applies (and from Commit I onward, the wizard ships it itself).

1. **Commit A** — Phase A lane feature + tests + README section + scratch-VPS proof (`sync-identities` run on the disposable box, notes empty). **Includes the fourth addendum**: key-identity tuple (user_id/team/metadata on every minted + service key), extended reconcile sweep, orphan dashboard-key report.
   A2. **Commit B** — **FileX storage surfaces** (second addendum): `~/private` personal mounts + group-gated `~/shared[-name]` team mounts + `FILEX_SHARED_FOLDERS` config — rides the same template lane, independent of Casdoor (groups exist in FileX today); Casdoor becomes the click that manages membership in commit E.
   A3. **Commit C** — **Workspace toolchain + Gitea ready-state** (third addendum): `tea`/`gh`/`wrangler` pre-install + baked-issuer Gitea token mint + git/tea auto-config.
2. **Commit D** — shared-core service skeleton: compose addition (depends_on postgres), pin file + `upgrade --casdoor` gate, ledger, uninstall, inspect-state/proof wiring — scratch proof = casdoor healthy **before any pack deploys**.
3. **Commit E** — Casdoor client + seeding (org/cert/apps/admin/SMTP) + provisioner doc — scratch proof = second pass noop, cert stable.
4. **Commit F** — Surface flips + lane roster pivot + timer — on **fresh installs the flip is already baked** (clients exist before pack-apply, step 3 of the timing rule), so this commit is the **legacy retrofit** (prod included: one env line per surface + identity links) plus the roster pivot; scratch proof = full migration with `--strict-idempotency`, the prop collaborator signs in via SSO to all three, local fallback proven.
5. **Commit G** — Docs: README join-flow rewrite (diagram: wizard→casdoor→surfaces), AGENTS.md (new env keys, `upgrade --casdoor`, users flow), the `screenshots/casdoor/` gallery (fifth-addendum shots — captured on scratch after commit F, so they show finished behavior), break-glass/upgrade/backup drill evidence appended to `docs/verification.md`.
6. **Go decision (stays separate even though the code is one PR):** the showmeseewhy cutover — `dokploy-wizard-remote modify` with the casdoor service + the mailson env key, migration walk-through on the live box, prop-style verification, then `--strict-idempotency`. The branch freezes at merge; prod moves only on this explicit go.

## Open questions for owner (answer before PR 2)

**RESOLVED 2026-12-08 — owner accepted all defaults:**

1. ~~Org name literal~~ → **`showmeseewhy`** (stack-derived).
2. ~~Migration carryover~~ → **silent**: reuse each person's current stack password at seed.
3. ~~`auth.` vs `login.`~~ → **`auth.<root-domain>`**.

---

# Addendum (2026-12-08): auth matrix, flows, screenshot plan

## Executive summary

Casdoor becomes the one place a human is created, and every surface that speaks OIDC
adopts that human by verified email — the same one-ID doctrine the wizard lanes
already enforce, just with the roster authority moved out of Coder. Three people
sign in differently after this change: **the deployer** (unchanged passwords, new
optional SSO button, new console), **a brand-new person** (exists the moment they
are typed into one form, can reach every surface with that single credential), and
**a legacy person** (local account adopted by email; local password keeps working
until they choose the SSO button). Nothing about surface authorization changes —
only authentication authority.

## Surface auth matrix

| Surface | New-user auth path post-cutover | Federation? | Break-glass (local) | What the wizard owns | What the person owns |
|---|---|---|---|---|---|
| **Casdoor** (new) | the front door: password (+TOTP optional), passkeys later | — (is the IdP) | initial admin seeded from env | org, apps, seed admin, SMTP provider | user directory, passwords, MFA |
| **Coder** | OIDC login; account auto-provisioned (verified email claim) | ✅ `CODER_OIDC_*` env | keeps local `login_type: password` rows for deployer | compose env, client id/secret, template lanes unchanged | workspace + schedule (as today) |
| **Gitea** | OIDC login; existing row adopted via `LINK_EXISTING_USER_BY_EMAIL` | ✅ provider env in app.ini | provisioner + local admins keep working | provider registration env, claim-ledger doctrine | repos, keys |
| **FileX** | SSO → OIDC (docs-verified "any OIDC IdP"); account springs/adopts by verified email | ✅ settings via admin API | local login tile stays | app, SSO provider row, one-ID email rules | files, shares |
| **LiteLLM** | **optional** generic-OIDC UI login (flag, default OFF — license note below); password-**aligned** local login remains the free default | ✅ capable (v1.76.0+: `GENERIC_*` envs; callback `<PROXY_BASE_URL>/sso/callback`; PKCE supported; live pin is **v1.83.14-stable** — measured on the box DB + `shared_core.py` default — qualifies) — **but SSO is an Enterprise feature, free only up to 5 users** | yes, twice over: `/fallback/login` local form exists *and* the align-lane keeps every local password working | user upsert lane, declared-password align | virtual keys |
| **Dokploy** | unchanged (local admin) | ❌ (no OIDC at pin) | — | bootstrap + API keys | apps UI |
| **ONLYOFFICE** | rides the FileX session (office-editing auth is FileX-mediated) | ➡️ indirect | n/a | JWT + office-jwt state | nothing |
| **SSH (host)** | unchanged: key-only public, tailnet password (2026-11-23 hardening, `00-wizard-hardening.conf` overrides Contabo's `50-cloud-init.conf`) | ❌ (out of scope for IdP; optional Casdoor LDAP later) | — | `authorized_keys`, fail2ban jail | own keypair |
| **Moodle / DocuSeal** (packs exist) | OIDC-able the same way (both support OIDC); **not** in scope — flips become one env line each when enabled | ✅ capable | yes | same pattern applies | — |

Not-people actors stay out of scope, same doctrine as today: `gitea-provisioner`,
`filex-provisioner` (state-dir tokens), LiteLLM master key, Dokploy API key, SeaweedFS
secrets, workspace-minted child keys. The identity **timer stays Coder-roster-driven in
Phase B and flips to Casdoor-roster-driven in a named sub-PR (B4)** — between those,
a person created only in Casdoor is picked up when their first OIDC login creates the
Coder row, and the timer adopts them into the rest from there.

## The exact human journeys (step-by-step)

### A) The deployer admin (you) — before vs after, precisely

1. **Install-time (wizard)**: unchanged — `DOKPLOY_ADMIN_EMAIL`/`_PASSWORD` seed Dokploy,
   Coder, Casdoor org admin, FileX/Gitea provisioners. You are one login everywhere,
   as today; Phase B adds a **Casdoor console login** with the same credentials.
2. **Day-to-day after cutover**: you may keep using local passwords on every surface
   exactly as today (the boot-lane admin-re-sync rule for *your own logins* is unchanged).
   Optionally click "Sign in with Casdoor" at Coder/Gitea/FileX → single login, same
   account (identity link created at seed time for you since your rows already exist).
3. **Adding a person**: no longer at Coder's users page. One form in the Casdoor console
   (or `dokploy-wizard users add` in Phase C) — org, name, email, password (or invite
   email). The lane mirrors that into Coder (so workspaces and the roster still work),
   Gitea and FileX need nothing (they spring on first SSO login).
4. **Managing you**: password changes/MFA happen in Casdoor console; **local** surface
   passwords stay whatever the boot lanes sync them to until the optional
   `CASDOOR_MANAGED_ADMIN_PASSWORD=1` flip (Phase C) makes the boot lane pull the admin
   credential from Casdoor instead of env. Both modes are supported deliberately so
   cutover can't lock you out.

### B) A brand-new collaborator (the headline journey)

1. Admin (or you) opens `https://auth.showmeseewhy.com` → console → People → **Add user**:
   name, email, org, password typed by admin (or "send setup-link" once SMTP is on).
2. Casdoor stores them; email marked verified (admin-created is trusted — same
   assumption our FileX creates already exploit, measured today).
3. The identity timer mirrors the person into **Coder** (admin API create, same email/login)
   → the workspace template is immediately available to them; into **LiteLLM** (internal
   user, aligned password); Gitea/FileX intentionally untouched (they spring on first login).
4. Person visits `coder.showmeseewhy.com` → "Sign in with Casdoor" → arrives in Coder,
   workspace create button live — **one credential for the whole stack, set once**.
5. Same credential at FileX (SSO tile) and Gitea (provider button); accounts materialize
   on first arrival with verified email = the one-ID rule the boot lanes already follow.
6. They change their password in Casdoor → next day every SSO surface follows (they
   re-authenticate), and the LiteLLM lane aligns to the new value on its next pass
   (Phase-A align-oracle; the one surface whose local login we keep current gets the same string — and disappears as an island entirely if `LITELLM_SSO_ENABLED=1`).
7. Offboarding: disable in Casdoor → lanes disable Coder/Gitea (existing claim-ledger
   doctrine), FileX disable via admin API row flag, LiteLLM deactivate. Re-enable
   converges, exactly the today's behavior with the roster authority swapped.

### C) A legacy person (the mailsonoliveira pattern)

1. They already have local rows on several surfaces with a password that *isn't*
   anything's source of truth (today's incident).
2. Cutover seeds Casdoor with the same email/login and a password we set to their
   current working one (answer to open-question 2 decides carryover vs force).
3. Identity link recorded on their existing rows (surface-side linking is the
   `LINK_EXISTING_USER_BY_EMAIL` / FileX SSO-link / Coder admin attach; one command per
   surface in the migration lane, measured in PR 4 on scratch).
4. Day-to-day they may keep typing their old local password (still valid, forever
   unless disabled) or click SSO. Nothing forced — which is exactly why the migration
   is safe to leave half-done indefinitely.

## Diagrams (mermaid)

### Flow — one credential, five surfaces (what "make a user" looks like after)

```mermaid
flowchart LR
  ADM["Admin at Casdoor console<br/>auth.showmeseewhy.com"]
  subgraph CASDOOR["Casdoor (shared-core service)"]
    DIR["User directory<br/>org: showmeseewhy"]
    OIDC["OIDC provider<br/>3 clients: coder, gitea, filex"]
    SMTP["SMTP provider<br/>(Cloudflare Email Sending)"]
  end
  WIZ["Identity timer<br/>(sync-identities, 5 min)"]
  CODER["Coder<br/>users + workspaces"]
  GITEA["Gitea<br/>springs on first login"]
  FILEX["FileX<br/>springs on first login"]
  LITELLM["LiteLLM<br/>password-aligned lane"]
  ADM -->|add user once| DIR
  DIR --> OIDC
  DIR -->|roster read| WIZ
  WIZ -->|mirror person| CODER
  WIZ -->|align password| LITELLM
  CODER -.->|Sign in with Casdoor| OIDC
  GITEA -.->|SSO button| OIDC
  FILEX -.->|SSO tile| OIDC
  DIR -.->|invite or reset mail| SMTP
```

### Sequence — a brand-new person's first login

```mermaid
sequenceDiagram
  autonumber
  actor Admin
  participant CD as Casdoor
  participant TM as Identity timer
  participant CO as Coder
  actor NewPerson
  participant FI as FileX
  Admin->>CD: Add user (email, password, org)
  Note over CD: email marked verified (admin-created)
  TM->>CD: roster read (every 5 min)
  TM->>CO: create Coder user (same email and login)
  TM->>TM: LiteLLM internal user upsert (password align)
  NewPerson->>CO: first visit: Sign in with Casdoor
  CO->>CD: OIDC code flow
  CD-->>CO: id token (verified email)
  CO-->>NewPerson: workspace page, one credential for the stack
  NewPerson->>FI: Sign in with Casdoor
  FI->>FI: account springs (or adopts by email), one-ID rule
  FI-->>NewPerson: personal Files + shared folder
```

### Failure path — Casdoor down (break-glass reality)

```mermaid
sequenceDiagram
  autonumber
  actor Person
  participant CO as Coder
  participant CD as Casdoor
  participant AD as Dokploy (local)
  Person->>CO: Sign in with Casdoor
  CO->>CD: OIDC redirect
  CD--xCO: unreachable
  CO-->>Person: sign-in page still offers LOCAL form (legacy rows + deployer)
  Person->>AD: admin surfaces via Dokploy (untouched by this feature)
  Note over Person,CD: SSO outage degrades to pre-cutover behavior,<br/>never to lockout. This is a proof step, not a theory.
```

## Screenshot plan (feeds README, mirrors existing conventions)

New gallery folder `screenshots/casdoor/`, captured by an extended
`screenshots/demo_prop.py` (same prop doctrine: seed → shoot → tear down completely;
the scratch VPS is the shoot target, prod later). Every shot below already has a
Makefile-pattern lane; the prop password is redaction-safe.

| Shot | Filename | Proves |
|---|---|---|
| Casdoor console login page | `casdoor-login-page.png` | the front door exists, brandable, at auth.* |
| People table with deployer + demo prop | `casdoor-people.png` | **one page lists everyone**, status visible |
| Add-user form filled (prop) | `casdoor-add-user.png` | the entire "make a new user" gesture is this one form |
| Applications list | `casdoor-apps.png` | the 3 OIDC clients wizard created (secrets redacted) |
| Coder sign-in showing **Sign in with Casdoor** button | `coder-sso-button.png` | federation live at the flagship surface |
| Prop's Coder homepage post-SSO-login | `coder-sso-welcome.png` | first login created the account — no admin anywhere else |
| Gitea profile → Identities tab | `gitea-sso-identity.png` | claim-ledger doctrine survives federation (email-primary rule) |
| FileX login page, SSO tile | `filex-sso-tile.png` | the exact UI the collaborator wanted to work |
| FileX People table, prop Source=SSO | `filex-people-sso.png` | direct successor to today's screenshot (the one in this conversation's problem report) |
| LiteLLM internal users row, prop | `litellm-internal-user-reshoot.png` | the aligned password works for login (reshoot existing) |
| Casdoor session page (multi-surface SSO list) | `casdoor-sessions.png` | one login = visible single session across surfaces |
| Break-glass: Coder local form with Casdoor stopped | `breakglass-coder-local.png` | failure diagram proven, not asserted |
| MFA enrollment (optional TOTP) | `casdoor-mfa-enroll.png` | the crown-jewel posture from the Contabo lesson |
| *(if LiteLLM SSO flag flips)* SSO debug page + UI with the Casdoor button | `litellm-sso-debug.png`, `litellm-ui-sso.png` | the last password island optionally dissolved — with the `sub`→user_id mapping proven, spend history intact |

README changes: the "A second person joins" gallery (currently 3 shots + timer
diagram, README lines ~79-96) gets **replaced** by the Casdoor end-to-end walkthrough
using the table above in order, the flow mermaid replaces the timer-seeding note in
the join diagram, the architecture diagram gains the auth tile, and
`docs/verification.md` gains a § "identity federation" with the command-by-command
checklist (below). Day-2 ops: a "Making a new user" doc page — one screenshot each of:
add user, first login at coder, files ready at filex.

## Verification checklist (each becomes a step in the scratch proof)

1. `upgrade --casdoor --check` sane on a box that has no casdoor → "would add" honest.
2. Existing-box retrofit: plain `modify` converges casdoor in (shared-core addition): service healthy, `/.well-known/openid-configuration` 200, console login as seeded admin works.
3. `proof` (fresh-install order): casdoor stands **in the shared-core phase, before every pack** — assert at pack-apply time the coder/gitea/filex clients already exist, so each surface renders its SSO button at first deploy; `inspect-state` shows casdoor under shared-core; second pass = noop (with `LITELLM_SSO_ENABLED=1` the expected first pass = the two-step redeploy, then noop — assert exactly that).
4. Prop user in console → timer mirrors to Coder + LiteLLM within one tick (the seeded-120s proof pattern, reused); Gitea/FileX untouched (assert absence).
5. Prop signs into Coder/Gitea/FileX via SSO (headless-browser lane, the LibreWolf lesson from the incident: script the click, don't trust the tile) → identity rows exist, emails verified, prop's personal folder + shared mount correct.
6. Password change in Casdoor → all SSO surfaces follow at next auth; LiteLLM aligned within one timer tick; FileX login strikes untouched.
7. Disable prop in Casdoor → Coder+Gitea+FileX+LiteLLM disable on next tick; re-enable converges (mirror the today-behavior suite).
8. Delete prop → teardown matches `demo_prop.py` parity (zero residue; casdoor DB row gone, ledger updated).
9. Break-glass drill: stop casdoor container → deployer local logins at all three surfaces still work; note the exact degraded UX in docs.
10. Upgrade drill: bump pin minor (tag swap), boot auto-migration verified, tokens/clients/sessions survive, `--strict-idempotency` after.
11. Backup/restore drill: shared-core dump includes casdoor DB; restore on fresh scratch box reproduces login.

### Checklist addendum (2026-12-09, owner): the vision gate is the final test

26. **Full-gallery coverage, no exceptions:** every new or modified feature across
    rungs A–J ships its screenshot(s) in the gallery — not just Casdoor. The
    Casdoor table above is the identity half; the ladder delta below is the rest:
    - A (collaborator passwords, key identity tuple): reshoot
      `litellm-keys-with-users.png` — User + Team columns populated on the
      person's key row; add-user form carrying the declared password field.
    - B (storage surfaces): `workspace-mounts-tree.png` — `tree -L 1 ~` in a
      prop workspace showing `private`, `shared`, `shared-<folder>` side by
      side; a FileX folders admin shot showing the wizard-declared surfaces.
    - C (click-through tiles, toolchain, sudo): `tile-opencode-clickthrough.png`
      (one click, already logged in — no prompt frame), `tile-hermes-webapp-clickthrough.png`,
      `tea-repos.png` (tea born signed in), `workspace-git-push.png`,
      `sudo-passwordless-doctrine.png` (`sudo -l` header), and the
      `WORKSPACE_SUDO_PASSWORD=1` toggle variant (verification 25 pair).
    - D (Casdoor shared-core service): `casdoor-login-page.png` at `auth.<root>`
      (behind Access), `inspect-state-casdoor-section.png` (pin, source, app
      count, redacted secrets), `upgrade-casdoor-check.png` (drift report).
    - E/F (seed + surface flips): the full Casdoor table above plus
      `casdoor-google-button.png`, `casdoor-person-google-linked.png`,
      `litellm-sso-debug.png`/`litellm-ui-sso.png` if the SSO flag flips.
    - H/I/J (Actions runner, hardening-in-installer, baked base image):
      `actions-run-green.png` (workflow green → registry → webhook deploy),
      `sshd-key-only-first-boot.png` (`sshd -T` grep on a fresh box),
      `bake-manifest.png` + the reinstall-cycle boot-time delta table screenshot.
27. **PII scrub is a gate, not a hope:** every shot passes the deterministic
    redaction lane (README §gallery: every rendered pixel of the real root
    domain, zone IDs, account emails, IPs, tokens/passwords/keys, org display
    names). No shot merges that the scrubber did not emit; manual blobbing is
    not reviewable. The prop password stays scrub-safe by construction.
28. **Vision verification + delta-from-before is the last thing that runs:**
    open every merged shot with eyes (the harness is allowed, the eyeball is
    mandatory), compare against the pre-change gallery state, and confirm both
    (a) each intended change is visible in its shot, and (b) every unchanged
    surface looks unchanged — the delta review catches the regression a
    checklist item never sees (wrong theme, stale hostname, leaked real email,
    a password mid-frame, the tile prompting when it should not). Sign-off
    note lands in `docs/verification.md` § identity federation with the shot
    list and the delta verdict.

## Gaps considered (and where each lands)

- **Passkeys**: Casdoor has WebAuthn today; post-cutover convenience, Phase C decision.
- **SCIM**: not needed — the timer *is* our provisioning bus (mirrors today's shape).
- **LDAP server**: Casdoor ships one; the only consumer would be SSH or Moodle LDAP-auth — Phase C maybe, no reason to pay it now.
- **Single-sign-out asymmetry**: surfaces keep independent sessions (same as today); SSO *login* is single, SLO documented as best-effort per surface — don't promise what Coder/Gitea won't honor.
- **Casdoor data volume**: keys/certs/branding live on a volume → it rides the ownership ledger (`casdoor_data`) with destroy-data semantics spelled out.
- **Rate limiting on the IdP itself**: casdoor has built-in brute-force controls; expose the two env toggles, defaults per Contabo-lesson (strict).
- **`casdoor` CLI/SDK**: not needed; wizard's client rides the REST API like every other pack client.
- **What Casdoor still will NOT do**: manage the provider API keys (the OpenRouter/NVIDIA/env keys), Dokploy login, or run the wizard — those remain the Phase-C thin-panel or CLI conversation. The user portal and the admin portal are two different wishes; this plan completes the first, honestly.

---

# Addendum (2026-12-08, second): FileX storage surfaces — group-gated shared folders + personal mounts

## Measured ground (from today's lanes, template lines 326-620 and the box probes)

- `~/shared` is an **rclone FUSE mount over FileX's own S3 door** (`<filex>/s3`, rclone `provider=Other`, path-style — the AWS-checksum footgun is documented in the template), bucket `SHARED_BUCKET="Files"` — a FileX **team folder**, visible to every account, which is exactly why it's universal today.
- Each workspace mints its own S3 key labeled `<login>-<workspace>`; every write names a person + machine, overwrites snapshot into FileX's **version catalogue**, and the same lane lazily springs the person's FileX account by real email (admin adopted, manual accounts skipped, nothing can take a workspace down — background, log-and-exit).
- Box probe today: `GET /api/admin/groups` exists (returned `{"groups": []}`) — FileX has a **groups API**; the yellow "Exceptions" pill on mailson's row is very likely exactly such a group (to be confirmed as part of this work, not assumed).
- Consequence: FileX team folders are already membership-scoped by design — a person outside the group does not see the folder, and the S3 door enforces the same. The template mounts unconditionally today simply because every account is created into the `Files` visibility by default.

## Proposal: naming

**Owner decisions (Dec 8): `~/home` REJECTED (`/home/<login>/home` doubles the word). Final pick: `~/private`.** Candidates kept for the record:

| Rank | Path | Verdict |
|---|---|---|
| 1 | **`~/private`** | **CHOSEN (owner, Dec 8)** — exact antonym of `~/shared`, the pair is self-teaching ("private is yours, shared is ours"), no OS collisions, works verbatim in lane notes and README |
| 2 | `~/locker` | noun form: yours, persists, nobody else's; memorable and collision-free, mildly playful |
| 3 | `~/files` | matches FileX's web vocabulary, but the team bucket is also named `Files` today — docs confusion |
| 4 | `~/sync` | conveys persistence but promises a sync daemon; this is a live mount |
| 5 | `~/vault` | implies encryption/backup that isn't the point |

| Concept | Term | Why |
|---|---|---|
| Cross-workspace per-person mount | **`~/private`** — owner-confirmed | pairs with `~/shared` as its exact antonym; no doubled path segment; one word in every note: `"private: mounted"`, `"shared-lab: not a member of 'scientists'; skipped"` |
| Team mount (exists today) | `~/shared` (unchanged path) | no breaking change |
| Extra team mounts | `~/shared-<name>` (e.g. `~/shared-lab`) | one mount dir per bucket, same supervisor, one gate each |

(Previously proposed and rejected: `~/home` — the thing it stands for is exactly the NFS "home" concept, but the rendered path `/home/clay/home` loses on aesthetics.)

## The policy design (Casdoor groups in, FileX groups enforced, mount gated)

1. **One authority**: group membership lives in **Casdoor groups** (the portal the admin already clicks); the wizard's identity lane syncs Casdoor group → FileX group for every person (FileX's own SSO login path also records group claims — the docs say OS/LDAP/OIDC group claims land on the account at every sign-in, so the two paths converge on the same rows).
2. **Config**: one env key maps folder → group:
   `FILEX_SHARED_FOLDERS=Files:team` (default, today's behavior under an explicit name) plus optional extras `FILEX_SHARED_FOLDERS=Files:team,lab:scientists`. One wizard-managed FileX team folder + FileX group per entry; the lane keeps both in existence (drift-only, same doctrine).
3. **Mount gating**: the boot lane (which already queries `/api/admin/users` with the provisioner token) additionally reads the person's groups; for each folder in config, mount `~/shared[-name]` **only if the person holds the group** — otherwise the dir stays a plain folder and the lane notes `"shared-lab: not a member of 'scientists'; skipped"` (every failure already can't take a workspace down — the gate inherits that property).
4. **Opt-in, default OFF at cutover (owner-confirmed Dec 8, with one exception)**: the seeded `team` group gets **exactly one member — the deployer admin**. Everyone else (legacy teammates included) loses `~/shared` the moment the flag flips until the admin (Casdoor: one checkbox) adds them. Deliberately disruptive-on-purpose: it's the moment the "optional" promise becomes real, and the README shows the checkbox next to the person. New users never have it until joined.
5. **Personal mounts are not policy**: every person (and the seeded admin, same as today's "every workspace, the admin's included" rule) automatically gets their **private mount** (working name `~/private`, final pick pending owner) mounting their **own FileX personal storage** — the same account the team mounts already spring, the same minted `<login>-<workspace>` S3 key, the same hot-cache supervisor, the same **version catalogue rules** (personal storage is the same FileX object store on the same SeaweedFS pool with the same versioning — measured to confirm on scratch that a personal overwrite snapshots like a team one; the AI-token version helper generalizes per-mount for free).
6. **Costs**: per workspace +1 minted S3 credential and +1 rclone mount (the supervisor already supervises one; it becomes N — same file, same restart rules, same disk-backed cache sizes via existing `*_CACHE_SIZE`/`*_CACHE_AGE` knobs, now per-mount with the same defaults).

## First-measure-before-build list (scratch VPS, start of the FileX PR)

- `rclone lsd filex:` with a minted per-user key → **is the personal area an S3 bucket for that account, and what is it named?** If FileX serves personal storage under a per-account bucket (likely `Personal`/`Home`/`Files-<login>`), the mount is a config line. If it does not (team folders only over S3), fall back to a per-person team folder (`Files` semantics, membership = exactly that one person + admin) — slightly less elegant, identical UX inside the workspace, and the lane hides the difference.
- Confirm the "Exceptions" pill is a real group via `GET /api/admin/groups` + the row's group field (the API exists today — one call answers it).
- Confirm group-scoped S3 visibility (non-member key must get 403/empty on the team bucket — this is the security property the mount gate mirrors).
- Confirm personal-storage versioning parity (overwrite → version row; `shared-versions`-style helper works against personal).
- Casdoor group **and role** claim shape (claim names, group→claim mapping per app, custom token attributes on the `litellm` app carrying `proxy_admin` / `proxy_admin_viewer` / `internal_user`) for the sync lane and LiteLLM's `GENERIC_USER_ROLE_ATTRIBUTE` / `team_ids_jwt_field`.

## Verification additions (scratch proof, FileX section)

12. Person **not** in `team`: web UI shows no `Files` folder; S3 key lists no bucket; workspace keeps plain `~/shared`; lane note present. Join in Casdoor → FileX + mount appear at next boot (and the web UI at once).
13. Person in a second group (`scientists`) only sees/gets `~/shared-lab` — proves per-folder independence.
14. The private mount (`~/private`, working name) exists for admin + prop + legacy people automatically; write from workspace A, **delete workspace A entirely**, recreate workspace B, file still there (the cross-workspace promise, the same proof `~/shared` got); overwrite twice → version catalogue shows both, restorable.
15. Quota/version rules on personal storage match the team bucket (report in `docs/verification.md`).

**Measured 2026-12-10 (reference box, single-user stage):** the folder lane
lands `Shared` (legacy `Files` renamed in place, history kept), the `team`
group, admin membership, and the `editor` grant via the storages/grants
surface (see ADR 0018 addendum); `Private-clayton` exists, RBAC on, owner
granted, and the workspace mounts `~/shared → Shared` and `~/private →
Private-clayton` (`MOUNT_DIRS="private shared"` in the boot env file). The
bucket lane's own state reports `versioning_enabled: true`. Two overwrites of
one file **through the workspace mount** produced no FileX catalog row: the
S3 door writes land in the bucket (retained as bucket versions), while the
version *catalog* the UI history and `shared-versions` read is written by
FileX's own upload API. Still open here: the second-person (non-member)
visibility halves of 12–13 and the cross-workspace delete/recreate proof in
14, which need the collaborator roster.

## Where it lands in the PR sequence

FileX-pack work, two options, preference first: **(a) as its own PR right after PR 1** (works today — FileX groups exist independent of Casdoor; the gate just reads them) or (b) bundled into PR 4's surface flips. Casdoor's contribution is only the *admin click* that owns membership. New env keys land with it: `FILEX_SHARED_FOLDERS` (+ existing cache knobs per mount). README: new § "Storage surfaces: ~/private and ~/shared" replacing the current always-on wording, with a shot of the Casdoor group checkbox beside a person.

Owner answers received (Dec 8): personal mount name = **`~/private`**; opt-in default-OFF cutover **confirmed**, with the seeded `team` group carrying the deployer admin as its sole initial member (admin keeps `~/shared`, everyone else joins by checkbox).

---

# Addendum (2026-12-08, third): workspace toolchain + Gitea ready-state (owner ask)

## The wish

Every workspace, every person, from first boot: `git` authenticated to their **own Gitea account**, `gh` and the Cloudflare CLI present, nothing to configure. The one-ID doctrine applied to the developer surface — the credential is the person, minted per workspace, managed through the same lane machinery that already owns the FileX S3 key and the LiteLLM virtual key.

## What the template ships today (measured)

The provisioning block (main.tf ~68-101) installs: `curl git ca-certificates wget btop python3 fuse3`, OpenCode, Zellij, Node 24 (nodesource), and the Hermes agent; startup lanes add rclone (per-workspace FUSE mounts) and mint the per-workspace LiteLLM key via the **baked issuer key** pattern (main.tf ~145-165): issuer + label → deterministic token, labeled `<login>-<workspace>`-style, adopt-on-restart, rotate-the-issuer-and-it-remints, **any failure falls back to the shared baked key so boot never breaks**. That pattern is the template for everything below — no new machinery.

## Design

1. **Pre-installed CLIs** (same apt/tarball lanes as zellij — pin versions at build time):
   - `tea` — Gitea's official CLI (binary from gitea/tea releases → `/usr/local/bin`).
   - `gh` — GitHub CLI (official binary tarball; apt repo adds a keyring, tarball matches the zellij precedent better).
   - `wrangler` — Cloudflare's CLI (`npm install -g wrangler`; Node 24 is already there). Optionally also the newer `cf` CLI once it exits beta — same npm line, noted not promised.
2. **Gitea auto-auth (the ready-to-go core)**: a second baked issuer credential, `DOKPLOY_WIZARD_GITEA_ISSUER_TOKEN` — a scoped wizard-owned token allowed only `create user token` on behalf of users. At startup the workspace mints a **per-workspace Gitea token** labeled `<login>-<workspace>` (deterministic adoption + rotation semantics identical to the LiteLLM mint), scoped read/write repository + issues (exact category list measured against our pin in PR 1c). The boot lane then writes, all fail-safe:
   - `~/.git-credentials` (host-pinned `https://<login>:<token>@gitea.<root>`) + `credential.helper store`, and an `insteadOf` rewrite so `git clone gitea.<root>/…` and the clone-button URL both just work;
   - `tea login add` non-interactive (name `gitea`, token, url) → `tea` commands hit the person's own account;
   - `git config --global user.name/user.email` from `data.coder_workspace_owner` (claim: the provider exposes owner login/email — verify at build; else the person's Casdoor email arrives via the same bake channel).
   - Nothing person-typed, ever. Same springing rule as FileX: if the person has no Gitea row yet (SSO-only arrival), the gitea lane creates it first (provisioner already does this), so the mint always has a target.
3. **`gh` and `wrangler` are installed, not auto-authenticated — honestly**: their identities live outside our IdP (a GitHub.com account, a Cloudflare account). Boot seeds zero-config *defaults* (`git` identity is shared; `gh` gets a sane `git_protocol=https`), and the Day-2 doc says the one sentence each: `gh auth login`, `wrangler login` (or bake `CLOUDFLARE_API_TOKEN` per-person later — that's a scoped-token decision, Phase C, because the tunnel token is account-wide and must not leak to workspaces). Gitea is the surface we own end to end, and it's the one the wish actually centers on ("authenticated to their Gitia username").
4. **Casdoor tie-in**: the token lane is the same identity lane, so when Casdoor disables a person, the Gitea row disables (claim ledger) and every minted workspace token dies with it — revocation is already inherited. No Casdoor feature is *required* for this (it works today with provisioner-minted tokens); Casdoor just makes the roster above it single-click.

## Verification additions (scratch proof)

16. Fresh workspace for prop user: `git clone <own repo>` and `git push` with **zero manual auth steps**; `tea repos` lists their org; token visible in Gitea → Applications as `<login>-<workspace>`, and rotating the issuer re-mints (restart adopts, same semantics as LiteLLM key — mirror that test).
17. Prop user **disabled** in Casdoor/Gitea → old token 401s; workspace still boots (fail-safe).
18. `gh --version`, `tea --version`, `wrangler --version` present on a cold workspace; boot time delta vs today measured and noted (tarball installs are offline-cheap; the npm wrangler line is the only network cost — pin it behind the packs flag so boxes without the gitea pack don't pay).

## Where it lands

**PR 1c** (right after 1b, independent of Casdoor): template toolchain bake + gitea mint lane + tests; README "A workspace is ready" section gains the three CLIs and the zero-config clone proof shot (`workspace-git-push.png`, `tea-repos.png`) appended to the casdoor gallery table.

---

# Addendum (2026-12-08, fourth): LiteLLM keys must carry full person identity (owner ask — measured)

## Prod reality, measured tonight (shared-core Postgres, `showmeseewhy_com_litellm`)

`SELECT key_alias, user_id, team_id, metadata->>'managed_by' FROM "LiteLLM_VerificationToken"` returns 15 rows:

| keys | user_id | team_id | verdict |
|---|---|---|---|
| `coder-hermes`, `coder-workspace-issuer`, `dokploy-ai` (managed_by=dokploy-wizard) | **(null)** | their own wizard teams | service keys — team-owned is right, but no owner ever recorded |
| 12× no-alias keys | `default_user_id` | `litellm-dashboard` | **orphans** — UI-created under the default user; cleanup candidates for the ownership-ledger sweep (confirm unused first) |
| `coder-<login>-<workspace>` person keys | — | — | **ZERO exist on prod.** The whole per-workspace mint (main.tf, info-then-generate, retire-and-re-mint) has never run on this box — the Nov-23 template predates it and workspaces haven't restarted. Prod AI traffic today rides the shared baked key with no person on it at all. |

So the owner's eyes were right and slightly generous: it's not that keys lack a user field in the code (`/key/generate` payload sends `user_id: owner` + metadata) — it's that **no person-key exists in prod**, and the wizard's own keys carry no owner attribution either.

## Target: every key we generate carries the full identity tuple

1. **Person keys** (`coder-<login>-<workspace>`): `user_id=<login>` (the existing rows are already upserted with `user_id=login` — clayton `proxy_admin`, mailsonoliveira `internal_user` — so the join lands), `team_id=<person's team>`, `key_alias=coder-<login>-<workspace>`, `metadata={managed_by, coder_workspace, coder_owner, casdoor_user=<email>}`. Teams are the group vehicle: wizard-managed teams mirroring the roster (default org team now; Casdoor-group-derived teams later ride `litellm_jwtauth.team_ids_jwt_field` when SSO flips).
2. **Service keys**: `metadata.managed_by` (have it) **+** `metadata.service=<name>` + an `owners` metadata array, and user_id set to the deployer for keys that act on their behalf — so the UI never shows a nameless wizard key again.
3. **Reconcile sweep extends**: the admin-side sweep (which today re-scopes models and migrates alias/owner in place) additionally backfills `user_id`/`team_id`/metadata on any managed key missing them, and reports the 12 orphan dashboard keys for owner decision (delete or adopt). No workspace reboot needed for the sweep half; person keys appear on next workspace start automatically (the mint is info-then-generate, deterministic).
4. **Groups now, Casdoor later**: main already grants models via a *named access group* (3929678); this addendum makes the same group doctrine carry identity: access groups + teams come from the roster, so "apply groups and things like that" lands as: every key → team → group, every user → team membership, all lane-converged drift-only.

## Verification additions (scratch proof)

19. After one workspace start per person: `SELECT` shows person key with user_id=login, team_id=person's team, full metadata — and the **UI Keys table shows the User column populated** (screenshot `litellm-keys-with-users.png` in the gallery).
20. Sweep on a legacy box (the prod state reproduced on scratch): existing shared-key traffic keeps working; after sweep + one restart, zero keys with null user_id except deliberate service keys, which show `metadata.service`.
21. Orphan cleanup: dashboard-key report matches, chosen deletions ride the ledger (destroy-data semantics documented).

---

# Addendum (2026-12-08, fifth): build order — diagrams + step table (owner walkthrough)

## Runtime timing rule (final, owner twice-confirmed)

**Dokploy → Casdoor → everything else.** Dokploy bootstrap is the ONLY thing that predates Casdoor and the ONLY thing that never rides it (break-glass anchor, no OIDC at its pin). shared-core: Postgres/Redis/Postfix → casdoor (`depends_on` postgres, self-migrates) → seed (org/admin/coder+gitea+filex(+litellm) clients/SMTP) → LiteLLM render (two-step converge iff `LITELLM_SSO_ENABLED=1`) → every pack CREATES with OIDC env pointing at the live seeded IdP (SSO button at first render, no retrofit on fresh installs) → lanes/timer read the Casdoor roster. The existing phase ordering (shared-core before packs) already guarantees the pack half — no phase-order code change, just assertions in proof.

## Build order (line-by-line)

*(Row 0 and the tail were revised 2026-12-09 by the sixth/seventh addenda: openmerge.me replaces the scratch box; the PENDING-VPS block runs the two-path loop — in-place ladder, then repeated fresh reinstalls.)*

| # | Step | Gate ("done means") |
|---|---|---|
| 0 | **Env file**: VPS_HOST/ROOT_DOMAIN/TAILSCALE_HOSTNAME done & verified (probe: prod IP «prod-ip» ≠ new «box-ip»); password reuse = owner decision; REMAINING: openmerge.me `CLOUDFLARE_ZONE_ID` + token zone grant | owner edit; then box reachable, tunnels up |
| 1 | **Commit A** Phase A declared passwords + key-identity tuple (user_id/team/metadata on every key), extended sweep (no-reboot backfill), orphan report | pytest/ruff/mypy green; `sync-identities` on scratch, notes empty; DB shows User column populated |
| 2 | **Commit B** FileX storage surfaces (first-measure list first) | checklist 12–15 |
| 3 | **Commit C** toolchain preinstall + Gitea baked-issuer mint | checklist 16–18 (zero-auth push; disable→401; boot delta) |
| 4 | **Commit D** casdoor shared-core skeleton + pin + `upgrade --casdoor` + ledger | healthy BEFORE any pack deploys (checks 1–3); offline ✅; on-box ✅ (openmerge.me install f4, 2026-12-10: casdoor stood in shared-core before every pack, console live at auth.openmerge.me, discovery+JWKS public; `upgrade --casdoor --check` box run still open) |
| 5 | **Commit E** CasdoorClient + seeding + SMTP + roster import (silent carryover) | offline ✅; on-box ✅ for org/apps/users/clients (openmerge.me 2026-12-10: second and third passes `already_present`, documents persisted; first-measures landed the v4.35.0 contract — ADR 0020 rung F addendum); SMTP provider PENDING (`CASDOOR_SMTP_*` unset on this box); cert fingerprint measured **empty** — `get-cert?id=admin/cert-built-in` answers null at the pin, fingerprint lane needs its id re-measured |
| 6 | **Commit F** flips: legacy retrofit path (one env line/surface + email links), timer→Casdoor roster (B4), optional LiteLLM SSO with debug-flow proof | parts 1+2+3 ✅ on-box (coder OIDC env live; Gitea login source via the admin-CLI lane — env-to-ini alone proved inert on 28.4; roster pivot ran inside the coder phase; FileX flip pure env: boot-time takeover proven, `auth/methods` shows password+sso, start→302 with adopted client, break-glass 401-not-404; reseed semantics measured — ADR 0020 F-part-3 note); checks 4–7 + gallery-label decision open |
| 7 | **Commit G** docs + `screenshots/casdoor/` gallery via extended `demo_prop.py`, per ladder rung (checklist addendum 26–28: full-coverage shots for A–J, deterministic PII scrub, vision + delta-from-before sign-off) | full gallery; teardown parity (check 8); delta verdict in `docs/verification.md` |
| 7b | **Commit H** Gitea Actions + `act_runner` + Dokploy-webhook deploy (default-OFF flag, independent like B/C; deferrable) | CI/CD addendum proof: workflow → registry → webhook deploy → `<repo>-ci` rows in FileX versions |
| 7c | **Commit I** hardening ships in the installer (S-2): drop-in + fail2ban applied by the install phase itself | fresh-box proof: :22 key-only from first deploy; Contabo window closed permanently |
| 7d | **Commit J** `bake` + `--image-bundle` + baked workspace base image (seventh addendum) | offline: manifest/digest logic unit-tested; on-box: reinstall cycle with bundle, measured install/boot deltas |
| 8 | Drills (appendix evidence lands inside G): upgrade (pin swap, self-migration), backup/restore (pg_dumpall already covers casdoor DB), `--strict-idempotency` | checks 10–11 |
| 9 | **PROD GO (separate decision even though the code is one PR):** `dokploy-wizard-remote modify` showmeseewhy (casdoor + mailson key + retrofits), proof pass | inspect-state honest, second pass noop, mailson experiences zero change |

Single branch `feature/casdoor-idp`, single PR (owner decision 2026-12-08) — the table is the COMMIT ladder; each commit passes pytest/ruff/mypy, and commits B/C are Casdoor-independent and separately revertable inside the branch. Diagrams for this section (dependency flowchart, fresh-install sequence, person lifecycle) are the chat record of 2026-12-08; the topology/flow/sequence/failure mermaids above remain the canonical renderings.

---

# Addendum (2026-12-09): CI/CD — Gitea Actions + act_runner (owner-approved Dec 9)

## The decision

Stay lightweight: **no Woodpecker, no GitLab**. Ship **Gitea Actions** (the running pin `gitea/gitea:28.4.0-rootless` is well past its introduction) + the official **`act_runner`** container, chosen over Woodpecker primarily for **AI-tool synergy**: every code agent in Hermes/OpenCode writes `.github/workflows/*.yml` natively, so workspace-built sites get working pipelines without anyone learning a second dialect.

## The pipeline shape

1. Person builds a site/app in a Coder workspace (Hermes/OpenCode), commits `.github/workflows/ci.yml`, pushes to Gitea.
2. `act_runner` executes: test → `docker build` → push to **Gitea's built-in OCI container registry** (no external registry) and/or `rclone sync dist/ filex:Sites/<proj>` through FileX's S3 door (version catalog = free site rollback, same rules as every other bucket).
3. Deploy = **Dokploy webhook**: one bearer-authenticated curl redeploys the staging/production compose app against the freshly pushed image; tunnel route serves it. Test vs real site = two apps, one workflow, promote by tag/step.
4. Static test previews can ride FileX public share links directly — a real site graduates to the nginx+rclone serve app or an image app.

## Design points (all standard doctrine, restated for the new surface)

- **Runner containment**: `act_runner` runs pipeline YAML with docker-equivalent authority, so it gets its **own bridge network** with egress only to (registry, FileX S3, Dokploy webhook), capped concurrency, and its container pinned like every image we ship.
- **Not-people actors**: the runner registration token, registry creds, and per-repo CI S3 key (issuer-minted, labeled `<repo>-ci` — attribution in the version catalog, revoke with the repo) are provisioner-pattern service credentials, stored in the state dir, never human logins. Casdoor doesn't own them; humans SSO into the Gitea/Dokploy UIs that show their results.
- **Ledger boundary**: sites deployed via Dokploy through this path are Dokploy-owned and wizard-external (the ledger's stated rule: the wizard neither manages nor deletes them); any site that graduates to stack-citizen status returns as a pack.
- **Shipped as flag `GITEA_ACTIONS=1`** (default OFF → ON for our box): enables `[actions]` in app.ini via the pack's env, adds `act_runner` + its registration to the gitea compose, ledger rows `actions_runner`/`actions_registry`, runner image pinned, standard upgrade rails.

## Who can publish: the `web-deployers` group (owner ask, Dec 9)

Not every user gets external-site publishing. Three stacked Gitea-native locks, one Casdoor group behind them:

1. **Org-scoped deploy runner**: the `sites` organization owns the `deploy`-labeled runner — the only runner whose bridge network reaches the Dokploy webhook (and production registry push). Personal-repo jobs requesting it queue forever: no runner serves them the label.
2. **Org secrets only**: `DEPLOY_WEBHOOK` (Dokploy token) and the `Sites/` S3 key exist exclusively as org-level Actions secrets — invisible to personal repos.
3. **Team = group**: the org's `web-deployers` team (maintain/push; org option limits repo creation to the team, so new publishable sites are member self-service only) is **synced from the Casdoor group of the same name by the identity lane** — the same claim-sync feeding FileX folder groups and LiteLLM role claims. Grant = one checkbox at `auth.<root>`; disable converges on the next tick.

Result: non-members can still build/test (default runner, no deploy egress — measure at pin whether the Actions repo-unit itself can be org-restricted, safe either way); publishing is the group. The lane's group-sync config generalizes: one key lists group-gated surfaces (FileX folders, Gitea org team, LiteLLM roles), single authority, single checkbox. Verification: prop without the group → deploy job stays queued, webhook secret empty in env dump; join group via Casdoor → next tick the same workflow deploys; disable → queued again.

## The runner's own identity: infrastructure, not a person (owner asked Dec 9)

**No Casdoor user or group for the runner.** The IdP stays the realm of humans; the runner rides the provisioner-credential doctrine:

1. **Org-scoped registration token** (state-dir file, rotation like every mint) — the org scope *is* the boundary: it serves only `sites`-org jobs, which is half the publish-gate with zero extra machinery.
2. **A Gitea *machine account* `ci`** (Gitea-DB only, passwordless, invisible to Casdoor): owns the registry-push secret and the `Sites/` S3 key, so CI-produced artifacts are attributed to CI and the credential rotates without touching a person. Per-job tokens (checkout etc.) are Gitea-internal and automatic.
3. **Socket proxy, not raw socket**: the docker executor mounts a tiny allowlisted Docker socket proxy (containers/images/build endpoints only), so pipeline code can't mount the host through a rogue `docker run`. (Raw daemon access = host-root-equivalent; stated so nobody "forgets" it later.)
4. **Seeding rule (mirrors the shared-folder `team`)**: `web-deployers` seeds with the **deployer admin as sole member**; every other person is added manually by checkbox — default-deny publishing, exactly the intended surprise for new users.

## Where it lands

**Commit H on the same branch/PR** (opt-in flag, independent of Casdoor like commits B/C, deferrable without ceremony if the branch gets heavy). Proof joins the PENDING-VPS block: workflow green on push → image appears in the Gitea registry → Dokploy webhook deploys → CI-written files show in the FileX version catalog under the `ci` machine account.

---

# Addendum (2026-12-09, sixth): security review — findings, file fixes, promoted controls

Scope of this review: the new `.install-openmergeme.env`, the live-box posture (measured Nov 23 + probes today), and every design decision in this plan, boundary-by-boundary. Repo **source** is not yet written — a full six-phase code audit of the built branch is the pre-prod-gate artifact (see Open items).

## Findings

| # | Severity | Finding | Fix |
|---|---|---|---|
| S-1 | **HIGH (blocker-for-file)** | `.install-openmergeme.env` is **byte-identical to the live `.install-min.env`** — every key, including `VPS_HOST` (the live box's public IP), `ROOT_DOMAIN=showmeseewhy.com`, zone ID, and tailnet hostname. Run as-is, it targets showmeseewhy, not openmerge.me — the freeze-breaking install, silently. Also: the "line 10 commented alternative password" does not exist in the file (line 10 is blank) — an edit that was thought made wasn't. | Edits below, five lines. |
| S-2 | **HIGH (process, recurring)** | The Contabo lesson is still a manual scar: cloud-init forces password SSH on every fresh box until our drop-in lands, and hardening currently ships by hand. Every new box re-opens the same from-provisioning-to-install window. | **New Commit I: hardening ships inside the wizard** — `00-wizard-hardening.conf` + fail2ban (systemd backend, polling, recidive, tailnet+egress ignoreip) applied by the install phase itself, before packs, in every proof. The window closes permanently for every future box, not just this one. |
| S-3 | MEDIUM | Root password reuse: the file's active value **is the live box's current root password** — itself the post-incident rotation of a leaked credential — now duplicated onto a second Contabo box (same panel, same node-class risk). | New unique root password for the new box before/at install; keep the old value only in the prod env file. |
| S-4 | MEDIUM | One shared Cloudflare API token across boxes: it must now also carry the openmerge.me zone, widening a single credential's scope across both domains. | Issue a **per-box, zone-scoped** token for openmerge.me (CF tokens are free; blast radius shrinks; prod token untouched). |
| S-5 | MEDIUM (design) | Casdoor org self-signup must be **explicitly OFF** — an internet-facing auth portal with signup enabled + working SMTP is a public account factory and a mail-quota/phishing surface. | Seed step asserts `org.allowSignup=false`; invite/admin-created only. Goes into commit E's config + a unit test. |
| S-6 | MEDIUM (design, promoted) | Console hardening defaults promoted: `CASDOOR_REQUIRE_MFA=1` for admins on day one (Contabo doctrine: crown jewel gets 2FA first — enroll after identity links, never mid-migration) and optional Cloudflare Access OTP in front of `auth.<domain>` for admins. | Written into the env template + PR 3 proof (`casdoor-mfa-enroll.png` already in the gallery). |
| S-7 | LOW | Shared machine secrets in plaintext inside the workspace (`~/.git-credentials`, tea config, Hermes front secret file) — accepted posture for a single-tenant machine; the tenant is the only reader. | Documented, once, in Day-2. |
| S-8 | LOW | Same Tailscale auth key duplicated across boxes; keys are reusable. | Mint a one-time-tagged key for the new box (env line changes anyway). |
| S-9 | INFO | Hygiene verified: env files are `0600 clay:clay`; `.gitignore` line 32 `.install*.env` covers the new filename; `ALLOW_LITELLM_MODELS_FOR_NEW_USERS=FALSE` parses correctly (code compares `== "true"`); local-LLM upstream is plain HTTP **over tailnet** — acceptable, named. | — |

## Required edits to `.install-openmergeme.env` before any remote run

1. `VPS_HOST` → the new box's public IP (line 8).
2. `VPS_ROOT_PASSWORD` → **fresh unique password** for the new box (line 9; the intended line-10 alternative was never written into the file).
3. `ROOT_DOMAIN` → `openmerge.me` (line 16 — the file's own comment at line 13 already says so).
4. `CLOUDFLARE_ZONE_ID` → openmerge.me's zone ID (line 34).
5. `CLOUDFLARE_API_TOKEN` → new zone-scoped token (line 35; finding S-4).
6. `TAILSCALE_HOSTNAME` → `openmerge-me` (line 97; two tailnet machines cannot both be "showmeseewhy") and a fresh one-time auth key (line 96, S-8).

## Design-level review verdict (what's already solid, by boundary)

- **Public attack surface**: tunnel edge only + filtered :22, key-only public SSH, tailnet-password fallback (shipped, proven Nov 23). Post-plan, the one new public listener — `auth.<domain>` — arrives with: pin+gate+dump upgrade rails, built-in brute-force controls with strict defaults, signup off (S-5), optional console allowlist, MFA-first admin policy (S-6), break-glass local auth on every surface, and Dokploy itself deliberately unfederated so no IdP event can lock the anchor.
- **Identity integrity**: adoption only by **provider-verified emails** (Google asserts; admin-created marked verified — trusted-admin assumption already exploited by FileX creates); group/role claims are admin-side artifacts users cannot self-assert; claim shapes on the first-measure list.
- **Credential topology**: humans → one Casdoor credential; non-people actors (provisioners, issuer keys, runner registration token, `ci` machine account, Dokploy API key, provider keys) → state-dir, 0600, rotation-by-lane. The admin password leaves workspace bakes entirely (tile-auth pass + sudo doctrine).
- **Workspace trust model**: single-tenant machines, session-in = logged-in; sudo doctrine documented; runner = org-scoped with socket-proxy containment — **needs_validation** at build: proxy endpoint allowlist containment (a permissive socket proxy still permits container-level escapes) and Gitea org-runner/org-secrets availability at the 28.x pin. Both land in the PENDING-VPS block with safe fallbacks already specced.
- **Revocation/rollback**: disable-in-Casdoor → all surfaces+tokens on next tick; `~/shared` default-deny groups; FileX strikes respected by the align-oracle; destroy-data eats the identity store, loudly documented; backups via pg_dumpall already cover the casdoor DB.
- **needs_validation register** (unchanged from first-measure list, now formally): personal-storage-over-S3 shape, group-scoped S3 403, Casdoor group+role claim shapes, Gitea token categories, social auto-link semantics, Actions org-scope/secret availability, socket-proxy containment, Casdoor LDAP claim feed (if ever). None blocks offline build; all gate the prod go.

## Open item (pre-prod-gate)

**Full six-phase code audit** (skill workflow, coverage-ledger, independent verification) of the built `feature/casdoor-idp` branch — the design is reviewed; the *code* hasn't existed until now. Recommended as the last step before the PROD GO row, on the scratch box, before showmeseewhy is touched.

## Addendum to the addendum: file re-check after owner save (same day, 16:16)

Owner edits saved after the initial read: `VPS_HOST=«box-ip»` (new box), `ROOT_DOMAIN=openmerge.me`, `TAILSCALE_HOSTNAME=openmerge` — verified on disk. Corrected dispositions:

- **S-1 → RESOLVED** (was true at first read: edits were unsaved; the "byte-for-byte" statement described that moment).
- **Trailing whitespace on VPS_HOST** → cosmetic only: `parse_env_file` strips values (verified in `state/env.py:28`); still worth deleting for hygiene.
- **S-3 → owner-acknowledged decision**: root password deliberately identical to prod (same operator, same vendor; single blast radius accepted). Risk note stands: one leaked password now opens both boxes.
- **S-8 → half-resolved**: hostname collision fixed (`openmerge`); the shared Tailscale auth key remains (low).
- **STILL OPEN — the last blocker (S-4)**: `CLOUDFLARE_ZONE_ID` is still showmeseewhy's zone. Before any remote run: paste openmerge.me's zone ID (line 36) and grant the API token Zone:DNS edit on the openmerge.me zone (or mint a fresh zone-scoped token). Without this the wizard writes tunnel DNS into the wrong zone.

---

# Addendum (2026-12-09, seventh): validation strategy v2 — openmerge.me IS the box — and Commit J, baked ready-to-go images

Probed tonight: showmeseewhy's public IP is `«prod-ip»` ≠ the new `VPS_HOST=«box-ip»` — the install targets only the new box, verified with evidence, not vibes.

## Validation strategy v2 (owner directive Dec 9 — supersedes the disposable-scratch prereq)

openmerge.me is a real reference box, and the test plan exploits that with **two complementary paths** — the two halves of converge-first doctrine:

1. **Install today** (current `main`, pre-Casdoor) → box stands up mirroring showmeseewhy's shape (same packs, same admin, same provider keys — deliberate). Validates today's install UX on a virgin box.
2. **The ladder in place**: apply commits A→J as a sequence of `modify`/`upgrade` increments — "piece components." Each rung: apply, `inspect-state`, drill that slice, troubleshoot, fix **as real branch commits**. This is exactly what showmeseewhy will one day face — convergence from a prior state.
3. **Wipe and redo**: `uninstall --destroy-data` + fresh `install` from the finished branch → repeat reinstalls until cold install is *boring*: one command, no manual steps, notes empty, measured time in `docs/verification.md`.
4. Optional per-cycle: rerun the ladder on the reinstalled box — proving fresh-install end-state ≡ in-place end-state, forever.

**showmeseewhy stays frozen throughout.** Prod cutover remains the separate GO #2.

## Commit J — `dokploy-wizard bake`: ready-to-go images (owner idea, verified and specced)

The pain: cold installs are dominated by image pulls (AGENTS.md: 10–20 min, up to 60 on slow links); workspace boots additionally run apt/curl/npm every start.

- **`bake --dir <path>`**: pull every stack image **by pinned digest** (dokploy, pgvector, casdoor, litellm, seaweedfs, gitea, filex, docuseal, coder, cloudflared, redis, postfix, + the workspace base image), `docker save` into a bundle + `manifest.json` (name, tag, sha256, pin-file provenance). **Zero env in the bundle** — every wizard value is runtime env at compose time (verified across pack renderers), so one bundle serves every domain.
- **`install/modify/upgrade --image-bundle <path>`**: `docker load` + digest assert against the manifest, registry pull only on miss. Pin bump ⇒ re-bake (the manifest says so precisely, no silent drift).
- **The bigger win — workspace base image**: bake `openmerge-workspace-base:<pin>` = Ubuntu + commit-C toolchain (git, rclone, tea, gh, wrangler, node, fuse3, OpenCode, Zellij). The template swaps `codercom/enterprise-base:ubuntu` + boot-time install storm for it (param overridable). Workspace boot becomes chpasswd/sudoers/mounts/token-mints only — no per-boot network installs; cold boots drop from minutes to seconds; apt/CDN hiccups can no longer make a workspace flaky.
- **Dogfood later, bootstrap now**: once openmerge.me's own Gitea registry is up, re-bakes can push there (the stack hosts its own bundles); the file bundle stays the bootstrap path — no chicken-and-egg.
- **Supply-chain (audit carryover)**: pull-by-digest from official registries, manifest pinned, load-verified, no secrets inside; re-bake cadence rides the same pin/upgrade rails as everything else.
- **Provider-snapshot option (doc-only recipe)**: Contabo custom images — snapshot the finished openmerge.me box, boot same-region boxes from it for instant installs; the OCI bundle is the portable artifact, the snapshot is disposable convenience.

**Where it lands**: Commit J (after I; offline-testable: bake/save/load logic + template param are unit-testable, bundle production happens on the box). Joins the two-path loop: the reinstall cycles (step 3) run with `--image-bundle`, with measured install-time and workspace-boot deltas recorded.
