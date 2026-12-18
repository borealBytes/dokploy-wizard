# ADR 0037 — Tailnet claim-and-configure lane (sign in once, the wizard mints its own credential)

Date: 2026-12-16
Status: Accepted (box proof rides the 0036 flip)

## Context

ADR 0036 made the box a first-class member of one or more tailnets, but the
operator still had to hand-mint every credential in the admin console: a
reusable tagged auth key, and (for the tag to be registrable at all) a
`tagOwners` policy edit buried in the ACL editor. Measured on the reference
box the same day: registration refused with `requested tags [tag:dokploy]
are invalid or not permitted` — the tag did not exist in the policy, and the
policy needs an API credential to fix, and the API credential needs the
console, and the console needs a human with an OTP. The Cloudflare lane had
already answered the same friction with a device flow (ADR 0029 B5): one
consent click, wizard keeps the token. Tailscale has **no device flow** for
its API — OAuth clients are client-credentials-only (kb/1215, revalidated
2026-12-16) — so the equivalent lane had to be built from what the console
itself uses.

## Decision

**`dokploy-wizard tailscale-claim` (CLI) and the row-level "Claim &
configure (browser)…" button (TUI, ADR 0035 network screen) implement one
lane:** the operator signs in ONCE through Tailscale's own login page in a
local, wizard-owned browser window (IdP/OTP/passkey stay between the human
and Tailscale); the wizard then drives the ADMIN CONSOLE'S OWN cookie API
from inside that page to (1) mint a bootstrap `policy_file` client,
(2) repair the policy so the advertised tags exist, (3) mint the real
`dokploy-wizard` OAuth client (`devices:core`, `auth_keys`, `policy_file`,
`tailnets:read`, tag-scoped to the wizard's own tags), (4) retire the
bootstrap client, (5) sweep stale device rows claiming the box hostname,
(6) optionally mint a reusable (90 d, preauthorized, tagged) auth key, and
(7) write `TAILSCALE_OAUTH_CLIENT_ID`/`TAILSCALE_OAUTH_CLIENT_SECRET` (plus
the row's `…_AUTH_KEY`) into the env file, 0600, atomically.

Reuse beats re-mint: if the env already carries the pair (typed in the TUI,
in the env file, or left by a previous claim) the browser never opens —
`--check` verifies and repairs policy drift with the stored pair. This is
the same "reuse existing user if username/pass in .env" posture the Contabo
snapshot lane gets for free; a `contabo-claim` over the same plumbing is the
next slice.

**The operator pair NEVER lives on the box.** The remote helper scrubs
`OPERATOR_ONLY_ENV_KEYS` from the env copy it uploads
(`remote_transport._scrub_env_file`), the state strip keeps them out of
`raw-input.json` (`cli._EPHEMERAL_RAW_ENV_STATE_KEYS`), and the lifecycle
diff ignores them (`_OPS_LANE_ENV_KEYS`) — so a box never sees, stores, or
plans on a credential only the operator's machine needs. The box keeps
using the auth key, which is the one secret with box-side business.

**Playwright is an operator-side optional extra — `[claim]` — never a box
dependency.** The core wheel, the remote bundle, and the host-prereq lane
stay as they were (the box still installs only the `tailscale` binary); the
claim module lazy-imports Playwright and degrades with the install hint the
same way the `tui` extra does. Chromium itself arrives via
`playwright install chromium` on the operator machine. For headless
deployments (the Codespaces path), the follow-up plan (v2, §Consequences)
is to serve the sign-in window through a noVNC view behind an anonymous
`cloudflared` quick tunnel — one URL, any IdP, nothing installed on any
account — and/or a GitHub-token bridge (the codespace's `gh` session can
complete Tailscale's GitHub web authorize without any browser at all, via
the API authorize shortcut).

### Disclosure (the anti-phishing posture, verbatim in the TUI panel)

A scripted browser that captures your login LOOKS like a phishing kit if
you look at it wrong, so the lane states its contract before opening the
window and the code enforces it:

- the browser starts at `login.tailscale.com` and the lane refuses to
  navigate the sign-in step off `PINNED_ORIGINS`
  (`login.tailscale.com`, `console.tailscale.com`, `api.tailscale.com`);
- the wizard reads no form fields — it waits for the console's own session
  and then asks the console's own API, with the browser's own cookies, to
  create the client;
- the one artifact that leaves the browser is a named, least-privilege,
  tailnet-owned OAuth client — visible under Settings → Trust credentials
  and revocable in two clicks, which degrades the wizard, never the net;
- cookies and profile live in `~/.dokploy-wizard/` (0700) on the operator
  machine; nothing is uploaded anywhere except direct calls to the pinned
  origins from this machine; the secret is written to the env file (0600)
  and never printed — receipts show shapes only;
- the client id is disclosure enough to correlate the console entry:
  every claim names it in the receipt.

## Measured facts (this is where the truth lives)

All of this was taken live on 2026-12-16 against the new
`console.tailscale.com` control plane (tailnet on the new POLICY FILE —
grants syntax; the classic `tagMaps` shape is legacy):

- **OAuth token exchange is form-encoded** and the `client_secret` is the
  FULL `tskey-client-…` string: `POST /api/v2/oauth/token`, body
  `client_id=<keyId>&client_secret=<full key>` → `{access_token,
  expires_in:3600}`. The trailing segment alone answers 401 `API token
  invalid`; Basic auth answers the same. Access tokens expire after 1 h and
  the API says so misleadingly (`API token invalid`, not expired).
- **Policy replacement is POST, not PATCH/PUT**: `POST /api/v2/tailnet/-/acl`
  (whole policy JSON) answers 200; PATCH and PUT answer 405
  `method_not_allowed`. `GET /api/v2/tailnet/-/acl` returns the policy
  DOCUMENT itself (top-level `grants`/`ssh`/`tagOwners`/`nodeAttrs`), not an
  envelope.
- **Auth-key mint nests under `capabilities.devices.create`**
  (`reusable`, `ephemeral`, `preauthorized`, `tags`) + top-level
  `expirySeconds`; one level shallower answers 400 `exactly one capability
  scope must be populated`. Max practical expiry 90 d — "you cannot generate
  long-lived auth keys" (kb/1215), so the lane mints 90 d and `tailscale-claim
  --rotate-auth-key` is the renewal verb.
- **A devices-write OAuth client must declare tags that ALREADY EXIST** —
  creating one pre-tag answers `requested tags [...] are invalid or not
  permitted`, the same refusal box registration gets. Hence bootstrap →
  repair → real client. Clients without devices-write accept `tags: []`.
- **Scope vocabulary (from the console's own wizard bundle,
  `trust-credentials-wizard-*.js`)**: bare name = read+write, `:read` =
  read-only — `devices:core`, `devices:posture_attributes`,
  `devices:routes`, `device_invites`, `auth_keys`, `api_access_tokens`,
  `oauth_keys`, `policy_file`, `dns`, `users`, `tailnets`, `services`,
  `oauth_apps`, `webhooks`, `log_streaming`, `all`. `devices:write`,
  `policy`, `keys` do NOT exist (measured 400s; the old console-era
  display strings `devices:write`/`policy:write` are display-only).
- **The v2 `/devices/{id}` route family is dead on this control plane** —
  numeric id, `nodeId`, FQDN, and IP all answer bare `404 page not found`
  while `GET /devices` lists happily. The console removes devices with
  `DELETE /admin/api/public/device/<numericId>` (cookie lane — extracted
  from `machines-*.js`: `` r.delete(`/public/device/${t.id}`) ``). Ghost
  cleanup therefore belongs to the CLAIM moment, never to a later bearer
  run. (Verified: three offline `openmerge*` rows deleted this way, 200s.)
- **Console cookie API enforces `Sec-Fetch-Site`**: fetches must run inside
  the page context (`page.evaluate`), and the FIRST call after a fresh
  navigation can answer 400 `Sec-Fetch-Site header is empty` — one retry
  lands. Requests issued from the Node side of Playwright (not in-page)
  answer the same 400 and are the wrong lane.
- **Login persistence is the whole trick**: a persistent profile at
  `~/.dokploy-wizard/playwright-tailscale` means the SECOND claim onward
  signs in silently (measured: GitHub web session → zero clicks, straight
  to the trust-credentials page).
- **The daemon's cached `Self` lies after logout** (box, same day): a
  NeedsLogin daemon keeps answering `tailscale status --json` with the old
  `Self.HostName`; the ADR-0036 adoption guard read that residue as an
  unowned live node and deadlocked the re-registration ("Refusing to adopt
  existing unowned Tailscale node 'openmerge'" fired even AFTER the tailnet
  rows were deleted, because the ghost the guard saw was local).
  `find_node_by_name` now requires `online` — an offline cached Self is
  exactly what the re-claim lane re-authenticates (regression test:
  `test_find_node_by_name_ignores_offline_cached_self`).
- **Uninstall's `tailscale logout` is the clean-slate gate** (carried from
  the 0036 addendum): after it the SaaS row is gone and the next install
  registers fresh — the lane's own auth key (created via `--rotate-auth-key`
  or by hand) stays valid across the whole loop.

## Consequences

- The from-zero story closes: a Codespace user forks, runs the TUI, and the
  worst case for the tailnet step is ONE browser sign-in, not a console
  scavenger hunt; the paste lane remains for those who prefer it.
- New env pair (operator-only, scrubbed from the box bundle, state-stripped,
  plan-neutral): `TAILSCALE_OAUTH_CLIENT_ID`, `TAILSCALE_OAUTH_CLIENT_SECRET`.
- New optional extra `[claim]` (`playwright>=1.48`, `playwright install
  chromium`); `cloudflared` remains an opt-in operator binary for the
  headless sign-in view (v2), fetched pinned-by-checksum, never required.
- `OPERATOR_ONLY_ENV_KEYS` (new `dokploy_wizard/operator_keys.py`) is the
  single scrub list; future vendor pairs (Contabo panel credentials for
  `contabo-claim`) join it and get box-scrub, state-strip, and plan-neutral
  treatment for free.
- v2 follow-ups (this ADR owes them, nothing blocks on them): headless
  Codespaces sign-in (Xvfb+noVNC or the GitHub-token bridge) behind the
  anonymous Cloudflare quick tunnel; the `contabo-claim` lane (landed
  the same day as the plain-API half — see the contabo-claim addendum); a
  `tailscale-claim --renew` cron note (90 d keys; the pin-timer era already
  shows the shape); the ADR 0036 box-proof flip rides the same pass.

## References

- ADR 0029 B5 (Cloudflare device flow — the UX bar), ADR 0035 (the TUI host
  screen), ADR 0036 (the tailnet model this lane serves; its adoption-guard
  fix is folded in above).
- kb/1215 (OAuth clients, revalidated), trust-credentials scopes (the
  vocabulary the console ships), `tailscale status --json` (Self residue,
  measured).
- Coverage: `tests/unit/test_tailscale_claim.py` — the lane's core (exchange
  shapes, bootstrap→repair→retire, reuse beats re-mint) and the CLI verb
  (pair + per-row key-field writes for both env formats, secret-free
  receipt, unknown-`--net-id` refusal naming the rows).

## Addendum 2026-12-16 (live proof, same day)

The lane ran end to end against the reference tailnet, fully HEADLESS (no
X for the OpenCode server session — the `_has_display()` probe selected the
headless shell and the GitHub web session re-logged in silently):
bootstrap mint → policy verify (nothing to add) → full client mint
(`k…CNTRL`, receipt names it) → bootstrap retire → reusable 90 d key mint →
env rewrite (0600, atomic). The `--check` reuse path then verified the
FRESH pair without ever opening a window, and the superseded hand-minted
client retired over the same cookie lane from a two-line operator script.

One pitfall earned the right to be recorded:
`launch_persistent_context` answers `Opening in existing browser session`
when any other Chromium (including the standalone `playwright cli` daemon
era) still holds the profile directory — the lane surfaces the raw error
today; v2 polishes it into a named refusal with the kill hint.

## Addendum 2026-12-17 (the pitfall became a named refusal)

The handoff is no longer a raw driver error. Before Playwright starts, the lane
reads Chromium's own ownership marker — the profile's `SingletonLock` symlink,
whose target is `<hostname>-<pid>` — and refuses by name when that pid is
alive: the message carries the pid, the holder's own argv[0], and the remedy
(close it, or `rm -f …/SingletonLock`). The two benign cases stay silent: a
dead owner (a stale lock, which Chromium steals anyway) and a recycled pid
whose cmdline never mentioned this profile. On a host without `/proc` the probe
can only prove liveness and refuses on that — one honest refusal costs less
than a window handed to the operator's daily browser. Regressions:
`tests/unit/test_tailscale_claim.py` (foreign holder, stale lock, recycled pid,
no-`/proc` live owner, and the no-lock normal case).

## Addendum 2026-12-17 (the owed `--renew` lane lands)

The third v2 follow-up — the renew cron note for 90 d keys — is closed as
code, not prose: `tailscale-claim --renew [--renew-before-days N]` is a fully
headless rotation lane (no browser, no Playwright, the env pair alone), and the
`--check` path now always reports key health.

Measured against the reference tailnet with the wizard's own client
(2026-12-17, live probe + one real rotation):

- `GET /api/v2/tailnet/-/keys` answers `{"keys": […]}`; every row carries
  `id`, `description`, `created`, `expires`, `capabilities` — and **no secret
  and no key prefix**. A stored key therefore cannot be matched to its own row
  by its text, which is why rotation retires by **description + id**, and only
  rows carrying the lane's own description (`dokploy-wizard`): an operator's
  hand-minted key is theirs to keep.
- `POST` answers the created row **including** `id` and the one-time `key`
  (the secret rides exactly once); `DELETE /api/v2/tailnet/-/keys/<id>`
  answers 200 with an empty body, and the lane treats a 404 as already-retired.
- No new env key: the row id is deliberately *not* persisted
  (`TAILNET_<ID>_AUTH_KEY_ID` would be an unsupported modify key and trip the
  classifier guard for a field nothing else reads). The roster is the source
  of truth; a row the lane cannot read is a key it cannot vouch for, so an
  unreadable or unparseable expiry reads as **due** — the safe direction for
  the credential the box signs in with. A roster that dies between the mint
  and the retire sweep is a note, not a failure: the fresh key is what the
  pass was for.

The cron shape (the ADR's owed note, now with an implementation): run
monthly — comfortably inside the 30-day renewal horizon — on the **operator**
machine (the pair never touches the box, so this is not a box timer):

```cron
@monthly dokploy-wizard tailscale-claim --env-file ./.install.env --renew
```

`--renew` rotates only when less than `--renew-before-days` (default 30) of
life remains, so the line is idempotent: a no-op pass prints
`renew not due: auth key: 80 d 0 h left…` — a silent no-op on a monthly
schedule would read like a broken timer. `--rotate-auth-key` stays the
unconditional "rotate now" verb.

Live proof the same day, in order: `--check` printed the health line
(`89 d 18 h left across 1 wizard row(s)`) with no secret anywhere in the
receipt; `--renew` answered `renew not due` without a single POST; a real
`--rotate-auth-key` minted a fresh 90 d key (expiry on the receipt, key into
the env file at 0600) and retired the superseded wizard row — roster back to
exactly one wizard row. Regressions: `tests/unit/test_tailscale_claim.py`
(renew-due rotation + retire, healthy-key no-op with the why-note, foreign
rows untouched, unreadable roster as note-not-crash, secret-free health
receipt, tolerant roster parsing).

## Addendum 2026-12-17 (the owed `contabo-claim` lane lands — as the plain half)

The v2 follow-up list named a `contabo-claim` lane. It is now code, and the
first measured fact reshaped what the word "claim" can mean there: **Contabo
cannot mint its own API credentials.** They exist only because a human pressed
"Add API key" in the panel, and the IAM client rejects client_credentials for
minting (ADR 0034's measured credential shape), so there is no browser-mint
parity with Tailscale to build. What the lane takes off the operator instead
is everything *after* the panel click:

- `dokploy-wizard contabo-claim --env-file f [--check]` — operator-side, no
  browser, no Playwright: it verifies the four `CONTABO_API_*` values actually
  authenticate (one `cntb -o json get instances` doubles as auth probe and
  inventory read), resolves `VPS_HOST` against the account's rows (primary
  IPv4 or any additional IP), and writes `CONTABO_INSTANCE_ID` into the env
  file with the shared atomic 0600 writer. The discovery is the provider's own
  IP-match — extracted to `parse_instance_rows`/`match_instance_by_ip` so the
  claim receipt and the lazy snapshot-time discovery can never disagree.
- A pin already present is **verified, not re-derived**: found in the
  inventory → reported confirmed; absent → a note, the pin left untouched
  (the pin exists precisely for boxes whose IP is not in the rows).
- Unlike the Tailscale pair, these credentials ride to the box — the snapshot
  timer runs there (ADR 0034) — so nothing joins `OPERATOR_ONLY_ENV_KEYS`;
  the pin is a plain env key the next upload carries. The one operator-side
  difference is the binary: `install_cntb` gained a `target` parameter and the
  lane resolves an on-pin `cntb` (system path first, then `~/.local/bin`) or
  checksum-installs the user-owned copy — claiming must not demand sudo, and
  a stale system copy off the pin is named, not overwritten.
- Still backlog: the panel click itself (a Playwright lane at my.contabo.com
  could mint the sub-user + secret; it waits on the same headless sign-in
  polish as the Tailscale v2 note).

Regressions: `tests/unit/test_contabo_claim.py` (IP-match incl. additional
ips, pin verified/kept, missing-key and missing-selector named refusals,
ambiguity listing the inventory not the password, scrubbed probe failure,
garbage payload, the three binary-resolution paths, and both CLI verbs).
Live proof against the reference account the same day: `--check` verified the
panel-minted set and printed the box's row without touching the env file; the
writing pass pinned `CONTABO_INSTANCE_ID` (0600) — the snapshot lane's
optional pin became an explicit one.

Measured row shape (cntb v1.7, reference account, 2026-12-17): a
`get instances` row carries the region as `region` (code) + `regionName`
(label) + `dataCenter`, and the primary IPv4 **twice** — top-level `ipv4` and
`ipConfig.v4.ip`. The parser reads both IP fields and all region aliases; the
official model's `regionLocation`/`regionCode` survive as read-aliases only.
The live pass then ran all three paths in order: `--check` verified the
panel-minted set and printed the box's row without touching the file; the
write pass pinned `CONTABO_INSTANCE_ID` (0600, region on the receipt); a
second run answered `already pinned (and confirmed in the inventory)` —
verify, never re-derive.

## Addendum 2026-12-17 — the anonymous quick-tunnel backlog is ADR 0038

The two v2 items that assumed an anonymous Cloudflare quick tunnel — the
Contabo panel click and the GitHub/Codespaces headless sign-in — no longer
wait on browser polish. The claim gateway (ADR 0038) publishes a local
claim hub over the PIN gate via the vendored `cf-pin`, and the Contabo lane
proved to be better than its own panel: the credentials ride the **public
API** (Keycloak password grant, `PUT /v1/users/client/secret` rotation,
`POST /v1/users` invites whose secrets Contabo emails itself). No
Playwright at my.contabo.com is owed anymore — the human half is a form
over the gate, the machine half is HTTP. The GitHub/Codespaces item stays
open and should first consider GitHub's own device pairing (the tunnel may
not be needed at all). The OpenRouter, NVIDIA developer portal, and
OpenCode lanes named during the same design pass are `ProviderFlow`
registrations against the shipped gateway.

## Addendum (2026-12-18) — the owed headless-Codespaces sign-in, paid by ADR 0041

The `v2 owed` line ("headless Codespaces sign-in — noVNC quick tunnel /
GitHub-token bridge") is answered from the Codespace side: ADR 0041 moves
Playwright INTO the Codespace (where the hub actually serves), extracts this
lane's profile-lock discipline into the shared `browser_profile` module
(`console_browser` now imports it — the named-refusal contract is unchanged),
and ships the noVNC kiosk as the documented human hand-off rather than a
token bridge. A `tailscale-claim` fully silent inside a Codespace still wants
a GitHub session bridge — that remains owed — but every claim door that ships
today drives headless there with the operator's login typed into OUR form.
