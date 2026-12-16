# Security monitoring: the box's own dashboard and alarm

With grey-cloud ingress the whole box is the perimeter (see
[ingress-and-cage.md](ingress-and-cage.md)), so the wizard ships the
observability to match — **without a single new daemon you have to run, an
account you have to open, or a metric you have to scrape.** Every lane rides
parts already on the box (Traefik's access log, GoAccess, a busybox one-shot
listener, the stack's own mail relay) and every surface is convergence-managed
like the rest of the stack: re-running the wizard reconciles it, uninstall
tears it down.

This page is the operator's README for those tools. The ingress mechanics and
the firewall rules that make them necessary live in
[ingress-and-cage.md](ingress-and-cage.md); the decision records are
[ADR 0033](decisions/0033-edge-telemetry-and-alerting.md) (telemetry +
alerting) and [ADR 0029](decisions/0029-direct-ingress-host-cage-cf-autoconfig.md)
(ingress + cage).

## You get three things

| Surface | What it answers | Where you see it | Resident cost |
|---|---|---|---|
| **Edge report** | Who is hitting the box, what they asked for, what got banned — the Cloudflare analytics view, minus the Cloudflare proxy | A GoAccess dashboard on the **tailnet** and **loopback** (`http://<tailscale-ip>:8124/`, `http://127.0.0.1:8124/`) | ~1 MB busybox listener; the generator is a oneshot timer |
| **Posture alert** | Is the box red *right now* — disk, pending security updates, cage up, cert expiry | One `[ALERT]` mail when posture turns red, one `[ALL CLEAR]` when it heals, nothing in between | a cron probe, no daemon |
| **`security` / `verify-jail` verbs** | The whole posture as text; and *proof* a ban actually bites the data path, not just the jail | Your terminal (`dokploy-wizard security` on the box; `dokploy-wizard-remote security` from your laptop) | none (read-only; `verify-jail` fires then cleans up) |

Nothing here phones out. The report binds a socket but the firewall never
learns the port, so it is unreachable from the public internet by design; the
alert mail is the only thing that leaves, and only when you opt in.

```mermaid
flowchart LR
    subgraph Public["Public internet"]
      Scan["🌐 clients + scanners"]
    end
    subgraph Box["The box (all wizard-managed)"]
      Cage["🧱 cage: UFW + DOCKER-USER + fail2ban"]
      Traefik["🚦 Traefik edge"]
      Log[("access log<br/>0600, root-only")]
      GA["GoAccess oneshot<br/>(timer: boot+2min, hourly)"]
      Report["static report<br/>:8124"]
      Alert["posture probe<br/>(cron */15)"]
      Traefik --> Log
      Cage -->|bans land as| Log
      Log --> GA --> Report
      Log --> Alert
    end
    Net["📱 your tailnet device"] -->|grey A → :8124| Report
    Scan -->|:443| Cage --> Traefik
    Alert -->|red / all-clear| Mail["✉️ stack relay → your inbox"]
```

## The edge report (GoAccess)

Traefik writes a full JSON access log — every request, no status-code filter
(the ADR 0033 decision: a filtered log hides exactly the scan noise you want
to see). The log is mode `0600` because client IPs are personal data and the
only reader is root. A GoAccess oneshot (`dokploy-wizard-report.service`, on a
timer: `OnBootSec=2min`, `OnUnitInactiveSec=1h`) parses that log into a static
HTML dashboard under `/var/lib/dokploy-wizard/report/`, and a foreground
`busybox httpd` serves it on `:8124`.

![GoAccess edge report](../screenshots/security/report-goaccess.png)

The headline numbers are the threat picture at a glance: on the reference box
just after install, **Not Found** runs well ahead of real traffic and the
*Requested Files* panel is a wall of `/cgi-bin/…`, `/.env`, `/wp-admin`,
`/phpmyadmin` probes — the internet scanning a fresh box, which is precisely
what the fail2ban jail is there to punish.

- **Where it listens.** The httpd binds `0.0.0.0` on purpose, but UFW never
  gets an allow rule for `:8124`, so the public path dies at the default-deny.
  You reach it on the tailnet (`http://<tailscale-ip>:8124/` — whichever
  networks carry the control plane: the blanket `tailscale0` allow on the
  host-daemon net, DNAT plus veth allow on namespace lanes, per ADR 0036)
  and on the box itself (loopback). There is no
  public URL and no auth page — the tailnet *is* the access control.
- **Refresh it now.** The page is regenerated hourly-ish. To force it:
  `systemctl start dokploy-wizard-report` (then reload the page). The `security`
  verb prints the live report URL for you.
- **No new packages.** `busybox-static` and `goaccess` are in the Ubuntu cloud
  image; zero resident cost between renders beyond the ~1 MB httpd.
- **Upstream.** This is stock [GoAccess](https://goaccess.io/) (noble ships
  `1.8.1`) reading a Traefik JSON log — the wizard just owns the config, the
  units, and the firewall posture around it. See the
  [GoAccess docs](https://goaccess.io/man) for the report itself.

## The posture alert (edge-triggered mail)

A cron probe (`dokploy-wizard-alert`, every 15 min) computes a red-list. If
the list changed since last run it sends **exactly one** mail — never a
repeating nag, never a mail per scan:

| Check | Red when | Why it's on the list |
|---|---|---|
| Disk | `/` ≥ 90% used | a full disk takes the whole stack down |
| Security updates | ≥ 1 pending (via `apt-get -s upgrade`) | the unattended-upgrades lane should be eating these; a backlog means it isn't |
| Firewall | `ufw` not active | **the cage is down — every port is exposed** |
| fail2ban | not active | the jail that bans the scanners stopped |
| Docker | not active | the whole stack runs on it |
| TLS certs | any cert < 30 days to expiry, read straight from Traefik's `acme.json` | ground truth for every cert the box holds (wildcards included), no DNS round-trip, can't go stale between passes |

Mail semantics: the transition to red sends `[ALERT] <host>: posture red` with
the red-list and a full posture dump; the transition back to clean sends
`[ALL CLEAR] <host>: posture green`; an unchanged posture sends nothing. A
daily heartbeat is available so **silence can never mean "the alarm died."**

- **Opt in:** `WIZARD_ALERT_EMAIL=you@example.com`. Off by default — the
  wizard does not mail anyone who didn't ask.
- **Sender:** defaults to the relay's own `CASDOOR_SMTP_FROM_ADDRESS`, so the
  relay never rejects us. Override with `WIZARD_ALERT_FROM`.
- **Heartbeat:** `WIZARD_ALERT_HEARTBEAT=true` adds a daily one-line posture
  dump (`[daily] <host>: green`).
- **How mail leaves:** through the stack's own shared-core Postfix relay
  (`docker exec <relay> sendmail`) — the host has no MTA and the relay
  publishes no host port, so the alert lane adds **no new listener and no new
  package**. Delivery failure goes to syslog and `state/mail.err`, never a
  failed pass. The probe is flock-guarded so overlapping runs can't double-send.
- **Other lanes reuse it:** image-pin adoptions (ADR 0032) and snapshot
  failures (ADR 0034) call `dokploy-wizard-alert --send` for their one receipt
  mail — same relay, same no-new-infra posture.

## `security` — the whole posture, as text

`dokploy-wizard security` (run on the box) prints every layer read-only: the
firewall rules, the jails with their ban counts, cert expiries from the ACME
store, disk, pending updates, the unit states, the edge-log size, the image
pins, and the report URL. From your laptop, `dokploy-wizard-remote security`
forwards the same call over the ADR 0030 key lane.

![security verb output](../screenshots/security/cli-security.png)

The output is deliberately the same facts the alert probe uses, so a green
`security` dump and an absent `[ALERT]` mail always agree.

## `verify-jail` — prove a ban actually bites

A jail that matches log lines but whose ban never reaches the data path is the
classic silent-security failure, and the container FORWARD chain is exactly
where a naive ban goes to die (published-port packets bypass UFW's INPUT
chains). So the box ships its own ban-path proof.

`dokploy-wizard-remote verify-jail --host <ip> …` binds a TEST-NET-2 address
(198.51.100.10, RFC 5737 — never a real client) to the default-route interface
and fires 21 POSTs at the LiteLLM `/v1` lane (401 by design), so the request
arrives as a genuine stranger — loopback and the tailnet are `ignoreip`'d and
could never prove a ban. It asserts:

1. the address lands in the **Traefik jail**, and
2. the `f2b-traefik` jump appears in **DOCKER-USER** (first-ban chain creation
   was the cage's unproven edge — the ban has to be in the chain that actually
   carries published-port traffic),

then **always** unbans and removes the test address, printing receipts. It is
self-cleaning: run it as often as you like; a `security` dump afterward shows
`currently-banned=0`.

```mermaid
sequenceDiagram
    participant V as verify-jail (laptop)
    participant B as box edge (Traefik)
    participant J as fail2ban (traefik jail)
    participant C as DOCKER-USER chain
    V->>B: 21 POSTs from 198.51.100.10 (TEST-NET-2)
    B->>J: access log records the 401 flood
    J->>C: ban → jump installed in the published-port path
    V->>B: probe again → refused (ban reached the data path)
    V->>J: unban + remove test address (always)
    Note over V,C: prints the jail count and the DOCKER-USER jump line as proof
```

## Toggling the observability

| Key | Effect |
|---|---|
| `WIZARD_ALERT_EMAIL` | opt into the alert mail (off/unset = no mail, report + verbs still work) |
| `WIZARD_ALERT_FROM` | override the alert sender |
| `WIZARD_ALERT_HEARTBEAT` | `true` adds the daily green line |
| `HOST_CAGE_DISABLE` | debug escape hatch — leaves firewall, fail2ban, and report/alert units untouched (cage **and** observability stop together) |

## See also

- [ingress-and-cage.md](ingress-and-cage.md) — the ingress + firewall these
  tools sit behind, and the Traefik logging config that feeds the report
- [deployment.md](deployment.md) — day-2 commands, recovery, the state dir
- [ADR 0033](decisions/0033-edge-telemetry-and-alerting.md) — the telemetry +
  alerting decision and its box receipts (the unfilter, the root-tailer, the
  `verify-jail` ban-path proof)
- [ADR 0029](decisions/0029-direct-ingress-host-cage-cf-autoconfig.md) — direct
  ingress and the host cage
- [GoAccess](https://goaccess.io/) — upstream report tool
