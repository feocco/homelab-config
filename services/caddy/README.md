# Caddy

LAN reverse proxy and HTTPS terminator for routed homelab services.

## Route Model

Service routes are declared in `services/<service>/ops.yaml` with flat fields:

```yaml
route_hostname: home.feocco.com
route_target_port: 7576
route_https: true
route_dns: unifi
```

`scripts/generate-caddy-config` builds the runtime `Caddyfile` from those
manifests. Do not hand-maintain `services/caddy/Caddyfile`; it is generated
during `homelab-deploy --host macmini caddy`.
Retired service hostnames that no longer have a service manifest belong in
`services/caddy/retired-routes.yaml` so Caddy keeps DNS and TLS working while
redirecting users to the replacement service. Active services can set
`route_redirect_to` in their `ops.yaml`.
UniFi DNS sync includes retired route hostnames so those redirects resolve on
the LAN.
For an old friend-private hostname that must also redirect off-LAN, add
`tailscale_service: svc:<service>` to its retired-route entry. Cloudflare DNS
sync then keeps that DNS-only name on the named service's TailVIP.
Routes can set `route_dns_alias_target` when the LAN record should be a CNAME
instead of an A record, for example to hide a Cloudflare-proxied hostname's
public AAAA records from local clients.

Homepage is the first HTTPS route:

- `https://home.feocco.com` -> `host.docker.internal:7576`
- `http://home.arpa` and `http://homepage.home.arpa` redirect to
  `https://home.feocco.com` while the legacy records exist.

## Default route convention

This is the one path for user-facing homelab services (Homepage, docs, Reader,
homelab-functions, and anything new). Change it
centrally here, in `scripts/lib/homelab_catalog.py` (Caddy), and in
`scripts/sync-unifi-dns` / `scripts/sync-cloudflare-dns`; never per service.

- Hostname: `<name>.home.feocco.com`, declared only in the service `ops.yaml`.
- `route_https: true`: Caddy terminates TLS (Cloudflare DNS-01) and proxies to
  `host.docker.internal:<route_target_port>`.
- `route_dns: unifi`: LAN A record to `host.bind_addr`.
- Off-LAN: Cloudflare DNS-only A record to `host.tailnet_addr` (default
  `route_public_dns`), so it resolves publicly but is reachable only over
  Tailscale.
- Tailnet clients: Tailscale split DNS sends `home.feocco.com` to Cloudflare's
  public resolvers, so a device with Tailscale on gets the tailnet address even
  at home. This keeps Android 17 phones working: Android drops app traffic to
  RFC1918 addresses on Wi-Fi unless the app holds the Local network
  permission, and Chrome 156 then fails with `ERR_TOO_MANY_RETRIES`. VPN traffic
  is exempt. `scripts/sync-tailscale-split-dns` owns this setting and
  `scripts/tests/check-tailnet-split-dns` fails CI if a LAN-routed name would
  resolve to anything but a tailnet address for tailnet clients.
- Tailnet clients and `route_public_dns: cloudflare-tunnel` names: public
  resolvers return the Tunnel addresses, so split DNS sends those names to the
  Mac mini tailnet DNS responder. The responder answers with the Mac mini
  tailnet address. Caddy then serves the route. Off-network clients that are
  not on Tailscale still use public DNS, the Tunnel, and Access.
- A second hostname for the same service and port goes in
  `route_extra_hostnames:` (a second name for one service and port). It gets the same Caddy, UniFi, and Cloudflare
  treatment as `route_hostname`.
- After merge, publish records with
  `./scripts/dispatch-route-dns --mode apply --watch` and deploy Caddy. Split
  DNS is a separate provider:
  `./scripts/dispatch-route-dns --provider tailscale --mode apply --watch`
  (needs the `TAILSCALE_API_KEY` repository secret).

`scripts/tests/check-route-convention` fails CI if a `*.home.feocco.com`
hostname skips HTTPS, skips UniFi DNS, uses a different public DNS mode, or is
claimed by two services. Exceptions (Mealie-style public tunnel, friend-facing
`route_tailscale_service`) use their own documented fields and hostnames
outside `home.feocco.com`.

## TLS

Caddy uses Automatic HTTPS with the Cloudflare DNS-01 provider module. This
keeps the Mac mini private: Let's Encrypt validates temporary
`_acme-challenge` TXT records in Cloudflare, not inbound access to the Mac mini.

The deployed image is `ghcr.io/feocco/homelab-caddy:2.11.9-cloudflare`, built
from `services/caddy/Dockerfile`. The image version and tag live in
`services/caddy/.env.config`; use `scripts/caddy-image-env` to load the same
metadata in workflows. The image workflow verifies `dns.providers.cloudflare`
before pushing.
The deploy workflow also builds that image locally on the Mac mini before
deploying Caddy, so `homelab-deploy` skips the normal remote image pull for
this service. That keeps Caddy deploys independent from GHCR package access
settings while still using the same image tag.
The Dockerfile includes the `org.opencontainers.image.source` label so GHCR can
associate the package with `feocco/homelab-config` when the image is published.

## Version Updates

For future Caddy version bumps, start by updating `CADDY_VERSION` and
`CADDY_IMAGE_REF` in `services/caddy/.env.config`. Then run:

```bash
LC_ALL=C ./scripts/tests/check-deploy-guards
```

That guard intentionally keeps the Dockerfile default, Compose fallback,
`ops.yaml` image, and workflow image metadata aligned. If it fails after a
version bump, update the stale file it names before publishing or deploying the
new custom image.

Required runtime values:

- `CADDY_IMAGE`, `CADDY_VERSION`, and `CADDY_IMAGE_REF` in `.env.config`
- `CADDY_ACME_EMAIL` in `.env.config`
- `CADDY_HOME_DOMAIN=home.feocco.com` in `.env.config`
- `CLOUDFLARE_API_TOKEN` as a GitHub Actions secret named
  `CADDY__CLOUDFLARE_API_TOKEN`

The Cloudflare token should be scoped to the `feocco.com` zone with DNS edit and
zone read permissions.

## Route DNS

Use `scripts/sync-unifi-dns` to check or apply UniFi local DNS records for
routed services. These records point LAN clients to `host.bind_addr`:

```bash
./scripts/sync-unifi-dns --host macmini --dry-run
./scripts/sync-unifi-dns --host macmini --check
./scripts/sync-unifi-dns --host macmini --apply
```

Use `scripts/sync-cloudflare-dns` to check or apply public DNS-only A records
for routed services. These records point off-LAN Tailnet clients to
`host.tailnet_addr`:

```bash
./scripts/sync-cloudflare-dns --host macmini --dry-run
./scripts/sync-cloudflare-dns --host macmini --check
./scripts/sync-cloudflare-dns --host macmini --apply
```

The normal credentialed path runs both tools in GitHub Actions:

```bash
./scripts/dispatch-route-dns --mode check --watch
./scripts/dispatch-route-dns --mode apply --watch
```

The apply workflow immediately checks the resulting provider state. Do not
hand-create individual DNS records while this workflow is available.

Required UniFi environment for `--check` and `--apply`:

- `UNIFI_API_KEY`
- optional `UNIFI_CONSOLE_ID` when the API key can access more than one console

With no `UNIFI_BASE_URL`, the script discovers the console through the official
UniFi cloud API and proxies Network API calls through `api.ui.com`. The Route
DNS workflow stores `UNIFI_API_KEY` as a GitHub Actions secret and optionally
reads `UNIFI_CONSOLE_ID` from a repository variable.

For local-controller fallback, set `UNIFI_BASE_URL`, optional `UNIFI_SITE_ID`,
and either `UNIFI_CERT_SHA256`/`UNIFI_TLS_SERVER_NAME` for pinned TLS or
temporary `UNIFI_SKIP_TLS_VERIFY=true` during bootstrap.

Required Cloudflare environment for `--check` and `--apply`:

- `CLOUDFLARE_API_TOKEN` or `CADDY__CLOUDFLARE_API_TOKEN`
- optional `CLOUDFLARE_ZONE_ID`
- optional `CLOUDFLARE_ZONE_NAME`, defaulting to `feocco.com`

For Homepage, UniFi should resolve `home.feocco.com` to the Mac mini bind
address from `hosts/macmini/services.yaml`, and Cloudflare should resolve it
to the Mac mini Tailnet address with proxying disabled.
Routes with `route_public_dns: cloudflare-tunnel`, such as Mealie, are skipped
by `sync-cloudflare-dns` because their public DNS path is managed by Cloudflare
Tunnel and Access instead.

## Private/Public Split-Horizon Routes

Use this pattern only for services that should be reachable from the public
internet without Tailscale while still bypassing Cloudflare Access on the
trusted LAN:

```yaml
route_hostname: mealie.feocco.com
route_target_port: 9925
route_https: true
route_dns: unifi
route_dns_alias_target: mealie.home.feocco.com
route_public_dns: cloudflare-tunnel
```

The DNS paths are intentionally different for the same hostname:

- On the LAN without Tailscale, UniFi local DNS answers the public hostname
  and sends clients to Caddy on the Mac mini bind address.
- On the tailnet, Tailscale split DNS sends the hostname to the Mac mini
  tailnet DNS responder, which answers with the Mac mini tailnet address.
  Caddy listens on that host, so the client never uses the Tunnel.
- Off the LAN and off Tailscale, normal public DNS reaches Cloudflare Tunnel
  and Access.

This is one of several route patterns, not the default for every service. It
does not require Tailscale for off-LAN users. A phone that is not on the home
network and is not connected to Tailscale uses public DNS, reaches Cloudflare,
and gets the Access policy. A phone on the home Wi-Fi without Tailscale uses
UniFi DNS and reaches Caddy directly, as long as it is not bypassing local DNS
with encrypted DNS or a manually configured public resolver. A phone with
Tailscale on uses split DNS even at home, because Tailscale DNS overrides
UniFi.

Prefer `route_dns_alias_target` when the public Cloudflare hostname has `AAAA`
records. A local A record override can still allow public IPv6 answers to leak
through on some clients. A local CNAME to a local-only hostname, plus a UniFi A
record for that local-only hostname, keeps LAN resolution on the private path.

## Troubleshooting: iPhone / LAN blank pages

Private `*.home.feocco.com` routes use split-horizon DNS on purpose:

- **UniFi (LAN)** resolves to the Mac mini LAN address (`192.168.1.43`).
- **Cloudflare (public DNS-only)** resolves to the Mac mini Tailnet address
  (`100.x`) so off-LAN Tailscale clients can reach the same hostnames.

Caddy and the apps are not Tailscale-only. If a phone on home Wi‑Fi (no
Tailscale) gets a blank white Safari page for these URLs, it is almost always
resolving the Cloudflare Tailnet IP instead of UniFi:

1. **iCloud Private Relay** or **Limit IP Address Tracking** on the Wi‑Fi
   network bypasses UniFi local DNS and uses public resolvers.
2. Manual DNS such as `1.1.1.1` / `8.8.8.8` on the Wi‑Fi network does the same.

Without Tailscale, `100.x` is not routable, so Safari hangs on a blank page.
Confirm with `dig @192.168.1.1 <hostname>` (expect LAN IP) vs
`dig @1.1.1.1 <hostname>` (expect Tailnet IP). Fix the phone: Wi‑Fi DNS →
Automatic, turn Private Relay / Limit IP Address Tracking off for home Wi‑Fi,
then reload. Do not point Cloudflare at the LAN IP or publish these services
on the public internet unless that is an intentional Mealie-style split-horizon
change.
