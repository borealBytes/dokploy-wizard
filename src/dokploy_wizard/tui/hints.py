"""Where-to-get-it copy for every TUI field (ADR 0035).

The rule from the plan: no naked prompts. Every collectable field maps to a
one-line provenance hint the screens render under the input, and a parity
test asserts every field install actually needs has an entry here — the
hints are part of the model, not decoration in the widgets.
"""

from __future__ import annotations

from collections.abc import Mapping

HINTS: dict[str, str] = {
    # --- mode / target -------------------------------------------------------
    "mode": "install = fresh box · proof = install + verify + inspect · modify = converge "
    "changed answers · snapshot = provider backups · uninstall = teardown.",
    "advanced": "the default view asks the questions a normal install needs and "
    "fills everything else with the same defaults the guided flow uses. Tick this "
    "to reveal every knob: the verb radio, token paste fields, per-network row "
    "details, AI/Contabo credentials, and the env-file path.",
    "profile": "previous configs are the .install*.env files beside the current one "
    "— choose one to load it (the pass switches to Update), or start a new config. "
    "Nothing here rewrites a file until Save.",
    "bundle": "one zip with the .install*.env configs, the deploy keys beside them, "
    "and by default the wizard state — the artifact that survives a Codespace. A "
    "password writes a real AES-256 zip (7-Zip/Keka read it; Explorer does not); "
    "an upload lands beside the env file and lights the config dropdown.",
    "mode_update": "ticked = the box already runs this stack, converge changed "
    "answers (the engine's modify verb — unchanged boxes answer noop in seconds); "
    "unticked = fresh install, which the engine refuses on a box that already "
    "provisions a wizard stack (no half-built-box surprises).",
    "traffic_mode": "remote drives a fresh VPS over SSH (the dokploy-wizard-remote lane); "
    "local runs the wizard on this machine.",
    "host": "your VPS provider's IPv4 for this box (VPS_HOST); :22, :80 and :443 must "
    "be reachable from here.",
    "ssh_user": "root on a fresh VPS; the wizard never creates another admin user.",
    "ssh_password": "the root password — needed only until first login installs the "
    "deploy key beside the env file (ADR 0030); after that runs are unattended.",
    "remote_path": "where the repo lives on the box; the default /root/dokploy-wizard "
    "is what every lane and the timers expect.",
    "env_path": "the .install.env the TUI writes (0600) — the same file the plain CLI "
    "flow reads; keep it, reruns and modify start from it.",
    "state_dir": "local wizard state (install.env, ledgers, pins). Never holds anything "
    "the box doesn't already have.",
    # --- identity --------------------------------------------------------------
    "root_domain": "the Cloudflare zone you own, e.g. example.com — the wizard creates "
    "every record it needs (grey A + wildcard + mail TXT) inside it.",
    "stack_name": "prefix for container/compose names; the TUI suggests it from the "
    "domain (dots → dashes). Change only if the name is taken.",
    "dokploy_subdomain": "the control-plane login hostname (default dokploy.<root>) — "
    "the panel answers here forever, :3000 never goes public (ADR 0029).",
    "dokploy_admin_email": "the account you sign in with everywhere — Dokploy direct, "
    "and Casdoor as the real door for every SSO'd app; invites and recovery notices "
    "arrive at this address.",
    "dokploy_admin_password": "this becomes the password you log into every service "
    "with — one stack password for the whole box (ADR 0009). Used once at bootstrap "
    "to sign in and mint the API key, then lives in box state; generated strong when "
    "blank. Leave blank here to keep the current one.",
    # --- cloudflare ---------------------------------------------------------------
    "cloudflare_token": "Dash → My Profile → API Tokens → Create Custom Token with "
    "Zone · DNS · Edit — or mint one on the next screen with the device flow.",
    "cloudflare_account_id": "Dash → any account page → the API section on the right "
    "rail. With a minted token the TUI discovers this one for you.",
    "cloudflare_zone_id": "optional — the TUI resolves it from the root domain; paste "
    "it only to pin an exact zone.",
    "cloudflare_pairing": "starts the cf device flow and prints the sign-in link and "
    "one-time code into the log lane below the section: open the link in any browser "
    "signed in to Cloudflare (this box keeps no credentials of its own), enter the "
    "code, approve — keep API Tokens Write ticked under Sensitive scopes, unchecking "
    "it 403s the mint. Once approved the wizard mints the scoped token ALL BY ITSELF "
    "— no second click. 'Approved already? Finish the mint' is the recovery button: "
    "the flow self-caps at 5 minutes, and if the consent landed after the pass timed "
    "out or the page reloaded, this completes that pass without a second approval.",
    # --- private network ------------------------------------------------------------
    "tailnets": "each row is one private network (ADR 0036). The hosted row needs "
    "nothing: the box runs headscale and mints its own key on apply. A joined row "
    "claims its key with the button (or paste one in advanced).",
    "private_network": "quick shapes (ADR 0036): hosted = the box runs headscale and "
    "joins its own tailnet; join = enroll in a tailnet that already exists (SaaS or "
    "any headscale); none = no overlay network; both = joined + hosted together. "
    "The rows below are "
    "the truth — add, rename, and toggle as many networks as you want; the "
    "preset only reseeds when you change this answer.",
    "tailnet_id": "lowercase name for this network (used in env keys and the key "
    "file name: tailnet-keys/<id>.key). The FIRST joined network owns the host "
    "daemon; every other network gets its own namespace node.",
    "tailnet_auth_key": "paste lane: console.tailscale.com/admin → Keys → generate (a "
    "REUSABLE key lets the wizard re-login unattended — one-shot keys log the "
    "node out on every re-auth, measured) — or press Claim & configure below "
    "and sign in once: the wizard mints its own credential and fills this "
    "field (ADR 0037). Hosted rows mint their own preauth key on apply and "
    "save it to the key lane, 0600, like the deploy key.",
    "tailnet_control_plane": "on = SSH :22, the Dokploy panel :3000, and the report "
    ":8124 answer on this network. At least one network must be on or the box "
    "locks its operator out; more than one may be on.",
    "tailscale_auth_key": "tsc.io/admin → Keys → generate (ephemeral or reusable + the "
    "tags this host should carry); lets the box join your tailnet unattended.",
    "tailscale_hostname": "the node name on your tailnet — becomes the report URL host "
    "and the SSH story people remember.",
    "tailscale_enable_ssh": "tailscale SSH instead of sshd on the tailnet: no key "
    "distribution, audit-logged; :22 can then narrow later.",
    "tailscale_tags": "optional aclTags for this node, comma separated (tag:...).",
    "tailscale_subnet_routes": "optional CIDRs this node advertises, comma separated.",
    # --- packs ------------------------------------------------------------------------
    "packs": "checkboxes map 1:1 to PACKS (plus the legacy flags' canonical form); "
    "Casdoor and LiteLLM are shared core, always on. Gitea and FileX ride the "
    "SeaweedFS bucket — picking them pulls the storage layer in.",
    # --- collaborators ------------------------------------------------------------------
    "collaborators": "named people seeded at first login (ADR 0016): each row writes "
    "CODER_COLLABORATOR_PASSWORD_<LOGIN>; blank password = seeded with the stack "
    "password, and only declared people get drift-aligned.",
    # --- optional ops ---------------------------------------------------------------------
    "ai_default_api_key": "optional — LiteLLM installs with no upstream; a key here "
    "means the model lanes have one provider on day one. Add more later with modify.",
    "alert_email": "optional — the ADR 0033 alarm: one [ALERT] mail when posture "
    "turns red, one [ALL CLEAR] when it heals, nothing between.",
    "contabo_claim": "opens the claim form from ADR 0038 in a pop-up window: paste "
    "the four values from your Contabo API Access card (the form carries the "
    "numbered steps — about 3 minutes). The wizard verifies all four against "
    "Contabo's own endpoint before writing anything, can rotate the client secret "
    "(the old value dies on return), and can invite a second user — Contabo emails "
    "them their own password link. Careful: the card page holds TWO passwords; the "
    "API one is what the form wants, not your login. Written values land in the "
    "saved config — close the window and reload the config to see them.",
    "provider_claim": "opens the provider's key lane in a pop-up window: paste the "
    "key (the form carries the numbered steps to mint it, with the exact page to "
    "open), and the wizard PROVES it against the provider's own API — a real call, "
    "its real answer — before writing it into the saved config. Keys show once at "
    "the provider: copy the moment you see it.",
    "contabo": "the four panel credentials (client id + secret from Access & Security; "
    "a dedicated sub-user) turn on whole-VM snapshots (ADR 0034). The instance is "
    "discovered from the box IP — nothing to type.",
    "snapshot_opt_out": "credentials are here but the nightly timer is not wanted: "
    "writes SNAPSHOT_AUTO_BACKUP=false (manual `snapshot --now` still works).",
    # --- review / dry run -------------------------------------------------------------------
    "dry_run": "writes install-<domain>-<UTC timestamp>-<ui>.env beside the env "
    "path (0600, same keys, nothing executed; <ui> is tui or web, the front-end "
    "that saved it) — a named artifact to review, diff, or hand to the real run later.",
    # --- verb options ----------------------------------------------------------------------
    "strict_idempotency": "reruns install after verification and asserts a healthy "
    "unchanged stack answers noop — the strict version of the second-pass proof.",
    "snapshot_verb": "--status reads the roster + prune plan (read-only); --now takes "
    "one snapshot through the provider, GFS-pruned to the plan's slots.",
    "uninstall_mode": "retain keeps data-bearing volumes (the ledger's data rows); "
    "destroy removes everything the wizard owns. Both keep the typed confirmation.",
}


def hint_for(field: str, default: str = "") -> str:
    return HINTS.get(field, default)


def hints_view() -> Mapping[str, str]:
    return dict(HINTS)
