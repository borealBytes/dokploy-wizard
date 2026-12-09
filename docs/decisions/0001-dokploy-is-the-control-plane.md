# 0001. Dokploy is the control plane

- **Status:** Accepted
- **Decided:** 2026-04-08 (retro-captured 2026-12-09)
- **Implementing commits:** `f34f17d` (initial import)

## Context

The wizard stands up a self-hosted stack on one fresh Ubuntu VPS. The stack
needs something that owns deployments, restarts, env rendering, and the
postgres every pack wants — reimplementing that in Python would be a second
Dokploy badly done.

## Decision

Install Dokploy first as the box's control plane. Everything the wizard
deploys afterwards is modeled as a Dokploy compose application, managed
through the Dokploy API with an API key (never scraped UI). Dokploy's own UI
stays reachable at `dokploy.<root-domain>` and its login stays local-password:
it is the break-glass anchor of the whole stack (see 0020 — this survives the
Casdoor federation).

## Consequences

- The wizard is an orchestrator, not a runtime: uninstall/restart/health
  semantics are Dokploy's, inspected via API (`list_projects` locators).
- A half-built bootstrap must be removed (services + volumes) before retry —
  a surviving postgres volume with the old password crash-loops the reinstall
  (documented in AGENTS.md).
- Dokploy speaks no OIDC at our pin, so it can never ride the IdP; that is a
  feature, not a gap.
