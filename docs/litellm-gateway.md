# LiteLLM — the core AI gateway

LiteLLM is always installed as core infrastructure. It is not a pack you opt
into, and it runs as a shared-core service alongside Postgres, Redis, Postfix,
and Casdoor. It is the single internal AI passthrough for wizard-managed
Dokploy services: services call LiteLLM, and LiteLLM calls the configured
upstream model providers. Upstream provider keys terminate at LiteLLM instead
of being copied into each application container.

Primary consumers today:

- Dokploy's built-in AI provider (`Dokploy Wizard LiteLLM`)
- Coder Hermes
- Coder OpenCode Web through generated template gateway defaults

Those services use internal gateway config or wizard-managed virtual keys.
They should not receive raw OpenRouter, NVIDIA, OpenCode Go, local model, or
other upstream provider keys directly when the wizard-managed LiteLLM path is
in use. Services use the internal Docker-network URL
`http://<stack-name>-shared-litellm:4000`; the public
`litellm.<root-domain>` admin hostname exists for operator management — a grey
A record like every other wizard hostname (ADR 0029), guarded by the Casdoor
door when `LITELLM_SSO_ENABLED=1` and by LiteLLM's own login otherwise.

## Flat env inputs

The operator env file stays flat. `.install.env` contains only key=value
pairs. The wizard reads upstream provider inputs such as local model,
OpenRouter, OpenCode Go, and NVIDIA values, then generates the nested LiteLLM
`config.yaml` internally during deployment. You do not edit raw LiteLLM proxy
config by hand.

## Model allowlist and default order

The generated LiteLLM config enforces a strict precedence:

1. `local-model.internal/unsloth-active` — a private OpenAI-compatible
   endpoint, when `LITELLM_LOCAL_BASE_URL`, `LITELLM_LOCAL_MODEL`, and
   `LITELLM_LOCAL_API_KEY` are all configured (this one static alias is the
   pin; the endpoint's other served models arrive via autosync, below)
2. `opencode-go/<AI_DEFAULT_MODEL>` — the resolved default alias route, so the
   workspace default and `dokploy-ai` key resolve the moment LiteLLM boots;
   the rest of the OpenCode Go fleet arrives via autosync, not from a pinned
   list
3. `openrouter/*` — explicit OpenRouter aliases, each declared individually
   with `alias=target-model` pairs in `LITELLM_OPENROUTER_MODELS` (optional
   manual extras; the synced set covers the popular models automatically)
4. `nvidia/<AI_DEFAULT_MODEL>` — when `AI_DEFAULT_PROVIDER=nvidia`, the
   resolved default alias route is auto-pinned from `AI_DEFAULT_*` (same
   boot-time guarantee as the OpenCode Go default route);
   `LITELLM_NVIDIA_MODELS` adds optional manual aliases on top, and the live
   NVIDIA free-endpoint fleet arrives via autosync, not from a pinned list

OpenRouter wildcard routes are not allowed. The config renderer rejects
`openrouter/*` or broad `*` aliases. Surviving consumers receive the same
approved alias list through their generated LiteLLM virtual keys and the
baked Coder template defaults.

## Model autosync

Besides the explicit aliases above, the wizard runs a model autosync sidecar
beside the LiteLLM service so newly published provider models appear without a
wizard rerun. The sidecar (`<stack-name>-shared-litellm-sync`) runs a full
cycle the moment it boots, then repeats on a schedule, polling the model
catalogs of every configured upstream (OpenRouter, OpenCode Go/Zen, NVIDIA,
and your own OpenAI-compatible endpoint), and registers models the gateway
does not expose yet through the LiteLLM admin API.

For OpenRouter the sidecar tracks the public weekly leaderboard instead of an
arbitrary catalog slice: the top 20 paid (standard-variant) models plus the
top 10 `:free` models, so the synced set stays a curated ~30 frontier picks
that reshuffle automatically as popularity changes. OpenCode Go needs no
configuration at all: whenever `LITELLM_OPENCODE_GO_API_KEY` is set, the
entire live catalog is synced in full (no env model list is consulted). NVIDIA
likewise needs no env model list: `LITELLM_NVIDIA_API_KEY` plus
`LITELLM_NVIDIA_BASE_URL` are the only required inputs, and
`LITELLM_NVIDIA_MODELS` stays optional manual aliases layered on top of the
synced free set.

A personal endpoint needs only `LITELLM_LOCAL_BASE_URL`: the sidecar asks that
endpoint's own `/v1/models` what it serves and registers every id under
`sync/<host>-<id>`, where `<host>` is the first label of the base URL's
hostname (`http://«tailnet-host».ts.net:30000/v1` serves as
`sync/«tailnet-host»-*`), so the picker names the machine that answers — a
tailnet vLLM/Ollama box is a first-class source. Swap the loaded model on the
box and the next cycle follows — no env change, no rerun, and nothing to
declare for a friend whose endpoint serves different names.
`LITELLM_LOCAL_MODEL` + `LITELLM_LOCAL_API_KEY` stay an optional pair that
additionally pins the static `local-model.internal/unsloth-active` alias to
one served id; an endpoint that needs no key is listed and called with a
placeholder, since OpenAI-compatible servers that skip auth discard it. The
old alias `local/unsloth-active` is also resolved to the canonical alias when
it appears in legacy env values.

How autosynced models behave:

- Autosynced deployments are named `sync/<source>-<model-id>`, with the
  upstream id's slashes written as `->` (e.g.
  `sync/nvidia-google->gemma-4-31b-it:free`), so they never collide with the
  explicit config-file aliases. The source leads the name inside one flat
  segment because pickers that shorten model ids render only the last path
  segment: nesting the source as its own segment would hide which bill —
  subscription or pay-as-you-go — every alias touches.
- Each synced deployment records the provider's per-token cost
  (`input_cost_per_token`/`output_cost_per_token`) wherever a catalog can
  price the model: OpenRouter ships pricing on its own catalog rows, while
  NVIDIA and OpenCode Go are priced from the models.dev registry (USD per
  million tokens, converted down). LiteLLM spend reports and cost-aware
  pickers therefore show what an alias actually bills; a model no catalog
  prices carries no cost fields at all rather than a claimed zero, and the
  `:free` name tail still marks the zero-cost NVIDIA endpoints the registry
  verified.
- Deployments created by autosync are tagged internally; when a source drops a
  model, only wizard-created `sync/...` deployments are pruned. Config-file
  aliases and models you added yourself in the admin UI are never touched.
- Consumer virtual keys are explicit-alias allowlists refreshed by the sidecar
  each cycle with the current `sync/*` names (plus a `sync/*` wildcard for
  runtime calls), because LiteLLM's `/v1/models` does not expand wildcards and
  workspace tooling seeds its model picker from that endpoint. Autosynced
  models are therefore immediately callable from Coder Hermes, and the
  built-in AI surfaces (Dokploy provider rows and the workspace key
  allowlists) are seeded from the same key-level visibility.
- `sync/default-chat` is a stable alias whose upstream is *selected* rather
  than listed: the sidecar matches `AI_DEFAULT_MODEL_PATTERN` against the
  provider's live catalog, ranks matches by version number, and promotes the
  newest one that answers a real completion request. Upstream renames therefore
  cost a sync cycle instead of a reinstall, and a client can name
  `sync/default-chat` and never move. The new target is registered before the
  old one is retired, so there is no window with no working upstream; when
  nothing confirms (a brownout, a catalog outage) the current target stays
  put. Set `AI_DEFAULT_MODEL_PATTERN=` to empty to turn the alias off, which
  also deletes it.
- Rendered LiteLLM config sets `general_settings.store_model_in_db` so
  admin-API-registered models survive proxy restarts.
- Coder workspaces resolve their model lists live from the gateway at boot and
  re-run the same fetch from a background refresher roughly every 12 hours —
  retrying every 5 minutes after any failed refresh until the gateway is
  reachable again — so autosynced models appear in OpenCode, Pi, Hermes, and
  Copilot BYOK even in long-running workspaces. If the gateway is briefly
  unreachable during a refresh, the last good model list is kept.

Autosync is on whenever at least one upstream provider key is configured or
`LITELLM_LOCAL_BASE_URL` names an endpoint. Optional env knobs:

```bash
LITELLM_MODEL_SYNC_ENABLED=1                # set to 0/false to disable the sidecar
LITELLM_MODEL_SYNC_INTERVAL_MINUTES=360     # sync loop interval (min 5)
LITELLM_MODEL_SYNC_PROVIDERS=openrouter,opencode-go,nvidia,local  # subset of sources
LITELLM_MODEL_SYNC_MAX_MODELS=50            # cap of new models registered per provider per cycle
LITELLM_MODEL_SYNC_NVIDIA_PROBE=1           # set to 0 to skip the NVIDIA liveness probe
LITELLM_MODEL_SYNC_NVIDIA_FREE_ONLY=1       # set to 0 to also sync paid NVIDIA endpoints
LITELLM_MODEL_SYNC_NVIDIA_MAX_MODELS=20     # cap of live NVIDIA models kept in the picker
LITELLM_MODEL_SYNC_PROBE_TTL_DAYS=7         # how long probe verdicts are cached
```

NVIDIA's catalog lists models that have been quietly delisted (their chat
endpoint 404s), embedding/utility models that never answer a chat request, and
paid endpoints that bill per token. For NVIDIA only, the sidecar first filters
the catalog down to free-tier models using the [models.dev](https://models.dev)
pricing registry (the same registry OpenCode consumes), then chat-probes only
those free candidates with a short completion — so no paid completion is ever
sent. OpenRouter's free ranked rows are probed the same way (set
`LITELLM_MODEL_SYNC_OPENROUTER_PROBE=0` to stop that); paid rows are never
probed at all, which is why a delisted free model is dropped from the picker
while a paid one is listed unproven. A probe counts a model as dead only on an
answer that waiting cannot fix — 404 (the provider does not know it) or 403
(this key may not use it); 400s, 429s, 5xx, and transport failures stay
inconclusive and keep the model listed. The probe asks for 16 completion
tokens rather than 1, because some endpoints refuse a one-token request
outright and that refusal is about the request, not the model. Everything not
counted as dead is kept, and the per-source budget applies to the survivors so
the picker gets the first N models that actually answer (default: the first 20
free models that respond, in catalog order). Verdicts are cached for
`LITELLM_MODEL_SYNC_PROBE_TTL_DAYS` (default 7); dead models are re-probed
every cycle so recovered models return without a rebuild, and an upstream
brownout that 404s everything falls back to keeping the full list rather than
emptying the provider. Set `LITELLM_MODEL_SYNC_NVIDIA_FREE_ONLY=0` to sync
paid endpoints as well.

Free-verified NVIDIA aliases get a `:free` tail (unless the model name already
says free), and every workspace model picker — OpenCode, Pi — prices models
from the models.dev registry in dollars per million tokens, shown as
`(in:$0.59/out:$0.79)` or `(free)` next to each model name so users can see
what they are selecting. Models the registry does not know are listed without
a price claim.

## AI env contract

The preferred way to select the default model is with `AI_DEFAULT_PROVIDER`
and `AI_DEFAULT_MODEL`:

```bash
AI_DEFAULT_PROVIDER=openrouter
AI_DEFAULT_MODEL=deepseek/deepseek-v4.1-flash
```

Together these resolve to the canonical alias
`openrouter/deepseek/deepseek-v4.1-flash`. If you omit both, the wizard falls
back to the built-in OpenCode Go default route
(`opencode-go/deepseek-v4.1-flash`), which is usable once
`LITELLM_OPENCODE_GO_API_KEY` is set.

`AI_DEFAULT_MODEL` is a single name, and providers rename models. When the
named model disappears, the alias is pruned and a stack that baked the name
keeps pointing at nothing while every health check stays green.
`AI_DEFAULT_MODEL_PATTERN` is the alternative for anything you would rather
not re-point by hand (it has no effect on a provider with no synced catalog);
`AI_DEFAULT_MODEL` stays a literal name either way, and it stays the model the
templates bake.

For LiteLLM upstream API keys, the canonical names are
`LITELLM_OPENROUTER_API_KEY` and `LITELLM_OPENCODE_GO_API_KEY`. The older bare
keys `OPENROUTER_API_KEY` and `OPENCODE_GO_API_KEY` are still accepted as
compatibility fallbacks. The gateway sends the `x-opencode-session` routing
header and a dedicated User-Agent on every OpenCode Go request (required by
the OpenCode Go API), and forwards per-conversation session headers when
clients provide their own.

Local model compatibility is handled in the generated config: for the
private-local path LiteLLM adapts system-message handling before forwarding to
the local OpenAI-compatible endpoint, which keeps chats working with local
unsloth templates that reject non-leading system messages. Autosynced
`sync/<host>-*` aliases get the same posture.

## Virtual keys

The wizard auto-generates stable virtual keys for each consumer:

- `dokploy-ai` — Dokploy's built-in AI provider rows, one per gateway-visible
  alias
- `coder-hermes` — the Coder Hermes template (the baked fallback every
  workspace ships with)
- `coder-workspace-issuer` — not a chat consumer: the scoped minting credential
  each workspace uses to create its own child key (its only allowed routes are
  `/key/generate`, `/key/info`, `/key/delete`)

Keys are explicit-alias allowlists, and the model autosync sidecar refreshes
them each cycle so newly synced models become callable without a rerun.
OpenCode Web inherits wizard-managed LiteLLM defaults through the shared Coder
AI gateway env during template bootstrap rather than receiving its own
dedicated LiteLLM virtual-key consumer record.

Every Coder workspace mints its own child virtual key at startup through the
issuer — named `<login>-<workspace>` — and then points its AI tools at that
key instead of the baked template key, so LiteLLM spend and logs name the
individual workspace, not just Coder. The child token is deterministic
(`sha256(issuer + ":" + workspace name)`), so restarts adopt the same key and
rotating the issuer simply re-mints. A workspace that cannot mint — mint
refused, alias collision, gateway unreachable — keeps using the baked
`coder-hermes` key instead of losing AI. Child keys are not tracked in the
wizard state file; a stale alias left behind by a deleted workspace can be
removed from the LiteLLM admin UI.

Operator model access on those minted keys is opt-in for new users:
`ALLOW_LITELLM_MODELS_FOR_NEW_USERS` grants every owner the operator's models,
`ALLOWED_LITELLM_ADDITIONAL_USERS` names specific Coder logins, and the seeded
admin is always exempt. A denied owner still gets a personal key — scoped to
one sentinel model the gateway does not deploy — so boot stays healthy and
inference fails honestly at the gateway instead of falling back to the shared
template key. Flipping the policy reruns `shared_core` and `coder`: the
reconcile sweep re-scopes existing minted keys admin-side (no workspace reboot
needed), and future boots mint under the fresh policy.

These keys are generated once and reused across reruns and modify operations.
They are stored in the wizard state directory, not written back into
`.install.env`. If you need to rotate a key, that is a future operator action,
not something that happens silently on reinstall.

## The free-tier cap, as documented policy

The pinned LiteLLM tier caps at **5 database user rows** — the count is
user-COUNT, DB-wide (every `internal_user` the identity lanes stand up is
counted, not only SSO users), and past the cap the admin API answers 403.
This is accepted policy, not a surprise: the operator decision (recorded in
ADR 0020's same-day addenda) is that **no license is ever purchased**. The
growth lever is the group claim, not money — access rides the `<org>/litellm`
claim and the claim-named team the wizard pre-creates (LiteLLM never
auto-creates a team from a claim, so the row is seeded; at the free tier the
`litellm_jwtauth` dict rides as stated intent, since its sibling enable flag
is 401 poison without a `LITELLM_LICENSE`). A box that outgrows 5 human DB
users re-plans the lane — e.g. sharing service identities — before it reaches
for a wallet.

## Admin access, and Dokploy's provider rows

LiteLLM management UI and API are reachable at `litellm.<root-domain>`; the
hostname root redirects to `/ui` and the Swagger docs stay at `/docs`.
Internal consumers use the Docker network URL
`http://<stack-name>-shared-litellm:4000`, not the public admin hostname and
not direct upstream provider URLs.

After LiteLLM is ready, the wizard also reconciles Dokploy's built-in AI
provider rows. Dokploy stores one model per provider row, so the wizard seeds
one row per model alias its `dokploy-ai` virtual key can invoke: the default
row is named `Dokploy Wizard LiteLLM` and every additional alias gets a
`Dokploy Wizard LiteLLM · <alias>` row, all pointing at the wizard-managed
internal LiteLLM gateway with the dedicated `dokploy-ai` virtual key, not the
LiteLLM master key. The Ask-AI picker therefore lists every gateway-visible
model instead of just one, and rows outside the allowed alias set are removed
on the next pass.

## Post-deploy LiteLLM admin QA harness

The public LiteLLM admin URL is supposed to be protected, not publicly
healthy. Anonymous checks should return a bounce or a denial — the door's
`302` on SSO boxes, LiteLLM's own `401`/`403` otherwise. An unauthenticated
`200` is a failure.

From repo root, agents can print or execute the post-deploy QA harness without
completing a human login flow:

```bash
python -m src.dokploy_wizard.litellm.qa_harness --env-file ./.install.env --print-commands
python -m src.dokploy_wizard.litellm.qa_harness --env-file ./.install.env
```

The harness verifies three paths:

1. Public admin ingress stays guarded and never returns unauthenticated `200`.
2. Internal LiteLLM readiness stays reachable from the shared Docker network:

   ```bash
   docker run --rm --network <stack-name>-shared curlimages/curl:8.7.1 -fsS \
     http://<stack-name>-shared-litellm:4000/health/readiness
   ```

3. When Tailscale host access and Tailscale SSH are enabled, the same internal
   readiness probe can be executed over the Tailnet with no public guard in
   play:

   ```bash
   tailscale ssh <tailscale-hostname> \
     docker run --rm --network <stack-name>-shared curlimages/curl:8.7.1 -fsS \
     http://<stack-name>-shared-litellm:4000/health/readiness
   ```

This keeps admin verification aligned with the intended trust boundary: public
admin ingress must challenge anonymous users, while container-to-container and
Tailnet-admin paths stay testable by automation.

## Migration from direct provider envs

If you previously set direct provider keys like the bare `OPENROUTER_API_KEY`,
bare `OPENCODE_GO_API_KEY`, or `AI_DEFAULT_API_KEY` + `AI_DEFAULT_BASE_URL`,
those values are still accepted as upstream inputs for LiteLLM config
generation. After cutover, wizard-managed server-side consumers receive
LiteLLM virtual keys or inherited LiteLLM gateway defaults instead of raw
upstream provider keys. Upstream secrets terminate at the LiteLLM proxy.
