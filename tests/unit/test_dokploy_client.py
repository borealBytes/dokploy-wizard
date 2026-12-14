# pyright: reportMissingImports=false

from __future__ import annotations

import json
from email.message import Message
from io import BytesIO
from typing import cast
from urllib import error, request

import pytest

from dokploy_wizard.dokploy import DokployApiClient, DokployApiError


def test_dokploy_client_uses_x_api_key_and_api_paths() -> None:
    captured: dict[str, object] = {}

    def fake_request(req: request.Request) -> object:
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["headers"] = dict(req.header_items())
        body = cast(bytes | None, req.data)
        captured["body"] = body.decode("utf-8") if body is not None else None
        return {"data": [{"projectId": "proj-1", "name": "wizard", "environments": []}]}

    client = DokployApiClient(
        api_url="https://dokploy.example.com/",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    projects = client.list_projects()

    assert captured["url"] == "https://dokploy.example.com/api/project.all"
    assert captured["method"] == "GET"
    headers = captured["headers"]
    assert isinstance(headers, dict)
    assert headers["X-api-key"] == "dokp-key-123"
    assert projects[0].project_id == "proj-1"


def test_dokploy_client_creates_compose_with_json_payload() -> None:
    requests_seen: list[tuple[str, dict[str, object]]] = []

    def fake_request(req: request.Request) -> object:
        body = cast(bytes | None, req.data)
        payload = json.loads(body.decode("utf-8")) if body is not None else {}
        requests_seen.append((req.full_url, payload))
        if req.full_url.endswith("/api/compose.create"):
            return {"data": {"composeId": "cmp-1", "name": "wizard-shared"}}
        if req.full_url.endswith("/api/compose.update"):
            return {"data": {"composeId": "cmp-1", "name": "wizard-shared"}}
        raise AssertionError(req.full_url)

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    record = client.create_compose(
        name="wizard-shared",
        environment_id="env-1",
        compose_file="services:\n  db:\n    image: postgres:16-alpine\n",
        app_name="wizard-shared",
    )

    assert requests_seen[0][0] == "https://dokploy.example.com/api/compose.create"
    assert requests_seen[0][1] == {
        "name": "wizard-shared",
        "environmentId": "env-1",
        "composeType": "docker-compose",
        "appName": "wizard-shared",
    }
    assert requests_seen[1][0] == "https://dokploy.example.com/api/compose.update"
    body = requests_seen[1][1]
    assert body["composeId"] == "cmp-1"
    assert body["composePath"] == "./docker-compose.yml"
    assert body["sourceType"] == "raw"
    assert body["githubId"] is None
    assert body["repository"] is None
    assert body["owner"] is None
    assert body["branch"] is None
    assert record.compose_id == "cmp-1"


def test_dokploy_client_deletes_project_with_json_payload() -> None:
    captured: dict[str, object] = {}

    def fake_request(req: request.Request) -> object:
        captured["url"] = req.full_url
        body = cast(bytes | None, req.data)
        captured["body"] = body.decode("utf-8") if body is not None else None
        return {"projectId": "proj-1", "name": "wizard-probe"}

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    client.delete_project(project_id="proj-1")

    assert captured["url"] == "https://dokploy.example.com/api/project.remove"
    assert json.loads(str(captured["body"])) == {"projectId": "proj-1"}


def test_dokploy_client_resets_compose_path_when_updating_raw_compose() -> None:
    captured: dict[str, object] = {}

    def fake_request(req: request.Request) -> object:
        captured["url"] = req.full_url
        body = cast(bytes | None, req.data)
        captured["body"] = body.decode("utf-8") if body is not None else None
        return {"data": {"composeId": "cmp-1", "name": "wizard-matrix"}}

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    record = client.update_compose(
        compose_id="cmp-1",
        compose_file="services:\n  app:\n    image: ghcr.io/example/app:latest\n",
    )

    body = json.loads(str(captured["body"]))
    assert captured["url"] == "https://dokploy.example.com/api/compose.update"
    assert body["composePath"] == "./docker-compose.yml"
    assert body["sourceType"] == "raw"
    assert body["githubId"] is None
    assert body["repository"] is None
    assert body["owner"] is None
    assert body["branch"] is None
    assert record.compose_id == "cmp-1"


def test_dokploy_client_coerces_null_project_env_to_empty_string() -> None:
    captured: dict[str, object] = {}

    def fake_request(req: request.Request) -> object:
        body = cast(bytes | None, req.data)
        captured["body"] = body.decode("utf-8") if body is not None else None
        return {
            "data": {
                "project": {"projectId": "proj-1"},
                "environment": {"environmentId": "env-1"},
            }
        }

    client = DokployApiClient(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    created = client.create_project(name="wizard", description="Managed", env=None)

    body = json.loads(str(captured["body"]))
    assert body["env"] == ""
    assert created.project_id == "proj-1"


def test_dokploy_client_rejects_invalid_response_shapes() -> None:
    client = DokployApiClient(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        request_fn=lambda req: {"data": {"unexpected": True}},
    )

    with pytest.raises(DokployApiError, match="project.all response must be a list"):
        client.list_projects()


def test_dokploy_client_accepts_root_json_array_responses() -> None:
    client = DokployApiClient(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        request_fn=lambda req: [{"projectId": "proj-1", "name": "wizard", "environments": []}],
    )

    projects = client.list_projects()

    assert projects[0].project_id == "proj-1"


def test_dokploy_client_list_projects_uses_session_fallback_on_api_key_401() -> None:
    def fake_request(req: request.Request) -> object:
        raise error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=BytesIO(b'{"message":"Unauthorized"}'),
        )

    client = DokployApiClient(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        request_fn=fake_request,
        list_projects_session_fallback=lambda: [
            {"projectId": "proj-1", "name": "wizard", "environments": []}
        ],
    )

    projects = client.list_projects()

    assert projects[0].project_id == "proj-1"


def test_dokploy_client_list_projects_re_raises_when_fallback_also_fails() -> None:
    def fake_request(req: request.Request) -> object:
        raise error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=BytesIO(b'{"message":"Unauthorized"}'),
        )

    client = DokployApiClient(
        api_url="https://dokploy.example.com",
        api_key="dokp-key-123",
        request_fn=fake_request,
        list_projects_session_fallback=lambda: (_ for _ in ()).throw(
            DokployApiError(
                'Dokploy API request failed with status 401: {"message":"Unauthorized"}.'
            )
        ),
    )

    with pytest.raises(DokployApiError, match="status 401"):
        client.list_projects()


def test_dokploy_client_create_project_uses_project_create_endpoint() -> None:
    captured: dict[str, object] = {}

    def fake_request(req: request.Request) -> object:
        captured["url"] = req.full_url
        body = cast(bytes | None, req.data)
        captured["body"] = body.decode("utf-8") if body is not None else None
        return {
            "data": {
                "project": {"projectId": "proj-1"},
                "environment": {"environmentId": "env-1"},
            }
        }

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    created = client.create_project(name="wizard-probe", description="probe", env="")

    assert captured["url"] == "https://dokploy.example.com/api/project.create"
    body = json.loads(str(captured["body"]))
    assert body["name"] == "wizard-probe"
    assert created.project_id == "proj-1"
    assert created.environment_id == "env-1"


def test_dokploy_client_deploy_compose_uses_session_fallback_on_api_key_401() -> None:
    requests_seen: list[str] = []

    def fake_request(req: request.Request) -> object:
        requests_seen.append(req.full_url)
        raise error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=BytesIO(b'{"message":"Unauthorized"}'),
        )

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
        deploy_session_fallback=lambda compose_id, title, description: {
            "data": {
                "success": True,
                "composeId": compose_id,
                "message": f"{title}:{description}",
            }
        },
    )

    result = client.deploy_compose(
        compose_id="cmp-1",
        title="probe",
        description="session-fallback",
    )

    assert requests_seen == ["https://dokploy.example.com/api/compose.deploy"]
    assert result.success is True
    assert result.compose_id == "cmp-1"
    assert result.message == "probe:session-fallback"


def test_dokploy_client_deploy_compose_re_raises_when_fallback_also_fails() -> None:
    def fake_request(req: request.Request) -> object:
        raise error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=BytesIO(b'{"message":"Unauthorized"}'),
        )

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
        deploy_session_fallback=lambda compose_id, title, description: (_ for _ in ()).throw(
            DokployApiError(
                'Dokploy API request failed with status 401: {"message":"Unauthorized"}.'
            )
        ),
    )

    with pytest.raises(DokployApiError, match="status 401"):
        client.deploy_compose(compose_id="cmp-1", title="probe", description="fallback-fails")


def test_dokploy_client_create_project_uses_session_fallback_on_api_key_401() -> None:
    def fake_request(req: request.Request) -> object:
        raise error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=BytesIO(b'{"message":"Unauthorized"}'),
        )

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
        project_create_session_fallback=lambda name, description, env: {
            "data": {
                "project": {"projectId": "proj-1"},
                "environment": {"environmentId": "env-1"},
            }
        },
    )

    created = client.create_project(name="wizard-probe", description="probe", env="")

    assert created.project_id == "proj-1"
    assert created.environment_id == "env-1"


def test_dokploy_client_create_compose_uses_session_fallback_on_api_key_401() -> None:
    def fake_request(req: request.Request) -> object:
        raise error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=BytesIO(b'{"message":"Unauthorized"}'),
        )

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
        compose_create_session_fallback=lambda name, environment_id, compose_file, app_name: {
            "data": {"composeId": "cmp-1", "name": name}
        },
        compose_update_session_fallback=lambda compose_id, compose_file: {
            "data": {"composeId": compose_id, "name": "wizard-compose"}
        },
    )

    record = client.create_compose(
        name="wizard-compose",
        environment_id="env-1",
        compose_file="services:{}",
        app_name="wizard-compose",
    )

    assert record.compose_id == "cmp-1"
    assert record.name == "wizard-compose"


def test_dokploy_client_update_compose_uses_session_fallback_on_api_key_401() -> None:
    def fake_request(req: request.Request) -> object:
        raise error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=BytesIO(b'{"message":"Unauthorized"}'),
        )

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
        compose_update_session_fallback=lambda compose_id, compose_file: {
            "data": {"composeId": compose_id, "name": "wizard-compose"}
        },
    )

    record = client.update_compose(compose_id="cmp-1", compose_file="services:{}")

    assert record.compose_id == "cmp-1"
    assert record.name == "wizard-compose"


def test_dokploy_client_ai_providers_all_uses_session_fallback_on_api_key_401() -> None:
    requests_seen: list[str] = []

    def fake_request(req: request.Request) -> object:
        requests_seen.append(req.full_url)
        raise error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=BytesIO(b'{"message":"Unauthorized"}'),
        )

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
        ai_providers_all_session_fallback=lambda: {
            "data": [
                {
                    "aiId": "ai-1",
                    "name": "Dokploy Wizard LiteLLM",
                    "apiUrl": "http://litellm:4000/v1",
                    "apiKey": "sk-dokploy-ai",
                    "model": "local/model",
                    "isEnabled": True,
                }
            ]
        },
    )

    providers = client.ai_providers_all()

    assert requests_seen == ["https://dokploy.example.com/api/ai.getAll"]
    assert providers[0].ai_id == "ai-1"
    assert providers[0].name == "Dokploy Wizard LiteLLM"


def test_dokploy_client_ai_provider_create_uses_session_fallback_on_api_key_401() -> None:
    fallback_payloads: list[tuple[str, str, str, str, bool]] = []

    def fake_request(req: request.Request) -> object:
        raise error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=BytesIO(b'{"message":"Unauthorized"}'),
        )

    def fallback(name: str, api_url: str, api_key: str, model: str, is_enabled: bool) -> object:
        fallback_payloads.append((name, api_url, api_key, model, is_enabled))
        return {
            "data": {
                "aiId": "ai-1",
                "name": name,
                "apiUrl": api_url,
                "apiKey": api_key,
                "model": model,
                "isEnabled": is_enabled,
            }
        }

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
        ai_provider_create_session_fallback=fallback,
    )

    provider = client.ai_provider_create(
        name="Dokploy Wizard LiteLLM",
        api_url="http://litellm:4000/v1",
        api_key="sk-dokploy-ai",
        model="local/model",
        is_enabled=True,
    )

    assert fallback_payloads == [
        ("Dokploy Wizard LiteLLM", "http://litellm:4000/v1", "sk-dokploy-ai", "local/model", True)
    ]
    assert provider.ai_id == "ai-1"
    assert provider.api_key == "sk-dokploy-ai"


def test_dokploy_client_ai_provider_update_uses_session_fallback_on_api_key_401() -> None:
    fallback_payloads: list[tuple[str, str, str, str, str, bool]] = []

    def fake_request(req: request.Request) -> object:
        raise error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=BytesIO(b'{"message":"Unauthorized"}'),
        )

    def fallback(
        ai_id: str,
        name: str,
        api_url: str,
        api_key: str,
        model: str,
        is_enabled: bool,
    ) -> object:
        fallback_payloads.append((ai_id, name, api_url, api_key, model, is_enabled))
        return {
            "data": {
                "aiId": ai_id,
                "name": name,
                "apiUrl": api_url,
                "apiKey": api_key,
                "model": model,
                "isEnabled": is_enabled,
            }
        }

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
        ai_provider_update_session_fallback=fallback,
    )

    provider = client.ai_provider_update(
        ai_id="ai-1",
        name="Dokploy Wizard LiteLLM",
        api_url="http://litellm:4000/v1",
        api_key="sk-dokploy-ai",
        model="local/model",
        is_enabled=True,
    )

    assert fallback_payloads == [
        (
            "ai-1",
            "Dokploy Wizard LiteLLM",
            "http://litellm:4000/v1",
            "sk-dokploy-ai",
            "local/model",
            True,
        )
    ]
    assert provider.ai_id == "ai-1"
    assert provider.is_enabled is True


def test_dokploy_client_ai_provider_fallback_only_handles_api_key_401() -> None:
    def fake_request(req: request.Request) -> object:
        raise error.HTTPError(
            req.full_url,
            500,
            "Server Error",
            hdrs=Message(),
            fp=BytesIO(b'{"message":"boom"}'),
        )

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
        ai_providers_all_session_fallback=lambda: [],
    )

    with pytest.raises(DokployApiError, match="status 500"):
        client.ai_providers_all()


def test_dokploy_client_lists_compose_schedules_with_query_string() -> None:
    captured: dict[str, object] = {}

    def fake_request(req: request.Request) -> object:
        captured["url"] = req.full_url
        return {
            "data": [
                {
                    "scheduleId": "sch-1",
                    "name": "wizard-gitea-backup",
                    "serviceName": "wizard-gitea",
                    "cronExpression": "*/15 * * * *",
                    "timezone": "UTC",
                    "shellType": "bash",
                    "command": "gitea dump -c /app.ini",
                    "enabled": True,
                }
            ]
        }

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    schedules = client.list_compose_schedules(compose_id="cmp-1")

    assert captured["url"] == (
        "https://dokploy.example.com/api/schedule.list?id=cmp-1&scheduleType=compose"
    )
    assert schedules[0].schedule_id == "sch-1"
    assert schedules[0].service_name == "wizard-gitea"


def test_dokploy_client_creates_compose_schedule_with_expected_payload() -> None:
    captured: dict[str, object] = {}

    def fake_request(req: request.Request) -> object:
        captured["url"] = req.full_url
        body = cast(bytes | None, req.data)
        captured["body"] = json.loads(body.decode("utf-8")) if body is not None else None
        return {
            "data": {
                "scheduleId": "sch-1",
                "name": "wizard-gitea-backup",
                "serviceName": "wizard-gitea",
                "cronExpression": "*/15 * * * *",
                "timezone": "UTC",
                "shellType": "bash",
                "command": "gitea dump -c /app.ini",
                "enabled": True,
            }
        }

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    record = client.create_schedule(
        name="wizard-gitea-backup",
        compose_id="cmp-1",
        service_name="wizard-gitea",
        cron_expression="*/15 * * * *",
        timezone="UTC",
        shell_type="bash",
        command="gitea dump -c /app.ini",
        enabled=True,
    )

    assert captured["url"] == "https://dokploy.example.com/api/schedule.create"
    assert captured["body"] == {
        "name": "wizard-gitea-backup",
        "composeId": "cmp-1",
        "serviceName": "wizard-gitea",
        "cronExpression": "*/15 * * * *",
        "timezone": "UTC",
        "shellType": "bash",
        "command": "gitea dump -c /app.ini",
        "scheduleType": "compose",
        "enabled": True,
    }
    assert record.schedule_id == "sch-1"


def test_dokploy_client_updates_compose_schedule_with_expected_payload() -> None:
    captured: dict[str, object] = {}

    def fake_request(req: request.Request) -> object:
        captured["url"] = req.full_url
        body = cast(bytes | None, req.data)
        captured["body"] = json.loads(body.decode("utf-8")) if body is not None else None
        return {
            "data": {
                "scheduleId": "sch-1",
                "name": "wizard-gitea-backup",
                "serviceName": "wizard-gitea",
                "cronExpression": "0 * * * *",
                "timezone": "America/Detroit",
                "shellType": "bash",
                "command": "gitea dump -c /app.ini",
                "enabled": True,
            }
        }

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    record = client.update_schedule(
        schedule_id="sch-1",
        name="wizard-gitea-backup",
        compose_id="cmp-1",
        service_name="wizard-gitea",
        cron_expression="0 * * * *",
        timezone="America/Detroit",
        shell_type="bash",
        command="gitea dump -c /app.ini",
        enabled=True,
    )

    assert captured["url"] == "https://dokploy.example.com/api/schedule.update"
    assert captured["body"] == {
        "scheduleId": "sch-1",
        "name": "wizard-gitea-backup",
        "composeId": "cmp-1",
        "serviceName": "wizard-gitea",
        "cronExpression": "0 * * * *",
        "timezone": "America/Detroit",
        "shellType": "bash",
        "command": "gitea dump -c /app.ini",
        "scheduleType": "compose",
        "enabled": True,
    }
    assert record.timezone == "America/Detroit"


def test_dokploy_client_ai_provider_test_connection_uses_session_fallback() -> None:
    fallback_payloads: list[tuple[str, str, str]] = []

    def fallback(api_url: str, api_key: str, model: str) -> object:
        fallback_payloads.append((api_url, api_key, model))
        return {"data": {"success": True, "message": "ok"}}

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        ai_provider_test_connection_session_fallback=fallback,
    )

    result = client.ai_provider_test_connection(
        api_url="http://litellm:4000/v1",
        api_key="sk-dokploy-ai",
        model="local/model",
    )

    assert fallback_payloads == [("http://litellm:4000/v1", "sk-dokploy-ai", "local/model")]
    assert result.success is True
    assert result.message == "ok"


def test_dokploy_client_ai_provider_test_connection_requires_session_fallback() -> None:
    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
    )

    with pytest.raises(DokployApiError, match="session fallback"):
        client.ai_provider_test_connection(
            api_url="http://litellm:4000/v1",
            api_key="sk-dokploy-ai",
            model="local/model",
        )


def _http_error(
    req: request.Request, code: int, *, retry_after: str | None = None
) -> error.HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return error.HTTPError(
        req.full_url, code, "reason", headers, BytesIO(b'{"message":"Rate limit exceeded"}')
    )


def test_dokploy_client_retries_429_honoring_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda seconds: sleeps.append(seconds))
    attempts = 0

    def fake_request(req: request.Request) -> object:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _http_error(req, 429, retry_after="2")
        return {"data": []}

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    assert client.list_projects() == ()
    assert attempts == 2
    assert sleeps == [2.0]


def test_dokploy_client_gives_up_after_bounded_429_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dokploy_wizard.dokploy import client as client_module

    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda seconds: sleeps.append(seconds))
    attempts = 0

    def fake_request(req: request.Request) -> object:
        nonlocal attempts
        attempts += 1
        raise _http_error(req, 429)

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    with pytest.raises(DokployApiError, match="status 429"):
        client.list_projects()
    assert attempts == 1 + client_module._DOKPLOY_429_MAX_RETRIES
    # No Retry-After header: the bounded fallback delay applies per retry.
    assert sleeps == [client_module._DOKPLOY_429_FALLBACK_DELAY_SECONDS] * 3


def test_dokploy_client_does_not_retry_non_429_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda seconds: sleeps.append(seconds))
    attempts = 0

    def fake_request(req: request.Request) -> object:
        nonlocal attempts
        attempts += 1
        raise _http_error(req, 500)

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    with pytest.raises(DokployApiError, match="status 500"):
        client.list_projects()
    assert attempts == 1
    assert sleeps == []


def test_dokploy_client_deletes_compose_with_json_payload() -> None:
    captured: dict[str, object] = {}

    def fake_request(req: request.Request) -> object:
        captured["url"] = req.full_url
        body = cast(bytes | None, req.data)
        captured["body"] = body.decode("utf-8") if body is not None else None
        return {"composeId": "cmp-1", "name": "wizard-probe"}

    client = DokployApiClient(
        api_url="https://dokploy.example.com/api",
        api_key="dokp-key-123",
        request_fn=fake_request,
    )

    client.delete_compose(compose_id="cmp-1")

    assert captured["url"] == "https://dokploy.example.com/api/compose.delete"
    # B4 rollout pass 1: deleteVolumes always rides the payload (the CLI's
    # required option; false keeps --retain-data volumes, ADR 0027 gap lane).
    assert json.loads(str(captured["body"])) == {
        "composeId": "cmp-1",
        "deleteVolumes": False,
    }
