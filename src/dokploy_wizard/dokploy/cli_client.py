"""CLI-first Dokploy token-lane client (ADR 0027).

Same public surface as :class:`DokployApiClient` (it is a subclass, so all
parsing, normalization, and session-fallback machinery are inherited), but
every token-authenticated call shells out to the official ``dokploy`` CLI
(ADR 0026) with ``--json`` instead of hand-rolling HTTP: the response of a
CLI verb is byte-identical to the REST procedure it wraps, so the parent's
parsers accept it unchanged.

Measured boundaries (2026-12-12 box, CLI 0.30.7):

* Auth travels via the CLI's own environment (``DOKPLOY_URL`` +
  ``DOKPLOY_AUTH_TOKEN``) — the token never rides in argv, where ``ps``
  would expose it. Flag VALUES do ride in argv (single-tenant root box;
  noted for the record).
* Booleans: the generated flags are presence-only (``--enabled`` sets
  true). A *false* on an update verb has no admitted spelling that
  survived testing, so :meth:`_flagize` raises and the caller keeps REST
  for that one field pairing (measured gap, ADR 0027 exception 4).
* ``schedule list`` addresses the compose through ``--id`` (the REST
  query mirrors it: ``?id=<composeId>&scheduleType=compose``).
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast
from urllib import parse as url_parse

from .client import DokployApiClient
from .client import DokployApiError as DokployApiError

# ADR 0005 discipline: pin the CLI version; the upgrade checklist
# re-verifies this table when the pin moves.
DOKPLOY_CLI_VERSION = "0.30.7"
DEFAULT_CLI_COMMAND: tuple[str, ...] = (
    "npx",
    "-y",
    f"@dokploy/cli@{DOKPLOY_CLI_VERSION}",
)

# (METHOD, path-without-query) -> CLI group + verb. Verbs absent here make
# the client fail loudly rather than guess.
_VERBS: dict[tuple[str, str], tuple[str, str]] = {
    ("GET", "/api/project.all"): ("project", "all"),
    ("POST", "/api/project.create"): ("project", "create"),
    ("POST", "/api/project.remove"): ("project", "remove"),
    ("POST", "/api/compose.create"): ("compose", "create"),
    ("POST", "/api/compose.update"): ("compose", "update"),
    ("POST", "/api/compose.deploy"): ("compose", "deploy"),
    ("POST", "/api/compose.delete"): ("compose", "delete"),
    ("GET", "/api/schedule.list"): ("schedule", "list"),
    ("POST", "/api/schedule.create"): ("schedule", "create"),
    ("POST", "/api/schedule.update"): ("schedule", "update"),
    ("POST", "/api/schedule.delete"): ("schedule", "delete"),
    ("GET", "/api/ai.getAll"): ("ai", "get-all"),
    ("POST", "/api/ai.create"): ("ai", "create"),
    ("POST", "/api/ai.update"): ("ai", "update"),
    ("POST", "/api/ai.delete"): ("ai", "delete"),
    # ADR 0029 fix 9 (docs measured 2026-12-14): the traefik env lane is
    # first-class in the pinned CLI — read/writeTraefikEnv plus the health
    # poll the write's background recreate demands.
    ("GET", "/api/settings.readTraefikEnv"): ("settings", "read-traefik-env"),
    ("POST", "/api/settings.writeTraefikEnv"): ("settings", "write-traefik-env"),
    ("GET", "/api/settings.health"): ("settings", "health"),
}

# Body-key renames where the CLI flag differs from the REST payload key
# (measured with --help; only the schedule-list GET query needs it).
_QUERY_FLAG_ALIASES = {"id": "id"}

RunFn = Callable[[Sequence[str], Mapping[str, str], float], str]


class _NotCliRepresentable(Exception):
    """Payload the pinned CLI cannot express; rides the inherited REST lane."""


def _default_run(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> str:
    proc = subprocess.run(  # noqa: S603
        list(argv),
        capture_output=True,
        text=True,
        env=dict(env),
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        # The CLI exits nonzero WITHOUT surfacing the HTTP status, but its
        # body echoes the API error object; a 401 in the detail must read as
        # "status 401" so the parent's session-fallback lanes still fire.
        marker = "status 401" if "401" in detail else f"status {proc.returncode}"
        raise DokployApiError(
            f"Dokploy CLI request failed with {marker}: {detail[:400]}."
        )
    return proc.stdout


class DokployCliApiClient(DokployApiClient):
    """Token lane over the official CLI; drop-in for DokployApiClient."""

    def __init__(
        self,
        *,
        api_url: str,
        api_key: str,
        cli_command: Sequence[str] | None = None,
        run_fn: RunFn | None = None,
        timeout_seconds: float = 60.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(api_url=api_url, api_key=api_key, **kwargs)
        self._cli_command = tuple(cli_command or DEFAULT_CLI_COMMAND)
        self._run_fn = run_fn or _default_run
        self._timeout = timeout_seconds

    # -- transport override -------------------------------------------------
    def _request_json(
        self, method: str, path: str, payload: Any | None = None, *, allow_scalar: bool = False
    ) -> Any:
        try:
            argv = self._argv_for(method, path, payload)
        except _NotCliRepresentable:
            # A payload the pinned CLI cannot express (measured: boolean
            # false on presence-only flags) transparently rides the inherited
            # REST lane — CLI-PREFERRED per ADR 0027, not CLI-or-die; the
            # exception class documents the exact gap.
            return super()._request_json(method, path, payload, allow_scalar=allow_scalar)
        env = {**os.environ, "DOKPLOY_URL": self._api_url, "DOKPLOY_AUTH_TOKEN": self._api_key}
        raw = self._run_fn(argv, env, self._timeout)
        text = raw.strip()
        if not text:
            return True if allow_scalar else {}
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise DokployApiError(f"Dokploy CLI returned non-JSON output: {text[:200]}.") from exc
        if isinstance(parsed, dict):
            return parsed.get("data", parsed)
        if isinstance(parsed, list) or allow_scalar:
            return parsed
        raise DokployApiError("Dokploy CLI response must decode to a JSON object or array.")

    # -- payload -> flags ----------------------------------------------------
    def _argv_for(self, method: str, path: str, payload: Any | None) -> list[str]:
        verb = _VERBS.get((method, path.split("?", 1)[0]))
        if verb is None:
            raise DokployApiError(
                f"Dokploy CLI has no recorded verb for {method} {path} (ADR 0027: measure it,"
                " do not guess it)."
            )
        group, name = verb
        argv = [*self._cli_command, group, name]
        argv.extend(self._flagize(method, path, payload))
        argv.append("--json")
        return argv

    def _flagize(self, method: str, path: str, payload: Any | None) -> list[str]:
        if payload is None:
            if "?" not in path:
                return []
            fields = url_parse.parse_qs(path.split("?", 1)[1])
            return [
                item
                for key in sorted(fields)
                for item in (f"--{key}", fields[key][0])
            ]
        if not isinstance(payload, dict):
            raise DokployApiError("Dokploy CLI transport expects object payloads.")
        flags: list[str] = []
        for key, value in payload.items():
            if value is None:
                continue
            flag = _QUERY_FLAG_ALIASES.get(key, key)
            if isinstance(value, bool):
                if value is True:
                    flags.append(f"--{flag}")
                    continue
                raise _NotCliRepresentable(
                    f"Dokploy CLI flag --{flag} cannot carry false (presence-only booleans;"
                    " measured 0.30.7; ADR 0027 exception)."
                )
            flags.extend([f"--{flag}", _scalar(value)])
        return flags


def _scalar(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value)


_UNPROBED: Any = object()
_RESOLVED_CLI: Any = _UNPROBED


def cli_available(
    cli_command: Sequence[str] | None = None, *, run_fn: RunFn | None = None
) -> bool:
    """Probe once: is the pinned official CLI runnable in this environment?"""
    return resolved_cli_command(cli_command, run_fn=run_fn) is not None


_CANDIDATE_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("dokploy",),  # globally installed (what the installer's apt lane produces)
    DEFAULT_CLI_COMMAND,  # npx fallback, still version-pinned
)


def resolved_cli_command(
    cli_command: Sequence[str] | None = None, *, run_fn: RunFn | None = None
) -> tuple[str, ...] | None:
    """First candidate command whose --version probe succeeds (cached)."""
    global _RESOLVED_CLI  # noqa: PLW0603
    if cli_command is not None:
        return tuple(cli_command)
    if _RESOLVED_CLI is _UNPROBED:
        probe = run_fn or _default_run
        found = None
        for candidate in _CANDIDATE_COMMANDS:
            try:
                probe([*candidate, "--version"], dict(os.environ), 30.0)
            except (DokployApiError, OSError):
                continue
            found = candidate
            break
        globals()["_RESOLVED_CLI"] = found
    return cast("tuple[str, ...] | None", _RESOLVED_CLI)


def make_token_client(
    *,
    api_url: str,
    api_key: str,
    transport: str | None = None,
    cli_command: Sequence[str] | None = None,
    run_fn: RunFn | None = None,
    rest_cls: type[DokployApiClient] | None = None,
    **kwargs: Any,
) -> DokployApiClient:
    """ADR 0027 factory: the CLI lane whenever it exists, REST otherwise.

    ``transport`` (or ``DOKPLOY_WIZARD_TRANSPORT``) may force ``"rest"`` or
    ``"cli"``; the default ``"auto"`` prefers the official CLI and falls
    back to the inherited HTTP client when the binary is not installed
    (e.g. a host pre-dating the nodejs apt lane).
    """
    rest = rest_cls or DokployApiClient
    chosen = (transport or os.environ.get("DOKPLOY_WIZARD_TRANSPORT", "auto")).strip().lower()
    if chosen == "rest":
        return rest(api_url=api_url, api_key=api_key, **kwargs)
    resolved = resolved_cli_command(cli_command, run_fn=run_fn)
    if resolved is not None:
        return DokployCliApiClient(
            api_url=api_url,
            api_key=api_key,
            cli_command=resolved,
            run_fn=run_fn,
            **kwargs,
        )
    if chosen == "cli":
        raise DokployApiError("DOKPLOY_WIZARD_TRANSPORT=cli but no pinned CLI answered.")
    return rest(api_url=api_url, api_key=api_key, **kwargs)
