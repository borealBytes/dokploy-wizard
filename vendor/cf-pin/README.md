# cf-pin (vendored)

Pinned copy of [borealBytes/cf-pin](https://github.com/borealBytes/cf-pin) —
the CLI that puts a local page on a `*.trycloudflare.com` link gated by email +
one-time PIN. The wizard's **claim-gateway** lane (ADR 0038) depends on it and
calls the script directly (`python3 vendor/cf-pin/cf-pin up …`); it is not a pip
package upstream, so the bytes are vendored rather than fetched at runtime.

- `PIN.json` records the upstream commit, every file's sha256 (and the upstream
  git-blob id, a second algorithm as an independent check), and the license.
- `tests/unit/test_claim_gateway.py::test_vendored_cf_pin_matches_pin_json`
  re-hashes the tree, so drift fails the suite.

## Refreshing the pin

1. Pick the target commit on upstream `main`.
2. Re-download each file into place from
   `https://raw.githubusercontent.com/borealBytes/cf-pin/<commit>/<upstream_path>`
   (paths listed in `PIN.json`; keep the `755` modes on the scripts).
3. Update `PIN.json` (`commit`, `version`, `fetched`, hashes — the blob ids come
   from `git hash-object <file>` after a fetch, or the GitHub trees API).
4. Run the suite; the vendored-bytes test is the verification.

Upstream is Apache-2.0 (`LICENSE` ships alongside); the script is stdlib-only
Python 3.9+. Its own prerequisites — the `cf` CLI and `cloudflared` — are NOT
vendored: `cf-pin init` (or `vendor/cf-pin/install.sh`) provisions them on the
operator machine, and the claim-gateway preflight reports their absence.
