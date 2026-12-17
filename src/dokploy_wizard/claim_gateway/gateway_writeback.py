"""Where a claim outcome lands on the operator's plan (ADR 0038, ADR 0039).

Both in-process claim mounts — the web installer's ``/gateway/`` overlay and
the TUI's pop-up hub — apply the same write-back: the four Contabo panel keys
map onto their plan fields, every other key (instance id, provider API keys)
rides ``extra`` and re-emits verbatim on the next env write. The env file
itself is upserted atomically (0600, comments survive) exactly like the
standalone ``claim-gateway`` service does — one rule, three mounts.

Secret values never appear in the returned lines: receipts come from the
adapters (shapes only); this module adds only key names.
"""

from __future__ import annotations

from dokploy_wizard.claim_gateway.hub import ClaimOutcome
from dokploy_wizard.env_io import upsert_env_keys
from dokploy_wizard.tui.plan import InstallPlan

# env keys the write-back maps onto plan fields (the rest rides ``extra``)
ENV_TO_PLAN_FIELD: dict[str, str] = {
    "CONTABO_API_CLIENT_ID": "contabo_client_id",
    "CONTABO_API_CLIENT_SECRET": "contabo_client_secret",
    "CONTABO_API_USERNAME": "contabo_username",
    "CONTABO_API_PASSWORD": "contabo_password",
}


def apply_outcome_to_plan(
    plan: InstallPlan, outcome: ClaimOutcome, *, write_env: bool = True
) -> tuple[str, ...]:
    """Fold ``outcome.env_updates`` into the plan (and its env file).

    Returns human lines for the log lane: where each key landed, and whether
    the file write happened. Never raises for a file problem — the plan is
    already updated, and a pop-up must not die on a permissions surprise.
    """
    lines: list[str] = []
    if not outcome.env_updates:
        return ("nothing to write back",)
    keys = sorted(outcome.env_updates)
    for env_key, value in outcome.env_updates.items():
        plan_field = ENV_TO_PLAN_FIELD.get(env_key)
        if plan_field is not None:
            setattr(plan, plan_field, value)
        else:
            plan.extra[env_key] = value
    lines.append("updated in this page: " + ", ".join(keys))
    if write_env:
        try:
            upsert_env_keys(plan.env_path, dict(outcome.env_updates))
            lines.append(f"wrote {plan.env_path.name} (0600)")
        except OSError as error:
            lines.append(f"env file write failed: {error}")
    return tuple(lines)
