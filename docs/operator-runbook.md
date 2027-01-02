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
  `homelab-log-watcher`, Smoke Signal, `homelab-backup-nas`, and
  `tailnet-client-probe`.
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
`--changed` deploys) compose-down those leftovers, including after runtime
sync has already pruned the compose file. In that case deploy runs
`compose -p <service> down --remove-orphans`. Leftover runtime files
(including `.env`, `user-data/`, and `data/`) are left in place until the
runtime sync protect list is widened; #138 showed those paths can otherwise
be deleted. A name that is still enabled in `services.yaml` is ignored. This
does not stop other off-catalog containers that are not listed.

Service inventory: `services/*/ops.yaml`, read by `./scripts/generate-service-catalog`.  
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

## Runner Watch

`Runner watch` runs on a GitHub-hosted runner every 5 minutes. It records
offline self-hosted runners, an empty runner list, and Deploy jobs queued for
15 minutes or longer on the orphan branch `runner-watch-state`.

Listing self-hosted runners (`GET /repos/{owner}/{repo}/actions/runners`)
needs repository **Administration: read**, which the workflow `GITHUB_TOKEN`
cannot be granted. Detect reads the runners with the Actions secret
`RUNNER_WATCH_RUNNERS_TOKEN`: a fine-grained token limited to this repository
with Administration read-only and no other permissions. Run and job listings
keep using `GITHUB_TOKEN` (`actions: read`). If the secret is missing or the
token expires, detect fails with `RUNNER_WATCH_RUNNERS_TOKEN is unset` or a
403, and runner outages go undetected until it is rotated.

**Token settings and rotation.** Create the fine-grained token with resource
owner `feocco`, repository access "Only select repositories" set to
`feocco/homelab-config`, repository permission Administration: Read-only
(Metadata: Read-only is added automatically), no account permissions, and an
**expiration of 90 days**. Store it as the Actions secret
`RUNNER_WATCH_RUNNERS_TOKEN` by name only.

**Rotation reminder.** Rotate the token before it expires, at most every 90
days. Record the expiry date when the secret is set or rotated, and set a
reminder for 7 days before that date to create a replacement token with the
same settings and update the secret. After rotating, dispatch `Runner watch`
and confirm the run is green. Until a detect failure sends a phone alert, a
red `Runner watch` run is the only sign that the token expired or was
revoked, so check the workflow's recent runs when runner alerts seem quiet.

`Runner watch notify` runs on the macmini runner and phones Joe through
homelab-functions at `http://127.0.0.1:8091`. The broker is on the tailnet, so
the GitHub-hosted job only records the incident. The notification ledger is
the send record, and each incident is phoned once.

When the macmini runner is down, the state branch still records the incident.
The phone waits until that runner is back.

When an incident clears (the runner is online again, or the queued job started),
the next detect run moves it to `resolved` on the state branch. The notify job
then phones one `Cleared: ...` follow-up with how long it lasted, but only if
Joe got the original alert. Resolved entries expire after 7 days.

### Automatic restart

Three layers bring a runner back, from nearest to furthest:

1. **Local supervisor.** The Mac mini runner's LaunchAgent has `KeepAlive` and
   `RunAtLoad`, so launchd restarts it after a crash and after a reboot. The NAS
   runner container has `restart: unless-stopped`, so Docker restarts it when
   the listener dies and after a reboot. Docker does not restart a container
   that was stopped or killed by hand, so the NAS watchdog also runs
   `docker start` on its own exited runner container.
2. **Peer watchdog.** `scripts/runner-watchdog` runs every 5 minutes on both
   hosts (launchd `com.feocco.runner-watchdog` on the Mac mini, DSM Task
   Scheduler task `hl-runner-watchdog` on the NAS). It reads the public
   `runner-watch-state` branch, so it needs no GitHub token. When the other
   host's runner has an open offline incident it
   1. phones Joe once through homelab-functions, using the incident's own
      ledger tag, so it never doubles the `Runner watch notify` alert,
   2. restarts that runner over ssh,
   3. phones Joe the outcome (`Restart n of 3`).
   It waits 20 minutes between attempts, stops after 3, and phones once that it
   gave up. The restart count and last-restart time live in `state/restart-floor`
   and are not cleared when the runner comes back, so a flap cannot reset the
   cap or page Joe again. The floor resets once the peer has stayed up past the
   20-minute cooldown. The NAS side matters most: `Runner watch notify` needs
   the Mac mini runner, so when that runner is down the NAS is what tells Joe.
   Incident tags from the public state branch must match `rw-[A-Za-z0-9._-]+`
   or the watchdog refuses to run. On the NAS, `runner-watch` runs in
   `python:3.12-slim` pinned by digest.
3. **The restart key.** Each host trusts the other's watchdog key only with
   `from="<peer tailnet IPv4>",restrict,command="<install dir>/runner-restart-local"`,
   so the key can restart that one runner, only from that peer, and do nothing else.
   The IPv4 is resolved on the host at authorize-key time and is not stored in git. `runner-restart-local` takes no
   arguments, refuses while a job is running (exit 4), and refuses while
   `<install dir>/state/maintenance` exists (exit 5).

Install dirs: `~/runner-watchdog` on the Mac mini (mode 700), `/volume1/docker/runner-watchdog`
on the NAS. Each has `watchdog.conf` (no secrets), `watchdog.env` (the
homelab-functions token, mode 600, never in git), `watchdog_ed25519`, a pinned
`known_hosts`, `state/` and `watchdog.log`.

Install or update from a checkout of this repo, on the host:

```bash
# Mac mini (as maclab). Reloads the runner's LaunchAgent only if KeepAlive was missing.
scripts/install-runner-watchdog macmini install --token-stdin   # token on stdin
# NAS (as root, DSM 6.2).
sudo scripts/install-runner-watchdog nasfeo install --token-stdin
# Give each host the other's key. authorize-key runs on the host that receives it.
scripts/install-runner-watchdog macmini public-key | ssh nas 'sudo scripts/install-runner-watchdog nasfeo authorize-key'
sudo scripts/install-runner-watchdog nasfeo public-key | ssh macmini 'scripts/install-runner-watchdog macmini authorize-key'
scripts/install-runner-watchdog <host> status
```

Every command takes `--dry-run`. Rerun `install` after changing a script here:
the hosts run their own copies, not the runtime checkout.

To stop a runner on purpose (maintenance), `touch <install dir>/state/maintenance`
on the host that owns the runner first, and on the peer if you also want to
silence its alerts, then remove the file afterwards. The same file also pauses
Wi-Fi self-heal on the Mac mini (see below).

### Grok Bot updates (Mac mini)

Grok Bot stages updates with Squirrel.Mac and applies them when the app quits.
Its own "auto update when idle" setting only restarts the app when the screen is
locked or the screensaver is active, which never happens on the always-awake Mac
mini, so staged updates waited for a manual quit.

`scripts/install-runner-watchdog macmini install` also installs
`grok-bot-update` into `~/runner-watchdog` and the LaunchAgent
`com.feocco.runner-watchdog.grok-bot-update` (from
`scripts/launchd/com.feocco.runner-watchdog.grok-bot-update.plist`) that runs it
at 03:15, 03:35 and 03:55. Each run:

- does nothing unless ShipIt has a staged bundle newer than the installed app,
- skips while local execution is active (any child of the local-exec daemon,
  its `inflightCount` above 0, or a daemon state file that exists but cannot
  be read or parsed) and never kills work,
- writes `~/runner-watchdog/state/desktop-app-planned-restart`, quits the app
  with AppleScript `quit`, waits for ShipIt to install, relaunches with
  `open -b` if needed, checks the version, and removes the marker.

While that marker exists, the watchdog's desktop-app check skips, so it does not
relaunch the old bundle mid-install or count the gap as downtime. A marker older
than 30 minutes is treated as stale and removed. The log is
`~/Library/Logs/runner-watchdog/grok-bot-update.log`. Check state with
`~/runner-watchdog/grok-bot-update status`; preview a run with
`~/runner-watchdog/grok-bot-update run --dry-run --ignore-window`.

### Wi-Fi self-heal (Mac mini)

When `WIFI_SELF_HEAL=1` (the macmini installer only), the same watchdog
power-cycles Wi-Fi if it is the default route and both the gateway and the
internet stay unreachable for three runs (about 15 minutes at the usual
5-minute interval). A pending or already-off radio is turned back on even if
there is no default route. There is a 30-minute cooldown after a successful
`on`. After a successful heal, Joe is phoned once; that message includes the
pause instruction below.

If you turn Wi-Fi off on purpose, the next tick will turn it back on and may
page you. Pause the watchdog first:

```bash
touch ~/runner-watchdog/state/maintenance
# delete the file to resume
```

That file pauses the whole watchdog on this host: Wi-Fi self-heal and peer
runner restarts. It is the only supported pause.

Drill without paging Joe: point `STATE_FILE` at a fixture state and `NOTIFY_URL`
at a local stub in a copy of `watchdog.conf`, then run
`RUNNER_WATCHDOG_CONFIG=<copy> runner-watchdog run`. `scripts/tests/check-runner-watchdog`
covers the same flow with stub commands.

The watchdog uses the general `HOMELAB_FUNCTIONS_TOKEN`. homelab-functions
authorizes one bearer token for every API, with no notify-only scope, so a
narrower token is a follow-up in that repo, not in this PR.

A `kill -9` of the runner leaves a stale session at GitHub, so the restarted
listener logs "A session for this runner already exists" and retries every 30
seconds. Expect about 3 minutes offline after a hard kill. A graceful restart
(`launchctl kickstart -k`, `docker restart`) is back in seconds.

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
