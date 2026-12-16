# 0030 — Root SSH converges to key-only login after the first session

- **Status:** Accepted (2026-12-14)
- **Date:** 2026-12-14
- **Amends:** —
- **Relates to:** 0029 (the cage this closes the last open door of), 0023 (SSH hardening in the installer — this finishes its pending half), 0025 (reference box)

## Context

ADR 0029's cage left exactly one finding standing in the 2026-12-14 security
review: root SSH still accepted **passwords**. The cage (UFW + DOCKER-USER +
fail2ban + unattended-upgrades) narrowed the blast radius — the jail on the
burn box was absorbing ~2,454 sshd failures/day — but the credential itself
remained a password over the WAN, and the remote helper *required* it: its
documented limitation was "password authentication… does not support
authentication via stored private keys". The boxes are root-only Docker
hosts, so there is no second-account story to protect: box-global
`PasswordAuthentication no` is the correct shape, and the operator asked for
this to be **automatic** — no opt-in flag, converging after the first login.

The tricky part is ordering: the private key can only leave the box once,
and a wrong cutover locks the one operator out. The lane therefore verifies
**twice** — once on the box (loopback), once from the WAN (helper) — and
rolls back over a still-open password session if the second proof fails.

## Decision

`src/dokploy_wizard/host_ssh.py` ships a plan-neutral convergence lane,
called from the same site as the cage converge (every real pass, same
Ubuntu-support gate):

- **The box self-generates the deploy keypair** (`ssh-keygen -t ed25519`,
  empty passphrase) into `<state-dir>/ssh/id_ed25519` (0600, dir 0700). The
  private half never leaves the box until the helper fetches it exactly once.
- **The public half installs as one managed line** in
  `/root/.ssh/authorized_keys`, comment `dokploy-wizard` (`<key> dokploy-wizard`);
  the lane owns that line, re-anchors it on drift, and never touches foreign
  lines. The line rides the `host-ssh.json` state document (fingerprint +
  public line, no secret) so later passes repair without the private key.
- **Loopback verification gates the flip.** The box tests `ssh -o
  BatchMode=yes -o IdentitiesOnly=yes -i <key> root@127.0.0.1 true` —
  BatchMode forbids every interactive fallback, so success can *only* mean
  sshd accepted the key. fail2ban's `ignoredefault` covers 127.0.0.0/8, so
  the self-test can never ban the box itself.
- **`sshd -t` gates the drop-in write before the reload.** The drop-in is
  `/etc/ssh/sshd_config.d/01-dokploy-wizard.conf` carrying
  `PermitRootLogin prohibit-password` + `PasswordAuthentication no`; a
  rejected render is removed and password login stays enabled ("rollback beat
  reload"). The reload is the graceful `systemctl reload ssh` — the live
  operator session survives the flip. sshd resolves an option by FIRST match
  across `Include`d drop-ins, and the burn box measured why the sort name
  matters: the Ubuntu cloud image ships `50-cloud-init.conf` with
  `PasswordAuthentication yes` (the image's own `60-cloudimg-settings.conf`
  says `no` and is shadowed into decorative — first-match, `50-` wins), so a
  wizard drop-in sorting after `50-` can never flip that option. `01-` ranks
  ours in front of every provider file; an operator who wants to outrank the
  wizard writes `00-`. The first render of this lane shipped as `99-` before
  the contradiction was measured; the lane migrates its own old file away —
  the removal is NAME-matched (the path itself is lane-namespaced), because
  the burn box proved the content can be an older render of ours by the time
  migration runs.
- **The helper fetches, verifies from the WAN, and keeps the rollback
  trigger.** After install/modify/upgrade/proof, `remote.py` downloads
  `<state-dir>/ssh/id_ed25519` once (SFTP), saves it at the ADR-0030
  convention `<env-dir>/<env-stem>.ssh_ed25519` (+ `.pub`, 0600/0644) beside
  the env file it authenticates with, then re-connects **from this machine**
  with that key. Verification failure over a password session runs
  `dokploy-wizard host-ssh --rollback` on the box (drop-in removed, ssh
  reloaded, document re-recorded) and the next pass retries the cutover.
  Verification over an already-key session keeps the drop-in — that failure
  is a transient, not a bad render.
- **The auth ladder inverts: key first, password last.**
  `ParamikoRemoteTransport.connect` tries the deploy key whenever the sidecar
  file exists, falls back to the password only if supplied; `--password` /
  `VPS_ROOT_PASSWORD` stops being mandatory exactly where the key file
  starts existing. `allow_agent=False, look_for_keys=False` stays — the
  helper authenticates with EXACTLY what the operator passed.
- **Uninstall leaves the cage and the key standing** — but parks a copy of
  the deploy key at `<state-parent>/host-ssh/` before `clear_state_documents`
  erases the state dir, and the teardown note explains the recovery verb.
  The key is the operator's; the state dir is the wizard's.
- **Brakes:** `HOST_CAGE_DISABLE=true` stops cage and SSH lane together;
  the narrower `SSH_KEY_DISABLE=true` stops only this lane; and the
  declared-posture seal `HOST_PREREQ_HOST_SSH_READY=true` — the same
  overlay/test seam class as `HOST_PREREQ_HOST_CAGE_READY`, which production
  boxes never set — reports the lane `disabled` so hermetic test suites and
  pre-laid hosts can seal it explicitly.
- **Idempotence:** a converged box with no drift answers
  `"outcome": "noop"`; dry-run reports the pending writes without touching
  sshd. inspect-state gains a `host_ssh` section (document posture only, so
  it stays honest off-box).

## Measured rails (2026-12-14)

- paramiko 5.1.0 dropped `Ed25519Key.generate`; generation lives ON THE BOX
  (`ssh-keygen`), and the dev-side loader `_load_deploy_key` walks
  Ed25519→RSA→ECDSA `from_private_key_file`.
- The state document's fingerprint is the OpenSSH MD5 colon form, verified
  byte-identical to `ssh-keygen -l -E md5 -f k.pub`, so operator-visible
  fingerprints match the box's own tooling.
- The loopback self-test cannot fail-to-password by construction (BatchMode)
  and cannot self-ban (ignoredefault), which is what makes
  "verify-before-disable" safe to run unattended inside the wizard pass.

## Recovery

If the deploy key is lost with password login disabled: VPS provider console
→ delete `/etc/ssh/sshd_config.d/01-dokploy-wizard.conf` → `systemctl reload
ssh` (passwords return), or paste a new key into the managed slot in
`/root/.ssh/authorized_keys`. The lane notices either way and re-converges on
the next pass (a hand-deleted drop-in re-anchors; an unmanaged file *occupying*
the drop-in path is left alone with a note).

## Consequences

- A fresh box ends its first install with root password SSH OFF; the jail
  keeps running but now guards a door with one kind of knock.
- The remote helper's old limitation line ("does not support authentication
  via stored private keys") is retired in AGENTS.md; post-converge runs may
  omit `--password` entirely.
- The security review's other two findings: the casdoor login-throttle ask
  was RETRACTED same-day (the product ships its own: 3 wrong passwords →
  ~15-min IP-scoped sign-in freeze even at `failedSigninLimit: -1` —
  addendum in ADR 0020), and the swarm-port exposure finding stays
  informational (verified filtered by the cage, ADR 0029).
- `state/cloudflare/` now lands 0700 (dir-listing leak fix shipped in this
  commit, review finding four).

## Implementation

- Lane: `src/dokploy_wizard/host_ssh.py` (converge, rollback, preserve,
  pure render/parse); backend methods on
  `UbuntuAptHostPrerequisiteBackend` (`host_prereqs.py`) — same instance
  drives cage and SSH lane.
- Call site + `host-ssh` verb + inspect-state section: `cli.py`.
- Helper fetch/verify/rollback + ladder: `remote.py`, `remote_transport.py`
  (`download_text`, `auth_method`, `key_path`).
- State doc/dir: `state/store.py` (`host-ssh.json`, `ssh/`); teardown
  preserve hook: `uninstall/executor.py`.
- Tests: `tests/unit/test_host_ssh.py` (fake backend IS the contract),
  executor/store/transport/remote-convention additions.
- Burn-box proof CLOSED 2026-12-14 (three remote passes on the reference
  box): (1) modify over the password session — the lane generated the
  keypair, loopback-verified, wrote the drop-in, and the helper fetched the
  private half, WAN-verified it, and saved the sidecar next to the env
  (`host_ssh` summary: "Generated the deploy keypair … / root password login
  is OFF"); (2) modify with `VPS_ROOT_PASSWORD` REMOVED from the env — key
  auth only, `"outcome": "noop"`, `password_login_disabled: true`; (3) the
  `99-`→`01-` migration pass after the provider-overlap discovery — the box
  now answers `sshd -T` `passwordauthentication no` + `permitrootlogin
  without-password` (the image's `50-cloud-init.conf` overlap above), the
  legacy drop-in removed, state dir `ssh/` 0700, key 0600. One box-side
  state fix rode the proof: the two retired collaborator password keys were
  pruned from the stored `raw-input.json` to match the cleanup-commented env
  (the first modify since the ADR 0008 identity retirement surfaced the
  classifier's removal gap — the `retire-identity` pending rung, not an
  ADR-0030 defect).

## Addendum (2026-12-16, from-zero proof): a failed pass salvages the deploy key

The first from-zero install on the reference box's reinstalled twin exposed a
lockout shape the ladder did not cover: the wizard's key lane disables password
login **mid-pass**, and the helper fetched the deploy key only after a fully
successful run. A pass that failed after that disable — pass 1 died on ADR
0033's cage-parent bug — left the box key-only while the private half still sat
in the box's own state dir, and the operator's next contact was a closed door.

The helper now salvages on failure: when install/modify/proof/upgrade exits
non-zero, `_host_ssh_first_login` runs once more in **refresh** mode against
the still-open session — fetch, WAN-verify the fetched private half (NOT the
local copy: a reinstall is exactly when a saved key belongs to the previous
box), promote it beside the env, and roll password login back over the arrival
session if the WAN check fails. Best-effort by design: salvage never masks the
reported failure, and uninstall failures skip it entirely (no key lane in that
path). Pinned by regressions in `tests/test_remote_cli.py`.

Fetch-once got the same lesson's amendment: on every pass the helper now
compares the box's public key against the saved sidecar and re-promotes when
they differ — a provider reinstall rotates the pair and a success-only fetch
would otherwise leave the sidecar belonging to the previous machine forever
(measured the same evening: after the proof, `modify` healed the stale sidecar
by itself and plain `ssh -i` answered key-only again).

Recovery recipe for boxes already locked (measured same day): pre-register the
deploy public key as a Contabo **ssh-key secret** and pass `rootPassword` +
`sshKeys` secret ids to the reinstall action — the fresh box then answers the
key lane from first boot, and no pass can lock anyone out.
