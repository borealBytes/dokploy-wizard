# 0004. One Coder template; stable default workspace name

- **Status:** Accepted
- **Decided:** 2026-11-17/18 (retro-captured 2026-12-09)
- **Implementing commits:** `dd78ba9`, `444bfaf`, `ae339f4`

## Context

The wizard originally shipped a template zoo; every variant doubled the
support surface, and date-stamped default workspace names re-created the
workspace every day (one commit message literally titled that).

## Decision

Exactly one template — the consolidated Ubuntu+VS Code+Hermes Desktop build —
is seeded. Anything older the wizard ever pushed is retired on apply, and
workspaces riding a retired template are migrated **in place** (the home
volume is named off the workspace id, so an in-place switch keeps `/home`).
The default workspace gets a stable, derived name; legacy date-stamped
workspaces are adopted (renamed), duplicates pruned.

## Consequences

- Template version convergence is part of every healthy coder pass
  (adopt-or-create rides healthy passes; a compose-application verification
  alone would pin a legacy state forever — measured on the box).
- `--force-phase coder` is the documented lever when the in-place update must
  be forced through.
- One template means the HCL heredoc escape guards (`ffbbbc2`) cover the
  whole surface, and CSP-injected scripts are a single audit.
