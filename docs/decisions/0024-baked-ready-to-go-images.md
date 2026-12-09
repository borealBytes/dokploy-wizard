# 0024. `bake`: env-free image bundles; baked workspace base image

- **Status:** Proposed → **Accepted with commit J**
- **Decided:** 2026-12-09 (owner idea, verified and specced)
- **Implementing commit:** ladder **J** on `feature/casdoor-idp`
- **Extends:** 0005, 0019

## Context

Cold installs are dominated by image pulls (10–20 min, up to 60 on slow
links); workspace boots additionally run apt/curl/npm every start. A $5 box
in a far region shouldn't re-download the whole internet.

## Decision

`dokploy-wizard bake --dir <path>`: pull every pinned stack image **by
digest**, `docker save` into a bundle + `manifest.json` (name, tag, sha256,
pin provenance). **Zero env inside** — every wizard value is runtime
injected at compose time (verified across pack renderers), so one bundle
serves every domain and every install. `install/modify/upgrade
--image-bundle <path>`: `docker load` + digest assert; registry pull only on
miss; a pin bump ⇒ an honest re-bake instruction, no silent drift. The
bigger win: bake `openmerge-workspace-base:<pin>` (0019's toolchain inside)
and point the template at it — workspace boot becomes mounts/mints only.

## Consequences

- Supply-chain: pull-by-digest from official registries, manifest-verified,
  no secrets inside; re-bake cadence rides the same pin rails (0005).
- The stack's own Gitea registry can host re-bakes once up (0022) —
  dogfood later, file bundle bootstraps now.
- Contabo custom-image snapshot: doc-only recipe; the OCI bundle is the
  portable artifact, the snapshot the disposable convenience.
