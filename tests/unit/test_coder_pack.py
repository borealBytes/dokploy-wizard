# mypy: ignore-errors
# ruff: noqa: E501
# pyright: reportMissingImports=false

from __future__ import annotations

import dataclasses
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import dokploy_wizard.dokploy.coder as coder_module
from dokploy_wizard.core.models import SharedPostgresAllocation
from dokploy_wizard.dokploy.coder import DokployCoderApi, DokployCoderBackend, _render_compose_file
from dokploy_wizard.litellm.admin import WORKSPACE_KEY_DENY_MODEL, WORKSPACE_KEY_GRANTED_MODELS
from dokploy_wizard.packs.coder import build_coder_ledger, reconcile_coder
from dokploy_wizard.packs.coder.models import CoderResourceRecord
from dokploy_wizard.state import (
    AppliedStateCheckpoint,
    ComposeArtifactHashState,
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
    resolve_desired_state,
    write_applied_checkpoint,
    write_casdoor_clients,
)
from dokploy_wizard.state.models import CasdoorClientRecord, CasdoorClientsDocument

from .fake_dokploy import FakeDokployApiClient


def _expected_coder_fallback_models_json() -> str:
    return coder_module._litellm_workspace_fallback_models_json(
        default_alias="opencode-go/deepseek-v4.1-flash"
    )


def _expected_coder_fallback_models_json_escaped() -> str:
    return coder_module._shell_double_quote_escape(_expected_coder_fallback_models_json())


@pytest.fixture(autouse=True)
def identity_timer(monkeypatch: pytest.MonkeyPatch):
    """Keep the host systemd timer out of coder-apply tests by default.

    The installer writes /etc/systemd/system and shells out to systemctl, so
    asserting on apply notes must not depend on who runs the suite. Timer
    tests take the fixture value (the real installer) and drive it against a
    tmp state dir themselves.
    """
    real = coder_module._install_identity_timer
    monkeypatch.setattr(coder_module, "_install_identity_timer", lambda **kwargs: ([], False))
    return real


def test_coder_litellm_fallback_models_json_is_minimal_default_alias() -> None:
    aliases = json.loads(_expected_coder_fallback_models_json())

    # The workspace fetches the full live model set from /v1/models at boot; the
    # baked fallback is only the always-present default alias route. Stale
    # hardcoded samples (e.g. retired openrouter free slugs) must not reappear.
    assert aliases == ["opencode-go/deepseek-v4.1-flash"]
    assert "deepseek-v4.1-flash" not in aliases
    assert "minimax/minimax-m2.5:free" not in aliases
    assert "opencode-go/minimax-m2.7" not in aliases
    assert "opencode-go/*" not in aliases


def test_consolidated_default_template_is_the_workspace_default() -> None:
    # The default is the Hermes Desktop clone: the same consolidated surface (VS Code,
    # OpenCode, Pi, the community WebUI) plus the official webapp tile. The predecessor
    # is still pushed, because workspaces built from it must keep receiving versions
    # rather than freezing on the one they were created with.
    assert coder_module._default_template_name() == "ubuntu-vscode-hermes-desktop"
    assert coder_module._default_template_dir().name == "default-ubuntu-vscode-hermes-desktop"
    assert coder_module._default_template_dir().is_dir()
    # Post-collapse the default is the only required template; its retired
    # predecessors are retirement targets, not push targets.
    assert coder_module._required_template_names() == (coder_module._default_template_name(),)
    assert "ubuntu-vscode" in coder_module._retired_template_names()
    assert "ubuntu-vscode-opencode-hermes-pi" in coder_module._retired_template_names()
    for retired_dir in (
        "default-ubuntu-code-server",
        "default-ubuntu-code-server-opencode-web",
        "default-ubuntu-code-server-hermes",
        "default-ubuntu-code-server-kdense-byok",
        "default-ubuntu-vscode-opencode-hermes-pi",
    ):
        assert not Path(f"templates/coder/{retired_dir}").exists()


def test_consolidated_template_apps_are_desktop_server_opencode_hermes_terminal() -> None:
    template = Path(
        "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    ).read_text(encoding="utf-8")

    # VS Code browser + terminal + desktop come from the official code-server module.
    assert 'source   = "registry.coder.com/coder/code-server/coder"' in template
    assert 'slug         = "opencode"' in template
    assert 'slug         = "hermes-webui"' not in template
    # Measured on the box: the agent starts the script via one bash argv, so
    # Linux MAX_ARG_STRLEN (128KiB per argument) caps the raw size — a boot
    # that exceeds it dies at fork/exec ("argument list too long") before any
    # line runs. The script therefore rides base64gzip-compressed via stdin,
    # with the body in a statement-level local (terraform 1.17.2 rejects a
    # heredoc nested inside string interpolation — box-measured parse failure).
    assert 'startup_script = "echo ${local.startup_script_b64gz} | base64 -d | gzip -d | bash"' in template
    assert "startup_body = <<-STARTUP" in template
    assert "base64gzip(trimspace(local.startup_body))" in template
    assert '} | base64 -d | gzip -d | bash"' in template
    # ADR 0019 addendum 2026-12-10: the community WebUI tile is deleted, the
    # Desktop webapp tile is the browser door. The 8787/8788 runtime lane
    # stays up (the watchdog also guards the gateway for the webapp) and is
    # slated for full retirement separately.
    # Classic webui only: no ekko webui, no hermes dashboard surface anywhere.
    # Judged on executable lines only: the header comment names the dashboard to
    # say this is not it, and a guard that bans the words would ban the explanation.
    code = "\n".join(line for line in template.splitlines() if not line.lstrip().startswith("#"))
    assert 'slug         = "hermes-web-ui"' not in code
    assert 'slug         = "hermes-dashboard"' not in code
    assert "npm install -g hermes-web-ui" not in code
    assert "hermes dashboard" not in code



@dataclass
class FakeCoderBackend:
    existing_service: CoderResourceRecord | None = None
    existing_data: CoderResourceRecord | None = None
    health_ok: bool = True
    health_results: list[bool] | None = None
    ensure_calls: int = 0
    # Protocol member the lifecycle engine harvests after the coder apply;
    # this fake installs no host units.
    apply_time_owned_resources: tuple[OwnedResource, ...] = ()

    def get_service(self, resource_id: str) -> CoderResourceRecord | None:
        if self.existing_service is not None and self.existing_service.resource_id == resource_id:
            return self.existing_service
        return None

    def find_service_by_name(self, resource_name: str) -> CoderResourceRecord | None:
        if (
            self.existing_service is not None
            and self.existing_service.resource_name == resource_name
        ):
            return self.existing_service
        return None

    def create_service(self, **kwargs: object) -> CoderResourceRecord:
        resource_name = str(kwargs["resource_name"])
        self.existing_service = CoderResourceRecord(
            resource_id="coder-service-1",
            resource_name=resource_name,
        )
        return self.existing_service

    def update_service(self, **kwargs: object) -> CoderResourceRecord:
        return self.create_service(**kwargs)

    def get_persistent_data(self, resource_id: str) -> CoderResourceRecord | None:
        if self.existing_data is not None and self.existing_data.resource_id == resource_id:
            return self.existing_data
        return None

    def find_persistent_data_by_name(self, resource_name: str) -> CoderResourceRecord | None:
        if self.existing_data is not None and self.existing_data.resource_name == resource_name:
            return self.existing_data
        return None

    def create_persistent_data(self, resource_name: str) -> CoderResourceRecord:
        self.existing_data = CoderResourceRecord(
            resource_id="coder-data-1", resource_name=resource_name
        )
        return self.existing_data

    def check_health(self, *, service: CoderResourceRecord, url: str) -> bool:
        del service, url
        if self.health_results is not None:
            if self.health_results:
                return self.health_results.pop(0)
            return self.health_ok
        return self.health_ok

    def ensure_application_ready(self) -> tuple[str, ...]:
        self.ensure_calls += 1
        return ()


@dataclass



class FakeCoderApi:
    last_create_compose_file: str | None = None
    update_files: list[str] = field(default_factory=list)

    def list_projects(self):
        return ()

    def create_project(self, *, name: str, description: str | None, env: str | None):
        class Created:
            project_id = "project-1"
            environment_id = "env-1"

        return Created()

    def create_compose(self, *, name: str, environment_id: str, compose_file: str, app_name: str):
        del name, environment_id, app_name
        self.last_create_compose_file = compose_file

        class Compose:
            compose_id = "compose-1"

        return Compose()

    def update_compose(self, *, compose_id: str, compose_file: str | None = None, env: str | None = None):
        del compose_id, env
        if compose_file is not None:
            self.last_create_compose_file = compose_file
            self.update_files.append(compose_file)

        class Compose:
            compose_id = "compose-1"

        return Compose()

    def deploy_compose(self, *, compose_id: str, title: str | None, description: str | None):
        del compose_id, title, description

        class Deploy:
            success = True
            message = "ok"

        return Deploy()


def test_consolidated_template_serves_opencode_web_and_classic_hermes_with_cors_origin() -> None:
    template = Path(
        "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    ).read_text(encoding="utf-8")

    # ADR 0019 + 2026-12-10 addenda: opencode serve enforces a server
    # password (v2.5.1: always Basic; unset env mints one per boot), so the
    # tile rides a loopback auth-front instead. serve binds 4097 with a
    # persisted urandom machine secret (a 0600 env file inside the workspace
    # volume — never a baked operator credential); the Node front on
    # $OPENCODE_WEB_PORT injects it on every request, keeping the click-through
    # doctrine (Coder session = the only human-facing gate).
    assert 'opencode serve --hostname 127.0.0.1 --port "$OPENCODE_SERVE_PORT"' in template
    assert "opencode-auth-front.cjs" in template
    assert "opencode-auth-shim.py" in template  # f19 migration still pkills the retired shim
    # 2026-12-10 box lesson: opencode web's service worker cached the old
    # frontend across redeploys (phone saw "can't reach server backend"
    # until Ctrl+Shift+R). The front rewrites the response head on the
    # document/SW/manifest scope to force revalidation.
    assert "Cache-Control: no-cache" in template
    assert 'const NOCACHE = new Set(["/", "/index.html", "/sw.js", "/manifest.webmanifest"]);' in template
    # 2026-12-12 (ADR 0019 addendum): the composer's Plan/Build switcher is a
    # browser-local toggle that defaults to hidden, so the front seeds it for
    # any browser with NO saved preference — the document head loads it
    # before the app boots, and a human's explicit toggle always wins.
    assert 'localStorage.getItem("settings.v3")' in template
    assert "showCustomAgents" in template
    # v7: opencode's CSP (script-src 'self', no unsafe-inline) blocks inline
    # seeds entirely — the seed is a same-origin file the front serves itself.
    assert '/dw-seed.js' in template
    assert "auth-front v7 up on" in template
    assert "!/^\\s*(cache-control|content-length|transfer-encoding):/i.test(l)" in template
    assert "!/^\\s*accept-encoding:/i.test(l)" in template
    assert "/tmp/.opencode-front-hash" in template
    assert "WANT_HASH" in template and "RUN_HASH" in template
    assert "/home/coder/.config/dokploy/opencode-web.env" in template
    assert "OPENCODE_SERVER_PASSWORD" in template
    assert "opencode-server-password" not in template
    assert "__DOKPLOY_WIZARD_OPENCODE_SERVER_PASSWORD__" not in template
    # ADR 0019 click-through covers the webapp too: its basic-auth pair is a
    # per-workspace machine secret (issuer-derived when the issuer rides the
    # bake, urandom otherwise), never a baked human password.
    assert "hermes-webapp-machine-secret" in template
    # The marker survives at exactly ONE site: the case pattern that
    # recognizes a stale baked value sitting in an old volume's .env.
    assert template.count("__DOKPLOY_WIZARD_HERMES_WEBAPP_PASSWORD__") == 1
    # ADR 0019 doctrine + toggle: passwordless sudo is stated, the typed
    # variant is the default-OFF opt-in, and the drop-in sorts AFTER the base
    # image's `nopasswd` file (last match wins — measured sudoers ordering).
    assert "/etc/sudoers.d/zz-dokploy-wizard-sudo" in template
    assert '"__DOKPLOY_WIZARD_WORKSPACE_SUDO_PASSWORD__"' in template
    assert '"__DOKPLOY_WIZARD_SUDO_PASSWORD__"' in template
    # ADR 0019 toolchain: gh, tea, and wrangler install idempotently (commit J
    # bakes them); failures are notes, never a dead boot.
    for tool in ("command -v gh", "command -v tea", "command -v wrangler"):
        assert tool in template
    # opencode serve v2 has no base-path support: the app must ride the coder
    # wildcard host at an origin root, never behind a mounted-path proxy.
    assert "subdomain    = true" in template
    assert "/tmp/opencode-mounted-proxy.mjs" not in template
    assert "OPENCODE_PROXY_PORT" not in template
    # The CSRF gate must trust the public Coder origin or POSTs 403 silently.
    assert 'export HERMES_PUBLIC_ORIGIN="__DOKPLOY_WIZARD_CODER_PUBLIC_ORIGIN__"' in template
    assert 'HERMES_WEBUI_ALLOWED_ORIGINS="$HERMES_PUBLIC_ORIGIN"' in template
    assert "HERMES_WEBUI_TRUST_FORWARDED_HOST=1" in template


def test_consolidated_template_picker_advertises_per_model_costs() -> None:
    template = Path(
        "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    ).read_text(encoding="utf-8")

    # Pickers price models from models.dev (dollars per million tokens, the
    # unit opencode's UI bills in). Flat sync/<provider>-<model> aliases carry
    # their price in the gateway's own /v1/models model_info, so the registry
    # prefix map only needs passthrough aliases; ":free" aliases are always
    # priced at zero and shown as "(free)".
    assert 'MODELS_DEV_URL = "https://models.dev/api.json"' in template
    assert 'fetched_model_costs.get(alias)' in template
    assert '"input_cost_per_token"' in template
    assert '"sync/nvidia/": "nvidia",' not in template
    assert '"opencode-go/": "opencode-go",' in template
    assert 'if alias.endswith(":free"):' in template
    # "$${" is Terraform's escape for a literal "${": this script sits in a
    # TF heredoc that would otherwise interpolate the f-string braces.
    assert "(in:$${_fmt_price(cost['input'])}/out:$${_fmt_price(cost['output'])})" in template
    assert '"models": _priced_models(),' in template
    assert '"models": [_pi_model_entry(model_id) for model_id in model_ids],' in template
    # models.dev (Cloudflare) rejects the default Python-urllib agent, so the
    # refresher must identify itself, and the registry must be cached daily
    # so the daemon's twice-daily pass does not refetch the whole catalog.
    assert '"User-Agent": "dokploy-wizard/model-refresh"' in template
    assert "MODELS_DEV_CACHE" in template
    # Steady-state picker refresh is twice-daily; failed refreshes retry on a
    # 5-minute heal-loop instead of idling until the next cadence pass.
    assert "time.sleep(43200)" in template
    assert "time.sleep(300 if refresh_rc else 43200)" in template
    assert "raise SystemExit(0 if fetched_model_ids else 3)" in template


def test_consolidated_template_refresher_avoids_terraform_interpolations() -> None:
    template = Path(
        "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    ).read_text(encoding="utf-8")

    match = re.search(
        r"cat > /home/coder/\.local/share/dokploy/model-refresh\.py <<'PY'\n(.*?)\nPY\n",
        template,
        re.S,
    )
    assert match is not None
    # Terraform interpolates dollar-brace expressions inside the surrounding
    # heredoc even when the inner shell heredoc is quoted, so every literal
    # interpolation in the script must use the double-dollar escape or
    # 'coder templates push' dies at terraform init.
    script = match.group(1).replace("$${", "")
    assert "${" not in script
    assert "%{" not in script
    # The model refresher daemon must also be (re)started by the workspace
    # bootstrap supervisor, with a visible log: envd-killed background children
    # silently dropped the boot-only daemon on the consolidated template.
    bootstrap_section = template.split("HERMES_BOOTSTRAP_SCRIPT=", 1)[1]
    assert "model-refresh.py --daemon >>/tmp/model-refresh-daemon.log" in bootstrap_section


def test_copilot_byok_contract_documents_official_chat_only_scope() -> None:
    contract = coder_module._copilot_byok_contract()

    assert contract["setting"] == "github.copilot.chat.customOAIModels"
    assert contract["provider_label"] == "Dokploy LiteLLM"
    assert contract["scope"] == "chat-and-agents-only"
    assert "inline completions" in contract["limitation"]
    assert "code.visualstudio.com/docs/copilot/customization/language-models" in contract["reference"]


def test_copilot_byok_settings_json_contains_litellm_models() -> None:
    settings = json.loads(
        coder_module._copilot_byok_settings_json(
            base_url="http://wizard-stack-shared-litellm:4000",
            api_key="fake-litellm-key",
            default_alias="local-model.internal/unsloth-active",
            fallback_models_json=_expected_coder_fallback_models_json(),
        )
    )

    custom_models = settings["github.copilot.chat.customOAIModels"]
    assert "local-model.internal/unsloth-active" in custom_models
    assert "opencode-go/deepseek-v4.1-flash" in custom_models
    default_model = custom_models["local-model.internal/unsloth-active"]
    assert default_model["name"] == "Dokploy LiteLLM: local-model.internal/unsloth-active"
    assert default_model["url"] == "http://wizard-stack-shared-litellm:4000/v1"
    assert default_model["apiKey"] == "fake-litellm-key"
    assert default_model["requiresAPIKey"] is True
    assert default_model["toolCalling"] is True
    assert default_model["vision"] is False
    assert default_model["thinking"] is False
    assert "sk-" not in json.dumps(settings)
    assert "ghp_" not in json.dumps(settings)


def test_copilot_byok_compatibility_probe_is_secret_safe() -> None:
    probe = coder_module._copilot_byok_compatibility_probe()

    assert "official-byok-supported" in probe
    assert "github.copilot.chat.customOAIModels" in probe
    assert "chat-and-agents-only" in probe
    assert "secret" in probe.lower()
    assert "sk-" not in probe
    assert "ghp_" not in probe


def test_coder_live_template_update_command_bundle_is_non_destructive_and_redacted() -> None:
    bundle = "\n".join(coder_module._coder_live_template_update_command_bundle())

    assert "inspect-state" in bundle
    assert "focused-coder-template-reseed" in bundle
    assert "ensure_application_ready" in bundle
    assert "github.copilot.chat.customOAIModels" in bundle
    assert "<redacted" in bundle
    assert "uninstall" not in bundle
    assert "destroy-data" not in bundle
    assert "reinstall" not in bundle.lower()
    assert "sk-" not in bundle
    assert "ghp_" not in bundle


def test_coder_state_gap_diagnosis_requires_focused_reseed_when_checkpoint_incomplete() -> None:
    diagnosis = coder_module._coder_state_gap_diagnosis(("desired-state.json", "raw-input.json"))

    assert "state-incomplete" in diagnosis
    assert "focused-coder-template-reseed-required" in diagnosis
    assert "applied-state.json" in diagnosis
    assert "ownership-ledger.json" in diagnosis
    assert "do-not-reinstall" in diagnosis


def _assert_template_preseeds_copilot_byok(template: str) -> None:
    assert "github.copilot.chat.customOAIModels" in template
    assert "Official Copilot BYOK is intentionally chat/agent-only" in template
    assert "/home/coder/.local/share/code-server/User/settings.json" in template
    assert "/home/coder/.config/code-server/User/settings.json" in template
    assert "Dokploy LiteLLM: {model_id}" in template
    assert '"toolCalling": True' in template
    assert '"vision": False' in template
    assert '"thinking": False' in template
    assert "vivswan.litellm-vscode-chat" not in template
    assert "calgan.oai-provider" not in template
    assert "openai-compat-provider.providers" not in template


_TEMPLATE_DIRS_WITH_PI_AND_OPENCODE = (
    "default-ubuntu-vscode-hermes-desktop",
)


@pytest.mark.parametrize("template_dir", _TEMPLATE_DIRS_WITH_PI_AND_OPENCODE)
def test_every_template_installs_pi_and_opencode_and_preseeds_litellm(template_dir: str) -> None:
    template = Path(f"templates/coder/{template_dir}/main.tf").read_text(encoding="utf-8")

    assert "curl -fsSL https://opencode.ai/v2/install" in template
    # 2026-12-10 (f16/f17): the installer must be VERSION-pinned and the default
    # model must carry the provider prefix, or fresh boots drift the UI and
    # the composer renders with no model pill (see ADR 0019 addendum). The pin
    # tracks the operator-laptop release whose landing composer shows the
    # model/agent pills; the auth front must OVERRIDE client Authorization,
    # never pass it through, or a stale browser password wedges the app on 401s.
    assert 'opencode_version = "2.2.5"' in template
    # f17b: the pin only works if the env rides the bash end of the pipe.
    assert "curl -fsSL https://opencode.ai/v2/install | OPENCODE_INSTALL_DIR=/usr/local/bin VERSION=${local.opencode_version} bash" in template
    assert "OPENCODE_INSTALL_DIR=/usr/local/bin VERSION=${local.opencode_version} curl" not in template
    assert '"model": f"litellm/{default_model}"' in template
    # f19: the front pushes the prebuilt Authorization line exactly once (the
    # double-prefixed variant 401s the API realm and brings back the pairing
    # screen), and hands fresh browsers the token redirect instead of pairing.
    assert 'lines.push(AUTH, "Connection: close");' in template
    assert '"Authorization: " + AUTH' not in template
    assert 'seen_auth' not in template
    assert "auth_token=" in template
    assert 'encodeURIComponent(JSON.stringify("opencode:" + env.OPENCODE_SERVER_PASSWORD))' in template
    # The Basic password must be reused across boots once persisted.
    assert 'OPENCODE_WEB_PASSWORD="$(sed -n' in template
    assert 'if [ -z "$OPENCODE_WEB_PASSWORD" ]' in template
    # f17: the home-volume fallback may not clobber the pinned install.
    assert 'if ! command -v opencode >/dev/null 2>&1 && [ -x /home/coder/.opencode/bin/opencode ]; then' in template
    assert "pnpm add -g @earendil-works/pi-coding-agent" in template
    assert "command -v pi" in template
    assert "pi --version" in template
    assert 'Path("/home/coder/.config/opencode/opencode.json").write_text(' in template
    assert 'Path("/home/coder/.pi/agent/models.json").write_text(' in template
    assert '"npm": "@ai-sdk/openai-compatible"' in template
    assert '"api": "openai-completions"' in template
    assert "DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON" in template
    # Every template persists a self-contained refresher and a background daemon
    # so the model picker tracks the live gateway, not just boot time.
    assert "cat > /home/coder/.config/dokploy/model-refresh.env <<ENVEOF" in template
    assert "cat > /home/coder/.local/share/dokploy/model-refresh.py <<'PY'" in template
    assert "def setting(name: str, default: str" in template
    assert 'if "--daemon" in sys.argv[1:]' in template
    assert "model-refresh.py --daemon" in template
    assert "def _restore_inner_quotes" in template
    # The fallback reader must reject valid-but-not-list JSON (a quote-mangled
    # payload parses as a bare string and used to leak single-char models).
    assert "def _parse_fallback_models" in template





def test_render_coder_compose_includes_root_and_wildcard_routes() -> None:
    rendered = _render_compose_file(
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
    )
    compose = rendered.compose_file

    assert 'CODER_ACCESS_URL: "https://coder.example.com/"' in compose
    assert 'CODER_WILDCARD_ACCESS_URL: "*.coder.example.com"' in compose
    assert (
        'CODER_PG_CONNECTION_URL: "${CODER_PG_CONNECTION_URL:?CODER_PG_CONNECTION_URL is required}"'
        in compose
    )
    assert rendered.env_specs[0].value == "postgres://wizard_stack_coder:change-me@wizard-stack-shared-postgres:5432/wizard_stack_coder?sslmode=disable"
    assert 'CODER_PROXY_TRUSTED_HEADERS: "X-Forwarded-For"' in compose
    assert 'CODER_PROXY_TRUSTED_ORIGINS: "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"' in compose
    assert "CODER_REDIRECT_TO_ACCESS_URL:" not in compose
    assert '    user: "0:0"' in compose
    assert "      - /var/run/docker.sock:/var/run/docker.sock" in compose
    assert 'traefik.http.routers.wizard-stack-coder.rule: "Host(`coder.example.com`)"' in compose
    assert (
        'traefik.http.routers.wizard-stack-coder.middlewares: "wizard-stack-coder-forwarded-https,wizard-stack-coder-forwarded-host"'
        in compose
    )
    assert (
        'traefik.http.routers.wizard-stack-coder-wildcard.rule: "Host(`*.coder.example.com`)"'
        in compose
    )
    # ADR 0029: HTTP-01 per workspace host via the {name} capture — the
    # resolver label is what mints the certificate (no wildcard, no token).
    assert (
        'traefik.http.routers.wizard-stack-coder-wildcard.tls.certresolver: letsencrypt'
        in compose
    )
    assert (
        'traefik.http.routers.wizard-stack-coder-wildcard.middlewares: "wizard-stack-coder-forwarded-https"'
        in compose
    )
    assert (
        'traefik.http.middlewares.wizard-stack-coder-forwarded-https.headers.customrequestheaders.X-Forwarded-Proto: "https"'
        in compose
    )
    assert (
        'traefik.http.middlewares.wizard-stack-coder-forwarded-host.headers.customrequestheaders.X-Forwarded-Host: "coder.example.com"'
        in compose
    )
    assert (
        'traefik.http.middlewares.wizard-stack-coder-forwarded-https.headers.customrequestheaders.X-Forwarded-Port: "443"'
        in compose
    )
    assert 'traefik.http.services.wizard-stack-coder.loadbalancer.server.port: "3000"' in compose
    assert "traefik.hz" not in compose
    assert compose.count("traefik.http.routers.wizard-stack-coder.rule:") == 1
    assert compose.count("traefik.http.routers.wizard-stack-coder-wildcard.rule:") == 1
    assert compose.count("traefik.http.routers.wizard-stack-coder-wildcard.middlewares:") == 1
    assert compose.count("traefik.http.routers.wizard-stack-coder-wildcard.tls:") == 1
    assert (
        compose.count(
            "traefik.http.middlewares.wizard-stack-coder-forwarded-https.headers.customrequestheaders.X-Forwarded-Proto: \"https\""
        )
        == 1
    )
    assert (
        compose.count(
            "traefik.http.middlewares.wizard-stack-coder-forwarded-host.headers.customrequestheaders.X-Forwarded-Host: \"coder.example.com\""
        )
        == 1
    )
    # ADR 0020 rung F: no casdoor values means NO OIDC lines at all — the
    # local-only render is byte-for-byte the pre-identity-provider compose.
    assert "CODER_OIDC" not in compose
    assert len(rendered.env_specs) == 1


def _render_coder_compose(**overrides: object) -> Any:
    kwargs: dict[str, object] = {
        "stack_name": "wizard-stack",
        "hostname": "coder.example.com",
        "wildcard_hostname": "*.coder.example.com",
        "postgres_service_name": "wizard-stack-shared-postgres",
        "postgres": SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
    }
    kwargs.update(overrides)
    return _render_compose_file(**kwargs)


def _coder_oidc_values() -> dict[str, str]:
    return {
        "CODER_OIDC_ISSUER_URL": "https://auth.example.com",
        "CODER_OIDC_EMAIL_DOMAIN": "example.com",
        "CODER_OIDC_CLIENT_ID": "casdoor-client-id",
        "CODER_OIDC_CLIENT_SECRET": "casdoor-client-secret",
        "CODER_OIDC_SCOPES": "openid,profile,email",
        "CODER_OIDC_SIGN_IN_TEXT": "Sign in with Casdoor",
    }


def test_render_coder_compose_bakes_the_casdoor_oidc_block() -> None:
    # ADR 0020 rung F: with the seed-issued client in hand the surface offers
    # "Sign in with Casdoor" — public lines literal, the client pair behind
    # required placeholders with coder-owned env specs (rung C eviction
    # doctrine), exactly like CODER_PG_CONNECTION_URL.
    rendered = _render_coder_compose(oidc_values=_coder_oidc_values())
    compose = rendered.compose_file

    assert 'CODER_OIDC_ISSUER_URL: "https://auth.example.com"' in compose
    assert 'CODER_OIDC_EMAIL_DOMAIN: "example.com"' in compose
    assert 'CODER_OIDC_SCOPES: "openid,profile,email"' in compose
    assert 'CODER_OIDC_SIGN_IN_TEXT: "Sign in with Casdoor"' in compose
    assert (
        'CODER_OIDC_CLIENT_ID: "${CODER_OIDC_CLIENT_ID:?CODER_OIDC_CLIENT_ID is required}"'
        in compose
    )
    assert (
        'CODER_OIDC_CLIENT_SECRET: '
        '"${CODER_OIDC_CLIENT_SECRET:?CODER_OIDC_CLIENT_SECRET is required}"' in compose
    )
    # Secrets never appear as raw compose scalars...
    assert "casdoor-client-id" not in compose
    assert "casdoor-client-secret" not in compose
    # ...and the pair carries through Dokploy env specs on the coder service.
    specs = {spec.name: spec for spec in rendered.env_specs}
    assert list(specs) == [
        "CODER_PG_CONNECTION_URL",
        "CODER_OIDC_CLIENT_ID",
        "CODER_OIDC_CLIENT_SECRET",
    ]
    assert specs["CODER_OIDC_CLIENT_ID"].value == "casdoor-client-id"
    assert specs["CODER_OIDC_CLIENT_SECRET"].value == "casdoor-client-secret"
    for name in ("CODER_OIDC_CLIENT_ID", "CODER_OIDC_CLIENT_SECRET"):
        assert specs[name].owner == "coder"
        assert specs[name].sensitive is True
        assert specs[name].target_services == ("wizard-stack-coder",)
        assert specs[name].source == f"casdoor-client-{name.lower()}"
    # Local password auth STAYS: the break-glass anchor is never disabled,
    # and email-verified trust is the box first-measure, not a guess.
    assert "CODER_DISABLE_PASSWORD_AUTH" not in compose
    assert "CODER_OIDC_IGNORE_EMAIL_VERIFIED" not in compose
    # An explicit empty map is the same render as no map at all.
    assert _render_coder_compose(oidc_values={}).compose_file == _render_coder_compose().compose_file


def test_coder_backend_rereads_the_seed_document_mid_pass(tmp_path: Path) -> None:
    # Fresh installs build every backend before the shared-core phase seeds,
    # so an empty build-time map must be re-read from state at render time —
    # same mid-pass convergence the FileX/Gitea provisioner documents ship.
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        casdoor_hostname="auth.example.com",
        root_domain="example.com",
        state_dir=tmp_path,
        client=cast(DokployCoderApi, object()),
    )

    assert backend._federated_oidc_values() == {}
    write_casdoor_clients(
        tmp_path,
        CasdoorClientsDocument(
            format_version=1,
            updated_at="2026-12-09T00:00:00+00:00",
            clients=(
                CasdoorClientRecord(
                    surface="coder",
                    app_name="app-coder",
                    client_id="cid",
                    client_secret="csecret",
                    redirect_uris=("https://coder.example.com/api/v2/users/oidc/callback",),
                ),
            ),
        ),
    )

    assert backend._federated_oidc_values() == {
        **_coder_oidc_values(),
        "CODER_OIDC_CLIENT_ID": "cid",
        "CODER_OIDC_CLIENT_SECRET": "csecret",
    }


def test_coder_backend_stays_local_when_casdoor_is_not_planned(tmp_path: Path) -> None:
    # The opt-out gate lives in the plan, not the document: even with issued
    # clients on disk, a box without the casdoor plan renders local-only.
    write_casdoor_clients(
        tmp_path,
        CasdoorClientsDocument(
            format_version=1,
            updated_at="2026-12-09T00:00:00+00:00",
            clients=(
                CasdoorClientRecord(
                    surface="coder",
                    app_name="app-coder",
                    client_id="cid",
                    client_secret="csecret",
                    redirect_uris=(),
                ),
            ),
        ),
    )
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        state_dir=tmp_path,
        client=cast(DokployCoderApi, object()),
    )

    assert backend._federated_oidc_values() == {}




def test_required_template_names_cover_only_remaining_templates() -> None:
    assert coder_module._required_template_names() == (
        coder_module._default_template_name(),
    )
    # The collapse: exactly one seeded template; the workspace default is it.
    assert coder_module._required_template_names() == (
        coder_module._default_hermes_desktop_template_name(),
    )


def test_retired_template_names_cover_removed_templates() -> None:
    assert coder_module._retired_template_names() == (
        "ubuntu-vscode-openwork",
        "ubuntu-vscode-pi-web",
        "ubuntu-vscode-hermes",
        "ubuntu-vscode",
        "ubuntu-vscode-opencode-web",
        "ubuntu-vscode-kdense-byok",
        "ubuntu-vscode-opencode-hermes-pi",
    )
    assert set(coder_module._retired_template_names()).isdisjoint(
        coder_module._required_template_names()
    )


def test_tile_secrets_are_machine_held_and_the_stale_bake_self_heals() -> None:
    # ADR 0019: the serve-password block is gone (its file, export, and marker
    # with it). The webapp basic-auth pair comes from a 0600 machine-secret
    # file; a pre-0019 volume's value is ADOPTED into the file exactly once —
    # unless it is the stale literal marker, which a never-replaced token
    # produced on old builds (that lesson stays, moved from the deleted opencode
    # block to the one password that still has a stored value).
    template = Path(
        "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    ).read_text(encoding="utf-8")
    assert "$OPENCODE_SERVER_PW_FILE" not in template
    assert "chmod 600 \"$HERMES_WEBAPP_SECRET_FILE\"" in template
    # The marker case pattern refuses adoption; anything else real is adopted.
    assert "'__DOKPLOY_WIZARD_HERMES_WEBAPP_PASSWORD__') ;; "in template.replace("\n", " ")
    # No issuer on the bake means the first boot draws its own secret.
    assert "head -c 24 /dev/urandom" in template
    # Issuer present means the same derivation trick as the LiteLLM mint.
    assert "$DOKPLOY_WIZARD_LITELLM_ISSUER_KEY:$" in template.replace("KEY:", "KEY:$")
    assert "-webapp\" | sha256sum | cut -c1-40" in template


def test_hermes_desktop_template_drives_commands_the_cli_actually_ships() -> None:
    # An earlier version of this block drove `hermes webapp` with `webapp.*` config
    # keys. Neither exists on the installed CLI (v0.22.5): it answered
    # "'webapp' is not a `hermes` command" and stored the keys with a warning that it
    # "may not read" them — which it does not. Everything asserted here was read off
    # the box: --help, the plugin's own error text, and the served endpoints.
    template = Path(
        "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    ).read_text(encoding="utf-8")

    # The artifact is the Desktop renderer the gateway hosts in a browser, not the
    # dashboard bundle. These two dists are different builds of different apps, and
    # serving the wrong one is the exact regression this guard exists for: it looks
    # healthy, signs in fine, and renders the old UI.
    # Judged on executable lines only: the comments name the dashboard bundle to say
    # this is not it, and a guard that bans the words would ban the explanation.
    code = "\n".join(line for line in template.splitlines() if not line.lstrip().startswith("#"))
    assert "hermes webapp --build-only" in template
    assert "apps/desktop/dist-webapp" in template
    assert "hermes_cli/web_dist" not in code
    assert "npm run build" not in code

    # Turned on through the gateway's own config surface, which it reads only at start.
    assert "hermes config set webapp.enabled true" in template
    assert "hermes config set webapp.host 127.0.0.1" in template
    assert 'hermes config set webapp.port "$HERMES_WEBAPP_INTERNAL_PORT"' in template
    # public_url must stay EMPTY. This is the whole "no second sign-in" contract, and
    # it was paid for twice on the live box: upstream's webapp listener engages the
    # auth gate whenever webapp.public_url names a host (gateway/run_api.py — the
    # desktop-loopback exemption never runs for it), and the credential that gate
    # wants is the one-use link from `hermes webapp`, which a tile click cannot
    # chase. Both public-URL designs regressed the tile; this line is where they die.
    assert 'hermes config set webapp.public_url ""' in template
    assert 'webapp.public_url "$HERMES' not in template
    assert "hermes_wildcard_suffix" not in template
    # The tile port belongs to a stateless loopback front, because the webapp validates
    # Host (HTTP middleware) and Host+Origin (WebSocket boundary) against its loopback
    # bind while auth is off. The front's job is exactly those rewrites; anything with
    # credentials or cookies in it here means the sign-in is creeping back.
    assert 'export HERMES_WEBAPP_INTERNAL_PORT="$${HERMES_WEBAPP_INTERNAL_PORT:-9121}"' in template
    assert "hermes-webapp-front.mjs" in template
    assert 'server.on("upgrade"' in template
    assert "delete headers.origin;" in template
    assert "host: BACKEND_HOST" in template
    assert 'PROXY_PORT="$HERMES_WEBAPP_PORT"' in template
    assert "no sign-in of its own" in template
    assert "sign in as '" not in code
    # The HTTP 200 that proves the boundary is happy is NOT the app opening: the
    # Desktop bundle refuses to boot without its sessionStorage credential (the
    # WEBAPP_LAUNCH_REQUIRED card), which a curl-only check cannot see. The front
    # must hand the page the gateway's stored browser credential, and the listener's
    # own trust-proxy patch (when applied) is signalled by the marker file.
    assert 'hermes.webapp.session.v1' in template
    assert "sessionStorage.setItem" in template
    assert '"webapp", "session-token"' in template
    assert "$HERMES_HOME/webapp/trust-proxy" in template
    assert 'nohup env HERMES_HOME="$HERMES_HOME"' in template
    # The entry page ships a CSP that allowlists inline scripts by sha256, so an
    # injected <script> the header does not name is silently refused: the browser
    # then shows the sign-in card even though curl sees the grant in the HTML.
    # The front must extend script-src with its own hash.
    assert "content-security-policy" in template
    assert "createHash" in template and "sha256" in template
    assert "allowInCsp" in template

    # The old dashboard is gone from this path, not layered behind the new UI. The one
    # mention left is the comment that says it is not the dashboard; the auth env keys
    # keep the CLI's own HERMES_DASHBOARD_* names and stay.
    assert "hermes dashboard" not in code
    assert 'hermes dashboard --host' not in template
    assert "hermes dashboard --stop" not in template
    assert "hermes dashboard --status" not in template
    assert 'slug         = "hermes-dashboard"' not in template

    # Version floor: the command does not exist on the release channel, so the template
    # pins the channel at install time and repairs an older checkout before serving.
    assert "if ! hermes webapp --help >/dev/null 2>&1; then" in template
    assert 'hermes update --set-channel "$HERMES_DESKTOP_CHANNEL"' in template
    assert 'hermes update --channel "$HERMES_DESKTOP_CHANNEL"' in template
    assert '--channel "__DOKPLOY_WIZARD_HERMES_INSTALL_CHANNEL__"' in template
    # A build still without the artifact serves nothing rather than the old UI.
    assert "HERMES WEBAPP UNAVAILABLE" in template
    assert 'if [ "$HERMES_WEBAPP_CAPABLE" = "1" ]; then' in template

    # /health answers 302 -> /login once the sign-in gate is on, so both the tile
    # healthcheck and the watchdog have to use the endpoint that answers unsigned.
    assert 'HERMES_WEBAPP_HEALTH_PATH="/api/health"' in template
    # The sign-in name has to be guessable: the login page appears before any
    # workspace file is readable. It is the owner's Coder username, rewritten every
    # boot so volumes built when it was a fixed word follow the owner.
    assert 'export HERMES_WEBAPP_BASIC_AUTH_USERNAME="${local.username}"' in template
    assert 'upsert_env HERMES_DASHBOARD_BASIC_AUTH_USERNAME' in template
    assert 'upsert_env_if_unset HERMES_DASHBOARD_BASIC_AUTH_USERNAME' not in template
    assert 'url       = "http://localhost:9120/api/health"' in template
    assert "healthy_webapp()" in template
    assert "restart_gateway_for_webapp()" in template
    # The tile port is the front; the internal port is the listener. Judging only the
    # front would restart a healthy gateway when a dead front is the whole problem,
    # and judging only the listener would call the tile healthy with a dead front.
    assert "healthy_webapp_backend()" in template
    assert "start_webapp_front()" in template
    assert "WEBAPP_FRONT=/home/coder/.local/share/dokploy/hermes-webapp-front.mjs" in template
    assert "healthy_dashboard()" not in template
    assert "start_dashboard()" not in template
    assert '"http://127.0.0.1:\\$1/health"' in template  # the community WebUI keeps /health


def test_desktop_hermes_channel_is_defaulted_and_sanitised() -> None:
    # An operator who never heard of the channel still gets a working tile, and a typo
    # must not become a broken workspace boot minutes later at install time, far from
    # the env file that caused it.
    assert coder_module._DEFAULT_HERMES_DESKTOP_CHANNEL == "main"
    assert coder_module._normalize_hermes_channel("") == "main"
    assert coder_module._normalize_hermes_channel("  main  ") == "main"
    assert coder_module._normalize_hermes_channel("stable") == "stable"
    assert coder_module._normalize_hermes_channel("main; rm -rf /") == "main"
    assert coder_module._normalize_hermes_channel('main"') == "main"


def test_coder_app_open_in_values_are_ones_the_provider_accepts() -> None:
    # The provider validates open_in during template import, so a value it does not
    # know costs a remote deploy cycle to discover: terraform plan fails and the
    # template silently never arrives.
    accepted = {"", "window", "tab", "slim-window"}
    used_by_template: dict[str, list[str]] = {}
    for template_dir in sorted(Path("templates/coder").iterdir()):
        manifest = template_dir / "main.tf"
        if not manifest.is_file():
            continue
        used = re.findall(r'open_in\s*=\s*"([^"]*)"', manifest.read_text(encoding="utf-8"))
        if used:
            used_by_template[template_dir.name] = used

    offenders = {
        name: [value for value in values if value not in accepted]
        for name, values in used_by_template.items()
        if any(value not in accepted for value in values)
    }
    assert offenders == {}
    # Self-check: the scan has to see the tile this exists to protect.
    assert used_by_template["default-ubuntu-vscode-hermes-desktop"] == ["tab"]


def test_safe_progress_reason_keeps_the_terraform_diagnosis_when_clipping() -> None:
    # The CLI prints its banner and streaming log first and the actual reason last, so
    # clipping the head used to leave "exit status 1" and throw away the diagnosis.
    reason = "PLAN START " + ("streamed output " * 80) + "Error: Invalid value for variable: webapp.port must be an integer"

    clipped = coder_module._safe_progress_reason(reason, limit=200)

    assert len(clipped) <= 200
    assert "Invalid value for variable" in clipped
    assert "PLAN START" in clipped


def test_seeded_template_names_fit_coder_name_limit() -> None:
    # Coder rejects an over-long name only after packaging the template, and a failed
    # push for a non-default template is a note rather than a failed install. That
    # combination silently cost the Hermes Desktop template on a box that reported a
    # clean modify, so the limit is checked here and at push time.
    names = {
        coder_module._default_template_name(),
        *coder_module._retired_template_names(),
    }
    limit = coder_module._CODER_MAX_NAME_LENGTH
    assert {name for name in names if len(name) > limit} == set()
    # Template directories are named after their template, so a rename cannot drift.
    assert (
        coder_module._default_hermes_desktop_template_dir().name
        == f"default-{coder_module._default_hermes_desktop_template_name()}"
    )

    with pytest.raises(coder_module.CoderError, match="at most 32"):
        coder_module._ensure_template_name_length("ubuntu-vscode-opencode-hermes-desktop")


def test_retire_removed_templates_deletes_only_retired_templates(monkeypatch) -> None:
    delete_calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        del kwargs
        delete_calls.append(command)
        return subprocess.CompletedProcess(command, returncode=0, stdout="", stderr="")

    def fake_list_templates(*, container_name: str, hostname: str, session_token: str) -> tuple[dict[str, object], ...]:
        del container_name, hostname, session_token
        return (
            {"name": coder_module._default_template_name()},
            {"name": "ubuntu-vscode-openwork"},
            {"name": "operator-custom-template"},
        )

    monkeypatch.setattr(coder_module, "_list_templates", fake_list_templates)
    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)

    retired = coder_module._retire_removed_templates(
        container_name="stack-coder",
        hostname="coder.example.com",
        session_token="tok",
    )

    assert retired == ("ubuntu-vscode-openwork",)
    assert len(delete_calls) == 1
    assert delete_calls[0][-4:] == ["templates", "delete", "ubuntu-vscode-openwork", "--yes"]


def test_retire_removed_templates_reports_delete_failure(monkeypatch) -> None:
    def fake_run(command: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(
            command,
            returncode=1,
            stdout="",
            stderr="template is used by 1 workspace",
        )

    def fake_list_templates(*, container_name: str, hostname: str, session_token: str) -> tuple[dict[str, object], ...]:
        del container_name, hostname, session_token
        return ({"name": "ubuntu-vscode-pi-web"},)

    monkeypatch.setattr(coder_module, "_list_templates", fake_list_templates)
    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)

    try:
        coder_module._retire_removed_templates(
            container_name="stack-coder",
            hostname="coder.example.com",
            session_token="tok",
        )
    except coder_module.CoderError as error:
        assert "ubuntu-vscode-pi-web" in str(error)
    else:
        raise AssertionError("Expected CoderError when template delete fails")


def test_retire_removed_templates_is_silent_when_nothing_retired(monkeypatch) -> None:
    def fake_list_templates(*, container_name: str, hostname: str, session_token: str) -> tuple[dict[str, object], ...]:
        del container_name, hostname, session_token
        return ({"name": coder_module._default_template_name()},)

    def fail_run(command: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"Unexpected subprocess call: {command}")

    monkeypatch.setattr(coder_module, "_list_templates", fake_list_templates)
    monkeypatch.setattr(coder_module.subprocess, "run", fail_run)

    assert (
        coder_module._retire_removed_templates(
            container_name="stack-coder",
            hostname="coder.example.com",
            session_token="tok",
        )
        == ()
    )


def test_docs_document_coder_litellm_scope_boundaries() -> None:
    # ADR 0031: the gateway sentence lives in the deep dive; the README stays
    # free of the names the contract forbids.
    readme = Path("README.md").read_text(encoding="utf-8")
    gateway = " ".join(
        Path("docs/litellm-gateway.md").read_text(encoding="utf-8").split()
    )

    assert "OpenCode Web inherits wizard-managed LiteLLM defaults" in gateway
    assert "OpenWork" not in readme
    assert "Pi Web" not in readme


def test_docs_document_pi_and_opencode_on_every_template() -> None:
    # ADR 0031: pack specifics live in the pack deep dive.
    pack = " ".join(
        Path("docs/packs/coder-workspaces.md").read_text(encoding="utf-8").split()
    )

    assert "Every wizard-managed template installs the OpenCode CLI and the Pi coding agent" in pack
    assert "pre-wired on first boot" in pack






def test_ensure_application_ready_reseeds_templates_for_healthy_existing_coder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        ai_default_api_key="litellm-coder-hermes-key",
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    template_replacements_by_name: dict[str, dict[str, str] | None] = {}
    template_push_calls: list[str] = []
    ensure_workspace_calls: list[object] = []

    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module,
        "_coder_container_name",
        lambda service_name: "wizard-stack-coder-container",
    )
    monkeypatch.setattr(
        backend,
        "_verify_current_compose_application",
        lambda: type("HealthyResult", (), {"passed": True})(),
    )
    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_template_version_names", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )
    monkeypatch.setattr(
        coder_module,
        "_copy_template_into_container",
        lambda *,
        container_name,
        template_dir,
        template_name,
        replacements: template_replacements_by_name.setdefault(template_name, replacements),
    )
    monkeypatch.setattr(
        coder_module,
        "_push_default_template",
        lambda *, template_name, **kwargs: template_push_calls.append(template_name),
    )
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda **kwargs: ensure_workspace_calls.append(kwargs)
        or coder_module.DefaultWorkspaceOutcome(action="exists"),
    )
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_coder_roster", lambda **kwargs: {})
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )

    notes = backend.ensure_application_ready()

    assert template_push_calls == [coder_module._default_template_name()]
    # The adopt-or-create lane rides the healthy path too (upgraded boxes
    # converge their legacy names there); the stub reports the stable name
    # already exists, so no workspace note is emitted.
    assert len(ensure_workspace_calls) == 1
    assert ensure_workspace_calls[0]["workspace_name"] == "examplecom-workspace"
    assert ensure_workspace_calls[0]["template_name"] == coder_module._default_template_name()
    assert notes == ("Seeded default Coder template 'ubuntu-vscode-hermes-desktop'.",)
    consolidated_replacements = template_replacements_by_name[coder_module._default_template_name()]
    assert consolidated_replacements["__DOKPLOY_WIZARD_CODER_PUBLIC_ORIGIN__"] == "https://coder.example.com"
    # ADR 0019: with the toggle off (this backend's default) the sudo marker
    # says "0" and the stack password does not appear in the bake at all.
    assert consolidated_replacements["__DOKPLOY_WIZARD_WORKSPACE_SUDO_PASSWORD__"] == "0"
    assert consolidated_replacements["__DOKPLOY_WIZARD_SUDO_PASSWORD__"] == ""
    assert consolidated_replacements["__DOKPLOY_WIZARD_SHARED_NETWORK_NAME__"] == "wizard-stack-shared"
    assert consolidated_replacements["__DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON__"] == (
        _expected_coder_fallback_models_json_escaped()
    )
    # The collapse means one dict, so a stale predecessor must not sneak back in.
    assert set(template_replacements_by_name) == {coder_module._default_template_name()}
    assert "ubuntu-vscode-openwork" not in template_replacements_by_name
    assert "ubuntu-vscode-pi-web" not in template_replacements_by_name


def test_push_default_template_ignores_missing_terraform_lockfile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)

    coder_module._push_default_template(
        container_name="coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        template_name="ubuntu-vscode-opencode-web",
    )

    assert calls == [
        [
            "docker",
            "exec",
            "-e",
            "CODER_URL=http://127.0.0.1:3000",
            "-e",
            "CODER_SESSION_TOKEN=session-123",
            "coder-container",
            "/opt/coder",
            "templates",
            "push",
            "ubuntu-vscode-opencode-web",
            "--directory",
            "/tmp/ubuntu-vscode-opencode-web",
            "--ignore-lockfile",
            "--yes",
        ]
    ]


def test_push_default_template_treats_duplicate_deterministic_version_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template_version_name = "dokploy-wizard-0a966b668508e2d3"

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(
            args,
            1,
            stdout="",
            stderr=(
                f'error: A template version with name "{template_version_name}" '
                "already exists for this template."
            ),
        )

    def fake_request(**kwargs: object) -> dict[str, object] | list[object]:
        path = str(kwargs["path"])
        if path == "/api/v2/templates":
            return [{"id": "tpl-1", "name": "ubuntu-vscode-opencode-web"}]
        if path == "/api/v2/templates/tpl-1":
            return {"active_version_id": "ver-1"}
        return [
            {
                "id": "ver-1",
                "name": template_version_name,
                "job": {"status": "succeeded"},
            }
        ]

    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)
    monkeypatch.setattr(coder_module, "_coder_request", fake_request)

    coder_module._push_default_template(
        container_name="coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        template_name="ubuntu-vscode-opencode-web",
        template_version_name=template_version_name,
    )


def test_push_default_template_duplicate_stuck_tombstone_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Box-measured 2026-12-10: a duplicate whose import job is stuck must not
    pass as success — restarts would silently rebuild the previous active
    version forever."""
    template_version_name = "dokploy-wizard-093da32487d3dcd1"

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(
            args,
            1,
            stdout="",
            stderr=(
                f'error: A template version with name "{template_version_name}" '
                "already exists for this template."
            ),
        )

    def fake_request(**kwargs: object) -> dict[str, object] | list[object]:
        path = str(kwargs["path"])
        if path == "/api/v2/templates":
            return [{"id": "tpl-1", "name": "ubuntu-vscode-opencode-web"}]
        if path == "/api/v2/templates/tpl-1":
            return {"active_version_id": "ver-old-8"}
        return [
            {
                "id": "ver-1",
                "name": template_version_name,
                "job": {"status": "running"},
            }
        ]

    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)
    monkeypatch.setattr(coder_module, "_coder_request", fake_request)

    with pytest.raises(coder_module.CoderError, match="not the active version"):
        coder_module._push_default_template(
            container_name="coder-container",
            hostname="coder.example.com",
            session_token="session-123",
            template_name="ubuntu-vscode-opencode-web",
            template_version_name=template_version_name,
        )


def test_push_default_template_raises_for_unrelated_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(
            args,
            1,
            stdout="",
            stderr="error: failed to reach provisioner registry",
        )

    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)

    with pytest.raises(coder_module.CoderError, match="failed to reach provisioner registry"):
        coder_module._push_default_template(
            container_name="coder-container",
            hostname="coder.example.com",
            session_token="session-123",
            template_name="ubuntu-vscode-opencode-web",
            template_version_name="dokploy-wizard-0a966b668508e2d3",
        )


def test_reconcile_coder_creates_service_and_data() -> None:
    desired_state = resolve_desired_state(
        RawEnvInput(
            format_version=1,
            values={
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
                "ENABLE_CODER": "true",
            },
        )
    )
    phase = reconcile_coder(
        dry_run=False,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=FakeCoderBackend(),
    )

    assert phase.result.outcome == "applied"
    assert phase.result.hostname == "coder.example.com"
    assert phase.result.wildcard_hostname == "*.coder.example.com"
    assert phase.service_resource_id == "coder-service-1"
    assert phase.data_resource_id == "coder-data-1"
    assert phase.result.config is not None
    assert phase.result.config.wildcard_access_url == "*.coder.example.com"


def test_reconcile_coder_runs_application_bootstrap_before_final_health_gate_on_first_apply() -> (
    None
):
    raw_env = RawEnvInput(
        format_version=1,
        values={
            "ROOT_DOMAIN": "example.com",
            "STACK_NAME": "wizard-stack",
            "PACKS": "coder",
            "DOKPLOY_API_URL": "https://dokploy.example.com/api",
            "DOKPLOY_API_KEY": "key-123",
            "DOKPLOY_ADMIN_EMAIL": "adminuser@example.com",
            "DOKPLOY_ADMIN_PASSWORD": "ChangeMeSoon",
        },
    )
    desired_state = resolve_desired_state(raw_env)
    backend = FakeCoderBackend(health_ok=True, health_results=[False, True])

    phase = reconcile_coder(
        dry_run=False,
        desired_state=desired_state,
        ownership_ledger=OwnershipLedger(format_version=1, resources=()),
        backend=backend,
    )

    assert backend.ensure_calls == 1
    assert phase.result.outcome == "applied"
    assert phase.result.health_check is not None
    assert phase.result.health_check.passed is True


def test_ensure_application_ready_waits_for_first_user_endpoint_on_fresh_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    backend._created_in_process = True

    waits: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_wait_for_coder_bootstrap_api_ready",
        lambda hostname: waits.append(hostname),
    )
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: False)
    monkeypatch.setattr(coder_module, "_create_coder_first_user", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-token")
    monkeypatch.setattr(
        coder_module, "_coder_container_name", lambda service_name: "coder-container"
    )
    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_template_version_names", lambda **kwargs: ())
    secret_sync_calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        coder_module,
        "_sync_hermes_workspace_secrets",
        lambda **kwargs: secret_sync_calls.append(
            (
                str(kwargs["hermes_inference_provider"]),
                str(kwargs["hermes_model"]),
                str(kwargs["ai_default_base_url"]),
            )
        ),
    )
    monkeypatch.setattr(coder_module, "_copy_template_into_container", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_push_default_template", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda **kwargs: coder_module.DefaultWorkspaceOutcome(action="exists"),
    )
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_coder_roster", lambda **kwargs: {})
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )

    notes = backend.ensure_application_ready()

    assert waits == ["coder.example.com"]
    assert secret_sync_calls == [
        (
                "dokploy-litellm",
                "opencode-go/deepseek-v4.1-flash",
                "http://wizard-stack-shared-litellm:4000",
        )
    ]
    assert notes == (
        "Provisioned initial Coder admin for 'admin@example.com'.",
        "Seeded default Coder template 'ubuntu-vscode-hermes-desktop'.",
    )


def test_ensure_application_ready_is_idempotent_on_second_bootstrap_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    first_user_exists = False
    first_user_calls: list[tuple[str, str, str]] = []
    template_versions: dict[str, str] = {}
    template_copy_calls: list[str] = []
    template_push_calls: list[tuple[str, str | None]] = []
    created_workspaces: list[tuple[str, str]] = []
    workspaces: set[str] = set()

    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: first_user_exists)

    def fake_create_first_user(*, hostname: str, email: str, password: str) -> None:
        nonlocal first_user_exists
        first_user_calls.append((hostname, email, password))
        first_user_exists = True

    monkeypatch.setattr(coder_module, "_create_coder_first_user", fake_create_first_user)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module,
        "_coder_container_name",
        lambda service_name: "wizard-stack-coder-container",
    )
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )
    monkeypatch.setattr(
        coder_module,
        "_active_template_version_name",
        lambda **kwargs: template_versions.get(str(kwargs["template_name"])),
    )
    monkeypatch.setattr(
        coder_module,
        "_template_version_names",
        lambda **kwargs: tuple(template_versions.values()),
    )
    monkeypatch.setattr(
        coder_module,
        "_copy_template_into_container",
        lambda *, template_name, **kwargs: template_copy_calls.append(template_name),
    )

    def fake_push_default_template(*, template_name: str, template_version_name: str | None = None, **kwargs: object) -> None:
        template_push_calls.append((template_name, template_version_name))
        if template_version_name is not None:
            template_versions[template_name] = template_version_name

    monkeypatch.setattr(coder_module, "_push_default_template", fake_push_default_template)
    monkeypatch.setattr(
        coder_module,
        "_default_workspace_name",
        lambda hostname: "openmergeme-workspace",
    )
    monkeypatch.setattr(coder_module, "_list_workspaces", lambda **kwargs: tuple(sorted(workspaces)))

    def fake_create_default_workspace(*, workspace_name: str, template_name: str, **kwargs: object) -> None:
        created_workspaces.append((workspace_name, template_name))
        workspaces.add(workspace_name)

    monkeypatch.setattr(coder_module, "_create_default_workspace", fake_create_default_workspace)
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_coder_roster", lambda **kwargs: {})
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )

    first_notes = backend.ensure_application_ready()
    second_notes = backend.ensure_application_ready()

    expected_template_names = {
        coder_module._default_template_name(),
    }
    assert first_user_calls == [("coder.example.com", "admin@openmerge.me", "ChangeMeSoon")]
    assert set(template_copy_calls) == expected_template_names
    assert len(template_copy_calls) == len(expected_template_names)
    assert {name for name, _ in template_push_calls} == expected_template_names
    assert len(template_push_calls) == len(expected_template_names)
    assert all(version_name and version_name.startswith("dokploy-wizard-") for _, version_name in template_push_calls)
    assert created_workspaces == [
        ("openmergeme-workspace", coder_module._default_template_name())
    ]
    assert first_notes == (
        "Provisioned initial Coder admin for 'admin@openmerge.me'.",
        "Seeded default Coder template 'ubuntu-vscode-hermes-desktop'.",
        "Created default Coder workspace 'openmergeme-workspace' for 'admin@openmerge.me'.",
    )
    assert second_notes == ()


def _coder_backend_for_template_failure_tests() -> DokployCoderBackend:
    return DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        ai_default_api_key="litellm-coder-hermes-key",
        client=cast(DokployCoderApi, FakeCoderApi()),
    )


def _patch_coder_template_failure_bootstrap(
    monkeypatch: pytest.MonkeyPatch, backend: DokployCoderBackend
) -> None:
    backend._created_in_process = True
    monkeypatch.setattr(coder_module, "_wait_for_coder_bootstrap_api_ready", lambda hostname: None)
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: True)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module,
        "_coder_container_name",
        lambda service_name: "wizard-stack-coder-container",
    )
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda **kwargs: coder_module.DefaultWorkspaceOutcome(action="exists"),
    )


def test_ensure_application_ready_reports_default_workspace_adoption_and_pruning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _coder_backend_for_template_failure_tests()
    _patch_coder_template_failure_bootstrap(monkeypatch, backend)
    monkeypatch.setattr(
        coder_module, "_seed_template", lambda *, template_name, **kwargs: False
    )
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda **kwargs: coder_module.DefaultWorkspaceOutcome(
            action="adopted",
            adopted_from="openmergeme-workspace-2026-11-01",
            pruned=("openmergeme-workspace-2026-10-31",),
        ),
    )

    notes = backend.ensure_application_ready()

    assert (
        "Renamed legacy default Coder workspace 'openmergeme-workspace-2026-11-01' "
        "to 'examplecom-workspace'."
    ) in notes
    assert (
        "Pruned duplicate wizard-created Coder workspace 'openmergeme-workspace-2026-10-31'."
    ) in notes



def test_ensure_application_ready_keeps_base_template_push_failure_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _coder_backend_for_template_failure_tests()
    _patch_coder_template_failure_bootstrap(monkeypatch, backend)
    attempted_templates: list[str] = []

    def fake_seed_template(*, template_name: str, **kwargs: object) -> bool:
        attempted_templates.append(template_name)
        raise coder_module.CoderError("base registry outage")

    monkeypatch.setattr(coder_module, "_seed_template", fake_seed_template)

    with pytest.raises(coder_module.CoderError, match="base registry outage"):
        backend.ensure_application_ready()

    assert attempted_templates == [coder_module._default_template_name()]


def test_seed_template_skips_push_when_desired_version_is_already_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template_dir = tmp_path / "template"
    template_dir.mkdir()
    (template_dir / "main.tf").write_text("resource \"x\" \"y\" {}\n", encoding="utf-8")
    desired_version_name = coder_module._template_version_name(
        template_dir=template_dir,
        replacements=None,
    )
    copy_calls: list[str] = []
    push_calls: list[str] = []

    monkeypatch.setattr(
        coder_module,
        "_active_template_version_name",
        lambda **kwargs: desired_version_name,
    )
    monkeypatch.setattr(
        coder_module,
        "_template_version_names",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("should not list versions")),
    )
    monkeypatch.setattr(
        coder_module,
        "_copy_template_into_container",
        lambda **kwargs: copy_calls.append("copy"),
    )
    monkeypatch.setattr(
        coder_module,
        "_push_default_template",
        lambda **kwargs: push_calls.append("push"),
    )

    seeded = coder_module._seed_template(
        container_name="coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        template_name="ubuntu-vscode",
        template_dir=template_dir,
        replacements=None,
    )

    assert seeded is False
    assert copy_calls == []
    assert push_calls == []


def test_seed_template_skips_push_when_desired_version_already_exists_but_is_not_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template_dir = tmp_path / "template"
    template_dir.mkdir()
    (template_dir / "main.tf").write_text("resource \"x\" \"y\" {}\n", encoding="utf-8")
    desired_version_name = coder_module._template_version_name(
        template_dir=template_dir,
        replacements=None,
    )
    copy_calls: list[str] = []
    push_calls: list[str] = []

    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: "older-version")
    monkeypatch.setattr(
        coder_module,
        "_template_version_names",
        lambda **kwargs: ("older-version", desired_version_name),
    )
    monkeypatch.setattr(
        coder_module,
        "_copy_template_into_container",
        lambda **kwargs: copy_calls.append("copy"),
    )
    monkeypatch.setattr(
        coder_module,
        "_push_default_template",
        lambda **kwargs: push_calls.append("push"),
    )

    seeded = coder_module._seed_template(
        container_name="coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        template_name="ubuntu-vscode",
        template_dir=template_dir,
        replacements=None,
    )

    assert seeded is False
    assert copy_calls == []
    assert push_calls == []


def test_seed_template_pushes_when_desired_version_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    template_dir = tmp_path / "template"
    template_dir.mkdir()
    (template_dir / "main.tf").write_text("resource \"x\" \"y\" {}\n", encoding="utf-8")
    copy_calls: list[str] = []
    push_calls: list[tuple[str, str | None]] = []

    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: "older-version")
    monkeypatch.setattr(
        coder_module,
        "_template_version_names",
        lambda **kwargs: ("older-version",),
    )
    monkeypatch.setattr(
        coder_module,
        "_copy_template_into_container",
        lambda **kwargs: copy_calls.append(str(kwargs["template_name"])),
    )
    monkeypatch.setattr(
        coder_module,
        "_push_default_template",
        lambda **kwargs: push_calls.append(
            (str(kwargs["template_name"]), kwargs.get("template_version_name"))
        ),
    )

    seeded = coder_module._seed_template(
        container_name="coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        template_name="ubuntu-vscode",
        template_dir=template_dir,
        replacements=None,
    )

    stderr = capsys.readouterr().err

    assert seeded is True
    assert copy_calls == ["ubuntu-vscode"]
    assert push_calls == [("ubuntu-vscode", push_calls[0][1])]
    assert push_calls[0][1] is not None
    assert push_calls[0][1].startswith("dokploy-wizard-")
    assert "[dokploy-wizard] Checking Coder template 'ubuntu-vscode'." in stderr
    assert "Pushing Coder template 'ubuntu-vscode' as version 'dokploy-wizard-" in stderr
    assert "[dokploy-wizard] Finished Coder template 'ubuntu-vscode' push." in stderr
    assert "session-123" not in stderr


def test_build_coder_ledger_replaces_existing_resources() -> None:
    ledger = build_coder_ledger(
        existing_ledger=OwnershipLedger(
            format_version=1,
            resources=(
                OwnedResource(
                    resource_type="coder_service",
                    resource_id="old-service",
                    scope="stack:wizard-stack:coder:service",
                ),
                OwnedResource(
                    resource_type="coder_data",
                    resource_id="old-data",
                    scope="stack:wizard-stack:coder:data",
                ),
            ),
        ),
        stack_name="wizard-stack",
        service_resource_id="new-service",
        data_resource_id="new-data",
    )

    assert {(item.resource_type, item.resource_id) for item in ledger.resources} == {
        ("coder_service", "new-service"),
        ("coder_data", "new-data"),
    }


def test_dokploy_coder_backend_renders_compose_on_create() -> None:
    api = FakeCoderApi()
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, api),
    )

    record = backend.create_service(
        resource_name="wizard-stack-coder",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        data_resource_name="wizard-stack-coder-data",
    )

    assert record.resource_name == "wizard-stack-coder"
    compose = api.last_create_compose_file
    assert compose is not None
    assert 'CODER_ACCESS_URL: "https://coder.example.com/"' in compose
    assert 'CODER_WILDCARD_ACCESS_URL: "*.coder.example.com"' in compose


def test_dokploy_coder_backend_skips_healthy_unchanged_rerun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rendered_compose = _render_compose_file(
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
                password_secret_ref="wizard-stack-coder-postgres-password",
            ),
        )
    compose = rendered_compose.compose_file
    _write_coder_hash_checkpoint(
        tmp_path,
        service_name="wizard-stack-coder",
        compose_file=rendered_compose,
    )
    client = FakeDokployApiClient()
    client.seed_existing_service(
        service_name="wizard-stack-coder",
        compose_id="cmp-coder",
        project_name="wizard-stack",
        compose_file=compose,
    )
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        state_dir=tmp_path,
        client=cast(DokployCoderApi, client),
    )
    wait_calls: list[str] = []
    monkeypatch.setattr(coder_module, "_local_https_health_check", lambda url: True)
    monkeypatch.setattr(
        coder_module,
        "_coder_container_name",
        lambda service_name: "wizard-stack-coder-container",
    )
    monkeypatch.setattr(
        coder_module,
        "_wait_for_coder_bootstrap_api_ready",
        lambda hostname: wait_calls.append(hostname),
    )
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: True)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module,
        "_list_templates",
        lambda **kwargs: tuple(
            {"name": template_name}
            for template_name in coder_module._required_template_names()
        ),
    )
    monkeypatch.setattr(
        coder_module,
        "_list_workspaces",
        lambda **kwargs: (coder_module._default_workspace_name("coder.example.com"),),
    )

    record = backend.create_service(
        resource_name="wizard-stack-coder",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        data_resource_name="wizard-stack-coder-data",
    )

    assert record == CoderResourceRecord(
        resource_id="dokploy-compose:cmp-coder:service",
        resource_name="wizard-stack-coder",
    )
    assert backend._created_in_process is False
    assert wait_calls == ["coder.example.com"]
    client.assert_unchanged_service("wizard-stack-coder")


def test_dokploy_coder_verification_confirms_bootstrap_artifacts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    monkeypatch.setattr(coder_module, "_local_https_health_check", lambda url: True)
    monkeypatch.setattr(
        coder_module,
        "_coder_container_name",
        lambda service_name: "wizard-stack-coder-container",
    )
    monkeypatch.setattr(coder_module, "_wait_for_coder_bootstrap_api_ready", lambda hostname: None)
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: True)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module,
        "_list_templates",
        lambda **kwargs: tuple(
            {"name": template_name}
            for template_name in coder_module._required_template_names()
        ),
    )
    monkeypatch.setattr(
        coder_module,
        "_list_workspaces",
        lambda **kwargs: (coder_module._default_workspace_name("coder.example.com"),),
    )

    result = backend._verify_current_compose_application()

    assert result.passed is True
    assert result.tier == "bootstrap"
    assert "first user bootstrap" in result.detail
    assert "seeded templates" in result.detail
    assert "default workspace" in result.detail


def test_dokploy_coder_verification_resolves_dokploy_prefixed_container_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="openmerge",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="openmerge-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="openmerge_coder",
            user_name="openmerge_coder",
            password_secret_ref="openmerge-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    exec_container_names: list[str] = []

    def fake_run(
        command: list[str], check: bool, capture_output: bool, text: bool
    ) -> subprocess.CompletedProcess[str]:
        del check, capture_output, text
        if command[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout="openmerge-coder-ofbxpg-openmerge-coder-1\n",
                stderr="",
            )
        if command[:4] == ["docker", "exec", "-e", f"CODER_URL={coder_module._coder_cli_url()}"]:
            exec_container_names.append(command[6])
            if command[7:10] == ["/opt/coder", "templates", "list"]:
                stdout = json.dumps(
                    [
                        {"name": template_name}
                        for template_name in coder_module._required_template_names()
                    ]
                )
            elif command[7:9] == ["/opt/coder", "list"]:
                stdout = json.dumps(
                    [{"name": coder_module._default_workspace_name("coder.example.com")}]
                )
            else:
                raise AssertionError(f"Unexpected docker exec command: {command}")
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=stdout,
                stderr="",
            )
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(coder_module, "_local_https_health_check", lambda url: True)
    monkeypatch.setattr(coder_module, "_wait_for_coder_bootstrap_api_ready", lambda hostname: None)
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: True)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)

    result = backend._verify_current_compose_application()

    assert result.passed is True
    assert exec_container_names == [
        "openmerge-coder-ofbxpg-openmerge-coder-1",
        "openmerge-coder-ofbxpg-openmerge-coder-1",
    ]


def test_dokploy_coder_backend_unhealthy_api_blocks_noop_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compose = _render_compose_file(
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
    ).compose_file
    _write_coder_hash_checkpoint(
        tmp_path,
        service_name="wizard-stack-coder",
        compose_file=compose,
    )
    client = FakeDokployApiClient()
    client.seed_existing_service(
        service_name="wizard-stack-coder",
        compose_id="cmp-coder",
        project_name="wizard-stack",
        compose_file=compose,
    )
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        state_dir=tmp_path,
        client=cast(DokployCoderApi, client),
    )
    monkeypatch.setattr(coder_module, "_local_https_health_check", lambda url: True)
    monkeypatch.setattr(
        coder_module,
        "_coder_container_name",
        lambda service_name: "wizard-stack-coder-container",
    )

    def fail_api_ready(hostname: str) -> None:
        raise coder_module.CoderError(
            "Coder bootstrap API did not become ready before first-user setup."
        )

    monkeypatch.setattr(coder_module, "_wait_for_coder_bootstrap_api_ready", fail_api_ready)

    record = backend.create_service(
        resource_name="wizard-stack-coder",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        data_resource_name="wizard-stack-coder-data",
    )

    assert record == CoderResourceRecord(
        resource_id="dokploy-compose:cmp-coder:service",
        resource_name="wizard-stack-coder",
    )
    assert backend._created_in_process is True
    client.assert_single_update_deploy_pair("wizard-stack-coder")


def test_dokploy_coder_health_accepts_immediate_public_success(monkeypatch) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    monkeypatch.setattr(coder_module, "_local_https_health_check", lambda url: False)
    monkeypatch.setattr(coder_module, "_public_https_health_check", lambda url: True)
    wait_calls: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_wait_for_public_https_health",
        lambda url: wait_calls.append(url) or False,
    )

    ok = backend.check_health(
        service=CoderResourceRecord("coder-service-1", "wizard-stack-coder"),
        url="https://coder.example.com/healthz",
    )

    assert ok is True
    assert wait_calls == []


def test_dokploy_coder_health_waits_for_public_route_on_first_apply(monkeypatch) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    backend._created_in_process = True
    monkeypatch.setattr(coder_module, "_local_https_health_check", lambda url: False)
    monkeypatch.setattr(coder_module, "_public_https_health_check", lambda url: False)
    waited_urls: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_wait_for_public_https_health",
        lambda url: waited_urls.append(url) or True,
    )

    ok = backend.check_health(
        service=CoderResourceRecord("coder-service-1", "wizard-stack-coder"),
        url="https://coder.example.com/healthz",
    )

    assert ok is True
    assert waited_urls == ["https://coder.example.com/healthz"]


def test_dokploy_coder_health_fails_closed_without_first_apply_warmup(monkeypatch) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    monkeypatch.setattr(coder_module, "_local_https_health_check", lambda url: False)
    monkeypatch.setattr(coder_module, "_public_https_health_check", lambda url: False)
    wait_calls: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_wait_for_public_https_health",
        lambda url: wait_calls.append(url) or True,
    )

    ok = backend.check_health(
        service=CoderResourceRecord("coder-service-1", "wizard-stack-coder"),
        url="https://coder.example.com/healthz",
    )

    assert ok is False
    assert wait_calls == []


def test_wait_for_public_https_health_uses_expanded_bounded_budget(monkeypatch) -> None:
    attempts: list[str] = []
    sleep_calls: list[float] = []

    def fake_public_https_health_check(url: str) -> bool:
        attempts.append(url)
        return False

    monkeypatch.setattr(coder_module, "_public_https_health_check", fake_public_https_health_check)
    monkeypatch.setattr(coder_module.time, "sleep", lambda delay: sleep_calls.append(delay))

    ok = coder_module._wait_for_public_https_health("https://coder.example.com/healthz")

    assert ok is False
    assert attempts == ["https://coder.example.com/healthz"] * 19
    assert sleep_calls == [5.0] * 18


def test_create_coder_first_user_retries_route_not_ready_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[dict[str, object]] = []
    sleep_calls: list[float] = []
    failures_remaining = 2

    def fake_coder_request(**kwargs: object) -> dict[str, object]:
        nonlocal failures_remaining
        requests.append(kwargs)
        if failures_remaining > 0:
            failures_remaining -= 1
            raise coder_module._CoderHTTPError(status=404)
        return {}

    monkeypatch.setattr(coder_module, "_coder_request", fake_coder_request)
    monkeypatch.setattr(coder_module.time, "sleep", lambda delay: sleep_calls.append(delay))

    coder_module._create_coder_first_user(
        hostname="coder.example.com",
        email="admin@example.com",
        password="ChangeMeSoon",
        attempts=3,
        delay_seconds=0.25,
    )

    assert [request["method"] for request in requests] == ["POST", "POST", "POST"]
    assert [request["path"] for request in requests] == [
        "/api/v2/users/first",
        "/api/v2/users/first",
        "/api/v2/users/first",
    ]
    assert sleep_calls == [0.25, 0.25]
    assert requests[-1]["payload"] == {
        "email": "admin@example.com",
        "username": "admin",
        "name": "Admin",
        "password": "ChangeMeSoon",
    }


def test_create_coder_first_user_persistent_404_raises_redacted_coder_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[dict[str, object]] = []
    sleep_calls: list[float] = []

    def fake_coder_request(**kwargs: object) -> dict[str, object]:
        requests.append(kwargs)
        raise coder_module._CoderHTTPError(status=404)

    monkeypatch.setattr(coder_module, "_coder_request", fake_coder_request)
    monkeypatch.setattr(coder_module.time, "sleep", lambda delay: sleep_calls.append(delay))

    with pytest.raises(coder_module.CoderError) as exc_info:
        coder_module._create_coder_first_user(
            hostname="coder.example.com",
            email="admin@example.com",
            password="ChangeMeSoon",
            attempts=3,
            delay_seconds=0.25,
        )

    message = str(exc_info.value)
    assert "POST /api/v2/users/first" in message
    assert "HTTP 404" in message
    assert "ChangeMeSoon" not in message
    assert len(requests) == 3
    assert sleep_calls == [0.25, 0.25]


def test_default_workspace_name_uses_domain_derived_coder_safe_pattern() -> None:
    assert coder_module._default_workspace_name("coder.yourwebsite.com") == (
        "yourwebsitecom-workspace"
    )
    assert coder_module._default_workspace_name("coder.openmerge.me") == "openmergeme-workspace"
    # Stable across calls: no date component, so a post-midnight rerun cannot mint
    # a second default workspace.
    assert coder_module._default_workspace_name("coder.openmerge.me") == (
        coder_module._default_workspace_name("coder.openmerge.me")
    )


def test_legacy_default_workspace_names_recognizes_pre_stable_pattern() -> None:
    names = (
        "openmergeme-workspace-2026-10-31",
        "openmergeme-workspace-2026-11-01",
        "openmergeme-workspace",
        "openmergeme-workspace-latest",
        "somebody-else-workspace-2026-11-01",
    )

    assert coder_module._legacy_default_workspace_names("coder.openmerge.me", names) == (
        "openmergeme-workspace-2026-10-31",
        "openmergeme-workspace-2026-11-01",
    )

    # The legacy root was clamped to the 11 characters the dated suffix left room
    # for; adoption must recognize the truncated form, not the full token.
    assert coder_module._legacy_default_workspace_names(
        "coder.yourwebsite.com", ("yourwebsite-workspace-2026-11-01",)
    ) == ("yourwebsite-workspace-2026-11-01",)


def test_ensure_default_workspace_creates_missing_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        coder_module,
        "_update_workspace_if_outdated",
        lambda **kwargs: False,
    )
    monkeypatch.setattr(
        coder_module,
        "_list_workspaces",
        lambda **kwargs: ("existing-workspace",),
    )
    created: list[tuple[str, str, str, str, str]] = []
    monkeypatch.setattr(
        coder_module,
        "_create_default_workspace",
        lambda *,
        container_name,
        hostname,
        session_token,
        workspace_name,
        template_name: created.append(
            (container_name, hostname, session_token, workspace_name, template_name)
        ),
    )

    created_workspace = coder_module._ensure_default_workspace(
        container_name="wizard-stack-coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        workspace_name="examplecom-workspace",
        template_name="ubuntu-vscode",
    )

    assert created_workspace.action == "created"
    assert created_workspace.adopted_from is None
    assert created_workspace.pruned == ()
    assert created == [
        (
            "wizard-stack-coder-container",
            "coder.example.com",
            "session-123",
            "examplecom-workspace",
            "ubuntu-vscode",
        )
    ]


def test_ensure_default_workspace_skips_existing_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        coder_module,
        "_update_workspace_if_outdated",
        lambda **kwargs: False,
    )
    monkeypatch.setattr(
        coder_module,
        "_list_workspaces",
        lambda **kwargs: ("examplecom-workspace",),
    )
    create_calls: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_create_default_workspace",
        lambda **kwargs: create_calls.append("called"),
    )

    created_workspace = coder_module._ensure_default_workspace(
        container_name="wizard-stack-coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        workspace_name="examplecom-workspace",
        template_name="ubuntu-vscode",
    )

    assert created_workspace.action == "exists"
    assert created_workspace.pruned == ()
    assert create_calls == []


def test_ensure_default_workspace_adopts_newest_legacy_dated_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The post-midnight duplicate bug must converge, not mint a third stack."""

    monkeypatch.setattr(
        coder_module,
        "_list_workspaces",
        lambda **kwargs: (
            "examplecom-workspace-2026-10-31",
            "examplecom-workspace-2026-11-01",
        ),
    )
    create_calls: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_create_default_workspace",
        lambda **kwargs: create_calls.append("called"),
    )
    monkeypatch.setattr(
        coder_module,
        "_workspace_template_name",
        lambda **kwargs: "ubuntu-vscode",
    )
    renamed: list[tuple[str, str]] = []
    monkeypatch.setattr(
        coder_module,
        "_rename_workspace",
        lambda *, workspace_name, new_workspace_name, **kwargs: renamed.append(
            (workspace_name, new_workspace_name)
        ),
    )
    deleted: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_delete_workspace",
        lambda *, workspace_name, **kwargs: deleted.append(workspace_name),
    )

    outcome = coder_module._ensure_default_workspace(
        container_name="wizard-stack-coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        workspace_name="examplecom-workspace",
        template_name="ubuntu-vscode",
    )

    assert deleted == ["examplecom-workspace-2026-10-31"]
    # Newest date is adopted; the older duplicate is pruned; nothing is created.
    assert outcome.action == "adopted"
    assert outcome.adopted_from == "examplecom-workspace-2026-11-01"
    assert outcome.pruned == ("examplecom-workspace-2026-10-31",)
    assert renamed == [("examplecom-workspace-2026-11-01", "examplecom-workspace")]
    assert create_calls == []


def test_ensure_default_workspace_prunes_duplicates_when_stable_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        coder_module,
        "_list_workspaces",
        lambda **kwargs: (
            "examplecom-workspace",
            "examplecom-workspace-2026-10-31",
            "examplecom-workspace-2026-11-01",
        ),
    )

    def fake_template_name(*, workspace_name: str, **kwargs: object) -> str | None:
        del workspace_name, kwargs
        return "ubuntu-vscode"

    monkeypatch.setattr(coder_module, "_workspace_template_name", fake_template_name)
    create_calls: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_create_default_workspace",
        lambda **kwargs: create_calls.append("called"),
    )
    renamed: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_rename_workspace",
        lambda *, workspace_name, **kwargs: renamed.append(workspace_name),
    )
    deleted: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_delete_workspace",
        lambda *, workspace_name, **kwargs: deleted.append(workspace_name),
    )

    outcome = coder_module._ensure_default_workspace(
        container_name="wizard-stack-coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        workspace_name="examplecom-workspace",
        template_name="ubuntu-vscode",
    )

    assert outcome.action == "exists"
    assert outcome.pruned == ("examplecom-workspace-2026-10-31", "examplecom-workspace-2026-11-01")
    assert deleted == ["examplecom-workspace-2026-10-31", "examplecom-workspace-2026-11-01"]
    assert renamed == []
    assert create_calls == []


def test_ensure_default_workspace_leaves_foreign_template_legacy_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dated names the wizard did not seed (foreign template) are the user's."""

    monkeypatch.setattr(
        coder_module,
        "_list_workspaces",
        lambda **kwargs: ("examplecom-workspace-2026-10-31",),
    )
    monkeypatch.setattr(
        coder_module,
        "_workspace_template_name",
        lambda **kwargs: "my-custom-template",
    )
    create_calls: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_create_default_workspace",
        lambda **kwargs: create_calls.append("called"),
    )
    deleted: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_delete_workspace",
        lambda *, workspace_name, **kwargs: deleted.append(workspace_name),
    )

    outcome = coder_module._ensure_default_workspace(
        container_name="wizard-stack-coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        workspace_name="examplecom-workspace",
        template_name="ubuntu-vscode",
    )

    # Not adoptable, not prunable: create the stable workspace and leave it alone.
    assert outcome.action == "created"
    assert outcome.pruned == ()
    assert deleted == []
    assert create_calls == ["called"]


def test_ensure_default_workspace_adopts_when_template_shape_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CLI output shape change must not resurrect the dated-duplicate bug."""

    monkeypatch.setattr(
        coder_module,
        "_list_workspaces",
        lambda **kwargs: ("examplecom-workspace-2026-11-01",),
    )
    monkeypatch.setattr(
        coder_module,
        "_workspace_template_name",
        lambda **kwargs: None,
    )
    renamed: list[tuple[str, str]] = []
    monkeypatch.setattr(
        coder_module,
        "_rename_workspace",
        lambda *, workspace_name, new_workspace_name, **kwargs: renamed.append(
            (workspace_name, new_workspace_name)
        ),
    )

    outcome = coder_module._ensure_default_workspace(
        container_name="wizard-stack-coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        workspace_name="examplecom-workspace",
        template_name="ubuntu-vscode",
    )

    assert outcome.action == "adopted"
    assert renamed == [("examplecom-workspace-2026-11-01", "examplecom-workspace")]


def test_coder_backend_reads_filex_provisioner_lazily_from_state(tmp_path: Path) -> None:
    """The lifecycle builds backends before any phase runs, but the FileX phase
    creates its provisioner document before the Coder phase pushes the template.
    The backend therefore re-reads the state directory at push time — otherwise
    a first-run install bakes no door and the ~/shared mount only appears on a
    second pass."""
    from dokploy_wizard.state.models import STATE_FORMAT_VERSION, FilexProvisionerState
    from dokploy_wizard.state.store import write_filex_provisioner

    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        state_dir=tmp_path,
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    # Nothing on disk yet: no door, no token (the pack is off or unreconciled).
    assert backend._filex_internal_url() == ""
    assert backend._filex_provisioner_state() is None

    write_filex_provisioner(
        tmp_path,
        FilexProvisionerState(
            format_version=STATE_FORMAT_VERSION,
            username="wizard-provisioner",
            email="wizard-provisioner@filex.example.com",
            password="pw",
            user_id=7,
            token="prov-token-9",
            token_id=11,
        ),
    )
    # The document appeared mid-run (FileX phase before Coder phase): the push
    # sees it without the backend being rebuilt.
    assert backend._filex_internal_url() == "http://wizard-stack-filex:5212"
    assert backend._filex_provisioner_state() is not None
    assert backend._filex_provisioner_state().token == "prov-token-9"


def test_coder_backend_reads_gitea_provisioner_lazily_from_state(tmp_path: Path) -> None:
    """Same mid-run convergence as FileX: the Gitea phase seeds its provisioner
    before the Coder phase pushes the template in one process, so the backend
    re-reads the state directory at push time — otherwise a first-run install
    bakes no Gitea door and the identity lane only appears on a second pass."""
    from dokploy_wizard.state.models import STATE_FORMAT_VERSION, GiteaProvisionerState
    from dokploy_wizard.state.store import write_gitea_provisioner

    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        state_dir=tmp_path,
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    assert backend._gitea_internal_url() == ""
    assert backend._gitea_provisioner_state() is None

    write_gitea_provisioner(
        tmp_path,
        GiteaProvisionerState(
            format_version=STATE_FORMAT_VERSION,
            username="dokploy-wizard",
            email="dokploy-wizard@gitea.example.com",
            password="pw",
            token="gt-token-9",
        ),
    )
    assert backend._gitea_internal_url() == "http://wizard-stack-gitea:3000"
    assert backend._gitea_provisioner_state() is not None
    assert backend._gitea_provisioner_state().token == "gt-token-9"


def test_identity_sync_actions_scopes_to_wizard_sprung_accounts() -> None:
    # Scope is the state ledger plus this-pass claims: a row is wizard-owned
    # when its username AND primary email exactly match a current Coder user,
    # or when the ledger already carries it. Manual accounts (a different
    # email, never claimed), the drifting pre-fix rows, and the provisioner
    # itself are never touched.
    rows = [
        {"username": "clayton", "email": "owner@example.com", "active": True},
        {"username": "ghost", "email": "ghost@corp.example", "active": True},
        {"username": "returner", "email": "returner@corp.example", "active": False},
        {"username": "drifted", "email": "drifted@coder.wizard.local", "active": True},
        {"username": "operator-manual", "email": "ops@example.com", "active": True},
        {"username": "dokploy-wizard", "email": "dokploy-wizard@gitea.example.com", "active": True},
    ]
    coder_users = {
        "clayton": "owner@example.com",  # match: claimed, stays active
        "returner": "returner@corp.example",  # tracked + present: re-enable
        "drifted": "drifted@corp.example",  # email moved on: untracked row is not ours
    }

    actions, claimed = coder_module._identity_sync_actions(
        gitea_rows=rows,
        coder_users=coder_users,
        provisioner_username="dokploy-wizard",
        tracked={"ghost", "returner"},
    )

    # Present+active stays; tracked+deleted gets disabled; returned gets re-enabled.
    assert actions == [("ghost", False), ("returner", True)]
    # Claims land in the ledger for the next pass; drift and manual stay out.
    assert claimed == {"ghost", "returner", "clayton"}


def test_identity_sync_actions_treats_deleted_status_as_absent() -> None:
    actions, claimed = coder_module._identity_sync_actions(
        gitea_rows=[{"username": "gone", "email": "gone@corp.example", "active": True}],
        coder_users={},  # caller already dropped status == "deleted" rows
        provisioner_username="dokploy-wizard",
        tracked={"gone"},
    )
    # Measured: deleted Coder users are unqueryable, so the ledger's memory
    # is what lets a still-active Gitea account be recognised as ours and
    # disabled at all.
    assert actions == [("gone", False)]
    assert claimed == {"gone"}


def test_identity_sync_actions_untracks_fully_vanished_claims() -> None:
    # The demo-prop teardown lane: an operator deletes the Gitea account
    # outright, and the Coder user is gone too. A claim over an account that
    # exists nowhere is ledger noise — the next full reseed re-claims it when
    # the boot lane springs a fresh row. But a tracked login whose Coder user
    # still lives (workspace mid-boot, Gitea not yet sprung) must NOT be
    # dropped: that gap is exactly what the claim exists to survive.
    actions, claimed = coder_module._identity_sync_actions(
        gitea_rows=[
            {"username": "returning", "email": "r@corp.example", "active": True},
        ],
        coder_users={"returning": "r@corp.example", "respawn": "s@corp.example"},
        provisioner_username="dokploy-wizard",
        tracked={"demo", "respawn", "returning"},
    )
    assert actions == []  # 'demo' has no row to disable; nothing else differs
    assert claimed == {"returning", "respawn"}  # 'demo' fully gone: untracked


def test_sync_gitea_identities_patches_and_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, object]] = []

    def fake_coder_request(**kwargs: object) -> dict[str, object]:
        assert kwargs["method"] == "GET"
        assert kwargs["path"] == "/api/v2/users"
        # Measured at the v2.39.4 pin: this header spelling is the one Coder
        # accepts on the users API.
        assert kwargs["session_token"] == "session-123"
        return {
            "users": [
                {"username": "clayton", "email": "clayton@corp.example", "status": "active"},
                {"username": "returner", "email": "returner@corp.example", "status": "dormant"},
                {"username": "purged", "email": "purged@corp.example", "status": "deleted"},
            ]
        }

    def fake_gitea_request(**kwargs: object) -> tuple[int | None, object]:
        calls.append((str(kwargs["method"]), str(kwargs["path"]), kwargs.get("payload") or {}))
        assert kwargs["token"] == "gt-token-9"
        if kwargs["method"] == "GET":
            return 200, [
                {
                    "username": "dokploy-wizard",
                    "email": "dokploy-wizard@gitea.example.com",
                    "active": True,
                },
                {"username": "clayton", "email": "clayton@corp.example", "active": True},
                {"username": "purged", "email": "purged@corp.example", "active": True},
                {"username": "returner", "email": "returner@corp.example", "active": False},
            ]
        return 200, None

    monkeypatch.setattr(coder_module, "_coder_request", fake_coder_request)
    monkeypatch.setattr(coder_module, "_gitea_api_request", fake_gitea_request)

    # The ledger starts holding the account the lane sprung before its Coder
    # user was deleted (purged) and the one that later returned; clayton is a
    # fresh claim (username + email match the live roster).
    notes, claimed = coder_module._sync_gitea_identities(
        coder_hostname="coder.example.com",
        session_token="session-123",
        gitea_hostname="gitea.example.com",
        provisioner_token="gt-token-9",
        provisioner_username="dokploy-wizard",
        tracked={"purged", "returner"},
    )

    assert notes == [
        "Disabled Gitea account 'purged' (Coder user deleted).",
        "Re-enabled Gitea account 'returner' (Coder user returned).",
    ]
    # purged/returner carry over, clayton is claimed this pass.
    assert claimed == {"purged", "returner", "clayton"}
    assert calls[0] == ("GET", "/api/v1/admin/users?page=1", {})
    assert ("PATCH", "/api/v1/admin/users/purged", {"active": False}) in calls
    assert ("PATCH", "/api/v1/admin/users/returner", {"active": True}) in calls


def test_sync_gitea_identities_raises_when_patch_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    # A rejected PATCH must surface, not vanish: the caller degrades it to a
    # WARNING note, and the next pass retries — a silently ignored 405 would
    # pin the account in the wrong state forever.
    monkeypatch.setattr(
        coder_module,
        "_coder_request",
        lambda **kwargs: {"users": []},
    )
    monkeypatch.setattr(
        coder_module,
        "_gitea_admin_user_rows",
        lambda **kwargs: [{"username": "ghost", "email": "ghost@corp.example", "active": True}],
    )
    monkeypatch.setattr(
        coder_module,
        "_gitea_api_request",
        lambda **kwargs: (405, {"message": "Method Not Allowed"}),
    )

    with pytest.raises(coder_module.CoderError):
        coder_module._sync_gitea_identities(
            coder_hostname="coder.example.com",
            session_token="session-123",
            gitea_hostname="gitea.example.com",
            provisioner_token="gt-token-9",
            provisioner_username="dokploy-wizard",
            tracked={"ghost"},
        )


def test_gitea_identity_lane_is_baked_into_the_desktop_template() -> None:
    template = Path(
        "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    ).read_text(encoding="utf-8")

    # Guard + sentinels follow the FileX trick: the door renders empty when
    # the pack is off, and the *_SENTINEL__ markers stay out of the map.
    assert 'DOKPLOY_WIZARD_GITEA_URL="__DOKPLOY_WIZARD_GITEA_INTERNAL_URL__"' in template
    assert (
        'DOKPLOY_WIZARD_GITEA_URL_SENTINEL="__DOKPLOY_WIZARD_GITEA_INTERNAL_URL_SENTINEL__"'
        in template
    )
    assert "<<'GITEAPROV'" in template
    # Account spring through the admin API under the REAL coder email (identity
    # fix: no coder.wizard.local primary), must-change OFF (measured: a pending
    # must-change turns basic-auth API calls into 403), and the legacy
    # convention email is retained only as the migration marker.
    assert 'email = os.environ.get("DOKPLOY_GT_REAL_EMAIL", "").strip().lower()' in template
    assert 'legacy_email = login + "@coder.wizard.local"' in template
    assert '"must_change_password": False' in template
    assert '"/api/v1/admin/users", provisioner_auth' in template
    # Box-measured: GET /api/v1/admin/users/<name> is NOT routed (405; missing
    # names 404 from the redirect middleware), so the lane probes existence
    # through the paginated collection list instead.
    assert '"/api/v1/admin/users?page=%d" % page' in template
    assert "if len(rows) < 30" in template
    # The account password is the stack admin password (one operator
    # credential across the stack), baked from the replacement map and
    # re-synced through the admin API on every boot for wizard-owned accounts.
    assert (
        'DOKPLOY_WIZARD_GITEA_ACCOUNT_PASSWORD="__DOKPLOY_WIZARD_GITEA_ACCOUNT_PASSWORD__"'
        in template
    )
    assert 'password = os.environ["DOKPLOY_GT_PASSWORD"]' in template
    assert '"password": password, "must_change_password": False' in template
    # The owner's real email IS the primary login identity from creation
    # (box-measured on 28.4.0: an admin-API create with a real email returns it
    # verified+primary and it authenticates basic-auth). A pre-fix spring
    # (legacy primary) is migrated through PATCH /admin/users (200) and a
    # taken email (409) is tolerated, not fatal — the real email already rides
    # the account as a verified secondary that logs in.
    assert 'export DOKPLOY_GT_REAL_EMAIL="${data.coder_workspace_owner.me.email}"' in template
    assert '"/api/v1/admin/users/" + user_path, provisioner_auth, {"email": email}' in template
    assert "elif status == 409:" in template
    # One key per (user, workspace): title is the shared label, adoption is by
    # key material, replacement goes through the owner's own credentials.
    assert 'title = login + "-" + workspace' in template
    assert '/api/v1/users/" + user_path + "/keys' in template
    assert '/api/v1/admin/users/" + user_path + "/keys' in template
    assert '/api/v1/user/keys/%s' in template
    # ssh convenience over the overlay door, and git identity defaults.
    assert '"# BEGIN dokploy-wizard gitea"' in template
    assert "ssh-keyscan" in template
    assert '"git", "config", "--global", "user.name", login' in template
    # The private demo seed: created through the OWNER door (basic auth —
    # the admin token's owner field does not steer POST /api/v1/user/repos,
    # measured), explicit private, adopted untouched when it already stands,
    # and the seed push only ever lands in an empty repo over the 'gitea'
    # SSH alias with the workspace's own key.
    assert 'demo = "wizard-demo"' in template
    assert '"/api/v1/repos/" + user_path + "/" + demo, owner_basic' in template
    assert '"POST", "/api/v1/user/repos", owner_basic' in template
    assert '"name": demo, "private": True' in template
    assert 'note("adopted the existing \'" + demo + "\' repo")' in template
    assert 'repo.get("empty")' in template
    assert '"git@gitea:" + login + "/" + demo + ".git"' in template
    # The lane must never hold the boot hostage: backgrounded, log to file.
    assert ") > /tmp/gitea-identity.log 2>&1 &" in template


@pytest.mark.parametrize("sync_failure", (False, True))
def test_ensure_application_ready_runs_gitea_identity_sync_and_degrades_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sync_failure: bool,
) -> None:
    from dokploy_wizard.state.models import STATE_FORMAT_VERSION, GiteaProvisionerState

    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        gitea_provisioner=GiteaProvisionerState(
            format_version=STATE_FORMAT_VERSION,
            username="dokploy-wizard",
            email="dokploy-wizard@gitea.example.com",
            password="pw",
            token="gt-token-9",
        ),
        gitea_hostname="gitea.example.com",
        state_dir=tmp_path,
        client=cast(DokployCoderApi, FakeCoderApi()),
    )

    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: False)
    monkeypatch.setattr(coder_module, "_create_coder_first_user", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module,
        "_coder_container_name",
        lambda service_name: "wizard-stack-coder-container",
    )
    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_template_version_names", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_copy_template_into_container", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_push_default_template", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda **kwargs: coder_module.DefaultWorkspaceOutcome(action="exists"),
    )
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(
        coder_module,
        "_coder_roster",
        lambda **kwargs: {"clayton": "clayton@example.com"},
    )
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )

    sync_calls: list[dict[str, object]] = []

    def fake_sync(**kwargs: object) -> tuple[list[str], set[str]]:
        sync_calls.append(dict(kwargs))
        if sync_failure:
            raise coder_module.CoderError("HTTP 500")
        return (
            ["Disabled Gitea account 'purged' (Coder user deleted)."],
            {"purged", "clayton"},
        )

    monkeypatch.setattr(coder_module, "_sync_gitea_identities", fake_sync)

    notes = backend.ensure_application_ready()

    # The provisioner document baked at construction (plus the pack hostname)
    # drives the sync directly: no re-read of a missing state file needed.
    # The ledger starts empty (no state file yet) and the sync's claim set is
    # persisted back so deletions stay visible on later passes.
    assert sync_calls == [
        {
            "coder_hostname": "coder.example.com",
            "session_token": "session-123",
            "gitea_hostname": "gitea.example.com",
            "provisioner_token": "gt-token-9",
            "provisioner_username": "dokploy-wizard",
            "tracked": set(),
            # The roster is read once per pass and handed to every surface.
            "coder_users": {"clayton": "clayton@example.com"},
            # The lane seeds missing accounts too, so the stack password rides along.
            "password": "ChangeMeSoon",
            # No CODER_COLLABORATOR_PASSWORD_* keys configured: the ADR 0016
            # map is empty and the align pass is inert (behavior identical).
            "collaborator_passwords": {},
        }
    ]
    if sync_failure:
        assert any(note.startswith("Skipped Gitea identity sync:") for note in notes)
        assert "Disabled Gitea account 'purged' (Coder user deleted)." not in notes
        assert not (tmp_path / "gitea-identities.json").exists()
    else:
        assert "Disabled Gitea account 'purged' (Coder user deleted)." in notes
        from dokploy_wizard.state.store import load_gitea_identities

        ledger = load_gitea_identities(tmp_path)
        assert ledger is not None
        assert ledger.usernames == ("clayton", "purged")


def test_sync_filex_identities_pre_stands_free_logins_and_spares_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pre-flight mirrors the boot lane: email match adopts, any other
    owner of the username is left alone, only free logins are created."""
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    def fake_request(*, hostname, method, path, token, body=None):  # noqa: ANN001, ANN003
        calls.append((method, path, body))
        if method == "GET":
            return (
                200,
                {
                    "users": [
                        {"id": 1, "username": "person", "email": "Person@Example.com"},
                        {"id": 2, "username": "bob", "email": "bob@manual.test"},
                        {"id": 3, "username": "legacy", "email": "legacy@coder.wizard.local"},
                    ]
                },
            )
        return (201, {"id": 4})

    monkeypatch.setattr(coder_module, "_filex_api_request", fake_request)

    notes = coder_module._sync_filex_identities(
        hostname="files.example.com",
        provisioner_token="fx-token",
        coder_users={
            "person": "person@example.com",  # row already standing for the person
            "bob": "bob@example.com",  # manual account owns the login
            "legacy": "legacy@example.com",  # pre-fix twin row owns the login
            "carol": "carol@example.com",  # free login: created
        },
        password="StackPw123",
    )

    assert notes == ["Created FileX account 'carol' (identity pre-flight)."]
    creates = [call for call in calls if call[0] == "POST"]
    assert creates == [
        (
            "POST",
            "/api/admin/users",
            {
                "email": "carol@example.com",
                "username": "carol",
                "role": "user",
                "password": "StackPw123",
            },
        )
    ]


def test_sync_filex_identities_provisions_private_storage_per_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR 0018 addendum: each roster person gets a Private-<login> storage
    (same bucket, versioned prefix) with RBAC on and an owner grant."""
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    def fake_request(*, hostname, method, path, token, body=None):  # noqa: ANN001, ANN003
        calls.append((method, path, body))
        if path == "/api/admin/users":
            return (200, {"users": [{"id": 3, "username": "carol", "email": "carol@example.com"}]})
        if path == "/api/admin/storages" and method == "GET":
            return (200, [{"id": 1, "name": "Shared", "rbac_enabled": True}])
        if path == "/api/admin/grants":
            return (200, {"grants": []})
        if path == "/api/admin/storages" and method == "POST":
            return (201, {"id": 2, "name": "Private-carol", "rbac_enabled": False})
        return (200, None)

    monkeypatch.setattr(coder_module, "_filex_api_request", fake_request)

    notes = coder_module._sync_filex_identities(
        hostname="files.example.com",
        provisioner_token="fx-token",
        coder_users={"carol": "carol@example.com"},
        password="StackPw123",
        s3_endpoint_url="http://wizard-stack-seaweedfs:8333",
        s3_access_key="ak",
        s3_secret_key="sk",
    )

    assert "Provisioned FileX private storage 'Private-carol'." in notes
    assert "Granted 'carol' owner on their FileX private storage." in notes
    (create,) = [call for call in calls if call[0] == "POST" and call[1] == "/api/admin/storages"]
    assert create[2] == {
        "name": "Private-carol",
        "driver": "s3",
        "mount_path": "/",
        "config": {
            "bucket": "filex",
            "prefix": "private/carol",
            "endpoint": "http://wizard-stack-seaweedfs:8333",
            "region": "us-east-1",
            "path_style": True,
            "access_key": "ak",
            "secret_key": "sk",
        },
    }
    assert ("PATCH", "/api/admin/storages/2", {"rbac_enabled": True}) in calls
    assert (
        "POST",
        "/api/files/permissions",
        {"path": "Private-carol://", "user_id": 3, "level": "owner"},
    ) in calls


def test_sync_filex_identities_private_lane_repairs_sync_and_prunes_to_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR 0018 addendum: a sync=failed row gets the full config back and an
    armed re-sync; the owner's own grant is kept even for an admin person
    (uniform posture — every private row carries exactly one owner grant),
    while foreign group grants are pruned off the row."""
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    def fake_request(*, hostname, method, path, token, body=None):  # noqa: ANN001, ANN003
        calls.append((method, path, body))
        if path == "/api/admin/users":
            return (
                200,
                {"users": [{"id": 1, "username": "admin", "email": "admin@example.com", "role": "admin"}]},
            )
        if path == "/api/admin/storages" and method == "GET":
            return (
                200,
                [
                    {
                        "id": 2,
                        "name": "Private-admin",
                        "rbac_enabled": True,
                        "last_sync_state": "failed",
                    }
                ],
            )
        if path == "/api/admin/grants":
            return (
                200,
                {
                    "grants": [
                        {"id": 5, "kind": "user", "storage_id": 2, "user_id": 1, "level": "owner"},
                        {"id": 7, "kind": "group", "storage_id": 2, "group_id": 1, "level": "editor"},
                    ]
                },
            )
        return (200, None)

    monkeypatch.setattr(coder_module, "_filex_api_request", fake_request)

    notes = coder_module._sync_filex_identities(
        hostname="files.example.com",
        provisioner_token="fx-token",
        coder_users={"admin": "admin@example.com"},
        password="StackPw123",
        s3_endpoint_url="http://wizard-stack-seaweedfs:8333",
        s3_access_key="ak",
        s3_secret_key="sk",
    )

    assert any(note.startswith("Re-armed FileX private storage 'Private-admin'") for note in notes)
    assert sum("stray" in note for note in notes) == 1
    assert not any(
        method == "POST" and path == "/api/files/permissions" for method, path, _ in calls
    )
    repair = next(
        (body for method, path, body in calls if method == "PATCH" and path == "/api/admin/storages/2")
    )
    assert repair is not None
    assert repair["mount_path"] == "/"
    config = cast(dict[str, object], repair["config"])
    assert config["access_key"] == "ak"
    assert config["prefix"] == "private/admin"
    assert ("POST", "/api/admin/storages/2/sync", None) in calls
    assert ("DELETE", "/api/files/permissions/groups/7", None) in calls
    assert ("DELETE", "/api/files/permissions/5", None) not in calls


def test_sync_filex_identities_private_lane_grants_admin_uniformly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chip-free admin experiment (2026-12-10) measured that a zero-grant
    NON-admin cannot reach their private row at all, so the lane converges
    every person — the deployer admin included — onto the same one-owner-grant
    posture instead of special-casing the admin row grant-free."""
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    def fake_request(*, hostname, method, path, token, body=None):  # noqa: ANN001, ANN003
        calls.append((method, path, body))
        if path == "/api/admin/users":
            return (
                200,
                {"users": [{"id": 1, "username": "admin", "email": "admin@example.com", "role": "admin"}]},
            )
        if path == "/api/admin/storages" and method == "GET":
            return (200, [{"id": 2, "name": "Private-admin", "rbac_enabled": True, "last_sync_state": "ok"}])
        if path == "/api/admin/grants":
            return (200, {"grants": []})
        return (200, None)

    monkeypatch.setattr(coder_module, "_filex_api_request", fake_request)

    notes = coder_module._sync_filex_identities(
        hostname="files.example.com",
        provisioner_token="fx-token",
        coder_users={"admin": "admin@example.com"},
        password="StackPw123",
        s3_endpoint_url="http://wizard-stack-seaweedfs:8333",
        s3_access_key="ak",
        s3_secret_key="sk",
    )
    assert "Granted 'admin' owner on their FileX private storage." in notes
    assert (
        "POST",
        "/api/files/permissions",
        {"path": "Private-admin://", "user_id": 1, "level": "owner"},
    ) in calls


def test_sync_filex_identities_private_lane_is_idempotent_and_inert_without_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    def fake_request(*, hostname, method, path, token, body=None):  # noqa: ANN001, ANN003
        calls.append((method, path, body))
        if path == "/api/admin/users":
            return (200, {"users": [{"id": 3, "username": "carol", "email": "carol@example.com"}]})
        if path == "/api/admin/storages" and method == "GET":
            return (200, [{"id": 2, "name": "Private-carol", "rbac_enabled": True}])
        if path == "/api/admin/grants":
            return (200, {"grants": [{"storage_id": 2, "user_id": 3}]})
        return (200, None)

    monkeypatch.setattr(coder_module, "_filex_api_request", fake_request)

    converged = coder_module._sync_filex_identities(
        hostname="files.example.com",
        provisioner_token="fx-token",
        coder_users={"carol": "carol@example.com"},
        password="StackPw123",
        s3_endpoint_url="http://wizard-stack-seaweedfs:8333",
        s3_access_key="ak",
        s3_secret_key="sk",
    )
    assert converged == []
    assert not any(method == "POST" and path != "/api/admin/users" for method, path, _ in calls)

    # Without the backend triple the whole lane stays inert (legacy callers).
    calls.clear()
    inert = coder_module._sync_filex_identities(
        hostname="files.example.com",
        provisioner_token="fx-token",
        coder_users={"carol": "carol@example.com"},
        password="StackPw123",
    )
    assert inert == []
    assert [path for _, path, _ in calls] == ["/api/admin/users"]


def test_sync_filex_identities_mirrors_casdoor_gate_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR 0018 checkbox bridge: a person wearing the Casdoor `team` group
    joins the FileX `team` group on the same pass; people without it are
    untouched; a converged pass says nothing."""
    calls: list[tuple[str, str, dict[str, object] | None]] = []
    members = [{"user_id": 1}]  # only the seeded deployer admin so far

    def fake_request(*, hostname, method, path, token, body=None):  # noqa: ANN001, ANN003
        calls.append((method, path, body))
        if path == "/api/admin/users":
            return (
                200,
                {
                    "users": [
                        {"id": 1, "username": "admin", "email": "admin@example.com", "role": "admin"},
                        {"id": 2, "username": "nina", "email": "nina@example.com", "role": "user"},
                        {"id": 3, "username": "omar", "email": "omar@example.com", "role": "user"},
                    ]
                },
            )
        if path == "/api/admin/groups":
            return (200, {"groups": [{"id": 7, "name": "team", "member_count": len(members)}]})
        if path == "/api/admin/groups/7":
            return (200, {"group": {"id": 7, "name": "team"}, "members": members, "grants": []})
        if path == "/api/admin/groups/7/members":
            members.extend({"user_id": int(uid)} for uid in (body or {}).get("user_ids", []))
            return (200, None)
        if path == "/api/admin/storages" and method == "GET":
            return (
                200,
                [
                    {"id": 4, "name": "Private-nina", "rbac_enabled": True, "last_sync_state": "ok"},
                    {"id": 5, "name": "Private-omar", "rbac_enabled": True, "last_sync_state": "ok"},
                    {"id": 6, "name": "Private-clayton", "rbac_enabled": True, "last_sync_state": "ok"},
                ],
            )
        if path == "/api/admin/grants":
            return (
                200,
                {
                    "grants": [
                        {"id": 1, "kind": "user", "storage_id": 4, "user_id": 2, "level": "owner"},
                        {"id": 2, "kind": "user", "storage_id": 5, "user_id": 3, "level": "owner"},
                        {"id": 3, "kind": "user", "storage_id": 6, "user_id": 1, "level": "owner"},
                    ]
                },
            )
        return (200, None)

    monkeypatch.setattr(coder_module, "_filex_api_request", fake_request)

    notes = coder_module._sync_filex_identities(
        hostname="files.example.com",
        provisioner_token="fx-token",
        coder_users={
            "clayton": "admin@example.com",
            "nina": "nina@example.com",
            "omar": "omar@example.com",
        },
        password="StackPw123",
        s3_endpoint_url="http://wizard-stack-seaweedfs:8333",
        s3_access_key="ak",
        s3_secret_key="sk",
        shared_gate_group="team",
        casdoor_groups={"clayton": set(), "nina": {"team"}, "omar": set()},
    )

    assert "Mirrored Casdoor group 'team': joined 'nina' in FileX." in notes
    (join,) = [call for call in calls if call[0] == "POST" and call[1] == "/api/admin/groups/7/members"]
    assert join[2] == {"user_ids": [2]}

    # Converged: nina's row is in the member list, the next pass says nothing.
    calls.clear()
    converged = coder_module._sync_filex_identities(
        hostname="files.example.com",
        provisioner_token="fx-token",
        coder_users={
            "clayton": "admin@example.com",
            "nina": "nina@example.com",
            "omar": "omar@example.com",
        },
        password="StackPw123",
        s3_endpoint_url="http://wizard-stack-seaweedfs:8333",
        s3_access_key="ak",
        s3_secret_key="sk",
        shared_gate_group="team",
        casdoor_groups={"clayton": set(), "nina": {"team"}, "omar": set()},
    )
    assert converged == []


def test_sync_filex_identities_lane_inert_without_group_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-federated passes (casdoor_groups None) never touch the group lane,
    and an empty gate-group name opts out even with the signal present."""
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    def fake_request(*, hostname, method, path, token, body=None):  # noqa: ANN001, ANN003
        calls.append((method, path, body))
        if path == "/api/admin/users":
            return (200, {"users": [{"id": 2, "username": "nina", "email": "nina@example.com"}]})
        return (200, None)

    monkeypatch.setattr(coder_module, "_filex_api_request", fake_request)

    coder_module._sync_filex_identities(
        hostname="files.example.com",
        provisioner_token="fx-token",
        coder_users={"nina": "nina@example.com"},
        password="StackPw123",
        shared_gate_group="team",
        casdoor_groups=None,
    )
    # The S3 triple is absent, so the private lane stays inert too; the point
    # stands: the group lane is never touched without a signal.
    assert [path for _, path, _ in calls] == ["/api/admin/users"]


def test_sync_filex_identities_raises_when_list_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        coder_module, "_filex_api_request", lambda **kwargs: (401, {"detail": "nope"})
    )
    with pytest.raises(coder_module.CoderError, match="HTTP 401"):
        coder_module._sync_filex_identities(
            hostname="files.example.com",
            provisioner_token="fx-token",
            coder_users={"bob": "bob@example.com"},
            password="pw",
        )


def test_ensure_application_ready_fans_identity_sync_out_and_isolates_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """One roster, three surfaces: a broken surface notes, the others run."""
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        state_dir=tmp_path,
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: False)
    monkeypatch.setattr(coder_module, "_create_coder_first_user", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module, "_coder_container_name", lambda service_name: "container"
    )
    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_template_version_names", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_copy_template_into_container", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_push_default_template", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda **kwargs: coder_module.DefaultWorkspaceOutcome(action="exists"),
    )
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )
    monkeypatch.setattr(
        coder_module,
        "_coder_roster",
        lambda **kwargs: {"clayton": "clayton@example.com"},
    )

    seen: list[str] = []

    def gitea_lane(session_token, coder_users=None):  # noqa: ANN001, ANN003
        seen.append("gitea")
        return ["Gitea lane note."]

    def filex_lane(coder_users, casdoor_groups=None):  # noqa: ANN001, ANN003
        seen.append("filex")
        raise coder_module.CoderError("HTTP 503")

    def litellm_lane(coder_users):  # noqa: ANN001
        seen.append("litellm")
        return ["Created LiteLLM user 'clayton' (proxy_admin)."]

    monkeypatch.setattr(backend, "_sync_gitea_identities", gitea_lane)
    monkeypatch.setattr(backend, "_sync_filex_identities", filex_lane)
    monkeypatch.setattr(backend, "_sync_litellm_identities", litellm_lane)

    notes = backend.ensure_application_ready()

    assert seen == ["gitea", "filex", "litellm"]
    assert "Gitea lane note." in notes
    assert "Created LiteLLM user 'clayton' (proxy_admin)." in notes
    assert any(note.startswith("Skipped FileX identity sync:") for note in notes)


def test_ensure_application_ready_bootstraps_first_user_with_shared_admin_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    first_user_calls: list[tuple[str, str, str]] = []
    login_calls: list[tuple[str, str, str]] = []
    template_copy_calls: list[tuple[str, str, str]] = []
    template_replacements_by_name: dict[str, dict[str, str] | None] = {}
    template_push_calls: list[tuple[str, str, str, str]] = []
    ensure_workspace_calls: list[tuple[str, str, str, str, str]] = []
    secret_sync_calls: list[tuple[str, str, str, str | None]] = []

    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: False)
    monkeypatch.setattr(
        coder_module,
        "_create_coder_first_user",
        lambda *, hostname, email, password: first_user_calls.append((hostname, email, password)),
    )
    monkeypatch.setattr(
        coder_module,
        "_coder_login",
        lambda *, hostname, email, password: login_calls.append((hostname, email, password))
        or "session-123",
    )
    monkeypatch.setattr(
        coder_module,
        "_coder_container_name",
        lambda service_name: "wizard-stack-coder-container",
    )
    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_template_version_names", lambda **kwargs: ())
    monkeypatch.setattr(
        coder_module,
        "_sync_hermes_workspace_secrets",
        lambda **kwargs: secret_sync_calls.append(
            (
                str(kwargs["container_name"]),
                str(kwargs["hermes_inference_provider"]),
                str(kwargs["hermes_model"]),
                kwargs["ai_default_api_key"],
            )
        ),
    )
    monkeypatch.setattr(
        coder_module,
        "_copy_template_into_container",
        lambda *,
        container_name,
        template_dir,
        template_name,
        replacements: template_copy_calls.append((container_name, str(template_dir), template_name))
        or template_replacements_by_name.setdefault(template_name, replacements),
    )
    monkeypatch.setattr(
        coder_module,
        "_push_default_template",
        lambda *,
        container_name,
        hostname,
        session_token,
        template_name,
        template_version_name=None: template_push_calls.append(
            (container_name, hostname, session_token, template_name)
        ),
    )
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda *,
        container_name,
        hostname,
        session_token,
        workspace_name,
        template_name: ensure_workspace_calls.append(
            (container_name, hostname, session_token, workspace_name, template_name)
        )
        or coder_module.DefaultWorkspaceOutcome(action="created"),
    )
    monkeypatch.setattr(
        coder_module,
        "_default_workspace_name",
        lambda hostname: "openmergeme-workspace",
    )
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_coder_roster", lambda **kwargs: {})
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )

    notes = backend.ensure_application_ready()

    assert first_user_calls == [("coder.example.com", "admin@openmerge.me", "ChangeMeSoon")]
    assert login_calls == [("coder.example.com", "admin@openmerge.me", "ChangeMeSoon")]
    assert template_copy_calls == [
        (
            "wizard-stack-coder-container",
            str(coder_module._default_template_dir()),
            coder_module._default_template_name(),
        ),
    ]
    assert template_push_calls == [
        (
            "wizard-stack-coder-container",
            "coder.example.com",
            "session-123",
            coder_module._default_template_name(),
        ),
    ]
    assert template_replacements_by_name[coder_module._default_hermes_desktop_template_name()] == {
        "__DOKPLOY_WIZARD_SHARED_NETWORK_NAME__": "wizard-stack-shared",
        "__DOKPLOY_WIZARD_HERMES_INFERENCE_PROVIDER__": "dokploy-litellm",
        "__DOKPLOY_WIZARD_HERMES_MODEL__": "opencode-go/deepseek-v4.1-flash",
        "__DOKPLOY_WIZARD_HERMES_BASE_URL__": "http://wizard-stack-shared-litellm:4000",
        "__DOKPLOY_WIZARD_HERMES_API_KEY__": "",
        # The webapp needs no hostname token: Coder's subdomain app routing derives the
        # app hostname itself and the dashboard accepts any Host (measured on the box),
        # so this template gets the Coder origin for the community WebUI and nothing more.
        "__DOKPLOY_WIZARD_CODER_PUBLIC_ORIGIN__": "https://coder.example.com",
        # ADR 0019: no tile passwords anymore (they were the shared crown-
        # jewel secret in every collaborator's workspace file). The typed-sudo
        # toggle rides here alone, off by default with an empty password bake.
        "__DOKPLOY_WIZARD_WORKSPACE_SUDO_PASSWORD__": "0",
        "__DOKPLOY_WIZARD_SUDO_PASSWORD__": "",
        # The browser-hosted Desktop has not shipped in a release, so this template
        # installs the channel that carries it. Only this one: an unreleased channel is
        # not a decision to make on behalf of the other Hermes templates.
        "__DOKPLOY_WIZARD_HERMES_INSTALL_CHANNEL__": "main",
        "__DOKPLOY_WIZARD_LITELLM_FALLBACK_MODELS_JSON__": _expected_coder_fallback_models_json_escaped(),
        "__DOKPLOY_WIZARD_LITELLM_ISSUER_KEY__": "",
        # This backend was built without a FileX provisioner: the pack is off,
        # so both door values render empty and the startup script skips ~/shared.
        "__DOKPLOY_WIZARD_FILEX_INTERNAL_URL__": "",
        "__DOKPLOY_WIZARD_FILEX_PROVISIONER_TOKEN__": "",
        # The FileX account password rides the stack admin password whenever
        # the lane is armed (the account IS the person, one credential).
        "__DOKPLOY_WIZARD_FILEX_ACCOUNT_PASSWORD__": "ChangeMeSoon",
        # ADR 0018: the folder:group map rides even with the pack off (the
        # lane is armed by the URL/token guards above, not by this value).
        "__DOKPLOY_WIZARD_FILEX_SHARED_FOLDERS__": "Shared:team",
        # Same for the Gitea identity lane: no provisioner document, so the
        # GITEAPROV boot lane is disabled and the coder phase runs no sync.
        "__DOKPLOY_WIZARD_GITEA_INTERNAL_URL__": "",
        "__DOKPLOY_WIZARD_GITEA_PUBLIC_HOST__": "",
        "__DOKPLOY_WIZARD_GITEA_PROVISIONER_TOKEN__": "",
        # The Gitea account password rides the stack admin password whenever
        # the lane is armed (see the identity-lane template test).
        "__DOKPLOY_WIZARD_GITEA_ACCOUNT_PASSWORD__": "ChangeMeSoon",
        # Default policy lane: deny for new users, empty allowlist, the
        # seeded admin login derived from the admin email, and the sentinel
        # deny model the sweep and the template both recognize.
        "__DOKPLOY_WIZARD_LITELLM_ALLOW_NEW_USERS__": "false",
        "__DOKPLOY_WIZARD_LITELLM_ALLOWED_USERS__": "",
        "__DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN__": "admin",
        "__DOKPLOY_WIZARD_LITELLM_DENY_MODEL__": "dokploy-wizard-model-access-denied",
        "__DOKPLOY_WIZARD_LITELLM_GRANTED_MODELS__": "all-access",
    }
    assert "ubuntu-vscode-openwork" not in template_replacements_by_name
    assert "ubuntu-vscode-pi-web" not in template_replacements_by_name
    assert ensure_workspace_calls == [
        (
            "wizard-stack-coder-container",
            "coder.example.com",
            "session-123",
            "openmergeme-workspace",
            coder_module._default_template_name(),
        )
    ]
    assert secret_sync_calls == [
        (
            "wizard-stack-coder-container",
            "dokploy-litellm",
            "opencode-go/deepseek-v4.1-flash",
            None,
        )
    ]
    assert notes == (
        "Provisioned initial Coder admin for 'admin@openmerge.me'.",
        "Seeded default Coder template 'ubuntu-vscode-hermes-desktop'.",
        "Created default Coder workspace 'openmergeme-workspace' for 'admin@openmerge.me'.",
    )


def _write_coder_hash_checkpoint(
    state_dir: Path, *, service_name: str, compose_file: object
) -> None:
    rendered_compose = getattr(compose_file, "compose_file", compose_file)
    env_specs = getattr(compose_file, "env_specs", ())
    assert isinstance(rendered_compose, str)
    write_applied_checkpoint(
        state_dir,
        AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint="fingerprint",
            completed_steps=("coder",),
            compose_artifact_hashes={
                service_name: ComposeArtifactHashState.from_rendered_compose(
                    service_id=service_name,
                    rendered_compose=rendered_compose,
                    env_specs=env_specs,
                )
            },
        ),
    )

_GATEWAY_KEY_TEMPLATE_DIRS = (
    "default-ubuntu-vscode-hermes-desktop",
)


@pytest.mark.parametrize("template_dir", _GATEWAY_KEY_TEMPLATE_DIRS)
def test_workspace_key_mint_block_is_baked_into_gateway_key_templates(template_dir: str) -> None:
    template = Path(f"templates/coder/{template_dir}/main.tf").read_text(encoding="utf-8")

    # The issuer token survives as a sentinel when the wizard seeded no issuer,
    # and the guard rejects both the empty value and a sentinel that is never
    # substituted (comparing against a second copy of the replaced marker would
    # compare the real key to itself and skip minting forever).
    assert 'DOKPLOY_WIZARD_LITELLM_ISSUER_KEY="__DOKPLOY_WIZARD_LITELLM_ISSUER_KEY__"' in template
    assert 'DOKPLOY_WIZARD_LITELLM_ISSUER_KEY_SENTINEL="__DOKPLOY_WIZARD_LITELLM_ISSUER_KEY_SENTINEL__"' in template
    assert '"$DOKPLOY_WIZARD_LITELLM_ISSUER_KEY_SENTINEL" ' in template + " "
    assert "<<'MINTPY'" in template
    # Deterministic child token: issuer + the owner-scoped label, so restarts
    # adopt the existing key and issuer rotations re-mint without bookkeeping.
    # A bare workspace name would collide across owners (Coder names are
    # unique per owner), letting a second owner's "dev" adopt the first's key.
    assert 'token = "sk-" + hashlib.sha256((issuer + ":" + label).encode()).hexdigest()[:40]' in template
    # ADR 0017: the mint carries the person's whole identity tuple — the
    # owner email (metadata.casdoor_user) from the workspace owner data source,
    # and the personal team first, with a teamless retry so a not-yet- stood-up
    # team can never push a denied owner onto the shared baked key.
    assert 'DOKPLOY_WORKSPACE_OWNER_EMAIL="${data.coder_workspace_owner.me.email}"' in template
    assert 'mint_metadata["casdoor_user"] = owner_email' in template
    assert 'if with_team:\n            payload["team_id"] = "user-" + owner.lower()' in template
    assert "mint_generate(with_team=False)" in template
    assert 'label = owner + "-" + workspace' in template
    # The identity comes from Coder itself: owner AND workspace, so LiteLLM
    # spend attributes per person and machine by construction.
    assert '"${data.coder_workspace.me.name}"' in template
    assert '"${data.coder_workspace_owner.me.name}"' in template
    assert '"key_alias": "coder-" + label' in template
    assert '"user_id": owner,' in template
    assert '"coder_owner": owner' in template
    # The grant is the wizard's named access group, read from the baked
    # replacement marker (single source: WORKSPACE_KEY_GRANTED_MODELS); the
    # deny lane is a sentinel model the gateway does not deploy. The Python
    # sweep pins the same constant, so template and admin-side re-scope can
    # never drift apart silently.
    assert (
        'DOKPLOY_WIZARD_LITELLM_GRANTED_MODELS="__DOKPLOY_WIZARD_LITELLM_GRANTED_MODELS__"'
        in template
    )
    assert 'os.environ.get("DOKPLOY_WIZARD_LITELLM_GRANTED_MODELS", "").split(",")' in template
    assert '"models": models,' in template
    assert WORKSPACE_KEY_GRANTED_MODELS == ("all-access",)
    assert WORKSPACE_KEY_DENY_MODEL == "dokploy-wizard-model-access-denied"
    # Per-user model access policy (baked at seed time): the flag, the
    # allowlist, and the always-exempt seeded admin login. A denied owner
    # mints against the deny model instead of falling back to the shared
    # baked key, which would bypass the policy entirely.
    assert (
        'DOKPLOY_WIZARD_LITELLM_ALLOW_NEW_USERS="__DOKPLOY_WIZARD_LITELLM_ALLOW_NEW_USERS__"'
        in template
    )
    assert (
        'DOKPLOY_WIZARD_LITELLM_ALLOWED_USERS="__DOKPLOY_WIZARD_LITELLM_ALLOWED_USERS__"'
        in template
    )
    assert (
        'DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN="__DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN__"' in template
    )
    assert 'DOKPLOY_WIZARD_LITELLM_DENY_MODEL="__DOKPLOY_WIZARD_LITELLM_DENY_MODEL__"' in template
    assert 'or owner.lower() in allowed_users' in template
    assert 'admin_login and owner.lower() == admin_login' in template
    assert 'models = [deny_model]' in template
    # Info-then-generate with a final re-info: any refusal (permissions, alias
    # collision, gateway unreachable) leaves the variable empty and the baked
    # shared template key in play.
    assert 'mint_request("GET", "/key/info?key=" + token)' in template
    assert 'mint_request(' in template
    assert '|| DOKPLOY_WIZARD_WORKSPACE_API_KEY=""' in template
    assert "import hashlib, json, os, urllib.error, urllib.request" in template
    # Policy-mismatch lane: the issuer route set has /key/delete but no
    # /key/update, so a moved policy — or a key predating the coder- alias /
    # owner attribution — swaps the mint under the same deterministic token
    # (spend attribution survives the swap). Unknown fields are spared: only
    # a visible mismatch retires.
    assert 'current_models != sorted(str(item) for item in models)' in template
    assert 'current_alias != expected_alias' in template
    assert 'current_user != owner' in template
    assert 'mint_request("POST", "/key/delete", {"keys": [token]})' in template
    # Upgrade path: the pre owner-scoping token (issuer + bare workspace) is
    # deterministic too, so retire it once the scoped key stands — otherwise
    # the sweep's workspace-key spare strands the old-format key forever.
    assert (
        'old_token = "sk-" + hashlib.sha256((issuer + ":" + workspace).encode())'
        ".hexdigest()[:40]"
    ) in template
    assert 'mint_request("POST", "/key/delete", {"keys": [old_token]})' in template



def test_workspace_issuer_key_flows_into_gateway_key_template_replacements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        hermes_inference_provider="openai",
        hermes_model="unsloth-active",
        ai_default_api_key="litellm-coder-hermes-key",
        workspace_issuer_api_key="sk-litellm-coder-workspace-issuer-provided",
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    template_replacements_by_name: dict[str, dict[str, str] | None] = {}

    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: False)
    monkeypatch.setattr(coder_module, "_create_coder_first_user", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module,
        "_coder_container_name",
        lambda service_name: "wizard-stack-coder-container",
    )
    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_template_version_names", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )
    monkeypatch.setattr(
        coder_module,
        "_copy_template_into_container",
        lambda *,
        container_name,
        template_dir,
        template_name,
        replacements: template_replacements_by_name.setdefault(template_name, replacements),
    )
    monkeypatch.setattr(coder_module, "_push_default_template", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda **kwargs: coder_module.DefaultWorkspaceOutcome(action="exists"),
    )
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_coder_roster", lambda **kwargs: {})
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )

    backend.ensure_application_ready()

    for name in (coder_module._default_template_name(),):
        replacements = template_replacements_by_name[name]
        assert replacements is not None
        assert (
            replacements["__DOKPLOY_WIZARD_LITELLM_ISSUER_KEY__"]
            == "sk-litellm-coder-workspace-issuer-provided"
        )
        # Default policy: deny for new users, empty allowlist, the seeded
        # admin login derived from the admin email, and the sentinel deny
        # model the sweep and the template both recognize.
        assert replacements["__DOKPLOY_WIZARD_LITELLM_ALLOW_NEW_USERS__"] == "false"
        assert replacements["__DOKPLOY_WIZARD_LITELLM_ALLOWED_USERS__"] == ""
        assert replacements["__DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN__"] == "admin"
        assert replacements["__DOKPLOY_WIZARD_LITELLM_DENY_MODEL__"] == WORKSPACE_KEY_DENY_MODEL
    # Post-collapse there is exactly one seeded template; nothing else carries tokens.
    assert set(template_replacements_by_name) == {coder_module._default_template_name()}


def test_workspace_key_policy_replacements_bake_operator_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="owner@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        hermes_inference_provider="openai",
        hermes_model="unsloth-active",
        ai_default_api_key="litellm-coder-hermes-key",
        workspace_issuer_api_key="sk-litellm-coder-workspace-issuer-provided",
        litellm_allow_new_users=True,
        litellm_allowed_users=("Bob", "jo-ho"),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    template_replacements_by_name: dict[str, dict[str, str] | None] = {}

    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: False)
    monkeypatch.setattr(coder_module, "_create_coder_first_user", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module,
        "_coder_container_name",
        lambda service_name: "wizard-stack-coder-container",
    )
    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_template_version_names", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module,
        "_migrate_retired_template_workspaces",
        lambda **kwargs: (),
    )
    monkeypatch.setattr(
        coder_module,
        "_copy_template_into_container",
        lambda *,
        container_name,
        template_dir,
        template_name,
        replacements: template_replacements_by_name.setdefault(template_name, replacements),
    )
    monkeypatch.setattr(coder_module, "_push_default_template", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda **kwargs: coder_module.DefaultWorkspaceOutcome(action="exists"),
    )
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_coder_roster", lambda **kwargs: {})

    backend.ensure_application_ready()

    replacements = template_replacements_by_name[coder_module._default_template_name()]
    assert replacements is not None
    assert replacements["__DOKPLOY_WIZARD_LITELLM_ALLOW_NEW_USERS__"] == "true"
    # Logins normalize to lowercase at store time so the template's lowercase
    # comparison actually matches Coder's lowercased logins.
    assert replacements["__DOKPLOY_WIZARD_LITELLM_ALLOWED_USERS__"] == "bob,jo-ho"
    assert replacements["__DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN__"] == "owner"
    assert replacements["__DOKPLOY_WIZARD_LITELLM_DENY_MODEL__"] == WORKSPACE_KEY_DENY_MODEL


def test_retirement_migrates_workspaces_off_retired_templates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The home volume is named off the workspace id, so retirement must re-base
    # workspaces in place; the two survivors here pin both halves of that rule.
    updated: list[tuple[str, str]] = []
    templates = {
        "on-retired": "ubuntu-vscode",
        "on-survivor": coder_module._default_template_name(),
        "on-operator-custom": "operator-custom-template",
    }

    monkeypatch.setattr(
        coder_module, "_list_workspaces", lambda **kwargs: tuple(sorted(templates))
    )
    monkeypatch.setattr(
        coder_module,
        "_workspace_template_name",
        lambda **kwargs: templates[kwargs["workspace_name"]],
    )
    monkeypatch.setattr(
        coder_module,
        "_update_workspace_template",
        lambda **kwargs: updated.append(
            (kwargs["workspace_name"], kwargs["template_name"])
        ),
    )

    migrated = coder_module._migrate_retired_template_workspaces(
        container_name="stack-coder",
        hostname="coder.example.com",
        session_token="tok",
        template_name=coder_module._default_template_name(),
    )

    assert migrated == ("on-retired",)
    assert updated == [("on-retired", coder_module._default_template_name())]


def test_workspace_template_migration_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(
            command, returncode=1, stdout="", stderr="error: workspace is locked"
        )

    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)

    with pytest.raises(coder_module.CoderError, match="workspace is locked"):
        coder_module._update_workspace_template(
            container_name="stack-coder",
            hostname="coder.example.com",
            session_token="tok",
            workspace_name="ws",
            template_name="ubuntu-vscode-hermes-desktop",
        )


def test_issuer_mint_guard_stays_honest_after_substitution() -> None:
    # Regression: the substitution pass replaces every occurrence of the marker,
    # so a guard written as `[ "$VAR" != "__MARKER__" ]` becomes `[ "$VAR" !=
    # "sk-real" ]` after replacement and rejects the real key. The mint guard must
    # compare against the never-substituted sentinel instead.
    template = Path(
        "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    ).read_text(encoding="utf-8")
    # Same semantics as _rendered_template_dir: every occurrence is replaced.
    replaced = template.replace("__DOKPLOY_WIZARD_LITELLM_ISSUER_KEY__", "sk-real-issuer")
    assert 'DOKPLOY_WIZARD_LITELLM_ISSUER_KEY="sk-real-issuer"' in replaced
    assert '!= "sk-real-issuer"' not in replaced
    # The same trap had a second shape: the pre-identity-fix FileX seed guard
    # read the issuer through a `case` list. A bare marker pattern inside that
    # list substituted to the real key and self-matched the treat-as-missing
    # branch (measured: a from-zero box derived every workspace-account
    # password from the provisioner token because the issuer could never win
    # the case). The seed derivation is gone — FileX accounts carry the stack
    # admin password, like gitea's — so no issuer `case` survives anywhere and
    # the single honest guard is the `if`-form sentinel compare above.
    assert '""|sk-real-issuer' not in replaced
    assert replaced.count('case "$${DOKPLOY_WIZARD_LITELLM_ISSUER_KEY:-}" in') == 0
    # The sentinel marker is absent from the wizard's replacement map, so it
    # stays literal in the pushed template: assert the map never grows one.
    import inspect

    source = inspect.getsource(coder_module.DokployCoderBackend.ensure_application_ready)
    assert "__DOKPLOY_WIZARD_LITELLM_ISSUER_KEY_SENTINEL__" not in source


def _workspace_list_json(rows: list[dict[str, object]]) -> str:
    import json as _json

    return _json.dumps(rows)


def _fake_docker_cli(monkeypatch: pytest.MonkeyPatch, list_stdout: str) -> list[list[str]]:
    """Route coder list/update through a fake docker exec and record the argv."""
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        if "list" in command:
            return subprocess.CompletedProcess(command, 0, stdout=list_stdout, stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)
    return calls


def test_update_workspace_if_outdated_updates_matching_stale_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_docker_cli(
        monkeypatch,
        _workspace_list_json(
            [{"name": "examplecom-workspace", "owner_name": "admin", "template_name": "ubuntu-vscode", "outdated": True}]
        ),
    )
    updated = coder_module._update_workspace_if_outdated(
        container_name="wizard-stack-coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        workspace_name="examplecom-workspace",
        template_name="ubuntu-vscode",
    )
    assert updated is True
    update_calls = [c for c in calls if "update" in c]
    assert len(update_calls) == 1
    assert "admin/examplecom-workspace" in update_calls[0]
    assert "--yes" in update_calls[0]


def test_update_workspace_if_outdated_ignores_fresh_and_foreign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_docker_cli(
        monkeypatch,
        _workspace_list_json(
            [
                {"name": "examplecom-workspace", "owner_name": "admin", "template_name": "other", "outdated": True},
            ]
        ),
    )
    updated = coder_module._update_workspace_if_outdated(
        container_name="wizard-stack-coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        workspace_name="examplecom-workspace",
        template_name="ubuntu-vscode",
    )
    assert updated is False
    assert [c for c in calls if "update" in c] == []

    calls2 = _fake_docker_cli(
        monkeypatch,
        _workspace_list_json(
            [{"name": "examplecom-workspace", "owner_name": "admin", "template_name": "ubuntu-vscode", "outdated": False}]
        ),
    )
    updated2 = coder_module._update_workspace_if_outdated(
        container_name="wizard-stack-coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        workspace_name="examplecom-workspace",
        template_name="ubuntu-vscode",
    )
    assert updated2 is False
    assert [c for c in calls2 if "update" in c] == []


def test_update_workspace_if_outdated_raises_when_update_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "list" in command:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=_workspace_list_json(
                    [{"name": "examplecom-workspace", "owner_name": "admin", "template_name": "ubuntu-vscode", "outdated": True}]
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="boom")

    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)
    with pytest.raises(coder_module.CoderError, match="Unable to update Coder workspace"):
        coder_module._update_workspace_if_outdated(
            container_name="wizard-stack-coder-container",
            hostname="coder.example.com",
            session_token="session-123",
            workspace_name="examplecom-workspace",
            template_name="ubuntu-vscode",
        )


def test_ensure_default_workspace_reports_updated_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        coder_module,
        "_list_workspaces",
        lambda **kwargs: ("examplecom-workspace",),
    )
    monkeypatch.setattr(
        coder_module,
        "_update_workspace_if_outdated",
        lambda **kwargs: True,
    )
    outcome = coder_module._ensure_default_workspace(
        container_name="wizard-stack-coder-container",
        hostname="coder.example.com",
        session_token="session-123",
        workspace_name="examplecom-workspace",
        template_name="ubuntu-vscode",
    )
    assert outcome.action == "exists"
    assert outcome.updated is True


def test_ensure_application_ready_updates_workspace_on_verified_bootstrap_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The healthy box's coder pass rides the full adopt-or-create lane.

    A template push still happened above, and the running workspace keeps its
    old build until something updates it — so the convergence check inside
    `_ensure_default_workspace` must ride the verified path. The whole lane
    rides it: an upgraded box whose compose application verifies clean is
    exactly the box whose legacy date-stamped workspaces still need adopting
    (the pre-fix branch skipped the lane there and pinned those names, and
    the retired templates holding them, in place forever)."""
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: True)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module, "_coder_container_name", lambda service_name: "wizard-stack-coder-container"
    )
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_seed_template", lambda **kwargs: False)
    monkeypatch.setattr(coder_module, "_migrate_retired_template_workspaces", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_coder_roster", lambda **kwargs: {})
    monkeypatch.setattr(coder_module, "_default_workspace_name", lambda hostname: "examplecom-workspace")
    monkeypatch.setattr(
        backend, "_verify_current_compose_application", lambda: SimpleNamespace(passed=True)
    )
    monkeypatch.setattr(
        coder_module, "_list_workspaces", lambda **kwargs: ("examplecom-workspace",)
    )
    update_calls: list[str] = []

    def fake_update(**kwargs: object) -> bool:
        update_calls.append(str(kwargs["workspace_name"]))
        return True

    monkeypatch.setattr(coder_module, "_update_workspace_if_outdated", fake_update)

    notes = backend.ensure_application_ready()

    assert update_calls == ["examplecom-workspace"]
    assert any("Updated Coder workspace 'examplecom-workspace'" in note for note in notes)


def test_workspace_template_name_reads_workspace_list_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The template lookup rides the list payload, not `coder show`.

    The upgraded-box lesson: Coder v2.38.3 rejects `coder show --output`, so a
    show-based read returned None for every workspace, the migrate lane
    silently skipped every legacy workspace, and the retired templates holding
    them could never be removed. The list payload is the shape every other
    coder lane already parses (flat ``owner_name``/``template_name``), so the
    lookup reads there and keeps the nested-build fallback for older shapes.
    """

    calls = _fake_docker_cli(
        monkeypatch,
        _workspace_list_json(
            [
                {
                    "name": "assignment-1",
                    "owner_name": "grader",
                    "template_name": "operator-custom",
                },
                {
                    "name": "examplecom-workspace",
                    "owner_name": "admin",
                    "latest_build": {"template_name": "ubuntu-vscode"},
                },
                {"name": "shapeless", "owner_name": "admin"},
            ]
        ),
    )
    assert (
        coder_module._workspace_template_name(
            container_name="wizard-stack-coder-container",
            hostname="coder.example.com",
            session_token="session-123",
            workspace_name="examplecom-workspace",
        )
        == "ubuntu-vscode"
    )
    # Unknown shape yields None — the adopt lane treats that conservatively
    # (wizard-created) rather than trusting a stale guess.
    assert (
        coder_module._workspace_template_name(
            container_name="wizard-stack-coder-container",
            hostname="coder.example.com",
            session_token="session-123",
            workspace_name="shapeless",
        )
        is None
    )
    for command in calls:
        assert "show" not in command
        assert "list" in command


def test_ensure_application_ready_adopts_legacy_workspaces_on_verified_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A healthy upgraded box converges its legacy workspace names in place.

    The box this pins: compose application verifies clean (so the old branch
    skipped the ensure lane entirely), while legacy date-stamped workspaces on
    a retired template still stand. The lane now rides the verified path: the
    newest wizard-owned dated workspace is adopted via rename, the older
    duplicate pruned, and the operator's own workspace names are left alone.
    """
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: True)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module, "_coder_container_name", lambda service_name: "wizard-stack-coder-container"
    )
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_seed_template", lambda **kwargs: False)
    monkeypatch.setattr(coder_module, "_migrate_retired_template_workspaces", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_coder_roster", lambda **kwargs: {})
    monkeypatch.setattr(coder_module, "_default_workspace_name", lambda hostname: "examplecom-workspace")
    monkeypatch.setattr(
        backend, "_verify_current_compose_application", lambda: SimpleNamespace(passed=True)
    )
    monkeypatch.setattr(
        coder_module,
        "_list_workspaces",
        lambda **kwargs: (
            "Assignment-1",
            "examplecom-workspace-2026-10-28",
            "examplecom-workspace-2026-11-03",
            "workspace2",
        ),
    )
    monkeypatch.setattr(
        coder_module,
        "_workspace_template_name",
        lambda **kwargs: coder_module._default_template_name(),
    )
    renames: list[tuple[str, str]] = []
    monkeypatch.setattr(
        coder_module,
        "_rename_workspace",
        lambda *, workspace_name, new_workspace_name, **kwargs: renames.append(
            (workspace_name, new_workspace_name)
        ),
    )
    deletes: list[str] = []
    monkeypatch.setattr(
        coder_module,
        "_delete_workspace",
        lambda *, workspace_name, **kwargs: deletes.append(workspace_name),
    )
    monkeypatch.setattr(coder_module, "_update_workspace_if_outdated", lambda **kwargs: False)

    notes = backend.ensure_application_ready()

    assert renames == [("examplecom-workspace-2026-11-03", "examplecom-workspace")]
    assert deletes == ["examplecom-workspace-2026-10-28"]
    assert (
        "Renamed legacy default Coder workspace 'examplecom-workspace-2026-11-03' "
        "to 'examplecom-workspace'." in notes
    )
    assert (
        "Pruned duplicate wizard-created Coder workspace 'examplecom-workspace-2026-10-28'."
        in notes
    )


def test_ensure_application_ready_verified_path_survives_update_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        client=cast(DokployCoderApi, FakeCoderApi()),
    )
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: True)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(
        coder_module, "_coder_container_name", lambda service_name: "wizard-stack-coder-container"
    )
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_seed_template", lambda **kwargs: False)
    monkeypatch.setattr(coder_module, "_migrate_retired_template_workspaces", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_coder_roster", lambda **kwargs: {})
    monkeypatch.setattr(coder_module, "_default_workspace_name", lambda hostname: "examplecom-workspace")
    monkeypatch.setattr(
        backend, "_verify_current_compose_application", lambda: SimpleNamespace(passed=True)
    )
    monkeypatch.setattr(
        coder_module, "_list_workspaces", lambda **kwargs: ("examplecom-workspace",)
    )

    def fail_update(**kwargs: object) -> bool:
        raise coder_module.CoderError("boom")

    monkeypatch.setattr(coder_module, "_update_workspace_if_outdated", fail_update)

    notes = backend.ensure_application_ready()
    assert any("Coder default workspace step did not complete" in note for note in notes)


# ---------------------------------------------------------------------------
# Identity reconciliation: Gitea pre-flight spring, the standalone sync body,
# and the host timer that runs it between wizard passes.
# ---------------------------------------------------------------------------


def test_prestand_gitea_identities_creates_free_logins_and_spares_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Gitea pre-stand mirrors the FileX lane's rules exactly."""
    calls: list[dict[str, object]] = []

    def fake_rows(*, hostname: str, token: str) -> list[dict[str, object]]:
        del hostname, token
        return [
            {"username": "dokploy-wizard", "email": "dokploy-wizard@gitea.example.com"},
            {"username": "person", "email": "Person@Example.com"},
            {"username": "bob", "email": "bob@manual.test"},
            {"username": "legacy", "email": "legacy@coder.wizard.local"},
        ]

    def fake_request(**kwargs: object) -> tuple[int, object]:
        calls.append(dict(kwargs))
        return (201, {"id": 7})

    monkeypatch.setattr(coder_module, "_gitea_admin_user_rows", fake_rows)
    monkeypatch.setattr(coder_module, "_gitea_api_request", fake_request)

    notes, created = coder_module._prestand_gitea_identities(
        gitea_hostname="gitea.example.com",
        provisioner_token="gt-token",
        coder_users={
            "person": "person@example.com",  # email already standing
            "bob": "bob@example.com",  # manual account owns the login
            "legacy": "legacy@example.com",  # pre-fix twin owns the login
            "carol": "carol@example.com",  # free login: created
        },
        password="StackPw123",
    )

    assert notes == ["Created Gitea account 'carol' (identity pre-flight)."]
    assert created == {"carol"}
    assert calls == [
        {
            "hostname": "gitea.example.com",
            "method": "POST",
            "path": "/api/v1/admin/users",
            "token": "gt-token",
            "payload": {
                "username": "carol",
                "email": "carol@example.com",
                "password": "StackPw123",
                # A pending must-change turns every basic-auth call into a 403
                # (measured); the lane's whole point is a working login.
                "must_change_password": False,
                "send_notify_email": False,
            },
        }
    ]


def test_prestand_gitea_identities_raises_when_create_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coder_module, "_gitea_admin_user_rows", lambda **kwargs: [])
    monkeypatch.setattr(coder_module, "_gitea_api_request", lambda **kwargs: (500, None))
    with pytest.raises(coder_module.CoderError, match="HTTP 500"):
        coder_module._prestand_gitea_identities(
            gitea_hostname="gitea.example.com",
            provisioner_token="gt-token",
            coder_users={"carol": "carol@example.com"},
            password="pw",
        )


def test_prestand_gitea_identities_races_note_keeps_the_claim_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 409 (boot lane won the race) notes honestly and claims nothing."""
    monkeypatch.setattr(coder_module, "_gitea_admin_user_rows", lambda **kwargs: [])
    monkeypatch.setattr(coder_module, "_gitea_api_request", lambda **kwargs: (409, None))
    notes, created = coder_module._prestand_gitea_identities(
        gitea_hostname="gitea.example.com",
        provisioner_token="gt-token",
        coder_users={"carol": "carol@example.com"},
        password="pw",
    )
    assert created == set()
    assert len(notes) == 1 and notes[0].startswith("Skipped Gitea account for 'carol'")


def test_sync_gitea_identities_springs_missing_rows_and_claims_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full lane pass: re-enable claims, spring fresh logins, claim both."""
    monkeypatch.setattr(
        coder_module,
        "_gitea_admin_user_rows",
        lambda **kwargs: [
            {"username": "dokploy-wizard", "email": "prov@gitea.example.com", "active": True},
            {"username": "clayton", "email": "clayton@example.com", "active": False},
        ],
    )

    def fake_request(**kwargs: object) -> tuple[int, object]:
        return (200, {}) if kwargs["method"] == "PATCH" else (201, {"id": 9})

    monkeypatch.setattr(coder_module, "_gitea_api_request", fake_request)

    notes, claimed = coder_module._sync_gitea_identities(
        coder_hostname="coder.example.com",
        session_token="session-123",
        gitea_hostname="gitea.example.com",
        provisioner_token="gt-token",
        provisioner_username="dokploy-wizard",
        tracked={"clayton", "purged"},
        coder_users={
            "clayton": "clayton@example.com",
            "purged": "purged@example.com",  # Coder user lives on; row was deleted outright
            "newcomer": "newcomer@example.com",
        },
        password="StackPw123",
    )

    assert "Re-enabled Gitea account 'clayton' (Coder user returned)." in notes
    assert "Created Gitea account 'newcomer' (identity pre-flight)." in notes
    # The created row was not in the snapshot the claim prune ran against;
    # without the union the ledger write would drop it on this very pass.
    assert claimed == {"clayton", "purged", "newcomer"}


def test_sync_gitea_identities_without_password_does_not_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flips-only fallback stays intact for callers without a secret."""
    monkeypatch.setattr(coder_module, "_gitea_admin_user_rows", lambda **kwargs: [])
    monkeypatch.setattr(
        coder_module, "_gitea_api_request", lambda **kwargs: pytest.fail("no API calls expected")
    )
    notes, claimed = coder_module._sync_gitea_identities(
        coder_hostname="coder.example.com",
        session_token="session-123",
        gitea_hostname="gitea.example.com",
        provisioner_token="gt-token",
        provisioner_username="dokploy-wizard",
        tracked=set(),
        coder_users={"newcomer": "newcomer@example.com"},
    )
    assert notes == []
    assert claimed == set()


def test_gitea_identity_lane_persists_sprung_claims_to_state_ledger(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from dokploy_wizard.state.models import STATE_FORMAT_VERSION, GiteaProvisionerState
    from dokploy_wizard.state.store import load_gitea_identities

    monkeypatch.setattr(
        coder_module,
        "_gitea_admin_user_rows",
        lambda **kwargs: [
            {"username": "dokploy-wizard", "email": "prov@gitea.example.com", "active": True}
        ],
    )
    monkeypatch.setattr(coder_module, "_gitea_api_request", lambda **kwargs: (201, {"id": 9}))

    notes = coder_module._gitea_identity_lane(
        state_dir=tmp_path,
        coder_hostname="coder.example.com",
        session_token="session-123",
        gitea_hostname="gitea.example.com",
        provisioner=GiteaProvisionerState(
            format_version=STATE_FORMAT_VERSION,
            username="dokploy-wizard",
            email="dokploy-wizard@gitea.example.com",
            password="pw",
            token="gt-token",
        ),
        coder_users={"newcomer": "newcomer@example.com"},
        password="StackPw123",
    )

    assert "Created Gitea account 'newcomer' (identity pre-flight)." in notes
    ledger = load_gitea_identities(tmp_path)
    assert ledger is not None
    assert ledger.usernames == ("newcomer",)


def test_sync_stack_identities_isolates_lanes_and_ends_the_login_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import dokploy_wizard.state.store as state_store
    from dokploy_wizard.state.models import (
        STATE_FORMAT_VERSION,
        FilexProvisionerState,
        GiteaProvisionerState,
    )

    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-9")
    monkeypatch.setattr(
        coder_module,
        "_coder_roster",
        lambda **kwargs: {"clayton": "clayton@example.com"},
    )

    def failing_gitea_lane(**kwargs: object) -> list[str]:
        raise coder_module.CoderError("gitea down")

    monkeypatch.setattr(coder_module, "_gitea_identity_lane", failing_gitea_lane)
    filex_lane_kwargs: list[dict[str, object]] = []

    def recording_filex_lane(**kwargs: object) -> list[str]:
        filex_lane_kwargs.append(kwargs)
        return ["Created FileX account 'clayton' (identity pre-flight)."]

    monkeypatch.setattr(coder_module, "_sync_filex_identities", recording_filex_lane)
    logged_out: list[str] = []
    monkeypatch.setattr(
        coder_module, "_coder_logout", lambda **kwargs: logged_out.append(kwargs["session_token"])
    )
    monkeypatch.setattr(
        state_store,
        "load_gitea_provisioner",
        lambda state_dir: GiteaProvisionerState(
            format_version=STATE_FORMAT_VERSION,
            username="dokploy-wizard",
            email="dokploy-wizard@gitea.example.com",
            password="pw",
            token="gt-token",
        ),
    )
    monkeypatch.setattr(
        state_store,
        "load_filex_provisioner",
        lambda state_dir: FilexProvisionerState(
            format_version=STATE_FORMAT_VERSION,
            username="dokploy-wizard",
            email="dokploy-wizard@filex.example.com",
            password="pw",
            user_id=2,
            token="fx-token",
            token_id=3,
        ),
    )

    notes = coder_module.sync_stack_identities(
        coder_hostname="coder.example.com",
        admin_email="admin@example.com",
        admin_password="pw",
        gitea_hostname="gitea.example.com",
        filex_hostname="files.example.com",
        state_dir=tmp_path,
        s3_endpoint_url="http://stack-seaweedfs:8333",
        s3_access_key="ak",
        s3_secret_key="sk",
    )

    # One surface down, the others still ran, and the pass left no login behind.
    assert any(note.startswith("Skipped Gitea identity sync:") for note in notes)
    assert "Created FileX account 'clayton' (identity pre-flight)." in notes
    assert logged_out == ["session-9"]
    # The S3 backend triple reaches the private-folder lane (timer passes
    # must converge Private-<login> rows, not run inert as first measured).
    assert filex_lane_kwargs[0]["s3_endpoint_url"] == "http://stack-seaweedfs:8333"
    assert filex_lane_kwargs[0]["s3_access_key"] == "ak"
    assert filex_lane_kwargs[0]["s3_secret_key"] == "sk"


def test_sync_stack_identities_logs_out_when_the_roster_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-9")
    monkeypatch.setattr(
        coder_module, "_coder_roster", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    logged_out: list[str] = []
    monkeypatch.setattr(
        coder_module, "_coder_logout", lambda **kwargs: logged_out.append(kwargs["session_token"])
    )

    notes = coder_module.sync_stack_identities(
        coder_hostname="coder.example.com",
        admin_email="admin@example.com",
        admin_password="pw",
        gitea_hostname="",
        filex_hostname="",
        state_dir=tmp_path,
    )

    assert any(note.startswith("Skipped identity sync: Coder roster unreadable") for note in notes)
    assert logged_out == ["session-9"]


def test_coder_logout_prefers_post_and_falls_back_to_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Measured at the box pin (v2.39.4): POST answers 200, DELETE answers 404.
    attempts: list[str] = []

    def fake_request(**kwargs: object) -> dict[str, object]:
        attempts.append(str(kwargs["method"]))
        if kwargs["method"] == "POST":
            raise coder_module._CoderHTTPError(status=404)
        return {}

    monkeypatch.setattr(coder_module, "_coder_request", fake_request)
    coder_module._coder_logout(hostname="coder.example.com", session_token="session-9")
    assert attempts == ["POST", "DELETE"]


def test_gitea_boot_lane_password_resync_is_admin_gated() -> None:
    """The boot lane re-syncs the stack password for the deployer login only."""
    template = Path(
        "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    ).read_text(encoding="utf-8")
    assert 'export DOKPLOY_GT_ADMIN_LOGIN="__DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN__"' in template
    assert 'admin_login = os.environ.get("DOKPLOY_GT_ADMIN_LOGIN", "").strip().lower()' in template
    assert "if login == admin_login:" in template
    assert 'note("kept the personal Gitea password' in template
    # The unconditional resync must be gone: the stomp is what stranded Mailson.
    assert (
        template.count(
            'note("synced the Gitea password for \'" + login + "\' to the stack admin password")'
        )
        == 1
    )
    gate_start = template.index("admin_login = os.environ.get")
    gate_end = template.index("kept the personal Gitea password")
    assert template.index('{"login": login, "password": password, "must_change_password": False}') > gate_start
    assert template.index('{"login": login, "password": password, "must_change_password": False}') < gate_end


def _identity_timer_backend(tmp_path: Path) -> DokployCoderBackend:
    return DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@openmerge.me",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        state_dir=tmp_path,
        client=cast(DokployCoderApi, FakeCoderApi()),
    )


def _stub_timer_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralize the host-side steps of a coder apply (the fan-out test's setup)."""
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: False)
    monkeypatch.setattr(coder_module, "_create_coder_first_user", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-123")
    monkeypatch.setattr(coder_module, "_coder_container_name", lambda service_name: "container")
    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_template_version_names", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_copy_template_into_container", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_push_default_template", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda **kwargs: coder_module.DefaultWorkspaceOutcome(action="exists"),
    )
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_migrate_retired_template_workspaces", lambda **kwargs: ())
    monkeypatch.setattr(
        coder_module, "_coder_roster", lambda **kwargs: {"clayton": "clayton@example.com"}
    )


def test_ensure_application_ready_records_identity_timer_ownership(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from dokploy_wizard.packs.coder import coder_identity_timer_resource

    backend = _identity_timer_backend(tmp_path)
    _stub_timer_host(monkeypatch)
    monkeypatch.setattr(
        coder_module, "_install_identity_timer", lambda **kwargs: (["Identity timer note."], True)
    )

    notes = backend.ensure_application_ready()

    assert "Identity timer note." in notes
    assert backend.apply_time_owned_resources == (coder_identity_timer_resource("wizard-stack"),)


def test_ensure_application_ready_without_timer_owns_nothing_extra(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # `identity_timer` (autouse) already answers ([], False) for every test.
    backend = _identity_timer_backend(tmp_path)
    _stub_timer_host(monkeypatch)

    backend.ensure_application_ready()

    assert backend.apply_time_owned_resources == ()


def test_identity_timer_unit_texts_bake_the_canonical_paths(tmp_path: Path) -> None:
    env_file = tmp_path / ".install.env"
    state_dir = tmp_path / "state"
    service, timer = coder_module._identity_timer_unit_texts(
        env_file=env_file, state_dir=state_dir
    )
    src_dir = str(Path(coder_module.__file__).resolve().parents[2])
    assert f"ConditionPathExists={env_file}" in service
    assert f"Environment=PYTHONPATH={src_dir}" in service
    assert (
        "ExecStart=/usr/bin/python3 -m dokploy_wizard sync-identities "
        in service
    )
    assert f"--env-file {env_file} --state-dir {state_dir}" in service
    assert "Type=oneshot" in service
    assert "OnBootSec=3min" in timer
    assert "OnUnitActiveSec=5min" in timer
    assert "WantedBy=timers.target" in timer


def test_install_identity_timer_writes_enables_and_stays_quiet_on_rerun(
    identity_timer: object,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    unit_dir = tmp_path / "systemd"
    unit_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    env_file = tmp_path / ".install.env"
    env_file.write_text("STACK_NAME=x\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(coder_module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(coder_module, "_SYSTEMD_UNIT_DIR", unit_dir)
    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)

    notes, owned = identity_timer(state_dir=state_dir)  # type: ignore[operator]
    assert owned is True
    assert any("Enabled the identity reconciliation timer" in note for note in notes)
    assert (unit_dir / "dokploy-wizard-identity.service").is_file()
    assert (unit_dir / "dokploy-wizard-identity.timer").is_file()
    assert ["systemctl", "daemon-reload"] in calls
    assert ["systemctl", "enable", "--now", "dokploy-wizard-identity.timer"] in calls

    calls.clear()
    notes, owned = identity_timer(state_dir=state_dir)  # type: ignore[operator]
    assert owned is True
    # Same rendered text: no daemon-reload churn; enable stays re-affirmed.
    assert ["systemctl", "daemon-reload"] not in calls
    assert ["systemctl", "enable", "--now", "dokploy-wizard-identity.timer"] in calls

    # A vanished env file with standing units keeps the ownership claim (the
    # pair is still ours to remove); the Condition keeps the journal quiet.
    env_file.unlink()
    _notes, owned = identity_timer(state_dir=state_dir)  # type: ignore[operator]
    assert owned is True


def test_install_identity_timer_skips_without_root_or_env_file(
    identity_timer: object,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    unit_dir = tmp_path / "systemd"
    unit_dir.mkdir()
    monkeypatch.setattr(coder_module, "_SYSTEMD_UNIT_DIR", unit_dir)

    monkeypatch.setattr(coder_module.os, "geteuid", lambda: 1000)
    notes, owned = identity_timer(state_dir=state_dir)  # type: ignore[operator]
    assert owned is False
    assert any("not running as root" in note for note in notes)

    # An unrooted pass with the pair already on disk still reports ownership:
    # the files are ours to remove at uninstall even if this pass could not
    # refresh them (review catch: dropping the row here strands the timer).
    (unit_dir / "dokploy-wizard-identity.service").write_text("[Service]\n", encoding="utf-8")
    (unit_dir / "dokploy-wizard-identity.timer").write_text("[Timer]\n", encoding="utf-8")
    _notes, owned = identity_timer(state_dir=state_dir)  # type: ignore[operator]
    assert owned is True

    monkeypatch.setattr(coder_module.os, "geteuid", lambda: 0)

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(coder_module.subprocess, "run", fake_run)

    notes, owned = identity_timer(state_dir=state_dir)  # type: ignore[operator]
    assert owned is True
    assert not any("no .install.env" in note for note in notes)

    # A write failure on a pair that already stands keeps the claim too.
    (tmp_path / ".install.env").write_text("STACK_NAME=x\n", encoding="utf-8")

    def failing_write(*args: object, **kwargs: object) -> None:
        raise OSError("read-only filesystem")

    monkeypatch.setattr(coder_module.Path, "write_text", failing_write)
    _notes, owned = identity_timer(state_dir=tmp_path / "state")  # type: ignore[operator]
    assert owned is True


def test_build_coder_ledger_rebuilds_identity_timer_extras() -> None:
    from dokploy_wizard.packs.coder import coder_identity_timer_resource

    existing = OwnershipLedger(
        format_version=1,
        resources=(
            OwnedResource("coder_service", "svc-old", "stack:demo:coder:service"),
            coder_identity_timer_resource("demo"),
        ),
    )

    rebuilt = build_coder_ledger(
        existing_ledger=existing,
        stack_name="demo",
        service_resource_id="svc-new",
        data_resource_id="data-new",
        extra_resources=(coder_identity_timer_resource("demo"),),
    )

    rows = [(item.resource_type, item.resource_id) for item in rebuilt.resources]
    assert rows.count(("coder_identity_timer", "dokploy-wizard-identity.timer")) == 1
    assert ("coder_service", "svc-old") not in rows
    assert ("coder_service", "svc-new") in rows
    assert ("coder_data", "data-new") in rows

    # No extras (e.g. the coder apply ran unrooted, or a unit write failed):
    # the prior row survives the rebuild. The pair still stands on disk in
    # every such case — dropping the row there is exactly what strands an
    # enabled timer against a torn-down stack, because uninstall deletes only
    # what the ledger can name (and the executor's unconditional unit
    # teardown is the backstop of last resort).
    kept = build_coder_ledger(
        existing_ledger=existing,
        stack_name="demo",
        service_resource_id="svc-new",
        data_resource_id="data-new",
    )
    assert ("coder_identity_timer", "dokploy-wizard-identity.timer") in [
        (item.resource_type, item.resource_id) for item in kept.resources
    ]


# --- ADR 0016: declared collaborator passwords --------------------------------


def test_parse_collaborator_passwords_maps_logins_and_skips_noise() -> None:
    declared = coder_module.parse_collaborator_passwords(
        {
            "CODER_COLLABORATOR_PASSWORD_MAILSON_OLIVEIRA": 'Sd!>a2N"Ctei+!7',
            "CODER_COLLABORATOR_PASSWORD_": "empty-login-skipped",
            "CODER_COLLABORATOR_PASSWORD_BLANK": "",
            "DOKPLOY_ADMIN_PASSWORD": "not-a-collaborator-key",
        }
    )
    assert declared == {"mailson-oliveira": 'Sd!>a2N"Ctei+!7'}


def test_collaborator_warning_notes_flag_roster_misses() -> None:
    notes = coder_module._collaborator_warning_notes(
        {"typo": "x", "bob": "y"}, {"bob": "bob@example.com"}
    )
    assert notes == [
        "Warning: CODER_COLLABORATOR_PASSWORD_TYPO matches no Coder user "
        "(typo, or the person was deleted?)."
    ]


def test_align_coder_passwords_repairs_only_refused_logins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def fake_login(*, hostname: str, email: str, password: str) -> str:
        if email == "carol@example.com":
            raise coder_module._CoderHTTPError(status=401)
        return f"session-{email}"

    monkeypatch.setattr(coder_module, "_coder_login", fake_login)
    monkeypatch.setattr(coder_module, "_coder_logout", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module, "_coder_password_auth_enabled", lambda **kwargs: True
    )
    monkeypatch.setattr(
        coder_module,
        "_coder_user_ids",
        lambda **kwargs: {"carol": ("uuid-carol", "password")},
    )

    def fake_request(**kwargs: object) -> dict[str, object]:
        calls.append((str(kwargs["method"]), str(kwargs["path"])))
        assert kwargs["payload"] == {
            "user_id": "uuid-carol",
            "old_password": "",
            "password": "Declared2",
            "confirm_password": "Declared2",
            "force": True,
        }
        return {}

    monkeypatch.setattr(coder_module, "_coder_request", fake_request)

    notes = coder_module._align_coder_passwords(
        hostname="coder.example.com",
        session_token="admin-session",
        coder_users={"bob": "bob@example.com", "carol": "carol@example.com"},
        collaborator_passwords={"bob": "Declared1", "carol": "Declared2"},
    )

    assert notes == ["Aligned Coder password for 'carol' to the declared collaborator password."]
    assert calls == [("PUT", "/api/v2/users/uuid-carol/password")]


def test_align_coder_passwords_spares_unreadable_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refusing(**kwargs: object) -> str:
        raise coder_module._CoderHTTPError(status=503)

    monkeypatch.setattr(coder_module, "_coder_login", refusing)
    monkeypatch.setattr(
        coder_module, "_coder_password_auth_enabled", lambda **kwargs: True
    )

    notes = coder_module._align_coder_passwords(
        hostname="coder.example.com",
        session_token="admin-session",
        coder_users={"carol": "carol@example.com"},
        collaborator_passwords={"carol": "Declared2"},
    )

    assert notes == ["Skipped Coder password align for 'carol': login probe answered HTTP 503."]


def test_align_coder_passwords_falls_silent_when_password_auth_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Front-door addendum: under CODER_DISABLE_PASSWORD_AUTH every login
    oracle 403s for EVERY row, and a lane that read refusals as drift would
    PUT the whole roster on every pass. The server's own capability door is
    the only signal, and it closes the lane."""

    def login_never_runs(**kwargs: object) -> str:
        raise AssertionError("align must not probe logins once password auth is disabled")

    monkeypatch.setattr(coder_module, "_coder_login", login_never_runs)
    monkeypatch.setattr(
        coder_module, "_coder_password_auth_enabled", lambda **kwargs: False
    )

    notes = coder_module._align_coder_passwords(
        hostname="coder.example.com",
        session_token="admin-session",
        coder_users={"carol": "carol@example.com"},
        collaborator_passwords={"carol": "Declared2"},
    )

    assert notes == []


def test_align_gitea_passwords_patches_refused_basic_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coder_module, "_gitea_basic_auth_matches", lambda **kwargs: False)
    seen: list[dict[str, object]] = []

    def fake_request(**kwargs: object) -> tuple[int, object]:
        seen.append(dict(kwargs))
        return 200, None

    monkeypatch.setattr(coder_module, "_gitea_api_request", fake_request)

    notes = coder_module._align_gitea_passwords(
        gitea_hostname="git.example.com",
        provisioner_token="gt-token",
        gitea_rows=[{"email": "carol@example.com", "username": "carol", "id": 3}],
        coder_users={"carol": "carol@example.com", "bob": "bob@example.com"},
        collaborator_passwords={"carol": "DeclaredPw", "bob": "OtherPw"},
    )

    assert notes == ["Aligned Gitea password for 'carol' to the declared collaborator password."]
    # bob has no Gitea row in the snapshot: that is the spring lane's business.
    assert seen[0]["path"] == "/api/v1/admin/users/carol"
    assert seen[0]["payload"] == {"password": "DeclaredPw"}


def test_sync_filex_identities_seeds_declared_and_aligns_drifted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def fake_request(**kwargs: object) -> tuple[int, object]:
        calls.append(dict(kwargs))
        path = kwargs["path"]
        method = kwargs["method"]
        if method == "GET":
            return 200, [
                {"id": 4, "email": "carol@example.com", "username": "carol"},
                {"id": 5, "email": "bob@example.com", "username": "bob"},
            ]
        if path == "/api/auth/login":
            body = kwargs["body"]
            assert isinstance(body, dict)
            # The box knows only the stack password: carol's declared secret
            # is refused (401, one strike — the measured cost of a drifted
            # probe), which is exactly the drift signal that triggers the
            # PATCH. bob is probed only when declared (he is not): zero
            # strikes spent on undeclared rows.
            return (200, {"token": "t"}) if body["password"] == "StackPw" else (401, None)
        if path == "/api/admin/users":
            return 201, None
        if path == "/api/admin/users/4":
            return 200, None
        raise AssertionError(f"unexpected call {method} {path}")

    monkeypatch.setattr(coder_module, "_filex_api_request", fake_request)

    notes = coder_module._sync_filex_identities(
        hostname="files.example.com",
        provisioner_token="fx-token",
        coder_users={
            "bob": "bob@example.com",
            "carol": "carol@example.com",
            "dave": "dave@example.com",
        },
        password="StackPw",
        collaborator_passwords={"carol": "Pw-carol-drift", "dave": "Pw-dave-new"},
    )

    assert notes == [
        "Created FileX account 'dave' (identity pre-flight).",
        "Aligned FileX password for 'carol' to the declared collaborator password.",
    ]
    creates = [c for c in calls if c["method"] == "POST" and c["path"] == "/api/admin/users"]
    assert creates[0]["body"] == {
        "email": "dave@example.com",
        "username": "dave",
        "role": "user",
        "password": "Pw-dave-new",
    }
    patches = [c for c in calls if c["method"] == "PATCH"]
    assert patches[0]["body"] == {"password": "Pw-carol-drift"}
    # The tokenless login POST carries no Authorization header at all.
    logins = [c for c in calls if c["path"] == "/api/auth/login"]
    assert len(logins) == 1  # only carol is probed; bob is undeclared, dave has no row


def test_prestand_gitea_identities_seeds_declared_passwords(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, object]] = []

    def fake_request(**kwargs: object) -> tuple[int, object]:
        seen.append(dict(kwargs))
        if kwargs["method"] == "GET":
            return 200, []
        return 201, {"id": 7}

    monkeypatch.setattr(coder_module, "_gitea_api_request", fake_request)

    notes, created = coder_module._prestand_gitea_identities(
        gitea_hostname="git.example.com",
        provisioner_token="gt-token",
        coder_users={"carol": "carol@example.com"},
        password="StackPw",
        collaborator_passwords={"carol": "DeclaredPw"},
    )

    assert created == {"carol"}
    assert notes == ["Created Gitea account 'carol' (identity pre-flight)."]
    payload = seen[-1]["payload"]
    assert isinstance(payload, dict)
    assert payload["password"] == "DeclaredPw"
    assert payload["must_change_password"] is False


def test_sync_stack_identities_warns_on_unmatched_declared_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-1")
    monkeypatch.setattr(
        coder_module, "_coder_roster", lambda **kwargs: {"bob": "bob@example.com"}
    )
    monkeypatch.setattr(coder_module, "_coder_logout", lambda **kwargs: None)

    notes = coder_module.sync_stack_identities(
        coder_hostname="coder.example.com",
        admin_email="admin@example.com",
        admin_password="pw",
        gitea_hostname="",
        filex_hostname="",
        state_dir=tmp_path,
        collaborator_passwords={"typo": "x"},
    )

    assert any("CODER_COLLABORATOR_PASSWORD_TYPO matches no Coder user" in note for note in notes)
    assert any("Gitea identity sync skipped" in note for note in notes)


# --- ADR 0018: storage surfaces ride the template -----------------------------


def test_filex_shared_folders_default_and_configured_reach_the_marker() -> None:
    # The marker value is the raw config with a default (the full-map equality
    # pin in the bootstrap test proves it reaches the template; the cli wiring
    # test proves the env value reaches the ctor).
    def build(**extra: object) -> coder_module.DokployCoderBackend:
        return coder_module.DokployCoderBackend(
            api_url="https://dokploy.example.com/api",
            api_key="key",
            stack_name="wizard-stack",
            hostname="coder.example.com",
            wildcard_hostname="*.coder.example.com",
            admin_email="admin@example.com",
            admin_password="ChangeMeSoon",
            postgres_service_name="wizard-stack-coder-postgres",
            postgres=SharedPostgresAllocation(
                database_name="wizard_stack_coder",
                user_name="wizard_stack_coder",
                password_secret_ref="wizard-stack-coder-postgres-password",
            ),
            **extra,
        )

    assert build(filex_shared_folders="Shared:team,lab:scientists")._filex_shared_folders == (
        "Shared:team,lab:scientists"
    )
    assert build()._filex_shared_folders == "Shared:team"


def test_workspace_sudo_password_defaults_off() -> None:
    # ADR 0019: the toggle arrives as a bool from the cli (which parses the
    # env spelling); off is the doctrine and the full-map pin proves off
    # bakes "0" plus an empty password. The box checklist (verification 25)
    # exercises the on-variant end to end.
    def build(**extra: object) -> coder_module.DokployCoderBackend:
        return coder_module.DokployCoderBackend(
            api_url="https://dokploy.example.com/api",
            api_key="key",
            stack_name="wizard-stack",
            hostname="coder.example.com",
            wildcard_hostname="*.coder.example.com",
            admin_email="admin@example.com",
            admin_password="ChangeMeSoon",
            postgres_service_name="wizard-stack-coder-postgres",
            postgres=SharedPostgresAllocation(
                database_name="wizard_stack_coder",
                user_name="wizard_stack_coder",
                password_secret_ref="wizard-stack-coder-postgres-password",
            ),
            **extra,
        )

    assert build()._workspace_sudo_password is False
    assert build(workspace_sudo_password=True)._workspace_sudo_password is True


def test_storage_surface_mount_lane_is_baked_into_the_template() -> None:
    template = Path(
        "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    ).read_text(encoding="utf-8")

    # The env file carries a mount plan, not one bucket: one BUCKET_<dir> per
    # live mount, and the pre-0018 single-mount fallback in the supervisor.
    assert 'MOUNT_DIRS="' in template
    assert "BUCKET_%s=" in template
    assert 'dirs="shared"' in template  # legacy env-file fallback mounts ~/shared only
    # ~/private is automatic; shared folders are gated by group membership,
    # with the plan-note wording the checklist greps for.
    assert (
        'mount_dir = "shared" if folder.lower() in ("files", "shared") '
        'else "shared-" + folder.lower()'
    ) in template
    assert "not a member of '" in template
    assert "group data unreadable; mounting anyway (FileX's S3 door is the real gate)" in template
    # The deployer admin holds every gate group by construction.
    assert 'export DOKPLOY_FX_ADMIN_LOGIN="__DOKPLOY_WIZARD_LITELLM_ADMIN_LOGIN__"' in template
    assert 'export DOKPLOY_FX_SHARED_FOLDERS="$DOKPLOY_WIZARD_FILEX_SHARED_FOLDERS"' in template
    # Personal folder: the identity lane's `Private-<login>` is the first
    # candidate (ADR 0018 addendum); legacy names stay behind it.
    assert (
        '("Private-" + login, "Personal", "Home", login, "Files-" + login, login + "-private")'
        in template
    )
    assert 'first_shared = next((bucket for mount_dir, bucket in mounts if mount_dir != "private"), "Shared")' in template
    # Supervisor self-healing (measured wedge 2026-12-10: a FileX restart 403'd
    # a running mount; the dead FUSE endpoint passed `mountpoint -q` and every
    # remount died on fusermount3 "Permission denied"): bounded stat, lazy
    # detach, remount next cycle — plus rclone's own --timeout so upstream
    # hangs surface as errors instead of infinite FUSE stalls.
    assert 'timeout 5 stat "$point"' in template
    assert "fusermount3 -u -z" in template
    assert "--timeout 30s" in template
    # Helper-token liveness probes the current folder name and the legacy one.
    assert '("Shared%3A%2F%2F", "Files%3A%2F%2F")' in template
    assert 'filex:' in template


def test_auth_front_runtime_contract(tmp_path: Path) -> None:
    """f19 (2026-12-10): the auth-front ships inside a main.tf heredoc and
    grep-level assertions burned us twice the same evening — a double-prefixed
    Authorization line (bun 401s it, the web client shows its pairing screen)
    and body bytes lost when a POST head and body arrive in one segment (chat
    died as "working… cannot find the session" while every GET looked healthy,
    because GETs have no body). This test RUNS the extracted front against a
    stub upstream and pins the wire contract, not the source text."""
    import base64
    import os
    import shutil
    import socket
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    node = shutil.which("node")
    if node is None:
        pytest.skip("node runtime required to exercise the auth-front")

    template = Path(
        "templates/coder/default-ubuntu-vscode-hermes-desktop/main.tf"
    ).read_text(encoding="utf-8")
    m = re.search(r"<<'FRONTEOF'\n(.*?)\nFRONTEOF\n", template, re.S)
    assert m, "auth-front heredoc missing from the consolidated template"
    (tmp_path / "front.cjs").write_text(m.group(1), encoding="utf-8")

    home = tmp_path / "home"
    (home / ".config" / "dokploy").mkdir(parents=True)

    def free_port() -> int:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
        probe.close()
        return port

    up_port, web_port = free_port(), free_port()
    (home / ".config" / "dokploy" / "opencode-web.env").write_text(
        "OPENCODE_SERVER_PASSWORD=testpw\n"
        f"OPENCODE_WEB_PORT={web_port}\n"
        f"OPENCODE_SERVE_PORT={up_port}\n",
        encoding="utf-8",
    )
    received: dict[str, Any] = {}

    class Stub(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            self._record()

        def do_POST(self) -> None:
            self._record()

        def _record(self) -> None:
            n = int(self.headers.get("content-length", 0) or 0)
            received["auths"] = self.headers.get_all("authorization") or []
            received["path"] = self.path
            received["body"] = self.rfile.read(n) if n else b""
            payload = b'{"ok":true}'
            self.send_response(200)
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", up_port), Stub)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    proc = subprocess.Popen(
        [node, str(tmp_path / "front.cjs")],
        env={**os.environ, "HOME": str(home)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    def round_trip(payload: bytes) -> bytes:
        s = socket.create_connection(("127.0.0.1", web_port), 5)
        s.settimeout(5)
        s.sendall(payload)
        chunks = []
        while True:
            d = s.recv(65536)
            if not d:
                break
            chunks.append(d)
        s.close()
        return b"".join(chunks)

    try:
        deadline = time.time() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", web_port), 0.5).close()
                break
            except OSError:
                err = proc.stderr.read().decode() if (proc.poll() is not None or time.time() > deadline) and proc.stderr else ""
                if err:
                    raise AssertionError(f"auth-front exited: {err}")
                time.sleep(0.1)

        # 1. A bare GET / gets the token handoff (fresh profile = click-through,
        #    never the pairing screen). The token is a JSON string per the
        #    client's own parser: JSON.parse, split on first ':'.
        resp = round_trip(b"GET / HTTP/1.1\r\nHost: tile\r\n\r\n")
        assert resp.startswith(b"HTTP/1.1 302"), resp[:80]
        assert b"Location: /?auth_token=%22opencode%3Atestpw%22" in resp

        # 2. Client Authorization is OVERRIDDEN with exactly one (correctly
        #    prefixed) line — stale browser passwords may not wedge the app.
        resp = round_trip(
            b"GET /api/info HTTP/1.1\r\nHost: tile\r\nAuthorization: Basic stale\r\n\r\n"
        )
        assert resp.startswith(b"HTTP/1.1 200"), resp[:80]
        expected = "Basic " + base64.b64encode(b"opencode:testpw").decode()
        assert received["auths"] == [expected], received["auths"]

        # 3. Head and body in ONE segment must arrive whole (the chat-POST
        #    regression: a lost body surfaced as "cannot find the session").
        body = b'{"parts":[{"type":"text","text":"PONG"}]}'
        resp = round_trip(
            b"POST /session/ses_abc/message HTTP/1.1\r\nHost: tile\r\n"
            b"content-type: application/json\r\ncontent-length: "
            + str(len(body)).encode()
            + b"\r\n\r\n"
            + body
        )
        assert resp.startswith(b"HTTP/1.1 200"), resp[:80]
        assert received["body"] == body

        # 4. The document scope gets forced revalidation (service-worker
        #    caching lesson from the same date, now pinned behaviorally).
        resp = round_trip(b"GET / HTTP/1.1\r\nHost: tile\r\n\r\n")  # drain any queued close
        resp = round_trip(
            b"GET /?auth_token=%22opencode%3Atestpw%22 HTTP/1.1\r\nHost: tile\r\n\r\n"
        )
        assert resp.startswith(b"HTTP/1.1 200"), resp[:80]
        assert b"cache-control" not in resp.split(b"\r\n\r\n")[0].lower() or b"Cache-Control: no-cache" in resp
    finally:
        proc.terminate()
        upstream.shutdown()
        upstream.server_close()


# --- ADR 0020 front-door addendum -------------------------------------------


def _front_door_backend(tmp_path: Path, *, casdoor_hostname: str = "auth.example.com") -> Any:
    return DokployCoderBackend(
        api_url="https://dokploy.example.com/api",
        api_key="key-123",
        stack_name="wizard-stack",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        admin_email="admin@example.com",
        admin_password="ChangeMeSoon",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        casdoor_hostname=casdoor_hostname,
        casdoor_front_door=True,
        root_domain="example.com",
        state_dir=tmp_path,
        client=cast(DokployCoderApi, object()),
    )


def test_front_door_defers_password_disable_until_the_token_exists(tmp_path: Path) -> None:
    # CODER_DISABLE_PASSWORD_AUTH welds the door the MINT knocks (postLogin
    # rejects everyone — 401 "Incorrect email or password." at the pin, box-
    # measured 2026-12-10), so a render that ships the flag before the token
    # document exists would lock the lane that owns the mint. The second half
    # of the gate is the owner's login type: a password-typed account
    # answering an OIDC callback bounces "Incorrect login type" (box-measured
    # on the second flip), so the flag waits for the one-time browser
    # conversion too — an unmeasured or password doc stays deferred, and only
    # a doc that has seen `oidc` ships the flag.
    from dokploy_wizard.state.models import CoderWizardTokenDocument
    from dokploy_wizard.state.store import write_coder_wizard_token

    write_casdoor_clients(
        tmp_path,
        CasdoorClientsDocument(
            format_version=1,
            updated_at="2026-12-10T00:00:00+00:00",
            clients=(
                CasdoorClientRecord(
                    surface="coder",
                    app_name="app-coder",
                    client_id="cid",
                    client_secret="csecret",
                    redirect_uris=("https://coder.example.com/api/v2/users/oidc/callback",),
                ),
            ),
        ),
    )
    backend = _front_door_backend(tmp_path)

    values = backend._federated_oidc_values()
    assert values["CODER_OIDC_IGNORE_EMAIL_VERIFIED"] == "true"
    assert "CODER_DISABLE_PASSWORD_AUTH" not in values  # deferred, not dropped

    write_coder_wizard_token(
        tmp_path,
        CoderWizardTokenDocument(
            format_version=1,
            updated_at="2026-12-10T00:00:00+00:00",
            login="admin",
            token="pat-abcdef",
        ),
    )
    # Document exists but the owner type is unmeasured: still deferred —
    # failing safe means failing with the password form still visible.
    assert "CODER_DISABLE_PASSWORD_AUTH" not in backend._federated_oidc_values()

    write_coder_wizard_token(
        tmp_path,
        CoderWizardTokenDocument(
            format_version=1,
            updated_at="2026-12-10T00:00:00+00:00",
            login="admin",
            token="pat-abcdef",
            owner_login_type="password",
        ),
    )
    assert "CODER_DISABLE_PASSWORD_AUTH" not in backend._federated_oidc_values()

    write_coder_wizard_token(
        tmp_path,
        CoderWizardTokenDocument(
            format_version=1,
            updated_at="2026-12-10T00:00:00+00:00",
            login="admin",
            token="pat-abcdef",
            owner_login_type="oidc",
        ),
    )
    assert backend._federated_oidc_values()["CODER_DISABLE_PASSWORD_AUTH"] == "true"


def _oidc_wizard_doc(*, shipped: bool = False) -> Any:
    from dokploy_wizard.state.models import CoderWizardTokenDocument

    return CoderWizardTokenDocument(
        format_version=1,
        updated_at="2026-12-10T00:00:00+00:00",
        login="me",
        token="pat-abcdef",
        owner_login_type="oidc",
        password_door_shipped=shipped,
    )


def _front_door_clients(tmp_path: Path) -> None:
    write_casdoor_clients(
        tmp_path,
        CasdoorClientsDocument(
            format_version=1,
            updated_at="2026-12-10T00:00:00+00:00",
            clients=(
                CasdoorClientRecord(
                    surface="coder",
                    app_name="app-coder",
                    client_id="cid",
                    client_secret="csecret",
                    redirect_uris=("https://coder.example.com/api/v2/users/oidc/callback",),
                ),
            ),
        ),
    )


def test_apply_with_the_welded_door_marks_the_token_document(tmp_path: Path) -> None:
    # The plan-time fold needs an applied-state oracle: the synthesized flag is
    # not an env-ledger key, so a plain modify after the conversion plans noop
    # (box-measured 2026-12-10) and the weld would wait on --force-phase coder
    # forever. The coder pass that actually renders the flag into a Dokploy-
    # accepted compose records that fact on the document — exactly one fold.
    from dokploy_wizard.state.store import load_coder_wizard_token, write_coder_wizard_token

    _front_door_clients(tmp_path)
    write_coder_wizard_token(tmp_path, _oidc_wizard_doc())
    backend = _front_door_backend(tmp_path)
    api = FakeCoderApi()
    backend._client = api

    backend._ensure_compose_applied()

    assert api.last_create_compose_file is not None
    assert "CODER_DISABLE_PASSWORD_AUTH" in api.last_create_compose_file
    assert load_coder_wizard_token(tmp_path).password_door_shipped is True  # type: ignore[union-attr]

    # A pass that shipped without the flag (door still deferred) never marks:
    write_coder_wizard_token(
        tmp_path, dataclasses.replace(_oidc_wizard_doc(), owner_login_type="password")
    )
    backend2 = _front_door_backend(tmp_path)
    api2 = FakeCoderApi()
    backend2._client = api2
    backend2._ensure_compose_applied()
    assert api2.last_create_compose_file is not None
    assert "CODER_DISABLE_PASSWORD_AUTH" not in api2.last_create_compose_file
    assert load_coder_wizard_token(tmp_path).password_door_shipped is False  # type: ignore[union-attr]


def test_stale_shipped_claim_is_cleared_by_the_live_door(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # proof --fresh, box-measured 2026-12-11: destroy-data rebuilt Coder's
    # database under a state directory that survived, so the document's
    # owner-oidc + shipped=True claims belonged to a server that no longer
    # existed. The new server took CODER_DISABLE_PASSWORD_AUTH on its very
    # first render, booted welded, and the password lane to re-mint the lost
    # token died on its own 403 (empty body, before the message fix). The
    # live capability door outranks the file: a stale claim strips the flag
    # for this render and clears itself, so the same pass can re-mint over
    # the open door and re-earn the weld (the cleared claim also reads as
    # owed, so the re-apply ships it in that same pass).
    from dokploy_wizard.state.store import load_coder_wizard_token, write_coder_wizard_token

    _front_door_clients(tmp_path)
    write_coder_wizard_token(tmp_path, _oidc_wizard_doc(shipped=True))
    monkeypatch.setattr(coder_module, "_coder_password_auth_enabled", lambda **kwargs: True)
    backend = _front_door_backend(tmp_path)

    assert "CODER_DISABLE_PASSWORD_AUTH" not in backend._federated_oidc_values()
    document = load_coder_wizard_token(tmp_path)
    assert document is not None and document.password_door_shipped is False
    assert backend._door_flag_owed() is True


def test_welded_box_keeps_the_flag_on_the_live_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The other face of the same oracle: a genuinely welded box (the probe
    # answers password.enabled=false) keeps its claim, so converged passes
    # stay noops with the door shut — the live check defends the rebuild
    # case without ever re-opening a real weld.
    from dokploy_wizard.state.store import write_coder_wizard_token

    _front_door_clients(tmp_path)
    write_coder_wizard_token(tmp_path, _oidc_wizard_doc(shipped=True))
    monkeypatch.setattr(coder_module, "_coder_password_auth_enabled", lambda **kwargs: False)
    backend = _front_door_backend(tmp_path)

    assert backend._federated_oidc_values()["CODER_DISABLE_PASSWORD_AUTH"] == "true"
    assert backend._door_flag_owed() is False


def test_door_flag_owed_tracks_deferral_and_the_shipped_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Correction 21: the same-pass re-apply fires exactly when the render
    # carries the flag and it has never shipped — a deferred render (no doc,
    # or a password-typed owner) owes nothing, and a welded door owes nothing
    # so converged passes stay noops.
    from dokploy_wizard.state.store import write_coder_wizard_token

    _front_door_clients(tmp_path)
    backend = _front_door_backend(tmp_path)

    assert backend._door_flag_owed() is False  # no document: deferral pops the flag

    write_coder_wizard_token(tmp_path, _oidc_wizard_doc())
    assert backend._door_flag_owed() is True
    write_coder_wizard_token(tmp_path, _oidc_wizard_doc(shipped=True))
    # A `shipped` claim owes nothing only when the RUNNING server confirms
    # the weld. Without the stub below the probe misses and the claim is
    # live-rejected — and (run 7) that rejection is itself the debt, asserted
    # in test_owed_check_honors_the_debt_its_own_render_just_cleared.
    monkeypatch.setattr(coder_module, "_coder_password_auth_enabled", lambda **kwargs: False)
    assert backend._door_flag_owed() is False
    write_coder_wizard_token(
        tmp_path, dataclasses.replace(_oidc_wizard_doc(), owner_login_type="password")
    )
    assert backend._door_flag_owed() is False
    backend._casdoor_front_door = False
    write_coder_wizard_token(tmp_path, _oidc_wizard_doc())
    assert backend._door_flag_owed() is False


def test_refresh_coder_token_login_type_mirrors_the_live_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dokploy_wizard.state.store import (
        load_coder_wizard_token,
        write_coder_wizard_token,
    )

    write_coder_wizard_token(
        tmp_path, dataclasses.replace(_oidc_wizard_doc(), owner_login_type="password")
    )
    monkeypatch.setattr(coder_module, "_coder_token_login_type", lambda **kwargs: "oidc")

    coder_module._refresh_coder_token_login_type(
        state_dir=tmp_path,
        hostname="coder.example.com",
        session_token="pat-abcdef",
    )

    assert load_coder_wizard_token(tmp_path).owner_login_type == "oidc"

    # An unknowable answer keeps the stored value: fail-safe toward the form
    # staying visible, never toward shipping the flag on a guess.
    write_coder_wizard_token(
        tmp_path, dataclasses.replace(_oidc_wizard_doc(), owner_login_type="password")
    )
    monkeypatch.setattr(coder_module, "_coder_token_login_type", lambda **kwargs: None)
    coder_module._refresh_coder_token_login_type(
        state_dir=tmp_path,
        hostname="coder.example.com",
        session_token="pat-abcdef",
    )
    assert load_coder_wizard_token(tmp_path).owner_login_type == "password"


def test_wait_for_password_door_welded_rides_the_roll_and_times_out_honestly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The shipping-pass race (box-measured on the first correction-21
    # deploy): the old task answers enabled=true mid-roll; the wait returns
    # only when the capability door itself flips, and raises rather than
    # letting the pass build on a half-welded server.
    answers = iter([True, True, False])
    monkeypatch.setattr(
        coder_module, "_coder_password_auth_enabled", lambda **kwargs: next(answers)
    )
    slept: list[float] = []
    monkeypatch.setattr(coder_module.time, "sleep", lambda seconds: slept.append(seconds))

    coder_module._wait_for_password_door_welded(
        "coder.example.com", attempts=5, delay_seconds=2, settle_seconds=0
    )
    assert slept == [2, 2]

    monkeypatch.setattr(
        coder_module, "_coder_password_auth_enabled", lambda **kwargs: True
    )
    try:
        coder_module._wait_for_password_door_welded(
            "coder.example.com", attempts=2, delay_seconds=1, settle_seconds=0
        )
    except coder_module.CoderError as error:
        assert "CODER_DISABLE_PASSWORD_AUTH" in str(error)
    else:
        raise AssertionError("a never-flipping capability door must raise")


def test_door_settle_survives_a_trailing_unwelded_deploy(monkeypatch: pytest.MonkeyPatch) -> None:
    # The fourth proof pass, box-measured: the welded deploy lands, the
    # gate's first flip is real, and ~40s later the FIRST apply's queued
    # deploy finishes and re-opens the door — while Dokploy's stored
    # content already carries the flag. The wait must catch the regression,
    # re-arm (a redeploy of the stored file), and only return once the door
    # holds the weld through the full settle window.
    answers = iter([True, False, False, True, False, False, False])
    monkeypatch.setattr(
        coder_module, "_coder_password_auth_enabled", lambda **kwargs: next(answers)
    )
    monkeypatch.setattr(coder_module.time, "sleep", lambda seconds: None)
    rearms: list[int] = []

    coder_module._wait_for_password_door_welded(
        "coder.example.com",
        attempts=10,
        delay_seconds=1,
        settle_seconds=3,
        rearm=lambda: rearms.append(1),
    )
    assert rearms == [1]  # exactly one re-arm, and the hold closed the pass


def test_door_settle_raises_when_the_rearm_budget_is_spent(monkeypatch: pytest.MonkeyPatch) -> None:
    # A deploy queue that keeps landing un-welded is not something the pass
    # may paper over: after the bounded re-arms the lane fails loudly rather
    # than building the rest of the pass on a door that is not shut.
    rearms: list[int] = []
    # weld, regress, weld, regress, weld, regress, weld — never holding the
    # settle window long enough to satisfy a third re-arm.
    answers = iter([True, False, True, False, True, False, True])
    monkeypatch.setattr(
        coder_module, "_coder_password_auth_enabled", lambda **kwargs: next(answers)
    )
    monkeypatch.setattr(coder_module.time, "sleep", lambda seconds: None)
    try:
        coder_module._wait_for_password_door_welded(
            "coder.example.com",
            attempts=10,
            delay_seconds=1,
            settle_seconds=3,
            rearm=lambda: rearms.append(1),
            rearm_limit=2,
        )
    except coder_module.CoderError as error:
        assert "re-opened after the weld" in str(error)
    else:
        raise AssertionError("a regressing door with a spent budget must raise")
    assert rearms == [1, 1]


def _fake_weld(
    monkeypatch: pytest.MonkeyPatch, *, databases: str, updated: str
) -> list[tuple[str, str]]:
    from dokploy_wizard.dokploy import gitea as gitea_module

    seen: list[tuple[str, str]] = []

    def fake_psql(container_id: str, database: str, sql: str) -> str:
        seen.append((database, sql))
        if database == "postgres":
            return databases
        return updated

    monkeypatch.setattr(gitea_module, "_find_running_container", lambda name: "ctr-shared")
    monkeypatch.setattr(gitea_module, "_weld_psql", fake_psql)
    return seen


def test_convert_coder_door_login_types_retypes_roster_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Correction 21: no single-shot conversion API exists at the pin
    # (login-type is GET-only, convert-login is a browser two-step), so the
    # lane mirrors userauth.go's own completion write — set the row's login
    # type to oidc, leave the hash — matched against the org roster by
    # username OR email, one batched UPDATE per coder database.
    seen = _fake_weld(
        monkeypatch,
        databases="wizard_stack_coder\n",
        # The real psql output shape: returned usernames plus the
        # affected-count command tag on its own line (box-measured).
        updated="clayton\nUPDATE 1\n",
    )

    notes = coder_module._convert_coder_door_login_types(
        stack_name="wizard-stack",
        casdoor_roster={"clayton": "clayton@openmerge.me", "nina": "nina@openmerge.me"},
    )

    assert notes == ["Converted Coder login 'clayton' to the Casdoor door (login type oidc)."]
    assert seen[0][0] == "postgres"
    database, sql = seen[1]
    assert database == "wizard_stack_coder"
    assert "set login_type = 'oidc'" in sql
    assert "u.login_type = 'password'" in sql
    assert "lower(u.username) = params.login" in sql
    assert "lower(u.email) = params.email" in sql
    assert "('clayton', 'clayton@openmerge.me')" in sql
    assert "('nina', 'nina@openmerge.me')" in sql


def test_convert_coder_door_login_types_is_quiet_once_converged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Box-measured second-pass shape: zero-affected answers with just the
    # command tag, and the tag is noise — not a converted login named
    # 'update 0'.
    seen = _fake_weld(monkeypatch, databases="wizard_stack_coder\n", updated="UPDATE 0\n")

    notes = coder_module._convert_coder_door_login_types(
        stack_name="wizard-stack",
        casdoor_roster={"clayton": "clayton@openmerge.me"},
    )

    assert notes == []  # healthy pass: zero-affected, zero noise
    assert len(seen) == 2


def test_convert_coder_door_login_types_escapes_roster_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _fake_weld(monkeypatch, databases="wizard_stack_coder\n", updated="")

    coder_module._convert_coder_door_login_types(
        stack_name="wizard-stack",
        casdoor_roster={"bob's": "bob@example.com"},
    )

    assert "('bob''s', 'bob@example.com')" in seen[1][1]


def test_convert_coder_door_login_types_skips_honestly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dokploy_wizard.dokploy import gitea as gitea_module

    monkeypatch.setattr(gitea_module, "_find_running_container", lambda name: None)
    assert coder_module._convert_coder_door_login_types(
        stack_name="wizard-stack", casdoor_roster={"clayton": "c@e.io"}
    ) == [
        "Skipped Coder door conversion: no running container for "
        "'wizard-stack-shared-postgres'."
    ]

    monkeypatch.setattr(gitea_module, "_find_running_container", lambda name: "ctr")
    monkeypatch.setattr(gitea_module, "_weld_psql", lambda c, d, sql: "wizard_stack_gitea")
    assert coder_module._convert_coder_door_login_types(
        stack_name="wizard-stack", casdoor_roster={"clayton": "c@e.io"}
    ) == ["Skipped Coder door conversion: database 'wizard_stack_coder' not found."]

    def sql_fails(c: str, d: str, sql: str) -> str:
        if d == "postgres":
            return "wizard_stack_coder"
        raise RuntimeError("Casdoor identity weld SQL failed: boom")

    monkeypatch.setattr(gitea_module, "_weld_psql", sql_fails)
    assert coder_module._convert_coder_door_login_types(
        stack_name="wizard-stack", casdoor_roster={"clayton": "c@e.io"}
    ) == ["Skipped Coder door conversion: Casdoor identity weld SQL failed: boom"]


def test_align_coder_passwords_skips_door_typed_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Correction 21: on a converted row the login oracle no longer exists —
    # every password probe answers 401 "Incorrect login type" forever — so
    # the lane reads the row's login type, not the refusal, and spares the
    # dead hash instead of re-PUTting it on every pass.
    def refused_forever(**kwargs: object) -> str:
        raise coder_module._CoderHTTPError(status=401)

    monkeypatch.setattr(coder_module, "_coder_login", refused_forever)
    monkeypatch.setattr(coder_module, "_coder_logout", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module, "_coder_password_auth_enabled", lambda **kwargs: True
    )
    monkeypatch.setattr(
        coder_module,
        "_coder_user_ids",
        lambda **kwargs: {"carol": ("uuid-carol", "oidc")},
    )

    def request_never_runs(**kwargs: object) -> dict[str, object]:
        raise AssertionError("an oidc-typed row must not get a password PUT")

    monkeypatch.setattr(coder_module, "_coder_request", request_never_runs)

    notes = coder_module._align_coder_passwords(
        hostname="coder.example.com",
        session_token="admin-session",
        coder_users={"carol": "carol@example.com"},
        collaborator_passwords={"carol": "Declared2"},
    )

    assert notes == [
        "Skipped Coder password align for 'carol': login type is 'oidc' "
        "(the Casdoor door owns this credential)."
    ]


def test_coder_pass_converts_the_door_and_ships_the_flag_in_one_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The live failure, box-receipted: clayton's row stayed login_type=
    # password, so the deferral never lifted, the email/password form stayed
    # on the login screen (and an OIDC callback against the password row
    # bounced "Incorrect login type"). The correction-21 lane converts the
    # rows on the shared DB during the coder pass, re-measures the token
    # document, and the same-pass re-apply ships CODER_DISABLE_PASSWORD_AUTH
    # — one pass, no manual browser step, and the form cannot come back.
    from dokploy_wizard.state.store import (
        load_coder_wizard_token,
        write_coder_wizard_token,
    )

    _front_door_clients(tmp_path)
    write_coder_wizard_token(
        tmp_path, dataclasses.replace(_oidc_wizard_doc(), owner_login_type="password")
    )
    backend = _front_door_backend(tmp_path)
    api = FakeCoderApi()
    backend._client = api

    monkeypatch.setattr(backend, "_coder_session_token", lambda: "pat-abcdef")
    monkeypatch.setattr(
        coder_module,
        "_coder_login",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("a converted, welded pass must not knock the password door")
        ),
    )
    monkeypatch.setattr(
        backend,
        "_verify_current_compose_application",
        lambda: type("HealthyResult", (), {"passed": True})(),
    )
    monkeypatch.setattr(coder_module, "_coder_container_name", lambda service_name: "coder-ctr")
    monkeypatch.setattr(coder_module, "_wait_for_coder_bootstrap_api_ready", lambda host: None)
    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_template_version_names", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    monkeypatch.setattr(
        coder_module, "_migrate_retired_template_workspaces", lambda **kwargs: ()
    )
    monkeypatch.setattr(coder_module, "_copy_template_into_container", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_push_default_template", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda **kwargs: coder_module.DefaultWorkspaceOutcome(action="exists"),
    )
    converted: list[dict[str, object]] = []

    def fake_convert(**kwargs: Any) -> list[str]:
        converted.append(dict(kwargs))
        return [
            "Converted Coder login 'clayton' to the Casdoor door (login type oidc)."
        ]

    monkeypatch.setattr(coder_module, "_casdoor_identity_pass", lambda **kwargs: (
        {"clayton": "clayton@openmerge.me"},
        {"clayton": set()},
        [],
    ))
    monkeypatch.setattr(coder_module, "_convert_coder_door_login_types", fake_convert)
    monkeypatch.setattr(coder_module, "_coder_token_login_type", lambda **kwargs: "oidc")
    monkeypatch.setattr(
        coder_module, "_coder_password_auth_enabled", lambda **kwargs: False
    )  # the shipping-pass roll is done: the server answers password.enabled=false
    monkeypatch.setattr(backend, "_sync_gitea_identities", lambda *a, **k: [])
    monkeypatch.setattr(backend, "_sync_filex_identities", lambda *a, **k: [])
    monkeypatch.setattr(backend, "_sync_litellm_identities", lambda *a, **k: [])

    notes = backend.ensure_application_ready()

    assert converted and converted[0]["stack_name"] == "wizard-stack"
    assert converted[0]["casdoor_roster"] == {"clayton": "clayton@openmerge.me"}
    assert (
        "Converted Coder login 'clayton' to the Casdoor door (login type oidc)."
        in notes
    )
    assert any("weld the front door" in note for note in notes)
    # The re-apply rendered the flag into the compose Dokploy accepted, the
    # document now reads oidc AND shipped — the deferral can never re-arm on
    # this box unless a row drifts back, and then the next pass re-converts.
    assert api.last_create_compose_file is not None
    assert "CODER_DISABLE_PASSWORD_AUTH" in api.last_create_compose_file
    document = load_coder_wizard_token(tmp_path)
    assert document is not None
    assert document.owner_login_type == "oidc"
    assert document.password_door_shipped is True


def test_token_rotation_inherits_the_shipped_weld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # /users/logout deletes a riding personal API key (correction 8), so
    # rotations are routine; the weld fact outlives the credential and must
    # not re-arm the fold for a flag the compose already ships.
    from dokploy_wizard.state.store import load_coder_wizard_token, write_coder_wizard_token

    _front_door_clients(tmp_path)
    write_coder_wizard_token(tmp_path, _oidc_wizard_doc(shipped=True))
    backend = _front_door_backend(tmp_path)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-password")
    # The stored PAT reads as dead so the ladder re-mints over the password door.
    monkeypatch.setattr(coder_module, "_coder_token_login_type", lambda **kwargs: "")

    def fake_request(**kwargs: Any) -> Any:
        if str(kwargs["path"]).endswith("/tokenconfig"):
            return {"max_token_lifetime": 2160 * 3600 * 10**9}
        if kwargs["method"] == "GET":
            return []
        return {"key": "pat-rotated-token"}

    monkeypatch.setattr(coder_module, "_coder_request", fake_request)

    assert backend._coder_session_token() == "pat-rotated-token"
    document = load_coder_wizard_token(tmp_path)
    assert document is not None
    assert document.token == "pat-rotated-token"
    assert document.password_door_shipped is True


def test_session_token_keeps_password_lane_when_front_door_is_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pre-flip boxes are untouched: logins stay, nothing is minted.
    backend = _front_door_backend(tmp_path)
    backend._casdoor_front_door = False
    monkeypatch.setattr(
        coder_module, "_coder_login", lambda **kwargs: "session-password"
    )

    assert backend._coder_session_token() == "session-password"

    from dokploy_wizard.state.store import load_coder_wizard_token

    assert load_coder_wizard_token(tmp_path) is None


def test_session_token_mints_the_wizard_pat_under_front_door(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _front_door_backend(tmp_path)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-password")

    calls: list[dict[str, object]] = []

    def fake_request(**kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        if str(kwargs["path"]).endswith("/tokenconfig"):
            return {"max_token_lifetime": 2160 * 3600 * 10**9}
        if kwargs["method"] == "GET":
            return []  # token list: no same-name leftover
        return {"key": "pat-minted-token"}

    monkeypatch.setattr(coder_module, "_coder_request", fake_request)

    assert backend._coder_session_token() == "pat-minted-token"
    # The mint first waits for the RUNNING server to carry the 30-day
    # ceiling (the flip's re-apply restarts Coder asynchronously), then
    # rides the still-live password session at the PINNED lane: list
    # (retire leftovers) then POST keys/tokens, under the label that makes
    # it findable in the UI. `/pattern` is newer Coder and 404s here
    # (measured on the first flip).
    assert calls[0]["path"] == "/api/v2/users/me/keys/tokens/tokenconfig"
    assert calls[1]["method"] == "GET"
    assert calls[1]["path"] == "/api/v2/users/me/keys/tokens"
    assert calls[2]["method"] == "POST"
    assert calls[2]["path"] == "/api/v2/users/me/keys/tokens"
    assert calls[2]["session_token"] == "session-password"
    assert calls[2]["payload"] == {
        "token_name": "dokploy-wizard",
        "lifetime": coder_module.CODER_WIZARD_TOKEN_LIFETIME_SECONDS * 1_000_000_000,
    }
    # The fresh flag tells `ensure_application_ready` to re-apply the compose
    # in THIS pass — the front-door posture converges in one modify.
    assert backend._wizard_token_minted is True

    from dokploy_wizard.state.store import load_coder_wizard_token

    document = load_coder_wizard_token(tmp_path)
    assert document is not None
    assert document.login == "me"
    assert document.token == "pat-minted-token"
    assert document.expires_at  # 30-day horizon recorded, not left unknown


def test_session_token_rides_a_fresh_document_without_touching_the_door(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import datetime

    from dokploy_wizard.state.models import CoderWizardTokenDocument
    from dokploy_wizard.state.store import write_coder_wizard_token

    now = datetime.datetime.now(datetime.timezone.utc)
    write_coder_wizard_token(
        tmp_path,
        CoderWizardTokenDocument(
            format_version=1,
            updated_at=now.isoformat(timespec="seconds"),
            login="admin",
            token="pat-live-token",
            expires_at=(now + datetime.timedelta(days=29)).isoformat(timespec="seconds"),
            # Post-flip steady state: the doc carrying `oidc` is exactly the
            # state in which the door shipped, so no watchdog probe is owed.
            owner_login_type="oidc",
        ),
    )
    backend = _front_door_backend(tmp_path)

    def probe_only(**kwargs: Any) -> Any:
        if kwargs["method"] == "GET" and str(kwargs["path"]) == "/api/v2/users/me":
            # The correction-8 ladder probes the stored credential before it
            # trusts it; the probe is the only request this path may make.
            return {"login_type": "oidc"}
        raise AssertionError("a live wizard token must not re-login or re-mint")

    monkeypatch.setattr(coder_module, "_coder_login", probe_only)
    monkeypatch.setattr(coder_module, "_coder_request", probe_only)

    assert backend._coder_session_token() == "pat-live-token"
    assert backend._wizard_token_minted is False


def test_session_token_rotates_an_expiring_document_over_its_own_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import datetime

    from dokploy_wizard.state.models import CoderWizardTokenDocument
    from dokploy_wizard.state.store import load_coder_wizard_token, write_coder_wizard_token

    now = datetime.datetime.now(datetime.timezone.utc)
    write_coder_wizard_token(
        tmp_path,
        CoderWizardTokenDocument(
            format_version=1,
            updated_at=now.isoformat(timespec="seconds"),
            login="admin",
            token="pat-expiring-soon",
            expires_at=(now + datetime.timedelta(days=3)).isoformat(timespec="seconds"),
        ),
    )
    backend = _front_door_backend(tmp_path)

    def login_never(**kwargs: object) -> str:
        raise AssertionError("post-flip rotation rides the old token, not the password door")

    monkeypatch.setattr(coder_module, "_coder_login", login_never)
    seen: list[dict[str, object]] = []

    def fake_request(**kwargs: Any) -> Any:
        seen.append(dict(kwargs))
        path = str(kwargs["path"])
        if path.endswith("/tokenconfig"):
            return {"max_token_lifetime": 2160 * 3600 * 10**9}
        if kwargs["method"] == "GET" and path == "/api/v2/users/me":
            # Correction 8: the ladder probes the stored credential before
            # trusting it — alive here, so the rotation rides it. The mint's
            # own login-type read rides the same route later.
            return {"login_type": "password"}
        if kwargs["method"] == "GET":
            return [{"id": "key-old", "token_name": "dokploy-wizard"}]
        if kwargs["method"] == "DELETE":
            return {}
        return {"key": "pat-rotated-token"}

    monkeypatch.setattr(coder_module, "_coder_request", fake_request)

    assert backend._coder_session_token() == "pat-rotated-token"
    # The liveness probe comes first, then the rotation: token names are
    # unique per user at the pin (409 on collision), so it must be
    # delete-then-create over the old token's own session — after the
    # ceiling probe, which is what makes the same-pass re-apply race
    # (box-taught on the second flip) safe.
    assert seen[0]["method"] == "GET"
    assert seen[0]["path"] == "/api/v2/users/me"
    assert [call["path"] for call in seen[1:5]] == [
        "/api/v2/users/me/keys/tokens/tokenconfig",
        "/api/v2/users/me/keys/tokens",
        "/api/v2/users/me/keys/key-old",
        "/api/v2/users/me/keys/tokens",
    ]
    assert seen[3] == {
        "hostname": "coder.example.com",
        "method": "DELETE",
        "path": "/api/v2/users/me/keys/key-old",
        "expected_statuses": {200, 204},
        "session_token": "pat-expiring-soon",
    }
    assert seen[4]["method"] == "POST"
    # The document existed before this pass: this is a rotation, not the
    # first mint, so the compose re-apply flag stays down.
    assert backend._wizard_token_minted is False
    assert load_coder_wizard_token(tmp_path).token == "pat-rotated-token"


def test_revoked_document_recovers_over_the_password_door(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Correction 8, box-measured: the identity timer's logout DELETED the
    # freshly minted PAT (`/users/logout` riding a personal API key deletes
    # the key — throwaway-token experiment, reference box 2026-12-10). A dead
    # document is not a dead lane: the ladder probes, finds the row refused,
    # and re-mints over the still-open password door while the door exists.
    import datetime

    from dokploy_wizard.state.models import CoderWizardTokenDocument
    from dokploy_wizard.state.store import load_coder_wizard_token, write_coder_wizard_token

    now = datetime.datetime.now(datetime.timezone.utc)
    write_coder_wizard_token(
        tmp_path,
        CoderWizardTokenDocument(
            format_version=1,
            updated_at=now.isoformat(timespec="seconds"),
            login="me",
            token="pat-dead",
            expires_at=(now + datetime.timedelta(days=29)).isoformat(timespec="seconds"),
            owner_login_type="password",
        ),
    )

    def fake_request(**kwargs: Any) -> Any:
        path = str(kwargs["path"])
        if path == "/api/v2/users/me":
            if kwargs["session_token"] == "pat-dead":
                raise coder_module._CoderHTTPError(status=401)
            return {"login_type": "password"}
        if path.endswith("/tokenconfig"):
            return {"max_token_lifetime": 2160 * 3600 * 10**9}
        if kwargs["method"] == "GET":
            return None  # the deleted row: the list answers `null` at the pin
        return {"key": "pat-reborn"}

    monkeypatch.setattr(coder_module, "_coder_request", fake_request)
    monkeypatch.setattr(coder_module, "_coder_login", lambda **kwargs: "session-password")

    token, minted, logout = coder_module._resolve_coder_session(
        hostname="coder.example.com",
        state_dir=tmp_path,
        admin_email="admin@example.com",
        admin_password="pw",
        front_door=True,
    )

    assert token == "pat-reborn"
    assert minted is False  # recovery, not a first mint: no compose re-apply owed
    assert logout == "session-password"  # the transient login belongs to the caller to dispose
    document = load_coder_wizard_token(tmp_path)
    assert document is not None
    assert document.token == "pat-reborn"


def test_revoked_document_behind_a_welded_door_fails_loudly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # After the flip the password door is gone; a deleted token then has no
    # ladder left and the lane says so, instead of silently degrading.
    import datetime

    from dokploy_wizard.state.models import CoderWizardTokenDocument
    from dokploy_wizard.state.store import load_coder_wizard_token, write_coder_wizard_token

    now = datetime.datetime.now(datetime.timezone.utc)
    write_coder_wizard_token(
        tmp_path,
        CoderWizardTokenDocument(
            format_version=1,
            updated_at=now.isoformat(timespec="seconds"),
            login="me",
            token="pat-dead",
            expires_at=(now + datetime.timedelta(days=29)).isoformat(timespec="seconds"),
            owner_login_type="oidc",
        ),
    )

    def dead(**kwargs: Any) -> Any:
        if str(kwargs["path"]) == "/api/v2/users/me":
            raise coder_module._CoderHTTPError(status=401)
        raise AssertionError("no mint may be attempted")

    monkeypatch.setattr(coder_module, "_coder_request", dead)

    def welded(**kwargs: Any) -> str:
        raise coder_module._CoderHTTPError(status=403)

    monkeypatch.setattr(coder_module, "_coder_login", welded)

    with pytest.raises(coder_module.CoderError, match="gone on the server side"):
        coder_module._resolve_coder_session(
            hostname="coder.example.com",
            state_dir=tmp_path,
            admin_email="admin@example.com",
            admin_password="pw",
            front_door=True,
        )
    assert load_coder_wizard_token(tmp_path).token == "pat-dead"  # untouched on loud failure


def test_transient_probe_blip_rides_the_document(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A 5xx mid Dokploy's asynchronous roll is NOT evidence of revocation —
    # minting then would ride the same blip. The stored token survives.
    import datetime

    from dokploy_wizard.state.models import CoderWizardTokenDocument
    from dokploy_wizard.state.store import write_coder_wizard_token

    now = datetime.datetime.now(datetime.timezone.utc)
    write_coder_wizard_token(
        tmp_path,
        CoderWizardTokenDocument(
            format_version=1,
            updated_at=now.isoformat(timespec="seconds"),
            login="me",
            token="pat-live-token",
            expires_at=(now + datetime.timedelta(days=29)).isoformat(timespec="seconds"),
            owner_login_type="password",
        ),
    )

    def blip(**kwargs: Any) -> Any:
        raise coder_module._CoderHTTPError(status=503)

    def never_login(**kwargs: Any) -> str:
        raise AssertionError("a transient blip must not trigger a re-login")

    monkeypatch.setattr(coder_module, "_coder_request", blip)
    monkeypatch.setattr(coder_module, "_coder_login", never_login)

    token, minted, logout = coder_module._resolve_coder_session(
        hostname="coder.example.com",
        state_dir=tmp_path,
        admin_email="admin@example.com",
        admin_password="pw",
        front_door=True,
    )
    assert (token, minted, logout) == ("pat-live-token", False, None)


def test_timer_lane_never_logs_out_the_wizard_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The regression itself: the identity timer's finally-clause logout was
    # deleting the wizard's PAT every five minutes. With a live document the
    # lane rides it, logs nothing out, and never touches the password door.
    import datetime

    from dokploy_wizard.state.models import CoderWizardTokenDocument
    from dokploy_wizard.state.store import write_coder_wizard_token

    now = datetime.datetime.now(datetime.timezone.utc)
    write_coder_wizard_token(
        tmp_path,
        CoderWizardTokenDocument(
            format_version=1,
            updated_at=now.isoformat(timespec="seconds"),
            login="me",
            token="pat-live",
            expires_at=(now + datetime.timedelta(days=29)).isoformat(timespec="seconds"),
            owner_login_type="password",
        ),
    )

    def fake_request(**kwargs: Any) -> Any:
        assert kwargs["method"] == "GET"
        assert str(kwargs["path"]) == "/api/v2/users/me"
        return {"login_type": "password"}

    monkeypatch.setattr(coder_module, "_coder_request", fake_request)
    monkeypatch.setattr(
        coder_module,
        "_coder_login",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("live document: no login owed")),
    )
    logged_out: list[str] = []
    monkeypatch.setattr(
        coder_module, "_coder_logout", lambda **kwargs: logged_out.append(kwargs["session_token"])
    )
    roster_calls: list[dict[str, object]] = []

    def fake_roster(**kwargs: Any) -> dict[str, str]:
        roster_calls.append(dict(kwargs))
        return {"clayton": "clayton@example.com"}

    monkeypatch.setattr(coder_module, "_coder_roster", fake_roster)

    coder_module.sync_stack_identities(
        coder_hostname="coder.example.com",
        admin_email="admin@example.com",
        admin_password="pw",
        gitea_hostname="",
        filex_hostname="",
        state_dir=tmp_path,
    )

    assert roster_calls[0]["session_token"] == "pat-live"  # lanes ride the PAT
    assert logged_out == []  # and the PAT leaves the pass ALIVE


def test_mint_only_retires_its_own_name_and_leaves_foreign_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A listed token named anything else is somebody else's lifecycle: no
    # DELETE for it, and the wizard's own leftover is retired first.
    seen: list[dict[str, object]] = []

    def fake_request(**kwargs: Any) -> Any:
        seen.append(dict(kwargs))
        if str(kwargs["path"]).endswith("/tokenconfig"):
            return {"max_token_lifetime": 2160 * 3600 * 10**9}
        if kwargs["method"] == "GET":
            return [
                {"id": "key-ci", "token_name": "ci-token"},
                {"id": "key-old", "token_name": "dokploy-wizard"},
            ]
        if kwargs["method"] == "DELETE":
            return {}
        return {"key": "pat-minted-token"}

    monkeypatch.setattr(coder_module, "_coder_request", fake_request)

    doc = coder_module._mint_coder_wizard_token(
        hostname="coder.example.com",
        session_token="pat-live",
        login="me",
    )

    assert doc.token == "pat-minted-token"
    deletes = [call for call in seen if call["method"] == "DELETE"]
    assert [call["path"] for call in deletes] == ["/api/v2/users/me/keys/key-old"]


def test_render_coder_compose_pins_the_image_and_token_ceiling() -> None:
    # Front-door addendum, correction 4: `:latest` let a routine redeploy
    # silently move the box v2.39.4 -> v2.40.1 (DB migrations and the token
    # API with it), and 2.40's new 168h default ceiling 400'd the wizard's
    # 30-day PAT mint. The render pins the image and states the ceiling.
    compose = _render_coder_compose().compose_file
    assert '    image: "ghcr.io/coder/coder:v2.40.1"' in compose
    assert '      CODER_MAX_TOKEN_LIFETIME: "2160h"' in compose
    assert '      CODER_MAX_ADMIN_TOKEN_LIFETIME: "2160h"' in compose
    custom = _render_coder_compose(
        image_ref="registry.example.com/coder/coder@sha256:88ccd18"
    ).compose_file
    assert '    image: "registry.example.com/coder/coder@sha256:88ccd18"' in custom
    assert "ghcr.io/coder/coder:v2.40.1" not in custom


def test_render_coder_compose_floors_the_default_github_provider() -> None:
    # 2.40 injects a default GitHub external-auth provider with zero config
    # (box-logged at boot), and authmethods then answers github.enabled=true
    # — under the front door the LOGIN-BUTTON half (CODER_OAUTH2_...) renders
    # false. The CODER_EXTERNAL_AUTH_... half is unrenderable at this pin:
    # its prefix is Atoi'd as a numbered provider and any value crashes boot
    # (upstream #32721, box-measured as a crash loop on the flip pass).
    values = _coder_oidc_values() | {
        "CODER_DISABLE_PASSWORD_AUTH": "true",
        "CODER_OIDC_IGNORE_EMAIL_VERIFIED": "true",
        "CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE": "false",
    }
    compose = _render_coder_compose(oidc_values=values).compose_file
    assert '      CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE: "false"' in compose
    assert "CODER_EXTERNAL_AUTH_GITHUB_DEFAULT" not in compose


def test_watchdog_rewrites_the_owner_type_once_the_conversion_lands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The deferral must lift on its own: a live-but-pre-conversion document
    # rides one GET /users/me per pass, and the pass that finally sees `oidc`
    # rewrites the document — so the very next render ships the flag without
    # any operator hint beyond the browser conversion itself.
    import datetime

    from dokploy_wizard.state.models import CoderWizardTokenDocument
    from dokploy_wizard.state.store import (
        load_coder_wizard_token,
        write_coder_wizard_token,
    )

    now = datetime.datetime.now(datetime.timezone.utc)
    write_coder_wizard_token(
        tmp_path,
        CoderWizardTokenDocument(
            format_version=1,
            updated_at=now.isoformat(timespec="seconds"),
            login="me",
            token="pat-live",
            expires_at=(now + datetime.timedelta(days=29)).isoformat(timespec="seconds"),
            owner_login_type="password",
        ),
    )
    backend = _front_door_backend(tmp_path)
    seen: list[str] = []

    def fake_request(**kwargs: Any) -> Any:
        seen.append(str(kwargs["path"]))
        assert kwargs["method"] == "GET"
        return {"login_type": "oidc"}

    monkeypatch.setattr(coder_module, "_coder_request", fake_request)

    assert backend._coder_session_token() == "pat-live"  # no re-login, no re-mint
    assert seen == ["/api/v2/users/me"]
    document = load_coder_wizard_token(tmp_path)
    assert document is not None
    assert document.owner_login_type == "oidc"


def test_ceiling_wait_tolerates_a_roll_then_accepts_the_raised_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Dokploy's deploy is async: the oracle answers 502 while the service
    # rolls and only then reports the compose-shipped 2160h ceiling.
    answers: list[Any] = [
        coder_module._CoderHTTPError(status=502),
        {"max_token_lifetime": 168 * 3600 * 10**9},  # old container still up
        {"max_token_lifetime": 2160 * 3600 * 10**9},
    ]

    def fake_request(**kwargs: Any) -> Any:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(coder_module, "_coder_request", fake_request)

    coder_module._wait_for_pat_ceiling(
        hostname="coder.example.com",
        session_token="pat-live",
        required_ns=30 * 86400 * 1_000_000_000,
        attempts=5,
        delay_seconds=0.0,
    )
    assert answers == []


def test_ceiling_wait_fails_loud_with_the_enforced_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A deliberate override below the mint's ask must surface the actual
    # ceiling, not a bare timeout.
    monkeypatch.setattr(
        coder_module,
        "_coder_request",
        lambda **kwargs: {"max_token_lifetime": 24 * 3600 * 10**9},
    )

    with pytest.raises(coder_module.CoderError, match="max_token_lifetime=86400000000000"):
        coder_module._wait_for_pat_ceiling(
            hostname="coder.example.com",
            session_token="pat-live",
            required_ns=30 * 86400 * 1_000_000_000,
            attempts=2,
            delay_seconds=0.0,
        )


def test_owed_check_honors_the_debt_its_own_render_just_cleared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Proof run 7 (box-measured): on a cold install under a survived state
    # directory, the owed check's own render live-rejected the stale shipped
    # claim — and the strip it performed in that same breath made the flag
    # question answer False. The block never ran and the box stayed open
    # while the pass reported green. The check now re-renders once after a
    # missing flag: a claim this call cleared leaves the flag on the next
    # render, and the debt outlives the render that paid the interest.
    from dokploy_wizard.state.store import write_coder_wizard_token

    _front_door_clients(tmp_path)
    write_coder_wizard_token(tmp_path, _oidc_wizard_doc(shipped=True))
    monkeypatch.setattr(coder_module, "_coder_password_auth_enabled", lambda **kwargs: True)
    backend = _front_door_backend(tmp_path)

    assert backend._door_flag_owed() is True


def test_conversion_this_pass_lifts_a_lagging_login_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Run-7 variant two: the re-mint lane records the LOGIN SESSION's type —
    # a password session on a cold box — and the in-pass refresh can measure
    # empty, so the document's owner_login_type claim lags the psql flip by
    # a pass. The flip itself is the stronger fact: a pass that converted
    # rows latches, and the deferral renders from the rows' real state.
    from dokploy_wizard.state.store import write_coder_wizard_token

    _front_door_clients(tmp_path)
    write_coder_wizard_token(
        tmp_path,
        dataclasses.replace(_oidc_wizard_doc(), owner_login_type="password"),
    )
    monkeypatch.setattr(coder_module, "_coder_password_auth_enabled", lambda **kwargs: True)
    backend = _front_door_backend(tmp_path)

    assert "CODER_DISABLE_PASSWORD_AUTH" not in backend._federated_oidc_values()
    assert backend._door_flag_owed() is False  # nothing flipped THIS pass yet
    backend._door_rows_converted = True
    assert backend._federated_oidc_values()["CODER_DISABLE_PASSWORD_AUTH"] == "true"
    assert backend._door_flag_owed() is True


def _stub_coder_pass_lanes(monkeypatch: pytest.MonkeyPatch, backend: Any) -> None:
    """Silence every pass-lane boundary the weld tests do not exercise."""
    monkeypatch.setattr(coder_module, "_retire_removed_templates", lambda **kwargs: ())
    monkeypatch.setattr(
        coder_module,
        "_ensure_default_workspace",
        lambda **kwargs: coder_module.DefaultWorkspaceOutcome(action="exists"),
    )
    monkeypatch.setattr(coder_module, "_migrate_retired_template_workspaces", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_copy_template_into_container", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_push_default_template", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_active_template_version_name", lambda **kwargs: None)
    monkeypatch.setattr(coder_module, "_template_version_names", lambda **kwargs: ())
    monkeypatch.setattr(coder_module, "_wait_for_coder_bootstrap_api_ready", lambda host: None)
    monkeypatch.setattr(
        coder_module,
        "_casdoor_identity_pass",
        lambda **kwargs: ({"clayton": "clayton@openmerge.me"}, {"clayton": set()}, []),
    )
    monkeypatch.setattr(
        coder_module,
        "_convert_coder_door_login_types",
        lambda **kwargs: ["Converted Coder login 'clayton' to the Casdoor door (login type oidc)."],
    )
    monkeypatch.setattr(coder_module, "_coder_token_login_type", lambda **kwargs: "oidc")
    monkeypatch.setattr(backend, "_sync_gitea_identities", lambda *a, **k: [])
    monkeypatch.setattr(backend, "_sync_filex_identities", lambda *a, **k: [])
    monkeypatch.setattr(backend, "_sync_litellm_identities", lambda *a, **k: [])


def test_run7_cold_box_welds_inside_the_installing_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The full run-7 replay: a survived document claims the weld (shipped)
    # for a server that no longer exists, the rebuilt box answers
    # password.enabled=true, and the conversion flips the rows in-pass. The
    # install must enter the re-apply block, deliver the flag, and mark the
    # claim — no second pass, no open form behind a green proof.
    from dokploy_wizard.state.store import load_coder_wizard_token, write_coder_wizard_token

    _front_door_clients(tmp_path)
    write_coder_wizard_token(tmp_path, _oidc_wizard_doc(shipped=True))
    backend = _front_door_backend(tmp_path)
    api = FakeCoderApi()
    backend._client = api
    monkeypatch.setattr(backend, "_coder_session_token", lambda: "pat-abcdef")
    monkeypatch.setattr(
        backend,
        "_verify_current_compose_application",
        lambda: type("HealthyResult", (), {"passed": True})(),
    )
    monkeypatch.setattr(
        coder_module, "_coder_password_auth_enabled", lambda **kwargs: True
    )  # rebuilt server: the stale claim is rejected by the live door
    monkeypatch.setattr(coder_module, "_coder_container_name", lambda service_name: "coder-ctr")
    monkeypatch.setattr(coder_module, "_wait_for_password_door_welded", lambda **kwargs: 0)
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    _stub_coder_pass_lanes(monkeypatch, backend)

    notes = backend.ensure_application_ready()

    assert any("weld the front door" in note for note in notes)
    assert api.last_create_compose_file is not None
    assert "CODER_DISABLE_PASSWORD_AUTH" in api.last_create_compose_file
    document = load_coder_wizard_token(tmp_path)
    assert document is not None
    assert document.password_door_shipped is True


def test_run8_cold_create_repushes_when_the_weld_lands_mid_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Proof run 8 (box-measured): the run-7 replay found its compose already
    # in Dokploy's listing. A true cold install creates the service in-process
    # instead — and the create-time render is un-welded BY DEFINITION (no
    # token document yet), so the mint+conversion that follows lands the flag
    # on a LATER render the in-process guard swallowed: the install marked
    # the door shipped on a flagless compose, and the corrective modify
    # re-entered the same hole (its noop-guard `applied` status re-armed the
    # guard mid-pass). The owed re-apply must re-push the changed render in
    # the installing pass itself.
    from dokploy_wizard.state.store import load_coder_wizard_token, write_coder_wizard_token

    _front_door_clients(tmp_path)
    backend = _front_door_backend(tmp_path)
    api = FakeCoderApi()
    backend._client = api
    monkeypatch.setattr(backend, "_coder_session_token", lambda: "pat-abcdef")
    monkeypatch.setattr(coder_module, "_coder_first_user_exists", lambda hostname: True)
    monkeypatch.setattr(coder_module, "_coder_password_auth_enabled", lambda **kwargs: False)
    monkeypatch.setattr(coder_module, "_coder_container_name", lambda service_name: "coder-ctr")
    monkeypatch.setattr(coder_module, "_wait_for_password_door_welded", lambda **kwargs: 0)
    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", lambda **kwargs: None)
    _stub_coder_pass_lanes(monkeypatch, backend)

    # The lifecycle applies the service before the ready lane; with no token
    # document the cold render ships un-welded.
    backend.create_service(
        resource_name="wizard-stack-coder",
        hostname="coder.example.com",
        wildcard_hostname="*.coder.example.com",
        postgres_service_name="wizard-stack-shared-postgres",
        postgres=SharedPostgresAllocation(
            database_name="wizard_stack_coder",
            user_name="wizard_stack_coder",
            password_secret_ref="wizard-stack-coder-postgres-password",
        ),
        data_resource_name="wizard-stack-coder-data",
    )
    assert api.last_create_compose_file is not None
    assert "CODER_DISABLE_PASSWORD_AUTH" not in api.last_create_compose_file
    # The pass mints the token and the login-type refresh records `oidc`.
    write_coder_wizard_token(tmp_path, _oidc_wizard_doc())

    notes = backend.ensure_application_ready()

    assert any("weld the front door" in note for note in notes)
    assert api.update_files, "the cold-pass re-apply never reached Dokploy"
    # Index 0 is the create-time push (the placeholder `services: {}` create
    # is followed by an update carrying the render); the LAST push is what
    # Dokploy deploys, and it must carry the weld.
    assert "CODER_DISABLE_PASSWORD_AUTH" in api.update_files[-1]
    document = load_coder_wizard_token(tmp_path)
    assert document is not None
    assert document.password_door_shipped is True


def test_secret_sync_survives_a_container_swap_mid_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Repair pass 2 (box-measured): the settle gate verified the weld, then
    # Dokploy swapped the task container between the exec lane's name
    # resolution and its exec — `container ... is not running` killed an
    # otherwise-converged pass. The lane re-resolves and retries.
    from dokploy_wizard.state.store import write_coder_wizard_token

    _front_door_clients(tmp_path)
    write_coder_wizard_token(tmp_path, _oidc_wizard_doc(shipped=True))
    backend = _front_door_backend(tmp_path)
    api = FakeCoderApi()
    backend._client = api
    monkeypatch.setattr(backend, "_coder_session_token", lambda: "pat-abcdef")
    monkeypatch.setattr(
        backend,
        "_verify_current_compose_application",
        lambda: type("HealthyResult", (), {"passed": True})(),
    )
    monkeypatch.setattr(coder_module, "_coder_password_auth_enabled", lambda **kwargs: False)
    names = iter(["coder-old", "coder-new"])
    monkeypatch.setattr(coder_module, "_coder_container_name", lambda service_name: next(names))
    monkeypatch.setattr(coder_module, "_wait_for_password_door_welded", lambda **kwargs: 0)
    slept: list[float] = []
    monkeypatch.setattr(coder_module.time, "sleep", lambda seconds: slept.append(seconds))
    seen: list[str] = []

    def flaky_sync(*, container_name: str, **kwargs: Any) -> None:
        seen.append(container_name)
        if len(seen) == 1:
            raise coder_module.CoderError(
                "Unable to sync Coder secret 'hermes-inference-provider':"
                " Error response from daemon: container 0d88 is not running"
            )

    monkeypatch.setattr(coder_module, "_sync_hermes_workspace_secrets", flaky_sync)
    _stub_coder_pass_lanes(monkeypatch, backend)

    backend.ensure_application_ready()

    assert seen == ["coder-old", "coder-new"]
    assert slept == [5.0]


def test_render_acme_staging_mounts_the_trust_bundle() -> None:
    # ADR 0029 cutover trust (box-measured): the staging chain is trusted by
    # nobody, so the flip adds the read-only bundle mount plus the Go
    # SSL_CERT_FILE pin — v2.40.1's static binary carries no CODER_TLS_*
    # custom-CA knob (strings-measured; control/test-proven on the box).
    compose = _render_coder_compose(acme_staging=True).compose_file
    assert '      SSL_CERT_FILE: "/etc/ssl/certs/dokploy-wizard-ca.pem"\n' in compose
    assert (
        "      - /etc/dokploy/traefik/dynamic/acme-staging-ca.pem:"
        "/etc/ssl/certs/dokploy-wizard-ca.pem:ro\n" in compose
    )


def test_render_default_has_no_staging_trust_lane() -> None:
    # Production posture is the stated default; the mount and the pin appear
    # only while CF_ACME_STAGING is on and both leave on the flip's pass.
    compose = _render_coder_compose().compose_file
    assert "SSL_CERT_FILE" not in compose
    assert "acme-staging-ca" not in compose


def test_render_wildcard_router_declares_the_dns01_wildcard() -> None:
    # ADR 0029 fix 9: the workspace-app router must carry a DECLARED wildcard
    # SAN on the DNS-01 resolver — Regexp rules alone contribute no ACME
    # domain and the router silently serves the self-signed default cert.
    compose = _render_coder_compose().compose_file
    assert (
        "traefik.http.routers.wizard-stack-coder-wildcard.tls.certresolver: letsencrypt-dns"
        in compose
    )
    assert (
        'traefik.http.routers.wizard-stack-coder-wildcard.tls.domains[0].main: "*.coder.example.com"'
        in compose
    )
