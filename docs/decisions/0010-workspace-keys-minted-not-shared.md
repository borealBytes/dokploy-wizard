# 0010. Per-workspace LiteLLM keys: deterministic mint, opt-in grant, named access group

- **Status:** Accepted
- **Decided:** 2026-11-18/19 (retro-captured 2026-12-09)
- **Implementing commits:** `c26437f`, `2fd40bd`, `489e6f4`, `3929678`

## Context

If every Coder workspace rides one baked key, spend and logs name nobody and
one leak drains the account. Handing the shared baked key as the no-key
fallback would bypass any per-user policy entirely.

## Decision

Each workspace boot **mints its own** LiteLLM key at a deterministic token:
`sk-` + sha256(issuer key + ":" + `<login>-<workspace>`)[:40], issued by a
dedicated `coder-workspace-issuer` key restricted to `/key/generate|info|delete`
(measured route scoping). The mint is info-then-generate: adopt the standing
key, retire/re-mint on policy drift — spend attribution survives the swap.
Model access is **opt-in** (`ALLOW_LITELLM_MODELS_FOR_NEW_USERS`, allowlist,
admin always exempt); a denied owner still gets a key scoped to a
model-not-found deny lane, so inference fails honestly instead of leaking the
shared key. The allow-side grant is a **named access group** (`all-access`,
reconciled against autosync'd `sync/*` names every shared-core pass): new
models reach standing keys without a re-mint. Value drift is proven through
the **hashed token** (`token == sha256(raw)`, measured: /key/list carries no
raw material — adopting it back would be irreversible).

## Consequences

- Admin-side sweep can re-scope any key without a workspace reboot.
- Workspace keys are wizard-marked but *not* state consumers; the retire
  sweep must spare them (churn-deleted live keys when caught out, measured).
- 0017 completes this decision: user/team/metadata on *every* key, service
  keys included, plus the orphan report.
