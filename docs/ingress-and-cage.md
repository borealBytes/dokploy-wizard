# Direct ingress and the host cage (the ADR 0029 story)

Operator's version of ADR 0029: what the edge is now, why it is that way, and
what the rollout measured. The plan of record with every receipt — rollout
fixes 1–10, the staging-flip proof, and the B4/B5/B6 ladder rows — is
[`plans/direct-ingress-host-cage-cf-autoconfig.md`](plans/direct-ingress-host-cage-cf-autoconfig.md)
plus ADR 0029's dated addenda; this file is the prose, not the evidence.
ADR 0002's tunnel-only doctrine is superseded here, and ADR 0020's headscale
direct-DNS lane was the proving ground.

## At a glance

A request to any wizard hostname resolves straight to the box and must clear
the host firewall before it reaches anything, and the firewall's job is to
make "the whole box is public" false. This is the whole edge in one picture:

```mermaid
flowchart TD
    Client["🌍 a client (or a scanner)"]
    DNS["☁️ Cloudflare — DNS-only<br/>grey A → box IPv4<br/>(no proxy, no Access)"]
    subgraph Host["the box — the perimeter is the host"]
      UFW["UFW INPUT: default-deny<br/>allow :22 :80 :443 + tailnet"]
      DU["DOCKER-USER chain<br/>raw :3000 drop (off-box)<br/>fail2ban jump"]
      F2B["fail2ban<br/>sshd + traefik jails"]
      TRAEFIK["🚦 Traefik (host-published)<br/>web → websecure 301<br/>ACME HTTP-01 + DNS-01 wildcard<br/>HSTS / nosniff / TLS 1.2 floor"]
    end
    Apps["📦 packs: Dokploy panel, Casdoor, Coder,<br/>Gitea, FileX, Moodle, DocuSeal, Matrix…"]
    Client --> DNS -->|:443| UFW
    UFW -->|published ports bypass INPUT| DU
    DU --> TRAEFIK --> Apps
    F2B -.bans land in.-> UFW
    F2B -.jumps into.-> DU
```

The port map, which is the single most useful thing to memorise about this
box:

| Port | Reachable from | What answers | Why |
|---|---|---|---|
| **:22** | anywhere (rate-`LIMIT`ed + fail2ban sshd jail) | OpenSSH → root, **key-only** after first login (ADR 0030) | the operator lane; password auth is turned off only once a key login is proven |
| **:80** | anywhere | Traefik — 301 to HTTPS, except the ACME HTTP-01 challenge router at MaxInt priority | mints the box's own certs and upgrades plain `http://` |
| **:443** | anywhere | Traefik `websecure` — TLS 1.2 floor, HSTS 2y, all apps | the whole public surface lives here; TLS is the box's, not Cloudflare's |
| **:3000** | **the tailnet and the box only** (raw `DROP` in DOCKER-USER for off-box) | the Dokploy panel's upstream port | Dokploy publishes it host-mode with no loopback option, so the cage closes it; the panel still answers through Traefik on :443 |
| **:8124** | **the tailnet and loopback only** (UFW never learns it) | the GoAccess edge report | observability that phones home to nobody — see [security-monitoring.md](security-monitoring.md) |

Anything not in that table is not listening on a public interface. The rest of
this file is the detail behind each arrow.

## The shape

Public ingress lands directly on the box. Every wizard hostname is an
unproxied (grey-cloud) A record on the box's IPv4 — `VPS_HOST` must be that
address — and TLS terminates in Dokploy's Traefik on Let's Encrypt
certificates. Cloudflare is a DNS provider, nothing more: the zone's
HTTPS-only enforcement, the orange proxy, and the Access walls of the tunnel
era all became box-side or went away. Identity is Casdoor's job, not Access's.

The networking phase patches Dokploy's Traefik static config to the
Traefik-native direct shape:

- a `web → websecure` entrypoint redirect (the ACME HTTP-01 challenge router
  sits at priority MaxInt on `web` and is auto-excluded, so plain :80 still
  answers Let's Encrypt while every other request 301s upward);
- the ACME contact email set from `DOKPLOY_ADMIN_EMAIL` (the shipped Dokploy
  placeholder is `test@localhost.com`);
- a TLS 1.2 floor through a top-level `wizard-tls` options block (no Dokploy
  UI for this — static file only);
- a JSON access log with **no status-code filter** (ADR 0033): the full
  traffic stream, mode 0600 — client IPs are personal data and the only
  reader is root; the Traefik jail narrows in its failregex what it
  *punishes*, and logrotate bounds the size (hourly, `maxsize 64M`,
  `rotate 6`, compress), so unbounded traffic never means unbounded disk;
- a headers **middleware attached at the websecure entrypoint**
  (`wizard-headers@file`, file-provider payload `wizard-headers.yml`): HSTS
  for two years with `includeSubDomains` + `preload`, `nosniff`, and a
  referrer-policy. `frameOptions` is deliberately **unset** — ONLYOFFICE's
  editor iframes across subdomains; a documented non-choice (ADR 0033);
  (probed: the static top-level `headers` system-default section injects
  nothing on Traefik 3.8 proxied responses — see the ADR's header-lane
  addendum; HSTS rides only TLS-served responses, which websecure is);
- `api.insecure: false` — Dokploy ships it true, harmless today only by
  the absence of a publish; this makes it harmless by config (ADR 0033);
- forwarded-header trust **removed** wherever an older pass wrote it: on grey
  cloud Traefik must see the real client address, or fail2ban points its bans
  at the Docker gateway and any client can spoof its own forwarded headers.

Any plain `http://` request to a wizard hostname therefore gets a permanent
redirect to the `https://` URL before any app is reached — which also protects
origin apps whose login flow pins its CSRF origin to the `https://` URL
(Dokploy rejects an `http://` sign-in as "Invalid origin").

Why the cage at all: the tunnel era promised "no published ports" and never
enforced it — probed from outside, the reference box measured UFW inactive,
:80/:443/:3000 public, DOCKER-USER empty. Dokploy publishes Traefik and the
panel as host-mode swarm publishes with no loopback option, and Docker's own
docs are explicit that published-port packets bypass UFW's INPUT chains. With
grey cloud the whole box is exposed, so the host carries the perimeter.

## Workspace-app hosts: the wildcard lane (fixes 9 and 10)

The ideal Coder-native shape is `*.coder.<root-domain>`; the shipped default
is the no-fee wildcard `*.<root-domain>` (moved with `CODER_WILDCARD_SUBDOMAIN`).
How the ADR 0029 recut actually settles TLS for those hosts, measured twice on
the reference box:

- **Fix 10 — the rule.** The Coder router's wildcard rule is
  `Host(*.<root>)`. The B4-era `HostRegexp` `{name:...}` capture is Traefik
  **v2** syntax: on v3.8 the braces are a literal RE2 fragment, so the router
  compiles, reports "enabled" in the API, and never matched — every
  workspace-app hostname fell through to Traefik's no-router 404. Coder's app
  hostnames are one DNS label (the `app--ws--owner` triplet joined by `--`,
  never dots), so the single-star form covers them exactly, and Traefik's
  computed rule priority keeps every concrete `Host()` router — `dokploy.`,
  `gitea.`, `moodle.` — ahead of it. An unknown shape under a used label
  answers Coder's own structural 404, not a missing route.
- **Fix 9 — the certificate.** HTTP-01 can only issue for `Host()` rules: a
  regexp router contributes no domain to ACME, and after the tunnel edge went,
  the app lane silently served the self-signed TRAEFIK DEFAULT CERT. So the
  wildcard SAN is **declared** — the Coder compose labels carry
  `tls.domains[0].main: "*.<root-domain>"` on the wildcard router, riding a
  second ACME resolver, `letsencrypt-dns` (`dnsChallenge`, provider
  `cloudflare`, `delayBeforeCheck: 10`). One wildcard certificate covers every
  app host and dodges Let's Encrypt's 50-certificates-per-week-per-domain
  burn that per-app-host issuance implies.
- The DNS-01 lane does put a Cloudflare token on the box: lego's cloudflare
  provider reads `CF_DNS_API_TOKEN` from the Traefik container's environment,
  and the networking phase converges exactly that variable through Dokploy's
  settings-env lane (a token rotation converges on the next pass). Concrete
  wizard hostnames still mint over HTTP-01 on the plain `letsencrypt`
  resolver; `*.coder.<root-domain>` is published as a grey A too, so the
  Coder-native shape is fully supported without Advanced Certificate Manager —
  the paid lane that existed for the proxy's coverage rules is moot.

`_acme-challenge.` TXT records stay lego's — the wizard never manages them,
and the rollout verified lego leaves no residue behind. Hermes and OpenCode
Web are path-based Coder apps (the house style), so the wildcard lane is
optional for the shipped template; it exists for whatever a person adds.

## The staging cutover ritual (`CF_ACME_STAGING`)

ADR 0029's cutover-proof knob: set `CF_ACME_STAGING=1` and run a plain
`modify`. One pass folds `networking` (the static-edge rewrite pointing both
resolvers at the staging directory), `coder` (the compose re-render gaining
the CA mount), and the `cloudflare_access` teardown sweep into one plan.

The trust mechanics are box-measured doctrine. A grey edge on the staging CA
serves a chain that exists in no stock trust store, and the Coder server
fetches its own OIDC discovery across that edge — it crash-looped on x509.
While staging is on, networking writes a trust bundle
(`acme-staging-ca.pem`: the system roots *plus* both staging intermediates,
captured from the box's serving chain — `SSL_CERT_FILE` replaces the pool it
points at, so the bundle must be a superset) into the shared dynamic dir. The
Coder compose bind-mounts it and pins `SSL_CERT_FILE` (v2.40.1's static binary
carries no `CODER_TLS_*` custom-CA knob, strings-measured, and Go's x509
honors the env); Headscale's image is distroless, so the same bundle overlays
its system trust file directly. And because Traefik renews only near expiry,
the phase **discards** `acme.json` whenever it carries certificates from the
other CA than the resolver now points at — otherwise a production flip serves
days of untrusted staging certs (measured at B4 pass 5).

Flipping staging back off and rerunning converges the production posture: the
`caServer` line removed, the bundle gone, the mounts shed, the production
issuer stated in the config. Receipts (issuer fleet, jail alive, TXT verdict)
live in ADR 0029's addenda.

## The host cage

Idempotent on every pass; `HOST_CAGE_DISABLE=true` is the debug escape hatch
that leaves firewall, fail2ban, and Docker daemon posture untouched.

- **UFW** — allow-before-enable (never lock yourself out mid-render), default
  deny incoming, :22/:80/:443 open, the tailnet range allowed; bans ride the
  UFW action so they land as persisted `ufw status` rules, operator-visible
  and reload-safe.
- **DOCKER-USER** — the raw :3000 panel drop lives here, the chain Docker
  jumps to *first*, before its own ACCEPT rules (published-port packets bypass
  UFW's INPUT chains entirely). The panel keeps answering Traefik's path;
  off-box clients see nothing on :3000. The drop ships with its ip6tables
  twin: dokploy publishes v4-only on :3000 today, and the twin closes the
  principle gap so a future dual-stack publish cannot open the cage quietly —
  the drift probe asserts both families (ADR 0033). UFW's
  `MANAGE_BUILTINS=never` keeps the jump across reloads.
- **fail2ban** — two jails: sshd (5 retries / 10 m / 1 h) and the Traefik edge
  (20 / 10 m / 1 h, reading the wizard's full-traffic access log and narrowing
  in its own failregex — ban semantics unchanged by the ADR 0033 unfilter).
  The log it tails is 0600: client IPs are personal data, and the tailer
  runs as root — measured on the reference box, where the unit carries no
  `User=` and the `fail2ban` system user does not exist on noble at all.
  Measured rails:
  Ubuntu's `jail.d/defaults-debian.conf` forces an nftables banaction blind to
  Docker's FORWARD path, so the override must land in the `.local` variant of
  the *same basename*; OpenSSH 9.8+ logs with `_SYSTEMD_UNIT=ssh.service`
  while the shipped filter matched `sshd.service`, so the journalmatch fix is
  the difference between a live jail and one that sees zero records; bans use
  `killmode` that tears the banned IP's live sessions instead of letting them
  ride ESTABLISHED.
- **unattended-upgrades** enabled for security patches, and the Docker daemon
  JSON converged.

## Edge telemetry and alerting (ADR 0033)

The cage is an instrument, not just a wall. Traefik's full JSON access log (the
unfiltered stream above) is the raw feed; downstream of it the wizard runs a
zero-resident GoAccess report on `:8124`, an edge-triggered posture-alert cron,
and a standing ban-path proof — with no new daemon, listener, or package. The
operator's README for all three (what they check, mail semantics, how to reach
the dashboard, and the `security` / `verify-jail` verbs) is
**[security-monitoring.md](security-monitoring.md)**. The two facts that belong
to *this* story:

- the log is mode **0600** and the only tailer is **root** (client IPs are
  personal data; measured — the fail2ban unit carries no `User=` and noble has
  no `fail2ban` system user), and logrotate (`hourly`, `maxsize 64M`,
  `rotate 6`, compress) bounds it so the unfiltered stream never means
  unbounded disk;
- the ban has to land in the chain that actually carries published-port
  traffic — that is the `f2b-traefik` jump in **DOCKER-USER**, which is exactly
  what `verify-jail` proves rather than assuming (the cage's one unproven edge
  before the probe existed).

## The SSH lane: key-only root (ADR 0030)

The cage narrows who can reach :22; this lane narrows what counts as an
answer there. On every real pass (plan-neutral, same gate and brakes as the
cage) the wizard converges root SSH to key-only login:

- first pass on a fresh box generates an ed25519 deploy keypair on the box
  (`<state-dir>/ssh/id_ed25519`, 0600), installs the public half as one
  managed `dokploy-wizard`-commented line in `/root/.ssh/authorized_keys`,
  and verifies key auth from the box's own loopback (`BatchMode=yes` — a
  success can only mean sshd accepted the key; fail2ban's ignoredefault
  keeps the self-test from self-banning);
- only after that proof the drop-in
  `/etc/ssh/sshd_config.d/01-dokploy-wizard.conf`
  (`PermitRootLogin prohibit-password`, `PasswordAuthentication no`) is
  written — gated by `sshd -t`, removed again on rejection — and sshd is
  gracefully reloaded under the live session;
- the remote helper fetches the private half once and saves it beside the
  env file it authenticates with: `.install.env` ⇒ `.install.ssh_ed25519`
  (0600) + `.pub`. It then re-verifies the WAN path from the operator
  machine; a failure over a password session runs
  `dokploy-wizard host-ssh --rollback` and the next pass retries the cutover.
  Later connects try the key first; `--password` stops being required exactly
  where the key file exists;
- drift is convergence, not ceremony: a deleted managed line re-anchors, a
  stale drop-in rewrites, an unmanaged file on the drop-in path is left
  alone with a note;
- `SSH_KEY_DISABLE=true` stops this lane only; `HOST_CAGE_DISABLE=true`
  stops cage and lane together; `HOST_PREREQ_HOST_SSH_READY=true` is the
  declared-posture seal (the test/overlay class of `HOST_PREREQ_HOST_CAGE_READY`
  — production boxes never set either). Uninstall leaves the lane standing
  (cage doctrine) but parks the key at `<state-parent>/host-ssh/` before
  clearing state. Lost the key with passwords disabled? VPS provider console,
  delete the drop-in, `systemctl reload ssh`.

## The credential lane: the cf-CLI device-flow bootstrap (B5)

`CLOUDFLARE_API_TOKEN` is optional. On an interactive install with
`CLOUDFLARE_BOOTSTRAP=1`, the wizard mints its own credential. It first
probes the box's existing `cf` CLI session (`session_can_mint`: the user
token catalog and the zone lookup — the two ceilings the lane lives under);
only when that session cannot mint does the device flow run
(`cf auth login --device --no-browser --force --scopes zone:read --scopes
user:read --scopes user-api-tokens.write`, RFC 8628, the CLI's own 300 s
cap — and `--scopes` REPLACES the 478-scope defaults). On the consent screen
the **"API Tokens Write"** toggle under *Sensitive scopes* must stay ON.
Then `cf user tokens create` mints a zone-scoped `{stack}-wizard` **user**
token (`cfut_`) — Zone Read + DNS Read + DNS Write (the runtime adoption
lane reads records, so a two-group token would mint green and die at the
first networking modify), permission-group ids resolved live by name from
the user catalog so a renamed upstream group aborts the mint instead of
silently under-granting.

Posture:

- the mint persists at state `cloudflare/token` (0600) with a config document
  and an ownership-ledger row (`account:{id}:api-token:{stack}-wizard`) — the
  ledger is the uninstall authority and uninstall destroys the token
  **by id** (`cf user tokens delete <id> --force`, authenticated by the cf
  CLI login session: there is no self-revocation lane — the CLI has no
  revoke verb and a zone-scoped user token cannot delete even itself;
  already-gone converges as a note, and a pass without a capable authority
  fails actionably with the id printed and the docs kept);
- the state-dir token, account id, and zone id **outrank** env values at
  consumption: once the wizard minted its own credential, dropping
  `CLOUDFLARE_API_TOKEN` into the env file does not silently swap what Traefik
  and the DNS lane run under;
- every pass verifies the stored token (the CLI answers `user tokens verify`
  UNWRAPPED — `{"id","status"}`); a stale one rotates: destroy the old by id
  FIRST, then mint the replacement (env token or login session as authority);
- non-interactive passes never prompt — they reuse the state token or fail
  with a pointer to this key;
- a hand-made token remains as-is forever for boxes that keep using one (that
  lane never calls cf at all), and `CLOUDFLARE_ZONE_ID` itself is optional —
  the wizard resolves it from the root domain. The converged box needs Zone
  Read, DNS Read, and DNS Write on its own zone and nothing else; the token is
  read fresh, and the wizard never touches zone settings.

## The managed DNS set (B6), and what the tunnel left behind

What the zone converges, planned from pure inputs and reconciled self-healing
(the zone, not the ledger, is the authority):

- a grey A record per public wizard hostname;
- the `*.<root-domain>` wildcard for the workspace-app lane — adopting a
  pre-existing unmanaged wildcard instead of fighting it;
- when the mail relay is planned (moodle/docuseal, or a configured
  `CASDOOR_SMTP_HOST`): SPF TXT on the apex and on the mail hostname
  (`v=spf1 ip4:<box> -all`) and a DMARC TXT on `_dmarc.<root-domain>`
  (`v=DMARC1; p=none;`) — the stack's first non-A records, published after a
  real bounce taught the hygiene (see
  [identity-and-door.md](identity-and-door.md), the mail relay section);
- `_acme-challenge.` TXT records deliberately *not* managed — lego's lane,
  proven residue-free.

Retirement lanes: a tunnel row in the ledger means the box is mid-cutover —
the pass retires the connector through the Dokploy API, deletes the tunnel at
Cloudflare, and the ledger rebuild drops the row. `CLOUDFLARE_TUNNEL_TOKEN`
and `CLOUDFLARE_TUNNEL_NAME` are retired keys: carrying them can never fail a
plan, every pass ignores them, and `inspect-state` says one INFO line about
each. The `cloudflare_access` lifecycle phase survives as a teardown-only
sweep, always applicable: it deletes wizard-owned Access apps, policies, and
the OTP provider still named in the ledger, sweeps an unowned app sitting on a
wizard-published hostname, and reports `skipped` without a single API call
once the zone is clean. `CLOUDFLARE_ACCESS_OTP_EMAILS` is a legacy field —
setting it provisions nothing; clearing it on an Access-era box is what
triggers the sweep. A stale-record pruner removes A records for de-exposed
hostnames (the public SeaweedFS route rebinding to
`<stack>-s3.internal` used it on the reference box).

`inspect-state` carries the whole posture in a `cloudflare_direct` section:
the managed DNS set rendered from the desired state, the credential lane
(env token vs state-dir bootstrap mint), the zone id, and the retired-key
notes.

## Where the receipts live

- ADR 0029 — [decisions/0029-direct-ingress-host-cage-cf-autoconfig.md](decisions/0029-direct-ingress-host-cage-cf-autoconfig.md):
  measured fixes 1–10 with box receipts, the staging-flip proof, the
  production-issuer note, and the B1–B6 ladder rows (B4 the ingress recut;
  B5 the device-flow token; B6 the tunnel-era sweep and the grown DNS set).
- ADR 0033 — [decisions/0033-edge-telemetry-and-alerting.md](decisions/0033-edge-telemetry-and-alerting.md):
  the unfilter decision with its unchanged ban semantics, the root-tailer
  measurement behind the 0600 log, and the `verify-jail` ban-path receipts.
- The plan of record — [plans/direct-ingress-host-cage-cf-autoconfig.md](plans/direct-ingress-host-cage-cf-autoconfig.md):
  the exposure measurements that made it urgent, the cf/Dokploy/Traefik facts,
  and the rollout checklist.
- Supersession history — ADR 0002 (tunnel-only) and ADR 0023 (SSH hardening
  deferred to the firewall layer) close here; ADR 0020's correction 12 took
  the Access gates down before Access itself was retired.

```mermaid
flowchart LR
    Internet([🌍 Internet]) -->|grey-cloud DNS to box IPv4| Cage[🧱 Host cage<br/>UFW + DOCKER-USER + fail2ban]
    Cage --> Traefik[🚦 Dokploy / Traefik ingress<br/>LE certs: HTTP-01 + DNS-01 wildcard]
    Nodes([⚡ tailnet node login]) -->|same grey A records| Traefik
```
