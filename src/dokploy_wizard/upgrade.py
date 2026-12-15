"""Stack upgrade drift reporting and gated image-pin application (LiteLLM, Casdoor).

The `upgrade` command answers two questions and takes one gated action:

- ``--check`` compares every wizard-managed service's *running* image digest
  (from ``docker service``/``docker image`` inspection on the host) against the
  registry's current digest for the same tag, and reports the newest LiteLLM
  stable and Casdoor release tags. Floating ``:latest`` labels lie, so digests
  are the only truth.
- Apply writes an operator-approved tag bump into the state-backed
  ``litellm-image-pin.json`` (``--litellm``) or ``casdoor-image-pin.json``
  (``--casdoor``, ADR 0020) document, clears the shared-core compose artifact
  hash so the next pass is forced to redeploy, and reruns the modify flow.
- Rollback is the inverse operator action: write the previous tag back (or
  re-run ``upgrade --litellm/--casdoor <previous>``) and let modify redeploy.
  The pre-apply snapshot (state copy + shared-core ``pg_dumpall``) bounds the
  blast radius of either direction — the dump is cluster-wide, which is
  exactly why the Casdoor database needs no dump lane of its own.
"""

from __future__ import annotations

import gzip
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence
from urllib import error, parse, request

from dokploy_wizard.dokploy.shared_core import (
    DEFAULT_CASDOOR_IMAGE,
    DEFAULT_CASDOOR_IMAGE_TAG,
    DEFAULT_LITELLM_IMAGE,
    DEFAULT_LITELLM_IMAGE_TAG,
    _shared_core_generated_secret,
)
from dokploy_wizard.image_pins import (
    PinTarget,
    default_targets,
    describe_pins,
    refresh_pins,
)
from dokploy_wizard.state.models import (
    STATE_FORMAT_VERSION,
    AppliedStateCheckpoint,
    CasdoorImagePin,
    DesiredState,
    ImagePins,
    LiteLLMImagePin,
)
from dokploy_wizard.state.store import (
    load_casdoor_image_pin,
    load_image_pins,
    load_litellm_image_pin,
    load_state_dir,
    write_applied_checkpoint,
    write_casdoor_image_pin,
    write_image_pins,
    write_litellm_image_pin,
)

SNAPSHOTS_DIR_NAME = "snapshots"
_LITELLM_STABLE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:[.-](.+))?-stable$")
# Casdoor release tags are plain semver (v4.35.0), measured from the registry
# tag list; no -stable channel suffix exists on that image.
_CASDOOR_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:[.-](.+))?$")
_MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
    )
)
_REGISTRY_TAG_PAGE_LIMIT = 20
_REGISTRY_TAG_PAGE_SIZE = 1000
_POSTGRES_DUMP_TIMEOUT_SECONDS = 300
_EXEC_TIMEOUT_SECONDS = 60


class UpgradeError(RuntimeError):
    """Raised when an upgrade apply cannot proceed (gates, registry, confirmation)."""


@dataclass(frozen=True)
class ImageRef:
    """Parsed ``repository:tag[@digest]`` reference."""

    registry: str
    repository: str
    tag: str | None
    digest: str | None

    @property
    def tag_ref(self) -> str:
        if self.tag is None:
            return f"{self.registry}/{self.repository}"
        return f"{self.registry}/{self.repository}:{self.tag}"


def parse_image_ref(raw: str) -> ImageRef | None:
    """Parse a Docker image reference into registry/repository/tag/digest parts."""

    text = raw.strip()
    if text == "":
        return None
    digest: str | None = None
    if "@" in text:
        text, _, digest_part = text.rpartition("@")
        digest = digest_part if digest_part.startswith("sha256:") else None
    tag: str | None = None
    # A colon separates a tag only in the last path segment; a colon in an
    # earlier segment is a registry port (localhost:5000/foo/bar).
    if ":" in text.rsplit("/", 1)[-1]:
        text, _, tag_part = text.rpartition(":")
        tag = tag_part or None
    registry = "registry-1.docker.io"
    repository = text
    if "/" in text:
        first_segment, _, remainder = text.partition("/")
        if "." in first_segment or ":" in first_segment:
            registry = first_segment
            repository = remainder
    if registry == "docker.io":
        registry = "registry-1.docker.io"
    # Docker Hub single-segment names are library images.
    if registry == "registry-1.docker.io" and "/" not in repository:
        repository = f"library/{repository}"
    return ImageRef(registry=registry, repository=repository, tag=tag, digest=digest)


def stable_tag_sort_key(
    tag: str,
) -> tuple[int, int, int, int, tuple[tuple[int, int, str], ...]] | None:
    """Ascending sort key for ``-stable`` tags: newest compares largest.

    A plain ``vX.Y.Z-stable`` outranks every qualifier variant of the same
    version (release candidates are older by definition), and qualifier
    segments compare numerically, so ``rc.10`` sits above ``rc.2``.
    """

    match = _LITELLM_STABLE_TAG_RE.match(tag)
    if match is None:
        return None
    major, minor, patch, suffix = match.groups()
    if suffix is None:
        return (int(major), int(minor), int(patch), 1, ())
    parts = tuple(
        (1, int(part), "") if part.isdigit() else (0, 0, part)
        for part in re.split(r"[.\-]", suffix)
    )
    return (int(major), int(minor), int(patch), 0, parts)


class ImageRegistry(Protocol):
    def manifest_digest(self, ref: ImageRef) -> str | None: ...

    def list_tags(self, ref: ImageRef) -> tuple[str, ...] | None: ...


class HttpImageRegistry:
    """Anonymous OCI/docker registry v2 client with bearer-challenge support."""

    def __init__(self, *, opener: Callable[..., Any] | None = None) -> None:
        self._opener = opener or _default_urlopen
        self._tokens: dict[tuple[str, str], str] = {}

    def manifest_digest(self, ref: ImageRef) -> str | None:
        url = f"https://{ref.registry}/v2/{ref.repository}/manifests/{ref.tag}"
        status, headers, _ = self._call(ref, url, headers={"Accept": _MANIFEST_ACCEPT})
        if status is None or status != 200:
            return None
        digest = _header_value(headers, "Docker-Content-Digest")
        return digest if isinstance(digest, str) and digest.startswith("sha256:") else None

    def list_tags(self, ref: ImageRef) -> tuple[str, ...] | None:
        tags: list[str] = []
        url: str | None = (
            f"https://{ref.registry}/v2/{ref.repository}/tags/list?n={_REGISTRY_TAG_PAGE_SIZE}"
        )
        for _ in range(_REGISTRY_TAG_PAGE_LIMIT):
            if url is None:
                break
            status, headers, body = self._call(ref, url, headers={"Accept": "application/json"})
            if status is None or status != 200 or body is None:
                return None
            try:
                payload = json.loads(body)
            except (json.JSONDecodeError, UnicodeDecodeError):
                return None
            page_tags = payload.get("tags") if isinstance(payload, dict) else None
            if isinstance(page_tags, list):
                tags.extend(str(item) for item in page_tags if isinstance(item, (str, int)))
            link = _parse_link_next(_header_value(headers, "Link"))
            if link is None:
                url = None
                continue
            # ghcr.io answers Link pagination with path-relative targets and
            # n=0 (its own default page size) while Docker Hub sends absolute
            # URLs; resolve against the current page and force our page size
            # so follow-up requests stay fully qualified and bounded.
            url = _force_page_size(parse.urljoin(url, link))
        return tuple(tags)

    def _call(
        self, ref: ImageRef, url: str, *, headers: Mapping[str, str]
    ) -> tuple[int | None, Mapping[str, str], bytes | None]:
        request_headers = dict(headers)
        token = self._tokens.get((ref.registry, ref.repository))
        if token is not None:
            request_headers["Authorization"] = f"Bearer {token}"
        status, response_headers, body = self._opener(url, request_headers)
        challenge = _header_value(response_headers, "WWW-Authenticate")
        if status == 401 and token is None and isinstance(challenge, str):
            token = self._exchange_token(ref, challenge)
            if token is not None:
                self._tokens[(ref.registry, ref.repository)] = token
                request_headers["Authorization"] = f"Bearer {token}"
                status, response_headers, body = self._opener(url, request_headers)
        return status, response_headers, body

    def _exchange_token(self, ref: ImageRef, challenge: str) -> str | None:
        parameters = _parse_bearer_challenge(challenge)
        realm = parameters.get("realm")
        if not realm:
            return None
        query: dict[str, str] = {}
        service = parameters.get("service")
        if service:
            query["service"] = service
        query["scope"] = parameters.get("scope") or f"repository:{ref.repository}:pull"
        url = f"{realm}?{parse.urlencode(query)}"
        status, _, body = self._opener(url, {"Accept": "application/json"})
        if status is None or status != 200 or body is None:
            return None
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        token_value = None
        if isinstance(payload, dict):
            raw_token = payload.get("token") or payload.get("access_token")
            if isinstance(raw_token, str) and raw_token != "":
                token_value = raw_token
        return token_value


def _default_urlopen(
    url: str, headers: Mapping[str, str]
) -> tuple[int | None, Mapping[str, str], bytes | None]:
    req = request.Request(url, headers=dict(headers), method="GET")
    try:
        with request.urlopen(req, timeout=30) as response:  # noqa: S310
            return response.status, dict(response.headers.items()), response.read()
    except error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()) if exc.headers else {}, None
    except (error.URLError, TimeoutError, OSError):
        return None, {}, None


def _header_value(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == name.lower():
            return value
    return None


def _parse_bearer_challenge(challenge: str) -> dict[str, str]:
    if not challenge.lower().startswith("bearer"):
        return {}
    parameters: dict[str, str] = {}
    for match in re.finditer(r'([A-Za-z]+)="([^"]*)"', challenge):
        parameters[match.group(1).lower()] = match.group(2)
    return parameters


def _parse_link_next(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        match = re.match(r'\s*<([^>]+)>\s*;\s*rel="next"', part)
        if match is not None:
            return match.group(1)
    return None


def _force_page_size(url: str) -> str:
    """Rewrite a pagination Link so it asks for our page size, whatever n the
    registry chose to echo back (ghcr.io sends n=0)."""
    parts = parse.urlsplit(url)
    query = [
        item
        for item in parts.query.split("&")
        if item and not item.split("=", 1)[0].lower() == "n"
    ]
    query.append(f"n={_REGISTRY_TAG_PAGE_SIZE}")
    return parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, "&".join(query), parts.fragment)
    )


class RuntimeProbe(Protocol):
    """Host-runtime facts the upgrade report needs; fake-friendly."""

    def service_image(self, service_name: str) -> str | None: ...

    def container_id_for_service(self, service_name: str) -> str | None: ...

    def exec(
        self,
        container_id: str,
        argv: Sequence[str],
        env: Mapping[str, str] = {},
        timeout_seconds: int = _EXEC_TIMEOUT_SECONDS,
    ) -> tuple[int, str, str] | None: ...

    def list_container_names(self) -> tuple[str, ...]: ...


class DockerCliProbe:
    """RuntimeProbe backed by the docker CLI on the host."""

    def service_image(self, service_name: str) -> str | None:
        result = _run_docker(
            [
                "docker",
                "service",
                "inspect",
                "--format",
                "{{.Spec.TaskTemplate.ContainerSpec.Image}}",
                service_name,
            ]
        )
        if result is not None and result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
        # Most wizard runtimes ship as compose containers, not swarm services;
        # resolve their image reference from the running container instead.
        container_id = self.container_id_for_service(service_name)
        if container_id is None:
            return None
        result = _run_docker(
            [
                "docker",
                "inspect",
                "--format",
                "{{.Config.Image}} {{.Image}}",
                container_id,
            ]
        )
        if result is None or result.returncode != 0:
            return None
        configured, _, image_id = result.stdout.strip().partition(" ")
        if not configured:
            return None
        if "@" in configured:
            return configured
        # A tag-name reference carries no digest; ask the image for the pulled
        # repo digests so stale-image drift can compare real content.
        if image_id:
            digests = self._image_repo_digests(image_id, configured)
            if digests is not None:
                return digests
        return configured

    def _image_repo_digests(self, image_id: str, configured: str) -> str | None:
        result = _run_docker(
            ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id]
        )
        if result is None or result.returncode != 0 or not result.stdout.strip():
            return None
        try:
            entries = json.loads(result.stdout.strip())
        except json.JSONDecodeError:
            return None
        if not isinstance(entries, list):
            return None
        repository = configured.partition(":")[0].partition("@")[0]
        for entry in entries:
            if isinstance(entry, str) and entry.startswith(f"{repository}@"):
                return entry
        return None

    def container_id_for_service(self, service_name: str) -> str | None:
        for label in (
            f"com.docker.swarm.service.name={service_name}",
            f"com.docker.compose.service={service_name}",
        ):
            result = _run_docker(["docker", "ps", "-q", "--filter", f"label={label}"])
            if result is None or result.returncode != 0:
                continue
            ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            if ids:
                return ids[0]
        return None

    def exec(
        self,
        container_id: str,
        argv: Sequence[str],
        env: Mapping[str, str] = {},
        timeout_seconds: int = _EXEC_TIMEOUT_SECONDS,
    ) -> tuple[int, str, str] | None:
        command = ["docker", "exec"]
        for key, value in env.items():
            command.extend(["-e", f"{key}={value}"])
        # No --workdir: images disagree on which directories exist (the
        # postgres image has no /app, and exec fails with 127 there); none of
        # the exec'd commands depend on the working directory.
        command.extend([container_id, *argv])
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.returncode, result.stdout, result.stderr

    def list_container_names(self) -> tuple[str, ...]:
        result = _run_docker(["docker", "ps", "--format", "{{.Names}}"])
        if result is None or result.returncode != 0:
            return ()
        return tuple(sorted(line.strip() for line in result.stdout.splitlines() if line.strip()))


def _run_docker(command: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=_EXEC_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def apply_litellm_image_pin_to_env(
    *, litellm_env: dict[str, str], state_dir: Path
) -> dict[str, str]:
    """The single chokepoint that makes the state-backed pin win over the env.

    Every render site reads the image pair through ``LITELLM_IMAGE``/
    ``LITELLM_IMAGE_TAG``; rewriting the effective env map here keeps install,
    modify, and verification passes on the same pin without teaching each call
    site about the document.
    """

    pin = load_litellm_image_pin(state_dir)
    if pin is None:
        return litellm_env
    litellm_env["LITELLM_IMAGE"] = pin.image
    litellm_env["LITELLM_IMAGE_TAG"] = pin.tag
    return litellm_env


def litellm_effective_pin(*, litellm_env: Mapping[str, str], state_dir: Path) -> dict[str, str]:
    """Resolution order used by every render site: state pin > env > built-in default."""

    pin = load_litellm_image_pin(state_dir)
    if pin is not None:
        return {
            "image": pin.image,
            "tag": pin.tag,
            "source": "state-pin",
            "updated_at": pin.updated_at,
        }
    image = (
        litellm_env.get("LITELLM_IMAGE") or DEFAULT_LITELLM_IMAGE
    ).strip() or DEFAULT_LITELLM_IMAGE
    tag = (
        litellm_env.get("LITELLM_IMAGE_TAG") or DEFAULT_LITELLM_IMAGE_TAG
    ).strip() or DEFAULT_LITELLM_IMAGE_TAG
    has_env_override = "LITELLM_IMAGE_TAG" in litellm_env or "LITELLM_IMAGE" in litellm_env
    source = "env" if has_env_override else "default"
    return {"image": image, "tag": tag, "source": source}


def apply_casdoor_image_pin_to_env(
    *, casdoor_env: dict[str, str], state_dir: Path
) -> dict[str, str]:
    """Casdoor twin of ``apply_litellm_image_pin_to_env`` (same chokepoint)."""

    pin = load_casdoor_image_pin(state_dir)
    if pin is None:
        return casdoor_env
    casdoor_env["CASDOOR_IMAGE"] = pin.image
    casdoor_env["CASDOOR_IMAGE_TAG"] = pin.tag
    return casdoor_env


def casdoor_effective_pin(*, casdoor_env: Mapping[str, str], state_dir: Path) -> dict[str, str]:
    """Resolution order for the Casdoor pair: state pin > env > built-in default."""

    pin = load_casdoor_image_pin(state_dir)
    if pin is not None:
        return {
            "image": pin.image,
            "tag": pin.tag,
            "source": "state-pin",
            "updated_at": pin.updated_at,
        }
    image = (
        casdoor_env.get("CASDOOR_IMAGE") or DEFAULT_CASDOOR_IMAGE
    ).strip() or DEFAULT_CASDOOR_IMAGE
    tag = (
        casdoor_env.get("CASDOOR_IMAGE_TAG") or DEFAULT_CASDOOR_IMAGE_TAG
    ).strip() or DEFAULT_CASDOOR_IMAGE_TAG
    has_env_override = "CASDOOR_IMAGE_TAG" in casdoor_env or "CASDOOR_IMAGE" in casdoor_env
    source = "env" if has_env_override else "default"
    return {"image": image, "tag": tag, "source": source}


def casdoor_tag_sort_key(
    tag: str,
) -> tuple[int, int, int, int, tuple[tuple[int, int, str], ...]] | None:
    """Ascending sort key for Casdoor's plain ``vX.Y.Z`` release tags.

    Same shape as ``stable_tag_sort_key`` minus the channel suffix: a plain
    release outranks any qualifier of the same version, qualifier segments
    compare numerically.
    """

    match = _CASDOOR_TAG_RE.match(tag)
    if match is None:
        return None
    major, minor, patch, suffix = match.groups()
    if suffix is None:
        return (int(major), int(minor), int(patch), 1, ())
    parts = tuple(
        (1, int(part), "") if part.isdigit() else (0, 0, part)
        for part in re.split(r"[.\-]", suffix)
    )
    return (int(major), int(minor), int(patch), 0, parts)


def managed_service_candidates(desired_state: DesiredState) -> tuple[dict[str, str], ...]:
    """Service names the wizard owns, with the pack label each belongs to."""

    stack = desired_state.stack_name
    candidates: list[dict[str, str]] = []
    core = desired_state.shared_core
    if core.postgres is not None:
        candidates.append(
            {
                "service_name": core.postgres.service_name,
                "pack": "shared-core",
                "component": "postgres",
            }
        )
    if core.redis is not None:
        candidates.append(
            {
                "service_name": core.redis.service_name,
                "pack": "shared-core",
                "component": "redis",
            }
        )
    if core.mail_relay is not None:
        candidates.append(
            {
                "service_name": core.mail_relay.service_name,
                "pack": "shared-core",
                "component": "mail-relay",
            }
        )
    if core.litellm is not None:
        candidates.append(
            {
                "service_name": core.litellm.service_name,
                "pack": "shared-core",
                "component": "litellm",
            }
        )
    if core.model_sync is not None:
        candidates.append(
            {
                "service_name": core.model_sync.service_name,
                "pack": "shared-core",
                "component": "model-sync",
            }
        )
    if core.casdoor is not None:
        candidates.append(
            {
                "service_name": core.casdoor.service_name,
                "pack": "shared-core",
                "component": "casdoor",
            }
        )
    pack_services = {
        "moodle": (f"{stack}-moodle", "moodle"),
        "docuseal": (f"{stack}-docuseal", "docuseal"),
        "coder": (f"{stack}-coder", "coder"),
        "seaweedfs": (f"{stack}-seaweedfs", "seaweedfs"),
        "matrix": (f"{stack}-matrix", "matrix"),
        "headscale": (f"{stack}-headscale", "headscale"),
    }
    enabled = set(desired_state.enabled_packs)
    for pack, (service_name, pack_label) in pack_services.items():
        if pack in enabled:
            candidates.append({"service_name": service_name, "pack": pack_label, "component": pack})
    return tuple(candidates)


def build_upgrade_drift_report(
    *,
    desired_state: DesiredState,
    litellm_env: Mapping[str, str],
    state_dir: Path,
    registry: ImageRegistry,
    probe: RuntimeProbe,
) -> dict[str, Any]:
    """Read-only drift report: running digests vs registry, plus LiteLLM bump view."""

    images: list[dict[str, Any]] = []
    available = False
    for candidate in managed_service_candidates(desired_state):
        raw_ref = probe.service_image(candidate["service_name"])
        if raw_ref is None:
            images.append(
                {
                    **candidate,
                    "status": "missing",
                    "detail": "No running service image could be inspected.",
                }
            )
            continue
        available = True
        parsed = parse_image_ref(raw_ref)
        entry: dict[str, Any] = {
            **candidate,
            "status": "ok",
            "running_ref": raw_ref,
            "running_digest": parsed.digest if parsed is not None else None,
            "tag": parsed.tag if parsed is not None else None,
            "repository": (
                f"{parsed.registry}/{parsed.repository}" if parsed is not None else raw_ref
            ),
        }
        if parsed is not None and parsed.tag is not None:
            registry_digest = registry.manifest_digest(parsed)
            entry["registry_digest"] = registry_digest
            if entry["running_digest"] is not None and registry_digest is not None:
                stale = entry["running_digest"] != registry_digest
                entry["drift"] = "digest_stale" if stale else "current"
            elif parsed.digest is None:
                entry["drift"] = "tag_only_ref"
            else:
                entry["drift"] = "unknown"
        images.append(entry)

    return {
        "available": available,
        "detail": (
            "Compared running service image digests against registry digests."
            if available
            else "No wizard-managed Docker services were inspectable on this host."
        ),
        "images": images,
        "litellm": _build_litellm_section(
            desired_state=desired_state,
            litellm_env=litellm_env,
            state_dir=state_dir,
            registry=registry,
            probe=probe,
        ),
        "casdoor": _build_casdoor_section(
            desired_state=desired_state,
            litellm_env=litellm_env,
            state_dir=state_dir,
            registry=registry,
            probe=probe,
        ),
        "workspaces": _build_workspace_section(probe=probe, desired_state=desired_state),
    }


def _build_litellm_section(
    *,
    desired_state: DesiredState,
    litellm_env: Mapping[str, str],
    state_dir: Path,
    registry: ImageRegistry,
    probe: RuntimeProbe,
) -> dict[str, Any] | None:
    if desired_state.shared_core.litellm is None:
        return None
    effective = litellm_effective_pin(litellm_env=litellm_env, state_dir=state_dir)
    ref = parse_image_ref(f"{effective['image']}:{effective['tag']}")
    newest: str | None = None
    if ref is not None:
        tags = registry.list_tags(ref)
        if tags is not None:
            versions = [
                (stable_tag_sort_key(tag), tag)
                for tag in tags
                if stable_tag_sort_key(tag) is not None
            ]
            if versions:
                newest = max(versions)[1]
    current_key = stable_tag_sort_key(effective["tag"])
    newest_key = stable_tag_sort_key(newest) if newest is not None else None
    bump_available = (
        newest is not None
        and current_key is not None
        and newest_key is not None
        and newest_key > current_key
    )
    major_bump = bool(
        bump_available
        and current_key is not None
        and newest_key is not None
        and newest_key[0] > current_key[0]
    )
    return {
        "bump_available": bump_available,
        "current_digest": registry.manifest_digest(ref) if ref is not None else None,
        "current_image": effective["image"],
        "current_tag": effective["tag"],
        "major_bump": major_bump,
        "newest_stable_tag": newest,
        "pin_source": effective["source"],
        "running_digest": _running_digest(
            probe=probe,
            service_name=desired_state.shared_core.litellm.service_name,
        ),
    }


def _build_casdoor_section(
    *,
    desired_state: DesiredState,
    litellm_env: Mapping[str, str],
    state_dir: Path,
    registry: ImageRegistry,
    probe: RuntimeProbe,
) -> dict[str, Any] | None:
    if desired_state.shared_core.casdoor is None:
        return None
    # The same flat env map carries CASDOOR_IMAGE/_TAG; one dict, two key
    # namespaces, mirroring how litellm_env is the whole env projection too.
    effective = casdoor_effective_pin(casdoor_env=litellm_env, state_dir=state_dir)
    ref = parse_image_ref(f"{effective['image']}:{effective['tag']}")
    newest: str | None = None
    if ref is not None:
        tags = registry.list_tags(ref)
        if tags is not None:
            versions = [
                (casdoor_tag_sort_key(tag), tag)
                for tag in tags
                if casdoor_tag_sort_key(tag) is not None
            ]
            if versions:
                newest = max(versions)[1]
    current_key = casdoor_tag_sort_key(effective["tag"])
    newest_key = casdoor_tag_sort_key(newest) if newest is not None else None
    bump_available = (
        newest is not None
        and current_key is not None
        and newest_key is not None
        and newest_key > current_key
    )
    major_bump = bool(
        bump_available
        and current_key is not None
        and newest_key is not None
        and newest_key[0] > current_key[0]
    )
    return {
        "bump_available": bump_available,
        "current_digest": registry.manifest_digest(ref) if ref is not None else None,
        "current_image": effective["image"],
        "current_tag": effective["tag"],
        "major_bump": major_bump,
        "newest_release_tag": newest,
        "pin_source": effective["source"],
        "running_digest": _running_digest(
            probe=probe,
            service_name=desired_state.shared_core.casdoor.service_name,
        ),
    }


def _running_digest(*, probe: RuntimeProbe, service_name: str) -> str | None:
    raw_ref = probe.service_image(service_name)
    if raw_ref is None:
        return None
    parsed = parse_image_ref(raw_ref)
    return parsed.digest if parsed is not None else None


def _build_workspace_section(*, probe: RuntimeProbe, desired_state: DesiredState) -> dict[str, Any]:
    """Report-only Coder workspace inventory; never restarts anything here."""

    if "coder" not in desired_state.enabled_packs:
        return {"available": False, "detail": "Coder pack is not enabled.", "workspaces": []}
    service_name = f"{desired_state.stack_name}-coder"
    container_id = probe.container_id_for_service(service_name)
    if container_id is None:
        return {
            "available": False,
            "detail": f"Coder container for '{service_name}' was not found.",
            "workspaces": [],
        }
    result = probe.exec(container_id, ("/opt/coder", "list", "--output", "json"))
    if result is None or result[0] != 0:
        return {
            "available": False,
            "detail": (
                "coder list could not run inside the Coder container "
                "(the CLI needs a session token; this section is report-only)."
            ),
            "workspaces": [],
        }
    try:
        payload = json.loads(result[1] or "[]")
    except json.JSONDecodeError:
        return {
            "available": False,
            "detail": "coder list returned unparseable output.",
            "workspaces": [],
        }
    workspaces = []
    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            latest_build = item.get("latest_build") or {}
            status = item.get("status")
            if status is None and isinstance(latest_build, dict):
                status = latest_build.get("status")
            workspaces.append(
                {
                    "name": str(item.get("name", "")),
                    "status": str(status or ""),
                    "template": str(
                        item.get("template_name")
                        or (
                            latest_build.get("template_id", "")
                            if isinstance(latest_build, dict)
                            else ""
                        )
                    ),
                }
            )
    return {
        "available": True,
        "detail": (
            "Workspaces are report-only in this version; restart or recreate them explicitly."
        ),
        "workspaces": workspaces,
    }


def capture_upgrade_snapshot(
    *,
    state_dir: Path,
    desired_state: DesiredState,
    probe: RuntimeProbe,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Copy wizard state and dump the shared-core database into a pre-upgrade snapshot."""

    timestamp = (now or datetime.now(UTC)).astimezone(UTC)
    snapshot_dir = (
        state_dir / SNAPSHOTS_DIR_NAME / f"pre-upgrade-{timestamp.strftime('%Y%m%dT%H%M%SZ')}"
    )
    snapshot_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    snapshot: dict[str, Any] = {
        "captured_at": timestamp.isoformat(),
        "hermes": _capture_hermes_backup_note(probe=probe),
        "path": str(snapshot_dir),
        "postgres": {
            "status": "skipped",
            "detail": "Shared-core Postgres is not part of this stack.",
        },
        "state_copied": False,
    }
    shutil.copytree(
        state_dir,
        snapshot_dir / "state",
        ignore=shutil.ignore_patterns(SNAPSHOTS_DIR_NAME),
    )
    snapshot["state_copied"] = True
    core = desired_state.shared_core
    if core.postgres is not None:
        snapshot["postgres"] = _capture_postgres_dump(
            probe=probe, postgres_service=core.postgres.service_name, snapshot_dir=snapshot_dir
        )
    return snapshot


def _capture_postgres_dump(
    *, probe: RuntimeProbe, postgres_service: str, snapshot_dir: Path
) -> dict[str, Any]:
    container_id = probe.container_id_for_service(postgres_service)
    if container_id is None:
        return {
            "status": "skipped",
            "detail": f"No running container found for '{postgres_service}'.",
        }
    password = _shared_core_generated_secret(f"{postgres_service}-root-password")
    result = probe.exec(
        container_id,
        ("pg_dumpall", "-U", "postgres"),
        env={"PGPASSWORD": password},
        timeout_seconds=_POSTGRES_DUMP_TIMEOUT_SECONDS,
    )
    if result is None:
        return {"status": "failed", "detail": "pg_dumpall could not execute."}
    returncode, stdout, stderr = result
    if returncode != 0:
        return {
            "status": "failed",
            "detail": f"pg_dumpall exited {returncode}: {stderr[-200:]}",
        }
    dump_path = snapshot_dir / "shared-core-postgres.sql.gz"
    dump_path.write_bytes(gzip.compress(stdout.encode("utf-8")))
    # The dump holds every hash and key in the shared core; keep it root-only.
    dump_path.chmod(0o600)
    return {"dump_path": str(dump_path), "status": "captured"}


def _capture_hermes_backup_note(*, probe: RuntimeProbe) -> dict[str, Any]:
    hermes_containers = [name for name in probe.list_container_names() if "hermes" in name.lower()]
    if not hermes_containers:
        return {"status": "skipped", "detail": "No hermes gateway container found on this host."}
    notes: list[str] = []
    for container_name in hermes_containers:
        result = probe.exec(container_name, ("hermes", "backup"))
        if result is None:
            notes.append(f"{container_name}: hermes backup could not execute (best-effort).")
        elif result[0] != 0:
            notes.append(f"{container_name}: hermes backup exited {result[0]} (best-effort).")
        else:
            notes.append(f"{container_name}: hermes backup captured.")
    return {"detail": " ".join(notes), "status": "attempted"}


def confirm_upgrade_apply(
    *,
    non_interactive: bool,
    confirm_file: Path | None,
    prompt: Callable[[str], str] = input,
) -> tuple[str, ...]:
    """Gate the apply step; mirrors the uninstall typed-confirmation discipline."""

    weak_phrases = {"y", "yes", "ok", "okay", "confirm"}
    if non_interactive:
        if confirm_file is None:
            raise UpgradeError(
                "Non-interactive upgrade apply requires --confirm-file with a typed confirmation."
            )
        lines = tuple(
            line.strip()
            for line in confirm_file.read_text(encoding="utf-8").splitlines()
            if line.strip() != "" and not line.lstrip().startswith("#")
        )
    else:
        lines = (prompt("Type 'upgrade' to snapshot and apply this upgrade: "),)
    if not lines:
        raise UpgradeError("Upgrade confirmation did not contain any usable confirmation text.")
    for line in lines:
        if line.strip().lower() in weak_phrases:
            raise UpgradeError(
                f"Upgrade confirmation '{line}' is too weak; type the word 'upgrade' explicitly."
            )
    if not any("upgrade" in line.lower() for line in lines):
        raise UpgradeError("Upgrade confirmation must include the word 'upgrade'.")
    return lines


def resolve_litellm_bump_plan(
    *,
    desired_state: DesiredState,
    litellm_env: Mapping[str, str],
    state_dir: Path,
    registry: ImageRegistry,
    target_tag: str,
    allow_major: bool,
) -> dict[str, Any]:
    """Validate an operator-approved LiteLLM tag bump and describe the transition."""

    core = desired_state.shared_core
    if core.litellm is None:
        raise UpgradeError("This stack has no LiteLLM shared-core service to upgrade.")
    effective = litellm_effective_pin(litellm_env=litellm_env, state_dir=state_dir)
    target = parse_image_ref(f"{effective['image']}:{target_tag}")
    if target is None:
        raise UpgradeError(f"Target tag '{target_tag}' is not a valid image reference.")
    current_key = stable_tag_sort_key(effective["tag"])
    target_key = stable_tag_sort_key(target_tag)
    if target_key is None:
        raise UpgradeError(
            f"Target tag '{target_tag}' is not a stable release tag (vMAJOR.MINOR.PATCH-stable)."
        )
    digest = registry.manifest_digest(target)
    if digest is None:
        raise UpgradeError(
            f"Registry has no manifest for {effective['image']}:{target_tag}; "
            "the LiteLLM image supports no build for this tag."
        )
    if current_key is not None and target_key[0] != current_key[0] and not allow_major:
        direction = "bump" if target_key > current_key else "downgrade"
        raise UpgradeError(
            f"LiteLLM major {direction} {effective['tag']} -> {target_tag} requires --allow-major. "
            "Majors can change schema and config semantics; review the upstream release "
            "notes and the shared-core migration surface first."
        )
    return {
        "image": effective["image"],
        "previous_pin_source": effective["source"],
        "previous_tag": effective["tag"],
        "registry_digest": digest,
        "target_tag": target_tag,
    }


def apply_litellm_pin(
    *,
    state_dir: Path,
    plan: Mapping[str, Any],
    desired_state: DesiredState,
    now: datetime | None = None,
) -> LiteLLMImagePin:
    """Persist the new pin and force the next shared-core compose pass to redeploy."""

    pin = LiteLLMImagePin(
        format_version=STATE_FORMAT_VERSION,
        image=str(plan["image"]),
        tag=str(plan["target_tag"]),
        updated_at=(now or datetime.now(UTC)).astimezone(UTC).isoformat(),
    )
    write_litellm_image_pin(state_dir, pin)
    clear_compose_artifact_hash(state_dir, desired_state.shared_core.network_name)
    return pin


def resolve_casdoor_bump_plan(
    *,
    desired_state: DesiredState,
    casdoor_env: Mapping[str, str],
    state_dir: Path,
    registry: ImageRegistry,
    target_tag: str,
    allow_major: bool,
) -> dict[str, Any]:
    """Validate an operator-approved Casdoor tag bump (ADR 0020 gate)."""

    core = desired_state.shared_core
    if core.casdoor is None:
        raise UpgradeError(
            "This stack has no Casdoor shared-core service to upgrade "
            "(CASDOOR_ENABLED=0 boxes carry no identity provider)."
        )
    effective = casdoor_effective_pin(casdoor_env=casdoor_env, state_dir=state_dir)
    target = parse_image_ref(f"{effective['image']}:{target_tag}")
    if target is None:
        raise UpgradeError(f"Target tag '{target_tag}' is not a valid image reference.")
    current_key = casdoor_tag_sort_key(effective["tag"])
    target_key = casdoor_tag_sort_key(target_tag)
    if target_key is None:
        raise UpgradeError(
            f"Target tag '{target_tag}' is not a Casdoor release tag (vMAJOR.MINOR.PATCH)."
        )
    digest = registry.manifest_digest(target)
    if digest is None:
        raise UpgradeError(
            f"Registry has no manifest for {effective['image']}:{target_tag}; "
            "the Casdoor image supports no build for this tag."
        )
    if current_key is not None and target_key[0] != current_key[0] and not allow_major:
        direction = "bump" if target_key > current_key else "downgrade"
        raise UpgradeError(
            f"Casdoor major {direction} {effective['tag']} -> {target_tag} requires --allow-major. "
            "Majors change the schema that auto-migrates at boot and the admin console "
            "contract; review the upstream release notes first."
        )
    return {
        "image": effective["image"],
        "previous_pin_source": effective["source"],
        "previous_tag": effective["tag"],
        "registry_digest": digest,
        "target_tag": target_tag,
    }


def apply_casdoor_pin(
    *,
    state_dir: Path,
    plan: Mapping[str, Any],
    desired_state: DesiredState,
    now: datetime | None = None,
) -> CasdoorImagePin:
    """Persist the Casdoor pin and force the next shared-core pass to redeploy."""

    pin = CasdoorImagePin(
        format_version=STATE_FORMAT_VERSION,
        image=str(plan["image"]),
        tag=str(plan["target_tag"]),
        updated_at=(now or datetime.now(UTC)).astimezone(UTC).isoformat(),
    )
    write_casdoor_image_pin(state_dir, pin)
    clear_compose_artifact_hash(state_dir, desired_state.shared_core.network_name)
    return pin


def clear_compose_artifact_hash(state_dir: Path, service_key: str) -> bool:
    """Drop a persisted compose artifact hash so the next pass is forced to deploy."""

    applied_state = load_state_dir(state_dir).applied_state
    if applied_state is None or service_key not in applied_state.compose_artifact_hashes:
        return False
    updated_hashes = {
        key: value
        for key, value in applied_state.compose_artifact_hashes.items()
        if key != service_key
    }
    write_applied_checkpoint(
        state_dir,
        AppliedStateCheckpoint(
            format_version=applied_state.format_version,
            desired_state_fingerprint=applied_state.desired_state_fingerprint,
            completed_steps=applied_state.completed_steps,
            compose_artifact_hashes=updated_hashes,
            lifecycle_checkpoint_contract_version=(
                applied_state.lifecycle_checkpoint_contract_version
            ),
        ),
    )
    return True


# -- ADR 0032: digest-pin refresh lane ----------------------------------------


def pin_auto_adopt_enabled(env_values: Mapping[str, str]) -> bool:
    """IMAGE_PIN_AUTO_ADOPT opt-out: false keeps observing but never adopts."""

    raw = (env_values.get("IMAGE_PIN_AUTO_ADOPT") or "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def pins_refresh_targets(
    *,
    desired_state: DesiredState,
    env_values: Mapping[str, str],
    state_dir: Path,
) -> tuple[PinTarget, ...]:
    """The auto-catalog plus the digest lanes for the tag-governed pair.

    LiteLLM/Casdoor ride whichever tag their own state-pin/env governance
    selected (this engine pins the digest OF that tag, it never moves it);
    the tf workspace base stays report-only — its "adoption" is a template
    re-push, not a compose render (ADR 0032).
    """

    targets = list(default_targets())
    shared_core = desired_state.shared_core
    if shared_core is not None and shared_core.litellm is not None:
        pair = litellm_effective_pin(litellm_env=env_values, state_dir=state_dir)
        targets.append(PinTarget("litellm", pair["image"], pair["tag"]))
    if shared_core is not None and shared_core.casdoor is not None:
        pair = casdoor_effective_pin(casdoor_env=env_values, state_dir=state_dir)
        targets.append(PinTarget("casdoor", pair["image"], pair["tag"]))
    return tuple(targets)


def running_digests_for_targets(
    targets: Sequence[PinTarget],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str] | None] = _run_docker,
) -> dict[str, str]:
    """Target name -> digest for images the box holds under the pinned tag.

    Measured choice: `docker image inspect repo:tag` resolves the digest the
    tag points AT locally. The tag ref surviving locally is what the running
    container was pulled from on every wizard box (no external prune lane),
    so this is the running content for our purposes, and it degrades to the
    registry probe when the tag is absent.
    """

    found: dict[str, str] = {}
    for target in targets:
        completed = runner(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                "{{range .RepoDigests}}{{.}} {{end}}",
                target.tag_ref,
            ]
        )
        if completed is None or completed.returncode != 0:
            continue
        for line in (completed.stdout or "").split():
            ref = parse_image_ref(line)
            if ref is not None and ref.digest is not None:
                found[target.name] = ref.digest
                break
    return found


def notify_pin_adoptions(
    adopted: Sequence[tuple[str, str, str]],
    *,
    script_path: Path | str = "/usr/local/bin/dokploy-wizard-alert",
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """One receipt mail per adoption batch through the ADR 0033 alert lane.

    Absent script (alert lane not opted in) is the documented silence, not an
    error: the pins document and the --check report are still the record.
    """

    if not adopted:
        return "no adoptions"
    path = Path(script_path)
    if not path.exists():
        return "alert lane absent; adoption recorded in state only"
    body = "\n".join(
        f"- {name}: {old or '(first pin)'} -> {new}" for name, old, new in adopted
    )
    try:
        runner(
            [str(path), "--send", "dokploy-wizard image pins adopted"],
            input=body,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "adoption mail failed (state records the adoptions)"
    return "adoption receipt mailed"


def run_pins_refresh(
    *,
    desired_state: DesiredState,
    env_values: Mapping[str, str],
    state_dir: Path,
    registry: ImageRegistry,
    now: datetime | None = None,
    age_days: int = 3,
    check_only: bool = False,
    digest_runner: Callable[..., subprocess.CompletedProcess[str] | None] = _run_docker,
) -> dict[str, Any]:
    """One observe/adopt pass over the pin catalog (ADR 0032).

    check_only works on a copy and writes nothing (--check stays read-only);
    adoption is the separate policy gate (IMAGE_PIN_AUTO_ADOPT).
    """

    clock = now or datetime.now(UTC)
    stored = load_image_pins(state_dir)
    base = stored if stored is not None else ImagePins(
        format_version=STATE_FORMAT_VERSION, pins={}, observations={}, status={}
    )
    working = ImagePins.from_dict(base.to_dict())
    targets = pins_refresh_targets(
        desired_state=desired_state, env_values=env_values, state_dir=state_dir
    )
    adopt = (not check_only) and pin_auto_adopt_enabled(env_values)
    outcome = refresh_pins(
        pins=working,
        registry=registry,
        targets=targets,
        running_digests=running_digests_for_targets(targets, runner=digest_runner),
        now=clock,
        quiet_days=age_days,
        adopt=adopt,
    )
    if not check_only:
        write_image_pins(state_dir, working)
    return {
        "mode": "check" if check_only else ("adopt" if adopt else "observe-only"),
        "adopted": [
            {"name": name, "from": old, "to": new} for name, old, new in outcome.adopted
        ],
        "observed": [
            {"name": name, "digest": digest, "days_waiting": days}
            for name, digest, days in outcome.observed
        ],
        "unchanged": outcome.unchanged,
        "errors": [{"name": name, "code": code} for name, code in outcome.errors],
        "rows": describe_pins(working, now=clock),
    }
