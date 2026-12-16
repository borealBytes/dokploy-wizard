# 0033 — Edge telemetry: full log, capped rotation, HSTS, v6 twin, zero-idle report, mail alerts, live jail proof

- **Status:** Accepted (2026-12-15)
- **Date:** 2026-12-15
- **Amends:** 0029 (the edge patcher's 401/403 access-log filter and the cage's rule family; ban semantics unchanged)
- **Relates to:** 0030 (same review), 0032 (adoption receipts mail here), 0003 (the internal-only relay this lane's mail rides), 0027 (CLI/tool-first: busybox and goaccess from the archive, not hand-rolled daemons)

## Context

The 2026-12-15 review walked the edge as attacker and as operator, and
collected eight findings. The access log carried a 401/403-only status
filter, so "what happened here?" only had an answer after the jail had
already acted — B4's rollout paid for that twice (fix 10's 404 verdict was
invisible until the filter was temporarily widened, ADR 0029's addendum).
Traefik shipped `api.insecure: true`. No HSTS or system default headers
existed. The DOCKER-USER `:3000` drop had no ip6tables twin. The box could
go red silently — no disk, pending-updates, or certificate alarm — and the
operator's standing "Cloudflare view, without the stack" request had no
answer. The cage's ban path had only ever been proven ad hoc with a
hand-placed rule (B8's receipt).

Two assumptions died to measurement tonight. (1) The fail2ban unit runs as
**root**: no `User=` anywhere in the shipped unit, and no `fail2ban` system
user exists on this noble install at all — so the access log's 0644 mode,
justified "for the fail2ban group", guarded a group that does not exist
while client IPs are personal data. (2) The "pro status truncation"
livepatch scare was the **probe's defect**, not the box's: livepatch is
confirmed enabled on the reference box, and no box-side follow-up exists.

## Decision

1. **The log is full.** The `statusCodes` accessLog filter is removed — the
   edge writes the whole JSON traffic stream and the jail narrows what it
   *punishes* in its failregex. Ban semantics unchanged: same
   20 / 10 m / 1 h. Size is bounded by logrotate (hourly, `maxsize 64M`,
   `rotate 6`, compress), not by dropping events: unbounded traffic was
   the point, unbounded disk is not. The log lands 0600; the correction
   comment is rewritten in place citing the box (root tailer, no
   `User=`, no noble fail2ban user).
2. **System-default headers.** A top-level `headers:` block covers every
   router: HSTS for 2 years with `includeSubDomains` + `preload`,
   `X-Content-Type-Options: nosniff`, and a referrer policy.
   `frameOptions` is DELIBERATELY unset — ONLYOFFICE's editor iframes
   across subdomains; a documented non-choice, not an omission.
3. **`api.insecure` forced false.** Dokploy ships true; that is harmless
   today only because no publish exists. This makes it harmless by config.
4. **The v6 twin lands now.** The `:3000` DOCKER-USER drop renders with
   its ip6tables twin even though dokploy publishes v4-only today — the
   twin closes the principle gap so a future dual-stack publish cannot
   silently open the cage, and the drift probe asserts both families.
5. **Report lane (zero-idle): the Cloudflare view without the stack.**
   A goaccess oneshot (systemd timer: `OnBootSec=2min`,
   `OnUnitInactiveSec=1h`; noble candidate 1:1.8.1, JSON input supported)
   renders static HTML to `/var/lib/dokploy-wizard/report/`, and
   `busybox httpd` (busybox-static is already in the cloud image) serves
   it on `:8124`. The listener binds public, but ufw never learns 8124 —
   the report answers `http://<tailscale-ip>:8124/` on the tailnet and
   loopback on the box. Zero resident cost between runs; the resident
   piece is ~1 MB of httpd.
6. **Alert lane (edge-triggered).**
   `/usr/local/bin/dokploy-wizard-alert` on cron `*/15`: disk ≥ 90%,
   pending SECURITY updates, ufw/fail2ban/docker active, and certs under
   30 days to expiry read straight from `acme.json` ground truth —
   wildcards included, no DNS round-trip, cannot go stale between wizard
   passes. One `[ALERT]` mail on red, one `[ALL CLEAR]` on green, nothing
   between. `WIZARD_ALERT_EMAIL` opts in; `WIZARD_ALERT_FROM` defaults to
   the relay's own `CASDOOR_SMTP_FROM_ADDRESS` so the relay never rejects
   us; `WIZARD_ALERT_HEARTBEAT=true` adds a daily one-line posture dump so
   silence cannot mean "the alarm died". Mail rides the shared-core relay
   container via `docker exec <postfix> sendmail` — the relay is
   internal-only (no host port) and the host has no MTA, so this adds
   neither a new listener nor a new package. Delivery is flock-guarded;
   failures log to syslog and state `mail.err`, never raising a pass.
7. **`verify-jail` is the standing ban-path proof.** It binds
   198.51.100.10 (TEST-NET-2, RFC 5737 — never a real client) to the
   default-route interface, fires 21 POSTs at the LiteLLM `/v1` lane
   (401 by design) so the request arrives as a stranger — loopback and
   the tailnet are ignoreip'd and could never prove a ban — and asserts
   both the ban in the jail AND the `f2b-traefik` jump appearing in
   DOCKER-USER: first-ban chain creation was the unproven edge of the
   cage. It always unbans and removes the address, and prints receipts.

## Consequences

- Unfiltered traffic means the rotation cap is the disk story (64M
  maxsize, 6 rotations, compressed) — the honest price of "answer what
  happened here" about any request, not just bans.
- HSTS `preload` is sticky: leaving the preload list is a browser-list
  removal process. With the cage and the door, the 2-year default is the
  right posture today, and the choice is stated so it can be revisited.
- `:8124` is a listener whose confinement is *absence* from ufw's allow
  set — strong but implicit; a future `ufw allow 8124` would publish the
  report to the world, so the confinement is recorded here and in the
  render comment.
- Headers + `api.insecure` edit Traefik's static config: one planned edge
  bounce on the landing pass, same lane as the ADR 0029 patches.
- If the relay is down, delivery fails to syslog + `mail.err` and a dead
  alarm reports as a missing heartbeat — mail is the only sink, stated.
- The jail proof runs the real first-ban chain — its DOCKER-USER jump is
  created live under the command and always cleaned up.
- The livepatch finding closed as probe truncation with the box confirmed
  enabled, so a future reader does not re-file it.

## Implementation

- (landed: fd15829)
- Lanes: the static-edge patcher grows the headers block +
  `api.insecure: false` + unfiltered accessLog (the filter removed, the
  0600 mode comment rewritten); a logrotate render; the cage renderer gains
  the ip6tables twin + both-family drift probe; report timer + oneshot +
  httpd unit; the alert script + cron line; new CLI verbs `security`
  (read-only posture dump) and `verify-jail`; state gains `mail.err`.

## Addendum — first-convergence corrections (2026-12-15, reference box)

Three claims died on the first live pass; the ADR stands, the recipes moved:

- **GoAccess JSON is not one flag.** `--log-format=JSON` (auto mode) only
  understands standard key names — Traefik's `ClientHost` made it fail
  "IPv4/6 is required" while the date parsed. The lane ships a positional
  template (`render_goaccess_conf`) mirroring Traefik's full, stable key
  order with `%^` skips; the RFC3339 timestamp splits as `%dT%tZ` because
  `%x` refuses that shape and `%d%^%t` reads its directives as NULL
  (goaccess 1.8.1, measured). The conf rides the cage payload, so a
  Traefik schema change lands as ordinary cage drift.
- **busybox httpd has no `-g`.** The applet takes `-u USER[:GRP]`; passing
  `-g nogroup` printed the usage block and exit-1 crash-looped the unit.
  Fixed to `-u nobody:nogroup`; verified 200 on loopback :8124.
- **`enable --now` never re-runs a oneshot that is already active.** The
  cage unit's rewritten v6 script sat unapplied because the unit stayed
  `active (exited)` from install day; the apply lane now restarts the cage
  unit every convergence (the rules are idempotent — re-assertion is the
  point). Box evidence: `ExecMainStartTimestamp` still showed install day
  while the payload file on disk already carried the v6 twin.
- The live ban proof itself carried a one-line defect (`subprocess.run`
  star-expanded argv; the second positional is `bufsize`) — fixed and the
  unit fake now receives argv the same way production does.

## Addendum — the header lane moves (2026-12-15, Traefik 3.8 probe)

Decision 2 said "system-default headers, one static block, every router
inherits." A throwaway Traefik v3.8 probe on the reference box (same
container image family as the edge, file provider, live HTML origin)
measured that the static top-level `headers` section injects **nothing**
into proxied responses — nosniff/STS/referrer all absent on a TLS-served
200, present nowhere a backend response was involved. The section parses
(Traefik 3.8 would hard-fail an unknown static key), so it is accepted and
inert: system defaults turned out to be a v2-era behavior this major does
not ship on the routed path.

The lane therefore ships as `wizard-headers.yml` (file-provider dynamic,
wizard-owned payload beside the access log) attached via
`entryPoints.websecure.http.middlewares: [wizard-headers@file]` — probed
live: referrer-policy and nosniff land on plain requests to the entry, and
STS appears exactly on TLS-arrived responses, which the websecure entry is
by definition. Frame options remain deliberately untouched (ONLYOFFICE). First-landing
correction: the apply lane initially wrote the payload beside
``traefik.yml`` (root of the config dir) instead of into the file
provider's watched ``dynamic/`` subdirectory — the attach then shipped
live while the middleware sat undefined (Traefik logs
``middleware \"wizard-headers@file\" does not exist`` per router and the
edge serves WITHOUT the posture, loudly only in the container log).
Fixed to compose ``TRAEFIK_DYNAMIC_SUBDIR``, with the apply test
asserting the watched path.
The recut now *deletes* its own dead static block (signature-matched; a
foreign `headers:` section rides through). Costs: one more wizard-owned
file in Dokploy's dynamic directory; the web→websecure 301 carries no STS
(preload list covers the apex; measured acceptable).

## Addendum — the proof fires in Python (2026-12-15, first live run)

The live ban proof earned its keep before it ever passed: the first run
bound the TEST-NET source correctly and "fired" 21 requests that never
existed. Ubuntu's curl 8.5 build rejects both `--local-ip` and
`--local-address` (usage exit, stderr swallowed by the silent flag trio
`-s -o /dev/null`), so the loop was 21 immediate no-ops and the jail —
innocently — "failed to ban". The fire lane is now `http.client` with
`source_address`: the stdlib honors the bind, verifies the edge's real
certificate in passing, and the receipt line carries the response-status
histogram (`statuses {401: 21} -> 21 ban-eligible`); a proof whose traffic
earned no 401/403 fails immediately with that exact sentence instead of
burning the poll budget. The filter side was independently verified during
diagnosis: `fail2ban-regex` matched 43 historical lines, so the JSON
failregex was never the suspect.

## Addendum — the proof learns its subject (2026-12-15, MASQUERADE discovery)

The http.client fix made real 401s reach the log — and the proof *still*
failed to see a ban. The box revealed why: nat POSTROUTING carries a
blanket ``-o br-* -m addrtype --src-type LOCAL -j MASQUERADE`` for every
bridge, so **any** locally-originated connection to the published edge is
rewritten to that bridge's gateway before Traefik sees it. The run that
"failed to ban" had in fact banned 172.18.0.1 (fail2ban log, twice); the
proof was watching for its TEST-NET bind, which no log line ever carried.
Direct container-IP and 127.0.0.1 paths measured the same rewrite — on a
dockerized edge there is no local source address that survives hairpinning.

The proof therefore stops asserting *who it pretended to be* and reads the
freshest 401/403 line out of the access log (the jail's own witness) to
learn the arrival subject, polls the ban for THAT, and unbans both the bind
and the learned subject in cleanup — self-cleaning, never the operator, and
correct on host-network or bridge topologies alike (a host-network Traefik
sees the bind itself, and the derivation collapses to it). The derivation
rides the poll loop so a log flush racing the last request cannot strand
the search. Worst case the ban lands on a docker-internal gateway: bounded
by the jail's own 1h bantime and, for production hairpin traffic, the same
20-failures-per-10m bar as any other subject — the proof lifts whatever it
put there. The accidental 172.18.0.1 bans from this discovery are cleared,
and they left behind the box-observed ``f2b-traefik`` chain + DOCKER-USER
jump the proof exists to verify.

## Addendum — the relay selector was a no-op (2026-12-15, first mail test)

The first `--send` exited 0 while journalctl said ``no relay container;
skipped mail`` — the script selected the shared-core relay with an exact
``label=com.docker.compose.service=postfix`` filter, but the planner names
that service ``<stack>-shared-postfix`` (same suffix every env-metadata
injection already targets), so the filter matched nothing and *every* lane
skipped — including the 17:45 posture-red alert the probe had already
earned. ``SEND-OK`` was hollow because skip-exit-0 is correct behavior for
a headless box with no mail pack; the fix selects by the service-name
suffix instead, and the unit assertion now pins the selector shape (and
forbids the dead exact-label filter).

## Addendum — the cert-expiry check was reading the wrong file, on the wrong shape (2026-12-15)

Writing the operator-facing monitoring page (`docs/security-monitoring.md`) and
re-running `security` on the reference box exposed that the certificate lane —
the one check on the alert list that reads a structured store rather than a
service — had **never actually run** on a Dokploy box, on two independent
counts, and both pointed the same direction (silent false-green, never a false
alarm):

- **Wrong path.** The alert probe and the `security` verb read
  `/etc/dokploy/traefik/acme.json`. The store actually lives at
  `/etc/dokploy/traefik/**dynamic**/acme.json` — the file-provider subdir the
  wizard's *own* access log writes to (`host_cage.TRAEFIK_ACCESS_LOG_PATH`) and
  that `edge_https.ACME_STORAGE_PATH` already states. The two constants had
  drifted. The probe's `[ -r "$ACME_JSON" ]` guard failed, the whole cert check
  was skipped, and `security` printed "acme store unreadable (no certs yet?)"
  on a box serving fresh nine-name Let's Encrypt chains (measured: `YR2`,
  `notAfter` 2027). A cert quietly aging toward expiry would not have alerted.
- **Wrong shape.** Even at the right path the check was dead: Dokploy's bundled
  Traefik writes each certificate entry with only `Store`/`certificate`/`domain`
  /`key` — **no `notAfter` JSON field** (measured). The parser keyed on that
  field and yielded nothing. The expiry oracle is the leaf certificate itself.
  Both the probe and the verb now base64-decode the `certificate` PEM (leaf
  armor block first, matching `edge_https._leaf_der`'s whole-chain lesson), run
  it through stdlib `ssl._ssl._test_decode_cert`, and read `notAfter` from the
  parse — with the JSON field kept as the fallback for builds that *do* carry
  it, so an upstream that adds the field back is not a regression either.

Fix, same commit as the doc that surfaced it:

- `host_cage.ALERT_ACME_JSON_CANDIDATES` — the dynamic path first, the legacy
  path second. The rendered probe picks the **first readable candidate at
  runtime** (`for candidate in … ; do [ -r ] && break`) rather than trusting one
  baked location, because the vendor has moved this file once already and a
  stale guess is exactly what silences a cert check. `resolve_acme_json_path()`
  is the package-side equivalent for the verb.
- Leaf-PEM expiry decode in both the embedded probe (`_ALERT_SCRIPT_TEMPLATE`)
  and the verb (`_security_cert_lines`), no new dependency: stdlib `ssl`, no
  `cryptography`, no `openssl` subprocess in the cron probe.
- Tests: the alert render now pins the dynamic-first candidate order and the
  decode path; three verb tests drive a real self-signed cert (imminent + 2031
  fixtures, both branches stable against the wall clock for years), the JSON-
  `notAfter` fallback, and the empty/unreadable answers.

Doctrine note: the alert lane's whole claim is "reads ACME ground truth, cannot
go stale between passes." It read a path it never verified existed. The lesson
is the same one the relay-selector addendum above already carries — a `SEND-OK`
or a no-op exit is not proof the check ran; assert the observable (here, the
cert names actually appearing) before believing the mechanism.

## Addendum (2026-12-16, first from-zero TUI proof): cage writes create their parents

The from-zero proof on the reference box's reinstalled twin died at the cage
lane: `tee /var/lib/dokploy-wizard/goaccess.conf: No such file or directory`.
The directory existed on the reference box only as a leftover of older
passes — every cage file write now runs `install -m 0755 -d <parent>` first
(the same idempotent shape the access-log dir already used). A lane that
passes solely because the development box accumulated state is not a fresh-
host lane; this is exactly what a from-zero proof is for.
