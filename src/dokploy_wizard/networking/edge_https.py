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
* while ``caServer`` rides the staging directory, a trust bundle lands in the
  shared dynamic dir (``acme-staging-ca.pem``: the system roots plus the
  (STAGING) Ersatz Emmer YR2 intermediate, captured from the cutover box's
  serving chain). A server-side client of a wizard origin cannot verify a
  staging chain through any stock trust store — measured: the coder server's
  OIDC discovery against its own public edge crash-looped on x509. The coder
  compose bind-mounts the bundle and pins SSL_CERT_FILE to it (v2.40.1's
  static binary carries no CODER_TLS_* custom-CA knob; Go's x509 honors the
  env, control/test-proven on the box). Production posture removes the file.
* a top-level ``accessLog`` block feeds the cage's traefik jail: JSON to the
  shared dynamic dir (mounted at the SAME path on both sides of the bind —
  box-measured). ADR 0033 took the 401/403 statusCodes filter OUT — the
  GoAccess report needs the full traffic stream and the jail's failregex
  already narrows to 401/403 itself, so ban semantics are unchanged; size is
  bounded by logrotate maxsize instead (host_cage). Dokploy's own Requests
  toggle shares this section key and the wizard's render wins on every
  pass; an operator toggle is converged back by the next run.
* ADR 0033 security headers: a ``wizard-headers@file`` middleware attached
  at ``entryPoints.websecure.http.middlewares`` (box-probed on Traefik 3.8:
  the static top-level ``headers`` system-default section injects NOTHING on
  proxied responses, so the entrypoint middleware IS the lane; STS arrives
  only on TLS-served requests, the web→websecure redirect carries the rest)
  Dokploy's UI does not surface) sets HSTS two years + includeSubDomains +
  preload, nosniff, and a referrer policy. Frame options are deliberately
  unset: ONLYOFFICE's editor iframe crosses subdomains and DENY/SAMEORIGIN
  would break the office lane. ``api.insecure`` is forced false — Dokploy
  ships it true, harmless today only because nothing publishes the dashboard
  port; the patch makes it harmless by config, not by absence.
* ``acme.json`` is DISCARDED when it carries certificates issued by the
  other ACME CA than the resolver now points at (the issuer rides the leaf
  DER as the ASCII ``(STAGING)`` CN). Traefik renews only near expiry, so
  without the discard a production flip serves days of untrusted staging
  certs (measured at B4 pass 5: the headscale health gate lost this race),
  and a staging flip likewise keeps the trusted prod chain.
* a TLS floor: ``entryPoints.websecure.http.tls.options`` → a top-level
  ``tls.options.wizard-tls`` with minVersion TLS 1.2 (no Dokploy UI for this —
  static file only).

Coder workspace routes get per-name certificates from Traefik's HostRegexp
``{name:...}`` subdomain template (see dokploy/coder.py): HTTP-01, no wildcard,
no DNS token ever placed on the box.
"""

from __future__ import annotations

import base64
import json
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from dokploy_wizard.host_cage import TRAEFIK_ACCESS_LOG_PATH

EDGE_HTTPS_FILENAME = "dokploy-wizard-edge-https.yml"  # legacy drop-in, removed on sight
TRAEFIK_STATIC_FILENAME = "traefik.yml"
TRAEFIK_DYNAMIC_SUBDIR = "dynamic"
TRAEFIK_DIR = Path("/etc/dokploy/traefik")
TRAEFIK_DYNAMIC_DIR = TRAEFIK_DIR / TRAEFIK_DYNAMIC_SUBDIR
TRAEFIK_STATIC_FILE = TRAEFIK_DIR / TRAEFIK_STATIC_FILENAME
TRAEFIK_SERVICE_NAME = "dokploy-traefik"

ACME_STAGING_CA_URL = "https://acme-staging-v02.api.letsencrypt.org/directory"

# ADR 0029 fix 9: the DNS-01 resolver that carries the coder workspace-app
# wildcard (tls.domains[0].main on the HostRegexp router), and the env key
# lego's cloudflare provider reads for the token.
DNS01_RESOLVER_NAME = "letsencrypt-dns"
DNS01_TOKEN_ENV_KEY = "CF_DNS_API_TOKEN"
ACME_STORAGE_PATH = "/etc/dokploy/traefik/dynamic/acme.json"
HEADERS_MIDDLEWARE_FILENAME = "wizard-headers.yml"
HEADERS_MIDDLEWARE_NAME = "wizard-headers"
TLS_OPTIONS_NAME = "wizard-tls"

# ADR 0029 cutover trust: the staging CA's chain exists in no system store, so
# while the resolver points at it the box ships its own trust bundle into the
# shared dynamic dir. The coder compose (the one wizard service that fetches
# its own origin server-side at startup) bind-mounts the bundle and pins
# SSL_CERT_FILE to the mount — v2.40.1's static Go binary has no CODER_TLS_*
# custom-CA knob (strings-measured), and Go's crypto/x509 honors the env.
_ACME_STAGING_ENV_KEY = "CF_ACME_STAGING"
_ACME_STAGING_TRUTHY = frozenset({"1", "true", "yes", "on"})
STAGING_CA_BUNDLE_FILENAME = "acme-staging-ca.pem"
STAGING_CA_BUNDLE_HOST_PATH = TRAEFIK_DYNAMIC_DIR / STAGING_CA_BUNDLE_FILENAME
STAGING_CA_BUNDLE_CONTAINER_PATH = "/etc/ssl/certs/dokploy-wizard-ca.pem"
# Headscale's image is distroless (no shell to prep), but its OIDC client
# reads the system default file — so that exact path is the mount target
# there: the bundle overlays /etc/ssl/certs/ca-certificates.crt and works
# through both the pure-Go and the OpenSSL trust lanes, no env pin needed.
STAGING_CA_BUNDLE_STORE_OVERRIDE = "/etc/ssl/certs/ca-certificates.crt"
SYSTEM_CA_BUNDLE_CANDIDATES = (
    Path("/etc/ssl/certs/ca-certificates.crt"),
    Path("/etc/pki/tls/certs/ca-bundle.crt"),
)

# The LE staging intermediates, captured from the reference box's serving
# chain. Traefik/lego picks either key family per issuance (measured at the
# production flip: the RSA leg chains via (STAGING) Ersatz Emmer YR2, the
# ECDSA leg via (STAGING) Dastardly Durum YR1), so the bundle ships BOTH
# anchors; partial-chain verification against either intermediate works in
# both the OpenSSL and Go lanes.
STAGING_YR2_ANCHOR_PEM = """-----BEGIN CERTIFICATE-----
MIIFDjCCAvagAwIBAgIQP62QbC8DAdGNbaR7NzBv3jANBgkqhkiG9w0BAQsFADBD
MQswCQYDVQQGEwJVUzENMAsGA1UEChMESVNSRzElMCMGA1UEAxMcKFNUQUdJTkcp
IFlvbmRlciBZYW0gUm9vdCBZUjAeFw0yNTA5MDMwMDAwMDBaFw0yODA5MDIyMzU5
NTlaMEoxCzAJBgNVBAYTAlVTMRYwFAYDVQQKEw1MZXQncyBFbmNyeXB0MSMwIQYD
VQQDExooU1RBR0lORykgRXJzYXR6IEVtbWVyIFlSMjCCASIwDQYJKoZIhvcNAQEB
BQADggEPADCCAQoCggEBALVKXXQ+HfIdsroHx2TzhU3yBaocETY0MRoMHnS8CXUd
X3GYyVh/rHVgbiN3Kl8uBUl9PULcgNL5ltGEaPbQpQ6Ydb3SCAUTkJYySlJRFTdd
VnreV5Rv+zkcwWiyCVxjT1q10MDHQwIqKzfQqNK0bPn/RTUMgdGREPZsDdHaRjNS
t3zTECX/UUkeKSGwRqQLmdpmT0cV1XgUnNdCSeZoChX/WGTy5ntWD7ejHUo/KQG5
bhbD+XZ7Lm7us4Q5eBa10wgF9n7Q5JK/ZzwJ3Hx/o889zV+ZOlxWiQJi2K4E0DM9
Oj3hPPHW6NEWNjVqvDOWd8WqlgrM06JKWukGgZzzieECAwEAAaOB9jCB8zAOBgNV
HQ8BAf8EBAMCAYYwEwYDVR0lBAwwCgYIKwYBBQUHAwEwEgYDVR0TAQH/BAgwBgEB
/wIBADAdBgNVHQ4EFgQURf/2+BQuZ/bfqVTyRaVnwNZqg2wwHwYDVR0jBBgwFoAU
ULHXmAJQX9syRhtYwWhAciRvSsEwNgYIKwYBBQUHAQEEKjAoMCYGCCsGAQUFBzAC
hhpodHRwOi8vc3RnLXlyLmkubGVuY3Iub3JnLzATBgNVHSAEDDAKMAgGBmeBDAEC
ATArBgNVHR8EJDAiMCCgHqAchhpodHRwOi8vc3RnLXlyLmMubGVuY3Iub3JnLzAN
BgkqhkiG9w0BAQsFAAOCAgEAhUIaqp4M/cqLqKqb5zyG9kJkGYzOWq2YHV558vCK
CeLDkc12Jlll7u+AqkfkqwnLmqUHolHPQFNdL6HPW+f9lX68Kv4kaznRT7rxqXbX
xWO5ylgpJibwDKmVt581OcyhleZ8fajL2LfcDbY24ivsWOwlKevbLBV2C+HKS+IM
yvKxJovnbQsd2NfEiizPfrHXJAqyOv49yYeeE+eorvQHe8HJrNrYVjSs6PI51dbv
Lac6+SwfiwbtGZqddS7t8IY+IfOksamRe78s4kiA99nLOEGrQXhxNZIryngqL8p8
FKIi4UIC4Jez5wF8aSS/SG5IhCGbixgSYj/NpttpHOuWQFij54/eaFC8JXgDXafz
+XXFuuTXpEzQdD0exRnRj5DU0GUR174KagSiYgK2ND0RAPMkwtdOND+2wCN6UC5x
9fAjsDETMOe0aDAA1MKITiZ27MAxvxIDuAqTcVKYLu8NA37r2oC0k8ucAipMSUxt
OYQ03+hl+7GCx14j9LYYG3PfVt/qD5wsp6ys2GcJX0GPj2FziTs0FoIb1zrKTD1v
66xRtYZJIJmFfeSeZf7D0UcD3YA5Mbjmuz/6h43mws2nG/ZHbwPOtZV2N4cbXszu
fEciE157FGkWTBabn3GeUd2uyMvuhbPKM6UajJ4TyjFBM8AVZyNPFR0IqRLZX64h
DS4=
-----END CERTIFICATE-----
"""


# The concatenated anchor block the bundle appends to the system store.
STAGING_ANCHOR_PEMS = STAGING_YR2_ANCHOR_PEM + (STAGING_YR1_ANCHOR_PEM := """-----BEGIN CERTIFICATE-----
MIIFETCCAvmgAwIBAgIQRWi894FoouBfrwFWfZWO7zANBgkqhkiG9w0BAQsFADBD
MQswCQYDVQQGEwJVUzENMAsGA1UEChMESVNSRzElMCMGA1UEAxMcKFNUQUdJTkcp
IFlvbmRlciBZYW0gUm9vdCBZUjAeFw0yNTA5MDMwMDAwMDBaFw0yODA5MDIyMzU5
NTlaME0xCzAJBgNVBAYTAlVTMRYwFAYDVQQKEw1MZXQncyBFbmNyeXB0MSYwJAYD
VQQDEx0oU1RBR0lORykgRGFzdGFyZGx5IER1cnVtIFlSMTCCASIwDQYJKoZIhvcN
AQEBBQADggEPADCCAQoCggEBAKK0tC1PDqVC2JEsmE2r5wYiYIiBDFSLl3CeWkPw
ma+tQRyqRKThYp1aLKWK2thJhnITE+3wD1LmJNRrkr1CS//K4HFfbSWXDcm+xaRG
Uv39E1ozgJLFuosuZIy5U8BKVPiAG3PNsfVehDpNJ7XDk5PrXc2i5Do8RtHFqBog
gkX2SC5a16LCuMxnOQ5JmgTOemQDgS3/+n5ctxYtOTP8OjatEYApfaH0bOgUxtbb
YFrLlLYF0j8wN376Zgm4NJGqAjA9IDmpGXg8QpTjXK1XxhoQ2Uo2UnD1k61uiwOV
QXhs9MzbYgUUsYo7RJctne50h7fyg8xtClLAnACSMCl4NYkCAwEAAaOB9jCB8zAO
BgNVHQ8BAf8EBAMCAYYwEwYDVR0lBAwwCgYIKwYBBQUHAwEwEgYDVR0TAQH/BAgw
BgEB/wIBADAdBgNVHQ4EFgQU7P6uivd2uMbzKBrVIapOvoZ0KocwHwYDVR0jBBgw
FoAUULHXmAJQX9syRhtYwWhAciRvSsEwNgYIKwYBBQUHAQEEKjAoMCYGCCsGAQUF
BzAChhpodHRwOi8vc3RnLXlyLmkubGVuY3Iub3JnLzATBgNVHSAEDDAKMAgGBmeB
DAECATArBgNVHR8EJDAiMCCgHqAchhpodHRwOi8vc3RnLXlyLmMubGVuY3Iub3Jn
LzANBgkqhkiG9w0BAQsFAAOCAgEAI1y3yatfbP4x1jQnYyQy/bnyKQ0mJB4Z2xT0
GoXbS/1XlfUVABpn93b3CsCMbf3gtSNeEyeEZlgwvl+B+BFHA51gFnbGc3hEmRGq
50ygylLlKpm4CBV/VSzurZEPaICx6XfPe5mj2g9cqZZmxF9wl3Cgf0A0JrHWkqxs
N289a1D/OrhbJKWWo+Fz2WzgfIKxRqspFHSXnsoj2eAWZBRWAt0C5g3ci4Q0fKSa
/fpUZNELy+78Kxi9/6mC+z9kFZ6A7JOxQDrLYupjDRwvRlYzOWpoEbSsKp5G9CWN
91kj1vzBaZK14kgUyDSjE1sNxDuVsu3/rcezRAfeOBwUunt/vodHzl1Ie0dxpFrB
u7cwZgghxlWP848cYhc8eoD1HRiVCKK243GVN/8bqro05ldmxUmF8uEWb9yLil5E
9fsZTzhW+CYlO4ovt8pmlgFyBpxk5IFgHlbivOdGJj4InyYLqRzgianIRKbwZ8Zl
1I6SBprzmcJyZUuL921u1+BAd6zHLYrSovWQoVmN1zWjV5NhtlJvHirGyvawP1PS
vitQi1/iBVGxgXWDFZx3QWyr0kMzSryx5RFGzUD+9c7PfrCtO/nYwpOwAdcZkBtS
AyNn6uXPSjoNCA4lSKugArqKRGCbJwZIVPxBHrXSjvUSplAcPss/dYrx+r97AdMw
YJlfyJg=
-----END CERTIFICATE-----
""")


def acme_staging_enabled(values: Mapping[str, str]) -> bool:
    """Read the cutover-only staging knob from raw env (ADR 0029)."""
    return str(values.get(_ACME_STAGING_ENV_KEY, "") or "").strip().lower() in _ACME_STAGING_TRUTHY


def render_staging_ca_bundle() -> str:
    """Bundle text: the system trust store plus the staging anchor.

    Superset by design — SSL_CERT_FILE *replaces* the pool it points at, so
    shipping the anchor alone would untrust every public CA for the mounting
    container while staging is on. No readable system bundle (non-Debian
    exotic) degrades to the anchor alone: better a narrow store than a
    crash-looping origin client.
    """
    for candidate in SYSTEM_CA_BUNDLE_CANDIDATES:
        try:
            system = candidate.read_text(encoding="utf-8").rstrip("\n")
        except OSError:
            continue
        return system + "\n" + STAGING_ANCHOR_PEMS
    return STAGING_ANCHOR_PEMS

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
    # ADR 0033: every response is logged (GoAccess reads the same file); the
    # size contract moved to logrotate maxsize, the jail contract to the
    # failregex. No statusCodes filter here anymore.
    return [
        "accessLog:",
        f"  filePath: {TRAEFIK_ACCESS_LOG_PATH}",
        "  format: json",
    ]


def render_headers_middleware_file() -> str:
    """Edge security headers as a file-provider middleware (ADR 0033).

    Box-probed on Traefik 3.8 (reference box, throwaway instance): the static
    top-level ``headers`` system-default section injects nothing on proxied
    responses, while an entrypoint-attached middleware (referenced from static
    ``entryPoints.websecure.http.middlewares``) lands on every websecure
    response. Frame options stay deliberately unset — ONLYOFFICE embeds
    through an iframe — and HSTS is only carried when TLS arrived, which the
    websecure entrypoint guarantees.
    """
    return (
        "# dokploy-wizard (ADR 0033): edge security headers, entrypoint-attached.\n"
        "# Referenced as wizard-headers@file from entryPoints.websecure.http in\n"
        "# traefik.yml (the recut owns that line); Traefik's file provider\n"
        "# watches this directory, so a content change needs no restart except\n"
        "# for the static attach itself.\n"
        "http:\n"
        "  middlewares:\n"
        f"    {HEADERS_MIDDLEWARE_NAME}:\n"
        "      headers:\n"
        "        stsSeconds: 63072000\n"
        "        stsIncludeSubdomains: true\n"
        "        stsPreload: true\n"
        "        contentTypeNosniff: true\n"
        "        referrerPolicy: strict-origin-when-cross-origin\n"
    )


def _drop_legacy_static_headers(lines: list[str], changes: list[str]) -> list[str]:
    """Remove the wizard-era dead system-default section (3.8 injects nothing).

    Only our own block is removed (the STS 2-year signature); a foreign
    ``headers:`` section is Dokploy's or the operator's and rides through.
    """
    bounds = _section_bounds(lines, "headers")
    if bounds is None:
        return lines
    start, end = bounds
    if "stsSeconds: 63072000" in "\n".join(lines[start:end]):
        changes.append(
            "removed the dead static headers section (Traefik 3.8 ignores it; "
            "the entrypoint middleware now carries the posture)"
        )
        return _replace_block(lines, start, end, [])
    return lines


def _render_api_block() -> list[str]:
    return ["api:", "  insecure: false"]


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
            "      middlewares:",
            f"        - {HEADERS_MIDDLEWARE_NAME}@file",
            "      tls:",
            "        certResolver: letsencrypt",
            f"        options: {TLS_OPTIONS_NAME}",
        ]
        desired_tls = [
            "      tls:",
            "        certResolver: letsencrypt",
            f"        options: {TLS_OPTIONS_NAME}",
        ]
        desired_mw = ["      middlewares:", f"        - {HEADERS_MIDDLEWARE_NAME}@file"]
        if ws_http is None:
            lines = lines[:ws_end] + desired_ws_http + lines[ws_end:]
            changes.append("set the websecure TLS default and headers middleware attach")
        else:
            h_start, h_end = ws_http
            tls = _sub_bounds(lines, h_start + 1, h_end, 6, "tls")
            if tls is None:
                lines = lines[:h_end] + desired_tls + lines[h_end:]
                changes.append("set the websecure TLS default with the wizard options floor")
            elif lines[tls[0] : tls[1]] != desired_tls:
                lines = _replace_block(lines, tls[0], tls[1], desired_tls)
                changes.append("set the websecure TLS default with the wizard options floor")
            # The middleware attach rides beside tls; re-locate the http block
            # because the tls step may have shifted the line grid.
            ep = _section_bounds(lines, "entryPoints")
            assert ep is not None
            ws2 = _sub_bounds(lines, ep[0] + 1, ep[1], 2, "websecure")
            assert ws2 is not None
            h2 = _sub_bounds(lines, ws2[0] + 1, ws2[1], 4, "http")
            assert h2 is not None
            mw = _sub_bounds(lines, h2[0] + 1, h2[1], 6, "middlewares")
            if mw is None:
                lines = lines[: h2[0] + 1] + desired_mw + lines[h2[0] + 1 :]
                changes.append("attached the wizard headers middleware to the websecure entrypoint")
            elif lines[mw[0] : mw[1]] != desired_mw:
                lines = _replace_block(lines, mw[0], mw[1], desired_mw)
                changes.append("attached the wizard headers middleware to the websecure entrypoint")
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
    acme_head = ["    acme:"]
    if staging_ca:
        acme_head.append(f"      caServer: {ACME_STAGING_CA_URL}")
    acme_identity = acme_head + [f"      email: {acme_email}", f"      storage: {storage}"]
    rendered_desired = ["certificatesResolvers:", "  letsencrypt:", *acme_identity] + [
        "      httpChallenge:",
        "        entryPoint: web",
    ]
    # ADR 0029 fix 9 (box-measured): HTTP-01 can ONLY issue for Host() rules —
    # a HostRegexp router (the coder workspace-app lane) contributes no ACME
    # domain and served the self-signed TRAEFIK DEFAULT CERT after the tunnel
    # edge went. Wildcards are dns-01 or nothing, and one wildcard cert also
    # sidesteps the LE 50-certs/week/registered-domain burn that per-app-host
    # issuance implies. Same storage file, same staging CA semantics.
    rendered_desired.extend(
        [
            f"  {DNS01_RESOLVER_NAME}:",
            *acme_identity,
            "      dnsChallenge:",
            "        provider: cloudflare",
            "        delayBeforeCheck: 10",
        ]
    )
    if bounds is None:
        lines = lines + rendered_desired
        changes.append("added the ACME resolvers (HTTP-01 + DNS-01 wildcard) with the operator email")
        return lines, changes
    start, end = bounds
    if lines[start:end] == rendered_desired:
        return lines, changes
    if staging_ca:
        changes.append("pointed both ACME resolvers at the staging CA (cutover proof)")
    else:
        changes.append(
            "set the ACME resolvers: operator email, production CA, HTTP-01 on web + DNS-01 wildcard"
        )
    return _replace_block(lines, start, end, rendered_desired), changes


def _ensure_top_level(
    lines: list[str], key: str, block: list[str], *, change: str, changes: list[str]
) -> list[str]:
    bounds = _section_bounds(lines, key)
    if bounds is None:
        # Flow-style one-liners (`api: {insecure: true}`) are key-equivalent:
        # appending the block without replacing them would ship a duplicate
        # YAML key and Traefik would refuse the file.
        for i, line in enumerate(lines):
            if line.startswith(f"{key}: ") or line.startswith(f"{key}:\t"):
                changes.append(f"replaced the one-line {key} section with the wizard posture")
                return lines[:i] + block + lines[i + 1 :]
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
        change="added the full-traffic JSON accessLog (jail + GoAccess report lane)",
        changes=changes,
    )
    lines = _drop_legacy_static_headers(lines, changes)
    lines = _ensure_top_level(
        lines,
        "api",
        _render_api_block(),
        change="forced api.insecure false (dashboard reachable only through a real router)",
        changes=changes,
    )
    lines = _ensure_top_level(
        lines, "tls", _render_tls_block(), change="added the wizard TLS options floor", changes=changes
    )
    return "\n".join(lines) + "\n", changes


# -- apply lane ---------------------------------------------------------------


def _attach_line_missing(static_text: str) -> bool:
    """True when the static config has no wizard-headers attach yet."""
    return f"- {HEADERS_MIDDLEWARE_NAME}@file" not in static_text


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


def _leaf_der(blob: str) -> bytes | None:
    """Leaf DER from an ``acme.json`` certificate field.

    Box-measured shape: base64(PEM CHAIN text) — leaf first, intermediates
    following, each in its own armor block. Joining every body under one decode
    fails with "Excess data after padding" (a whole-chain field is common;
    Traefik stores what the CA returned), so only the FIRST certificate block
    (the leaf, where the issuer CN rides) is parsed. A raw-bytes test against
    the outer decode sees only base64 alphabet and calls every staging cert
    production — the bug the first production flip exposed twice.
    """
    try:
        raw = base64.b64decode(blob, validate=True)
    except Exception:
        return None
    if raw.startswith(b"-----BEGIN") or b"-----BEGIN CERTIFICATE-----" in raw[:40]:
        marker = b"-----BEGIN CERTIFICATE-----"
        end_marker = b"-----END CERTIFICATE-----"
        start = raw.find(marker)
        stop = raw.find(end_marker, start + len(marker)) if start != -1 else -1
        if start == -1 or stop == -1:
            return None
        body = b"".join(raw[start + len(marker) : stop].split())
        try:
            return base64.b64decode(body, validate=True)
        except Exception:
            return None
    return raw


def _discard_stale_acme_certs(
    traefik_dir: Path,
    *,
    staging_ca: bool,
    dry_run: bool,
    restart: Callable[[str], bool],
    service: str,
    restart_pending: bool,
) -> list[str]:
    """Drop ``acme.json`` when its certificates came from the other CA.

    Traefik renews an ACME certificate only near expiry, and the staging CA's
    7-day TTL sits far below the renewal threshold — so removing the
    ``caServer`` line does NOT replace the served chain (measured at the B4
    production flip: every public hostname kept a chain no trust store
    carries, and the headscale health gate failed on it). Deleting the
    storage forces a fresh issue against the current resolver on the next
    Traefik start. The issuer test needs no X.509 parser: every staging leaf
    carries the ASCII ``(STAGING)`` issuer CN in its DER, and the wizard
    never issues under any CA whose name contains that marker. A malformed
    storage file is left alone (a re-login is cheaper than a wrong wipe). The leaf
    DER may ride the JSON field raw or under PEM armor (both observed shapes).
    """
    path = traefik_dir / TRAEFIK_DYNAMIC_SUBDIR / "acme.json"
    if not path.is_file():
        return []
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    stale = 0
    resolvers = document.values() if isinstance(document, dict) else ()
    for resolver in resolvers:
        entries = resolver.get("Certificates", ()) if isinstance(resolver, dict) else ()
        for entry in entries if isinstance(entries, list) else ():
            blob = entry.get("certificate") if isinstance(entry, dict) else None
            if not isinstance(blob, str):
                continue
            der = _leaf_der(blob)
            if der is not None and (b"(STAGING)" in der) is not staging_ca:
                stale += 1
    if stale == 0:
        return []
    if dry_run:
        return [
            f"Would discard {stale} acme.json certificate(s) issued by the other ACME CA;"
            " Traefik reissues against the current one."
        ]
    path.unlink()
    if not restart_pending and not restart(service):
        return [
            f"WARNING: discarded {stale} stale-CA ACME certificates but restarting {service}"
            " failed; Traefik may re-persist them until the next restart."
        ]
    note_action = "the pending restart" if restart_pending else f"a restart of {service}"
    return [
        f"Discarded {stale} stale-CA ACME certificates (issuer mismatch); {note_action}"
        " makes Traefik reissue against the current CA."
    ]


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
        # ADR 0033 headers lane: the middleware file must stand BEFORE the
        # restart that ships the static attach, or Traefik starts with an
        # undefined `wizard-headers@file` reference.
        headers_file = traefik_dir / TRAEFIK_DYNAMIC_SUBDIR / HEADERS_MIDDLEWARE_FILENAME
        desired_middleware = render_headers_middleware_file()
        middleware_missing = (
            not headers_file.is_file()
            or headers_file.read_text(encoding="utf-8") != desired_middleware
        )
        if middleware_missing and not dry_run:
            headers_file.parent.mkdir(parents=True, exist_ok=True)
            headers_file.write_text(desired_middleware, encoding="utf-8")
            notes.append(f"Installed the edge headers middleware file {headers_file}.")
        elif middleware_missing and dry_run:
            notes.append(f"Would install the edge headers middleware file {headers_file}.")
        if changes or (middleware_missing and not dry_run and _attach_line_missing(current)):
            if dry_run:
                notes.append(
                    f"Would patch {static_file} for the direct edge ({'; '.join(changes)}) "
                    f"and restart {service}."
                )
            else:
                static_file.write_text(patched, encoding="utf-8")
                # Before the restart that ships it: Traefik must start with a
                # clean storage or it re-persists the stale chain from memory.
                notes.extend(
                    _discard_stale_acme_certs(
                        traefik_dir,
                        staging_ca=staging_ca,
                        dry_run=dry_run,
                        restart=restart,
                        service=service,
                        restart_pending=True,
                    )
                )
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
            notes.extend(
                _discard_stale_acme_certs(
                    traefik_dir,
                    staging_ca=staging_ca,
                    dry_run=dry_run,
                    restart=restart,
                    service=service,
                    restart_pending=False,
                )
            )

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

    # Staging trust bundle: write while caServer rides the staging directory,
    # remove on production posture (ADR 0029 — the classifier's ACME rule puts
    # the coder re-render on the same modify pass).
    bundle = traefik_dir / TRAEFIK_DYNAMIC_SUBDIR / STAGING_CA_BUNDLE_FILENAME
    if staging_ca:
        wanted = render_staging_ca_bundle()
        current_bundle = bundle.read_text(encoding="utf-8") if bundle.is_file() else None
        if current_bundle == wanted:
            pass
        elif dry_run:
            notes.append(f"Would write the staging CA trust bundle {bundle}.")
        else:
            bundle.parent.mkdir(parents=True, exist_ok=True)
            bundle.write_text(wanted, encoding="utf-8")
            bundle.chmod(0o644)
            notes.append(
                f"Wrote the staging CA trust bundle {bundle} (system roots + LE staging "
                f"anchor); the coder compose mounts it at {STAGING_CA_BUNDLE_CONTAINER_PATH} "
                "and pins SSL_CERT_FILE to the mount."
            )
    elif bundle.is_file():
        if dry_run:
            notes.append(f"Would remove the staging CA trust bundle {bundle}.")
        else:
            bundle.unlink()
            notes.append(
                f"Removed the staging CA trust bundle {bundle}; production CA posture restored."
            )
    return tuple(notes)


def sync_traefik_dns_token(
    client: Any,
    token: str,
    *,
    dry_run: bool = False,
    poll_attempts: int = 30,
    poll_interval_seconds: float = 3.0,
) -> tuple[str, ...]:
    """Ensure Dokploy's Traefik container carries the DNS-01 token (ADR 0029 fix 9).

    The lane is Dokploy's own settings env API (CLI-first: read/write-traefik-env
    verbs on the pinned CLI). read returns the CONTAINER'S CURRENT env — so the
    merge preserves every foreign line and converges token rotation without
    ever blanking someone else's posture. writeTraefikEnv recreates the container
    in the background (measured: response returns before the edge is back), so
    the sync polls health; the blip is one edge bounce, planned for it.
    """
    for required in ("read_traefik_env", "write_traefik_env", "settings_healthy"):
        if not hasattr(client, required):
            return (
                f"WARNING: wired Dokploy client has no settings env lane ({required}); the "
                "DNS-01 token was not converged (workspace-app hostnames keep the default cert).",
            )
    try:
        current = client.read_traefik_env()
    except Exception as exc:  # noqa: BLE001 - the lane can never kill the phase
        return (
            f"WARNING: settings.readTraefikEnv failed ({exc}); the DNS-01 token was not "
            "converged this pass (workspace-app hostnames keep the default cert).",
        )
    lines = [line for line in current.splitlines() if line.strip()]
    target = f"{DNS01_TOKEN_ENV_KEY}={token}"
    present = [line for line in lines if line.startswith(f"{DNS01_TOKEN_ENV_KEY}=")]
    if present == [target]:
        return (
            f"Traefik already carries {DNS01_TOKEN_ENV_KEY} (no recreate, no blip).",
        )
    if dry_run:
        return (
            f"Would write {DNS01_TOKEN_ENV_KEY} into the Traefik env through the Dokploy "
            "settings lane (background recreate; one edge bounce).",
        )
    merged = [line for line in lines if not line.startswith(f"{DNS01_TOKEN_ENV_KEY}=")] + [target]
    try:
        client.write_traefik_env("\n".join(merged))
    except Exception as exc:  # noqa: BLE001 - same degradation contract
        return (
            f"WARNING: settings.writeTraefikEnv failed ({exc}); the DNS-01 token was not "
            "converged this pass.",
        )
    for _ in range(poll_attempts):
        if client.settings_healthy():
            return (
                f"Wrote {DNS01_TOKEN_ENV_KEY} through the Dokploy settings env lane; Traefik "
                "recreated and healthy — the DNS-01 wildcard lane is live.",
            )
        time.sleep(poll_interval_seconds)
    return (
        f"WARNING: wrote {DNS01_TOKEN_ENV_KEY} but the Traefik health poll did not pass "
        f"within {int(poll_attempts * poll_interval_seconds)}s; the wildcard lane lands on "
        "the next pass once the container is back.",
    )
