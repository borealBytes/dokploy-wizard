# Roster-13/14 proof set & shot checklist (doors → verify → capture → docs)

Working checklist for the end of the Casdoor-door campaign: every door
box-proven, the gallery re-shot against the box, then README/AGENTS/docs
surgery for the Cloudflare-posture change (ADR-0029 direct-ingress state).
Order is law: **verify fully → capture → edit docs** — the docs describe
what the box demonstrably does.

## A. Door matrix (box truth)

| door | kind | surface | proven by | state |
|---|---|---|---|---|
| Casdoor | IdP (the door) | `door.openmerge.me` | form login 200/ok, 9 apps, 3 users, groups | ✅ box-proven (ledger + probe) |
| Dokploy | anchor, local form kept | `dokploy.openmerge.me` | login page shows local form (intentional, ADR 0020) | ✅ |
| Coder | OIDC, local form welded off | `coder.openmerge.me` | login-type-converted row + tile flows | ✅ prior sessions |
| Gitea | OAuth2 source | `git.openmerge.me` | identities page + claim lane | ✅ prior sessions (ADR 0020) |
| FileX | OIDC | `files.openmerge.me` | door-group membership lane | ✅ prior sessions |
| DocuSeal | OIDC | `forms.openmerge.me` | login redirect | ✅ prior sessions |
| LiteLLM | OIDC (`generic_has_mfa: false` rule) | `models.openmerge.me` | internal-user lane + auto-claim | ✅ prior sessions |
| Matrix | CAS + Matrix SSO (`m2025` only) | `matrix.openmerge.me` | `/versions` 200; login flows advertise `m.login.sso → oidc-casdoor`; spec route → 302 to Casdoor w/ wizard client + PKCE S256 + `nonce-[0-9a-f]{6}` | ✅ box-proven (2026-12-13) |
| Moodle | OIDC via auth OIDC plugin | `moodle.openmerge.me` | login page: Casdoor button only (+ guest's hidden input pair — manual form gone, ADR 0028 correction) | ⬜ verify login redirect end-to-end (walk) |
| Headscale | OIDC node login | `headscale.openmerge.me` | register 302 → Casdoor ✅ (grey-DNS prereq, defect twelve) | ⬜ walk: callback → confirm form → POST → "Node registered" + tailnet IP |
| Tailscale panel | tailnet-only | `tailscale.openmerge.me` | tailnet access only, no public record | ✅ (by design) |
| SeaweedFS console | bind-only | — | `127.0.0.1:9333` | ✅ (by design) |
| Casdoor admin UI | built-in org | `door.openmerge.me` | is_admin row | ✅ |

Finals probe (re-run after rollout): `probe_doors.py` v3 at
`/tmp/opencode/probe_doors.py` — per-host HTTP codes, per-door redirect
targets, `/versions`, matrix login flows + spec-route, headscale register
**direct + forced-HTTP/1.1**, TS2021 noise probe, **cert issuer per host**
(LE vs Traefik default), DNS public view (grey A expected for headscale,
proxied for the rest).

## B. Node walk (the last unproven doors)

1. `walk_node.sh` (drafted at `/tmp/opencode/walk_node.sh`): fresh key via
   CLI, browser container, register 302 capture, follow into Casdoor, form
   login (redacted), callback, confirm form parsed from real bytes (hidden
   field `headscale_register_confirm`), POST.
2. Expectations pinned at v0.29.8 (source-verified): callback = 303 → GET
   confirm page; POST → success page containing "Node registered";
   `headscale nodes list` shows the node with a tailnet IP.
3. Then `tailscale up` (auth-key) + `headscale users create clayton` +
   `nodes backfill` + route advertisement check → tailscale-status shot truth.
4. Playbook patch: replace the drafted landing bytes in the `headscale-oidc`
   frame with the captured real strings (login button label + landing line).

## C. Shot pass (studio)

Inventory: 58 frames in `screenshots/studio/playbook.cjs` — every door has
a frame (`matrix-login`, `moodle-login`, `headscale-oidc` newly wired;
`door-login`/`door-portal`/`door-groups`/`door-user-groups` pre-existing).

Full re-shoot after the box is verified (the box changed shape since the
last gallery pass — matrix is new, headscale is grey-DNS, the roster moved):

```bash
cd screenshots
for s in matrix-login moodle-login headscale-oidc door-login door-portal \
         door-groups door-user-groups walkthrough-casdoor-user litellm-users gitea-identities; do
  HOME=/home/clay make ENV_DIR=/run/media/clay/dev/dokploy-wizard-worktrees \
    ENV_FILE=.install-openmergeme.env shot SHOT=$s
done
# then the whole gallery:
HOME=/home/clay make ENV_DIR=/run/media/clay/dev/dokploy-wizard-worktrees \
  ENV_FILE=.install-openmergeme.env shot SHOT=all
```

Per-shot verification rule: the caption must describe **this box's** truth
at capture time (users nina/omar, `casdoor-group-team` policy,
`oidc-casdoor` flow row, grey headscale record). Wrong caption → fix frame
or caption, re-shoot. Gallery rebuild: `uv run screenshots/tour_gallery.py`.
Images ride Git LFS (already configured for `screenshots/*.png`).

## D. Docs surgery (ONLY after A–C are green)

Surgical edits everywhere Cloudflare Tunnel/Access were described as the
live architecture, aligned to ADR-0029's decided state (direct grey-cloud
ingress + host cage; tunnel retired; Access OTP retired; cf-CLI
auto-config):

- `README.md`:
  - architecture paragraph (Tunnel-first sentence) → direct ingress +
    cage, with a "why not the tunnel" pointer to ADR 0029 (agentless
    inbound, headscale lesson, Access/OTP conflict, 100 MB cap);
  - what-you-get bullets: Cloudflare row → "DNS auto-config via the cf
    CLI (zone-scoped token, device flow) + host cage (UFW + DOCKER-USER +
    both fail2ban jails)"; the Cloudflare Access row → retired line;
  - prerequisites table: CF rows → root domain + cf CLI device flow;
    drop api-token/access-otp rows;
  - operator rows mentioning `cloudflared` + the Access policy example →
    cage/ufw example;
  - the public-paths table (currently lists the tunnel exception) →
    direct-ingress cage rules;
  - status/ADR table: 0020 row when closed, 0029 row added (proposed →
    accepted when implemented).
- `AGENTS.md`: ingress wording in the overview + any tunnel-era lines in
  the CLI/remote sections.
- `docs/decisions/README.md` index lines + status flips (0020, 0023, 0029).
- `docs/decisions/0027-cli-first.md`: the cf-audit addendum gets a
  "superseded-by-0029 note" (Keep-proxied verdict re-weighed).
- `docs/decisions/0023-fail2ban.md`: close when the cage lands.
- Playbook captions + `screenshots/tour.html` copy mentioning the tunnel
  era get aligned in the same pass.
- Comment scrub: the false "UFW does not intercept host→overlay" comments
  (headscale.py/filex.py) get fixed as part of the B1 evidence work.

## E. Rollout ladder (in order)

1. ⬜ defect twelve (direct-DNS lane for headscale + backend record-type
   support + prune guard by id) → gates → commit/push.
2. ⬜ `modify --force-phase headscale` on the box → converge; verify the
   container env lost `HEADSCALE_OIDC_ALLOWED_DOMAINS` (defect eleven
   receipt) and the grey A adopted into the ledger.
3. ⬜ node walk (B) → Moodle redirect check → playbook landing patch.
4. ⬜ finals probe (A) green.
5. ⬜ shot pass (C) + gallery rebuild.
6. ⬜ ADR-0020 checklist closure + README status flip.
7. ⬜ docs surgery (D).
8. ⬜ ADR-0029 execution (B3 cage first — it closes fail2ban decision 0023
   while :3000 is still naked), each sub-step its own commit.
9. ⬜ cleanup: `hs-node` container + tmp artifacts; hygiene backlog (stray
   Dokploy API keys via UI).
