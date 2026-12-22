# ADR 0041 — Provider sign-in doors: headless replay driven FROM the Codespace

- Status: Accepted (2026-12-18), **superseded 2026-12-22 by ADR 0043** (rolled back; stays the field guide)
- Implements: the operator demand — a claim form must ask for a **login**,
  not for credentials the human already had to go fetch: "log in normally
  and you're supposed to take care of everything"
- Narrows ADR 0038's 12-18 addendum ("paste is the honest lane" for
  NVIDIA/OpenCode → paste remains the *manual* door); pays ADR 0037's owed
  headless-Codespaces sign-in in the direction the doors need (Playwright
  runs inside the Codespace, where the hub actually lives)

## Context

The claim hub shipped with two lanes per provider: a paste form, and (for
OpenRouter only) a provider-native PKCE round. Measured gaps justified the
paste (no public mint API at NVIDIA/OpenCode; Contabo's token endpoint
demands the client pair that no API can create), and the 12-18 operator
drive rejected the framing: every one of those products HAS a login page,
and everything the wizard needs is readable from a logged-in session. The
correction that shaped the design: the browser must run **on the Codespace**
— that is where the web installer and its hub serve; the operator's laptop
has no product role, and a Codespace is headless Linux with a documented
human fallback (ADR 0040's desktop-lite + noVNC sibling).

## Decision — the login ladder

1. **Provider-native handshake beats all.** Where the provider offers its
   own sign-in-with-delegation flow, it is the door: OpenRouter keeps its
   PKCE round (replaying a login by password at a provider that gave us
   OAuth would be a downgrade), and the Cloudflare device flow is the same
   class. 2FA, social buttons, captcha — all invisible to us there.
2. **Headless replay.** The door drives the provider's REAL login form with
   the values from our small form (email + normal password, optional TOTP
   code, optional pasted magic-link), then reads the credential out of the
   logged-in page or via an in-page session-authenticated fetch (the ADR
   0037 lesson: Sec-Fetch-guarded console APIs demand the in-page lane).
3. **Best-effort through the social wall.** A Google/MS button we can click
   but cannot guarantee (bot-gate, push prompt, captcha) is attempted
   opportunistically and refused BY NAME when it fights — never a stack
   trace, never a silent fall-back to paste-without-saying.
4. **needs_human hand-off.** The kiosk sibling (ADR 0040: desktop-lite +
   Chromium + noVNC over the same port auth) is the last rung: a refusal
   says so and the human finishes the two clicks in the visible browser,
   after which every later door run rides the remembered session.

The **magic-link paste field** is the email-code hatch: a provider that
accepts "email me a link" is drivable by the human pasting that link, no
password replay at all.

**v1 challenge protocol:** the code/link are typed BEFORE submit (one POST,
no `needs_code` round-trip). If the provider then shows a 2FA screen and the
field was empty, the refusal names it and — because the profile persists —
the resubmit skips the password dance.

## Selectors are DATA

Every site fact lives in a `SessionScript` (pinned origins, login/probe
urls, form selectors) — never inline in logic. A failed drive embeds the
page's own words via `describe_page()` (title, headings, button labels), so
an unmeasured selector becomes a one-line data edit. Every selector in this
first cut carries a `TODO-MEASURE` marker; the first live drives are
expected to return one-line corrections, and the failure text is designed
to make each exactly that.

## The door shape

- `BrowserFlow` on `ProviderFlow`; POST `lane=browser` starts the drive on
  a **worker thread** (quick tunnels buffer — a 60-second Chromium run
  cannot hold the response). Hub status gains `running`; the dialog iframe
  rides a 3-second meta-refresh in-flight page until the outcome lands;
  progress lines stream through the new `ClaimHub(on_progress=…)` into the
  gateway lane log (both mounts). First-submit-wins is untouched: a second
  click while running answers the SAME in-flight page — no second Chromium.
- The seam is `ReplayBrowserApi` (logged_in / login / goto / page_text /
  click / fill / fetch_json / describe_page / close): faked in tests,
  `ReplayBrowser` live. Playwright stays the lazy `[claim]` extra; the
  Chromium binary **self-installs on first door use** with progress lines
  on the lane log (one download, once).
- Profiles: `~/.dokploy-wizard/playwright-<slug>` (0700), one per provider.
  The lock discipline (refuse-by-name on a live `SingletonLock` holder,
  silence on stale/recycled) is extracted from the ADR 0037 console lane
  into `browser_profile.py` — `console_browser` refactored onto the shared
  module, contract unchanged.
- **Bundle caveat, chosen:** the profile lives outside the repo and outside
  the 64 MB portable-bundle cap, so the browser SESSION does not travel. An
  imported bundle on a fresh Codespace asks each door for its password once
  again; bundling Chromium profiles would blow both the cap and the
  portability for a few keystrokes.

## Per-door notes

- **Contabo:** panel login typed into Keycloak; the client pair is READ
  from the API Access card (innerText label-scan survives the SPA's markup
  churn); an API password is SET on the card's own form when present
  (wizard-generated `dw-<32 hex>`, never read back — we minted it), else
  the env's current one is kept; the quartet is proven at the token
  endpoint BEFORE any write. A brand-new account with no API credentials
  yet still needs the human's one Create press (Contabo has no minting
  API — the refusal says so). The four-field paste form survives as the
  manual/programmatic door.
- **NVIDIA / OpenCode:** harvest-by-regex + the page's OWN create button.
  Masked key rows carry dots, so a length-bearing regex
  (`nvapi-[A-Za-z0-9_-]{20,}`, `oc_sk_[A-Za-z0-9_-]{8,}`) can only ever
  match plaintext — safe on a page listing ten keys. The harvested key
  rides the SAME provider verification the paste lane uses before any
  write. The OpenCode door writes the LiteLLM key; the dedicated CLI key
  stays its paste field (second target deferred, named on the form).

## Rode along in this commit (the 12-18 drive bug)

Pair clicked → "nothing happens": the anchor-targeted PRG redirect is a
**same-document navigation** — assigning `location.href` to a hash on the
current page SCROLLS instead of reloading, and the reload is what paints
the flash and starts the lane pollers. The page gained a `goTo()` helper
that turns a same-page target into hash-set + explicit `location.reload()`,
and both fetch lanes (submit + retry) route through it (JS pin).

## Consequences

- `.devcontainer` installs `--extra claim`; the Chromium download defers to
  first door use and happens on the Codespace, visibly.
- The box still never sees Playwright; the wheel stays lean; the bundle
  format is unchanged.
- Every door selector is a documented guess until its first live drive —
  the named-refusal + page-words design makes each correction one line.
- Pinned by tests: the doors through the fake seam (card scrape, masked-row
  harvest, token-endpoint refusal, named no-credentials refusal), the hub
  worker-thread lane (running → done/failed, in-flight page, no second
  Chromium, progress stream), and the mounted end-to-end door on the
  installer origin (write-back + lane log).

## Addendum (2026-12-18, first live drive) — the slim base needs system libs; both lanes now covered

The rebuilt Codespace drove the Contabo door end to end over the token lane.
The protocol worked first try: `lane=browser` → 200 in-flight refresh page,
worker thread owned the drive, progress lines (`no chromium yet — installing…`
→ `chromium installed…`) streamed to the gateway lane log, and a failed
launch settled into a named-refusal banner on the form. What the banner
proved: `playwright install chromium` downloads the binary but cannot fix a
**Debian-slim base missing chromium's shared libraries** — launch died
`exitCode=127` naming `libatk-1.0.so.0` (the drive's own one-lib verdict was
drowning in a 4 kB argv dump, which also taught the trimming rule below).

Both lanes are now covered: the devcontainer's `updateContentCommand`
pre-installs the libs at build (`sudo -n .venv/bin/python -m playwright
install-deps chromium`, passwordless sudo is the Codespaces norm, and a
failed apt pass is a warning not a build break), and the door self-repairs
anywhere else — a launch failure naming shared libraries runs
`playwright install-deps` (via `sudo -n` off-root, with the exact remedy in
the refusal when even that fails) and retries once. The refusal carries the
driver's single decisive line, never the call log.

## Addendum (2026-12-18, second drive) — the CF interstitial is a page, not a refusal

With the libs pre-installed the door launched and reached Contabo's real
edge — and hit the Cloudflare **managed challenge** at
`my.contabo.com/account/login`: title `Just a moment...`, heading
`Security check`, no Keycloak form inside the 20 s selector budget (the
failure text captured exactly those words, per design). Two measured
corrections:

- launch moves to the **native-headless full chromium build** (Playwright
  channel `"chromium"` — `--headless=new` on the same installed binary, not
  the headless-shell flavor) plus
  `--disable-blink-features=AutomationControlled`; the shell build is the
  fingerprint CF gates hardest;
- the login wait learned bot-check patience: while the interstitial's own
  vocabulary is on screen (the `_BOTCHECK_MARKERS` list), the wait extends
  up to timeout+45 s — a challenge that resolves is not a wall; only a
  challenge that never lifts (or a captcha needing a click) refuses by name.
  The `cf_clearance` cookie lands in the persistent profile, so every later
  door pass skips the gate.

If a managed challenge starts demanding its interactive box for this
datacenter IP, the next rung is already the ADR's: named refusal pointing at
the kiosk noVNC hand-off — and the Contabo panel login exists by email-link
too, which the door's paste field covers.

## Addendum (2026-12-18, drive 3) — all three doors reach real provider pages; two shell fixes land

One parallel dummy drive (fake email/password, all three doors at once,
progress streamed to the lane log) graded every registration against the
live web:

- **OpenCode reached its REAL login screen** on first contact — heading
  "Sign in to OpenCode Console", Google/GitHub/email buttons. The door's
  data grew the click-through: `advance_selectors` clicks "Continue with
  email" and keeps waiting, and `login()` now names the magic-link flow by
  shape (no password field → refuse telling the human to paste the link
  from the inbox; the remembered profile makes the resubmit one field).
- **NVIDIA reached its real SPA shell** — /login renders "Sign In / Sign
  Up" links, not a form. Same mechanism: advance through the Sign In link,
  and the user-selector list grew Okta's `#identifier` (login flows to
  login.nvidia.com, an Okta tenant).
- **Contabo repeated the interactive bot-check for the third time** —
  settled doctrine: from cloud IPs the door WILL stall at "Security check"
  until a human ticks the box once in the kiosk's noVNC view (rung 4); the
  Keycloak form behind it is proven reachable (the residential-IP drive
  showed "Welcome back" instantly).

The drive also proved the hub's concurrency shape for free: three doors,
three worker threads, three profiles, one lane log, every progress line
slug-prefixed and every outcome recorded independently.

## Addendum (2026-12-18, drive 4) — the real login pages, measured at the DOM

Headless DOM probes (local profile, same pinned browser) resolved both
remaining refusals into data:

- **NVIDIA**: `/login`'s Sign In BUTTON exists but OneTrust's cookie wall
  swallows the click (the "advance never happened" mystery — actionability
  timeouts, not missing selectors). After `#onetrust-accept-btn-handler`,
  Sign In lands **`ngc.nvidia.com/signin`** (NEW origin — allow-list grew)
  on a `<button>Sign In</button>` flow whose email form is again one step
  deeper. The door's `advance_selectors` now dismiss OneTrust first, then
  click Sign In; the origin list carries ngc.nvidia.com.
- **OpenCode**: the console login (`https://opencode.ai/console/login` —
  console.opencode.ai redirects there; allow-list corrected) shows email +
  Google/GitHub buttons; **"Continue with email" is not a magic link** —
  entering an email and submitting rides **accounts.google.com** OAuth
  (client 131418603332-…, callback `opencode.ai/console/auth/social/google/callback`).
  So the OpenCode door is a Google login: origins grew `accounts.google.com`,
  the selectors carry Google's `identifierId`/`Passwd` shapes, and the
  submit list includes Google's `Next`. The password lives at Google —
  users type their Google password (app password where 2FA demands); the
  magic-link hatch stays for providers that really do email-only links.

`login()` learned the **email-first two-step** as a mechanism (Google's and
ngc's shared shape): if no password field is present after the email fill,
click the page's own submit, re-wait for the password field, and only then
call it a magic-link flow. Cookie walls are listed as first-class
`advance_selectors` (OneTrust measured) — the same one-click discipline.

## Addendum 2026-12-22 — SUPERSEDED by ADR 0043 (rolled back)

The doors shipped complete and every drive through 8 closed at the
mechanism level — but the mechanism's precondition never arrived: a door
drive needs the operator's **real portal password**, typed into our form,
for all four providers at once, and the dummy-credential drives could
verify everything except the harvest. ADR 0043 rolls `browser.py`, the
hub's worker-thread door lane, and the kiosk default back; the
verify-before-write paste lane (ADR 0038) returns as the single human
lane, now carrying per-provider walkthroughs written for a first-timer.
The native hand-offs the ladder always preferred (OpenRouter PKCE,
Cloudflare device pairing, the Tailscale claim) stay. This ADR remains
the field guide for every measurement quoted above — selectors, wall
vocabulary, the two-step login shapes, the ETXTBSY lock — the reference
if a door ever comes back (and ADR 0043 says it would come back as a
magic-link/device lane, not password replay).
