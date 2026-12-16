# ruff: noqa: E501
"""Dokploy-backed Moodle runtime backend."""

from __future__ import annotations

import re
import shlex
import ssl
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib import error as urlerror
from urllib import parse
from urllib import request as urlrequest

from dokploy_wizard.core.models import SharedPostgresAllocation
from dokploy_wizard.dokploy.cli_client import make_token_client
from dokploy_wizard.dokploy.client import (
    DokployApiError,
    DokployComposeRecord,
    DokployCreatedProject,
    DokployDeployResult,
    DokployEnvironmentSummary,
    DokployProjectSummary,
    DokployScheduleRecord,
)
from dokploy_wizard.dokploy.compose_noop import (
    apply_compose_noop_guard,
    apply_rendered_compose_to_existing,
    persist_compose_artifact_hash,
)
from dokploy_wizard.dokploy.env_spec import DokployEnvSpec, DokployEnvVar, RenderedCompose
from dokploy_wizard.image_pins import active_pinned_ref
from dokploy_wizard.packs.moodle import MoodleError, MoodleResourceRecord
from dokploy_wizard.verification import ServiceVerificationResult

_DEFAULT_SHARED_SERVICE_PASSWORD = "change-me"
_DEFAULT_MOODLE_FULLNAME = "Moodle"
_DEFAULT_MOODLE_SHORTNAME = "Moodle"
_DEFAULT_MOODLE_CRON = "* * * * *"
_DEFAULT_MOODLE_CRON_TIMEZONE = "UTC"
_DEFAULT_MOODLE_UPGRADE_RETRY_ATTEMPTS = 36
_DEFAULT_MOODLE_UPGRADE_RETRY_DELAY_SECONDS = 5.0
_DEFAULT_MOODLE_CONFIG_CACHE = "/var/moodledata/config.php"

# ADR 0020 rung F (moodle joins the door). Measured (MOODLE_405_STABLE):
# the issuer row set is the API — mdl_oauth2_issuer + one mdl_oauth2_endpoint
# row per `<type>_endpoint` + mdl_oauth2_user_field_mapping (externalfield is
# matched against the USERINFO response only; id_token claims are never read,
# MDL-75039 open). servicetype NULL is the generic ("custom") service class,
# which speaks plain OIDC. showonloginpage=2 is LOGINONLY: the button shows,
# the issuer stays out of service pickers. requireconfirmation=0 is the
# silent link/create lane (no SMTP round). The callback is the fixed
# /admin/oauth2callback.php (OAuth2::callback_url, lib/oauthlib.php).
_MOODLE_ISSUER_NAME = "Casdoor"
_MOODLE_OIDC_CALLBACK_PATH = "/admin/oauth2callback.php"
_MOODLE_LOGIN_BUTTON_TEXT = "Sign in with Casdoor"


def _pg_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _casdoor_issuer_statements(
    *,
    client_id: str,
    client_secret: str,
    origin: str,
    redirect_uri: str,
    front_door: bool,
    admin_username: str,
) -> list[str]:
    """The converge-first SQL for the Casdoor issuer (Postgres dialect).

    Every statement is a no-op on drift (guarded inserts, idempotent updates)
    so the lane re-runs from the identity timer and plain modify passes alike.
    The auth/plugin enablement rides mdl_config directly — set_config's cache
    invalidation is replaced by the trailing purge_caches.php call appended to
    the last statement (measured: plain SQL writes skip it).
    """
    admin_ref = f"(select id from mdl_user where username = {_pg_quote(admin_username)})"
    now = "extract(epoch from now())::bigint"
    issuer_select = (
        f"select id from mdl_oauth2_issuer where lower(name) = lower({_pg_quote(_MOODLE_ISSUER_NAME)})"
    )
    statements = [
        # The issuer row: create-if-absent, then converge the credential pair
        # and the login posture (server-wins adoption, same as every surface).
        (
            "insert into mdl_oauth2_issuer (timecreated, timemodified, usermodified, name,"
            " image, baseurl, clientid, clientsecret, loginscopes, loginscopesoffline,"
            " loginparams, loginparamsoffline, alloweddomains, enabled, showonloginpage,"
            " basicauth, sortorder, requireconfirmation, servicetype, loginpagename)"
            f" select {now}, {now}, {admin_ref}, {_pg_quote(_MOODLE_ISSUER_NAME)}, '', '',"
            f" {_pg_quote(client_id)}, {_pg_quote(client_secret)},"
            " 'openid profile email', 'openid profile email', '', '', '', 1, 2, 0, 0, 0, NULL,"
            f" {_pg_quote(_MOODLE_LOGIN_BUTTON_TEXT)}"
            f" where not exists ({issuer_select})"
        ),
        (
            "update mdl_oauth2_issuer set timemodified = "
            f"{now}, usermodified = {admin_ref}, clientid = {_pg_quote(client_id)},"
            " clientsecret = "
            f"{_pg_quote(client_secret)}, loginscopes = 'openid profile email',"
            " loginscopesoffline = "
            "'openid profile email', enabled = 1, showonloginpage = 2, requireconfirmation = 0,"
            f" loginpagename = {_pg_quote(_MOODLE_LOGIN_BUTTON_TEXT)}"
            f" where lower(name) = lower({_pg_quote(_MOODLE_ISSUER_NAME)})"
        ),
    ]
    # Endpoint trio pinned explicitly (create-time discovery is one-shot and
    # update never re-runs it — MDL-61880): the /api-prefixed spellings the
    # litellm lane measured; the SPA-shell /login/oauth answers would exchange
    # HTML, not JSON.
    for name, path in (
        ("authorization_endpoint", "/login/oauth/authorize"),
        ("token_endpoint", "/api/login/oauth/access_token"),
        ("userinfo_endpoint", "/api/userinfo"),
    ):
        statements.append(
            "insert into mdl_oauth2_endpoint (timecreated, timemodified, usermodified,"
            " issuerid, name, url)"
            f" select {now}, {now}, {admin_ref}, ({issuer_select}),"
            f" {_pg_quote(name)}, {_pg_quote(origin + path)}"
            " where not exists (select 1 from mdl_oauth2_endpoint e"
            " join mdl_oauth2_issuer i on i.id = e.issuerid"
            f" where lower(i.name) = lower({_pg_quote(_MOODLE_ISSUER_NAME)})"
            f" and e.name = {_pg_quote(name)})"
        )
        statements.append(
            "update mdl_oauth2_endpoint set url = "
            f"{_pg_quote(origin + path)}"
            " where name = "
            f"{_pg_quote(name)} and issuerid = ({issuer_select})"
        )
    # Claim map: userinfo keys → user fields (externalfield is free-form;
    # these are the Casdoor answer under the app's Name/Email/Groups
    # whitelist — correction 13's Title-case contract surfaces them lower-case
    # on the OIDC lane, same claims every other consumes).
    for external, internal in (
        ("email", "email"),
        ("preferred_username", "username"),
        ("name", "firstname"),
    ):
        statements.append(
            "insert into mdl_oauth2_user_field_mapping (timecreated, timemodified,"
            " usermodified, issuerid, externalfield, internalfield)"
            f" select {now}, {now}, {admin_ref}, ({issuer_select}),"
            f" {_pg_quote(external)}, {_pg_quote(internal)}"
            " where not exists (select 1 from mdl_oauth2_user_field_mapping m"
            " join mdl_oauth2_issuer i on i.id = m.issuerid"
            f" where lower(i.name) = lower({_pg_quote(_MOODLE_ISSUER_NAME)})"
            f" and m.internalfield = {_pg_quote(internal)})"
        )
    # Enable the plugin (append-only, idempotent) and keep account creation
    # open; under the front door the manual password form hides — break-glass
    # stays one `cfg.php --name=showloginform --set=1` away, exactly the
    # posture the coder weld documents.
    statements.append(
        "update mdl_config set value = case when value is null or value = '' then 'oauth2'"
        " when string_to_array(value, ',') && array['oauth2'] then value"
        " else value || ',oauth2' end"
        " where name = 'auth'"
    )
    statements.append(
        "insert into mdl_config (name, value) values ('authpreventaccountcreation', '0')"
        " on conflict (name) do update set value = '0'"
    )
    if front_door:
        statements.append(
            "insert into mdl_config (name, value) values ('showloginform', '0')"
            " on conflict (name) do update set value = '0'"
        )
    return statements
_DEFAULT_MOODLE_DATAROOT = "/var/moodledata/files"
_DEFAULT_MOODLE_DOCROOT = "/var/www/html"
_DEFAULT_MOODLE_SOURCE_REF = "MOODLE_500_STABLE"
_DEFAULT_TRUSTED_PROXIES = "127.0.0.1/32,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
_MOODLE_UPGRADE_IN_PROGRESS_TEXT = "Site is being upgraded, please retry later"
_DEFAULT_MOODLE_PLUGIN_PARENT_PATHS = (
    "/var/www/html/admin/tool",
    "/var/www/html/assign/feedback",
    "/var/www/html/assign/submission",
    "/var/www/html/auth",
    "/var/www/html/availability/condition",
    "/var/www/html/badges",
    "/var/www/html/blocks",
    "/var/www/html/course/format",
    "/var/www/html/dataformat",
    "/var/www/html/editor",
    "/var/www/html/enrol",
    "/var/www/html/filter",
    "/var/www/html/grade/export",
    "/var/www/html/grade/import",
    "/var/www/html/grade/report",
    "/var/www/html/local",
    "/var/www/html/mod",
    "/var/www/html/payment/gateway",
    "/var/www/html/plagiarism",
    "/var/www/html/portfolio",
    "/var/www/html/profile/field",
    "/var/www/html/question/behaviour",
    "/var/www/html/question/format",
    "/var/www/html/question/type",
    "/var/www/html/report",
    "/var/www/html/repository",
    "/var/www/html/search/engine",
    "/var/www/html/theme",
    "/var/www/html/webservice",
)


class DokployMoodleApi(Protocol):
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

    def list_compose_schedules(self, *, compose_id: str) -> tuple[DokployScheduleRecord, ...]: ...

    def create_schedule(
        self,
        *,
        name: str,
        compose_id: str,
        service_name: str,
        cron_expression: str,
        timezone: str,
        shell_type: str,
        command: str,
        enabled: bool,
    ) -> DokployScheduleRecord: ...

    def update_schedule(
        self,
        *,
        schedule_id: str,
        name: str,
        compose_id: str,
        service_name: str,
        cron_expression: str,
        timezone: str,
        shell_type: str,
        command: str,
        enabled: bool,
    ) -> DokployScheduleRecord: ...


@dataclass(frozen=True)
class _ComposeLocator:
    project_id: str
    environment_id: str
    compose_id: str


class DokployMoodleBackend:
    def __init__(
        self,
        *,
        api_url: str,
        api_key: str,
        stack_name: str,
        hostname: str,
        admin_email: str,
        admin_password: str,
        postgres_service_name: str,
        postgres: SharedPostgresAllocation,
        smtp_host: str | None = None,
        smtp_port: int | None = None,
        smtp_from_address: str | None = None,
        moodle_cron: str = _DEFAULT_MOODLE_CRON,
        moodle_cron_timezone: str = _DEFAULT_MOODLE_CRON_TIMEZONE,
        state_dir: Path = Path(".dokploy-wizard-state"),
        # ADR 0020 rung F (moodle joins the door): the issuer row lives in
        # Moodle's own database, so there is no compose env block here — the
        # lane below reads the seed document and writes the rows. These two
        # carry the door's identity into the SQL (issuer origin + the weld
        # that hides the manual login form).
        casdoor_hostname: str = "",
        casdoor_front_door: bool = False,
        client: DokployMoodleApi | None = None,
    ) -> None:
        self._stack_name = stack_name
        self._compose_name = _service_name(stack_name)
        self._hostname = hostname
        self._admin_email = admin_email
        self._admin_password = admin_password
        self._postgres_service_name = postgres_service_name
        self._postgres = postgres
        self._smtp_host = smtp_host
        self._smtp_port = smtp_port
        self._smtp_from_address = smtp_from_address
        self._moodle_cron = moodle_cron
        self._moodle_cron_timezone = moodle_cron_timezone
        self._state_dir = state_dir
        self._casdoor_hostname = casdoor_hostname
        self._casdoor_front_door = casdoor_front_door
        self._client = client or make_token_client(api_url=api_url, api_key=api_key)
        self._applied_locator: _ComposeLocator | None = None
        self._created_in_process = False
        # Notes minted by the compose no-op guard's verify call (see
        # `_take_deferred_bootstrap_notes`); handed to the next full call.
        self._deferred_bootstrap_notes: list[str] = []

    def get_service(self, resource_id: str) -> MoodleResourceRecord | None:
        compose_id = _parse_resource_id(resource_id, "service")
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return MoodleResourceRecord(
            resource_id=resource_id,
            resource_name=_service_name(self._stack_name),
        )

    def find_service_by_name(self, resource_name: str) -> MoodleResourceRecord | None:
        if resource_name != _service_name(self._stack_name):
            return None
        if self._created_in_process:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return MoodleResourceRecord(
            resource_id=_resource_id(locator.compose_id, "service"),
            resource_name=resource_name,
        )

    def create_service(self, **kwargs: object) -> MoodleResourceRecord:
        resource_name = str(kwargs["resource_name"])
        hostname = str(kwargs["hostname"])
        postgres_service_name = str(kwargs["postgres_service_name"])
        postgres = kwargs["postgres"]
        data_resource_name = str(kwargs["data_resource_name"])
        if resource_name != _service_name(self._stack_name):
            raise MoodleError("Moodle service name does not match the active Dokploy plan.")
        if hostname != self._hostname:
            raise MoodleError("Moodle hostname no longer matches the active Dokploy plan.")
        if postgres_service_name != self._postgres_service_name or postgres != self._postgres:
            raise MoodleError("Moodle postgres inputs no longer match the active Dokploy plan.")
        if data_resource_name != _data_name(self._stack_name):
            raise MoodleError("Moodle data resource name does not match the active Dokploy plan.")
        locator = self._ensure_compose_applied()
        return MoodleResourceRecord(
            resource_id=_resource_id(locator.compose_id, "service"),
            resource_name=resource_name,
        )

    def update_service(self, **kwargs: object) -> MoodleResourceRecord:
        kwargs.pop("resource_id", None)
        return self.create_service(**kwargs)

    def get_persistent_data(self, resource_id: str) -> MoodleResourceRecord | None:
        compose_id = _parse_resource_id(resource_id, "data")
        if compose_id is None:
            return None
        locator = self._find_compose_locator()
        if locator is None or locator.compose_id != compose_id:
            return None
        return MoodleResourceRecord(
            resource_id=resource_id,
            resource_name=_data_name(self._stack_name),
        )

    def find_persistent_data_by_name(self, resource_name: str) -> MoodleResourceRecord | None:
        if resource_name != _data_name(self._stack_name):
            return None
        if self._created_in_process:
            return None
        locator = self._find_compose_locator()
        if locator is None:
            return None
        return MoodleResourceRecord(
            resource_id=_resource_id(locator.compose_id, "data"),
            resource_name=resource_name,
        )

    def create_persistent_data(self, resource_name: str) -> MoodleResourceRecord:
        if resource_name != _data_name(self._stack_name):
            raise MoodleError("Moodle data name does not match the active Dokploy plan.")
        locator = self._ensure_compose_applied()
        return MoodleResourceRecord(
            resource_id=_resource_id(locator.compose_id, "data"),
            resource_name=resource_name,
        )

    def check_health(self, *, service: MoodleResourceRecord, url: str) -> bool:
        del service
        if _local_https_health_check(url):
            return True
        if _public_https_health_check(url):
            return True
        if self._created_in_process:
            return _wait_for_public_https_health(url)
        return False

    def ensure_application_ready(self) -> tuple[str, ...]:
        container_name = (
            _wait_for_container_name(_service_name(self._stack_name))
            if self._created_in_process
            else _find_container_name(_service_name(self._stack_name))
        )
        if container_name is None:
            raise MoodleError("Moodle container is not running; cannot finish application bootstrap.")
        _prepare_moodle_runtime(container_name)
        notes: list[str] = self._take_deferred_bootstrap_notes()
        if _moodle_is_initialized(container_name):
            notes.append("Moodle already initialized; skipped CLI install.")
        else:
            _install_moodle(
                container_name=container_name,
                hostname=self._hostname,
                postgres_service_name=self._postgres_service_name,
                postgres=self._postgres,
                admin_email=self._admin_email,
                admin_password=self._admin_password,
            )
            _repair_moodle_config_file(container_name, f"{_DEFAULT_MOODLE_DOCROOT}/config.php")
            _persist_moodle_config(container_name)
            _wait_for_local_https_health(f"https://{self._hostname}/login/index.php")
            notes.append("Installed Moodle via admin/cli/install.php.")
        if self._smtp_host is not None and self._smtp_port is not None and self._smtp_from_address is not None:
            _configure_moodle_smtp(
                container_name,
                smtp_host=self._smtp_host,
                smtp_port=self._smtp_port,
                from_address=self._smtp_from_address,
            )
            notes.append(f"Configured Moodle outbound mail via '{self._smtp_host}:{self._smtp_port}'.")
        issuer_note = self._ensure_casdoor_issuer(container_name)
        if issuer_note is not None:
            notes.append(issuer_note)
        try:
            self._ensure_moodle_cron_schedule()
        except DokployApiError as error:
            notes.append(
                "Skipped Moodle cron schedule reconciliation because Dokploy schedule auth is "
                f"not available yet: {error}"
            )
        else:
            notes.append(
                f"Ensured managed Moodle cron schedule '{_cron_schedule_name(self._stack_name)}'."
            )
        return tuple(notes)

    def _ensure_casdoor_issuer(self, container_name: str) -> str | None:
        """Bake the Casdoor OIDC issuer into Moodle's own database.

        Measured (MOODLE_405_STABLE source, Dec 2026): issuer provisioning has
        NO admin CLI and NO webservice — the rows ARE the API
        (`mdl_oauth2_issuer` / `mdl_oauth2_endpoint` / `mdl_oauth2_user_field_
        mapping`, no JSON columns; the `endpoints`-JSON layout is the never-
        shipped MDL-39593 proposal). The callback is /admin/oauth2callback.php
        (NOT the plausible /auth/oauth2/callback.php — 404 on every branch
        3.4→5.3). requireconfirmation=0 is the silent lane: an existing manual
        account links by email on first OIDC login, an unknown door user gets
        a confirmed `auth='oauth2'` account on the spot — no SMTP confirm
        round needed. Endpoint URLs ride the door's public HTTPS origin
        (validators demand https; the exchange leaves the container through
        the tunnel edge, same lane as the other surfaces). Same psql-on-
        shared-postgres channel the coder door-conversion weld runs.
        """
        from dokploy_wizard.casdoor.clients import surface_credentials

        credential = surface_credentials(self._state_dir).get("moodle")
        if credential is None or self._casdoor_hostname == "":
            return None
        redirect_uris = credential.redirect_uris or ()
        if not redirect_uris:
            return None
        from dokploy_wizard.dokploy.gitea import _find_running_container, _weld_psql

        service_name = f"{self._stack_name}-shared-postgres"
        container_id = _find_running_container(service_name)
        if container_id is None:
            return (
                "Skipped Moodle Casdoor issuer: no running container for "
                f"'{service_name}'."
            )
        origin = f"https://{self._casdoor_hostname}"
        statements = _casdoor_issuer_statements(
            client_id=credential.client_id,
            client_secret=credential.client_secret,
            origin=origin,
            redirect_uri=redirect_uris[0],
            front_door=self._casdoor_front_door,
            admin_username=_moodle_admin_username_from_email(self._admin_email),
        )
        try:
            for statement in statements:
                _weld_psql(container_id, self._postgres.database_name, statement)
        except RuntimeError as error:
            return f"Skipped Moodle Casdoor issuer: {error}"
        return (
            "Baked the Casdoor OIDC issuer into Moodle "
            f"(callback {redirect_uris[0]}, userinfo {origin}/api/userinfo)."
        )

    def _find_compose_locator(self) -> _ComposeLocator | None:
        if self._applied_locator is not None:
            return self._applied_locator
        try:
            projects = self._client.list_projects()
        except DokployApiError as error:
            raise MoodleError(str(error)) from error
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
        if self._applied_locator is not None and self._created_in_process:
            return self._applied_locator
        compose_file = _render_compose_file(
            stack_name=self._stack_name,
            hostname=self._hostname,
            postgres_service_name=self._postgres_service_name,
            postgres=self._postgres,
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
                    title="dokploy-wizard moodle reconcile",
                    description="Update Moodle compose app",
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
                            title="dokploy-wizard moodle reconcile",
                            description="Update Moodle compose app",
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
                    title="dokploy-wizard moodle reconcile",
                    description="Create Moodle compose app",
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
                title="dokploy-wizard moodle reconcile",
                description="Create Moodle compose app",
            )
        except DokployApiError as error:
            raise MoodleError(str(error)) from error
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

    def _verify_current_application(self) -> ServiceVerificationResult:
        try:
            bootstrap_notes = self.ensure_application_ready()
        except MoodleError as error:
            return ServiceVerificationResult(
                service_name=self._compose_name,
                tier="app",
                status="fail",
                detail=str(error),
            )
        # Side effects done, narration owed: hold the notes for the next
        # note-keeping call (see `_take_deferred_bootstrap_notes`).
        self._deferred_bootstrap_notes.extend(bootstrap_notes)
        return ServiceVerificationResult(
            service_name=self._compose_name,
            tier="app",
            status="pass",
            detail="Moodle runtime checks passed.",
        )

    def _ensure_moodle_cron_schedule(self) -> None:
        locator = self._find_compose_locator()
        if locator is None:
            raise MoodleError("Moodle compose locator is unavailable for cron reconciliation.")
        schedule_name = _cron_schedule_name(self._stack_name)
        service_name = _service_name(self._stack_name)
        command = f"php {_DEFAULT_MOODLE_DOCROOT}/admin/cli/cron.php >/dev/null 2>&1"
        existing = next(
            (
                item
                for item in self._client.list_compose_schedules(compose_id=locator.compose_id)
                if item.name == schedule_name
            ),
            None,
        )
        if existing is None:
            self._client.create_schedule(
                name=schedule_name,
                compose_id=locator.compose_id,
                service_name=service_name,
                cron_expression=self._moodle_cron,
                timezone=self._moodle_cron_timezone,
                shell_type="bash",
                command=command,
                enabled=True,
            )
            return
        if (
            existing.service_name != service_name
            or existing.cron_expression != self._moodle_cron
            or existing.timezone != self._moodle_cron_timezone
            or existing.shell_type != "bash"
            or existing.command != command
            or existing.enabled is not True
        ):
            self._client.update_schedule(
                schedule_id=existing.schedule_id,
                name=schedule_name,
                compose_id=locator.compose_id,
                service_name=service_name,
                cron_expression=self._moodle_cron,
                timezone=self._moodle_cron_timezone,
                shell_type="bash",
                command=command,
                enabled=True,
            )


def _resource_id(compose_id: str, kind: str) -> str:
    return f"dokploy-compose:{compose_id}:{kind}"


def _parse_resource_id(resource_id: str, kind: str) -> str | None:
    prefix = "dokploy-compose:"
    suffix = f":{kind}"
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


def _service_name(stack_name: str) -> str:
    return f"{stack_name}-moodle"


def _data_name(stack_name: str) -> str:
    return f"{stack_name}-moodle-data"


def _shared_network_name(stack_name: str) -> str:
    return f"{stack_name}-shared"


def _cron_schedule_name(stack_name: str) -> str:
    return f"{stack_name}-moodle-cron"


def _render_compose_file(
    *,
    stack_name: str,
    hostname: str,
    postgres_service_name: str,
    postgres: SharedPostgresAllocation,
) -> RenderedCompose:
    service_name = _service_name(stack_name)
    data_name = _data_name(stack_name)
    shared_network = _shared_network_name(stack_name)
    runtime_prepare_shell = _compose_escape_shell(_moodle_runtime_prepare_shell())
    db_password_env = "MOODLE_DB_PASSWORD"
    compose_file = (
        "services:\n"
        f"  {service_name}:\n"
        f"    image: {active_pinned_ref('moodle', 'moodlehq/moodle-php-apache', '8.4-bullseye')}\n"
        "    restart: unless-stopped\n"
        "    command:\n"
        "      - /bin/sh\n"
        "      - -lc\n"
        "      - |\n"
        + "\n".join(f"        {line}" for line in runtime_prepare_shell.splitlines())
        + "\n"
        "        exec apache2-foreground\n"
        "    environment:\n"
        f"      DOKPLOY_WIZARD_MOODLE_WWWROOT: {_yaml_quote(f'https://{hostname}')}\n"
        f"      DOKPLOY_WIZARD_MOODLE_DATAROOT: {_yaml_quote(_DEFAULT_MOODLE_DATAROOT)}\n"
        f"      DOKPLOY_WIZARD_MOODLE_DBHOST: {_yaml_quote(postgres_service_name)}\n"
        f"      DOKPLOY_WIZARD_MOODLE_DBNAME: {_yaml_quote(postgres.database_name)}\n"
        f"      DOKPLOY_WIZARD_MOODLE_DBUSER: {_yaml_quote(postgres.user_name)}\n"
        f"      DOKPLOY_WIZARD_MOODLE_DBPASS: \"{_required_placeholder(db_password_env)}\"\n"
        f"      DOKPLOY_WIZARD_MOODLE_CONFIG_CACHE: {_yaml_quote(_DEFAULT_MOODLE_CONFIG_CACHE)}\n"
        f"      DOKPLOY_WIZARD_MOODLE_SOURCE_REF: {_yaml_quote(_DEFAULT_MOODLE_SOURCE_REF)}\n"
        f"      DOKPLOY_WIZARD_MOODLE_SOURCE_ARCHIVE_URL: {_yaml_quote(_moodle_source_archive_url())}\n"
        f"      DOKPLOY_WIZARD_MOODLE_TRUSTED_PROXIES: {_yaml_quote(_DEFAULT_TRUSTED_PROXIES)}\n"
        "    labels:\n"
        '      traefik.enable: "true"\n'
        f'      traefik.http.routers.{service_name}.entrypoints: "websecure"\n'
        f'      traefik.http.routers.{service_name}.rule: "Host(`{hostname}`)"\n'
        f'      traefik.http.routers.{service_name}.middlewares: "{service_name}-forwarded-https"\n'
        f'      traefik.http.routers.{service_name}.tls: "true"\n'
        f'      traefik.http.routers.{service_name}.tls.certresolver: letsencrypt\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Proto: "https"\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Host: "{hostname}"\n'
        f'      traefik.http.middlewares.{service_name}-forwarded-https.headers.customrequestheaders.X-Forwarded-Port: "443"\n'
        f'      traefik.http.services.{service_name}.loadbalancer.server.port: "80"\n'
        "    healthcheck:\n"
        "      test: ['CMD-SHELL', 'curl -fsS http://127.0.0.1/login/index.php >/dev/null']\n"
        "      interval: 30s\n"
        "      timeout: 5s\n"
        "      retries: 10\n"
        f"    volumes:\n      - {data_name}:/var/moodledata\n"
        "    expose:\n"
        "      - '80'\n"
        "    networks:\n"
        "      - default\n"
        "      - dokploy-network\n"
        f"      - {shared_network}\n"
        "volumes:\n"
        f"  {data_name}:\n"
        "networks:\n"
        "  dokploy-network:\n"
        "    external: true\n"
        f"  {shared_network}:\n"
        f"    name: {shared_network}\n"
        "    external: true\n"
    )
    return RenderedCompose(
        compose_file=compose_file,
        env_specs=(
            _moodle_env_spec(
                name=db_password_env,
                value=_DEFAULT_SHARED_SERVICE_PASSWORD,
                target_services=(service_name,),
                source="moodle-postgres-password",
            ),
        ),
    )


def _moodle_env_spec(
    *, name: str, value: str, target_services: tuple[str, ...], source: str
) -> DokployEnvSpec:
    return DokployEnvSpec(
        variable=DokployEnvVar(name=name, value=value, sensitive=True, source=source),
        owner="moodle",
        target_services=target_services,
        placeholder=_required_placeholder(name),
        required=True,
    )


def _required_placeholder(name: str) -> str:
    return f"${{{name}:?{name} is required}}"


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
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with urlrequest.urlopen(req, timeout=15, context=context):  # noqa: S310
            return True
    except urlerror.HTTPError as exc:
        return exc.code < 500
    except (urlerror.URLError, TimeoutError):
        return False


def _public_https_health_check(url: str) -> bool:
    try:
        context = ssl._create_unverified_context()
        with urlrequest.urlopen(url, timeout=10, context=context):  # noqa: S310
            return True
    except (urlerror.HTTPError, urlerror.URLError, OSError, TimeoutError):
        return False


def _wait_for_public_https_health(
    url: str, *, attempts: int = 12, delay_seconds: float = 5.0
) -> bool:
    for attempt in range(attempts):
        if _public_https_health_check(url):
            return True
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    return False


def _wait_for_local_https_health(
    url: str, *, attempts: int = 12, delay_seconds: float = 5.0
) -> bool:
    for attempt in range(attempts):
        if _local_https_health_check(url):
            return True
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    return False


def _find_container_name(service_name: str) -> str | None:
    try:
        result = subprocess.run(
            [
                "docker",
                "ps",
                "--filter",
                f"label=com.docker.compose.service={service_name}",
                "--format",
                "{{.Names}}",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return names[0] if names else None


def _wait_for_container_name(
    service_name: str, *, attempts: int = 24, delay_seconds: float = 5.0
) -> str | None:
    for attempt in range(attempts):
        container_name = _find_container_name(service_name)
        if container_name is not None:
            return container_name
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    return None


def _prepare_moodle_runtime(container_name: str) -> None:
    _run_container_shell(
        container_name,
        _moodle_runtime_prepare_shell(),
        error_prefix="Unable to prepare Moodle runtime directories",
    )


def _moodle_is_initialized(container_name: str) -> bool:
    result = subprocess.run(
        [
            "docker",
            "exec",
            container_name,
            "sh",
            "-lc",
            f"test -f {_DEFAULT_MOODLE_CONFIG_CACHE} || test -f {_DEFAULT_MOODLE_DOCROOT}/config.php",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return True
    probe = subprocess.run(
        [
            "docker",
            "exec",
            container_name,
            "sh",
            "-lc",
            f"php {_DEFAULT_MOODLE_DOCROOT}/admin/cli/isinstalled.php >/dev/null 2>&1",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    return probe.returncode == 0


def _install_moodle(
    *,
    container_name: str,
    hostname: str,
    postgres_service_name: str,
    postgres: SharedPostgresAllocation,
    admin_email: str,
    admin_password: str,
) -> None:
    admin_username = _moodle_admin_username_from_email(admin_email)
    install_command = " ".join(
        [
            "php",
            shlex.quote(f"{_DEFAULT_MOODLE_DOCROOT}/admin/cli/install.php"),
            "--non-interactive",
            "--agree-license",
            f"--wwwroot={shlex.quote(f'https://{hostname}')}",
            f"--dataroot={shlex.quote(_DEFAULT_MOODLE_DATAROOT)}",
            "--dbtype=pgsql",
            f"--dbhost={shlex.quote(postgres_service_name)}",
            "--dbport=5432",
            f"--dbname={shlex.quote(postgres.database_name)}",
            f"--dbuser={shlex.quote(postgres.user_name)}",
            f"--dbpass={shlex.quote(_DEFAULT_SHARED_SERVICE_PASSWORD)}",
            f"--fullname={shlex.quote(_DEFAULT_MOODLE_FULLNAME)}",
            f"--shortname={shlex.quote(_DEFAULT_MOODLE_SHORTNAME)}",
            f"--adminuser={shlex.quote(admin_username)}",
            f"--adminpass={shlex.quote(admin_password)}",
            f"--adminemail={shlex.quote(admin_email)}",
        ]
    )
    # First-boot race (measured on the first from-zero proof, 2026-12-16):
    # the container entrypoint copies the Moodle source into the empty docroot
    # volume while the wizard is already talking to it, and admin/cli/ lands
    # before lib/ in the copy order — install.php can exist and still die on a
    # half-copied lib/. Wait for a complete, settled tree before the exec.
    _wait_for_moodle_source_tree(container_name)
    try:
        _run_container_shell(
            container_name,
            f"set -eu && {install_command}",
            error_prefix="Moodle CLI install failed",
        )
    except MoodleError as exc:
        if not _moodle_first_boot_race(str(exc)):
            raise
        # A mid-copy failure leaves partial tables and Moodle's upgrade lock
        # behind, and install.php refuses both on the retry (measured:
        # "Database tables already present", then "Site is being upgraded").
        # Clean-slate the half-install, let the copy settle, retry once.
        _reset_moodle_partial_install(
            container_name,
            postgres=postgres,
            postgres_service_name=postgres_service_name,
        )
        _wait_for_moodle_source_tree(container_name)
        _run_container_shell(
            container_name,
            f"set -eu && {install_command}",
            error_prefix="Moodle CLI install failed (after first-boot reset)",
        )


_MOODLE_FIRST_BOOT_RACE_MARKERS: tuple[str, ...] = (
    "failed opening required",  # half-copied lib/ at require_once time
    _MOODLE_UPGRADE_IN_PROGRESS_TEXT.lower(),  # stale lock from a mid-run death
    "database tables already present",  # partial schema from a mid-run death
)


def _moodle_first_boot_race(exc_text: str) -> bool:
    low = exc_text.lower()
    return any(marker in low for marker in _MOODLE_FIRST_BOOT_RACE_MARKERS)


def _reset_moodle_partial_install(
    container_name: str,
    *,
    postgres: SharedPostgresAllocation,
    postgres_service_name: str,
) -> None:
    """Clear every trace of a half-run CLI install (schema, config.php, dataroot).

    Box-measured 2026-12-16: this exact slate-wipe is what turned the raced
    first install into a clean RC=0 second install. The moodle image ships no
    psql client, so the schema drop rides PHP's pg_connect — the same
    extension install.php itself uses.
    """
    connect = (
        f"host={postgres_service_name} dbname={postgres.database_name}"
        f" user={postgres.user_name} password={_DEFAULT_SHARED_SERVICE_PASSWORD}"
    )
    # Single-quoted shell argument: the PHP literals must stay double-quoted.
    php = (
        "$c = pg_connect("
        f"\"{connect}\""
        "); if ($c === false) { exit(1); }"
        ' if (pg_query($c, "DROP SCHEMA public CASCADE") === false) { exit(1); }'
        ' if (pg_query($c, "CREATE SCHEMA public") === false) { exit(1); }'
    )
    _run_container_shell(
        container_name,
        (
            "set -eu && "
            f"php -r '{php}' && "
            f"rm -f {_DEFAULT_MOODLE_DOCROOT}/config.php && "
            f"rm -rf {_DEFAULT_MOODLE_DATAROOT}/*"
        ),
        error_prefix="Unable to reset half-run Moodle install",
    )


def _probe_moodle_source_tree(container_name: str) -> int | None:
    """File count of a COMPLETE docroot, or None while the copy is unfinished.

    Completeness is probed through the exact require the raced install died on
    (lib/phpminimumversionlib.php), plus version.php — the two files whose
    absence was measured mid-copy.
    """
    result = subprocess.run(
        [
            "docker",
            "exec",
            container_name,
            "sh",
            "-lc",
            "set -eu && test -f /var/www/html/version.php"
            " && php -r \"require '/var/www/html/lib/phpminimumversionlib.php';\""
            " && find /var/www/html -type f | wc -l",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def _wait_for_moodle_source_tree(
    container_name: str,
    *,
    attempts: int = 60,
    delay_seconds: float = 3.0,
) -> None:
    """Block until the entrypoint's first-boot source copy is done and settled.

    Two consecutive identical file counts (three seconds apart) prove the copy
    stopped moving; the require probe proves it stopped COMPLETE. On a box that
    was already initialized the tree is stable from the first attempt, so the
    normal rerun path costs one exec.
    """
    previous: int | None = None
    for attempt in range(attempts):
        count = _probe_moodle_source_tree(container_name)
        if count is not None and previous is not None and count == previous:
            return
        previous = count
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    raise MoodleError(
        "Moodle source tree never became readable while the container entrypoint "
        f"populated the docroot ({attempts * delay_seconds:.0f}s budget exhausted)."
    )


def _persist_moodle_config(container_name: str) -> None:
    _run_container_shell(
        container_name,
        (
            "set -eu && "
            f"cp {_DEFAULT_MOODLE_DOCROOT}/config.php {_DEFAULT_MOODLE_CONFIG_CACHE} && chmod 0644 {_DEFAULT_MOODLE_CONFIG_CACHE} && chmod 0644 {_DEFAULT_MOODLE_DOCROOT}/config.php"
        ),
        error_prefix="Unable to persist Moodle config.php into managed data storage",
    )


def _configure_moodle_smtp(
    container_name: str,
    *,
    smtp_host: str,
    smtp_port: int,
    from_address: str,
) -> None:
    cfg = f"{_DEFAULT_MOODLE_DOCROOT}/admin/cli/cfg.php"
    commands = [
        f"php {cfg} --name=smtphosts --set={shlex.quote(f'{smtp_host}:{smtp_port}')}",
        f"php {cfg} --name=smtpsecure --set=''",
        f"php {cfg} --name=smtpauthtype --set=''",
        f"php {cfg} --name=smtpuser --set=''",
        f"php {cfg} --name=smtppass --set=''",
        f"php {cfg} --name=noreplyaddress --set={shlex.quote(from_address)}",
    ]
    _run_moodle_upgrade_retry(
        lambda: _run_container_shell(
            container_name,
            "set -eu && " + " && ".join(commands),
            error_prefix="Unable to configure Moodle SMTP",
        )
    )


def _run_moodle_upgrade_retry(
    action: Callable[[], None],
    *,
    attempts: int = _DEFAULT_MOODLE_UPGRADE_RETRY_ATTEMPTS,
    delay_seconds: float = _DEFAULT_MOODLE_UPGRADE_RETRY_DELAY_SECONDS,
) -> None:
    for attempt in range(attempts):
        try:
            action()
            return
        except MoodleError as exc:
            if not _retriable_moodle_exec_window(str(exc)):
                raise
            if attempt >= attempts - 1:
                raise
            time.sleep(delay_seconds)


def _retriable_moodle_exec_window(exc_text: str) -> bool:
    """Errors that mean 'the container is mid-recreate or mid-upgrade'.

    The lane rides docker exec, so a Dokploy redeploy between the phase gate
    and the exec (measured B4 rollout pass 3: the label recut recreated the
    moodle task while the SMTP lane targeted it) surfaces as 'No such
    container', 'is not running', or — when the daemon leaves nothing on
    stderr — the bare 'unknown error'. All three close on their own within
    the retry window; a real CLI failure carries its own stderr and raises
    immediately.
    """
    low = exc_text.lower()
    return (
        _MOODLE_UPGRADE_IN_PROGRESS_TEXT.lower() in low
        or "no such container" in low
        or "is not running" in low
        or low.endswith(": unknown error")
    )


def _repair_moodle_config_file(container_name: str, config_path: str) -> None:
    _run_container_shell(
        container_name,
        _moodle_proxy_config_patch_shell(config_path),
        error_prefix="Unable to patch Moodle proxy config",
    )


def _run_container_shell(container_name: str, shell_command: str, *, error_prefix: str) -> None:
    result = subprocess.run(
        ["docker", "exec", container_name, "sh", "-lc", shell_command],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise MoodleError(f"{error_prefix}: {detail or 'unknown error'}")


def _yaml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _moodle_source_archive_url() -> str:
    return f"https://github.com/moodle/moodle/archive/refs/heads/{_DEFAULT_MOODLE_SOURCE_REF}.tar.gz"


def _compose_escape_shell(shell_script: str) -> str:
    return shell_script.replace("$", "$$")


def _moodle_proxy_config_patch_shell(config_path: str) -> str:
    php_patch = " ".join(
        [
            "php",
            "-r",
            shlex.quote(
                """
$path = $argv[1];
$content = @file_get_contents($path);
if ($content === false) {
    fwrite(STDERR, \"Unable to read Moodle config\\n\");
    exit(1);
}
if (strpos($content, '$CFG->sslproxy = true;') === false) {
    $proxy = '$CFG->sslproxy = true;' . "\\n";
    $pattern = \"/require_once\\(__DIR__ \\\\. ['\\\"]\\/lib\\/setup\\.php['\\\"]\\);/\";
    $replacement = $proxy . \"require_once(__DIR__ . '/lib/setup.php');\";
    $count = 0;
    $updated = preg_replace($pattern, $replacement, $content, 1, $count);
    if (!is_string($updated) || $count !== 1) {
        fwrite(STDERR, \"Unable to patch Moodle proxy config\\n\");
        exit(1);
    }
    if (file_put_contents($path, $updated) === false) {
        fwrite(STDERR, \"Unable to write Moodle config\\n\");
        exit(1);
    }
}
""".strip()
            ),
            shlex.quote(config_path),
        ]
    )
    return f"set -eu && if [ -f {config_path} ]; then {php_patch} && chmod 0644 {config_path}; fi"


def _moodle_runtime_prepare_shell() -> str:
    source_archive_url = shlex.quote(_moodle_source_archive_url())
    plugin_parent_paths = " ".join(shlex.quote(path) for path in _DEFAULT_MOODLE_PLUGIN_PARENT_PATHS)
    return (
        "set -eu\n"
        f"mkdir -p {_DEFAULT_MOODLE_DATAROOT}\n"
        f"if [ ! -f {_DEFAULT_MOODLE_DOCROOT}/admin/cli/install.php ]; then\n"
        "  tmp_archive=/tmp/moodle-source.tar.gz\n"
        f"  curl -fsSL {source_archive_url} -o \"${{tmp_archive}}\"\n"
        f"  mkdir -p {_DEFAULT_MOODLE_DOCROOT}\n"
        f"  tar -xzf \"${{tmp_archive}}\" -C {_DEFAULT_MOODLE_DOCROOT} --strip-components=1\n"
        "  rm -rf \"${tmp_archive}\"\n"
        "fi\n"
        f"if [ -f {_DEFAULT_MOODLE_CONFIG_CACHE} ]; then chmod 0644 {_DEFAULT_MOODLE_CONFIG_CACHE} && rm -f {_DEFAULT_MOODLE_DOCROOT}/config.php && cp {_DEFAULT_MOODLE_CONFIG_CACHE} {_DEFAULT_MOODLE_DOCROOT}/config.php && chmod 0644 {_DEFAULT_MOODLE_DOCROOT}/config.php; fi\n"
        f"chown -R www-data:www-data {_DEFAULT_MOODLE_DATAROOT}\n"
        f"find {_DEFAULT_MOODLE_DATAROOT} -type d -exec chmod 0770 {{}} +\n"
        f"find {_DEFAULT_MOODLE_DATAROOT} -type f -exec chmod 0660 {{}} +\n"
        f"for plugin_parent in {plugin_parent_paths}; do\n"
        "  if [ -d \"${plugin_parent}\" ]; then\n"
        "    chown root:www-data \"${plugin_parent}\"\n"
        "    chmod 2775 \"${plugin_parent}\"\n"
        "  fi\n"
        "done\n"
        f"{_moodle_proxy_config_patch_shell(f'{_DEFAULT_MOODLE_DOCROOT}/config.php')}"
    )


def _moodle_admin_username_from_email(email: str) -> str:
    local_part = email.split("@", 1)[0].strip().lower()
    normalized = re.sub(r"[^a-z0-9]+", "_", local_part).strip("_")
    collapsed = re.sub(r"_+", "_", normalized)
    if collapsed == "":
        return "admin"
    return collapsed[:100]
