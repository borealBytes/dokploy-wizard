# mypy: ignore-errors
"""ADR 0029 B4: the direct-edge static patch — measured shapes, byte-stable."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from dokploy_wizard.networking.edge_https import (
    ACME_STAGING_CA_URL,
    EDGE_HTTPS_FILENAME,
    HEADERS_MIDDLEWARE_FILENAME,
    STAGING_ANCHOR_PEMS,
    STAGING_CA_BUNDLE_FILENAME,
    TRAEFIK_STATIC_FILENAME,
    apply_direct_edge_config,
    ensure_direct_edge_config,
    render_headers_middleware_file,
)

# Box-measured (reference box, 2026-12-13): Dokploy's shipped static file after
# the tunnel-era wizard patched forwarded-header trust into it. This is the
# exact on-disk input the cutover pass meets.
MEASURED_TUNNEL_ERA = """global:
  sendAnonymousUsage: false
providers:
  swarm:
    exposedByDefault: false
    watch: true
  docker:
    exposedByDefault: false
    watch: true
    network: dokploy-network
  file:
    directory: /etc/dokploy/traefik/dynamic
    watch: true
entryPoints:
  web:
    address: :80
  websecure:
    address: :443
    forwardedHeaders:
      trustedIPs:
        - 127.0.0.1/32
        - ::1/128
        - 10.0.0.0/8
        - 172.16.0.0/12
        - 192.168.0.0/16
    http3:
      advertisedPort: 443
    http:
      tls:
        certResolver: letsencrypt
api:
  insecure: true
certificatesResolvers:
  letsencrypt:
    acme:
      email: test@localhost.com
      storage: /etc/dokploy/traefik/dynamic/acme.json
      httpChallenge:
        entryPoint: web
"""

VIRGIN_DOKPLOY = """global:
  sendAnonymousUsage: false
entryPoints:
  web:
    address: :80
  websecure:
    address: :443
    http3:
      advertisedPort: 443
    http:
      tls:
        certResolver: letsencrypt
certificatesResolvers:
  letsencrypt:
    acme:
      email: test@localhost.com
      storage: /etc/dokploy/traefik/dynamic/acme.json
      httpChallenge:
        entryPoint: web
"""


def test_cutover_from_measured_file_strips_trust_and_redirects() -> None:
    patched, changes = ensure_direct_edge_config(
        MEASURED_TUNNEL_ERA, acme_email="ops@example.com"
    )
    assert changes  # the tunnel-era file must NOT be considered current
    assert "forwardedHeaders" not in patched
    assert "trustedIPs" not in patched
    assert "to: websecure" in patched
    assert "scheme: https" in patched
    assert "permanent: true" in patched
    assert "email: ops@example.com" in patched
    assert "test@localhost.com" not in patched
    # The measured http3 block survives the surgery untouched.
    assert "http3:" in patched
    assert "advertisedPort: 443" in patched
    # Unrelated sections ride through verbatim.
    # ADR 0033: the api section no longer rides through — the wizard converges
    # Dokploy's shipped `insecure: true` to false (harmless by config, not
    # by absence of a publish).
    assert "insecure: false" in patched
    assert "insecure: true" not in patched
    assert "network: dokploy-network" in patched


def test_redirect_is_native_entrypoint_shape() -> None:
    patched, _ = ensure_direct_edge_config(VIRGIN_DOKPLOY, acme_email="ops@example.com")
    lines = patched.splitlines()
    at = lines.index("  web:")
    assert lines[at + 1 : at + 8] == [
        "    address: :80",
        "    http:",
        "      redirections:",
        "        entryPoint:",
        "          to: websecure",
        "          scheme: https",
        "          permanent: true",
    ]


def test_tls_floor_and_access_log_lanes() -> None:
    patched, _ = ensure_direct_edge_config(VIRGIN_DOKPLOY, acme_email="ops@example.com")
    assert "options: wizard-tls" in patched
    assert "      minVersion: VersionTLS12" in patched
    assert "  filePath: /etc/dokploy/traefik/dynamic/wizard-access.log" in patched
    assert "  format: json" in patched
    # ADR 0033: the statusCodes filter is GONE — the log carries every
    # response (jail narrowing lives in the failregex; size in logrotate).
    assert "statusCodes" not in patched
    assert "filters:" not in patched
    # ADR 0033 security-header lane (box-probed on Traefik 3.8): the static
    # top-level `headers` system-default section injects NOTHING on proxied
    # responses; the middleware ships as a file-provider payload attached at
    # the websecure entrypoint.
    assert "- wizard-headers@file" in patched
    assert "      middlewares:" in patched
    middleware = render_headers_middleware_file()
    assert "stsSeconds: 63072000" in middleware
    assert "stsIncludeSubdomains: true" in middleware
    assert "stsPreload: true" in middleware
    assert "contentTypeNosniff: true" in middleware
    assert "referrerPolicy: strict-origin-when-cross-origin" in middleware
    # Deliberately unset: the ONLYOFFICE editor iframe crosses subdomains.
    assert "frameDeny" not in middleware
    assert "api:" in patched
    assert "  insecure: false" in patched


def test_legacy_static_headers_section_is_dropped() -> None:
    dead = VIRGIN_DOKPLOY + (
        "headers:\n"
        "  stsSeconds: 63072000\n"
        "  stsIncludeSubdomains: true\n"
        "  stsPreload: true\n"
        "  contentTypeNosniff: true\n"
        "  referrerPolicy: strict-origin-when-cross-origin\n"
    )
    patched, changes = ensure_direct_edge_config(dead, acme_email="ops@example.com")
    assert not any(line.startswith("headers:") for line in patched.splitlines())
    assert any("dead static headers" in change for change in changes)
    # A foreign headers section (not the wizard posture) rides through.
    foreign = VIRGIN_DOKPLOY + "headers:\n  frameDeny: true\n"
    kept, changes = ensure_direct_edge_config(foreign, acme_email="ops@example.com")
    assert "  frameDeny: true" in kept
    assert not any("dead static headers" in change for change in changes)


def test_staging_ca_flag_adds_then_convergence_removes_it() -> None:
    staging, changes = ensure_direct_edge_config(
        VIRGIN_DOKPLOY, acme_email="ops@example.com", staging_ca=True
    )
    assert ACME_STAGING_CA_URL in staging
    assert any("staging" in change for change in changes)
    # Flip the flag off: the production posture must DELETE the caServer line.
    final, changes = ensure_direct_edge_config(staging, acme_email="ops@example.com")
    assert ACME_STAGING_CA_URL not in final
    assert changes


def test_patch_is_idempotent() -> None:
    first, changes = ensure_direct_edge_config(
        MEASURED_TUNNEL_ERA, acme_email="ops@example.com", staging_ca=True
    )
    assert changes
    again, changes_again = ensure_direct_edge_config(
        first, acme_email="ops@example.com", staging_ca=True
    )
    assert changes_again == []
    assert again == first


def test_unknown_sections_ride_through() -> None:
    exotic = VIRGIN_DOKPLOY + "serversTransport:\n  insecureSkipVerify: true\n"
    patched, _ = ensure_direct_edge_config(exotic, acme_email="ops@example.com")
    assert "insecureSkipVerify: true" in patched
    assert "certificatesResolvers:" in patched
    # exactly one resolver section (replaced, never duplicated)
    assert patched.count("certificatesResolvers:") == 1


def test_storage_path_survives_the_resolver_rewrite() -> None:
    custom = VIRGIN_DOKPLOY.replace(
        "storage: /etc/dokploy/traefik/dynamic/acme.json",
        "storage: /var/lib/traefik/acme.json",
    )
    patched, _ = ensure_direct_edge_config(custom, acme_email="ops@example.com")
    assert "storage: /var/lib/traefik/acme.json" in patched


def _traefik_home(tmp_path: Path) -> Path:
    (tmp_path / "dynamic").mkdir()
    (tmp_path / TRAEFIK_STATIC_FILENAME).write_text(VIRGIN_DOKPLOY, encoding="utf-8")
    return tmp_path


def test_apply_writes_and_restarts_once(tmp_path: Path) -> None:
    home = _traefik_home(tmp_path)
    restarts: list[str] = []
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=False,
        restart=lambda service: restarts.append(service) or True,
    )
    assert restarts == ["dokploy-traefik"]
    assert any("accessLog" in note for note in notes)
    static = (home / TRAEFIK_STATIC_FILENAME).read_text()
    assert "email: ops@example.com" in static
    assert "filePath: /etc/dokploy/traefik/dynamic/wizard-access.log" in static
    # ADR 0033: the middleware payload lands in the WATCHED dynamic dir —
    # box-measured, a sibling of traefik.yml is inert and invisible.
    middleware = (home / "dynamic" / HEADERS_MIDDLEWARE_FILENAME).read_text()
    assert "stsSeconds: 63072000" in middleware
    assert any("middleware file" in note for note in notes)


def test_apply_second_pass_touches_nothing(tmp_path: Path) -> None:
    home = _traefik_home(tmp_path)
    apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: True,
    )
    before = (home / TRAEFIK_STATIC_FILENAME).read_bytes()
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: pytest.fail("must not restart on a converged file"),
    )
    assert (home / TRAEFIK_STATIC_FILENAME).read_bytes() == before
    assert any("already carries the direct-edge posture" in note for note in notes)


def test_apply_removes_the_legacy_tunnel_era_dropin(tmp_path: Path) -> None:
    home = _traefik_home(tmp_path)
    stale = home / "dynamic" / EDGE_HTTPS_FILENAME
    stale.write_text("http:\n  routers: {}\n", encoding="utf-8")
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: True,
    )
    assert not stale.exists()
    assert any("Removed the legacy HTTPS-edge drop-in" in note for note in notes)


def test_apply_dry_run_plans_without_writing(tmp_path: Path) -> None:
    home = _traefik_home(tmp_path)
    before = (home / TRAEFIK_STATIC_FILENAME).read_bytes()
    (home / "dynamic" / EDGE_HTTPS_FILENAME).write_text("x\n", encoding="utf-8")
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=True,
        traefik_dir=home,
        dry_run=True,
        restart=lambda _service: True,
    )
    assert (home / TRAEFIK_STATIC_FILENAME).read_bytes() == before
    assert (home / "dynamic" / EDGE_HTTPS_FILENAME).exists()
    assert any(note.startswith("Would patch") for note in notes)
    assert any("Would remove the legacy" in note for note in notes)


def test_missing_traefik_degrades_to_warning(tmp_path: Path) -> None:
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=tmp_path / "not-installed",
        dry_run=False,
        restart=lambda _service: True,
    )
    assert any(note.startswith("WARNING") for note in notes)
    assert not any("Traceback" in note for note in notes)


def test_restart_failure_warns_but_keeps_the_patch(tmp_path: Path) -> None:
    home = _traefik_home(tmp_path)
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: False,
    )
    assert "email: ops@example.com" in (home / TRAEFIK_STATIC_FILENAME).read_text()
    assert any(note.startswith("WARNING") and "restarting" in note for note in notes)


# -- staging CA trust bundle (ADR 0029 cutover) --------------------------------

_FAKE_SYSTEM_PEM = "-----BEGIN CERTIFICATE-----\nSYSTEMROOT\n-----END CERTIFICATE-----\n"


def _fake_system_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the candidate list at one synthetic system bundle in tmp."""
    import dokploy_wizard.networking.edge_https as edge_module

    store = tmp_path / "system-ca.pem"
    store.write_text(_FAKE_SYSTEM_PEM, encoding="utf-8")
    monkeypatch.setattr(edge_module, "SYSTEM_CA_BUNDLE_CANDIDATES", (store,))
    return store


def test_staging_apply_writes_the_system_plus_anchor_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The staging chain exists in no stock trust store (box-measured: the coder
    # server crash-looped on x509 verifying its own edge). The bundle is a
    # SUPERSET — SSL_CERT_FILE replaces the pool it points at, so the system
    # roots ride along or every public CA would go dark for the container.
    home = _traefik_home(tmp_path)
    _fake_system_store(tmp_path, monkeypatch)
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=True,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: True,
    )
    bundle = home / "dynamic" / STAGING_CA_BUNDLE_FILENAME
    assert bundle.read_text(encoding="utf-8") == _FAKE_SYSTEM_PEM + STAGING_ANCHOR_PEMS
    assert bundle.stat().st_mode & 0o777 == 0o644
    assert any("Wrote the staging CA trust bundle" in note for note in notes)


def test_staging_bundle_second_pass_is_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _traefik_home(tmp_path)
    _fake_system_store(tmp_path, monkeypatch)
    apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=True,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: True,
    )
    bundle = home / "dynamic" / STAGING_CA_BUNDLE_FILENAME
    first = bundle.read_bytes()
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=True,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: pytest.fail("must not restart on a converged box"),
    )
    assert bundle.read_bytes() == first
    assert not any("trust bundle" in note for note in notes)


def test_production_posture_removes_the_bundle(tmp_path: Path) -> None:
    # Convergence is symmetric with the caServer line: staging off sheds the
    # anchor (the coder re-render sheds the mount on the same pass).
    home = _traefik_home(tmp_path)
    bundle = home / "dynamic" / STAGING_CA_BUNDLE_FILENAME
    bundle.write_text("stale\n", encoding="utf-8")
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: True,
    )
    assert not bundle.exists()
    assert any("Removed the staging CA trust bundle" in note for note in notes)


def test_dry_run_plans_the_bundle_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _traefik_home(tmp_path)
    _fake_system_store(tmp_path, monkeypatch)
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=True,
        traefik_dir=home,
        dry_run=True,
        restart=lambda _service: True,
    )
    assert not (home / "dynamic" / STAGING_CA_BUNDLE_FILENAME).exists()
    assert any("Would write the staging CA trust bundle" in note for note in notes)


# -- stale-CA ACME discard (ADR 0029 production flip) -------------------------


def _acme_doc(*issuers: bytes, pem: bool = True) -> str:
    """Box-measured field shape: base64(PEM CHAIN text) — leaf plus an
    intermediate block, wrapped bodies, trailing newline. The raw-DER shape
    (pem=False) stays covered too."""
    entries = []
    for i, der in enumerate(issuers):
        if pem:
            leaf = base64.encodebytes(der).decode()
            inter = base64.encodebytes(b"CN=fake intermediate").decode()
            armor = (
                f"-----BEGIN CERTIFICATE-----\n{leaf}-----END CERTIFICATE-----\n"
                f"-----BEGIN CERTIFICATE-----\n{inter}-----END CERTIFICATE-----\n"
            )
            field = base64.b64encode(armor.encode()).decode()
        else:
            field = base64.b64encode(der).decode()
        entries.append({"domain": {"main": f"h{i}.example.com"}, "certificate": field})
    return json.dumps({"letsencrypt": {"Certificates": entries}})


def test_raw_der_field_shape_also_detected(tmp_path: Path) -> None:
    home = _acme_home(tmp_path, _acme_doc(_STAGING_DER, pem=False))
    apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: True,
    )
    assert not (home / "dynamic" / "acme.json").exists()


_STAGING_DER = b"CN=(STAGING) Ersatz Emmer YR2 leaf"
_PROD_DER = b"CN=Let's Encrypt leaf"


def _acme_home(tmp_path: Path, doc: str) -> Path:
    home = _traefik_home(tmp_path)
    (home / "dynamic" / "acme.json").write_text(doc, encoding="utf-8")
    return home


def test_staging_certs_are_discarded_on_the_production_flip(tmp_path: Path) -> None:
    # Traefik renews only near expiry: with the caServer line gone, days of
    # untrusted staging chain would stand (measured at B4 pass 5 — the
    # headscale health gate lost this race).
    home = _acme_home(tmp_path, _acme_doc(_STAGING_DER, _STAGING_DER, _PROD_DER))
    restarts: list[str] = []
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=False,
        restart=lambda service: restarts.append(service) or True,
    )
    assert not (home / "dynamic" / "acme.json").exists()
    assert any("Discarded 2 stale-CA ACME certificates" in note for note in notes)
    # the static was virgin -> patched -> that restart covers the discard
    assert restarts == ["dokploy-traefik"]


def test_prod_certs_are_discarded_on_the_staging_flip(tmp_path: Path) -> None:
    home = _acme_home(tmp_path, _acme_doc(_PROD_DER))
    apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=True,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: True,
    )
    assert not (home / "dynamic" / "acme.json").exists()


def test_matching_certs_survive_and_a_converged_config_still_discards(
    tmp_path: Path,
) -> None:
    # Matching issuer posture: nothing touched, no restart.
    home = _acme_home(tmp_path, _acme_doc(_STAGING_DER))
    # staging posture, staging issuer: the file stays. (The virgin static
    # config still earns its ordinary patch-restart — this pins only that
    # the discard lane keeps its hands off matching certs.)
    restarts: list[str] = []
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=True,
        traefik_dir=home,
        dry_run=False,
        restart=lambda service: restarts.append(service) or True,
    )
    assert (home / "dynamic" / "acme.json").exists()
    assert not any("stale-CA" in note for note in notes)
    assert restarts == ["dokploy-traefik"]  # the static patch, not the discard


def test_converged_static_discard_carries_its_own_restart(tmp_path: Path) -> None:
    home = _acme_home(tmp_path, _acme_doc(_STAGING_DER))
    # Pre-patch so the second pass converges the static config: the discard
    # must then restart by itself, and the staging line matches posture so
    # only the cert mismatch moves.
    apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: True,
    )
    assert not (home / "dynamic" / "acme.json").exists()
    (home / "dynamic" / "acme.json").write_text(_acme_doc(_STAGING_DER), encoding="utf-8")
    restarts: list[str] = []
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=False,
        restart=lambda service: restarts.append(service) or True,
    )
    assert not (home / "dynamic" / "acme.json").exists()
    assert restarts == ["dokploy-traefik"]
    assert any("Discarded 1 stale-CA" in note for note in notes)


def test_dry_run_plans_the_discard_without_touching_the_file(tmp_path: Path) -> None:
    home = _acme_home(tmp_path, _acme_doc(_STAGING_DER))
    apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=True,
        restart=lambda _service: True,
    )
    assert (home / "dynamic" / "acme.json").exists()


def test_malformed_acme_json_is_left_alone(tmp_path: Path) -> None:
    home = _acme_home(tmp_path, "{not json")
    notes = apply_direct_edge_config(
        acme_email="ops@example.com",
        staging_ca=False,
        traefik_dir=home,
        dry_run=False,
        restart=lambda _service: True,
    )
    assert (home / "dynamic" / "acme.json").exists()
    assert not any("stale-CA" in note for note in notes)
