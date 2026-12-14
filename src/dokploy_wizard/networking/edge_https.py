# ruff: noqa: E501
"""The wizard's direct-edge patch for Dokploy's Traefik static config (ADR 0029).

The tunnel era needed two artifacts this box no longer serves: forwarded-header
TRUST (cloudflared was the real client, and X-Forwarded-Proto was the only
scheme signal) and a per-hostname drop-in redirecting header-tagged http. With
grey-cloud ingress the visitor terminates TLS at this box, so the patch is the
Traefik-NATIVE shape:

* ``entryPoints.web.http.redirections.entryPoint`` — the permanent web→websecure
  redirect at the entrypoint. The ACME HTTP-01 challenge router sits at priority
  MaxInt on ``web`` and is auto-excluded from the redirect (doc.traefik.io,
  entrypoints + ACME pages), so plain :80 still answers Let's Encrypt while
  every other request 301s upward.
* forwardedHeaders trust is REMOVED wherever an older pass wrote it: on the
  direct edge Traefik must see the real RemoteAddr or fail2ban bans and the
  access log carry the Docker gateway, not the attacker (and any client may
  otherwise spoof its own forwarded headers).
* ``certificatesResolvers.letsencrypt.acme.email`` carries the operator address
  (the shipped placeholder is ``test@localhost.com``); the cutover proof points
  ``caServer`` at the staging directory first, and convergence REMOVES the
  caServer line once staging is off so the production CA is the stated posture.
* a top-level ``accessLog`` block feeds the cage's traefik jail: JSON to the
  shared dynamic dir (mounted at the SAME path on both sides of the bind —
  box-measured), filtered to 401/403 so the file stays small (Dokploy's own
  Requests toggle shares this section key and the wizard's render wins on every
  pass; an operator toggle is converged back by the next run).
* a TLS floor: ``entryPoints.websecure.http.tls.options`` → a top-level
  ``tls.options.wizard-tls`` with minVersion TLS 1.2 (no Dokploy UI for this —
  static file only).

Coder workspace routes get per-name certificates from Traefik's HostRegexp
``{name:...}`` subdomain template (see dokploy/coder.py): HTTP-01, no wildcard,
no DNS token ever placed on the box.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

from dokploy_wizard.host_cage import TRAEFIK_ACCESS_LOG_PATH

EDGE_HTTPS_FILENAME = "dokploy-wizard-edge-https.yml"  # legacy drop-in, removed on sight
TRAEFIK_STATIC_FILENAME = "traefik.yml"
TRAEFIK_DYNAMIC_SUBDIR = "dynamic"
TRAEFIK_DIR = Path("/etc/dokploy/traefik")
TRAEFIK_DYNAMIC_DIR = TRAEFIK_DIR / TRAEFIK_DYNAMIC_SUBDIR
TRAEFIK_STATIC_FILE = TRAEFIK_DIR / TRAEFIK_STATIC_FILENAME
TRAEFIK_SERVICE_NAME = "dokploy-traefik"

ACME_STAGING_CA_URL = "https://acme-staging-v02.api.letsencrypt.org/directory"
ACME_STORAGE_PATH = "/etc/dokploy/traefik/dynamic/acme.json"
TLS_OPTIONS_NAME = "wizard-tls"

DEFAULT_ACME_EMAIL = "test@localhost.com"


# -- static config surgery ---------------------------------------------------


def _section_bounds(lines: list[str], key: str) -> tuple[int, int] | None:
    """Bounds of the top-level mapping ``key:`` — (header index, end index)."""
    for i, line in enumerate(lines):
        if line == f"{key}:":
            end = len(lines)
            for j in range(i + 1, len(lines)):
                stripped = lines[j].strip()
                if stripped == "" or stripped.startswith("#"):
                    continue
                if not lines[j].startswith(" "):
                    end = j
                    break
            return (i, end)
    return None


def _sub_bounds(lines: list[str], start: int, end: int, indent: int, key: str) -> tuple[int, int] | None:
    """Bounds of ``key:`` (children at ``indent``) inside lines[start:end]."""
    header = " " * indent + key + ":"
    for i in range(start, end):
        if lines[i] == header:
            block_end = end
            deeper = indent + 2
            for j in range(i + 1, end):
                stripped = lines[j].strip()
                if stripped == "":
                    continue
                if not lines[j].startswith(" " * (deeper + 1)):
                    # dedent to this key's level or above ends the block only
                    # when it is NOT this block's children
                    if not lines[j].startswith(" " * deeper) or lines[j].startswith(
                        " " * (deeper + 1)
                    ):
                        block_end = j
                        break
            return (i, block_end)
    return None


def _find_key_line(lines: list[str], start: int, end: int, indent: int, key: str) -> int | None:
    header = " " * indent + key + ":"
    for i in range(start, end):
        if lines[i] == header:
            return i
    return None


def _replace_block(lines: list[str], start: int, end: int, replacement: list[str]) -> list[str]:
    return lines[:start] + replacement + lines[end:]


def _render_access_log_block() -> list[str]:
    return [
        "accessLog:",
        f"  filePath: {TRAEFIK_ACCESS_LOG_PATH}",
        "  format: json",
        "  filters:",
        "    statusCodes:",
        '      - "401"',
        '      - "403"',
    ]


def _render_tls_block() -> list[str]:
    return [
        "tls:",
        "  options:",
        f"    {TLS_OPTIONS_NAME}:",
        "      minVersion: VersionTLS12",
    ]


def _patch_entrypoints(lines: list[str]) -> tuple[list[str], list[str]]:
    """web gets the native redirect; websecure loses forwarded-header trust
    and gains the TLS options floor."""
    changes: list[str] = []
    bounds = _section_bounds(lines, "entryPoints")
    if bounds is None:
        return lines, ["entryPoints section missing; direct-edge entrypoint patches were skipped."]
    ep_start, ep_end = bounds

    # --- web: native permanent redirect to websecure -----------------------
    web = _sub_bounds(lines, ep_start + 1, ep_end, 2, "web")
    desired_web_http = [
        "    http:",
        "      redirections:",
        "        entryPoint:",
        "          to: websecure",
        "          scheme: https",
        "          permanent: true",
    ]
    if web is None:
        lines = lines[:ep_end] + ["  web:"] + desired_web_http + lines[ep_end:]
        changes.append("added the web entrypoint with the native HTTPS redirect")
    else:
        web_start, web_end = web
        http = _sub_bounds(lines, web_start + 1, web_end, 4, "http")
        if http is None:
            lines = lines[:web_end] + desired_web_http + lines[web_end:]
            changes.append("added the web→websecure permanent redirect")
        else:
            http_start, http_end = http
            redirections = _sub_bounds(lines, http_start + 1, http_end, 6, "redirections")
            desired_red = [
                "      redirections:",
                "        entryPoint:",
                "          to: websecure",
                "          scheme: https",
                "          permanent: true",
            ]
            if redirections is None:
                lines = lines[:http_end] + desired_red + lines[http_end:]
                changes.append("added the web→websecure permanent redirect")
            else:
                r_start, r_end = redirections
                rendered = lines[r_start:r_end]
                if rendered != desired_red:
                    lines = _replace_block(lines, r_start, r_end, desired_red)
                    changes.append("rewrote the web→websecure redirect to the wizard posture")

    # recompute entryPoints bounds after insertions
    ep_start, ep_end = _section_bounds(lines, "entryPoints")  # type: ignore[misc]

    # --- websecure: drop trust, floor the TLS -------------------------------
    websecure = _sub_bounds(lines, ep_start + 1, ep_end, 2, "websecure")
    if websecure is not None:
        ws_start, ws_end = websecure
        trust = _sub_bounds(lines, ws_start + 1, ws_end, 4, "forwardedHeaders")
        if trust is not None:
            t_start, t_end = trust
            lines = _replace_block(lines, t_start, t_end, [])
            changes.append("removed forwardedHeaders trust (direct edge sees the real RemoteAddr)")
            ep_start, ep_end = _section_bounds(lines, "entryPoints")  # type: ignore[misc]
            ws_start, ws_end = _sub_bounds(lines, ep_start + 1, ep_end, 2, "websecure")  # type: ignore[misc]

        ws_http = _sub_bounds(lines, ws_start + 1, ws_end, 4, "http")
        desired_ws_http = [
            "    http:",
            "      tls:",
            "        certResolver: letsencrypt",
            f"        options: {TLS_OPTIONS_NAME}",
        ]
        if ws_http is None:
            lines = lines[:ws_end] + desired_ws_http + lines[ws_end:]
            changes.append("set the websecure TLS default with the wizard options floor")
        else:
            h_start, h_end = ws_http
            tls = _sub_bounds(lines, h_start + 1, h_end, 6, "tls")
            if tls is None:
                lines = lines[:h_end] + ["      tls:", "        certResolver: letsencrypt", f"        options: {TLS_OPTIONS_NAME}"] + lines[h_end:]
                changes.append("set the websecure TLS default with the wizard options floor")
            else:
                tls_start, tls_end = tls
                rendered = lines[tls_start:tls_end]
                desired_tls = ["      tls:", "        certResolver: letsencrypt", f"        options: {TLS_OPTIONS_NAME}"]
                if rendered != desired_tls:
                    lines = _replace_block(lines, tls_start, tls_end, desired_tls)
                    changes.append("set the websecure TLS default with the wizard options floor")
    return lines, changes


def _patch_acme(lines: list[str], *, acme_email: str, staging_ca: bool) -> tuple[list[str], list[str]]:
    """Replace certificatesResolvers wholesale; the storage path rides through."""
    changes: list[str] = []
    storage = ACME_STORAGE_PATH
    bounds = _section_bounds(lines, "certificatesResolvers")
    if bounds is not None:
        start, end = bounds
        for i in range(start, end):
            stripped = lines[i].strip()
            if stripped.startswith("storage:"):
                storage = stripped.split(":", 1)[1].strip()
                break
    rendered_desired = ["certificatesResolvers:", "  letsencrypt:", "    acme:"]
    if staging_ca:
        rendered_desired.append(f"      caServer: {ACME_STAGING_CA_URL}")
    rendered_desired.extend(
        [
            f"      email: {acme_email}",
            f"      storage: {storage}",
            "      httpChallenge:",
            "        entryPoint: web",
        ]
    )
    if bounds is None:
        lines = lines + rendered_desired
        changes.append("added the letsencrypt resolver with the operator ACME email")
        return lines, changes
    start, end = bounds
    if lines[start:end] == rendered_desired:
        return lines, changes
    if staging_ca:
        changes.append("pointed the letsencrypt resolver at the staging CA (cutover proof)")
    else:
        changes.append("set the letsencrypt resolver: operator email, production CA, HTTP-01 on web")
    return _replace_block(lines, start, end, rendered_desired), changes


def _ensure_top_level(
    lines: list[str], key: str, block: list[str], *, change: str, changes: list[str]
) -> list[str]:
    bounds = _section_bounds(lines, key)
    if bounds is None:
        changes.append(change)
        return lines + block
    start, end = bounds
    if lines[start:end] == block:
        return lines
    changes.append(f"rewrote the {key} section to the wizard posture")
    return _replace_block(lines, start, end, block)


def ensure_direct_edge_config(
    text: str,
    *,
    acme_email: str = DEFAULT_ACME_EMAIL,
    staging_ca: bool = False,
) -> tuple[str, list[str]]:
    """Return (patched_text, changes) for Dokploy's static Traefik config.

    Idempotent: a file already in the desired posture yields changes=[].
    Unknown sections ride through untouched; Dokploy's own rewrites are
    converged back by the next pass (loudly, through the change notes).
    """
    lines = text.splitlines()
    changes: list[str] = []
    lines, ep_changes = _patch_entrypoints(lines)
    changes.extend(ep_changes)
    lines, acme_changes = _patch_acme(lines, acme_email=acme_email, staging_ca=staging_ca)
    changes.extend(acme_changes)
    lines = _ensure_top_level(
        lines,
        "accessLog",
        _render_access_log_block(),
        change="added the filtered JSON accessLog (feeds the cage's traefik jail)",
        changes=changes,
    )
    lines = _ensure_top_level(
        lines, "tls", _render_tls_block(), change="added the wizard TLS options floor", changes=changes
    )
    return "\n".join(lines) + "\n", changes


# -- apply lane ---------------------------------------------------------------


def _default_docker_restart(service: str) -> bool:
    """Restart Traefik so a static-config change lands. Box-measured: Dokploy
    ships Traefik as a plain container (restart=always), not a swarm service,
    so the service update normally fails and the container restart is the
    lane that works; both paths are kept."""
    service_update = subprocess.run(
        ["docker", "service", "update", "--force", service],
        check=False,
        capture_output=True,
        text=True,
    )
    if service_update.returncode == 0:
        return True
    container_restart = subprocess.run(
        ["docker", "restart", service],
        check=False,
        capture_output=True,
        text=True,
    )
    return container_restart.returncode == 0


def apply_direct_edge_config(
    *,
    acme_email: str,
    staging_ca: bool,
    traefik_dir: Path,
    dry_run: bool,
    restart: Callable[[str], bool] | None = None,
    service: str = TRAEFIK_SERVICE_NAME,
) -> tuple[str, ...]:
    """Patch (or plan) Dokploy's static Traefik config for the direct edge.

    Degrades to a warning when the file does not exist yet (mock environments,
    or a bootstrap that has not run): the edge hardening is a pass away once
    Traefik exists, and failing the networking phase on it would strand the
    install. Removal of the legacy tunnel-era drop-in rides every real pass.
    """
    if restart is None:
        restart = _default_docker_restart
    notes: list[str] = []
    static_file = traefik_dir / TRAEFIK_STATIC_FILENAME
    if not static_file.is_file():
        notes.append(
            f"WARNING: Traefik static config {static_file} is missing; the direct-edge "
            "posture (redirect, ACME email, access log, TLS floor) was not applied. It "
            "lands on the next pass once Dokploy's Traefik exists."
        )
    else:
        current = static_file.read_text(encoding="utf-8")
        try:
            patched, changes = ensure_direct_edge_config(
                current, acme_email=acme_email, staging_ca=staging_ca
            )
        except ValueError as exc:
            changes = []
            patched = current
            notes.append(
                f"WARNING: could not compute the direct-edge patch for {static_file}: {exc}. "
                "Plain HTTP keeps reaching wizard logins until this is fixed."
            )
        if changes:
            if dry_run:
                notes.append(
                    f"Would patch {static_file} for the direct edge ({'; '.join(changes)}) "
                    f"and restart {service}."
                )
            else:
                static_file.write_text(patched, encoding="utf-8")
                if restart(service):
                    for change in changes:
                        notes.append(f"Direct edge: {change} in {static_file}.")
                    notes.append(f"Restarted {service}; the direct-edge posture is live.")
                else:
                    notes.append(
                        f"WARNING: patched {static_file} but restarting {service} failed; the "
                        "direct-edge posture lands on the next Traefik restart. Re-run the "
                        "wizard once the Traefik container is healthy."
                    )
        else:
            notes.append(f"Traefik static config {static_file} already carries the direct-edge posture.")

    # The tunnel-era X-Forwarded-Proto drop-in must leave the watched dir, or it
    # keeps claiming priority 1000 against nothing (trust is gone; the header is
    # now just attacker-controlled noise).
    route_file = traefik_dir / TRAEFIK_DYNAMIC_SUBDIR / EDGE_HTTPS_FILENAME
    if route_file.is_file():
        if dry_run:
            notes.append(f"Would remove the legacy HTTPS-edge drop-in {route_file}.")
        else:
            route_file.unlink()
            notes.append(f"Removed the legacy HTTPS-edge drop-in {route_file}.")
    return tuple(notes)
