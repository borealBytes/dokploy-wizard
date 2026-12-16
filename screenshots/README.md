# Screenshot studio

Every README gallery image is captured by this studio, from the **live box**,
and redacted **deterministically** — no hand-drawn boxes in an editor, no
unrepeatable manual flow. `make all` against a freshly proven box reproduces
the whole gallery byte-comparable modulo page churn. Three areas are
documentation illustrations outside that loop, because the tour gallery does
not list them (they are prose aids on specific doc pages, not the per-app
gallery): `cloudflare/` shows vendor screens (the cf-CLI device pairing page)
that no box hosts, captured headlessly against the public URL — no session,
hence nothing to redact; `security/` shows the box's own edge telemetry — the
GoAccess report and CLI transcripts — captured through an SSH tunnel (the
report port is tailnet/loopback-only, never public) and cropped above the
fold so the visitor tables that carry client IPs stay out of frame;
`tui/` shows the terminal installer (ADR 0035) — no box is involved: the
screens render headlessly through Textual's Pilot with synthetic data
(example.com, TEST-NET addresses), exported as SVG and rasterized with the
same Playwright Chromium the studio already drives:

```bash
python3 screenshots/tui/render.py                   # 12 SVGs → /tmp
rsvg-convert -w 1200 /tmp/tui-mode.svg -o screenshots/tui/tui-mode.png  # or any rasterizer
```

The gallery's AREAS tuple (`tour_gallery.py`) does not include `tui/`, so
`make all` and TOUR.md never touch it; `docs/tui.md` embeds the frames
directly.

## How it works

1. **Capture** (`studio/capture.mjs`, Playwright Chromium): drives the real
   URLs of a running stack (login → navigate → act), then walks the rendered
   DOM and records a **character-precise rectangle for every redaction
   pattern hit** (`Range.getClientRects`) into `raw/<shot>.meta.json`.
   Raw PNGs are kept (gitignored) so redaction can be re-run forever.
2. **Redact** (`studio/redact.mjs`, sharp, no browser): blurs every recorded
   rectangle (with a small pad) and appends the caption bar defined in the
   playbook. Output lands at `screenshots/<area>/<shot>.png` — committed via
   Git LFS (`.gitattributes`).
3. **Fail-closed**: the redaction list is data (`redact.env`), the scan is
   exhaustive, and every final image ships a caption that spells the box's
   domain as `«your-domain»`. A shot is only trusted after the post-blur
   report and a human/vision pass.

What gets blurred and what stays:

| Stays visible | Blurred |
|---|---|
| subdomain labels (`gitea.`, `coder.`, `filex.`) | the root domain itself |
| the `dokploy-wizard` provisioner account | operator login, real email, org |
| wizard-managed key/label patterns | tailnet peer labels, box IP |
| `«your-domain»` captions | any literal root-domain text |

## Playbook

`studio/playbook.cjs` is the shot list: id, output area, login identity,
navigation steps, explicit extra blur selectors, and the exact caption text.
Add a shot = add an entry; nothing else moves. Paths template `{owner}` (the
actor's login), `{org}` (STACK_NAME — the Casdoor org name IS the stack
name), `{root}` (the root domain), and `{ws}` (the deterministic default
workspace name). A `{follow: <selector>}` step reads the href of a live link
and navigates in-tab — the right lane for Coder's subdomain app tiles
(OpenCode Web, Hermes Desktop), because the wildcard URL shape
(`{slug}-{workspace}…`) is the server's business, not the playbook's. The
coder lane reaches workspace apps exactly the way a person does: workspace
list → the row's own app tile href → settle → shoot. Under `CASDOOR_FRONT_DOOR=1` every login function rides the door —
seed the service's own login route, follow (or click into) the Casdoor
bounce, sign at the shared form, land back with the session — with each
service's local form kept as the flag-off fallback, and the door itself is a
gallery area (`door/`: form, portal launcher, the three purpose groups, one
person's Groups column).

## Re-shooting on a new box

```bash
# 0. the box is up: `dokploy-wizard-remote proof` just passed
cp screenshots/redact.env.example screenshots/redact.env   # fill YOUR values
chmod 600 screenshots/redact.env
cd screenshots
make build
make all                       # seeds the demo prop first (the prop forces one
                               # identity-reconciliation pass and polls, so the
                               # multi-user shots never race the 5-min cadence),
                               # captures every shot, redacts, then tears the
                               # prop down
                               # or: make shot SHOT=gitea-profile
                               #     make demo-seed / demo-status / demo-teardown
make door-verify               # ADR 0020's lock: a brand-new browser context
                               # asserts the Coder login page carries ZERO
                               # email/password inputs, signs in through the
                               # Casdoor door, and proves the landing is the
                               # workspace area on an oidc-typed session.
```

Point the studio at non-default URLs with `--url=service=https://…` appended
to the capture command, and record a demo reel with `--video` (raw WebMs land
in `raw/video/`, also gitignored until a reel is cut).

## The demo prop (seed → capture → teardown)

Several surfaces only prove anything with a *second person* present
(`coder-users`, `filex-people`, `litellm-users`, the walkthrough strip), so a
`demo` account is seeded for capture. On a door box the prop IS the
walkthrough: one `add-user` POST at Casdoor (exactly what the console does),
then the product's own identity reconciliation springs the Gitea account and
login weld, the FileX account and private storage, and the LiteLLM user. The
prop TRIGGERS that pass (`systemctl start dokploy-wizard-identity.service` —
the same oneshot the 5-minute timer fires, and the timer stays the unattended
path) and polls the lanes, failing loudly rather than photographing a painted
set; waiting passively for the cadence instead is what cost the first full-door
shoot pass two walkthrough frames.
Only the Coder workspace (a person's own click, and the row that would JIT at
their first login) is prodded by CLI, riding the wizard's stored token because
the door welds the password login for everyone. It is a prop, not a fixture:
`make all` ends with `make demo-teardown` — consumer lanes first, the Casdoor
row last — and nothing demo-shaped survives the run; `make demo-status`
reports the footprint across casdoor, coder, gitea (incl. the ledger), filex,
and litellm. `studio/../demo_prop.py` rides each service's own door with the
wizard's own tokens (measured API/CLI shapes in its module docstring), so the
removal is the same lane a real person's would be, and the gitea-identities
ledger converges by itself on the next coder pass (the identity sync untracks
a claim whose account exists nowhere).

## Walkthrough lane (second person)

The strip under `walkthrough/` is the new-human story end to end: the row at
the door, Coder's single option, the JIT first login, the welded Gitea landing
with no linking hoop, and the sprung profile:

```bash
make demo-seed   # one Casdoor row; forced identity pass converges the lanes
make shot SHOT=walkthrough-casdoor-user && \
  make shot SHOT=walkthrough-login && \
  make shot SHOT=walkthrough-workspace && \
  make shot SHOT=walkthrough-gitea-dashboard && \
  make shot SHOT=walkthrough-gitea-profile
make demo-teardown   # the gallery showed a visitor; the box keeps no stranger
```

The `~/shared` act (`shared/`) needs the same setup twice: write a file from
the deployer's workspace, join as demo, watch the same bytes appear, restore.
The FileX versions shot then shows one file with two version rows — each
with its own Restore — the whole promise of the pack in one image. (The
rows carry number, timestamp, and size; the author column lives in the
share, not the row — box-measured, keep captions honest to that.)
