"""Dokploy-backed Headscale runtime backend."""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Protocol

from dokploy_wizard.casdoor.clients import HEADSCALE_OIDC_ENV_ORDER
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
    persist_compose_artifact_hash_if_checkpoint_present,
)
from dokploy_wizard.dokploy.env_spec import DokployEnvSpec, DokployEnvVar, RenderedCompose
from dokploy_wizard.image_pins import active_pinned_ref
from dokploy_wizard.networking.edge_https import (
    STAGING_CA_BUNDLE_HOST_PATH,
    STAGING_CA_BUNDLE_STORE_OVERRIDE,
)
from dokploy_wizard.packs.headscale.models import HeadscaleResourceRecord
from dokploy_wizard.packs.headscale.reconciler import HeadscaleError, _http_health_check
from dokploy_wizard.verification import ServiceVerificationResult, make_verification_result


class DokployHeadscaleApi(Protocol):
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


HealthCheckFn = Protocol


@dataclass(frozen=True)
class _ComposeLocator:
    project_id: str
    environment_id: str
    compose_id: str


class DokployHeadscaleBackend:
    def __init__(
        self,
        *,
        api_url: str,
        api_key: str,
        state_dir: Path,
        stack_name: str,
        hostname: str,
        # ADR 0020 rung F (headscale joins the door): synthesized Casdoor
        # OIDC env values (casdoor/clients.federated_surface_values). Empty
        # at construction is the NORMAL fresh-install case — the seed lane
        # runs inside shared-core, which applies before every pack — so the
        # map is re-read from state at compose render time and the flip
        # bakes in the same pass (the coder/gitea/filex pattern).
        oidc_env: Mapping[str, str] | None = None,
        casdoor_hostname: str = "",
        casdoor_front_door: bool = False,
        client: DokployHeadscaleApi | None = None,
        # ADR 0029 cutover trust: while CF_ACME_STAGING is on, the compose
        # overlays the container's system store with the staging bundle (see
        # _render_compose_file). The classifier folds this phase on the flip.
        acme_staging: bool = False,
    ) -> None:
        self._state_dir = state_dir
        self._stack_name = stack_name
        self._hostname = hostname
        self._service_name = f"{stack_name}-headscale"
        self._client = client or make_token_client(api_url=api_url, api_key=api_key)
        self._applied_locator: _ComposeLocator | None = None
        self._oidc_env = dict(oidc_env or {})
        self._casdoor_hostname = casdoor_hostname
        self._casdoor_front_door = casdoor_front_door
        self._acme_staging = bool(acme_staging)

    def _federated_oidc_values(self) -> Mapping[str, str]:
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
                    root_domain=self._root_domain(),
                    enabled_packs=("headscale",),
                    front_door=self._casdoor_front_door,
                    headscale_hostname=self._hostname,
            )
            or self._oidc_env
        )
        return self._oidc_env

    def _root_domain(self) -> str:
        # The headscale hostname is <sub>.<root>; the email-domain pin wants
        # the tail (Coder-only pin today, kept honest for whatever renders).
        _, _, tail = self._hostname.partition(".")
        return tail or self._hostname


    def get_service(self, resource_id: str) -> HeadscaleResourceRecord | None:
        locator = self._lookup_locator(resource_id)
        if locator is None:
            return None
        return HeadscaleResourceRecord(resource_id=resource_id, resource_name=self._service_name)

    def find_service_by_name(self, resource_name: str) -> HeadscaleResourceRecord | None:
        if resource_name != self._service_name:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return HeadscaleResourceRecord(
            resource_id=_resource_id(locator.compose_id),
            resource_name=self._service_name,
        )

    def create_service(
        self,
        *,
        resource_name: str,
        hostname: str,
        secret_refs: tuple[str, ...],
    ) -> HeadscaleResourceRecord:
        if resource_name != self._service_name:
            raise HeadscaleError("Headscale service name does not match the active Dokploy plan.")
        self._hostname = hostname
        locator = self._ensure_compose_applied(secret_refs=secret_refs)
        return HeadscaleResourceRecord(
            resource_id=_resource_id(locator.compose_id),
            resource_name=self._service_name,
        )

    def check_health(self, *, service: HeadscaleResourceRecord, url: str) -> bool:
        del service
        return _wait_for_headscale_health(self._service_name, url)

    def _lookup_locator(self, resource_id: str) -> _ComposeLocator | None:
        compose_id = _parse_resource_id(resource_id)
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return locator

    def _find_compose_locator(self) -> _ComposeLocator | None:
        if self._applied_locator is not None:
            return self._applied_locator
        try:
            projects = self._client.list_projects()
        except DokployApiError as error:
            raise HeadscaleError(str(error)) from error
        for project in projects:
            if project.name != self._stack_name:
                continue
            environment = _pick_environment(project)
            if environment is None:
                continue
            for compose in environment.composes:
                if compose.name == self._service_name:
                    locator = _ComposeLocator(
                        project_id=project.project_id,
                        environment_id=environment.environment_id,
                        compose_id=compose.compose_id,
                    )
                    self._applied_locator = locator
                    return locator
        return None

    def _ensure_compose_applied(self, *, secret_refs: tuple[str, ...]) -> _ComposeLocator:
        compose_file = _render_compose_file(
            self._service_name,
            self._hostname,
            secret_refs,
            oidc_values=self._federated_oidc_values(),
            acme_staging=self._acme_staging,
        )
        try:
            projects = self._client.list_projects()
            for project in projects:
                if project.name != self._stack_name:
                    continue
                environment = _pick_environment(project)
                if environment is None:
                    break
                for compose in environment.composes:
                    if compose.name == self._service_name:
                        locator = _ComposeLocator(
                            project_id=project.project_id,
                            environment_id=environment.environment_id,
                            compose_id=compose.compose_id,
                        )
                        applied = apply_compose_noop_guard(
                            rendered_compose=compose_file,
                            service_key=self._service_name,
                            state_dir=self._state_dir,
                            client=self._client,
                            locator=locator,
                            compose_id=compose.compose_id,
                            title="dokploy-wizard headscale reconcile",
                            description="Update Headscale compose app",
                            verify_current=self._verify_current_service,
                            locator_factory=lambda compose_id: _ComposeLocator(
                                project_id=project.project_id,
                                environment_id=environment.environment_id,
                                compose_id=compose_id,
                            ),
                        )
                        self._applied_locator = applied.locator
                        return applied.locator

                created = self._client.create_compose(
                    name=self._service_name,
                    environment_id=environment.environment_id,
                    compose_file="services: {}\n",
                    app_name=self._service_name,
                )
                apply_rendered_compose_to_existing(
                    client=self._client,
                    compose_id=created.compose_id,
                    rendered_compose=compose_file,
                )
                self._client.deploy_compose(
                    compose_id=created.compose_id,
                    title="dokploy-wizard headscale reconcile",
                    description="Create Headscale compose app",
                )
                persist_compose_artifact_hash_if_checkpoint_present(
                    state_dir=self._state_dir,
                    service_key=self._service_name,
                    rendered_compose=compose_file,
                )
                locator = _ComposeLocator(
                    project_id=project.project_id,
                    environment_id=environment.environment_id,
                    compose_id=created.compose_id,
                )
                self._applied_locator = locator
                return locator

            created_project = self._client.create_project(
                name=self._stack_name,
                description="Managed by dokploy-wizard",
                env=None,
            )
            created_compose = self._client.create_compose(
                name=self._service_name,
                environment_id=created_project.environment_id,
                compose_file="services: {}\n",
                app_name=self._service_name,
            )
            apply_rendered_compose_to_existing(
                client=self._client,
                compose_id=created_compose.compose_id,
                rendered_compose=compose_file,
            )
            self._client.deploy_compose(
                compose_id=created_compose.compose_id,
                title="dokploy-wizard headscale reconcile",
                description="Create Headscale compose app",
            )
            persist_compose_artifact_hash_if_checkpoint_present(
                state_dir=self._state_dir,
                service_key=self._service_name,
                rendered_compose=compose_file,
            )
        except DokployApiError as error:
            raise HeadscaleError(str(error)) from error
        locator = _ComposeLocator(
            project_id=created_project.project_id,
            environment_id=created_project.environment_id,
            compose_id=created_compose.compose_id,
        )
        self._applied_locator = locator
        return locator

    def _verify_current_service(self) -> ServiceVerificationResult:
        is_up = _docker_container_is_up(self._service_name)
        return make_verification_result(
            service_name=self._service_name,
            tier="app",
            passed=is_up,
            detail=(
                f"Headscale container for '{self._service_name}' is "
                f"{'up' if is_up else 'not up'}."
            ),
            evidence_command=["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"],
        )


def _resource_id(compose_id: str) -> str:
    return f"dokploy-compose:{compose_id}:headscale"


def _docker_container_is_up(service_name: str) -> bool:
    result = subprocess.run(
        ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Status}}"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return False
    for line in result.stdout.splitlines():
        name, _, status = line.partition("\t")
        if service_name not in name:
            continue
        return status.startswith("Up ")
    return False


def _parse_resource_id(resource_id: str) -> str | None:
    prefix = "dokploy-compose:"
    suffix = ":headscale"
    if not resource_id.startswith(prefix) or not resource_id.endswith(suffix):
        return None
    compose_id = resource_id.removeprefix(prefix).removesuffix(suffix)
    return compose_id or None


def _pick_environment(project: DokployProjectSummary) -> DokployEnvironmentSummary | None:
    if not project.environments:
        return None
    for environment in project.environments:
        if environment.is_default:
            return environment
    return project.environments[0]


def _render_compose_file(
    service_name: str,
    hostname: str,
    secret_refs: tuple[str, ...],
    *,
    oidc_values: Mapping[str, str] | None = None,
    acme_staging: bool = False,
) -> RenderedCompose:
    admin_secret_ref, noise_secret_ref = secret_refs
    admin_env = _env_name_from_secret_ref(admin_secret_ref)
    noise_env = _env_name_from_secret_ref(noise_secret_ref)
    from dokploy_wizard.casdoor.clients import (
        HEADSCALE_OIDC_PLACEHOLDER_NAMES,
        HEADSCALE_OIDC_SENSITIVE_KEYS,
    )
    from dokploy_wizard.dokploy.casdoor_env import render_casdoor_env

    oidc_lines, oidc_specs, _ = render_casdoor_env(
        owner="headscale",
        values=oidc_values or {},
        env_order=HEADSCALE_OIDC_ENV_ORDER,
        sensitive_keys=HEADSCALE_OIDC_SENSITIVE_KEYS,
        placeholder_names=HEADSCALE_OIDC_PLACEHOLDER_NAMES,
        target_services=(service_name,),
    )
    volume_name = f"{service_name}-data"
    compose_file = (
        "services:\n"
        f"  {service_name}:\n"
        f"    image: {active_pinned_ref('headscale', 'headscale/headscale', 'v0.29.8')}\n"
        "    restart: unless-stopped\n"
        "    command: ['serve']\n"
        "    environment:\n"
        f"      HEADSCALE_SERVER_URL: https://{hostname}\n"
        "      HEADSCALE_LISTEN_ADDR: 0.0.0.0:8080\n"
        "      HEADSCALE_METRICS_LISTEN_ADDR: 0.0.0.0:9090\n"
        "      HEADSCALE_NOISE_PRIVATE_KEY_PATH: /var/lib/headscale/noise_private.key\n"
        "      HEADSCALE_PREFIXES_V4: 100.64.0.0/10\n"
        "      HEADSCALE_PREFIXES_ALLOCATION: sequential\n"
        "      HEADSCALE_DERP_URLS: https://controlplane.tailscale.com/derpmap/default\n"
        "      HEADSCALE_DISABLE_CHECK_UPDATES: 'true'\n"
        "      HEADSCALE_DATABASE_TYPE: sqlite\n"
        "      HEADSCALE_DATABASE_SQLITE_PATH: /var/lib/headscale/db.sqlite\n"
        "      HEADSCALE_UNIX_SOCKET: /var/run/headscale/headscale.sock\n"
        # The wizard's hosted-tailnet policy lane (ADR 0036 follow-up) owns
        # the policy document through `headscale policy set`, which the
        # server only accepts in database mode (measured at v0.29.8: file
        # mode answers "update is disabled for modes other than 'database'",
        # and the config enum is the literal "database" — "db" is rejected
        # with "no supported policy mode found in configuration").
        "      HEADSCALE_POLICY_MODE: database\n"
        "      HEADSCALE_LOG_FORMAT: text\n"
        "      HEADSCALE_LOG_LEVEL: info\n"
        "      HEADSCALE_DNS_OVERRIDE_LOCAL_DNS: 'false'\n"
        "      HEADSCALE_DNS_MAGIC_DNS: 'false'\n"
        f"      HEADSCALE_ADMIN_API_KEY: \"{_required_placeholder(admin_env)}\"\n"
        f"      HEADSCALE_NOISE_PRIVATE_KEY: \"{_required_placeholder(noise_env)}\"\n"
        + oidc_lines +
        # Plain HTTP/1.1 proxying is load-bearing here, not incidental
        # (measured 2026-12-13, defect ten): the TS2021 Noise handshake is an
        # HTTP/1.1 upgrade POST, Traefik passes it with the default scheme
        # (forcing --http1.1 got the Upgrade header to the handler; the h2
        # path loses it — RFC 9113 forbids connection-specific fields — so a
        # loadbalancer.server.scheme=h2c label would BREAK node login, not
        # fix it; it also can't help DERP, which is Tailscale's public map on
        # this box, HEADSCALE_DERP_URLS above). What does kill TS2021 is any
        # Cloudflare proxy/tunnel hop (pinned reverse-proxy doc + juanfont/
        # headscale#1468), which is why the pack's node login only works after
        # ADR 0029's grey-cloud cutover: DNS-only A here, Traefik on :443,
        # no CF hop.
        "    labels:\n"
        '      traefik.enable: "true"\n'
        f'      traefik.http.routers.{service_name}.entrypoints: "websecure"\n'
        f'      traefik.http.routers.{service_name}.rule: "Host(`{hostname}`)"\n'
        f'      traefik.http.routers.{service_name}.tls: "true"\n'
        f'      traefik.http.routers.{service_name}.tls.certresolver: letsencrypt\n'
        f'      traefik.http.services.{service_name}.loadbalancer.server.port: "8080"\n'
        "    expose:\n"
        "      - '8080'\n"
        f"    volumes:\n      - {volume_name}:/var/lib/headscale\n"
        "      - /var/run/headscale:/var/run/headscale\n"
        + (
            # ADR 0029 cutover trust: headscale fetches its OIDC discovery at
            # startup (the lane that made ADR 0020's rehearsal possible), and
            # on the staging issuer that fetch crash-looped the container
            # (measured at the production flip's resume pass). The bundle
            # overlays the system store file the Go binary already reads —
            # no env pin, distroless-safe.
            f"      - {STAGING_CA_BUNDLE_HOST_PATH}:{STAGING_CA_BUNDLE_STORE_OVERRIDE}:ro\n"
            if acme_staging
            else ""
        ) +
        "    networks:\n"
        "      - default\n"
        "      - dokploy-network\n"
        "volumes:\n"
        f"  {volume_name}:\n"
        "networks:\n"
        "  dokploy-network:\n"
        "    external: true\n"
    )
    return RenderedCompose(
        compose_file=compose_file,
        env_specs=(
            _headscale_env_spec(
                name=admin_env,
                value="change-me",
                target_services=(service_name,),
                source="headscale-admin-api-key",
            ),
            _headscale_env_spec(
                name=noise_env,
                value="change-me",
                target_services=(service_name,),
                source="headscale-noise-private-key",
            ),
            *oidc_specs,
        ),
    )


def _headscale_env_spec(
    *, name: str, value: str, target_services: tuple[str, ...], source: str
) -> DokployEnvSpec:
    return DokployEnvSpec(
        variable=DokployEnvVar(name=name, value=value, sensitive=True, source=source),
        owner="headscale",
        target_services=target_services,
        placeholder=_required_placeholder(name),
        required=True,
    )


def _required_placeholder(name: str) -> str:
    return f"${{{name}:?{name} is required}}"


def _env_name_from_secret_ref(secret_ref: str) -> str:
    return "".join(char if char.isalnum() else "_" for char in secret_ref).upper()


def _wait_for_headscale_health(
    service_name: str,
    url: str,
    *,
    attempts: int = 12,
    delay_seconds: float = 5.0,
) -> bool:
    for attempt in range(attempts):
        if _docker_container_is_up(service_name):
            return True
        if _http_health_check(url):
            return True
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    return False
