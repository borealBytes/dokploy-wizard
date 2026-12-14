# mypy: ignore-errors
# pyright: reportCallIssue=false
"""Minimal Dokploy API client for compose-backed shared-core deployment."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib import error, request

RequestFn = Callable[[request.Request], Any]
ListProjectsSessionFallbackFn = Callable[[], Any]
ProjectCreateSessionFallbackFn = Callable[[str, str | None, str | None], Any]
ComposeCreateSessionFallbackFn = Callable[..., Any]
ComposeUpdateSessionFallbackFn = Callable[..., Any]
DeploySessionFallbackFn = Callable[[str, str | None, str | None], Any]
ListComposeSchedulesSessionFallbackFn = Callable[[str], Any]
CreateScheduleSessionFallbackFn = Callable[[str, str, str, str, str, str, bool], Any]
UpdateScheduleSessionFallbackFn = Callable[[str, str, str, str, str, str, str, bool], Any]
DeleteScheduleSessionFallbackFn = Callable[[str], Any]
AiProvidersAllSessionFallbackFn = Callable[[], Any]
AiProviderCreateSessionFallbackFn = Callable[[str, str, str, str, bool], Any]
AiProviderUpdateSessionFallbackFn = Callable[[str, str, str, str, str, bool], Any]
AiProviderDeleteSessionFallbackFn = Callable[[str], Any]
AiProviderTestConnectionSessionFallbackFn = Callable[[str, str, str], Any]

_DOKPLOY_429_MAX_RETRIES = 3
_DOKPLOY_429_FALLBACK_DELAY_SECONDS = 5.0
_DOKPLOY_429_MAX_DELAY_SECONDS = 30.0


class DokployApiError(RuntimeError):
    """Raised when Dokploy API requests fail."""


def _retry_after_seconds(exc: error.HTTPError) -> float:
    header = exc.headers.get("Retry-After") if exc.headers else None
    try:
        seconds = float(header)
    except (TypeError, ValueError):
        seconds = _DOKPLOY_429_FALLBACK_DELAY_SECONDS
    return min(max(seconds, 0.5), _DOKPLOY_429_MAX_DELAY_SECONDS)


@dataclass(frozen=True)
class DokployComposeSummary:
    compose_id: str
    name: str
    status: str | None


@dataclass(frozen=True)
class DokployEnvironmentSummary:
    environment_id: str
    name: str
    is_default: bool
    composes: tuple[DokployComposeSummary, ...]


@dataclass(frozen=True)
class DokployProjectSummary:
    project_id: str
    name: str
    environments: tuple[DokployEnvironmentSummary, ...]


@dataclass(frozen=True)
class DokployCreatedProject:
    project_id: str
    environment_id: str


@dataclass(frozen=True)
class DokployComposeRecord:
    compose_id: str
    name: str


@dataclass(frozen=True)
class DokployDeployResult:
    success: bool
    compose_id: str
    message: str | None


@dataclass(frozen=True)
class DokployScheduleRecord:
    schedule_id: str
    name: str
    service_name: str | None
    cron_expression: str
    timezone: str | None
    shell_type: str
    command: str
    enabled: bool


@dataclass(frozen=True)
class DokployAiProvider:
    ai_id: str
    name: str
    api_url: str
    api_key: str
    model: str
    is_enabled: bool


@dataclass(frozen=True)
class DokployAiProviderTestConnectionResult:
    success: bool
    message: str | None = None


class DokployApiClient:
    def __init__(
        self,
        *,
        api_url: str,
        api_key: str,
        request_fn: RequestFn | None = None,
        list_projects_session_fallback: ListProjectsSessionFallbackFn | None = None,
        project_create_session_fallback: ProjectCreateSessionFallbackFn | None = None,
        compose_create_session_fallback: ComposeCreateSessionFallbackFn | None = None,
        compose_update_session_fallback: ComposeUpdateSessionFallbackFn | None = None,
        deploy_session_fallback: DeploySessionFallbackFn | None = None,
        list_compose_schedules_session_fallback: ListComposeSchedulesSessionFallbackFn
        | None = None,
        create_schedule_session_fallback: CreateScheduleSessionFallbackFn | None = None,
        update_schedule_session_fallback: UpdateScheduleSessionFallbackFn | None = None,
        delete_schedule_session_fallback: DeleteScheduleSessionFallbackFn | None = None,
        ai_providers_all_session_fallback: AiProvidersAllSessionFallbackFn | None = None,
        ai_provider_create_session_fallback: AiProviderCreateSessionFallbackFn | None = None,
        ai_provider_update_session_fallback: AiProviderUpdateSessionFallbackFn | None = None,
        ai_provider_delete_session_fallback: AiProviderDeleteSessionFallbackFn | None = None,
        ai_provider_test_connection_session_fallback: (
            AiProviderTestConnectionSessionFallbackFn | None
        ) = None,
    ) -> None:
        self._api_url = api_url.removesuffix("/").removesuffix("/api")
        self._api_key = api_key
        self._request_fn = request_fn or _default_request
        self._list_projects_session_fallback = list_projects_session_fallback
        self._project_create_session_fallback = project_create_session_fallback
        self._compose_create_session_fallback = compose_create_session_fallback
        self._compose_update_session_fallback = compose_update_session_fallback
        self._deploy_session_fallback = deploy_session_fallback
        self._list_compose_schedules_session_fallback = list_compose_schedules_session_fallback
        self._create_schedule_session_fallback = create_schedule_session_fallback
        self._update_schedule_session_fallback = update_schedule_session_fallback
        self._delete_schedule_session_fallback = delete_schedule_session_fallback
        self._ai_providers_all_session_fallback = ai_providers_all_session_fallback
        self._ai_provider_create_session_fallback = ai_provider_create_session_fallback
        self._ai_provider_update_session_fallback = ai_provider_update_session_fallback
        self._ai_provider_delete_session_fallback = ai_provider_delete_session_fallback
        self._ai_provider_test_connection_session_fallback = (
            ai_provider_test_connection_session_fallback
        )

    def list_projects(self) -> tuple[DokployProjectSummary, ...]:
        try:
            payload = self._request_json("GET", "/api/project.all")
        except DokployApiError as error:
            if self._list_projects_session_fallback is None or not _is_unauthorized_error(error):
                raise
            payload = self._list_projects_session_fallback()
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        if not isinstance(payload, list):
            raise DokployApiError("Dokploy project.all response must be a list.")
        return tuple(_parse_project_summary(item) for item in payload)

    def create_project(
        self, *, name: str, description: str | None, env: str | None
    ) -> DokployCreatedProject:
        try:
            payload = self._request_json(
                "POST",
                "/api/project.create",
                {
                    "name": name,
                    "description": description,
                    "env": env or "",
                },
            )
        except DokployApiError as error:
            if self._project_create_session_fallback is None or not _is_unauthorized_error(error):
                raise
            payload = self._project_create_session_fallback(name, description, env)
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        if not isinstance(payload, dict):
            raise DokployApiError("Dokploy project.create response must be an object.")
        project = payload.get("project")
        environment = payload.get("environment")
        if not isinstance(project, dict) or not isinstance(environment, dict):
            raise DokployApiError(
                "Dokploy project.create response must contain project and environment objects."
            )
        project_id = _require_string(project, "projectId")
        environment_id = _require_string(environment, "environmentId")
        return DokployCreatedProject(project_id=project_id, environment_id=environment_id)

    def delete_compose(self, *, compose_id: str, delete_volumes: bool = False) -> None:
        # Box-measured 2026-12-11 (the first real run of this lane): the
        # procedure is compose.DELETE, not compose.remove — .remove answers a
        # route-level NOT_FOUND (no data.path field), while a missing compose
        # at the real route answers 404 WITH data.path, which is what the
        # uninstall lane treats as already-gone convergence.
        #
        # ADR 0027/0029 (B4 rollout pass 1, box-measured): the official CLI
        # marks --deleteVolumes a REQUIRED option on compose delete, so the
        # key always rides the payload. False cannot render as a presence-only
        # flag and drops to the REST lane (the measured gap ADR 0027 carves
        # out); true ships the flag. Callers that must preserve data volumes
        # (uninstall --retain-data) keep the default.
        payload = self._request_json(
            "POST",
            "/api/compose.delete",
            {"composeId": compose_id, "deleteVolumes": delete_volumes},
        )
        if not isinstance(payload, dict):
            raise DokployApiError("Dokploy compose.remove response must be an object.")

    def read_traefik_env(self) -> str:
        """The live env lines of Dokploy's own Traefik container (newline-joined).

        Dokploy reads them off the running container (docker inspect of the
        TaskTemplate/Config Env) and hands back the plain string — ADR 0029
        fix 9; source-measured at apps/dokploy/server/api/routers/settings.ts.
        """
        payload = self._request_json(
            "GET", "/api/settings.readTraefikEnv", allow_scalar=True
        )
        if isinstance(payload, str):
            return payload
        if isinstance(payload, list):
            return "\n".join(str(item) for item in payload)
        if isinstance(payload, dict):
            env = payload.get("env")
            if isinstance(env, str):
                return env
            if isinstance(env, list):
                return "\n".join(str(item) for item in env)
        return ""

    def write_traefik_env(self, env: str) -> None:
        # writeTraefikEnv returns IMMEDIATELY and recreates the container in
        # the background (Dokploy source) — callers that care about the edge
        # being back must poll settings.health.
        # The CLI lane answers a bare `true` here (box-measured): scalars must
        # ride, or the mutation looks like a transport failure.
        self._request_json(
            "POST", "/api/settings.writeTraefikEnv", {"env": env}, allow_scalar=True
        )

    def settings_healthy(self) -> bool:
        try:
            self._request_json("GET", "/api/settings.health", allow_scalar=True)
        except DokployApiError:
            return False
        return True

    def delete_project(self, *, project_id: str) -> None:
        payload = self._request_json(
            "POST",
            "/api/project.remove",
            {"projectId": project_id},
        )
        if not isinstance(payload, dict):
            raise DokployApiError("Dokploy project.remove response must be an object.")

    def create_compose(
        self,
        *,
        name: str,
        environment_id: str,
        compose_file: str,
        app_name: str,
        env: str | None = None,
    ) -> DokployComposeRecord:
        try:
            payload = self._request_json(
                "POST",
                "/api/compose.create",
                {
                    "name": name,
                    "environmentId": environment_id,
                    "composeType": "docker-compose",
                    "appName": app_name,
                },
            )
        except DokployApiError as error:
            if self._compose_create_session_fallback is None or not _is_unauthorized_error(error):
                raise
            if env is None:
                payload = self._compose_create_session_fallback(
                    name, environment_id, compose_file, app_name
                )
            else:
                payload = self._compose_create_session_fallback(
                    name, environment_id, compose_file, app_name, env
                )
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        created = _parse_compose_record(payload, "compose.create")
        if env is not None:
            self.update_compose(compose_id=created.compose_id, env=env)
        return self.update_compose(compose_id=created.compose_id, compose_file=compose_file)

    def update_compose(
        self,
        *,
        compose_id: str,
        compose_file: str | None = None,
        env: str | None = None,
    ) -> DokployComposeRecord:
        if compose_file is None and env is None:
            raise DokployApiError("Dokploy compose.update requires compose_file or env.")
        update_payload: dict[str, Any] = {"composeId": compose_id}
        if compose_file is not None:
            update_payload.update(
                {
                    "composeType": "docker-compose",
                    "sourceType": "raw",
                    "composePath": "./docker-compose.yml",
                    "githubId": None,
                    "repository": None,
                    "owner": None,
                    "branch": None,
                    "composeFile": compose_file,
                }
            )
        if env is not None:
            update_payload["env"] = env
        try:
            payload = self._request_json(
                "POST",
                "/api/compose.update",
                update_payload,
            )
        except DokployApiError as error:
            if self._compose_update_session_fallback is None or not _is_unauthorized_error(error):
                raise
            if env is None:
                payload = self._compose_update_session_fallback(compose_id, compose_file)
            else:
                payload = self._compose_update_session_fallback(compose_id, compose_file, env)
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        return _parse_compose_record(payload, "compose.update")

    def deploy_compose(
        self, *, compose_id: str, title: str | None, description: str | None
    ) -> DokployDeployResult:
        try:
            payload = self._request_json(
                "POST",
                "/api/compose.deploy",
                {
                    "composeId": compose_id,
                    "title": title,
                    "description": description,
                },
            )
        except DokployApiError as error:
            if self._deploy_session_fallback is None or not _is_unauthorized_error(error):
                raise
            payload = self._deploy_session_fallback(compose_id, title, description)
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        if payload is True:
            return DokployDeployResult(success=True, compose_id=compose_id, message=None)
        if not isinstance(payload, dict):
            raise DokployApiError("Dokploy compose.deploy response must be true or an object.")
        success = payload.get("success")
        message = payload.get("message")
        returned_compose_id = payload.get("composeId", compose_id)
        if not isinstance(success, bool):
            raise DokployApiError("Dokploy compose.deploy response must include boolean success.")
        if message is not None and not isinstance(message, str):
            raise DokployApiError("Dokploy compose.deploy response message must be a string.")
        if not isinstance(returned_compose_id, str):
            raise DokployApiError("Dokploy compose.deploy response composeId must be a string.")
        return DokployDeployResult(
            success=success,
            compose_id=returned_compose_id,
            message=message,
        )

    def list_compose_schedules(self, *, compose_id: str) -> tuple[DokployScheduleRecord, ...]:
        try:
            payload = self._request_json(
                "GET",
                f"/api/schedule.list?id={compose_id}&scheduleType=compose",
            )
        except DokployApiError as error:
            if self._list_compose_schedules_session_fallback is None or not _is_unauthorized_error(
                error
            ):
                raise
            payload = self._list_compose_schedules_session_fallback(compose_id)
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        if not isinstance(payload, list):
            raise DokployApiError("Dokploy schedule.list response must be a list.")
        return tuple(_parse_schedule_record(item, "schedule.list") for item in payload)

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
    ) -> DokployScheduleRecord:
        try:
            payload = self._request_json(
                "POST",
                "/api/schedule.create",
                {
                    "name": name,
                    "composeId": compose_id,
                    "serviceName": service_name,
                    "cronExpression": cron_expression,
                    "timezone": timezone,
                    "shellType": shell_type,
                    "command": command,
                    "scheduleType": "compose",
                    "enabled": enabled,
                },
            )
        except DokployApiError as error:
            if self._create_schedule_session_fallback is None or not _is_unauthorized_error(error):
                raise
            payload = self._create_schedule_session_fallback(
                name,
                compose_id,
                service_name,
                cron_expression,
                timezone,
                shell_type,
                command,
                enabled,
            )
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        return _parse_schedule_record(payload, "schedule.create")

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
    ) -> DokployScheduleRecord:
        try:
            payload = self._request_json(
                "POST",
                "/api/schedule.update",
                {
                    "scheduleId": schedule_id,
                    "name": name,
                    "composeId": compose_id,
                    "serviceName": service_name,
                    "cronExpression": cron_expression,
                    "timezone": timezone,
                    "shellType": shell_type,
                    "command": command,
                    "scheduleType": "compose",
                    "enabled": enabled,
                },
            )
        except DokployApiError as error:
            if self._update_schedule_session_fallback is None or not _is_unauthorized_error(error):
                raise
            payload = self._update_schedule_session_fallback(
                schedule_id,
                name,
                compose_id,
                service_name,
                cron_expression,
                timezone,
                shell_type,
                command,
                enabled,
            )
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        return _parse_schedule_record(payload, "schedule.update")

    def delete_schedule(self, *, schedule_id: str) -> None:
        try:
            payload = self._request_json(
                "POST", "/api/schedule.delete", {"scheduleId": schedule_id}
            )
        except DokployApiError as error:
            if self._delete_schedule_session_fallback is None or not _is_unauthorized_error(error):
                raise
            payload = self._delete_schedule_session_fallback(schedule_id)
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        if payload is not True and not isinstance(payload, bool):
            raise DokployApiError("Dokploy schedule.delete response must be true.")

    def ai_providers_all(self) -> tuple[DokployAiProvider, ...]:
        try:
            payload = self._request_json("GET", "/api/ai.getAll")
        except DokployApiError as error:
            if self._ai_providers_all_session_fallback is None or not _is_unauthorized_error(
                error
            ):
                raise
            payload = self._ai_providers_all_session_fallback()
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        if not isinstance(payload, list):
            raise DokployApiError("Dokploy ai.getAll response must be a list.")
        return tuple(_parse_ai_provider(item) for item in payload)

    def ai_provider_create(
        self,
        *,
        name: str,
        api_url: str,
        api_key: str,
        model: str,
        is_enabled: bool,
    ) -> DokployAiProvider:
        try:
            payload = self._request_json(
                "POST",
                "/api/ai.create",
                {
                    "name": name,
                    "apiUrl": api_url,
                    "apiKey": api_key,
                    "model": model,
                    "isEnabled": is_enabled,
                },
                allow_scalar=True,
            )
        except DokployApiError as error:
            if self._ai_provider_create_session_fallback is None or not _is_unauthorized_error(
                error
            ):
                raise
            payload = self._ai_provider_create_session_fallback(
                name,
                api_url,
                api_key,
                model,
                is_enabled,
            )
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        if isinstance(payload, dict):
            return _parse_ai_provider(payload)
        # Current upstream ai.create mutates the row and answers with an empty
        # array (or a scalar), so the record itself must be recovered from
        # ai.getAll. apiKey is never echoed back by upstream reads, so the
        # recovery match ignores it.
        return self._recover_ai_provider(
            operation="ai.create",
            name=name,
            api_url=api_url,
            model=model,
            is_enabled=is_enabled,
        )

    def ai_provider_update(
        self,
        *,
        ai_id: str,
        name: str,
        api_url: str,
        api_key: str,
        model: str,
        is_enabled: bool,
    ) -> DokployAiProvider:
        try:
            payload = self._request_json(
                "POST",
                "/api/ai.update",
                {
                    "aiId": ai_id,
                    "name": name,
                    "apiUrl": api_url,
                    "apiKey": api_key,
                    "model": model,
                    "isEnabled": is_enabled,
                },
                allow_scalar=True,
            )
        except DokployApiError as error:
            if self._ai_provider_update_session_fallback is None or not _is_unauthorized_error(
                error
            ):
                raise
            payload = self._ai_provider_update_session_fallback(
                ai_id,
                name,
                api_url,
                api_key,
                model,
                is_enabled,
            )
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        if isinstance(payload, dict):
            return _parse_ai_provider(payload)
        return self._recover_ai_provider(
            operation="ai.update",
            ai_id=ai_id,
            name=name,
            api_url=api_url,
            model=model,
            is_enabled=is_enabled,
        )

    def _recover_ai_provider(
        self,
        *,
        operation: str,
        name: str,
        api_url: str,
        model: str,
        is_enabled: bool,
        ai_id: str | None = None,
    ) -> DokployAiProvider:
        matches = [
            provider
            for provider in self.ai_providers_all()
            if provider.name == name
            and provider.api_url == api_url
            and provider.model == model
            and provider.is_enabled == is_enabled
            and (ai_id is None or provider.ai_id == ai_id)
        ]
        if len(matches) != 1:
            raise DokployApiError(
                f"Dokploy {operation} succeeded but provider recovery found "
                f"{len(matches)} matching records."
            )
        return matches[0]

    def ai_provider_delete(self, *, ai_id: str) -> None:
        try:
            payload = self._request_json(
                "POST", "/api/ai.delete", {"aiId": ai_id}, allow_scalar=True
            )
        except DokployApiError as error:
            if self._ai_provider_delete_session_fallback is None or not _is_unauthorized_error(
                error
            ):
                raise
            payload = self._ai_provider_delete_session_fallback(ai_id)
            if isinstance(payload, dict):
                payload = payload.get("data", payload)
        if payload is not True:
            # Anything but a bare ``true`` (false, null, an object) means the
            # row was not removed; the reconciliation lists providers before
            # deleting, so a missing row never reaches this call.
            raise DokployApiError("Dokploy ai.delete response must be true.")


    def ai_provider_test_connection(
        self,
        *,
        api_url: str,
        api_key: str,
        model: str,
    ) -> DokployAiProviderTestConnectionResult:
        if self._ai_provider_test_connection_session_fallback is None:
            raise DokployApiError(
                "Dokploy ai.testConnection requires a session fallback client."
            )
        payload = self._ai_provider_test_connection_session_fallback(api_url, api_key, model)
        if isinstance(payload, dict):
            payload = payload.get("data", payload)
        return _parse_ai_provider_test_connection_result(payload)

    def _request_json(
        self, method: str, path: str, payload: Any | None = None, *, allow_scalar: bool = False
    ) -> Any:
        data = None
        headers = {
            "Accept": "application/json",
            "x-api-key": self._api_key,
        }
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = request.Request(
            url=f"{self._api_url}{path}",
            method=method,
            headers=headers,
            data=data,
        )
        for attempt in range(_DOKPLOY_429_MAX_RETRIES + 1):
            try:
                response = self._request_fn(req)
                break
            except error.HTTPError as exc:
                if exc.code != 429 or attempt == _DOKPLOY_429_MAX_RETRIES:
                    body = exc.read().decode("utf-8", errors="replace")
                    raise DokployApiError(
                        f"Dokploy API request failed with status {exc.code}: {body or exc.reason}."
                    ) from exc
                # Dokploy (better-auth) answers 429 with Retry-After when a
                # limiter trips; a cold reconcile can burst through the core
                # auth limiter and recover in seconds, so a small bounded
                # backoff beats failing a whole install on a transient.
                retry_after = _retry_after_seconds(exc)
                # Drain and close before sleeping: HTTPError carries the open
                # response, and holding it across the backoff keeps the socket
                # pinned for GC-dependent cleanup instead of deterministic.
                try:
                    exc.read()
                finally:
                    exc.close()
                time.sleep(retry_after)
            except error.URLError as exc:
                raise DokployApiError(f"Dokploy API request failed: {exc.reason}.") from exc
        if isinstance(response, list):
            return response
        if isinstance(response, dict):
            return response.get("data", response)
        if allow_scalar:
            # tRPC mutations like ai.delete resolve to a bare JSON boolean.
            return response
        raise DokployApiError("Dokploy API response must decode to a JSON object or array.")


def _default_request(req: request.Request) -> Any:
    with request.urlopen(req, timeout=30) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def _parse_project_summary(payload: Any) -> DokployProjectSummary:
    if not isinstance(payload, dict):
        raise DokployApiError("Dokploy project summary must be an object.")
    environments_payload = payload.get("environments")
    if not isinstance(environments_payload, list):
        raise DokployApiError("Dokploy project summary environments must be a list.")
    return DokployProjectSummary(
        project_id=_require_string(payload, "projectId"),
        name=_require_string(payload, "name"),
        environments=tuple(_parse_environment_summary(item) for item in environments_payload),
    )


def _parse_environment_summary(payload: Any) -> DokployEnvironmentSummary:
    if not isinstance(payload, dict):
        raise DokployApiError("Dokploy environment summary must be an object.")
    compose_payload = payload.get("compose")
    if not isinstance(compose_payload, list):
        raise DokployApiError("Dokploy environment compose list must be a list.")
    is_default = payload.get("isDefault")
    if not isinstance(is_default, bool):
        raise DokployApiError("Dokploy environment isDefault must be a boolean.")
    return DokployEnvironmentSummary(
        environment_id=_require_string(payload, "environmentId"),
        name=_require_string(payload, "name"),
        is_default=is_default,
        composes=tuple(_parse_compose_summary(item) for item in compose_payload),
    )


def _parse_compose_summary(payload: Any) -> DokployComposeSummary:
    if not isinstance(payload, dict):
        raise DokployApiError("Dokploy compose summary must be an object.")
    status = payload.get("composeStatus")
    if status is not None and not isinstance(status, str):
        raise DokployApiError("Dokploy compose status must be a string or null.")
    return DokployComposeSummary(
        compose_id=_require_string(payload, "composeId"),
        name=_require_string(payload, "name"),
        status=status,
    )


def _parse_compose_record(payload: Any, operation: str) -> DokployComposeRecord:
    if not isinstance(payload, dict):
        raise DokployApiError(f"Dokploy {operation} response must be an object.")
    return DokployComposeRecord(
        compose_id=_require_string(payload, "composeId"),
        name=_require_string(payload, "name"),
    )


def _parse_schedule_record(payload: Any, operation: str) -> DokployScheduleRecord:
    if not isinstance(payload, dict):
        raise DokployApiError(f"Dokploy {operation} response must be an object.")
    service_name = payload.get("serviceName")
    timezone = payload.get("timezone")
    if service_name is not None and not isinstance(service_name, str):
        raise DokployApiError(f"Dokploy {operation} serviceName must be a string or null.")
    if timezone is not None and not isinstance(timezone, str):
        raise DokployApiError(f"Dokploy {operation} timezone must be a string or null.")
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise DokployApiError(f"Dokploy {operation} enabled must be a boolean.")
    return DokployScheduleRecord(
        schedule_id=_require_string(payload, "scheduleId"),
        name=_require_string(payload, "name"),
        service_name=service_name,
        cron_expression=_require_string(payload, "cronExpression"),
        timezone=timezone,
        shell_type=_require_string(payload, "shellType"),
        command=_require_string(payload, "command"),
        enabled=enabled,
    )


def _parse_ai_provider_test_connection_result(
    payload: Any,
) -> DokployAiProviderTestConnectionResult:
    if isinstance(payload, bool):
        return DokployAiProviderTestConnectionResult(success=payload)
    if not isinstance(payload, dict):
        raise DokployApiError("Dokploy ai.testConnection response must be an object.")
    success = payload.get("success")
    if not isinstance(success, bool):
        raise DokployApiError("Dokploy ai.testConnection success must be a boolean.")
    message = payload.get("message")
    if message is not None and not isinstance(message, str):
        raise DokployApiError("Dokploy ai.testConnection message must be a string or null.")
    return DokployAiProviderTestConnectionResult(success=success, message=message)


def _require_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or value == "":
        raise DokployApiError(f"Dokploy API field '{key}' must be a non-empty string.")
    return value


def _is_unauthorized_error(error: DokployApiError) -> bool:
    return "status 401" in str(error).lower()


def _parse_ai_provider(payload: Any) -> DokployAiProvider:
    if not isinstance(payload, dict):
        raise DokployApiError("Dokploy AI provider response must be an object.")
    is_enabled = payload.get("isEnabled")
    if not isinstance(is_enabled, bool):
        raise DokployApiError("Dokploy AI provider isEnabled must be a boolean.")
    return DokployAiProvider(
        ai_id=_require_string(payload, "aiId"),
        name=_require_string(payload, "name"),
        api_url=_require_string(payload, "apiUrl"),
        # Current upstream ai.getAll selects the row without apiKey, so a missing
        # or blank key means "hidden", not "unset"; callers must not treat it as
        # evidence of drift.
        api_key=payload.get("apiKey") if isinstance(payload.get("apiKey"), str) else "",
        model=_require_string(payload, "model"),
        is_enabled=is_enabled,
    )
