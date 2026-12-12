# 0019. Workspace toolchain baked; tiles click-through; NOPASSWD sudo

- **Status:** **Accepted** (ladder rung C, `feature/casdoor-idp`; the baked base image arrives with rung J)
- **Decided:** 2026-12-08/09 (owner + measurements)
- **Implementing commits:** ladder **C** (+**J** for the baked base image)
- **Extends:** 0004

## Context

Measured: the workspace base image has *always* carried
`coder ALL=(ALL) NOPASSWD:ALL` — the "sudo password" theater was baking the
stack admin password into workspace bakes for a prompt that never appears.
Tiles (OpenCode serve, Hermes Desktop webapp) each demanded a sign-in a
browser could have just had; webui (the nesquena clone) duplicated the
official Desktop webapp. Tooling installs (tea/gh/wrangler/rclone/node)
happen per-boot over the network today.

## Decision

- **Sudo:** NOPASSWD-for-everyone stays (measured reality, single-tenant
  workspaces); a stack-password variant ships as default-OFF toggle
  `WORKSPACE_SUDO_PASSWORD=1`; first-time-set prompts rejected
  (unmanaged-drift). Federated sudo is declined for workspaces and endorsed
  for the prod **host** as Phase C (short-lived SSH certs from Casdoor login).
- **Tiles:** OpenCode serve's serve-password is **deleted** (loopback +
  share=owner proxy made it theater); the Hermes Desktop front auto-injects
  a per-workspace machine secret; the 8788 webui tile is deprecated in favor
  of the Desktop webapp tile. Click-through doctrine: **session in = logged
  in.**
- **Toolchain:** git, rclone, tea, gh, wrangler, node, fuse3, OpenCode,
  Zellij baked (commit J's base image carries them; commit C installs
  idempotently until then), Gitea auto-auth via the baked-issuer token mint
  (tea login + git credential helper configured at boot), the stack admin
  password is **evicted from every workspace bake** (the reason tiles needed
  their own secrets in the first place).

## Consequences

- No human secret inside workspaces at all; boot becomes mounts+mints.
- Prod host sudo gains the cert story later; the workspace stays a
  single-tenant convenience machine.

## Addendum (2026-12-10): opencode v2.5.1 enforces serve auth — shim restores click-through

Measured on the reference box against `opencode v2.5.1`:

- `opencode serve` on loopback **always** enforces a server password; unset
  `OPENCODE_SERVER_PASSWORD` mints a random one per boot and prints it to
  stdout (`server password …`). An uncredentialed `GET /api/model` returns
  401 with `www-authenticate: Basic realm="Secure Area"` — so the deleted
  password returned as a per-boot random, and the tile started demanding a
  pairing link. Every workspace restart also silently revoked any pasted
  password (the random rotates), breaking manual pairing.
- Setting `OPENCODE_SERVER_PASSWORD` suppresses the mint (no password line
  in the log) and HTTP basic auth accepts `opencode:<password>`; `GET`,
  `POST`, and the `/api/event` SSE stream all relay through a local
  stdlib shim that injects the header on every request (bidirectional pump
  covers WebSocket-upgrade routes too).
- Zero existing consumers of the old behavior: the workspace's
  `gateway-connections.json` lists only the local hermes connection, the
  webui bootstrap log never scraped the password line, and no socket was
  connected to 4096 apart from the tile itself.

Decision (doctrine unchanged): serve binds loopback `:4097` with a per-boot
urandom `OPENCODE_SERVER_PASSWORD` written to a `0600` env file inside the
workspace volume (`~/.config/dokploy/opencode-web.env`), and
`~/.local/share/dokploy/opencode-auth-shim.py` listens on the tile port and
injects basic auth on every proxied request. The secret stays machine-only
— no human ever sees it, it rotates every boot, and the tile remains
session-in-logged-in. A baked/shared password stays evicted; the ADR 0019
assertions in `tests/unit/test_coder_pack.py` now pin the shim wiring.

The same day the deprecation became real: the `hermes-webui` coder_app tile
is deleted from the template, so the workspace surface shows only the
Desktop webapp browser door. The 8787/8788 runtime lane (bootstrap,
mounted proxy, watchdog revive paths) still starts — the watchdog doubles
as the webapp's gateway guardian — and full retirement of that lane is a
separate, later change.

The same boot diagnosis surfaced the script-size cliff: the Coder agent
execs the startup script as a single bash argument, so Linux
`MAX_ARG_STRLEN` (128KiB) caps it — the boot failed at `fork/exec /bin/bash:
argument list too long` the day the shim heredoc crossed the line, with the
build stuck starting and zero script output. The whole startup script now
rides `base64gzip`-compressed through stdin (`echo <b64> | base64 -d | gzip
-d | bash`), which restores growth headroom; the coder-pack test pins the
wrapper.
### Box proof (2026-12-10, night): workspace UX line verified end to end

Template version `dokploy-wizard-a683e47fce39b01a` active; fresh boot
measured from inside the workspace: 4096 (shim) and 4097 (serve, loopback)
both LISTEN, uncredentialed tile GET = **200**, direct serve GET =
**401**, SSE stream through the shim = 143 bytes in the probe window,
browser-Origin POST `/api/session` through the shim = **200**, and
`opencode serve` logged `server listening on http://127.0.0.1:4097` with
no random-password mint (the env-file password suppressed it, as designed).
Startup script ran fully for the first time (the argv-cap fix): visible
apt/toolchain stages then the identity/serve block. Two operational
lessons from the same night, both box-measured: the workspace `/home/coder`
volume PERSISTS across rebuilds, so boot-completion must be probed by env
file **mtime newer than the restart timestamp**, not by file existence (the
stale file faked a pass once); and restarting or `docker rm -f`-ing a
workspace mid-boot strands the graceful-stop handshake — wait for
`latest_build.status` to leave `starting`/`stopping` before mutating.

### Addendum (2026-12-10, evening): stuck template-version tombstones

The registry flake has a second failure mode beyond the fast
`ERR_CONNECTION_TIMED_OUT`: a wedged import job that sits in `running`
(observed 56 minutes) while every same-name push answers "already exists".
The push is duplicate-tolerant and the version name is content-derived, so
the active version quietly stays STALE while restarts faithfully rebuild the
previous startup script — "the workspace looks the same" was the accurate
report, three restarts deep. Measured at v2.40.1:

- `DELETE /api/v2/templateversions/{id}` → 405 (the route allows GET/PATCH
  only); cancellation is `PATCH /api/v2/templateversions/{id}/cancel`
  (200 → job moves `canceling` → `canceled`).
- Activation truth lives in `GET /api/v2/templates/{id}` →
  `active_version_id`; versions-list rows carry no active flag.
- CLI verbs are `archive | list | promote | unarchive` — there is no delete.

Doctrine: the wizard's duplicate-tolerant push now verifies activation
(`_ensure_duplicate_template_version_activated`) and fails the phase loudly
with the cancel → content-bump → rerun (or `promote`) recovery. Silent
staleness is the failure mode; verification is the fix.

**Correction (same evening, decisive experiment).** The repeating
"wedged import" was NOT the flake: manual `terraform init` with the pinned
1.17.2 binary inside the coder container failed INSTANTLY with a parse
error — the 47d7550 gzip-wrap nested a heredoc inside string interpolation.
Terraform 1.17.2 parses heredocs only at statement level. (A second defect,
one missing closing paren, was hidden by the first: the pushed bundle
reached the container as `)} | base64 -d | gzip -d | bash`, and coder never
quoted the error line at all — both parse failures collapse into the same
silent, log-less init stall, which is why three consecutive pushes looked
like network wedges while every host/container probe was healthy.) The genuine flake was only the very first (fast, explicit
`ERR_CONNECTION_TIMED_OUT`). The fix moves the boot body to
`local.startup_body` + one-line `startup_script`; the same-container
`terraform init && terraform validate` now passes and is the pre-push gate
going forward — a parse error you can only find through coder's silent
stream costs an hour, the manual run costs seconds. The tombstone/cancel
facts above remain true (they were all measured against the poisoned
versions).

**Workspace stop-wedge recovery ladder (measured same night).** A
workspace stop can wedge with the stop job `running` and NO log lines (the
third symptom of coder's state-blindness family). `docker rm -f` on the
workspace container makes it strictly worse: the graceful-stop handshake
never completes and only a coder-server restart clears it — so the ladder
is: wait, then `docker restart <coder-container>` (the job converges to
`failed` shortly after boot; no resurrection), then `coder start --yes`.
HTTP cancel routes are absent at the pin (404 on `PUT
/api/v2/builds/{id}/cancel` and `PATCH /api/v2/builds/{id}/status`); the DB
last resort is `UPDATE provisioner_jobs SET status='canceled'` in coder's
schema (lives in the shared-postgres cluster under the app role; the
connection string scheme is `postgres://`; the pg_enum column is
`enumlabel`, not `enum_label`).

Two operational details, measured in the same window: graceful job
cancellation does NOT kill a stalled `terraform init` — the orphan holds the
shared plugin-dir lock and every later push queues behind it silently (a
one-hour-old init in the coder container). `docker exec <coder-container>
pkill -9 -f terraform` clears it (terraform runs server-side only; live
workspace agents are unaffected). And a canceled import permanently burns
its version name — same-name re-push returns "already exists … must be
unique" — so the recovery bump must actually change template content.

### Browser-vision proof (2026-12-10, later): camoufox pass + stale-document fix

A real headless browser (camoufox via Playwright) drove the public lane —
Cloudflare edge, tunnel, Coder login form, tile board, tile clicks — and
confirmed: five tiles (VS Code Desktop, code-server, OpenCode, Hermes
Desktop (Web), Terminal), the Community tile absent, workspace Running;
the OpenCode tile renders the full web app over the wildcard origin with
the session list populated (all app APIs 200 browser-side, SSE included);
the Hermes Desktop (Web) tile renders the connected webapp with the
default model alias. Two corrections this pass forced:

- The reported "can't reach server backend" was a stale cached DOCUMENT,
  not a service worker — the app never requests /sw.js. The auth shim now
  rewrites the response head on `/`, `/index.html`, `/sw.js`,
  `/manifest.webmanifest` to `Cache-Control: no-cache` (browser-verified
  on reload: `/` carries no-cache; hashed `/_assets/*` chunks pass
  through), so redeploys go live on the next navigation instead of
  requiring a per-device hard refresh.
- Earlier wording in this ADR counted "4 tiles"; the built-in VS Code
  Desktop and code-server tiles both ship from the agent extensions,
  making five. The removed tile is the community WebUI app; the board
  matches the measured list above.

### Version drift & the disappearing picker (2026-12-10, f16)

The operator reported the OpenCode web composer showed "no models and no
plan/build mode" plus a "Timed out waiting for the server to respond" toast.
Dissection (box-measured, curl + camoufox + bundle grep):

- The workspace install step runs the v2 installer WITHOUT a version pin, and
  a same-day workspace rebuild silently moved the binary from the v1.17.8
  lineage to v2.5.1. The v2.5 web redesign hides composer controls by default
  (agent picker documented behind Settings → General → Show agent), so the
  UI changed under the wizard with no wizard change at all.
- Independently, the boot-generated `opencode.json` carried the default model
  as `opencode-go/deepseek-v4.1-flash`. v2 model ids are
  `<providerID>/<modelID>` and our provider key is `litellm`, so the default
  dangled: `/api/model/default` answered a catalog freebie (`muse-ember`),
  and the composer rendered with no model pill. Prefixed to
  `litellm/opencode-go/deepseek-v4.1-flash` on the box, serve restarted: the
  default now resolves to the gateway model. Server-side the catalog was
  always complete — `/api/model` returns 86 litellm models.
- The timeout toasts rode the rebuild window: the app's own request queue
  (`[server-request-queue] server thrashing detected`) aborts pending calls
  while its `/api/event` stream flaps, and Coder subdomain-forwarded SSE
  flapped hard (29 reconnects/200s) during rebuild churn. Loopback SSE holds
  >90s with server heartbeats; the lane recovers once builds settle.
- A trap that amplifies all of the above: the Basic password is generated
  PER BOOT (0600 env file rewritten every start) while the v2 serve answers
  `/api/*` with NO Cache-Control — Firefox heuristically caches those JSON
  GETs, so a restart that rotates the password leaves the app shell loading
  with a 401 backend, stale cached API bodies, an empty picker, and no
  visible 401. Fixes shipped with this addendum: the boot script now REUSES
  the persisted password when present (rotation only on a wiped home volume),
  the installer is pinned via `VERSION=${local.opencode_version}` (2.5.1 at
  the time of writing), and the default model carries the provider prefix.
- Hermes Desktop (Web) showed "couldn't start" for the same reason it always
  does mid-rebuild: the gateway dies with the old container and the front
  proxy answers 401/502 until boot completes (measured: gateway lifecycle
  ledger logged the unclean exit at exactly the rebuild minute; all listeners
  up after). Not a second failure.

Doctrine: rolling installers are banned in workspace bakes — every component
the boot script fetches pins its version in the template, and a pin bump is a
deliberate, ADR-noticed change. The picker must be verified through a REAL
browser after any serve-side change; API-level green does not mean the
composer renders.

### Stale-credential pass-through and the pin that matches the laptop (2026-12-10, f17)

The f16 set fixed the box but the operator's own browser still showed an
empty landing composer, and sending a message hung on the spinner. The serve
log names the mechanism directly: the operator's tab took 401s on
`/api/event`, `/api/project`, `/api/config`, `/api/vcs` while credential-less
probes from the same minute took 200s. The browser was replaying a stale
Basic password — minted during the pre-f16 per-boot-rotation era — and the
auth shim's rule ("inject the stored credential only when the client sent
none") forwarded that stale value straight to serve. A `fetch()` 401 never
re-prompts, so the app booted, got nothing but 401s from its API lane,
rendered a pill-less composer, and queued sends into a spinner. curl — which
either sent no Authorization or the right one — stayed green throughout,
which is why the API-level verification kept passing.

Fix (f17): the shim now ALWAYS drops the client Authorization and injects
the stored credential. The browser gets no opinion at all; identity is the
Coder session (owner-shared apps), exactly the doctrine at the head of this
ADR. Measured after the hot-patch: public lane without Basic and with a
deliberately wrong Basic both serve `/api/model/default` 200.

Second correction in the same pass: the f16 pin (2.5.1) was picked as
"latest", but the landing composer there hides the model/agent pills that
v2.2.5 — the release running on the operator's own laptop — renders inline
(`Build ⌄`, `<provider> / <model> ⌄`, effort pill). The product bar is
"select model and agent right away", so the pin moves to **2.2.5** (registry
checked: `@opencode/cli-linux-x64/2.2.5` → 200). Pin philosophy sharpens:
a workspace pin matches the release the operator actually uses, not merely
"the current latest"; bumps are migrations with a screenshot attached.

Third, found while staging the 2.2.5 pin: the boot script's home-volume
fallback symlink was unconditional (`if [ -x ~/.opencode/bin/opencode ]`),
and that path exists on the persisted volume holding the drifted 2.5.1 —
every pinned boot after f16 would have been silently re-pointed at the
stale copy (measured: both PATH and the home path answering v2.5.1 on the
reference box). The guard now only links the fallback when no opencode was
installed that boot.

f17b, same day — the f17 boot STILL reported v2.5.1, and the reason is a
shell-classic: `VAR=x curl … | bash` puts the assignment in **curl**'s
environment; the installer script (bash at the pipe's end) never sees
VERSION and installs latest. The pin was syntactically present and
semantically dead. The line is now `curl … | OPENCODE_INSTALL_DIR=…
VERSION=${local.opencode_version} bash` — assignments ride the bash side —
and a test pins both the required form and the forbidden old form.
Measured after hand-running the corrected line on the reference box:
`opencode v2.2.5` on PATH, serve restarted on the stable password, the
shim answers the API lane 200 with a deliberately wrong (or absent)
browser password, and the gateway catalog registers 86 models.

## Addendum (2026-12-10, f19): the Python shim is retired — a Node auth-front restores both the lane and the click-through

The evening after f17b the tile went intermittently blind: the same asset
request answered 200 with the full payload or died silently, a rock-steady
50/50 that survived cloudflared restarts, workspace stop/start cycles, the
coderd restart, and a mid-debug tunnel transport flip (QUIC → `http2`;
`TUNNEL_TRANSPORT_PROTOCOL` accepts `auto|quic|http2` — there is no `tcp`
value, that attempt crash-looped the tunnel into 530s). Layer bisection
closed it: Traefik held exactly one UP upstream; direct curls inside the
workspace (serve and shim both) never stalled; the hermes tile — a Node
front-proxy on the SAME agent lane — measured 8/8 clean; only routes proxied
to the Python shim split. The stall reproduced on a purely local path
(curl → Traefik → coderd → agent → :4096), which exonerated Cloudflare
entirely and returned the parked QUIC tunnel to service (`.quicbak` renamed
back, the `cloudflared-tcp` sidecar removed): the wizard's tunnel generation
stays transport-agnostic, as `git log --all -S` confirms it always was.

Root cause: the stdlib shim answered `HTTP/1.0` with `close_connection = True`
while coder's agent pools app-proxy connections per port. Requests landing
in the close/reuse window never got a response. Threading did not matter —
the race is between the agent's pool and the shim's close, not inside the
shim. The hermes front never split because it closes explicitly and
per-request (`Connection: close` on both legs), so the agent never reuses a
dying socket.

The replacement is `opencode-auth-front.cjs`, a ~60-line `node:net` proxy on
$OPENCODE_WEB_PORT: it parses the request head, strips client
Authorization/Connection, injects the stored Basic credential, forwards
`Connection: close`, and pipes everything else — bodies, upgrades, SSE
includuing keep-alive-less re-parsing for the second request on one
connection. Two measured notes for anyone editing it:

- **One Authorization line.** `const AUTH = "Authorization: Basic …"` plus
  `lines.push("Authorization: " + AUTH)` emits
  `Authorization: Authorization: Basic …`; bun answers that 401, and the web
  client treats a 401 on its connect probe as unpaired — the failure looks
  exactly like the old pairing screen, not like a header bug. The tests pin
  `lines.push(AUTH, "Connection: close")` and forbid the double-prefix form.
- **The pairing screen returns on fresh browser state at v2.2.5.** The
  click-through doctrine at 2.2.5 needs the documented handoff: the client
  parses `?auth_token=` as JSON (`K()` → `JSON.parse`), takes the substring
  after the first `:` as the password, sends `Basic btoa("opencode:"+pw)`
  itself, and strips the query. The front therefore answers a bare `GET /`
  (no `auth_token` in the query) with `302 → /?auth_token=` +
  `encodeURIComponent(JSON.stringify("opencode:"+<env password>))`. The
  password is the same machine secret the front already injects; the browser
  sees what any pairing handoff would have handed it. A fresh Camoufox
  profile reaches the session list with zero clicks and zero failed
  requests; the same profile at v2.5.1 reached it only via the shim's
  blanket injection — the redirect is strictly more honest (client-side
  state is real, not masked).

- **A request head and its body can arrive in one TCP segment.** The first
  front cut (v1/v2) parsed the head, then treated any leftover bytes as the
  *next* request whenever a body was pending — so chat POSTs reached serve
  truncated. GETs have no body, so documents, assets, and the event stream
  all looked perfectly healthy while the UI sat on "working" and then
  reported "cannot find the session"; a `POST /session` probe answered 405
  with and without the front, which is how the relay was exonerated and the
  parser convicted. The shipped parser drains body bytes before looking for
  the next head. Because opencode web flakiness keeps escaping grep-level
  assertions, `test_auth_front_runtime_contract` now **runs** the extracted
  heredoc against a stub upstream and pins all three lessons on the wire:
  single overridden Authorization line, whole-segment body delivery, and the
  302 token handoff with the JSON-encoded token.

Verification: asset/document lane x12 twice + document x6 through the public
lane, all 200 with byte-exact payloads (first fully green 12/12 sequences
recorded for this lane); Camoufox click-through pass through Cloudflare with
zero ≥400 responses; the workspace autostart lane starts the front on boot
with the persisted password (no operator-visible secret anywhere, doctrine
unchanged). The boot script `pkill -f opencode-auth-shim.py` migrates old
volumes.

## Addendum (2026-12-12): the OpenCode Web agent switcher is seeded, not remembered

The workspace operator noticed the composer no longer offered Plan/Build
modes on the rebuilt box. Box-measured through a scripted fresh browser: the
switch is Settings -> Preferences -> "Show agent", its state is the
browser's localStorage key `settings.v3` (`general.showCustomAgents`), the
default for an unseeded browser is HIDDEN (falling back to the Build agent),
and the flip produces no server-side write — `/api/agent` always listed
plan and build as visible primary agents. What "used to be there" was
accumulated browser state, not a wizard lane: no blob in this repo's history
ever seeded the key (grep across all template/proxy generations).

The lane now seeds it where the doctrine already lives: the auth-front owns
the document response (the no-cache rewrite from the 2026-12-10 lesson), so
`opencode-auth-front.cjs` (v4) buffers the `GET /` response — Connection:
close already makes the boundary deterministic — injects one inline script
after `<head>` that sets the default ONLY when the browser has no
`settings.v3` at all, recomputes Content-Length, and streams. A human who
toggled the preference keeps their choice; the chunked-document fallback is
bounded at 64 KiB. `terraform validate` on the pinned coder image (1.17.2)
gated the change before the push, per the ADR 0019 parse-trap doctrine; the
template test pins the BOOT script and the v4 banner.

Same day, v5 — the seed landed but did not stick on first try, and the
throwaway-workspace test caught two live defects: (1) Chromium sends
`Accept-Encoding: gzip` on the document navigation, the upstream compresses
the HTML, and the `<head>` scan silently found nothing — the document
request now goes upstream with the encoding header stripped (assets keep
compression); (2) the startup autostart lane guarded on `pgrep`, so an
in-place template update wrote a new front file while the old process kept
serving the tile — the front now writes a sha256 of its own file to
`/tmp/.opencode-front-hash` at listen, and the startup lane restarts the
process whenever the marker and the file diverge. Verified on a brand-new
throwaway workspace (untouched browser origin, no stale state) before
touching the default one — the standing doctrine for template changes:
`modify --force-phase coder` ships them (template-content-only edits do not
move any tracked state, so a plain modify plans them out), and the test is
a fresh workspace on the new version, not a restart of someone's daily.

v5 died on the throwaway's tile immediately after shipping and v6 replaced
it within the hour: opencode serve answers the document with chunked
transfer-encoding, and the buffered-inject reframe appended
`Content-Length` without removing `Transfer-Encoding` — a response with
two framings, which Node and Chromium both reject outright. The flush lane
now strips transfer-encoding alongside content-length and reframes the
buffered body as identity; the front test pins the filter line and the
node syntax check gates the whole heredoc before the terraform gate.

v7, same night: the reframed document carried the inline seed and still
nothing wrote the key — opencode web ships a Content-Security-Policy of
`script-src 'self' 'wasm-unsafe-eval' <one hash>` (origin-measured), which
blocks EVERY inline script; the seed tag sat in the live DOM, unexecuted.
The front now serves the seed as a same-origin file it owns — GET
/dw-seed.js is answered locally (no upstream hop) and the document
references `<script src="/dw-seed.js">`, which 'self' admits. The
document request keeps the identity-encoding and Transfer-Encoding fixes;
the seed just stopped pretending inline was legal.
