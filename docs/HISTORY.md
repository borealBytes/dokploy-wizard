# History

The repo's memory, in one place. Everything else in this tree describes the
box as it is; this page narrates how it got here, and every claim points at
the [ADR](decisions/README.md) or commit carrying the reasoning and the
dated receipts (doctrine: [ADR 0031](decisions/0031-docs-current-state-doctrine.md)).

## Era one — bootstrap, and a production first tenant (2026-04 → 2026-11)

The installer's bones were laid in April 2026: Dokploy as the control plane
(ADR 0001), a shared core instead of per-pack infrastructure (ADR 0003),
pin-by-digest with gated upgrades (ADR 0005), the ownership ledger as the
sole uninstall authority (ADR 0006), convergence-first `modify` with
`--force-phase` (ADR 0007), and one stack password for humans (ADR 0009).
The first packs arrived with the shape they still have: one Coder template
with a stable workspace name (ADR 0004), Gitea private by default (ADR 0013),
model autosync by name (ADR 0011), per-workspace LiteLLM keys (ADR 0010).
The proof culture predates the casdoor ladder — plans of record and merges
that ride box proof are themselves an ADR (ADR 0014), and the demo user is a
declared lifecycle fixture (ADR 0015).

The first public edge was a Cloudflare Tunnel (ADR 0002): the box stayed
HTTPS-only with an outbound-only connector, and an optional Access OTP gate
fronted the panel. The first production box (openmerge.me) ran that era's
pack set — Nextcloud and OpenClaw among them — and is frozen there (ADR 0025
froze it when the reference box became the proving ground).

## Era two — the door (2026-11-18 →)

Casdoor joined Shared Core as the identity provider every pack federates
against (ADR 0020, ladder rungs D+E), with declared collaborator passwords
(ADR 0016), one-ID lanes across every surface (ADR 0008), LiteLLM keys that
carry the full person tuple (ADR 0017), `~/private` for everyone and
`~/shared` by opt-in (ADR 0018), and a baked toolchain with click-through
tiles (ADR 0019). The federation rollout and the roster pivot (ADR 0021)
moved the roster's center of gravity from Coder to the door; the
groups-claim contract (ADR 0020 correction 15) made member lists the access
list.

Mid-ladder, the edge itself changed: ADR 0029 (2026-12-13) superseded the
tunnel ADR. Cloudflare became DNS-only — grey A records, a zone wildcard, and
the mail TXT trio; Traefik on the box mints its own Let's Encrypt
certificates; and the perimeter the proxy used to provide is now a host cage
of UFW, DOCKER-USER rules, and fail2ban jails (closing ADR 0023's pending
clause). The Access OTP lane and the tunnel module were swept in the same
decision's B6; the cf-CLI device flow became the tokenless bootstrap (B5).
The staging-to-production certificate flip shipped 2026-12-14 with seven
measured fixes at ADR 0029's addendum.

Also in this era: CLI-first doctrine. The official dokploy CLI became the
operator verification lane (ADR 0026), then the wizard's own post-bootstrap
transport (ADR 0027), with REST surviving only at bootstrap and at measured
flag-shape gaps. Casdoor's exception stands — its image ships no CLI; the
2026-12-14 request to add an installer throttle there was retracted the same
day when the product's own 3-strike lockout was measured (ADR 0020 addendum).

## Era three — convergence lanes (2026-12-12 →)

Three host layers now converge on every real pass, each with its brake:
the host cage (ADR 0029), `/swapfile` sized to a percentage of RAM (ADR 0028),
and root SSH — the box issues its own ed25519 deploy keypair, loopback
self-tests the flip, re-verifies over the WAN before committing, and rolls
back if the door would close (ADR 0030). After convergence the deploy key
lives beside the env file and `--password` becomes optional.
[docs/deployment.md](deployment.md) carries the current mechanics.

The era's first from-zero box proof (2026-12-16) ran the reference box's
reinstalled twin through the TUI's Run screen — 57 live-captured frames,
~22-minute cold install to a healthy roster — and collected the fresh-host
bugs a leftover-laden dev box can no longer show: cage-parent creation (ADR
0033), the Moodle first-boot source race, and the failed-pass key gap (ADR
0030). See the ADR 0035 addendum.

The same box went from zero again that night, this time as the first real
two-tailnet env (ADR 0036) driven by the new claim lane (ADR 0037): the
tailscale phase took five stacked layers to land — a DROP-default FORWARD
chain, a namespace without DNS, an unmasqueraded link-local transit,
tailscaled's refusal of 169.254/16 interfaces, and headscale's implicit
1 h preauth expiry (all pinned in the ADR 0036 addenda) — and behind it
the full pack set finally shipped: Matrix, DocuSeal, FileX, Gitea, and
Coder with karl seeded. The front door's fresh-box first flip then ate its
own token on the same-pass weld; the documented one-pass recovery closed
the loop with the token alive behind the welded door (ADR 0020 addendum).

The next morning closed ADR 0036's two open items on that same box, and the
box paid for the proof: the netns live-health probe caught a namespace lane
deliberately stopped mid-pass and the modify resumed at `tailscale` and
healed it, and the now posture-aware cage probe found — on a plain noop
modify — the veth allow that the old early-return had never applied. The
lane's stale on-disk setup script (one revision behind its own live plumbing)
re-rendered in the same pass, and the deny guard that had been matching a
listing `ufw` never prints now matches the shape the box actually shows. The
last ⚠️ followed the same evening: `ENABLE_SSH` now converges on live lanes —
a registered node takes a prefs-only re-`up` (box-measured: no re-auth, node
never blinked), the flag is always named explicitly because `up` refuses
otherwise, and a control-plane net yields its `:22` DNAT to the node's own
SSH server while the toggle stands. What the wizard cannot mint is now named
instead of hidden — and then minted: the same session landed the headscale
policy lane (pack env `HEADSCALE_POLICY_MODE=database`, the wizard's own
policy document pushed over the distroless CLI's `policy check`/`set`,
compare-first so a settled net is a skip, measured v2 ssh schema stricter
than the docs suggest). One proof stays named: a session check needs a human
device in the net — and that proof has since run headlessly: a human user
and its registered device still compile zero netmap rules, reproducing
headscale issue #3149 at the pin, so the session check waits on headscale's
netmap path, not on an operator's browser (ADR 0036 investigation addendum).
The policy lane then took its customization knobs on the same model the lane was
built on: `TAILNET_<ID>_SSH_USERS` decides who the ssh rule admits, and
`TAILNET_<ID>_POLICY_JSON` hands the lane a hand-written document it still
compares, checks, sets, and re-asserts — content override, not ownership
handover. The same evening the last ADR 0037 follow-up closed as code: `contabo-claim` — operator-side, no browser (Contabo
cannot mint its own API credentials, the measured reason the lane starts after
the panel click): one `get instances` proves the four-key set and pins
CONTABO_INSTANCE_ID by the provider's own IP-match, user-installed cntb and no
sudo anywhere in the pass. The same day the anonymous-tunnel half of the
ADR 0037 v2 backlog landed as the claim gateway (ADR 0038): the wizard
publishes a loopback hub through `borealBytes/cf-pin` — vendored
checksum-pinned, not reimplemented — one PIN-gated link per provider, human
fills the form from any browser, wizard drives the product API from there.
Contabo wired first and measured better than its own panel: Keycloak password
grant, `PUT /v1/users/client/secret` rotation, `POST /v1/users` invites whose
password Contabo emails itself. The OpenRouter, NVIDIA developer portal, and
OpenCode lanes followed as promised — same-day registrations of the ADR 0039
web pass, each verifying the key against the provider's own endpoint before
any write. The gateway earned a second tenant the same week: the web
installer (ADR 0039) — the TUI's options moved into data (`SCREEN_SPECS`),
the Textual screens now build their widgets from that data and a stdlib-only
browser page is generated from it, with an AST-scanned bidirectional parity
test making "one-to-one with the TUI" a rule instead of a promise; the same
PIN-gated publish lane carries it, and the parity pass quietly repaired ADR
0036's broken carry promise (the row widgets had been dropping the unrendered
policy knobs on every re-save). The first live drive of the page came back as
a UX spec and the same day shipped it (ADR 0039 addendum): a simple view by
default with one advanced toggle, a config-profiles dropdown over the
operator's own `.install*.env` files, the Update checkbox in place of the
verb radio, defaults-first pack order with the day-one set on by default,
in-page claim pop-overs on the installer's own origin, and the pairing
observer taught the cf CLI's real code-line shape. The first click through the
published page then hit an upstream bug instead of our lane: the protected
quick tunnel expires its PIN session within seconds and answers an expired
POST with a bare 401, no re-PIN redirect (cloudflare/cloudflared#1752) — the
page now absorbs that bounce itself with fetch-routed submits, a
sessionStorage draft, and a re-PIN that opens in a small popup, posts back,
and replays the clicked action on the untouched page (ADR 0038/0039 same-day
addenda; the pop-over itself grew to a ~90% screen).

The same session cut the gate out of the entry lane entirely (ADR 0040):
`.devcontainer/` turns a fork's Codespace into the installer — uv syncs the
branch, `web --port 8765 --bind 0.0.0.0` serves it, and the **private**
forwarded port authenticates as the operator's GitHub login, so the preview
tab opens to a working page with no PIN email and no #1752 bounce (a kiosk
sibling adds desktop-lite + `chromium --kiosk`, its noVNC riding the same
platform gate). A `postAttachCommand` script re-applies the clean-room
layout on every attach — hidden by one click, never locked. Because a
codespace is designed to die, the durable artifact became the feature: the
**portable bundle** — every `.install*.env`, its sibling deploy keys, and by
default the whole state dir in one optional-AES-256 zip
(`dokploy-wizard-bundle/1`, pyzipper, the documented carve-out from
page-generation-stdlib), with zip-slip refusal and 0600 writes, exported and
imported in both UIs. Lane logs and the open dialog now persist under the
state dir, so a pause mid-run reopens to the story with a dead lane marked
"interrupted — rerun converges" instead of amnesia. The import lane forced
the pass's real bug into the open: the page's fetch submits are multipart,
`do_POST` only ever ran `parse_qs`, and every browser click since the fetch
pass had been dying at the token gate with a 403 no urlencoded test client
could reproduce — now parsed, and regression-pinned.

The claim lanes then lived one short, instructive era (ADR 0041/0042,
2026-12-18/19): sign-in DOORS — the form asks for a portal login and the
wizard replays it headlessly to fetch the key from the session — and, when
Contabo's Cloudflare wall refused a headless datacenter IP, a whole desktop
in the codespace (Hyprland + wayvnc/noVNC, booted through five obituaries to
a confirmed seat). The machinery closed every mechanical failure; the era
still died on its precondition — every drive needed the operator's real
portal password, and the audience that wizard serves trusts a copied key the
verifier can prove far more easily than a password it must entrust. ADR 0043
rolled the doors and the desktops back the next day (both park test-pinned,
one file-move from reviving; the boot forensics and the install-lock stay as
doctrine). Claims are paste fields carrying numbered beginner walkthroughs —
single-source copy rendered identically by the web form, its in-page mount,
and the TUI modal, with optional redacted screenshots on a PNG-only guarded
asset lane — plus the hand-offs the providers designed: OpenRouter's OAuth
PKCE, Cloudflare device pairing, the tailnet claim.

## The pack graveyard

- **OpenClaw, Nexa, Telly, My Farm Advisor, SurfSense** — retired in
  `c105e03` (2026-11-17).
- **Nextcloud + its OnlyOffice sidecar** — retired in `4770091`
  (2026-11-19); FileX on owned SeaweedFS had replaced the file story (ADR 0012).
  Note the live ONLYOFFICE on `office.<root-domain>` is FileX's editing
  sidecar, unrelated to the retired Nextcloud one.
- Ledger cleanup survives every retirement: uninstall still sheds
  `nextcloud_service` / `nextcloud_volume` rows for older boxes that ran them
  (ADR 0006).
- **The `cloudflared` connector service** — swept by ADR 0029 B6: uninstall
  drains the tunnel and removes the service.
- **The Access OTP lane** — retired by ADR 0029; `CLOUDFLARE_ACCESS_OTP_EMAILS`
  is a legacy field whose only job is to trigger the teardown sweep, and the
  `cloudflare_access` phase is now always-applicable teardown.

## Open ledger — what is owed, and where it is tracked

- **Dokploy behind the door** — needs a machine-auth control path before the
  panel's local form can hide (ADR 0020). Until then local auth is doctrine:
  the door needs an anchor that is not the door.
- **Public S3 re-exposure** — once there is an identity story.
- **`*.coder.<root-domain>` as the app-host default** — CLOSED 2026-12-17:
  the fee-free off-tunnel TLS shipped with ADR 0029 and the default flipped
  (ADR 0029 addendum) — workspace apps ride `*.coder.<root>`; the old
  zone-wide shape stays one env key away
  (`CODER_WILDCARD_SUBDOMAIN=*`).
- **Whole-box backup** — the provider-snapshot lane landed and went LIVE
  2026-12-15 (ADR 0034, first snapshot taken on the reference box): whole-VM,
  same-datacenter rollback points on the box's own
  schedule, using the provider's free manual snapshot slots (Contabo
  first, provider-swappable by protocol). Still owed: the **offsite
  object-storage rsync lane** — snapshots defend against bad changes, not
  against datacenter death.
- **Retiring an identity** — per-surface retire verbs, ledger-first order
  (ADR 0008 addendum, 2026-12-14). Until it lands, removing a
  `CODER_COLLABORATOR_PASSWORD_*` line raises a plan-classifier error; the
  measured workaround is to delete the matching keys from the box's state
  `raw-input.json` (done on the reference box 2026-12-14).
- **Provider walkthrough screenshots** — the ADR 0043 asset lane and
  `Step.image` are test-pinned; the captures themselves are owed: one
  session against real accounts (build.nvidia.com, openrouter.ai/keys,
  app.opencode.ai, the Contabo panel), each frame through the studio's
  character-precise redaction before it commits — PII never ships.
- **The front door's remaining box measurements** — the §H ledger in
  [`docs/plans/casdoor-front-door-workspec.md`](plans/casdoor-front-door-workspec.md).
