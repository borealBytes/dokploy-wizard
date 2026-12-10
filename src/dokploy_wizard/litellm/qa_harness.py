# ruff: noqa: E501
from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib import error, request
from urllib.parse import urlsplit

from dokploy_wizard.litellm.model_catalog import DEFAULT_LOCAL_CANONICAL_ALIAS
from dokploy_wizard.networking import resolve_litellm_admin_hostname
from dokploy_wizard.state import DesiredState, RawEnvInput, parse_env_file, resolve_desired_state

_ACCESS_ALLOWED_STATUSES = (302, 401, 403)
_CURL_IMAGE = "curlimages/curl:8.7.1"
_READINESS_PATH = "/health/readiness"
_ADMIN_UI_PATH = "/ui"
_CHAT_COMPLETIONS_PATH = "/v1/chat/completions"
_SMOKE_MODEL = DEFAULT_LOCAL_CANONICAL_ALIAS


class LiteLLMAdminAccessCheckError(RuntimeError):
    """Raised when the public LiteLLM admin route is not Access-protected."""


class LiteLLMAdminUiCheckError(RuntimeError):
    """Raised when LiteLLM's own admin UI is not serving."""


class LiteLLMAdminQaHarnessError(RuntimeError):
    """Raised when a LiteLLM admin QA harness command fails."""


@dataclass(frozen=True)
class LiteLLMAdminQaCheck:
    name: str
    shell_command: str
    command: tuple[str, ...] | None
    success_criteria: str
    failure_criteria: str


@dataclass(frozen=True)
class LiteLLMAdminQaHarness:
    admin_url: str
    internal_url: str
    internal_ui_url: str
    checks: tuple[LiteLLMAdminQaCheck, ...]


def build_litellm_admin_qa_harness(
    *, raw_env: RawEnvInput, desired_state: DesiredState, door_owned: bool = False
) -> LiteLLMAdminQaHarness:
    admin_hostname = resolve_litellm_admin_hostname(raw_env=raw_env, desired_state=desired_state)
    if admin_hostname is None or desired_state.shared_core.litellm is None:
        raise LiteLLMAdminQaHarnessError(
            "LiteLLM shared-core admin QA requires a planned LiteLLM service."
        )

    internal_url = f"http://{desired_state.shared_core.litellm.service_name}:4000{_READINESS_PATH}"
    internal_ui_url = f"http://{desired_state.shared_core.litellm.service_name}:4000{_ADMIN_UI_PATH}"
    admin_url = f"https://{admin_hostname}"
    shared_network_command = _shared_network_readiness_command(
        stack_name=desired_state.stack_name,
        internal_url=internal_url,
    )
    shared_network_ui_command = _shared_network_readiness_command(
        stack_name=desired_state.stack_name,
        internal_url=internal_ui_url,
    )
    checks = [
        LiteLLMAdminQaCheck(
            name="public-admin-access",
            shell_command=_public_access_shell_command(admin_url, door_owned=door_owned),
            command=None,
            success_criteria=(
                "Anonymous request answers the Casdoor login (200 on the SSO login "
                "shell, whose keyless API stays 401) — ADR 0020 directive."
                if door_owned
                else "Anonymous request returns a Cloudflare Access challenge/deny status (302/401/403)."
            ),
            failure_criteria=(
                "Public admin must never expose data unauthenticated."
            ),
        ),
        LiteLLMAdminQaCheck(
            name="admin-ui-serving",
            shell_command=shlex.join(shared_network_ui_command),
            command=shared_network_ui_command,
            success_criteria="LiteLLM's own admin UI answers 200 from inside the shared network.",
            failure_criteria=(
                "Admin UI request failed: the UI is not serving even though the "
                "gateway may answer readiness."
            ),
        ),
        LiteLLMAdminQaCheck(
            name="shared-network-readiness",
            shell_command=shlex.join(shared_network_command),
            command=shared_network_command,
            success_criteria="Shared Docker network can reach LiteLLM readiness over service DNS.",
            failure_criteria="Container-network probe cannot reach the internal LiteLLM readiness endpoint.",
        ),
        LiteLLMAdminQaCheck(
            name="shared-network-chat-completion",
            shell_command=_shared_network_chat_completion_shell_command(
                state_dir=Path(".dokploy-wizard-state"),
                stack_name=desired_state.stack_name,
                service_name=desired_state.shared_core.litellm.service_name,
            ),
            command=(
                "sh",
                "-lc",
                _shared_network_chat_completion_shell_command(
                    state_dir=Path(".dokploy-wizard-state"),
                    stack_name=desired_state.stack_name,
                    service_name=desired_state.shared_core.litellm.service_name,
                ),
            ),
            success_criteria=(
                "Shared Docker network can perform an authenticated chat completion "
                f"against LiteLLM using model {_SMOKE_MODEL}."
            ),
            failure_criteria=(
                "Internal LiteLLM chat completion cannot authenticate or cannot "
                f"access the {_SMOKE_MODEL} alias."
            ),
        ),
    ]

    if desired_state.enable_tailscale and desired_state.tailscale_enable_ssh:
        assert desired_state.tailscale_hostname is not None
        tailnet_command = _tailnet_readiness_command(
            tailscale_hostname=desired_state.tailscale_hostname,
            shared_network_command=shared_network_command,
        )
        checks.append(
            LiteLLMAdminQaCheck(
                name="tailnet-host-readiness",
                shell_command=shlex.join(tailnet_command),
                command=tailnet_command,
                success_criteria="Tailnet host reachability can run the same shared-network readiness probe without OTP.",
                failure_criteria="Tailnet host path cannot reach or execute the internal LiteLLM readiness probe.",
            )
        )

    return LiteLLMAdminQaHarness(
        admin_url=admin_url,
        internal_url=internal_url,
        internal_ui_url=internal_ui_url,
        checks=tuple(checks),
    )


def verify_public_litellm_admin_access(
    url: str,
    *,
    request_fn: Callable[[request.Request], object] | None = None,
    door_owned: bool = False,
) -> None:
    req = request.Request(url=url, method="GET", headers={"Accept": "text/html"})
    sender = request_fn or _default_public_request
    try:
        response = sender(req)
    except error.HTTPError as exc:
        if exc.code in _ACCESS_ALLOWED_STATUSES:
            return
        if exc.code == 200 and door_owned:
            _verify_keyless_api_stays_shut(url, sender=sender)
            return
        raise LiteLLMAdminAccessCheckError(
            f"LiteLLM public admin access returned unexpected status {exc.code}; expected one of {_ACCESS_ALLOWED_STATUSES} and never 200."
        ) from exc
    except error.URLError as exc:
        raise LiteLLMAdminAccessCheckError(
            f"LiteLLM public admin access check failed: {exc.reason}."
        ) from exc

    status = getattr(response, "status", None)
    close = getattr(response, "close", None)
    if callable(close):
        close()
    if status in _ACCESS_ALLOWED_STATUSES:
        return
    if status == 200 and door_owned:
        # ADR 0020 directive: under the Casdoor door the login shell is public
        # by design (AUTO_REDIRECT_UI_LOGIN_TO_SSO bounces it to the IdP in
        # the browser); the no-leak proof is the keyless API on the same
        # origin staying 401/403.
        _verify_keyless_api_stays_shut(url, sender=sender)
        return
    if status == 200:
        raise LiteLLMAdminAccessCheckError(
            "LiteLLM public admin access returned 200 without Cloudflare Access protection."
        )
    raise LiteLLMAdminAccessCheckError(
        f"LiteLLM public admin access returned unexpected status {status}; expected one of {_ACCESS_ALLOWED_STATUSES}."
    )


def _verify_keyless_api_stays_shut(
    url: str, *, sender: Callable[[request.Request], object]
) -> None:
    parts = urlsplit(url)
    api_url = f"{parts.scheme}://{parts.netloc}/user/list"
    try:
        response = sender(request.Request(url=api_url, method="GET"))
    except error.HTTPError as exc:
        if exc.code in (401, 403):
            return
        raise LiteLLMAdminAccessCheckError(
            f"LiteLLM keyless API probe returned unexpected status {exc.code}; expected 401."
        ) from exc
    except error.URLError as exc:
        raise LiteLLMAdminAccessCheckError(
            f"LiteLLM keyless API probe failed: {exc.reason}."
        ) from exc
    status = getattr(response, "status", None)
    close = getattr(response, "close", None)
    if callable(close):
        close()
    if status in (401, 403):
        return
    raise LiteLLMAdminAccessCheckError(
        f"LiteLLM API answered {status} without a key while the door owns the "
        "login; the public page must be a shell, not data."
    )


def verify_internal_litellm_admin_ui(
    url: str,
    *,
    request_fn: Callable[[request.Request], object] | None = None,
) -> None:
    """Require LiteLLM's own admin UI to answer 200.

    /health/readiness passes while the UI bundle fails to serve, so "the gateway is
    up" and "the operator can sign in" are different facts. This request must be made
    from inside the stack: from outside, Cloudflare Access answers 302 whether the UI
    works or not, which is exactly the ambiguity the public check cannot resolve.
    """
    req = request.Request(url=url, method="GET", headers={"Accept": "text/html"})
    sender = request_fn or _default_internal_request
    try:
        response = sender(req)
    except error.HTTPError as exc:
        raise LiteLLMAdminUiCheckError(
            f"LiteLLM admin UI returned unexpected status {exc.code}; expected 200."
        ) from exc
    except error.URLError as exc:
        raise LiteLLMAdminUiCheckError(f"LiteLLM admin UI check failed: {exc.reason}.") from exc

    status = getattr(response, "status", None)
    close = getattr(response, "close", None)
    if callable(close):
        close()
    if status == 200:
        return
    raise LiteLLMAdminUiCheckError(
        f"LiteLLM admin UI returned status {status}; expected 200 from inside the stack."
    )


def _door_owns_login(*, desired_state: DesiredState, state_dir: Path) -> bool:
    """Same oracle the Access teardown uses: the SSO block SHIPPED, not merely seeded."""

    if not desired_state.casdoor_front_door or desired_state.shared_core.litellm is None:
        return False
    from dokploy_wizard.state.store import load_casdoor_clients

    document = load_casdoor_clients(state_dir)
    if document is None or not document.litellm_sso_shipped:
        return False
    return any(record.surface == "litellm" for record in document.clients)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.dokploy_wizard.litellm.qa_harness",
        description="Run the LiteLLM admin ingress and internal readiness QA harness.",
    )
    parser.add_argument("--env-file", required=True, help="path to the install env file")
    parser.add_argument(
        "--state-dir",
        default=".dokploy-wizard-state",
        help="wizard state directory (for the Casdoor SSO shipped-oracle)",
    )
    parser.add_argument(
        "--print-commands",
        action="store_true",
        help="print the derived QA commands without executing them",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    raw_env = parse_env_file(Path(args.env_file))
    desired_state = resolve_desired_state(raw_env)
    door_owned = _door_owns_login(desired_state=desired_state, state_dir=Path(args.state_dir))
    harness = build_litellm_admin_qa_harness(
        raw_env=raw_env, desired_state=desired_state, door_owned=door_owned
    )

    if args.print_commands:
        for check in harness.checks:
            print(f"[{check.name}] {check.shell_command}")
        return 0

    print(f"[public-admin-access] {harness.admin_url}")
    verify_public_litellm_admin_access(harness.admin_url, door_owned=door_owned)
    print("[pass] public-admin-access")

    for check in harness.checks:
        if check.command is None:
            continue
        _run_command(check)
        print(f"[pass] {check.name}")
    return 0


def _run_command(check: LiteLLMAdminQaCheck) -> None:
    assert check.command is not None
    completed = subprocess.run(check.command, capture_output=True, text=True, check=False)  # noqa: S603
    if completed.returncode == 0:
        return
    detail = completed.stderr.strip() or completed.stdout.strip() or "command failed"
    raise LiteLLMAdminQaHarnessError(f"{check.name} failed: {detail}")


def _shared_network_readiness_command(*, stack_name: str, internal_url: str) -> tuple[str, ...]:
    return (
        "docker",
        "run",
        "--rm",
        "--network",
        f"{stack_name}-shared",
        _CURL_IMAGE,
        "-fsS",
        internal_url,
    )


def _shared_network_chat_completion_shell_command(
    *, state_dir: Path, stack_name: str, service_name: str
) -> str:
    state_dir_value = json.dumps(str(state_dir))
    internal_url = f"http://{service_name}:4000{_CHAT_COMPLETIONS_PATH}"
    payload = json.dumps(
        {
            "model": _SMOKE_MODEL,
            "messages": [{"role": "user", "content": "Reply with exactly: ok"}],
            "max_tokens": 8,
        },
        separators=(",", ":"),
    )
    return (
        "key=$(python3 - <<'PY'\n"
        "import json\n"
        "from pathlib import Path\n"
        f"payload = json.loads((Path({state_dir_value}) / 'litellm-generated-keys.json').read_text())\n"
        "print(payload['virtual_keys']['coder-hermes'])\n"
        "PY\n"
        ") && "
        f"docker run --rm --network {shlex.quote(f'{stack_name}-shared')} {_CURL_IMAGE} -fsS "
        "-H \"Authorization: Bearer $key\" "
        f"-H {shlex.quote('Content-Type: application/json')} "
        f"-d {shlex.quote(payload)} {shlex.quote(internal_url)}"
    )


def _tailnet_readiness_command(
    *, tailscale_hostname: str, shared_network_command: tuple[str, ...]
) -> tuple[str, ...]:
    return (
        "tailscale",
        "ssh",
        tailscale_hostname,
        shlex.join(shared_network_command),
    )


def _public_access_shell_command(url: str, *, door_owned: bool = False) -> str:
    if door_owned:
        # ADR 0020 directive: the login shell is public BY DESIGN (it only
        # bounces to Casdoor); the proof that nothing leaks is the keyless
        # API on the same origin — it must stay 401/403.
        return (
            f"status=$(curl -ksS -o /tmp/litellm-access-body.$$ -w '%{{http_code}}' {shlex.quote(url)}) && "
            'case "$status" in 200|302|401|403) : ;; *) '
            'echo "unexpected LiteLLM admin status $status" >&2; exit 1 ;; esac && '
            f"apistatus=$(curl -ksS -o /dev/null -w '%{{http_code}}' {shlex.quote(url.rstrip('/') + '/user/list')}) && "
            'case "$apistatus" in 401|403) : ;; *) '
            'echo "LiteLLM API answered $apistatus without a key; expected 401" >&2; exit 1 ;; esac'
        )
    return (
        f"status=$(curl -ksS -o /tmp/litellm-access-body.$$ -w '%{{http_code}}' {shlex.quote(url)}) && "
        'case "$status" in 302|401|403) exit 0 ;; 200) '
        "echo 'unauthenticated 200 from LiteLLM admin is forbidden' >&2; exit 1 ;; *) "
        'echo "unexpected LiteLLM admin status $status" >&2; exit 1 ;; esac'
    )


class _NoRedirectHandler(request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> request.Request | None:
        del req, fp, code, msg, headers, newurl
        return None


def _default_public_request(req: request.Request) -> object:
    opener = request.build_opener(_NoRedirectHandler())
    return opener.open(req, timeout=30)


def _default_internal_request(req: request.Request) -> object:
    # Redirects are followed on purpose: the public check needs to see the Access
    # challenge itself, but inside the stack only the final answer matters.
    return request.urlopen(req, timeout=30)


if __name__ == "__main__":
    sys.exit(main())
