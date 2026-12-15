"""Dokploy-backed Matrix runtime backend."""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Protocol

from dokploy_wizard.casdoor.clients import (
    MATRIX_FRONT_DOOR_KEY,
    MATRIX_OIDC_AUTHORIZE_KEY,
    MATRIX_OIDC_ENV_ORDER,
    MATRIX_OIDC_ISSUER_KEY,
    MATRIX_OIDC_SCOPES_KEY,
    MATRIX_OIDC_TOKEN_KEY,
    MATRIX_OIDC_USERINFO_KEY,
)
from dokploy_wizard.core.models import PackSharedAllocation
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
from dokploy_wizard.packs.matrix.models import MatrixResourceRecord
from dokploy_wizard.packs.matrix.reconciler import MatrixError, _http_health_check
from dokploy_wizard.verification import ServiceVerificationResult, make_verification_result


class DokployMatrixApi(Protocol):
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


@dataclass(frozen=True)
class _ComposeLocator:
    project_id: str
    environment_id: str
    compose_id: str


class DokployMatrixBackend:
    def __init__(
        self,
        *,
        api_url: str,
        api_key: str,
        state_dir: Path,
        stack_name: str,
        hostname: str,
        shared_allocation: PackSharedAllocation,
        postgres_service_name: str,
        redis_service_name: str,
        secret_refs: tuple[str, ...],
        # ADR 0020 rung F (matrix joins the door): synthesized Casdoor OIDC
        # env values (casdoor/clients.federated_surface_values). Empty at
        # construction is the NORMAL fresh-install case — the seed lane runs
        # inside shared-core, which applies before every pack — so the map is
        # re-read from state at compose render time and the flip bakes in the
        # same pass (the coder/gitea/filex pattern).
        oidc_env: Mapping[str, str] | None = None,
        casdoor_hostname: str = "",
        casdoor_front_door: bool = False,
        client: DokployMatrixApi | None = None,
    ) -> None:
        self._state_dir = state_dir
        self._stack_name = stack_name
        self._compose_name = _service_name(stack_name)
        self._hostname = hostname
        self._shared_allocation = shared_allocation
        self._postgres_service_name = postgres_service_name
        self._redis_service_name = redis_service_name
        self._secret_refs = secret_refs
        self._client = client or make_token_client(api_url=api_url, api_key=api_key)
        self._applied_locator: _ComposeLocator | None = None
        self._created_in_process = False
        self._oidc_env = dict(oidc_env or {})
        self._casdoor_hostname = casdoor_hostname
        self._casdoor_front_door = casdoor_front_door

    def _federated_oidc_values(self) -> Mapping[str, str]:
        # Box-measured roster pass (ADR 0020): re-read the seed document on
        # EVERY render and let it win — the old empty-check missed the
        # already-seeded box whose snapshot carries OTHER surfaces' rows,
        # silently rendering a newly federated pack without the door.
        from dokploy_wizard.casdoor.clients import federated_surface_values

        _, _, tail = self._hostname.partition(".")
        self._oidc_env = (
            federated_surface_values(
                self._state_dir,
                casdoor_planned=self._casdoor_hostname != "",
                casdoor_hostname=self._casdoor_hostname,
                root_domain=tail or self._hostname,
                enabled_packs=("matrix",),
                front_door=self._casdoor_front_door,
                matrix_hostname=self._hostname,
            )
            or self._oidc_env
        )
        return self._oidc_env

    def get_service(self, resource_id: str) -> MatrixResourceRecord | None:
        compose_id = _parse_resource_id(resource_id, "service")
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return MatrixResourceRecord(
            resource_id=resource_id, resource_name=_service_name(self._stack_name)
        )

    def find_service_by_name(self, resource_name: str) -> MatrixResourceRecord | None:
        if resource_name != _service_name(self._stack_name):
            return None
        if self._created_in_process:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return MatrixResourceRecord(
            resource_id=_resource_id(locator.compose_id, "service"),
            resource_name=resource_name,
        )

    def create_service(
        self,
        *,
        resource_name: str,
        hostname: str,
        secret_refs: tuple[str, ...],
        shared_allocation: PackSharedAllocation,
        postgres_service_name: str,
        redis_service_name: str,
        data_resource_name: str,
    ) -> MatrixResourceRecord:
        if resource_name != _service_name(self._stack_name):
            raise MatrixError("Matrix service name does not match the active Dokploy plan.")
        self._validate_inputs(
            hostname=hostname,
            secret_refs=secret_refs,
            shared_allocation=shared_allocation,
            postgres_service_name=postgres_service_name,
            redis_service_name=redis_service_name,
            data_resource_name=data_resource_name,
        )
        locator = self._ensure_compose_applied()
        return MatrixResourceRecord(
            resource_id=_resource_id(locator.compose_id, "service"),
            resource_name=resource_name,
        )

    def get_persistent_data(self, resource_id: str) -> MatrixResourceRecord | None:
        compose_id = _parse_resource_id(resource_id, "data")
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return MatrixResourceRecord(
            resource_id=resource_id, resource_name=_data_name(self._stack_name)
        )

    def find_persistent_data_by_name(self, resource_name: str) -> MatrixResourceRecord | None:
        if resource_name != _data_name(self._stack_name):
            return None
        if self._created_in_process:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return MatrixResourceRecord(
            resource_id=_resource_id(locator.compose_id, "data"),
            resource_name=resource_name,
        )

    def create_persistent_data(self, resource_name: str) -> MatrixResourceRecord:
        if resource_name != _data_name(self._stack_name):
            raise MatrixError("Matrix data name does not match the active Dokploy plan.")
        locator = self._ensure_compose_applied()
        return MatrixResourceRecord(
            resource_id=_resource_id(locator.compose_id, "data"),
            resource_name=resource_name,
        )

    def check_health(self, *, service: MatrixResourceRecord, url: str) -> bool:
        # Box-measured (roster-8, defect eight): the old fast path passed on
        # the crash-loop's Up blips — a container flips Up (health:
        # starting) between restart attempts and the phase called that
        # healthy while Synapse was dying on a config error. Gate on the
        # served endpoint or Docker's own HEALTHY verdict, with a first-
        # boot grace (Synapse runs real schema preparation before it
        # binds), and no container-existence shortcut in between.
        del service
        deadline = time.monotonic() + _HEALTH_GRACE_SECONDS
        while True:
            if _http_health_check(url) or _docker_container_is_healthy(self._compose_name):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(10.0)

    def _validate_inputs(
        self,
        *,
        hostname: str,
        secret_refs: tuple[str, ...],
        shared_allocation: PackSharedAllocation,
        postgres_service_name: str,
        redis_service_name: str,
        data_resource_name: str,
    ) -> None:
        if hostname != self._hostname:
            raise MatrixError("Matrix hostname no longer matches the active Dokploy plan.")
        if secret_refs != self._secret_refs:
            raise MatrixError("Matrix secret refs no longer match the active Dokploy plan.")
        if shared_allocation != self._shared_allocation:
            raise MatrixError("Matrix shared allocation no longer matches the active Dokploy plan.")
        if postgres_service_name != self._postgres_service_name:
            raise MatrixError("Matrix postgres service binding no longer matches the active plan.")
        if redis_service_name != self._redis_service_name:
            raise MatrixError("Matrix redis service binding no longer matches the active plan.")
        if data_resource_name != _data_name(self._stack_name):
            raise MatrixError("Matrix data resource name no longer matches the active plan.")

    def _find_compose_locator(self) -> _ComposeLocator | None:
        if self._applied_locator is not None:
            return self._applied_locator
        try:
            projects = self._client.list_projects()
        except DokployApiError as error:
            raise MatrixError(str(error)) from error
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

    def _ensure_compose_applied(self) -> _ComposeLocator:
        # Roster-6 box receipts (defect six): the cache short-circuit must
        # mean "THIS process applied it", not "a locator is known" —
        # _find_compose_locator parks a merely-found locator here, and the
        # persistent-data resolution looks the compose up BEFORE the service
        # calls create_service, so every matrix re-apply after the original
        # create was swallowed and the DB compose froze at its 16:23Z bytes
        # while headscale (whose ensure never short-circuits on the cache)
        # converged on the same pass. Mirrors the coder lane's run-8 lesson
        # and the filex/gitea/moodle `and self._created_in_process` shape.
        if self._applied_locator is not None and self._created_in_process:
            return self._applied_locator
        compose_file = _render_compose_file(
            stack_name=self._stack_name,
            hostname=self._hostname,
            shared_allocation=self._shared_allocation,
            postgres_service_name=self._postgres_service_name,
            redis_service_name=self._redis_service_name,
            secret_refs=self._secret_refs,
            oidc_values=self._federated_oidc_values(),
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
                    if compose.name == self._compose_name:
                        locator = _ComposeLocator(
                            project_id=project.project_id,
                            environment_id=environment.environment_id,
                            compose_id=compose.compose_id,
                        )
                        applied = apply_compose_noop_guard(
                            rendered_compose=compose_file,
                            service_key=self._compose_name,
                            state_dir=self._state_dir,
                            client=self._client,
                            locator=locator,
                            compose_id=compose.compose_id,
                            title="dokploy-wizard matrix reconcile",
                            description="Update Matrix compose app",
                            verify_current=self._verify_current_service,
                            locator_factory=lambda compose_id: _ComposeLocator(
                                project_id=project.project_id,
                                environment_id=environment.environment_id,
                                compose_id=compose_id,
                            ),
                        )
                        self._created_in_process = True
                        self._applied_locator = applied.locator
                        return applied.locator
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
                    title="dokploy-wizard matrix reconcile",
                    description="Create Matrix compose app",
                )
                persist_compose_artifact_hash_if_checkpoint_present(
                    state_dir=self._state_dir,
                    service_key=self._compose_name,
                    rendered_compose=compose_file,
                )
                locator = _ComposeLocator(
                    project_id=project.project_id,
                    environment_id=environment.environment_id,
                    compose_id=created.compose_id,
                )
                self._created_in_process = True
                self._applied_locator = locator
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
                title="dokploy-wizard matrix reconcile",
                description="Create Matrix compose app",
            )
            persist_compose_artifact_hash_if_checkpoint_present(
                state_dir=self._state_dir,
                service_key=self._compose_name,
                rendered_compose=compose_file,
            )
        except DokployApiError as error:
            raise MatrixError(str(error)) from error
        locator = _ComposeLocator(
            project_id=created_project.project_id,
            environment_id=created_project.environment_id,
            compose_id=created_compose.compose_id,
        )
        self._created_in_process = True
        self._applied_locator = locator
        return locator

    def _verify_current_service(self) -> ServiceVerificationResult:
        is_up = _docker_container_is_up(self._compose_name)
        return make_verification_result(
            service_name=self._compose_name,
            tier="app",
            passed=is_up,
            detail=(
                f"Matrix container for '{self._compose_name}' is "
                f"{'up' if is_up else 'not up'}."
            ),
            evidence_command=["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"],
        )


def _pick_environment(project: DokployProjectSummary) -> DokployEnvironmentSummary | None:
    if not project.environments:
        return None
    for environment in project.environments:
        if environment.is_default:
            return environment
    return project.environments[0]


def _service_name(stack_name: str) -> str:
    return f"{stack_name}-matrix"


def _data_name(stack_name: str) -> str:
    return f"{stack_name}-matrix-data"


def _resource_id(compose_id: str, kind: str) -> str:
    return f"dokploy-compose:{compose_id}:matrix-{kind}"


# First-boot window for the health gate: Synapse prepares the schema and
# rewrites the config drop-in before it binds (box-measured at v1.167.0).
_HEALTH_GRACE_SECONDS = 180.0


def _docker_container_is_healthy(compose_name: str) -> bool:
    """True only on Docker's HEALTHY verdict — not an Up blip."""
    return _docker_container_status_matches(compose_name, lambda status: "(healthy)" in status)


def _docker_container_is_up(compose_name: str) -> bool:
    return _docker_container_status_matches(compose_name, lambda status: status.startswith("Up"))


def _docker_container_status_matches(
    compose_name: str, predicate: Callable[[str], bool]
) -> bool:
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
        if compose_name not in name:
            continue
        return bool(predicate(status))
    return False


def _parse_resource_id(resource_id: str, kind: str) -> str | None:
    prefix = "dokploy-compose:"
    suffix = f":matrix-{kind}"
    if not resource_id.startswith(prefix) or not resource_id.endswith(suffix):
        return None
    compose_id = resource_id.removeprefix(prefix).removesuffix(suffix)
    return compose_id or None


def _sh_config_arg(line: str) -> str:
    """Shell-quote one YAML drop-in line for the boot-time printf.

    Lines carrying $ must ride in sh DOUBLE quotes so the boot shell expands
    them (the secret env values); every other line rides single quotes. No
    line here contains double quotes, backslashes, or backticks, so no
    further escaping is possible or needed.
    """
    if "$" in line:
        return f'"{line}"'
    return "'" + line.replace("'", "'\\''") + "'"


def _oidc_config_lines(values: Mapping[str, str]) -> list[str]:
    """Synapse --config-path lines for the Casdoor door (ADR 0020 roster-5).

    The provider claims ride the CURRENT Synapse mapping module
    (JinjaOidcMappingProvider): the ``claims:`` block this lane first shipped
    with is dead config at the pin, and with ``openid`` in scopes Synapse maps
    from the id_token alone unless ``user_profile_method`` forces the
    userinfo call — Casdoor's /api/userinfo is the endpoint that actually
    carries ``preferred_username`` (its id_token, in the default JWT format,
    names the login ``name``). userinfo also makes email_verified observable
    rather than assumed (research: userinfo omits it when false).
    """
    issuer = values.get(MATRIX_OIDC_ISSUER_KEY, "")
    if issuer == "":
        return []
    scopes = ", ".join(values.get(MATRIX_OIDC_SCOPES_KEY, "openid profile email").split())
    lines = [
        "oidc_providers:",
        "- idp_id: casdoor",
        # idp_name is a REQUIRED provider property (box-measured crash:
        # "'idp_name' is a required property" — the provider's human label).
        "  idp_name: Casdoor",
        "  issuer: '" + issuer + "'",
        "  authorization_endpoint: '"
        + values.get(MATRIX_OIDC_AUTHORIZE_KEY, "")
        + "'",
        "  token_endpoint: '" + values.get(MATRIX_OIDC_TOKEN_KEY, "") + "'",
        "  userinfo_endpoint: '" + values.get(MATRIX_OIDC_USERINFO_KEY, "") + "'",
        # Secrets expand from the container env at boot — the compose text
        # never carries them (ADR 0006 artifact scan).
        "  client_id: '$MATRIX_CASDOOR_CLIENT_ID'",
        "  client_secret: '$MATRIX_CASDOOR_CLIENT_SECRET'",
        "  scopes: [" + scopes + "]",
        "  user_profile_method: userinfo_endpoint",
        "  bypass_confirmation: true",
        "  user_mapping_provider:",
        "    module: synapse.handlers.oidc.JinjaOidcMappingProvider",
        "    config:",
        # Jinja braces ride YAML double quotes: an apostrophe inside an
        # sh-single-quoted printf arg would need quoting games.
        '      subject_template: "{{ user.sub }}"',
        # The one-ID keystone: the door's login name becomes the MXID
        # localpart (@nina:matrix.<root>) so a roster user is one person
        # everywhere. preferred_username is native in Casdoor's userinfo.
        '      localpart_template: "{{ user.preferred_username }}"',
        '      email_template: "{{ user.email }}"',
    ]
    if MATRIX_FRONT_DOOR_KEY in values:
        # Front-door weld (same posture as Coder/Gitea): no local passwords.
        # password_config REPLACES wholesale in the shallow merge, and the
        # generated base file sets no login password we are orphaning.
        lines.extend(["password_config:", "  enabled: false"])
    return lines


def _start_script(oidc_lines: list[str]) -> str:
    """One-argv-slot boot script: guard-generate, rewrite drop-in, run both."""
    config_lines = [
        # The generated base homeserver.yaml defaults to SQLite; this box
        # provisioned real Postgres for matrix at shared-core time, and the
        # shallow merge replaces the database section wholesale.
        "database:",
        "  name: psycopg2",
        "  args:",
        "    user: '$POSTGRES_USER'",
        "    password: '$POSTGRES_PASSWORD'",
        "    database: '$POSTGRES_DB'",
        "    host: '$POSTGRES_HOST'",
        "    port: 5432",
        "    cp_min: 5",
        "    cp_max: 10",
        "redis:",
        "  enabled: true",
        "  host: '$REDIS_HOST'",
        "  port: 6379",
        # Present with or without the door: the seed/registration lane
        # authenticates with this secret over HTTP even when the UI is welded.
        "registration_shared_secret: '$SYNAPSE_REGISTRATION_SHARED_SECRET'",
        "macaroon_secret_key: '$SYNAPSE_MACAROON_SECRET_KEY'",
    ]
    rendered = " ".join(
        _sh_config_arg(line) for line in config_lines + oidc_lines
    )
    # Compose-spec interpolation runs on EVERY service value, command
    # included (roster-7 box receipts: '$POSTGRES_USER' reached the container
    # already expanded to '' — Dokploy doubles '$' in its own injected
    # labels for the same reason). '$$' survives to the shell as '$', where
    # the boot expansion from container env is what we actually want; it
    # also keeps secret values out of the on-disk compose (what compose
    # interpolated there, the artifact scan would read verbatim).
    rendered = rendered.replace("$", "$$")
    return (
        "if [ ! -f /data/homeserver.yaml ]; then /start.py generate; fi"
        " && printf '%s\\n' "
        + rendered
        + " > /data/casdoor-oidc.yaml"
        " && exec /start.py run -c /data/homeserver.yaml -c /data/casdoor-oidc.yaml"
    )


def _render_compose_file(
    *,
    stack_name: str,
    hostname: str,
    shared_allocation: PackSharedAllocation,
    postgres_service_name: str,
    redis_service_name: str,
    secret_refs: tuple[str, ...],
    oidc_values: Mapping[str, str] | None = None,
) -> RenderedCompose:
    registration_secret_ref, macaroon_secret_ref = secret_refs
    service_name = _service_name(stack_name)
    data_name = _data_name(stack_name)
    from dokploy_wizard.casdoor.clients import (
        MATRIX_OIDC_PLACEHOLDER_NAMES,
        MATRIX_OIDC_SENSITIVE_KEYS,
    )
    from dokploy_wizard.dokploy.casdoor_env import render_casdoor_env

    oidc_lines, oidc_specs, _ = render_casdoor_env(
        owner="matrix",
        values=oidc_values or {},
        env_order=MATRIX_OIDC_ENV_ORDER,
        sensitive_keys=MATRIX_OIDC_SENSITIVE_KEYS,
        placeholder_names=MATRIX_OIDC_PLACEHOLDER_NAMES,
        target_services=(service_name,),
    )
    postgres = shared_allocation.postgres
    redis = shared_allocation.redis
    postgres_password_env = (
        _env_name_from_secret_ref(postgres.password_secret_ref) if postgres else ""
    )
    redis_password_env = _env_name_from_secret_ref(redis.password_secret_ref) if redis else ""
    registration_env = _env_name_from_secret_ref(registration_secret_ref)
    macaroon_env = _env_name_from_secret_ref(macaroon_secret_ref)
    if postgres is None or redis is None:
        raise MatrixError(
            "Matrix compose rendering requires postgres and redis shared allocations."
        )
    oidc_lines_text = _oidc_config_lines(oidc_values or {})
    compose_file = (
        "services:\n"
        f"  {service_name}:\n"
        # Roster-5 doc receipts (ADR 0020): pin the image we verified the
        # config lane against — the env story changed once already (the
        # generate-config-on-the-fly mode was REMOVED in Synapse v1.11).
        f"    image: {active_pinned_ref('synapse', 'matrixdotorg/synapse', 'v1.167.0')}\n"
        "    restart: unless-stopped\n"
        '    entrypoint: ["/bin/sh", "-c"]\n'
        # Single-element flow list, deliberately: compose itself (not
        # Dokploy) shell-lexes a STRING command into argv, and the image
        # ENTRYPOINT is /start.py with no shell — so the script rides one
        # argv slot to the explicit sh -c entrypoint. The script: generate
        # the base config on first boot, rewrite the wizard's config drop-in
        # from the container env on EVERY boot (rotation converges), then
        # run Synapse over both files — Synapse shallow-merges successive
        # --config-path arguments, which is the only supported way to move
        # homeserver.yaml off SQLite and add oidc_providers without a
        # generic env lane (the image reads a fixed env allowlist only).
        "    command: [" + json.dumps(_start_script(oidc_lines_text)) + "]\n"
        "    environment:\n"
        f"      SYNAPSE_SERVER_NAME: {hostname}\n"
        "      SYNAPSE_REPORT_STATS: 'no'\n"
        "      SYNAPSE_CONFIG_PATH: /data/homeserver.yaml\n"
        f"      POSTGRES_HOST: {postgres_service_name}\n"
        f"      POSTGRES_DB: {postgres.database_name}\n"
        f"      POSTGRES_USER: {postgres.user_name}\n"
        f"      POSTGRES_PASSWORD: \"{_required_placeholder(postgres_password_env)}\"\n"
        f"      REDIS_HOST: {redis_service_name}\n"
        f"      REDIS_PASSWORD: \"{_required_placeholder(redis_password_env)}\"\n"
        f"      SYNAPSE_REGISTRATION_SHARED_SECRET: \"{_required_placeholder(registration_env)}\"\n"
        f"      SYNAPSE_MACAROON_SECRET_KEY: \"{_required_placeholder(macaroon_env)}\"\n"
        + oidc_lines +
        # The edge route. Matrix's render shipped ZERO traefik labels from
        # initial import (git-blame-verified): every matrix URL ever asked
        # answered Traefik's bare 404 because there was no router at all,
        # and the blip-gate never probed the endpoint to find out. The
        # headscale render (box-proven green on openmerge.me) is the
        # pattern of record.
        "    labels:\n"
        '      traefik.enable: "true"\n'
        f'      traefik.http.routers.{service_name}.entrypoints: "websecure"\n'
        f'      traefik.http.routers.{service_name}.rule: "Host(`{hostname}`)"\n'
        f'      traefik.http.routers.{service_name}.tls: "true"\n'
        f'      traefik.http.routers.{service_name}.tls.certresolver: letsencrypt\n'
        f'      traefik.http.services.{service_name}.loadbalancer.server.port: "8008"\n'
        "    expose:\n"
        "      - '8008'\n"
        "    healthcheck:\n"
        # The slim image ships neither wget nor curl (box-measured exit
        # 127); python3 is the one interpreter the image guarantees.
        "      test: ['CMD', 'python3', '-c', 'import urllib.request as u; "
        "u.urlopen(\"http://127.0.0.1:8008/_matrix/client/versions\", timeout=4)']\n"
        "      interval: 30s\n"
        "      timeout: 5s\n"
        "      retries: 5\n"
        # The shared overlay is where postgres/redis answer at their service
        # names (roster-8 box receipts: the doorless-first matrix render
        # joined only its project network, and psycopg2 died translating
        # the host name). Same join every DB-consuming pack render ships.
        "    networks:\n"
        "      - default\n"
        "      - dokploy-network\n"
        "      - shared\n"
        f"    volumes:\n      - {data_name}:/data\n"
        "volumes:\n"
        f"  {data_name}:\n"
        "networks:\n"
        "  dokploy-network:\n"
        "    external: true\n"
        "  shared:\n"
        "    external: true\n"
        f"    name: {stack_name}-shared\n"
    )
    return RenderedCompose(
        compose_file=compose_file,
        env_specs=(
            _matrix_env_spec(
                name=postgres_password_env,
                value="change-me",
                target_services=(service_name,),
                source="matrix-postgres-password",
            ),
            _matrix_env_spec(
                name=redis_password_env,
                value="change-me",
                target_services=(service_name,),
                source="matrix-redis-password",
            ),
            _matrix_env_spec(
                name=registration_env,
                value="change-me",
                target_services=(service_name,),
                source="matrix-registration-shared-secret",
            ),
            _matrix_env_spec(
                name=macaroon_env,
                value="change-me",
                target_services=(service_name,),
                source="matrix-macaroon-secret-key",
            ),
            *oidc_specs,
        ),
    )


def _matrix_env_spec(
    *, name: str, value: str, target_services: tuple[str, ...], source: str
) -> DokployEnvSpec:
    return DokployEnvSpec(
        variable=DokployEnvVar(name=name, value=value, sensitive=True, source=source),
        owner="matrix",
        target_services=target_services,
        placeholder=_required_placeholder(name),
        required=True,
    )


def _required_placeholder(name: str) -> str:
    return f"${{{name}:?{name} is required}}"


def _env_name_from_secret_ref(secret_ref: str) -> str:
    return "".join(char if char.isalnum() else "_" for char in secret_ref).upper()
