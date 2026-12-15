"""Cloudflare backend protocol and default API-backed implementation."""

from __future__ import annotations

import json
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
class CloudflareDnsRecord:
    record_id: str
    name: str
    record_type: str
    content: str
    proxied: bool




@dataclass(frozen=True)
class CloudflareAccessApplication:
    app_id: str
    name: str
    domain: str
    app_type: str
    allowed_identity_provider_ids: tuple[str, ...]

class CloudflareBackend(Protocol):
    def validate_account_access(self, account_id: str) -> None: ...

    def resolve_zone_id(self, account_id: str, zone_name: str) -> str | None: ...

    def resolve_zone_with_account(self, zone_name: str) -> tuple[str, str] | None: ...

    def resolve_account_id_for_zone(self, zone_id: str) -> str: ...

    def validate_zone_access(self, zone_id: str) -> None: ...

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

    def find_access_application_by_domain(
        self, account_id: str, domain: str
    ) -> CloudflareAccessApplication | None: ...

    def delete_access_application(self, account_id: str, app_id: str) -> None: ...

    def delete_access_policy(self, account_id: str, app_id: str, policy_id: str) -> None: ...

    def delete_access_identity_provider(self, account_id: str, provider_id: str) -> None: ...

_MOCK_ACCOUNT_ID = "account-123"  # fixture-shaped; matches the suite's account convention


def _zone_account_id(zone: dict[str, Any]) -> str:
    account = zone.get("account")
    account_id = account.get("id") if isinstance(account, dict) else None
    if not isinstance(account_id, str) or account_id == "":
        raise CloudflareError("Cloudflare zone payload is missing its account id.")
    return account_id


class CloudflareApiBackend:
    """Default Cloudflare backend using live API calls or env-driven fixtures."""

    def __init__(self, raw_env: RawEnvInput) -> None:
        values = raw_env.values
        self._token = _require_env_value(values, "CLOUDFLARE_API_TOKEN")
        self._mock_account_ok = _optional_bool(values, "CLOUDFLARE_MOCK_ACCOUNT_OK")
        self._mock_zone_ok = _optional_bool(values, "CLOUDFLARE_MOCK_ZONE_OK")
        # ADR 0029 B6: the mock zone is direct-era only — the tunnel-era
        # CLOUDFLARE_TUNNEL_NAME / CLOUDFLARE_MOCK_EXISTING_TUNNEL_ID fixtures
        # are retired (CLOUDFLARE_MOCK_EXISTING_* keeps prefix-level live-run
        # protection via the mock-contamination guard in cli).
        self._mock_vps_host = values.get("VPS_HOST", "203.0.113.9")
        self._mock_existing_hostnames = {
            item.strip().lower()
            for item in values.get("CLOUDFLARE_MOCK_EXISTING_HOSTNAMES", "").split(",")
            if item.strip() != ""
        }
        self._mock_access_app_ids: dict[str, str] = {}
        self._mock_access_policies: dict[str, Any] = {}
        self._mock_deleted_dns_hostnames: set[str] = set()

    def validate_account_access(self, account_id: str) -> None:
        if self._mock_account_ok is not None:
            if not self._mock_account_ok:
                msg = (
                    "Cloudflare token cannot access the configured account (the legacy "
                    "tunnel/Access teardown lane needs account scope)."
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

    def resolve_zone_with_account(self, zone_name: str) -> tuple[str, str] | None:
        """(zone_id, account_id) for the exact zone name, no account filter.

        The account id rides inside the zone payload (box-measured 2026-12-15:
        ``GET /zones?name=`` returns ``account.id`` even for a zone-scoped API
        token, which cannot list ``/accounts`` at all), so an explicit
        CLOUDFLARE_ACCOUNT_ID is an optional disambiguator, not a requirement.
        A name match across several accounts raises instead of guessing.
        """
        if self._mock_zone_ok is not None:
            if not self._mock_zone_ok:
                return None
            return _mock_zone_id(zone_name), _MOCK_ACCOUNT_ID
        payload = self._request_json(
            method="GET",
            path="/zones",
            params={"name": zone_name, "per_page": "100"},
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
                "Cloudflare returned multiple zones named the requested root domain across "
                "accounts; set CLOUDFLARE_ACCOUNT_ID to select one."
            )
        zone = exact_matches[0]
        zone_id = zone.get("id")
        if not isinstance(zone_id, str) or zone_id == "":
            raise CloudflareError("Cloudflare zone payload is missing a valid id.")
        return zone_id, _zone_account_id(zone)

    def resolve_account_id_for_zone(self, zone_id: str) -> str:
        if self._mock_zone_ok is not None:
            return _MOCK_ACCOUNT_ID
        payload = self._request_json(method="GET", path=f"/zones/{zone_id}")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise CloudflareError("Cloudflare returned an invalid zone payload.")
        return _zone_account_id(result)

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
            # ADR 0029 mock zone shape: wizard hostnames exist as unproxied
            # grey A records on VPS_HOST — the steady state the direct planner
            # must be able to converge against in tests.
            if record_type == "TXT":
                # B6 mail-policy TXT lane: the steady shape is exactly what
                # the planner wants, so an exact-content query answers with a
                # deterministic TXT row (adopt convergence).
                if content is None:
                    return ()
                return (
                    CloudflareDnsRecord(
                        record_id=f"{_mock_dns_record_id(hostname)}-txt",
                        name=hostname.lower(),
                        record_type="TXT",
                        content=content,
                        proxied=False,
                    ),
                )
            if record_type is not None and record_type != "A":
                return ()
            grey = CloudflareDnsRecord(
                record_id=_mock_dns_record_id(hostname),
                name=hostname.lower(),
                record_type="A",
                content=self._mock_vps_host,
                proxied=False,
            )
            if content is not None and grey.content != content:
                return ()
            return (grey,)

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

def _mock_access_provider_id() -> str:
    return "access-otp-provider"

def _mock_access_app_id(hostname: str) -> str:
    return f"access-app-{hostname.lower().replace('.', '-')}"

def _mock_access_policy_id(app_id: str) -> str:
    return f"access-policy-{app_id}"

def _mock_zone_id(zone_name: str) -> str:
    return f"zone-{zone_name.lower()}"
