"""LLM-provider claim adapters (ADR 0038's “next adapters are registrations”,
surfaced in-page by ADR 0039).

Every lane here follows the Contabo rule: the human's half is a tiny form
behind the PIN gate (or the loopback overlay), and the wizard drives the
provider's own API from there — a key is only written into the operator env
file after the provider itself has proved it. Measured 2026-12-17 against
live accounts, at these exact shapes:

* **OpenRouter** — ``GET https://openrouter.ai/api/v1/key`` with
  ``Authorization: Bearer <key>`` answers 200 with
  ``{"data": {"label", "is_provisioning_key", ...}}``; a foreign key answers
  401. ``POST /api/v1/keys`` mints keys but demands the body field ``name``
  (measured 400: ``Invalid request field: name``) and a *provisioning* key —
  the ordinary kind answers ``is_provisioning_key: false``, so “create new”
  refuses with that exact reason rather than guessing.
* **NVIDIA** — ``GET {base}/models`` on ``https://integrate.api.nvidia.com/v1``
  answers 200 for a live ``nvapi-`` key. The org key-mint lane
  (``api.nvidia.in/nim-iam/v1/orgs/.../keys``) rides the portal's interactive
  JWT, which the bearer-key shape does not carry (measured: empty redirect) —
  verify/paste only, named as the gap on the form.
* **OpenCode** — ``GET https://opencode.ai/zen/v1/models`` answers 200 for
  the account's ``oc_sk_`` key (the ``/api/zen/...`` guess 404s — the zen
  route is the API).

Stdlib ``urllib`` like the Contabo adapter; every non-2xx answer is turned
into the provider's own message (truncated, never a key echo).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dokploy_wizard.claim_gateway.hub import ClaimOutcome, FormField, ProviderFlow

ENV_OPENROUTER_KEY = "LITELLM_OPENROUTER_API_KEY"
ENV_NVIDIA_KEY = "LITELLM_NVIDIA_API_KEY"
ENV_NVIDIA_BASE = "LITELLM_NVIDIA_BASE_URL"
ENV_OPENCODE_KEY = "LITELLM_OPENCODE_GO_API_KEY"

OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
OPENROUTER_KEYS_URL = "https://openrouter.ai/api/v1/keys"
NVIDIA_DEFAULT_BASE = "https://integrate.api.nvidia.com/v1"
OPENCODE_MODELS_URL = "https://opencode.ai/zen/v1/models"

# test seam: (url, headers, body|None) -> (status, parsed-or-None, raw-snippet)
HttpCall = Callable[[str, Mapping[str, str], "bytes | None"], "tuple[int, Any, str]"]


def _urlopen(url: str, headers: Mapping[str, str], body: "bytes | None") -> "tuple[int, Any, str]":
    request = Request(url, data=body, headers=dict(headers), method="POST" if body else "GET")
    try:
        with urlopen(request, timeout=15) as response:
            raw = response.read().decode("utf-8", "replace")
            status = response.status
    except HTTPError as error:
        raw = error.read().decode("utf-8", "replace") if error.fp else ""
        status = error.code
    except URLError as error:
        return 0, None, str(error.reason)
    try:
        return status, json.loads(raw), raw[:200]
    except ValueError:
        return status, None, raw[:200]


def _provider_error(payload: Any, raw: str) -> str:
    if isinstance(payload, Mapping):
        error = payload.get("error")
        if isinstance(error, Mapping):
            return str(error.get("message") or error.get("code") or raw)
        if isinstance(error, str):
            return error
        detail = payload.get("message") or payload.get("detail")
        if detail:
            return str(detail)
    return raw or "no answer"


def _shape(value: str) -> str:
    return f"<{len(value)} chars>" if value else "<empty>"


# -- OpenRouter ------------------------------------------------------------------


def make_openrouter_flow(
    env_values: Mapping[str, str], *, http: HttpCall = _urlopen
) -> ProviderFlow:
    def handle(values: Mapping[str, str]) -> ClaimOutcome:
        key = (values.get("api_key") or "").strip() or env_values.get(ENV_OPENROUTER_KEY, "")
        if not key:
            return ClaimOutcome(ok=False, error="paste the key to verify (or Save one first)")
        headers = {"authorization": f"Bearer {key}", "accept": "application/json"}
        status, payload, raw = http(OPENROUTER_KEY_URL, headers, None)
        if status != 200 or not isinstance(payload, Mapping):
            return ClaimOutcome(
                ok=False,
                error=f"OpenRouter refused the key (HTTP {status or 'offline'}): "
                + _provider_error(payload, raw),
            )
        data = payload.get("data") or {}
        label = str(data.get("label") or "(unnamed)")
        if not (values.get("create_new") or "").strip():
            return ClaimOutcome(
                ok=True,
                receipts=(
                    f"key verified at OpenRouter (label {label}), stored as "
                    f"LITELLM_OPENROUTER_API_KEY={_shape(key)}",
                ),
                env_updates={ENV_OPENROUTER_KEY: key},
            )
        name = (values.get("label") or "").strip() or "dokploy-wizard"
        status, payload, raw = http(
            OPENROUTER_KEYS_URL,
            {**headers, "content-type": "application/json"},
            json.dumps({"name": name}).encode("utf-8"),
        )
        created = ""
        if isinstance(payload, Mapping):
            data = payload.get("data") or {}
            if isinstance(data, Mapping):
                created = str(data.get("key") or data.get("secret") or data.get("api_key") or "")
        if status not in (200, 201) or not created:
            return ClaimOutcome(
                ok=False,
                error=f"the key verified, but minting failed (HTTP {status or 'offline'}): "
                + _provider_error(payload, raw)
                + " — minting needs a *provisioning* key (OpenRouter → Keys → "
                "Provisioning); paste one above or keep this key as-is",
            )
        return ClaimOutcome(
            ok=True,
            receipts=(
                f"created a new OpenRouter key named {name}, stored as "
                f"LITELLM_OPENROUTER_API_KEY={_shape(created)} (the plaintext is on "
                "this answer only — OpenRouter does not show it again)",
            ),
            env_updates={ENV_OPENROUTER_KEY: created},
        )

    return ProviderFlow(
        slug="openrouter",
        title="OpenRouter API key",
        blurb=(
            "The wizard PROVES the key against OpenRouter's own key endpoint before "
            "writing the config. Blank api-key field means: use the one already "
            "saved and just verify it."
        ),
        fields=(
            FormField(
                "api_key",
                "API key to verify / mint with (blank = the saved one)",
                "password",
                help="sk-or-… — a provisioning key can also create the new one below",
            ),
            FormField(
                "create_new",
                "Mint a new key (needs a provisioning key above)",
                "checkbox",
            ),
            FormField("label", "New key name", "text", default="dokploy-wizard"),
        ),
        handler=handle,
    )


# -- NVIDIA ----------------------------------------------------------------------


def make_nvidia_flow(env_values: Mapping[str, str], *, http: HttpCall = _urlopen) -> ProviderFlow:
    def handle(values: Mapping[str, str]) -> ClaimOutcome:
        key = (values.get("api_key") or "").strip() or env_values.get(ENV_NVIDIA_KEY, "")
        base = (values.get("base_url") or "").strip() or env_values.get(
            ENV_NVIDIA_BASE, NVIDIA_DEFAULT_BASE
        )
        base = base.rstrip("/")
        if not key:
            return ClaimOutcome(ok=False, error="paste the nvapi- key to verify")
        status, payload, raw = http(
            f"{base}/models", {"authorization": f"Bearer {key}", "accept": "application/json"}, None
        )
        if status != 200:
            return ClaimOutcome(
                ok=False,
                error=f"NVIDIA refused the key (HTTP {status or 'offline'}): "
                + _provider_error(payload, raw),
            )
        return ClaimOutcome(
            ok=True,
            receipts=(
                f"key verified against {base}/models, stored as "
                f"LITELLM_NVIDIA_API_KEY={_shape(key)}",
                "new keys are minted on the org portal (its key API rides an "
                "interactive session, not this bearer shape — measured gap, named "
                "here rather than papered over)",
            ),
            env_updates={ENV_NVIDIA_KEY: key, ENV_NVIDIA_BASE: base},
        )

    return ProviderFlow(
        slug="nvidia",
        title="NVIDIA API key",
        blurb=(
            "The wizard PROVES the key by listing models through it. Paste a fresh "
            "nvapi- key from the org portal to replace the saved one, or submit "
            "blank to re-verify what is already stored."
        ),
        fields=(
            FormField(
                "api_key",
                "API key (blank = the saved one)",
                "password",
                help="nvapi-… — mint it at org.ngc.nvidia.com → API Keys",
            ),
            FormField(
                "base_url",
                "OpenAI-compatible base URL",
                "text",
                default=env_values.get(ENV_NVIDIA_BASE, NVIDIA_DEFAULT_BASE),
            ),
        ),
        handler=handle,
    )


# -- OpenCode --------------------------------------------------------------------


def make_opencode_flow(env_values: Mapping[str, str], *, http: HttpCall = _urlopen) -> ProviderFlow:
    def handle(values: Mapping[str, str]) -> ClaimOutcome:
        key = (values.get("api_key") or "").strip() or env_values.get(ENV_OPENCODE_KEY, "")
        if not key:
            return ClaimOutcome(ok=False, error="paste the oc_sk_ key to verify")
        status, payload, raw = http(
            OPENCODE_MODELS_URL,
            {"authorization": f"Bearer {key}", "accept": "application/json"},
            None,
        )
        if status != 200:
            return ClaimOutcome(
                ok=False,
                error=f"OpenCode refused the key (HTTP {status or 'offline'}): "
                + _provider_error(payload, raw),
            )
        models = ""
        if isinstance(payload, Mapping) and isinstance(payload.get("data"), list):
            models = f" ({len(payload['data'])} models visible)"
        return ClaimOutcome(
            ok=True,
            receipts=(
                f"key verified against the Zen API{models}, stored as "
                f"LITELLM_OPENCODE_GO_API_KEY={_shape(key)}",
            ),
            env_updates={ENV_OPENCODE_KEY: key},
        )

    return ProviderFlow(
        slug="opencode",
        title="OpenCode (Zen) API key",
        blurb=(
            "The wizard PROVES the key by listing Zen models through it. Paste a "
            "fresh key to replace the saved one, or submit blank to re-verify what "
            "is already stored."
        ),
        fields=(
            FormField(
                "api_key",
                "API key (blank = the saved one)",
                "password",
                help="oc_sk_… — from opencode.ai → Zen keys",
            ),
        ),
        handler=handle,
    )
