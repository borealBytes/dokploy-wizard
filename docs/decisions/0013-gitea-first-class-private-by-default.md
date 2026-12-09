# 0013. Gitea is a first-class pack, private by default; service accounts retired

- **Status:** Accepted
- **Decided:** 2026-11-18/19 (retro-captured 2026-12-09)
- **Implementing commits:** `fcfa5f9`, `c6263b0`, `561a7d1`, `056bed7`

## Context

Git hosting belongs in the stack, and the old opt-in flag (`ENABLE_GITEA`)
plus shared service accounts made every repo world-readable-ish and every
automation a password-holder.

## Decision

`gitea` is a normal `PACKS` entry (flag kept one release as an alias).
Rootless image, bucket-backed LFS (rides 0012's storage). **Private by
default**: the service accounts are gone; each person gets a repo-scoped
identity, and the workspace boot lane seeds a private `wizard-demo` repo per
person. Admin API reads go through the alive paged list route (`14359fa`) —
the detail GET is dead at the pin. The provisioner token rides the state
ledger (0006); its seed is gated on the health wait (`6c2b5e3`).

## Consequences

- Identity lanes (0008) are the mechanism that makes a private Gitea still
  zero-touch for new people.
- Actions/CI can build on the same pack (0023) rather than a second forge.
