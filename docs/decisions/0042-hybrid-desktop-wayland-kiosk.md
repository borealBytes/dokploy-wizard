# 0042. Hybrid desktop for the Codespaces kiosk: Hyprland + wayvnc + hypruse

Date: 2026-12-18
Status: Accepted — DEFAULT lane 2026-12-19, **PARKED 2026-12-22 by ADR 0043** (moved whole to `.devcontainer/parked/hypr/`; the headless lane is the default again)

## Context

ADR 0040's inversion made the desktop kiosk the default Codespaces config
(desktop-lite: Xvfb + TigerVNC/x11vnc + noVNC + fluxbox), and ADR 0041's
ladder made that desktop load-bearing: rung 4 is "a human watches the door
browser and ticks the Cloudflare box through noVNC." Two problems with the
X11 stack as that foundation:

- **Stall risk.** x11vnc is unmaintained; the entire Wayland side of this
  problem (Hyprland, wayvnc, noVNC, hypruse, hyprmasq) had commits within
  days of the decision to move.
- **The human is the only seat owner.** The door's CF-gated moment needs one
  click on a checkbox that lives in a VISIBLE browser Playwright does not
  control. Under fluxbox that click is human-only; the agent has no way to
  see or touch the screen.

A research handoff (2026-12-18) specified the alternative stack; this ADR
adopts it for the box and records every pin that survived verification.

## Decision

Replace the X11 desktop with a **Wayland hybrid** as a new lane at
`.devcontainer/hypr/` (opt-in via `--devcontainer-path` until its first boot
is measured; the inversion parks the fluxbox lane):

- **Hyprland** on a headless output (`monitor = headless,1920x1080@60,auto,1`),
  software GL (llvmpipe — the VM has no GPU), run systemd-free under
  `dbus-run-session` with `HYPRLAND_NO_SD_SESSION=1` (TODO-MEASURE first
  boot: if the flag moved, the boot fails loud into the creation log).
- **Pin: 0.57.2** from `ppa:cppiber/hyprland` (wiki-referenced community
  PPA; slug and noble publication VERIFIED against Launchpad 12-18 — the
  `hyprland-ubuntu-ppa` team path 404s). 0.57.2 is deliberately the version
  **hyprmasq** pins, so the per-agent-virtual-pointer plugin (libei) is one
  package away when simultaneous agent+human use matters.
- **wayvnc + websockify + noVNC** from noble's own universe (wayvnc 0.7.2 —
  older than the handoff's v0.10.2; noted as an upgrade slot, sufficient for
  seat view+input). `wayvnc -r` renders the cursor server-side so viewers
  and agent screenshots agree. Same port (6080), same `/vnc.html` path, same
  passwordless decision (GitHub private-port auth is the gate — ADR 0040).
- **hypruse** (`uv tool install`, PyPI, MCP) is the AGENT'S HANDS on the
  seat: window tree, screenshots, click-by-name, keyboard — over Hyprland's
  socket, no X, no ydotool, no portals. It is auto-registered into the box's
  opencode config at boot. Safety envs the ADR commits to: `HYPRUSE_CONFINE`
  and `HYPRUSE_STRICT` (the agent yields when the human takes the seat) are
  the flags to reach for the day the box runs agents unattended.
- **The kiosk browser becomes the project's own Playwright chromium**
  (`kiosk.py`, persistent profile under `~/.dokploy-wizard/kiosk-profile`):
  on noble the `chromium` deb is a snap stub that cannot run in a container,
  and this removes the last third-party browser — one pinned binary serves
  both the kiosk and the doors, so a human tick in the kiosk profile and a
  door pass share cookies by construction.

**Division of labor (the operator's rule, recorded):** Playwright stays the
deterministic page driver — every selector, receipt, and self-repair in ADR
0041 is untouched. hypruse drives the SCREEN (observation, seat clicks
outside any Playwright context — the CF checkbox first). The noVNC human is
the fallback for both, not a permanent step.

## Local-build verification (pre-boot, docker)

The lane was first run through `@devcontainers/cli up` on the operator
machine: the original image ref (`ghcr.io/devcontainers/base`) DOES NOT
EXIST — anonymous pull answers DENIED, and the first Codespaces attempt
wedged its lifecycle silently on the typo (`state=Available` while the
build was dead: Codespaces does not surface build failure in the box
state). Corrected to `mcr.microsoft.com/devcontainers/base:ubuntu-24.04`
(manifest 200, pulled, booted). The apt set was then install-simulated
inside the base: `xorg-xwayland` is the Debian spelling; noble ships it as
**`xwayland`**. Verified candidates on noble: hyprland **0.57.2-1ppa3**
(PPA), wayvnc **0.7.2**, noVNC **1.3.0**, websockify **0.10** — the handoff
asked for noVNC 1.7.0; 1.3.0 is what noble carries (same upgrade slot as
wayvnc; apt keeps the lane to distro+PPA only, which is the point).

## Base-image flip

The lane moves base `mcr.microsoft.com/devcontainers/python:3.12` (Debian
bookworm — no hyprland package until Debian 14) to
`ghcr.io/devcontainers/base:ubuntu-24.04`. noble's apt python3 IS 3.12, so
the uv bootstrap carries over; pip gains `--break-system-packages` (noble's
marker). `remoteUser` stays `vscode`.

## Considered

- **Stay on desktop-lite + xdotool** (the X11 equivalent of hypruse):
  rejected — x11vnc is the stalled component the move is about.
- **niri + niri-computer-use**: same shape, thinner tooling today; Hyprland
  won on plugin maturity (hyprmasq) and the PPA.
- **hyprmasq now**: deferred — its maintenance tax (pin, rebuild on upgrades)
  pays only when agent and human fight over the cursor; single shared cursor
  + HYPRUSE_STRICT handoff is fine for one operator.
- **Ubuntu 26.04 base** (newer apt hyprland): the devcontainer tag catalog
  pinned to -24.04 for reproducibility; the PPA covers us either way.

## Consequences

- The lane is a **second devcontainer** until booted; tests pin its shape
  (image, PPA slug, package set, the snap trap, setsid discipline, the
  socket-fail-loud guard, wayvnc/websockify lines, the panic bind, the seat
  handoff file, kiosk persistence).
- `DISPLAY` for the web daemon no longer says `:1` — it comes from Hyprland's
  own Xwayland child via `/tmp/hypr-xenv` (the exec line that mints it runs
  inside the compositor, so the value is whatever this version actually uses).
- Version drift: apt takes the newest PPA build; the pinning discipline for
  `hyprland` joins the digest lane's roster the day the hybrid becomes the
  default (ADR 0032 shape — noted, not yet wired).
- First boot TODO-MEASURE list: `HYPRLAND_NO_SD_SESSION` name, socket path
  (`$XDG_RUNTIME_DIR/wayland-1` vs `hypr/` subdir), wayvnc HEADLESS-1 output
  name, websockify static route, hyprland env-export format. Any fix is one
  line in the lane's files; the boot fails loud, never wedges quietly.

## Addendum (2026-12-18, first local boot) — the allocator wall and vkms

The local lifecycle (plain docker, no CLI) booted the real packages clean —
hyprland 0.57.2-1ppa3, wayvnc 0.7.2, noVNC 1.3.0, hypruse — and then Hyprland
died in `CBackend::create()`. The source chain, measured on aquamarine 0.16:

- `CBackend` builds its **GBM allocator from the first backend with a DRM
  fd**; the headless backend reports `drmFD() == -1`, and Hyprland 0.57.2
  never requests the one allocator-free backend (Null).
- No DRM fd ⇒ `CRIT: Cannot open backend: no allocator available` ⇒ crash —
  **even for a pure-headless compositor**. `HYPRLAND_BACKEND=headless` is a
  no-op here; the headless-first ordering is compiled in.

The fix the ecosystem uses for GPU-less VMs: the kernel's **vkms** virtual
card, which gives GBM a (software, llvmpipe-backed) render path. The lane
ships it: `runArgs` gains `--cap-add=SYS_MODULE` and the VM's
`/lib/modules:/lib/modules:ro`; boot.sh modprobes vkms, then `mknod`s the
card/render nodes by hand (no udevd runs inside a container), and picks the
wayvnc output from `hyprctl monitors` instead of guessing HEADLESS-1 — the
last TODO-MEASURE falls as measured data. The ADR's TODO-MEASURE list
shrinks to: does the Codespaces VM kernel load vkms (the same question the
box answers; local kernel 7.0 ships vkms.ko.zst, verified present).

**Second wall (same boot, minutes later):** with DRM nodes present (666, the
real host cards leaked in for the local test) aquamarine STILL could not
open them — `libseat: Couldn't open device` on every card. libseat is a
client protocol; the container has no logind and no seatd, so there is no
seat SERVICE at all. The lane now launches Hyprland under `seatd-launch`
(spins a private seatd when no system one runs), and `seatd` (whose binaries include
seatd-launch) and `kmod` join the apt set. Chain of custody for the wall, in
order, all measured: allocator (vkms) → seat (seatd) → socket (probe) →
output name (hyprctl).

**Third wall (same boot):** with vkms card0 present at 0666 and seatd
answering, the open STILL failed — `EPERM` from `os.open` as **root**. That
is not DAC: docker's device cgroup denies every character device the
container is not given, and a hand-made node under a denied major is an
open() that never reaches the kernel's permission checks. `runArgs` gains
`--device-cgroup-rule=c 226:* rwm` (DRM's major). The wall chain is now, in
order, all measured: **allocator (vkms) → seat (seatd, root daemon + 666
socket) → cgroup (device rule) →** socket probe → output name (hyprctl).

**Fourth wall, and the TODO-MEASURE list dies (same local boot, minutes
later):** seatd answered and *still* refused every open —
`Could open device: client is not active`. Its seat is **VT-bound**, and a
container has no `/dev/tty0`: the client can never activate, so seat
arbitration deadlocks. noble's seatd (0.8.0) has no `--disable-vt`. The
answer was already inside libseat: the **`noop` backend**
(`LIBSEAT_BACKEND=noop`) — direct opens, no daemon, no VT; the
device-cgroup rule is the guard. `seatd` and `xorg-xwayland`/`xwayland`
leave the apt set. The wall chain, complete and measured:
**allocator (vkms) → cgroup (226 rule) → seat (noop)**.

Every remaining TODO-MEASURE fell as data in the same session:

- **HIS is minted, not settable:** Hyprland 0.57.2 ignores an inherited
  `HYPRLAND_INSTANCE_SIGNATURE` (hash-form signature dirs). boot.sh does
  `ls -t $XDG_RUNTIME_DIR/hypr | head -1` after the socket appears.
- **Socket layout:** wayland socket at `$XDG_RUNTIME_DIR/wayland-1`; IPC at
  `$XDG_RUNTIME_DIR/hypr/<sig>/.socket.sock`.
- **Output name:** `hyprctl monitors` answers **`Virtual-1`** — vkms' own
  connector (the DRM backend is alive on the virtual card, so no
  HEADLESS-1). A guessed name would have blinded wayvnc.
- **wayvnc 0.7.2 CLI:** no bare output positional — `-o`. The positional
  parsed as the BIND ADDRESS and died in getaddrinfo ("No address
  associated with hostname" for `HEADLESS-1` — the error message was the
  output NAME). Newer wayvnc takes it positionally; the `-o` shape is
  right on both.
- **Xwayland is lazy and untriggered** (never started in a headless boot),
  and a config `exec = sh -c '…'` is word-shredded by Hyprland's parser
  (single quotes are not quoting there). Both moot: the seat goes
  **Wayland-only** and the browsers go **ozone-native**
  (`--ozone-platform=wayland`, added by `_launch_args` only when
  WAYLAND_DISPLAY exists and DISPLAY does not — X11 lanes and CI
  untouched). `/tmp/hypr-xenv` is written by boot.sh, not by a config-exec.
- **EGL refuses software rendering on a leaked hardware card:** a local
  container sees the host's GPU in sysfs; mknod-ing every node let
  aquamarine pick the (driver-less) NVIDIA card and llvmpipe was denied.
  boot.sh now mknods **only vkms'** nodes — no node, no KMS device, no
  temptation; a Codespaces VM has no GPU anyway.
- **The sudo-HOME trap:** `sudo playwright install` files the browser under
  `/root/.cache` and the kiosk (user) never finds it. Browsers install as
  the remote user; only `install-deps` takes sudo. And the test container
  keeps its venv out of the repo (`DW_VENV`, since the mounted worktree's
  `.venv` belongs to the host interpreter).

The kiosk now paints, both ports answer, and the door lanes inherit the
same seat (browser.py pin covers the ozone arg).

## Addendum (2026-12-18, drive 5) — the doors get driven, and NVIDIA's real
shape falls out

The hybrid container is the first environment that ever GRADED the sign-in
doors end to end (the fluxbox boxes never booted with them). Three dummy
drives, then one DOM probe per refusal, all measured here:

- **Contabo (residential network)**: the Cloudflare pass AUTO-SOLVED —
  "Verification successful. Waiting for my.contabo.com to respond" — and the
  refusal snapshot was simply that redirect tail. Consequence: the
  bot-check patience set now includes "verification successful"/"waiting
  for" (a page mid-redirect is WORKING, not refusing), and the cap is 2×
  timeout + 60 s. The box's cloud IP keeps the checkbox wall (rung 4) —
  that branch is a Codespaces measurement, not a local one.
- **OpenCode**: lands Google's identifier page, fills it, and (for a
  nonexistent email) Google never shows a password field. The magic-link
  naming is the honest data path for a fake account; a real Gmail rides
  Passwd. No code change.
- **NVIDIA — three new walls, all now pinned**: (1) the consent wall is not
  one-shot — OneTrust banners re-appear and, at ngc, accepting can slide
  the PREFERENCE PANEL open; consent dismissal is now a per-iteration
  action (`SessionScript.dismiss_selectors`, short budgets), never a member
  of the one-shot advance list (click_any returns on FIRST match — the
  shared list let the banner eat the Sign In click twice). (2) The
  advance-click budget: an opportunistic selector that silently exists in
  an unloaded state burns the full actionability timeout, so nine optional
  dismissals at 20 s each starved the entire patience window — optional
  clicks now get 5 s. (3) **Step 2 is a cross-origin IFRAME**
  (login.nvgs.nvidia.com `/v1/create-account`, inputs `#emailAddress`,
  `#registration_password`, buttons Cancel / Create Account / Log In tab):
  Playwright's page-level ops do not cross frames, so `ReplayBrowser`
  gained `_first_match` — the one selector resolver, page + every child
  frame, poll until visible. For an unknown email the drive now reaches the
  create-account view and clicks its own Log In tab (the honest rung for a
  real account: same round trip, password form instead of the tab). The
  submit list carries all measured shapes: type=submit, Continue,
  button[name=login], 'Log In'.

The local drive also graded the LADDER as designed: each refusal embedded
the page's own words, every fix was one line, and nothing wedged silently —
boot log, lane log, and the noVNC screenshot of the door window on the
Hyprland seat (rung 4 made visible by the same boot that runs the doors
headlessly).

**Kiosk chrome (same box, minutes later):** `--kiosk` does NOT strip the tab
strip on the persistent-context window this Playwright build opens — the
noVNC screenshot shows the strip and omnibox over the installer. App mode
does: `--app=<installer url>` opens a chromeless window and the dwindle
layout tiles it across the whole output (measured: noVNC screenshot is now
pure page). The kiosk pin carries `--app=`, not `--kiosk`.

## Obituary (2026-12-18) — the first confirmation box, and the degrade rule

`hypr-confirm-1218` (basicLinux32gb, the hypr path at `6175c72`) answered
404 at the installer port for its whole life and was GONE (~34 min, API 404)
before its creation log could be read. The prime suspect is this lane's own
fail-loud: boot.sh **exit 1** when Hyprland never published a socket → the
postStart fails → GitHub treats the box as a failed provisioning and
reaps it. The VM kernel is a different animal from any docker host (the
local box's vkms rode a pre-loaded HOST module; a Codespaces VM loads its
own), so seat-up is a hypothesis there, not a fact — and a hypothesis must
never cost the box.

**The degrade rule (same commit):** boot.sh now prints kernel forensics
FIRST (`uname -r`, the `/lib/modules` trees, `modinfo -n vkms` on failure —
the creation log is the only witness a deleted box leaves), and a dead
compositor DEGRADES, never kills: `SEAT=0` skips wayvnc/websockify/kiosk,
the installer daemon starts anyway carrying **no display env** (the doors
fall back to headless via `browser_profile.has_display`, and the PIN gate,
forms, and run lanes are unaffected), `/tmp/hypr-xenv` is written with an
empty `WAYLAND_DISPLAY` (always safe to source), and the banner names the
degraded state. `exit 1` is pinned out of the script. The seat is a
niceety; the daemon must outlive it.

## Obituary II (2026-12-19) — box #2's silence, and the self-instrumented boot

The degrade rule worked: `hypr-confirm-2` stayed Available its whole life
(no provisioning reaping) — and served **nothing**. Not one port answered,
not even the ones GitHub's own runtime serves, and the creation log was
unfetchable from a token-only client (`gh cs logs` rides SSH — the
`admin:public_key` trap; the azure environment URL hides in the `environment`
field, which is null under a PAT). The CONTROL was decisive: a stray box
from the same account/network on the **default (fluxbox) lane** started
20 seconds later and answered 200 at 8765 with the same header — so the
lane, the probe, and the account were healthy, and the hypr build itself
was the dead thing. Root cause, measured against the base image directly:
`mcr.microsoft.com/devcontainers/base:ubuntu-24.04` ships **no
add-apt-repository** (verified: `command -v` empty), and the apt chain sat
in **postCreateCommand** — a lifecycle stage whose failure STOPS the
lifecycle. postStart never ran; boot.sh never existed to the box; my vkms
hypothesis never even got to vote.

**The self-instrumented boot (same commit):** the lane restructures around
one rule — *a stage that can fail must be a stage the box can outlive.*
- boot.sh is two acts: an ORCHESTRATOR (binds a stdlib `http.server 8766`
  on `/tmp/dw-bootlog`, execs its own stdout into `build.log`, detaches
  everything, exits 0 always) and a SEAT WORKER (same file, `--seat`): the
  idempotent desktop-set apt pass (VERIFIED PPA slug, no chromium/xwayland/
  seatd in the windows), the vkms forensics, the compositor attempt, and
  only THEN the daemon — so the daemon's display env matches the verdict
  (visible doors on success, headless fallback on degrade).
- The postCreate command keeps only the Python bootstrap (pip+uv, the
  shape the default branch has proven healthy for two eras).
- `GET https://{box}-8766.app.github.dev/build.log` now answers with the
  whole transcript — kernel, module trees, modinfo, every apt rc, the
  compositor verdict — with NOTHING but the codespace token, from ANY
  state of the rest of the boot. The creation log is no longer the only
  witness a deleted box leaves; the box carries its witness and serves it.

## Obituary III (2026-12-19) — box #3, the base image with no python, and the first-act bind

Box #3 (`hypr-confirm-3`) answered NOTHING — not even :8766 — for its whole
life while state=Available, and this time the survive-and-serve rule had
broken in a new place: the death sat **upstream of the evidence bind**.
The suspect chain reached `updateContentCommand`'s first line,
`python3 -m pip install --user 'uv>=0.5'` — and the base image, measured
directly, does not merely lack add-apt-repository:

    $ docker run --rm mcr.microsoft.com/devcontainers/base:ubuntu-24.04 python3 --version
    bash: line 1: python3: command not found

The **bare devcontainer ubuntu base ships NO python at all**. The fluxbox
trunk never had to notice: it runs `mcr.microsoft.com/devcontainers/python:3.12`
(Debian bookworm) — the ADR line "noble's own python3 IS 3.12, so the uv
bootstrap carries over unchanged" was simply false. And the mcr python
family has **no ubuntu tags** (measured against the mcr tag API: bookworm,
bullseye, trixie), while the PPA is noble-only — there is no image that is
both python-onboard and hyprland-able. The image stays plain
ubuntu-24.04, and the lane carries its own bootstrap in
`desktop/lifecycle.sh`:

- `updateContentCommand` and `postCreateCommand` are ONE-WORD dispatchers
  (`bash .devcontainer/hypr/desktop/lifecycle.sh <stage>`) — the script
  owns the ordering, and the ordering is: mkdir the evidence dir, bind the
  :8766 server **as the first act** (retried the moment apt delivers
  python3), and only then touch anything exotic. The python stack comes
  from PLAIN UBUNTU ARCHIVES (python3, python3-pip, python3-venv); the PPA
  and the desktop set are boot.sh's seat-worker pass, which runs while the
  evidence page is already live.
- Both stages end `exit 0` whatever failed inside (each failure is a log
  line in the transcript, not a lifecycle stop), and the script honors the
  same `DW_VENV` escape hatch boot.sh does (the mounted-worktree .venv
  belongs to the HOST interpreter).

Verified locally: the stage sequence (update-content → post-create →
boot.sh) produces a transcript beginning
`[hypr-life] evidence server bound`, uv syncs the extras, installs the
chromium libs, and the boot completes behind it. The failure mode the last
three boxes taught is now structurally gone: from the first command of the
first custom stage onward, every state of this lane answers
`GET :8766/build.log`.

## Obituary IV (2026-12-19) — box #4, the backgrounded postStart, and the heartbeat

Box #4 answered the evidence page (200 — the self-instrumentation held) and
registered its ports (502, not 404), but the transcript stopped after the
two lifecycle stages: **no orchestrator line at all — postStart never ran
to effect**. The wrapper's own shape was the crime: `mkdir && setsid bash
boot.sh > log &` **backgrounds the entire command list**, and the lifecycle
runner kills the postStart process GROUP when the command returns — the
kill landed before `setsid` could detach boot.sh. This is ADR 0040's own
measured lesson, walked into again two months later by backgrounding the
wrapper instead of detaching from inside the script.

Fix, same commit: **postStart is synchronous** (boot.sh already returns in
seconds — it setsid-detaches every daemon itself), its whole transcript
appends into the served build.log, and the stage's FIRST ACT is a dated
heartbeat (`[hypr-poststart] <ISO8601> uid=… cwd=…`) so "did the stage run"
is answerable from the evidence page in every future variant of this
failure. Pinned: no `&` on the boot.sh call, heartbeat present, boot.sh
dispatch present; the shape re-verified through the container lifecycle
simulation (banner now expands `${CODESPACE_NAME}` too — the echo had been
single-quoted).

Box #4 also proved the account/lane healthy end to date: update-content
apt-bootstrapped python3 in production, uv synced, chromium libs landed,
both stages exited 0 — the obituary III fix works on a real VM. What
remains unmeasured there: the vkms verdict on the Codespaces kernel (the
worker never ran), and the three door drives.

## Confirmed, and inverted (2026-12-19)

`hypr-confirm-5` booted green through the full chain: heartbeat → lifecycle
stages → desktop-set apt → **seat up on the VM** → kiosk painted (noVNC
screenshot of the chromeless installer) → all three doors driven from a
cloud IP with browser self-install behind them. The kernel question the
obituaries chased is answered: the Codespaces VM runs the **azure kernel
with no vkms module** (modinfo names it), so the lane's host-DRM fallback
is the PRIMARY path there — Hyprland opens the VM's Hyper-V synthetic card
(`/dev/dri/card0`), names the output **Virtual-1** (the same name vkms
uses locally, so `hyprland.lua` serves both worlds), and runs with
hardware cursors on the drm backend. vkms stays the local-container path.

The door grades at a cloud egress (dummy creds): **OpenCode** named the
Google magic-link wall honestly; **NVIDIA** fell to a NEW wall — its SSO
marks the email field's subtree `inert` mid-hydration (visible, unfillable:
60 silent actionability rounds, then a raw call log as the "refusal"), so
the driver now strips the inherited attribute before acting (`_clear_inert`)
and names any still-failed action with the page's own words; **Contabo**
parked on the interactive checkbox exactly as predicted — and the ADR 0041
rung-4 promise ("one human tick") was a LIE at that moment because the
refusal CLOSED the page there was nothing left to click. The wall now HOLDS
(`DW_DOOR_WALL_HOLD_S`, default 240 s, noVNC URL in the log line): the tick
resolves the open challenge and `cf_clearance` lands in the very profile
the later headless doors ride.

**The inversion (this commit):** `.devcontainer/hypr/*` → `.devcontainer/`
(scripts under `desktop/`, one level shallower — all in-script repo-root
computations moved with it), the fluxbox config → `.devcontainer/parked/
fluxbox/` (PARKED header, its ADR 0040-era pins preserved in the test file:
parked means BUILDABLE, not deleted), and the lane folder `.devcontainer/
hypr/` is gone so no picker lists a duplicate. Devcontainer commands are
unchanged in behavior: 8765 installer (silent), 6080 noVNC (the one auto
tab, passwordless), 8766 evidence (silent). ADR 0040's desktop stack is
superseded by this one; everything 0040 proved about ports, gates, and the
bundle carries over untouched.

## Obituary V (2026-12-19) — box #6, the re-exec'd worker that died at birth

The first DEFAULT-lane box (`hypr-default-1`, no `--devcontainer-path`)
proved the move healthy — stages rc=0, heartbeat, evidence bound, orchestrator
up, banner — and then the seat pass printed **nothing, ever**: installer
502 for its whole 35-minute watch. The one-line-earlier detached PYTHON
server survived its probes the entire time; only the detached
`bash "$0" --seat` re-exec died at birth. It lived under a plain local
`bash -c` with the identical command string (full container simulation,
kiosk and all) — the real runner's exec context differs in a way the
transcript cannot show, because the dying thing never got to write.

Fix does not need the mystery: **the boot runs inline** (seat pass included
— apt minutes are fine for a lifecycle command; Codespaces tolerates
minutes-long stages, as the desktop-lite era proved for years). Every
long-lived child is an inline-quoted `bash -c` setsid detach needing no
script path, and the script itself dying on return is harmless when its
work — detached daemons and a written verdict — is done. `bash "$0"` is
pinned out of the script; the kernel line now prints twice (pre-apt, then
full forensics) so the verdict exists even if apt dies; the degraded
banner-note returned with the inline structure (a DEGRADED boot says so in
plain text at the end of the transcript, pointing at the forensics above).

## Drive 7 (2026-12-19) — the default lane is green; the desktop's last race

`hypr-default-2` (created with NO `--devcontainer-path` — exactly what any
fork gets) booted the whole inline chain to installer-200 in ~3 minutes:
heartbeat, pre-apt kernel line, azure-kernel no-vkms verdict, host-DRM
fallback, compositor up, doors all driven. The wall-hold was measured doing
its job — Contabo held the checkbox page open for the full window with the
noVNC URL in the log line, then refused with the page's own words (nobody
was at the desk to tick; that's the design working, not failing). NVIDIA
got DEEPER after the inert strip: the email filled and the real
"Sign in with NVIDIA" form answered; the magic-link-shaped refusal on a
DUMMY address may just be "no account" — the real drive will tell.

One race closed the same day (found because the reporter screenshots the
seat, not just the HTTP codes): the IPC socket appears a beat AFTER the
runtime directory Hyprland creates, and a single `hyprctl monitors` attempt
raced it on the box — the fallback named the output HEADLESS-1, wayvnc
attached to nothing, and noVNC painted "Failed to connect" over a perfectly
healthy seat. The output name now reads through a 30 s readiness loop (and
re-selects the newest instance signature per pass, so the already-running
compositor reuse path can't pin a stale one either). The lesson generalizes:
the socket PROBE in the seat verdict waits, the name READ did not — a
compositor you can talk to about its socket is not yet a compositor you can
talk to about its monitors.

## Drive 8 (2026-12-19) — ETXTBSY: the seat paints, the doors refuse

`hypr-default-3` confirmed the readiness loop (`wayvnc output: Virtual-1`,
and the noVNC screenshot shows the Hyprland desktop with the chromeless
installer painting — the seat arc closes here). The doors then fell to the
boot's own success: all three refused with `spawn ETXTBSY`. The kiosk's
one-time `playwright install chromium` and the doors' launches are unsyn-
chronized siblings sharing `~/.cache/ms-playwright`, and whoever execs the
binary mid-unzip gets *text file busy*. The kiosk survives that silently on
its retry loop (it's the spinner in the screenshot); a door must not refuse
because a sibling was downloading the browser it wanted anyway.

Fix at the root, not with more loops: **one flock** —
`browser_profile.install_lock()` (`~/.dokploy-wizard/browser-install.lock`,
300 s deadline, yields UNLOCKED past it and on an unwritable home: a lock
must never become the outage the race wasn't). Every browser lane in the
project takes it around install+first-launch: `ReplayBrowser.__init__` and
`kiosk.ensure_browser` (whose existence re-check inside the lock is the
dedupe — a kiosk that waited behind a door's install skips the download
whole). The ETXTBSY word joins the repair vocabulary as the backstop for
whoever got there outside the lock (an older boot's kiosk): the repair path
re-installs under the lock and retries with a growing settle (5 → 15 → 45 s).
Container-proven with the box shape — kiosk install + two doors launched
simultaneously on a wiped cache: one install, two waits, zero refusals.

### Drive 8 closed the same day (box `hypr-default-4`)

The lock worked exactly as designed on a fresh box: all three doors logged
`signing in at the provider's own page…` with NO install line and NO
ETXTBSY — the kiosk's boot-time install had finished first, and the doors
took the lock, re-checked, found the binary, and launched (the dedupe path;
an unguarded sibling would still land in the settle loop). The seat
screenshot shows the installer fully painted through wayvnc — Config
dropdown, Portable-bundle block, server-side cursor and all. Contabo held
its wall for the full window (~4 min observed inflight), refused with the
page's own words only after nobody ticked, NVIDIA reached the real
`Sign in with NVIDIA` page past the inert form (a no-such-account signup
shape on the dummy address — the real drive will tell), OpenCode named the
Google wall honestly. The default lane is CONFIRMED end to end; ADR 0042
closes here pending only a real-credential harvest.

## Addendum 2026-12-22 — PARKED (ADR 0043)

The seat existed to serve ADR 0041's rung 4; with the doors rolled back
the desktop parks with them. The whole lane — `devcontainer.json`,
`boot.sh`, `lifecycle.sh`, `hyprland.lua`, `kiosk.py` — moved intact to
`.devcontainer/parked/hypr/` (two levels deep, below Codespaces' config
discovery, its repo-root math re-deepened, test-pinned at the new paths),
and the headless twin revives as the default installer lane. Every
measurement in this ADR stands: the azure-kernel/no-vkms answer, the
libseat `noop` wall, the Lua-lexer config, the discovered instance
signature, the wayvnc readiness loop, the install lock (which stays in
`browser_profile` for the tailnet claim's browser and any future lane).
The revival with the best odds is not codespaces: this stack is the
proven shape for a **Coder workspace desktop** — headless Hyprland +
wayvnc/noVNC needs no VM display, and hypruse gives the workspace agent
hands on the seat.
