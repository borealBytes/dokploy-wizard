# 0002. Cloudflare Tunnel is the only public ingress; HTTPS-only at the box

- **Status:** Superseded by [ADR 0029](0029-direct-ingress-host-cage-cf-autoconfig.md) (accepted
  2026-12-13; B4 cutover landed on the reference box 2026-12-14). The tunnel is retired —
  Cloudflare is DNS-only and every wizard hostname is an unproxied grey A on the box's IPv4.
  What survives: the HTTPS-only-at-the-box doctrine, now enforced by the host cage and the
  Traefik edge instead of the tunnel (see ADR 0029 and [docs/ingress-and-cage.md](../ingress-and-cage.md)).
  Accepted 2026-11-18; never rewritten.
- **Decided:** 2026-11-18 (retro-captured 2026-12-09)
- **Implementing commits:** `c26437f`, `4b0a306`, `96920c3`

## Context

A single VPS on the open internet needs public hostnames without exposing
service ports. Contabo-class boxes get brute-forced continuously; every
published port is another attack surface and another thing to firewall.

## Decision

One `cloudflared` tunnel carries every public hostname (dokploy, coder, gitea,
filex, office, litellm-admin, …). The box publishes no service ports: the
internal edge is HTTPS on loopback only, the route table lives in the tunnel
config the wizard renders, and UFW blocks host->overlay so lane code talks to
services through the loopback edge with the pack hostname as `Host` (measured:
the same door the packs themselves use). TLS redirect enforcement is applied
at the box, not by mutating the Cloudflare zone (zone settings are the
operator's). S3 (SeaweedFS) was deliberately de-exposed: storage is reachable
only from inside the stack.

## Consequences

- No public HTTP ports to audit; the tunnel + loopback edge is the whole door.
- Health checks and API lanes must speak HTTPS-to-127.0.0.1 with a Host header
  and an unverified context (self-signed at the edge) — every lane helper does.
- DNS for new hostnames writes into the zone via the API token; a wrong
  `CLOUDFLARE_ZONE_ID` lands records in the wrong zone (owner env-check 2026-12-09).
