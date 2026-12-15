# ruff: noqa: E501
"""Cloudflare networking planner and reconciler (ADR 0029: direct grey-cloud ingress).

The tunnel era reconciled proxied CNAMEs onto `<tunnel>.cfargotunnel.com`,
managed tunnel ingress, ran a cloudflared connector as a Dokploy compose app,
and gated hostnames behind Access OTP. ADR 0029 retires all four: Cloudflare is
DNS-only now — every public hostname reconciles to an unproxied (grey-cloud) A
record on ``VPS_HOST``, TLS terminates at this box's Traefik (Let's Encrypt via
HTTP-01), and identity is Casdoor's, not Access's. What is left here:

* a migration lane: a tunnel row in the ownership ledger means the box is
  mid-cutover — retire the connector compose app (a Dokploy API pass over
  the stack project; the cloudflared module is gone as of B6), delete the
  tunnel, and the row (and the ledger builder's filter) take it out of the
  record;
* the DNS reconciler over the managed set (``managed_dns_specs``): grey A
  records for every public hostname, the ``*.{root}`` wildcard (adopting a
  pre-existing unmanaged one), and — when the mail relay is planned — the
  apex/mail SPF TXT and the ``_dmarc.`` TXT, with the same self-healing
  posture the headscale direct lane proved during the rehearsal (the zone,
  not the ledger, is the authority on a hostname the proxy era kept getting
  wrong). ``_acme-challenge.`` TXTs stay lego's — not managed (fix 9);
* the Access teardown sweep (ledger-owned apps/policies/providers plus stale
  apps over wizard hostnames — correction 12's directive, now unconditional);
* the stale-record pruner for de-exposed hostnames.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from dokploy_wizard.networking.cloudflare import (
    CloudflareBackend,
    CloudflareDnsRecord,
    CloudflareError,
)
from dokploy_wizard.networking.edge_https import (
    acme_staging_enabled,
    apply_direct_edge_config,
    sync_traefik_dns_token,
)
from dokploy_wizard.networking.models import (
    AccessPhase,
    AccessResult,
    NetworkingPhase,
    NetworkingResult,
    PlannedDnsRecord,
)
from dokploy_wizard.state import (
    DesiredState,
    OwnedResource,
    OwnershipLedger,
    RawEnvInput,
    StateValidationError,
)

TUNNEL_RESOURCE_TYPE = "cloudflare_tunnel"
DNS_RESOURCE_TYPE = "cloudflare_dns_record"
ACCESS_OTP_PROVIDER_RESOURCE_TYPE = "cloudflare_access_otp_provider"
ACCESS_APPLICATION_RESOURCE_TYPE = "cloudflare_access_application"
ACCESS_POLICY_RESOURCE_TYPE = "cloudflare_access_policy"
_ACCESS_RESOURCE_TYPES = frozenset(
    {
        ACCESS_OTP_PROVIDER_RESOURCE_TYPE,
        ACCESS_APPLICATION_RESOURCE_TYPE,
        ACCESS_POLICY_RESOURCE_TYPE,
    }
)

# Hostname keys that exist in desired state but must not get a public DNS
# record (kept as the extension hook for future internal-only surfaces, e.g.
# a re-exposed SeaweedFS S3 endpoint behind identity config).
_NON_PUBLIC_HOSTNAME_KEYS: frozenset[str] = frozenset()
_LITELLM_ADMIN_ACCESS_KEY = "litellm-admin"
_CASDOOR_ACCESS_KEY = "casdoor"
_LITELLM_ADMIN_SUBDOMAIN_ENV_KEY = "LITELLM_ADMIN_SUBDOMAIN"
_LITELLM_ADMIN_DEFAULT_SUBDOMAIN = "litellm"
_LITELLM_INTERNAL_PORT = 4000
_DNS_LABEL_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_CLOUDFLARE_TUNNEL_CNAME_SUFFIX = ".cfargotunnel.com"

@dataclass(frozen=True)
class CloudflareCredentials:
    account_id: str
    zone_id: str


@dataclass(frozen=True)
class ManagedDnsSpec:
    """One record in the wizard-managed DNS set (ADR 0029 B6).

    ``ledger_key`` is the segment the ownership scope is built from: the bare
    name for A records (the B4 shape) and ``{name}:TXT`` for TXT records, so
    a hostname that carries both an A and a wizard TXT keeps one ledger row
    per record instead of fighting over a single scope.
    """

    name: str
    content: str
    record_type: str = "A"
    optional: bool = False

    @property
    def ledger_key(self) -> str:
        if self.record_type == "A":
            return self.name
        return f"{self.name}:{self.record_type}"


def spf_txt_content(vps_ip: str) -> str:
    return f"v=spf1 ip4:{vps_ip} -all"


DMARC_TXT_CONTENT = "v=DMARC1; p=none;"


def managed_dns_specs(
    *, raw_env: RawEnvInput, desired_state: DesiredState
) -> tuple[ManagedDnsSpec, ...]:
    """The full managed DNS set, rendered from pure inputs (planning doctrine:
    no backend calls).

    The set is: a grey A per public hostname, the ``*.{root}`` wildcard (the
    workspace-app lane of ADR 0029 fix 10 — workspace hosts are single labels,
    so the zone-wide wildcard is the managed shape; it is a singleton with
    the coder pack's own wildcard hostname when that resolves to the same
    name), and the mail TXT trio gated on the shared-core mail relay plan —
    the same gate that deploys postfix.
    """
    vps_ip = str(raw_env.values.get("VPS_HOST", "") or "").strip().lower()
    root = desired_state.root_domain.lower()
    litellm_admin_hostname = resolve_litellm_admin_hostname(
        raw_env=raw_env, desired_state=desired_state
    )
    public = _public_hostnames(desired_state, litellm_admin_hostname=litellm_admin_hostname)

    degradable = _degradable_dns_conflict_hostnames(desired_state)
    specs: list[ManagedDnsSpec] = [
        ManagedDnsSpec(name=name.lower(), content=vps_ip, optional=name.lower() in degradable)
        for name in sorted(public.values())
    ]
    seen_ledger_keys = {spec.ledger_key for spec in specs}

    wildcard = ManagedDnsSpec(name=f"*.{root}", content=vps_ip, optional=True)
    if wildcard.ledger_key not in seen_ledger_keys:
        specs.append(wildcard)
        seen_ledger_keys.add(wildcard.ledger_key)

    mail_plan = desired_state.shared_core.mail_relay
    if mail_plan is not None and root and _looks_like_ipv4(vps_ip):
        spf = spf_txt_content(vps_ip)
        for mail_name in dict.fromkeys(
            [root, mail_plan.mail_hostname.strip().lower()]
        ):
            txt = ManagedDnsSpec(name=mail_name, content=spf, record_type="TXT")
            if txt.ledger_key not in seen_ledger_keys:
                specs.append(txt)
                seen_ledger_keys.add(txt.ledger_key)
        dmarc = ManagedDnsSpec(
            name=f"_dmarc.{root}", content=DMARC_TXT_CONTENT, record_type="TXT"
        )
        if dmarc.ledger_key not in seen_ledger_keys:
            specs.append(dmarc)
            seen_ledger_keys.add(dmarc.ledger_key)
    return tuple(specs)



def reconcile_networking(
    *,
    dry_run: bool,
    raw_env: RawEnvInput,
    desired_state: DesiredState,
    ownership_ledger: OwnershipLedger,
    backend: CloudflareBackend,
    traefik_dir: Any | None = None,
    restart_traefik: Any | None = None,
    dokploy_client: Any | None = None,
) -> NetworkingPhase:
    from pathlib import Path

    from dokploy_wizard.networking.edge_https import TRAEFIK_DIR

    credentials = _resolve_credentials(raw_env, desired_state, backend)
    backend.validate_zone_access(credentials.zone_id)

    validation_checks: tuple[str, ...] = ("zone_dns_scope_validated",)
    notes = ["Cloudflare zone scope validated for DNS Read/Edit (ADR 0029: DNS-only)."]

    retired_notes, retired_any = _retire_tunnel_lane(
        dry_run=dry_run,
        account_id=credentials.account_id,
        stack_name=desired_state.stack_name,
        ownership_ledger=ownership_ledger,
        backend=backend,
        dokploy_client=dokploy_client,
    )
    notes.extend(retired_notes)
    if retired_notes:
        validation_checks = (*validation_checks, "account_cloudflare_tunnel_scope_validated")

    specs = managed_dns_specs(raw_env=raw_env, desired_state=desired_state)
    dns_records, dns_resource_ids, dns_notes, dns_actions = _reconcile_dns_records(
        dry_run=dry_run,
        zone_id=credentials.zone_id,
        specs=specs,
        raw_env=raw_env,
        degradable_conflict_hostnames=_degradable_dns_conflict_hostnames(desired_state),
        ownership_ledger=ownership_ledger,
        backend=backend,
    )
    notes.extend(dns_notes)

    prune_notes = _prune_stale_dns_records(
        dry_run=dry_run,
        zone_id=credentials.zone_id,
        desired_keys={spec.ledger_key for spec in specs},
        ownership_ledger=ownership_ledger,
        backend=backend,
    )
    notes.extend(prune_notes)

    acme_email = str(raw_env.values.get("DOKPLOY_ADMIN_EMAIL", "") or "").strip()
    # Cutover knob: staging first, production after (rate-limit insurance;
    # ADR 0029 calls the receipt). Key + truthy set live in edge_https.
    staging_ca = acme_staging_enabled(raw_env.values)
    notes.extend(
        apply_direct_edge_config(
            acme_email=acme_email or "test@localhost.com",
            staging_ca=staging_ca,
            traefik_dir=Path(traefik_dir) if traefik_dir is not None else TRAEFIK_DIR,
            dry_run=dry_run,
            restart=restart_traefik,
        )
    )

    # ADR 0029 fix 9: the static resolver above only bites once the container
    # carries the DNS token — converge it through Dokploy's settings env lane
    # (idempotent; a token rotation converges on the next pass, which the
    # CLOUDFLARE_* auth-key fold already schedules).
    dns01_token = str(raw_env.values.get("CLOUDFLARE_API_TOKEN", "") or "").strip()
    if dns01_token and dokploy_client is not None:
        notes.extend(sync_traefik_dns_token(dokploy_client, dns01_token, dry_run=dry_run))
    elif dns01_token:
        notes.append(
            "WARNING: no Dokploy client wired; the DNS-01 token was not converged into "
            "Traefik env this pass (workspace-app hostnames keep the default cert)."
        )

    outcome = "plan_only" if dry_run else _derive_outcome(dns_actions, retired=retired_any)
    return NetworkingPhase(
        result=NetworkingResult(
            outcome=outcome,
            account_id=credentials.account_id,
            zone_id=credentials.zone_id,
            validation_checks=validation_checks,
            dns_records=dns_records,
            notes=tuple(notes),
        ),
        dns_resource_ids={} if dry_run else dns_resource_ids,
    )


def build_networking_ledger(
    *,
    existing_ledger: OwnershipLedger,
    zone_id: str,
    dns_resource_ids: dict[str, str],
) -> OwnershipLedger:
    """Rebuild the networking rows: grey-DNS ownership only.

    The filter drops tunnel rows on every rebuild, which is how the cutover
    retirement completes: the reconcile pass deletes the tunnel at Cloudflare,
    and this builder keeps it out of the ledger. DNS rows are rebuilt wholesale
    from the reconcile result so a retarget (same id, re-scoped) or a pruned
    hostname never leaves a duplicate or a ghost behind.
    """
    resources = [
        resource
        for resource in existing_ledger.resources
        if resource.resource_type not in {TUNNEL_RESOURCE_TYPE, DNS_RESOURCE_TYPE}
    ]
    for hostname, resource_id in sorted(dns_resource_ids.items()):
        resources.append(
            OwnedResource(
                resource_type=DNS_RESOURCE_TYPE,
                resource_id=resource_id,
                scope=_dns_scope(zone_id, hostname),
            )
        )
    return OwnershipLedger(
        format_version=existing_ledger.format_version, resources=tuple(resources)
    )


def _retire_tunnel_lane(
    *,
    dry_run: bool,
    account_id: str,
    stack_name: str,
    ownership_ledger: OwnershipLedger,
    backend: CloudflareBackend,
    dokploy_client: Any | None,
) -> tuple[list[str], bool]:
    """Take the tunnel era out: connector first, then the tunnel itself.

    The order is measured, not stylistic: while the connector holds its WS
    connections, Cloudflare refuses the delete (error 1022), which is the
    same reason the uninstaller force-removes the container before retrying.
    A zone-scoped token cannot even reach the tunnel API, so account access
    is only exercised when there is a row to retire — converged boxes and
    fresh installs never need it.
    """
    entries = [
        resource
        for resource in ownership_ledger.resources
        if resource.resource_type == TUNNEL_RESOURCE_TYPE
    ]
    if not entries:
        return [], False
    notes = [
        "Tunnel-era resources found in the ledger; retiring the Cloudflare Tunnel lane (ADR 0029)."
    ]
    notes.extend(
        _retire_connector_compose(
            dry_run=dry_run,
            stack_name=stack_name,
            dokploy_client=dokploy_client,
        )
    )
    for entry in entries:
        if not entry.resource_id:
            continue
        if dry_run:
            notes.append(
                f"Would delete the wizard-owned Cloudflare Tunnel {entry.resource_id}."
            )
            continue
        backend.delete_tunnel(account_id, entry.resource_id)
        notes.append(f"Deleted the wizard-owned Cloudflare Tunnel {entry.resource_id}.")
    return notes, True


def _retire_connector_compose(
    *,
    dry_run: bool,
    stack_name: str,
    dokploy_client: Any | None,
) -> list[str]:
    """Remove the tunnel-era connector compose app from the box (ADR 0029 B6).

    The cloudflared module this used to drive is retired; the lane now rides
    the same Dokploy API client the rest of the phase uses — enumerate the
    projects, find ``{stack}-cloudflared``, delete it with its volumes. The
    lookup is by ledger-independent name because the connector was never a
    ledger row (the proxy-era planner only rowed the tunnel and DNS records).
    """
    from dokploy_wizard.dokploy.client import DokployApiError

    resource_name = f"{stack_name}-cloudflared"
    list_projects = getattr(dokploy_client, "list_projects", None)
    delete_compose = getattr(dokploy_client, "delete_compose", None)
    if dokploy_client is None or not callable(list_projects) or not callable(delete_compose):
        if dry_run:
            return [
                f"Would retire the tunnel-era connector compose {resource_name} "
                "(not verified without a Dokploy project API client)."
            ]
        return [
            f"WARNING: no Dokploy client with the project API wired; the connector compose "
            f"{resource_name} was not retired this pass (tunnel delete may hit error 1022 "
            "until it does)."
        ]
    try:
        projects = list_projects()
    except DokployApiError as error:
        return [
            f"WARNING: could not enumerate Dokploy projects to retire {resource_name}: "
            f"{error}; the tunnel delete may hit error 1022 until it does."
        ]
    compose_ids = [
        compose.compose_id
        for project in projects
        for environment in project.environments
        for compose in environment.composes
        if compose.name == resource_name
    ]
    if not compose_ids:
        return []
    if dry_run:
        return [
            f"Would retire the tunnel-era connector compose {resource_name} from the box."
        ]
    for compose_id in compose_ids:
        delete_compose(compose_id=compose_id, delete_volumes=True)
    return [f"Tunnel-era connector compose {resource_name} retired from the box."]



# -- DNS ----------------------------------------------------------------------


def _reconcile_dns_records(
    *,
    dry_run: bool,
    zone_id: str,
    specs: tuple[ManagedDnsSpec, ...],
    raw_env: RawEnvInput,
    degradable_conflict_hostnames: set[str],
    ownership_ledger: OwnershipLedger,
    backend: CloudflareBackend,
) -> tuple[tuple[PlannedDnsRecord, ...], dict[str, str], tuple[str, ...], set[str]]:
    """Converge the managed set (ADR 0029 B6) on the zone.

    A records follow ``VPS_HOST`` so a re-run against a new box address
    re-points them; a manually placed grey A with the right shape is adopted
    into the ledger rather than fought; a record still wearing a tunnel CNAME
    is retargeted — the cutover the rehearsal proved record by record.
    Foreign records are a hard error unless the spec is optional (the zone
    wildcard): the wizard will not silently step on someone else's name, and
    never on the zone's non-wizard neighbors. TXT specs (the mail trio)
    adopt by exact content, retarget an owned wrong-content row, and treat a
    foreign TXT as a hard error — the one exception is the optional wildcard
    name, degradable exactly like its A sibling.
    """
    if not specs:
        return (), {}, (), set()
    expected = str(raw_env.values.get("VPS_HOST", "") or "").strip().lower()
    if not _looks_like_ipv4(expected):
        raise CloudflareError(
            "Direct ingress needs VPS_HOST set to the box's IPv4: every wizard "
            "hostname resolves to it unproxied (ADR 0029)."
        )
    planned: list[PlannedDnsRecord] = []
    resource_ids: dict[str, str] = {}
    notes: list[str] = []
    actions: set[str] = set()
    # Wizard-shaped TXT content the A lane must not read as a foreign record
    # (our own mail SPF can share a name with a service A record, and the
    # first pass creates the TXT before/after the A lane lists the name).
    wizard_txt_contents = {spec.content for spec in specs if spec.record_type == "TXT"}

    for spec in specs:
        if spec.record_type == "TXT":
            _converge_txt_spec(
                dry_run=dry_run,
                zone_id=zone_id,
                spec=spec,
                planned=planned,
                resource_ids=resource_ids,
                notes=notes,
                actions=actions,
                ownership_ledger=ownership_ledger,
                backend=backend,
            )
            continue

        hostname = spec.name
        owned = _find_owned_dns_record(ownership_ledger, zone_id, hostname)
        existing = tuple(
            record
            for record in backend.list_dns_records(
                zone_id, hostname=hostname, record_type=None, content=None
            )
            if not (
                record.record_type == "TXT"
                and (
                    record.content in wizard_txt_contents
                    or record.content == spf_txt_content(expected)
                    or record.content == DMARC_TXT_CONTENT
                )
            )
        )
        matching = _grey_a(existing, expected)
        owned_match = (
            next((record for record in existing if record.record_id == owned.resource_id), None)
            if owned is not None
            else None
        )

        if owned is not None and owned_match is not None and owned_match is matching:
            planned.append(
                PlannedDnsRecord(
                    action="reuse_owned",
                    hostname=hostname,
                    record_id=owned_match.record_id,
                    content=owned_match.content,
                    proxied=False,
                )
            )
            actions.add("reuse_owned")
            resource_ids[hostname] = owned_match.record_id
            continue

        # The zone is the authority: a correct grey A under this name re-points
        # the ledger row (the rehearsal case), whatever id it carries.
        if matching is not None:
            action = "reuse_existing"
            planned.append(
                PlannedDnsRecord(
                    action=action,
                    hostname=hostname,
                    record_id=matching.record_id,
                    content=matching.content,
                    proxied=False,
                )
            )
            actions.add(action)
            resource_ids[hostname] = matching.record_id
            if owned is not None:
                notes.append(
                    f"Re-pointed the ledger row for '{hostname}' to the grey A record "
                    f"{matching.record_id} that the zone actually holds."
                )
            else:
                notes.append(
                    f"Adopted the existing grey A record for '{hostname}' into the ownership ledger."
                )
            continue

        stale = _select_stale_tunnel_record(existing) or _select_owned_record(existing, owned)
        if stale is not None:
            # Proxy-era residue (or the record we already own wearing the wrong
            # shape): grey-cloud is the only shape ADR 0029 serves, so this is
            # a retarget, not a fight.
            if dry_run:
                record_id = stale.record_id
            else:
                record_id = backend.update_dns_record(
                    zone_id,
                    record_id=stale.record_id,
                    hostname=hostname,
                    content=expected,
                    proxied=False,
                    record_type="A",
                ).record_id
            planned.append(
                PlannedDnsRecord(
                    action="update_existing",
                    hostname=hostname,
                    record_id=record_id,
                    content=expected,
                    proxied=False,
                )
            )
            actions.add("update_existing")
            resource_ids[hostname] = record_id
            notes.append(
                f"Retargeted '{hostname}' to a direct grey A record on {expected} (ADR 0029)."
            )
            continue

        if existing:
            kinds = ", ".join(sorted({f"{r.record_type}{' (proxied)' if r.proxied else ''}" for r in existing}))
            if spec.optional or hostname in degradable_conflict_hostnames:
                notes.append(
                    f"Skipped optional DNS for '{hostname}' because the zone already holds "
                    f"an unrelated record ({kinds}). The wizard did not adopt, overwrite, "
                    "delete, or retarget it; explicit service hostnames continue to be "
                    "reconciled."
                )
                continue
            raise CloudflareError(
                f"The zone holds a foreign record for '{hostname}' ({kinds}); direct "
                "ingress needs an unproxied A on "
                f"{expected} and the wizard will not overwrite an unowned name."
            )

        if dry_run:
            planned.append(
                PlannedDnsRecord(
                    action="create",
                    hostname=hostname,
                    record_id=f"planned-{hostname}",
                    content=expected,
                    proxied=False,
                )
            )
            actions.add("create")
            continue
        created = backend.create_dns_record(
            zone_id,
            hostname=hostname,
            content=expected,
            proxied=False,
            record_type="A",
        )
        planned.append(
            PlannedDnsRecord(
                action="create",
                hostname=hostname,
                record_id=created.record_id,
                content=created.content,
                proxied=False,
            )
        )
        actions.add("create")
        resource_ids[hostname] = created.record_id

    notes.append(
        f"Direct (grey-cloud) DNS reconciled for {len(planned)} managed record(s) on {expected}."
    )
    return tuple(planned), resource_ids, tuple(notes), actions


def _converge_txt_spec(
    *,
    dry_run: bool,
    zone_id: str,
    spec: ManagedDnsSpec,
    planned: list[PlannedDnsRecord],
    resource_ids: dict[str, str],
    notes: list[str],
    actions: set[str],
    ownership_ledger: OwnershipLedger,
    backend: CloudflareBackend,
) -> None:
    """TXT lane of the managed-set reconciler (ADR 0029 B6 mail trio).

    Exact-content adoption keeps the pass noop-clean; an owned row with the
    wrong content (a moved box changes the SPF's ip4) is retargeted in place.
    """
    owned = _find_owned_dns_record(ownership_ledger, zone_id, spec.ledger_key)
    exact = [
        record
        for record in backend.list_dns_records(
            zone_id, hostname=spec.name, record_type="TXT", content=spec.content
        )
        if record.record_type == "TXT" and record.content == spec.content
    ]
    if exact:
        record = exact[0]
        action = "reuse_owned" if owned is not None and record.record_id == owned.resource_id else "reuse_existing"
        planned.append(
            PlannedDnsRecord(
                action=action,
                hostname=spec.name,
                record_id=record.record_id,
                content=record.content,
                proxied=False,
                record_type="TXT",
            )
        )
        actions.add(action)
        resource_ids[spec.ledger_key] = record.record_id
        if action == "reuse_existing":
            notes.append(
                f"Adopted the existing TXT record for '{spec.name}' "
                f"({spec.content}) into the ownership ledger."
            )
        return

    others = [
        record
        for record in backend.list_dns_records(
            zone_id, hostname=spec.name, record_type="TXT", content=None
        )
        if record.record_type == "TXT"
    ]
    owned_wrong = [record for record in others if owned is not None and record.record_id == owned.resource_id]
    if owned_wrong:
        stale = owned_wrong[0]
        if dry_run:
            record_id = stale.record_id
        else:
            record_id = backend.update_dns_record(
                zone_id,
                record_id=stale.record_id,
                hostname=spec.name,
                content=spec.content,
                proxied=False,
                record_type="TXT",
            ).record_id
        planned.append(
            PlannedDnsRecord(
                action="update_existing",
                hostname=spec.name,
                record_id=record_id,
                content=spec.content,
                proxied=False,
                record_type="TXT",
            )
        )
        actions.add("update_existing")
        resource_ids[spec.ledger_key] = record_id
        notes.append(f"Retargeted the owned TXT record for '{spec.name}' to {spec.content}.")
        return

    if others:
        kinds = ", ".join(sorted(record.content for record in others))
        if spec.optional:
            notes.append(
                f"Skipped optional TXT for '{spec.name}' because the zone already holds "
                f"an unrelated TXT ({kinds}). The wizard did not adopt, overwrite, "
                "delete, or retarget it."
            )
            return
        raise CloudflareError(
            f"The zone holds a foreign TXT record for '{spec.name}' ({kinds}); the mail "
            "policy set needs our TXT shape there (ADR 0029 B6) and the wizard will not "
            "overwrite an unowned record."
        )

    if dry_run:
        planned.append(
            PlannedDnsRecord(
                action="create",
                hostname=spec.name,
                record_id=f"planned-{spec.ledger_key}",
                content=spec.content,
                proxied=False,
                record_type="TXT",
            )
        )
        actions.add("create")
        return
    created = backend.create_dns_record(
        zone_id,
        hostname=spec.name,
        content=spec.content,
        proxied=False,
        record_type="TXT",
    )
    planned.append(
        PlannedDnsRecord(
            action="create",
            hostname=spec.name,
            record_id=created.record_id,
            content=created.content,
            proxied=False,
            record_type="TXT",
        )
    )
    actions.add("create")
    resource_ids[spec.ledger_key] = created.record_id



def _grey_a(records: tuple[CloudflareDnsRecord, ...], expected: str) -> CloudflareDnsRecord | None:
    for record in records:
        if record.record_type == "A" and not record.proxied and record.content == expected:
            return record
    return None


def _select_stale_tunnel_record(
    records: tuple[CloudflareDnsRecord, ...],
) -> CloudflareDnsRecord | None:
    """Any single record still wearing a proxy-era shape: the tunnel CNAMEs
    (any tunnel — the wizard's or a predecessor's, both are the era's) or a
    proxied A of ours pending the grey flip."""
    if len(records) != 1:
        return None
    record = records[0]
    if record.record_type == "CNAME" and record.content.lower().endswith(
        _CLOUDFLARE_TUNNEL_CNAME_SUFFIX
    ):
        return record
    if record.record_type == "A" and record.proxied:
        return record
    return None


def _select_owned_record(
    records: tuple[CloudflareDnsRecord, ...], owned: OwnedResource | None
) -> CloudflareDnsRecord | None:
    if owned is None:
        return None
    return next((record for record in records if record.record_id == owned.resource_id), None)


def _looks_like_ipv4(value: str) -> bool:
    parts = value.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if not part.isdigit() or not 0 <= int(part) <= 255:
            return False
    return True


def _prune_stale_dns_records(
    *,
    dry_run: bool,
    zone_id: str,
    desired_keys: set[str],
    ownership_ledger: OwnershipLedger,
    backend: CloudflareBackend,
) -> tuple[str, ...]:
    notes: list[str] = []
    for resource in ownership_ledger.resources:
        if resource.resource_type != DNS_RESOURCE_TYPE:
            continue
        prefix = f"zone:{zone_id}:"
        if not resource.scope.startswith(prefix):
            continue
        key = resource.scope.removeprefix(prefix)
        if key in desired_keys:
            continue
        # A ":TXT"-suffixed scope segment carries the record type (B6 mail
        # trio); the bare form is the A record.
        hostname = key.partition(":")[0]
        # List by name but match by the LEDGER'S RECORD ID: a retargeted record
        # (proxy-era CNAME -> direct A) keeps its id while changing type and
        # content, and a type-filtered lookup would miss it.
        records = backend.list_dns_records(
            zone_id,
            hostname=hostname,
            record_type=None,
            content=None,
        )
        matching = next(
            (record for record in records if record.record_id == resource.resource_id),
            None,
        )
        if matching is None:
            notes.append(
                f"DNS record for '{hostname}' left the zone; dropped its ledger entry."
            )
            continue
        if dry_run:
            notes.append(f"Would delete stale DNS record for '{hostname}'.")
            continue
        # Only delete shapes the wizard writes (grey/any-content A, a tunnel
        # CNAME still standing from the proxy era, or one of its own mail TXT
        # policies); an operator who repurposed the name keeps their record.
        if matching.record_type == "CNAME" and not matching.content.lower().endswith(
            _CLOUDFLARE_TUNNEL_CNAME_SUFFIX
        ):
            notes.append(
                f"DNS record for '{hostname}' no longer points at a tunnel; left in place."
            )
            continue
        if matching.record_type == "TXT":
            wizard_txt = matching.content == DMARC_TXT_CONTENT or matching.content.startswith(
                "v=spf1 ip4:"
            )
            if not wizard_txt:
                notes.append(
                    f"TXT record for '{hostname}' is no longer a wizard policy record; "
                    "left in place."
                )
                continue
        elif matching.record_type != "A" and matching.record_type != "CNAME":
            notes.append(
                f"DNS record for '{hostname}' is no longer a wizard record type; left in place."
            )
            continue
        backend.delete_dns_record(zone_id, record_id=matching.record_id)
        notes.append(f"Deleted stale DNS record for '{hostname}'.")
    return tuple(notes)



def _degradable_dns_conflict_hostnames(desired_state: DesiredState) -> set[str]:
    if "coder" not in desired_state.enabled_packs:
        return set()
    degradable_hostnames: set[str] = set()
    wildcard_hostname = desired_state.hostnames.get("coder-wildcard")
    if wildcard_hostname is not None:
        degradable_hostnames.add(wildcard_hostname)
    return degradable_hostnames


def _derive_outcome(dns_actions: set[str], *, retired: bool) -> str:
    if retired or "create" in dns_actions or "update_existing" in dns_actions:
        return "applied"
    return "already_present"


# -- Access (teardown-only since ADR 0029) ------------------------------------


def reconcile_cloudflare_access(
    *,
    dry_run: bool,
    raw_env: RawEnvInput,
    desired_state: DesiredState,
    ownership_ledger: OwnershipLedger,
    backend: CloudflareBackend,
    state_dir: Any | None = None,  # seam kept for the engine call site
) -> AccessPhase:
    """The Access OTP lane is retired; this phase is now pure teardown.

    ADR 0029 drops the Access dependency entirely — identity is Casdoor's
    (ADR 0020) and the cage is the perimeter. The phase keeps a heartbeat so
    mid-cutover boxes shed their ledger-owned apps, policies, and the OTP
    provider, and so stale gates the ledger never learned about (operator-made
    or predecessor-owned, box-measured) come off wizard-published hostnames.
    Converged boxes pay nothing: with no owned rows and no account-scope
    token, the sweep reports skipped without a single Access call.
    """
    credentials = _resolve_credentials(raw_env, desired_state, backend)
    _ = state_dir
    owned_rows = [
        resource
        for resource in ownership_ledger.resources
        if resource.resource_type in _ACCESS_RESOURCE_TYPES
    ]

    teardown_notes: list[str] = []
    account_scope_ok = True
    if owned_rows:
        try:
            backend.validate_account_access(credentials.account_id)
        except CloudflareError:
            account_scope_ok = False
    if owned_rows and not account_scope_ok:
        # A zone-scoped token (the ADR 0029 shape) cannot reach the Access API,
        # and the rows must not be dropped while the resources may still exist.
        return AccessPhase(
            result=AccessResult(
                outcome="skipped",
                account_id=credentials.account_id,
                otp_provider=None,
                applications=(),
                policies=(),
                notes=(
                    "Wizard-owned Cloudflare Access rows exist but the token has no account "
                    "scope; retire them with an account-scoped token (or from the dashboard) "
                    "— nothing was deleted.",
                ),
            ),
            provider_resource_id=None,
            application_resource_ids={},
            policy_resource_ids={},
        )

    litellm_admin_hostname = resolve_litellm_admin_hostname(
        raw_env=raw_env, desired_state=desired_state
    )
    # The stale-app sweep runs only while any trace of the OTP era remains:
    # a ledger row or OTP emails in the desired state. Once both are gone the
    # Access API is never called again — converged boxes (and zone-scoped
    # tokens, ADR 0029) pay zero Access traffic.
    if owned_rows or desired_state.cloudflare_access_otp_emails:
        hostnames = [
            hostname
            for key, hostname in _public_hostnames(
                desired_state, litellm_admin_hostname=litellm_admin_hostname
            ).items()
            if not hostname.startswith("*.")
        ]
        if litellm_admin_hostname is not None and litellm_admin_hostname not in hostnames:
            hostnames.append(litellm_admin_hostname)

        try:
            for hostname in sorted(set(hostnames)):
                teardown_notes.extend(
                    _teardown_owned_gate(
                        dry_run=dry_run,
                        account_id=credentials.account_id,
                        hostname=hostname,
                        ownership_ledger=ownership_ledger,
                        backend=backend,
                        cause="ADR 0029 retires the Access OTP lane; identity is Casdoor's (ADR 0020)",
                    )
                )
            teardown_notes.extend(
                _teardown_owned_access_provider(
                    dry_run=dry_run,
                    account_id=credentials.account_id,
                    ownership_ledger=ownership_ledger,
                    backend=backend,
                )
            )
        except CloudflareError:
            if not owned_rows:
                # Nothing owned: a no-account-scope token simply means the lane is
                # already gone. Converged posture, zero API noise.
                teardown_notes = []
            else:
                raise

    outcome = "skipped" if not teardown_notes else ("plan_only" if dry_run else "applied")
    notes = list(teardown_notes) or [
        "Cloudflare Access is retired (ADR 0029): no wizard-owned gates remain.",
    ]
    return AccessPhase(
        result=AccessResult(
            outcome=outcome,
            account_id=credentials.account_id,
            otp_provider=None,
            applications=(),
            policies=(),
            notes=tuple(notes),
        ),
        provider_resource_id=None,
        application_resource_ids={},
        policy_resource_ids={},
    )


def _teardown_owned_gate(
    *,
    dry_run: bool,
    account_id: str,
    hostname: str,
    ownership_ledger: OwnershipLedger,
    backend: CloudflareBackend,
    cause: str,
) -> tuple[str, ...]:
    """Delete one hostname's Access app/policy, ledger-owned or stale.

    With nothing owned, an Access app merely PRESENT on the domain (operator-
    made or predecessor — box-measured: a real gate with zero ledger entries)
    is still a stale wall in front of the service. The hostname is
    wizard-published, so the directive reaches it: delete the app; Cloudflare
    cascades its policies.
    """

    app_entry = _find_owned_access_resource(
        ownership_ledger,
        resource_type=ACCESS_APPLICATION_RESOURCE_TYPE,
        scope=_access_application_scope(account_id, hostname),
    )
    policy_entry = _find_owned_access_resource(
        ownership_ledger,
        resource_type=ACCESS_POLICY_RESOURCE_TYPE,
        scope=_access_policy_scope(account_id, hostname),
    )
    if app_entry is None and policy_entry is None:
        app = backend.find_access_application_by_domain(account_id, hostname)
        if app is None:
            return ()
        if dry_run:
            return (
                f"Cloudflare Access over '{hostname}' would come out: the app is not "
                f"wizard-owned, but {cause}.",
            )
        backend.delete_access_application(account_id, app.app_id)
        return (
            f"Removed the Cloudflare Access application over '{hostname}': not "
            f"wizard-owned, but {cause}.",
        )
    if dry_run:
        return (f"Cloudflare Access over '{hostname}' would come out: {cause}.",)
    if policy_entry is not None and app_entry is not None:
        backend.delete_access_policy(
            account_id, app_entry.resource_id, policy_entry.resource_id
        )
    if app_entry is not None:
        backend.delete_access_application(account_id, app_entry.resource_id)
    return (
        f"Removed the wizard-owned Cloudflare Access policy over '{hostname}'.",
        f"Removed the wizard-owned Cloudflare Access application over '{hostname}': "
        f"{cause}.",
    )


def _teardown_owned_access_provider(
    *,
    dry_run: bool,
    account_id: str,
    ownership_ledger: OwnershipLedger,
    backend: CloudflareBackend,
) -> tuple[str, ...]:
    """Drop the wizard-owned OTP provider (the built-in unnamed one is not
    ours and was never touched)."""

    entry = _find_owned_access_resource(
        ownership_ledger,
        resource_type=ACCESS_OTP_PROVIDER_RESOURCE_TYPE,
        scope=_access_provider_scope(account_id),
    )
    if entry is None:
        return ()
    if dry_run:
        return (
            "The wizard-owned Cloudflare Access OTP provider would come out: the Access "
            "lane is retired (ADR 0029).",
        )
    backend.delete_access_identity_provider(account_id, entry.resource_id)
    return (
        "Removed the wizard-owned Cloudflare Access OTP provider: the Access lane is "
        "retired (ADR 0029).",
    )


def build_access_ledger(
    *,
    existing_ledger: OwnershipLedger,
    account_id: str,
    provider_resource_id: str | None,
    application_resource_ids: dict[str, str],
    policy_resource_ids: dict[str, str],
) -> OwnershipLedger:
    """The Access ledger is a purge now: every Access-typed row leaves with
    the lane. The account/id parameters ride for call-shape compatibility and
    the retire sweep's audit trail."""
    _ = account_id, provider_resource_id, application_resource_ids, policy_resource_ids
    resources = [
        resource
        for resource in existing_ledger.resources
        if resource.resource_type not in _ACCESS_RESOURCE_TYPES
    ]
    return OwnershipLedger(
        format_version=existing_ledger.format_version, resources=tuple(resources)
    )


# -- shared helpers ------------------------------------------------------------


def _resolve_credentials(
    raw_env: RawEnvInput, desired_state: DesiredState, backend: CloudflareBackend
) -> CloudflareCredentials:
    values = raw_env.values
    account_id = (values.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    zone_id = (values.get("CLOUDFLARE_ZONE_ID") or "").strip()
    zone_error = CloudflareError(
        "Cloudflare could not find a matching zone for the root domain. "
        "Use the root domain managed in Cloudflare or provide an explicit Zone ID."
    )
    if not account_id:
        # ADR 0029 hygiene: the account id rides inside the zone payload, so a
        # zone-scoped token plus the root domain resolves the whole pair. An
        # explicit CLOUDFLARE_ACCOUNT_ID stays honored as the cross-account
        # disambiguator it was ever meant to be.
        if zone_id:
            account_id = backend.resolve_account_id_for_zone(zone_id)
        else:
            resolved = backend.resolve_zone_with_account(desired_state.root_domain)
            if resolved is None:
                raise zone_error
            zone_id, account_id = resolved
    elif not zone_id:
        resolved_zone = backend.resolve_zone_id(account_id, desired_state.root_domain)
        if resolved_zone is None:
            raise zone_error
        zone_id = resolved_zone
    return CloudflareCredentials(account_id=account_id, zone_id=zone_id)


def resolve_litellm_admin_hostname(*, raw_env: RawEnvInput, desired_state: DesiredState) -> str | None:
    if desired_state.shared_core.litellm is None:
        return None
    return _shared_service_admin_hostname(raw_env=raw_env, desired_state=desired_state)


def _shared_service_admin_hostname(*, raw_env: RawEnvInput, desired_state: DesiredState) -> str:
    subdomain = (
        raw_env.values.get(_LITELLM_ADMIN_SUBDOMAIN_ENV_KEY, _LITELLM_ADMIN_DEFAULT_SUBDOMAIN)
        .strip()
        .lower()
    )
    if not subdomain:
        subdomain = _LITELLM_ADMIN_DEFAULT_SUBDOMAIN
    if _DNS_LABEL_PATTERN.fullmatch(subdomain) is None:
        raise CloudflareError(
            f"{_LITELLM_ADMIN_SUBDOMAIN_ENV_KEY} must be a single DNS label containing only lowercase letters, digits, or hyphens."
        )
    hostname = f"{subdomain}.{desired_state.root_domain}"
    if hostname in set(desired_state.hostnames.values()):
        raise CloudflareError(
            f"LiteLLM admin hostname '{hostname}' collides with an existing desired hostname. Choose a different {_LITELLM_ADMIN_SUBDOMAIN_ENV_KEY}."
        )
    return hostname


def _public_hostnames(
    desired_state: DesiredState, *, litellm_admin_hostname: str | None = None
) -> dict[str, str]:
    hostnames = {
        key: hostname
        for key, hostname in desired_state.hostnames.items()
        if key not in _NON_PUBLIC_HOSTNAME_KEYS
    }
    if litellm_admin_hostname is not None:
        hostnames[_LITELLM_ADMIN_ACCESS_KEY] = litellm_admin_hostname
    if desired_state.shared_core.casdoor is not None:
        casdoor_hostname = desired_state.shared_core.casdoor.hostname
        clash = next(
            (key for key, value in hostnames.items() if value == casdoor_hostname), None
        )
        if clash is not None:
            raise CloudflareError(
                "Casdoor hostname "
                f"'{casdoor_hostname}' collides with the '{clash}' hostname. "
                "Choose a different CASDOOR_SUBDOMAIN."
            )
        hostnames[_CASDOOR_ACCESS_KEY] = casdoor_hostname
    return hostnames


def _find_owned_dns_record(
    ownership_ledger: OwnershipLedger, zone_id: str, hostname: str
) -> OwnedResource | None:
    matches = [
        resource
        for resource in ownership_ledger.resources
        if resource.resource_type == DNS_RESOURCE_TYPE
        and resource.scope == _dns_scope(zone_id, hostname)
    ]
    if len(matches) > 1:
        raise CloudflareError(
            f"Ownership ledger contains multiple Cloudflare DNS records for '{hostname}'."
        )
    return matches[0] if matches else None


def _find_owned_access_resource(
    ownership_ledger: OwnershipLedger, *, resource_type: str, scope: str
) -> OwnedResource | None:
    matches = [
        resource
        for resource in ownership_ledger.resources
        if resource.resource_type == resource_type and resource.scope == scope
    ]
    if len(matches) > 1:
        raise CloudflareError(
            f"Ownership ledger contains multiple Cloudflare Access resources for scope '{scope}'."
        )
    return matches[0] if matches else None


def _dns_scope(zone_id: str, hostname: str) -> str:
    return f"zone:{zone_id}:{hostname}"


def _access_provider_scope(account_id: str) -> str:
    return f"account:{account_id}:access-otp-provider"


def _access_application_scope(account_id: str, hostname: str) -> str:
    return f"account:{account_id}:access-app:{hostname.lower()}"


def _access_policy_scope(account_id: str, hostname: str) -> str:
    return f"account:{account_id}:access-policy:{hostname.lower()}"


def _require_env_value(values: dict[str, str], key: str) -> str:
    value = values.get(key)
    if value is None or value == "":
        raise StateValidationError(f"Missing required env key '{key}'.")
    return value
