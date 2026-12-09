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
