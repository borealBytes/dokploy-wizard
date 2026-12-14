# mypy: ignore-errors
# ruff: noqa: E501
"""Dokploy-backed FileX runtime backend.

FileX is a single Go binary with SQLite in ``/data``; its files live in the
SeaweedFS S3 bucket the wizard owns. Four responsibilities live here:

* render the compose app (public URL, first-boot seed env, traefik route,
  and the ONLYOFFICE DocumentServer sidecar that edits the versioned files);
* provision the bucket itself — create it and turn native versioning on — over
  SigV4 through the loopback edge (the host has no route into the swarm
  overlay and the gateway publishes no host port, so every host-side call
  rides ``https://127.0.0.1`` with an explicit Host header), exactly like the
  pack health checks already do;
* prove the seeded admin can sign in once, through the public JSON login
  endpoint, without tripping the sign-in attempt limiter;
* prove the editing sidecar is ready (container up, then ``/healthcheck``
  behind the edge on its own hostname) and keep its JWT secret recorded at
  mode 0600 in the state dir.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import re
import ssl
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol
from urllib import error as urlerror
from urllib import parse
from urllib import request as urlrequest

from dokploy_wizard.dokploy.cli_client import make_token_client
from dokploy_wizard.dokploy.client import (
    DokployApiError,
    DokployComposeRecord,
    DokployCreatedProject,
    DokployDeployResult,
    DokployEnvironmentSummary,
    DokployProjectSummary,
)
from dokploy_wizard.dokploy.compose_noop import (
    apply_compose_noop_guard,
    apply_rendered_compose_to_existing,
    persist_compose_artifact_hash,
)
from dokploy_wizard.dokploy.env_spec import DokployEnvSpec, DokployEnvVar, RenderedCompose
from dokploy_wizard.networking.edge_https import (
    STAGING_CA_BUNDLE_HOST_PATH,
    STAGING_CA_BUNDLE_STORE_OVERRIDE,
)
from dokploy_wizard.packs.filex import (
    FILEX_BUCKET,
    FILEX_S3_REGION,
    FILEX_STORAGE_PREFIX,
    FilexBootstrapState,
    FilexError,
    FilexResourceRecord,
)
from dokploy_wizard.state.models import STATE_FORMAT_VERSION, FilexProvisionerState
from dokploy_wizard.state.store import (
    load_filex_provisioner,
    write_filex_office_jwt,
    write_filex_provisioner,
)
from dokploy_wizard.verification import ServiceVerificationResult

# Shared-folder config (ADR 0018): `FILEX_SHARED_FOLDERS=Shared:team,lab:scientists`
# maps one FileX team folder to the FileX group that gates it. The default
# team folder is `Shared` — the pack's default storage (compose
# FILEX_DEFAULT_STORAGE_NAME) — gated by a `team` group whose only initial
# member is the deployer admin, so sharing stays something the admin checks
# per person. Every person additionally gets a `Private-<login>` folder
# (prefix `private/<login>`, same bucket, same versioned-overwrite rules)
# owned by them alone; that lane lives in the coder phase, where the roster
# is known (identity pre-stand, ADR 0018 addendum 2026-12-10).
FILEX_SHARED_FOLDERS_DEFAULT = "Shared:team"


def parse_shared_folders(spec: str | None) -> tuple[tuple[str, str], ...]:
    """Parse `folder:group` pairs; the first entry per folder wins.

    Folder names are kept verbatim (the S3 door exposes the folder by its
    exact name, and the built-in one is capitalized `Shared`). An entry without
    a colon uses the folder name as its own group (a `lab` folder gated by a
    `lab` group is the boring majority). Empty spec falls back to the default.
    """
    raw = (spec or "").strip() or FILEX_SHARED_FOLDERS_DEFAULT
    folders: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        folder, sep, group = entry.partition(":")
        folder = folder.strip()
        if not folder:
            continue
        group = (group.strip() if sep else "") or folder
        if folder.lower() in seen:
            continue
        seen.add(folder.lower())
        folders.append((folder, group))
    return tuple(folders) if folders else parse_shared_folders(FILEX_SHARED_FOLDERS_DEFAULT)


# Pinned to filex v0.61.2 (BRF-Tech/filex release, 2026-11-18). The tag names the
# release for humans; the digest is what Docker resolves, so reruns and reinstalls
# land on the same bytes. Verify the tag/digest pair before every bump:
#   TOKEN=$(curl -s https://ghcr.io/token?scope=repository:brf-tech/filex:pull | ...)
#   curl -sI -H "Authorization: Bearer $TOKEN" \
#     -H "Accept: application/vnd.oci.image.index.v1+json" \
#     https://ghcr.io/v2/brf-tech/filex/manifests/v0.61.2 | grep -i docker-content-digest
# v0.61.x is also the floor for S3-key attribution in the audit log, which the
# ~/shared workspace mount depends on.
# Service account the FIRST generation of this pack managed inside FileX.
# Dead as of the one-ID upgrade: the lane token is now an admin-scoped AI
# token owned by the main user (label below), and the boot pass deletes the
# bot once the replacement proves alive. The constant remains as the
# migration match. Workspace boot scripts use the lane token to materialize
# the workspace owner's FileX account and that person's own credentials; the
# token is the only credential baked into the Coder template, and /api/admin
# delegation requires the admin scope (a plain user token is refused by
# FileX by design — measured).
FILEX_PROVISIONER_USERNAME = "wizard-provisioner"
# The lane token's row label. Distinct from any person's `coder-<login>`
# ai-token so the account list keeps one privileged row, clearly named.
FILEX_LANE_TOKEN_LABEL = "workspace-provisioner"
_DEFAULT_FILEX_IMAGE = (
    "ghcr.io/brf-tech/filex:v0.61.2"
    "@sha256:e8756486300542bcfb7f8cf1a323a583c2444815da09c8947389197d43b04c8d"
)
_DEFAULT_FILEX_PORT = "5212"
_DEFAULT_FILEX_DATA_ROOT = "/data"
# ONLYOFFICE Document Server sidecar — the editor for FileX-versioned documents.
# Pinned to onlyoffice/documentserver 9.4.0.1; the digest was measured against
# the registry (manifest list, linux/amd64 resolvable) and the image was
# booted once on the live box before this line was written: /healthcheck
# answers "true" (seconds with cached layers, minutes on a cold pull),
# supervisor programs are ds:docservice / ds:converter, and JWT lands in
# local.json whenever JWT_SECRET is in the environment (update_ds_settings
# in the entrypoint rewrites it EVERY boot — which is why the sidecar serves
# at the ROOT of its own hostname: nothing has to be pinned after boot).
_DEFAULT_OFFICE_IMAGE = (
    "onlyoffice/documentserver:9.4.0.1"
    "@sha256:3ab6ebc7c605e5a32b7ae3ff19daed4925090245acc8100ce2230bd766c88212"
)
_DEFAULT_OFFICE_PORT = "80"
# The editor-launcher route FileX serves on the office hostname (see the
# module comment): the frame page and every API call it makes stay under
# this prefix, so one PathPrefix router carries the whole launcher lane.
_OFFICE_FRAME_PATH = "/filex-frame"
# The sidecar serves at the ROOT of its own hostname (pack hostname key
# 'onlyoffice'). Two measured facts killed the original /filex-frame subpath
# on the FileX host: FileX's own config guard rejects a frame origin equal
# to its origin (crash-loop: "a frame on filex's own origin would run its
# script with filex's session"), and docservice does not mount static assets
# under services.CoAuthoring.server.relative_url in-container (measured 404
# on /filex-frame/web-apps/...). A root mount needs no post-boot pin, no
# stripprefix, and no supervisorctl restart — the cold-boot socket race
# (unix:///var/run/supervisor.sock no such file) disappears with the subpath.
# The office hostname serves TWO origins' worth of paths (box-measured): the
# DocumentServer answers /web-apps, /coauthoring, /healthcheck at its root,
# and FileX itself answers the editor launcher at /filex-frame/* — but ONLY
# when the Host header equals FILEX_ONLYOFFICE_FRAME_ORIGIN (direct probe to
# the app container: Host: office… → 200 launcher HTML, Host: filex… → 404;
# the docservice's Express 404 on the office hostname is what shipped here
# before the frame router existed — a root-only office router left the
# launcher to the DocumentServer, and the editor fell back to its own banner
# claiming the frame did not load). So FileX carries a second router:
# Host(office) && PathPrefix(/filex-frame), explicit priority above the
# sidecar router, with its own forwarded-headers middleware pinned
# to the office hostname. With two routers on the container, BOTH must bind
# their service explicitly — the docker provider drops ambiguous routers
# entirely (box-measured: "cannot be linked automatically with multiple
# Services" took the app hostname down with the frame router).
# The DocumentServer router is PATH-SCOPED, not Host-only: a studio probe
# against a real editor session measured exactly which office-origin paths
# the browser fetches — /filex-frame/* (FileX), /web-apps (api.js), and the
# versioned asset tree /<version>-<buildhash>/* (the token here starts
# 9.4.0-; the image is digest-pinned so the segment is fixed). Nothing else.
# So the sidecar rule serves only the editing surface the editor pulls
# (web-apps, coauthoring, cache, the version-prefixed tree, and /healthcheck
# — the wizard gate's own heartbeat proof) and the hostname 404s everywhere
# else, root included: ONLYOFFICE is reachable through the FileX frame lane
# and nowhere else, so nobody browses a bare document server on the edge.
_OFFICE_DS_PATHS = (
    "/web-apps",
    "/coauthoring",
    "/cache",
    "/9.4.0",  # version segment of the digest-pinned image above
    "/healthcheck",
)
# Community edition starts NO bundled database (DB_AVAILABLE is commercial-only
# — measured), so exactly the three upstream-documented community mounts are
# needed; rabbitmq/redis/pg stay in the container layer.
_OFFICE_VOLUME_MOUNTS = (
    ("data", "/var/www/onlyoffice/Data"),
    ("log", "/var/log/onlyoffice"),
    ("lib", "/var/lib/onlyoffice"),
)
_VERSIONING_XML = (
    '<VersioningConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
    "<Status>Enabled</Status></VersioningConfiguration>"
)


class DokployFilexApi(Protocol):
    def list_projects(self) -> tuple[DokployProjectSummary, ...]: ...

    def create_project(
        self, *, name: str, description: str | None, env: str | None
    ) -> DokployCreatedProject: ...

    def create_compose(
        self, *, name: str, environment_id: str, compose_file: str, app_name: str
    ) -> DokployComposeRecord: ...

    def update_compose(
        self, *, compose_id: str, compose_file: str | None = None, env: str | None = None
    ) -> DokployComposeRecord: ...

    def deploy_compose(
        self, *, compose_id: str, title: str | None, description: str | None
    ) -> DokployDeployResult: ...


class S3Requester(Protocol):
    """Minimal signed-S3 surface so reconciler tests can fake the bucket plane."""

    def request(
        self, method: str, path: str, query: str = "", body: bytes = b""
    ) -> tuple[int, str]: ...


@dataclass(frozen=True)
class _ComposeLocator:
    project_id: str
    environment_id: str
    compose_id: str


class LoopbackSigV4Client:
    """Path-style SigV4 S3 client bound to one explicit Host header.

    Requests always hit ``https://127.0.0.1`` — the box's published edge — and
    carry the routing Host the wizard owns (the internal SeaweedFS hostname
    after the public s3 route went away). TLS verification is off: the edge
    answers unknown SNI with its default certificate.
    """

    def __init__(
        self,
        *,
        host_header: str,
        access_key: str,
        secret_key: str,
        region: str = FILEX_S3_REGION,
    ) -> None:
        self._host_header = host_header
        self._access_key = access_key
        self._secret_key = secret_key
        self._region = region

    def request(
        self, method: str, path: str, query: str = "", body: bytes = b""
    ) -> tuple[int, str]:
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = amz_date[:8]
        payload_hash = hashlib.sha256(body).hexdigest()
        canonical_headers = (
            f"host:{self._host_header}\n"
            f"x-amz-content-sha256:{payload_hash}\n"
            f"x-amz-date:{amz_date}\n"
        )
        signed_headers = "host;x-amz-content-sha256;x-amz-date"
        canonical_request = (
            f"{method}\n{path}\n{query}\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
        )
        scope = f"{date_stamp}/{self._region}/s3/aws4_request"
        string_to_sign = (
            "AWS4-HMAC-SHA256\n"
            f"{amz_date}\n"
            f"{scope}\n"
            f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
        )

        def _sign(key: bytes, message: str) -> bytes:
            return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()

        signing_key = _sign(
            _sign(
                _sign(_sign(f"AWS4{self._secret_key}".encode("utf-8"), date_stamp), self._region),
                "s3",
            ),
            "aws4_request",
        )
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        url = f"https://127.0.0.1{path}"
        if query:
            url = f"{url}?{query}"
        req = urlrequest.Request(
            url,
            data=body or None,
            method=method,
            headers={
                "Host": self._host_header,
                "x-amz-content-sha256": payload_hash,
                "x-amz-date": amz_date,
                "Authorization": (
                    f"AWS4-HMAC-SHA256 Credential={self._access_key}/{scope}, "
                    f"SignedHeaders={signed_headers}, Signature={signature}"
                ),
            },
        )
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        try:
            with urlrequest.urlopen(req, timeout=20, context=context) as response:  # noqa: S310
                return response.status, response.read().decode("utf-8", "ignore")
        except urlerror.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "ignore")


class DokployFilexBackend:
    def __init__(
        self,
        *,
        api_url: str,
        api_key: str,
        stack_name: str,
        hostname: str,
        office_hostname: str,
        admin_email: str,
        admin_password: str,
        s3_endpoint_url: str,
        s3_internal_host: str,
        s3_access_key: str,
        s3_secret_key: str,
        bucket: str = FILEX_BUCKET,
        shared_folders: str = "",
        state_dir: Path = Path(".dokploy-wizard-state"),
        # ADR 0020 rung F part 3: the Casdoor OIDC block for this surface
        # (casdoor/clients.federated_surface_values). Empty = local-only
        # render; empty at construction is the normal fresh-install state —
        # the seed runs mid-shared-core, so the map is re-read from state at
        # compose render time (same mid-pass convergence as coder/gitea).
        oidc_env: Mapping[str, str] | None = None,
        casdoor_hostname: str = "",
        casdoor_front_door: bool = False,
        # ADR 0029 cutover trust: while CF_ACME_STAGING is on, the compose
        # overlays the container's system store with the staging bundle (see
        # _render_compose_file). The classifier folds this phase on the flip.
        acme_staging: bool = False,
        client: DokployFilexApi | None = None,
        s3_client: S3Requester | None = None,
    ) -> None:
        self._stack_name = stack_name
        self._compose_name = _service_name(stack_name)
        self._hostname = hostname
        self._office_hostname = office_hostname
        self._admin_email = admin_email
        self._admin_password = admin_password
        self._s3_endpoint_url = s3_endpoint_url
        self._s3_internal_host = s3_internal_host
        self._s3_access_key = s3_access_key
        self._s3_secret_key = s3_secret_key
        self._bucket = bucket
        # ADR 0018: every wizard-managed team folder and its gate group. The
        # lane keeps folder + group in existence (drift-only) and seeds each
        # group with the deployer admin as its only initial member; membership
        # is the checkbox from here on (Casdoor takes the click at commit E).
        self._shared_folders = parse_shared_folders(shared_folders)
        self._secret_key_secret_ref = _secret_key_secret_ref(stack_name)
        self._state_dir = state_dir
        self._oidc_env = dict(oidc_env or {})
        self._casdoor_hostname = casdoor_hostname
        self._casdoor_front_door = casdoor_front_door
        self._acme_staging = bool(acme_staging)
        self._client = client or make_token_client(api_url=api_url, api_key=api_key)
        self._s3_client = s3_client
        self._applied_locator: _ComposeLocator | None = None
        self._created_in_process = False
        # Notes minted by the compose no-op guard's verify call (see
        # `_take_deferred_bootstrap_notes`); handed to the next full call.
        self._deferred_bootstrap_notes: list[str] = []

    # -- DocuSeal-shaped backend surface -------------------------------------

    def get_service(self, resource_id: str) -> FilexResourceRecord | None:
        compose_id = _parse_resource_id(resource_id, "service")
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return FilexResourceRecord(
            resource_id=resource_id,
            resource_name=_service_name(self._stack_name),
        )

    def find_service_by_name(self, resource_name: str) -> FilexResourceRecord | None:
        if resource_name != _service_name(self._stack_name):
            return None
        if self._created_in_process:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return FilexResourceRecord(
            resource_id=_resource_id(locator.compose_id, "service"),
            resource_name=resource_name,
        )

    def create_service(self, **kwargs: object) -> FilexResourceRecord:
        resource_name = str(kwargs["resource_name"])
        hostname = str(kwargs["hostname"])
        bucket = str(kwargs["bucket"])
        data_resource_name = str(kwargs["data_resource_name"])
        if resource_name != _service_name(self._stack_name):
            raise FilexError("FileX service name does not match the active Dokploy plan.")
        if hostname != self._hostname:
            raise FilexError("FileX hostname no longer matches the active Dokploy plan.")
        if bucket != self._bucket:
            raise FilexError("FileX bucket no longer matches the active Dokploy plan.")
        if data_resource_name != _data_name(self._stack_name):
            raise FilexError("FileX data resource name does not match the active Dokploy plan.")
        locator = self._ensure_compose_applied()
        return FilexResourceRecord(
            resource_id=_resource_id(locator.compose_id, "service"),
            resource_name=resource_name,
        )

    def update_service(self, **kwargs: object) -> FilexResourceRecord:
        kwargs.pop("resource_id", None)
        return self.create_service(**kwargs)

    def get_persistent_data(self, resource_id: str) -> FilexResourceRecord | None:
        compose_id = _parse_resource_id(resource_id, "data")
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return FilexResourceRecord(
            resource_id=resource_id,
            resource_name=_data_name(self._stack_name),
        )

    def find_persistent_data_by_name(self, resource_name: str) -> FilexResourceRecord | None:
        if resource_name != _data_name(self._stack_name):
            return None
        if self._created_in_process:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return FilexResourceRecord(
            resource_id=_resource_id(locator.compose_id, "data"),
            resource_name=resource_name,
        )

    def create_persistent_data(self, resource_name: str) -> FilexResourceRecord:
        if resource_name != _data_name(self._stack_name):
            raise FilexError("FileX data name does not match the active Dokploy plan.")
        locator = self._ensure_compose_applied()
        return FilexResourceRecord(
            resource_id=_resource_id(locator.compose_id, "data"),
            resource_name=resource_name,
        )

    def get_office_volume(self, resource_id: str) -> FilexResourceRecord | None:
        compose_id = _parse_resource_id(resource_id, "office-data")
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return FilexResourceRecord(
            resource_id=resource_id,
            resource_name=_office_volume_name(self._stack_name, "data"),
        )

    def find_office_volume_by_name(self, resource_name: str) -> FilexResourceRecord | None:
        if resource_name != _office_volume_name(self._stack_name, "data"):
            return None
        if self._created_in_process:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return FilexResourceRecord(
            resource_id=_resource_id(locator.compose_id, "office-data"),
            resource_name=resource_name,
        )

    def create_office_volume(self, resource_name: str) -> FilexResourceRecord:
        if resource_name != _office_volume_name(self._stack_name, "data"):
            raise FilexError("FileX office data name does not match the active Dokploy plan.")
        locator = self._ensure_compose_applied()
        return FilexResourceRecord(
            resource_id=_resource_id(locator.compose_id, "office-data"),
            resource_name=resource_name,
        )

    def check_health(self, *, service: FilexResourceRecord, url: str) -> bool:
        del service
        if _local_https_health_check(url):
            return True
        return False

    def ensure_application_ready(
        self, *, secret_key_secret_ref: str
    ) -> tuple[FilexBootstrapState, tuple[str, ...]]:
        if secret_key_secret_ref != self._secret_key_secret_ref:
            raise FilexError(
                "FileX FILEX_SECRET_KEY secret ref no longer matches the active Dokploy plan."
            )
        health_url = _health_url(self._hostname)
        if not _wait_for_container_up(self._compose_name):
            raise FilexError(
                "FileX container did not come up before seeding (image pull not finished?).",
            )
        if not _wait_for_local_https_health(health_url):
            raise FilexError(
                "FileX /healthz endpoint did not become locally reachable before seeding."
            )
        notes: list[str] = self._take_deferred_bootstrap_notes()
        bucket_ready, versioning_enabled, s3_notes = self._ensure_bucket_and_versioning()
        notes.extend(s3_notes)
        login_verified, admin_session, login_note = self._probe_admin_login()
        if login_note is not None:
            notes.append(login_note)
        provisioner, provisioner_note = self._ensure_provisioner(admin_session)
        if provisioner_note is not None:
            notes.append(provisioner_note)
        del provisioner  # persisted to its own 0600 state document, not the phase result
        notes.extend(self._ensure_folder_surfaces(admin_session))
        notes.extend(self._ensure_office_sidecar())
        return (
            FilexBootstrapState(
                initialized=True,
                secret_key_secret_ref=secret_key_secret_ref,
                bucket_ready=bucket_ready,
                versioning_enabled=versioning_enabled,
                login_verified=login_verified,
            ),
            tuple(notes),
        )

    def _take_deferred_bootstrap_notes(self) -> list[str]:
        """Notes minted by an earlier verify call, once, oldest first.

        `apply_compose_noop_guard` runs the verify lane on a hash match —
        BEFORE the reconciler's note-keeping `ensure_application_ready` — and
        a ServiceVerificationResult has no note surface, so side effects
        executed there would otherwise vanish from the payload. The verify
        lane therefore stows its notes here and the next full call carries
        them (the gitea visibility migration documents the box measurement).
        """
        deferred = self._deferred_bootstrap_notes
        self._deferred_bootstrap_notes = []
        return deferred

    # -- bucket provisioning ---------------------------------------------------

    def _ensure_office_sidecar(self) -> tuple[str, ...]:
        """Prove the ONLYOFFICE editing sidecar is ready, then record its JWT.

        Up first, then the four edge proofs, in that order, with measured
        budgets: the image is gigabyte class, so the container-up loop carries
        the long wait (fifteen minutes of pulls). The health gate keeps its
        generous 48x10s budget for the cold-first-boot case (the entrypoint
        runs before supervisord serves anything; warm layers answer
        /healthcheck in seconds — box-measured ~30s). Nothing mutates the
        container here: the sidecar serves at the root of its own hostname, so
        the entrypoint's every-boot rewrite of local.json has nothing to fight
        with, and the old post-boot subpath pin (and its cold-boot
        supervisor-socket race) is gone.
        """
        office = _office_service_name(self._stack_name)
        if not _wait_for_container_up(office, attempts=180):
            raise FilexError(
                "ONLYOFFICE sidecar container did not come up before verification "
                "(image pull not finished?)."
            )
        health_url = _office_health_url(self._office_hostname)
        if not _wait_for_local_https_health(health_url, attempts=48, delay_seconds=10.0):
            raise FilexError(
                "ONLYOFFICE /healthcheck did not become reachable behind the edge; "
                "a cold DocumentServer boot takes minutes — rerun to converge."
            )
        # The health answer is the DocumentServer's own; it does NOT prove the
        # editing lane. The launcher route on the same hostname is the other
        # half (see the module comment): /healthcheck was green on the box
        # while the editor fell back to its banner, because nothing routed
        # /filex-frame/* to the app. Prove it through the edge, loopback,
        # same lane as the health gate — a 404 from the docservice reads as
        # not-ready here, and the next pass retries.
        frame_url = _office_frame_url(self._office_hostname)
        if not _wait_for_local_https_health(frame_url, attempts=24, delay_seconds=5.0):
            raise FilexError(
                "The editor launcher route did not become reachable at "
                f"{frame_url} — the edge has not picked up the frame router; "
                "rerun to converge."
            )
        # The launcher HTML references api.js but does not fetch it — the
        # browser does, through the DocumentServer router's path-scoped rule.
        # Prove that half too: an api.js 404 means the office router lost the
        # editor's own surface (the studio probe measured it as the first
        # DocumentServer path every real editor session fetches).
        assets_url = _office_editor_assets_url(self._office_hostname)
        if not _wait_for_local_https_health(assets_url, attempts=24, delay_seconds=5.0):
            raise FilexError(
                "The DocumentServer editor assets did not become reachable at "
                f"{assets_url} — the office hostname is not serving the editing "
                "surface; rerun to converge."
            )
        # The fourth proof is the one the browser actually needs to boot a
        # canvas: api.js embeds a versioned build token and the editor then
        # fetches AllFonts.js under it. Box-measured: a missing manifest 404s
        # with no banner, no console error, and an editor stuck on its
        # loading placeholder forever — three green proofs and a broken
        # product. This proof reads the live token, so a rebuild that
        # changes it cannot quietly invalidate the promise.
        allfonts_url = _wait_for_office_allfonts(assets_url)
        if allfonts_url is None:
            raise FilexError(
                "The editor font manifest did not become reachable through "
                f"{assets_url} — the DocumentServer is serving an editor that "
                "silently never finishes loading; rerun to converge."
            )
        write_filex_office_jwt(self._state_dir, jwt_secret=_office_jwt_value(self._stack_name))
        return (
            f"ONLYOFFICE sidecar ready: /healthcheck answers at {health_url}; "
            f"editor launcher answers at {frame_url}; "
            f"editor assets answer at {assets_url}; "
            f"editor font manifest answers at {allfonts_url}; "
            f"editor at {_office_editor_url(self._office_hostname)}; "
            "JWT enforced, secret recorded (0600) in the state dir.",
        )

    def _s3(self) -> S3Requester:
        if self._s3_client is None:
            self._s3_client = LoopbackSigV4Client(
                host_header=self._s3_internal_host,
                access_key=self._s3_access_key,
                secret_key=self._s3_secret_key,
            )
        return self._s3_client

    def _ensure_bucket_and_versioning(
        self, *, attempts: int = 12, delay_seconds: float = 5.0
    ) -> tuple[bool, bool, tuple[str, ...]]:
        s3 = self._s3()
        bucket_path = f"/{self._bucket}/"
        notes: list[str] = []
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                status, body = s3.request("HEAD", bucket_path)
                if status == 404:
                    create_status, create_body = s3.request("PUT", bucket_path)
                    if create_status not in {200, 409} and "BucketAlreadyOwnedByYou" not in create_body:
                        raise FilexError(
                            f"Creating FileX bucket '{self._bucket}' failed with HTTP {create_status}: {create_body[:200]}"
                        )
                    notes.append(f"Created FileX storage bucket '{self._bucket}'.")
                elif status >= 500 or status == 403:
                    raise _TransientS3Error(f"HEAD bucket returned HTTP {status}")
                version_status, version_body = s3.request("GET", bucket_path, query="versioning=")
                if "<Status>Enabled" in version_body:
                    return True, True, tuple(notes)
                put_status, put_body = s3.request(
                    "PUT", bucket_path, query="versioning=", body=_VERSIONING_XML.encode("utf-8")
                )
                if put_status != 200:
                    raise FilexError(
                        f"Enabling versioning on FileX bucket '{self._bucket}' failed with HTTP {put_status}: {put_body[:200]}"
                    )
                notes.append(
                    f"Enabled native object versioning on FileX bucket '{self._bucket}'."
                )
                return True, True, tuple(notes)
            except _TransientS3Error as error:
                last_error = error
            if attempt < attempts - 1:
                time.sleep(delay_seconds)
        raise FilexError(
            f"SeaweedFS S3 endpoint (internal host '{self._s3_internal_host}') did not become reachable for bucket provisioning: {last_error}"
        )

    # -- shared folders and gate groups (ADR 0018) --------------------------------

    def _ensure_folder_surfaces(self, admin_session: str | None) -> list[str]:
        """Keep every configured team folder, gate group, and grant in being.

        Drift-only, but no longer blind: every route below was measured on
        the reference box 2026-12-10 against the pinned FileX build (openmerge
        checklist 12–13 closed). The surface is `/api/admin/storages` —
        `/api/admin/folders` is a 404. Folder rename is PATCH {name} (the
        legacy default storage migrates in place, so a pre-rename box keeps
        its bytes and version history); the gate group lives on
        `/api/admin/groups` with membership via
        POST /api/admin/groups/{id}/members {"user_ids":[…]} (idempotent at
        this pin); access is granted through POST /api/files/permissions with
        a storage-URI path (`Shared://`) and a level in
        viewer|editor|owner — the endpoint answers 409 until the storage has
        RBAC enabled, so this lane toggles rbac_enabled first; creates carry
        `mount_path:"/"` (omitting it leaves the row mounted at the empty
        path) and a row whose `last_sync_state` reads `failed` gets the full
        config re-PATCHed plus an armed POST .../sync (measured cure for the
        wrong-backend-creds wedge). A FileX build
        that refuses a write still leaves the pack healthy with one honest
        note; the S3 door itself needs none of this — it exposes every folder
        the account may open as a plain bucket (measured), which is what the
        workspace mount lanes ride.
        """
        if admin_session is None:
            return [
                "FileX shared-folder lane skipped: no admin session (login probe failed)."
            ]
        notes: list[str] = []
        folders = self._shared_folders

        # 1) The folder (storage) surface.
        status, body = self._fx_api("GET", "/api/admin/storages", token=admin_session)
        if status != 200:
            return [
                f"FileX folder lane skipped: /api/admin/storages answered HTTP {status}."
            ]
        storages: dict[str, dict] = {}
        for row in _rows_of(body, ("storages",)):
            if not isinstance(row, dict):
                continue
            name = str(_first_key(row, ("name", "folder_name", "storage_name")) or "")
            if name:
                storages[name.lower()] = row

        def storage_config(prefix: str) -> dict:
            return {
                "bucket": self._bucket,
                "prefix": prefix,
                "endpoint": self._s3_endpoint_url,
                "region": FILEX_S3_REGION,
                "path_style": True,
                "access_key": self._s3_access_key,
                "secret_key": self._s3_secret_key,
            }

        first_folder = folders[0][0]
        granted_groups: dict[str, object] = {}
        for folder, group in folders:
            prefix = (
                FILEX_STORAGE_PREFIX
                if folder == first_folder
                else "shared/" + re.sub(r"[^a-z0-9]+", "-", folder.lower()).strip("-")
            )
            row = storages.get(folder.lower())
            if row is None and folder == first_folder and "files" in storages:
                legacy = storages["files"]
                legacy_id = _first_key(legacy, ("id",))
                renamed = self._fx_api(
                    "PATCH",
                    f"/api/admin/storages/{legacy_id}",
                    token=admin_session,
                    body={"name": folder},
                )
                if renamed[0] == 200:
                    notes.append(
                        f"Renamed the legacy FileX folder 'Files' to '{folder}' "
                        "(data and version history untouched)."
                    )
                    row = {
                        "id": legacy_id,
                        "rbac_enabled": legacy.get("rbac_enabled"),
                        "last_sync_state": legacy.get("last_sync_state"),
                    }
                else:
                    notes.append(
                        f"FileX refused to rename the legacy 'Files' folder to "
                        f"'{folder}' (HTTP {renamed[0]}); rename it in the FileX UI."
                    )
            if row is None:
                created_status, created = self._fx_api(
                    "POST",
                    "/api/admin/storages",
                    token=admin_session,
                    body={
                        "name": folder,
                        "driver": "s3",
                        "mount_path": "/",
                        "config": storage_config(prefix),
                    },
                )
                if created_status in (200, 201, 409):
                    notes.append(f"Created FileX shared folder '{folder}'.")
                    row = created if isinstance(created, dict) else {}
                else:
                    notes.append(
                        f"FileX refused to create shared folder '{folder}' (HTTP {created_status}); "
                        "create it in the FileX UI and rerun."
                    )
                    continue
            storage_id = _first_key(row, ("id",))
            if storage_id is None:
                continue
            if not row.get("rbac_enabled"):
                toggled = self._fx_api(
                    "PATCH",
                    f"/api/admin/storages/{storage_id}",
                    token=admin_session,
                    body={"rbac_enabled": True},
                )
                if toggled[0] not in (200, 204):
                    notes.append(
                        f"FileX folder '{folder}' exists but RBAC stayed off (HTTP {toggled[0]}); "
                        "the gate group has no effect until it is enabled."
                    )
            if str(row.get("last_sync_state") or "") == "failed":
                # A failed sync almost always means the row carries wrong
                # backend credentials (measured: a door-minted key where
                # SeaweedFS expects its generated pair reads sync=failed and
                # the door answers with a misleading InvalidAccessKeyId). The
                # cure is a full-config PATCH plus an armed re-sync.
                repaired = self._fx_api(
                    "PATCH",
                    f"/api/admin/storages/{storage_id}",
                    token=admin_session,
                    body={"config": storage_config(prefix), "mount_path": "/"},
                )
                armed = self._fx_api(
                    "POST",
                    f"/api/admin/storages/{storage_id}/sync",
                    token=admin_session,
                )
                if repaired[0] in (200, 204) and armed[0] in (200, 202):
                    notes.append(
                        f"Re-armed FileX folder '{folder}' (backend config repair)."
                    )
                else:
                    notes.append(
                        f"FileX folder '{folder}' failed its last sync and the repair "
                        f"returned HTTP {repaired[0]}/{armed[0]}."
                    )
            granted_groups[folder] = (storage_id, group)

        if not granted_groups:
            return notes

        # 2) The gate groups (route and member body measured at this pin).
        status, groups_body = self._fx_api("GET", "/api/admin/groups", token=admin_session)
        if status != 200:
            notes.append(
                f"FileX group lane skipped: /api/admin/groups answered HTTP {status}."
            )
            return notes
        group_rows = [row for row in _rows_of(groups_body, ("groups",)) if isinstance(row, dict)]
        admin_row = next(
            (
                row
                for row in _rows_of(
                    self._fx_api("GET", "/api/admin/users", token=admin_session)[1],
                    ("users",),
                )
                if isinstance(row, dict)
                and str(_first_key(row, ("email",)) or "").lower()
                == self._admin_email.lower()
            ),
            None,
        )
        admin_id = str(_first_key(admin_row, ("id", "user_id")) or "") if admin_row else ""

        # 3) The grants table (GET /api/admin/grants; storage-URI paths).
        grant_status, grants_body = self._fx_api("GET", "/api/admin/grants", token=admin_session)
        grant_rows = (
            [row for row in _rows_of(grants_body, ("grants",)) if isinstance(row, dict)]
            if grant_status == 200
            else []
        )
        if grant_status != 200:
            notes.append(
                f"FileX grant lane skipped: /api/admin/grants answered HTTP {grant_status}."
            )

        for folder, (storage_id, group) in granted_groups.items():
            row = next(
                (
                    candidate
                    for candidate in group_rows
                    if str(_first_key(candidate, ("name", "group_name")) or "").lower()
                    == group.lower()
                ),
                None,
            )
            if row is None:
                created_status, _created = self._fx_api(
                    "POST", "/api/admin/groups", token=admin_session, body={"name": group}
                )
                if created_status not in (200, 201, 409):
                    notes.append(
                        f"FileX refused to create group '{group}' (HTTP {created_status}); "
                        "create it in the FileX UI and rerun."
                    )
                    continue
                notes.append(f"Created FileX group '{group}'.")
                refreshed = self._fx_api("GET", "/api/admin/groups", token=admin_session)
                row = next(
                    (
                        candidate
                        for candidate in _rows_of(refreshed[1], ("groups",))
                        if isinstance(candidate, dict)
                        and str(_first_key(candidate, ("name",)) or "").lower() == group.lower()
                    ),
                    None,
                )
                if row is None:
                    continue
            group_id = _first_key(row, ("id", "group_id"))
            if group_id is None:
                continue
            if int(row.get("member_count") or 0) == 0 and admin_id:
                member_id: object = int(admin_id) if admin_id.isdigit() else admin_id
                joined = self._fx_api(
                    "POST",
                    f"/api/admin/groups/{group_id}/members",
                    token=admin_session,
                    body={"user_ids": [member_id]},
                )
                if joined[0] in (200, 201, 204, 409):
                    notes.append(
                        f"Seeded FileX group '{group}' with the deployer admin as member."
                    )
                else:
                    notes.append(
                        f"FileX group '{group}' exists but membership was refused "
                        f"(HTTP {joined[0]}); add the admin in the FileX UI once."
                    )
            if grant_status != 200:
                continue
            has_grant = any(
                str(_first_key(g, ("storage_id",))) == str(storage_id)
                and str(_first_key(g, ("group_id",)) or "") == str(group_id)
                for g in grant_rows
            )
            if has_grant:
                continue
            granted = self._fx_api(
                "POST",
                "/api/files/permissions",
                token=admin_session,
                body={"path": f"{folder}://", "group_id": group_id, "level": "editor"},
            )
            if granted[0] in (200, 201, 409):
                notes.append(f"Granted FileX group '{group}' editor access to '{folder}'.")
            else:
                notes.append(
                    f"FileX refused the group grant on '{folder}' (HTTP {granted[0]}); "
                    "grant it in the FileX UI once."
                )
        return notes

    def _probe_admin_login(self) -> tuple[bool, str | None]:
        payload = json.dumps(
            {"email": self._admin_email, "password": self._admin_password}
        ).encode("utf-8")
        req = urlrequest.Request(
            "https://127.0.0.1/api/auth/login",
            data=payload,
            method="POST",
            headers={
                "Host": self._hostname,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urlrequest.urlopen(req, timeout=20, context=_https_context()) as response:  # noqa: S310
                status = response.status
                body = _json_or_none(response.read())
        except urlerror.HTTPError as exc:
            status = exc.code
            body = None
        except (urlerror.URLError, TimeoutError):
            return False, None, "FileX admin login probe could not reach the service; skipped."
        if status == 200 and isinstance(body, dict) and isinstance(body.get("token"), str):
            return (
                True,
                body["token"],
                "FileX admin login verified with the seeded credentials.",
            )
        if status in {401, 403, 429}:
            return (
                False,
                None,
                "FileX admin credentials differ from the environment seed or the login is rate-limited; stored values own the account.",
            )
        return False, None, f"FileX admin login probe answered HTTP {status}; skipped."

    # -- provisioner service account ------------------------------------------------

    def _ensure_provisioner(
        self, admin_session: str | None
    ) -> tuple[FilexProvisionerState | None, str | None]:
        """Guarantee the wizard's admin-scoped lane token — owned by the main user.

        Workspace boot scripts use this token to materialize each owner's FileX
        account and per-(user, workspace) credentials, so every write carries
        both a person and a machine. /api/admin delegation is
        session-or-admin-scope only, hence the admin scope on this token;
        everything below it (owner accounts, their tokens) is a plain user.
        The pack used to run this automation as the `wizard-provisioner`
        service account; the account is dead (measured on the deployed build:
        an admin-scoped AI token minted for the MAIN user answers every
        /api/admin route the lane calls — the scope, not the bot, was what the
        delegation required). The token now belongs to the person whose email
        bootstrapped the install, the account list shows humans only, and the
        bot's deletion happens in the same pass that proves the replacement
        alive.
        """
        if admin_session is None:
            return (
                load_filex_provisioner(self._state_dir),
                "FileX provisioner step skipped: no admin session (login probe did not verify).",
            )
        existing = load_filex_provisioner(self._state_dir)
        status, users = self._fx_api("GET", "/api/admin/users", token=admin_session)
        if status != 200:
            return (
                existing,
                f"FileX provisioner step skipped: user listing answered HTTP {status}.",
            )
        rows = users if isinstance(users, list) else (users or {}).get("users", [])
        main = _find_user_by_email(rows, self._admin_email)
        if main is None or main.get("id") is None:
            return existing, (
                "FileX lane token step skipped: the admin account "
                f"'{self._admin_email}' is not listed."
            )

        status, tokens_payload = self._fx_api("GET", "/api/admin/ai-tokens", token=admin_session)
        token_rows: list[dict] = []
        if status == 200 and isinstance(tokens_payload, dict):
            token_rows = [r for r in tokens_payload.get("tokens", []) if isinstance(r, dict)]
        mine = [r for r in token_rows if r.get("label") == FILEX_LANE_TOKEN_LABEL]

        if (
            existing is not None
            and existing.username != FILEX_PROVISIONER_USERNAME
            and any(r.get("id") == existing.token_id for r in mine)
        ):
            alive_status, _ = self._fx_api("GET", "/api/auth/s3-keys", token=existing.token)
            if alive_status == 200:
                return existing, self._retire_legacy_provisioner(admin_session, rows, token_rows)

        # State lost, token rotated server-side, or the doc still describing
        # the old bot: label-match every lane-token row away and mint a
        # replacement on the main user. FileX shows the token exactly once,
        # so the state document written here is its durable copy.
        for row in mine:
            row_id = row.get("id")
            if row_id is not None:
                self._fx_api("DELETE", f"/api/admin/ai-tokens/{row_id}", token=admin_session)
        status, minted = self._fx_api(
            "POST",
            "/api/admin/ai-tokens",
            token=admin_session,
            body={
                "label": FILEX_LANE_TOKEN_LABEL,
                "user_id": int(main["id"]),
                # read/write/delete for file attribution flows; admin for the
                # /api/admin delegation the workspace provisioner scripts ride.
                "scopes": "read,write,delete,admin",
                "kind": "user",
            },
        )
        token = minted.get("token") if isinstance(minted, dict) else None
        row = minted.get("row") if isinstance(minted, dict) else None
        # FileX answers 200/201 for the mint (measured live).
        if status not in (200, 201) or not isinstance(token, str) or not isinstance(row, dict):
            return None, f"FileX provisioner token mint failed (HTTP {status}); ~/shared mounts will warn."
        state = FilexProvisionerState(
            format_version=STATE_FORMAT_VERSION,
            username=str(main.get("username") or ""),
            email=self._admin_email,
            password=self._admin_password,
            user_id=int(main["id"]),
            token=token,
            token_id=int(row.get("id", 0) or 0),
        )
        write_filex_provisioner(self._state_dir, state)
        note = (
            f"Provisioned FileX lane token '{FILEX_LANE_TOKEN_LABEL}' owned by the main "
            "user (workspace ~/shared identity automation)."
        )
        retire_note = self._retire_legacy_provisioner(admin_session, rows, token_rows)
        if retire_note:
            note = f"{note} {retire_note}"
        return state, note

    def _retire_legacy_provisioner(
        self, admin_session: str, user_rows: list[object], token_rows: list[dict]
    ) -> str | None:
        """Delete the previous generation's service account and its rows, once.

        The lane-token label changed with ownership, so any row still wearing
        the old label belongs to the bot; the account goes after its tokens
        do. An account that refuses to delete keeps the warning visible —
        the wizard never force-purges what a human may have attached.
        """
        bot = _find_user_by_username(user_rows, FILEX_PROVISIONER_USERNAME)
        stale_token_rows = [
            r for r in token_rows if r.get("label") == FILEX_PROVISIONER_USERNAME
        ]
        if bot is None and not stale_token_rows:
            return None
        for row in stale_token_rows:
            row_id = row.get("id")
            if row_id is not None:
                self._fx_api("DELETE", f"/api/admin/ai-tokens/{row_id}", token=admin_session)
        if bot is None or bot.get("id") is None:
            return "Deleted the legacy FileX service account's token rows."
        status, _body = self._fx_api(
            "DELETE", f"/api/admin/users/{bot['id']}", token=admin_session
        )
        if status in (200, 204):
            return (
                f"Deleted the legacy FileX service account '{FILEX_PROVISIONER_USERNAME}' "
                "(its lane now rides the main user's token)."
            )
        return (
            f"WARNING: legacy FileX account '{FILEX_PROVISIONER_USERNAME}' could not be "
            f"deleted (HTTP {status})."
        )

    def _fx_api(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: dict | None = None,
    ) -> tuple[int | None, object]:
        """One FileX API call through the loopback edge (no host route into the overlay)."""
        headers = {"Host": self._hostname, "Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urlrequest.Request(f"https://127.0.0.1{path}", data=data, method=method, headers=headers)
        try:
            with urlrequest.urlopen(req, timeout=20, context=_https_context()) as response:  # noqa: S310
                return response.status, _json_or_none(response.read())
        except urlerror.HTTPError as exc:
            return exc.code, _json_or_none(exc.read())
        except (urlerror.URLError, TimeoutError):
            return None, None

    # -- compose application ----------------------------------------------------

    def _find_compose_locator(self) -> _ComposeLocator | None:
        if self._applied_locator is not None:
            return self._applied_locator
        try:
            projects = self._client.list_projects()
        except DokployApiError as error:
            raise FilexError(str(error)) from error
        for project in projects:
            if project.name != self._stack_name:
                continue
            environment = _pick_environment(project)
            if environment is None:
                continue
            for compose in environment.composes:
                if compose.name == self._compose_name:
                    locator = _ComposeLocator(
                        project_id=project.project_id,
                        environment_id=environment.environment_id,
                        compose_id=compose.compose_id,
                    )
                    self._applied_locator = locator
                    return locator
        return None

    def _federated_oidc_values(self) -> Mapping[str, str]:
        """The Casdoor OIDC env block, re-reading state when needed."""
        # Box-measured roster pass (ADR 0020): re-read the seed document on
        # EVERY render and let it win — the old empty-check missed the
        # already-seeded box whose snapshot carries OTHER surfaces' rows,
        # silently rendering a newly federated pack without the door.
        from dokploy_wizard.casdoor.clients import federated_surface_values

        self._oidc_env = (
            federated_surface_values(
                    self._state_dir,
                    casdoor_planned=self._casdoor_hostname != "",
                    casdoor_hostname=self._casdoor_hostname,
                    root_domain="",
                    enabled_packs=("filex",),
                    filex_hostname=self._hostname,
                    front_door=self._casdoor_front_door,
            )
            or self._oidc_env
        )
        return self._oidc_env

    def _ensure_compose_applied(self) -> _ComposeLocator:
        if self._applied_locator is not None and self._created_in_process:
            return self._applied_locator
        compose_file = _render_compose_file(
            stack_name=self._stack_name,
            hostname=self._hostname,
            office_hostname=self._office_hostname,
            admin_email=self._admin_email,
            admin_password=self._admin_password,
            s3_endpoint_url=self._s3_endpoint_url,
            bucket=self._bucket,
            s3_access_key=self._s3_access_key,
            s3_secret_key=self._s3_secret_key,
            secret_key_secret_ref=self._secret_key_secret_ref,
            oidc_values=self._federated_oidc_values(),
            acme_staging=self._acme_staging,
        )
        try:
            if self._applied_locator is not None:
                current_locator = self._applied_locator
                result = apply_compose_noop_guard(
                    rendered_compose=compose_file,
                    service_key=self._compose_name,
                    state_dir=self._state_dir,
                    client=self._client,
                    locator=current_locator,
                    compose_id=current_locator.compose_id,
                    title="dokploy-wizard filex reconcile",
                    description="Update FileX compose app",
                    verify_current=self._verify_current_application,
                    locator_factory=lambda compose_id: _ComposeLocator(
                        project_id=current_locator.project_id,
                        environment_id=current_locator.environment_id,
                        compose_id=compose_id,
                    ),
                )
                self._created_in_process = result.status == "applied"
                self._applied_locator = result.locator
                return self._applied_locator
            projects = self._client.list_projects()
            for project in projects:
                if project.name != self._stack_name:
                    continue
                environment = _pick_environment(project)
                if environment is None:
                    break
                for compose in environment.composes:
                    if compose.name == self._compose_name:
                        locator = _ComposeLocator(
                            project_id=project.project_id,
                            environment_id=environment.environment_id,
                            compose_id=compose.compose_id,
                        )
                        result = apply_compose_noop_guard(
                            rendered_compose=compose_file,
                            service_key=self._compose_name,
                            state_dir=self._state_dir,
                            client=self._client,
                            locator=locator,
                            compose_id=compose.compose_id,
                            title="dokploy-wizard filex reconcile",
                            description="Update FileX compose app",
                            verify_current=self._verify_current_application,
                            locator_factory=lambda compose_id: _ComposeLocator(
                                project_id=project.project_id,
                                environment_id=environment.environment_id,
                                compose_id=compose_id,
                            ),
                        )
                        self._created_in_process = result.status == "applied"
                        self._applied_locator = result.locator
                        return result.locator
                created = self._client.create_compose(
                    name=self._compose_name,
                    environment_id=environment.environment_id,
                    compose_file="services: {}\n",
                    app_name=self._compose_name,
                )
                apply_rendered_compose_to_existing(
                    client=self._client,
                    compose_id=created.compose_id,
                    rendered_compose=compose_file,
                )
                self._client.deploy_compose(
                    compose_id=created.compose_id,
                    title="dokploy-wizard filex reconcile",
                    description="Create FileX compose app",
                )
                locator = _ComposeLocator(
                    project_id=project.project_id,
                    environment_id=environment.environment_id,
                    compose_id=created.compose_id,
                )
                persist_compose_artifact_hash(
                    state_dir=self._state_dir,
                    service_key=self._compose_name,
                    rendered_compose=compose_file,
                )
                self._applied_locator = locator
                self._created_in_process = True
                return locator
            created_project = self._client.create_project(
                name=self._stack_name,
                description="Managed by dokploy-wizard",
                env=None,
            )
            created_compose = self._client.create_compose(
                name=self._compose_name,
                environment_id=created_project.environment_id,
                compose_file="services: {}\n",
                app_name=self._compose_name,
            )
            apply_rendered_compose_to_existing(
                client=self._client,
                compose_id=created_compose.compose_id,
                rendered_compose=compose_file,
            )
            self._client.deploy_compose(
                compose_id=created_compose.compose_id,
                title="dokploy-wizard filex reconcile",
                description="Create FileX compose app",
            )
        except DokployApiError as error:
            raise FilexError(str(error)) from error
        locator = _ComposeLocator(
            project_id=created_project.project_id,
            environment_id=created_project.environment_id,
            compose_id=created_compose.compose_id,
        )
        persist_compose_artifact_hash(
            state_dir=self._state_dir,
            service_key=self._compose_name,
            rendered_compose=compose_file,
        )
        self._created_in_process = True
        self._applied_locator = locator
        return locator

    def _verify_current_application(self) -> ServiceVerificationResult:
        try:
            bootstrap_state, bootstrap_notes = self.ensure_application_ready(
                secret_key_secret_ref=self._secret_key_secret_ref,
            )
        except FilexError as error:
            return ServiceVerificationResult(
                service_name=self._compose_name,
                tier="app",
                status="fail",
                detail=str(error),
            )
        # Side effects done, narration owed: hold the notes for the next
        # note-keeping call (see `_take_deferred_bootstrap_notes`).
        self._deferred_bootstrap_notes.extend(bootstrap_notes)
        if not bootstrap_state.bucket_ready or not bootstrap_state.versioning_enabled:
            return ServiceVerificationResult(
                service_name=self._compose_name,
                tier="app",
                status="fail",
                detail="FileX bucket or bucket versioning is not ready.",
            )
        return ServiceVerificationResult(
            service_name=self._compose_name,
            tier="app",
            status="pass",
            detail="FileX runtime checks passed.",
        )

    def _verify_current_service(self) -> ServiceVerificationResult:
        filex_up = _docker_container_is_up(self._compose_name)
        office_up = _docker_container_is_up(_office_service_name(self._stack_name))
        down = [
            name
            for name, is_up in ((self._compose_name, filex_up),)
            if not is_up
        ] + (
            [_office_service_name(self._stack_name)]
            if not office_up
            else []
        )
        return ServiceVerificationResult(
            service_name=self._compose_name,
            tier="app",
            status="pass" if not down else "fail",
            detail=(
                "FileX and the ONLYOFFICE sidecar containers are up."
                if not down
                else f"FileX compose containers not up: {', '.join(down)}.",
            ),
            evidence_command=["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"],
        )


class _TransientS3Error(RuntimeError):
    """SeaweedFS S3 route not ready yet; bucket provisioning retries."""


def _resource_id(compose_id: str, kind: str) -> str:
    return f"dokploy-compose:{compose_id}:{kind}"


def _parse_resource_id(resource_id: str, kind: str) -> str | None:
    prefix = "dokploy-compose:"
    suffix = f":{kind}"
    if not resource_id.startswith(prefix) or not resource_id.endswith(suffix):
        return None
    compose_id = resource_id.removeprefix(prefix).removesuffix(suffix)
    return compose_id or None


def _rows_of(body: object, list_keys: tuple[str, ...]) -> list[object]:
    """Normalize a FileX collection response to rows (list, or {key: rows}).

    The API returns bare arrays on some routes and wrapped objects on others
    (measured: /api/admin/users is an array; /api/admin/groups answers
    {"groups": []}) — the lane must not care which shape a route picked.
    """
    if isinstance(body, list):
        return list(body)
    if isinstance(body, dict):
        for key in list_keys:
            value = body.get(key)
            if isinstance(value, list):
                return list(value)
    return []


def _first_key(row: Mapping[str, object], keys: tuple[str, ...]) -> object:
    """First present, non-None value among candidate field names."""
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return None


def _pick_environment(project: DokployProjectSummary) -> DokployEnvironmentSummary | None:
    if not project.environments:
        return None
    for environment in project.environments:
        if environment.is_default:
            return environment
    return project.environments[0]


def _service_name(stack_name: str) -> str:
    return f"{stack_name}-filex"


def _data_name(stack_name: str) -> str:
    return f"{stack_name}-filex-data"


def _secret_key_secret_ref(stack_name: str) -> str:
    return f"{stack_name}-filex-secret-key"


def _secret_key_value(stack_name: str, secret_key_secret_ref: str) -> str:
    material = f"dokploy-wizard:filex:{stack_name}:{secret_key_secret_ref}"
    return sha256(material.encode("utf-8")).hexdigest()


def _health_url(hostname: str) -> str:
    return f"https://{hostname}/healthz"


def _office_service_name(stack_name: str) -> str:
    return f"{stack_name}-filex-office"


def _office_volume_name(stack_name: str, kind: str) -> str:
    return f"{stack_name}-filex-office-{kind}"


def _office_jwt_secret_ref(stack_name: str) -> str:
    return f"{stack_name}-filex-onlyoffice-jwt-secret"


def _office_jwt_value(stack_name: str) -> str:
    # Deterministic like the FILEX_SECRET_KEY derivation: the same stack always
    # lands on the same secret, so a lost state dir never orphans running
    # editor sessions from their key. The value is additionally persisted to
    # the state dir (mode 0600) for operator visibility and rotation records.
    material = f"dokploy-wizard:filex-office:{stack_name}:{_office_jwt_secret_ref(stack_name)}"
    return sha256(material.encode("utf-8")).hexdigest()


def _office_health_url(hostname: str) -> str:
    return f"https://{hostname}/healthcheck"


def _office_editor_url(hostname: str) -> str:
    return f"https://{hostname}"


def _office_frame_url(hostname: str) -> str:
    return f"https://{hostname}{_OFFICE_FRAME_PATH}/editor"


def _office_editor_assets_url(hostname: str) -> str:
    return f"https://{hostname}/web-apps/apps/api/documents/api.js"


def _office_ds_rule(hostname: str) -> str:
    paths = " || ".join(f"PathPrefix(`{path}`)" for path in _OFFICE_DS_PATHS)
    return f"Host(`{hostname}`) && ({paths})"


_OFFICE_BUILD_TOKEN_RE = re.compile(r"(\d+\.\d+\.\d+-[0-9a-f]{16,})")


def _office_allfonts_url(assets_url: str, api_js_body: str) -> str | None:
    """The browser's AllFonts.js URL, derived — never guessed.

    api.js embeds the versioned asset root (box-measured: ``9.4.0-<32 hex>``)
    and that token is VOLATILE — rebuilding the sidecar changed it once, and
    running the font generator reloaded nginx and changed it again (three
    distinct tokens observed in one day). It must be parsed from the live
    api.js the launcher itself is loading, and the manifest only exists when
    GENERATE_FONTS=true let the entrypoint generate it at boot.
    """
    match = _OFFICE_BUILD_TOKEN_RE.search(api_js_body)
    if match is None:
        return None
    origin = parse.urlsplit(assets_url)
    return f"https://{origin.netloc}/{match.group(1)}/sdkjs/common/AllFonts.js"


def _render_compose_file(
    *,
    stack_name: str,
    hostname: str,
    office_hostname: str,
    admin_email: str,
    admin_password: str,
    s3_endpoint_url: str,
    bucket: str,
    s3_access_key: str,
    s3_secret_key: str,
    secret_key_secret_ref: str,
    oidc_values: Mapping[str, str] | None = None,
    acme_staging: bool = False,
) -> RenderedCompose:
    service_name = _service_name(stack_name)
    data_name = _data_name(stack_name)
    health_url = _health_url(hostname)
    office_name = _office_service_name(stack_name)
    office_jwt = _office_jwt_value(stack_name)
    password_env = "FILEX_ADMIN_PASSWORD"
    secret_key_env = "FILEX_SECRET_KEY"
    s3_access_env = "FILEX_DEFAULT_STORAGE_S3_ACCESS_KEY"
    s3_secret_env = "FILEX_DEFAULT_STORAGE_S3_SECRET_KEY"
    office_jwt_env = "FILEX_ONLYOFFICE_JWT"
    secret_key_value = _secret_key_value(stack_name, secret_key_secret_ref)
    # ADR 0020 rung F part 3: the Casdoor OIDC flip (see the literals in
    # casdoor/clients.py for why each value is what it is). Deferred import:
    # casdoor/clients reaches the state package, which imports this module's
    # surface back through the planner tail.
    from dokploy_wizard.casdoor.clients import (
        FILEX_OIDC_ENV_ORDER,
        FILEX_OIDC_PLACEHOLDER_NAMES,
        FILEX_OIDC_SENSITIVE_KEYS,
    )

    oidc = oidc_values or {}
    oidc_lines: list[str] = []
    oidc_specs: list[DokployEnvSpec] = []
    for key in FILEX_OIDC_ENV_ORDER:
        value = oidc.get(key, "")
        if value == "":
            continue
        if key in FILEX_OIDC_SENSITIVE_KEYS:
            placeholder = FILEX_OIDC_PLACEHOLDER_NAMES[key]
            oidc_lines.append(f'      {placeholder}: "{_required_placeholder(placeholder)}"\n')
            oidc_specs.append(
                _filex_env_spec(
                    name=placeholder,
                    value=value,
                    target_services=(service_name,),
                    source=f"casdoor-client-{key.lower()}",
                )
            )
        else:
            oidc_lines.append(f"      {key}: {_yaml_quote(value)}\n")
    compose_file = (
        "services:\n"
        f"  {service_name}:\n"
        f"    image: {_DEFAULT_FILEX_IMAGE}\n"
        "    restart: unless-stopped\n"
        "    environment:\n"
        f"      FILEX_PUBLIC_URL: {_yaml_quote(f'https://{hostname}')}\n"
        f"      FILEX_ADMIN_EMAIL: {_yaml_quote(admin_email)}\n"
        f"      {password_env}: \"{_required_placeholder(password_env)}\"\n"
        f"      {secret_key_env}: \"{_required_placeholder(secret_key_env)}\"\n"
        "      FILEX_TRUSTED_PROXIES: auto\n"
        "      FILEX_DEFAULT_STORAGE_DRIVER: s3\n"
        '      FILEX_DEFAULT_STORAGE_NAME: "Shared"\n'
        f"      FILEX_DEFAULT_STORAGE_S3_BUCKET: {_yaml_quote(bucket)}\n"
        f"      FILEX_DEFAULT_STORAGE_S3_PREFIX: {_yaml_quote(FILEX_STORAGE_PREFIX)}\n"
        f"      FILEX_DEFAULT_STORAGE_S3_ENDPOINT: {_yaml_quote(s3_endpoint_url)}\n"
        f"      FILEX_DEFAULT_STORAGE_S3_REGION: {_yaml_quote(FILEX_S3_REGION)}\n"
        f"      {s3_access_env}: \"{_required_placeholder(s3_access_env)}\"\n"
        f"      {s3_secret_env}: \"{_required_placeholder(s3_secret_env)}\"\n"
        "      FILEX_DEFAULT_STORAGE_S3_PATH_STYLE: \"true\"\n"
        "      FILEX_VERSIONS_ON_OVERWRITE: '1'\n"
        "      FILEX_TRASH_RETENTION_DAYS: '30'\n"
        # The editing contract, three addresses and one secret: the browser
        # loads the editor from the sidecar's own hostname (FileX refuses a
        # frame on its own origin — measured config guard), DocumentServer
        # reaches FileX over the compose network (private-IP allowance below
        # is what makes that callback possible), and every hop between them
        # carries the JWT.
        f"      FILEX_ONLYOFFICE_URL: {_yaml_quote(_office_editor_url(office_hostname))}\n"
        f"      FILEX_ONLYOFFICE_FRAME_ORIGIN: {_yaml_quote(f'https://{office_hostname}')}\n"
        f"      FILEX_ONLYOFFICE_CALLBACK_URL: "
        f"{_yaml_quote(f'http://{service_name}:{_DEFAULT_FILEX_PORT}')}\n"
        f"      {office_jwt_env}: \"{_required_placeholder(office_jwt_env)}\"\n"
        + "".join(oidc_lines)
        + "    labels:\n"
        '      traefik.enable: "true"\n'
        # The router→service pair is bound EXPLICITLY on both routers: with
        # two routers on this container, the docker provider refuses to
        # auto-link either one (box-measured: both routers were dropped with
        # "cannot be linked automatically with multiple Services" and the
        # app hostname went dark until the binding labels were added).
        f'      traefik.http.routers.{service_name}.entrypoints: "websecure"\n'
        f'      traefik.http.routers.{service_name}.service: "{service_name}"\n'
        f'      traefik.http.routers.{service_name}.rule: "Host(`{hostname}`)"\n'
        f'      traefik.http.routers.{service_name}.middlewares: "{service_name}-forwarded-https"\n'
        f'      traefik.http.routers.{service_name}.tls: "true"\n'
        f'      traefik.http.routers.{service_name}.tls.certresolver: letsencrypt\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Proto: "https"\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Host: "{hostname}"\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Port: "443"\n'
        f'      traefik.http.services.{service_name}.loadbalancer.server.port: "{_DEFAULT_FILEX_PORT}"\n'
        # The office hostname is shared by two services on purpose (see the
        # module comment): the editor launcher route goes back to THIS
        # service; the DocumentServer keeps the editing paths in its
        # path-scoped router below (the two rule sets are disjoint — the
        # explicit priority is a belt-and-braces guard so a future prefix
        # tweak can never quietly hand /filex-frame to the docservice).
        f'      traefik.http.routers.{service_name}-office-frame.entrypoints: "websecure"\n'
        f'      traefik.http.routers.{service_name}-office-frame.service: '
        f'"{service_name}-office-frame"\n'
        f'      traefik.http.routers.{service_name}-office-frame.rule: '
        f'"Host(`{office_hostname}`) && PathPrefix(`{_OFFICE_FRAME_PATH}`)"\n'
        f'      traefik.http.routers.{service_name}-office-frame.priority: "200"\n'
        f'      traefik.http.routers.{service_name}-office-frame.tls: "true"\n'
        f'      traefik.http.routers.{service_name}-office-frame.tls.certresolver: letsencrypt\n'
        f'      traefik.http.routers.{service_name}-office-frame.middlewares: '
        f'"{service_name}-office-frame-forwarded-https"\n'
        f'      traefik.http.middlewares.{service_name}-office-frame-forwarded-https.headers.'
        'customrequestheaders.X-Forwarded-Proto: "https"\n'
        f'      traefik.http.middlewares.{service_name}-office-frame-forwarded-https.headers.'
        f'customrequestheaders.X-Forwarded-Host: "{office_hostname}"\n'
        f'      traefik.http.middlewares.{service_name}-office-frame-forwarded-https.headers.'
        'customrequestheaders.X-Forwarded-Port: "443"\n'
        f'      traefik.http.services.{service_name}-office-frame.loadbalancer.server.port: '
        f'"{_DEFAULT_FILEX_PORT}"\n'
        "    volumes:\n"
        f"      - {data_name}:{_DEFAULT_FILEX_DATA_ROOT}\n"
        + (
            # ADR 0029 cutover trust: the env-managed OIDC provider discovers
            # its issuer AT STARTUP; on the staging chain that fetch fails
            # x509 and FileX degrades SILENTLY ("oidc: SSO disabled until
            # restart" — the login page reverts to the password form with
            # every env var still set, box-measured). The bundle overlays
            # the store file this static musl/Go binary already reads — the
            # headscale lane, same shape.
            f"      - {STAGING_CA_BUNDLE_HOST_PATH}:{STAGING_CA_BUNDLE_STORE_OVERRIDE}:ro\n"
            if acme_staging
            else ""
        ) +
        "    expose:\n"
        f"      - '{_DEFAULT_FILEX_PORT}'\n"
        "    networks:\n"
        "      - default\n"
        "      - dokploy-network\n"
        "      - shared\n"
        f"  {office_name}:\n"
        f"    image: {_DEFAULT_OFFICE_IMAGE}\n"
        "    restart: unless-stopped\n"
        "    environment:\n"
        '      JWT_ENABLED: "true"\n'
        f"      JWT_SECRET: \"{_required_placeholder(office_jwt_env)}\"\n"
        '      ALLOW_PRIVATE_IP_ADDRESS: "true"\n'
        '      WELCOME_PAGE_ENABLED: "false"\n'
        # Font generation ON, deliberately: the entrypoint (measured at
        # /app/ds/run-document-server.sh:837) only runs
        # documentserver-generate-allfonts.sh when GENERATE_FONTS=true, and
        # the browser fetches the generated AllFonts.js on EVERY editor
        # boot. With "false" the file simply does not exist: its 404 raises
        # no banner, and the ONLYOFFICE canvas sits on its loading
        # placeholder forever (box-measured — the exact stuck-editor the
        # operator reported). The old "false" was a boot-speed shortcut that
        # broke the one feature the sidecar exists for.
        '      GENERATE_FONTS: "true"\n'
        "    labels:\n"
        '      traefik.enable: "true"\n'
        f'      traefik.http.routers.{office_name}.entrypoints: "websecure"\n'
        f'      traefik.http.routers.{office_name}.rule: '
        f'"{_office_ds_rule(office_hostname)}"\n'
        f'      traefik.http.routers.{office_name}.tls: "true"\n'
        f'      traefik.http.routers.{office_name}.tls.certresolver: letsencrypt\n'
        # Its own hostname, its own certificate route, root-mounted: no
        # prefix middleware, no stripprefix, no X-Forwarded-Prefix — the
        # sidecar and the app are separate origins by measured necessity
        # (FileX's frame-origin guard).
        f'      traefik.http.routers.{office_name}.middlewares: '
        f'"{office_name}-forwarded-https"\n'
        f'      traefik.http.middlewares.{office_name}-forwarded-https.headers.'
        'customrequestheaders.X-Forwarded-Proto: "https"\n'
        f'      traefik.http.middlewares.{office_name}-forwarded-https.headers.'
        f'customrequestheaders.X-Forwarded-Host: "{office_hostname}"\n'
        f'      traefik.http.middlewares.{office_name}-forwarded-https.headers.'
        'customrequestheaders.X-Forwarded-Port: "443"\n'
        f'      traefik.http.services.{office_name}.loadbalancer.server.port: '
        f'"{_DEFAULT_OFFICE_PORT}"\n'
        "    volumes:\n"
        + "".join(
            f"      - {_office_volume_name(stack_name, kind)}:{mount}\n"
            for kind, mount in _OFFICE_VOLUME_MOUNTS
        )
        + "    expose:\n"
        f"      - '{_DEFAULT_OFFICE_PORT}'\n"
        "    networks:\n"
        "      - default\n"
        "      - dokploy-network\n"
        "volumes:\n"
        f"  {data_name}:\n"
        + "".join(
            f"  {_office_volume_name(stack_name, kind)}:\n"
            for kind, _mount in _OFFICE_VOLUME_MOUNTS
        )
        +
        "networks:\n"
        "  dokploy-network:\n"
        "    external: true\n"
        # The shared overlay is created by the shared-core compose; attached
        # here (external) so Coder workspaces reach the app and its S3 door at
        # http://{stack}-filex:{port} — the ~/shared mount rides that door.
        "  shared:\n"
        "    external: true\n"
        f"    name: {stack_name}-shared\n"
        f"# Managed health endpoint: {health_url}\n"
    )
    return RenderedCompose(
        compose_file=compose_file,
        env_specs=(
            _filex_env_spec(
                name=password_env,
                value=admin_password,
                target_services=(service_name,),
                source="filex-admin-password",
            ),
            _filex_env_spec(
                name=secret_key_env,
                value=secret_key_value,
                target_services=(service_name,),
                source="filex-secret-key",
            ),
            _filex_env_spec(
                name=s3_access_env,
                value=s3_access_key,
                target_services=(service_name,),
                source="filex-s3-access-key",
            ),
            _filex_env_spec(
                name=s3_secret_env,
                value=s3_secret_key,
                target_services=(service_name,),
                source="filex-s3-secret-key",
            ),
            # ONE variable, BOTH containers: compose interpolation resolves the
            # same ${FILEX_ONLYOFFICE_JWT} on the FileX side (signs editor
            # configs and callbacks) and on the DocumentServer side (the
            # entrypoint writes it into local.json every boot — measured).
            _filex_env_spec(
                name=office_jwt_env,
                value=office_jwt,
                target_services=(service_name, office_name),
                source="filex-onlyoffice-jwt",
            ),
            *oidc_specs,
        ),
    )


def _filex_env_spec(
    *, name: str, value: str, target_services: tuple[str, ...], source: str
) -> DokployEnvSpec:
    return DokployEnvSpec(
        variable=DokployEnvVar(name=name, value=value, sensitive=True, source=source),
        owner="filex",
        target_services=target_services,
        placeholder=_required_placeholder(name),
        required=True,
    )


def _required_placeholder(name: str) -> str:
    return f"${{{name}:?{name} is required}}"


def _yaml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _find_user_by_username(payload: object, username: str) -> dict | None:
    rows: list = []
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for key in ("users", "data", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                rows = value
                break
    for row in rows:
        if isinstance(row, dict) and row.get("username") == username:
            return row
    return None


def _find_user_by_email(payload: object, email: str) -> dict | None:
    rows: list = []
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for key in ("users", "data", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                rows = value
                break
    for row in rows:
        if isinstance(row, dict) and str(row.get("email") or "").lower() == email.lower():
            return row
    return None


def _json_or_none(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8", "ignore"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _https_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _local_https_health_check(url: str) -> bool:
    parsed = parse.urlsplit(url)
    if not parsed.hostname:
        return False
    request_path = parsed.path or "/"
    if parsed.query:
        request_path = f"{request_path}?{parsed.query}"
    req = urlrequest.Request(
        f"https://127.0.0.1{request_path}",
        headers={"Host": parsed.hostname},
        method="GET",
    )
    try:
        with urlrequest.urlopen(req, timeout=15, context=_https_context()):  # noqa: S310
            return True
    except urlerror.HTTPError:
        return False
    except (urlerror.URLError, TimeoutError):
        return False


def _local_https_body(url: str) -> str | None:
    """Body of a loopback-edge GET, or None when anything says no."""
    parsed = parse.urlsplit(url)
    if not parsed.hostname:
        return None
    request_path = parsed.path or "/"
    if parsed.query:
        request_path = f"{request_path}?{parsed.query}"
    req = urlrequest.Request(
        f"https://127.0.0.1{request_path}",
        headers={"Host": parsed.hostname},
        method="GET",
    )
    try:
        with urlrequest.urlopen(req, timeout=15, context=_https_context()) as response:  # noqa: S310
            return str(response.read().decode("utf-8", "replace"))
    except (urlerror.HTTPError, urlerror.URLError, TimeoutError):
        return None


def _wait_for_office_allfonts(
    assets_url: str, *, attempts: int = 24, delay_seconds: float = 5.0
) -> str | None:
    """Prove the editor's font manifest serves; return its exact URL.

    The fourth sidecar proof, and the only one that catches the stuck-canvas
    failure the operator reported: a browser boots ONLYOFFICE by loading
    api.js, then fetching the versioned AllFonts.js it embeds. A missing
    manifest (GENERATE_FONTS=false) 404s silently — the editor never renders
    and nothing anywhere errors. Returns the proven URL so the readiness
    note can cite the token actually served.
    """
    for attempt in range(attempts):
        body = _local_https_body(assets_url)
        if body is not None:
            url = _office_allfonts_url(assets_url, body)
            if url is not None and _local_https_health_check(url):
                return url
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    return None


def _wait_for_local_https_health(
    url: str, *, attempts: int = 12, delay_seconds: float = 5.0
) -> bool:
    for attempt in range(attempts):
        if _local_https_health_check(url):
            return True
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    return False


def _wait_for_container_up(
    service_name: str, *, attempts: int = 72, delay_seconds: float = 5.0
) -> bool:
    """Cold-install gate: a fresh box pulls the pack image DURING this phase.

    Dokploy's deploy is async and the health edge only answers once the task
    is scheduled and traefik noticed — measured on a true-zero proof, the
    60-second health budget lost that race. The container-up loop is the
    honest long wait (six minutes of pulls); the health check keeps its
    short budget for what it actually covers: the process inside coming to
    life and the edge catching up.
    """
    for attempt in range(attempts):
        if _docker_container_is_up(service_name):
            return True
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    return False


def _docker_container_is_up(service_name: str) -> bool:
    # Exact compose-service-label match, not a name substring: the FileX
    # service '{stack}-filex' is a substring of the sidecar's
    # '{stack}-filex-office', so a loose match would let either container
    # answer for the other. Same label identity the Gitea CLI lanes use.
    try:
        result = subprocess.run(
            [
                "docker",
                "ps",
                "--filter",
                f"label=com.docker.compose.service={service_name}",
                "--format",
                "{{.Status}}",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return False
    if result.returncode != 0:
        return False
    for status in result.stdout.splitlines():
        if status.startswith("Up "):
            return True
    return False


__all__ = ["DokployFilexBackend", "LoopbackSigV4Client"]
