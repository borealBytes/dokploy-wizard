# Direct ingress + host cage + cf-CLI auto-config (ADR-0029 research)

Plan of record for the Cloudflare Tunnel retirement, the host cage ADR-0023
promised, and the domain-only Cloudflare bootstrap. Cites ADR-0002
(superseded here), ADR-0023 (completed here), ADR-0029 (assigned), ADR-0027
(CLI-first — this is its networking application). All product facts below
are from official documentation or measured command output on 2026-12-13;
community material is labeled.

## Measured exposure tonight (the finding that makes this urgent)

The tunnel-era doctrine ("the box publishes no service ports") was not the
truth on the box — probed from outside the box, the first time:

| Fact | Receipt |
|---|---|
| UFW `Status: inactive` | `ufw status verbose` on the reference box |
| :80, :443, :3000 public on 0.0.0.0 | external TCP connect from laptop; `ss -tlnp` shows docker-proxy binds; :3000 answers the Dokploy panel |
| Traefik answers bare-IP plain HTTP with 404 | `curl http://<box-ip>/` → 404 |
| DOCKER-USER empty | `iptables -L DOCKER-USER` — no chain entries |
| Traefik dashboard (8080) NOT published | external probe: filtered ✓ |

Dokploy publishes Traefik 80/443(+443/udp HTTP3) and panel 3000 as
`mode=host` swarm publishes on all interfaces; it has **no loopback-publish
option** and warns out-of-band bind changes get recreated away — the
documented control point is the firewall layer
(docs.dokploy.com/docs/core/web-server, /core/manual-installation,
/core/guides/production-hardening). Docker official: published-port
packets bypass UFW's INPUT chains entirely
(docs.docker.com/engine/network/packet-filtering-firewalls/ —
"effectively ignoring your firewall configuration").

## Decisions (decided 2026-12-13, recorded by ADR-0029)

1. **Hard replace** the tunnel ingress (no `INGRESS_MODE` flag): one
   ingress path; `modify` migrates existing boxes convergence-first.
2. **Grey-cloud**: Cloudflare becomes DNS-only. The 100 MB body cap is a
   property of the proxy, not the tunnel, so grey is the only variant that
   lifts FileX's limit (CF free plan).
3. **Cloudflare Access OTP is retired**, executing ADR 0020's no-Access
   doctrine addendum (teardown lanes already exist in
   `networking/planner.py`).
4. **The wizard speaks the `cf` CLI** for all Cloudflare-side work
   (ADR-0027), and the operator supplies only `ROOT_DOMAIN` — the
   credential bootstraps via the OAuth device flow and a wizard-minted
   account token.
5. **Gitea SSH stays tailnet-only** for the first direct release
   (`expose: 2222`, never host-published — today's truth, unchanged).
6. Both fail2ban jails (sshd + Traefik auth-fail) ship; recidive later.

## cf CLI facts (measured on v1.0.0-beta.28 + developers.cloudflare.com/cf)

- Device flow is the DEFAULT of `cf auth login`; headless idiom is
  `cf auth login --device --no-browser` — prints
  `https://dash.cloudflare.com/oauth2/device/verify` + 8-char code to
  **stderr**, "You have 5 minutes" (CLI cap `DEVICE_FLOW_MAX_DURATION_SECONDS=300`),
  polls (RFC 8628), honors `slow_down`/`authorization_pending`.
- **Gotchas**: with `CLOUDFLARE_API_TOKEN` exported, `login` no-ops
  (exit 0) — bootstrap must unset it; deny/expire/timeouts are all exit 1
  with distinct messages; account resolution without `CLOUDFLARE_ACCOUNT_ID`
  fails non-interactively when >1 account ("unable to select one in
  non-interactive mode", /cf/ci/); `-z <domain>` form needs account-read
  on the token (zone-ID form does not).
- Scopes: `--scopes` validates against cf's registered catalog; the
  default login granted 476 scopes on the operator account (measured
  `cf auth whoami`-adjacent profile), incl. `account_api_tokens:create`.
- Credential files: `~/.config/cloudflare/config/<profile>.json` (0600;
  `oauth_token`, `refresh_token`, `scopes[]`); keyring OPTIONAL (Linux
  backend is `secret-tool`; headless falls back to plaintext 0600 with one
  warning). There is **no `CLOUDFLARE_API_TOKEN_FILE`** — the systemd
  timer lane feeds `EnvironmentFile=` with `CLOUDFLARE_API_TOKEN` +
  `CLOUDFLARE_ACCOUNT_ID` (documented CI lane, zero persisted state, no
  keyring dependency).
- Token minting (`cf accounts tokens create`): `--name` +
  `--policies '[{"effect":"allow","permission_groups":[{"id":"<uuid>"}],
  "resources":{"com.cloudflare.api.account.zone.<zone-id-hex>":"*"}}]'`
  (+ `--expires-on` optional; omitted = never). The secret is
  `result.value` on the CREATE response ONLY (`cfat_` prefix; list/get
  expose prefix/suffix). Account tokens are CF's documented shape for
  durable service principals (/fundamentals/api/get-started/account-owned-tokens).
  Permission-group UUIDs: fetch at bootstrap via
  `cf accounts tokens permission-groups list` (values NOT captured tonight —
  the dev token lacked read; do it with the OAuth session).
- DNS: `cf dns records list -z <id|domain>` (filters incl. `--name
  ends_with:<domain>` operator grammar measured); create/edit/update are
  **--body-only** (`'{"type":"A","name":"filex","content":"<ip>","proxied":false,"ttl":1}'`);
  delete needs `--force` (non-interactive without it = exit 1 `Aborted.`);
  `cf zones list --name <domain>` finds the zone (exact + operators measured).
- Scripting: stdout = JSON (object or array), stderr = everything else
  incl. `result_info: {...}` pagination line; `-q/--quiet` suppresses it;
  no `--json/--output` global; `--dry-run` resolves the request without
  credentials; `CF_SEND_TELEMETRY=false` for the box; errors are box-drawn
  on stderr, exit 1.
- Limits: 1200 req/5min per token; 500 account tokens/account.
- The records-list `--name` filter matches the FQDN, not the label
  (`--name headscale` → count 0; `--name headscale.openmerge.me` → the row).
- A stack hostname that must proxy an HTTP/1.1 upgrade (headscale's TS2021)
  must be DNS-only: Cloudflare Proxy AND Tunnel drop it (pinned headscale
  reverse-proxy doc + juanfont/headscale#1468; reproduced 2026-12-13 as a
  500 on POST /ts2021 through the tunnel, 400-noise-layer on forced h1
  direct to Traefik).

## Dokploy facts (docs.dokploy.com + CLI v0.30.7 openapi enumeration)

- Direct public ingress on grey A records + Let's Encrypt **is** the
  documented happy path (/core/domains/cloudflare, /core/domains/others);
  the warning to order DNS-before-domain for cert issuance applies to our
  cutover sequencing.
- The shipped Traefik static config already carries
  `certificatesResolvers.letsencrypt.acme` (httpChallenge on `web`,
  `storage: /etc/dokploy/traefik/dynamic/acme.json` — host-mounted,
  survives recreates; Dokploy chmods 600) but with placeholder
  `email: test@localhost.com` against the PRODUCTION CA. The wizard must
  patch the email (and point `caServer` at
  `https://acme-staging-v02.api.letsencrypt.org/directory` during the
  cutover proof — LE "highly recommend"; 5 certs/identifier-set/7d will
  bite a flappy proof). No per-field CLI: whole-file
  `settings update-traefik-config --traefikConfig '<yaml>'` (or file edit
  + `docker restart dokploy-traefik`, the documented manual flow).
- Our compose-label routing is the documented "Method 2 (manual)";
  Dokploy's redeploy label-stripping is SCOPED to its own
  `<appName>-<key>-*` router/service prefixes (code
  `utils/docker/domain.ts removeDomainLabels`) — our short router names
  can't collide. `.tls: "true"` + the entrypoint's default
  `certResolver: letsencrypt` = certs mint automatically once :80 serves.
- HTTP→HTTPS post-cutover: replace our XFP-header drop-in with the
  Traefik-native `entryPoints.web.http.redirections.entryPoint` (the ACME
  challenge router is priority-MaxInt and auto-excluded; direct clients
  carry no X-Forwarded-Proto, and forwardedHeaders trust must be DROPPED
  so rate-limit + logs see the real RemoteAddr — doc.traefik.io
  entrypoints + acme pages).
- TLS floor via `entryPoints.websecure.http.tls.options` +
  `tls.options.<name>.minVersion` (no Dokploy UI — static file).
- Access-log lane for fail2ban: Dokploy's "Requests" toggle writes JSON
  access.log into the dynamic dir BUT its cleanup cron trims to 1000
  entries — run our own `accessLog.filePath` + logrotate (USR1 reopen),
  with `filters.statusCodes: ["401","403"]` to shrink volume. v3 field
  names: `ClientHost`, `RouterName`, `DownstreamStatus` (v2-era community
  filters reference renamed fields — write our own).
- Panel: keep :3000 closed (recovery: `docker service update --publish-add
  published=3000,target=3000,mode=host dokploy`); dashboard toggle stays
  off; Dokploy ships its own checker we can cite as a gate:
  **`dokploy server security`**.
- Daemon posture from Dokploy's own hardening guide:
  `/etc/docker/daemon.json` `"live-restore": true, "userland-proxy": false`.

## fail2ban/UFW facts (noble package files + official wiki + manpages)

- Layout: overrides ONLY in `jail.local` / `jail.d/*.local` (shipped
  jail.conf header + man jail.conf(5) merge order). MUST override
  Debian's `jail.d/defaults-debian.conf` (forces `banaction=nftables` —
  a separate inet table on INPUT only, blind to Docker's FORWARD path —
  and `backend=systemd` globally).
- **sshd jail trap (measured class)**: noble's failure lines carry
  `_SYSTEMD_UNIT=ssh.service` + `_COMM=sshd-session` (OpenSSH 9.8+), but
  the shipped filter matches `sshd.service` literally → 0 records. Fix:
  `journalmatch = _SYSTEMD_UNIT=ssh.service` in our .local.
- UFW action: only `ufw` exists (no ufw-multiport). Bans become ordinary
  persisted UFW rules (survive reload/reboot, visible in `ufw status`);
  all-ports host-wide; live sessions of a banned IP ride ESTABLISHED —
  use `banaction = ufw[kill-mode=ss]` (`iproute2 ss -K`).
- Traefik jail: per-jail `chain = DOCKER-USER` on the iptables lane
  (official wiki Fail2Ban-and-Docker: single instance, per-jail chain,
  f2b jump lands at top of DOCKER-USER). Docker official confirms
  DOCKER-USER is jumped to BEFORE Docker's own chains (covers
  DOCKER-INGRESS too) and sees post-DNAT packets (match original dst via
  `-m conntrack --ctorigdst/--ctorigdstport`); moby source (golden files):
  DOCKER-USER created empty, first FORWARD jump, never flushed by Docker;
  UFW's MANAGE_BUILTINS=no keeps the jump across ufw reload (deb-verified
  ufw-framework(8)).
- **Official docs never state swarm-ingress bans work** (community
  reports only) → the pass includes a 10-second live proof: temp
  `iptables -I DOCKER-USER -s <probe-ip> -j DROP`, off-box curl :443,
  remove.
- Lockout ordering (man ufw(8) REMOTE MANAGEMENT): add allows BEFORE
  `ufw --force enable`; `ufw limit ssh/tcp` (6/30s documented);
  `ignoreip = 127.0.0.0/8 ::1 100.64.0.0/10` (space/comma CIDRs, man
  documented; /10 is a trivial in-memory check); provider VNC console
  verified BEFORE enabling.
- unattended-upgrades (noble deb + Ubuntu docs): drop
  `/etc/apt/apt.conf.d/20auto-upgrades` (Update-Package-Lists +
  Unattended-Upgrade "1") + `52unattended-upgrades-local` override idiom
  (sort after 50), Allowed-Origins `${distro_id}:${distro_codename}-security`
  set ships in the template; verify
  `unattended-upgrade --dry-run --debug`; keep Automatic-Reboot off.
  cloud-init `ssh_ufw_install` does NOT exist on noble (deb-verified) —
  our cage is the authority.
- Persistence: dbfile /var/lib/fail2ban/fail2ban.sqlite3 + raised
  `dbpurgeage`; recidive jail ships disabled (enable later, not v1).

## The ladder (execution order, each row one gated commit/step)

| # | Step | Gate |
|---|---|---|
| B1 ✅ | ADR-0029 lands (supersedes 0002; closes 0023; cites no-Access); scrub the "UFW blocks host→overlay" comments (coder/filex/gitea) — UFW is inactive on the box today | doc review + grep (done 2026-12-13, receipt below) |
| B2 ✅ | host_prereqs: fail2ban + unattended-upgrades install; cf CLI lane (npm-only reality — see the B2 note below — `CF_SEND_TELEMETRY=false` moves to the B5 call site) | package state (done 2026-12-13, gates green) |
| B3 ✅ | The cage: Contabo-console precondition → daemon.json posture → `ufw allow 22/tcp` + limit + tailscale → `ufw --force enable` → allow 80,443 → DOCKER-USER rules (drop-3000-always; conntrack-scoped 80/443 except ACME) → fail2ban jails as above → **live swarm-ingress ban proof** | config renders + off-box sweep (panel gone, doors up) |
| B4 ✅ | Ingress recut (fix 9 same day: workspace-app wildcard now DNS-01; see ADR addendum; fix 10 same evening: v3 rule syntax — wildcard router is Host(`*.<root>`), see ADR addendum): delete cloudflared pack + tunnel API lane; Access lane deleted; DNS → `cf dns records` A-records grey (upsert by name); acme email + staging-CA-for-cutover patch via `settings update-traefik-config`; native redirect entrypoint replaces edge_https drop-in; forwardedHeaders trust stripped; accessLog lane of our own | all hostnames serve real LE certs on :443; staging receipt — CLOSED 2026-12-14, production flip + rollout fixes 1–8 (receipts in ADR 0029 addenda) |
| B5 ✅ | Auto-config bootstrap: install-step `cf auth login --device --no-browser --force --scopes zone:read --scopes user:read --scopes user-api-tokens.write` (unset env token first; `--scopes` REPLACES the 478-scope defaults — measured; login asked only when `session_can_mint` finds the box session lacking) → zone/account discovery (`cf zones list --name <domain>`, account id off the zone payload) → mint `cfut_` `{stack}-wizard` zone-scoped **USER-owned** token via `cf user tokens create` (permission-group ids resolved live from the USER catalog; three grants: Zone Read + DNS Read + DNS Write; secret only on the unwrapped create response), consent screen's "Sensitive scopes → API Tokens Write" toggle must stay ON → state dir `cloudflare/token` 0600 + `config.json` + ledger row `account:{id}:api-token:{stack}-wizard`; token verify guard on every pass (UNWRAPPED `{"id","status"}` answer); rotate-on-stale (destroy before mint); uninstall destroys by id (`cf user tokens delete <id> --force`, session authority; not-found converges) | fresh install with ONLY ROOT_DOMAIN + device pin; second pass no-ops — **LANDED + BOX-PROVEN 2026-12-14** (run #7: mint `cfut_` user token, state docs 0600, ledger row, DNS adoption, services verified; run #8: verify→reused zero writes + STRICT noop; the ACCOUNT lane 403s [9109] to OAuth sessions — cf#433/#616, developer-platform#87 — and the destroy lane is delete-by-id, all per ADR 0029's burn-box addenda) |
| B6 ✅ | Lifecycle: tunnel-era module swept (connector retirement now rides the Dokploy API), managed DNS set grows (`*.<root>` grey A + mail-gated SPF/DMARC TXT trio, `_acme-challenge` stays lego's), inspect-state reports the posture (`cloudflare_direct`), uninstall/Access teardown paths updated, CLOUDFLARE_TUNNEL_TOKEN retired from the env contract (INFO note, plan-neutral) | uninstall → reinstall proof — **code landed 2026-12-14** (networking/planner.py `managed_dns_specs` + ADR 0029 B6 addendum; PROVEN at B7 run #8 (managed set adopted + TXT trio ledgered on the burn box) — existing boxes fold via `modify --force-phase networking`) |
| B7 ✅ | ADR-0025 two-path validation: fresh-box `proof` (direct from zero, device bootstrap) + reference-box `modify` migration | migration leg PROVEN 2026-12-14 (force-phase networking fold + plain noop + zone/ledger receipts, ADR 0029 addendum); fresh-box leg PROVEN 2026-12-14 (proof run #8 EXIT 0: mint via consentless session reuse → full converge → verify-services pass → STRICT second pass `mode: noop` → inspect-state `cloudflare_direct`/`credential_lane: state-docs`). The road there was the receipts: run #1 measured the OAuth grant ceiling (forced the B5 user-lane pivot), runs #2–#4 measured the interrupted-first-pass port-preflight rejection (fixed: a plan that runs the bootstrap phase owns its ports), run #7 minted for real and exposed the trusted-verb lies (fixed: the measured destroy lane), runs #5–#6 measured the consent-window availability trap (fixed: capability-probed login). Production flip PROVEN same night: `CF_ACME_STAGING=false` modify → Let's Encrypt PRODUCTION issuer (YR2) live on both the named hosts and the `*.<root>` wildcard; the coder-phase restart race cleared with the documented single retry; the closing strict proof on the production env exited 0 with the credential lane `reused` on both passes |
| B8 ✅ | cage receipts + external sweep + ADR checklist closure + gallery/docs refresh | **CLOSED 2026-12-14**: external sweep open-only 22/80/443; ufw numbered + DOCKER-USER + both jails captured live (bans firing); `dokploy server security` recorded as a MEASURED GAP (remote-server procedure — local box has no server row; ADR 0029 addendum); gallery refreshed (cli-dokploy fixture + studio height fix); auth-probe container GC landed the same evening |

## Open questions carried into B1

- LE cert story for the FIRST cutover pass: staging CA first (recommended,
  one extra restart) vs straight to production.
- ACME on the wildcard coder surface (`*.coder.*` needs DNS-01 — the
  documented lego env lane via `settings write-traefik-env`; v1 may keep
  the coder wildcard on a single wildcard-less SAN set or accept the
  per-workspace cert limit — decide at B1).
- Whether the wizard-minted token ALSO gets Zero Trust read for the
  transition teardown (Access deletion via the OLD hand-made token happens
  once at cutover; the minted token needs DNS+Zone only thereafter).

## B5 CLOSED (2026-12-14): device bootstrap proven on the burn box; receipts in ADR 0029's addenda

`networking/cf_bootstrap.py`: `CfCli` (injected RunFn, telemetry-off + token-stripped
device env, lenient result_info/JSON parsing), the verify-guard orchestration
(reuse / rotate-on-stale / device-flow mint / actionable no-credential failure),
state docs (`cloudflare/token` 0600 + `config.json` 0600), the exact
`account:{id}:api-token:{stack}-wizard` ledger row, the state-over-env
consumption overlay (raw-input.json captured pre-overlay so the classifier
stays noop-clean), and the uninstall destroy-by-id lane (row priority 62,
after its own DNS rows; already-gone converges). Wired into
`_run_lifecycle_flow` (summary field `cloudflare_bootstrap`),
`_build_uninstall_backend`, and the modify classifier ignore sets.
`CLOUDFLARE_BOOTSTRAP=1` opts in; env-token boxes change nothing.
Full suite 1537 passed / 1 skipped, ruff and mypy clean; doctrine in the ADR
2026-12-14 B5 addendum. (The B5-era "verify/revoke verbs trusted from the API
docs" note is now retired — the burn box measured them wrong; see the
destroy-lane correction below.)

**Pivot (same day, measured at the B7 burn, ADR 0029 B7-burn addendum):** the
mint is USER-lane (`cf user tokens permission-groups list` + `cf user tokens
create`), because the ACCOUNT-token endpoints 403 [9109] to an OAuth device
session even after `user-api-tokens.write` consent (cf#433/#616,
developer-platform#87 — account-token delegation is a separate open question).
The device login now requests its working set explicitly (`--scopes` replaces
the 478-scope defaults), the policy carries THREE groups (Zone Read + DNS Read +
DNS Write — the runtime adoption lane reads records, so two grants would mint
green and die at the first networking modify), and the consent screen's
"Sensitive scopes → API Tokens Write" toggle must stay ON. The verify/revoke
lanes already spoke user; state docs and the ledger row shape are unchanged.
**Consent ask policy (midnight addendum):** the device login fires only after
`session_can_mint` finds the box session lacking (catalog call 403s or the
zone lookup is blind to the root zone) — a capable operator login, done at
their leisure, is reused with no second consent screen and the outcome note
says so.
**Destroy-lane correction (proof run #7, same night, ADR 0029 addendum):** the
CLI has no `revoke` verb and the legacy REST self-revoke route is dead
(7003/7000; bare `DELETE /user/tokens` answers 7001; a zone-scoped wizard
token 403s deleting even itself). Destroy is `cf user tokens delete <id>
--force` with an authority that carries user-token write (the login session,
or a user-lane token; an account-lane env token 403s and the lane retries on
the session). Rotate DESTROYS BEFORE MINT so a refused delete cannot orphan
the superseded token (run #7 leaked one this way); `user tokens verify`
answers UNWRAPPED (`{"id","status"}` — the docs-era envelope parse read a
live token as stale and drove the whole phantom rotation), user-token secrets
are `cfut_`-prefixed, and the already-gone markers are the not-found family
only (1003/404 — a 1000 means the AUTHORITY died, not the token).

## B4 CLOSED (2026-12-14): reference-box cutover converged, receipts in ADR 0029's rollout-closure addendum

One recut commit: `edge_https.py` rewritten as the direct-edge static
patcher (entrypoint redirect, forwardedHeaders trust REMOVED, ACME email
+ staging knob, accessLog into the shared dynamic dir, TLS 1.2 floor,
legacy `dokploy-wizard-edge-https.yml` drop-in removed on sight);
`planner.py` rewritten to the single grey-A lane + retirement ladder
(connector compose app first, tunnel delete with the 1022 retry,
teardown-only Access sweep); the tunnel/certpack/Access-create backend
verbs are gone (`cloudflare.py` keeps DNS, the retirement deletes, and
the validators); `cloudflared.py` gains `retire_service`; the coder
compose wildcard router rides the `{name}` HostRegexp +
`certresolver: letsencrypt` label; the cage's traefik jail logpath
retargets to the wizard access log; and `cloudflare_access` is always
applicable with the classifier rules folded per the ADR addendum.

Test recut: doctrine pins in `test_edge_https.py`,
`test_networking_planner.py`, `test_cloudflare_scopes.py`; integration
and e2e fakes seed the DIRECT steady state (grey A records, no tunnel
row, `VPS_HOST` injected suite-wide); full suite 1486 passed / 1
skipped, ruff + mypy clean.

Rollout plan (staging first): add `CF_ACME_STAGING=true` to the operator
env and run a plain `modify` — the supported-key rule folds `networking`
(static-edge rewrite incl. caServer + the staging trust bundle), `coder`
(compose re-render gaining or shedding the CA mount), and
`cloudflare_access` (retirement sweep) into the ONE plan, so a single pass
carries the whole cutover. `--force-phase` folds exactly one phase by design
(single-valued, CLI and remote helper alike); for a box that converged
without retiring, the fallback is one forced pass per phase.

The staging trust lane is box-measured doctrine: a grey edge on the staging
CA serves a chain that exists in NO stock trust store, and the coder server
fetches its own OIDC discovery across that edge — it crash-looped on x509.
The pinned v2.40.1 binary carries no `CODER_TLS_*` custom-CA knob
(strings-measured; the sorted match list would place `CODER_TLS_CA_FILE`
before `CODER_TLS_CERT_FILE` and it is absent), but it is static Go and
crypto/x509 honors `SSL_CERT_FILE` (control reproduced the crash on system
roots alone; the test bundle cleared it and the server served for 25s). So
networking writes `/etc/dokploy/traefik/dynamic/acme-staging-ca.pem` — the
system roots *plus* the (STAGING) Ersatz Emmer YR2 anchor, captured from the
box's serving chain; superset by necessity, since SSL_CERT_FILE replaces the
pool it points at — and the coder compose bind-mounts it read-only with the
env pin. Production posture sheds both files and the mount.

Receipts owed: cloudflared stack gone, tunnel
deleted at Cloudflare, every wizard record a grey A, issuer reads the
staging LE directory, coder holds its OIDC config instead of crash-looping;
then re-run with staging off → production issuer, the caServer line gone, the
bundle and the coder mount gone; `fail2ban-client status traefik` shows lines
flowing (jail no longer dark).

## B3 CLOSED (2026-12-13): cage live on the reference box

Rollout completed through passes 4-7 (three fixed bugs: swarm cannot boot
live-restore true; edge allows moved before daemon surgery; numeric mode
compare + literal Go template). Final receipts: modify reports
`host_cage: applied` then `noop` on the next pass; off-box sweep shows
panel 200 / raw :3000 000 / grey 200; the DOCKER-USER ban path proven
live with a temp drop of the laptop IP; the sshd jail banned 8 real
brute-force IPs unasked; `ufw status numbered` matches the ladder order
exactly. The traefik jail stays dark until B4 fills its logpath.
Recovery receipts and the compose-container non-autostart defect
candidate are in the ADR addendum.

## B3 code landed (2026-12-13); rollout pending

`src/dokploy_wizard/host_cage.py` (renders + Protocol + assess) and the
host_prereqs fold (`host_cage` check, `apply_cage` remediation last in the
pass, `HOST_CAGE_DISABLE` brake, `HOST_PREREQ_HOST_CAGE_READY` seam).
Rendered artifacts: jail.d/defaults-debian.local (banaction
`ufw[kill-mode=ss]`, backend systemd, ignoreip 127.0.0.0/8 ::1
100.64.0.0/10, dbpurgeage 8d), jail.d/dokploy-wizard.local (sshd with the
journalmatch fix; traefik jail on
`iptables-multiport[name=traefik, port=80,443, chain=DOCKER-USER]`, dark
until B4's accessLog), filter.d/dokploy-wizard-traefik.conf (v3 JSON
`ClientHost`/`DownstreamStatus` 401|403), logrotate with SIGUSR1 reopen,
/usr/local/sbin/dokploy-wizard-cage.sh + dokploy-wizard-cage.service
(ctorigdstport 3000 ! -i lo DROP, idempotent -C guard), the
20auto-upgrades + 52unattended-upgrades-local pair, and daemon.json merge
(live-restore true, userland-proxy false, operator keys preserved — restart
docker ONLY when content changed).

Rollout pass 1 (2026-12-13): ufw enabled + tailscale0 + ssh-limit
succeeded; daemon restart FAILED (swarm/live-restore, ADR addendum) leaving
the edge default-deny; manual recovery = posture to false + reset-failed +
start (15/15 containers rode it), allows 80/443 applied by hand, connector
re-started (530s cleared). Pass 2 runs with the corrected renderer below.

Rollout checklist (next remote modify, reference box): Contabo console
verified → pass runs apply_cage → off-box sweep (`:3000` timeouts, `:443`
serves the panel via Traefik) → live ban proof (temp
`iptables -I DOCKER-USER -s <probe> -j DROP`, off-box curl :443 dies,
remove) → `fail2ban-client status` both jails → `ufw status numbered`
receipt. If anything locks: console in, `HOST_CAGE_DISABLE=true`, ship the
next pass with the fix.

## B2 executed (2026-12-13): the cf lane is an npm lane

Measured at implementation: `cf` is distributed ONLY as the npm package
(the GitHub release publishes zero assets), engines
`^22.23.0 || ^24.22.0 || ^26.12.0` — noble's apt nodejs (18.19) is below the
floor. host_prereqs now ships a `cf_cli` check + `install_cf_cli`: NodeSource
`node_22.x` repo when the host's node is too old (ASCII-armored key at
`/etc/apt/keyrings/nodesource.asc`, fingerprint
0FA5ECC8C0CA58863C0AC5867E955B26, consumed by apt `signed-by` without gpg —
same as the Docker lane), then `npm install -g cf@1.1.0`. Cage packages
(`HOST_CAGE_APT_PACKAGES`): fail2ban, unattended-upgrades, forced via
`HOST_PREREQ_FAIL2BAN_INSTALLED` / `HOST_PREREQ_UNATTENDED_UPGRADES_INSTALLED`
in tests. Verb shapes re-verified at 1.1.0: stable vs the beta.28 audit;
`auth login --force` beats the logged-in no-op trap; `dns records
bulk-apply` exists (batch-upsert candidate for B4). Tests got an autouse
conftest guard (HOST_PREREQ_* default true under setdefault — a test's own
false pin still wins) so install-flow tests never touch the dev box's apt
again.

## B1 executed (2026-12-13)

ADR 0029 flipped to Accepted + executing (operator go; panel clause amended —
the Dokploy panel stays PUBLIC at `dokploy.<root-domain>`, the cage drops
only the RAW `:3000` from off-box; Traefik's loopback path to :3000 rides no
FORWARD chain). Comment scrub done with a fresh measurement: from the host,
`curl http://10.0.1.20:8333/` (SeaweedFS task on `dokploy-network`) → no
connection, while `http://172.21.0.2:8333/` (same task's compose bridge IP)
→ 403 app refusal, and `ufw status` → `inactive`. The loopback edge is the
host-side door because the HOST NETNS HAS NO ROUTE INTO THE SWARM OVERLAY —
never UFW. coder.py (x2), gitea.py (x2), filex.py (x2) rewritten; historical
plans and ADR 0002 keep the old phrasing as the record of what we believed.

## Rehearsal receipts (2026-12-13, one record on the reference box)

Executing a slice of B4 early as the headscale proof required it:
`headscale.<root>` was deleted as a proxied CNAME → stack
`<uuid>.cfargotunnel.com` (row id captured before deletion) and recreated
as a grey A → box IPv4, via `cf dns records delete --force` +
`--body '{"type":"A","name":"headscale","content":"<ip>","proxied":false}'`.
Consequences measured, in order: Let's Encrypt's authorization-failure 429
backoff (all wizard hostnames had been failing HTTP-01 THROUGH the proxy —
every "self-signed edge" receipt pre-this-night was the TRAEFIK DEFAULT
CERT; no LE cert had ever issued) expired within minutes, `docker restart
dokploy-traefik` reset Traefik's own backoff, and the box minted its first
real certificate (issuer Let's Encrypt) inside the poll loop. The headscale
tailscale node then completed the Noise handshake on the direct edge —
first node-login attempt in the feature's history to reach headscale's
router at all. Scanners (`/.git/config`, `/graphql`, jira/maven probes) hit
the grey hostname within seconds — the B3 cage is not theoretical. The
record stays grey (headscale's control plane REQUIRES it); every other
wizard hostname keeps its tunnel CNAME until B4 flips them in the planner
lane, at which point this rehearsal record converges to the same shape the
planner ships.
