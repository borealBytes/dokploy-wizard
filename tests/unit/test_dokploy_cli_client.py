# pyright: reportMissingImports=false

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, cast
from urllib import request

import pytest

from dokploy_wizard.dokploy.cli_client import (
    DokployApiError,
    DokployCliApiClient,
    make_token_client,
)


class FakeRun:
    """Records CLI invocations; answers from a queue of JSON strings."""

    def __init__(self, *responses: object) -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self._responses = list(responses)

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> str:
        self.calls.append((list(argv), dict(env)))
        assert self._responses, f"unexpected CLI call: {argv}"
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return json.dumps(response)

    @property
    def last_argv(self) -> list[str]:
        return self.calls[-1][0]

    @property
    def last_env(self) -> dict[str, str]:
        return self.calls[-1][1]


_SCHEDULE_TRUE = {
    "scheduleId": "sch-1",
    "name": "backup",
    "enabled": True,
    "cronExpression": "0 3 * * *",
    "shellType": "bash",
    "command": "pg_dump",
    "scheduleType": "compose",
}
_SCHEDULE_FALSE = {**_SCHEDULE_TRUE, "enabled": False}


def _client(
    *responses: object, request_fn: Any = None
) -> tuple[DokployCliApiClient, FakeRun]:
    run = FakeRun(*responses)
    client = DokployCliApiClient(
        api_url="https://dokploy.example.test",
        api_key="dokp-key-123",
        cli_command=("dokploy",),
        run_fn=run,
        request_fn=request_fn,
    )
    return client, run


def test_list_projects_shells_project_all_with_token_in_env() -> None:
    client, run = _client(
        [{"projectId": "proj-1", "name": "wizard", "environments": []}],
    )
    projects = client.list_projects()

    assert run.last_argv == ["dokploy", "project", "all", "--json"]
    assert run.last_env["DOKPLOY_URL"] == "https://dokploy.example.test"
    assert run.last_env["DOKPLOY_AUTH_TOKEN"] == "dokp-key-123"
    assert "dokp-key-123" not in run.last_argv  # token never rides argv
    assert projects[0].project_id == "proj-1"


def test_create_project_flags_payload_fields() -> None:
    client, run = _client(
        {"project": {"projectId": "proj-2"}, "environment": {"environmentId": "env-2"}}
    )
    created = client.create_project(name="wizard", description="managed", env="")

    assert run.last_argv[:3] == ["dokploy", "project", "create"]
    joined = " ".join(run.last_argv)
    assert "--name wizard" in joined and "--description managed" in joined
    assert created.project_id == "proj-2" and created.environment_id == "env-2"


def test_create_compose_chains_create_then_update_with_yaml_flag() -> None:
    client, run = _client(
        {"composeId": "cmp-1", "name": "wizard-shared"},
        {"composeId": "cmp-1", "name": "wizard-shared"},
    )
    record = client.create_compose(
        name="wizard-shared",
        environment_id="env-1",
        compose_file="services:\n  a:\n    image: x\n",
        app_name="wizard-shared",
    )

    assert record.compose_id == "cmp-1"
    assert run.calls[0][0][:3] == ["dokploy", "compose", "create"]
    assert run.calls[1][0][:3] == ["dokploy", "compose", "update"]
    update = run.calls[1][0]
    assert update[update.index("--composeFile") + 1] == "services:\n  a:\n    image: x\n"


def test_schedule_list_get_query_becomes_flags() -> None:
    client, run = _client([])
    client.list_compose_schedules(compose_id="cmp-9")

    joined = " ".join(run.last_argv)
    assert "schedule list" in joined
    assert "--id cmp-9" in joined and "--scheduleType compose" in joined


def test_schedule_create_maps_enabled_bool_to_presence_flag() -> None:
    client, run = _client(_SCHEDULE_TRUE)
    client.create_schedule(
        name="backup",
        compose_id="cmp-1",
        service_name="litellm",
        cron_expression="0 3 * * *",
        timezone="UTC",
        shell_type="bash",
        command="pg_dump",
        enabled=True,
    )
    assert "--enabled" in run.last_argv


def test_false_boolean_delegates_to_inherited_rest_lane() -> None:
    seen: list[str] = []

    def fake_request(req: request.Request) -> object:
        seen.append(req.full_url)
        return {"data": _SCHEDULE_FALSE}

    client, run = _client(request_fn=fake_request)
    client.update_schedule(
        schedule_id="sch-1",
        name="backup",
        compose_id="cmp-1",
        service_name="litellm",
        cron_expression="0 3 * * *",
        timezone="UTC",
        shell_type="bash",
        command="pg_dump",
        enabled=False,
    )

    assert run.calls == []  # CLI untouched
    assert seen == ["https://dokploy.example.test/api/schedule.update"]


def test_compose_delete_true_ships_the_required_delete_volumes_flag() -> None:
    # B4 rollout pass 1 measured it: the pinned CLI makes --deleteVolumes a
    # REQUIRED option on compose delete, so the payload always carries the key
    # and the flag renders when the caller means it (ADR 0029 connector
    # retire — the app has no volumes, but the posture is honest).
    client, run = _client({"success": True})
    client.delete_compose(compose_id="cmp-1", delete_volumes=True)

    assert run.last_argv == [
        "dokploy",
        "compose",
        "delete",
        "--composeId",
        "cmp-1",
        "--deleteVolumes",
        "--json",
    ]


def test_compose_delete_false_rides_the_rest_presence_gap() -> None:
    # deleteVolumes=false cannot render on a presence-only flag (measured
    # 0.30.7, ADR 0027): the call falls through to the inherited REST lane
    # with the explicit false, so --retain-data uninstalls keep volumes.
    seen: list[tuple[str, bytes | None]] = []

    def fake_request(req: request.Request) -> object:
        seen.append((req.full_url, cast("bytes | None", req.data)))
        return {"data": {"deleted": True}}

    client, run = _client([], request_fn=fake_request)
    client.delete_compose(compose_id="cmp-1", delete_volumes=False)

    assert run.calls == []  # CLI untouched
    assert seen and seen[0][0] == "https://dokploy.example.test/api/compose.delete"
    assert seen[0][1] is not None
    assert json.loads(seen[0][1]) == {"composeId": "cmp-1", "deleteVolumes": False}


def test_unmapped_path_fails_loudly() -> None:
    client, _run = _client()
    with pytest.raises(DokployApiError, match="no recorded verb"):
        client._request_json("POST", "/api/mystery.thing", {})


def test_nonzero_exit_surfaces_detail_and_401_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from dokploy_wizard.dokploy.cli_client import _default_run

    class Proc:
        returncode = 7
        stdout = ""
        stderr = '{"error": {"message": "Unauthorized 401"}}'

    def boom(*args: object, **kwargs: object) -> Proc:
        return Proc()

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(DokployApiError, match="status 401"):
        _default_run(["dokploy", "project", "all"], {}, 1.0)


def test_factory_probes_the_global_binary_first(monkeypatch: pytest.MonkeyPatch) -> None:
    import dokploy_wizard.dokploy.cli_client as mod

    monkeypatch.setattr(mod, "_RESOLVED_CLI", mod._UNPROBED)
    run = FakeRun("0.30.7")
    client = make_token_client(
        api_url="https://dokploy.example.test",
        api_key="k",
        transport="auto",  # override the suite-wide rest seal
        run_fn=run,
    )
    assert isinstance(client, DokployCliApiClient)
    assert run.calls[0][0] == ["dokploy", "--version"]  # global binary wins over npx


def test_factory_falls_back_to_rest_when_cli_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    import dokploy_wizard.dokploy.cli_client as mod

    monkeypatch.setattr(mod, "_RESOLVED_CLI", None)
    client = make_token_client(
        api_url="https://dokploy.example.test", api_key="k", transport="auto"
    )
    from dokploy_wizard.dokploy.client import DokployApiClient

    assert isinstance(client, DokployApiClient)
    assert not isinstance(client, DokployCliApiClient)


def test_factory_transport_force_rest_and_unknown_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    import dokploy_wizard.dokploy.cli_client as mod

    monkeypatch.setattr(mod, "_RESOLVED_CLI", None)
    client = make_token_client(
        api_url="https://dokploy.example.test", api_key="k", transport="rest"
    )
    from dokploy_wizard.dokploy.client import DokployApiClient

    assert isinstance(client, DokployApiClient)
    with pytest.raises(DokployApiError, match="no pinned CLI"):
        make_token_client(
            api_url="https://dokploy.example.test", api_key="k", transport="cli"
        )
