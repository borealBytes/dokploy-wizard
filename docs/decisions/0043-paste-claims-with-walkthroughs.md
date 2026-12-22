# 0043. Claims roll back to paste-with-guidance; the sign-in doors and desktops park

Date: 2026-12-22
Status: Accepted

## Context

ADR 0041's sign-in doors landed complete: the form asked for a login, the
wizard replayed it headlessly on the provider's own pages, harvested the
credential from the logged-in session, and proved it before writing. ADR
0042 supplied the seat the ladder's rung 4 demanded — a Wayland hybrid
desktop whose noVNC tab gives the human one checkbox to tick when a
Cloudflare bot-check refuses a datacenter IP. Drives 1–8 closed every
mechanical failure (obituaries I–V, the wall-hold window, the inert-form
strip, the `spawn ETXTBSY` install lock); by 12-19 the lane was confirmed
end to end on a real box.

And the whole era blocked on one thing that cannot be engineered away:
**every door drive needs the operator's real portal password.** The
measured drives used dummy credentials — enough to prove the machinery,
never enough to harvest a real key. The first real drive asks the human to
type their Contabo (or Google) password into a form on a codespace URL and
trust the replay — for the exact beginner audience the wizard serves, that
is a harder ask than copying a key that the same wizard will verify before
writing anything. Meanwhile the paste lane ADR 0038 built first was
already complete: verify-before-write at the provider's own endpoint,
secret rotation, second-user invites, receipts that name every trap. The
doors added convenience for the credential-fetch, and in exchange loaded
the project with a headless browser stack, a display server, a VNC seat,
a wall-hold protocol, and a browser-install race lock.

## Decision

**Roll the doors back; keep the learning; keep the hand-offs that are
native.** From this commit a claim is one of exactly two things:

- a **native provider handshake** where the provider offers one:
  OpenRouter's OAuth PKCE round (the hub is a real client, the key returns
  over `/{slug}/callback` and writes itself), Cloudflare's device pairing,
  the Tailscale claim lane. These stay because the provider *designed* the
  browser hop — it is not us impersonating a human.
- a **paste field with beginner-grade guidance** everywhere else (Contabo's
  four values, NVIDIA's `nvapi-`, OpenCode's `oc_sk-`, the CLI-key twins):
  the exact provider page linked, numbered steps that spell every button
  label, the measured traps named in the copy ("this page holds TWO
  passwords"; "the key shows exactly once"), written for someone whose
  only login experience is Google/Gmail and who does not yet know what an
  API key is.

The guidance is a single data source (`claim_gateway/walkthroughs.py`,
`Step`/`Walkthrough`); the hub renders it inline on the form page (so the
published gateway, the installer's `/gateway/` mount, and the TUI pop-up
all show the same copy), and the TUI renders the same records as numbered
plain text in the claim modal (`as_text()`). Optional redacted screenshots
per step ride the hub's `/assets/<slug>/<name>.png` lane (PNG-only,
resolve-guarded). **PII rule:** captured from a real account, committed
through the studio's character-precise redaction (email, display name,
avatar, card digits, key fragments) — an unredacted capture is a bug.

Deleted: `claim_gateway/browser.py` (git history and ADR 0041 keep the
code and every measurement), the hub's worker-thread door lane + progress
stream, the kiosk default. `.devcontainer/` returns to the headless
installer twin as the default (python:3.12, one auto-opened port, no
display server), and BOTH desktop eras park two levels deep
(`parked/fluxbox/`, `parked/hypr/` — test-pinned, one file-move from
reviving). `browser_profile.py` survives: the tailnet claim's console
browser still needs the profile-lock discipline, and `install_lock` stays
as the drive-8 lesson for every future browser lane. The hypr stack is
explicitly noted as the proven shape for a future **Coder workspace
desktop** — the boot forensics, kernel answer, and readiness loops were
paid for there anyway.

## Consequences

- The codespace is again "just host the single-page thing": no seat, no
  VNC, no wall-hold, no browser race — and no portal password ever typed
  into our form (an actual security simplification: the wizard sees keys,
  never the operator's passwords).
- Beginners do more clicking at the provider — but every step is spelled
  out where they already are, and nothing is written that the provider
  itself has not verified.
- Playwright remains installed in the codespace (`--extra claim`) for the
  Tailscale claim lane; that is the only product browser left standing.
- Pins the rollback leaves in tests: every overlay provider has exactly one
  walkthrough (no orphans, no lane without guidance); `as_text()` numbers
  the steps and spells every URL (no dangling `LINK`); the form embeds the
  fieldset with a real anchor; `/assets/` is PNG-only, traversal-guarded,
  and the default devcontainer carries no desktop vocabulary at all.
- If the doors ever come back, they come back for the *device* half of the
  audience (a phone-friendly magic-link lane, a real OAuth client per
  provider) — not as password replay. ADR 0041 stays the field guide.
