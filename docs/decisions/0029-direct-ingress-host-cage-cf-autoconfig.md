# ADR 0029 — Direct ingress, host cage, cf-CLI auto-config

- **Status:** **Accepted** (decided by operator 2026-12-13, go issued same day
  — "go forward … get rid of Cloudflare OTP and the tunnel, use Cloudflare to
  point the domain in the right direction"; execution in progress, ladder B1+;
  the measured case that forced it shipped as ADR 0020's direct-DNS lane)
- **Date:** 2026-12-13
- **Amends:** 0027 (the cf verb-audit addendum's Keep-proxied verdict is
  re-weighed here), extends 0020 (which shipped the lane on headscale's
  hostname), closes 0023's pending jail-caging clause
- **Plan of record:** [docs/plans/direct-ingress-host-cage-cf-autoconfig.md](../plans/direct-ingress-host-cage-cf-autoconfig.md)

## Context

Cloudflare Tunnel was the founding ingress: no open ports, free TLS, an
Access layer for OTP. The door campaign measured the whole bill, and it is
larger than the invoice:

1. **The proxy hop kills protocols.** headscale's node login is an HTTP/1.1
   upgrade POST (TS2021); through the proxy every client died at 500
   `missing upgrade header`, while forced-HTTP/1.1 direct to the box's own
   Traefik delivered the header to the noise layer (ADR 0020 defects ten /
   twelve, with pinned upstream receipts — HTTP/2 forbids Upgrade, so the
   h2c label is backwards here). A proxied record can *never* serve that
   hostname.
2. **The proxy hop kills the box's own certificates.** ACME HTTP-01 cannot
   traverse the tunnel: every wizard hostname sat in Let's Encrypt 429
   authorization-failure backoff, every 'self-signed edge' receipt this
   campaign logged was TRAEFIK DEFAULT CERT, and swapping the one headscale
   record to a grey A produced the box's FIRST real LE cert in minutes.
   Grey-cloud IS the cert fix, measured.
3. **The proxy caps bodies at 100 MB** — a property of the PROXY (the
   tunnel itself streams), and it is the wrong ceiling for a self-hosted
   file/backup stack.
4. **Access OTP and the door duplicate each other** — ADR 0020's correction
   12 already takes every wizard Access app down; the OTP lane now exists
   only as pre-door insurance.
5. **The tunnel bought its safety with an invisible hole.** Dokploy
   publishes Traefik and the panel host-mode on `0.0.0.0` — 80/443/443udp
   and the `:3000` panel are OPEN on the box today (measured: UFW inactive,
   DOCKER-USER empty). The tunnel's 'no ports' promise was never the actual
   posture; the box has been publicly reachable on the panel all along.
6. **Operator burden:** the wizard today asks for an API token, account id,
   and zone id by hand. The official `cf` CLI (audited in 0027's addendum)
   has zone-scoped device-flow auth; the wizard can mint its own
   zone-scoped `cfat_` token from a five-minute operator consent.

## Decision

Replace, not feature-flag:

- **Direct grey-cloud ingress.** Every wizard hostname becomes an unproxied
  A/AAAA record on the box; Traefik terminates public TLS with Let's
  Encrypt (its static config already ships the resolver — measured, with
  the placeholder email fixed via `CLOUDFLARE_TLS_EMAIL`-adjacent render).
  `cloudflared` and the tunnel lane are deleted on uninstall/modify.
- **A host cage in their place** (this part ships FIRST, before the tunnel
  comes out): UFW with allow-before-enable, a `DOCKER-USER` iptables chain
  for the host-publishing ports (Dokploy publishes on `0.0.0.0` with no
  loopback option — the firewall layer is the sanctioned control point),
  and both fail2ban jails enabled against the now-real exposure — closing
  ADR 0023's pending clause.
- **cf-CLI auto-config.** The operator supplies only `ROOT_DOMAIN`; a
  device-flow login mints a zone-scoped token stored at state
  `cloudflare/token` (0600) with a ledger row. No hand-built API token.
- **What stays tailnet-only:** Gitea SSH and the SeaweedFS console (both
  already are — nothing moves to the tailnet that isn't there today). The
  Dokploy panel stays PUBLIC: same regular local form at
  `dokploy.<root-domain>` over Traefik's real TLS — the URL operators use
  today is unchanged. What the cage does instead is drop the RAW `:3000`
  port from off-box (plain HTTP on a side port, no fail2ban, no redirect,
  never the documented lane); Traefik's own loopback path to :3000 rides
  none of the FORWARD chains, so the panel keeps serving through the edge
  exactly as before (operator directive 2026-12-13, same day as filing — the
  first draft's "caged to tailnet" phrasing overshot).
- The headscale direct-DNS lane (ADR 0020 defect twelve) is the wedge: it
  generalizes to the whole zone; the set becomes 'everything' and the
  reconcile machinery (adopt/retarget/create/self-heal ledger/prune-by-id)
  is already shipped and box-proven.

## Consequences

- Public IPv4 becomes a hard prerequisite (`VPS_HOST` must be the address —
  the direct lane already raises on non-IPv4).
- Exposure shifts from 'whoever can reach the tunnel' to 'whoever can reach
  ports 80/443 + whatever the cage allows'; the cage, fail2ban, and the
  door are the security story, matching how self-hosters have always run.
- ADR 0027's cf-aendum ('networking lane stays API, cf operator-only')
  flips for the config half: cf is the bootstrap/config lane, the typed
  API client stays the runtime lane (no machine-output mode to script
  against — the audit's one permanent finding).
- Rollout order is B1-B8 in the plan doc; B3.0 (the cage) lands while
  `:3000` is still naked, before anything moves.

## Addendum (2026-12-13, B2 lands): the cf CLI is npm-only, so the lane grows Node 22

The ladder line assumed a "pinned cf binary (digest)". Implementation
measured otherwise: the official CLI ships as the npm package `cf` — the
cloudflare/cf GitHub release carries ZERO assets (checked against cf@1.1.0,
published 2026-12-10) — and its launcher refuses engines
`^22.23.0 || ^24.22.0 || ^26.12.0`, while noble's apt nodejs is 18.19. The
ADR-0005 rails land as an exact version pin plus the integrity sha512 npm
verifies at install.

The lane ships (this commit):

- `HOST_CAGE_APT_PACKAGES = ("fail2ban", "unattended-upgrades")` — the B3
  cage's package floor, checked through the same dpkg lane with
  `HOST_PREREQ_FAIL2BAN_INSTALLED` / `HOST_PREREQ_UNATTENDED_UPGRADES_INSTALLED`
  test hooks;
- a `cf_cli` check and `install_cf_cli` remediation: when the host's Node is
  below the floor the lane adds the NodeSource `node_22.x` apt repository
  first — its key ships ASCII-armored (release fingerprint
  0FA5ECC8C0CA58863C0AC5867E955B26) and noble's apt consumes it directly as
  `signed-by`, the same no-gpg lane as the Docker repo — then
  `npm install -g cf@1.1.0`;
- `CF_SEND_TELEMETRY=false` is a call-site env (B5's subprocess wrapper),
  not host state.

Verb re-verification at 1.1.0 (against the beta.28 the ADR 0027 audit
pinned): the `dns records`, `auth login`, and `accounts tokens create`
shapes are stable; `auth login --force` now breaks the already-logged-in
no-op trap the facts line warned about; `dns records bulk-apply` exists
(a batch-upsert candidate for B4); and the new stderr banner confirms the
stdout-only JSON parsing rule.

## Addendum (2026-12-13, B3 code lands): the cage is a convergence lane

`host_cage.py` renders every cage artifact as pure functions (the ladder's
"package state renders" gate is a pin on these strings), and host_prereqs
folds the posture into its existing assessment: a `host_cage` check whose
detail names WHICH invariant drifted (ufw not enabled / an allow missing /
the DOCKER-USER drop absent / a stale jail file / missing daemon posture /
fail2ban down), remediated last in the same pass that installs the packages.
Consequences:

- the cage converges on EVERY install/modify pass — drift by hand or by
  package upgrade is corrected by the next wizard run, and `inspect-state`
  reports it through the existing prerequisite summary;
- lockout ordering is structural, not procedural: the apply ladder is
  allow → limit → tailscale0 → `--force enable` before anything else runs;
- the raw-:3000 drop lives in a boot-time unit (`dokploy-wizard-cage`,
  After/BindsTo docker) running an idempotent script — Docker never flushes
  DOCKER-USER (moby golden files), so the rule survives restarts on its own
  and the unit exists only for boot;
- `HOST_CAGE_DISABLE=true` is the documented operator brake (README env
  table) and `HOST_PREREQ_HOST_CAGE_READY` the test seam;
- the traefik jail ships dark: its logpath only fills when B4 wires
  Traefik's `accessLog.filePath` (Dokploy's own Requests toggle trims to
  1000 entries and is not ours), so bans become live at cutover, not before.

Box rollout (the ladder's off-box sweep + 10s swarm-ingress ban proof) runs
with the next remote modify — the cage enabling is THAT pass's headline.

## Addendum (2026-12-13, B3 rollout, first pass): live-restore is a lie on swarm

The first cage rollout measured two facts the Dokploy hardening guide does
not carry:

1. **`live-restore: true` cannot exist on a Dokploy box.** dockerd 29.10.1
   exits with `failed to start cluster component: --live-restore daemon
   configuration is incompatible with swarm mode` — Dokploy IS swarm, so
   the enforceable posture is `live-restore: false` (the swarm-compatible
   default, stated explicitly) + `userland-proxy: false`. The daemon
   refuses to start with the file as first written — a hard-down, not a
   quiet ignore.
2. **Ordering: the edge allows must precede the daemon restart.** The
   failed pass sat between `ufw --force enable` (succeeded) and
   `ufw allow 80/443` (never reached) — default-deny ate every door (all
   hosts 530 through the proxy, connector task exited), and the cage
   looked like an outage instead of a half-apply. apply_cage now runs
   allow → limit → tailscale0 → enable → **edge allows** → daemon
   posture, and the unit pins that order.

Collateral receipts: containers rode the daemon flap (live-restore was
half-honored at first boot — the task containers survived); the cloudflared
compose task exited clean and did NOT auto-start with
`unless-stopped` after the crash-sequence, so the networking phase's
connector reconciliation (which the next modify runs) is the recovery
lane, proven by re-roll below.

## Addendum (2026-12-13, B3 CLOSED): the cage is live on the reference box

Rollout receipts, all measured after the corrected renderer shipped
(live-restore false, edge allows before daemon surgery, numeric mode
compare):

- **convergence**: modify pass N reports `host_cage: applied` with zero
  residual drift; pass N+1 reports `noop` — the lane is idempotent on a
  live box, not just in tests. Three rollout bugs were caught and fixed
  en route (swarm/live-restore incompatibility, allow-ordering strand,
  mode-compare false negative + logrotate escape litter).
- **off-box sweep**: panel edge 200 through Traefik; raw `:3000` 000
  (the DOCKER-USER drop holds from the internet); grey host 200 on the
  box's own LE cert era ahead of B4; proxied host 302 as usual.
- **live ban-path proof**: a temporary
  `iptables -I DOCKER-USER -s <laptop>/32 -j DROP` killed off-box :443
  (000) and removing it restored service (404 = Traefik no-Host default)
  — this is the chain the traefik jail bans into, proven carrying real
  traffic end to end.
- **sshd jail live evidence, zero staging**: within ~30 minutes of the
  jail going up it had banned 8 real brute-force IPs (3 current) — the
  journalmatch fix works against noble's sshd-session on a production
  box, not just the test render.
- **ufw receipt**: exactly ten rules in ladder order (limit 22,
  tailscale0, 80/443 tcp, 443 udp, v6 twins); no manual rules rode in.

Defect candidate filed for the reconciler lane (not cage scope): compose
tasks killed by a dockerd restart-flap exited clean and did NOT
auto-start under `unless-stopped` after the crash-sequence (measured on
shared-postgres, shared-postfix, cloudflared — the whole cascade below
them restarted only by hand). The wizard failed LOUDLY (ADR 0006), which
is right, but the shared-core reconciler could `docker start`
ledger-owned exited containers instead of only asserting existence;
candidate until a daemon upgrade reproduces it (first boot under the new
posture may simply not have replayed auto-restart).

## Addendum (2026-12-13, B4 CODE): the ingress recut lands as one commit

The proxy-era edge flips in a single commit — edge patcher, planner,
lifecycle, tests — because staging half the doctrine would only double
the checkpoints the rollout must clear. Facts measured during the
rewrite, the ones that changed the design:

- Dokploy 0.31 runs Traefik as a PLAIN docker container (restart=always),
  not a swarm service, and there is no `.env` file to lean on; the
  dynamic dir is bind-mounted at the SAME path both sides of the wall.
  So the wizard's accessLog writes `/etc/dokploy/traefik/dynamic/
  wizard-access.log` and the cage's traefik jail logpath is retargeted
  to match (TRAEFIK_ACCESS_LOG_PATH / _DIR in host_cage.py) — the jail
  stays dark on a box until this line lands.
- The coder wildcard's certificate lane is HTTP-01 through a Traefik
  HostRegexp `{name:...}` subdomain-template rule plus the
  `certresolver: letsencrypt` label. The rule shape is
  `{name:[a-z0-9-]+(?:--[a-z0-9-]+)(?:--[a-z0-9-]+)*\.coder\.<root>`
  — a quantifier `{2,}` cannot ride inside a subdomain template (the
  parser splits the template at the FIRST `}`), and `(?i)` is invalid
  (host matching is already case-insensitive). No DNS-01, no wildcard
  cert, no Cloudflare token anywhere on the box; the cert-pack lane is
  deleted outright.
- `CF_ACME_STAGING=true` is a cutover-only knob: it points the shipped
  resolver at the staging directory, and convergence REMOVES the
  `caServer` line once the flag is off, so production CA is the stated
  posture. The ACME email rides `DOKPLOY_ADMIN_EMAIL`.
- The planner carries ONE grey-A DNS lane for every public hostname —
  litellm-admin, casdoor, and the coder wildcard included — and retires
  the connector compose app FIRST, then deletes the tunnel: CF error
  1022 (active connections) is the measured race, and the delete lane
  retries it with growing backoff (ten bounded attempts).
- The Access phase is teardown-only and ALWAYS applicable. Every
  classifier rule that used to guard the phase with "Access enabled"
  now folds it in unconditionally: auth-key change, recipient-list
  change (including the disable path), ROOT_DOMAIN rotation, the
  CASDOOR_ENABLED/SUBDOMAIN flip, LITELLM_ADMIN_SUBDOMAIN change, and the
  CF_ACME_STAGING cutover flip (a supported mutable key by rule — without
  it the cutover modify itself would die on "unsupported mutable env
  keys", caught pre-rollout) —
  doctrine: a pre-widening checkpoint resumes EXACTLY one phase and the
  pass after is the noop (measured across the modify_rules recut). The
  stale sweep is gated on `owned_rows or cloudflare_access_otp_emails`,
  so a converged box makes zero Access API calls; account validation
  runs only while the ledger still holds a tunnel row — the B5 token
  shape is zone-only.
- Drift doctrine: a `cloudflare_tunnel` ledger row, or any non-
  reuse_owned DNS action, IS networking drift ("tunnel-era retirement
  still pending") — a preserved phase may not call itself healthy while
  the proxy era is mid-retirement. A dry-run `plan_only` means a
  teardown is pending; "applied" no longer exists on dry runs because
  creation is gone.
- `build_networking_ledger` filters BOTH tunnel and DNS rows and rebuilds
  from the reconcile result: a retarget re-scopes an id and used to leave
  a duplicate behind (the recut integration suite caught it — duplicate
  identity fails closed in state).
- The env-fixture mock zone fabricates unproxied grey A records on
  `VPS_HOST` (not tunnel CNAMEs) so e2e reruns converge against the
  direct steady state; `CLOUDFLARE_MOCK_EXISTING_TUNNEL_ID` is vestigial
  in fixtures.

Code gates: full suite green (1486 passed, 1 skipped), ruff and mypy
clean. Rollout receipts — connector stack gone, tunnel deleted, every
record grey, staging issuer first, production issuer after, traefik jail
no longer dark — land with the reference-box pass.


## Addendum (2026-12-14): B4 ROLLOUT CLOSED — seven measured fixes, receipts in

The reference-box cutover converged on the fifth modify pass after seven
ship-on-failure fixes (each landed with pins, commits `52cea29`→`d691cde`):

1. **`dokploy compose delete` requires `deleteVolumes`** — without it the
   connector stack's volume lingered and the tunnel delete raced the ledger.
2. **All 12 public routers carry `.tls.certresolver: letsencrypt`** — the
   grey-A records made Traefik the issuer for the first time (seaweedfs
   deliberately stays internal).
3. **Moodle exec-recreate retry** — an unrelated compose-apply flake the
   pass surfaced; bounded retries now absorb it.
4. **The staging trust lane.** A grey edge on the staging CA serves a chain
   no stock store carries, and the coder server fetches its own OIDC
   discovery across that edge — it crash-looped on x509 (reproduced
   in-container: system roots alone fail, system+anchor bundle serves clean).
   The pinned v2.40.1 binary is static musl/Go with NO `CODER_TLS_*`
   custom-CA knob (strings-measured), but crypto/x509 honors
   `SSL_CERT_FILE`, so networking writes
   `/etc/dokploy/traefik/dynamic/acme-staging-ca.pem` (system store + the
   staging anchors) and the coder compose bind-mounts it at
   `/etc/ssl/certs/dokploy-wizard-ca.pem` with the env pin. The bundle is a
   SUPERSET by necessity: `SSL_CERT_FILE` replaces the pool it points at.
5. **The traefik jail pins `backend = polling`.** fail2ban 1.0.2 inherited
   `[DEFAULT] backend = systemd` (our own twin pins journald for sshd) and
   logged "Jail 'traefik' uses systemd {}" — the jail read the journal while
   the access log grew JSON nobody tailing: a loaded-but-dark jail that every
   file-level check calls healthy. `cage_drift()` now asks the runtime
   (`fail2ban-client get traefik logpath` must name the file; missing CLI
   degrades to drift, never a raise — the CLI e2e flows run on bare
   machines).
6. **+6b: `acme.json` is DISCARDED at the CA flip.** Traefik renews only
   near expiry and the staging TTL sits far below the threshold, so removing
   the `caServer` line alone kept the whole fleet serving untrusted staging
   chain for days (the headscale health gate caught it). The issuer test
   reads the leaf DER for the ASCII `(STAGING)` marker — and the field is
   **base64(PEM chain text)**, leaf first with intermediates in their own
   armor blocks (Traefik stores what the CA returned): only the FIRST block
   may be parsed (joining bodies dies on 'Excess data after padding'; a
   raw-bytes test of the outer decode calls every staging cert production —
   the flip exposed this twice, and the shipped decoder is validated against
   the box file: 10 STAGING + 1 PROD, exact openssl agreement). The discard
   lands BEFORE the restart on a patching pass, carries its own restart on a
   converged pass, and leaves malformed storage alone.
7. **+7b: headscale joins the trust lane via STORE OVERLAY.** Its image is
   distroless (no `/bin/sh`, no CA env knob — measured) but its OIDC-at-
   startup fetch (ADR 0020's rehearsal lane) reads the system store file, so
   the bundle mounts directly over `/etc/ssl/certs/ca-certificates.crt`
   read-only — no env pin, works through both the pure-Go and OpenSSL lanes.
   **The bundle anchors BOTH staging intermediates** — (STAGING) Ersatz
   Emmer YR2 (RSA) AND (STAGING) Dastardly Durum YR1 (ECDSA): lego picks
   either key family per issuance and the box served both families at the
   flip, so a single-anchor bundle leaves half the fleet unverifiable even
   with the mount proven live.

The classifier's `CF_ACME_STAGING` rule grew to fold the whole cutover into
ONE modify: networking + (pack-gated) headscale + coder (the two OIDC-at-
startup composes that gain/shed the trust lane) + the Access sweep. Two
operational notes measured en route: a FAILED pass still advances the
desired-state checkpoint (the next run must request the value it wants to
flip FROM, not assume the old one; and `--force-phase` remains the
single-valued escape hatch), and the staging→production flip sequence is
prove-once (staging pass) → flip pass (discard + reissue + shed lanes in one
go).

Receipts (reference box, 2026-12-14 03:2x UTC): `caServer` line gone from
the static config; staging bundle removed; coder re-rendered WITHOUT the
mount or pin and healthy; headscale Up (crash-loop cleared) and
`/health` answers 200 through the edge; every public SNI serves a
production issuer (YR1/YR2 mix, no `(STAGING)` anywhere); the cloudflared
stack is gone and the tunnel retired ("no wizard-owned gates remain");
every wizard hostname is a grey A to the box (media.* and the other
projects' proxied records belong to external owners — zone-busy doctrine:
the wizard never fights them); the traefik jail tails the access log, the
first real 401 from an off-box IP lands as a JSON line with the REAL client
address (forwardedHeaders removal working — bans and logs see the attacker,
not the Docker gateway), and `Total failed` increments. `fail2ban-regex`
scores the shipped filter 1/1 against the live line.

Steady state (all pass the same gate twice): a plain modify answers
`mode: noop`; the flip-back to staging on a future cutover re-runs the same
folds and lands the bundle, both anchors, and both mounts automatically.

### Addendum (2026-12-14, same day): fix 8 — FileX was the third OIDC-at-
startup surface, and it failed SILENTLY

Post-close operator report: FileX's login "reverted" to the password form
even though every `FILEX_OIDC_*` env var was live in the container and
`/api/capabilities` still advertised `auth_drivers: [local, oidc]`. The
mechanism (v0.61.2 docs/SSO.md, box-confirmed): FileX discovers the issuer at
startup; on the staging chain that fetch fails x509 (FileX's binary is the
same static musl/Go shape as coder/headscale), and FileX then **starts anyway
without SSO, logging `oidc: SSO disabled until restart` — with no health
signal**. The production flip's pass never recreated the filex container
(unchanged compose), so the degraded boot outlived the CA flip entirely;
`docker restart` restored the bounce to Casdoor (browser-proven:
`/admin/login` → `auth.openmerge.me/login/oauth/authorize`).

Fix: FileX joins the staging trust lane exactly like headscale — the bundle
overlays `/etc/ssl/certs/ca-certificates.crt` read-only when staging is on
(its image ships the store file; no env pin), the classifier's ACME flip
folds the filex phase (pack-gated), and the render pins carry the shape.
Doctrine update: the trust-lane membership test is **"fetches its own origin
server-side at startup"**, and the silent-degradation classes differ — coder
crash-loops (loud), headscale crash-loops at the wizard's own health gate
(caught at the flip), FileX boots degraded (nobody noticed for hours). Any
future pack doing issuer/discovery fetches at startup joins this lane at
birth, not after an outage. Two side-notes from the investigation:
`filex settings reseed --all` is the CLI's env-over-DB repair lane (the
env-managed provider itself is live-env — the reseed was a no-op for OIDC but
rewrote the unrelated instance defaults back to shipped values, acceptable
under wizard-source-of-truth doctrine), and `/api/auth/oidc/login` 404s at
the pin — the start route is `/api/auth/oidc/start`.


### Addendum (2026-12-14, later that day): fix 9 — workspace-app hostnames served the self-signed default; the wildcard now rides a DNS-01 resolver

User report post-reboot: `hermes-desktop--…--<user>.<root>` rendered
`MOZILLA_PRIX_ERROR_SELF_SIGNED_CERT` and the coder app router answered a
plain `404 page not found` (routing fine, cert lane broken). Mechanism,
measured with a throwaway probe container read back through Traefik's API:
the B4 recut rendered the coder workspace-app router as `HostRegexp(...)`
with `tls.certresolver: letsencrypt` and documented "one HTTP-01 cert per
workspace app host, minted on first request". **Regexp rules contribute NO
domain to ACME** — the router never had a name to request, and Traefik
served the self-signed SNI default exactly as observed. The cloudflared era
masked this: the CF edge terminated a Universal SSL wildcard.

Fix (rollout fix 9, this commit):
- the static config (wizard-owned, same wholesale ACME patch) now renders a
  SECOND resolver, `letsencrypt-dns`, dnsChallenge/provider cloudflare,
  same email, same acme.json storage, same staging-CA semantics (the
  CF_ACME_STAGING flip writes caServer on BOTH resolvers),
  `delayBeforeCheck: 10`;
- the coder wildcard router declares the SAN instead of hoping to earn one:
  `tls.domains[0].main: "*.<root>"` + certresolver `letsencrypt-dns`.
  Label parsing of `tls.domains` verified live on v3.8.0 (probe router JSON);
- the token rides Dokploy's OWN env lane — `settings read/write-traefik-env`
  (source-measured: read returns the live container env newline-joined, so
  the wizard's merge preserves foreign lines and converges token ROTATION
  without ever blanking someone else's posture; write responds immediately
  and recreates in the BACKGROUND, so the sync polls `settings health`).
  `CLOUDFLARE_API_TOKEN` changes already fold the networking phase (auth
  keys), so rotation converges on the next pass with zero new keys.
- consequences noted: ONE wildcard cert for every app host (also dodges the
  LE 50-certificates/week/registered-domain burn that per-app-host issuance
  means), renewals need no inbound ports at all, and the `_acme-challenge`
  TXT is lego's own (NOT wizard-ledgered — the DNS lane's upsert-by-name set
  never touches it). The env write recreates the container: one planned edge
  bounce (~seconds), after which the static patch (same pass) is live too.
- carried to B6: the wildcard A itself — `*.<root>` grey today (pre-cutover
  residue) — joins the wizard's managed-records set alongside the new
  SPF/DMARC hygiene records.

### Addendum (2026-12-14, later that day): fix 9 rollout receipts — wildcard issued, production issuer

Applied via `modify --force-phase coder` then `networking` (one bounce, as
planned): Traefik recreated with `CF_DNS_API_TOKEN` in its container env
(count=1), `letsencrypt-dns` present in the static config and in acme.json's
resolver stores, and `openssl s_client` at a workspace-app SNI now serves
`subject=CN=*.<root>`, `issuer=Let's Encrypt ... YR2` (production — the
staging flip's semantics survived the cutover), validity +90d. The zone
carries `_acme-challenge` TXT residue as expected — lego's own, deliberately
unledgered. One live defect surfaced during verification and is NOT the cert
lane: the workspace-app hostnames now 404 at coderd itself (connection log:
`ConnectionMethod=workspace_app Code=404`) even though the agent registers
the apps healthy — under triage as the subdomain-proxy config question
(`CODER_WILDCARD_ACCESS_URL` shipping on the compose render since B1),
tracked below B4's rung, not a blocker for the TLS claim this addendum
proves.

### Addendum (2026-12-14, evening): fix 10 — the HostRegexp capture was v2 syntax; the v3-native wildcard lane is Host()

The fix-9 addendum's closing "one live defect" is resolved, and it was never
the cert lane. Box-proven mechanism on the pinned traefik v3.8.0: the
`{name:regex}` placeholder inside `HostRegexp(...)` is **v2 rule syntax**.
Under the v3 default (no `ruleSyntax` set) the braces are parsed as a literal
RE2 fragment — the router COMPILES, reports `status: enabled` in the API, and
**never matches**. Every workspace-app hostname therefore fell to Traefik's
no-router 404 (plain `404 page not found`; the widened access log caught it
with `RouterName: null, OriginStatus: 0` — nothing upstream). The user's
browser met the same 404 for a second, orthogonal reason worth recording:
Firefox's HTTPSE Upgrade had *invented* the app hostnames against the
cloudflared era, so post-cutover visits replayed before the wildcard A was
wizard-managed. Three probe traps paid for on the way:
`curl -H 'Host: https://…'` (URL form, not a hostname) is silently dropped by
libcurl — use `curl https://host/ --resolve host:443:ip`; a shell pipe with an
empty output file fakes a "200 + HTML" verdict (check the `<title>`: it was
Dokploy's own SPA, and Dokploy answers 200 HTML for ANY Host, which had been
reading as "coderd routes it fine"); and Traefik's access-log filter shipped
401/403-only, hiding the 404 verdict until temporarily widened (then restored).

Fix (rollout fix 10, this commit): the coder wildcard router rule is now the
v3-native wildcard `Host(`*.<root>`)`. Coder's app hostnames are exactly ONE
DNS label (`app--ws--owner`, dashes not dots), so the single-star form covers
the lane precisely; its computed priority (stars excluded from rule length)
keeps every concrete `Host()` router ahead of it, and coder's own subdomain
proxy owns the structural check (unknown shape = its 404, not the edge's).
`tls.domains[0].main` (fix 9) is untouched and remains the SAN source —
wildcard `Host()` rules contribute nothing to ACME either. Dropped from the
render: the capture template, its brace-quantifier caveat, and the
regex-escape helper (no longer needed).

**Fix 10 rollout receipt (same evening)**: `modify --force-phase coder`
(189.7s) shipped the rule; the live router reads `Host(`*.<root>`)` and the
workspace-app lane is proven through the edge — the agent desktop front
answers `200` with its own page title, the SSO-fronted opencode shim answers
its `302` to the door, and code-server `307`s to its folder route: no 404s
left at the proxy, structural host vetting now owned by coder as designed.

## Addendum (2026-12-14, B5 code lands): the cf-CLI device-flow bootstrap is the credential lane

`networking/cf_bootstrap.py` ships the ladder's auto-config rung: the operator
supplies `ROOT_DOMAIN`, and the wizard mints, stores, verifies, rotates, and
revokes its own zone-scoped token through the pinned cf CLI (the
`CF_CLI_VERSION` constant from the B2 lane — reused, not re-pinned). What the
line commits to, in code:

- **The lane runs before the networking phase, on every pass**
  (`_run_lifecycle_flow` → `_converge_cloudflare_bootstrap`): a stored token
  is VERIFIED (`cf user tokens verify` — active: reuse, zero writes; stale:
  ROTATE); no state file + env token → untouched, existing boxes pay nothing
  and make zero cf calls; no credential at all → device-flow mint when
  interactive and opted in, otherwise the pass fails with the message naming
  both doors. The outcome rides the plan summary as `cloudflare_bootstrap`
  (a deliberate deviation from "note in the phase notes": the rotation happens
  before the phase object exists, and the summary field is where operators
  read host-lane outcomes — `host_prerequisites` and `host_cage` set the
  pattern).
- **Device-flow env hygiene**: the login runs
  `cf auth login --device --no-browser --force` with `CLOUDFLARE_API_TOKEN`
  AND `CLOUDFLARE_ACCOUNT_ID` UNSET from the child env (the token is the
  measured no-op trap; the account pin is the measured wrong-account trap
  when the operator has more than one), `CF_SEND_TELEMETRY=false` on EVERY
  subprocess env (the posture the B2 note assigned to this call site), and
  the CLI's stderr streamed so the operator actually sees the one-time code
  and URL while the 300s consent window runs (wait cap 330s so the CLI's own
  expiry message is the failure the operator reads).
- **Zone-scoped by construction**: discovery is
  `cf zones list --name <«root»>` and the account id is read off the ZONE
  payload — `cf accounts list` is never trusted for this because a
  zone-scoped token answers it with an empty array (measured). The policy
  resource is the discovered zone's own id
  (`{"com.cloudflare.api.account.zone.<zone-id>": "*"}`, the B4-era measured
  `--policies` shape on `cf accounts tokens create`), the grants are the two
  the runtime lane needs, resolved live via
  `cf accounts tokens permission-groups list`: a name we expect missing
  ABORTS the mint and prints the live group list — a renamed upstream group
  must never silently downgrade the token. Matching normalizes the name
  (`Zone/Zone Read`, `Zone - Read`, … aliases → one fold) and embeds the
  entry's `uuid`. The secret exists only on the create response
  (`result.value`, `cfat_`-prefixed); the wizard never logs it.
- **State docs + ledger**: `cloudflare/token` (0600) and
  `cloudflare/config.json` (0600: zone id, account id, token id, name,
  minted-at) in the state dir, plus the exact ladder row
  `account:{account_id}:api-token:{stack}-wizard` (resource_type
  `cloudflare_api_token`, resource_id = the mint's id) written through
  `write_ownership_ledger`. A rotation REPLACES the row by scope and then
  revokes the superseded token — already-gone converges as a note.
- **Consumption**: `with_cloudflare_state` makes the state docs OUTRANK the
  env values for the token, account, and zone before any Cloudflare object is
  built — the same value keeps flowing the existing lanes
  (`edge_https.sync_traefik_dns_token`, the DNS upserts). raw-input.json is
  deliberately captured BEFORE the overlay (and `CLOUDFLARE_BOOTSTRAP` joins
  both ignored-key sets): a minted token leaking into the persisted pair would
  read as a `CLOUDFLARE_API_TOKEN` change on every later modify and fold
  networking forever — the noop gate dies first, and the secret leaks second.
- **Uninstall teardown**: the planner maps the new type to the networking
  phase, retain-safe, priority 62 — AFTER its own DNS rows (60), because
  those deletions authenticate with the token being revoked. The executor
  hands the row to a cf-CLI lane: `cf user tokens revoke --body
  {"token": …}` authenticated with the token itself (a zone-scoped token
  carries no token:edit, so self-revocation is the only lane it can present;
  the verb/flag is trusted from the API docs — no cf binary on the dev box
  today, B7's fresh-box proof is the receipt), error 1000/404 detail converges
  as already-gone exactly like the compose/DNS DELETE lanes, state docs come
  out, and `clear_state_documents` sweeps the `cloudflare/` subtree.
- **Parsing doctrine**: no `--json`/`--output` exists (the permanent ADR 0027
  finding), so every read strips an optional `result_info:` line and parses
  the trailing JSON document, leniently; an empty array is an ANSWER (that is
  how "no zone here" and the stale-scope account signal read).

**Reference box posture**: the env token stays. The bootstrap is opt-in
(`CLOUDFLARE_BOOTSTRAP=1`) until B7's fresh-box proof carries the full
from-zero story; a ROOT_DOMAIN rotation on a bootstrapped box means deleting
the state-dir `cloudflare/` pair and letting the next interactive pass re-mint
against the new zone (the config pins the zone it minted for — stated limit,
not a bug in this rung). The guided first-run prompt still asks for the
hand-made token; the ROOT_DOMAIN-only flow is the `--env-file` lane B7 proves.

Full suite 1537 passed / 1 skipped, ruff and mypy clean.

## Addendum (2026-12-14, B6 code lands): the tunnel era is swept, the managed DNS set grows

The ladder's lifecycle rung lands as a sweep, not a feature: the Cloudflare
Tunnel era's last moving part — `dokploy/cloudflared.py`, the compose-app
backend that minted and retired the connector — is deleted, and every caller
moves to lanes that already exist. What the commit locks in:

- **Connector retirement rides the Dokploy API.** `_retire_connector_compose`
  (networking/planner.py) enumerates `project.all` on the same token client
  fix 9's traefik-env lane already uses, finds `{stack}-cloudflared` in the
  stack project, and deletes it with `compose delete` (`--deleteVolumes` is
  required by the CLI at the pin — ADR 0027's measured shape). Ordering
  doctrine survives unchanged: connector BEFORE tunnel delete, because live
  WS connections make the tunnel DELETE answer 1022; the retry ladder in
  `CloudflareApiBackend.delete_tunnel` stays for legacy ledger rows. Dry-run
  answers `Would retire…` (verified when a client is wired, never mutating).
- **The managed DNS set is spec-driven.** `managed_dns_specs()` (pure, exported)
  renders: a grey A per public hostname, `*.<root>` (the single-label
  workspace-app lane — fix 9's "carried to B6" note; a singleton with the
  coder pack's own wildcard hostname when that resolves to the same name,
  and `optional=True` so a foreign zone neighbour degrades instead of
  failing, exactly like the coder wildcard today), and — gated on
  `shared_core.mail_relay`, the same gate that deploys postfix — SPF TXT on
  the apex and on the mail hostname (`v=spf1 ip4:<VPS_HOST> -all`) plus DMARC
  TXT on `_dmarc.<root>` (`v=DMARC1; p=none;`). Values come from planner-known
  data only. `_acme-challenge.` TXT stays lego's — the managed set never
  touches it (fix 9's line, kept).
- **TXT ledger scopes carry the type.** A rows keep `zone:{zone}:{name}`;
  TXT rows are `zone:{zone}:{name}:TXT`, so a hostname that carries both an A
  and a wizard TXT keeps one row per record. The prune lane parses the
  suffix, deletes only wizard-shaped residue (A/CNAME on `VPS_HOST`, tunnel
  CNAMEs, TXTs that start `v=spf1 ip4:` or equal the DMARC string), and an
  operator-repurposed record is left standing with a note. TXT adoption is
  by-name-exact-content (fix 6's doctrine, unchanged for A records).
- **Retired env contract.** `CLOUDFLARE_TUNNEL_TOKEN`/`CLOUDFLARE_TUNNEL_NAME`
  join both raw-env ignore sets (present/changed/removed is plan-neutral), and
  inspect-state reports a carried key as one INFO note — never a failure. The
  mock zone sheds its tunnel fixtures (`CLOUDFLARE_MOCK_EXISTING_TUNNEL_ID`
  and friends); the mock-contamination guard keeps the whole
  `CLOUDFLARE_MOCK_EXISTING_*` prefix, so live-run protection survives. The
  upgrade drift report drops the connector candidate.
- **inspect-state grows the posture section.** The snapshot carries
  `cloudflare_direct`: the rendered managed set, the zone id, and a
  credential lane (B5 state docs presence, `credential_id`, minted-at, and a
  read-only verify through `cf user tokens verify` — `unavailable` when the
  cf binary is absent, `unreadable` when the state pair is corrupt, never a
  raise, and the secret itself never echoes — key names dodge the redactor's
  `token` substring on purpose).
- **B4-era inversion swept** (found live during the audit):
  `uninstall/planner._networking_complete` still REQUIRED a `cloudflare_tunnel`
  row, inverting the direct era — it truncated `compute_remaining_completed_steps`
  at bootstrap for every grey-cloud ledger. Completeness is now the grey-A set
  (every planned hostname owns a row; the degradable wildcard/TXT extras are
  not required). Legacy tunnel rows still tear down through the executor's
  getattr lane and still leave the ledger through the builder's filter.

Reference-box note for the rollout: a plain modify on an already-installed box
does NOT fold the wildcard or the TXT trio by itself — the classifier diffs
env, and the managed-set growth is invisible there. The box proof runs
`modify --force-phase networking`, which converges the set and re-ledgers it;
the drift report flags the same pending creates, so a resume-path pass folds
them automatically. Full suite 1543 passed / 1 skipped, ruff and mypy clean.

### Addendum (2026-12-14, night): B6 reference-box migration receipt — managed set folded live

`modify --force-phase networking` on the reference box folded the grown
managed-DNS set without incident: the zone's pre-cutover wildcard A was
ADOPTED by name (one record, now a ledger row), the mail TXT trio published
earlier by hand matched the planner's rendered values and converged to
ledger rows (`zone:<id>:<name>:TXT` scopes), every app grey-A carries its
row, and the next plain pass answers `noop`. Uninstall's DNS teardown will
therefore remove exactly this fifteen-row set (thirteen grey A's + three
TXTs minus overlap) — ledger-scoped per ADR 0006. The `_acme-challenge`
lane stays lego's, confirmed by absence: the zone shows no residue.
A live observation for B7: the operator laptop's probes tripped the cage
(fail2ban all-ports ban after a 34-port SYN sweep — the cage works; run
external sweeps from a NON-probing host or wait out the ban, and mind the
bantime when scripting receipt passes).

### Addendum (2026-12-14, late): auth-probe containers survive Dokploy's row deletes — the lane now sweeps by name

A B8-era leftover sweep counted fourteen
`{stack}-dokploy-wizard-auth-probe-*-auth-probe-1` containers live on the
reference box while Dokploy's own tables showed zero probe projects and zero
probe composes. The qualification lane's teardown (compose row, then project
row) had succeeded every time — yet the sleep-3600 containers survived,
which narrows the 2026-12-10 finding: `compose.remove`'s `docker compose
down` can itself race swarm teardown and strand the task container. The
lane is deliberately row-blind now: both `_qualify_dokploy_mutation_auth`
(entry and `finally`) and uninstall's probe cleaner finish with a
name-prefixed `docker rm -f` sweep (best-effort — a missing docker CLI
degrades to zero, never an error), so the probe can never stack across
modify passes, the uninstall quiescence wait never trips on a ghost, and a
proof's leftover gate stays green. The probe stays ledger-external (ADR
0006's documented exception: the sweep is by wizard-owned name prefix, so
it can only ever remove what the wizard created).

### Addendum (2026-12-14, late): B8 closed — the cage receipts, and the one CLI measured gap

External TCP sweep of the reference box (44 ports, leisurely connect with
pauses — not a SYN flood, see the ban note above): **only 22, 80, 443
answer**. Everything else — Dokploy's 3000, the pack ports, the
30000-30100 swarm publish range — is invisible from outside. The on-box
truth matches the render: ufw carries the numbered LIMIT-22 / tailscale0 /
80/443-tcp / 443-udp set (v4+v6), DOCKER-USER carries the f2b-traefik
multiport chain and the unconditional DROP of the control-plane port, and
both jails (sshd, traefik) are live and actively banning — the same ban
lane that ate the operator laptop mid-sweep is the proof they work.

Measured gap, recorded per the CLI-first law: `dokploy server security`
cannot answer for this box. The server table is empty (`server all --json`
returns `[]`), the procedure takes a `serverId` that does not exist for a
local install (`--serverId local` answers HTTP 400), and the verb does not
take `--json`. It is a REMOTE-server inventory: it reads the cage of a box
Dokploy manages over SSH, not the machine it runs on. The host-cage receipt
therefore stays the OS-level capture above — the CLI gap is the product's,
not the wizard's, and no lane change follows.

Gallery duty folded in the same sweep: the `day2/cli-dokploy` fixture now
prints the post-B6 roster (cloudflared gone from the box and the frame),
and the studio measures terminal frames from the document instead of
guessing line pitch, so a growing roster can never clip again.

### Addendum (2026-12-14, night): the remote helper carries a PTY for device-flow installs

Pre-flight for the B7 fresh-box `proof`: the device lane refuses to fire on a
non-TTY pass (by design — the operator must SEE the URL and one-time code),
and the remote helper ran every command over a plain `exec_command` channel.
The proof flow now decides per-run from the env file it uploads: opted into
`CLOUDFLARE_BOOTSTRAP` with no `CLOUDFLARE_API_TOKEN` means consent is
coming, so the two install commands run under an allocated PTY (the stream
layer already strips the PTY's CRs; the CLI's stderr merges into the same
channel, so the code prints as a live `[remote:mutate-install:stdout]` line).
Everything else keeps the plain exec lane. Without this the B7 proof would
die at exactly the step it exists to witness.

### Addendum (2026-12-14, B7 burn, measured): the mint moves to the USER-token lane

The first fresh-box `proof` rode the PTY lane end to end — the device code
streamed, consent landed, login reported success — and then the mint died:
`403 [9109]` on `/accounts/<«account»>/tokens/permission_groups`. What
followed was a measurement campaign on the burn box, and the verdict is a
product ceiling, confirmed three ways, plus one operator-visible trap we now
design around:

- **The default OAuth grant has no token authority at all.** A plain
  `cf auth login --device` comes back with **478 scopes** and
  `cf auth scopes --all` contains zero API-token entries. The login session
  can identify and discover (`cf zones list --name «root»` answers fine),
  but every token endpoint — account lane AND user lane, CLI AND raw REST
  with the bearer — answers 9109. The mint as B5-first-coded was dead on
  arrival at the grant, not at our parsing.
- **`--scopes` REPLACES, it does not merge.** A login requesting only
  `--scopes user-api-tokens.write` came back granted
  `offline_access, user-api-tokens.write` — the 478 defaults gone. The CLI
  does validate slugs (unknown names hard-fail the login: the `…tokens.read`
  variant does not exist, and `offline_access` cannot be re-requested), so a
  dropped scope is never silent at the request layer. The bootstrap login
  therefore requests exactly its working set: `zone:read`, `user:read`,
  `user-api-tokens.write` (`DEVICE_LOGIN_SCOPES`).
- **The consent screen can still drop the scope** — it is a per-product
  toggle under **"Sensitive scopes → API Tokens Write — Grants write access
  to user's API Tokens"**, and it is NOT pre-checked (operator screenshot,
  same date). The first `--scopes user-api-tokens.write` consent that
  reported "Successfully logged in" granted 478 scopes without the token
  scope — the toggle off, the CLI reporting the CONSENTED set as granted.
  The second consent, toggle ON, granted 479 and the user lane opened:
  `cf user tokens list` answers, `cf user tokens permission-groups list`
  answers, minting works. The wizard's device login cannot see the screen,
  so the B7 runbook says: when the consent page appears, leave the API
  Tokens Write toggle ON or the mint 403s minutes later.
- **Account-token delegation is a separate, still-open product gap.** With
  the token-write scope granted, `cf accounts tokens …` STILL 403s [9109]
  to the OAuth session while the user lane works — upstream agrees
  (cloudflare/cf#433 and #616, cloudflare/developer-platform#87). The mint
  therefore rides `cf user tokens create` with the SAME zone-context policy
  bodies (`{"com.cloudflare.api.account.zone.<zone-id>": "*"}` carries the
  account reach); verify/revoke lanes already spoke the user lane, so
  nothing else about the token's life changes. The ledger row shape is
  unchanged (`account:<«account»>:api-token:<«stack»>-wizard`).
- **The three-group policy.** The user catalog spells groups flat
  ("Zone Read", "DNS Read", "DNS Write"; the account catalog's "Zone/…"
  spellings ride the alias sets). The mint now requests THREE grants, not
  the original two: the runtime adoption lane reads records
  (`list_dns_records` rides every upsert-by-name pass), so a token without
  DNS Read would mint green and die at the first networking modify — the
  exact silent-downgrade class the live-name matching exists to prevent.
- **Hand-made tokens hit the same wall without the grant.** The operator's
  pre-existing env token (verify: active, zone reads fine) also 403s on
  `permission_groups` and mint: it was never given API-tokens-edit. This
  does not weaken the design — an env-token box skips mint entirely — but
  it kills any idea of "just use the pasted token as mint authority"
  unless the operator builds it with that permission on purpose.

**What changed in code** (`cf_bootstrap.py` + its unit surface): mint via
`user tokens create` (no account pin in the child env — the policy resource
carries the reach), group resolution via `user tokens permission-groups
list`, three-group policy body, and the scoped device login above. The
state docs, ledger, rotate-on-stale, teardown, and consumption lanes are
untouched; the module's header now records the measured shapes so the next
reader does not re-derive them.

Full suite 1554 passed / 1 skipped, ruff and mypy clean. (Same batch
reunites the `_RecordingRemoteTransport` PTY signature sync with the lane
that needed it — eleven tests in `tests/test_remote_cli.py` failed without
it; the B7 preflight gates had run before the fake was flattened.)

### Addendum (2026-12-14, night): an interrupted first pass must not fail its own port preflight

Proof run #2 on the burn box never reached the device flow: it died at the
port preflight with `required ports already in use: [80, 443, 3000]` — run
#1's healthy dokploy stack rejected by the wizard that raised it. The state
dir was an empty scaffold (`applied-state.json` with ZERO completed steps,
empty ledger) because run #1 died mid-networking, before any completion
checkpoint; the restart lane (`_can_restart_incomplete_install`) knew the
shape, but neither preflight allowance did — the resume lane requires a
recorded `dokploy_bootstrap`, and the stateless fallback requires no state
dir at all. Every interrupted first install would have hit this: the
documented recovery was only manual teardown.

The fallback now reads: install mode + healthy bootstrap + (no state docs OR
an incomplete scaffold with no owned resources) → the required ports are OURS.
Two negatives pinned as tests: a state dir with completed steps still fails
(that box tracks an install — modify or `--fresh`, never silent self-converge),
and an empty scaffold behind an UNHEALTHY bootstrap still fails (the proof is
`is_healthy()`, not hope). The same lesson had already been paid once in the
drift-gate lane (the FileX sidecar incident); preflight was the last holdout.

### Addendum (2026-12-14, later that night): the burn box corrected the fix's location

The fallback widening above was necessary but NOT sufficient: run #3 still
died at the same port check. On-box classification of the identical state dir
returned `mode=resume, start_phase=preflight, phases_to_run=[…dokploy_bootstrap…]`
— the incomplete-scaffold state does NOT raise out of `classify_install_request`
(the restart-plan path never fires for it), it resumes from the empty prefix.
So the allowance had to move into the resume lane itself: a plan may treat the
required ports as expected whenever IT runs the bootstrap phase —
`dokploy_bootstrap ∈ phases_to_run` — because `reconcile_dokploy` converges
against a healthy stack (`already_present`, zero writes); the ports cannot be
beyond the plan's own authority if the plan re-runs the phase that owns them.
Three tests pin the resume shapes (burn-box plan passes; a resume plan that
skips the bootstrap while nothing records it completed still fails). The
install-mode fallback and its negatives stay — they cover the restart-plan
path (state docs that DO raise the classifier) and the stateless box.

### Addendum (2026-12-14, midnight): consent is asked only when the session cannot do the job

Runs #4, #5, and #6 of the burn-box proof died the same way three times: the
wizard printed a device code, the five-minute window lapsed with the operator
away from the keyboard, and the install failed on `cf device login exited
with status 1`. The wizard was demanding a SECOND approval from a human who
had already approved a hundred scopes that evening — because the login used
`--force` unconditionally. (The box carried a real, capable session the whole
time from the scope experiments.)

The bootstrap now probes before it asks: `session_can_mint` runs the mint's
own two capability calls — the user token catalog (fails at the 9109 ceiling
without `user-api-tokens.write`) and the zone lookup by name (answers an
empty list without `zone:read`) — each caught independently so one ceiling
cannot mask the other. Capable session → mint immediately, no consent screen,
and the outcome NOTE records the reuse; incapable or absent → the same
`--force` device login as before (the no-op trap still rules the plain
login). This is deliberate reuse of the doctrine the whole lane rests on:
the wizard verifies CAPABILITY, not PROVENANCE — an operator's own
`cf auth login` with the wizard's scopes, done at their leisure, is exactly
the credential the flow would hold seconds after consenting. The burn
runbook becomes: log in once when you have five minutes; start the proof
whenever; no second screen.

### Addendum (2026-12-14, midnight): proof run #7 minted for real and corrected the destroy lane

Run #7 got the from-zero story over the line: the resumed install verified the
session (`session_can_mint` reuse — the outcome note reads "on the
already-capable cf CLI session (no new consent screen)"), MINTED the
zone-scoped user token, wrote `cloudflare/token` (0600) + `config.json` +
the `account:<«account»>:api-token:<«stack»>-wizard` ledger row, folded the
DNS adoption, applied every phase, and passed service verification. The
STRICT second pass then died with `Unknown command: revoke` — and the
forensics turned up a chain of trusted-from-docs lies, all measured now:

- **The minted secret is `cfut_`, not `cfat_`** — `cfat_` is the ACCOUNT-token
  prefix, and the pivot moved the mint to the user lane. Docs/plan updated.
- **`cf user tokens verify` answers UNWRAPPED** — `{"id": …, "status":
  "active"}`, no REST `success`/`result` envelope (the CLI prints the result
  document, not the HTTP body). The B5-era parser trusted the envelope and
  therefore read a LIVE token as stale on pass 2 — the phantom rotation that
  then reached the revoke lane at all.
- **The CLI has NO `revoke` verb** (cf@1.1.0: create/delete/get/list/
  permission-groups/roll/update/verify). The legacy self-revoke REST route is
  dead too: `POST /user/tokens/revoke` answers 7003/7000 "No route for that
  URI", and `DELETE /user/tokens` (no id) answers 7001. The ONLY destroy lane
  is `cf user tokens delete <token-id> --force` — and it prompts (Aborted)
  without `--force`, the coder-CLI family shape.
- **Delete demands user-token-write authority; the wizard token CANNOT delete
  itself** (403 [9109] measured on a live zone-scoped token). Minimum
  privilege has a real consequence: rotate and uninstall authenticate the
  delete with the login session (or a user-lane env token that carries the
  right); an ACCOUNT-lane env token 403s against `/user/tokens/`, so the
  lane retries once on the session and otherwise fails ACTIONABLY — id
  printed, state docs kept, later pass converges.
- **Rotate now DESTROYS BEFORE MINT.** Run #7's sequence (mint, swap the row,
  failed revoke) left the superseded token ACTIVE and untracked — the account
  kept `«stack»-wizard` ×2 until this addendum's cleanup swept the orphan.
  Delete-first leaves the docs pointing at a token that exists on every
  failure path, and the retry converges (delete of a gone id converges on
  1003/404).
- **The already-gone markers narrowed to the NOT-FOUND family (1003/404).**
  Error 1000 "Invalid API Token" under delete-by-id means the AUTHORITY died,
  not that the target is gone — conflating them would report a surviving
  token as destroyed. Pinned by a dedicated test.

The B5 addendum's "the revoke verb/flag is trusted from the API docs; the B7
fresh-box proof is the receipt" clause is now fully retired: every verb the
lane speaks is box-measured, and the trusted-shape residue in the module is
zero.

## Addendum — the account id deprecation (2026-12-15)

Measured on the reference box while scrubbing the operator env file: a
zone-scoped wizard token — the exact shape this ADR's B5 lane mints — lists
zero entries at `GET /accounts` (the call that looked like the natural
account-id derivation is unavailable to our own credential), yet
`GET /zones?name=<root domain>` returns the zone with its `account.id`
already inside the payload, matching the env-supplied value byte for byte.
The planner therefore no longer hard-requires `CLOUDFLARE_ACCOUNT_ID`:
with the key absent the credential pair resolves from the root domain
through the zone payload (or through the explicit zone id when that is
what the operator supplied). An explicit account id remains honored — it is
the cross-account disambiguator it always was — and a same-name zone in two
accounts raises with that advice instead of guessing. Related measurement:
the legacy tunnel-teardown probe (`/accounts/{id}/cfd_tunnel`) 403s to a
zone-scoped token, which the ledger-only post-cutover world never notices.
The hand-made lane's required key set is now the API token alone.

### Addendum (2026-12-17): the open-ledger flip — workspace app hosts move to `*.coder.<root>` by default

The plan of record anticipated this moment: "ACME on the wildcard coder
surface (`*.coder.*` needs DNS-01)" — and the fix-9/fix-10 lanes shipped
exactly that plumbing (declared SAN, `letsencrypt-dns` resolver, `Host()`
single-star router). Once grey ingress made the nested wildcard fee-free,
the open ledger kept only one line for it: "only the default flip is left".
The flip is now landed: the coder pack's `coder-wildcard` hostname default
moved from `*` to `*.coder`, so workspace apps ride
`<app>--<ws>--<user>.coder.<root>` instead of squatting on the zone-wide
wildcard. `CODER_WILDCARD_SUBDOMAIN=*` is the deliberate opt-out back to the
old shape (the resolver honors either; both stay optional/degradable DNS
specs, so a foreign record at the name lands as a noted skip, never a
collision). The zone wildcard `*.<root>` remains a managed singleton either
way — other hosts may count on it and opt-out boxes need it.
