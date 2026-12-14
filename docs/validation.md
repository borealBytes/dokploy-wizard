# Validation — how a run proves itself

The wizard's claims are box claims. Two complementary paths (ADR 0025), both
on the same reference box, plus the remote proof command that any operator can
run on a throwaway VPS.

## The two-path doctrine

1. **In-place ladder.** A running reference box takes each change as a real
   `modify`/`upgrade` increment — the exact shape an existing deployment faces.
   Drift answers as `mode: noop` seconds on an unchanged box; side effects
   that live inside a phase's apply (the Gitea identity roster, template
   pushes) converge with `--force-phase <phase>`, which folds one
   already-completed phase into the plan for one real pass.
2. **Destroy → from-zero.** `uninstall --destroy-data` then a fresh
   `install`, repeatedly, until the cold install is one boring command. The
   round trip is part of the validation path: uninstall tears the box down
   physically (Dokploy `compose.remove` per owned project, Coder workspace
   teardown, the zone footprint — DNS records plus any tunnel/Access-era rows
   still in the ledger), then a quiescence wait that fails loudly on survivors.

Fresh end-state must equal in-place end-state, forever. The old production box
stays frozen until its own GO decision.

## The proof command (verification-first)

```bash
./bin/dokploy-wizard-remote proof \
  --host <host> \
  --password <redacted> \
  --env-file ./.install.env \
  --verbose
```

What the proof flow does:

1. Packages the repo.
2. Uploads the repo plus `.install.env` to the remote host.
3. Runs the wizard install non-interactively.
4. Runs service verification for all enabled services.
5. Runs `inspect-state`.
6. Collects remote state and logs locally.

By default proof does **not** run a second install pass — it is
verification-first. Use `--strict-idempotency` when you want an explicit
double-install check: the second pass must produce zero Dokploy update/deploy
calls for unchanged healthy services, because compose artifact-hash tracking
skips mutations when the rendered compose is unchanged and verification
passes.

```bash
./bin/dokploy-wizard-remote proof \
  --host <host> \
  --password <redacted> \
  --env-file ./.install.env \
  --strict-idempotency
```

The state-bearing lifecycle diagram: an input resolves to a desired state
(hostnames, secrets, packs), passes preflight, bootstraps Dokploy, converges
the Cloudflare DNS + edge posture, the shared core, then each pack in phase
order — and closes on the always-applicable `cloudflare_access` teardown
sweep. `modify` re-enters at desired state; `resume` re-enters at preflight.

```mermaid
stateDiagram-v2
    [*] --> Input : guided install\nor env file
    Input --> DesiredState : resolve hostnames\nsecrets\npacks
    DesiredState --> Preflight
    Preflight --> DokployBootstrap
    DokployBootstrap --> CloudflareNetworking
    CloudflareNetworking --> SharedCore
    SharedCore --> Headscale
    Headscale --> Tailscale
    Tailscale --> Matrix
    Matrix --> SeaweedFS
    SeaweedFS --> DocuSeal
    DocuSeal --> Coder
    Coder --> CloudflareAccess
    CloudflareAccess : ADR 0029: teardown-only sweep, always applicable
    CloudflareAccess --> Installed

    Installed --> Modify
    Installed --> Resume
    Installed --> Uninstall
    Modify --> DesiredState
    Resume --> Preflight
    Uninstall --> [*]
```

## What a green run looks like

- install answers healthy for every enabled service; verification probes
  reach each public hostname over HTTPS and the internal lanes over the
  shared network;
- `inspect-state` renders the desired state, the ownership ledger, live drift,
  and the `cloudflare_direct` posture section — with one INFO line per retired
  tunnel-era key if the env file still carries one;
- a rerun of the same install on the same box answers `"mode": "noop"` in
  seconds;
- `upgrade --check` is read-only and says so (running digests vs registry
  digests — floating `:latest` labels lie, so digests are the truth);
- the identity lanes are idempotent: re-runs report "already present", and the
  five-minute timer converges an out-of-band account change with no wizard
  pass at all.

Independent service-verification runner (the proof flow invokes it after
install; it can also stand alone):

```bash
python3 -m dokploy_wizard.service_verification_runner \
  --env-file ./.install.env \
  --state-dir .dokploy-wizard-state
```

## The fresh-VPS harness

A lower-level sibling of the remote wrapper, useful from automation:

```bash
python -m src.dokploy_wizard.fresh_vps_validation_harness \
  --install-env-file ./.install.env \
  --target-host <host> \
  --target-user root \
  --target-password <password> \
  --target-path /root/dokploy-proof \
  --label proof-run
```

It packages the repo, uploads repo + env file, runs the wizard install, runs
service verification, runs `inspect-state`, and collects remote state and logs
locally. It does not rerun install by default; use `--strict-idempotency` with
`./bin/dokploy-wizard-remote proof` when you need the explicit
unchanged-healthy idempotency check. For day-to-day clean-VPS validation,
prefer the remote wrapper.

Runtime notes for agents and tired operators, identical on both paths: a cold
first install on a fresh VPS routinely takes 10–20 minutes (Docker image pulls
dominate) and up to an hour on slow links — `still running ... waiting for
output` means healthy, not stuck. If a run died at the Dokploy bootstrap
health check, remove the half-built bootstrap on the host before retrying
(see the repo `AGENTS.md`); a surviving old Postgres volume with the old
password makes a reinstalled bootstrap crash-loop while the wizard waits.

## Where the rollout receipts live

The evidence trail for the direct-ingress era is the plan of record and the
ADR, not a scratch directory:

- [`plans/direct-ingress-host-cage-cf-autoconfig.md`](plans/direct-ingress-host-cage-cf-autoconfig.md)
  — the exposure measurements, the B1–B8 ladder, the rollout checklist.
- [`decisions/0029-direct-ingress-host-cage-cf-autoconfig.md`](decisions/0029-direct-ingress-host-cage-cf-autoconfig.md)
  — dated addenda with the box receipts: rollout fixes 1–10, the staging-flip
  proof and production flip (issuer fleet, trust lanes shed, jail alive), the
  B4 closure, the B5 device-flow token, the B6 tunnel-era sweep, the noop
  proof, and the zone TXT verdict.
- [`decisions/0020-casdoor-shared-core-identity-provider.md`](decisions/0020-casdoor-shared-core-identity-provider.md)
  and [`plans/casdoor-front-door-workspec.md`](plans/casdoor-front-door-workspec.md)
  — the door's weld, bounce, relay-row, and gallery receipts, plus the §H
  ledger of what is still owed.

This README used to point at a `.sisyphus/evidence/...` scratch path; that
artifacts directory is history, and every claim it carried now lives at the
lines above. Do not read any document here as claiming the exact current
branch passed a fresh clean-VPS proof unless a matching receipt or operator
run says so.
