# ruff: noqa: E501
"""Env-file parsing and desired-state resolution."""

from __future__ import annotations

import re
from pathlib import Path
from urllib import parse

from dokploy_wizard.core.planner import build_shared_core_plan
from dokploy_wizard.state.models import (
    DesiredState,
    RawEnvInput,
    StateValidationError,
    Tailnet,
)

_ENV_KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")


def parse_env_file(path: Path) -> RawEnvInput:
    values: dict[str, str] = {}

    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.strip()
        if stripped == "" or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            msg = f"Invalid env line {line_number}: expected KEY=VALUE."
            raise StateValidationError(msg)
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not _ENV_KEY_PATTERN.fullmatch(key):
            msg = f"Invalid env key '{key}' on line {line_number}."
            raise StateValidationError(msg)
        if key in values:
            msg = f"Duplicate env key '{key}' on line {line_number}."
            raise StateValidationError(msg)
        values[key] = value

    return RawEnvInput(format_version=1, values=values)


def resolve_desired_state(raw_env: RawEnvInput) -> DesiredState:
    values = raw_env.values
    root_domain = _require_value(values, "ROOT_DOMAIN")
    stack_name = _get_configured_value(values, "STACK_NAME") or derive_stack_name_from_root_domain(
        root_domain
    )
    resolve_ai_default_model_ref(values)
    parse_litellm_openrouter_models(values)
    parse_litellm_nvidia_models(values)
    _validate_litellm_local_env(values)
    _validate_litellm_nvidia_env(values)
    dokploy_subdomain = _get_configured_value(values, "DOKPLOY_SUBDOMAIN") or "dokploy"
    hostnames: dict[str, str] = {
        "dokploy": _join_hostname(dokploy_subdomain, root_domain),
    }
    from dokploy_wizard.packs.resolver import resolve_pack_selection

    pack_selection = resolve_pack_selection(values, root_domain=root_domain)
    hostnames.update(pack_selection.hostnames)

    tailnet_mirrors = _resolve_tailnet_mirrors(values)
    if tailnet_mirrors is not None:
        tailnets, enable_tailscale, ts_hostname, ts_ssh, ts_tags, ts_routes = tailnet_mirrors
    else:
        # Legacy block: synthesize the one-entry list it means (same shape
        # DesiredState.from_dict applies to old docs) so a converged box
        # compares equal across the upgrade instead of phantom-planning.
        from dokploy_wizard.tailnets import _legacy_tailnet

        enable_tailscale = _resolve_tailscale_enabled(values)
        ts_hostname = _resolve_tailscale_hostname(values)
        ts_ssh = _resolve_tailscale_enable_ssh(values)
        ts_tags = _resolve_tailscale_csv(values, key="TAILSCALE_TAGS")
        ts_routes = _resolve_tailscale_csv(values, key="TAILSCALE_SUBNET_ROUTES")
        tailnets = _legacy_tailnet(values, stack_name=stack_name)
        if tailnets:
            net = tailnets[0]
            tailnets = (
                Tailnet(
                    net_id=net.net_id,
                    mode=net.mode,
                    label=net.label,
                    control_plane=net.control_plane,
                    hostname=ts_hostname,
                    auth_key=net.auth_key,
                    tags=ts_tags,
                    subnet_routes=ts_routes,
                    enable_ssh=ts_ssh,
                ),
            )

    return DesiredState(
        format_version=1,
        stack_name=stack_name,
        root_domain=root_domain,
        dokploy_url=f"https://{hostnames['dokploy']}",
        dokploy_api_url=_resolve_dokploy_api_url(values),
        enable_tailscale=enable_tailscale,
        tailscale_hostname=ts_hostname,
        tailscale_enable_ssh=ts_ssh,
        tailscale_tags=ts_tags,
        tailscale_subnet_routes=ts_routes,
        tailnets=tailnets,
        cloudflare_access_otp_emails=_resolve_access_otp_emails(values),
        litellm_model_access_allow_new_users=_resolve_litellm_model_access_flag(values),
        casdoor_front_door=casdoor_front_door_enabled(values),
        litellm_model_access_allowed_users=_resolve_litellm_model_access_users(values),
        enabled_features=pack_selection.enabled_features,
        selected_packs=pack_selection.selected_packs,
        enabled_packs=pack_selection.enabled_packs,
        hostnames=dict(sorted(hostnames.items())),
        seaweedfs_access_key=_resolve_seaweedfs_secret(
            values, enabled_packs=pack_selection.enabled_packs, key="SEAWEEDFS_ACCESS_KEY"
        ),
        seaweedfs_secret_key=_resolve_seaweedfs_secret(
            values, enabled_packs=pack_selection.enabled_packs, key="SEAWEEDFS_SECRET_KEY"
        ),
        shared_core=build_shared_core_plan(stack_name, pack_selection.enabled_packs, values),
    )


def _join_hostname(subdomain: str, root_domain: str) -> str:
    return f"{subdomain}.{root_domain}".lower()


def derive_stack_name_from_root_domain(root_domain: str) -> str:
    normalized = re.sub(r"[^a-z0-9-]+", "-", root_domain.strip().lower())
    normalized = re.sub(r"-+", "-", normalized).strip("-")
    return normalized or "dokploy-stack"


def _require_value(values: dict[str, str], key: str) -> str:
    value = _get_configured_value(values, key)
    if value is None:
        msg = f"Missing required env key '{key}'."
        raise StateValidationError(msg)
    return value


def _get_configured_value(values: dict[str, str], key: str) -> str | None:
    value = values.get(key)
    if value is None:
        return None
    normalized = value.strip()
    if normalized == "":
        return None
    return normalized


def _has_configured_value(values: dict[str, str], key: str) -> bool:
    return _get_configured_value(values, key) is not None


def resolve_ai_default_model_ref(values: dict[str, str]) -> str | None:
    key_provider = "AI_DEFAULT_PROVIDER"
    key_model = "AI_DEFAULT_MODEL"
    if key_provider in values or key_model in values:
        provider = _get_configured_value(values, key_provider)
        model = _get_configured_value(values, key_model)
        if provider is None and model is None:
            return None
        if provider is None:
            raise StateValidationError(
                "AI_DEFAULT_PROVIDER is required when AI_DEFAULT_MODEL is set. Empty strings count as unset."
            )
        if model is None:
            raise StateValidationError(
                "AI_DEFAULT_MODEL is required when AI_DEFAULT_PROVIDER is set. Empty strings count as unset."
            )
        canonical_provider = _canonical_ai_default_provider(provider)
        if model.startswith(f"{canonical_provider}/"):
            return model
        return f"{canonical_provider}/{model}"
    return None


def parse_litellm_openrouter_models(values: dict[str, str]) -> tuple[tuple[str, str], ...]:
    raw_value = _get_configured_value(values, "LITELLM_OPENROUTER_MODELS")
    if raw_value is None:
        return ()
    pairs: list[tuple[str, str]] = []
    for item in raw_value.split(","):
        normalized_item = item.strip()
        if normalized_item == "":
            continue
        alias, separator, target_model = normalized_item.partition("=")
        if separator == "":
            alias = normalized_item
            target = normalized_item
        else:
            alias = alias.strip()
            target = target_model.strip()
        if alias == "" or target == "":
            raise StateValidationError(
                "LITELLM_OPENROUTER_MODELS entries must be raw model IDs or alias=model pairs."
            )
        if alias in {"openrouter/*", "*"} or target in {"openrouter/*", "*"}:
            raise StateValidationError(
                "LITELLM_OPENROUTER_MODELS does not allow wildcard OpenRouter routes."
            )
        pairs.append((alias, target))
    return tuple(pairs)


def parse_litellm_nvidia_models(values: dict[str, str]) -> tuple[tuple[str, str], ...]:
    raw_value = _get_configured_value(values, "LITELLM_NVIDIA_MODELS")
    if raw_value is None:
        return ()
    pairs: list[tuple[str, str]] = []
    for item in raw_value.split(","):
        normalized_item = item.strip()
        if normalized_item == "":
            continue
        alias, separator, target_model = normalized_item.partition("=")
        if separator == "=":
            alias = _normalize_litellm_nvidia_ref(alias.strip())
            target = _normalize_litellm_nvidia_ref(target_model.strip())
        else:
            alias = _normalize_litellm_nvidia_ref(normalized_item)
            target = alias
        if alias == "" or target == "":
            raise StateValidationError(
                "LITELLM_NVIDIA_MODELS entries must be raw model IDs or non-empty "
                "alias=model pairs."
            )
        pairs.append((alias, target))
    return tuple(pairs)


def _normalize_litellm_nvidia_ref(model_ref: str) -> str:
    if model_ref == "" or model_ref.startswith("nvidia/"):
        return model_ref
    if model_ref == "nvidia/moonshot/kimi-k2.5":
        return "nvidia/moonshotai/kimi-k2.5"
    return f"nvidia/{model_ref}"


def _validate_litellm_nvidia_env(values: dict[str, str]) -> None:
    configured_keys = {
        key
        for key in ("LITELLM_NVIDIA_API_KEY", "LITELLM_NVIDIA_MODELS")
        if _has_configured_value(values, key)
    }
    default_provider = _get_configured_value(values, "AI_DEFAULT_PROVIDER")
    default_selects_nvidia = (
        default_provider is not None and _canonical_ai_default_provider(default_provider) == "nvidia"
    )
    if not configured_keys and not default_selects_nvidia:
        return
    missing = sorted(
        key
        for key in ("LITELLM_NVIDIA_API_KEY", "LITELLM_NVIDIA_BASE_URL")
        if not _has_configured_value(values, key)
    )
    if "LITELLM_NVIDIA_BASE_URL" in missing and _has_configured_value(values, "NVIDIA_BASE_URL"):
        missing.remove("LITELLM_NVIDIA_BASE_URL")
    if missing:
        joined = ", ".join(missing)
        raise StateValidationError(
            "NVIDIA LiteLLM routing requires LITELLM_NVIDIA_API_KEY and "
            f"LITELLM_NVIDIA_BASE_URL. Missing: {joined}."
        )


def _validate_litellm_local_env(values: dict[str, str]) -> None:
    if _has_configured_value(values, "LITELLM_LOCAL_BASE_URL"):
        # The base URL alone is a complete local lane: the autosync sidecar scans
        # the endpoint's /v1/models and registers every served model by name as
        # sync/<host-label>-<id>, rescanned each cycle. LITELLM_LOCAL_MODEL only
        # adds the static alias (local-model.internal/unsloth-active) pinned to
        # that id, and that deployment carries an api_key, so MODEL and KEY stay
        # a pair.
        if _has_configured_value(values, "LITELLM_LOCAL_MODEL") and not _has_configured_value(
            values, "LITELLM_LOCAL_API_KEY"
        ):
            raise StateValidationError(
                "The static local LiteLLM alias requires LITELLM_LOCAL_API_KEY alongside "
                "LITELLM_LOCAL_MODEL. Leave LITELLM_LOCAL_MODEL commented to expose only "
                "the auto-discovered endpoint models."
            )
        return
    provider = _get_configured_value(values, "AI_DEFAULT_PROVIDER")
    default_selects_local = provider is not None and _ai_default_provider_is_local(provider)
    dangling_local_keys = sorted(
        key
        for key in ("LITELLM_LOCAL_MODEL", "LITELLM_LOCAL_API_KEY")
        if _has_configured_value(values, key)
    )
    if default_selects_local or dangling_local_keys:
        raise StateValidationError(
            "Local LiteLLM routing requires LITELLM_LOCAL_BASE_URL. Leave local model keys "
            "commented to use OpenRouter or another remote provider by default."
        )


def _ai_default_provider_is_local(provider: str) -> bool:
    normalized = _canonical_ai_default_provider(provider)
    return normalized == "local" or "." in normalized


def _canonical_ai_default_provider(provider: str) -> str:
    normalized = provider.strip().lower()
    aliases = {"opencode": "opencode-go"}
    return aliases.get(normalized, normalized)


def _resolve_dokploy_api_url(values: dict[str, str]) -> str | None:
    raw_url = _get_configured_value(values, "DOKPLOY_API_URL")
    raw_key = _get_configured_value(values, "DOKPLOY_API_KEY")
    if raw_url is None and raw_key is None:
        return None
    if raw_key is None:
        raise StateValidationError("DOKPLOY_API_URL and DOKPLOY_API_KEY must be provided together.")
    if raw_url is None:
        return "https://" + _join_hostname(
            _get_configured_value(values, "DOKPLOY_SUBDOMAIN") or "dokploy",
            _require_value(values, "ROOT_DOMAIN"),
        )
    parsed = parse.urlparse(raw_url)
    if parsed.scheme not in {"http", "https"} or parsed.netloc == "":
        raise StateValidationError(
            f"DOKPLOY_API_URL must be an absolute http(s) URL, found {raw_url!r}."
        )
    return raw_url.rstrip("/")


def _resolve_tailscale_enabled(values: dict[str, str]) -> bool:
    raw_value = _get_configured_value(values, "ENABLE_TAILSCALE")
    enabled = False if raw_value is None else _parse_bool(raw_value, key="ENABLE_TAILSCALE")
    _validate_tailscale_env(enabled=enabled, values=values)
    return enabled


def _resolve_tailscale_hostname(values: dict[str, str]) -> str | None:
    if not _resolve_tailscale_enabled(values):
        return None


    return _require_value(values, "TAILSCALE_HOSTNAME")


def _resolve_tailscale_enable_ssh(values: dict[str, str]) -> bool:
    if not _resolve_tailscale_enabled(values):
        return False
    raw_value = _get_configured_value(values, "TAILSCALE_ENABLE_SSH")
    if raw_value is None:
        return False
    return _parse_bool(raw_value, key="TAILSCALE_ENABLE_SSH")


def _resolve_tailscale_csv(values: dict[str, str], *, key: str) -> tuple[str, ...]:
    if not _resolve_tailscale_enabled(values):
        return ()
    raw_value = _get_configured_value(values, key) or ""
    if raw_value == "":
        return ()
    items = tuple(sorted({item.strip() for item in raw_value.split(",") if item.strip()}))
    if key == "TAILSCALE_TAGS":
        invalid = [item for item in items if not item.startswith("tag:")]
        if invalid:
            raise StateValidationError(
                f"TAILSCALE_TAGS entries must start with 'tag:', found {invalid}."
            )
    if key == "TAILSCALE_SUBNET_ROUTES":
        invalid = [item for item in items if "/" not in item]
        if invalid:
            raise StateValidationError(
                f"TAILSCALE_SUBNET_ROUTES entries must be CIDR routes, found {invalid}."
            )
    return items


def _resolve_tailnet_mirrors(
    values: dict[str, str],
) -> "tuple[tuple[Tailnet, ...], bool, str | None, bool, tuple[str, ...], tuple[str, ...]] | None":
    """New-format (TAILNETS) mirror values, or None when the legacy block rules."""
    from dokploy_wizard.tailnets import resolve_tailnets

    if not (values.get("TAILNETS") or "").strip():
        return None
    stack_name = _get_configured_value(values, "STACK_NAME") or derive_stack_name_from_root_domain(
        _require_value(values, "ROOT_DOMAIN")
    )
    tailnets = resolve_tailnets(values, stack_name=stack_name)
    first_join = next((net for net in tailnets if net.mode == "join"), None)
    derived = any(net.mode == "join" for net in tailnets)
    declared = _get_configured_value(values, "ENABLE_TAILSCALE")
    if declared is not None and _parse_bool(declared, key="ENABLE_TAILSCALE") != derived:
        raise StateValidationError(
            "ENABLE_TAILSCALE contradicts the joined TAILNETS list: drop the flag "
            "or fix the list (the flag mirrors the join-mode entries)."
        )
    return (
        tailnets,
        derived,
        None if first_join is None else first_join.hostname,
        False if first_join is None else first_join.enable_ssh,
        () if first_join is None else first_join.tags,
        () if first_join is None else first_join.subnet_routes,
    )


def _validate_tailscale_env(*, enabled: bool, values: dict[str, str]) -> None:
    if (values.get("TAILNETS") or "").strip():
        # ADR 0036: with the list keys present the per-net validation in
        # resolve_tailnets owns the posture; the legacy block was already
        # rejected there if anything was carried.
        return
    tailscale_keys = {
        "TAILSCALE_AUTH_KEY",
        "TAILSCALE_HOSTNAME",
        "TAILSCALE_ENABLE_SSH",
        "TAILSCALE_TAGS",
        "TAILSCALE_SUBNET_ROUTES",
    }
    if enabled:
        _require_value(values, "TAILSCALE_AUTH_KEY")
        _require_value(values, "TAILSCALE_HOSTNAME")
        return
    unexpected = sorted(key for key in tailscale_keys if key in values)
    if unexpected:
        raise StateValidationError(f"{unexpected} require ENABLE_TAILSCALE=true.")


def _parse_bool(raw_value: str, *, key: str) -> bool:
    normalized = raw_value.lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise StateValidationError(f"Invalid boolean value for '{key}': {raw_value!r}.")


def _resolve_litellm_model_access_flag(values: dict[str, str]) -> bool:
    # Opt-in by default: a brand-new Coder user's workspace key is minted
    # against the operator's LiteLLM models only when the operator opens the
    # flag or names that login in ALLOWED_LITELLM_ADDITIONAL_USERS (the seeded
    # admin is always exempt). Empty counts as unset, like every other key.
    raw_value = _get_configured_value(values, "ALLOW_LITELLM_MODELS_FOR_NEW_USERS")
    if raw_value is None:
        return False
    return _parse_bool(raw_value, key="ALLOW_LITELLM_MODELS_FOR_NEW_USERS")


def _resolve_litellm_model_access_users(values: dict[str, str]) -> tuple[str, ...]:
    # Coder logins are lowercase by derivation, so the allowlist normalizes
    # case, trims entries, drops duplicates, and sorts: the same input always
    # resolves to the same desired-state tuple and fingerprint.
    raw_value = _get_configured_value(values, "ALLOWED_LITELLM_ADDITIONAL_USERS") or ""
    users = {item.strip().lower() for item in raw_value.split(",") if item.strip()}
    return tuple(sorted(users))


def casdoor_front_door_enabled(values: dict[str, str]) -> bool:
    """CASDOOR_FRONT_DOOR (ADR 0020 front-door addendum): one env line bounces
    every federated surface's login page at the Casdoor door (Coder's password
    auth and the FileX/Gitea sign-in forms hide; the shared IdP session does
    the rest). Lenient like its sibling CASDOOR_REQUIRE_MFA: only the usual
    truthy spellings flip it; unset or anything else keeps the side-by-side
    login posture this stack shipped with through rung F.
    """
    raw_value = _get_configured_value(values, "CASDOOR_FRONT_DOOR")
    if raw_value is None:
        return False
    return raw_value.strip().lower() in {"1", "true", "yes", "on"}


CODER_IMAGE_DEFAULT = "ghcr.io/coder/coder"
CODER_IMAGE_TAG_DEFAULT = "v2.40.1"  # ADR 0020 front-door addendum, correction 4:
# the coder pack used to render `:latest` and a routine redeploy silently
# moved the box v2.39.4 -> v2.40.1 (DB migrations and the token API with it).
# Pinned like every other image in the stack; bump deliberately.


def resolve_coder_image_ref(values: dict[str, str]) -> str:
    """CODER_IMAGE/CODER_IMAGE_TAG -> the compose image reference.

    Blank counts as unset (like every other key); the tag is taken verbatim
    (digest spellings included), so `CODER_IMAGE_TAG=sha256:...` pins by
    digest for operators who want that.
    """
    image = _get_configured_value(values, "CODER_IMAGE") or CODER_IMAGE_DEFAULT
    tag = _get_configured_value(values, "CODER_IMAGE_TAG") or CODER_IMAGE_TAG_DEFAULT
    return f"{image}:{tag}"


def _resolve_access_otp_emails(values: dict[str, str]) -> tuple[str, ...]:
    raw_value = _get_configured_value(values, "CLOUDFLARE_ACCESS_OTP_EMAILS") or ""
    if raw_value == "":
        # Access OTP is opt-in. Every public surface the wizard ships today
        # (Dokploy, Coder, Moodle, DocuSeal, the LiteLLM admin UI)
        # sits behind its own application login, so wrapping them in Cloudflare
        # Access would only add a second, weaker identity gate. Operators who
        # want the extra layer for a future unauthenticated surface list their
        # emails here and the cloudflare_access phase takes over.
        return ()
    items = tuple(sorted({item.strip().lower() for item in raw_value.split(",") if item.strip()}))
    invalid = [item for item in items if "@" not in item]
    if invalid:
        raise StateValidationError(
            f"CLOUDFLARE_ACCESS_OTP_EMAILS entries must be valid email addresses, found {invalid}."
        )
    return items


def _resolve_seaweedfs_secret(
    values: dict[str, str], *, enabled_packs: tuple[str, ...], key: str
) -> str | None:
    raw_value = _get_configured_value(values, key)
    if "seaweedfs" not in enabled_packs:
        if raw_value is not None:
            raise StateValidationError(f"{key} requires the 'seaweedfs' pack.")
        return None
    return raw_value
