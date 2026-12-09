# 0011. Model autosync: the gateway discovers what providers actually serve

- **Status:** Accepted
- **Decided:** 2026-10-14/2026-11-18 (retro-captured 2026-12-09)
- **Implementing commits:** `5a8e559` (PR #11), `0171723`, `b92f553`

## Context

Hand-maintaining model lists rots: upstreams rename models weekly, a
hardcoded id that stops resolving breaks the shipped default, and wildcards
don't expand through `/v1/models`.

## Decision

A sidecar scans each provider endpoint's `/v1/models` and registers every
served model by name as `sync/<host-label>-<id>`, rescanned every cycle and
refreshed twice daily with a five-minute heal loop. The same lane syncs a
**local endpoint as a provider** (aliases led by the serving host). Only
free-tier NVIDIA models sync by default; picker entries carry provenance and
price labels (free labeled, every picker entry priced). Model ids are never
assumed: probe for liveness before syncing.

## Consequences

- Static aliases are additive (`LITELLM_LOCAL_MODEL` needs its key — pair
  validation), and the shipped default model is chosen **by pattern**, not
  by literal name (a renamed upstream must not brick installs).
- Group-based grants (0010) ride the same rail: autosync re-grants new
  models to standing keys with zero key churn.
