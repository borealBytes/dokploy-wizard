"""Cloudflare backend protocol and default API-backed implementation."""

from __future__ import annotations

import base64
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib import error, parse, request

from dokploy_wizard.state import RawEnvInput, StateValidationError

API_BASE_URL = "https://api.cloudflare.com/client/v4"


class CloudflareError(RuntimeError):
    """Raised when Cloudflare credential validation or reconciliation fails."""


# Tunnel-delete retry posture (see delete_tunnel): bounded, linear backoff.
# Box-measured three times on 2026-12-11 (fresh-proof teardowns): Cloudflare
# holds a force-killed replica's connections for ~15 minutes, not the
# seconds pass-4's note assumed — the 6x15s ladder lost twice and the 6x30s
# ladder lost once. Ten attempts on 30s steps caps the in-pass wait near
# 13.6 minutes (sum 30..300s); the ledger-retry pass — proven to converge
# in under two minutes once the connections expire — stays the last resort.
_TUNNEL_DELETE_ATTEMPTS = 10
_TUNNEL_DELETE_BACKOFF_SECONDS = 30.0


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _is_active_connections_error(text: str) -> bool:
    """Cloudflare's 1022: the tunnel still reports live cloudflared connections."""
    normalized = text.replace(" ", "")
    return '"code":1022' in normalized or "activeconnections" in normalized.lower()


@dataclass(frozen=True)
class CloudflareTunnel:
    tunnel_id: str
    name: str


@dataclass(frozen=True)
class CloudflareDnsRecord:
    record_id: str
    name: str
    record_type: str
    content: str
    proxied: bool


@dataclass(frozen=True)
class CloudflareCertificatePack:
    pack_id: str
    pack_type: str
    status: str
    hosts: tuple[str, ...]


@dataclass(frozen=True)
class CloudflareAccessIdentityProvider:
    provider_id: str
    name: str
    provider_type: str


@dataclass(frozen=True)
class CloudflareAccessApplication:
    app_id: str
    name: str
    domain: str
    app_type: str
    allowed_identity_provider_ids: tuple[str, ...]


@dataclass(frozen=True)
class CloudflareAccessPolicy:
    policy_id: str
    app_id: str
    name: str
    decision: str
    emails: tuple[str, ...]


class CloudflareBackend(Protocol):
    def validate_account_access(self, account_id: str) -> None: ...

    def resolve_zone_id(self, account_id: str, zone_name: str) -> str | None: ...

    def validate_zone_access(self, zone_id: str) -> None: ...

    def get_tunnel(self, account_id: str, tunnel_id: str) -> CloudflareTunnel | None: ...

    def find_tunnel_by_name(self, account_id: str, tunnel_name: str) -> CloudflareTunnel | None: ...

    def create_tunnel(self, account_id: str, tunnel_name: str) -> CloudflareTunnel: ...

    def get_tunnel_token(self, account_id: str, tunnel_id: str) -> str: ...

    def get_tunnel_configuration(
        self, account_id: str, tunnel_id: str
    ) -> tuple[dict[str, object], ...]: ...

    def update_tunnel_configuration(
        self, account_id: str, tunnel_id: str, ingress: tuple[dict[str, object], ...]
    ) -> None: ...

    def delete_tunnel(self, account_id: str, tunnel_id: str) -> None: ...

    def list_dns_records(
        self,
        zone_id: str,
        *,
        hostname: str,
        record_type: str | None,
        content: str | None,
    ) -> tuple[CloudflareDnsRecord, ...]: ...

    def create_dns_record(
        self,
        zone_id: str,
        *,
        hostname: str,
        content: str,
        proxied: bool,
        record_type: str = "CNAME",
    ) -> CloudflareDnsRecord: ...

    def update_dns_record(
        self,
        zone_id: str,
        *,
        record_id: str,
        hostname: str,
        content: str,
        proxied: bool,
        record_type: str = "CNAME",
    ) -> CloudflareDnsRecord: ...

    def delete_dns_record(self, zone_id: str, *, record_id: str) -> None: ...

    def list_certificate_packs(self, zone_id: str) -> tuple[CloudflareCertificatePack, ...]: ...

    def order_advanced_certificate_pack(
        self, zone_id: str, *, hosts: tuple[str, ...]
    ) -> CloudflareCertificatePack: ...

    def get_access_identity_provider(
        self, account_id: str, provider_id: str
    ) -> CloudflareAccessIdentityProvider | None: ...

    def find_access_identity_provider_by_name(
        self, account_id: str, name: str
    ) -> CloudflareAccessIdentityProvider | None: ...

    def create_access_identity_provider(
        self, account_id: str, name: str
    ) -> CloudflareAccessIdentityProvider: ...

    def get_access_application(
        self, account_id: str, app_id: str
    ) -> CloudflareAccessApplication | None: ...

    def find_access_application_by_domain(
        self, account_id: str, domain: str
    ) -> CloudflareAccessApplication | None: ...

    def create_access_application(
        self,
        account_id: str,
        *,
        name: str,
        domain: str,
        allowed_identity_provider_ids: tuple[str, ...],
    ) -> CloudflareAccessApplication: ...

    def get_access_policy(
        self, account_id: str, app_id: str, policy_id: str
    ) -> CloudflareAccessPolicy | None: ...

    def find_access_policy_by_name(
        self, account_id: str, app_id: str, name: str
    ) -> CloudflareAccessPolicy | None: ...

    def create_access_policy(
        self,
        account_id: str,
        *,
        app_id: str,
        name: str,
        emails: tuple[str, ...],
    ) -> CloudflareAccessPolicy: ...

    def delete_access_application(self, account_id: str, app_id: str) -> None: ...

    def delete_access_policy(self, account_id: str, app_id: str, policy_id: str) -> None: ...

    def delete_access_identity_provider(self, account_id: str, provider_id: str) -> None: ...


class CloudflareApiBackend:
    """Default Cloudflare backend using live API calls or env-driven fixtures."""

    def __init__(self, raw_env: RawEnvInput) -> None:
        values = raw_env.values
        self._token = _require_env_value(values, "CLOUDFLARE_API_TOKEN")
        self._mock_tunnel_name = values.get("CLOUDFLARE_TUNNEL_NAME", "mock-tunnel")
        self._mock_account_ok = _optional_bool(values, "CLOUDFLARE_MOCK_ACCOUNT_OK")
        self._mock_zone_ok = _optional_bool(values, "CLOUDFLARE_MOCK_ZONE_OK")
        self._mock_existing_tunnel_id = values.get("CLOUDFLARE_MOCK_EXISTING_TUNNEL_ID")
        self._mock_existing_hostnames = {
            item.strip().lower()
            for item in values.get("CLOUDFLARE_MOCK_EXISTING_HOSTNAMES", "").split(",")
            if item.strip() != ""
        }
        self._mock_access_app_ids: dict[str, str] = {}
        self._mock_access_policies: dict[str, CloudflareAccessPolicy] = {}
        self._mock_deleted_dns_hostnames: set[str] = set()

    def validate_account_access(self, account_id: str) -> None:
        if self._mock_account_ok is not None:
            if not self._mock_account_ok:
                msg = (
                    "Cloudflare token cannot access the configured account for Cloudflare Tunnel "
                    "Read/Edit operations."
                )
                raise CloudflareError(msg)
            return
        self._request_json(
            method="GET",
            path=f"/accounts/{account_id}/cfd_tunnel",
            params={"is_deleted": "false", "per_page": "1"},
        )

    def validate_zone_access(self, zone_id: str) -> None:
        if self._mock_zone_ok is not None:
            if not self._mock_zone_ok:
                msg = (
                    "Cloudflare token cannot access the configured zone for DNS Read/Edit "
                    "operations."
                )
                raise CloudflareError(msg)
            return
        self.list_dns_records(
            zone_id, hostname="validation.invalid", record_type="CNAME", content=None
        )

    def resolve_zone_id(self, account_id: str, zone_name: str) -> str | None:
        if self._mock_zone_ok is not None:
            return _mock_zone_id(zone_name)

        payload = self._request_json(
            method="GET",
            path="/zones",
            params={"name": zone_name, "account.id": account_id, "per_page": "100"},
        )
        zones = payload.get("result")
        if not isinstance(zones, list):
            raise CloudflareError("Cloudflare returned an invalid zone list response.")
        exact_matches = [
            item for item in zones if isinstance(item, dict) and item.get("name") == zone_name
        ]
        if not exact_matches:
            return None
        if len(exact_matches) > 1:
            raise CloudflareError(
                "Cloudflare returned multiple matching zones for the requested root domain."
            )
        zone_id = exact_matches[0].get("id")
        if not isinstance(zone_id, str) or zone_id == "":
            raise CloudflareError("Cloudflare zone payload is missing a valid id.")
        return zone_id

    def get_tunnel(self, account_id: str, tunnel_id: str) -> CloudflareTunnel | None:
        if self._mock_account_ok is not None:
            expected_tunnel_id = self._mock_existing_tunnel_id or _mock_tunnel_id(
                self._mock_tunnel_name
            )
            if expected_tunnel_id == tunnel_id:
                return CloudflareTunnel(tunnel_id=tunnel_id, name=self._mock_tunnel_name)
            return None

        try:
            payload = self._request_json(
                method="GET",
                path=f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}",
            )
        except CloudflareError as error_value:
            if "HTTP 404" in str(error_value):
                return None
            raise
        return _parse_tunnel(payload)

    def find_tunnel_by_name(self, account_id: str, tunnel_name: str) -> CloudflareTunnel | None:
        if self._mock_account_ok is not None:
            if self._mock_existing_tunnel_id is None:
                return None
            return CloudflareTunnel(tunnel_id=self._mock_existing_tunnel_id, name=tunnel_name)

        payload = self._request_json(
            method="GET",
            path=f"/accounts/{account_id}/cfd_tunnel",
            params={"is_deleted": "false", "per_page": "100"},
        )
        tunnels = payload.get("result")
        if not isinstance(tunnels, list):
            raise CloudflareError("Cloudflare returned an invalid tunnel list response.")
        for item in tunnels:
            if isinstance(item, dict) and item.get("name") == tunnel_name:
                return _parse_tunnel(item)
        return None

    def create_tunnel(self, account_id: str, tunnel_name: str) -> CloudflareTunnel:
        if self._mock_account_ok is not None:
            tunnel_id = self._mock_existing_tunnel_id or _mock_tunnel_id(tunnel_name)
            return CloudflareTunnel(tunnel_id=tunnel_id, name=tunnel_name)

        payload = self._request_json(
            method="POST",
            path=f"/accounts/{account_id}/cfd_tunnel",
            body={
                "config_src": "cloudflare",
                "name": tunnel_name,
                "tunnel_secret": base64.b64encode(secrets.token_bytes(32)).decode("ascii"),
            },
        )
        return _parse_tunnel(payload)

    def get_tunnel_token(self, account_id: str, tunnel_id: str) -> str:
        if self._mock_account_ok is not None:
            return f"mock-token-{tunnel_id}"

        payload = self._request_json(
            method="GET",
            path=f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/token",
        )
        result = payload.get("result")
        if not isinstance(result, str) or result == "":
            raise CloudflareError("Cloudflare returned an invalid tunnel token response.")
        return result

    def get_tunnel_configuration(
        self, account_id: str, tunnel_id: str
    ) -> tuple[dict[str, object], ...]:
        if self._mock_account_ok is not None:
            return ()
        payload = self._request_json(
            method="GET",
            path=f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations",
        )
        result = payload.get("result")
        if not isinstance(result, dict):
            raise CloudflareError(
                "Cloudflare tunnel configuration response must include a result object."
            )
        config = result.get("config")
        if not isinstance(config, dict):
            raise CloudflareError(
                "Cloudflare tunnel configuration response must include a config object."
            )
        ingress = config.get("ingress")
        if not isinstance(ingress, list):
            raise CloudflareError(
                "Cloudflare tunnel configuration response must include an ingress list."
            )
        return tuple(item for item in ingress if isinstance(item, dict))

    def update_tunnel_configuration(
        self, account_id: str, tunnel_id: str, ingress: tuple[dict[str, object], ...]
    ) -> None:
        if self._mock_account_ok is not None:
            return
        self._request_json(
            method="PUT",
            path=f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations",
            body={"config": {"ingress": list(ingress)}},
        )

    def list_dns_records(
        self,
        zone_id: str,
        *,
        hostname: str,
        record_type: str | None,
        content: str | None,
    ) -> tuple[CloudflareDnsRecord, ...]:
        if self._mock_zone_ok is not None:
            if hostname.lower() in self._mock_deleted_dns_hostnames:
                return ()
            if hostname.lower() not in self._mock_existing_hostnames and content is None:
                return ()
            target = content or (
                f"{self._mock_existing_tunnel_id or _mock_tunnel_id(self._mock_tunnel_name)}"
                ".cfargotunnel.com"
            )
            resolved_record_type = record_type or "CNAME"
            return (
                CloudflareDnsRecord(
                    record_id=_mock_dns_record_id(hostname),
                    name=hostname.lower(),
                    record_type=resolved_record_type,
                    content=target,
                    proxied=True,
                ),
            )

        params = {"name.exact": hostname, "per_page": "100"}
        if record_type is not None:
            params["type"] = record_type
        if content is not None:
            params["content.exact"] = content
        payload = self._request_json(
            method="GET",
            path=f"/zones/{zone_id}/dns_records",
            params=params,
        )
        records_payload = payload.get("result")
        if not isinstance(records_payload, list):
            raise CloudflareError("Cloudflare returned an invalid DNS list response.")
        records: list[CloudflareDnsRecord] = []
        for item in records_payload:
            if not isinstance(item, dict):
                raise CloudflareError("Cloudflare returned a malformed DNS record entry.")
            records.append(_parse_dns_record(item))
        return tuple(records)

    def create_dns_record(
        self,
        zone_id: str,
        *,
        hostname: str,
        content: str,
        proxied: bool,
        record_type: str = "CNAME",
    ) -> CloudflareDnsRecord:
        if self._mock_zone_ok is not None:
            return CloudflareDnsRecord(
                record_id=_mock_dns_record_id(hostname),
                name=hostname.lower(),
                record_type=record_type,
                content=content,
                proxied=proxied,
            )

        payload = self._request_json(
            method="POST",
            path=f"/zones/{zone_id}/dns_records",
            body={
                "content": content,
                "name": hostname,
                "proxied": proxied,
                "type": record_type,
            },
        )
        return _parse_dns_record(payload)

    def update_dns_record(
        self,
        zone_id: str,
        *,
        record_id: str,
        hostname: str,
        content: str,
        proxied: bool,
        record_type: str = "CNAME",
    ) -> CloudflareDnsRecord:
        if self._mock_zone_ok is not None:
            return CloudflareDnsRecord(
                record_id=record_id,
                name=hostname.lower(),
                record_type=record_type,
                content=content,
                proxied=proxied,
            )

        payload = self._request_json(
            method="PATCH",
            path=f"/zones/{zone_id}/dns_records/{record_id}",
            body={
                "content": content,
                "name": hostname,
                "proxied": proxied,
                "type": record_type,
            },
        )
        return _parse_dns_record(payload)

    def delete_dns_record(self, zone_id: str, *, record_id: str) -> None:
        if self._mock_zone_ok is not None:
            for hostname in sorted(self._mock_existing_hostnames):
                if _mock_dns_record_id(hostname) == record_id:
                    self._mock_existing_hostnames.discard(hostname)
                    self._mock_deleted_dns_hostnames.add(hostname)
                    return
            self._mock_deleted_dns_hostnames.add(record_id)
            return
        try:
            self._request_json(
                method="DELETE",
                path=f"/zones/{zone_id}/dns_records/{record_id}",
            )
        except CloudflareError as error_value:
            if "HTTP 404" in str(error_value):
                # Already gone upstream; the prune pass must converge, not fail.
                return
            raise

    def list_certificate_packs(self, zone_id: str) -> tuple[CloudflareCertificatePack, ...]:
        if self._mock_zone_ok is not None:
            return ()

        payload = self._request_json(
            method="GET",
            path=f"/zones/{zone_id}/ssl/certificate_packs",
            params={"status": "all"},
        )
        packs_payload = payload.get("result")
        if not isinstance(packs_payload, list):
            raise CloudflareError("Cloudflare returned an invalid certificate pack list.")
        packs: list[CloudflareCertificatePack] = []
        for item in packs_payload:
            if not isinstance(item, dict):
                raise CloudflareError("Cloudflare returned a malformed certificate pack entry.")
            packs.append(_parse_certificate_pack(item))
        return tuple(packs)

    def order_advanced_certificate_pack(
        self, zone_id: str, *, hosts: tuple[str, ...]
    ) -> CloudflareCertificatePack:
        if self._mock_zone_ok is not None:
            return CloudflareCertificatePack(
                pack_id=_mock_certificate_pack_id(hosts[-1]),
                pack_type="advanced",
                status="active",
                hosts=hosts,
            )

        payload = self._request_json(
            method="POST",
            path=f"/zones/{zone_id}/ssl/certificate_packs/order",
            body={
                "certificate_authority": "lets_encrypt",
                "hosts": list(hosts),
                "type": "advanced",
                "validation_method": "txt",
                "validity_days": 14,
            },
        )
        return _parse_certificate_pack(payload)

    def get_access_identity_provider(
        self, account_id: str, provider_id: str
    ) -> CloudflareAccessIdentityProvider | None:
        if self._mock_account_ok is not None:
            expected_id = _mock_access_provider_id()
            if provider_id != expected_id:
                return None
            return CloudflareAccessIdentityProvider(
                provider_id=provider_id,
                name="One-time PIN login",
                provider_type="onetimepin",
            )
        try:
            payload = self._request_json(
                method="GET",
                path=f"/accounts/{account_id}/access/identity_providers/{provider_id}",
            )
        except CloudflareError as error_value:
            if "HTTP 404" in str(error_value):
                return None
            raise
        return _parse_access_identity_provider(payload)

    def find_access_identity_provider_by_name(
        self, account_id: str, name: str
    ) -> CloudflareAccessIdentityProvider | None:
        if self._mock_account_ok is not None:
            return CloudflareAccessIdentityProvider(
                provider_id=_mock_access_provider_id(),
                name=name,
                provider_type="onetimepin",
            )
        payload = self._request_json(
            method="GET",
            path=f"/accounts/{account_id}/access/identity_providers",
        )
        providers = payload.get("result")
        if not isinstance(providers, list):
            raise CloudflareError("Cloudflare returned an invalid Access identity-provider list.")
        unnamed_otp: CloudflareAccessIdentityProvider | None = None
        for item in providers:
            provider = _parse_access_identity_provider(item)
            if provider.provider_type != "onetimepin":
                continue
            if provider.name == name:
                return provider
            if provider.name == "" and unnamed_otp is None:
                unnamed_otp = provider
        # Cloudflare creates one unnamed One-time PIN provider per account and it cannot
        # be deleted, so it is the OTP login method whether or not it carries the name
        # this wizard would have given it. Returning it stops the next step from adding a
        # second OTP provider to the same account.
        return unnamed_otp

    def create_access_identity_provider(
        self, account_id: str, name: str
    ) -> CloudflareAccessIdentityProvider:
        if self._mock_account_ok is not None:
            return CloudflareAccessIdentityProvider(
                provider_id=_mock_access_provider_id(),
                name=name,
                provider_type="onetimepin",
            )
        payload = self._request_json(
            method="POST",
            path=f"/accounts/{account_id}/access/identity_providers",
            body={"name": name, "type": "onetimepin", "config": {}},
        )
        return _parse_access_identity_provider(payload)

    def get_access_application(
        self, account_id: str, app_id: str
    ) -> CloudflareAccessApplication | None:
        if self._mock_account_ok is not None:
            domain = next(
                (host for host, rid in self._mock_access_app_ids.items() if rid == app_id), None
            )
            if domain is None:
                return None
            return CloudflareAccessApplication(
                app_id=app_id,
                name=f"{domain} protected",
                domain=domain,
                app_type="self_hosted",
                allowed_identity_provider_ids=(_mock_access_provider_id(),),
            )
        try:
            payload = self._request_json(
                method="GET",
                path=f"/accounts/{account_id}/access/apps/{app_id}",
            )
        except CloudflareError as error_value:
            if "HTTP 404" in str(error_value):
                return None
            raise
        return _parse_access_application(payload)

    def find_access_application_by_domain(
        self, account_id: str, domain: str
    ) -> CloudflareAccessApplication | None:
        if self._mock_account_ok is not None:
            app_id = self._mock_access_app_ids.get(domain)
            if app_id is None:
                return None
            return CloudflareAccessApplication(
                app_id=app_id,
                name=f"{domain} protected",
                domain=domain,
                app_type="self_hosted",
                allowed_identity_provider_ids=(_mock_access_provider_id(),),
            )
        payload = self._request_json(method="GET", path=f"/accounts/{account_id}/access/apps")
        apps = payload.get("result")
        if not isinstance(apps, list):
            raise CloudflareError("Cloudflare returned an invalid Access application list.")
        for item in apps:
            app = _parse_access_application(item)
            if app.domain == domain and app.app_type == "self_hosted":
                return app
        return None

    def create_access_application(
        self,
        account_id: str,
        *,
        name: str,
        domain: str,
        allowed_identity_provider_ids: tuple[str, ...],
    ) -> CloudflareAccessApplication:
        if self._mock_account_ok is not None:
            app_id = _mock_access_app_id(domain)
            self._mock_access_app_ids[domain] = app_id
            return CloudflareAccessApplication(
                app_id=app_id,
                name=name,
                domain=domain,
                app_type="self_hosted",
                allowed_identity_provider_ids=allowed_identity_provider_ids,
            )
        payload = self._request_json(
            method="POST",
            path=f"/accounts/{account_id}/access/apps",
            body={
                "name": name,
                "domain": domain,
                "type": "self_hosted",
                "allowed_idps": list(allowed_identity_provider_ids),
            },
        )
        return _parse_access_application(payload)

    def get_access_policy(
        self, account_id: str, app_id: str, policy_id: str
    ) -> CloudflareAccessPolicy | None:
        if self._mock_account_ok is not None:
            policy = self._mock_access_policies.get(app_id)
            if policy is None or policy.policy_id != policy_id:
                return None
            return policy
        try:
            payload = self._request_json(
                method="GET",
                path=f"/accounts/{account_id}/access/apps/{app_id}/policies/{policy_id}",
            )
        except CloudflareError as error_value:
            if "HTTP 404" in str(error_value):
                return None
            raise
        return _parse_access_policy(payload, app_id=app_id)

    def find_access_policy_by_name(
        self, account_id: str, app_id: str, name: str
    ) -> CloudflareAccessPolicy | None:
        if self._mock_account_ok is not None:
            policy = self._mock_access_policies.get(app_id)
            if policy is not None and policy.name == name:
                return policy
            return None
        payload = self._request_json(
            method="GET",
            path=f"/accounts/{account_id}/access/apps/{app_id}/policies",
        )
        policies = payload.get("result")
        if not isinstance(policies, list):
            raise CloudflareError("Cloudflare returned an invalid Access policy list.")
        for item in policies:
            policy = _parse_access_policy(item, app_id=app_id)
            if policy.name == name and policy.decision == "allow":
                return policy
        return None

    def create_access_policy(
        self,
        account_id: str,
        *,
        app_id: str,
        name: str,
        emails: tuple[str, ...],
    ) -> CloudflareAccessPolicy:
        if self._mock_account_ok is not None:
            policy = CloudflareAccessPolicy(
                policy_id=_mock_access_policy_id(app_id),
                app_id=app_id,
                name=name,
                decision="allow",
                emails=emails,
            )
            self._mock_access_policies[app_id] = policy
            return policy
        payload = self._request_json(
            method="POST",
            path=f"/accounts/{account_id}/access/apps/{app_id}/policies",
            body={
                "name": name,
                "decision": "allow",
                "include": [{"email": {"email": email}} for email in emails],
            },
        )
        return _parse_access_policy(payload, app_id=app_id)

    def delete_tunnel(self, account_id: str, tunnel_id: str) -> None:
        if self._mock_account_ok is not None:
            return
        # Pass 4 of the from-zero loop measured the race: the uninstall lane
        # deletes the tunnel while the cloudflared container it just removed
        # is still draining its connections, and Cloudflare answers DELETE
        # with 400 + code 1022 ("This tunnel has active connections"). The
        # connections die on their own seconds after the replica stops —
        # which the compose lane already caused — so the delever retries
        # with backoff and only surfaces the error when the connections
        # genuinely refuse to leave.
        for attempt in range(1, _TUNNEL_DELETE_ATTEMPTS + 1):
            try:
                self._request_json(
                    method="DELETE",
                    path=f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}",
                )
                return
            except CloudflareError as error_value:
                text = str(error_value)
                if "HTTP 404" in text:
                    # Already gone upstream; an uninstall pass must converge, not fail.
                    return
                if attempt < _TUNNEL_DELETE_ATTEMPTS and _is_active_connections_error(text):
                    _sleep(_TUNNEL_DELETE_BACKOFF_SECONDS * attempt)
                    continue
                raise

    def delete_access_application(self, account_id: str, app_id: str) -> None:
        if self._mock_account_ok is not None:
            domain = next(
                (host for host, rid in self._mock_access_app_ids.items() if rid == app_id), None
            )
            if domain is not None:
                del self._mock_access_app_ids[domain]
                self._mock_access_policies.pop(app_id, None)
            return
        try:
            self._request_json(
                method="DELETE",
                path=f"/accounts/{account_id}/access/apps/{app_id}",
            )
        except CloudflareError as error_value:
            if "HTTP 404" in str(error_value):
                # Already gone upstream; a disable pass must converge, not fail.
                return
            raise

    def delete_access_policy(self, account_id: str, app_id: str, policy_id: str) -> None:
        if self._mock_account_ok is not None:
            policy = self._mock_access_policies.get(app_id)
            if policy is not None and policy.policy_id == policy_id:
                del self._mock_access_policies[app_id]
            return
        try:
            self._request_json(
                method="DELETE",
                path=f"/accounts/{account_id}/access/apps/{app_id}/policies/{policy_id}",
            )
        except CloudflareError as error_value:
            if "HTTP 404" in str(error_value):
                return
        return

    def delete_access_identity_provider(self, account_id: str, provider_id: str) -> None:
        if self._mock_account_ok is not None:
            return
        try:
            self._request_json(
                method="DELETE",
                path=f"/accounts/{account_id}/access/identity_providers/{provider_id}",
            )
        except CloudflareError as error_value:
            if "HTTP 404" in str(error_value):
                return
            raise
            raise

    def _request_json(
        self,
        *,
        method: str,
        path: str,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        query = f"?{parse.urlencode(params)}" if params else ""
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }
        request_object = request.Request(
            f"{API_BASE_URL}{path}{query}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with request.urlopen(request_object) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except error.HTTPError as exc:
            response_body = exc.read().decode("utf-8", errors="replace").strip()
            msg = f"Cloudflare API request failed with HTTP {exc.code}."
            if response_body:
                msg = f"{msg} {response_body}"
            raise CloudflareError(msg) from exc
        except error.URLError as exc:
            raise CloudflareError(f"Cloudflare API request failed: {exc.reason}") from exc

        if not isinstance(payload, dict):
            raise CloudflareError("Cloudflare API returned a non-object JSON payload.")
        if payload.get("success") is False:
            errors = payload.get("errors")
            if isinstance(errors, list) and errors:
                message = "; ".join(
                    item.get("message", "unknown Cloudflare API error")
                    for item in errors
                    if isinstance(item, dict)
                )
                if message:
                    raise CloudflareError(message)
            raise CloudflareError("Cloudflare API reported an unsuccessful response.")
        return payload


def _parse_tunnel(payload: dict[str, Any]) -> CloudflareTunnel:
    result = payload.get("result", payload)
    if not isinstance(result, dict):
        raise CloudflareError("Cloudflare returned an invalid tunnel payload.")
    tunnel_id = result.get("id")
    name = result.get("name")
    if not isinstance(tunnel_id, str) or tunnel_id == "":
        raise CloudflareError("Cloudflare tunnel payload is missing a valid id.")
    if not isinstance(name, str) or name == "":
        raise CloudflareError("Cloudflare tunnel payload is missing a valid name.")
    return CloudflareTunnel(tunnel_id=tunnel_id, name=name)


def _parse_dns_record(payload: dict[str, Any]) -> CloudflareDnsRecord:
    result = payload.get("result", payload)
    if not isinstance(result, dict):
        raise CloudflareError("Cloudflare returned an invalid DNS record payload.")
    record_id = result.get("id")
    name = result.get("name")
    record_type = result.get("type")
    content = result.get("content")
    proxied = result.get("proxied")
    if not isinstance(record_id, str) or record_id == "":
        raise CloudflareError("Cloudflare DNS payload is missing a valid id.")
    if not isinstance(name, str) or name == "":
        raise CloudflareError("Cloudflare DNS payload is missing a valid name.")
    if not isinstance(record_type, str) or record_type == "":
        raise CloudflareError("Cloudflare DNS payload is missing a valid type.")
    if not isinstance(content, str) or content == "":
        raise CloudflareError("Cloudflare DNS payload is missing valid content.")
    if not isinstance(proxied, bool):
        raise CloudflareError("Cloudflare DNS payload is missing a valid proxied flag.")
    return CloudflareDnsRecord(
        record_id=record_id,
        name=name.lower(),
        record_type=record_type,
        content=content,
        proxied=proxied,
    )


def _parse_certificate_pack(payload: dict[str, Any]) -> CloudflareCertificatePack:
    result = payload.get("result", payload)
    if not isinstance(result, dict):
        raise CloudflareError("Cloudflare returned an invalid certificate pack payload.")
    pack_id = result.get("id")
    pack_type = result.get("type")
    status = result.get("status")
    hosts = result.get("hosts")
    if not isinstance(pack_id, str) or pack_id == "":
        raise CloudflareError("Cloudflare certificate pack payload is missing a valid id.")
    if not isinstance(pack_type, str) or pack_type == "":
        raise CloudflareError("Cloudflare certificate pack payload is missing a valid type.")
    if not isinstance(status, str) or status == "":
        raise CloudflareError("Cloudflare certificate pack payload is missing a valid status.")
    if not isinstance(hosts, list) or not all(isinstance(item, str) and item for item in hosts):
        raise CloudflareError("Cloudflare certificate pack payload is missing valid hosts.")
    return CloudflareCertificatePack(
        pack_id=pack_id,
        pack_type=pack_type,
        status=status,
        hosts=tuple(hosts),
    )


def _parse_access_identity_provider(payload: dict[str, Any]) -> CloudflareAccessIdentityProvider:
    result = payload.get("result", payload)
    if not isinstance(result, dict):
        raise CloudflareError("Cloudflare returned an invalid Access identity-provider payload.")
    provider_id = result.get("id")
    name = result.get("name")
    provider_type = result.get("type")
    if not isinstance(provider_id, str) or provider_id == "":
        raise CloudflareError("Cloudflare Access identity provider payload is missing a valid id.")
    if name is None:
        name = ""
    if not isinstance(name, str):
        # An empty name is not a malformed payload: Cloudflare ships every account with
        # one unnamed One-time PIN provider, and refusing to read it failed the whole
        # Access phase on a real account the wizard had never touched.
        raise CloudflareError(
            "Cloudflare Access identity provider payload is missing a valid name."
        )
    if not isinstance(provider_type, str) or provider_type == "":
        raise CloudflareError(
            "Cloudflare Access identity provider payload is missing a valid type."
        )
    return CloudflareAccessIdentityProvider(
        provider_id=provider_id,
        name=name,
        provider_type=provider_type,
    )


def _parse_access_application(payload: dict[str, Any]) -> CloudflareAccessApplication:
    result = payload.get("result", payload)
    if not isinstance(result, dict):
        raise CloudflareError("Cloudflare returned an invalid Access application payload.")
    app_id = result.get("id")
    name = result.get("name")
    domain = result.get("domain")
    app_type = result.get("type")
    allowed_idps = result.get("allowed_idps", ())
    if not isinstance(app_id, str) or app_id == "":
        raise CloudflareError("Cloudflare Access application payload is missing a valid id.")
    if not isinstance(name, str) or name == "":
        raise CloudflareError("Cloudflare Access application payload is missing a valid name.")
    if not isinstance(domain, str) or domain == "":
        raise CloudflareError("Cloudflare Access application payload is missing a valid domain.")
    if not isinstance(app_type, str) or app_type == "":
        raise CloudflareError("Cloudflare Access application payload is missing a valid type.")
    if not isinstance(allowed_idps, list):
        allowed_idps = []
    return CloudflareAccessApplication(
        app_id=app_id,
        name=name,
        domain=domain,
        app_type=app_type,
        allowed_identity_provider_ids=tuple(
            item for item in allowed_idps if isinstance(item, str) and item != ""
        ),
    )


def _parse_access_policy(
    payload: dict[str, Any], *, app_id: str | None = None
) -> CloudflareAccessPolicy:
    result = payload.get("result", payload)
    if not isinstance(result, dict):
        raise CloudflareError("Cloudflare returned an invalid Access policy payload.")
    policy_id = result.get("id")
    resolved_app_id = result.get("app_id") or result.get("appId") or app_id
    name = result.get("name")
    decision = result.get("decision")
    include = result.get("include", ())
    if not isinstance(policy_id, str) or policy_id == "":
        raise CloudflareError("Cloudflare Access policy payload is missing a valid id.")
    if not isinstance(resolved_app_id, str) or resolved_app_id == "":
        raise CloudflareError("Cloudflare Access policy payload is missing a valid app id.")
    if not isinstance(name, str) or name == "":
        raise CloudflareError("Cloudflare Access policy payload is missing a valid name.")
    if not isinstance(decision, str) or decision == "":
        raise CloudflareError("Cloudflare Access policy payload is missing a valid decision.")
    emails: list[str] = []
    if isinstance(include, list):
        for item in include:
            if not isinstance(item, dict):
                continue
            email_rule = item.get("email")
            if isinstance(email_rule, dict):
                email = email_rule.get("email")
                if isinstance(email, str) and email != "":
                    emails.append(email.lower())
    return CloudflareAccessPolicy(
        policy_id=policy_id,
        app_id=resolved_app_id,
        name=name,
        decision=decision,
        emails=tuple(sorted(set(emails))),
    )


def _optional_bool(values: dict[str, str], key: str) -> bool | None:
    raw_value = values.get(key)
    if raw_value is None:
        return None
    normalized = raw_value.lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise StateValidationError(f"Invalid boolean value for '{key}': {raw_value!r}.")


def _require_env_value(values: dict[str, str], key: str) -> str:
    value = values.get(key)
    if value is None or value == "":
        raise StateValidationError(f"Missing required env key '{key}'.")
    return value


def _mock_dns_record_id(hostname: str) -> str:
    return hostname.lower().replace(".", "-")


def _mock_certificate_pack_id(hostname: str) -> str:
    return f"cert-{hostname.lower().replace('.', '-')}"


def _mock_tunnel_id(tunnel_name: str) -> str:
    return tunnel_name


def _mock_access_provider_id() -> str:
    return "access-otp-provider"


def _mock_access_app_id(hostname: str) -> str:
    return f"access-app-{hostname.lower().replace('.', '-')}"


def _mock_access_policy_id(app_id: str) -> str:
    return f"access-policy-{app_id}"


def _mock_zone_id(zone_name: str) -> str:
    return f"zone-{zone_name.lower()}"
