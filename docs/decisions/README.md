# Architecture Decision Records

The *why* behind the stack, one file per decision, in [Nygard ADR
format](https://github.com/joelparkerhenderson/architecture-decision-record)
(Context → Decision → Consequences) with the fields this repo adds: status,
decision date, and the **implementing commits** — so any record can be walked
back to code.

**Read this index before changing doctrine.** If a record says *measured on
the box*, the fact beat a plan assumption somewhere; re-derive from the
commits, not from memory.

## Lifecycle rules

- Statuses: `Proposed` → `Accepted` (with the implementing commit) →
  `Deprecated` / `Superseded by NNNN`.
- **Supersede, don't rewrite.** An accepted ADR's Context/Decision text is
  history; append a dated addendum section if the reasoning evolved, or write
  a new ADR that supersedes it. Status-line annotations (like 0008's roster
  note) are allowed because they only point forward.
- Every behavior-changing decision ships **with** its PR/commit. Retro-captured
  records (0001–0015, captured 2026-12-09 from `git log`) carry the real
  deciding date.
- Measured facts belong in code comments *and* the ADR that acted on them;
  plans of record (`docs/plans/`) cite ADR numbers instead of restating them.

## Index

### Shipped doctrine

| # | Title | Status | Decided | Implementing commits |
|---|---|---|---|---|
| [0001](0001-dokploy-is-the-control-plane.md) | Dokploy is the control plane | Accepted | 2026-04-08 | `f34f17d` |
| [0002](0002-cloudflare-tunnel-only-ingress.md) | Cloudflare Tunnel-only ingress; HTTPS-only at the box | Accepted | 2026-11-18 | `c26437f` `4b0a306` `96920c3` |
| [0003](0003-shared-core-not-per-pack-infrastructure.md) | Shared core: one Postgres/Redis/Postfix | Accepted | 2026-11-17 | `7b106d4` `96920c3` |
| [0004](0004-one-coder-template-stable-workspace-name.md) | One Coder template; stable workspace name | Accepted | 2026-11-17 | `dd78ba9` `444bfaf` `ae339f4` |
| [0005](0005-pin-by-digest-gated-upgrades.md) | Pin by digest; gated upgrades | Accepted | 2026-11-17 | `0d3ac80` `42683e7` |
| [0006](0006-ownership-ledger-is-the-uninstall-authority.md) | The ownership ledger is the uninstall authority | Accepted + addenda 2026-12-11 (physical teardown; pass-3: compose.DELETE not .remove, x-api-key, tolerant loop with resumable ledger, destroy-data tailnet logout; pass-4: tunnel 1022 drain-race retry — 2026-12-11 addenda: ladder now 10x30s (~13.6 min) after three fresh-proof teardowns measured Cloudflare's connection expiry at ~15 min — in-pass waits converge natural teardowns, the ledger-retry owns force-kills, uninstall GC of the auth-probe project; pass-5: quiescence became a force-removal lane (compose.delete eats the row, not the instances)) | 2026-11-19 | `ef15642` `80dd116` `143401f` |
| [0007](0007-convergence-first-modify.md) | Convergence-first modify; `--force-phase` | Accepted | 2026-11-19 | `a503a88` |
| [0008](0008-one-id-identity-lanes.md) | One-ID identity lanes (roster → all surfaces) | Accepted, roster pivot pending 0021 | 2026-11-18 | `c4ce7d6` `e69c264` `ebca77c` `0afd5a0` `6f5b6ec` `54801d4` `c53771a` |
| [0009](0009-one-stack-password-for-humans.md) | One stack password for humans | Accepted, extended by 0016 | 2026-10-14 | `5317f7d` `3b3bf4b` `3fad887` |
| [0010](0010-workspace-keys-minted-not-shared.md) | Per-workspace LiteLLM keys; named access group | Accepted, completed by 0017 | 2026-11-18 | `c26437f` `2fd40bd` `489e6f4` `3929678` |
| [0011](0011-model-autosync-by-name.md) | Model autosync by name | Accepted | 2026-10-14 | `5a8e559` `0171723` `b92f553` |
| [0012](0012-filex-on-owned-storage-replaces-nextcloud.md) | FileX on owned SeaweedFS replaces Nextcloud | Accepted | 2026-11-18 | `96920c3` `1ee15ce` `446b522` `ca1abb3` |
| [0013](0013-gitea-first-class-private-by-default.md) | Gitea first-class, private by default | Accepted | 2026-11-18 | `fcfa5f9` `c6263b0` `561a7d1` |
| [0014](0014-plan-of-record-and-box-proof-culture.md) | Plans of record; merges ride box proof | Accepted | 2026-11-17 | `876d301` `30d1ee3` `8e947c3` |
| [0015](0015-demo-prop-is-a-lifecycle-fixture.md) | The demo user is a capture prop | Accepted | 2026-11-19 | `1da7ba3` `c53771a` `0afd5a0` |

### On the `feature/casdoor-idp` ladder (Accepted when the rung lands)

Rungs **A**, **B**, **C**, **D**, and **E** have landed; their records carry
`Accepted` status below.

| # | Title | Ladder rung | Notes |
|---|---|---|---|
| [0016](0016-declared-collaborator-passwords.md) | Declared collaborator passwords (`CODER_COLLABORATOR_PASSWORD_*`) | **A** ✅ Accepted | Extends 0009; align oracles per surface's lockout behavior |
| [0017](0017-litellm-keys-carry-full-person-identity.md) | Every LiteLLM key carries the identity tuple | **A** ✅ Accepted | Completes 0010; sweep backfills without a reboot |
| [0025](0025-openmerge-me-reference-box-two-path-validation.md) | openmerge.me reference box; two-path validation; prod frozen | **A** ✅ Accepted | Effective immediately |
| [0026](0026-dokploy-cli-operator-lane.md) | Official `dokploy` CLI = operator read/verify lane; wizard stays sole writer | **J** | ✅ Accepted (2026-12-12 box-verified v0.30.7); minted-key recipe + `AUTH_TOKEN`/rate-limit/list traps in AGENTS.md; ledger (0006) still the sole lifecycle authority |
| [0027](0027-cli-first-interaction-doctrine.md) | CLI-first: real CLIs are the interaction lane, API only for measured gaps | **A** | ✅ Accepted (2026-12-12 operator directive); amends 0026's product-lane clause; **Dokploy token lanes migrated same night** (2026-12-12 addendum: CliApiClient + nodejs host lane + transport factory; measured gaps: presence-only booleans, schedule list `--id`); **cf verb-audit measured same night** (second addendum: tunnels/dns/ssl/zones/apps/idps verbs exist; app-scoped Access-policy CRUD and machine-output mode do NOT → networking lane stays API, cf stays operator lane, re-audit when cf grows policy verbs); **verification plan closed same night** (box receipts: nodejs remediation fired, prereq pass, full lifecycle + 28-spawn CLI argv trace on a real mutation pass); casdoor exception stands |
| [0028](0028-host-swap-convergence.md) | Host swap convergence: percent-of-RAM OOM insurance on every pass | **A** | ✅ Accepted (2026-12-12 operator directive "I like swap files"); `HOST_SWAP_PERCENT` (default 50) / `HOST_SWAP_MAX_GB` (default 16), grow-only, plan-neutral by construction; surfaced when the reference box (sold 12 GB, MemTotal 11.68 GiB → floors to 11) tripped the Full Pack Set gate adding matrix — the classifier now rides `HOST_MEMORY_GB` and `HOST_SWAP_*` as machine declarations, not unmodeled changes |
| [0018](0018-private-by-default-shared-by-optin.md) | `~/private` all; `~/shared` group-gated, default OFF | **B** ✅ Accepted (+G; 2026-12-10 addenda: FileX admin surface measured — folders are storages, PATCH-rename in place, grants via `POST /api/files/permissions` storage-URI paths, naming doctrine `Shared` + `Private-<login>` on the versioned bucket; door-vs-backend creds trap + sync repair, kind-scoped grant revoke; final posture: uniform owner grants — every private row carries exactly one, chip on all rows alike) | Extends 0012 |
| [0019](0019-baked-toolchain-clickthrough-tiles-nopasswd-sudo.md) | Baked toolchain; click-through tiles; NOPASSWD sudo | **C** ✅ Accepted (+J; 2026-12-10 addenda: v2.5.1 forces serve auth → opencode tile rides a loopback auth-shim; community WebUI tile deleted; startup script ships base64gzip-compressed against the 128KiB argv cap; f16: workspace installer VERSION-pinned + provider-prefixed default model + persisted serve password; f17: auth shim always overrides client Authorization (stale-browser-password 401 wedged the app); pin tracks the operator-laptop release 2.2.5, not latest; f19: Python shim retired — HTTP/1.0 close raced the agent's connection pool (steady 50/50 asset stalls); Node auth-front + 302 `auth_token` handoff restores fresh-profile click-through) | Admin password evicted from workspace bakes |
| [0020](0020-casdoor-shared-core-identity-provider.md) | Casdoor as shared-core identity provider | **D+E** ✅ Accepted (seed incl. signup-OFF/MFA/Google+GitHub landed with **E**; 2026-12-10/11 addenda incl. corrections 1-15 (front door, LiteLLM SSO claims, tea auto-auth, login weld, no-Access doctrine, rung K group contracts: nested exact-claim Gitea map, pre-created rows both doors, creation-only members; correction 16 — jwtauth dict has no enabled member; correction 17 — the sibling enable_jwt_auth flag is free-tier 401 poison, the dict rides as intent until a LITELLM_LICENSE; correction 18 — Gitea team POST spells the access level 'permission'; correction 19 — Gitea 28.4 orgs live in the user table, and the door's human entry URL is /login/<org>; correction 20 — Casdoor signs sub from the stored user id (AddUser UUIDs rows without one, id is immutable afterwards), the weld keys on the id column and welds both shapes, and door forms auto-prefix the org on org-known pages — fill plain; addendum: the FileX write lane needs the team gate group — without it the S3 key's missing grant surfaces as a misleading CreateBucket 403, and the vfs retry heals v2 with no mount restart; correction 21 — the login-type conversion is a DB lane, not a browser errand (no single-shot conversion at the pin: login-type GET-only, convert-login a browser two-step), every coder pass and the five-minute timer re-type casdoor-roster rows still typed password and the flag ships in the same pass, the align lane spares non-password rows; settle addendum — the weld gate holds a 90s window and re-arms a stored-content deploy on regression, re-arm counts surface as pass notes, and the shipping decision evaluates AFTER the owed check (the stale-claim strip would otherwise skip the gate on exactly the re-welding pass), run-7 addendum — the owed check re-renders after its own stale-claim strip, the in-pass row flip latches past the lagging login-type claim, and the secrets exec lane retries across a Dokploy container swap (the GREEN install that left the form open, root-caused); correction 22 — a cold install creates the coder compose in-process and the create render is un-welded by definition, so the owed re-apply re-pushes any render that changed after the create (run 8: the in-process guard swallowed the weld, the corrective modify re-armed it via the noop-guard applied status, and the shipped claim landed on a flagless deploy) (Dokploy queues one deploy per update, and the un-welded first-apply job can land AFTER the welded one); fresh-install addendum — shipped claims are live-verified against the unauthenticated authmethods door (destroy-data rebuilt the database under surviving state and the stale claim welded the NEW server before any mint could land), the shipping decision is computed before the apply, and `_CoderHTTPError` names its status; §K verdicts closed green 2026-12-11); org doctrine — people live in the stack org, built-in is sign-in home only; casdoor-cli evaluated as operator tool, not runtime lane; front door SHIPS behind `CASDOOR_FRONT_DOOR`, wizard lane moves to a stored API token; corrections 1–9 — mint at `/users/me`, domain unpin, `authmethods` probe, coder pinned v2.40.1 with the 2160h token ceiling (oracle-waited — Dokploy redeploys async), 2.40's default GitHub floored, the seed-gate full-config compare, `/users/logout` deleting a PAT (the timer lane self-heals and never logs the token out), and the conversion dance + welded-door verdicts (401 not 403, `oidc_merge_state` on the callback route, `password_door_shipped` + the modify fold so a plain modify ships the flag); LiteLLM door SHIPPED per the operator directive — GENERIC_* render at the discovery-pinned endpoints (the SPA-shell-200 trap), Access gate down only after `litellm_sso_shipped`, one-hook fold chain shared_core→cloudflare_access, license cliff counted at 4 rows; correction 10 — the box's gate was operator-era and ledger-empty, so a door box adds cloudflare_access to the applicable set and the teardown deletes a stale app on the wizard-published hostname); third-gen addendum — the gate stands between fresh install and first modify (the two-pass window from the fresh side): door-backed headless lanes bounce at the OTP wall until a modify (or --force-phase cloudflare_access) runs the correction-12 teardown, which removed both apps, both policies and the OTP provider with cf-lane verification; password-born rows are converted by the coder pass and the identity timer (correction 21), so the door closes with no human errand); roster addendum (2026-12-12) — Matrix, Headscale, and Moodle (issuer rows ARE the API: mdl_oauth2_issuer/endpoint/user_field_mapping, callback /admin/oauth2callback.php, requireconfirmation=0 silent link lane) take their app rows; DocuSeal is the measured gap (free image ships no omniauth/saml gem at all — SAML is the private Pro image only); roster-5 second-entry addendum — the roster's first Matrix/Headscale surfaces were INVENTED (Synapse has no env lane at all: the door rides a --config-path drop-in rewritten from env at boot, JinjaOidcMappingProvider + userinfo_endpoint forced; headscale's real viper set is issuer/client/secret + singular space-listed scope, callback UNVERSIONED /oidc/callback since 2021, front-door gate oidc.allowed_domains, email_verified_required shipped false per casdoor#2568); both images pinned (synapse v1.167.0, headscale v0.29.8); roster-6 receipts — the matrix re-apply was being swallowed IN-PROCESS by the locator cache (`_find_compose_locator` parks a found locator; `_ensure_compose_applied` short-circuited on it without `_created_in_process`; coder learned this on run-8, the matrix template predates the lesson — headscale converged on the same pass, proving the transport clean); roster-7 receipts — compose-spec interpolation eats bare `$VAR` in the command value (boot script arrived with user: ''; the lane now ships `$$`, same doubling Dokploy does in its labels) and `idp_name` is a required provider property; box verification pending on the reference box | Dokploy → Casdoor → everything else |
| [0021](0021-federation-rollout-and-roster-pivot.md) | Surface flips, roster pivot, silent password carryover | **F** | Revises 0008 |
| [0022](0022-gitea-actions-and-web-deployers-gate.md) | Gitea Actions; publishing = `web-deployers` group | **H** | Extends 0013 |
| [0023](0023-hardening-ships-in-the-installer.md) | SSH hardening in the installer | **I** | Closes the Contabo window permanently |
| [0024](0024-baked-ready-to-go-images.md) | `bake`: env-free image bundles; baked workspace base | **J** | Extends 0005/0019 |

Ladder rungs **E** (Casdoor seeding) and **G** (docs/gallery) are implementation
of 0020 and 0014 respectively — no separate ADR until a real choice splits.
The full design, measured facts, verification checklist (1–25), and addenda:
[`docs/plans/casdoor-idp-pack.md`](../plans/casdoor-idp-pack.md). The
single-front-door proposal (bounce every app to the Casdoor door) is
fact-checked at the pins in
[`docs/plans/casdoor-front-door-workspec.md`](../plans/casdoor-front-door-workspec.md)
— rung-G candidate, nothing flips until it says so.
