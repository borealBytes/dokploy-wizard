"""Shared compose rendering lane for Casdoor OIDC env blocks (ADR 0020, rung F).

Gitea pioneered the pattern inline (its env key spellings ride the env-to-ini
section names, so its block stays there); the later surfaces — Matrix (Synapse
env overrides) and Headscale (HEADSCALE_ config overrides) — render plain
``KEY: value`` compose lines and ride the same Dokploy env lane for the
secret pair. One renderer, one placeholder discipline: the compose interpolates
from neutral ``<PACK>_CASDOOR_CLIENT_ID``-style names so a secret never lands
in the compose text (ADR 0006's artifact scan reads the compose verbatim).
"""

from __future__ import annotations

from typing import Mapping

from dokploy_wizard.dokploy.env_spec import DokployEnvSpec, DokployEnvVar


def casdoor_env_placeholder(name: str) -> str:
    return f"${{{name}:?{name} is required}}"


def yaml_quote(value: str) -> str:
    """Quote a scalar for a compose line (minimal YAML double-quote escapes)."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_casdoor_env(
    *,
    owner: str,
    values: Mapping[str, str],
    env_order: tuple[str, ...],
    sensitive_keys: frozenset[str],
    placeholder_names: Mapping[str, str],
    target_services: tuple[str, ...],
) -> tuple[str, list[DokployEnvSpec], dict[str, str]]:
    """Render the door's env block for one surface.

    Returns the compose ``environment:`` lines (empty string when the box
    renders local-only), the Dokploy env specs carrying the secret pair, and
    the resolved placeholder values so the caller can seed the env payload.
    Same doctrine as the Gitea lane: empty map → byte-identical pre-door
    render; secret keys interpolate from neutral names; the rest are public.
    """
    lines: list[str] = []
    specs: list[DokployEnvSpec] = []
    payload: dict[str, str] = {}
    for key in env_order:
        value = values.get(key, "")
        if value == "":
            continue
        if key in sensitive_keys:
            placeholder = placeholder_names[key]
            lines.append(f'      {placeholder}: "{casdoor_env_placeholder(placeholder)}"\n')
            lines.append(f'      {key}: "{casdoor_env_placeholder(placeholder)}"\n')
            specs.append(
                DokployEnvSpec(
                    variable=DokployEnvVar(
                        name=placeholder,
                        value=value,
                        sensitive=True,
                        source=f"casdoor-client-{placeholder.lower()}",
                    ),
                    owner=owner,
                    target_services=target_services,
                    placeholder=casdoor_env_placeholder(placeholder),
                    required=True,
                )
            )
            payload[placeholder] = value
        else:
            lines.append(f"      {key}: {yaml_quote(value)}\n")
    return "".join(lines), specs, payload
