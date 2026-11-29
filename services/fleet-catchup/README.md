# Fleet Catch-Up

Runtime config for the private `feocco/fleet-catchup` morning inbox, served at
`https://catchup.home.feocco.com` through Caddy and UniFi internal DNS.
Authentik forward-auth gates the site. `GET /health` and `/v1/*` skip that
gate; the app still requires `INGEST_TOKEN` on `/v1/*`.

- Image: `ghcr.io/feocco/fleet-catchup:latest` (published from `fleet-catchup`
  `main` only, same moving tag as waiting and pirate-radio)
- Listen: `127.0.0.1:8787` on the Mac mini, process bound to `0.0.0.0:8787`
- SQLite file: `SQLITE_PATH=/app/data/fleet-catchup.sqlite3` on `./data`
- Relay: `RELAY_MODE=sink` (no webhook URL or token is declared)

Required GitHub Actions repository secrets on `feocco/homelab-config` (not a
GitHub Environment, not sops). `render-service-env` maps them into the
container as `INGEST_TOKEN` and `SMOKE_TOKEN`:

- `FLEET_CATCHUP__INGEST_TOKEN`
- `FLEET_CATCHUP__SMOKE_TOKEN`

Set them from a gitignored `services/fleet-catchup/.env` with
`./scripts/set-service-secrets fleet-catchup --repo feocco/homelab-config`.
Do not pass `--dispatch`. A missing or empty value skips this service's
`.env` and the deploy refuses to start it.

Caddy reaches the app at `host.docker.internal:8787` through the published
loopback port, not through a shared Compose network. There is no shared
external network convention on the Mac mini. Forward-auth services also must
not use `network_mode` (ADR 0002). This service therefore keeps its own
project-default network, but pins the subnet to `10.87.1.0/24` so Docker does
not auto-allocate from the exhausted default address pools. New services that
hit the same pool limit should take the next free `/24` in `10.87.0.0/16`.

Deploy checks:

```bash
LC_ALL=C ./scripts/validate-service-rollout --service fleet-catchup --host macmini --check config --mode strict
./scripts/homelab-deploy --host macmini fleet-catchup --dry-run --deploy-base-dir /Users/feocco/code/homelab-config
```
