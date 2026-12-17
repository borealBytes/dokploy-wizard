"""Typed models for wizard state documents."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

from dokploy_wizard.core.models import SharedCorePlan
from dokploy_wizard.tailnets import (
    LEGACY_TAILNET_ID,
    NET_ID_PATTERN,
    TAILNET_MODES,
    validate_tailnet_set,
)

STATE_FORMAT_VERSION = 1
LEGACY_LIFECYCLE_CHECKPOINT_CONTRACT_VERSION = 1
LIFECYCLE_CHECKPOINT_CONTRACT_VERSION = 2


class StateValidationError(ValueError):
    """Raised when state documents fail validation."""


def _require_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or value == "":
        msg = f"Expected non-empty string for '{key}'."
        raise StateValidationError(msg)
    return value


def _require_int(payload: dict[str, Any], key: str) -> int:
    value = payload.get(key)
    if not isinstance(value, int):
        msg = f"Expected integer for '{key}'."
        raise StateValidationError(msg)
    return value


def _require_bool(payload: dict[str, Any], key: str) -> bool:
    value = payload.get(key)
    if not isinstance(value, bool):
        msg = f"Expected boolean for '{key}'."
        raise StateValidationError(msg)
    return value


def _optional_bool(payload: dict[str, Any], key: str, *, default: bool) -> bool:
    value = payload.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", "", "<redacted>"}:
            return False
    msg = f"Expected boolean for '{key}'."
    raise StateValidationError(msg)


def _require_optional_nonempty_string(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or value == "":
        msg = f"Expected non-empty string or null for '{key}'."
        raise StateValidationError(msg)
    return value


def _require_string_list(payload: dict[str, Any], key: str) -> tuple[str, ...]:
    value = payload.get(key)
    if not isinstance(value, list) or any(
        not isinstance(item, str) or item == "" for item in value
    ):
        msg = f"Expected list of non-empty strings for '{key}'."
        raise StateValidationError(msg)
    return tuple(value)


def _optional_string_list(payload: dict[str, Any], key: str) -> tuple[str, ...]:
    value = payload.get(key)
    if value is None:
        return ()
    if not isinstance(value, list) or any(
        not isinstance(item, str) or item == "" for item in value
    ):
        msg = f"Expected list of non-empty strings for '{key}'."
        raise StateValidationError(msg)
    return tuple(value)


def _require_string_map(
    payload: dict[str, Any], key: str, *, allow_empty_values: bool = False
) -> dict[str, str]:
    value = payload.get(key)
    if not isinstance(value, dict):
        msg = f"Expected object for '{key}'."
        raise StateValidationError(msg)

    normalized: dict[str, str] = {}
    for map_key, map_value in value.items():
        if not isinstance(map_key, str) or map_key == "":
            msg = f"Expected non-empty string keys in '{key}'."
            raise StateValidationError(msg)
        if not isinstance(map_value, str) or (not allow_empty_values and map_value == ""):
            qualifier = "string" if allow_empty_values else "non-empty string"
            msg = f"Expected {qualifier} values in '{key}'."
            raise StateValidationError(msg)
        normalized[map_key] = map_value
    return normalized


def _require_format_version(payload: dict[str, Any]) -> int:
    version = _require_int(payload, "format_version")
    if version != STATE_FORMAT_VERSION:
        msg = f"Unsupported format_version {version}; expected {STATE_FORMAT_VERSION}."
        raise StateValidationError(msg)
    return version


def _normalize_rendered_compose(value: str) -> str:
    """Normalize rendered compose content before hashing."""

    return "\n".join(
        line.rstrip() for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ).strip()


def _require_sha256_hex(payload: dict[str, Any], key: str) -> str:
    value = _require_string(payload, key)
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        msg = f"Expected 64-character lowercase SHA-256 hex string for '{key}'."
        raise StateValidationError(msg)
    return value


def _require_lifecycle_checkpoint_contract_version(payload: dict[str, Any]) -> int:
    version = payload.get(
        "lifecycle_checkpoint_contract_version",
        LEGACY_LIFECYCLE_CHECKPOINT_CONTRACT_VERSION,
    )
    if not isinstance(version, int):
        msg = "Expected integer for 'lifecycle_checkpoint_contract_version'."
        raise StateValidationError(msg)
    if version not in {
        LEGACY_LIFECYCLE_CHECKPOINT_CONTRACT_VERSION,
        LIFECYCLE_CHECKPOINT_CONTRACT_VERSION,
    }:
        msg = (
            "Unsupported lifecycle_checkpoint_contract_version "
            f"{version}; expected one of "
            f"{LEGACY_LIFECYCLE_CHECKPOINT_CONTRACT_VERSION} or "
            f"{LIFECYCLE_CHECKPOINT_CONTRACT_VERSION}."
        )
        raise StateValidationError(msg)
    return version


@dataclass(frozen=True)
class ComposeEnvSpecMetadataState:
    """Persisted Dokploy env-spec metadata without raw values."""

    name: str
    owner: str
    target_services: tuple[str, ...]
    source: str
    sensitive: bool
    redacted_fingerprint: str
    placeholder: str | None = None
    required: bool = True
    dokploy_scope: str = "compose"
    ownership_marker: str = "dokploy-wizard"

    def __post_init__(self) -> None:
        if self.name == "" or self.owner == "" or self.source == "":
            msg = "Compose env metadata requires non-empty name, owner, and source."
            raise StateValidationError(msg)
        if self.dokploy_scope == "" or self.ownership_marker == "":
            msg = "Compose env metadata requires non-empty scope and ownership marker."
            raise StateValidationError(msg)
        if self.redacted_fingerprint == "":
            msg = "Compose env metadata requires a non-empty redacted fingerprint."
            raise StateValidationError(msg)
        if any(service == "" for service in self.target_services):
            msg = "Compose env metadata target services must be non-empty strings."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "dokploy_scope": self.dokploy_scope,
            "name": self.name,
            "owner": self.owner,
            "ownership_marker": self.ownership_marker,
            "redacted_fingerprint": self.redacted_fingerprint,
            "required": self.required,
            "sensitive": self.sensitive,
            "source": self.source,
            "target_services": list(self.target_services),
        }
        if self.placeholder is not None:
            payload["placeholder"] = self.placeholder
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ComposeEnvSpecMetadataState:
        return cls(
            name=_require_string(payload, "name"),
            owner=_require_string(payload, "owner"),
            target_services=_require_string_list(payload, "target_services"),
            source=_require_string(payload, "source"),
            sensitive=_require_bool(payload, "sensitive"),
            redacted_fingerprint=_require_string(payload, "redacted_fingerprint"),
            placeholder=_require_optional_nonempty_string(payload, "placeholder"),
            required=_require_bool(payload, "required"),
            dokploy_scope=_require_string(payload, "dokploy_scope"),
            ownership_marker=_require_string(payload, "ownership_marker"),
        )

    @classmethod
    def from_env_spec(cls, spec: Any) -> ComposeEnvSpecMetadataState:
        return cls(
            name=getattr(spec, "name"),
            owner=getattr(spec, "owner"),
            target_services=tuple(getattr(spec, "target_services")),
            source=getattr(spec, "source"),
            sensitive=getattr(spec, "sensitive"),
            redacted_fingerprint=getattr(spec, "redacted_fingerprint"),
            placeholder=getattr(spec, "placeholder"),
            required=getattr(spec, "required"),
            dokploy_scope=getattr(spec, "dokploy_scope"),
            ownership_marker=getattr(spec, "ownership_marker"),
        )


def _compose_env_spec_metadata(
    env_specs: Sequence[Any],
) -> tuple[ComposeEnvSpecMetadataState, ...]:
    return tuple(
        sorted(
            (ComposeEnvSpecMetadataState.from_env_spec(spec) for spec in env_specs),
            key=lambda item: (
                item.name,
                item.owner,
                item.target_services,
                item.source,
                item.placeholder or "",
                item.required,
                item.dokploy_scope,
                item.ownership_marker,
                item.sensitive,
                item.redacted_fingerprint,
            ),
        )
    )


def _require_compose_env_spec_metadata(
    payload: dict[str, Any], key: str
) -> tuple[ComposeEnvSpecMetadataState, ...]:
    value = payload.get(key)
    if value is None:
        return ()
    if not isinstance(value, list):
        msg = f"Expected list for '{key}'."
        raise StateValidationError(msg)
    normalized: list[ComposeEnvSpecMetadataState] = []
    for item in value:
        if not isinstance(item, dict):
            msg = f"Expected object values in '{key}'."
            raise StateValidationError(msg)
        normalized.append(ComposeEnvSpecMetadataState.from_dict(item))
    return tuple(normalized)


@dataclass(frozen=True)
class ComposeArtifactHashState:
    """Persisted rendered compose metadata without storing raw YAML."""

    service_id: str
    rendered_compose_sha256: str
    env_spec_metadata: tuple[ComposeEnvSpecMetadataState, ...] = ()

    def __post_init__(self) -> None:
        if self.service_id == "":
            msg = "Compose artifact service_id cannot be empty."
            raise StateValidationError(msg)
        if len(self.rendered_compose_sha256) != 64 or any(
            character not in "0123456789abcdef" for character in self.rendered_compose_sha256
        ):
            msg = "Compose artifact hash must be a 64-character lowercase SHA-256 hex string."
            raise StateValidationError(msg)
        object.__setattr__(self, "env_spec_metadata", tuple(self.env_spec_metadata))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "service_id": self.service_id,
            "rendered_compose_sha256": self.rendered_compose_sha256,
        }
        if self.env_spec_metadata:
            payload["env_spec_metadata"] = [
                item.to_dict() for item in self.env_spec_metadata
            ]
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ComposeArtifactHashState:
        return cls(
            service_id=_require_string(payload, "service_id"),
            rendered_compose_sha256=_require_sha256_hex(payload, "rendered_compose_sha256"),
            env_spec_metadata=_require_compose_env_spec_metadata(
                payload, "env_spec_metadata"
            ),
        )

    @classmethod
    def from_rendered_compose(
        cls, *, service_id: str, rendered_compose: str, env_specs: Sequence[Any] = ()
    ) -> ComposeArtifactHashState:
        normalized = _normalize_rendered_compose(rendered_compose)
        return cls(
            service_id=service_id,
            rendered_compose_sha256=sha256(normalized.encode("utf-8")).hexdigest(),
            env_spec_metadata=_compose_env_spec_metadata(env_specs),
        )


def _require_compose_artifact_hashes(
    payload: dict[str, Any], key: str
) -> dict[str, ComposeArtifactHashState]:
    value = payload.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        msg = f"Expected object for '{key}'."
        raise StateValidationError(msg)

    normalized: dict[str, ComposeArtifactHashState] = {}
    for service_key, service_payload in value.items():
        if not isinstance(service_key, str) or service_key == "":
            msg = f"Expected non-empty string keys in '{key}'."
            raise StateValidationError(msg)
        if not isinstance(service_payload, dict):
            msg = f"Expected object values in '{key}'."
            raise StateValidationError(msg)
        normalized[service_key] = ComposeArtifactHashState.from_dict(service_payload)
    return normalized


@dataclass(frozen=True)
class RawEnvInput:
    """Normalized raw env-file input."""

    format_version: int
    values: dict[str, str]

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        if not self.values:
            msg = "Raw env input cannot be empty."
            raise StateValidationError(msg)
        for key, value in self.values.items():
            if key == "" or not isinstance(value, str):
                msg = "Raw env input keys must be non-empty strings and values must be strings."
                raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "values": dict(sorted(self.values.items())),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RawEnvInput:
        return cls(
            format_version=_require_format_version(payload),
            values=_require_string_map(payload, "values", allow_empty_values=True),
        )


@dataclass(frozen=True)
class Tailnet:
    """One resolved tailnet membership (ADR 0036).

    ``auth_key`` is deliberately excluded from the serialized document: the
    secret rides the env file or the ``tailnet-keys/`` file lane, never the
    state doc, exactly like the legacy ``TAILSCALE_AUTH_KEY``.
    """

    net_id: str
    mode: str
    label: str
    control_plane: bool
    hostname: str | None
    auth_key: str | None = None
    tags: tuple[str, ...] = ()
    subnet_routes: tuple[str, ...] = ()
    enable_ssh: bool = False
    # ADR 0036 policy-lane addendum: the OS users the hosted net's ssh rule
    # admits (``TAILNET_<ID>_SSH_USERS``; the stored default mirrors the
    # documented one so state round-trips are honest).
    ssh_users: tuple[str, ...] = ("root",)
    # ``TAILNET_<ID>_POLICY_JSON``: an operator policy document the lane
    # converges instead of the wizard-generated one (escape hatch, not an
    # ownership handover — the wizard still compares, checks, and sets).
    policy_json: str | None = None

    def __post_init__(self) -> None:
        if not NET_ID_PATTERN.match(self.net_id):
            msg = f"Tailnet id {self.net_id!r} must match {NET_ID_PATTERN.pattern}."
            raise StateValidationError(msg)
        if self.mode not in TAILNET_MODES:
            msg = f"Tailnet {self.net_id!r} has unknown mode {self.mode!r}."
            raise StateValidationError(msg)
        if self.hostname is not None and self.hostname == "":
            msg = f"Tailnet {self.net_id!r} hostname cannot be an empty string."
            raise StateValidationError(msg)
        if sorted(self.tags) != list(self.tags):
            msg = f"Tailnet {self.net_id!r} tags must be stored in sorted order."
            raise StateValidationError(msg)
        if sorted(self.subnet_routes) != list(self.subnet_routes):
            msg = f"Tailnet {self.net_id!r} subnet routes must be stored in sorted order."
            raise StateValidationError(msg)
        if not self.ssh_users:
            msg = f"Tailnet {self.net_id!r} ssh_users cannot be empty (use the default)."
            raise StateValidationError(msg)
        if sorted(self.ssh_users) != list(self.ssh_users):
            msg = f"Tailnet {self.net_id!r} ssh_users must be stored in sorted order."
            raise StateValidationError(msg)
        if self.policy_json is not None and self.policy_json.strip() == "":
            msg = f"Tailnet {self.net_id!r} policy_json cannot be an empty string."
            raise StateValidationError(msg)

    @property
    def is_join(self) -> bool:
        return self.mode == "join"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "net_id": self.net_id,
            "mode": self.mode,
            "label": self.label,
            "control_plane": self.control_plane,
            "hostname": self.hostname,
            "tags": list(self.tags),
            "subnet_routes": list(self.subnet_routes),
            "enable_ssh": self.enable_ssh,
        }
        # Only non-default policy-lane knobs join the document, so pre-0036
        # state docs stay byte-identical on round-trip.
        if self.ssh_users != ("root",):
            payload["ssh_users"] = list(self.ssh_users)
        if self.policy_json is not None:
            payload["policy_json"] = self.policy_json
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Tailnet":
        hostname = payload.get("hostname")
        if hostname is not None and not isinstance(hostname, str):
            msg = "Tailnet hostname must be a string or null."
            raise StateValidationError(msg)
        return cls(
            net_id=_require_string(payload, "net_id"),
            mode=_require_string(payload, "mode"),
            label=_require_string(payload, "label"),
            control_plane=_require_bool(payload, "control_plane"),
            hostname=hostname,
            tags=_require_string_list(payload, "tags"),
            subnet_routes=_require_string_list(payload, "subnet_routes"),
            enable_ssh=_optional_bool(payload, "enable_ssh", default=False),
            ssh_users=_optional_string_list(payload, "ssh_users") or ("root",),
            policy_json=_require_optional_nonempty_string(payload, "policy_json"),
        )


@dataclass(frozen=True)
class DesiredState:
    """Deterministic desired configuration resolved from raw input."""

    format_version: int
    stack_name: str
    root_domain: str
    dokploy_url: str
    dokploy_api_url: str | None
    enable_tailscale: bool
    tailscale_hostname: str | None
    tailscale_enable_ssh: bool
    tailscale_tags: tuple[str, ...]
    tailscale_subnet_routes: tuple[str, ...]
    cloudflare_access_otp_emails: tuple[str, ...]
    enabled_features: tuple[str, ...]
    selected_packs: tuple[str, ...]
    enabled_packs: tuple[str, ...]
    hostnames: dict[str, str]
    seaweedfs_access_key: str | None
    seaweedfs_secret_key: str | None
    shared_core: SharedCorePlan
    # Per-user LiteLLM workspace-key policy (template MINTPY lane + the
    # shared-core reconcile sweep): brand-new Coder users get the operator's
    # models on their minted workspace key only when the flag is on or their
    # login is allowlisted. The seeded admin is always exempt — its login is
    # derived from the admin email at apply time, not modeled here. Defaults
    # keep pre-policy state documents loadable.
    litellm_model_access_allow_new_users: bool = False
    litellm_model_access_allowed_users: tuple[str, ...] = ()
    # ADR 0020 front-door addendum: CASDOOR_FRONT_DOOR — bounce every
    # federated surface's login at the Casdoor door (part of the desired
    # state so flipping it is drift by construction: modify plans it, the
    # fingerprint moves, no special-casing in the classifier's equality).
    casdoor_front_door: bool = False
    # ADR 0036 multi-tailnet model. Empty tuple is a legal state: "no
    # networks". Legacy docs without the key synthesize one join net from
    # the mirror fields (below), so an env file that never mentions
    # TAILNETS resolves to exactly the posture it shipped with. The
    # enable_tailscale/tailscale_* mirror fields stay populated for the
    # host-daemon lane so every pre-ADR-0036 reader keeps working.
    tailnets: tuple[Tailnet, ...] = ()

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        if self.stack_name == "" or self.root_domain == "" or self.dokploy_url == "":
            msg = "Desired state core string fields must be non-empty."
            raise StateValidationError(msg)
        if self.dokploy_api_url == "":
            msg = "Desired state Dokploy API URL cannot be an empty string."
            raise StateValidationError(msg)
        if self.enable_tailscale and self.tailscale_hostname is None:
            msg = "Desired state tailscale hostname is required when Tailscale is enabled."
            raise StateValidationError(msg)
        if not self.enable_tailscale and self.tailscale_hostname is not None:
            msg = "Desired state tailscale hostname must be omitted when Tailscale is disabled."
            raise StateValidationError(msg)
        if sorted(self.tailscale_tags) != list(self.tailscale_tags):
            msg = "Tailscale tags must be stored in sorted order."
            raise StateValidationError(msg)
        if sorted(self.tailscale_subnet_routes) != list(self.tailscale_subnet_routes):
            msg = "Tailscale subnet routes must be stored in sorted order."
            raise StateValidationError(msg)
        if sorted(self.cloudflare_access_otp_emails) != list(self.cloudflare_access_otp_emails):
            msg = "Cloudflare Access OTP emails must be stored in sorted order."
            raise StateValidationError(msg)
        if sorted(self.litellm_model_access_allowed_users) != list(
            self.litellm_model_access_allowed_users
        ):
            msg = "LiteLLM model-access allowlist must be stored in sorted order."
            raise StateValidationError(msg)
        if (self.seaweedfs_access_key is None) != (self.seaweedfs_secret_key is None):
            msg = "SeaweedFS access and secret keys must be provided together."
            raise StateValidationError(msg)
        if "seaweedfs" not in self.enabled_packs and self.seaweedfs_access_key is not None:
            msg = "SeaweedFS credentials must be omitted when the SeaweedFS pack is disabled."
            raise StateValidationError(msg)
        if sorted(self.enabled_features) != list(self.enabled_features):
            msg = "Enabled features must be stored in sorted order."
            raise StateValidationError(msg)
        if sorted(self.selected_packs) != list(self.selected_packs):
            msg = "Selected packs must be stored in sorted order."
            raise StateValidationError(msg)
        if sorted(self.enabled_packs) != list(self.enabled_packs):
            msg = "Enabled packs must be stored in sorted order."
            raise StateValidationError(msg)
        if not set(self.selected_packs).issubset(self.enabled_packs):
            msg = "Selected packs must be a subset of enabled packs."
            raise StateValidationError(msg)
        if any(value == "" for value in self.hostnames.values()):
            msg = "Desired hostnames must be non-empty strings."
            raise StateValidationError(msg)
        # ADR 0036: the tailnet list is the truth when present; the legacy
        # mirror fields must describe the same first join network, never a
        # different one. An EMPTY list is the pre-ADR-0036 convention (the
        # mirrors alone are truth) so manual constructions and old fixtures
        # keep loading without the field.
        if self.tailnets:
            validate_tailnet_set(self.tailnets, enabled_packs=self.enabled_packs)
            first_join = next((net for net in self.tailnets if net.mode == "join"), None)
            joined = any(net.mode == "join" for net in self.tailnets)
            if joined != self.enable_tailscale:
                msg = "enable_tailscale must mirror the joined tailnet list."
                raise StateValidationError(msg)
            if first_join is None:
                if self.tailscale_hostname is not None:
                    msg = "Tailscale hostname requires a joined tailnet."
                    raise StateValidationError(msg)
            elif first_join.hostname != self.tailscale_hostname:
                msg = "tailscale_hostname must mirror the first joined tailnet's hostname."
                raise StateValidationError(msg)
            if first_join is not None and first_join.tags != self.tailscale_tags:
                msg = "tailscale_tags must mirror the first joined tailnet's tags."
                raise StateValidationError(msg)
            if first_join is not None and first_join.subnet_routes != self.tailscale_subnet_routes:
                msg = (
                    "tailscale_subnet_routes must mirror the first joined tailnet's routes."
                )
                raise StateValidationError(msg)
            if first_join is not None and first_join.enable_ssh != self.tailscale_enable_ssh:
                msg = "tailscale_enable_ssh must mirror the first joined tailnet."
                raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "stack_name": self.stack_name,
            "root_domain": self.root_domain,
            "dokploy_url": self.dokploy_url,
            "dokploy_api_url": self.dokploy_api_url,
            "enable_tailscale": self.enable_tailscale,
            "tailscale_hostname": self.tailscale_hostname,
            "tailscale_enable_ssh": self.tailscale_enable_ssh,
            "tailscale_tags": list(self.tailscale_tags),
            "tailscale_subnet_routes": list(self.tailscale_subnet_routes),
            "cloudflare_access_otp_emails": list(self.cloudflare_access_otp_emails),
            "litellm_model_access_allow_new_users": self.litellm_model_access_allow_new_users,
            "litellm_model_access_allowed_users": list(self.litellm_model_access_allowed_users),
            "casdoor_front_door": self.casdoor_front_door,
            "tailnets": [net.to_dict() for net in self.tailnets],
            "enabled_features": list(self.enabled_features),
            "selected_packs": list(self.selected_packs),
            "enabled_packs": list(self.enabled_packs),
            "hostnames": dict(sorted(self.hostnames.items())),
            "seaweedfs_access_key": self.seaweedfs_access_key,
            "seaweedfs_secret_key": self.seaweedfs_secret_key,
            "shared_core": self.shared_core.to_dict(),
        }

    def fingerprint(self) -> str:
        import json

        encoded = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return sha256(encoded.encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> DesiredState:
        return cls(
            format_version=_require_format_version(payload),
            stack_name=_require_string(payload, "stack_name"),
            root_domain=_require_string(payload, "root_domain"),
            dokploy_url=_require_string(payload, "dokploy_url"),
            dokploy_api_url=_require_optional_string(payload, "dokploy_api_url"),
            enable_tailscale=_require_bool(payload, "enable_tailscale"),
            tailscale_hostname=_require_optional_string(payload, "tailscale_hostname"),
            tailscale_enable_ssh=_optional_bool(
                payload, "tailscale_enable_ssh", default=False
            ),
            tailscale_tags=_require_string_list(payload, "tailscale_tags"),
            tailscale_subnet_routes=_require_string_list(payload, "tailscale_subnet_routes"),
            cloudflare_access_otp_emails=_require_string_list(
                payload, "cloudflare_access_otp_emails"
            ),
            # Optional with defaults: state docs written before the policy
            # feature must keep loading (and re-serializing) unchanged.
            litellm_model_access_allow_new_users=_optional_bool(
                payload, "litellm_model_access_allow_new_users", default=False
            ),
            litellm_model_access_allowed_users=_optional_string_list(
                payload, "litellm_model_access_allowed_users"
            ),
            # ADR 0020 front-door addendum: same optional-with-default rule —
            # docs written before the flag load unchanged and re-serialize as
            # OFF, exactly the posture they were born in.
            casdoor_front_door=_optional_bool(payload, "casdoor_front_door", default=False),
            tailnets=_resolve_tailnets_payload(payload),
            enabled_features=_require_string_list(payload, "enabled_features"),
            selected_packs=_require_string_list(payload, "selected_packs"),
            enabled_packs=_require_string_list(payload, "enabled_packs"),
            hostnames=_require_string_map(payload, "hostnames"),
            seaweedfs_access_key=_require_optional_string(payload, "seaweedfs_access_key"),
            seaweedfs_secret_key=_require_optional_string(payload, "seaweedfs_secret_key"),
            shared_core=_require_shared_core(payload, "shared_core"),
        )


def _require_shared_core(payload: dict[str, Any], key: str) -> SharedCorePlan:
    value = payload.get(key)
    if not isinstance(value, dict):
        msg = f"Expected object for '{key}'."
        raise StateValidationError(msg)
    try:
        return SharedCorePlan.from_dict(value)
    except ValueError as error:
        raise StateValidationError(str(error)) from error


def _resolve_tailnets_payload(payload: dict[str, Any]) -> tuple[Tailnet, ...]:
    value = payload.get("tailnets")
    if value is None:
        # ADR 0036 compatibility: a doc written before the field carries its
        # tailnet posture in the legacy mirror fields; synthesize the exact
        # single-entry list resolve_desired_state produces for them, so an
        # upgrade never re-plans a converged box (mirror checks in
        # DesiredState.__post_init__ then hold by construction).
        if not _require_bool(payload, "enable_tailscale"):
            return ()
        return (
            Tailnet(
                net_id=LEGACY_TAILNET_ID,
                mode="join",
                label="Tailscale",
                control_plane=True,
                hostname=_require_optional_string(payload, "tailscale_hostname"),
                tags=_require_string_list(payload, "tailscale_tags"),
                subnet_routes=_require_string_list(payload, "tailscale_subnet_routes"),
                enable_ssh=_optional_bool(payload, "tailscale_enable_ssh", default=False),
            ),
        )
    if not isinstance(value, list):
        msg = "Desired state 'tailnets' must be a list."
        raise StateValidationError(msg)
    return tuple(
        Tailnet.from_dict(dict(item)) if isinstance(item, dict) else _bad_tailnet_item(item)
        for item in value
    )


def _bad_tailnet_item(item: Any) -> Tailnet:
    msg = f"Desired state tailnet entries must be objects, got {type(item).__name__}."
    raise StateValidationError(msg)


def _require_optional_string(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        msg = f"Expected string or null for '{key}'."
        raise StateValidationError(msg)
    return value


# The Coder workspace issuer is not a chat consumer: it exists so every coder
# workspace can mint its own virtual key (named after the workspace) during
# startup, with /key/generate, /key/info, and /key/delete as its only routes.
# Child keys are what workspaces actually send inference with.
LITELLM_WORKSPACE_ISSUER_CONSUMER = "coder-workspace-issuer"

LITELLM_CONSUMER_VIRTUAL_KEY_NAMES = (
    "coder-hermes",
    "coder-workspace-issuer",
    "dokploy-ai",
)

LITELLM_GENERATED_MASTER_KEY_PREFIX = "sk-litellm-master"
LITELLM_GENERATED_VIRTUAL_KEY_PREFIXES = {
    "coder-hermes": "sk-litellm-coder-hermes",
    "coder-workspace-issuer": "sk-litellm-coder-workspace-issuer",
    "dokploy-ai": "sk-litellm-dokploy-ai",
}

SEAWEEDFS_GENERATED_SECRET_PREFIXES = {
    "access_key": "seaweedfs-access-key",
    "secret_key": "seaweedfs-secret-key",
}


def litellm_key_uses_virtual_key_format(value: str) -> bool:
    return value.startswith("sk-")


@dataclass(frozen=True)
class LiteLLMGeneratedKeys:
    """Wizard-managed LiteLLM secrets persisted outside install.env."""

    format_version: int
    master_key: str
    salt_key: str
    virtual_keys: dict[str, str]

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        if self.master_key == "" or self.salt_key == "":
            msg = "LiteLLM master_key and salt_key must be non-empty strings."
            raise StateValidationError(msg)

        if any(key == "" or value == "" for key, value in self.virtual_keys.items()):
            msg = "LiteLLM virtual_keys must use non-empty names and values."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "master_key": self.master_key,
            "salt_key": self.salt_key,
            "virtual_keys": dict(sorted(self.virtual_keys.items())),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> LiteLLMGeneratedKeys:
        return cls(
            format_version=_require_format_version(payload),
            master_key=_require_string(payload, "master_key"),
            salt_key=_require_string(payload, "salt_key"),
            virtual_keys=_require_string_map(payload, "virtual_keys"),
        )


@dataclass(frozen=True)
class SeaweedFsGeneratedSecrets:
    """Wizard-managed SeaweedFS S3 credentials persisted outside install.env."""

    format_version: int
    access_key: str
    secret_key: str

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        if self.access_key == "" or self.secret_key == "":
            msg = "SeaweedFS generated access_key and secret_key must be non-empty strings."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_key": self.access_key,
            "format_version": self.format_version,
            "secret_key": self.secret_key,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> SeaweedFsGeneratedSecrets:
        return cls(
            format_version=_require_format_version(payload),
            access_key=_require_string(payload, "access_key"),
            secret_key=_require_string(payload, "secret_key"),
        )


@dataclass(frozen=True)
class LiteLLMImagePin:
    """Operator-approved LiteLLM image pin persisted in the state directory.

    The `upgrade` command writes this document when an operator applies a tag bump,
    and every later render (install/modify/upgrade) prefers it over the
    `LITELLM_IMAGE_TAG` env value so a plain rerun never silently reverts the stack.
    Rollback is the inverse: write the previous tag back and let modify redeploy.
    """

    format_version: int
    image: str
    tag: str
    updated_at: str

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        if self.image == "" or self.tag == "" or self.updated_at == "":
            msg = "LiteLLM image pin image, tag, and updated_at must be non-empty strings."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "image": self.image,
            "tag": self.tag,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> LiteLLMImagePin:
        return cls(
            format_version=_require_format_version(payload),
            image=_require_string(payload, "image"),
            tag=_require_string(payload, "tag"),
            updated_at=_require_string(payload, "updated_at"),
        )


@dataclass(frozen=True)
class CasdoorImagePin:
    """Operator-approved Casdoor image pin persisted in the state directory.

    The sibling of ``LiteLLMImagePin`` (ADR 0020): ``upgrade --casdoor`` writes
    this document, and every later render prefers it over ``CASDOOR_IMAGE_TAG``
    so a plain rerun never silently reverts the identity provider. Rollback is
    the same inverse: write the previous tag back and let modify redeploy.
    """

    format_version: int
    image: str
    tag: str
    updated_at: str

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        if self.image == "" or self.tag == "" or self.updated_at == "":
            msg = "Casdoor image pin image, tag, and updated_at must be non-empty strings."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "image": self.image,
            "tag": self.tag,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> CasdoorImagePin:
        return cls(
            format_version=_require_format_version(payload),
            image=_require_string(payload, "image"),
            tag=_require_string(payload, "tag"),
            updated_at=_require_string(payload, "updated_at"),
        )


@dataclass(frozen=True)
class CasdoorClientRecord:
    """One OIDC client the seed lane issued (ADR 0020, rung E).

    ``client_id``/``client_secret`` are the values the server carries after
    adoption (server-wins doctrine): consumers get exactly what Casdoor
    authenticates against, so a manual rotation in the console surfaces here
    on the next pass rather than drifting silently.
    """

    surface: str
    app_name: str
    client_id: str
    client_secret: str
    redirect_uris: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.surface == "" or self.app_name == "":
            msg = "Casdoor client record surface and app_name must be non-empty strings."
            raise StateValidationError(msg)
        if self.client_id == "" or self.client_secret == "":
            msg = "Casdoor client record client_id and client_secret must be non-empty strings."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface": self.surface,
            "app_name": self.app_name,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uris": list(self.redirect_uris),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> CasdoorClientRecord:
        return cls(
            surface=_require_string(payload, "surface"),
            app_name=_require_string(payload, "app_name"),
            client_id=_require_string(payload, "client_id"),
            client_secret=_require_string(payload, "client_secret"),
            redirect_uris=_require_string_list(payload, "redirect_uris"),
        )


@dataclass(frozen=True)
class CasdoorClientsDocument:
    """Seed-lane output persisted in the state directory (ADR 0020, rung E).

    ``cert_fingerprint`` is the signing-keypair assertion the ADR promised:
    the first pass records the baseline, a later mismatch is a rotated key
    (lost volume), and the seed lane raises it as a loud note.
    """

    format_version: int
    updated_at: str
    clients: tuple[CasdoorClientRecord, ...]
    cert_fingerprint: str | None = None
    # ADR 0020 directive addendum: True once a shared-core pass rendered the
    # GENERIC_* SSO block into the accepted compose. The lines are synthesized
    # from this document, not from the env ledger, so the modify planner needs
    # this applied-state oracle to know the delivery already happened (the
    # exact correction-9 blindness, one service over). Survives reseeds; the
    # shared-core pass that ships the block sets it.
    litellm_sso_shipped: bool = False

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        if self.updated_at == "":
            msg = "Casdoor clients document updated_at must be a non-empty string."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "updated_at": self.updated_at,
            "cert_fingerprint": self.cert_fingerprint,
            "litellm_sso_shipped": self.litellm_sso_shipped,
            "clients": [client.to_dict() for client in self.clients],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> CasdoorClientsDocument:
        fingerprint = payload.get("cert_fingerprint")
        if fingerprint is not None and not isinstance(fingerprint, str):
            msg = "Casdoor clients document cert_fingerprint must be a string or null."
            raise StateValidationError(msg)
        raw_clients = payload.get("clients")
        if not isinstance(raw_clients, list):
            msg = "Casdoor clients document clients must be a list."
            raise StateValidationError(msg)
        return cls(
            format_version=_require_format_version(payload),
            updated_at=_require_string(payload, "updated_at"),
            clients=tuple(
                CasdoorClientRecord.from_dict(row)
                if isinstance(row, dict)
                else _bad_client_row(row)
                for row in raw_clients
            ),
            cert_fingerprint=fingerprint,
            litellm_sso_shipped=bool(payload.get("litellm_sso_shipped")),
        )


def _bad_client_row(row: Any) -> CasdoorClientRecord:
    msg = f"Casdoor clients document row must be an object, got {type(row).__name__}."
    raise StateValidationError(msg)


@dataclass(frozen=True)
class CasdoorProvisionerDocument:
    """The seed lane's service identity (ADR 0020, rung E).

    Casdoor has no static API tokens, so provisioning authenticates as the
    image's built-in admin over the same form-login door a human uses. The
    document records that identity plus the init password the lane logs in
    with: deterministic (derived from the stack), visible for rotation, and
    enough for a future audit to reproduce the login without the source.
    """

    format_version: int
    updated_at: str
    organization: str
    username: str
    init_password: str

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        if self.updated_at == "" or self.organization == "" or self.username == "":
            msg = (
                "Casdoor provisioner document updated_at, organization, and username are required."
            )
            raise StateValidationError(msg)
        if self.init_password == "":
            msg = "Casdoor provisioner document init_password must be a non-empty string."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "updated_at": self.updated_at,
            "organization": self.organization,
            "username": self.username,
            "init_password": self.init_password,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> CasdoorProvisionerDocument:
        return cls(
            format_version=_require_format_version(payload),
            updated_at=_require_string(payload, "updated_at"),
            organization=_require_string(payload, "organization"),
            username=_require_string(payload, "username"),
            init_password=_require_string(payload, "init_password"),
        )


@dataclass(frozen=True)
class CoderWizardTokenDocument:
    """The wizard's long-lived Coder API token (ADR 0020, front-door addendum).

    Under CASDOOR_FRONT_DOOR the Coder server renders
    CODER_DISABLE_PASSWORD_AUTH, and that flag rejects `POST /api/v2/users/login`
    for EVERYONE — owners included (box-measured at v2.40.1 on 2026-12-10: the
    weld answers `401 "Incorrect email or password."` even for the correct
    password — Coder fails the credential lookup rather than answering 403, so
    the door reads identical to a wrong password). The wizard's own
    lanes (template push, secrets, verification, identity sync) therefore ride
    a personal API token minted once, over the still-live password session,
    BEFORE the flag first renders — the document's existence is exactly the
    gate the coder pack uses to decide whether the flag may ship. Visible in
    the Coder access-tokens UI under its label; rotation is a modify.
    """

    format_version: int
    updated_at: str
    login: str
    token: str
    label: str = "dokploy-wizard"
    # ISO-8601 UTC expiry; empty means "no known expiry" (adopted token).
    expires_at: str = ""
    # The owner account's Coder login_type ("password"/"oidc"/...), read from
    # GET /users/me over the mint session; empty means "not measured yet".
    # Front-door deferral part two (box-measured on the second flip): CODER_-
    # DISABLE_PASSWORD_AUTH welds postLogin for everyone (userauth.go at
    # v2.40.1 answers 401 "Incorrect email or password." — measured 2026-12-10,
    # the originally expected 403 never appears), and a password-typed account
    # answering the OIDC callback
    # bounces "Incorrect login type" — shipping the flag before the one-time
    # browser conversion would lock the owner out of the box they own. The
    # coder pack pops the flag while this field still says `password`.
    owner_login_type: str = ""
    # True once a coder pass actually rendered the flag into the compose and
    # Dokploy accepted the apply. This is the plan-time oracle for folding the
    # coder phase into an otherwise-noop modify after the conversion lands:
    # the synthesized flag is not an env-ledger key, so without this the
    # welded door would wait on `--force-phase coder` forever (box-measured:
    # the first modify after the watchdog flipped owner_login_type planned
    # `phases_to_run: []`). Survives token rotation; resets with the document.
    password_door_shipped: bool = False

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        if self.updated_at == "" or self.login == "" or self.token == "":
            msg = "Coder wizard token document updated_at, login, and token are required."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "updated_at": self.updated_at,
            "login": self.login,
            "token": self.token,
            "label": self.label,
            "expires_at": self.expires_at,
            "owner_login_type": self.owner_login_type,
            "password_door_shipped": self.password_door_shipped,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> CoderWizardTokenDocument:
        return cls(
            format_version=_require_format_version(payload),
            updated_at=_require_string(payload, "updated_at"),
            login=_require_string(payload, "login"),
            token=_require_string(payload, "token"),
            label=str(payload.get("label") or "dokploy-wizard"),
            expires_at=str(payload.get("expires_at") or ""),
            owner_login_type=str(payload.get("owner_login_type") or ""),
            password_door_shipped=bool(payload.get("password_door_shipped")),
        )


@dataclass(frozen=True)
class FilexProvisionerState:
    """FileX service account the wizard uses to provision per-user identities.

    The token is an admin-scoped FileX API token: /api/admin delegation is
    session-or-admin-scope-token only (a plain user token is refused), and the
    provisioner must be able to create users and mint their child tokens from
    inside every workspace boot. The token is shown exactly once by FileX at
    creation, so this document is the only durable copy; if it is lost the next
    pass label-matches the server-side row, deletes it, and mints a replacement.
    """

    format_version: int
    username: str
    email: str
    password: str
    user_id: int
    token: str
    token_id: int

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        for name in ("username", "email", "password", "token"):
            if getattr(self, name) == "":
                msg = f"FileX provisioner {name} must be a non-empty string."
                raise StateValidationError(msg)
        if self.user_id <= 0 or self.token_id <= 0:
            msg = "FileX provisioner user_id and token_id must be positive integers."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "username": self.username,
            "email": self.email,
            "password": self.password,
            "user_id": self.user_id,
            "token": self.token,
            "token_id": self.token_id,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> FilexProvisionerState:
        return cls(
            format_version=_require_format_version(payload),
            username=_require_string(payload, "username"),
            email=_require_string(payload, "email"),
            password=_require_string(payload, "password"),
            user_id=_require_int(payload, "user_id"),
            token=_require_string(payload, "token"),
            token_id=_require_int(payload, "token_id"),
        )


@dataclass(frozen=True)
class GiteaProvisionerState:
    """Gitea admin account the wizard uses to provision identities and config.

    The account is created through the in-container CLI (an install-locked
    Gitea has no signup path), and the token is minted once through the API,
    so this document is the only durable copy. If it is lost the next pass
    re-runs the idempotent CLI create, issues a replacement token, and drops
    the stale one by name.
    """

    format_version: int
    username: str
    email: str
    password: str
    token: str

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        for name in ("username", "email", "password", "token"):
            if getattr(self, name) == "":
                msg = f"Gitea provisioner {name} must be a non-empty string."
                raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "username": self.username,
            "email": self.email,
            "password": self.password,
            "token": self.token,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> GiteaProvisionerState:
        return cls(
            format_version=_require_format_version(payload),
            username=_require_string(payload, "username"),
            email=_require_string(payload, "email"),
            password=_require_string(payload, "password"),
            token=_require_string(payload, "token"),
        )


@dataclass(frozen=True)
class GiteaIdentityLedger:
    """Gitea usernames the wizard has ever provisioned or adopted.

    The identity sync needs an ownership signal the APIs cannot give it:
    Gitea's admin list shows every account alike, and Coder v2.39.4 makes
    deleted users unqueryable (measured), so neither side can answer "was
    this account mine?". Whatever the sync claims (username and primary
    email exactly matching a current Coder user) lands here and stays, so a
    later deletion can still disable the account the wizard itself springs —
    and never a manual one.
    """

    format_version: int
    usernames: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        if any(name == "" for name in self.usernames):
            msg = "Gitea identity ledger usernames must be non-empty strings."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "usernames": list(self.usernames),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> GiteaIdentityLedger:
        return cls(
            format_version=_require_format_version(payload),
            usernames=_require_string_list(payload, "usernames"),
        )


@dataclass(frozen=True)
class AppliedStateCheckpoint:
    """Last known successfully applied state."""

    format_version: int
    desired_state_fingerprint: str
    completed_steps: tuple[str, ...]
    compose_artifact_hashes: dict[str, ComposeArtifactHashState] = field(default_factory=dict)
    lifecycle_checkpoint_contract_version: int = LIFECYCLE_CHECKPOINT_CONTRACT_VERSION

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)
        if self.desired_state_fingerprint == "":
            msg = "Applied state fingerprint cannot be empty."
            raise StateValidationError(msg)
        if any(step == "" for step in self.completed_steps):
            msg = "Applied state steps must be non-empty strings."
            raise StateValidationError(msg)
        for service_key, artifact_hash in self.compose_artifact_hashes.items():
            if not isinstance(service_key, str) or service_key == "":
                msg = "Applied state compose artifact hash keys must be non-empty strings."
                raise StateValidationError(msg)
            artifact_hash.service_id
        if self.lifecycle_checkpoint_contract_version not in {
            LEGACY_LIFECYCLE_CHECKPOINT_CONTRACT_VERSION,
            LIFECYCLE_CHECKPOINT_CONTRACT_VERSION,
        }:
            msg = (
                "Unsupported lifecycle_checkpoint_contract_version "
                f"{self.lifecycle_checkpoint_contract_version}; expected one of "
                f"{LEGACY_LIFECYCLE_CHECKPOINT_CONTRACT_VERSION} or "
                f"{LIFECYCLE_CHECKPOINT_CONTRACT_VERSION}."
            )
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "desired_state_fingerprint": self.desired_state_fingerprint,
            "completed_steps": list(self.completed_steps),
            "compose_artifact_hashes": {
                service_key: artifact_hash.to_dict()
                for service_key, artifact_hash in sorted(self.compose_artifact_hashes.items())
            },
            "lifecycle_checkpoint_contract_version": self.lifecycle_checkpoint_contract_version,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> AppliedStateCheckpoint:
        return cls(
            format_version=_require_format_version(payload),
            desired_state_fingerprint=_require_string(payload, "desired_state_fingerprint"),
            completed_steps=_require_string_list(payload, "completed_steps"),
            compose_artifact_hashes=_require_compose_artifact_hashes(
                payload, "compose_artifact_hashes"
            ),
            lifecycle_checkpoint_contract_version=_require_lifecycle_checkpoint_contract_version(
                payload
            ),
        )


@dataclass(frozen=True)
class OwnedResource:
    """Single resource tracked in the ownership ledger."""

    resource_type: str
    resource_id: str
    scope: str

    def __post_init__(self) -> None:
        if self.resource_type == "" or self.resource_id == "" or self.scope == "":
            msg = "Owned resources require non-empty type, id, and scope."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, str]:
        return {
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "scope": self.scope,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> OwnedResource:
        return cls(
            resource_type=_require_string(payload, "resource_type"),
            resource_id=_require_string(payload, "resource_id"),
            scope=_require_string(payload, "scope"),
        )


@dataclass(frozen=True)
class OwnershipLedger:
    """Future uninstall authority for wizard-owned resources."""

    format_version: int
    resources: tuple[OwnedResource, ...]

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)

        seen: set[tuple[str, str]] = set()
        for resource in self.resources:
            resource_key = (resource.resource_type, resource.resource_id)
            if resource_key in seen:
                msg = (
                    "Ownership ledger contains duplicate resource identity "
                    f"{resource.resource_type}:{resource.resource_id}."
                )
                raise StateValidationError(msg)
            seen.add(resource_key)

    def to_dict(self) -> dict[str, Any]:
        ordered_resources = sorted(
            self.resources,
            key=lambda resource: (resource.resource_type, resource.resource_id, resource.scope),
        )
        return {
            "format_version": self.format_version,
            "resources": [resource.to_dict() for resource in ordered_resources],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> OwnershipLedger:
        format_version = _require_format_version(payload)
        resources_payload = payload.get("resources")
        if not isinstance(resources_payload, list):
            msg = "Expected list for 'resources'."
            raise StateValidationError(msg)
        resources = tuple(
            OwnedResource.from_dict(item) for item in resources_payload if isinstance(item, dict)
        )
        if len(resources) != len(resources_payload):
            msg = "Each ownership ledger resource must be an object."
            raise StateValidationError(msg)
        return cls(format_version=format_version, resources=resources)


@dataclass(frozen=True)
class PinObservation:
    """A registry digest under observation during the ADR 0032 quiet period.

    When the digest a tag currently serves differs from the pinned one, the
    new digest lands here instead of into the pin: it is adopted only after
    it has sat unchanged for the quiet window (``image_pins.refresh_pins``
    carries the ladder and the yank-window rationale). A third digest inside
    the window resets ``first_seen_at`` and the count — the second digest
    proved unstable, so its clock restarts, it does not extend.
    """

    digest: str
    first_seen_at: str
    last_seen_at: str
    seen_count: int

    def __post_init__(self) -> None:
        if self.digest == "" or self.first_seen_at == "" or self.last_seen_at == "":
            msg = "Pin observation digest, first_seen_at, and last_seen_at are required."
            raise StateValidationError(msg)
        if self.seen_count < 1:
            msg = "Pin observation seen_count must be a positive integer."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "digest": self.digest,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "seen_count": self.seen_count,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> PinObservation:
        return cls(
            digest=_require_string(payload, "digest"),
            first_seen_at=_require_string(payload, "first_seen_at"),
            last_seen_at=_require_string(payload, "last_seen_at"),
            seen_count=_require_int(payload, "seen_count"),
        )


@dataclass(frozen=True)
class PinStatus:
    """Last registry-probe verdict for one ADR 0032 catalog target.

    ``registry_digest`` is what the tag serves right now ("" when the probe
    answered nothing); ``error`` is "" on a healthy probe, else the reason
    this pass changed nothing (registry-unreachable / no-digest-source).
    """

    registry_digest: str
    checked_at: str
    error: str

    def __post_init__(self) -> None:
        if self.checked_at == "":
            msg = "Pin status checked_at must be a non-empty string."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "registry_digest": self.registry_digest,
            "checked_at": self.checked_at,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> PinStatus:
        return cls(
            registry_digest=_require_optional_string(payload, "registry_digest") or "",
            checked_at=_require_string(payload, "checked_at"),
            error=_require_optional_string(payload, "error") or "",
        )


@dataclass(frozen=True)
class ImagePinEntry:
    """The digest the wizard renders for one ``image:tag`` (ADR 0032).

    The engine's compose lane emits ``image:tag@digest`` whenever an entry
    exists whose image and tag match the rendered reference; the digest
    records content, not hope — whatever bytes it names, that is what the
    box pulled and the stack ran.
    """

    image: str
    tag: str
    digest: str
    pinned_at: str

    def __post_init__(self) -> None:
        if self.image == "" or self.tag == "" or self.digest == "" or self.pinned_at == "":
            msg = "Image pin entry image, tag, digest, and pinned_at must be non-empty strings."
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "image": self.image,
            "tag": self.tag,
            "digest": self.digest,
            "pinned_at": self.pinned_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ImagePinEntry:
        return cls(
            image=_require_string(payload, "image"),
            tag=_require_string(payload, "tag"),
            digest=_require_string(payload, "digest"),
            pinned_at=_require_string(payload, "pinned_at"),
        )


def _require_pin_entry_map(payload: dict[str, Any], key: str) -> dict[str, ImagePinEntry]:
    value = payload.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        msg = f"Expected object for '{key}'."
        raise StateValidationError(msg)
    normalized: dict[str, ImagePinEntry] = {}
    for map_key, map_value in value.items():
        if not isinstance(map_key, str) or map_key == "":
            msg = f"Expected non-empty string keys in '{key}'."
            raise StateValidationError(msg)
        if not isinstance(map_value, dict):
            msg = f"Expected object values in '{key}'."
            raise StateValidationError(msg)
        normalized[map_key] = ImagePinEntry.from_dict(map_value)
    return normalized


def _require_pin_observation_map(payload: dict[str, Any], key: str) -> dict[str, PinObservation]:
    value = payload.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        msg = f"Expected object for '{key}'."
        raise StateValidationError(msg)
    normalized: dict[str, PinObservation] = {}
    for map_key, map_value in value.items():
        if not isinstance(map_key, str) or map_key == "":
            msg = f"Expected non-empty string keys in '{key}'."
            raise StateValidationError(msg)
        if not isinstance(map_value, dict):
            msg = f"Expected object values in '{key}'."
            raise StateValidationError(msg)
        normalized[map_key] = PinObservation.from_dict(map_value)
    return normalized


def _require_pin_status_map(payload: dict[str, Any], key: str) -> dict[str, PinStatus]:
    value = payload.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        msg = f"Expected object for '{key}'."
        raise StateValidationError(msg)
    normalized: dict[str, PinStatus] = {}
    for map_key, map_value in value.items():
        if not isinstance(map_key, str) or map_key == "":
            msg = f"Expected non-empty string keys in '{key}'."
            raise StateValidationError(msg)
        if not isinstance(map_value, dict):
            msg = f"Expected object values in '{key}'."
            raise StateValidationError(msg)
        normalized[map_key] = PinStatus.from_dict(map_value)
    return normalized


@dataclass(frozen=True)
class ImagePins:
    """The ADR 0032 supply-chain document (``image-pins.json``).

    Sibling of the operator-approved ``LiteLLMImagePin`` tag lane, but this
    one is automatic and covers every catalog image: ``pins`` records the
    digest each ``image:tag`` renders with, ``observations`` holds the drift
    candidates waiting out the quiet window, and ``status`` carries each
    target's last registry-probe verdict. Every section is optional on load
    — a hand-seeded document missing one reads as empty.
    """

    format_version: int
    pins: dict[str, ImagePinEntry] = field(default_factory=dict)
    observations: dict[str, PinObservation] = field(default_factory=dict)
    status: dict[str, PinStatus] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.format_version != STATE_FORMAT_VERSION:
            msg = (
                f"Unsupported format_version {self.format_version}; "
                f"expected {STATE_FORMAT_VERSION}."
            )
            raise StateValidationError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "pins": {name: entry.to_dict() for name, entry in sorted(self.pins.items())},
            "observations": {
                name: observation.to_dict()
                for name, observation in sorted(self.observations.items())
            },
            "status": {name: status.to_dict() for name, status in sorted(self.status.items())},
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ImagePins:
        return cls(
            format_version=_require_format_version(payload),
            pins=_require_pin_entry_map(payload, "pins"),
            observations=_require_pin_observation_map(payload, "observations"),
            status=_require_pin_status_map(payload, "status"),
        )
