# 0038 — Claim gateway: PIN-gated anonymous tunnels via vendored cf-pin, one link per provider

Date: 2026-12-17
Status: Accepted

## Context

Several control planes hand out their credentials only through a **browser
login** — there is no device-pair endpoint, no API token can bootstrap
itself. ADR 0037's v2 backlog named two of them (Contabo's panel click for
API credentials + a sub-user; headless GitHub/Codespaces sign-in for the
tailnet claim's v2), and the operator named three more the same shape
should cover: **OpenRouter**, **NVIDIA's developer portal**, and
**OpenCode** (auto-create the id on first login). Cloudflare itself is *not*
one of them — it has device pairing, and ADR 0029's B5 lane already rides
it.

The wanted flow, in the operator's words: hand a person a link to an
anonymous Cloudflare tunnel; they log in there the way the local Playwright
lane does, but from *their* browser on *their* device; the wizard waits
headlessly for that half and then drives the rest. One tunnel reused, a
different link path per provider.

`borealBytes/cf-pin` is the tool for the first half: it publishes a local
origin on a random `*.trycloudflare.com` URL gated by **email + one-time
PIN** through Cloudflare Access — no Cloudflare account needed in quick
mode, no inbound port, stdlib-only Python 3.9+. It was written for exactly
this job, and the doctrine for a dependency you've spent effort making
right is: **use the tool, don't reimplement the tool.**

## Decision

**Vendored, checksum-pinned dependency.**
`vendor/cf-pin/` holds the upstream script, its installer, the skill docs,
and the Apache-2.0 `LICENSE`, frozen at commit
`2c9db97dcb6f5c4b71cf8eea1483e5f461b279b4` (v1.0.0). `PIN.json` records
each file's sha256 *and* the upstream git-blob id (two independent hash
algorithms), and `test_vendored_cf_pin_matches_pin_json` fails the suite on
drift. Not pip (upstream publishes no package), not a submodule (the remote
bundle tars the working tree and a shallow CI clone would not): the
tested-bytes-are-the-shipped-bytes rule the `cntb` lane already enforces,
applied to tracked files. Refresh procedure: `vendor/cf-pin/README.md`.
The script runs as `python3 vendor/cf-pin/cf-pin …` (stdlib, no exec-bit
or PATH dependency); `DOKPLOY_WIZARD_CFPIN` overrides for anyone who
maintains their own checkout.

**One tunnel, one hub, N links.** cf-pin publishes exactly one origin, so
the multi-provider story is a routing decision made *here*: the claim hub
(`claim_gateway/hub.py`) is a stdlib `ThreadingHTTPServer` bound to
`127.0.0.1:0`; every provider flow gets the path `/<slug>/` under the one
published URL. The email allowlist is the access control; past the gate a
visitor sees the registered forms and nothing else (no listing, no
directory). Two lifecycle facts came out of the same-day live proof:
killing cf-pin does **not** cascade to its cloudflared child (the first,
parent-only teardown orphaned a live tunnel over a dead hub), so the lane
spawns cf-pin as a session leader and SIGTERMs the whole group; and a
fresh quick-tunnel hostname can stay **NXDOMAIN at the edge for up to ten
minutes** after cf-pin printed it — the connector is up, the origin is
answering, and the DNS entry simply arrives late. The link handoff text
says so; gate probes poll rather than assume.

**Form capture on the browser half; the product lane stays headless.** A
provider registers a `ProviderFlow(slug, title, blurb, fields, handler)`.
The hub serves the form, the human fills it, and the `handler` — plain
stdlib HTTP against the provider's API, the repo's existing transport
conventions — does the real work synchronously and returns a
`ClaimOutcome(receipts, env_updates)`. Receipt lines never carry secret
values; `env_updates` is applied to the operator env file in **one**
atomic `upsert_env_keys` pass at lane end (two lanes writing the same key
is a named refusal). First submission wins: a refresh-repost is answered
with the done page and cannot re-mint. A failed lane re-renders the form
with the error, so retry costs the human one retype.

**First adapter: Contabo — and the API is better than the panel.**
Measured 2026-12-17 against the reference account (URL shapes from
Contabo's own OpenAPI spec, published in `contabo/cntb` at
`openapi/api/openapi.yaml`):

* the password grant lives at Keycloak —
  `POST https://auth.contabo.com/auth/realms/contabo/protocol/openid-connect/token`
  (form-encoded). `api.contabo.com/v1/public/token` answers an nginx 404
  page, not an API error — a probe-cycle trap worth naming; access tokens
  live 300 s;
* `GET /v1/users` answers 200 for the password-grant bearer (the reference
  account holds **two** user rows today — the second-user lane had already
  been run by hand);
* `PUT /v1/users/client/secret` rotates the *calling pair's* secret — the
  new value ships in `data[0].secret` and the old one dies immediately, so
  the env write-back is not optional, it is the recovery;
* `POST /v1/users` creates a user (required: firstName, lastName, email,
  enabled, locale, totp) and **Contabo itself emails them to set their own
  password** — "You can't specify any password / secrets for the user", per
  the spec. The wizard never sees, stores, or transmits the invitee's
  secret. Role-scoping stays the open ledger line (the roles API is not
  there yet); the invite lands enabled with no roles.
* `x-request-id` (uuid4) is a **required** header on these endpoints.

This is the answer to ADR 0037's "Still backlog: the panel click itself":
not a Playwright lane at my.contabo.com, but the *API calls the panel
button makes*, driven with credentials the human handed over once through
the PIN gate. The first-ever credential pair still needs the human panel
visit (chicken-and-egg: the client id/secret have no minting API); from
pair two onward the lane owns rotation and invites.

**`CLAIM_GATEWAY_EMAIL` joins `OPERATOR_ONLY_ENV_KEYS`** (with
`WIZARD_ALERT_EMAIL` as the built-in fallback — a stack that already names
an operator mailbox needs no second knob). It is not a credential; it is
the PIN recipient's PII, and the box has no reason to see it — the opposite
conclusion from `CONTABO_API_*`, which ride because the snapshot timer runs
on the box (ADR 0037 contabo-claim addendum). The list holds what the box
must not see, and now also what the box must not *hear about*.

**Quick mode is the default; `--host` is the durable upgrade.** Quick:
random URL, no Cloudflare account, allowlist frozen at launch, dies with
the process. The upstream-documented limits are lane facts and are printed
in the preflight and the receipt: several tunnels inside a minute answer
**429 Tunnelstore** (wait 60–120 s — the wrapper's failure text says so
before anyone reaches for the flag again), the URL **changes every
restart**, 200 in-flight requests, no SSE. `--host` publishes on the
operator's own Cloudflare zone (stable URL, editable allowlist via
`cf-pin add/remove`), and needs the device-pair sign-in once per machine
(`cf-pin login`) — the same auth shape as ADR 0029's B5 token mint.

**The tool's own supply chain, stated honestly.** The vendored script is
frozen, but at first use it downloads `cloudflared` from GitHub **latest**
into `~/.local/bin` and, when `cf` is missing, tries
`npm install --global cf`. For an operator-side, minute-long lane that is
acceptable — the same posture as ADR 0029 accepting the official CF
installer — and the preflight names both before the first request. A named
`--host` tunnel run through `cf-pin service install` is the pinned,
restart-stable shape when the link matters.

## Consequences

* `dokploy-wizard claim-gateway --env-file ./.install.env` now exists
  (operator-side, no sudo, no box connection). `--check` verifies the vendored
  pin and the machine's readiness without touching Cloudflare.
* The next adapters (OpenRouter, NVIDIA developer portal, OpenCode, and the
  ADR 0037 v2 GitHub/Codespaces sign-in) are **registrations, not
  architecture**: one `ProviderFlow` each + a `PROVIDER_FACTORIES` line.
  GitHub actually has device pairing — claim v2 may bypass the tunnel for
  its GitHub half; the decision belongs to that slice.
* A TUI button next to the tailnet claim rows is the obvious next face;
  the gateway prints its links, so the terminal path is complete without
  it.
* The hub binds loopback only; the sole route to it is the tunnel. Closing
  the lane is closing the process — nothing lingers on the box, because
  nothing ever ran on the box.

## Verification

Unit: `tests/unit/test_claim_gateway.py` — pin manifest + drift, script
resolution + override, banner-URL parsing, the 429 hint, the named-mode
login hint, hub routing/done-page/refresh-repost/404s/secret-prefill rule,
every Contabo branch (fresh creds → env write, rotation, invite body shape,
both failure surfaces), the full service pass against a fake publish that
actually POSTs over the real hub socket (env written 0600, tunnel stopped,
receipts secret-free), timeout → pending, and the CLI surface.

Live: `claim-gateway --check`, then a real publish against the reference
env — `curl` at the link answers 30x to `*.cloudflareaccess.com` (gate
present), and the operator's click-through completes the Contabo lane
(rotation and invite rows are the account-side evidence).

## Addendum — 2026-12-17 (PIN-session bounce: the quick gate's POST is bare 401)

The web installer's first operator drive hit a bare **"Unauthorized"** screen the
moment an option was clicked after a config was picked from the dropdown. The
wording is not ours (the wizard answers 403 for a stale token and 404 for an
unknown path — nothing in `webui/` emits 401); it is the Cloudflare edge's.

Measured on the live published quick tunnel, cloudflared `2026.12.1`:

* An **unauthenticated GET** at the tunnel hostname answers `302` to
  `login.trycloudflare.com/authorize` with a `__Secure-cloudflared-qt-auth-state-*`
  challenge cookie (`Max-Age=600` — the 10-minute PIN window). That path re-PINs
  the visitor and returns them, which is the behaviour we designed around.
* An **unauthenticated POST** answers a bare `401 text/plain` **`Unauthorized`**
  with no `Location` header — no re-PIN redirect. Upstream
  [`cloudflare/cloudflared#1752`](https://github.com/cloudflare/cloudflared/issues/1752)
  is the same report: after a PIN the authenticated session can lapse within
  seconds, and while a GET silently re-challenges, every **non-GET** is rejected
  outright. A form submit that lands after the session ages out is bounced
  straight to the plain-401 page with no chance to recover the form values.

This is a **quick-tunnel-only** gate defect; the `--host` named-tunnel path uses
the account's own Access application with its 24 h session and does not show it.
It is also orthogonal to our design: the PIN gate did its job (the operator was
gated), the edge just refused the write without re-challenging.

**Mitigation (shipped, webui/):** the browser page now owns bounce recovery.
Every installer submit is routed through `fetch`; on a bare 401 the answers are
stashed in `sessionStorage` (`dw-draft`) and the clicked action re-posted once
(`dw-pending`) after the next page load, and a 45 s keep-warm ping
(`GET /api/keepalive`, authenticated, no body) rides while the tab is open to
slide the gate session under the operator. A reload restores the form from the
draft and, if the retry still bounced after two passes, prints a plain-language
note instead of losing the input. `tests/unit/test_webui_lanes.py` pins that the
markers ship in the same document as the form, that the keepalive answers JSON,
and that the wizard itself never answers 401 (so a future 401 is always the
gate). No change to the gateway, the hub, or the vendored cf-pin script — the
fix is entirely on the browser side of the edge.

**Same-day second pass (operator verdict: one PIN per launch, not per click).**
The first drive through the fixed page still re-challenged on a later click —
correct recovery, wrong shape: the recovery rode a same-tab navigation, so the
operator was sent off the page to finish the PIN. The page now keeps the
document: a bounce (or a failed keep-warm ping, or a gate challenge that
landed inside the claim dialog's iframe) raises a bar, and the PIN pass opens
in a small same-origin popup named `dw-repin`. Finishing it posts `dw-pinned`
to the opener, closes the popup, and the still-mounted page replays the
stashed click itself. Popup blocked degrades to the same-tab lane. The claim
dialog also grew to the ~90% screen the operator described (90vh, capped at
1280px) so the hub form is the whole interaction, not a strip.

**If the bounce persists on a durable link**, that is not this bug: a quick
tunnel's URL rotates and its edge session is short-lived by design. `--host` (a
named tunnel with device pairing) is the durable lane; the PIN gate there rides
the account's Access session, which outlives a form fill.

## 2026-12-18 addendum — the sign-in lane (operator correction: no more paste forms)

First live drives of the in-page claim dialogs (Codespaces box, ADR 0040 lane)
returned the same verdict on every provider form: *"It should be taking care of
the login and provisioning automatically."* A textarea asking for a key the
human had to go mint elsewhere is the friction this gateway exists to remove —
so the hub now drives a full **OAuth PKCE** round itself for the one provider
whose docs expose such a flow, and the two that don't say so honestly.

**OpenRouter (the win).** Their OAuth PKCE docs publish the whole contract, no
client registration and no backend required: authorize at
`https://openrouter.ai/auth` with `code_challenge` (S256) and an optional
`callback_url` — **any https origin works** (localhost on any port too; and
without `callback_url` the consent page prints a single-use code for manual
paste, the headless shape). `key_label`/`limit`/`expiration` prefill the
consent form; `state` rides back unchanged. The callback's code exchanges at
`POST https://openrouter.ai/api/v1/auth/keys` with `{code, code_verifier,
code_challenge_method: "S256"}` for a **top-level** `{"key": …}` (a different
shape from `/v1/keys`' `data.key`); the code is single-use and dies in 10
minutes. The hub holds the verifier and the state — never in the URL — and the
exchange runs on `/{slug}/callback` on the wizard's own origin, so the fresh
key lands in the env file through the standard `on_outcome` write-back without
ever touching a textarea. `PkceLane` in `claim_gateway/hub.py` is the seam;
the OpenRouter flow registers it with both write targets (the LiteLLM key and
the dedicated `OPENROUTER_CLI_API_KEY` — one key per round, so the receipt page
links straight to `/{slug}/restart` for the second). The form now shows two
explicit doors (`lane=signin`, `lane=verify`); a raw POST without a lane field
keeps the old paste semantics, so programmatic callers can't accidentally
start an OAuth round.

**NVIDIA and OpenCode (measured dead ends, named on the form).** NVIDIA's org
key-mint API rides the portal's interactive-session JWT — the bearer-key shape
does not carry it (measured: empty redirect). OpenCode mints no personal key by
API at all (`docs/console/api`: "no API key can create or revoke personal API
keys"). Neither product ships a device-code flow. The blurbs now state the gap
and call the paste the honest lane; the ADR 0037 pattern (wizard-owned browser,
the product's own cookie API, operator-side only) is the v2 path for both.

**Contabo (the four fields are irreducible).** The panel's Keycloak demands the
client pair for EVERY call and there is no API to discover or mint it — the
pair exists only because a human pressed a button at
`my.contabo.com/account/api_access`. The form copy now deep-links that page per
field and says why; a browser-scrape auto-discovery of the pair is the
eventual lane, not today's.

**Mount plumbing found by the drive.** The callback origin comes from
`mount_from_headers` — the same `Host` header the rebinding gate already
trusts, no second trust decision. The web installer's `/gateway/` mount must
forward the **full request path**: the first wiring passed `parsed.path` and
silently dropped the query, stranding every callback in a code-less form page
(pinned by the mounted end-to-end test in `test_webui_lanes.py`).

## Addendum (2026-12-18, same day) — the sign-in doors (ADR 0041)

The addendum above ("NVIDIA and OpenCode have no public sign-in/mint API…
so the paste IS the honest lane") is narrowed the same day by the operator
drive: **paste remains the honest MANUAL lane — it is no longer the only
one.** All three non-PKCE providers (Contabo, NVIDIA, OpenCode) grow a
`lane=browser` sign-in door driven from the Codespace: the human types a
normal login (plus optional 2FA code or pasted magic link) into our form,
the wizard replays it at the provider's own pages, and harvests the
credential from the logged-in session (Contabo READS the client pair off
the API Access card and sets the API password on the card's own form;
NVIDIA/OpenCode harvest by regex past masked rows, clicking the page's own
create button when only masks show). Every harvest is proven at the
provider's verification endpoint before any write, exactly the paste lane's
discipline. The measured gaps stand — no mint API exists — the doors read
sessions instead.
