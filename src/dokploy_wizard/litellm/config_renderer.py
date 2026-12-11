from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from importlib import resources

from dokploy_wizard.litellm.model_catalog import (
    DEFAULT_LOCAL_CANONICAL_ALIAS,
    ModelCatalogEntry,
    ModelCostMetadata,
    build_model_catalog,
)
from dokploy_wizard.litellm.model_sync import (
    OPENCODE_GO_GATEWAY_EXTRA_HEADERS,
    model_sync_enabled,
)

DEFAULT_LOCAL_ALIAS = DEFAULT_LOCAL_CANONICAL_ALIAS
DEFAULT_LOCAL_MODEL = "openai/unsloth-active"
DEFAULT_LOCAL_API_KEY = "sk-no-key-required"
DEFAULT_OPENCODE_GO_BASE_URL = "https://opencode.ai/zen/go/v1"
# Mirrors the wizard-wide AI default model so the default alias route exists
# even when AI_DEFAULT_* are left unset.
_DEFAULT_OPENCODE_GO_MODEL = "deepseek-v4.1-flash"
_NVIDIA_MODEL_SETTINGS_RESOURCE = "nvidia_model_settings.json"


def build_litellm_config(
    flat_env: Mapping[str, str], upstream_creds: Mapping[str, object]
) -> dict[str, object]:
    model_list: list[dict[str, object]] = []

    local_base_url = _optional(flat_env, "LITELLM_LOCAL_BASE_URL")
    local_alias = _local_alias(flat_env)
    local_model = _normalize_local_model_ref(_local_model(flat_env))
    local_api_key = _optional(flat_env, "LITELLM_LOCAL_API_KEY")

    opencode_go_api_key_env = _provider_api_key_env(
        flat_env,
        upstream_creds,
        canonical_env_name="LITELLM_OPENCODE_GO_API_KEY",
        upstream_cred_key="opencode_go_api_key_env",
        legacy_env_names=("OPENCODE_GO_API_KEY",),
    )
    opencode_go_base_url = _opencode_go_base_url(flat_env)
    opencode_go_model_ids = _opencode_go_static_model_ids(flat_env)

    openrouter_api_key_env = _provider_api_key_env(
        flat_env,
        upstream_creds,
        canonical_env_name="LITELLM_OPENROUTER_API_KEY",
        upstream_cred_key="openrouter_api_key_env",
        legacy_env_names=("OPENROUTER_API_KEY",),
    )
    openrouter_model_metadata = upstream_creds.get("openrouter_model_metadata")
    openrouter_routes = _parse_openrouter_models(flat_env, "LITELLM_OPENROUTER_MODELS")
    if openrouter_routes and openrouter_api_key_env is None:
        raise ValueError("Missing upstream OpenRouter env name for explicit alias routes")
    openrouter_model_ids: list[str] = []
    explicit_openrouter_routes: list[tuple[str, str, dict[str, float]]] = []
    cost_metadata_by_alias: dict[str, ModelCostMetadata] = {}
    for alias, target_model in openrouter_routes:
        model_info = _openrouter_model_info(target_model, openrouter_model_metadata)
        if alias == target_model and alias.startswith("openrouter/"):
            openrouter_model_ids.append(alias.removeprefix("openrouter/"))
            if model_info:
                cost_metadata_by_alias[alias] = ModelCostMetadata(
                    input_cost_per_token=model_info.get("input_cost_per_token"),
                    output_cost_per_token=model_info.get("output_cost_per_token"),
                )
            continue
        explicit_openrouter_routes.append((alias, target_model, model_info))

    nvidia_api_key_env = _provider_api_key_env(
        flat_env,
        upstream_creds,
        canonical_env_name="LITELLM_NVIDIA_API_KEY",
        upstream_cred_key="nvidia_api_key_env",
        legacy_env_names=("NVIDIA_API_KEY",),
    )
    nvidia_base_url = _nvidia_base_url(flat_env)
    nvidia_alias_targets = dict(_parse_nvidia_models(flat_env, "LITELLM_NVIDIA_MODELS"))
    default_nvidia_route = _nvidia_default_alias_route(flat_env)
    if default_nvidia_route is not None:
        nvidia_alias_targets.setdefault(default_nvidia_route[0], default_nvidia_route[1])

    catalog = build_model_catalog(
        local_alias=local_alias,
        local_upstream_target=local_model,
        openrouter_model_ids=tuple(openrouter_model_ids),
        opencode_go_model_ids=opencode_go_model_ids if opencode_go_api_key_env is not None else (),
        nvidia_alias_targets=nvidia_alias_targets,
        cost_metadata_by_alias=cost_metadata_by_alias,
    )

    for entry in catalog.entries:
        if entry.alias == local_alias:
            if (
                local_base_url is None
                or local_api_key is None
                or _optional(flat_env, "LITELLM_LOCAL_MODEL") is None
            ):
                continue
            model_list.append(
                {
                    "model_name": entry.alias,
                    "litellm_params": {
                        "model": entry.upstream_target,
                        "api_base": local_base_url,
                        "api_key": local_api_key,
                    },
                }
            )
            continue
        if entry.provider_slug == "opencode-go":
            if opencode_go_api_key_env is None:
                continue
            model_list.append(
                {
                    "model_name": entry.alias,
                    "litellm_params": {
                        "model": entry.upstream_target,
                        "api_base": opencode_go_base_url,
                        "api_key": _env_ref(opencode_go_api_key_env),
                        "extra_headers": dict(OPENCODE_GO_GATEWAY_EXTRA_HEADERS),
                    },
                }
            )
            continue
        if entry.provider_slug == "openrouter":
            if openrouter_api_key_env is None:
                raise ValueError("Missing upstream OpenRouter env name for explicit alias routes")
            openrouter_entry: dict[str, object] = {
                "model_name": entry.alias,
                "litellm_params": {
                    "model": entry.upstream_target,
                    "api_key": _env_ref(openrouter_api_key_env),
                },
            }
            model_info = _catalog_model_info(entry)
            if model_info:
                openrouter_entry["model_info"] = model_info
            model_list.append(openrouter_entry)
            continue
        if entry.alias in nvidia_alias_targets:
            if nvidia_base_url is None or nvidia_api_key_env is None:
                raise ValueError(
                    "NVIDIA routes require LITELLM_NVIDIA_BASE_URL and "
                    "LITELLM_NVIDIA_API_KEY"
                )
            litellm_params: dict[str, object] = {
                "model": _nvidia_litellm_model_ref(entry.upstream_target),
                "api_base": nvidia_base_url,
                "api_key": _env_ref(nvidia_api_key_env),
            }
            litellm_params.update(nvidia_litellm_params_for(entry.upstream_target))
            model_list.append(
                {
                    "model_name": entry.alias,
                    "litellm_params": litellm_params,
                }
            )

    for alias, target_model, model_info in explicit_openrouter_routes:
        if openrouter_api_key_env is None:
            raise ValueError("Missing upstream OpenRouter env name for explicit alias routes")
        route_entry: dict[str, object] = {
            "model_name": alias,
            "litellm_params": {
                "model": target_model,
                "api_key": _env_ref(openrouter_api_key_env),
            },
        }
        if model_info:
            route_entry["model_info"] = model_info
        model_list.append(route_entry)

    general_settings: dict[str, object] = {
        # Forward client-supplied provider headers (real OpenCode session ids
        # from OpenCode/Pi/Hermes clients) to upstreams; the static
        # x-opencode-session extra_headers remain as the guaranteed fallback.
        "forward_client_headers_to_llm_api": True,
    }
    if model_sync_enabled(flat_env, upstream_creds):
        general_settings["store_model_in_db"] = True
    if str(flat_env.get("GENERIC_CLIENT_ID") or "").strip():
        # ADR 0020 rung K: claim-named team binding. At this pin a team is
        # never auto-created from a claim — an unmatched team_id is skipped
        # at auth time — so the wizard pre-creates the team whose id IS the
        # claim string ("<org>/litellm", shared-core identity lane) and the
        # groups claim does the joining on every authenticated pass. sk- keys
        # are untouched: the JWT lane only claims bearer tokens it can parse.
        # Box-measured at v1.83.14 (from-zero passes 4 and 5): the block has
        # NO `enabled` member — LiteLLM_JWTAuth(**block) raises ValueError on
        # unknown args and KILLS proxy startup, so pass 4 moved the flag to
        # the sibling `enable_jwt_auth` and the proxy finally booted. Pass 5
        # then measured the wall behind it: on the FREE tier that sibling flag
        # makes the proxy answer EVERY admin-API request — even a master-key
        # key/list — with 401 "JWT Auth is an enterprise only feature". So
        # the flag stays off until the box carries a LITELLM_LICENSE and the
        # dict rides as declarative intent only: the wizard's group lane
        # pre-creates the `<org>/litellm` team and the claim field is named,
        # and flipping one key turns enforcement on the day a license lands.
        general_settings["litellm_jwtauth"] = {
            "team_ids_jwt_field": "groups",
        }
    config: dict[str, object] = {
        "model_list": model_list,
        "litellm_settings": {"drop_params": True},
        "general_settings": general_settings,
    }
    return config


def render_litellm_config_yaml(config: Mapping[str, object]) -> str:
    return _render_yaml_node(config).rstrip() + "\n"


def _nvidia_base_url(flat_env: Mapping[str, str]) -> str | None:
    return _optional(flat_env, "LITELLM_NVIDIA_BASE_URL") or _optional(
        flat_env, "NVIDIA_BASE_URL"
    )


def _nvidia_litellm_model_ref(upstream_target: str) -> str:
    # The pinned LiteLLM proxy cannot parse the bare `nvidia/` model prefix
    # for DB-backed deployments (it raises "LLM Provider NOT provided" and
    # silently drops the deployment from the router). The NVIDIA integrate
    # API is OpenAI-compatible, so route those models as `openai/` targets
    # with the explicit api_base; consumer-facing aliases keep `nvidia/`.
    if upstream_target.startswith("nvidia/"):
        return "openai/" + upstream_target.removeprefix("nvidia/")
    return upstream_target


def _nvidia_default_alias_route(flat_env: Mapping[str, str]) -> tuple[str, str] | None:
    """Static pin for the NVIDIA default alias route.

    The live NVIDIA catalog is autosynced by the sidecar as sync/nvidia/*.
    A pinned env/code list here would go stale against the live catalog, so
    the single exception is the default alias route: it must exist the moment
    LiteLLM boots because workspace defaults point at it before the first
    sync cycle completes. It is derived from AI_DEFAULT_* so operators do not
    have to repeat the default model in LITELLM_NVIDIA_MODELS.
    """

    provider = _optional(flat_env, "AI_DEFAULT_PROVIDER")
    if provider is None or provider.strip().lower() != "nvidia":
        return None
    model = _optional(flat_env, "AI_DEFAULT_MODEL")
    if model is None:
        return None
    return (_normalize_nvidia_ref(model), _normalize_raw_nvidia_target(model))


def _opencode_go_base_url(flat_env: Mapping[str, str]) -> str:
    return (
        _optional(flat_env, "AI_DEFAULT_BASE_URL")
        or _optional(flat_env, "OPENCODE_GO_BASE_URL")
        or DEFAULT_OPENCODE_GO_BASE_URL
    )


def _opencode_go_static_model_ids(flat_env: Mapping[str, str]) -> tuple[str, ...]:
    """Static OpenCode Go routes: only the resolved default model.

    The full Go catalog is autosynced by the sidecar as sync/opencode-go/*.
    A pinned env/code list here would go stale against the live catalog, so
    the single exception is the default alias route: it must exist the moment
    LiteLLM boots because workspace defaults and the dokploy-ai key point at
    it before the first sync cycle completes.
    """

    provider = _optional(flat_env, "AI_DEFAULT_PROVIDER")
    if provider is not None and provider != "opencode-go":
        return ()
    model = _optional(flat_env, "AI_DEFAULT_MODEL") or _DEFAULT_OPENCODE_GO_MODEL
    return (model.removeprefix("opencode-go/"),)


def _local_alias(flat_env: Mapping[str, str]) -> str:
    provider = _optional(flat_env, "AI_DEFAULT_PROVIDER")
    model = _optional(flat_env, "AI_DEFAULT_MODEL")
    if provider is not None and model is not None:
        if provider == "local":
            return f"{_default_local_provider_alias()}/{model}"
        if "." in provider:
            return f"{provider}/{model}"
    return DEFAULT_LOCAL_ALIAS


def _local_model(flat_env: Mapping[str, str]) -> str:
    explicit_local_model = _optional(flat_env, "LITELLM_LOCAL_MODEL")
    if explicit_local_model is not None:
        return explicit_local_model
    provider = _optional(flat_env, "AI_DEFAULT_PROVIDER")
    if provider == "local" or (provider is not None and "." in provider):
        selected_model = _optional(flat_env, "AI_DEFAULT_MODEL")
        if selected_model is not None:
            return selected_model
    return DEFAULT_LOCAL_MODEL


def _default_local_provider_alias() -> str:
    provider_alias, _, _ = DEFAULT_LOCAL_ALIAS.partition("/")
    return provider_alias


def _optional(flat_env: Mapping[str, str], key: str) -> str | None:
    value = flat_env.get(key)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _required_env_name(upstream_creds: Mapping[str, object], key: str) -> str:
    value = _optional_env_name(upstream_creds, key)
    if value is None:
        raise ValueError(f"Missing required upstream env name: {key}")
    return value


def _optional_env_name(upstream_creds: Mapping[str, object], key: str) -> str | None:
    value = upstream_creds.get(key)
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _provider_api_key_env(
    flat_env: Mapping[str, str],
    upstream_creds: Mapping[str, object],
    *,
    canonical_env_name: str,
    upstream_cred_key: str,
    legacy_env_names: tuple[str, ...] = (),
) -> str | None:
    if _optional(flat_env, canonical_env_name) is not None:
        return canonical_env_name
    upstream_env_name = _optional_env_name(upstream_creds, upstream_cred_key)
    if upstream_env_name is not None:
        return upstream_env_name
    for legacy_env_name in legacy_env_names:
        if _optional(flat_env, legacy_env_name) is not None:
            return legacy_env_name
    return None


def _env_ref(env_name: str) -> str:
    return f"os.environ/{env_name}"


def _parse_alias_models(flat_env: Mapping[str, str], key: str) -> tuple[tuple[str, str], ...]:
    raw = _optional(flat_env, key)
    if raw is None:
        return ()
    pairs: list[tuple[str, str]] = []
    for item in raw.split(","):
        alias, separator, target = item.partition("=")
        if separator != "=":
            raise ValueError(f"Expected alias=model format for {key}: {item}")
        normalized_alias = alias.strip()
        normalized_target = _normalize_model_ref(target.strip())
        if not normalized_alias or not normalized_target:
            raise ValueError(f"Expected non-empty alias=model format for {key}: {item}")
        pairs.append((normalized_alias, normalized_target))
    return tuple(pairs)


def _parse_nvidia_models(flat_env: Mapping[str, str], key: str) -> tuple[tuple[str, str], ...]:
    raw = _optional(flat_env, key)
    if raw is None:
        return ()
    pairs: list[tuple[str, str]] = []
    for item in raw.split(","):
        normalized_item = item.strip()
        if not normalized_item:
            continue
        alias, separator, target = normalized_item.partition("=")
        if separator == "=":
            normalized_alias = _normalize_nvidia_ref(alias.strip())
            normalized_target = _normalize_nvidia_ref(target.strip())
        else:
            normalized_alias = _normalize_nvidia_ref(normalized_item)
            normalized_target = _normalize_raw_nvidia_target(normalized_item)
        if not normalized_alias or not normalized_target:
            raise ValueError(
                f"Expected raw model ID or non-empty alias=model format for {key}: {item}"
            )
        pairs.append((normalized_alias, normalized_target))
    return tuple(pairs)


def _parse_openrouter_models(flat_env: Mapping[str, str], key: str) -> tuple[tuple[str, str], ...]:
    raw = _optional(flat_env, key)
    if raw is None:
        return ()
    pairs: list[tuple[str, str]] = []
    for item in raw.split(","):
        normalized_item = item.strip()
        if not normalized_item:
            continue
        alias, separator, target = normalized_item.partition("=")
        if separator == "=":
            normalized_alias = alias.strip()
            normalized_target = _normalize_openrouter_target(target.strip())
        else:
            normalized_target = _normalize_openrouter_target(normalized_item)
            normalized_alias = normalized_target
        _validate_openrouter_route(normalized_alias)
        _validate_openrouter_route(normalized_target)
        pairs.append((normalized_alias, normalized_target))
    return tuple(pairs)


def _validate_openrouter_route(model_ref: str) -> None:
    if model_ref in {"*", "openrouter/*"}:
        raise ValueError("OpenRouter wildcard routes are not allowed")


def _normalize_nvidia_ref(model_ref: str) -> str:
    normalized = _normalize_model_ref(model_ref)
    if normalized == "" or normalized.startswith("nvidia/"):
        return normalized
    return f"nvidia/{normalized}"


def _normalize_raw_nvidia_target(model_ref: str) -> str:
    normalized = _normalize_model_ref(model_ref)
    if normalized.startswith("nvidia/") and normalized.count("/") == 1:
        return f"nvidia/{normalized}"
    return _normalize_nvidia_ref(normalized)


def _normalize_openrouter_target(model_ref: str) -> str:
    normalized = _normalize_model_ref(model_ref)
    if normalized in {"*", "openrouter/*"}:
        return normalized
    if normalized.startswith("openrouter/"):
        return normalized
    return f"openrouter/{normalized}"


def _openrouter_model_info(
    target_model: str, metadata: object
) -> dict[str, float]:
    if not isinstance(metadata, Mapping):
        return {}
    candidate_keys = (target_model, target_model.removeprefix("openrouter/"))
    raw_entry: object = None
    for candidate in candidate_keys:
        raw_entry = metadata.get(candidate)
        if isinstance(raw_entry, Mapping):
            break
    if not isinstance(raw_entry, Mapping):
        return {}
    pricing = raw_entry.get("pricing")
    if not isinstance(pricing, Mapping):
        return {}
    model_info: dict[str, float] = {}
    input_cost = _coerce_float(pricing.get("prompt"))
    if input_cost is not None:
        model_info["input_cost_per_token"] = input_cost
    output_cost = _coerce_float(pricing.get("completion"))
    if output_cost is not None:
        model_info["output_cost_per_token"] = output_cost
    return model_info


def _catalog_model_info(entry: ModelCatalogEntry) -> dict[str, float]:
    model_info: dict[str, float] = {}
    if entry.input_cost_per_token is not None:
        model_info["input_cost_per_token"] = entry.input_cost_per_token
    if entry.output_cost_per_token is not None:
        model_info["output_cost_per_token"] = entry.output_cost_per_token
    return model_info


def nvidia_litellm_params_for(upstream_target: str) -> dict[str, object]:
    settings = _load_nvidia_model_settings().get(upstream_target)
    if settings is None:
        return {}
    return copy.deepcopy(settings)


def _load_nvidia_model_settings() -> dict[str, dict[str, object]]:
    payload = (
        resources.files(__package__)
        .joinpath(_NVIDIA_MODEL_SETTINGS_RESOURCE)
        .read_text(encoding="utf-8")
    )
    raw_settings = json.loads(payload)
    if not isinstance(raw_settings, Mapping):
        raise TypeError(f"{_NVIDIA_MODEL_SETTINGS_RESOURCE} must contain a JSON object")

    settings: dict[str, dict[str, object]] = {}
    for model_id, params in raw_settings.items():
        if not isinstance(model_id, str) or not model_id.startswith("nvidia/"):
            raise TypeError(
                f"{_NVIDIA_MODEL_SETTINGS_RESOURCE} contains invalid NVIDIA model key"
            )
        if not isinstance(params, Mapping):
            raise TypeError(
                f"{_NVIDIA_MODEL_SETTINGS_RESOURCE} settings for {model_id} must be an object"
            )
        settings[model_id] = dict(params)
    return settings


def _coerce_float(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return float(stripped)


def _normalize_model_ref(model_ref: str) -> str:
    legacy_aliases = {
        "nvidia/moonshot/kimi-k2.5": "nvidia/moonshotai/kimi-k2.5",
    }
    return legacy_aliases.get(model_ref, model_ref)


def _normalize_local_model_ref(model_ref: str) -> str:
    normalized = _normalize_model_ref(model_ref)
    if normalized.startswith("openai/"):
        _, _, remainder = normalized.partition("openai/")
        upstream_provider, separator, _ = remainder.partition("/")
        if separator == "/" and "." in upstream_provider:
            raise ValueError(
                "Unexpected mangled local upstream target: "
                f"{normalized}. Use the bare local model id instead."
            )
    if "/" not in normalized:
        return f"openai/{normalized}"
    provider, _, _ = normalized.partition("/")
    if provider in {
        "openai",
        "azure",
        "anthropic",
        "bedrock",
        "vertex_ai",
        "gemini",
        "nvidia",
        "huggingface",
        "ollama",
        "openrouter",
    }:
        return normalized
    if "." in provider:
        raise ValueError(
            "Unexpected hostname local upstream target: "
            f"{normalized}. Use the bare local model id instead."
        )
    return f"openai/{normalized}"


def _render_yaml_node(value: object, *, indent: int = 0) -> str:
    prefix = " " * indent
    if isinstance(value, Mapping):
        lines: list[str] = []
        for key, child in value.items():
            if isinstance(child, Mapping | list):
                lines.append(f"{prefix}{key}:")
                lines.append(_render_yaml_node(child, indent=indent + 2))
            else:
                lines.append(f"{prefix}{key}: {_render_yaml_scalar(child)}")
        return "\n".join(lines)
    if isinstance(value, list):
        lines = []
        for child in value:
            if isinstance(child, Mapping):
                nested = _render_yaml_node(child, indent=indent + 2).splitlines()
                lines.append(f"{prefix}- {nested[0].lstrip()}")
                lines.extend(nested[1:])
            elif isinstance(child, list):
                lines.append(f"{prefix}-")
                lines.append(_render_yaml_node(child, indent=indent + 2))
            else:
                lines.append(f"{prefix}- {_render_yaml_scalar(child)}")
        return "\n".join(lines)
    return f"{prefix}{_render_yaml_scalar(value)}"


def _render_yaml_scalar(value: object) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).replace('"', '\\"')
    return f'"{text}"'
