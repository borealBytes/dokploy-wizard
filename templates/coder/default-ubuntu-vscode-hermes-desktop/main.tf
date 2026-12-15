# Dokploy Wizard coder template (ubuntu + code-server + baked toolchain + desktop
# apps + opencode-go litellm shim + model refresh).
# 2026-12-10 (two bumps): re-import content bumps — a registry flake wedged
# the first import job (`running` for 56 min, orphan terraform holding the
# plugin-dir lock); canceled version names burn, so each clean re-push
# changes this file.
# Terraform formatting is controlled by the pinned CI formatter.
terraform {
  required_providers {
    coder = {
      source = "coder/coder"
    }
    docker = {
      source = "kreuzwerker/docker"
    }
  }
}

provider "coder" {}

# Dokploy Wizard consolidated Coder workspace template.
# One workspace, every agent: VS Code (browser + desktop + terminal via the
# code-server module), OpenCode (TUI + web UI), Pi, and Hermes (classic web
# UI only), all pointed at the live LiteLLM gateway model set.

variable "docker_socket" {
  type        = string
  description = "Optional docker socket URI for the Docker provider."
  default     = ""
}

provider "docker" {
  host = var.docker_socket != "" ? var.docker_socket : null
}

data "docker_network" "shared" {
  name = "__DOKPLOY_WIZARD_SHARED_NETWORK_NAME__"
}

locals {
  username            = data.coder_workspace_owner.me.name
  hermes_desktop_slug = "hermes-desktop"
  # The webapp gets no hostname of its own: the gateway binds 127.0.0.1 with
  # webapp.public_url empty, which upstream treats as local-only (no sign-in gate),
  # and a loopback front (bootstrap below) makes the proxied Coder requests look like
  # a local browser. Declaring a public_url instead would re-engage a second sign-in:
  # upstream ties public_url to auth in the branch this listener takes, and the
  # credential it then demands is the one-use link from `hermes webapp`, which a
  # single-click Coder tile cannot chase. The perimeter is Coder share=owner plus
  # Cloudflare Access; the webapp needs to trust no public hostname at all.
}

# Storage boundary for this default workspace template:
# - Coder control-plane state stays on the shared-core Postgres service managed by dokploy-wizard.
# - Workspace /home stays on a per-workspace local Docker volume in this slice.
# - SeaweedFS-backed workspace/home mounting is intentionally deferred until a later task.

data "coder_provisioner" "me" {}
data "coder_workspace" "me" {}
data "coder_workspace_owner" "me" {}

resource "coder_agent" "main" {
  arch = data.coder_provisioner.me.arch
  os   = "linux"
  dir  = "/home/coder"

  # Box-measured (ADR 0019): the agent execs startup_script as ONE argv (Linux
  # MAX_ARG_STRLEN = 128KiB), so the ~150KiB boot script rides in gzip-compressed
  # behind this one-line wrapper; the body lives in local.startup_body at the end
  # of this file — terraform 1.17.2 (the coder image's pin) parses heredocs only
  # at statement level, so it cannot live inline inside the interpolation.
  startup_script = "echo ${local.startup_script_b64gz} | base64 -d | gzip -d | bash"
}

module "code-server" {
  count    = data.coder_workspace.me.start_count
  source   = "registry.coder.com/coder/code-server/coder"
  version  = "~> 1.0"
  agent_id = coder_agent.main.id
  folder   = "/home/coder"
  order    = 1
}

resource "coder_app" "opencode" {
  agent_id     = coder_agent.main.id
  slug         = "opencode"
  display_name = "OpenCode"
  icon         = "https://raw.githubusercontent.com/anomalyco/opencode/refs/heads/dev/packages/ui/src/assets/favicon/favicon-v3.svg"
  # Subdomain app: opencode serve v2 has no base-path support, so it must be
  # served at an origin root (via the coder wildcard host) rather than behind
  # a mounted-path proxy.
  url          = "http://localhost:4096"
  share        = "owner"
  subdomain    = true
  order        = 2

  healthcheck {
    url       = "http://localhost:4096"
    interval  = 5
    threshold = 12
  }
}

resource "coder_app" "hermes_desktop" {
  agent_id     = coder_agent.main.id
  slug         = local.hermes_desktop_slug
  display_name = "Hermes Desktop (Web)"
  icon         = "https://raw.githubusercontent.com/NousResearch/hermes-agent/refs/heads/main/apps/desktop/assets/icon.png"
  # Subdomain app: the Desktop renderer is a root-path SPA with no base-path support,
  # so it rides the Coder wildcard route rather than a /apps/<slug> mount. The port
  # named here is the loopback front, never the webapp listener itself.
  url          = "http://localhost:9120"
  share        = "owner"
  subdomain    = true
  # "tab" is one of the three words the provider accepts (window, tab, slim-window);
  # anything else fails the whole plan. Opening in Coder's frame would nest a sign-in
  # form inside a frame that redirects, so the tile hands the browser a real tab.
  open_in      = "tab"
  order        = 3

  healthcheck {
    # /api/health is the endpoint the webapp answers without a session; the request
    # reaches it through the loopback front, so a dead front or a dead listener both
    # read unhealthy here, and only a live chain reads healthy.
    url       = "http://localhost:9120/api/health"
    interval  = 5
    threshold = 60
  }
}

resource "docker_volume" "home_volume" {
  name = "coder-${data.coder_workspace.me.id}-home"
  lifecycle {
    ignore_changes = all
  }
}

resource "docker_container" "workspace" {
  count    = data.coder_workspace.me.start_count
  # ADR 0032: the floating :ubuntu tag is digest-pinned (measured against the
  # running base on the reference box, Dec 15). `upgrade --check` reports tag
  # drift for this image; adoption is a template re-push, not a timer.
  image    = "codercom/enterprise-base:ubuntu@sha256:a04aeb8f8a3160d79c5cf86269b5f7bc599b81fe9b667997a6dd4a8b08b34c45"
  name     = "coder-${data.coder_workspace_owner.me.name}-${lower(data.coder_workspace.me.name)}"
  hostname = data.coder_workspace.me.name

  entrypoint = [
    "sh",
    "-c",
    replace(coder_agent.main.init_script, "/localhost|127\\.0\\.0\\.1/", "host.docker.internal"),
  ]

  env = [
    "CODER_AGENT_TOKEN=${coder_agent.main.token}",
    "DOKPLOY_WIZARD_CODER_CONTROL_PLANE_DATABASE_BACKEND=shared_core_postgres",
    "DOKPLOY_WIZARD_CODER_WORKSPACE_HOME_BACKEND=local_docker_volume",
    "DOKPLOY_WIZARD_CODER_WORKSPACE_HOME_STATUS=seaweedfs_deferred",
  ]

  host {
    host = "host.docker.internal"
    ip   = "host-gateway"
  }

  networks_advanced {
    name = data.docker_network.shared.name
  }

  # ~/shared rides an rclone FUSE mount. The workspace's own supervisor needs
  # /dev/fuse plus CAP_SYS_ADMIN and an AppArmor profile that lets the mount()
  # syscall through (the docker-default profile denies it: "mount failed:
  # Permission denied", measured live). The docker provider Coder ships
  # (kreuzwerker v4.7.0) cannot express capabilities — no cap_add, no
  # capability block — so the container goes privileged. This is a
  # single-tenant box and the container is already the user's own machine with
  # their own secrets on it; privileged widens what that machine may do, not
  # who may reach it.
  privileged = true

  devices {
    container_path = "/dev/fuse"
    host_path      = "/dev/fuse"
    permissions    = "rwm"
  }

  volumes {
    container_path = "/home/coder"
    volume_name    = docker_volume.home_volume.name
    read_only      = false
  }
}


locals {
  # Pinned OpenCode release (f16/f17, ADR 0019 addendum). The v2 installer without
  # VERSION fetches whatever is latest at first boot, and an unpinned fresh
  # workspace moved the UI under us (measured 2026-12-10: v1.17.8 -> v2.5.1;
  # that build hides the landing-composer model/agent pills that v2.2.5 — the
  # release on the operator's own laptop, the UX being matched — shows). Bump
  # deliberately.
  opencode_version = "2.2.5"

  # The workspace boot script body (moved here from the agent resource, ADR 0019).
  startup_body = <<-STARTUP
    set -e

    _SUDO=""
    if command -v sudo >/dev/null 2>&1; then
      _SUDO="sudo"
    fi

    # ADR 0019: the workspace ships passwordless sudo, as doctrine, not as an
    # accident of the base image — the trust boundary is the Coder session
    # (soon: Casdoor), the box is the person's own single-tenant machine, and
    # a sudo password there is ceremony with a drift vector (the mailson
    # disease: a local credential nothing manages). The WORKSPACE_SUDO_PASSWORD=1
    # variant opts back in: chpasswd to the stack password, a sudoers drop-in
    # that sorts AFTER the base image's `nopasswd` file (99- would not: digits
    # sort before letters and the LAST match wins — measured sudoers ordering),
    # and every privileged step below pipes the value the script already
    # holds. With the flag off the stack password never enters this bake at
    # all — verification 24 greps exactly that.
    DOKPLOY_WIZARD_WORKSPACE_SUDO_PASSWORD="__DOKPLOY_WIZARD_WORKSPACE_SUDO_PASSWORD__"
    DOKPLOY_WIZARD_SUDO_PASSWORD="__DOKPLOY_WIZARD_SUDO_PASSWORD__"
    if [ "$DOKPLOY_WIZARD_WORKSPACE_SUDO_PASSWORD" = "1" ] && [ -n "$DOKPLOY_WIZARD_SUDO_PASSWORD" ]; then
      _WIZ_SUDO_PW="$DOKPLOY_WIZARD_SUDO_PASSWORD"
      if printf 'coder:%s\n' "$_WIZ_SUDO_PW" | command sudo -n chpasswd 2>/dev/null \
         && printf 'coder ALL=(ALL) ALL\n' | command sudo -n tee /etc/sudoers.d/zz-dokploy-wizard-sudo >/dev/null 2>&1 \
         && command sudo -n visudo -c -f /etc/sudoers.d/zz-dokploy-wizard-sudo >/dev/null 2>&1; then
        _SUDO() { printf '%s\n' "$_WIZ_SUDO_PW" | command sudo -S -p '' "$@"; }
      else
        # A half-flipped box must still boot: keep NOPASSWD and say so.
        command sudo -n rm -f /etc/sudoers.d/zz-dokploy-wizard-sudo 2>/dev/null || true
        echo "dokploy-wizard: sudo password flip refused; staying passwordless this boot" >&2
      fi
    fi

    $_SUDO apt-get update -q
    $_SUDO apt-get install -y curl git ca-certificates wget btop python3 fuse3

    # OpenCode, skip if already installed. VERSION is pinned (f16): the v2
    # installer defaults to latest, and an unpinned fresh-volume boot silently
    # moved v1.17.8 -> v2.5.1 under the wizard (measured 2026-12-10: new layout,
    # hidden composer pills, "no models" reports). Bump deliberately with an ADR.
    # f17b: the env assignments MUST ride the `bash` end of the pipe — on the
    # curl end they configure curl, the script never sees VERSION, and the pin
    # silently no-ops (measured: a VERSION-pinned boot still installed 2.5.1).
    if ! command -v opencode >/dev/null 2>&1; then
      if ! curl -fsSL https://opencode.ai/v2/install | OPENCODE_INSTALL_DIR=/usr/local/bin VERSION=${local.opencode_version} bash; then
        if [ ! -x /home/coder/.opencode/bin/opencode ]; then
          echo "OpenCode installer did not produce a usable binary" >&2
          exit 1
        fi
      fi
    fi

    # f17: the home-volume fallback must NOT clobber a pinned install. The
    # home volume persists across rebuilds; once the (pre-pin, unpinned)
    # installer left a copy there, this unconditional symlink dragged every
    # later boot back onto that stale binary (measured: a 2.2.5/2.5.1-pinned
    # boot would still present the leftover home copy — both paths reported
    # v2.5.1 on the reference box).
    if ! command -v opencode >/dev/null 2>&1 && [ -x /home/coder/.opencode/bin/opencode ]; then
      $_SUDO ln -sf /home/coder/.opencode/bin/opencode /usr/local/bin/opencode
    fi

    # Zellij, skip if already installed
    if ! command -v zellij >/dev/null 2>&1; then
      ARCH=$(uname -m)
      ZELLIJ_URL="https://github.com/zellij-org/zellij/releases/latest/download/zellij-$${ARCH}-unknown-linux-musl.tar.gz"
      curl -fsSL "$${ZELLIJ_URL}" | $_SUDO tar -C /usr/local/bin -xz
    fi

    NEED_NODE=true
    if command -v node >/dev/null 2>&1; then
      NODE_MAJOR=$(node -p 'process.versions.node.split(".")[0]')
      if [ "$NODE_MAJOR" -ge 24 ]; then
        NEED_NODE=false
      fi
    fi
    if [ "$NEED_NODE" = true ]; then
      curl -fsSL https://deb.nodesource.com/setup_24.x | $_SUDO -E bash -
      $_SUDO apt-get install -y nodejs
    fi

    # Pi coding agent, installed on every wizard-managed workspace
    $_SUDO corepack enable
    $_SUDO corepack prepare pnpm@10.27.0 --activate

    export PNPM_HOME=/home/coder/.local/share/pnpm
    export PATH="$PNPM_HOME/bin:$PATH"
    mkdir -p "$PNPM_HOME/bin"
    touch /home/coder/.bashrc /home/coder/.profile
    append_rc_line() {
      line="$1"
      for rc_file in /home/coder/.bashrc /home/coder/.profile; do
        grep -qxF "$line" "$rc_file" 2>/dev/null || echo "$line" >> "$rc_file"
      done
    }
    append_rc_line 'export PNPM_HOME=/home/coder/.local/share/pnpm'
    # Single-quoted on purpose. Double-quoted, $PNPM_HOME and $PATH expanded in the
    # setup shell, so the guard never matched its own output and every workspace
    # start appended another absolute copy of the build PATH to both rc files.
    append_rc_line 'export PATH="$PNPM_HOME/bin:$PATH"'
    # npm global prefix bin: where the Hermes installer lands its binary.
    append_rc_line 'export PATH="/home/coder/.local/bin:$PATH"'

    if ! command -v pi >/dev/null 2>&1; then
      pnpm add -g @earendil-works/pi-coding-agent
    fi

    command -v pi
    pi --version
    bash -lc 'command -v pi && pi --version'

    # ADR 0019 toolchain: gh (GitHub), tea (Gitea), wrangler (Cloudflare).
    # Convenience, not load-bearing — every install failure is a stderr note,
    # never a dead boot. Commit J moves this whole ladder into the baked base
    # image; until then it installs idempotently per boot.
    if ! command -v gh >/dev/null 2>&1; then
      {
        curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
          | $_SUDO tee /usr/share/keyrings/githubcli-archive-keyring.gpg >/dev/null
        echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
          | $_SUDO tee /etc/apt/sources.list.d/github-cli.list >/dev/null
        $_SUDO apt-get update -q
        $_SUDO apt-get install -y gh
      } >/dev/null 2>&1 || echo "dokploy-wizard: gh install failed; continuing without it" >&2
    fi
    if ! command -v tea >/dev/null 2>&1; then
      # Correction 13b (box-measured at Gitea 28.4 / tea 0.16.0): there is no
      # versionless download pointer — the release assets carry the version
      # (tea-0.16.0-linux-amd64), so the guessed /latest/... routes 404 and
      # the workspace booted without the CLI. The durable lane asks gitea.com
      # where the newest linux-amd64 asset actually lives and follows that,
      # with one full-URL pin as the fallback origin.
      _dw_tea_ok=0
      _dw_tea_url=$(curl -fsSL --retry 3 --retry-delay 2 \
        "https://gitea.com/api/v1/repos/gitea/tea/releases/latest" \
        | python3 -c 'import json,sys; print(next((a["browser_download_url"] for a in json.load(sys.stdin).get("assets", []) if a.get("name", "").endswith("-linux-amd64")), ""))' 2>/dev/null || true)
      for _dw_try in "$_dw_tea_url" \
        "https://gitea.com/gitea/tea/releases/download/v0.16.0/tea-0.16.0-linux-amd64"; do
        [ -n "$_dw_try" ] || continue
        if curl -fsSL --retry 3 --retry-delay 2 -o /tmp/tea "$_dw_try"; then
          $_SUDO install -m 0755 /tmp/tea /usr/local/bin/tea && _dw_tea_ok=1 && break
        fi
      done
      [ "$_dw_tea_ok" = 1 ] \
        || echo "dokploy-wizard: tea download refused; continuing without it" >&2
      rm -f /tmp/tea
    fi
    if ! command -v wrangler >/dev/null 2>&1; then
      pnpm add -g wrangler >/dev/null 2>&1 || echo "dokploy-wizard: wrangler install failed; continuing without it" >&2
    fi

    export HERMES_HOME=/home/coder/.hermes
    export HERMES_INSTALL_DIR=/home/coder/.hermes/hermes-agent
    export NPM_CONFIG_PREFIX=/home/coder/.local
    export PATH="/home/coder/.local/bin:$PATH"
    export PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
    export HERMES_TEMPLATE_PROVIDER="__DOKPLOY_WIZARD_HERMES_INFERENCE_PROVIDER__"
    export HERMES_TEMPLATE_MODEL="__DOKPLOY_WIZARD_HERMES_MODEL__"
    export HERMES_TEMPLATE_BASE_URL="__DOKPLOY_WIZARD_HERMES_BASE_URL__"
    export HERMES_TEMPLATE_API_KEY="__DOKPLOY_WIZARD_HERMES_API_KEY__"
    export HERMES_TEMPLATE_API_KEY_PLACEHOLDER="__DOKPLOY_WIZARD_HERMES_API_KEY_PLACEHOLDER__"
    # -- wizard: per-workspace LiteLLM identity --------------------------------
    # The baked template key is shared by every workspace. When the wizard
    # provided an issuer key, this workspace mints its own virtual key named
    # coder-<login>-<workspace> and owned by the person's gateway user: spend
    # attributes per person and machine, and rotating one workspace's key
    # touches no other. The pair is the honest
    # identity — Coder workspace names are unique only PER OWNER, so a bare
    # workspace name let a second owner's "dev" adopt the first owner's key.
    # The token derives from issuer + that label, so restarts adopt the same
    # key and an issuer rotation re-mints for free. Any failure falls back to
    # the baked shared key: a workspace without a personal key still starts
    # with AI.
    DOKPLOY_WIZARD_LITELLM_ISSUER_KEY="__DOKPLOY_WIZARD_LITELLM_ISSUER_KEY__"
    # The sentinel is deliberately NOT in the wizard's replacement map (the same
    # trick the Hermes wiring above uses): comparing the assignment against a
    # second copy of the marker would compare the real key to itself after
    # substitution, fail the guard, and silently skip minting forever.
    DOKPLOY_WIZARD_LITELLM_ISSUER_KEY_SENTINEL="__DOKPLOY_WIZARD_LITELLM_ISSUER_KEY_SENTINEL__"
    DOKPLOY_WIZARD_WORKSPACE_API_KEY=""
    DOKPLOY_WIZARD_ENV_API_KEY_OVERRIDE="$${AI_DEFAULT_API_KEY:-}"
    if [ -n "$DOKPLOY_WIZARD_LITELLM_ISSUER_KEY" ] && \
       [ "$DOKPLOY_WIZARD_LITELLM_ISSUER_KEY" != \
         "$DOKPLOY_WIZARD_LITELLM_ISSUER_KEY_SENTINEL" ]; then
      DOKPLOY_WIZARD_WORKSPACE_API_KEY=$(
        DOKPLOY_LITELLM_BASE_URL="$HERMES_TEMPLATE_BASE_URL" \
        DOKPLOY_LITELLM_ISSUER_KEY="$DOKPLOY_WIZARD_LITELLM_ISSUER_KEY" \
        DOKPLOY_WORKSPACE_NAME="${data.coder_workspace.me.name}" \
        DOKPLOY_WORKSPACE_OWNER="${data.coder_workspace_owner.me.name}" \
        DOKPLOY_WORKSPACE_OWNER_EMAIL="${data.coder_workspace_owner.me.email}" \
        DOKPLOY_WIZARD_LITELLM_ALLOW_NEW_USERS="__DOKPLOY_WIZARD_LITELLM_ALLOW_NEW_USERS__" \
        DOKPLOY_WIZARD_LITELLM_ALLOWED_USERS="__DOKPLOY_WIZARD_LITELLM_ALLOWED_USERS__" \
        DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN="__DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN__" \
        DOKPLOY_WIZARD_LITELLM_DENY_MODEL="__DOKPLOY_WIZARD_LITELLM_DENY_MODEL__" \
        DOKPLOY_WIZARD_LITELLM_GRANTED_MODELS="__DOKPLOY_WIZARD_LITELLM_GRANTED_MODELS__" \
        python3 - <<'MINTPY'
import hashlib, json, os, urllib.error, urllib.request

base = os.environ.get("DOKPLOY_LITELLM_BASE_URL", "").rstrip("/")
issuer = os.environ.get("DOKPLOY_LITELLM_ISSUER_KEY", "")
workspace = os.environ.get("DOKPLOY_WORKSPACE_NAME", "")
owner = os.environ.get("DOKPLOY_WORKSPACE_OWNER", "")
# ADR 0017: the minted key names its person end to end — the email rides as
# metadata.casdoor_user (the Casdoor identity from commit D on; an email today),
# and the key joins the owner's personal team (`user-<login>`, created by the
# identity lane). The team is tried first and dropped on refusal only: the
# lane may not have stood it up yet (a brand-new person can boot before the
# next timer pass), and falling back to the shared baked key there would hand
# a denied owner the exact bypass the policy lane exists to prevent. A key
# minted teamless converges on next boot — or on any shared-core pass sooner,
# since the admin-side sweep backfills the team without a reboot.
owner_email = os.environ.get("DOKPLOY_WORKSPACE_OWNER_EMAIL", "").strip().lower()
# Operator model access is opt-in for new users: the wizard bakes the policy
# (ALLOW_LITELLM_MODELS_FOR_NEW_USERS + ALLOWED_LITELLM_ADDITIONAL_USERS + the
# seeded admin login, always exempt) and a denied owner mints a key scoped to
# the deny model instead of the operator's models. Boot stays healthy, spend
# stays attributed, and inference fails honestly at the gateway — rather than
# the no-key fallback handing the workspace the shared baked key, which would
# bypass the policy entirely. The shared-core reconcile sweep re-scopes
# existing keys the same way when the policy flips — and migrates their alias
# and owner attribution in place — so no reboot is needed.
# The grant itself is the wizard's named access group (baked from
# WORKSPACE_KEY_GRANTED_MODELS, single source): the group carries every synced
# model, so autosync re-grants new models to standing keys without a re-mint.
granted_models = [
    item.strip()
    for item in os.environ.get("DOKPLOY_WIZARD_LITELLM_GRANTED_MODELS", "").split(",")
    if item.strip()
]
if any(item.startswith("__DOKPLOY_WIZARD") for item in granted_models):
    # Unmapped marker (pre-group template build): keep the legacy grant.
    granted_models = ["sync/*", "sync/default-chat"]
allow_new_users = os.environ.get("DOKPLOY_WIZARD_LITELLM_ALLOW_NEW_USERS", "") == "true"
allowed_users = {
    item.strip().lower()
    for item in os.environ.get("DOKPLOY_WIZARD_LITELLM_ALLOWED_USERS", "").split(",")
    if item.strip()
}
admin_login = os.environ.get("DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN", "").strip().lower()
deny_model = os.environ.get("DOKPLOY_WIZARD_LITELLM_DENY_MODEL", "").strip()
if (
    allow_new_users
    or owner.lower() in allowed_users
    or (admin_login and owner.lower() == admin_login)
):
    models = granted_models
elif deny_model:
    models = [deny_model]
else:
    # Unmapped marker (pre-policy template build): keep the legacy grant.
    models = granted_models
if base and issuer and workspace and owner:
    label = owner + "-" + workspace
    token = "sk-" + hashlib.sha256((issuer + ":" + label).encode()).hexdigest()[:40]

    def mint_request(method, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            base + path,
            method=method,
            data=data,
            headers={"Authorization": "Bearer " + issuer, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                try:
                    return resp.status, json.loads(resp.read().decode())
                except Exception:
                    return resp.status, None
        except urllib.error.HTTPError as exc:
            return exc.code, None
        except Exception:
            return 0, None

    mint_metadata = {
        "managed_by": "dokploy-wizard",
        "coder_workspace": workspace,
        "coder_owner": owner,
    }
    if owner_email:
        mint_metadata["casdoor_user"] = owner_email

    def mint_generate(with_team=True):
        payload = {
            "key": token,
            "key_alias": "coder-" + label,
            "user_id": owner,
            "models": models,
            "metadata": mint_metadata,
        }
        if with_team:
            payload["team_id"] = "user-" + owner.lower()
        status, _body = mint_request("POST", "/key/generate", payload)
        if with_team and status != 200:
            # The personal team does not stand yet (or this build refuses the
            # id): retry once teamless. A minted key beats tuple completeness
            # — the sweep backfills the team without a reboot.
            mint_generate(with_team=False)

    def minted_fields(info):
        # /key/info exposes the grant flat or nested under "info" depending on
        # the LiteLLM build; absence means unknown, not mismatched — the
        # admin-side sweep is what enforces policy without a reboot anyway.
        # The alias and owner reads follow the same unknown-then-spare rule: a
        # build that hides a field never triggers a retire on that field.
        holders = [info]
        if isinstance(info, dict) and isinstance(info.get("info"), dict):
            holders.append(info["info"])
        models = alias = user = None
        for holder in holders:
            if not isinstance(holder, dict):
                continue
            if models is None and isinstance(holder.get("models"), list):
                models = sorted(str(item) for item in holder["models"])
            if alias is None and holder.get("key_alias"):
                alias = str(holder["key_alias"])
            if user is None and holder.get("user_id"):
                user = str(holder["user_id"])
        return models, alias, user

    # info-then-generate: a previous boot (or a recreate under the same
    # workspace identity) already owns this deterministic token; adopt it
    # rather than collide. When the policy moved since the key was minted —
    # or the key predates the coder- alias / owner attribution — retire and
    # re-mint under the same deterministic token (spend attribution survives
    # the swap). The final re-info is what decides: if minting was refused
    # for any reason the fallback below keeps the baked shared key.
    expected_alias = "coder-" + label
    status, info = mint_request("GET", "/key/info?key=" + token)
    if status != 200:
        mint_generate()
    else:
        current_models, current_alias, current_user = minted_fields(info)
        drifted = (
            (
                current_models is not None
                and current_models != sorted(str(item) for item in models)
            )
            or (current_alias is not None and current_alias != expected_alias)
            or (current_user is not None and current_user != owner)
        )
        if drifted:
            mint_request("POST", "/key/delete", {"keys": [token]})
            mint_generate()
    if mint_request("GET", "/key/info?key=" + token)[0] == 200:
        # Upgrade cleanup: pre owner-scoping, the token derived from issuer +
        # bare workspace name. That key is deterministic too, so retire it
        # once the new one stands — otherwise the sweep's workspace-key spare
        # strands it forever (nothing would ever mint or delete it again).
        old_token = "sk-" + hashlib.sha256((issuer + ":" + workspace).encode()).hexdigest()[:40]
        if old_token != token and mint_request("GET", "/key/info?key=" + old_token)[0] == 200:
            mint_request("POST", "/key/delete", {"keys": [old_token]})
        print(token)
MINTPY
      ) || DOKPLOY_WIZARD_WORKSPACE_API_KEY=""
    fi
    if [ -n "$DOKPLOY_WIZARD_WORKSPACE_API_KEY" ]; then
      export HERMES_TEMPLATE_API_KEY="$DOKPLOY_WIZARD_WORKSPACE_API_KEY"
    fi
    export DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON="__DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON__"
    export HERMES_PUBLIC_ORIGIN="__DOKPLOY_WIZARD_CODER_PUBLIC_ORIGIN__"

    # -- wizard: storage surfaces (~/private + group-gated ~/shared[-name]) ----
    # FileX folders ride into every workspace as live FUSE folders: rclone
    # mounts over FileX's own S3 door with a disk-backed hot cache. Names are
    # always visible, content arrives on first open, idle files are evicted —
    # a window onto the storage, never a full clone. ADR 0018 doctrine: the
    # person's PRIVATE folder mounts automatically for everyone (admin
    # included; created on first use; nobody else browses it), and every
    # SHARED folder mounts only for members of its gate group — the admin is
    # the only initial member of every group, so a fresh collaborator sees
    # plain folders until someone checks the box. Each workspace mints its own
    # S3 key labeled <login>-<workspace>, so every write names a person and a
    # machine: file rows record the key's owner, overwrites snapshot into
    # FileX's version catalogue, and the label ties the write to one workspace.
    # The account IS the person — their real Coder email, springing at first
    # boot if they have no FileX account yet (the deployer's does exist: the
    # pack's admin bootstrap, which the lane then adopts rather than
    # duplicating) — and a manual account owning the login name under a
    # different email keeps its own secret and its own meaning (the mount then
    # skips, never resets). Every
    # workspace, the admin's included, rides these same rules. Nothing in the
    # setup can take a workspace down: the whole thing runs in the background,
    # every failure logs and exits, and the mount points simply stay plain
    # folders.
    DOKPLOY_WIZARD_FILEX_URL="__DOKPLOY_WIZARD_FILEX_INTERNAL_URL__"
    # The *_SENTINEL__ markers are deliberately absent from the wizard's
    # replacement map (same trick as the issuer guard): a guard comparing
    # against a second copy of a replaced marker would compare the real value
    # to itself and skip the mount forever.
    DOKPLOY_WIZARD_FILEX_URL_SENTINEL="__DOKPLOY_WIZARD_FILEX_INTERNAL_URL_SENTINEL__"
    DOKPLOY_WIZARD_FILEX_PROVISIONER_TOKEN="__DOKPLOY_WIZARD_FILEX_PROVISIONER_TOKEN__"
    DOKPLOY_WIZARD_FILEX_PROVISIONER_SENTINEL="__DOKPLOY_WIZARD_FILEX_PROVISIONER_TOKEN_SENTINEL__"
    DOKPLOY_WIZARD_FILEX_ACCOUNT_PASSWORD="__DOKPLOY_WIZARD_FILEX_ACCOUNT_PASSWORD__"
    DOKPLOY_WIZARD_FILEX_SHARED_FOLDERS="__DOKPLOY_WIZARD_FILEX_SHARED_FOLDERS__"
    if [ -n "$DOKPLOY_WIZARD_FILEX_URL" ] && \
       [ "$DOKPLOY_WIZARD_FILEX_URL" != "$DOKPLOY_WIZARD_FILEX_URL_SENTINEL" ] && \
       [ -n "$DOKPLOY_WIZARD_FILEX_PROVISIONER_TOKEN" ] && \
       [ "$DOKPLOY_WIZARD_FILEX_PROVISIONER_TOKEN" != \
         "$DOKPLOY_WIZARD_FILEX_PROVISIONER_SENTINEL" ]; then
      export DOKPLOY_FX_URL="$DOKPLOY_WIZARD_FILEX_URL"
      export DOKPLOY_FX_TOKEN="$DOKPLOY_WIZARD_FILEX_PROVISIONER_TOKEN"
      export DOKPLOY_FX_LOGIN="${data.coder_workspace_owner.me.name}"
      export DOKPLOY_FX_WORKSPACE="${data.coder_workspace.me.name}"
      # The account IS the person: email = their real Coder email (the same
      # identity the pack bootstrapped as the FileX admin for the deployer,
      # so the deployer's mount rides their own human account, not a twin).
      # Password = the stack admin password, one operator credential across
      # the stack (the gitea lane's choice); a boot-time PATCH keeps it true
      # after rotation. The pre-identity-fix derivation seed is retired.
      export DOKPLOY_FX_REAL_EMAIL="${data.coder_workspace_owner.me.email}"
      export DOKPLOY_FX_PASSWORD="$DOKPLOY_WIZARD_FILEX_ACCOUNT_PASSWORD"
      # ADR 0018: the folder:group map and the deployer's own login (the admin
      # is a member of every gate group by construction, so their mounts never
      # wait on a checkbox).
      export DOKPLOY_FX_SHARED_FOLDERS="$DOKPLOY_WIZARD_FILEX_SHARED_FOLDERS"
      export DOKPLOY_FX_ADMIN_LOGIN="__DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN__"
      (
        # Background on purpose: identity calls and the first rclone download
        # must never hold the IDE hostage. set -e inside so the first real
        # failure ends this subshell quietly; the boot does not care.
        set -e
        mkdir -p "$HOME/.config/rclone" "$HOME/.config/dokploy" "$HOME/.local/share/dokploy" "$HOME/private" "$HOME/shared"
        if ! command -v fusermount3 >/dev/null 2>&1; then
          # The foreground apt may still be running behind us; retry past the
          # dpkg lock for a minute before giving the mount up in the log.
          for _attempt in 1 2 3 4 5 6; do
            sleep 10
            command -v fusermount3 >/dev/null 2>&1 && break
            $_SUDO apt-get -qq -y install fuse3 >/dev/null 2>&1 || true
          done
        fi
        command -v fusermount3 >/dev/null 2>&1 || { echo "shared: no fusermount3; skipping storage mounts"; exit 0; }
        [ -e /dev/fuse ] || { echo "shared: /dev/fuse not exposed to this workspace; skipping"; exit 0; }

        RCLONE_BIN="$HOME/.local/bin/rclone"
        if [ ! -x "$RCLONE_BIN" ]; then
          curl -fsSL -o /tmp/rclone.zip https://downloads.rclone.org/rclone-current-linux-amd64.zip
          python3 - "$RCLONE_BIN" <<'RCLONEPY'
import os
import stat
import sys
import zipfile

dest = sys.argv[1]
with zipfile.ZipFile("/tmp/rclone.zip") as archive:
    member = next(n for n in archive.namelist() if n.split("/")[-1] == "rclone")
    with archive.open(member) as source, open(dest, "wb") as out:
        out.write(source.read())
os.chmod(dest, os.stat(dest).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
RCLONEPY
          rm -f /tmp/rclone.zip
        fi
        export DOKPLOY_RCLONE="$RCLONE_BIN"

        python3 - <<'FILEXPROV'
import json, os, subprocess, urllib.error, urllib.request

base = os.environ["DOKPLOY_FX_URL"].rstrip("/")
token = os.environ["DOKPLOY_FX_TOKEN"]
login = os.environ["DOKPLOY_FX_LOGIN"]
workspace = os.environ["DOKPLOY_FX_WORKSPACE"]
password = os.environ["DOKPLOY_FX_PASSWORD"]
email = os.environ["DOKPLOY_FX_REAL_EMAIL"].strip().lower()
legacy_email = login + "@coder.wizard.local"  # pre-fix lane value; never minted again
label = login + "-" + workspace
admin_login = os.environ.get("DOKPLOY_FX_ADMIN_LOGIN", "").strip().lower()
rclone = os.environ.get("DOKPLOY_RCLONE", "")
env_path = os.path.expanduser("~/.config/dokploy/shared-mount.env")


def note(mount, message):
    print("shared: " + mount + ": " + message)


def call(method, path, bearer=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if bearer:
        req.add_header("Authorization", "Bearer " + bearer)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode() or "null")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "null")
        except Exception:
            return exc.code, None
    except Exception:
        return 0, None


def read_env(path):
    values = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if "=" in line:
                    key, _, value = line.partition("=")
                    values[key.strip()] = value.strip().strip('"')
    except FileNotFoundError:
        pass
    return values


existing = read_env(env_path)
if not email:
    note("storage", "skipped: no real email for '" + login + "'; mounts stay plain folders")
    raise SystemExit

# The ADR 0018 folder spec, same grammar as the wizard's parse_shared_folders.
# An UNMAPPED marker (template rendered by a pre-0018 coder build) or a stray
# dollar-form reads as "no config" and keeps the Files:team default.
spec = os.environ.get("DOKPLOY_FX_SHARED_FOLDERS", "")
if spec.startswith("__") or spec.startswith("$"):
    spec = ""
spec = spec.strip() or "Files:team"
folders = []  # (mount dir, folder/bucket name, gate group)
_seen = set()
for entry in spec.split(","):
    entry = entry.strip()
    if not entry:
        continue
    folder, sep, group = entry.partition(":")
    folder = folder.strip()
    if not folder:
        continue
    group = (group.strip() if sep else "") or folder
    if folder.lower() in _seen:
        continue
    _seen.add(folder.lower())
    # `Shared` is the built-in default storage and keeps the historical
    # ~/shared mount point; the legacy capitalization `Files` (a box built
    # before the rename) maps to the same place. Every extra folder gets
    # ~/shared-<name>.
    mount_dir = "shared" if folder.lower() in ("files", "shared") else "shared-" + folder.lower()
    folders.append((mount_dir, folder, group))

# 1) The person's own FileX account, found by their real email, lazily
#    created through the provisioner when missing. The deployer's email
#    already IS a FileX account — the admin the pack bootstrapped — so the
#    deployer's mount rides that human account instead of springing a twin
#    under a machine email (measured: the pre-fix twin is exactly what
#    made the account list confusing). A manual account owning the login
#    name under a different email keeps its own secret and its own meaning:
#    this lane skips it, never resets it.
status, users = call("GET", "/api/admin/users", token)
if status != 200:
    note("storage", "skipped: provisioner token rejected by /api/admin/users (HTTP %s)" % status)
    raise SystemExit
rows = users if isinstance(users, list) else (users or {}).get("users", [])
user = next(
    (
        row
        for row in rows
        if isinstance(row, dict) and str(row.get("email") or "").lower() == email
    ),
    None,
)
if user is None:
    by_name = next(
        (row for row in rows if isinstance(row, dict) and row.get("username") == login),
        None,
    )
    if by_name is not None:
        if str(by_name.get("email") or "").lower() == legacy_email:
            note("storage", "skipped: '" + login + "' still rides the pre-fix coder.wizard.local account")
        else:
            note("storage", "skipped: a manual FileX account owns '" + login + "'")
        raise SystemExit
    status, user = call(
        "POST", "/api/admin/users", token,
        {"email": email, "username": login, "role": "user", "password": password},
    )
    if status not in (200, 201) or not isinstance(user, dict) or "id" not in user:
        note("storage", "skipped: could not create the FileX account (HTTP %s)" % status)
        raise SystemExit
    note("storage", "created the FileX account for '" + login + "'")
else:
    # Adopted account (the deployer's admin included): re-sync the password
    # to the stack admin password, so one rotation strands neither the mount
    # nor the web sign-in (admin-route password PATCH measured live).
    status, _body = call(
        "PATCH", "/api/admin/users/%s" % user.get("id"), token, {"password": password}
    )
    if status == 200:
        note("storage", "synced the FileX password for '" + login + "' to the stack admin password")
    else:
        note("storage", "warning: password sync for '" + login + "' refused (HTTP %s)" % status)

# 2) Sign in as the owner: every credential below belongs to that person, not
#    to the provisioner — this is where the provisioner's admin power retires.
status, session = call(
    "POST", "/api/auth/login",
    body={"email": email, "password": password},
)
if status != 200 or not isinstance(session, dict) or not session.get("token"):
    note("storage", "skipped: FileX sign-in as '" + login + "' refused (password not ours?)")
    raise SystemExit
user_jwt = session["token"]

# 3) One S3 key per (user, workspace). The stored secret rides on until it
#    stops authenticating; then label-match, delete, re-mint (secrets show
#    once at creation — the env file is their only home).
status, listed = call("GET", "/api/auth/s3-keys", user_jwt)
key_rows = (listed or {}).get("keys", []) if isinstance(listed, dict) else []
access = existing.get("SHARED_ACCESS_KEY_ID")
secret = existing.get("SHARED_SECRET_ACCESS_KEY")
adopted = False
for row in key_rows:
    if not isinstance(row, dict) or row.get("label") != label:
        continue
    if access and row.get("access_key_id") == access:
        adopted = True
    else:
        call("DELETE", "/api/auth/s3-keys/%s" % row.get("id"), user_jwt)
if not adopted:
    status, created = call("POST", "/api/auth/s3-keys", user_jwt, {"label": label})
    payload = created if isinstance(created, dict) else {}
    key_row = payload.get("key") if isinstance(payload.get("key"), dict) else {}
    access = key_row.get("access_key_id") or payload.get("access_key_id")
    secret = payload.get("secret")
    if not access or not secret:
        note("storage", "skipped: S3 key mint failed (HTTP %s)" % status)
        raise SystemExit
    note("storage", "minted S3 key '" + label + "'")

# 4) A scoped ai token for the helper commands (/api/ai is token-only by
#    design; FileX issues read/write/delete/mcp/admin — no narrower "list"
#    exists, and a restore IS a write, so read+write is the honest floor).
ai_label = "coder-" + login
ai_token = existing.get("SHARED_AI_TOKEN")
ai_alive = False
if ai_token:
    # Liveness probe on the team folder: `Shared` is the current name, `Files`
    # the pre-rename one (a box whose rename was refused keeps answering on
    # the legacy path). Either 200 means the token still rides real grants.
    for probe_path in ("Shared%3A%2F%2F", "Files%3A%2F%2F"):
        ai_alive_status, _ = call("GET", "/api/ai/versions?path=" + probe_path, ai_token)
        if ai_alive_status == 200:
            ai_alive = True
            break
if not ai_alive:
    status, tokens = call("GET", "/api/admin/ai-tokens", token)
    for row in ((tokens or {}).get("tokens", []) if isinstance(tokens, dict) else []):
        if isinstance(row, dict) and row.get("label") == ai_label and row.get("user_id") == user.get("id"):
            call("DELETE", "/api/admin/ai-tokens/%s" % row.get("id"), token)
    status, minted = call(
        "POST", "/api/admin/ai-tokens", token,
        {"label": ai_label, "user_id": user.get("id"), "scopes": "read,write", "kind": "user"},
    )
    ai_token = (minted or {}).get("token") if isinstance(minted, dict) else None
    if not ai_token:
        note("storage", "warning: helper token mint failed (HTTP %s); shared-versions stays offline" % status)

# 5) The ADR 0018 mount plan: the private folder always, each shared folder
#    only for members of its gate group.
status, group_body = call("GET", "/api/admin/groups", token)
groups_readable = status == 200
group_rows = [
    row
    for row in (group_body if isinstance(group_body, list) else (group_body or {}).get("groups", []))
    if isinstance(row, dict)
]


def group_names_of(row):
    raw = row.get("groups") or row.get("group_names") or row.get("member_of") or []
    names = set()
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                names.add(item.lower())
            elif isinstance(item, dict):
                name = item.get("name") or item.get("group_name")
                if name:
                    names.add(str(name).lower())
    return names


row_groups = group_names_of(user)


def holds(group):
    """True / False / None (= "the data cannot answer; mount anyway").

    The deployer admin holds every gate group by construction. A user row
    that carries a groups field is the authority for that person. A group
    list that answers but has never heard of the name means nobody holds it
    (fresh-box state after the pack's creation refusal included). A group row
    without any membership field cannot distinguish member from not-yet —
    None, and the mount proceeds: the FileX S3 door itself is the real gate
    (a key that may not see the folder gets 403 at read time), so the wrong
    guess costs an empty folder, never leaked content.
    """
    if admin_login and login == admin_login:
        return True
    if group.lower() in row_groups:
        return True
    if not groups_readable:
        return None
    for row in group_rows:
        if str(row.get("name") or row.get("group_name") or "").lower() != group.lower():
            continue
        for key in ("members", "user_ids", "member_ids"):
            value = row.get(key)
            if not isinstance(value, list):
                continue
            for item in value:
                if isinstance(item, dict):
                    if str(item.get("id") or item.get("user_id") or "") == str(user.get("id") or ""):
                        return True
                    if str(item.get("email") or "").lower() == email:
                        return True
                elif str(item) == str(user.get("id") or "") or str(item).lower() == email:
                    return True
        # The row carries at least one membership field and it says "no": that
        # is an answer. Only a row that never speaks about membership at all
        # leaves the question open.
        if any(isinstance(row.get(key), list) for key in ("members", "user_ids", "member_ids")):
            return False
        return None
    return False  # the group is not in a readable list: it does not exist yet


# The personal folder: the identity lane provisions `Private-<login>` (a FileX
# storage on the versioned team bucket, prefix `private/<login>`, owner-granted
# to this person alone — ADR 0018 addendum 2026-12-10), so that name is tried
# first and gives a fresh box its deterministic mount. The older candidates
# stay behind it so a box built before that lane mounts what it already has;
# last resort claims `<login>-private` through the door itself.
private_bucket = None
try:
    listing = subprocess.run(
        [rclone, "lsd", "filex:"], capture_output=True, text=True, timeout=30
    ) if rclone else None
    bucket_names = {
        line.split()[-1]
        for line in (listing.stdout if listing else "").splitlines()
        if line.split()
    }
    for candidate in ("Private-" + login, "Personal", "Home", login, "Files-" + login, login + "-private"):
        if candidate in bucket_names:
            private_bucket = candidate
            break
    if private_bucket is None:
        private_bucket = login + "-private"
        made = subprocess.run(
            [rclone, "mkdir", "filex:" + private_bucket], capture_output=True, text=True, timeout=30
        )
        if made.returncode != 0:
            note("private", "skipped: personal storage unreachable (%s)" % (made.stderr.strip()[:120] or "rclone mkdir failed"))
            private_bucket = None
except Exception as exc:
    note("private", "skipped: bucket listing failed (%s)" % exc)
    private_bucket = None

mounts = []  # (mount dir, bucket)
if private_bucket is not None:
    mounts.append(("private", private_bucket))
for mount_dir, folder, group in folders:
    # The dir exists either way: a non-member's ~/shared-lab is an honest
    # plain folder with a lane note, not a missing path.
    os.makedirs(os.path.expanduser("~/" + mount_dir), exist_ok=True)
    verdict = holds(group)
    if verdict is False:
        note(mount_dir, "not a member of '" + group + "'; skipped")
        continue
    if verdict is None:
        note(mount_dir, "group data unreadable; mounting anyway (FileX's S3 door is the real gate)")
    mounts.append((mount_dir, folder))

with open(env_path, "w", encoding="utf-8") as handle:
    handle.write('DOKPLOY_FX_URL="%s"\n' % base)
    handle.write('SHARED_ACCESS_KEY_ID="%s"\n' % access)
    handle.write('SHARED_SECRET_ACCESS_KEY="%s"\n' % (secret or ""))
    handle.write('SHARED_LABEL="%s"\n' % label)
    handle.write('SHARED_LOGIN="%s"\n' % login)
    handle.write('SHARED_PASSWORD="%s"\n' % password)
    handle.write('SHARED_AI_TOKEN="%s"\n' % (ai_token or ""))
    handle.write('SHARED_CACHE_SIZE="%s"\n' % (existing.get("SHARED_CACHE_SIZE") or "10G"))
    handle.write('SHARED_CACHE_AGE="%s"\n' % (existing.get("SHARED_CACHE_AGE") or "48h"))
    # ADR 0018 mount plane: one BUCKET_<dir> entry per live mount. The
    # SHARED_* bucket names below stay for the legacy-env-file supervisor path
    # and for helpers called without a mount argument.
    handle.write('MOUNT_DIRS="%s"\n' % " ".join(mount_dir for mount_dir, _ in mounts))
    for mount_dir, bucket in mounts:
        handle.write('BUCKET_%s="%s"\n' % (mount_dir.replace("-", "_"), bucket))
    first_shared = next((bucket for mount_dir, bucket in mounts if mount_dir != "private"), "Shared")
    first_shared_dir = next((mount_dir for mount_dir, _ in mounts if mount_dir != "private"), "shared")
    handle.write('SHARED_BUCKET="%s"\n' % first_shared)
    handle.write('SHARED_MOUNT_DIR="%s"\n' % first_shared_dir)
os.chmod(env_path, 0o600)

with open(os.path.expanduser("~/.config/rclone/rclone.conf"), "w", encoding="utf-8") as handle:
    handle.write("[filex]\n")
    handle.write("type = s3\n")
    # provider "Other", not "AWS": rclone 1.76's AWS-SDKv2 path computes a
    # flexible checksum from a seekable body and dies on FileX's door
    # ("failed to seek body to start") before the PUT is ever sent (measured
    # live; the flag --s3-disable-checksum does not bypass it). "Other" signs
    # the plain PUT and the write lands — FileX catalogs it with the key's
    # owner as the file's owner.
    handle.write("provider = Other\n")
    handle.write("endpoint = %s/s3\n" % base)
    handle.write("env_auth = false\n")
    handle.write("access_key_id = %s\n" % access)
    handle.write("secret_access_key = %s\n" % (secret or ""))
    handle.write("force_path_style = true\n")
os.chmod(os.path.expanduser("~/.config/rclone/rclone.conf"), 0o600)
note("storage", "ready: " + (", ".join("~/%s -> %s" % pair for pair in mounts) if mounts else "no mounts configured"))
FILEXPROV

        test -f "$HOME/.config/dokploy/shared-mount.env" || exit 0

        cat > "$HOME/.local/bin/filex-shared-supervisor" <<'SUPERVISOR'
#!/bin/bash
# dokploy-wizard storage-mount supervisor: keeps every configured FileX mount
# (~/private plus each group-gated ~/shared[-name]) alive, and re-reads the env
# file every cycle so `shared-cache 20G` takes effect on the next remount
# without restarting anything. flock (held by the launcher) keeps exactly one
# supervisor per workspace across agent restarts.
# --allow-non-empty: the mount points live on the persistent home volume, so
# anything written while a mount was down (its whole design promise: stay a
# plain folder, never eat the boot) sits there when the mount returns. FUSE
# would refuse a non-empty directory by default and retry forever (measured);
# the flag mounts over the top, shadowing those files until the mount dies.
umask 022
ENV_FILE="$HOME/.config/dokploy/shared-mount.env"
while :; do
  # shellcheck disable=SC1090
  . "$ENV_FILE" 2>/dev/null || { sleep 30; continue; }
  dirs="$MOUNT_DIRS"
  if [ -z "$dirs" ]; then
    # Env file written before ADR 0018: one ~/shared mount, today's behavior,
    # until the next boot re-renders it in the multi-mount format.
    dirs="shared"
    BUCKET_shared="$SHARED_BUCKET"
  fi
  for dir in $dirs; do
    key="BUCKET_$${dir//-/_}"
    bucket="$${!key:-}"
    [ -n "$bucket" ] || continue
    point="$HOME/$dir"
    mkdir -p "$point"
    if mountpoint -q "$point"; then
      # A wedged rclone (upstream 403/500 storm during a FileX restart) leaves
      # a dead FUSE endpoint that still passes the mountpoint check, and
      # fusermount3 refuses the path until it is detached (measured on the
      # reference box 2026-12-10: the private mount died and every remount
      # attempt answered "Permission denied"). Heal it: bounded stat, lazy
      # detach, and the next cycle (15s) mounts fresh.
      if ! timeout 5 stat "$point" >/dev/null 2>&1; then
        fusermount3 -u -z "$point" 2>/dev/null || umount -l "$point" 2>/dev/null || true
      fi
      continue
    fi
    # A launch still settling looks unmounted for a second: check for the
    # live rclone child before spawning a mount onto itself.
    pgrep -f "rclone mount filex:$bucket $point" >/dev/null 2>&1 && continue
    "$HOME/.local/bin/rclone" mount "filex:$bucket" "$point" \
      --config "$HOME/.config/rclone/rclone.conf" \
      --s3-disable-checksum \
      --allow-non-empty \
      --timeout 30s \
      --vfs-cache-mode full \
      --vfs-cache-max-size "$${SHARED_CACHE_SIZE:-10G}" \
      --vfs-cache-max-age "$${SHARED_CACHE_AGE:-48h}" \
      --vfs-write-back 5s \
      --dir-cache-time 1m \
      --log-file "$HOME/.local/share/dokploy/$dir-mount.log" \
      --log-level NOTICE &
  done
  sleep 15
done
SUPERVISOR
        chmod +x "$HOME/.local/bin/filex-shared-supervisor"

        cat > "$HOME/.local/bin/shared-cache" <<'HELPER'
#!/bin/bash
# shared-cache [<dir>] [<size>|--status] — inspect or change the FileX mount
# hot cache cap (default 10G / 48h idle eviction; one knob for every mount).
# The cache holds only what has been touched: raising the cap costs disk,
# never time. The supervisor picks a new cap up on its next remount; passing a
# size forces that cycle now — for one mount when a dir names it, for all of
# them otherwise.
ENV_FILE="$HOME/.config/dokploy/shared-mount.env"
[ -f "$ENV_FILE" ] || { echo "no FileX storage mounts configured"; exit 1; }
# shellcheck disable=SC1090
. "$ENV_FILE"
[ -n "$MOUNT_DIRS" ] || MOUNT_DIRS="shared"  # pre-0018 env file: ~/shared only
ARG1="$${1:-}"
DIR=""
for d in $MOUNT_DIRS; do
  if [ "$ARG1" = "$d" ]; then DIR="$d"; ARG1="$${2:-}"; break; fi
done
case "$ARG1" in
  --status|"")
    grep -E '^(SHARED_CACHE_SIZE|SHARED_CACHE_AGE)=' "$ENV_FILE" || true
    for d in $MOUNT_DIRS; do
      [ -n "$DIR" ] && [ "$d" != "$DIR" ] && continue
      mountpoint -q "$HOME/$d" && echo "mounted: $HOME/$d" || echo "not mounted: $HOME/$d (remount inside ~20s)"
    done
    du -sh "$HOME/.cache/rclone" 2>/dev/null | sed 's/^/cache on disk: /'
    ;;
  *)
    sed -i "s/^SHARED_CACHE_SIZE=.*/SHARED_CACHE_SIZE=\"$ARG1\"/" "$ENV_FILE"
    for d in $MOUNT_DIRS; do
      [ -n "$DIR" ] && [ "$d" != "$DIR" ] && continue
      fusermount3 -u "$HOME/$d" 2>/dev/null || true
    done
    echo "hot cache cap set to $ARG1; the supervisor remounts within ~20s"
    ;;
esac
HELPER
        chmod +x "$HOME/.local/bin/shared-cache"

        cat > "$HOME/.local/bin/shared-versions" <<'HELPER'
#!/bin/bash
# shared-versions [<dir>] <path> [--restore <version-id>]
# FileX records every overwrite in its own version catalogue (independent of
# backend bucket versioning), for team folders and personal storage alike.
# List, or restore an older revision by id. The optional first argument picks
# the mount (any configured dir — private included); bare calls ride the first
# shared mount, which is the historical behavior. Rides the workspace's scoped
# read/list helper token — the /api/ai surface is token-only, so this is
# exactly the power needed.
ENV_FILE="$HOME/.config/dokploy/shared-mount.env"
[ -f "$ENV_FILE" ] || { echo "no FileX storage mounts configured"; exit 1; }
# shellcheck disable=SC1090
. "$ENV_FILE"
DIR="$${SHARED_MOUNT_DIR:-shared}"
for d in $MOUNT_DIRS; do
  if [ "$${1:-}" = "$d" ]; then DIR="$d"; shift; break; fi
done
key="BUCKET_$${DIR//-/_}"
BUCKET="$${!key:-$${SHARED_BUCKET:-Files}}"
TARGET="$BUCKET://$${1:?usage: shared-versions [<dir>] <path> [--restore <version-id>]}"
shift || true
if [ "$${1:-}" = "--restore" ]; then
  VID="$${2:?usage: shared-versions <path> --restore <version-id>}"
  curl -s -X POST -H "Authorization: Bearer $SHARED_AI_TOKEN" \
    -H 'Content-Type: application/json' \
    -d "{\"path\":\"$TARGET\",\"version_id\":$VID}" \
    "$DOKPLOY_FX_URL/api/ai/versions/restore"
  echo
else
  curl -s -H "Authorization: Bearer $SHARED_AI_TOKEN" \
    "$DOKPLOY_FX_URL/api/ai/versions?path=$TARGET" | python3 -m json.tool
fi
HELPER
        chmod +x "$HOME/.local/bin/shared-versions"

        # Always attempt the launch: flock is the single-supervisor guard (a
        # live supervisor holds the lock and the second instance exits), and
        # the mountpoint/pgrep checks keep a re-adopted supervisor from
        # double-mounting anything.
        setsid flock -n "$HOME/.config/dokploy/shared-mount.lock" \
          "$HOME/.local/bin/filex-shared-supervisor" >/dev/null 2>&1 &
      ) > /tmp/filex-shared.log 2>&1 &
    fi

    # -- wizard: Gitea identity lane --------------------------------------------
    # The person who owns this workspace gets a Gitea account, springing at
    # first boot: username = the coder login, email = their real Coder email —
    # the same identity they already sign the rest of the stack in with. An
    # admin-API create verifies and primaries the email instantly (measured),
    # so it works as a login identifier from the first second and the wizard
    # never needs a synthetic domain. Create-time password is the stack admin
    # password (one credential across the human surfaces until 0016's declared
    # passwords or Casdoor federation replace it), but the
    # every-boot re-sync is admin-login-only: personal accounts keep whatever
    # password their owner sets. The change-password
    # flag is OFF because a pending must-change turns every basic-auth API
    # call into a 403 (measured). The real email is itself the ownership
    # marker: an existing account under a different email is a manual one —
    # this lane skips it, never resets it — and one carrying the legacy
    # convention email is a pre-fix wizard account, migrated in place. One
    # SSH key per (user, workspace) rides the home volume: pushes over the
    # built-in SSH server (overlay port 2222) name a
    # person and a machine, and an ssh_config Host alias makes
    # `git clone gitea:owner/repo.git` work out of the box. When the coder
    # user is deleted the coder phase disables the account (wizard-sprung is
    # proven by the state ledger, not by any roster signal — measured: none
    # exists); re-adding the
    # user re-enables it here at the next boot. Nothing here can take a
    # workspace down: the whole lane runs in the background and every failure
    # logs and exits.
    DOKPLOY_WIZARD_GITEA_URL="__DOKPLOY_WIZARD_GITEA_INTERNAL_URL__"
    DOKPLOY_WIZARD_GITEA_PUBLIC_HOST="__DOKPLOY_WIZARD_GITEA_PUBLIC_HOST__"
    # *_SENTINEL__ markers stay out of the replacement map (same trick as the
    # issuer and FileX guards).
    DOKPLOY_WIZARD_GITEA_URL_SENTINEL="__DOKPLOY_WIZARD_GITEA_INTERNAL_URL_SENTINEL__"
    DOKPLOY_WIZARD_GITEA_PROVISIONER_TOKEN="__DOKPLOY_WIZARD_GITEA_PROVISIONER_TOKEN__"
    DOKPLOY_WIZARD_GITEA_PROVISIONER_SENTINEL="__DOKPLOY_WIZARD_GITEA_PROVISIONER_TOKEN_SENTINEL__"
    DOKPLOY_WIZARD_GITEA_ACCOUNT_PASSWORD="__DOKPLOY_WIZARD_GITEA_ACCOUNT_PASSWORD__"
    if [ -n "$DOKPLOY_WIZARD_GITEA_URL" ] && \
       [ "$DOKPLOY_WIZARD_GITEA_URL" != "$DOKPLOY_WIZARD_GITEA_URL_SENTINEL" ] && \
       [ -n "$DOKPLOY_WIZARD_GITEA_PROVISIONER_TOKEN" ] && \
       [ "$DOKPLOY_WIZARD_GITEA_PROVISIONER_TOKEN" != \
         "$DOKPLOY_WIZARD_GITEA_PROVISIONER_SENTINEL" ]; then
      export DOKPLOY_GT_URL="$DOKPLOY_WIZARD_GITEA_URL"
      export DOKPLOY_GT_PUBLIC_HOST="$DOKPLOY_WIZARD_GITEA_PUBLIC_HOST"
      export DOKPLOY_GT_TOKEN="$DOKPLOY_WIZARD_GITEA_PROVISIONER_TOKEN"
      export DOKPLOY_GT_LOGIN="${data.coder_workspace_owner.me.name}"
      export DOKPLOY_GT_WORKSPACE="${data.coder_workspace.me.name}"
      export DOKPLOY_GT_REAL_EMAIL="${data.coder_workspace_owner.me.email}"
      # The deployer's own login is the only account whose password rides the
      # stack admin secret on every boot; everyone else keeps the personal
      # password they were seeded with (their Coder login is theirs to change).
      export DOKPLOY_GT_ADMIN_LOGIN="__DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN__"
      # The person signs in with the stack admin password — one operator
      # credential across the human-facing surfaces, not a second secret to
      # lose (ADR 0016 replaces it per person when declared; the TILES no
      # longer carry it at all, ADR 0019). Wizard-owned accounts get
      # the password re-synced every boot only for the deployer's own login;
      # everyone else's personal password survives, and a manual account that
      # owns the name keeps its own (email-mismatch guard below).
      export DOKPLOY_GT_PASSWORD="$DOKPLOY_WIZARD_GITEA_ACCOUNT_PASSWORD"
      (
        # Background on purpose, same rule as ~/shared: identity calls and
        # apt locks must never hold the IDE hostage. set -e inside so the
        # first real failure ends this subshell quietly; the boot doesn't care.
        set -e
        mkdir -p "$HOME/.ssh"
        if ! command -v ssh-keygen >/dev/null 2>&1; then
          # The foreground apt may still hold the dpkg lock behind us; retry
          # past it for a minute before giving the lane up in the log.
          for _attempt in 1 2 3 4 5 6; do
            sleep 10
            command -v ssh-keygen >/dev/null 2>&1 && break
            $_SUDO apt-get -qq -y install openssh-client >/dev/null 2>&1 || true
          done
        fi
        command -v ssh-keygen >/dev/null 2>&1 \
          || { echo "gitea: no ssh-keygen; skipping identity lane"; exit 0; }
        [ -f "$HOME/.ssh/id_ed25519_gitea" ] || ssh-keygen -q -t ed25519 -N '' \
          -C "${data.coder_workspace_owner.me.name}-${data.coder_workspace.me.name}@gitea" \
          -f "$HOME/.ssh/id_ed25519_gitea"
        python3 - <<'GITEAPROV'
import base64, hashlib, json, os, subprocess, tempfile, urllib.error, urllib.parse, urllib.request

base = os.environ["DOKPLOY_GT_URL"].rstrip("/")
token = os.environ["DOKPLOY_GT_TOKEN"]
login = os.environ["DOKPLOY_GT_LOGIN"]
workspace = os.environ["DOKPLOY_GT_WORKSPACE"]
password = os.environ["DOKPLOY_GT_PASSWORD"]
email = os.environ.get("DOKPLOY_GT_REAL_EMAIL", "").strip().lower()
legacy_email = login + "@coder.wizard.local"  # pre-fix spring value; never minted again
title = login + "-" + workspace


def note(message):
    print("gitea: " + message)


def call(method, path, auth=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if auth:
        req.add_header("Authorization", auth)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "null")
        except Exception:
            return exc.code, None
    except Exception:
        return 0, None


provisioner_auth = "Token " + token
owner_basic = "Basic " + base64.b64encode((login + ":" + password).encode()).decode()
user_path = urllib.parse.quote(login, safe="")

# 1) The owner's account, lazily created through the provisioner — under
#    their REAL email, which an admin-API create verifies and primaries on
#    the spot (measured), so it doubles as a login identifier from the first
#    second. A manual account owning the name under a different email is left
#    exactly as it is; one carrying the pre-fix convention email is a legacy
#    spring and gets its email migrated. The admin route serves
#    GET only on the collection (GET /admin/users/<name> is a 405 and a missing
#    name 404s from the redirect middleware — measured on the box), so the
#    list is the only honest existence probe.
def admin_user_row():
    page = 1
    while page <= 20:
        status, rows = call("GET", "/api/v1/admin/users?page=%d" % page, provisioner_auth)
        if status != 200 or not isinstance(rows, list):
            return None, status
        for row in rows:
            if isinstance(row, dict) and row.get("username") == login:
                return row, status
        if len(rows) < 30:  # Gitea's default page size
            return None, status
        page += 1
    return None, 200


if not email:
    note("skipped: no real email for '" + login + "'; no gitea identity to spring")
    raise SystemExit
user, status = admin_user_row()
if user is None and status != 200:
    note("skipped: provisioner token rejected by /api/v1/admin/users (HTTP %s)" % status)
    raise SystemExit
if user is None:
    status, user = call(
        "POST", "/api/v1/admin/users", provisioner_auth,
        {"username": login, "email": email, "password": password,
         "must_change_password": False, "send_notify_email": False},
    )
    if status not in (200, 201):
        note("skipped: could not create the Gitea account (HTTP %s)" % status)
        raise SystemExit
    note("created the Gitea account for '" + login + "' as '" + email + "'")
else:
    primary = str(user.get("email") or "").lower()
    if primary not in (email, legacy_email):
        note("skipped: a manual Gitea account owns '" + login + "'")
        raise SystemExit
    if primary == legacy_email and email != legacy_email:
        # Pre-fix spring: move the primary onto the real email. Measured:
        # PATCH with an unused email verifies it, primaries it, and drops the
        # old primary. A 409 means the real email already sits on some account
        # (for pre-fix springs, on this one as a verified secondary — gitea
        # refuses to promote its own secondaries through this door, and the
        # per-email owner routes 404 in this build); the secondary still logs
        # in, so note and carry on.
        status, _body = call(
            "PATCH", "/api/v1/admin/users/" + user_path, provisioner_auth, {"email": email}
        )
        if status == 200:
            note("migrated the account email to '" + email + "'")
        elif status == 409:
            note("kept legacy primary: '" + email + "' is already registered on the account")
        else:
            note("warning: email migration for '" + login + "' refused (HTTP %s)" % status)
    if not user.get("active"):
        status, _body = call(
            "PATCH", "/api/v1/admin/users/" + user_path, provisioner_auth, {"active": True}
        )
        if status == 200:
            note("re-enabled the Gitea account for '" + login + "' (Coder user returned)")
    # Wizard-owned account (the real email proves it). The password rule is
    # admin-only: the deployer's own login rides the stack admin password on
    # every boot (one operator credential, and an interim box rebuild can
    # never strand it on a stale secret); everyone else keeps the personal
    # password their account was created with — stomping a human's own login
    # with the stack secret on every boot is how "username and passwords
    # incorrect" happens to the person who just changed it.
    admin_login = os.environ.get("DOKPLOY_GT_ADMIN_LOGIN", "").strip().lower()
    if login == admin_login:
        status, _body = call(
            "PATCH", "/api/v1/admin/users/" + user_path, provisioner_auth,
            {"login": login, "password": password, "must_change_password": False},
        )
        if status == 200:
            note("synced the Gitea password for '" + login + "' to the stack admin password")
        else:
            note("warning: password sync for '" + login + "' refused (HTTP %s)" % status)
    else:
        note("kept the personal Gitea password for '" + login + "'")

# 2) One SSH key per (user, workspace): content adopts, title replaces. The
#    keypair lives on the home volume, so it survives restarts; a fresh home
#    rotates it and the old title-matched key retires through the owner's own
#    credentials (a password the human changed then simply leaves the stale
#    key behind — harmless, the new one works).
with open(os.path.expanduser("~/.ssh/id_ed25519_gitea.pub"), encoding="utf-8") as handle:
    public = handle.read().strip()
material = " ".join(public.split()[:2])
status, keys = call("GET", "/api/v1/users/" + user_path + "/keys", provisioner_auth)
rows = keys if isinstance(keys, list) else []
adopted = any(
    isinstance(row, dict) and " ".join(str(row.get("key") or "").split()[:2]) == material
    for row in rows
)
if not adopted:
    for row in rows:
        if isinstance(row, dict) and row.get("title") == title:
            status, _body = call(
                "DELETE", "/api/v1/user/keys/%s" % row.get("id"), owner_basic
            )
            if status not in (200, 204):
                note("warning: stale key '" + title + "' stayed behind (HTTP %s)" % status)
    status, _body = call(
        "POST", "/api/v1/admin/users/" + user_path + "/keys", provisioner_auth,
        {"title": title, "key": public},
    )
    if status in (200, 201):
        note("registered SSH key '" + title + "'")
    else:
        note("warning: SSH key registration failed (HTTP %s)" % status)

# 3) ssh convenience over the overlay door: a Host alias + a pinned host key,
#    so `git clone gitea:owner/repo.git` needs no first-connect prompt.
parsed = urllib.parse.urlparse(base)
host = parsed.hostname or ""
port = 2222
config_path = os.path.expanduser("~/.ssh/config")
begin, end = "# BEGIN dokploy-wizard gitea", "# END dokploy-wizard gitea"
try:
    with open(config_path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
except FileNotFoundError:
    lines = []
try:
    start = lines.index(begin)
    stop = lines.index(end)
    lines = lines[:start] + lines[stop + 1:]
except ValueError:
    pass
if host:
    lines.extend([
        begin,
        "Host gitea",
        "  HostName " + host,
        "  Port %d" % port,
        "  User git",
        "  IdentityFile ~/.ssh/id_ed25519_gitea",
        "  IdentitiesOnly yes",
        end,
    ])
with open(config_path, "w", encoding="utf-8") as handle:
    handle.write("\n".join(lines) + "\n")
os.chmod(config_path, 0o600)

known_path = os.path.expanduser("~/.ssh/known_hosts")
try:
    with open(known_path, encoding="utf-8") as handle:
        known = handle.read()
except FileNotFoundError:
    known = ""
if host and ("[" + host + "]:" + str(port)) not in known:
    scan = subprocess.run(
        ["ssh-keyscan", "-p", str(port), host], capture_output=True, text=True, timeout=15
    )
    if scan.stdout:
        with open(known_path, "a", encoding="utf-8") as handle:
            handle.write(scan.stdout)
        os.chmod(known_path, 0o644)

# 4) Commit identity defaults, and only where the person has none yet.
def git_get(key):
    done = subprocess.run(
        ["git", "config", "--global", "--get", key], capture_output=True, text=True
    )
    return done.stdout.strip() if done.returncode == 0 else ""


if host and not git_get("user.name"):
    subprocess.run(["git", "config", "--global", "user.name", login], check=False)
if host and not git_get("user.email"):
    subprocess.run(["git", "config", "--global", "user.email", email], check=False)

# 5) The private demo repo: every wizard-sprung person gets a place to push
#    from their very first boot. Created through the OWNER door, not the
#    provisioner token — POST /api/v1/user/repos files the repo under the
#    authenticated person (the admin token's owner field is honoured by
#    /api/v1/admin/... routes only — measured), and it rides the privacy
#    default explicitly: private. A repo that already stands is adopted
#    untouched, even a public one: the owner's choice beats the seed's
#    default. The seed push lands only in an empty repo and rides the
#    workspace's own SSH key through the 'gitea' alias set up above.
demo = "wizard-demo"
status, repo = call("GET", "/api/v1/repos/" + user_path + "/" + demo, owner_basic)
if status == 401:
    note("skipped demo seed: basic auth refused (password changed outside the lane?)")
elif status == 404:
    status, created = call(
        "POST", "/api/v1/user/repos", owner_basic,
        {"name": demo, "private": True, "auto_init": False, "default_branch": "main"},
    )
    if status in (200, 201) and isinstance(created, dict):
        note("created the private '" + demo + "' repo for '" + login + "'")
        repo = created
    else:
        note("warning: could not create the '" + demo + "' repo (HTTP %s)" % status)
        repo = None
elif status == 200:
    note("adopted the existing '" + demo + "' repo")
if host and isinstance(repo, dict) and repo.get("empty"):
    work = tempfile.mkdtemp(prefix="wizard-demo-")

    def demo_run(args):
        return subprocess.run(args, cwd=work, capture_output=True, text=True, timeout=30)

    readme = (
        "# " + demo + "\n\n"
        "Private demo repository for **" + login + "**, seeded by the Dokploy\n"
        "Wizard workspace boot lane. Push to it, break it, delete it — it is\n"
        "yours.\n\n"
        "    git clone gitea:" + login + "/" + demo + ".git\n"
    )
    with open(os.path.join(work, "README.md"), "w", encoding="utf-8") as handle:
        handle.write(readme)
    seeded = (
        demo_run(["git", "init", "-b", "main"]).returncode == 0
        and demo_run(["git", "add", "README.md"]).returncode == 0
        and demo_run(
            [
                "git",
                "-c", "user.name=" + login,
                "-c", "user.email=" + email,
                "commit",
                "-m",
                "wizard: private demo seed",
            ]
        ).returncode == 0
        and demo_run(["git", "remote", "add", "origin",
                      "git@gitea:" + login + "/" + demo + ".git"]).returncode == 0
    )
    pushed = seeded and demo_run(["git", "push", "origin", "main"]).returncode == 0
    if pushed:
        note("seeded '" + demo + "' with an initial commit over SSH")
    elif seeded:
        note("warning: '" + demo + "' seed push failed; the empty repo is ready to use")

# 6) CLI auto-auth (ADR 0019): a per-(user, workspace) API token behind the
#    tea config and the git credential store, so tea and HTTPS pushes are
#    born signed in. It mints through the OWNER door (a token belongs to the
#    person). Name-match replace: a token's raw value shows exactly once at
#    creation, so a stale row the lane cannot prove is replaced, not trusted.
#    First-measure posture: a refusal is one note; the SSH lane above stands
#    on its own either way.
if host:
    token_name = "wizard-" + title
    # Box-measured (Gitea 28.4, workspace /tmp/gitea-identity.log): the
    # unscoped /users/tokens family is app-token territory and answers 405
    # to this POST; the legacy-token door is the username-scoped route,
    # which 201s with the raw secret in `sha1` — the exact shape the gitea
    # phase uses for its own provisioner key. Admin basic (deployer login,
    # password pinned every pass) mints for anyone, so a person's
    # personal-password drift can never starve the CLI lane. A 409 is a
    # stale row from a lost config (rebuilt home volume): the raw value
    # showed exactly once at creation, so replace by name, don't trust.
    auth_host = os.environ.get("DOKPLOY_GT_PUBLIC_HOST", "").strip() or host
    admin_login = os.environ.get("DOKPLOY_GT_ADMIN_LOGIN", "").strip() or login
    admin_basic = "Basic " + base64.b64encode((admin_login + ":" + password).encode()).decode()
    # Gitea's scope vocabulary has exactly one full-access word: "all"
    # (box-measured 201 at the username-scoped door; the GitHub-flavored
    # "all:all" is NOT a scope and answers 400 — measured the hard way). A
    # narrower list (write:repository + read:user) 403'd the first repo
    # read-back: tea must read what it writes, and this token is the user's
    # own CLI credential on the user's own workspace.
    mint_body = {"name": token_name, "scopes": ["all"]}
    token_path = "/api/v1/users/" + user_path + "/tokens"
    status, minted = call("POST", token_path, admin_basic, mint_body)
    if status in (400, 409):
        # Box-measured at Gitea 28.4: the username-scoped door answers 400
        # ("access token name has been used already") for a stale row, not
        # the 409 the gitea phase documents. The raw value showed exactly
        # once at creation, so replace by name and re-mint.
        call("DELETE", token_path + "/" + urllib.parse.quote(token_name, safe=""), admin_basic)
        status, minted = call("POST", token_path, admin_basic, mint_body)
    secret = ""
    if isinstance(minted, dict):
        secret = str(minted.get("sha1") or "")
    if status in (200, 201) and secret:
        tea_dir = os.path.expanduser("~/.config/tea")
        os.makedirs(tea_dir, exist_ok=True)
        tea_path = os.path.join(tea_dir, "config.yml")
        # tea 0.16 rewrote its config schema: `logins` is a LIST of
        # {name, url, token, default, user} records (modules/config
        # .LocalConfig at v0.16.0) — the legacy `giteas:` map parses to zero
        # logins and every command answers "no available login" (box-eaten
        # 2026-12-11). The old map form only still works from the pre-XDG
        # ~/.tea/tea.yml fallback, which this lane does not write.
        with open(tea_path, "w", encoding="utf-8") as handle:
            handle.write("logins:\n")
            handle.write("- name: " + login + "\n")
            handle.write("  url: https://" + auth_host + "\n")
            handle.write("  token: " + secret + "\n")
            handle.write("  default: true\n")
            handle.write("  user: " + login + "\n")
        os.chmod(tea_path, 0o600)
        cred_path = os.path.expanduser("~/.git-credentials")
        try:
            with open(cred_path, encoding="utf-8") as handle:
                kept = [line for line in handle.read().splitlines() if ("@" + auth_host) not in line]
        except FileNotFoundError:
            kept = []
        kept.append("https://" + login + ":" + secret + "@" + auth_host)
        with open(cred_path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(kept) + "\n")
        os.chmod(cred_path, 0o600)
        subprocess.run(["git", "config", "--global", "credential.helper", "store"], check=False)
        note("signed tea and git into gitea as '" + login + "'")
    elif status == 401:
        note("skipped cli auto-auth: basic auth refused (password changed outside the lane?)")
    else:
        reason = ""
        if isinstance(minted, dict):
            reason = str(minted.get("message") or minted.get("error") or "")[:120]
        note(
            "warning: gitea token mint refused (HTTP %s%s); cli auto-auth skipped"
            % (status, " " + reason if reason else "")
        )
note("ready: git over the 'gitea' host alias clones as '" + title + "'")
GITEAPROV
      ) > /tmp/gitea-identity.log 2>&1 &
    fi

    if ! command -v hermes >/dev/null 2>&1; then
      HERMES_HOME="$HERMES_HOME" HERMES_INSTALL_DIR="$HERMES_INSTALL_DIR" curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash -s -- --skip-setup --channel "__DOKPLOY_WIZARD_HERMES_INSTALL_CHANNEL__"
    fi

    export PATH="/home/coder/.local/bin:$PATH"
    if ! command -v hermes >/dev/null 2>&1; then
      echo "Hermes installer did not produce a usable binary" >&2
      exit 1
    fi

    # Nothing read an rc file that added the npm prefix bin, so `hermes` resolved in
    # this setup script only: VS Code terminals and any process that does not inherit
    # the agent environment got "command not found". The rc lines above cover login
    # and interactive shells; the symlink covers the rest, including bash's
    # non-interactive path which returns before the appended exports.
    HERMES_BIN="$(command -v hermes)"
    $_SUDO ln -sf "$HERMES_BIN" /usr/local/bin/hermes || true
    bash -lc 'command -v hermes' >/dev/null

    mkdir -p "$HERMES_HOME" /home/coder/.cache /home/coder/.local/bin

    export HERMES_INFERENCE_PROVIDER="$${HERMES_INFERENCE_PROVIDER:-$HERMES_TEMPLATE_PROVIDER}"
    export HERMES_MODEL="$${HERMES_MODEL:-$HERMES_TEMPLATE_MODEL}"
    export OPENAI_API_BASE="$${OPENAI_API_BASE:-$HERMES_TEMPLATE_BASE_URL}"
    export OPENAI_API_KEY="$${OPENAI_API_KEY:-$HERMES_TEMPLATE_API_KEY}"
    export AI_DEFAULT_BASE_URL="$${AI_DEFAULT_BASE_URL:-$OPENAI_API_BASE}"
    export AI_DEFAULT_API_KEY="$${AI_DEFAULT_API_KEY:-$OPENAI_API_KEY}"
    export OPENCODE_GO_BASE_URL="$${OPENCODE_GO_BASE_URL:-$AI_DEFAULT_BASE_URL}"
    export OPENCODE_GO_API_KEY="$${OPENCODE_GO_API_KEY:-$AI_DEFAULT_API_KEY}"
    export API_SERVER_ENABLED=true
    export API_SERVER_HOST=127.0.0.1
    export API_SERVER_PORT=8642
    export API_SERVER_KEY="$${API_SERVER_KEY:-hermes-local-api-key}"

    upsert_env() {
      key="$1"
      value="$2"
      file="$HERMES_HOME/.env"
      tmp_file=$(mktemp)
      if [ -f "$file" ]; then
        grep -v "^$${key}=" "$file" > "$tmp_file" || true
      fi
      printf '%s=%s\n' "$key" "$value" >> "$tmp_file"
      mv "$tmp_file" "$file"
      chmod 600 "$file"
    }

    upsert_bashrc() {
      key="$1"
      value="$2"
      file="/home/coder/.bashrc"
      marker="# dokploy-wizard-hermes-env"
      line="export $key=\"$value\""
      if [ -f "$file" ]; then
        grep -v "^export $key=" "$file" > "$file.tmp" || true
        grep -v "$marker" "$file.tmp" > "$file" || true
        rm -f "$file.tmp"
      fi
      printf '%s\n%s\n' "$marker" "$line" >> "$file"
      chown coder:coder "$file"
    }

    drop_env() {
      key="$1"
      file="$HERMES_HOME/.env"
      [ -f "$file" ] || return 0
      tmp_file=$(mktemp)
      grep -v "^$${key}=" "$file" > "$tmp_file" || true
      mv "$tmp_file" "$file"
      chmod 600 "$file"
    }

    drop_bashrc() {
      key="$1"
      file="/home/coder/.bashrc"
      [ -f "$file" ] || return 0
      tmp_file=$(mktemp)
      grep -v "^export $${key}=" "$file" > "$tmp_file" || true
      mv "$tmp_file" "$file"
      chown coder:coder "$file"
    }

    upsert_env OPENAI_API_KEY "$OPENAI_API_KEY"
    upsert_env OPENAI_API_BASE "$OPENAI_API_BASE"
    upsert_env AI_DEFAULT_API_KEY "$AI_DEFAULT_API_KEY"
    upsert_env HERMES_INFERENCE_PROVIDER "$HERMES_INFERENCE_PROVIDER"
    upsert_env HERMES_MODEL "$HERMES_MODEL"
    upsert_env AI_DEFAULT_BASE_URL "$AI_DEFAULT_BASE_URL"
    # Measured on the live workspace: the mere presence of OPENCODE_GO_* in
    # the gateway env makes hermes and opencode auto-register the RAW OpenCode
    # Go provider, whose catalog competes with the gateway in the model
    # picker. The gateway is the single door; keep the pair only when the
    # operator explicitly aims the workspace at the opencode-go provider.
    if [ "$HERMES_INFERENCE_PROVIDER" = "opencode-go" ]; then
      upsert_env OPENCODE_GO_BASE_URL "$OPENCODE_GO_BASE_URL"
      upsert_env OPENCODE_GO_API_KEY "$OPENCODE_GO_API_KEY"
    else
      drop_env OPENCODE_GO_BASE_URL
      drop_env OPENCODE_GO_API_KEY
    fi
    upsert_env API_SERVER_ENABLED "$API_SERVER_ENABLED"
    upsert_env API_SERVER_HOST "$API_SERVER_HOST"
    upsert_env API_SERVER_PORT "$API_SERVER_PORT"
    upsert_env API_SERVER_KEY "$API_SERVER_KEY"

    upsert_bashrc OPENAI_API_KEY "$OPENAI_API_KEY"
    upsert_bashrc OPENAI_API_BASE "$OPENAI_API_BASE"
    upsert_bashrc AI_DEFAULT_API_KEY "$AI_DEFAULT_API_KEY"
    upsert_bashrc AI_DEFAULT_BASE_URL "$AI_DEFAULT_BASE_URL"
    upsert_bashrc HERMES_INFERENCE_PROVIDER "$HERMES_INFERENCE_PROVIDER"
    upsert_bashrc HERMES_MODEL "$HERMES_MODEL"
    if [ "$HERMES_INFERENCE_PROVIDER" = "opencode-go" ]; then
      upsert_bashrc OPENCODE_GO_BASE_URL "$OPENCODE_GO_BASE_URL"
      upsert_bashrc OPENCODE_GO_API_KEY "$OPENCODE_GO_API_KEY"
    else
      drop_bashrc OPENCODE_GO_BASE_URL
      drop_bashrc OPENCODE_GO_API_KEY
    fi

    if [ "$HERMES_TEMPLATE_API_KEY" = "$HERMES_TEMPLATE_API_KEY_PLACEHOLDER" ] && [ -z "$${OPENAI_API_KEY:-}" ]; then
      echo "OPENAI_API_KEY is required for the Hermes workspace template" >&2
      exit 1
    fi
    if [ -z "$OPENAI_API_KEY" ]; then
      echo "OPENAI_API_KEY is required for the Hermes workspace template" >&2
      exit 1
    fi
    if [ -z "$OPENAI_API_BASE" ]; then
      echo "OPENAI_API_BASE is required for the Hermes workspace template" >&2
      exit 1
    fi

    hermes config set model.provider "$HERMES_INFERENCE_PROVIDER"
    hermes config set model.default "$HERMES_MODEL"
    hermes config set model.base_url "$OPENAI_API_BASE"
    hermes config set terminal.backend local
    hermes config set terminal.cwd /home/coder

    mkdir -p /home/coder/.config/dokploy /home/coder/.local/share/dokploy
    cat > /home/coder/.config/dokploy/model-refresh.env <<ENVEOF
DOKPLOY_LITELLM_BASE_URL="$AI_DEFAULT_BASE_URL"
DOKPLOY_LITELLM_API_KEY="$AI_DEFAULT_API_KEY"
DOKPLOY_LITELLM_DEFAULT_ALIAS="$HERMES_MODEL"
HERMES_MODEL="$HERMES_MODEL"
HERMES_INFERENCE_PROVIDER="$HERMES_INFERENCE_PROVIDER"
DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON=\"$DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON\"
ENVEOF
    chmod 600 /home/coder/.config/dokploy/model-refresh.env
    cat > /home/coder/.local/share/dokploy/model-refresh.py <<'PY'
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

ENV_FILE = "/home/coder/.config/dokploy/model-refresh.env"
LEGACY_ENV_NAMES = {
    "DOKPLOY_LITELLM_BASE_URL": "AI_DEFAULT_BASE_URL",
    "DOKPLOY_LITELLM_API_KEY": "AI_DEFAULT_API_KEY",
    "DOKPLOY_LITELLM_DEFAULT_ALIAS": "HERMES_MODEL",
}


def setting(name: str, default: str = "") -> str:
    for candidate in (name, LEGACY_ENV_NAMES.get(name, "")):
        if candidate:
            value = os.environ.get(candidate, "").strip()
            if value:
                return value
    value = _env_file_value(name) or _env_file_value(LEGACY_ENV_NAMES.get(name, ""))
    if value:
        return value
    return default


def _restore_inner_quotes(value: str) -> str:
    if value.startswith("[") and not value.startswith('["') and value != "[]":
        # Shell/Terraform expansion strips inner double quotes from
        # substituted JSON (both in heredocs and when sourcing the env
        # file); restore them so list payloads stay parseable.
        return '["' + value[1:-1].replace(",", '","') + '"]'
    return value


def _env_file_value(name: str) -> str:
    if not name:
        return ""
    try:
        with open(ENV_FILE, encoding="utf-8") as handle:
            for line in handle:
                key, separator, raw_value = line.partition("=")
                if separator and key.strip() == name:
                    return _restore_inner_quotes(raw_value.strip().strip('"'))
    except OSError:
        pass
    return ""


base_url = setting("DOKPLOY_LITELLM_BASE_URL").rstrip("/")
api_key = setting("DOKPLOY_LITELLM_API_KEY")
home = Path(os.environ.get("HERMES_HOME", "/home/coder/.hermes"))
config_path = home / "config.yaml"
provider = setting("HERMES_INFERENCE_PROVIDER", "dokploy-litellm") or "dokploy-litellm"
default_model = setting("HERMES_MODEL")
def _parse_fallback_models(raw, _depth=0):
    if not raw or _depth > 3:
        return []
    try:
        value = json.loads(_restore_inner_quotes(raw))
    except ValueError:
        return []
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str) and item.strip()]
    if isinstance(value, str):
        # Terraform/shell quote-stripping can leave a JSON *string* wrapping the
        # list text; unwrap and reparse instead of iterating it character-wise.
        return _parse_fallback_models(value, _depth + 1)
    return []

fallback_models = _parse_fallback_models(
    setting("DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON", "")
)

if "--daemon" in sys.argv[1:]:
    # The boot-time refresh already ran before the daemon starts, so the first
    # steady-state wait is the full interval. A failed refresh (gateway down)
    # retries after 5 minutes and returns to the slow cadence once healed.
    time.sleep(43200)
    while True:
        refresh_rc = subprocess.run([sys.executable, __file__], check=False).returncode
        time.sleep(300 if refresh_rc else 43200)


def fetch_model_ids() -> tuple[list[str], dict[str, dict[str, float]]]:
    """Return the servable model list plus per-alias costs echoed by the gateway.

    LiteLLM stores input_cost_per_token/output_cost_per_token in each alias's
    model_info, so the sync/* flat aliases come back priced and the pickers do
    not have to reverse-map slugs onto registry keys.
    """
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(f"{base_url}/v1/models", headers=headers)
    model_ids: list[str] = []
    costs: dict[str, dict[str, float]] = {}
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                payload = json.load(response)
        except (OSError, ValueError, urllib.error.URLError):
            payload = {"data": []}

        model_ids = []
        costs = {}
        for item in payload.get("data", []):
            if not isinstance(item, dict):
                continue
            model_id = item.get("id")
            if not isinstance(model_id, str):
                continue
            normalized = model_id.strip()
            if normalized and "/" in normalized and not normalized.endswith("/*") and not normalized.startswith("openai/"):
                model_ids.append(normalized)
            info = item.get("model_info")
            if isinstance(info, dict):
                try:
                    cost_in = float(info["input_cost_per_token"]) * 1000000.0
                    cost_out = float(info["output_cost_per_token"]) * 1000000.0
                except (KeyError, TypeError, ValueError):
                    continue
                costs[normalized] = {"input": cost_in, "output": cost_out}
        if model_ids or attempt == 3:
            return model_ids, costs
        time.sleep(10)
    return model_ids, costs


fetched_model_ids, fetched_model_costs = fetch_model_ids()
if not fetched_model_ids and Path("/home/coder/.config/opencode/opencode.json").exists():
    # Gateway unreachable during a background refresh; keep the last good list
    # and exit non-zero so the daemon schedules a fast retry.
    raise SystemExit(3)

model_ids = fetched_model_ids
for model_id in fallback_models:
    if isinstance(model_id, str) and model_id.strip():
        model_ids.append(model_id.strip())
if default_model not in model_ids:
    model_ids.insert(0, default_model)
model_ids = list(dict.fromkeys(model_ids))

config = {}
if config_path.exists():
    try:
        if yaml is not None:
            config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        else:
            config = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        config = {}
if not isinstance(config, dict):
    config = {}

config["model"] = {
    "provider": provider,
    "default": default_model,
    "base_url": base_url,
}
providers = config.setdefault("providers", {})
if not isinstance(providers, dict):
    providers = {}
    config["providers"] = providers
providers[provider] = {
    "name": "Dokploy LiteLLM",
    "base_url": base_url,
    "api_key": api_key,
    "model": default_model,
    "default_model": default_model,
    "transport": "chat_completions",
    "models": {model_id: {} for model_id in model_ids},
    "discover_models": False,
}

home.mkdir(parents=True, exist_ok=True)
if yaml is not None:
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
else:
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
# Official Copilot BYOK is intentionally chat/agent-only; inline completions stay on Copilot-managed models.
def _copilot_byok_openai_base_url(raw_base_url: str) -> str:
    normalized = raw_base_url.rstrip("/")
    if normalized.endswith("/v1") or normalized.endswith("/v1/chat/completions"):
        return normalized
    return f"{normalized}/v1"


def _copilot_byok_custom_models(raw_base_url: str, raw_api_key: str, ids: list[str]) -> dict[str, dict[str, object]]:
    url = _copilot_byok_openai_base_url(raw_base_url)
    return {
        model_id: {
            "name": f"Dokploy LiteLLM: {model_id}",
            "model": model_id,
            "url": url,
            "apiKey": raw_api_key,
            "keyStorage": "dokploy-litellm",
            "requiresAPIKey": bool(raw_api_key),
            "toolCalling": True,
            "vision": False,
            "thinking": False,
            "maxInputTokens": 131072,
            "maxOutputTokens": 8192,
        }
        for model_id in ids
    }


def write_vscode_copilot_byok_settings(raw_base_url: str, raw_api_key: str, ids: list[str]) -> None:
    settings_paths = [
        Path("/home/coder/.local/share/code-server/User/settings.json"),
        Path("/home/coder/.config/code-server/User/settings.json"),
    ]
    custom_models = _copilot_byok_custom_models(raw_base_url, raw_api_key, ids)
    for settings_path in settings_paths:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
        except (OSError, ValueError):
            settings = {}
        if not isinstance(settings, dict):
            settings = {}
        settings["github.copilot.chat.customOAIModels"] = custom_models
        settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")


write_vscode_copilot_byok_settings(base_url, api_key, model_ids)

# Cost hints for the pickers: models.dev prices every model in dollars per
# million input/output tokens, and gateway aliases map back onto that
# registry through their sync/ (or provider) prefix. The registry is cached
# daily so the daemon's twice-daily pass does not refetch the full catalog.
MODELS_DEV_URL = "https://models.dev/api.json"
MODELS_DEV_CACHE = Path("/home/coder/.cache/dokploy-models-dev.json")
# Registry fallback for passthrough aliases only: the flat sync/<provider>-<model>
# names the gateway mints cannot be reverse-mapped onto registry org/model keys,
# but every sync alias carries the gateway-echoed cost from model_info instead.
ALIAS_PROVIDERS = {
    "opencode-go/": "opencode-go",
    "opencode/": "opencode",
    "nvidia/": "nvidia",
}


def _registry_costs():
    cache = None
    try:
        if time.time() - MODELS_DEV_CACHE.stat().st_mtime < 86400:
            cache = json.loads(MODELS_DEV_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = None
    if cache is None:
        try:
            # models.dev (Cloudflare) rejects the default Python-urllib agent.
            request = urllib.request.Request(
                MODELS_DEV_URL,
                headers={"Accept": "application/json", "User-Agent": "dokploy-wizard/model-refresh"},
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                cache = json.load(response)
            MODELS_DEV_CACHE.parent.mkdir(parents=True, exist_ok=True)
            MODELS_DEV_CACHE.write_text(json.dumps(cache), encoding="utf-8")
        except Exception:
            try:
                cache = json.loads(MODELS_DEV_CACHE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cache = {}
    costs = {}
    if not isinstance(cache, dict):
        return costs
    for provider_key, block in cache.items():
        block_models = block.get("models") if isinstance(block, dict) else None
        if not isinstance(block_models, dict):
            continue
        for model_id, meta in block_models.items():
            cost = meta.get("cost") if isinstance(meta, dict) else None
            if not isinstance(cost, dict):
                continue
            try:
                entry = {
                    "input": float(cost.get("input", 0) or 0),
                    "output": float(cost.get("output", 0) or 0),
                }
            except (TypeError, ValueError):
                continue
            costs[f"{provider_key}/{model_id}"] = entry
    return costs


def _cost_for(alias, costs):
    if alias.endswith(":free"):
        return {"input": 0, "output": 0}
    gateway = fetched_model_costs.get(alias)
    if gateway is not None:
        return gateway
    for prefix, provider_key in ALIAS_PROVIDERS.items():
        if alias.startswith(prefix):
            return costs.get(provider_key + "/" + alias[len(prefix):])
    return None


registry_costs = _registry_costs()


def _fmt_price(value):
    text = ("%.6f" % value).rstrip("0").rstrip(".")
    return text if text else "0"


def _model_label(model_id, cost):
    if cost["input"] == 0 and cost["output"] == 0:
        return model_id + " (free)"
    # The dollar-dollar prefix is Terraform's escape for a literal dollar-
    # brace; this script lives inside a TF heredoc that interpolates them.
    return model_id + f" (in:$${_fmt_price(cost['input'])}/out:$${_fmt_price(cost['output'])})"


def _priced_models():
    entries = {}
    for model_id in model_ids:
        cost = _cost_for(model_id, registry_costs)
        if not cost:
            entries[model_id] = {}
            continue
        entries[model_id] = {"name": _model_label(model_id, cost), "cost": cost}
    return entries


def _pi_model_entry(model_id):
    entry = {"id": model_id, "name": model_id}
    cost = _cost_for(model_id, registry_costs)
    if cost:
        entry["name"] = _model_label(model_id, cost)
        entry["cost"] = {
            "input": cost["input"],
            "output": cost["output"],
            "cacheRead": 0,
            "cacheWrite": 0,
        }
    return entry


Path("/home/coder/.config/opencode").mkdir(parents=True, exist_ok=True)
opencode_config = {
    "provider": {
        "litellm": {
            "npm": "@ai-sdk/openai-compatible",
            "options": {"baseURL": base_url, "apiKey": api_key},
            "models": _priced_models(),
        }
    },
    # v2 model ids are "<providerID>/<modelID>"; the provider key registered
    # above is "litellm", so the default must carry that prefix. Without it
    # (measured f16) /api/model/default silently resolved to a catalog freebie
    # and the composer rendered with no model pill at all.
    "model": f"litellm/{default_model}",
}
Path("/home/coder/.config/opencode/opencode.json").write_text(
    json.dumps(opencode_config, indent=2) + "\n",
    encoding="utf-8",
)

# The hermes desktop picker persists its enabled set in
# ~/.hermes/ui-preferences.json under hermes.desktop.visible-models
# (measured: entries are "<provider>::<model-id>", plus "<provider>::" group
# headers). Seed EVERY gateway model enabled — the config already carries the
# full /v1/models list — and prune entries for other providers or vanished
# models, so the default state is one Dokploy LiteLLM section with nothing
# else on. User-added entries for still-served models survive.
prefs_path = home / "ui-preferences.json"
try:
    prefs = json.loads(prefs_path.read_text(encoding="utf-8")) if prefs_path.exists() else {}
except Exception:
    prefs = {}
if isinstance(prefs, dict):
    values = prefs.get("values")
    if not isinstance(values, dict):
        values = {}
        prefs["values"] = values
    key = "hermes.desktop.visible-models"
    try:
        current = json.loads(values.get(key) or "[]")
    except Exception:
        current = []
    def _still_valid(entry):
        if not isinstance(entry, str) or "::" not in entry:
            return False
        entry_provider, _, entry_model = entry.partition("::")
        if entry_provider != provider:
            return False
        return entry_model == "" or entry_model in set(model_ids)
    merged = [entry for entry in current if _still_valid(entry)]
    merged += [
        f"{provider}::{model_id}"
        for model_id in model_ids
        if f"{provider}::{model_id}" not in merged
    ]
    values[key] = json.dumps(merged)
    try:
        prefs_path.write_text(json.dumps(prefs, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass

Path("/home/coder/.pi/agent").mkdir(parents=True, exist_ok=True)
pi_models_config = {
    "providers": {
        "litellm": {
            "name": "LiteLLM",
            "baseUrl": base_url,
            "api": "openai-completions",
            "apiKey": api_key,
            "models": [_pi_model_entry(model_id) for model_id in model_ids],
        }
    }
}
Path("/home/coder/.pi/agent/models.json").write_text(
    json.dumps(pi_models_config, indent=2) + "\n",
    encoding="utf-8",
)

# Signal gateway-fetch failure (exit 3) so the daemon backoffs to its fast
# retry; the config writes above still reflect best-effort state.
raise SystemExit(0 if fetched_model_ids else 3)

PY

    sh -c 'set -a; . /home/coder/.config/dokploy/model-refresh.env; set +a; exec python3 /home/coder/.local/share/dokploy/model-refresh.py' || true
    if ! pgrep -f 'model-refresh.py --daemon' >/dev/null 2>&1; then
      setsid nohup python3 /home/coder/.local/share/dokploy/model-refresh.py --daemon >>/tmp/model-refresh-daemon.log 2>&1 < /dev/null &
    fi

    OPENCODE_WEB_PORT=4096
    OPENCODE_SERVE_PORT=4097

    # ADR 0019's doctrine (click-through tile: the Coder session is the only
    # gate, loopback bind behind the proxy behind Access) still holds; the
    # 2026-12-10 addendum is the measured reality that broke it: opencode
    # v2.5.1 enforces a per-boot RANDOM server password on every serve, so
    # the tile started demanding pairing and every workspace restart
    # silently revoked any pasted password. The fix keeps the doctrine with a
    # machine secret: serve binds loopback on 4097 with a urandom
    # OPENCODE_SERVER_PASSWORD (set => the random mint is skipped, measured),
    # and a Node auth-front (opencode-auth-front.cjs, f19) listens on $OPENCODE_WEB_PORT
    # for the tile, injecting Basic auth on every request, HTTP and WebSocket-upgrade
    # alike (GET/POST/SSE relay measured on the box). The password never
    # leaves the workspace volume — one 0600 env file is the single source
    # both processes read; no human ever sees it, so it can rotate every
    # boot. The pre-0019 password file stays on old volumes, unread.
    mkdir -p /home/coder/.config/dokploy /home/coder/.local/share/dokploy
    cat > /home/coder/.local/share/dokploy/opencode-auth-front.cjs <<'FRONTEOF'
const net = require("node:net");
const fs = require("node:fs");
const os = require("node:os");
const env = Object.fromEntries(
  fs.readFileSync(os.homedir() + "/.config/dokploy/opencode-web.env", "utf8")
    .split("\n").filter((l) => l.includes("="))
    .map((l) => [l.slice(0, l.indexOf("=")), l.slice(l.indexOf("=") + 1)])
);
const AUTH = "Authorization: Basic " + Buffer.from("opencode:" + env.OPENCODE_SERVER_PASSWORD).toString("base64");
const TOKEN = encodeURIComponent(JSON.stringify("opencode:" + env.OPENCODE_SERVER_PASSWORD));
const PORT = Number(env.OPENCODE_WEB_PORT || 4096), UP = Number(env.OPENCODE_SERVE_PORT || 4097);
const NOCACHE = new Set(["/", "/index.html", "/sw.js", "/manifest.webmanifest"]);
// Wizard seed (ADR 0019 addendum, 2026-12-12): opencode web keeps the
// composer's agent switcher (Plan/Build) behind a Preferences toggle whose
// state is browser-local and DEFAULTS TO HIDDEN. Applied before the app
// boots, and only when the browser has no saved preference at all — a human
// who flipped the toggle keeps their choice. v7: opencode ships CSP
// script-src 'self' (no unsafe-inline), so the seed is a same-origin file
// the front serves itself, not an inline tag (box-measured: the inline v6
// tag sat in the DOM, policy-blocked, never executing).
const SEED = 'try{if(!localStorage.getItem("settings.v3"))localStorage.setItem("settings.v3",JSON.stringify({general:{showCustomAgents:true}}))}catch(e){}';
const BOOT = '<script src="/dw-seed.js"></script>';
net.createServer((sock) => {
  const up = net.connect(UP, "127.0.0.1");
  let buf = Buffer.alloc(0), bodyLeft = 0, noCacheReq = false, closed = false;
  let rbuf = null, docMode = false, docLen = -1;
  const forwardHead = (head) => {
    let lines = head.toString("latin1").split("\r\n");
    const rl = (lines[0] || "").split(" ");
    const method = rl[0] || "", rawPath = rl[1] || "/";
    const path = rawPath.split("?")[0];
    const query = rawPath.includes("?") ? rawPath.slice(rawPath.indexOf("?") + 1) : "";
    if (path === "/dw-seed.js" && (method === "GET" || method === "HEAD")) {
      const body = method === "GET" ? SEED : "";
      sock.write("HTTP/1.1 200 OK\r\nContent-Type: application/javascript\r\nCache-Control: no-cache\r\nContent-Length: " +
        Buffer.byteLength(body) + "\r\nConnection: close\r\n\r\n" + body);
      closed = true; sock.end(); up.destroy(); return;
    }
    if ((method === "GET" || method === "HEAD") && (path === "/" || path === "/index.html") && !query.includes("auth_token")) {
      sock.write("HTTP/1.1 302 Found\r\nLocation: /?auth_token=" + TOKEN + "\r\nCache-Control: no-store\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
      closed = true; sock.end(); up.destroy(); return;
    }
    let clen = 0;
    lines = lines.filter((l) => {
      if (/^\s*(authorization|connection):/i.test(l)) return false;
      const m = /^[ \t]*content-length:[ \t]*(\d+)/i.exec(l); if (m) clen = Number(m[1]);
      return true;
    });
    // v5 (box-measured 2026-12-12): a gzipped document hides <head> from the
    // BOOT injector, so the document request must go upstream with identity
    // encoding. Assets keep their compression.
    if (method === "GET" && (path === "/" || path === "/index.html")) {
      lines = lines.filter((l) => !/^\s*accept-encoding:/i.test(l));
    }
    lines.push(AUTH, "Connection: close");
    up.write(lines.join("\r\n") + "\r\n\r\n");
    bodyLeft = clen;
    noCacheReq = (method === "GET" || method === "HEAD") && NOCACHE.has(path);
    docMode = method === "GET" && (path === "/" || path === "/index.html");
  };
  const onClient = () => {
    for (;;) {
      if (bodyLeft > 0) {
        const take = Math.min(buf.length, bodyLeft);
        if (take > 0) { up.write(buf.subarray(0, take)); buf = buf.subarray(take); bodyLeft -= take; }
        if (bodyLeft > 0) return;
      }
      const i = buf.indexOf("\r\n\r\n");
      if (i === -1) { if (buf.length > 65536) { up.write(buf); buf = Buffer.alloc(0); } return; }
      const head = buf.subarray(0, i);
      buf = buf.subarray(i + 4);
      forwardHead(head);
      if (closed) return;
    }
  };
  sock.on("data", (d) => { buf = Buffer.concat([buf, d]); onClient(); });
  sock.on("end", () => { onClient(); });
  const flushDoc = () => {
    const j = rbuf.indexOf("\r\n\r\n");
    const status = Number(((rbuf.subarray(0, j).toString("latin1").split("\r\n")[0] || "").split(" ")[1] || 0));
    // The document body is fully buffered here, so the framing is rewritten
    // to a single Content-Length — any upstream Transfer-Encoding (chunked
    // documents are what opencode serve actually emits) MUST go, or the
    // response carries both framings and every browser parse-errors (v5
    // box-measurement: "Content-Length can't be present with
    // Transfer-Encoding").
    let head = rbuf.subarray(0, j).toString("latin1").split("\r\n")
      .filter((l) => !/^\s*(cache-control|content-length|transfer-encoding):/i.test(l));
    let body = rbuf.subarray(j + 4);
    if (status === 200 && body.length < 512 * 1024) {
      const s = body.toString("utf8");
      const at = s.indexOf("<head>");
      if (at !== -1) body = Buffer.from(s.slice(0, at + 6) + BOOT + s.slice(at + 6), "utf8");
    }
    head.push("Cache-Control: no-cache");
    if (status !== 204 && status !== 304) head.push("Content-Length: " + body.length);
    sock.write(Buffer.from(head.join("\r\n") + "\r\n\r\n", "latin1"));
    if (body.length) sock.write(body);
    rbuf = null; noCacheReq = false; docMode = false; docLen = -1;
  };
  up.on("data", (d) => {
    if (rbuf === null && !noCacheReq) { sock.write(d); return; }
    if (rbuf === null) rbuf = Buffer.alloc(0);
    rbuf = Buffer.concat([rbuf, d]);
    const j = rbuf.indexOf("\r\n\r\n");
    if (j === -1) { if (rbuf.length > 65536) { sock.write(rbuf); rbuf = null; docMode = false; } return; }
    if (docMode) {
      const m = /^\s*content-length:[ \t]*(\d+)/im.exec(rbuf.subarray(0, j).toString("latin1"));
      docLen = m ? Number(m[1]) : -1;
      const have = rbuf.length - (j + 4);
      if (docLen >= 0 ? have < docLen : have < 65536) return;
      flushDoc();
      return;
    }
    const head = rbuf.subarray(0, j).toString("latin1").split("\r\n")
      .filter((l) => !/^\s*cache-control:/i.test(l));
    head.push("Cache-Control: no-cache");
    sock.write(Buffer.from(head.join("\r\n") + "\r\n\r\n", "latin1"));
    const tail = rbuf.subarray(j + 4);
    if (tail.length) sock.write(tail);
    rbuf = null; noCacheReq = false;
  });
  up.on("end", () => { if (rbuf) { if (docMode) flushDoc(); else sock.write(rbuf); rbuf = null; } sock.end(); });
  up.on("error", () => sock.destroy());
  sock.on("error", () => up.destroy());
  sock.on("close", () => up.destroy());
}).listen(PORT, "127.0.0.1", () => {
  // v5: the startup script compares this marker against the file's hash to
  // decide whether the in-place process is stale — without it, the pgrep
  // guard below would keep an old front alive across template updates
  // forever (measured: v4 landed on disk, the running v3 never noticed).
  try {
    const crypto = require("node:crypto");
    fs.writeFileSync("/tmp/.opencode-front-hash",
      crypto.createHash("sha256").update(fs.readFileSync(__filename)).digest("hex"));
  } catch (e) {}
  console.log("auth-front v7 up on", PORT);
});
FRONTEOF
    # The serve password is STABLE across boots: regenerated once, persisted on
    # the home volume thereafter (measured f16: a per-boot rotation made every
    # restart silently invalidate the browser's cached Basic credentials, and
    # the app's heuristic-cached /api/* responses then rendered a "no models,
    # no plan/build" shell over a 401 backend that looks healthy to curl).
    OPENCODE_WEB_ENV=/home/coder/.config/dokploy/opencode-web.env
    OPENCODE_WEB_PASSWORD=""
    if [ -f "$OPENCODE_WEB_ENV" ]; then
      OPENCODE_WEB_PASSWORD="$(sed -n 's/^OPENCODE_SERVER_PASSWORD=//p' "$OPENCODE_WEB_ENV" | head -1)"
    fi
    if [ -z "$OPENCODE_WEB_PASSWORD" ]; then
      OPENCODE_WEB_PASSWORD="$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 32)"
    fi
    umask 077
    cat > "$OPENCODE_WEB_ENV" <<ENVEOF
OPENCODE_SERVER_PASSWORD=$${OPENCODE_WEB_PASSWORD}
OPENCODE_SERVE_PORT=$${OPENCODE_SERVE_PORT}
OPENCODE_WEB_PORT=$${OPENCODE_WEB_PORT}
ENVEOF
    nohup env "$(cat /home/coder/.config/dokploy/opencode-web.env | grep OPENCODE_SERVER_PASSWORD)" \
      opencode serve --hostname 127.0.0.1 --port "$OPENCODE_SERVE_PORT" >/tmp/opencode-web.log 2>&1 &
    # f19 (measured 2026-12-10): the python http.server shim is retired. It
    # answered HTTP/1.0 with a forced close, and coder's app proxy races its
    # connection pool against that close — half of all tile requests died in
    # the window (measured: stable 50/50 timeouts across colos, tunnel
    # transports, and container restarts; the hermes tile, a Node front on the
    # SAME agent lane, never split). The Node front also fixes the header
    # itself: one Authorization line (the double-prefixed variant silently
    # 401'd the API realm and resurrected opencode 2.2.5's pairing screen),
    # and it 302s a bare / to /?auth_token="opencode:<password>" — the client
    # consumes the token and strips it, so even a fresh browser profile is
    # click-through with no pairing step.
    # v5: a plain pgrep guard made in-place template updates dead code — the
    # old front answered the tile until the workspace restarted. The front
    # writes /tmp/.opencode-front-hash (sha256 of its own file) at listen;
    # when the on-disk file moves out from under the running process, kill
    # and let the start lane below pick the new one up.
    FRONT_CJS=/home/coder/.local/share/dokploy/opencode-auth-front.cjs
    WANT_HASH=$(sha256sum "$FRONT_CJS" 2>/dev/null | cut -d" " -f1 || true)
    RUN_HASH=$(cat /tmp/.opencode-front-hash 2>/dev/null || true)
    if pgrep -f 'opencode-auth-front.cjs' >/dev/null 2>&1 && [ -n "$WANT_HASH" ] && [ "$WANT_HASH" != "$RUN_HASH" ]; then
      pkill -f 'opencode-auth-front.cjs' >/dev/null 2>&1 || true
      sleep 1
    fi
    if ! pgrep -f 'opencode-auth-front.cjs' >/dev/null 2>&1; then
      pkill -f 'opencode-auth-shim.py' >/dev/null 2>&1 || true
      setsid nohup node /home/coder/.local/share/dokploy/opencode-auth-front.cjs >>/tmp/opencode-web.log 2>&1 < /dev/null &
    fi

    NESQ_DIR=/home/coder/.cache/hermes-webui-src
    if [ ! -d "$NESQ_DIR/.git" ]; then
      rm -rf "$NESQ_DIR"
      git clone --depth 1 --branch master https://github.com/nesquena/hermes-webui "$NESQ_DIR"
    else
      git -C "$NESQ_DIR" fetch --depth 1 origin master
      git -C "$NESQ_DIR" checkout -f master
      git -C "$NESQ_DIR" reset --hard origin/master
    fi

    cat >/tmp/coder-mounted-proxy.mjs <<'JS'
import http from "node:http";
import net from "node:net";
import fs from "node:fs";

const TARGET_HOST = process.env.TARGET_HOST || "127.0.0.1";
const TARGET_PORT = Number(process.env.TARGET_PORT || "0");
const PROXY_PORT = Number(process.env.PROXY_PORT || "0");
const SYNTHETIC_HEALTHCHECK = process.env.SYNTHETIC_HEALTHCHECK === "1";
const DASHBOARD_SESSION_HEADER = process.env.DASHBOARD_SESSION_HEADER === "1";
const TOKEN_FILE = process.env.TOKEN_FILE || "";
let dashboardSessionTokenCache = null;

if (!TARGET_PORT || !PROXY_PORT) {
  throw new Error("TARGET_PORT and PROXY_PORT are required");
}

function rewriteHtml(html) {
  let tokenBootstrap = "";
  if (TOKEN_FILE) {
    try {
      const token = fs.readFileSync(TOKEN_FILE, "utf-8").trim();
      if (token) {
        tokenBootstrap = `<script>
(() => {
  const token = "TOKEN_PLACEHOLDER";
  const hash = location.hash || "";
  if (!hash.includes("token=")) {
    location.replace(location.pathname + location.search + "#/?token=" + encodeURIComponent(token));
  }
})();
</script>`;
        tokenBootstrap = tokenBootstrap.replace("TOKEN_PLACEHOLDER", token);
      }
    } catch {
      tokenBootstrap = "";
    }
  }
  const mountScript = `<script>
(() => {
  let mount = location.pathname.endsWith("/") ? location.pathname.slice(0, -1) : location.pathname;
  if (location.pathname.indexOf("/apps/") !== -1) {
    const prefixLen = "/apps/".length;
    const idx = location.pathname.indexOf("/apps/");
    const afterPrefix = location.pathname.substring(idx + prefixLen);
    const appSlug = afterPrefix.split("/")[0];
    const trailing = appSlug.length > 0 ? appSlug.length : 0;
    mount = location.pathname.substring(0, idx + prefixLen + trailing);
  }
  const pageHttpOrigin = location.origin;
  const pageWsOrigin = pageHttpOrigin.replace(/^http/, "ws");
  const localHosts = new Set(["127.0.0.1", "localhost"]);
  const rewrite = (value) => {
    const raw = value instanceof URL ? value.toString() : value;
    if (typeof raw !== "string" || raw === "") return value;
    if (raw.startsWith(pageHttpOrigin + mount + "/") || raw.startsWith(pageWsOrigin + mount + "/")) return raw;
    if (raw.startsWith(pageHttpOrigin + "/")) {
      const next = new URL(raw);
      return pageHttpOrigin + mount + next.pathname + next.search + next.hash;
    }
    if (raw.startsWith(pageWsOrigin + "/")) {
      const next = new URL(raw.replace(/^ws/, "http"));
      return pageWsOrigin + mount + next.pathname + next.search + next.hash;
    }
    if (raw.startsWith("http://") || raw.startsWith("https://") || raw.startsWith("ws://") || raw.startsWith("wss://")) {
      const next = new URL(raw.replace(/^ws/, "http"));
      if (localHosts.has(next.hostname) || next.hostname === location.hostname) {
        const origin = raw.startsWith("ws") ? pageWsOrigin : pageHttpOrigin;
        return origin + mount + next.pathname + next.search + next.hash;
      }
      return raw;
    }
    if (raw.startsWith("/") && !raw.startsWith("//")) return mount + raw;
    return raw;
  };
  const originalFetch = window.fetch.bind(window);
  window.fetch = (input, init) => {
    if (input instanceof Request) return originalFetch(new Request(rewrite(input.url), input), init);
    return originalFetch(rewrite(input), init);
  };
  const OriginalEventSource = window.EventSource;
  window.EventSource = class extends OriginalEventSource {
    constructor(url, config) { super(rewrite(url), config); }
  };
  const OriginalWebSocket = window.WebSocket;
  window.WebSocket = class extends OriginalWebSocket {
    constructor(url, protocols) { super(rewrite(url), protocols); }
  };
  const originalOpen = window.XMLHttpRequest.prototype.open;
  window.XMLHttpRequest.prototype.open = function(method, url, ...rest) {
    return originalOpen.call(this, method, rewrite(url), ...rest);
  };
  const originalPushState = window.history.pushState.bind(window.history);
  window.history.pushState = (state, title, url) => originalPushState(state, title, url == null ? url : rewrite(url));
  const originalReplaceState = window.history.replaceState.bind(window.history);
  window.history.replaceState = (state, title, url) => originalReplaceState(state, title, url == null ? url : rewrite(url));
  const originalOpenWindow = window.open.bind(window);
  window.open = (url, ...rest) => originalOpenWindow(url == null ? url : rewrite(url), ...rest);
})();
</script>`;
  return html
    .replace(/(href|src|action|content)="\//g, '$1="./')
    .replace(/<base href="\/"\s*\/>/g, '<base href="./" />')
    .replace("</head>", tokenBootstrap + mountScript + "</head>");
}

function rewriteTextPayload(text, contentType) {
  if (contentType.includes("text/html")) {
    return rewriteHtml(text);
  }
  return text
    .replace(/(["'])\/assets\//g, "$1./assets/")
    .replace(/(["'])\/static\//g, "$1./static/")
    .replace(/url\(\/assets\//g, "url(./assets/")
    .replace(/url\(\/static\//g, "url(./static/")
    .replace(/`\/`\+e/g, "`./`+e");
}

function rewriteLocation(locationHeader) {
  if (!locationHeader) return locationHeader;
  if (locationHeader.startsWith("/")) return `.$${locationHeader}`;
  if (locationHeader.startsWith("http://") || locationHeader.startsWith("https://")) {
    const next = new URL(locationHeader);
    if (next.hostname === TARGET_HOST || next.hostname === "127.0.0.1" || next.hostname === "localhost") {
      return `.$${next.pathname}$${next.search}$${next.hash}`;
    }
  }
  return locationHeader;
}

function fetchDashboardSessionToken() {
  return new Promise((resolve, reject) => {
    const request = http.request(
      {
        hostname: TARGET_HOST,
        port: TARGET_PORT,
        path: "/",
        method: "GET",
      },
      (response) => {
        const chunks = [];
        response.on("data", (chunk) => chunks.push(Buffer.from(chunk)));
        response.on("end", () => {
          const html = Buffer.concat(chunks).toString("utf-8");
          const match = html.match(/__HERMES_SESSION_TOKEN__=\"([^\"]+)\"/);
          if (!match) {
            reject(new Error("dashboard session token not found"));
            return;
          }
          dashboardSessionTokenCache = match[1];
          resolve(dashboardSessionTokenCache);
        });
      },
    );
    request.on("error", reject);
    request.end();
  });
}

async function getDashboardSessionToken() {
  if (dashboardSessionTokenCache) return dashboardSessionTokenCache;
  return fetchDashboardSessionToken();
}

function filteredHeaders(headers, isHtml) {
  const next = {};
  for (const [key, value] of Object.entries(headers)) {
    if (value == null) continue;
    const lowered = key.toLowerCase();
    if (["content-security-policy", "content-encoding", "transfer-encoding", "connection"].includes(lowered)) continue;
    if (isHtml && lowered === "content-length") continue;
    next[key] = lowered === "location" ? rewriteLocation(String(value)) : value;
  }
  return next;
}

const server = http.createServer(async (req, res) => {
  if (SYNTHETIC_HEALTHCHECK && (req.url || "/") === "/health") {
    res.writeHead(200, { "Content-Type": "application/json", "Content-Length": "15" });
    res.end('{"status":"ok"}');
    return;
  }
  const headers = { ...req.headers };
  delete headers.host;
  delete headers["accept-encoding"];
  if (DASHBOARD_SESSION_HEADER && (req.url || "").startsWith("/api/")) {
    try {
      headers["X-Hermes-Session-Token"] = await getDashboardSessionToken();
    } catch (error) {
      res.writeHead(502, { "Content-Type": "text/plain; charset=utf-8" });
      res.end(`Proxy error: $${error instanceof Error ? error.message : String(error)}`);
      return;
    }
  }
  const upstream = http.request(
    {
      hostname: TARGET_HOST,
      port: TARGET_PORT,
      path: req.url,
      method: req.method,
      headers,
    },
    (upstreamRes) => {
      const contentType = String(upstreamRes.headers["content-type"] || "").toLowerCase();
      const isRewrittenText = contentType.includes("text/html") || contentType.includes("javascript") || contentType.includes("ecmascript") || contentType.includes("text/css");
      if (!isRewrittenText) {
        res.writeHead(upstreamRes.statusCode || 502, filteredHeaders(upstreamRes.headers, false));
        upstreamRes.pipe(res);
        return;
      }
      const chunks = [];
      upstreamRes.on("data", (chunk) => chunks.push(Buffer.from(chunk)));
      upstreamRes.on("end", () => {
        const text = rewriteTextPayload(Buffer.concat(chunks).toString("utf-8"), contentType);
        const payload = Buffer.from(text, "utf-8");
        const responseHeaders = filteredHeaders(upstreamRes.headers, true);
        responseHeaders["Content-Length"] = String(payload.length);
        res.writeHead(upstreamRes.statusCode || 200, responseHeaders);
        res.end(payload);
      });
    },
  );
  upstream.on("error", (error) => {
    if (res.headersSent) {
      // Mid-stream failure after bytes started flowing: the status line is gone.
      res.destroy();
      return;
    }
    res.writeHead(502, { "Content-Type": "text/plain; charset=utf-8" });
    res.end(`Proxy error: $${error.message}`);
  });
  req.pipe(upstream);
  // Coder's agent drops the downstream socket whenever a tab closes or an SSE
  // stream is interrupted, and nothing on that path touches the upstream request:
  // Node's pipe() does not destroy its source either. Without an explicit teardown
  // the upstream keeps streaming into a dead socket, and the target's
  // per-connection worker model turns those zombie streams into worker exhaustion
  // and a blanket 503 for every later request.
  const teardownUpstream = () => {
    if (!upstream.destroyed) upstream.destroy();
  };
  res.on("close", teardownUpstream);
  req.on("aborted", teardownUpstream);
});

server.on("upgrade", (req, socket, head) => {
  const upstream = net.connect(TARGET_PORT, TARGET_HOST, () => {
    const headerLines = [];
    headerLines.push(`GET $${req.url || "/"} HTTP/$${req.httpVersion}`);
    for (const [key, value] of Object.entries(req.headers)) {
      if (value == null) continue;
      if (key.toLowerCase() === "host") {
        headerLines.push(`Host: $${TARGET_HOST}:$${TARGET_PORT}`);
        continue;
      }
      headerLines.push(`$${key}: $${Array.isArray(value) ? value.join(", ") : value}`);
    }
    headerLines.push("\r\n");
    upstream.write(headerLines.join("\r\n"));
    if (head.length) upstream.write(head);
    socket.pipe(upstream).pipe(socket);
  });
  upstream.on("error", () => socket.destroy());
  // WebSocket pairs must die together, or a dead browser socket leaves the
  // upstream socket half-open for the same reason as the request path above.
  socket.on("error", () => upstream.destroy());
  socket.on("close", () => upstream.destroy());
  upstream.on("close", () => socket.destroy());
});

// Long-lived SSE and WebSocket connections are the reason this proxy exists, so
// the 300s default request timeout must not fire mid-stream; idle keep-alive
// sockets are still reaped.
server.requestTimeout = 0;
server.keepAliveTimeout = 30000;
server.headersTimeout = 60000;
server.listen(PROXY_PORT, "127.0.0.1");
JS

    export HERMES_WEBUI_PORT=8787
    export HERMES_WEBUI_PROXY_PORT=8788
    HERMES_BOOTSTRAP_SCRIPT=/tmp/hermes-workspace-bootstrap.sh
    HERMES_BOOTSTRAP_PID_FILE=/tmp/hermes-workspace-bootstrap.pid

    cat >"$HERMES_BOOTSTRAP_SCRIPT" <<'SH'
set -e

export HERMES_HOME="$${HERMES_HOME:-/home/coder/.hermes}"
export HERMES_INSTALL_DIR="$${HERMES_INSTALL_DIR:-/home/coder/.hermes/hermes-agent}"
export NPM_CONFIG_PREFIX="$${NPM_CONFIG_PREFIX:-/home/coder/.local}"
export PATH="/home/coder/.local/bin:$PATH"
export PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
export HERMES_TEMPLATE_PROVIDER="$${HERMES_TEMPLATE_PROVIDER:-__DOKPLOY_WIZARD_HERMES_INFERENCE_PROVIDER__}"
export HERMES_TEMPLATE_MODEL="$${HERMES_TEMPLATE_MODEL:-__DOKPLOY_WIZARD_HERMES_MODEL__}"
export HERMES_TEMPLATE_BASE_URL="$${HERMES_TEMPLATE_BASE_URL:-__DOKPLOY_WIZARD_HERMES_BASE_URL__}"
export HERMES_TEMPLATE_API_KEY="$${HERMES_TEMPLATE_API_KEY:-__DOKPLOY_WIZARD_HERMES_API_KEY__}"
export HERMES_TEMPLATE_API_KEY_PLACEHOLDER="$${HERMES_TEMPLATE_API_KEY_PLACEHOLDER:-__DOKPLOY_WIZARD_HERMES_API_KEY_PLACEHOLDER__}"
export DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON="$${DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON:-__DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON__}"
export HERMES_PUBLIC_ORIGIN="$${HERMES_PUBLIC_ORIGIN:-__DOKPLOY_WIZARD_CODER_PUBLIC_ORIGIN__}"
export HERMES_WEBAPP_INTERNAL_PORT="$${HERMES_WEBAPP_INTERNAL_PORT:-9121}"
export HERMES_INFERENCE_PROVIDER="$${HERMES_INFERENCE_PROVIDER:-$HERMES_TEMPLATE_PROVIDER}"
export HERMES_MODEL="$${HERMES_MODEL:-$HERMES_TEMPLATE_MODEL}"
export OPENAI_API_BASE="$${OPENAI_API_BASE:-$HERMES_TEMPLATE_BASE_URL}"
export OPENAI_API_KEY="$${OPENAI_API_KEY:-$HERMES_TEMPLATE_API_KEY}"
export AI_DEFAULT_BASE_URL="$${AI_DEFAULT_BASE_URL:-$OPENAI_API_BASE}"
export AI_DEFAULT_API_KEY="$${AI_DEFAULT_API_KEY:-$OPENAI_API_KEY}"
if [ "$HERMES_INFERENCE_PROVIDER" = "opencode-go" ]; then
  export OPENCODE_GO_BASE_URL="$${OPENCODE_GO_BASE_URL:-$AI_DEFAULT_BASE_URL}"
  export OPENCODE_GO_API_KEY="$${OPENCODE_GO_API_KEY:-$AI_DEFAULT_API_KEY}"
else
  # See the workspace setup script: no raw-provider env means no second
  # provider section in the picker.
  unset OPENCODE_GO_BASE_URL OPENCODE_GO_API_KEY
fi
export API_SERVER_ENABLED="$${API_SERVER_ENABLED:-true}"
export API_SERVER_HOST="$${API_SERVER_HOST:-127.0.0.1}"
export API_SERVER_PORT="$${API_SERVER_PORT:-8642}"
export API_SERVER_KEY="$${API_SERVER_KEY:-hermes-local-api-key}"
export HERMES_WEBUI_PORT="$${HERMES_WEBUI_PORT:-8787}"
export HERMES_WEBUI_PROXY_PORT="$${HERMES_WEBUI_PROXY_PORT:-8788}"
export HERMES_WEBAPP_PORT="$${HERMES_WEBAPP_PORT:-9120}"
export HERMES_WEBAPP_HEALTH_PATH="/api/health"
# The sign-in name is the owner's Coder username, not a fixed word: the login page
# appears before any workspace file is readable, so "Invalid username or password"
# with a name nobody could guess is a dead end. The password is the stack admin
# password the operator already uses for LiteLLM and Dokploy.
export HERMES_WEBAPP_BASIC_AUTH_USERNAME="${local.username}"

wait_for_http() {
  url="$1"
  attempts="$2"
  while [ "$attempts" -gt 0 ]; do
    if curl -fsS "$url" >/dev/null 2>&1; then
      return 0
    fi
    attempts=$((attempts - 1))
    sleep 1
  done
  return 1
}

if ! command -v hermes >/dev/null 2>&1; then
  HERMES_HOME="$HERMES_HOME" HERMES_INSTALL_DIR="$HERMES_INSTALL_DIR" curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash -s -- --skip-setup --channel "__DOKPLOY_WIZARD_HERMES_INSTALL_CHANNEL__"
fi

export PATH="/home/coder/.local/bin:$PATH"
if ! command -v hermes >/dev/null 2>&1; then
  echo "Hermes installer did not produce a usable binary" >&2
  exit 1
fi

mkdir -p "$HERMES_HOME" /home/coder/.cache /home/coder/.local/bin

upsert_env() {
  key="$1"
  value="$2"
  file="$HERMES_HOME/.env"
  tmp_file=$(mktemp)
  if [ -f "$file" ]; then
    grep -v "^$${key}=" "$file" > "$tmp_file" || true
  fi
  printf '%s=%s\n' "$key" "$value" >> "$tmp_file"
  mv "$tmp_file" "$file"
  chmod 600 "$file"
}

upsert_env OPENAI_API_KEY "$OPENAI_API_KEY"
upsert_env OPENAI_API_BASE "$OPENAI_API_BASE"
upsert_env AI_DEFAULT_API_KEY "$AI_DEFAULT_API_KEY"
upsert_env HERMES_INFERENCE_PROVIDER "$HERMES_INFERENCE_PROVIDER"
upsert_env HERMES_MODEL "$HERMES_MODEL"
upsert_env AI_DEFAULT_BASE_URL "$AI_DEFAULT_BASE_URL"
if [ "$HERMES_INFERENCE_PROVIDER" = "opencode-go" ]; then
  upsert_env OPENCODE_GO_API_KEY "$OPENCODE_GO_API_KEY"
  upsert_env OPENCODE_GO_BASE_URL "$OPENCODE_GO_BASE_URL"
else
  [ -f "$HERMES_HOME/.env" ] && { tmp_file=$(mktemp); grep -v "^OPENCODE_GO_" "$HERMES_HOME/.env" > "$tmp_file" || true; mv "$tmp_file" "$HERMES_HOME/.env"; chmod 600 "$HERMES_HOME/.env"; }
fi
upsert_env API_SERVER_ENABLED "$API_SERVER_ENABLED"
upsert_env API_SERVER_HOST "$API_SERVER_HOST"
upsert_env API_SERVER_PORT "$API_SERVER_PORT"
upsert_env API_SERVER_KEY "$API_SERVER_KEY"
upsert_env_if_unset() {
  key="$1"
  value="$2"
  file="$HERMES_HOME/.env"
  if [ -f "$file" ]; then
    existing=$(grep "^$${key}=" "$file" | tail -1 | cut -d= -f2-)
    if [ -n "$existing" ]; then
      return 0
    fi
  fi
  upsert_env "$key" "$value"
}

upsert_env HERMES_WEBUI_SKIP_ONBOARDING "1"
upsert_env HERMES_WEBUI_DEFAULT_MODEL "$HERMES_MODEL"

cat > /home/coder/.config/dokploy/model-refresh.env <<ENVEOF
DOKPLOY_LITELLM_BASE_URL="$AI_DEFAULT_BASE_URL"
DOKPLOY_LITELLM_API_KEY="$AI_DEFAULT_API_KEY"
DOKPLOY_LITELLM_DEFAULT_ALIAS="$HERMES_MODEL"
HERMES_MODEL="$HERMES_MODEL"
HERMES_INFERENCE_PROVIDER="$HERMES_INFERENCE_PROVIDER"
DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON=\"$DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON\"
ENVEOF
chmod 600 /home/coder/.config/dokploy/model-refresh.env
if [ -f /home/coder/.local/share/dokploy/model-refresh.py ]; then
  # Refresh tool configs from the live gateway using the shared refresher script.
  sh -c 'set -a; . /home/coder/.config/dokploy/model-refresh.env; set +a; exec python3 /home/coder/.local/share/dokploy/model-refresh.py' || true
fi

if [ "$HERMES_TEMPLATE_API_KEY" = "$HERMES_TEMPLATE_API_KEY_PLACEHOLDER" ] && [ -z "$${AI_DEFAULT_API_KEY:-}" ]; then
  echo "AI_DEFAULT_API_KEY is required for the Hermes workspace template" >&2
  exit 1
fi
if [ -z "$AI_DEFAULT_API_KEY" ]; then
  echo "AI_DEFAULT_API_KEY is required for the Hermes workspace template" >&2
  exit 1
fi
if [ "$HERMES_INFERENCE_PROVIDER" = "opencode-go" ] && [ -z "$OPENCODE_GO_API_KEY" ]; then
  echo "Provider 'opencode-go' requires OPENCODE_GO_API_KEY in the Hermes workspace template" >&2
  exit 1
fi

hermes config set model.provider "$HERMES_INFERENCE_PROVIDER"
hermes config set model.default "$HERMES_MODEL"
hermes config set model.base_url "$AI_DEFAULT_BASE_URL"
hermes config set terminal.backend local
hermes config set terminal.cwd /home/coder

NESQ_DIR=/home/coder/.cache/hermes-webui-src
if [ ! -d "$NESQ_DIR/.git" ]; then
  rm -rf "$NESQ_DIR"
  git clone --depth 1 --branch master https://github.com/nesquena/hermes-webui "$NESQ_DIR"
else
  git -C "$NESQ_DIR" fetch --depth 1 origin master
  git -C "$NESQ_DIR" checkout -f master
  git -C "$NESQ_DIR" reset --hard origin/master
fi

# Hermes Desktop webapp: the Desktop app's own renderer, served by the gateway on this
# port so it runs in a browser. It is NOT `hermes dashboard`: the dashboard is the admin
# panel, a different bundle (hermes_cli/web_dist) whose chat tab is a terminal over a
# PTY. Nothing in this template puts the dashboard on the tile port.
#
# The browser-hosted Desktop merged upstream on 2026-10-25, after the newest published
# release, so the workspace installs the channel that carries it. A build without the
# command is repaired before anything is served, because the failure this block exists
# to prevent is the tile quietly serving the old dashboard again.
HERMES_DESKTOP_CHANNEL="$${HERMES_DESKTOP_CHANNEL:-__DOKPLOY_WIZARD_HERMES_INSTALL_CHANNEL__}"
if ! hermes webapp --help >/dev/null 2>&1; then
  echo "installed Hermes build has no 'hermes webapp'; moving onto channel $HERMES_DESKTOP_CHANNEL"
  # --set-channel moves the checkout onto the channel AND records it for this install,
  # so a later `hermes update` cannot pull the workspace back onto a release that
  # predates the Webapp. If that persisted without moving, ask for the move explicitly.
  hermes update --set-channel "$HERMES_DESKTOP_CHANNEL" --yes --no-gateway-restart >/tmp/hermes-webapp-update.log 2>&1 || true
  if ! hermes webapp --help >/dev/null 2>&1; then
    hermes update --channel "$HERMES_DESKTOP_CHANNEL" --yes --no-gateway-restart >>/tmp/hermes-webapp-update.log 2>&1 || true
  fi
fi
# An older hermes stores webapp.* keys with a warning it never reads, so config and
# build are skipped rather than writing keys into a build that ignores them: an
# unhealthy tile with a reason beats a healthy tile lying about what it serves.
HERMES_WEBAPP_CAPABLE=1
if ! hermes webapp --help >/dev/null 2>&1; then
  HERMES_WEBAPP_CAPABLE=0
  echo "HERMES WEBAPP UNAVAILABLE: 'hermes webapp' is still missing after the channel update; serving nothing on $HERMES_WEBAPP_PORT rather than the dashboard" >&2
fi

# A gated dashboard fails closed: on a non-loopback bind it always requires a sign-in
# provider, so the basic-auth trio is written every boot rather than conditionally.
# The trio is read from $HERMES_HOME/.env, which hermes loads into its environment.
# Rewritten every boot (not if-unset): the name is derived from the workspace owner,
# so a volume built when this was a fixed word has to follow the owner's name. The
# password and signing secret below are the opposite case and stay as they are.
upsert_env HERMES_DASHBOARD_BASIC_AUTH_USERNAME "$HERMES_WEBAPP_BASIC_AUTH_USERNAME"
# ADR 0019 eviction: the basic-auth password is a per-workspace MACHINE
# secret, never the admin password (which is exactly the point — the tile's
# real sign-in is the sessionStorage grant the front injects below; this pair
# exists so a non-loopback bind can never serve an open dashboard, and it
# should name the machine, not the operator). Source of truth: a 0600 file on
# the home volume. Migration: an existing env value is adopted once unless it
# is the stale baked marker; with nothing to adopt, derive from the wizard's
# issuer key (same deterministic trick as the LiteLLM mint: stable across
# rebuilds, unique per workspace) and fall back to a urandom draw when no
# issuer exists.
HERMES_WEBAPP_SECRET_FILE=/home/coder/.local/share/dokploy/hermes-webapp-machine-secret
mkdir -p "$(dirname "$HERMES_WEBAPP_SECRET_FILE")"
if [ ! -s "$HERMES_WEBAPP_SECRET_FILE" ]; then
  HERMES_WEBAPP_CURRENT="$(grep '^HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=' "$HERMES_HOME/.env" 2>/dev/null | tail -1 | cut -d= -f2- || true)"
  case "$HERMES_WEBAPP_CURRENT" in
    "") ;;
    '__DOKPLOY_WIZARD_HERMES_WEBAPP_PASSWORD__') ;;
    *) printf '%s' "$HERMES_WEBAPP_CURRENT" > "$HERMES_WEBAPP_SECRET_FILE" ;;
  esac
  if [ ! -s "$HERMES_WEBAPP_SECRET_FILE" ]; then
    if [ -n "$${DOKPLOY_WIZARD_LITELLM_ISSUER_KEY:-}" ] \
       && [ "$DOKPLOY_WIZARD_LITELLM_ISSUER_KEY" != "$DOKPLOY_WIZARD_LITELLM_ISSUER_KEY_SENTINEL" ]; then
      printf '%s' "webapp-$(printf '%s' "$DOKPLOY_WIZARD_LITELLM_ISSUER_KEY:${data.coder_workspace_owner.me.name}-${data.coder_workspace.me.name}-webapp" | sha256sum | cut -c1-40)" > "$HERMES_WEBAPP_SECRET_FILE"
    else
      head -c 24 /dev/urandom | base64 | tr -d '\n=' > "$HERMES_WEBAPP_SECRET_FILE"
    fi
  fi
fi
chmod 600 "$HERMES_WEBAPP_SECRET_FILE"
upsert_env HERMES_DASHBOARD_BASIC_AUTH_PASSWORD "$(cat "$HERMES_WEBAPP_SECRET_FILE")"
# An empty secret mints a new signing key on every boot and logs every session out on
# each restart, so the first boot's secret is kept for the life of the volume.
upsert_env_if_unset HERMES_DASHBOARD_BASIC_AUTH_SECRET "$(head -c 32 /dev/urandom | base64 | tr -d '\n')"
chmod 600 "$HERMES_HOME/.env"

# The gateway reads webapp.* and its sign-in providers only when it starts, so these are
# written before anything starts, on every boot.
#
# Loopback bind on the INTERNAL port, public_url always empty: that is the one shape
# upstream serves without a sign-in gate (gateway/run_api.py engages auth whenever
# webapp.public_url names a host, with no exception for this listener). The webapp
# still validates Host, and while loopback-bound it accepts only loopback names —
# which is exactly what the front below sends it. Cleared on every boot rather than
# left alone: a public_url surviving from an earlier design would silently re-arm
# both the gate and the Host rejection, and the tile would spend the boot answering
# 302 and 400 to a browser that only wants to open.
if [ "$HERMES_WEBAPP_CAPABLE" = "1" ]; then
  hermes config set webapp.enabled true
  hermes config set webapp.host 127.0.0.1
  hermes config set webapp.port "$HERMES_WEBAPP_INTERNAL_PORT"
  hermes config set webapp.public_url ""
fi

# The renderer build is npm and several minutes, and the checkout only changes when the
# Hermes version moves, so rebuild only when that version changes. Tracked in the
# persistent home volume, not /tmp. The artifact is apps/desktop/dist-webapp (stamped
# with hermes-build.json); it is the directory the gateway serves.
HERMES_WEBAPP_DIST="$HERMES_HOME/hermes-agent/apps/desktop/dist-webapp"
HERMES_WEBAPP_BUILD_MARKER=/home/coder/.local/share/dokploy/hermes-webapp-bundle-version
mkdir -p "$(dirname "$HERMES_WEBAPP_BUILD_MARKER")"
HERMES_WEBAPP_VERSION="$(hermes --version 2>/dev/null | head -1 | tr -cd '[:alnum:]._-')"
if [ "$HERMES_WEBAPP_CAPABLE" = "1" ] && { [ ! -s "$HERMES_WEBAPP_BUILD_MARKER" ] || [ "$(cat "$HERMES_WEBAPP_BUILD_MARKER" 2>/dev/null)" != "$HERMES_WEBAPP_VERSION" ]; }; then
  echo "building Hermes Desktop webapp bundle (version $${HERMES_WEBAPP_VERSION:-unknown})"
  # Upstream's own build entry point: receipt-based, so it rebuilds when the renderer
  # sources changed and costs nothing when they did not.
  if hermes webapp --build-only >/tmp/hermes-webapp-build.log 2>&1; then
    printf '%s' "$HERMES_WEBAPP_VERSION" >"$HERMES_WEBAPP_BUILD_MARKER"
  else
    # Upstream drift can move the build; the community WebUI tile is the safety net, so
    # a failed bundle build costs the official tile instead of the workspace.
    echo "webapp bundle build failed; see /tmp/hermes-webapp-build.log" >&2
    tail -20 /tmp/hermes-webapp-build.log >&2 || true
  fi
fi

if ! wait_for_http "http://127.0.0.1:$API_SERVER_PORT/health" 1; then
  nohup hermes gateway >/tmp/hermes-gateway.log 2>&1 &
  wait_for_http "http://127.0.0.1:$API_SERVER_PORT/health" 300 || true
fi

# The webapp rides the gateway's own listener: there is no separate server process to
# start, and the gateway is already brought up above for its API port.
if [ "$HERMES_WEBAPP_CAPABLE" = "1" ]; then
  if ! hermes webapp --status >/tmp/hermes-webapp-status.log 2>&1; then
    # rc=1 means this listener is not serving the Webapp, and upstream names its reasons
    # (off, or a gateway that started before it was turned on). Its own restart is the
    # remedy: it reloads webapp.* and brings the listener onto this version. Left in the
    # background, because on a cold boot the gateway is still coming up and the wait
    # below is what has to prove the tile is really served.
    nohup hermes gateway restart >/tmp/hermes-gateway-restart.log 2>&1 &
  fi
fi

# The tile's front: a loopback forwarder that owns the tile port and hands requests to
# the webapp looking like a local browser — Host rewritten to the bound address, Origin
# dropped, forwarded-for headers dropped. The webapp validates Host on HTTP and
# revalidates Host and Origin on the WebSocket upgrade (web_server_boundary.py measures
# both against the bind while auth is off), so a proxied request carrying the tile
# hostname would be refused on every path; after the front it is refused on none.
#
# It also signs the browser in — the part a curl-level proof misses. The Desktop bundle
# keeps its credential in sessionStorage, normally placed there by the one-use launch
# link from `hermes webapp` (browser-launch-session.ts raises WEBAPP_LAUNCH_REQUIRED
# without it and renders a dead "Sign in to Hermes" card). A tile browser is already
# authenticated upstream by Coder and cannot run that command, so the front reads the
# gateway's stored browser credential from $HERMES_HOME/webapp/session-token and
# injects the same sessionStorage grant into the entry page (text/html only, skipped
# when the page already carries a grant, e.g. from the patched listener itself). The
# perimeter argument is unchanged: the only reachable path to the listener is Coder
# behind Cloudflare Access, which is exactly the browser this hands the credential to.
if [ "$HERMES_WEBAPP_CAPABLE" = "1" ]; then
  # Serve-side opt-in for the webapp's own trust-proxy patch (marker-only here; the
  # patch itself lives in the Hermes checkout and may or may not be applied). With the
  # patch present the listener injects the grant itself and the front stands down;
  # without it the front injects. Either way the tile works after a rebuild.
  mkdir -p "$HERMES_HOME/webapp"
  printf '%s\n' "The Webapp on this loopback listener is reached through an authenticating proxy." \
    "Its browsers are signed in by that proxy, so the page carries the browser credential." \
    >"$HERMES_HOME/webapp/trust-proxy"
  chmod 600 "$HERMES_HOME/webapp/trust-proxy"

  HERMES_WEBAPP_FRONT_FILE=/home/coder/.local/share/dokploy/hermes-webapp-front.mjs
  mkdir -p "$(dirname "$HERMES_WEBAPP_FRONT_FILE")"
  cat >"$HERMES_WEBAPP_FRONT_FILE" <<'MJS'
#!/usr/bin/env node
// hermes-webapp-front: presents the Desktop webapp on the tile port. Loopback in,
// loopback out; rewrites what the upstream boundary check looks at, and hands the
// browser the credential a launch link would have left there.
import http from "node:http";
import net from "node:net";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";

const BACKEND_PORT = Number.parseInt(process.env.HERMES_WEBAPP_INTERNAL_PORT || "9121", 10);
const FRONT_PORT = Number.parseInt(process.env.PROXY_PORT || "9120", 10);
const BACKEND_HOST = `127.0.0.1:$${BACKEND_PORT}`;
const SESSION_KEY = "hermes.webapp.session.v1";
const TOKEN_FILE = process.env.HERMES_WEBAPP_TOKEN_FILE
  || path.join(process.env.HERMES_HOME || path.join(os.homedir(), ".hermes"), "webapp", "session-token");

function proxiedHeaders(req) {
  const headers = { ...req.headers, host: BACKEND_HOST };
  delete headers.origin;
  delete headers["x-forwarded-for"];
  delete headers["x-forwarded-host"];
  delete headers["x-forwarded-proto"];
  return headers;
}

function signInScript() {
  let token = "";
  try {
    token = fs.readFileSync(TOKEN_FILE, "utf8").trim();
  } catch {
    return "";
  }
  if (!/^[A-Za-z0-9_-]{43}$/.test(token)) return "";
  return `/* authenticated upstream: sign this browser in */try{sessionStorage.setItem("$${SESSION_KEY}:"+JSON.stringify([location.origin,window.__HERMES_BASE_PATH__||""]),$${JSON.stringify(token)})}catch(e){}`;
}

// The webapp serves its entry page with a CSP that allowlists inline scripts by
// sha256. A patched listener injects inside a script block it hashes itself; a
// front proxy injecting its own <script> must declare that script's hash in the
// response's script-src directive, or the browser silently refuses it (which
// reproduces the sign-in card the injection exists to remove).
function allowInCsp(csp, scriptInner) {
  if (!csp) return csp;
  const hash = `'sha256-$${crypto.createHash("sha256").update(scriptInner, "utf8").digest("base64")}'`;
  if (csp.includes(hash)) return csp;
  let touched = false;
  const out = csp.split(";").map((part) => {
    if (/^\s*script-src\s/.test(part)) { touched = true; return `$${part.trimEnd()} $${hash}`; }
    return part;
  });
  return touched ? out.join(";") : csp;
}

function injectSignIn(html, headers) {
  if (html.includes(SESSION_KEY)) return html;
  const inner = signInScript();
  if (!inner) return html;
  headers["content-security-policy"] = allowInCsp(headers["content-security-policy"], inner);
  const script = `<script>$${inner}</script>`;
  const head = html.match(/<head[^>]*>/i);
  return head ? html.slice(0, head.index + head[0].length) + script + html.slice(head.index + head[0].length)
    : script + html;
}

const server = http.createServer((req, res) => {
  const up = http.request(
    { host: "127.0.0.1", port: BACKEND_PORT, path: req.url, method: req.method, headers: proxiedHeaders(req) },
    (ur) => {
      const type = String(ur.headers["content-type"] || "");
      const buffer = req.method !== "HEAD" && type.startsWith("text/html") && !ur.headers["content-encoding"];
      if (!buffer) {
        res.writeHead(ur.statusCode || 502, ur.headers);
        ur.pipe(res);
        return;
      }
      const chunks = [];
      ur.on("data", (chunk) => chunks.push(chunk));
      ur.on("end", () => {
        const headers = { ...ur.headers };
        const body = injectSignIn(Buffer.concat(chunks).toString("utf8"), headers);
        delete headers["content-length"];
        delete headers.etag;
        headers["content-length"] = Buffer.byteLength(body);
        res.writeHead(ur.statusCode || 502, headers);
        res.end(body);
      });
    },
  );
  up.on("error", () => {
    if (!res.headersSent) res.writeHead(502, { "content-type": "application/json" });
    res.end('{"detail":"hermes webapp backend unavailable"}');
  });
  req.pipe(up);
});
server.on("upgrade", (req, socket, head) => {
  const headers = proxiedHeaders(req);
  const raw = Object.entries(headers)
    .map(([k, v]) => `$${k}: $${Array.isArray(v) ? v.join(", ") : v}`)
    .join("\r\n");
  const upstream = net.connect(BACKEND_PORT, "127.0.0.1", () => {
    upstream.write(`$${req.method} $${req.url} HTTP/1.1\r\n$${raw}\r\n\r\n`);
    if (head && head.length) upstream.write(head);
    upstream.pipe(socket);
    socket.pipe(upstream);
  });
  upstream.on("error", () => socket.destroy());
  socket.on("error", () => upstream.destroy());
});
server.listen(FRONT_PORT, "127.0.0.1", () => console.log(`[hermes-webapp-front] 127.0.0.1:$${FRONT_PORT} -> $${BACKEND_HOST}`));
MJS
  # Bracketed pattern: a shell whose argv carries this script must not match its own kill.
  pkill -f "hermes-webapp-front[.]mjs" >/dev/null 2>&1 || true
  nohup env HERMES_HOME="$HERMES_HOME" HERMES_WEBAPP_INTERNAL_PORT="$HERMES_WEBAPP_INTERNAL_PORT" PROXY_PORT="$HERMES_WEBAPP_PORT" node "$HERMES_WEBAPP_FRONT_FILE" >/tmp/hermes-webapp-front.log 2>&1 &
fi

# A dead front and a bind that refuses the port both look like a dead tile from
# outside, so report what the process itself claims. The status line carries the whole
# interpreter invocation, which is hundreds of characters of noise. /api/health is the
# endpoint the webapp answers without a session, reached here through the front, which
# is why both this wait and the tile healthcheck use it: they then prove the whole
# chain the browser will traverse, not just one process of it.
wait_for_http "http://127.0.0.1:$HERMES_WEBAPP_PORT$HERMES_WEBAPP_HEALTH_PATH" 300 || true
echo "Hermes Desktop webapp: no sign-in of its own; open it from the Coder tile (perimeter: Coder login + Cloudflare Access)"
hermes webapp --status 2>&1 | sed -n '1,2p' | cut -c1-160 | sed 's/^/[hermes webapp] /' || true
# end-webapp-bootstrap-block

if ! wait_for_http "http://127.0.0.1:$HERMES_WEBUI_PORT/health" 1; then
  nohup env HERMES_HOME="$HERMES_HOME" HERMES_WEBUI_ALLOWED_ORIGINS="$HERMES_PUBLIC_ORIGIN" HERMES_WEBUI_TRUST_FORWARDED_HOST=1 HERMES_WEBUI_HOST=127.0.0.1 HERMES_WEBUI_PORT=$HERMES_WEBUI_PORT HERMES_WEBUI_AGENT_DIR=$HERMES_INSTALL_DIR HERMES_WEBUI_STATE_DIR="$HERMES_HOME/webui" HERMES_WEBUI_SKIP_ONBOARDING=1 HERMES_WEBUI_DEFAULT_MODEL="$HERMES_MODEL" PYTHONPATH="$HERMES_INSTALL_DIR:$${PYTHONPATH:-}" python3 /home/coder/.cache/hermes-webui-src/bootstrap.py --no-browser --skip-agent-install >/tmp/hermes-webui.log 2>&1 &
fi

pkill -f "node /tmp/coder-mounted-proxy.mjs" >/dev/null 2>&1 || true
nohup env TARGET_PORT=$HERMES_WEBUI_PORT PROXY_PORT=$HERMES_WEBUI_PROXY_PORT node /tmp/coder-mounted-proxy.mjs >/tmp/hermes-webui-proxy.log 2>&1 &

if ! pgrep -f 'model-refresh.py --daemon' >/dev/null 2>&1; then
  setsid nohup python3 /home/coder/.local/share/dokploy/model-refresh.py --daemon >>/tmp/model-refresh-daemon.log 2>&1 < /dev/null &
fi

wait_for_http "http://127.0.0.1:$HERMES_WEBUI_PORT/health" 60 || true

# The WebUI and its proxy die quietly: an upstream crash or a wedged stream takes
# the process down and nothing brings it back, so the tile keeps answering 502
# until someone rebuilds the workspace. Everything below is revived by one script.
HERMES_WATCHDOG_SCRIPT=/home/coder/.local/share/dokploy/hermes-webui-watchdog.sh
mkdir -p /home/coder/.local/share/dokploy
cat >"$HERMES_WATCHDOG_SCRIPT" <<WDSH
#!/usr/bin/env bash
# Revives the Hermes gateway, WebUI, and Coder mounted proxy when they are down.
# Cron runs it once a minute where a cron daemon is available; the bootstrap also
# keeps a --supervise loop running, because the workspace container has no init to
# start cron for us. Values baked in here come from the bootstrap environment.
set -u

HERMES_HOME="$HERMES_HOME"
HERMES_INSTALL_DIR="$HERMES_INSTALL_DIR"
HERMES_MODEL="$HERMES_MODEL"
HERMES_PUBLIC_ORIGIN="$HERMES_PUBLIC_ORIGIN"
HERMES_WEBUI_PORT="$HERMES_WEBUI_PORT"
HERMES_WEBUI_PROXY_PORT="$HERMES_WEBUI_PROXY_PORT"
HERMES_WEBAPP_PORT="$HERMES_WEBAPP_PORT"
HERMES_WEBAPP_INTERNAL_PORT="$HERMES_WEBAPP_INTERNAL_PORT"
HERMES_WEBAPP_HEALTH_PATH="$HERMES_WEBAPP_HEALTH_PATH"
API_SERVER_PORT="$API_SERVER_PORT"
WEBUI_SRC=/home/coder/.cache/hermes-webui-src
PROXY_SCRIPT=/tmp/coder-mounted-proxy.mjs
WEBAPP_FRONT=/home/coder/.local/share/dokploy/hermes-webapp-front.mjs
BOOTSTRAP_PID_FILE=/tmp/hermes-workspace-bootstrap.pid
STATE_DIR=/tmp/hermes-webui-watchdog
RESTART_COOLDOWN_SECONDS=120
SUPERVISE_INTERVAL_SECONDS=60

# Cron and supervise loops get neither the rc files nor the agent environment.
PATH="\$PATH:/home/coder/.local/bin:/usr/local/bin"

mkdir -p "\$STATE_DIR"
log() { printf '%s %s\n' "\$(date -u +%Y-%m-%dT%H:%M:%SZ)" "\$*"; }

healthy() {
  curl -fsS --max-time 5 "http://127.0.0.1:\$1/health" >/dev/null 2>&1
}

healthy_webapp() {
  # The tile port is the whole chain the browser traverses: front and webapp listener.
  # /api/health answers unsigned on the listener and the front passes it through, so
  # this fails when either half dies.
  curl -fsS --max-time 5 "http://127.0.0.1:\$HERMES_WEBAPP_PORT\$HERMES_WEBAPP_HEALTH_PATH" \
    >/dev/null 2>&1
}

healthy_webapp_backend() {
  curl -fsS --max-time 5 "http://127.0.0.1:\$HERMES_WEBAPP_INTERNAL_PORT\$HERMES_WEBAPP_HEALTH_PATH" \
    >/dev/null 2>&1
}

bootstrapping() {
  # Cold starts clone and npm-install the WebUI for minutes. A port that is not
  # answering yet is normal then, so never fight a bootstrap that is still running.
  [ -f "\$BOOTSTRAP_PID_FILE" ] || return 1
  bootstrap_pid=\$(cat "\$BOOTSTRAP_PID_FILE" 2>/dev/null || true)
  [ -n "\$bootstrap_pid" ] && kill -0 "\$bootstrap_pid" 2>/dev/null
}

took_cooldown() {
  # One restart per service per cooldown window, so a target that refuses to come
  # back up cannot spin the box in a restart loop.
  now=\$(date +%s)
  last=\$(cat "\$STATE_DIR/\$1" 2>/dev/null || echo 0)
  if [ \$((now - last)) -lt \$RESTART_COOLDOWN_SECONDS ]; then
    return 0
  fi
  printf '%s' "\$now" > "\$STATE_DIR/\$1"
  return 1
}

start_gateway() {
  log "reviving hermes gateway"
  nohup hermes gateway >>/tmp/hermes-gateway.log 2>&1 &
}

start_webui() {
  log "reviving hermes webui on port \$HERMES_WEBUI_PORT"
  nohup env HERMES_HOME="\$HERMES_HOME" HERMES_WEBUI_ALLOWED_ORIGINS="\$HERMES_PUBLIC_ORIGIN" HERMES_WEBUI_TRUST_FORWARDED_HOST=1 HERMES_WEBUI_HOST=127.0.0.1 HERMES_WEBUI_PORT=\$HERMES_WEBUI_PORT HERMES_WEBUI_AGENT_DIR=\$HERMES_INSTALL_DIR HERMES_WEBUI_STATE_DIR="\$HERMES_HOME/webui" HERMES_WEBUI_SKIP_ONBOARDING=1 HERMES_WEBUI_DEFAULT_MODEL="\$HERMES_MODEL" PYTHONPATH="\$HERMES_INSTALL_DIR" python3 "\$WEBUI_SRC/bootstrap.py" --no-browser --skip-agent-install >>/tmp/hermes-webui.log 2>&1 &
}

start_webapp_front() {
  log "reviving Desktop webapp front on port \$HERMES_WEBAPP_PORT"
  nohup env HERMES_HOME="\$HERMES_HOME" HERMES_WEBAPP_INTERNAL_PORT="\$HERMES_WEBAPP_INTERNAL_PORT" PROXY_PORT="\$HERMES_WEBAPP_PORT" node "\$WEBAPP_FRONT" >>/tmp/hermes-webapp-front.log 2>&1 &
}

restart_gateway_for_webapp() {
  log "restarting hermes gateway so it serves the Desktop webapp on port \$HERMES_WEBAPP_INTERNAL_PORT"
  # The Webapp rides the gateway listener and its config is read only at start, so the
  # gateway's own restart is the fix. The front is stateless and starts beside it:
  # answering 502 while the listener warms up is what the front is for.
  nohup hermes gateway restart >>/tmp/hermes-gateway-restart.log 2>&1 &
  start_webapp_front
}

start_proxy() {
  log "reviving coder mounted proxy on port \$HERMES_WEBUI_PROXY_PORT"
  nohup env TARGET_PORT=\$HERMES_WEBUI_PORT PROXY_PORT=\$HERMES_WEBUI_PROXY_PORT node "\$PROXY_SCRIPT" >>/tmp/hermes-webui-proxy.log 2>&1 &
}

run_checks() {
  bootstrapping && return 0
  if ! healthy "\$API_SERVER_PORT" && ! took_cooldown gateway; then
    pkill -f "hermes gateway" >/dev/null 2>&1 || true
    start_gateway
  fi
  if ! healthy "\$HERMES_WEBUI_PORT" && ! took_cooldown webui; then
    pkill -f "hermes-webui-src/bootstrap.py" >/dev/null 2>&1 || true
    start_webui
  fi
  # Only when the gateway itself is answering: if its API port is down, the gateway
  # branch above already owns bringing it back, and restarting from here too would
  # start the shared gateway twice.
  if ! healthy_webapp && healthy "\$API_SERVER_PORT" && ! took_cooldown webapp; then
    if healthy_webapp_backend; then
      # Only the front died: the listener answers on its internal port, and restarting
      # the gateway would drop every session the webapp holds for no reason.
      pkill -f "hermes-webapp-front[.]mjs" >/dev/null 2>&1 || true
      start_webapp_front
    else
      restart_gateway_for_webapp
    fi
  fi
  # The proxy answers /health only by forwarding upstream, so judge it by process.
  if [ -f "\$PROXY_SCRIPT" ] && ! pgrep -f "node \$PROXY_SCRIPT" >/dev/null 2>&1 \
    && ! took_cooldown proxy; then
    start_proxy
  fi
}

case "\$*" in
  --supervise)
    while :; do
      run_checks
      sleep "\$SUPERVISE_INTERVAL_SECONDS"
    done
    ;;
esac

run_checks
WDSH
chmod 700 "$HERMES_WATCHDOG_SCRIPT"

if command -v crontab >/dev/null 2>&1; then
  { crontab -l 2>/dev/null | grep -vF "hermes-webui-watchdog.sh"
    printf '* * * * * %s >>/tmp/hermes-webui-watchdog.log 2>&1\n' "$HERMES_WATCHDOG_SCRIPT"; } | crontab - \
    || echo "cron entry not installed; the supervise loop covers this workspace" >&2
fi

if ! pgrep -f "hermes-webui-watchdog.sh --supervise" >/dev/null 2>&1; then
  setsid nohup "$HERMES_WATCHDOG_SCRIPT" --supervise >>/tmp/hermes-webui-watchdog.log 2>&1 < /dev/null &
fi
SH

    chmod 700 "$HERMES_BOOTSTRAP_SCRIPT"
    if [ -f "$HERMES_BOOTSTRAP_PID_FILE" ]; then
      existing_pid=$(cat "$HERMES_BOOTSTRAP_PID_FILE" 2>/dev/null || true)
      if [ -n "$existing_pid" ] && kill -0 "$existing_pid" >/dev/null 2>&1; then
        exit 0
      fi
    fi
    nohup sh "$HERMES_BOOTSTRAP_SCRIPT" >/tmp/hermes-bootstrap.log 2>&1 &
    printf '%s\n' "$!" > "$HERMES_BOOTSTRAP_PID_FILE"
  STARTUP

  startup_script_b64gz = base64gzip(trimspace(local.startup_body))
}
