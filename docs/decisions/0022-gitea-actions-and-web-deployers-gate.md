# 0022. CI/CD is Gitea Actions; publishing sites is a group, not ambient

- **Status:** Proposed → **Accepted with commit H**
- **Decided:** 2026-12-09 (owner-approved; act_runner vs Woodpecker compared)
- **Implementing commit:** ladder **H** on `feature/casdoor-idp`
- **Extends:** 0013, 0012

## Context

External-site publishing from the stack needs CI. Chosen over Woodpecker:
the YAML is what every AI tool already knows (GitHub Actions dialect), and
the forge is already in the stack. At pin 28.4.0 the runner semantics
(org-scoped runners, org secrets, socket-proxy containment) are
PENDING-VPS first-measure items.

## Decision

Gitea Actions + `act_runner` deploy-labeled runner **scoped to the org**;
the runner is a `ci` **machine account** (no Casdoor identity — it is
infrastructure, like the issuer key); secrets live at org level; the runner
daemon talks to Docker through a **socket proxy** (containment measured
before merge). Static site builds publish to FileX S3 (`Sites/<proj>` with a
version catalog — the catalog is the rollback). **Publishing is gated by a
`web-deployers` group** (Casdoor-managed, same checkbox doctrine as 0018):
the team syncs from the Casdoor group → org membership → deploy label.
Deploy itself rides the Dokploy webhook.

## Consequences

- "Who can push a site public" is one checkbox in one admin page.
- Gitea's built-in OCI registry later hosts re-bakes (0025) — the stack
  dogfoods its own bootstrap.
