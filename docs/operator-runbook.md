# Operator Runbook (owner)

> Owner-operated notes for this homelab. Not a public install guide. Strangers
> cannot run this tree without host access, Actions secrets, and private
> overlays that are intentionally absent from git.

Former front-door deploy documentation lives here so `README.md` can stay a
showcase.

## Layout

```text
hosts/
  nasfeo/services.yaml
  nasfeo/retired-services.yaml
  macmini/services.yaml
  macmini/retired-services.yaml
services/
  <service>/
    docker-compose.yml
    .env.example
    .env.config
    ops.yaml
service-secrets.yaml
scripts/
  homelab-deploy
  render-service-env
docs/
```

## Standard Deploy Shape

1. Application repo builds an image.
2. Image is pushed to a registry such as GHCR.
3. `hosts/<host>/services.yaml` declares which host runs each service.
4. The target host pulls the image.
5. The target host runs the service with Docker Compose.

## Host Placement

- `nasfeo`: Portainer, NAS GitHub runner, Pi-hole (outside this repo), NAS
  `homelab-log-watcher`, Smoke Signal.
- `macmini`: Homepage, Caddy, Authentik, apps, monitoring, SRE agent, Mac
  `homelab-log-watcher`.
- Disabled for later: `netalertx`.

## Commands

```bash
./scripts/list-homelab-services
./scripts/list-homelab-services --host macmini
./scripts/generate-service-catalog --format json
./scripts/homelab-deploy --host macmini --list
./scripts/homelab-deploy --host macmini --list-retired
./scripts/homelab-deploy --host macmini --stop-removed --dry-run
./scripts/homelab-deploy --host macmini <service> --dry-run
./scripts/redeploy-image --host macmini <service>
```

`hosts/<host>/retired-services.yaml` lists stacks that already left the host
catalog but may still have a leftover runtime checkout or container. The
catalog SHA diff only sees services removed in the current deploy, so leftovers
from earlier commits stay here. `--stop-removed` (and the regular `--all` /
`--changed` deploys) compose-down those leftovers. Leftover runtime files
(including `.env`, `user-data/`, and `data/`) are left in place until the
runtime sync protect list is widened; #138 showed those paths can otherwise
be deleted. A name that is still enabled in `services.yaml` is ignored. This
does not stop other off-catalog containers that are not listed.

Inventory and domain map: `docs/source-of-truth.md`.  
API card conventions: `docs/service-api-conventions.md`.  
HTTPS route rollout: `docs/https-route-rollout-goal.md`.

## Generated Config

Homepage and Caddy are generated at deploy time from `ops.yaml`. Do not commit
`services/homepage/config/` or `services/caddy/Caddyfile`.

```bash
./scripts/generate-homepage-config --output "$(mktemp -d)"
./scripts/generate-caddy-config
./scripts/sync-unifi-dns --host macmini --dry-run
./scripts/sync-cloudflare-dns --host macmini --dry-run
./scripts/dispatch-route-dns --mode check --watch
LC_ALL=C ./scripts/validate-service-rollout --service <service> --host macmini --check config --mode strict
```

## Runtime Environment

Tracked non-secret values live in `services/<service>/.env.config`. Host
overrides live in `hosts/<host>/<service>.env.config`. Sensitive tokens are
named in `service-secrets.yaml` and stored as GitHub Actions secrets.

Identity fingerprints that should not be public (personal emails, GitHub App
IDs, S3 bucket names, HA notify entity IDs) can live in a **private overlay**
outside git:

```text
$HOME/homelab-private-config/<host>/<service>.env
```

`scripts/render-service-env` merges, first hit wins:

1. private overlay
2. host-shared private overlay `$HOME/homelab-private-config/<host>/shared.env`.
   It holds one value for every service whose tracked config declares the key
   (for example `HOMELAB_FUNCTIONS_PROXY_SECRET`, read by caddy and
   homelab-functions), and it never adds keys a service doesn't declare.
3. host `.env.config`
4. shared `.env.config`
5. then appends Actions secrets

Shared overlay keys have no single live `.env` to harvest from, so install
them with `--from-file` (the template's `[<host>/shared]` section).

To rotate a shared key such as `HOMELAB_FUNCTIONS_PROXY_SECRET`, generate the
new value on the bot box into its secrets file (mode 600), deliver a
`[<host>/shared]` template over ssh stdin into a `mktemp -d` directory under
`umask 077` with `trap 'rm -rf "$d"' EXIT` set first, and run
`scripts/install-private-config --from-file <file> --force`. Check without
printing the value: the overlay is mode 600, has exactly one line for the key,
and the sha256 of the value alone (not the whole file) matches the box copy.
Then dispatch deploys for every consumer (for the proxy secret, `caddy` and
`homelab-functions`) and confirm both rendered `.env` files are mode 600 and
that the sha256 of the key's value in each matches the box copy. Until both
have redeployed the values differ and `/listen` answers 401; bearer `/v1` calls
are unaffected. Post-rotate proof, recorded in the audit entry: signed-in
`/listen` returns 200, a forged identity sent straight to the app port returns
401, and `grep -cFf` of the secret file over the caddy and homelab-functions
logs returns 0.

Seed the overlays once (harvests real values from the live `.env` files, no
typing):

```bash
./scripts/install-private-config --host macmini
./scripts/install-private-config --print-template   # manual fallback
```

Inspect Tailscale identity/trust from the CLI instead of the admin console:

```bash
./scripts/tailscale-acl status                       # tags + serve (no key)
TAILSCALE_API_KEY=tskey-api-... ./scripts/tailscale-acl check
```

When adding keys:

```bash
./scripts/generate-service-secret-workflow-env
./scripts/check-service-secrets
./scripts/check-declared-secrets-set --service <service> --live --strict
LC_ALL=C ./scripts/test-deploy-tooling
```

`check-declared-secrets-set --service` reports, per declared secret, whether
it is named in `service-secrets.yaml`, present as an Actions secret, wired
in `deploy.yml`, and (with `--live`, on the Docker host) set in the running
container. It prints names and lengths only, never values. Run it before
claiming anything about a service's secrets.

## Manual Host Deploys

NAS:

```bash
cd /volume1/docker/homelab-config
./scripts/homelab-deploy --host nasfeo <service>
```

Mac mini:

```bash
cd "${HOME}/homelab-config-runtime"
./scripts/homelab-deploy --host macmini <service>
```

Runner setup: `docs/github-runner.md`.  
Bootstrap: `docs/macmini-bootstrap.md`.  
Dirty/canary model: `docs/deployment-source-of-truth.md`.

Disabling a service in the host manifest does not stop a running container.
Stop the old container manually after verifying the new host.

## Security Notes

- Publish ports on the narrowest useful interface.
- Mac services bind to `127.0.0.1` and use Tailscale Serve for selected ports.
- Friend-facing HTTPS uses Tailscale Services (`svc:`) plus Authentik.
- Containers with `docker.sock` are trusted infrastructure.

## Capability-link log drill

Run this after any deploy that changes a route serving `/listen/<token>`
links (homelab-functions today) or the Caddy log filter. It proves that no
link token reaches the Caddy, Authentik server or embedded outpost logs.
The embedded outpost runs inside `authentik-server`.

1. Make a canary. It's a token-shaped string that's never issued, so the app
   answers 404. Keep it in a shell variable only:
   `CANARY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')`
   and note the start time: `START=$(date -u +%Y-%m-%dT%H:%M:%SZ)`.
2. Signed out: `curl -s -o /dev/null -w '%{http_code}\n' "https://homelab-functions.home.feocco.com/listen/$CANARY"`.
   Expect a 302 to `/outpost.goauthentik.io/start?rd=...` (the canary is
   percent-encoded in `rd=`). Follow it once with `curl -L` so Authentik
   logs the start and flow requests too.
3. Signed in: open the same URL in a browser signed in to Authentik as a
   `homelab-owners` member. Expect the app's 404 JSON.
4. Forced upstream error: while the deploy workflow recreates
   `homelab-functions`, repeat step 3 (or a signed-in `curl` with the
   browser's session cookie, without echoing the cookie) until at least one
   request returns 502. Caddy then writes an `http.log.error` entry with
   `request>uri`. Don't stop the container by hand or with break-glass
   compose.
5. Grep on macmini:
   `for c in caddy authentik-server authentik-worker; do printf '%s ' "$c"; docker logs --since "$START" "$c" 2>&1 | grep -c -F -e "$CANARY" -e "${CANARY//-/%2D}"; done`
   Expect `0` for every container. Then check that step 4 really produced an
   error entry: `docker logs --since "$START" caddy 2>&1 | grep -c 'listen/REDACTED'`
   should be at least 1.
6. Record the date and time (America/New_York), the commit SHAs, the status
   codes from steps 2 to 4 and the per-container counts in the audit log
   entry for the deploy. Never record the canary itself. If an Authentik log
   carries it, note that in ADR 0002 as a residual risk (Authentik logs are
   admin-only) instead of blocking, and file a follow-up.

## SRE Metadata

Update `services/homelab-sre-agent/config/services.yaml` when adding or renaming a
repo-managed service. Enable `sre` / `autofix` only deliberately.
