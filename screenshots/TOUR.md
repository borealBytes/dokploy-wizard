# Gallery tour — every frame, in order

Sixty-three committed PNGs across fourteen folders — this is the walkthrough: each frame, what
you're looking at, and why it matters. Capture and redaction mechanics (Playwright against the live
URLs, character-precise blurs, fail-closed auth checks, the demo prop) live in the studio
[README.md](README.md); the prose-first narrative of the same box lives in [docs/TOUR.md](../docs/TOUR.md).
Every image is a Git LFS object.

## The story in one paragraph

A fresh Ubuntu box runs one command. The wizard bootstraps Dokploy as the control plane, then a
shared core — Casdoor identity, Postgres, Redis, the postfix relay, the LiteLLM gateway — plus the
storage layer every file-hungry pack rides (SeaweedFS S3, with a per-pack ONLYOFFICE sidecar). On
top sit the application packs: Coder, Gitea, FileX, LiteLLM, DocuSeal, Moodle, Matrix, Headscale.
Every hostname but Dokploy's bounces unauthenticated visitors to one Casdoor form (ADR 0020), and
every hostname is an unproxied grey A record on the box's own IPv4 with Traefik minting its TLS —
workspace-app certificates included (ADR 0029). Day 2 is terminals all the way down: the wizard's
lifecycle commands and the official Dokploy CLI. The gallery proves each claim, folder by folder:
identity spine first, apps next, ops last.

## door/ — the one front door

The spine of the box: under `CASDOOR_FRONT_DOOR=1` (ADR 0020) this is the single place a human
types a password. The form, the launcher, and the two views of the access list.

**`door-login.png`**
The org-scoped sign-in at `auth.«your-domain»` — the stack's only password prompt, deliberately at `/login/<org>`: measured live, the portal's bare form defaults to the built-in org and answers user-not-found for member accounts. Dokploy keeps a local form as the anchor; everywhere else bounces here.

**`door-portal.png`**
The portal after sign-in: one deep-link tile per surface, minted from each application row's `homepageUrl`. The rows carry the real single-login pair (`enableSigninSession` + `enableAutoSignin`), so the second surface never asks again — a launcher, not a toll booth.

**`door-groups.png`**
The `team` group's edit page, framed as what it is: a FileX folder group and its members table. Three purpose groups, and the member list IS the access list — add yourself to enable, remove yourself to disable, one org chart instead of per-app checkboxes in five admin UIs.

**`door-user-groups.png`**
One user's row with its Groups column in frame: the sole storage the `id_token` reads and every gate obeys — memberships visible in one place, claims derived from exactly that, no hidden per-service ACLs to audit.

## dokploy/ — plain Docker, in plain sight

Nothing is magic under the floor line: a hand-inspectable control plane, a local anchor login, and
the engine listing behind both.

**`dokploy-login.png`**
Dokploy's sign-in — the control plane the wizard installs through, and the one login that stays local by doctrine: the door needs an anchor that is not the door (ADR 0020). The form is served at the root path; `/login` is a 404, which is why every studio route was box-probed.

**`dokploy-projects.png`**
Every wizard service as an ordinary Dokploy project, inspectable and restartable by hand — and the uninstall scope made visible: the ownership ledger (ADR 0006) tracks exactly these projects, and uninstall removes exactly what it owns.

**`dokploy-docker.png`**
The admin Docker page: every wizard service a plain compose project on the box's own engine. Route pin — at v0.31.11 the page lives at `/dashboard/docker` (bare `/docker` 404s), measured live.

**`dokploy-swarm.png`**
A terminal transcript of what "all the Docker" looks like: `docker compose ls` plus `docker service ls`. Dokploy itself is two swarm services; every wizard service is one compose project apiece — the whole footprint fits on one screen.

## coder/ — the dev-box factory

The largest folder because Coder carries the most doctrine: one seeded template, one workspace per
person, password auth welded off, every tile click-through with no human secret inside the workspace
(ADR 0019, ADR 0020).

**`coder-login.png`**
The login page under the front door: one option, Casdoor, the same identity as every other surface. Roster rows were login-type-converted DB-side and `CODER_DISABLE_PASSWORD_AUTH` welded the local form shut — it cannot come back (ADR 0020 correction 21). `make door-verify` asserts this page carries zero email/password inputs in a brand-new browser context.

**`coder-dashboard.png`**
The workspace list: one seeded template, one default workspace, a dev box that boots in seconds. The default workspace keeps a stable hostname-derived name — an earlier date-stamped one made every post-midnight rerun mint a second full stack.

**`coder-tiles.png`**
App tiles riding a running workspace — OpenCode, Hermes, Gitea, FileX, DocuSeal — per-person and pre-authenticated. ADR 0019's click-through claim as a screenshot: loopback binds and `share = "owner"` mean the Coder session is the gate and no typed secret lives in the workspace.

**`coder-template-terraform.png`**
The seeded template's Source Code view: plain Terraform, the same HCL you could push by hand. The wizard bakes the box topology in at plan time, which is why template-content changes ride `modify --force-phase coder` rather than a bespoke updater (ADR 0019).

**`coder-users.png`**
The deployer plus a joined second person — each with an identity lane. On a door box the roster the timer reads comes from the Casdoor org; the per-person shape this page shows is unchanged.

**`coder-schedule.png`**
Workspace settings — the day-2 knobs inside Coder: update policy first, schedule and TTL alongside, reached through the row's own kebab menu, exactly where a human would look.

**`coder-workspace-opencode.png`**
OpenCode's own Web UI inside a running workspace, one tile in, every model behind it the person's own LiteLLM key. The studio reaches it exactly as a person does — workspace row, then the tile's own app href — because the wildcard URL shape is the server's business, not the playbook's.

**`coder-workspace-opencode-plan-build.png`**
The same tile from a brand-new browser, arriving switcher-ready: the composer's Plan/Build agent switcher already on at first visit, the browser-local preference seeded at birth (the CSP forces the seed to ride as a same-origin `/dw-seed.js`). No settings tour, and the flip is remembered by that browser alone.

**`coder-workspace-hermes.png`**
Hermes Desktop in the same workspace — the browser front of the agent desktop, aimed at the box's LiteLLM gateway, same person, same session. The gateway binds loopback and declares no public hostname; the tile hands the browser the stored credential the way the Desktop app itself would.

**`coder-workspace-tea.png`**
A terminal transcript from the deployer's workspace: `tea` creates a private repo, clones it over the public Gitea route, lists it. A fresh workspace is born git-authenticated — configured for its person, first repo one command away, nothing to paste.

## gitea/ — git hosting that arrives pre-welded

The identity lane proved at the git layer: private by default, accounts sprung with real emails,
keys per (user, workspace), and no service account anywhere in the user list.

**`gitea-logged-out.png`**
A logged-out visitor meeting a plain 404 on the wizard-seeded repo: private by default, so the anonymous web sees no listing and no page. Box-measured on the deployed 28.4 (explore renders a closed listing) — a 404 is the privacy proof that needs no interpretation.

**`gitea-home.png`**
The logged-in dashboard: team Git, self-hosted, on the official rootless image with repos on their own volume and LFS redirected to the stack's SeaweedFS bucket. The pack provisions itself; the wizard keeps its admin hat — the one API token — in a 0600 state file, not in Gitea's user list.

**`gitea-profile.png`**
A workspace owner's profile, already theirs before their first click: login name, real email primary and verified. The identity lane's output state, photographed where Gitea actually serves it — the `/user/settings` route, caught in vision review.

**`gitea-identities.png`**
The account/emails page: managed identities, not placeholders. The real email IS the wizard-ownership marker, and the boot lane migrates pre-fix accounts (the old local-part primaries) in place.

**`gitea-keys.png`**
One deploy key pair per (user, workspace), titled by the pair — the workspace behind a push is identifiable from the key alone, and nothing shared ever touches a git remote.

**`gitea-provisioner.png`**
The user listing: every account on the box, and it is people and nobody else. The previous generation's service account is deleted once the deployer-token replacement proves alive — there is no bot to audit.

**`gitea-repo-commits.png`**
Commit history of a workspace-seeded repo: commits authored in the workspace, landed under the person's identity, over their workspace key — the door-identity → account → key → authored-commit chain in one page.

**`gitea-access-team.png`**
The shared org's team page, with Gitea's synced Access group mapped to one write-team in the wizard-owned org. Gitea re-asserts the map every login, adding AND taking away, so group membership at the door is the truth here too (ADR 0020).

## filex/ — files, versions, and the isolation frames

The file story: a versioned bucket on SeaweedFS, mounted as `~/shared` and `~/private` in every
workspace, edited through the ONLYOFFICE sidecar, isolated per person. The cross-user act these
mounts perform is the next section, [shared/](#shared--the-shared-act).

**`filex-login.png`**
Under the front door FileX has no local login at all: `/admin/login` bounces straight to the one Casdoor form, and this frame photographs the bounce's landing — the bounce itself is the story. The `?local=1` break-glass query still serves its password form.

**`filex-files.png`**
The Shared storage listing: `~/shared` IS FileX — versioned objects on SeaweedFS S3, mounted over rclone FUSE, browsed here through the web UI. Same bytes, same catalogue, whichever door you came in.

**`filex-versions.png`**
One file's Activity pane with two version rows, each carrying its own Restore: v1 authored through the deployer's workspace mount, v2 the merge of demo's append through a second mount (see `shared-seen-b`). The whole promise of the pack in one image. The rows carry number, timestamp, and size; the author lives in the share, not the row — box-measured, captions honest to that.

**`filex-connect.png`**
The Connections page: the same bucket speaks S3 and WebDAV, so official desktop and mobile clients connect with the user's own key — workspace mounts are one consumer among several, not the front door to the data.

**`filex-s3keys.png`**
The API-keys page: keys minted per (user, workspace), the label naming both halves. A destroyed workspace's key dies with it while the person's files and account survive — attribution to the machine, ownership by the human.

**`filex-people.png`**
People after a clean install: humans only — the deployer's own account and a joined second person. The old provisioner bot is gone; the automation lane rides an admin-scope token on the admin itself, the same end-state as the Gitea user list.

**`filex-office-edit.png`**
A document in the editor: FileX previews inline, and Edit mounts the ONLYOFFICE canvas in a frame on its own hostname — `office.«your-domain»` — one sidecar per box, JWT on every hop. The frame's origin is the proof: the same-origin design crash-looped (measured), so the sidecar got a clean origin.

**`filex-office-versions.png`**
The Activity pane from the editor side: the docx's version section with per-version Restore, "Snapshot current state," and Comments. Mounts, snapshots, and editor saves all land here as the same person — the office JWT lane gated at install is what routes saves into the catalogue.

**`nina-view.png`**
A roster-user storage-isolation frame: signed in through the door as nina, FileX home. The sidebar carries exactly `Shared` plus nina's own `Private-*` storage, and the redaction pass's page-text sweep matched no other user's private bucket anywhere in the render.

**`omar-view.png`**
The same shot as omar: one shared storage, a different person's private world. Two frames, two accounts, one bucket — isolation from the user's side, while the admin view keeps seeing every private by design.

## shared/ — the `~/shared` act

Two terminal frames for the cross-user story the mounts exist to tell; the version ledger they
leave behind is `filex-versions.png` above.

**`shared-write.png`**
Workspace A writing into `~/shared`: an ordinary `printf` over the FUSE mount, `wc -c` confirming the 70 bytes. No client, no upload flow, no sync ritual — the team folder behaves like a filesystem.

**`shared-seen-b.png`**
Workspace B, a different person, seconds later: `cat` shows A's bytes verbatim, an append takes the file from 70 to an exact 134. One bucket, one identity map, no sync daemon — and that append surfaces as the second version row in `filex-versions.png`.

## litellm/ — the AI boundary

Nine frames of the gateway every model call terminates at: upstream provider keys live here and
nowhere else, and every consumer — app or person — rides its own key with its own allow-list and
spend line.

**`litellm-login.png`**
The admin UI's login. Ships with the door when `LITELLM_SSO_ENABLED=1` — the Casdoor button is the front path — while `/fallback/login` keeps the master-key form alive beside it.

**`litellm-models.png`**
The model registry with the search filter pulling one row into frame: a tailnet vLLM box's model as a host-named `sync/*` entry. Box-measured: 75 synced models paginate alphabetically and the tailnet row sits deep — the autosync sidecar (see `tailnet/`) is what put it there.

**`litellm-keys.png`**
The virtual-key table: one key per app (`coder-hermes`, `dokploy-ai`) plus one minted per (user, workspace), spend tracked per key. The audit trail that answers "who spent what" without opening a provider console.

**`litellm-key-detail.png`**
A key's detail drawer: the model allow-list the team plan grants and the box enforces. A denied owner still gets a key — scoped to a sentinel model — so boot stays healthy and inference fails honestly at the gateway.

**`litellm-usage.png`**
Spend and tokens per key — who called which model, on whose box. Per-(user, workspace) minting is what makes this chart read as a roster instead of a mystery.

**`litellm-logs.png`**
Request logs: every completion keyed to the app and person that issued it — the cheap, total observability you get when one gateway holds the boundary.

**`litellm-users.png`**
The users page as policy surface: new-user model access is a stack knob — models off by default, grants explicit, the seeded admin exempt. The image runs its free tier, and the ≤5-user cap is accepted policy, recorded as such.

**`litellm-internal-user.png`**
The same table zoomed on its Role column: every joined human reads `internal_user` here and everywhere, and exactly one row is `proxy_admin` — the deployer. One identity per person across the box, LiteLLM's side of the contract.

**`litellm-group-team.png`**
The Teams page holding the claim-named row: its id IS the group claim string (`<stack>/litellm`), pre-created by the wizard so the door's groups claim joins to it on every authenticated pass. The group's member list stays the single access truth — here and at `gitea-access-team.png`.

## docuseal/ — the honest gap

The pack that proves the door doctrine tolerates exceptions: where the free image can't federate,
the gallery says so instead of quietly faking it.

**`docuseal-login.png`**
DocuSeal's local sign-in — forms and signatures on your own metal, and the one measured gap in the front-door roster: the free image ships no omniauth layer (SAML arrives only with the private image), so its login stays local-auth (ADR 0020's roster addendum, box receipts). Login is served at `/sign_in`, box-measured.

**`docuseal-forms.png`**
Form builder, submissions, audit trail, with the wizard-bootstrapped deployer signed in. The studio waits on a heading that renders only for a live session, so the frame is itself a fail-closed auth check — an unauthenticated capture would have been the marketing page.

## moodle/ — course site behind the door

One frame for the pack whose federation goes deeper than it has to: no CLI, no webservice — the
issuer rows ARE the API.

**`moodle-login.png`**
Moodle's login with the manual form off and one Casdoor button. The OIDC issuer rows live in Moodle's own database, written through the rows directly, so the button 302s into the same shared form every other surface bounces to (ADR 0020).

## matrix/ — a homeserver with no login page

One frame proving the door covers protocol surfaces, not just web apps.

**`matrix-login.png`**
The landing of Synapse's spec SSO route — its only human login path — on the shared Casdoor form, advertising the single `oidc-casdoor` flow. Box-measured: `/login` is a 404 and `/` 302s to the static welcome, so the redirect IS the login page. The MXID localpart is the door's login name (`claims.user_id=preferred_username`), so identities match the rest of the box.

## headscale/ — nodes register through the door

One terminal frame for the door at the protocol edge: a real Tailscale node authenticating through
Casdoor.

**`headscale-oidc.png`**
The node-login walk captured live: tailscaled prints a `/register/<authID>` URL, that 302s into the shared login with PKCE, the callback lands on the confirmation interstitial, and `nodes list` answers with the node online and claim-mapped to the door user. Headscale has no web UI and no standalone OIDC start route — the per-registration flow is the proof. The edge must be DNS-only: Cloudflare's proxy hop drops the TS2021 upgrade POST — the same measurement that made this pack the proving ground for direct ingress (ADR 0029).

## tailnet/ — the box, on the private network

The optional host-access lane: the box joining your tailnet, and what that buys the gateway.

**`tailscale-status.png`**
`tailscale status` on the box: itself plus a laptop and a tailnet model host, labels blurred per the redaction table. The box joins the tailnet on install — private host access, and private model servers become reachable.

**`local-model-sync.png`**
A gateway response showing a tailnet endpoint as a first-class sync source: the serving host's model registered under the host's own name, `managed_by: dokploy-wizard-model-sync`, `api_base` riding a `.ts.net` address. Read it beside `litellm-models.png`, where this row surfaces in the registry.

## day2/ — the lifecycle, at a prompt

Four terminal transcripts of the operations story after install — converge, check, read back, tear
down — all of it ledger-scoped (ADR 0006).

**`cli-dokploy.png`**
`npx @dokploy/cli project all --json` through `jq`, printing the exact roster the wizard owns: the official CLI, 449 commands generated from the server's own OpenAPI spec, and the wizard stays the only writer (ADR 0026's operator lane; ADR 0027 moved the wizard's own post-bootstrap calls onto this same CLI). One honest flag: the listing still includes a `cloudflared` row — this is a pre-cutover capture from the tunnel era, slated for re-shoot; the command itself is current.

**`cli-modify-noop.png`**
The full convergence loop rerun on an unchanged box: `mode: noop` in about twenty seconds, twelve healthy services, "no drift: desired == applied." This is what makes rerun a reflex instead of an event — the plan is recomputed from real state and finds nothing to do.

**`cli-upgrade-check.png`**
`upgrade --check`, the read-only drift detector: pinned LiteLLM behind a candidate, what the bump would touch (gateway restart; consumer keys survive), and an explicit "no changes applied." Pin bumps are gated operations, never side effects of a rerun.

**`cli-uninstall.png`**
An uninstall in `--retain-data` mode: the ledger's 24 resources named as wizard-created, three data volumes retained, state kept on-box for audit. It removes what it owns and nothing else, and a confirm file stands between you and a typo.

## walkthrough/ — a new human, start to finish

The strip the gallery owes since the door era: one Casdoor row, then every surface converging with
no human touching it. `demo` is the studio's synthetic prop, seeded and torn down by the same
Makefile targets (see the studio [README.md](README.md)).

**`walkthrough-casdoor-user.png`**
Where a person is added on a front-door box: one row — login, email, password. The seed pins the row's id so every consumer's identity key resolves from the first token; everything downstream is the timer's job.

**`walkthrough-login.png`**
Coder's login page as demo sees it, minutes after their row was typed: one option, Casdoor — the account that didn't exist minutes ago already meets the same welded page the deployer does.

**`walkthrough-workspace.png`**
Demo's session, landed: a running workspace built from the one seeded template, mounted at `~/shared`. No setup wizard, no manual account creation on four systems.

**`walkthrough-gitea-dashboard.png`**
Demo's first federated Gitea login landing straight on the dashboard: the identity timer pre-welded the external-identity row, so there is no account-linking hoop between the door and the git host.

**`walkthrough-gitea-profile.png`**
And the account is fully demo's: own login, own email primary and verified — sprung by the lane before the first click, claimable by the workspace boot but never password-stomped. The teardown after this frame removes the visitor; the box keeps no stranger.

## Re-shooting the gallery

`make -C screenshots all` against a freshly proven box re-captures, redacts, and regenerates every
frame in this document, byte-comparable modulo page churn — and the same targets that seeded the
`walkthrough/` and `shared/` demo rows tear them down at the end. One frame is due:
`day2/cli-dokploy.png` predates the direct-ingress cutover and still lists the retired
`cloudflared` service row; it refreshes with the post-cutover gallery pass.
