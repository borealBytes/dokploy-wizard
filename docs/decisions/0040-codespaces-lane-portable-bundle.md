# ADR 0040 — Codespaces lane: port-forward entry + the portable bundle

- Status: Accepted (2026-12-17)
- Implements: the operator ask "make this fork→Codespaces→install, and let me
  carry my configs/keys/state out and back in"
- Supersedes nothing; extends ADR 0039 (web twin) and reuses ADR 0038 (the
  gateway stays available inside the codespace, orthogonal to this lane)

## Context

The published installer rides an anonymous quick tunnel with an email+PIN
gate (ADR 0038/0039), and that gate keeps biting: upstream
`cloudflare/cloudflared#1752` expires the PIN session seconds after login,
so an operator who answers "I'm not doing that again" deserves an entry lane
with **no gate at all**. GitHub Codespaces provides one for free:

- every forwarded port is **private by default — GitHub's own login session
  is the authenticator** (docs: "Security in GitHub Codespaces");
- `devcontainer.json` is read from the branch you create from, so a fork's
  branch controls the container build and the wizard version together;
- `updateContentCommand`/`postStartCommand` run per create/start, so
  "install deps from this branch and start the web installer" is a config
  file, not new product code.

Facts measured while grounding (2026-12-17):

- The preview hostname is `https://{CODESPACE_NAME}-{PORT}.{domain}` with
  the domain in `app.github.dev` / `preview.app.github.dev` /
  `githubpreview.dev` / `preview.github.dev` (docs example uses port 4000 —
  no ≥10000 floor, so port 8765 is forwardable). A **private** port answered
  from a REST client needs `X-Github-Token` (docs, "Using curl…"); a browser
  with the GitHub session just works.
- The web server already took a bind host (`WebInstallerServer(host=...)`)
  but the CLI never exposed it, and the Host gate knew only loopback plus
  the tunnel host — a preview Host would have 403'd.
- `WebInstallerServer.do_POST` parsed every body with `parse_qs`. The
  page's own recovery lane (ADR 0039 12-17 pass) posts `fetch(FormData)`,
  which is **always multipart** — so every real browser click had been
  dying at the token gate with a 403 since `41a8fb4`, invisible to the
  urlencoded test clients. The bundle's import upload forces a real
  multipart parse anyway; landing it fixes the regression.
- Run lanes live only in process memory: a codespace pause (idle timeout)
  kills the worker thread AND the log. Rerun is convergence-first (ADR 0007),
  so the pause is safe — but the page came back to amnesia, which reads as
  "did my run even happen?".
- stdlib `zipfile` cannot *write* an encrypted zip; `cryptography` rides the
  tree via paramiko but writing ZipCrypto/AES-256 zips by hand re-implements
  a format. `pyzipper` (0.4.0 measured: `WZ_AES` = AES-256, wrong password →
  `RuntimeError("Bad password…")`, missing password → "requires a password")
  is one small dep with `pycryptodomex` behind it and keeps the zip a zip:
  `unzip -l`, 7-Zip, Keka see a real archive. Caveat recorded for the docs:
  Windows Explorer opens password zips via legacy ZipCrypto only — the
  encrypted lane needs a cipher-capable unzipper (or the wizard itself).
- The pre-existing `.devcontainer/devcontainer.json` was a two-line stub
  (python:3.12 image, `postCreateCommand: uv sync --extra dev`) that nothing
  ever referenced; this ADR replaces it rather than adding a third shape.

## Decision

**Entry = the port-forwarded preview tab, private port 8765, no PIN.**
`.devcontainer/devcontainer.json` (replacing the stub): ubuntu-24.04 base
(matches the target OS, ships Python 3.12), `updateContentCommand` installs
uv via pip (`--break-system-packages`, PEP 668) and runs
`uv sync --extra dev` from **the branch being created**, `postStartCommand`
launches `dokploy-wizard web --env-file .install.env --port 8765 --bind
0.0.0.0`, `forwardPorts: [8765]` with
`portsAttributes: {visibility: "private", onAutoForward: "openPreview"}` —
the Simple Browser tab IS the installer on every start. A sibling
`.devcontainer/kiosk/devcontainer.json` adds the `desktop-lite` feature +
`chromium --kiosk` for the hard-lock crowd; noVNC rides GitHub port auth
(the answer to "noVNC with no password": GitHub's gate is the password).
The web lane's `[claim]` extra stays optional here too — the bundle reuse
path keeps claims silent anyway.

**Clean room on EVERY attach.** `postAttachCommand: tools/codespace-attach.sh`
closes the sidebar, the panel, and the auxiliary bar via `code --command`
(VS Code ≥1.85; every call failure-tolerant), then re-shows the preview via
`simpleBrowser.show` as the auto-forward fallback. postAttach (not postStart)
is the load-bearing choice: poke around for a week, and every reopen is the
same single-tab installer. Hidden, never locked — activity-bar rail clicks
restore any view, and the settings keep the chrome quiet
(`workbench.startupEditor: none`, `explorer.autoReveal: false`, command/
layout centers off).

**Host gate grows two doors.** `web --allow-host HOST` (repeatable) and an
allowlist pattern derived from `CODESPACE_NAME`:
`{codespace}-<digits>.{app.github.dev|preview.app.github.dev|githubpreview.dev|preview.github.dev}`
— fullmatch, so a `evil-` prefix dies. The per-process token gate stays
regardless (defense in depth: the codespace token gate is per-viewport in
`gh cs` shared sessions). Loopback still answers with no Host ceremony, and
`--publish` keeps working unchanged (GitHub prefill below can fill the
PIN mailbox from the operator's GitHub account when the token has scope).

**The bundle (core/bundle.py): configs + keys + state, one zip.**
Format `dokploy-wizard-bundle/1`: `manifest.json` (version, created, file
list, includes-state flag) + every `.install*.env` beside the env path +
their sibling `*.ssh_ed25519*` keys + (default; one checkbox opts out) the
whole state dir. `pack`/`encrypt`/`unpack` are pure bytes-in/bytes-out:
the web route and the TUI command share them. Rules: import **refuses
absolute paths and traversal** (zip-slip) — a hostile entry is a named
refusal, not a write outside the sandbox; only the allowlist shapes are
written, unknown entries are skipped and reported; every file lands 0600
via tmp+rename; >64 MB is refused on both sides. Password optional; when
set, the members are re-written into an AES-256 (WinZip AE-1) archive —
wrong or missing password names the remedy. Unencrypted export says so on
the flash ("unencrypted — add a password?") because the zip carries keys.

**Web: `export-bundle` / `import-bundle` in the Config section** (spec kind
`bundle`, in NON_COLLECTING_KINDS — a command lane, not a question, so the
parity test forces the TUI twin in the same commit). Export builds the zip
in memory and answers with a `GET /export.zip?token=…` attachment anchor
(the handler is quiet, so the token never rides a transcript); import rides
the now-real **multipart** parse (the same fix that repairs every
fetch-submitted click since `41a8fb4`). The TUI twin writes the zip beside
the env file (0600) and imports by typed path.

**Resume honesty: lane persistence.** The state dir gains
`webui/lanes/<lane>.log` (redacted at the boundary, append-on-log, truncated
when a lane resets) + `webui/lanes.json` (lane states, rc, open overlay).
On start the page rehydrates: a lane persisted as `running` renders done
with an explicit `_INTERRUPTED_NOTE` ("the installer process restarted
(container paused?)… click Run again; reruns converge"), and the open claim
dialog comes back. The page now genuinely "looks like it did when you were
there before" — minus anything that could not survive a pause, which it
says instead of hiding. A state dir that cannot be written disables the
store quietly (the page must never depend on it).

**GitHub email prefill (small, best-effort).** When `CODESPACE_NAME` +
`GITHUB_TOKEN` exist, the service calls `GET /user/emails` once and, if the
plan holds no `CLAIM_GATEWAY_EMAIL`/`WIZARD_ALERT_EMAIL`, prefills both from
the primary verified address (rides `plan.extra`, lands on Save). The
codespace default token is repo-scoped and 403s — that prints one quiet note
and the operator types the address; publishing from a codespace stays fully
manual-capable.

**Carve-out, documented:** `webui/` was "stdlib only" (ADR 0039). Bundle
crypto needs `pyzipper`, so the rule narrows honestly: **page generation
stays stdlib** (`render.py`/`form.py` unchanged in their deps); the server
may reach `core/bundle.py`. pyzipper joins the CORE deps (the box wheel
never runs the web lane, but the wheel already ships pycryptodome via
paramiko — pyzipper adds `pycryptodomex` alongside).

## Consequences

- The Codespaces lane is the recommended way to *try* the wizard: fork →
  Codespace → the installer tab is already open, and the PIN gate only
  re-enters if you deliberately `--publish` from inside.
- Auto-sleep mid-run is expected, not feared: the interrupted marker names
  it and rerun converges; the docs say raise the idle timeout for a cold
  install (the 10–20 min image pulls dominate anyway).
- The bundle becomes the operator's backup habit ("export before you
  sleep"), and the same zip round-trips into the TUI on any machine — the
  feature outlives the codespace lane.
- Quick caveats recorded: private ports authenticate as the *creator*
  (org-shared codespaces can share `org` visibility instead); a forwarded
  port from a desktop VS Code also appears on `127.0.0.1`; the kiosk's
  downloads land inside the codespace (`~/Downloads`, Explorer Download
  action). Parked lane C (CDP screencast rendered by our own page) stays a
  `docs/plans/0040-codespaces-lane.md` idea, not code.
- Multipart parity is now a test-pinned contract:
  `test_multipart_post_from_the_browser_lane_reaches_the_plan` is the
  regression pin the whole 403 saga deserved.

## Verification (what proves it landed)

- `tests/unit/test_bundle.py` — allowlist exact, state opt-out, AES round
  trip (right/wrong/missing password), zip-slip + absolute refusals, format
  refusal, skip receipts, header-safe filename.
- `test_webui_lanes.py` — browser-shaped multipart reaches the plan
  (303, not the 403 bug); export → anchor → `GET /export.zip` round trip
  with token 403 and no-export 404; import lands files + lights the dropdown
  (receipt asserted in the page); wrong-password import flashes; Host gate
  matrix (four preview domains, prefix-evil 403, allow-host, loopback);
  pause/restart: gateway-lane story rehydrates, `running` comes back
  interrupted, overlay restored, broken state dir stays quiet.
- `test_devcontainer.py` — image/ports/visibility/openPreview/flags pinned,
  attach script carries the three close commands + fallback, CLI parses
  `--bind`/`--allow-host`.
- `test_webui_parity.py` — the bundle branch renders every control, the
  TUI twin's widget ids exist, the spec kind is NON_COLLECTING (writes no
  plan attribute in either UI).
- On-box (first fork drive): create codespace → preview tab answers without
  PIN; run install; pause/resume → interrupted marker; export → zip in the
  local Downloads; second codespace → import → dropdown lists the configs.

## Addendum — first drive (2026-12-17): the container error, measured

The first codespace from this branch landed in **"recovery mode: container
error"**, and docker reproduced it in one line: `mcr.microsoft.com/
devcontainers/base:ubuntu-24.04` ships **no `python3` and no `codespace`
user** — it is a bare ubuntu with the toolkit overlay (measured: `id
codespace` → no such user; `python3` → command not found; `git`, `curl`,
passwordless sudo present). The `"remoteUser": "codespace"` I had inherited
from the universal-image habit names a user that does not exist in any
`devcontainers/*` library image (they carry `vscode`, uid 1000), and Codespaces
does not create one for you — the container never starts. The Decision's
"ubuntu-24.04 base (matches the target OS, ships Python 3.12)" is the wrong
image for a control-room box anyway: the codespace never IS the target, it
only runs the web lane, and `mcr.microsoft.com/devcontainers/python:3.12`
(measured: Python 3.12.16 + pip 25 + `vscode` user) is the boring door that
opens. The lane moves to that image with `"remoteUser": "vscode"`;
the pip bootstrap is unchanged in shape (the PEP 668 flag survives — pip 25
accepts it — but is a no-op on the python.org stack), and `postStartCommand`
now serves `.venv/bin/python` directly instead of `uv run`, so container
start never re-resolves the lock.

Two kiosk-lane corrections came out of the same feature-README read:
desktop-lite ships a Fluxbox desktop and **no browser at all** (its docs
install firefox-esr by hand), so the sibling config apt-installs Chromium at
postCreate and starts it with `--no-sandbox` (the container gives Chromium
no user namespace); and desktop-lite's VNC password defaults to `vscode`, so
the feature option `password: "noPassword"` is required to make the ADR's
"GitHub's gate is the password" claim true — the VNC handshake itself is
localhost-only inside the box.

The corrected lane was then re-driven end-to-end in docker as uid 1000 with
`CODESPACE_NAME` set: pip → uv → sync → postStart serves 8765, the page
answers the `{codespace}-8765.app.github.dev` Host, a `evil-` prefix 403s,
**a multipart `fetch(FormData)`-shaped POST answers 303** (the fix that had
broken every browser click since `41a8fb4`, proven in the codespace's own
shape), and an export against a tree with no configs flashes "nothing to
bundle" instead of lying. Same-day pins: `test_devcontainer.py` (both files)
now pins image + `remoteUser: vscode` + `.venv/bin/python` + the noPassword
option, because a config nobody imports is exactly what rots.

### Second drive (same day): the branch trap and the domain that moved

The corrected branch produced a working codespace — but the operator's next
create landed on **`main`**, whose `.devcontainer` is still the two-line
stub: no port, no server, no attach pass, README open on a default layout.
The lane is only as real as the branch you create from (that is the ADR's
own selling point — the branch IS the version — and its trap: the branch
selector is one silent dropdown). No code fix; the docs and this line record
it. If the lane graduates to the default branch, the trap closes itself.

The screenshot also settled a question the first pass had guessed at: this
codespace's editor lives at `{codespace}.github.dev`, and the forwarded-port
probe answered `302 → github.com/codespaces/...` on
`{codespace}-{port}.github.dev` for BOTH an unforwarded and a forwarded
port, while the same codespace answered bare **404** on the
`{codespace}-{port}.app.github.dev` hostname the docs still print. Codespace
port routes moved to the plain `github.dev` parent. The Host allowlist now
carries all five shapes (fullmatch, so a `evil-` prefix and a
`{name}-8765.evil.github.dev` suffix both still die) — the older boxes stay
admissible, the service banner prints the measured `.github.dev` URL, and
the attach script's fallback navigation follows it. The per-process token
gate remains the actual write-door under all five: the list decides who may
knock, never who may enter, and any GitHub account can claim
`{name}-{port}.github.dev` as its own codespace slug — Host trust was never
the moat.

While the creation log was still out of reach, the lifecycle took the boring
shape pre-emptively: one flat `updateContentCommand` string instead of the
compound map, `python3 -m pip install --user` (the image's root site is
read-only for `vscode`) plus `python3 -m uv sync` — the module form drops
every `~/.local/bin` PATH bet, and a command that resolves itself through
the interpreter cannot disagree about its own HOME. Re-driven as uid 1000 in
docker: sync, serve, page. (The compound map is spec-legal and my local CLI
run passed with it; the flattening is caution, not a reproduced culprit —
the creation log, once read, stays the authority on what actually refused.)

### Third drive (2026-12-18): the web editor's Simple Browser is a popup

The flattened config booted the container clean — recovery mode was the
compound/pip story, done. What broke instead was the LAST MILE, and only in
the WEB editor (the reason this lane exists): `onAutoForward: "openPreview"`
is implemented as `simpleBrowser.show`, which on vscode-over-web opens a
**popup window** — LibreWolf blocked it (operator screenshot: the Retry
dialog), and allowing popups delivered… another editor window at
`?ew=true` with an untitled file, not the app. Verdict: in the browser
there is no inline preview tab to open; the only non-popup door with a
gesture is the linkified terminal URL, and the only zero-click door is a
real tab. The lane now ships both: port 8765 is `openBrowser` (the port
URL as its own browser tab, popup-allowed-once), and `postAttachCommand`
prints `http://localhost:8765/` — Codespaces linkifies terminal localhost
URLs, the click auto-forwards, and no blocker touches a gesture. The
simpleBrowser fallback is deleted, the attach script keeps the clean room
and the link, and the ADR's Decision text keeps its original openPreview
plan with THIS annotation as its correction. Desktop-attached codespaces
(desktop VS Code) were never affected — inline Simple Browser works there;
the web is the first-class citizen of this lane, so the web shape wins.

The same drive pinned the operator-lane gap: `gh codespace logs/ssh` died
with "failed to start SSH server" — the slim python image carries no sshd,
so both configs now install the `sshd:1` feature (the CLI's own error text
recommends exactly this). Without it the documented key-based SSH lane from
deployment.md silently lies for codespaces.

### In-container verification (12-18): nohup is not a detach

The sshd feature turned the blind drive into a measured one. A codespace
built from the flattened config reached `Available` with no recovery banner
— and the port answered **502 at GitHub's proxy** (the `X-Github-Token:`
header lane passes the gate outright on `{name}-{port}.app.github.dev`, so
no browser session is needed to verify the door: 502 means *reached the
proxy, nothing listening*). The boot banner had run (postAttach proved the
container), so `postStartCommand` had started the server and something
killed it when the command returned: the lifecycle runner reaps the
command's process group, and `nohup` only ignores HUP. The fix is the
standard detachment — `setsid nohup … < /dev/null &` moves the daemon into
its own session, out of the group's reach — reproduced in docker as uid
1000: run postStart inside its own process group, kill the group after the
command returns, and the installer still answers the port. The command now
also self-probes (`installer probe: %{http_code}` lands in the creation
terminal, so a healthy boot says 200 in the one place the user looks). Same
detach on the kiosk's Chromium lane. ADR 0039's published-installer daemon
never bit this way because it was launched from a terminal, not a lifecycle
runner — the trap is Codespaces-shaped, not wizard-shaped.

### Fourth drive (12-18, the operator watching): the auto-forward storm

`onAutoForward: "openBrowser"` did deliver the wizard — the drive's app tab
went pf-signin → postback → live page with zero clicks after login. But in
the WEB EDITOR it is a `window.open`, and the web editor re-fires the port
forward on every attach surface (trust dialog, re-window, reload): the
operator watched six tabs bloom, several of them `?ew=true` EDITOR windows,
the same shape the third drive blamed on the popup blocker. The lesson
generalizes past this lane: in vscode-over-web there is NO gentle auto-open
— every auto-forward kind is window.open, and blockers or users will
weaponize it across re-attaches. The lane now lands where the third drive's
click-lane already pointed: the port is `onAutoForward: "silent"` (forwards
quietly, Ports panel still knows it), and the attach script keeps the
terminal panel OPEN on purpose — sidebar and chat fold, the linkified
`http://localhost:8765/` banner is the one door, one click, one tab, no
storm. Kiosk follows for 8765 (the app already fills its screen); noVNC
keeps `openBrowser` because a remote desktop's door is allowed to be a tab.
The same drive's browser also surfaced ADR 0039's first-wins action bug —
the Save the operator clicked was a silent collect until that fix.

## Addendum — 2026-12-18: the codespace self-provisions OpenCode (CLI + Zen key)

The ask: an OpenCode Zen key claimed through the installer page should be
*in* opencode when the codespace's terminal opens, with no
`opencode auth login` ceremony in between. What landed is the sibling of
the GitHub email prefill in the web boot (same file, same rules: guarded,
never fatal, `say()` lines instead of failures):

- **One guard first.** The step runs only when the boot environment names
  `CODESPACE_NAME` and a `HOME` to hang paths on; everywhere else it is one
  early return, zero side effects (which is also why the pre-existing
  codespace-shaped webui tests needed no new seams: their mappings name no
  home).
- **Install.** `command -v` (Python's `shutil.which`) plus the two known
  binary homes (`~/.opencode/bin/opencode`, `~/.local/bin/opencode`) are
  checked before anything runs; when no binary answers, the official
  installer runs **once**: `curl -fsSL https://opencode.ai/v2/install |
  OPENCODE_INSTALL_DIR=~/.opencode/bin VERSION=<pin> bash` — hard 180 s
  timeout, output streamed to the boot log (never captured). The pin is
  *the coder workspace template's* pin
  (`templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf`,
  `local.opencode_version` = 2.2.5); a test asserts the two stay equal, so
  a bump moves both ends or it moves none. The template's f17b lesson is
  copied verbatim: the assignments ride the **bash** end of the pipe or the
  pin silently no-ops. `~/.opencode/bin` is the installer's own default; a
  plain `ln -sf` (no sudo — the lifecycle user owns both ends) bridges it
  to `~/.local/bin`, which the codespace terminal's PATH carries. A failing
  link is one line, not a failure.
- **Configure.** The key is read env-file-first —
  `LITELLM_OPENCODE_GO_API_KEY` (the claim lane writes the file, not the
  process env), fallback `OPENCODE_GO_API_KEY` (the workspace-side name),
  then the process environment; tolerant like `build_plan`, a missing or
  unparseable file simply means "no answer", and no key at all is a quiet
  skip. The store written is opencode's own file:
  `$XDG_DATA_HOME/opencode/auth.json` (default `~/.local/share/opencode/`
  `auth.json`, 0600) — **shape verified against a real on-disk store,
  2026-12-18** — a JSON object keyed by provider id, the Zen entry
  `{"opencode-go": {"type": "api", "key": "oc_sk_…"}}`. The naive
  `"opencode"` is the legacy id (our own `_canonical_ai_default_provider`
  has always aliased `opencode → opencode-go`), so a presence under either
  id counts as "the operator already chose one": it wins, one `say()` names
  the winner, no rewrite. A file that is not a parseable JSON object is
  left byte-for-byte alone, named. Otherwise the entry merges with every
  other provider preserved and the file lands atomically (tmp +
  `os.replace`) at 0600.
- **Seams.** The subprocess runner and the PATH lookup are injected
  (`run_web_installer`'s `opencode_run`, `_provision_codespace_opencode`'s
  `run`/`which`, resolved at call time), so no unit test touches the
  network.

Two small rides along. The devcontainer probe learned to wait: postStart
polled after a flat `sleep 3`, and any slow import on first boot answers
`installer probe: 000` — the ADR's own "a healthy boot says 200 in the one
place the user looks" would have lied on exactly the boots that worked. It now retries up to 120 s and prints whatever verdict it reaches;
the kiosk's Chromium launches the same way instead of its flat `sleep 6`
(an eager kiosk paints connection-refused over the whole desktop).
`test_devcontainer.py` pins both wait-loops against a regression to flat
sleeps.

**Verification:** `tests/unit/test_codespace_opencode.py` — the guard
no-ops (not-a-codespace, no-home), the install skips (PATH and pinned-home
shapes), the pin on the bash end with the 180 s ceiling, template-pin
lockstep, the 0600 create (XDG override included), the never-clobber under
both provider ids, the merge that preserves other providers, corrupt and
non-object stores left alone, the quiet no-key skip, the invalid env file,
installer failures (exit and raise) that still seed the key, the symlink
lane and its one-line failure, and the wiring: the step runs inside
`run_web_installer` behind the server bind (a page that answers beats a
page that 502s behind a 180 s install ceiling), through the seams.

### Same-day correction (operator): dedicated keys, and it's OpenCode GO

Two fixes to the addendum above, landed with it still fresh: (1) the
captured credential is the OpenCode **Go** key — provider id `opencode-go`,
the id the store itself showed — and "Zen" was the endpoint's name, not the
product's. (2) The CLI must not share the key the stack pushed to LiteLLM:
revoking the CLI's access should not reach into the proxy, or vice versa.
The seed therefore reads ONLY dedicated names: `OPENCODE_GO_CLI_API_KEY`,
pasted into the claim form (OpenCode's console docs are explicit that **no
API key may create personal keys**, so minting-by-API is the provider's
door, not ours — the claim verifies the paste against the same models
endpoint it already uses), and `OPENROUTER_CLI_API_KEY`, minted by the same
claim form through `POST /api/v1/keys` when the operator names it (same
provisioning requirement, and same useful failure text, as `create_new`).
OpenRouter seeds whenever its key exists — with or without the Go key; the
no-clobber rule is per provider, so an operator-owned `opencode-go` entry
never blocks the OpenRouter door. When only the shared pair exists the boot
SAYS so explicitly rather than quietly seeding it: the isolation rule cannot
rot into a silent no-op. Both new keys join `OPERATOR_ONLY_ENV_KEYS` (the
VPS runs LiteLLM, not the CLI — the box has no business seeing them) and
the redaction set. The claim title moved to "OpenCode Go API key".

### Same-day correction 2 (operator): the installer must open ITSELF — one
### auto-open port, and the banner link is the forwarded URL, not localhost

The clean-attach pass over-corrected. The operator's actual goal is a zero-click
first experience: attach → the installer is already open, as a tab. Measured
root of the confusion: in the **web** editor a browser has no localhost, so a
clicked `http://localhost:8765/` terminal link opens an `?ew=true` **editor
window**, never the app — which is what looked like a window storm on the
operator's screen (this box's port was already `silent`; every extra tab was a
link click). The forwarded app URL (`{name}-8765.app.github.dev`, cookie-auth
as the operator, already allowed by the Host gate) loads the wizard directly —
verified from the operator's logged-in profile on the reference box, tab title
`dokploy-wizard — web installer`, one tab, no redirects.

Final lane: 8765 returns to `onAutoForward: "openBrowser"` and is the ONLY
port carrying it, so each attach opens exactly one wizard tab (the kiosk
sibling keeps 8765 `silent` — its screen already shows the app — with noVNC
still the one openBrowser door); the attach banner and the postStart echo
print the forwarded URL, not localhost, so the second door is one click in
either editor. The earlier addendum's measurement stands (every auto-forward
kind is a `window.open` in the web editor); its conclusion is superseded —
with a single openBrowser port that is precisely the feature, not the storm.

### Same-day correction 3 (operator): the `?ew=true` windows were OUR banner

Correction 2 blamed multi-port opens and clicked localhost links and left the
attach script's `code --command` clean-room calls untouched. On the next
drive the trust dialog told the truth: clicking "Trust and continue" produced
two `?ew=true` editor windows for the operator, six on the automation profile
across three re-attach events — always an even multiple of the two workbench
calls, and the commands never landed (sidebar stayed visible on every
attempt). Mechanism: `code --command` routes into a CLIENT WINDOW, and when
the web client is still loading or under the trust dialog the window router
ANSWERS BY SPAWNING ONE to run the command in. A shell script that pokes the
workbench is therefore structurally unsafe on the web editor: it multiplies
windows exactly when the operator least wants them. The banner is now a pure
echo (banners cannot open windows); the quiet desktop is declarative
(`customizations.vscode.settings`, applied on first paint in every window);
the pin bans `code --command` on executable lines of the attach script. The
single-port `openBrowser` lane from correction 2 stands — the auto-opened
wizard tab itself was never the problem, and never re-fires per command.

## Addendum (2026-12-18) — the kiosk is the default; the headless lane is parked

The ADR-0041 drives decided it by measurement: Contabo's Cloudflare edge
answers the Codespace's datacenter egress with an interactive bot-check that
no headless patience lifted (65 s of "Just a moment…"), and ADR 0041's rung 4
is precisely the lane that survives that: a display with a human looking at
it. So the two devcontainer configs SWAPPED PLACES —

- `.devcontainer/devcontainer.json` is now the kiosk (desktop-lite +
  `chromium --kiosk` fullscreen at the installer; noVNC 6080 the single
  auto-opened tab), carrying everything the headless default had earned:
  `--extra claim`, the `install-deps` pre-install, the setsid-detached
  daemons, the waiting probe, and the forwarded-URL banner lines;
- the web daemon launches under `env DISPLAY=:1` — load-bearing: the doors
  pick headless from the SERVER's environment, so without the export the
  kiosk would drive its browsers invisibly and rung 4 would show nothing;
- **noVNC is passwordless by decision** (the feature default `vscode` is
  explicitly waived): the handshake is localhost-only inside the box and the
  only door a visitor passes is GitHub's own private-port login — you cannot
  reach the desktop without already being signed in to the codespace, so a
  second password would guard nothing and cost a type per tab;
- the fast headless twin is parked at `.devcontainer/parked/headless/` —
  TWO levels below `.devcontainer/`, beneath Codespaces' one-level config
  discovery, so no picker lists it and no create builds it; reviving it is
  a file move (its header carries the recipe and the reason: it comes back
  the day the gate is proven silent or Contabo relaxes cloud-IP rules).

The parked lane stays tested (its own test pins the image, the claim deps,
the openBrowser promise, and the parked-path shape), so the shelving cannot
rot silently.

**Same-day correction (first kiosk-default boot).** The inversion box came
up with the noVNC desktop alive but the screen a frozen connection-refused
wall: the kiosk launch's 120 s wait budget expired while the web boot was
still self-provisioning OpenCode (minutes, by design, ADR 0040 addendum),
so chromium started against a closed port and a kiosk has no retry. The
launch is now an UNBOUNDED detached waiter — poll every 5 s, exec the
browser the moment the port answers (test-pinned: `while ! curl`). A human
F5 recovers an already-painted wall; the waiter means the next boot never
raises one.

## Supersession note (2026-12-19)

The DESKTOP STACK this ADR inverted to (desktop-lite: Xvfb + TigerVNC +
x11vnc + fluxbox) is superseded by ADR 0042's Wayland hybrid as the default
`.devcontainer/` config; the X11 lane parks at
`.devcontainer/parked/fluxbox/`, buildable and test-pinned. Everything this
ADR proved about the lane itself — private-port auth as the gate, the one
auto-opened tab, the pure-echo attach banner, the portable bundle, the
persistent lane logs — carries into the new default untouched.
