# Deployment

The operator's path end to end: what to have, what to seed, how to deploy,
what the box becomes, and how to recover. The README carries the pitch; the
per-app behavior lives in the [tour](TOUR.md); the past lives in
[HISTORY.md](HISTORY.md).

## The easy path

```mermaid
flowchart TD
    A["Fresh Ubuntu 24.04 box"] --> B{"Which Cloudflare lane?"}
    B -- "I have a token" --> C["CLOUDFLARE_API_TOKEN in the env file"]
    B -- "mint it for me" --> D["CLOUDFLARE_BOOTSTRAP=1<br/>consent once in the browser<br/>(pairing screen below)"]
    C --> E{"Contabo VPS?"}
    D --> E
    E -- "yes" --> F["+ Client ID/Secret and a second (sub-user)<br/>account: four CONTABO_* credential keys<br/>→ automated whole-VM snapshots"]
    E -- "other VPS / local" --> G["snapshot lane stays dark<br/>(Contabo driver today; more planned)"]
    F --> H["./bin/dokploy-wizard-remote proof …"]
    G --> H
    H --> I["stack live; SSH key-only;<br/>deploy key beside the env file"]
```

1. Get a **fresh Ubuntu 24.04 VPS** (the [provider table](#provider-lanes-contabo-other-vps-or-local) below) and put your **Cloudflare-managed domain**'s zone in place — create no records yourself; the wizard does all of it.
2. Pick the **Cloudflare lane**: hand-made API token, or `CLOUDFLARE_BOOTSTRAP=1` and click through the pairing screen once (see [The Cloudflare lane](#the-cloudflare-lane)).
3. If the box is a **Contabo** VPS, spend five minutes on the [second account](#contabo-the-second-account-automated-snapshots) — it is the identity the nightly snapshot timer uses (ADR 0034). Skip it on other providers; the lane simply stays dark.
4. Seed the env file from the [checklist](#required-for-a-non-interactive-install) (`cp .install.env.example .install.env && chmod 0600 .install.env`).
5. Run the proof command once:

   ```bash
   ./bin/dokploy-wizard-remote proof --host <ip> --password '<pw>' --env-file ./.install.env
   ```

   Ten to twenty minutes on a cold box (image pulls dominate) — never kill it on a short timeout. Afterwards the box is key-only SSH and every later pass runs passwordless from the deploy key saved beside your env file.

Day-to-day you only need [`modify`](#day-2) (convergence-first; an unchanged box answers `noop` in seconds) and [`inspect-state`](#day-2).

### The TUI: steps 4–5 as an app

`./bin/dokploy-wizard tui` (optional `[tui]` extra, ADR 0035) is this easy
path in a form — the per-screen walkthrough is [tui.md](tui.md). Every question carries a provenance hint under the field
where the key comes from and what the wizard does with it; the pack picker
starts at the shipped defaults; collaborators get their own screen. The
Cloudflare lane asks for a paste-ready token **or** walks the device flow
in-pane — pairing URL and one-time code rendered as the cf CLI polls, with
the one checkbox you must not uncheck called out inline. The network screen
applies the same posture to tailnet credentials: a per-row **Claim &
configure (browser)…** button signs you in once and fills its own auth key
(ADR 0037).

![TUI pairing](../screenshots/tui/tui-pairing.png)

Review shows the exact `.install.env` you are about to write (secrets as
shape, never verbatim) and the exact `dokploy-wizard-remote` command about
to run (password masked), then streams the live log to completion:

![TUI review](../screenshots/tui/tui-review.png)

Every verb rides the helper's own entry point — the TUI cannot drift from
the CLI because it *is* the CLI, wearing a form. `dokploy-wizard tui
--env-file <file>` starts from an existing env file; keys it has no widget
for survive the rewrite verbatim, so the modifier never silently drops
anything. Uninstall keeps its teeth: the typed confirmations are validated
by the same loader `--confirm-file` uses and written to a 0600 file beside
the env. The box never needs the extra — it only ever runs
`--non-interactive`.

### Codespaces: fork → preview tab → install (ADR 0040)

The entry lane with **no gate at all**: fork the repo, create a Codespace on
any branch carrying `.devcontainer/`, and the web installer is already
serving on private port 8765 — GitHub's own login authenticates the preview
URL (`https://<codespace>-8765.github.dev` — codespace ports ride the plain
`github.dev` parent; older boxes use `app.github.dev`), so there is no PIN email
and no #1752 bounce. `updateContentCommand` installs uv and syncs the
branch's own lockfile; `postStartCommand` serves `web --port 8765 --bind
0.0.0.0` (`setsid`-detached — a plain `nohup &` gets process-group-killed
when the lifecycle command returns, and the port answers 502); the port is
`onAutoForward: "openBrowser"` — the installer opens itself as exactly one
tab per attach (ONE port carries it; the earlier `?ew=true` storm was
multi-port opens plus clicked `localhost` links, and a browser editor has
no localhost to open — the click lands on an editor window instead). no `localhost` link (a browser editor has none; clicking one opens an
`?ew=true` editor window). The
`postAttachCommand`
(`tools/codespace-attach.sh`) is a pure terminal banner printing the
forwarded app URL (`https://{CODESPACE_NAME}-8765.app.github.dev/`) — one
click, one wizard tab, in either editor. The earlier `code --command`
clean-room calls were themselves the window spawners: each workbench
command must route into a client window, and an unready workbench answers
by spawning one (correction 3, 12-18). The quiet desktop is instead
declarative (`customizations.vscode.settings`).
The default config itself is
the **kiosk** — the ADR 0042 Wayland hybrid since the 12-19 confirmation
(the sign-in doors need a display a human can look at): Hyprland headless
(software GL on vkms locally, the VM's Hyper-V DRM card on Codespaces — the
lane probes and adapts, and prints the kernel forensics either way) +
wayvnc + websockify, with the installer shown by the project's own chromium
in chromeless app mode and noVNC on 6080 as the auto-opened tab,
**passwordless** because GitHub's private-port login already gates the whole
lane — you cannot reach the desktop without being signed in to this codespace.
The installer's browser doors therefore run visibly (the daemon carries
`WAYLAND_DISPLAY`): that seat is where a provider bot-check gets its one
human click, and at a cloud IP the door HOLDS the wall page open while you
tick it. The boot instruments itself: every stage's transcript is served at
`https://{box}-8766.app.github.dev/build.log` with just your codespace token
— if the installer ever answers 502, that page says why. The X11 (fluxbox)
and fast headless twins (no desktop, app tab auto-opened instead) are parked
at `.devcontainer/parked/` — below config discovery, one file-move from
reviving. Raise the idle timeout before a cold install (the 10–20 min
image pulls dominate), and expect a pause mid-run to answer
"interrupted — rerun converges": lane logs persist, and modify is
convergence-first (ADR 0007). The boot also **self-provisions OpenCode**:
when the web verb detects it runs inside the codespace, it installs the
pinned OpenCode CLI into `~/.opencode/bin` when no binary answers (same
pin as the Coder workspace template,
`templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf`; the
installer assignments ride the bash end of the pipe or the pin no-ops) and
links it into `~/.local/bin` (the codespace terminal's PATH), then merges
the **dedicated CLI keys** into opencode's own auth store
(`$XDG_DATA_HOME/opencode/auth.json`, 0600 atomic): `OPENCODE_GO_CLI_API_KEY`
→ the `opencode-go` entry (a SECOND key you mint in the OpenCode console and
paste into the claim form — OpenCode forbids key creation by API) and
`OPENROUTER_CLI_API_KEY` → the `openrouter` entry (the claim form mints it for
you with no pasting at all — sign in through OpenRouter's own OAuth page and
the approved key rides back over the gateway callback; a provisioning key on
the paste path works too; seed rides whenever the key
exists, with or without the Go key). The shared LiteLLM pair is deliberately
NEVER seeded — the CLI and the proxy revoke independently — and both new keys
join the box-bundle scrub and the state redaction (ADR 0037 discipline).
Idempotent and never fatal: an existing entry or an unparseable store is
left alone, a missing key is a quiet skip (a present-but-shared key says so
explicitly), and any failure is one boot-log line (ADR 0040 addendum,
2026-12-18).

A Codespace is disposable, so the durable artifact is the **portable
bundle** (also in the TUI, also on the plain web page): **Download bundle**
packs every `.install*.env` beside your env file, their sibling
`*.ssh_ed25519*` deploy keys, and — default, one checkbox to opt out — the
whole state dir into one zip (`dokploy-wizard-bundle/1`). A typed password
makes it a real AES-256 zip (7-Zip/Keka read it; Windows Explorer speaks
only legacy ZipCrypto). **Upload & import** on a fresh machine unpacks it
beside the env file, the config dropdown lights up, and one Run adopts the
stack. Traversal entries are refused, every file lands 0600, and `--publish`
still works from inside a codespace (the PIN mailbox prefills from GitHub's
`/user/emails` when the codespace token has scope).

## Provider lanes: Contabo, other VPS, or local

Everything except one lane is provider-neutral: the box owns its own TLS
(Traefik mints ACME certs; Cloudflare is DNS-only — ADR 0029), the host cage,
swap, alert mail, and the report lane are the same on any box. The one
provider-shaped lane is **whole-VM snapshots** (ADR 0034):

| | **Contabo VPS** | **Other VPS provider** | **Local box / VM** |
|---|---|---|---|
| Install, packs, day-2 lifecycle | ✓ | ✓ | ✓ (Ubuntu 24.04; the cage/SSH lanes may be excessive on a LAN-only box — `HOST_CAGE_DISABLE=true`) |
| Whole-VM snapshots | **automated**: the `dokploy-wizard-snapshot` timer takes the provider's free manual slots daily, GFS-adaptive to your plan's cap; failures alert by mail | **manual today** — take provider images yourself; the lane is provider-swappable by design (protocol + factory in `snapshots/base.py`) and further drivers are planned | your host's own snapshots (the wizard neither drives nor needs them) |
| Extra credentials to seed | four `CONTABO_*` credential keys incl. a [second account](#contabo-the-second-account-automated-snapshots) — the instance id is discovered, not typed | none | none |
| Rollback story | `snapshot --status` roster → provider rollback to any retained slot | provider panel | host tooling |

The snapshot lane **defaults ON the moment the four `CONTABO_*` credential
keys exist**
(provider inferred — no provider-name key to remember);
`SNAPSHOT_AUTO_BACKUP=false` is the brake, and `SNAPSHOT_MAX_SLOTS` pins the
plan's slot cap by hand if you ever want to override what the lane learned
from the API (cheap plans ship 1–3 slots; the lane learns your exact number
from the first quota answer it hears).

### Contabo: the second account (automated snapshots)

The 2026 Contabo console gives an API **client** (Client ID + Secret) but no
MFA-safe API password for your primary login — the legacy per-account
API-password entry is gone, and the service-account grant is rejected for
these clients. The MFA-safe lane, measured end to end on the reference box:
a **sub-user** that only the wizard ever uses. Your primary account keeps
doing human things; the sub-user is the machine identity. One-time setup:

1. Panel → **Access & Security**: copy the **Client ID**; create (or copy) a
   **Client Secret**. → `CONTABO_API_CLIENT_ID`, `CONTABO_API_CLIENT_SECRET`
2. Panel → **Users → Create user**: role **Full access**, **"Force User To
   Setup 2FA" OFF** (the password grant cannot dance through a prompt),
   invoice mail off. (The restricted-permissions branch offers no
   endpoint-scoped role today; tightening via Contabo Roles is a known
   follow-up.)
3. Verify the sub-user's email, sign in once, and set its password.
4. → `CONTABO_API_USERNAME` = the sub-user's address, `CONTABO_API_PASSWORD`
   = its password. That is the whole set — **four keys**. Then run
   `dokploy-wizard contabo-claim --env-file ./.install.env` (ADR 0037
   addendum): it verifies the set actually authenticates, finds your box by
   its `VPS_HOST` IP in the account inventory, and writes the
   `CONTABO_INSTANCE_ID` pin for you. The instance id needs no key either
   way: the lane also discovers it lazily by matching `VPS_HOST` against the
   account's inventory (`cntb -o json get instances`; measured — an account
   can hold several instances, so the box IP is the selector, not "the only
   row"); the claim pass just makes the pin explicit and proves the
   credentials before a timer does. `CONTABO_INSTANCE_ID` remains as an **optional pin** for the rare
   account where two instances share an address or you want to snapshot a
   box that is not `VPS_HOST`; discovery is skipped entirely when it is set.

What it is and is not: the sub-user only authenticates snapshot calls (list /
create / delete on your own instance). Deleting the sub-user or leaving the
keys out pauses **snapshots only** — the stack never notices. Nothing else
in the wizard logs into the Contabo panel, and the password lives only in
your env file (`0600`) and the box's copy of it.

### The Cloudflare lane

Two ways in, both first-class:

- **Hand-made token**: My Profile → API Tokens → Create, Zone → Zone → Read
  + Zone → DNS → Edit, scoped to your zone. `CLOUDFLARE_ACCOUNT_ID` and
  `CLOUDFLARE_ZONE_ID` are **not needed** — both are resolved from the zone
  payload the token reads (ADR 0029 addendum).
- **Tokenless bootstrap** (`CLOUDFLARE_BOOTSTRAP=1`): the installer runs the
  official `cf` CLI device flow and prints a one-time code and URL. Open
  <https://dash.cloudflare.com/oauth2/device/verify> and pair:

  ![Cloudflare device pairing screen](../screenshots/cloudflare/cf-device-pairing.png)

  Paste the code from your terminal, Continue, sign in, and the consent card
  lists exactly the rights the installer asks for — `Zone: Read`,
  `User: Read`, and the one that matters: under **Sensitive scopes**, the
  **API Tokens Write** checkbox. **Leave that single checkbox ticked**
  (measured, ADR 0029 B5: the wizard mints its working zone token through
  this right — uncheck it and the mint 403s and the pass stops with that
  answer). Consent is once; the minted `{stack}-wizard` token lands in the
  state dir at `0600`, is verified every pass (rotate-on-stale), outranks
  any env token, and uninstall revokes it.

#### What the wizard does to your zone (and when it tears down)

The wizard reconciles **only its own managed set** — the A records for the
hostnames of your enabled packs, the `*.<root>` wildcard (optional), the coder pack's
app-host wildcard (`*.coder.<root>` — the default since ADR 0029's DNS-01 lane made it
free; `CODER_WILDCARD_SUBDOMAIN=*` opts back to the zone-wide wildcard covering
workspace apps directly), and the
mail TXT trio. Everything else in the zone is foreign and stays untouched:

| Zone state at install | What happens |
|---|---|
| Subdomains unrelated to the wizard (`shop.example.com`, `mail.example.com`, MX you wrote by hand…) | **Never read, never written.** The managed set names them not; they keep resolving wherever they point |
| A record already at a *wizard* hostname, same shape (unproxied grey A → box IP) | **Adopted** into the ownership ledger, then maintained — no delete/recreate churn |
| Tunnel CNAME (orange cloud / proxy) at a *wizard* hostname | **Retargeted** to the grey A — the ADR 0029 direct-ingress cutover, record by record |
| A *foreign-kind* record (MX, AAAA, proxied CNAME to elsewhere…) at a *wizard* hostname | **Hard error** — the wizard refuses to overwrite an unowned name; move or delete that record and rerun |
| Existing `*.root` wildcard with other content | The wildcard is an **optional** spec: the pass notes the skip and proceeds; explicit wizard hostnames still get their own A records and win over the wildcard (DNS matches the most specific name) |

Heads-ups before pointing the wizard at a domain that is already in service:

- **Grey, not orange.** Wizard hostnames are unproxied A records on the box
  IP; TLS is the box's own (Traefik + ACME). If a hostname you gave the
  wizard previously served traffic behind the Cloudflare proxy, going grey
  changes its fingerprint (no more CF edge features on those names).
- **Email on the same zone is safe.** The mail trio is wizard-shaped TXT at
  the names the wizard claims; your own SPF/DMARC/verification records for
  other services are never read, and a foreign TXT at a name the wizard
  wants raises the plan rather than being overwritten.
- **DNSSEC / custom nameservers / zero-downtime:** none of it is touched;
  the wizard's first pass can make previously-unused names live, so if you
  had a parked record like `gitea.example.com` waiting for another plan,
  expect it to answer with the wizard's Gitea after install.
- **Teardown is ledger-bounded (ADR 0006).** `uninstall` deletes exactly the
  records, token, and pack resources the wizard created or adopted — listed
  in `state/ownership-ledger.json` and dumpable with `inspect-state`. Your
  other zone records, and any subdomain that belonged to something else,
  survive a `--destroy-data` run untouched. (Ad-hoc resources you create by
  hand through the CLI outside the wizard are *invisible* to the ledger and
  survive teardown too — that is the same rule pointing at you.)

## Prerequisites

| What | Detail |
|---|---|
| A fresh Ubuntu 24.04 VPS | This is a fresh-host workflow, not a migration framework; test on a disposable box before anything you care about |
| Root SSH to it, ports 22/80/443 reachable | :80 must answer from anywhere — ACME HTTP-01 mints the box's own TLS, and the cage verifies its panel rule by iptables probe plus a live ban proof; :3000 must be free — the Dokploy bootstrap health check holds it |
| One Cloudflare zone for your root domain | Cloudflare is DNS-only here: every wizard hostname is an unproxied grey A on the box's IPv4 (ADR 0029). Bring an API token (Zone Read + DNS Edit) or ship none and let the cf-CLI device flow mint one — see [The Cloudflare lane](#the-cloudflare-lane) for the pairing screen and the one checkbox to leave ticked |
| The repo on the operator machine | The remote helper needs `paramiko` (a declared dependency). Where the system interpreter lacks it, run the shim through the project venv: `uv run ./bin/dokploy-wizard-remote …` |
| Optional: a Tailscale auth key | Only for joined tailnets (`ENABLE_TAILSCALE`, or `TAILNETS` + `TAILNET_<ID>_AUTH_KEY`, below); you do NOT need to pre-mint one — `dokploy-wizard tailscale-claim` (or the per-row **Claim & configure (browser)…** button in the TUI) signs you in once and mints the wizard's own credential plus a reusable key (ADR 0037). If you hand-mint instead, mint it **reusable** — a one-shot key is consumed by the first login and the next re-auth logs the node out (ADR 0036, measured); the headscale pack manages its own OIDC client end to end and needs nothing from you |
| Optional: AI provider keys | At least one of OpenRouter / OpenCode Go / NVIDIA / a private OpenAI-compatible endpoint turns LiteLLM from idle machinery into a live gateway |

## Seed the env file

```bash
cp .install.env.example .install.env   # full pack list — or .install-min.env.example for the lean proof shape
chmod 0600 .install.env               # it holds the one operator password
```

### Required for a non-interactive install

| Key | Notes |
|---|---|
| `ROOT_DOMAIN` | Zone apex; every hostname and the default `STACK_NAME` derive from it |
| `VPS_HOST` | The box's IPv4 — not a hostname (the planner raises): every grey A record resolves to it; the remote helper reads it as the default `--host` |
| `CLOUDFLARE_API_TOKEN` | Hand-made lane: Zone Read + DNS Edit suffices. `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_ZONE_ID` are optional overrides — the pair is API-resolved from the root domain when unset (the account id rides inside the zone payload; ADR 0029 addendum) |
| …or `CLOUDFLARE_BOOTSTRAP=1` | Tokenless lane (ADR 0029 B5): the interactive cf-CLI device flow mints a zone-scoped `{stack}-wizard` token (Zone Read, DNS Read, DNS Write — the account-token mint lane 403s to OAuth sessions, cf#433/#616), consents once in a browser, stores it at state `cloudflare/token` (0600, ledgered). Once minted it OUTRANKS any env value, every pass verifies it (rotate-on-stale), uninstall revokes it by value, and non-interactive runs never prompt |
| `DOKPLOY_ADMIN_EMAIL` / `DOKPLOY_ADMIN_PASSWORD` | The one operator password every surface shares |
| `PACKS` | Comma list from `moodle,docuseal,seaweedfs,filex,gitea,coder,matrix,headscale`; `filex`/`gitea` imply `seaweedfs`; each pack also honors its `ENABLE_*` flag (with `ENABLE_GITEA` deprecated) |

The Casdoor door is **default ON** — `CASDOOR_ENABLED=0` is the minimal-box
opt-out. The mail contract is host + from-address with credentials OPTIONAL:
the default lane is the internal postfix relay on submission :587, SASL-free,
planned even with no mail pack.

### Conditional / optional

| Key | When |
|---|---|
| `VPS_ROOT_PASSWORD` | Remote-helper only, and only for the FIRST session — see the SSH lane below; plan-neutral either way |
| `ENABLE_TAILSCALE=true` + `TAILSCALE_AUTH_KEY` + `TAILSCALE_HOSTNAME` | Single-tailnet (legacy) form of admin host access; optional `TAILSCALE_ENABLE_SSH` / `_TAGS` / `_SUBNET_ROUTES`. (The headscale pack's door login uses its own wizard-managed OIDC client — file-sourced secret, nothing to seed) |
| `TAILNETS=<id>[,<id>…]` + `TAILNET_<ID>_MODE/_LABEL/_CONTROL_PLANE/_HOSTNAME/_TAGS/_SUBNET_ROUTES/_ENABLE_SSH` + `…_AUTH_KEY` + advanced `_SSH_USERS` / `_POLICY_JSON` (hosted policy knobs, below) | Multi-tailnet form (ADR 0036): the first `join` net owns the host daemon (today's `tailscale0` lane); every additional join and the box's own `hosted` (headscale) net rides a namespace-local node. The per-net `_CONTROL_PLANE` toggle is the SSH/panel/report DNAT + ufw plumbing — at least one net on; a net's `_ENABLE_SSH` instead makes that node serve Tailscale SSH itself (the `:22` DNAT yields to it; on hosted nets the wizard pushes the SSH rule into headscale's policy itself — ADR 0036 addenda). Join keys may instead sit in `tailnet-keys/<id>.key` (0600) under the state dir; a hosted net mints its reusable preauth key through the headscale CLI on apply and stores it there. On a hosted net the wizard converges its own headscale policy document (ADR 0036 addendum); `_SSH_USERS` changes the OS users its ssh rule admits (default `root`), and `_POLICY_JSON` replaces the whole generated document with yours — still compare/check/set-enforced by the lane, so it is a content override, not a handover of ownership. Cannot be mixed with the legacy `TAILSCALE_*` values |
| `TAILSCALE_OAUTH_CLIENT_ID` + `TAILSCALE_OAUTH_CLIENT_SECRET` | Operator-only pair (ADR 0037) — the wizard's own least-privilege tailnet credential. `dokploy-wizard tailscale-claim` mints it for you (sign in once; the SECRET is the full `tskey-client-…` string); hand-made works too. It never ships to the box (scrubbed from the upload, stripped from state, invisible to the plan diff); `--check` verifies/repairs the pair without ever opening a browser, and a monthly `--renew` (headless) keeps the reusable auth key inside its expiry (ADR 0037 addendum). The box keeps using the auth key — the one secret with box-side business |
| `CLAIM_GATEWAY_EMAIL` (optional) | Operator-only mailbox for the claim gateway's one-time PIN (ADR 0038) — `WIZARD_ALERT_EMAIL` serves as the fallback, so a stack with an alert address configured needs no new key. Like the Tailscale pair it never ships to the box: not a credential, but the recipient's PII, and the tunnel runs on the operator's machine |
| `OUTBOUND_SMTP_*` | An external relay instead of the internal postfix lane |
| `LITELLM_OPENROUTER_API_KEY`, `LITELLM_OPENCODE_GO_API_KEY`, `LITELLM_NVIDIA_API_KEY` (+`_BASE_URL`), `LITELLM_LOCAL_BASE_URL` | At least one makes the gateway live; none still installs it idle. Tuning: `LITELLM_MODEL_SYNC_*`, `AI_DEFAULT_MODEL_PATTERN` |
| `CODER_COLLABORATOR_PASSWORD_<LOGIN>` | Declared joiners; the password lands in Casdoor and is never reset |
| `CASDOOR_FRONT_DOOR=1` | Welds every surface to the one form (default OFF); `CASDOOR_REQUIRE_MFA=1` adds the Email/TOTP factor; `CASDOOR_GOOGLE_*` / `CASDOOR_GITHUB_*` link social sign-in by verified email |
| `CF_ACME_STAGING=1` | Cutover-only flip: both resolvers ride Let's Encrypt staging; one `modify` carries the swap, in either direction (ADR 0029) |
| `HOST_SWAP_PERCENT` / `HOST_SWAP_MAX_GB` | OOM insurance (ADR 0028): every real pass converges `/swapfile` to a percent of RAM — 50% default, 16 GB cap, grow-only, `0` disables |
| `WIZARD_ALERT_EMAIL` | Enables the alert lane (ADR 0033): edge-triggered `[ALERT]` / `[ALL CLEAR]` mail on disk ≥90%, pending SECURITY updates, firewall/jail/docker down, or certs <30d from expiry (read from `acme.json`, not DNS). `WIZARD_ALERT_FROM` overrides the sender — it defaults to the relay's own `CASDOOR_SMTP_FROM_ADDRESS` so the relay never rejects the message; `WIZARD_ALERT_HEARTBEAT=true` adds the daily one-line posture dump |
| `IMAGE_PIN_AUTO_ADOPT=false` | Digest pins keep observing, never adopt (ADR 0032): quiet-period auto-adoption of drifted digests (default 3 quiet days) is the behavior this brakes; `upgrade --refresh-pins --age-days N` tunes the window per run |
| `CONTABO_API_CLIENT_ID` / `CONTABO_API_CLIENT_SECRET` / `CONTABO_API_USERNAME` / `CONTABO_API_PASSWORD` (required) · `CONTABO_INSTANCE_ID` (optional pin) | Whole-VM snapshots (ADR 0034) — **Contabo only today**; panel walkthrough in [Contabo: the second account](#contabo-the-second-account-automated-snapshots). Credential shape (measured on the 2026 new panel): the account Client ID + Client Secret (Access & Security page) **plus a dedicated sub-user** (Users → Create user → Full access, 2FA *not* forced, invoice mail off, verify its email, set its password at first login) — `CONTABO_API_USERNAME` is the sub-user's address. The legacy per-account API-password entry is gone (the page's Send-link is a login reset) and the IAM client rejects client_credentials, so the sub-user is the only MFA-safe lane; the wizard passes the four credential values to `cntb` via `CNTB_OAUTH2-*` env (viper upper-cases the flag names and keeps the dashes), never argv; the **instance id is discovered** by matching `VPS_HOST` against `cntb -o json get instances` (`ipConfig.v4.ip` / `additionalIps[].ip`), with `CONTABO_INSTANCE_ID` as the optional override — `dokploy-wizard contabo-claim` (ADR 0037 addendum) runs that same match up front, proves the credentials authenticate, and writes the pin for you; the lane DEFAULTS ON when the four credential keys exist (provider inferred; `SNAPSHOT_AUTO_BACKUP=false` opts out, `SNAPSHOT_PROVIDER` pins a name explicitly, `SNAPSHOT_MAX_SLOTS` pins the quota by hand) |
| `*_SUBDOMAIN` (e.g. `ONLYOFFICE_SUBDOMAIN`, default `office`) | Per-pack hostname overrides |
| `DOCKER_USERNAME` / `DOCKER_PAT` | Private-image mirrors |
| `WORKSPACE_SUDO_PASSWORD`, `FILEX_SHARED_FOLDERS`, `HERMES_*` | Workspace convenience, shared-drive seeds, Hermes knobs |

### Generated by the wizard — state-backed, never written back to the env file

Dokploy API key · zone token (bootstrap lane) · SeaweedFS access/secret keys ·
LiteLLM virtual keys (`dokploy-ai`, `coder-hermes`, the
`coder-workspace-issuer` and its per-workspace children) · ONLYOFFICE JWT ·
Casdoor app-client secrets · Coder wizard token · Gitea admin token +
provisioner claim · image pins. All at 0600 under the state dir; rotate
through operator action, not silent reinstall.

## Deploy

```mermaid
sequenceDiagram
    actor O as Operator laptop
    participant B as Fresh VPS (Ubuntu 24.04)
    participant CF as Cloudflare DNS
    O->>B: proof — upload repo + .install.env (key or password)
    Note over B: host_prereqs: cage up, swap to RAM% (ADR 0028/0029),<br/>deploy keypair + key-only flip (ADR 0030)
    B->>B: Dokploy bootstrap :3000 + admin + API key
    B->>CF: grey A records, *.<root> wildcard, mail TXT trio
    B->>B: shared core (Postgres, Redis, Postfix, LiteLLM, Casdoor),<br/>then packs in phase order
    O->>B: verify services, inspect-state
    O->>O: collect state + logs locally
    O->>B: second proof pass — expect mode noop
```

On-box (repo already on the VPS) or from the laptop against a fresh box —
the latter is the proven path:

```bash
./bin/dokploy-wizard-remote proof --host <ip> --password '<pw>' --env-file ./.install.env
```

The proof flow packages the repo, uploads it plus the env file, installs
non-interactively, verifies every enabled service, runs `inspect-state`, and
collects state and logs locally. It does NOT run a second install by default;
add `--strict-idempotency` to assert an unchanged box answers noop. A cold
first install routinely takes 10–20 minutes (image pulls dominate), up to an
hour on slow links — never kill it on a short timeout; a `still running …
waiting for output` line means healthy, not stuck.

## The first login flips SSH to key-only

While the box still accepts passwords, the helper connects with the one you
pass (ADR 0030):

1. the box generates its own ed25519 deploy keypair under state `ssh/` (0600),
2. a managed `authorized_keys` line (comment `dokploy-wizard`) is added —
   replace, not append, so a reinstalled stack leaves no key behind,
3. the loopback self-test gates the flip: root MUST answer key auth on
   `127.0.0.1` before the door closes,
4. the drop-in `01-dokploy-wizard.conf` sets `PasswordAuthentication no` +
   `PermitRootLogin without-password` (an `sshd -t` check precedes the reload
   — the box never reloads on a config sshd won't boot),
5. the helper re-verifies over the WAN, then saves the private key beside the
   env file (`.install.env` ⇒ `.install.ssh_ed25519`, 0600) and the public
   key beside it,
6. every later run connects key-first; `--password` becomes optional.

A legacy `99-` drop-in is migrated (name-matched, so a hand-edited file at
our path is still ours). Rollback removes the drop-in, reloads, and removes
the managed line — the cage can close the door but never lock out the owner.
Uninstall parks the keypair to `<state-parent>/host-ssh/` so an operator can
still reach a box they're tearing down. Brakes: `SSH_KEY_DISABLE=true` retires
the lane; the cage brake `HOST_CAGE_DISABLE=true` retires both (a cage
without a key is still root-password SSH on a box whose :22 is the whole
world). **Recovery if the door closes:** the VPS console — the image's own
`50-cloud-init.conf` already answers `PasswordAuthentication yes`, so removing
`/etc/ssh/sshd_config.d/01-dokploy-wizard.conf` and reloading is enough (sshd
first-matches in filename order — that is exactly why ours sorts first), or
append your key to `/root/.ssh/authorized_keys`. Then rerun the install (the
flip is convergent) or `host-ssh --rollback`.

## Day 2

| Command | What it does |
|---|---|
| `modify --env-file .install.env` | Convergence-first: an unchanged box answers `"mode": "noop"` in seconds; drift re-applies exactly the dirty phases |
| `modify --force-phase coder` | Folds one already-completed phase into the plan for one real pass — for apply-side side effects (the identity roster, template-content-only changes). The remote helper forwards the same flag |
| `inspect-state` | Renders the ledger, phase outcomes, and service roster |
| `sync-identities` | Runs the identity lanes standalone (no Dokploy client). The coder phase installs the on-host systemd pair (`dokploy-wizard-identity.timer`) that runs it every 5 minutes — a new Coder user has working Gitea/FileX/LiteLLM identities within minutes, no wizard pass |
| `upgrade --check` | Read-only drift: running digests vs registry digests (floating `:latest` labels lie). Apply snapshots state + `pg_dumpall`s the shared core, writes the state pin that outranks env forever, and reuses the modify flow; majors need `--allow-major`; rollback is the inverse against the snapshot |
| `upgrade --refresh-pins [--age-days N]` | The digest-pin observe pass (ADR 0032): compares registry digests of the pinned tags, records drift, and auto-adopts once a new digest has stood unchanged for the quiet period (default 3 days) — through the same snapshot+health-gated apply; the `dokploy-wizard-pins.timer` pair runs it daily on the identity-timer pattern, and each adoption mails one receipt line |
| `security` | Read-only edge posture: the cage (v4+v6), both jails, the access-log tailer, the report and alert lanes, and the live pin roster (ADR 0033) |
| `verify-jail` | The standing ban-path proof (ADR 0033): fires 21 POSTs at the LiteLLM `/v1` lane from TEST-NET-2 `198.51.100.10` (RFC 5737 — never a real client) bound to the default-route iface, so the request arrives as a stranger (loopback+tailnet are ignoreip'd); asserts the ban AND the `f2b-traefik` jump in DOCKER-USER, always unbans and removes the address, prints receipts |
| `snapshot --now` / `snapshot --status` | Whole-VM rollback points (ADR 0034): take one on demand / show the provider's roster, the plan's slot cap once learned (`max_snapshots`), and the next pass's prune plan; the GFS shape adapts to the cap (full: 3 dailies + oldest ≥7d + oldest ≥14d; cap ≤3: daily tier only; newest never pruned) and the pre-create prune reserves the new snapshot's slot; the `dokploy-wizard-snapshot` timer runs `snapshot --automatic` every 24h and failures mail through the alert lane |
| `contabo-claim --env-file f [--check]` | The Contabo claim lane (ADR 0037 addendum, operator-side, no browser): verifies the four `CONTABO_API_*` values against the account inventory, resolves `VPS_HOST` to the box's instance row, and pins `CONTABO_INSTANCE_ID` into the env file (0600) — the snapshot timer needs the credentials box-side, so a remote modify/upload carries the pin over; `--check` reports without writing, and the one Create press that mints the **first** pair on a brand-new account stays human (Contabo has no credential-minting API) — reading it afterwards does not: the ADR 0041 sign-in door reads the pair off the API Access card and sets the API password itself, and later rotations and second-user invites run headlessly through `claim-gateway` (ADR 0038) |
| `claim-gateway --env-file f [--email a@b …] [--provider slug …] [--host H] [--timeout-minutes N] [--check]` | The PIN-gated browser-login gateway (ADR 0038, operator-side): starts the loopback claim hub, publishes it through the vendored checksum-pinned `cf-pin`, and prints one link per provider under one random `*.trycloudflare.com` URL (e.g. `…/contabo/`). The visitor passes Cloudflare's email+one-time-PIN gate (default recipient `CLAIM_GATEWAY_EMAIL`, falling back to `WIZARD_ALERT_EMAIL` — both scrubbed from the box bundle), fills the provider's small form, and the wizard drives the product API headlessly from there: the Contabo lane verifies the credential pair, can rotate the client secret (old value dies on return) and can invite a second user (Contabo emails them their own password link — the invitee's secret never transits our lane), writing changed values back in one atomic 0600 pass. Receipts never carry secrets. Quick URLs die with the process, change on restart, repeat publishes inside a minute answer 429, and a fresh hostname can take up to ~10 minutes to resolve at the edge — `--host` (after `cf-pin login`) buys a stable named tunnel instead. `--check` verifies the vendored pin and machine readiness without touching Cloudflare. Each lane is two doors (ADR 0041): the paste form, and a **sign-in door** — type the provider's normal login (plus optional 2FA code or a pasted login-email link) and the wizard replays it on the provider's own pages from the Codespace, harvests the credential from the logged-in session (Contabo reads the client pair off the API Access card and sets the API password on the card's form; NVIDIA/OpenCode harvest past masked rows via the page's own create button), and proves it at the provider endpoint before writing. Playwright is the `claim` extra there (the devcontainer installs it and the browser's system libs; the Chromium binary self-installs on first door use, and a libs-missing launch self-repairs via `playwright install-deps` — the slim base measured `libatk`-missing on the 12-18 first drive); profiles persist under `~/.dokploy-wizard/` and deliberately do NOT travel in the portable bundle |
| `web [--env-file f] [--port N] [--bind ADDR] [--allow-host H …] [--publish] [--email a@b …] [--host H] [--check]` | The browser installer (ADR 0039, operator-side): the TUI's option surface rendered as one page — the same `SCREEN_SPECS` the Textual screens build from generate it, and a bidirectional test fails if either front-end gains an option the other lacks. Loopback HTTP with a per-process token; Save writes the env file (0600), Save & Run drives the identical engine verbs on worker threads the page polls (no SSE — quick tunnels buffer, ADR 0038). `--publish` points the vendored cf-pin gateway (ADR 0038) at the page: one PIN-gated link, install from any browser, same quick-tunnel caveats (429 cooldown, URL rotates on restart, ~10 min edge DNS). Cloudflare device pairing and the ADR 0037 tailnet claim button run the same lanes server-side and report into the log lanes. The page is **simple by default** with one advanced toggle (the flag lives in the spec, so the TUI gates identically): previous configs are listed at the top from `.install*.env` beside the env file, loading one flips the pass to update (the simple view's Update checkbox, mirrored by the same precedence rule in the TUI); Contabo/OpenRouter/NVIDIA/OpenCode claims open as in-page pop-overs served by the mounted claim hub at `/gateway/…` on the installer origin, each verifying the key at the provider before the atomic env write-back (ADR 0039 addendum, 2026-12-17); OpenRouter's claim needs no paste at all — its sign-in door runs a full OAuth PKCE round (OpenRouter's own login page, the approved key exchanged over `/{slug}/callback` and written back; the second CLI key is one more round), and NVIDIA/OpenCode name their measured minting gaps on the form (ADR 0038 addendum, 2026-12-18) — superseded the same day: every non-PKCE claim grew a sign-in door (ADR 0041) that takes a normal login and fetches the key itself, driven headless on the Codespace with the kiosk noVNC as the named human hand-off when a wall refuses replay. A published link's PIN session can lapse within seconds (upstream cloudflare/cloudflared#1752) and the edge answers an expired POST with a bare 401 — the page hides that too: fetch-routed submits, a sessionStorage draft, a PIN re-pass that opens in a small popup and replays the clicked action on the untouched page (popup-blocked falls back to the same-tab re-PIN), and a keepalive ping while the tab is open; the claim pop-over is ~90% of the viewport; `--host` named mode is the durable lane. `--bind 0.0.0.0 --allow-host H` opens the ADR 0040 Codespaces lane (the Codespace's own preview pattern is allowlisted automatically) and the Config section gained the **portable bundle**: Download bundle exports every `.install*.env` + sibling `*.ssh_ed25519*` key + (default) the state dir as one zip, optionally AES-256 with a typed password, served from a token-gated `GET /export.zip`; Upload & import unpacks it back (traversal entries refused, everything written 0600). Lane logs and the open claim dialog persist under the state dir, so a paused container reopens to the same page with a dead run marked "interrupted — rerun converges". `--check` verifies the vendored pin and gate addresses without serving |
| `uninstall --retain-data\|--destroy-data --confirm-file f` | Ledger-driven physical teardown — the ownership ledger (ADR 0006) is the sole uninstall authority. Always `--confirm-file`; never hand-remove volumes the ledger owns; ad-hoc CLI-created resources are invisible to it |
| `collect-state` | Pulls the remote state dir + wizard logs down for local inspection (default target `<env-stem>.collect/` beside the env file — same sidecar convention as the deploy key; upgrade snapshots excluded unless `--include-snapshots`). The pull-back carries the whole state dir — ledger, state docs, `ssh/`, and the `tailnet-keys/` lane (0600 kept); `install` and `proof` run it best-effort at the end of a successful pass |
| `tailscale-claim --env-file f [--check] [--force-mint] [--rotate-auth-key] [--renew]` | The tailnet claim lane (ADR 0037, optional `[claim]` extra + `playwright install chromium`, operator-side): opens Tailscale's own sign-in page in a wizard-owned browser, you sign in once, and the console's own API mints the wizard's least-privilege OAuth client (`dokploy-wizard`), repairs the policy so your advertised tags exist, sweeps stale device rows for the box hostname, and writes the pair (and optionally a reusable 90 d auth key) into the env file (0600, atomic). With a pair already in the env, `--check` verifies and repairs with no browser at all, and reports the auth key's remaining life. Keep the key alive with a monthly headless `--renew` on this machine — `tailscale-claim --env-file ./.install.env --renew` rotates only inside the `--renew-before-days` horizon (default 30), retires the wizard's own superseded rows, and leaves hand-minted keys alone |

The remote mirror covers the lifecycle directly —
`./bin/dokploy-wizard-remote {install, modify, upgrade, sync-identities,
uninstall, inspect-state, proof}` — plus the ops verbs
`{snapshot, verify-jail, security}` and the read-only `collect-state`
pull-back, with `upgrade --check` /
`--litellm|--casdoor <tag> --confirm-file` / `--refresh-pins [--age-days N]`
on the remote side too; `install` and `proof` collect state and logs
locally at the end of a successful pass.

The `security`, `verify-jail`, and report-lane trio is the box's own
security-monitoring stack — the operator's README for it (what the report
shows, the alert mail's red-list, how to reach the tailnet-only dashboard, and
the honest `security` transcript) is
**[security-monitoring.md](security-monitoring.md)**.

**The quiet machinery speaks by mail.** With `WIZARD_ALERT_EMAIL` set, a
digest-pin adoption (ADR 0032) sends one receipt line, and snapshot
failures (ADR 0034) plus the alert lane's own red/green transitions
(ADR 0033) arrive as edge-triggered `[ALERT]` / `[ALL CLEAR]` pairs —
nothing between transitions. All of it rides the shared-core relay
container via `docker exec <postfix> sendmail`: no new listener, no new
package, and failures land in syslog and state `mail.err` instead of
raising a wizard pass.

## State directory

The box's state dir (default `/root/dokploy-wizard/state` under the remote
helper; `--state-dir` locally) is the whole memory of the install:

| Artifact | Role |
|---|---|
| `raw-input.json` | The env values the converged pass ran on — the modify classifier compares against it (it is PII-bearing: host, emails, declared logins) |
| `desired-state.json` / `applied-state.json` / `plan.json` | The plan and its result |
| `ownership-ledger.json` | The sole uninstall authority (ADR 0006) |
| `host-cage.json` / `host-swap.json` / `host-ssh.json` | Outcomes of the three host convergence lanes, each with its rollback facts |
| `ssh/` | The deploy keypair (0600/0644) — mirrored beside your env file |
| `casdoor/` (seed, groups, coder-collaborators, identity reweld) | Door provisioning facts |
| `headscale/casdoor-ts-oauth-client.json` | The headscale OIDC client secret the wizard fully manages (0600) |
| `gitea-provisioner.json`, `filex-provisioner.json`, `filex-office-jwt.json`, `casdoor-clients.json`, `litellm-generated-keys.json`, `seaweedfs-generated-secrets.json`, `casdoor-provisioner.json`, `coder-wizard-token.json`, `litellm-image-pin.json`, `casdoor-image-pin.json` | Generated credentials and version pins — the pins outrank env on every later pass |
| `image-pins.json` | The ADR 0032 digest-pin roster: the running digest first observed for every wizard-managed image, registry-drift records, and the quiet-period adoption log the mail receipts quote |
| `tailnet-keys/<id>.key` | The ADR 0036 auth-key file lane (0600): join keys and the once-minted headscale preauth key — key-blind in the state doc by design, and `collect-state` brings them home |
| `idempotency.json`, `inspection-snapshot.json`, `self-check.json` | Proof-run records |

The report lane writes **outside** the state dir:
`/var/lib/dokploy-wizard/report/` is goaccess-generated static HTML
(ADR 0033) — regenerable at any time, safe to delete, served on `:8124` to
loopback and the tailnet only.

## Failure lanes

- **A run died at the Dokploy bootstrap health check** — remove the half-built
  bootstrap first (`docker service rm dokploy dokploy-postgres`, then `docker
  rm -f` the draining task containers and `docker volume rm dokploy
  dokploy-postgres`), or the surviving volume's old password crash-loops the
  reinstall while the wizard waits; a port-3000 preflight rejection means the
  old services were not fully removed.
- **Removing a `CODER_COLLABORATOR_PASSWORD_*` line raises the plan
  classifier** — the per-surface retire lane is owed (ADR 0008 addendum);
  delete the matching keys from the box's state `raw-input.json` and rerun.
- **A coder push dies on a registry timeout** (`registry.terraform.io`) —
  upstream flake, measured twice: rerun the same `modify --force-phase coder`
  once before investigating. A push that HANGS with no job logs is your
  template's HCL, not the network: a parse failure becomes a silent init
  stall. Pre-gate with the pinned binary — `terraform init && terraform
  validate` on the uploaded dir costs seconds. A version whose import was
  canceled is burned (no delete verb at the pin): changing template content
  re-pushes, and the wizard fails loudly rather than no-op'ing (ADR 0019
  tombstone addendum).
- **Your operator IP vanishes from SSH** mid-session — the sshd jail is alive
  (the cage ships fail2ban); the ban expires, or wait it out from the VPS
  console. Retrying a transient connect error once is safe; the wizard is
  convergent.
- **Reinstalling the box through the provider API** — pre-register the deploy
  public key (env-stem `.ssh_ed25519.pub`) as a Contabo ssh-key secret and pass
  its id plus a password secret id to the reinstall action; a password-only
  reinstall can lock you out when the first pass fails after the key lane
  disables password login (ADR 0030 addendum). The API lane wants the Keycloak
  token URL with a Go-http-client UA, v1 paths, and an `x-request-id` header
  on actions; `423 Locked` means another VPS action is in flight — retry.
- **A workspace stuck in `stopping` with a log-less running job** — restart
  the coder server container (ADR 0019's stop-wedge ladder); do NOT
  `docker rm -f` the workspace container, that strands the handshake.
