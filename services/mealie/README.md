# Mealie

Mealie runs on the Mac mini and is published at `https://mealie.feocco.com`.
LAN clients without Tailscale reach this hostname through UniFi local DNS and
Caddy, bypassing Cloudflare Access. Tailnet clients, including a phone that is
on Tailscale and on the home network at the same time, resolve the hostname
through the Mac mini tailnet DNS responder and reach Caddy. Off-network
clients that are not on Tailscale use the Cloudflare Tunnel and Access policy.
The old `https://mealie.home.feocco.com` hostname redirects to the canonical
URL. Mealie password login remains enabled for app accounts, households,
recipes, meal plans, and admin settings.

## Runtime

- Host: `macmini`
- App container: `mealie`
- Database container: `mealie-postgres`
- Tunnel container: `mealie-cloudflared`
- Local-only debug URL on the Mac mini: `http://127.0.0.1:9925`
- Canonical HTTPS URL: `https://mealie.feocco.com`
- Legacy LAN URL: `https://mealie.home.feocco.com`, redirected by Caddy

The Docker port binds to `127.0.0.1`; do not add router port forwarding.

## Split-Horizon Access

Keep the same hostname for local and remote access:

- UniFi local DNS: `mealie.feocco.com` to the Mac mini LAN address, served by
  Caddy.
- Tailscale split DNS: `mealie.feocco.com` to the Mac mini tailnet DNS
  responder, which answers with the Mac mini tailnet address. Caddy serves
  HTTPS on that path.
- Cloudflare public DNS/Tunnel: `mealie.feocco.com`, protected by Cloudflare
  Access.

This avoids a Cloudflare login on the trusted LAN and on the tailnet while
preserving the Access gate outside the network. Tailscale DNS overrides UniFi,
so a device with Tailscale on does not use the UniFi record. If a tailnet
device still sees Cloudflare Access, check that the responder is healthy at
`http://127.0.0.1:8113/health` on the Mac mini and that split DNS for
`mealie.feocco.com` points at the responder. If a LAN device without Tailscale
still sees Cloudflare Access, check that it is using UniFi DNS rather than
public DNS or encrypted DNS.

Install or refresh the responder on the Mac mini with
`sudo ./scripts/install-tailnet-dns`. The installer reads the bind address
from `$HOME/homelab-private-config/macmini/tailnet-dns.env` or
`shared.env` when those files set `TAILNET_DNS_BIND_ADDR`, otherwise from
`hosts/macmini/services.yaml`. The name list comes from
`scripts/generate-tailnet-dns-names`.

## Cloudflare

The Cloudflare tunnel is named `mealie-macmini` and points
`mealie.feocco.com` at:

```text
http://mealie:9000
```

The tunnel token is stored as the GitHub Actions secret
`MEALIE__CLOUDFLARE_TUNNEL_TOKEN`.

Use a URL-safe value for `MEALIE__POSTGRES_PASSWORD`, such as a hex string.
Mealie builds a Postgres connection URL from this value; characters that have
special meaning in URLs can prevent the app from starting.

Cloudflare Access can protect the legacy public tunnel before traffic reaches
Mealie. The initial Access policy allows the owner's identity with the one-time PIN
identity provider. Add family members to the same Access application policy
before expecting them to log in.

## Storage

Runtime data is under the service `data/` directory:

- `data/app`: Mealie app data, images, and backup exports.
- `data/postgres`: PostgreSQL data directory.

Mealie's documentation warns that PostgreSQL major-version upgrades require
manual steps. Do not change the Postgres major image tag without planning a
database upgrade or dump/restore.

Postgres, recipe images, and users are already in the homelab backup. See
`docs/storage-guide.md`.

## AI Provider

Configure the AI provider inside Mealie after first login, under the relevant
group settings. Keep provider secrets out of git; if a provider key later needs
to be supplied by environment variable, add it to `service-secrets.yaml` and
regenerate the deploy workflow secret mappings.
