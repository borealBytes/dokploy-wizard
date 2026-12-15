# pyright: reportMissingImports=false

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from dokploy_wizard.lifecycle import (
    LifecyclePlan,
    applicable_phases_for,
    classify_modify_request,
    force_phase_into_plan,
)
from dokploy_wizard.packs.catalog import (
    get_mutable_pack_env_keys,
    get_mutable_pack_resource_keys,
)
from dokploy_wizard.state import (
    AppliedStateCheckpoint,
    OwnershipLedger,
    RawEnvInput,
    resolve_desired_state,
)


def _raw(values: dict[str, str]) -> RawEnvInput:
    return RawEnvInput(format_version=1, values=values)


def _applied(completed_steps: tuple[str, ...]) -> AppliedStateCheckpoint:
    desired = resolve_desired_state(
        _raw(
            {
                "STACK_NAME": "wizard-stack",
                "ROOT_DOMAIN": "example.com",
            }
        )
    )
    return AppliedStateCheckpoint(
        format_version=1,
        desired_state_fingerprint=desired.fingerprint(),
        completed_steps=completed_steps,
    )


def test_modify_domain_change_starts_at_networking() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_MOODLE": "true",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.net",
            "ENABLE_MOODLE": "true",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "moodle",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert plan.start_phase == "networking"
    assert plan.initial_completed_steps == ("preflight", "dokploy_bootstrap")
    # ADR 0029: a domain rotation also folds the teardown-only Access phase in
    # so any gate under an OLD hostname comes out on the same pass.
    assert plan.phases_to_run == ("networking", "shared_core", "moodle", "cloudflare_access")


def test_modify_acme_staging_flip_reruns_the_edge_the_oidc_packs_and_the_sweep() -> None:
    # ADR 0029: CF_ACME_STAGING is the cutover knob and a supported mutable
    # key; flipping it (either direction) re-runs the static-edge pass that
    # reads it, ALL THREE OIDC-at-startup pack phases whose composes carry
    # the trust lane (coder, headscale, filex), and the Access sweep — one
    # modify carries the whole cutover.
    plan = _staging_flip_plan(
        packs="coder,headscale,filex", completed=("seaweedfs", "headscale", "filex", "coder")
    )
    assert plan.mode == "modify"
    assert plan.phases_to_run == (
        "networking",
        "headscale",
        "filex",
        "coder",
        "cloudflare_access",
    )
    assert plan.start_phase == "networking"


def test_modify_acme_staging_flip_without_the_coder_pack_skips_the_phase() -> None:
    # The fold is pack-gated like every other pack rule: a coder-less box
    # flips the CA without ever scheduling the phase.
    plan = _staging_flip_plan(packs="", completed=())
    assert plan.mode == "modify"
    assert plan.phases_to_run == ("networking", "cloudflare_access")


def _staging_flip_plan(
    *, packs: str, completed: tuple[str, ...]
) -> LifecyclePlan:
    existing = {
        "STACK_NAME": "wizard-stack",
        "ROOT_DOMAIN": "example.com",
        "CF_ACME_STAGING": "true",
    }
    requested = dict(existing, CF_ACME_STAGING="false")
    if packs:
        existing["PACKS"] = packs
        requested["PACKS"] = packs
    existing_raw = _raw(existing)
    requested_raw = _raw(requested)
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)
    return classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                *completed,
                "cloudflare_access",
            ),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )



def test_modify_cloudflare_auth_rotation_reruns_networking_and_the_access_sweep() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "CLOUDFLARE_API_TOKEN": "old-token",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "CLOUDFLARE_API_TOKEN": "new-token",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.start_phase == "networking"
    # Token/account rotation re-runs the Access teardown lane too: owned rows
    # may only be releasable with the NEW token (ADR 0029).
    assert plan.phases_to_run == ("networking", "cloudflare_access")


def test_same_target_with_incomplete_checkpoint_and_stale_fingerprint_reruns_from_start() -> None:
    raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
            "CODER_WILDCARD_SUBDOMAIN": "*.coder",
        }
    )
    desired = resolve_desired_state(raw)

    plan = classify_modify_request(
        existing_raw=raw,
        existing_desired=desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint="stale-fingerprint",
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
            ),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=raw,
        requested_desired=desired,
    )

    assert plan.mode == "resume"
    assert plan.start_phase == "preflight"
    assert plan.preserved_phases == ()
    assert plan.initial_completed_steps == ()
    assert plan.phases_to_run == plan.applicable_phases


def test_modify_access_email_change_reruns_access_phase() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
            "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
            "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com,ops@example.com",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "coder",
                "cloudflare_access",
            ),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.start_phase == "cloudflare_access"
    assert plan.phases_to_run == ("cloudflare_access",)


def test_modify_disabling_cloudflare_access_is_disable_only() -> None:
    # ADR 0029: dropping the recipient list still runs the (now teardown-only)
    # Access phase exactly once — that pass is what sheds owned apps, policies,
    # and the OTP provider instead of stranding them in the ledger.
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
            "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "coder",
                "cloudflare_access",
            ),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert plan.phases_to_run == ("cloudflare_access",)
    assert "cloudflare_access" in plan.applicable_phases


def test_root_domain_rotation_reapplies_cloudflare_access_when_enabled() -> None:
    # A domain rotation rewrites the derived admin hostname; with Access opted
    # in, the phase has to re-run or the policy keeps pointing at the old domain.
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "old.example.com",
            "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "new.example.com",
            "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=applicable_phases_for(existing_desired),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert "networking" in plan.phases_to_run
    assert "cloudflare_access" in plan.phases_to_run


def test_modify_rejects_legacy_checkpoint_contract_even_when_steps_match_old_prefix() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
            "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)

    with pytest.raises(ValueError, match="lifecycle checkpoint contract version 1"):
        classify_modify_request(
            existing_raw=existing_raw,
            existing_desired=existing_desired,
            existing_applied=AppliedStateCheckpoint(
                format_version=1,
                desired_state_fingerprint=existing_desired.fingerprint(),
                completed_steps=(
                    "preflight",
                    "dokploy_bootstrap",
                    "networking",
                    "cloudflare_access",
                    "shared_core",
                    "coder",
                ),
                lifecycle_checkpoint_contract_version=1,
            ),
            existing_ledger=OwnershipLedger(format_version=1, resources=()),
            requested_raw=existing_raw,
            requested_desired=existing_desired,
        )


def test_modify_dokploy_admin_credential_change_reruns_pack_consumers() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "gitea,coder",
            "DOKPLOY_ADMIN_EMAIL": "admin@example.com",
            "DOKPLOY_ADMIN_PASSWORD": "ChangeMeSoon",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "gitea,coder",
            "DOKPLOY_ADMIN_EMAIL": "adminuser@example.com",
            "DOKPLOY_ADMIN_PASSWORD": "ChangeMeSoon",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "seaweedfs",
                "gitea",
                "coder",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.start_phase == "gitea"
    assert plan.phases_to_run == ("gitea", "coder")


def test_modify_rejects_stack_name_change() -> None:
    existing_raw = _raw({"STACK_NAME": "wizard-stack", "ROOT_DOMAIN": "example.com"})
    requested_raw = _raw({"STACK_NAME": "other-stack", "ROOT_DOMAIN": "example.com"})

    with pytest.raises(ValueError, match="STACK_NAME changes are unsupported"):
        classify_modify_request(
            existing_raw=existing_raw,
            existing_desired=resolve_desired_state(existing_raw),
            existing_applied=AppliedStateCheckpoint(
                format_version=1,
                desired_state_fingerprint=resolve_desired_state(existing_raw).fingerprint(),
                completed_steps=(
                    "preflight",
                    "dokploy_bootstrap",
                    "networking",
                    "shared_core",
                    "cloudflare_access",
                ),

            ),
            existing_ledger=OwnershipLedger(format_version=1, resources=()),
            requested_raw=requested_raw,
            requested_desired=resolve_desired_state(requested_raw),
        )


def test_modify_disabling_matrix_is_supported_via_networking_only() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_MATRIX": "true",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_MATRIX": "false",
        }
    )

    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "matrix",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert plan.start_phase == "networking"
    assert plan.phases_to_run == ("networking", "shared_core")
    assert plan.initial_completed_steps == ("preflight", "dokploy_bootstrap")


def test_modify_disabling_headscale_is_supported_via_networking_only() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_HEADSCALE": "true",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_HEADSCALE": "false",
        }
    )

    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "headscale",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert plan.start_phase == "networking"
    assert plan.phases_to_run == ("networking",)


def test_modify_ignores_ephemeral_docker_auth_key_differences() -> None:
    existing_raw = _raw({"STACK_NAME": "wizard-stack", "ROOT_DOMAIN": "example.com"})
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "DOCKER_USERNAME": "operator",
            "DOCKER_PAT": "temporary-token",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "noop"
    assert plan.phases_to_run == ()
    assert plan.start_phase is None
    assert plan.raw_equivalent is True
    assert plan.desired_equivalent is True


def test_modify_ignores_remote_helper_key_differences() -> None:
    existing_raw = _raw({"STACK_NAME": "wizard-stack", "ROOT_DOMAIN": "example.com"})
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "VPS_HOST": "203.0.113.10",
            "VPS_ROOT_PASSWORD": "temporary-root-password",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "noop"
    assert plan.phases_to_run == ()
    assert plan.start_phase is None
    assert plan.raw_equivalent is True
    assert plan.desired_equivalent is True


def test_modify_ignores_desired_only_dokploy_api_url_drift() -> None:
    raw = _raw({"STACK_NAME": "wizard-stack", "ROOT_DOMAIN": "example.com"})
    requested_desired = resolve_desired_state(raw)
    existing_desired = replace(
        requested_desired,
        dokploy_api_url="https://dokploy.previous.example.test/api",
    )
    requested_desired = replace(
        requested_desired,
        dokploy_api_url="https://dokploy.current.example.test/api",
    )

    plan = classify_modify_request(
        existing_raw=raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "noop"
    assert plan.phases_to_run == ()
    assert plan.start_phase is None
    assert plan.raw_equivalent is True
    assert plan.desired_equivalent is True


def test_modify_rejects_unmodeled_env_changes() -> None:
    existing_raw = _raw({"STACK_NAME": "wizard-stack", "ROOT_DOMAIN": "example.com"})
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "HEADSCALE_ADMIN_EMAIL": "admin@example.com",
        }
    )

    with pytest.raises(ValueError, match="Unsupported mutable env keys"):
        classify_modify_request(
            existing_raw=existing_raw,
            existing_desired=resolve_desired_state(existing_raw),
            existing_applied=AppliedStateCheckpoint(
                format_version=1,
                desired_state_fingerprint=resolve_desired_state(existing_raw).fingerprint(),
                completed_steps=(
                    "preflight",
                    "dokploy_bootstrap",
                    "networking",
                    "shared_core",
                    "cloudflare_access",
                ),

            ),
            existing_ledger=OwnershipLedger(format_version=1, resources=()),
            requested_raw=requested_raw,
            requested_desired=resolve_desired_state(requested_raw),
        )


def _apply_modify(
    existing_raw: dict[str, str], requested_raw: dict[str, str]
) -> Any:
    existing_desired = resolve_desired_state(_raw(existing_raw))
    return classify_modify_request(
        existing_raw=_raw(existing_raw),
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=_raw(requested_raw),
        requested_desired=resolve_desired_state(_raw(requested_raw)),
    )


def test_modify_treats_preflight_probe_overrides_as_inert() -> None:
    # The probe overrides (collect_host_facts / HostFacts) declare the
    # MACHINE, not the stack: the preflight reads them fresh every pass, so
    # adding or moving one is not a change any phase must model. Box-caused:
    # a 12 GB-sold host floors to 11 at MemTotal 11.68 GiB and the operator's
    # HOST_MEMORY_GB=12 declaration must not strand the modify that carries
    # it. A probe-only delta therefore plans as the same-target noop.
    base = {"STACK_NAME": "wizard-stack", "ROOT_DOMAIN": "example.com"}
    plan = _apply_modify(
        base,
        {
            **base,
            "HOST_MEMORY_GB": "12",
            "HOST_PORT_443_IN_USE": "false",
            # ADR 0028: the swap size declarations are plan-neutral for the
            # same structural reason — the lane converges every pass.
            "HOST_SWAP_PERCENT": "60",
            "HOST_SWAP_MAX_GB": "24",
        },
    )

    assert plan.mode == "noop"
    assert plan.phases_to_run == ()


def test_probe_override_rides_a_real_modify_without_an_unsupported_rejection() -> None:
    # The reference-box scenario: PACKS gains matrix while the env file also
    # declares HOST_MEMORY_GB. The pack gain drives the plan; the probe
    # declaration must not surface as an unmodeled change.
    existing = {"STACK_NAME": "wizard-stack", "ROOT_DOMAIN": "example.com"}
    plan = _apply_modify(
        existing,
        {**existing, "PACKS": "matrix", "HOST_MEMORY_GB": "12"},
    )

    assert "matrix" in plan.phases_to_run
    assert "shared_core" in plan.phases_to_run


def test_modify_ignores_redundant_pack_enable_flags_when_packs_is_authoritative() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "coder",
            "ENABLE_CODER": "true",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "coder",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "coder",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert existing_desired.enabled_packs == requested_desired.enabled_packs == ("coder",)
    assert plan.mode == "noop"
    assert plan.phases_to_run == ()


def test_modify_uses_explicit_pack_mutable_env_contract() -> None:
    assert get_mutable_pack_env_keys() == (
        "AI_DEFAULT_API_KEY",
        "AI_DEFAULT_BASE_URL",
        "AI_DEFAULT_MODEL",
        "AI_DEFAULT_MODEL_PATTERN",
        "AI_DEFAULT_PROVIDER",
        # ADR 0020 rung F: the Casdoor OIDC blocks (synthesized from the
        # seed-lane document; spellings contract-tested).
        "CODER_DISABLE_PASSWORD_AUTH",
        # ADR 0020 front-door addendum, correction 4+6: the coder image pin
        # and 2.40's injected default GitHub provider (login-button half;
        # #32721 keeps the ExternalAuth env spelling unrenderable).
        "CODER_IMAGE",
        "CODER_IMAGE_TAG",
        "CODER_OAUTH2_GITHUB_DEFAULT_PROVIDER_ENABLE",
        "CODER_OIDC_CLIENT_ID",
        "CODER_OIDC_CLIENT_SECRET",
        "CODER_OIDC_EMAIL_DOMAIN",
        "CODER_OIDC_IGNORE_EMAIL_VERIFIED",
        "CODER_OIDC_ISSUER_URL",
        "CODER_OIDC_SCOPES",
        "CODER_OIDC_SIGN_IN_TEXT",
        "FILEX_AUTH_DRIVERS",
        "FILEX_OIDC_AUTO_REDIRECT",
        "FILEX_OIDC_CLIENT_ID",
        "FILEX_OIDC_CLIENT_SECRET",
        "FILEX_OIDC_ISSUER",
        "FILEX_OIDC_LOGOUT",
        "FILEX_OIDC_REDIRECT_URL",
        "FILEX_OIDC_TRUST_EMAIL",
        "GITEA__openid-connect__casdoor__AUTO_PROVISION",
        "GITEA__openid-connect__casdoor__BUTTON_TEXT",
        "GITEA__openid-connect__casdoor__CLIENT_ID",
        "GITEA__openid-connect__casdoor__CLIENT_SECRET",
        "GITEA__openid-connect__casdoor__EMAIL",
        "GITEA__openid-connect__casdoor__ENDPOINT",
        "GITEA__openid-connect__casdoor__LINK_EXISTING_USER_BY_EMAIL",
        "GITEA__openid-connect__casdoor__SCOPES",
        "GITEA__openid-connect__casdoor__USERNAME",
        # ADR 0020 front-door addendum: the REAL [service] form-hide pair.
        "GITEA__service__ENABLE_PASSKEY_AUTHENTICATION",
        "GITEA__service__ENABLE_PASSWORD_SIGNIN_FORM",
        # ADR 0020 roster addendum (2026-12-12): the Headscale OIDC block.
        "HEADSCALE_OIDC_CLIENT_ID",
        "HEADSCALE_OIDC_CLIENT_SECRET",
        "HEADSCALE_OIDC_EMAIL_VERIFIED_REQUIRED",
        "HEADSCALE_OIDC_ISSUER",
        "HEADSCALE_OIDC_PKCE_ENABLED",
        "HEADSCALE_OIDC_SCOPE",
        "HERMES_DESKTOP_CHANNEL",
        "HERMES_INFERENCE_PROVIDER",
        "HERMES_MODEL",
        "LITELLM_NVIDIA_API_KEY",
        "LITELLM_NVIDIA_BASE_URL",
        "LITELLM_NVIDIA_MODELS",
        "LITELLM_OPENCODE_GO_API_KEY",
        "LITELLM_OPENROUTER_API_KEY",
        "LITELLM_OPENROUTER_MODELS",
        "MATRIX_CASDOOR_OIDC_AUTHORIZE_URL",
        "MATRIX_CASDOOR_OIDC_CLIENT_ID",
        "MATRIX_CASDOOR_OIDC_CLIENT_SECRET",
        "MATRIX_CASDOOR_OIDC_FRONT_DOOR",
        "MATRIX_CASDOOR_OIDC_ISSUER",
        "MATRIX_CASDOOR_OIDC_SCOPES",
        "MATRIX_CASDOOR_OIDC_TOKEN_URL",
        "MATRIX_CASDOOR_OIDC_USERINFO_URL",
        "NVIDIA_BASE_URL",
        "OPENCODE_GO_API_KEY",
        "OPENCODE_GO_BASE_URL",
        "OUTBOUND_SMTP_FROM_ADDRESS",
        "OUTBOUND_SMTP_HOSTNAME",
        # ADR 0020 roster-5 addendum (2026-12-12): the Matrix (Synapse) door
        # block — data for the compose config drop-in, not a product env lane.
    )


def test_modify_accepts_canonical_nvidia_litellm_key_rotation_for_consumers() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "coder",
            "AI_DEFAULT_PROVIDER": "nvidia",
            "AI_DEFAULT_MODEL": "moonshotai/kimi-k2.5",
            "LITELLM_NVIDIA_API_KEY": "old-fake-key",
            "LITELLM_NVIDIA_BASE_URL": "https://integrate.api.nvidia.example.com/v1",
            "LITELLM_NVIDIA_MODELS": "moonshotai/kimi-k2.6",
        }
    )
    requested_raw = _raw(
        {
            **existing_raw.values,
            "LITELLM_NVIDIA_API_KEY": "new-fake-key",
            "LITELLM_NVIDIA_BASE_URL": "https://integrate.api.nvidia-new.example.com/v1",
            "LITELLM_NVIDIA_MODELS": (
                "moonshotai/kimi-k2.6,nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"
            ),
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "coder",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert plan.phases_to_run == ("shared_core", "coder")
    assert plan.initial_completed_steps == ("preflight", "dokploy_bootstrap", "networking")


def test_modify_coder_hermes_env_change_reruns_coder() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
            "AI_DEFAULT_API_KEY": "old-key",
            "HERMES_INFERENCE_PROVIDER": "opencode-go",
            "HERMES_MODEL": "deepseek-v4.1-flash",
            "AI_DEFAULT_BASE_URL": "https://opencode.ai/zen/go/v1",
        }
    )
    requested_raw = _raw(
        {
            **existing_raw.values,
            "AI_DEFAULT_API_KEY": "new-key",
        }
    )

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=resolve_desired_state(existing_raw),
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=resolve_desired_state(existing_raw).fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "coder",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=resolve_desired_state(requested_raw),
    )

    assert plan.start_phase == "shared_core"
    assert plan.phases_to_run == ("shared_core", "coder")


def test_modify_coder_opencode_go_key_rotation_reruns_shared_core_and_coder() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
            "OPENCODE_GO_API_KEY": "token-a",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
            "OPENCODE_GO_API_KEY": "token-b",
        }
    )

    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "coder",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert "OPENCODE_GO_API_KEY" in plan.reasons[0]
    assert plan.start_phase == "shared_core"
    assert plan.phases_to_run == ("shared_core", "coder")


def _classify_mail_pack_modify(
    *,
    key: str,
    old_value: str,
    new_value: str,
) -> LifecyclePlan:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "docuseal,moodle",
            key: old_value,
        }
    )
    requested_raw = _raw(
        {
            **existing_raw.values,
            key: new_value,
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    return classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "moodle",
                "docuseal",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )


@pytest.mark.parametrize(
    ("key", "old_value", "new_value"),
    (
        ("OUTBOUND_SMTP_HOSTNAME", "mail.example.com", "smtp.example.com"),
        (
            "OUTBOUND_SMTP_FROM_ADDRESS",
            "DoNotReply@example.com",
            "NoReply@example.com",
        ),
    ),
)
def test_modify_outbound_mail_key_change_reruns_mail_relay_and_consumers(
    key: str, old_value: str, new_value: str
) -> None:
    plan = _classify_mail_pack_modify(key=key, old_value=old_value, new_value=new_value)

    assert plan.mode == "modify"
    assert plan.start_phase == "shared_core"
    assert plan.phases_to_run == ("shared_core", "moodle", "docuseal")


def test_modify_enabling_matrix_adds_networking_shared_core_and_matrix_phases() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "moodle",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "matrix,moodle",
        }
    )

    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "moodle",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert "PACKS" in plan.reasons[0]
    assert plan.phases_to_run == ("networking", "shared_core", "matrix")
    assert "moodle" in plan.preserved_phases


def test_modify_enabling_gitea_schedules_shared_core_and_gitea_phases() -> None:
    """Enabling the gitea pack via modify must live-provision its database.

    The shared-core Postgres init scripts only answer a first boot, so the
    per-pack role for a newly enabled pack is created by the shared_core
    phase's live-allocation path. A plan that runs 'gitea' without
    'shared_core' leaves the app crash-looping on password auth — the exact
    failure the first live proof measured.
    """
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,coder,docuseal,moodle,filex",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,coder,docuseal,moodle,filex,gitea",
        }
    )

    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=tuple(
                phase
                for phase in applicable_phases_for(existing_desired)
                if phase != "cloudflare_access"
            ),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert set(plan.phases_to_run) >= {"shared_core", "gitea"}
    assert "filex" in plan.preserved_phases


def test_modify_gitea_flag_to_packs_alias_flip_is_noop() -> None:
    """An env-form flip from the deprecated flag to a PACKS entry is a noop.

    The box proof for the Gitea conversion relies on this: the applied state
    was installed with ENABLE_GITEA=true, and re-running modify with the same
    intent spelled as 'gitea' inside PACKS must classify noop against the same
    applied fingerprint — the alias folds into the identical enabled set, so
    nothing on the box changes except where the intent is written down.
    """
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,coder,docuseal,moodle,filex",
            "ENABLE_GITEA": "true",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,coder,docuseal,moodle,filex,gitea",
        }
    )

    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=tuple(
                phase
                for phase in applicable_phases_for(existing_desired)
                if phase != "cloudflare_access"
            ),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    # ADR 0029 doctrine: widening the applicable set with a teardown-only
    # phase resumes EXACTLY that one phase; the pass after is the noop.
    assert plan.mode == "resume"
    assert plan.phases_to_run == ("cloudflare_access",)


def test_modify_litellm_desired_only_local_alias_removal_reruns_consumers() -> None:
    raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "coder,moodle",
            "AI_DEFAULT_PROVIDER": "openrouter",
            "AI_DEFAULT_MODEL": "deepseek/deepseek-v4.1-flash:free",
            "LITELLM_OPENROUTER_API_KEY": "sk-test-openrouter",
            "LITELLM_OPENROUTER_MODELS": "deepseek/deepseek-v4.1-flash:free",
        }
    )
    requested_desired = resolve_desired_state(raw)
    assert requested_desired.shared_core.litellm is not None
    assert requested_desired.shared_core.litellm.default_model_alias_order == (
        "openrouter/deepseek/deepseek-v4.1-flash:free",
    )

    legacy_litellm = replace(
        requested_desired.shared_core.litellm,
        default_model_alias_order=(
            "local-model.internal/unsloth-active",
            *requested_desired.shared_core.litellm.default_model_alias_order,
        ),
    )
    existing_desired = replace(
        requested_desired,
        shared_core=replace(requested_desired.shared_core, litellm=legacy_litellm),
    )

    plan = classify_modify_request(
        existing_raw=raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "moodle",
                "coder",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert plan.start_phase == "shared_core"
    assert plan.raw_equivalent is True
    assert plan.desired_equivalent is False
    assert plan.phases_to_run == ("shared_core", "coder")


def test_modify_rejects_arbitrary_desired_only_shared_core_drift() -> None:
    raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "coder",
        }
    )
    requested_desired = resolve_desired_state(raw)
    existing_desired = replace(
        requested_desired,
        shared_core=replace(
            requested_desired.shared_core,
            network_name="legacy-shared-network",
        ),
    )

    with pytest.raises(ValueError, match="not modeled as supported runtime mutations"):
        classify_modify_request(
            existing_raw=raw,
            existing_desired=existing_desired,
            existing_applied=AppliedStateCheckpoint(
                format_version=1,
                desired_state_fingerprint=existing_desired.fingerprint(),
                completed_steps=(
                    "preflight",
                    "dokploy_bootstrap",
                    "networking",
                    "shared_core",
                    "coder",
                    "cloudflare_access",
                ),

            ),
            existing_ledger=OwnershipLedger(format_version=1, resources=()),
            requested_raw=raw,
            requested_desired=requested_desired,
        )


def test_modify_uses_explicit_pack_mutable_resource_contract() -> None:
    # No surviving pack exposes mutable replica knobs, so the resource-key contract
    # is empty and any *_REPLICAS key stays an unsupported modify input.
    assert get_mutable_pack_resource_keys() == ()


def test_modify_litellm_admin_hostname_reconciles_networking_and_shared_core() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,coder",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,coder",
            "LITELLM_ADMIN_SUBDOMAIN": "ai-gateway",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "seaweedfs",
                "coder",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert "LITELLM_ADMIN_SUBDOMAIN" in plan.reasons[0]
    # The admin hostname is not in desired hostnames, so the key alone has to reach
    # both the phase that publishes its DNS record and the service that advertises it.
    assert plan.phases_to_run == ("networking", "shared_core", "cloudflare_access")
    assert plan.start_phase == "networking"


def test_modify_litellm_admin_hostname_reapplies_cloudflare_access_when_enabled() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
            "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com",
            "LITELLM_ADMIN_SUBDOMAIN": "litellm",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_CODER": "true",
            "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com",
            "LITELLM_ADMIN_SUBDOMAIN": "ai-gateway",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "coder",
                "cloudflare_access",
            ),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert "cloudflare_access" in plan.phases_to_run
    assert plan.phases_to_run == ("networking", "shared_core", "cloudflare_access")


def test_modify_matrix_hostname_change_reconciles_networking_and_matrix_only() -> None:
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_MATRIX": "true",
            "MATRIX_SUBDOMAIN": "chat",
            "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "ENABLE_MATRIX": "true",
            "MATRIX_SUBDOMAIN": "talk",
            "CLOUDFLARE_ACCESS_OTP_EMAILS": "owner@example.com",
        }
    )

    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "matrix",
                "cloudflare_access",
            ),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert "MATRIX_SUBDOMAIN" in plan.reasons[0]
    assert plan.start_phase == "networking"
    assert plan.phases_to_run == ("networking", "matrix")


def test_modify_schedules_shared_core_for_projection_drift_and_unfinished_tail() -> None:
    raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,coder,moodle",
            "LITELLM_OPENROUTER_API_KEY": "or-key",
        }
    )
    requested_desired = resolve_desired_state(raw)
    assert requested_desired.shared_core.model_sync is not None

    # Simulates a wizard upgrade that added the model-sync projection while
    # the operator env stayed identical: the persisted desired state lacks
    # model_sync, and the previous install stopped before coder applied.
    existing_desired = replace(
        requested_desired,
        shared_core=replace(requested_desired.shared_core, model_sync=None),
    )
    applicable = applicable_phases_for(requested_desired)
    # ADR 0029: the teardown-only Access phase is always applicable and sits
    # after every pack, so the unfinished tail is coder WITH access pending.
    assert applicable[-1] == "cloudflare_access"
    assert applicable[-2] == "coder"
    completed = tuple(phase for phase in applicable if phase not in {"coder", "cloudflare_access"})
    existing_applied = AppliedStateCheckpoint(
        format_version=1,
        desired_state_fingerprint=existing_desired.fingerprint(),
        completed_steps=completed,
    )

    plan = classify_modify_request(
        existing_raw=raw,
        existing_desired=existing_desired,
        existing_applied=existing_applied,
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert plan.phases_to_run == ("shared_core", "coder", "cloudflare_access")
    assert "moodle" in plan.preserved_phases


def _noop_plan(applicable: tuple[str, ...]) -> LifecyclePlan:
    return LifecyclePlan(
        mode="noop",
        reasons=("Requested raw input and desired state match the persisted target.",),
        applicable_phases=applicable,
        phases_to_run=(),
        preserved_phases=applicable,
        initial_completed_steps=applicable,
        start_phase=None,
        raw_equivalent=True,
        desired_equivalent=True,
    )


_FULL_APPLICABLE = (
    "preflight",
    "dokploy_bootstrap",
    "networking",
    "shared_core",
    "coder",
    "cloudflare_access",
)


def test_force_phase_promotes_noop_plan_into_single_shared_core_pass() -> None:
    plan = force_phase_into_plan(
        _noop_plan(_FULL_APPLICABLE),
        phase="shared_core",
        reason="upgrade repinned the shared-core image",
    )

    assert plan.mode == "modify"
    assert plan.phases_to_run == ("shared_core",)
    assert plan.start_phase == "shared_core"
    assert set(plan.preserved_phases) == set(_FULL_APPLICABLE) - {"shared_core"}
    assert plan.initial_completed_steps == _FULL_APPLICABLE
    assert plan.reasons == ("upgrade repinned the shared-core image",)


def test_force_phase_folds_into_existing_modify_plan_without_duplicating() -> None:
    existing = LifecyclePlan(
        mode="modify",
        reasons=("docuseal SMTP moved",),
        applicable_phases=_FULL_APPLICABLE,
        phases_to_run=("coder",),
        preserved_phases=(
            "preflight",
            "dokploy_bootstrap",
            "networking",
            "shared_core",
            "cloudflare_access",
        ),
        initial_completed_steps=("preflight", "dokploy_bootstrap", "networking"),
        start_phase="coder",
        raw_equivalent=False,
        desired_equivalent=False,
    )

    plan = force_phase_into_plan(existing, phase="shared_core", reason="forced")

    assert plan.mode == "modify"
    assert plan.phases_to_run == ("shared_core", "coder")
    assert "shared_core" not in plan.preserved_phases
    assert plan.reasons == ("docuseal SMTP moved", "forced")
    # Forcing an already-scheduled phase is a no-op.
    assert force_phase_into_plan(plan, phase="shared_core", reason="forced") is plan


def test_force_phase_ignores_phases_outside_applicable_set() -> None:
    noop = _noop_plan(("preflight", "dokploy_bootstrap", "networking", "shared_core"))

    assert force_phase_into_plan(noop, phase="coder", reason="x") is noop


def test_modify_pack_gaining_a_hostname_with_no_env_change_reruns_networking_and_pack() -> None:
    """A wizard upgrade that adds a pack hostname must converge, not reject.

    The live box hit this: the ONLYOFFICE sidecar joined the filex pack
    under the retired nextcloud pack's 'onlyoffice' key, so the desired
    state gained a hostname with no env change at all. A static key→phase
    map could not see the new key (the box rejected the modify outright);
    the mapping now derives from the catalog.
    """
    from dataclasses import replace

    raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,filex",
        }
    )
    legacy_desired = resolve_desired_state(raw)
    # The box converged BEFORE the sidecar joined the pack: its stored
    # snapshot carries no onlyoffice key. The upgraded catalog now emits
    # one with zero env change — that delta is the whole modify.
    existing_desired = replace(
        legacy_desired,
        hostnames={k: v for k, v in legacy_desired.hostnames.items() if k != "onlyoffice"},
    )
    requested_desired = legacy_desired
    assert "onlyoffice" not in existing_desired.hostnames
    assert requested_desired.hostnames["onlyoffice"] == "office.example.com"

    plan = classify_modify_request(
        existing_raw=raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=legacy_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "seaweedfs",
                "filex",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert set(plan.phases_to_run) >= {"networking", "filex"}
    assert "seaweedfs" in plan.preserved_phases


def test_modify_filex_addition_and_s3_de_expose_schedules_three_phases() -> None:
    """Migrating an old box: s3 was de-exposed and filex is being added.

    The stored desired state still models the public s3 hostname; the new
    catalog does not. The plan must rebind networking (route + DNS prune) and
    rerun seaweedfs (internal route) plus the new filex phase, while leaving
    docuseal preserved.
    """
    from dataclasses import replace

    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,docuseal",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,docuseal,filex",
        }
    )
    legacy_desired = resolve_desired_state(existing_raw)
    existing_desired = replace(
        legacy_desired,
        hostnames={**legacy_desired.hostnames, "s3": "s3.example.com"},
    )
    requested_desired = resolve_desired_state(requested_raw)
    assert "s3" not in requested_desired.hostnames

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=legacy_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "seaweedfs",
                "docuseal",
                "cloudflare_access",
            ),

        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert set(plan.phases_to_run) >= {"networking", "seaweedfs", "filex"}
    assert "docuseal" in plan.preserved_phases


def test_modify_litellm_model_policy_flag_flip_reruns_shared_core_and_coder() -> None:
    """A workspace-key policy flip must re-sweep minted keys and re-seed the template.

    shared_core carries the reconcile sweep that re-scopes existing minted
    keys admin-side (no workspace reboot needed), and the coder phase re-bakes
    the MINTPY lane so future boots mint under the fresh policy. Non-consumer
    packs keep their evidence.
    """
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,coder,gitea",
            "ALLOW_LITELLM_MODELS_FOR_NEW_USERS": "false",
        }
    )
    requested_raw = _raw(
        {
            **existing_raw.values,
            "ALLOW_LITELLM_MODELS_FOR_NEW_USERS": "true",
            "ALLOWED_LITELLM_ADDITIONAL_USERS": "bob,jo-ho",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=tuple(applicable_phases_for(existing_desired)),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert set(plan.phases_to_run) >= {"shared_core", "coder"}
    assert "gitea" in plan.preserved_phases


def test_modify_litellm_model_policy_default_valued_key_still_lands_one_rerun() -> None:
    """Adding the key with its default value still lands one rerun, then noops.

    The classifier routes on effective raw changes: the first pass that adds
    ALLOW_LITELLM_MODELS_FOR_NEW_USERS=false reruns shared_core and coder
    (the sweep converges and the template re-seeds even though the parsed
    value equals the built-in default). The second pass is a true noop once
    the on-box raw snapshot carries the same line — the exact sequence the
    box proof measures.
    """
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "seaweedfs,coder,gitea",
        }
    )
    requested_raw = _raw(
        {
            **existing_raw.values,
            "ALLOW_LITELLM_MODELS_FOR_NEW_USERS": "false",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)
    checkpoint = AppliedStateCheckpoint(
        format_version=1,
        desired_state_fingerprint=requested_desired.fingerprint(),
        completed_steps=tuple(applicable_phases_for(requested_desired)),
    )

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=tuple(applicable_phases_for(existing_desired)),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert set(plan.phases_to_run) >= {"shared_core", "coder"}

    second = classify_modify_request(
        existing_raw=requested_raw,
        existing_desired=requested_desired,
        existing_applied=checkpoint,
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert second.mode == "noop"


# --- ADR 0020 rung F: the Casdoor OIDC surface flip ---------------------------


_FEDERATED_PACKS = "seaweedfs,coder,gitea,filex"


def _classify_federated_modify(
    existing_values: dict[str, str],
    requested_values: dict[str, str],
) -> LifecyclePlan:
    existing_raw = _raw({"STACK_NAME": "wizard-stack", **existing_values})
    requested_raw = _raw({"STACK_NAME": "wizard-stack", **requested_values})
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)
    return classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=tuple(applicable_phases_for(existing_desired)),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )


def test_modify_coder_oidc_env_override_reruns_coder() -> None:
    # Rule (a): the synthesized OIDC block is catalog-mutable, so a
    # hand-edited override (even the secret pair) must route to the lane
    # whose compose renders it — never to "no phase models this change".
    base = {
        "ROOT_DOMAIN": "example.com",
        "PACKS": _FEDERATED_PACKS,
        "CODER_OIDC_SCOPES": "openid,profile,email",
        "CODER_OIDC_CLIENT_SECRET": "server-won-a",
    }
    plan = _classify_federated_modify(
        base,
        {**base, "CODER_OIDC_SCOPES": "openid,profile", "CODER_OIDC_CLIENT_SECRET": "server-won-b"},
    )

    assert plan.mode == "modify"
    assert plan.phases_to_run == ("coder",)


def test_modify_gitea_oidc_env_override_reruns_gitea() -> None:
    base = {
        "ROOT_DOMAIN": "example.com",
        "PACKS": _FEDERATED_PACKS,
        "GITEA__openid-connect__casdoor__BUTTON_TEXT": "Sign in with Casdoor",
        "GITEA__openid-connect__casdoor__CLIENT_ID": "server-won-id",
    }
    plan = _classify_federated_modify(
        base,
        {
            **base,
            "GITEA__openid-connect__casdoor__BUTTON_TEXT": "Sign in with the IdP",
            "GITEA__openid-connect__casdoor__CLIENT_ID": "server-won-rotated",
        },
    )

    assert plan.mode == "modify"
    assert plan.phases_to_run == ("gitea",)


def test_modify_casdoor_seed_input_change_reruns_federated_packs() -> None:
    # Rule (b): every CASDOOR_* key re-runs shared_core, where the seed lane
    # converges Casdoor — and the seed may rotate the server-won client
    # credentials, so every surface carrying an OIDC block recomposes with it.
    base = {"ROOT_DOMAIN": "example.com", "PACKS": _FEDERATED_PACKS}
    plan = _classify_federated_modify(
        {**base, "CASDOOR_REQUIRE_MFA": "0"},
        {**base, "CASDOOR_REQUIRE_MFA": "1"},
    )

    assert plan.mode == "modify"
    assert plan.phases_to_run == ("shared_core", "filex", "gitea", "coder")


def test_modify_front_door_flip_reruns_seed_and_all_surfaces() -> None:
    # ADR 0020 front-door addendum: the one-line posture flip re-runs the
    # seed (the app rows carry the shared-signin pair under it) and folds a
    # recompose of every federated surface — each form-hide render reads the
    # flag off the desired state.
    base = {"ROOT_DOMAIN": "example.com", "PACKS": _FEDERATED_PACKS}
    plan = _classify_federated_modify(
        {**base, "CASDOOR_FRONT_DOOR": "0"},
        {**base, "CASDOOR_FRONT_DOOR": "1"},
    )

    assert plan.mode == "modify"
    # ADR 0029 supersedes correction 10's widening: the Access phase is now
    # always applicable and teardown-only, so a front-door flip (which does
    # not move any hostname) no longer folds it into the plan.
    assert plan.phases_to_run == (
        "shared_core",
        "filex",
        "gitea",
        "coder",
    )


def test_modify_casdoor_optin_reruns_federated_packs_and_networking() -> None:
    # The migration's own env line (CASDOOR_ENABLED=1 on a legacy box): the
    # service, its DNS/tunnel record, the seed, and one recompose of every
    # federated surface all land in the same plan — this is the rung-F
    # retrofit path converging in a single modify.
    base = {"ROOT_DOMAIN": "example.com", "PACKS": _FEDERATED_PACKS}
    plan = _classify_federated_modify(
        {**base, "CASDOOR_ENABLED": "0"},
        {**base, "CASDOOR_ENABLED": "1"},
    )

    assert plan.mode == "modify"
    # ADR 0029: the CASDOOR_ENABLED flip moves the IdP hostname, so the
    # Access teardown lane is folded in (a gate under the OLD name goes).
    assert plan.phases_to_run == (
        "networking",
        "shared_core",
        "filex",
        "gitea",
        "coder",
        "cloudflare_access",
    )


def test_modify_casdoor_optout_recompose_drops_the_oidc_blocks() -> None:
    # The mirror image: opting out strands the issued clients (the plan gate
    # suppresses them), and the same rule schedules the surfaces so their
    # composes go back to the local-only render on this pass.
    base = {"ROOT_DOMAIN": "example.com", "PACKS": _FEDERATED_PACKS}
    plan = _classify_federated_modify(
        {**base, "CASDOOR_ENABLED": "1"},
        {**base, "CASDOOR_ENABLED": "0"},
    )

    assert plan.mode == "modify"
    # ADR 0029: the CASDOOR_ENABLED flip moves the IdP hostname, so the
    # Access teardown lane is folded in (a gate under the OLD name goes).
    assert plan.phases_to_run == (
        "networking",
        "shared_core",
        "filex",
        "gitea",
        "coder",
        "cloudflare_access",
    )


def test_modify_casdoor_projection_drift_reruns_federated_packs() -> None:
    # A wizard upgrade brings the identity provider onto a box with zero env
    # changes: the projection-only branch schedules shared_core (where the
    # seed lane will write casdoor-clients.json) and the federated pack
    # phases, so the flip lands in the same pass, not on some later edit.
    requested_raw = _raw(
        {"STACK_NAME": "wizard-stack", "ROOT_DOMAIN": "example.com", "PACKS": _FEDERATED_PACKS}
    )
    requested_desired = resolve_desired_state(requested_raw)
    assert requested_desired.shared_core.casdoor is not None
    existing_desired = replace(
        requested_desired,
        shared_core=replace(requested_desired.shared_core, casdoor=None),
    )

    plan = classify_modify_request(
        existing_raw=requested_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=tuple(applicable_phases_for(existing_desired)),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )

    assert plan.mode == "modify"
    assert plan.raw_equivalent is True
    assert plan.phases_to_run == ("shared_core", "filex", "gitea", "coder")


def test_modify_casdoor_seed_change_leaves_surfaces_without_a_pack_alone() -> None:
    # Rule (b) schedules only ENABLED surfaces: a coder-less box gets a
    # shared_core pass and nothing else (filex/gitea/coder phases are not
    # even applicable).
    base = {"ROOT_DOMAIN": "example.com", "PACKS": "seaweedfs,docuseal"}
    plan = _classify_federated_modify(
        {**base, "CASDOOR_REQUIRE_MFA": "0"},
        {**base, "CASDOOR_REQUIRE_MFA": "1"},
    )

    assert plan.phases_to_run == ("shared_core",)


def test_modify_ops_lane_opt_ins_are_plan_neutral() -> None:
    """ADR 0032-0034 keys land on an installed box without a phase fold.

    The alert/pins/snapshot opt-ins and the HOST_PREREQ_* assertions are read
    fresh by lanes that converge EVERY pass; a modify that only flips them
    must stay noop (box-measured: adding WIZARD_ALERT_EMAIL to a live env
    died on the mutable-key guard).
    """
    base = {
        "STACK_NAME": "wizard-stack",
        "ROOT_DOMAIN": "example.com",
    }
    existing_raw = _raw(dict(base))
    requested_raw = _raw(
        {
            **base,
            "WIZARD_ALERT_EMAIL": "ops@example.com",
            "WIZARD_ALERT_HEARTBEAT": "true",
            "IMAGE_PIN_AUTO_ADOPT": "false",
            "SNAPSHOT_PROVIDER": "contabo",
            "SNAPSHOT_AUTO_BACKUP": "true",
            "SNAPSHOT_MAX_SLOTS": "2",
            "CONTABO_API_CLIENT_ID": "cid",
            "CONTABO_API_CLIENT_SECRET": "csecret",
            "CONTABO_API_USERNAME": "user",
            "CONTABO_API_PASSWORD": "pw",
            "CONTABO_INSTANCE_ID": "42",
            "HOST_PREREQ_GOACCESS_INSTALLED": "true",
            "HOST_PREREQ_BUSYBOX_STATIC_INSTALLED": "true",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "cloudflare_access",
            ),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=resolve_desired_state(requested_raw),
    )
    assert plan.mode == "noop"
    assert plan.raw_equivalent is True


def test_modify_collaborator_password_change_reruns_coder_phase() -> None:
    """ADR 0019: the roster keys are dynamic (CODER_COLLABORATOR_PASSWORD_<LOGIN>),
    so the modify guard matches the prefix — rotation and new declarations are
    supported changes, converged by the coder identity lane."""
    existing_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "gitea,coder",
            "CODER_COLLABORATOR_PASSWORD_NINA": "dw-oldsecret",
        }
    )
    requested_raw = _raw(
        {
            "STACK_NAME": "wizard-stack",
            "ROOT_DOMAIN": "example.com",
            "PACKS": "gitea,coder",
            "CODER_COLLABORATOR_PASSWORD_NINA": "dw-rotated",
            "CODER_COLLABORATOR_PASSWORD_OMAR": "dw-fresh",
        }
    )
    existing_desired = resolve_desired_state(existing_raw)
    requested_desired = resolve_desired_state(requested_raw)

    plan = classify_modify_request(
        existing_raw=existing_raw,
        existing_desired=existing_desired,
        existing_applied=AppliedStateCheckpoint(
            format_version=1,
            desired_state_fingerprint=existing_desired.fingerprint(),
            completed_steps=(
                "preflight",
                "dokploy_bootstrap",
                "networking",
                "shared_core",
                "seaweedfs",
                "gitea",
                "coder",
                "cloudflare_access",
            ),
        ),
        existing_ledger=OwnershipLedger(format_version=1, resources=()),
        requested_raw=requested_raw,
        requested_desired=requested_desired,
    )
    assert "coder" in plan.phases_to_run
