# Codespaces lane + portable bundle — plan of record

Captured 2026-12-17 alongside ADR 0040 (which carries the decision and the
measured facts; this file is the execution map and the parked-lane archive).

## The entry-lane analysis (why A is the default, B the sibling, C parked)

Three ways to show the installer from inside a codespace were on the table:

**A. Preview-tab lane (SHIPPED — the default config).** Port-forward
8765 (private) + `onAutoForward: "openPreview"` → VS Code's Simple Browser
tab is the installer; the operator's real browser works with the same URL.
Zero image weight; downloads/exports ride the browser natively (the zip
lands on the operator's machine — that is how files get out); reload or
re-attach re-serves the page, `postAttachCommand` re-applies the clean
room every start. The tab can be closed — soft lock, correct trade.

**B. Kiosk via `desktop-lite` (SHIPPED — sibling config at
`.devcontainer/kiosk/`).** Xvfb + noVNC + Chromium inside the codespace,
`chromium --kiosk` pointed at the installer: the wizard is the whole
desktop, back-space is a wall. noVNC (6080) rides GitHub port auth — the
"noVNC with no password" question answered by the platform. Costs ~1 GB of
desktop packages and a pixel stream; kiosk downloads land inside the
codespace. Bonus: the display also makes the ADR 0037 headful tailnet
claim possible in a codespace (that ADR's long-standing headless-sign-in
v2 item).

**C. DIY screencast (PARKED — the "Codium renders it" instinct, made
real).** Headless Chromium inside the codespace, driven over CDP
(`Page.startScreencast` → JPEG frames pushed to our own pane at
`/browser`; `Input.dispatchMouseEvent/KeyEvent` posted back). Stdlib-able
if the frame pump rides HTTP long-poll instead of websockets (quick
tunnels buffer; ADR 0038). Crisp text over low bandwidth; chrome and
lock-in are ours. Design sketch for whoever picks it up:

- one `BrowserLane` mirroring `_Lane` (start/stop owned by the server);
- `chromium --headless=new --remote-debugging-port` inside the container,
  CDP over `http://127.0.0.1:<port>/json` (loopback, no Host gate issues);
- frame delivery: `GET /api/frame?lane=browser&since=N` long-poll (the
  no-SSE rule survives), each answer a base64 JPEG + cursor;
- input: `POST /api/input` with `{x,y,key}` → `Input.dispatch*`; the page
  maps its own mouse events 1:1 (no CSS scaling — pin the viewport);
- lock: the pane has no URL bar by construction; the only navigation is
  ours;
- the export escape hatch it was meant to solve (files inside the box) is
  already solved by the bundle download on lanes A/B, so C is a nicety.

## Why the bundle is the load-bearing feature, not a Codespaces garnish

Codespaces auto-pause/auto-shutdown is designed disposability: the codespace
is an execution room, the **bundle is the artifact**. Rerun's
convergence-first behavior (ADR 0007) means a fresh codespace + imported
bundle + one Run click re-adopts the stack; nothing about modify assumes the
box remembers us.

Shape (all pinned by ADR 0040's verification list): zip, format
`dokploy-wizard-bundle/1`, allowlist = `.install*.env` + `*.ssh_ed25519*`
siblings + state dir (default in, one checkbox out), AES-256 optional
(password on export, password on import — the wizard reads its own bundles
and so do 7-Zip/Keka; Windows Explorer's password support is legacy
ZipCrypto only, which is why the flash says "AES-256" explicitly), 64 MB
cap, traversal refusal, 0600 writes. The TUI twin writes beside the env
file (no browser in the loop) and imports by typed path.

## Resume honesty

Lane logs persist under `<state dir>/webui/lanes/` (redacted at the write
boundary, truncated when a lane resets, `lanes.json` carries states + rc +
open overlay). A lane that died "running" comes back **done + interrupted**
with the marker line, not blank. The store is best-effort by design: a
read-only state dir disables it quietly (test-pinned).

## The multipart fix (found mid-build, shipped in this pass)

`fetch(FormData)` is always multipart; `do_POST` only ever ran `parse_qs`,
so every browser click since ADR 0039's fetch pass died on the token gate —
the unit clients were curl-shaped (urlencoded) and never reproduced it.
`_split_multipart` (stdlib `email` walk) now parses the browser's real
shape: text parts → fields, file parts → uploads. The import lane needed
it; the 403 saga ended because of it. Regression-pinned by
`test_multipart_post_from_the_browser_lane_reaches_the_plan`.

## Operator checklist for the first fork drive

1. Fork → New codespace → pick the branch with `.devcontainer/`.
2. Watch the Ports tab: 8765 private; the Simple Browser tab opens itself.
3. (Optional) `Settings → Codespaces → Idle timeout` up before a cold run.
4. Fill the form, Save, Run. Pause/resume any time — the lane says
   "interrupted", Run converges.
5. Export bundle (type a password) → the zip downloads to your machine.
6. Fresh codespace → Upload & import → the dropdown lights up → load → Run.
7. Want the shareable PIN link anyway? `web --publish` from the codespace
   terminal works exactly as in ADR 0038 (the GitHub prefill can name the
   PIN mailbox when the token has scope).

## Known edges

- Private ports authenticate the *creator*; org members need `org`
  visibility (Ports panel or `gh codespace ports visibility`).
- `GITHUB_TOKEN` in a codespace defaults to repo scope — expect the prefill
  note, not an email, on forks (the personal access token lane can scope
  `user:email`).
- The kiosk's Chromium downloads land inside the codespace; the bundle's
  download anchor still works there, it just saves into the box (Explorer
  → Download action gets it out).
- Quick tunnels keep every caveat when used from inside a codespace —
  this lane avoids them, it does not fix #1752.
