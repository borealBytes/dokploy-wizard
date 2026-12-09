# 0023. SSH hardening is part of the install, not an operator ritual

- **Status:** Proposed → **Accepted with commit I**
- **Decided:** 2026-12-09 (security review, finding S-2, HIGH)
- **Implementing commit:** ladder **I** on `feature/casdoor-idp`

## Context

Every fresh Contabo box boots password-SSH wide open on :22; on
showmeseewhy we hardened manually *after the fact* (the November
`00-wizard-hardening.conf` + fail2ban posture). An incident happened in that
window's spirit: the review says the window itself is the vulnerability,
and it reopens on every single install.

## Decision

The install phase itself drops `00-wizard-hardening.conf` (key-only on
public interfaces; password auth permitted **only** from
`100.64.0.0/10` — the tailnet — so the remote helper keeps working) and
installs/activates fail2ban. First deploy on any box = posture already
enforced. Tailnet join remains as today; from commit I the stack brings its
own cage.

## Consequences

- The Contabo window closes permanently for future boxes; showmeseewhy
  inherits the same posture at GO #2 (`modify` converges it).
- The tailnet stays the operational door (password-from-tailnet keeps the
  paramiko helper honest); key-only is the public face.
- Env-file posture: `.install.env` at 0600, values verbatim, secrets
  unquoted (the parser strips, never unquotes — measured).
