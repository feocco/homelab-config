# Homelab Monitor

Metrics-first Grafana and Prometheus stack for `macmini`.

## Runtime

- Grafana: `https://grafana.home.feocco.com`
- Grafana Tailscale fallback: `http://maclabs-mac-mini.taildf3445.ts.net:3000`
- Prometheus: internal only
- Exporters: internal only
- Python exporter sidecars use `python:3.12-slim`; the exporter scripts are
  stdlib-only and do not require Python 3.13.
- Normal phone alerts: Grafana webhook to Mac-hosted `homelab-functions`
- Broad Mac outage alerts: NAS-hosted `homelab-smoke-signal` direct to Home
  Assistant
- Homelab dashboard: `https://grafana.home.feocco.com/d/homelab-monitoring/homelab-monitoring`
- OpenAI cost dashboard: `https://grafana.home.feocco.com/d/openai-cost-usage/openai-cost-usage`

## Monitored Surface

Scrape jobs and blackbox HTTP probes are declared in `prometheus/prometheus.yml`.

OpenAI cost collection requires `OPENAI_ADMIN_KEY` through the managed secret
flow. Cost alert thresholds are non-secret config in `.env.config`:
`OPENAI_COST_DAILY_SPEND_SPIKE_THRESHOLD_USD` and
`OPENAI_COST_7D_SPEND_HIGH_THRESHOLD_USD`.

`api-credit-exporter` reads the xAI management API every 15 minutes. It
exports `api_credit_balance_usd`, `api_credit_burn_usd_per_day`, and
`api_credit_exporter_up` with `provider="xai"`, then POSTs that reading to
`$HOMELAB_FUNCTIONS_URL/v1/credits/report`. Prepaid balance comes from
`total.val` (USD cents, billing sign). A purchase is negative, so available
credit in dollars is `-total.val / 100`. See the prepaid balance example on
https://docs.x.ai/developers/rest-api-reference/management/billing.
Daily burn is the mean of the previous 7 complete
UTC days of `usd` usage. The client can call only three endpoints: prepaid
balance, postpaid spending limits (GET), and usage analytics (POST). A
missing `XAI_MANAGEMENT_KEY` or `XAI_TEAM_ID`, or the placeholder
`replace_me`, exports 0 with reason `not configured` and does not call the
management API or homelab-functions.

`XAI_MANAGEMENT_KEY` is the Actions secret `HOMELAB_MONITOR__XAI_MANAGEMENT_KEY`.
`XAI_TEAM_ID` is not in this public repo. The macmini private overlay
(`$HOME/homelab-private-config/macmini/homelab-monitor.env`) supplies it.
Render prefers that file over the tracked `replace_me` placeholder.

Who tells Joe: homelab-functions owns the credit alerts (`/v1/credits/report`).
It sends one phone push when the balance falls below the larger of $5 and 7
days of the reported burn, one when the balance reaches $0 or any service
reports a credit-exhaustion error (pirate-radio and Pebble do), a reminder every
24 hours while out, and one when credits are back. Grafana adds no balance
rule, so there is one alert path. The `API credit watch blind` rule only fires
when `api_credit_exporter_up` stays 0 for an hour, meaning the exporter cannot
read or report a balance. Read the live state with `get_credit_status`.

Container memory alerts page at 700 MiB by default.

## Alerting Boundary

Page-worthy rules carry `investigate: availability`: probe down, scrape target
down, container restart, container OOM and root disk high. Grafana posts them to
`homelab-sre-agent` first, which reads container state, probe history, disk
usage and recent deploys, then phones one notification with the cause. The
`homelab-phone-fallback` route sends the raw alert after 10 minutes only if
that notification never landed. Both share one phone tag per outage, so a late
raw alert is dropped.

Grafana re-sends a still-firing alert every 4 hours. An unanswered alert pages
again after 3h45m, just under that interval, with a fresh diagnosis from the
sre-agent. Once Joe answers it, the ledger row is `responded` and no later
re-page goes out, however long the alert keeps firing. Other rules page
directly, and `homelab-functions` applies the same rule to them: an answered
alert stops repeating, an unanswered one repeats after 3h45m.

Grafana is the normal alerting and review surface. It is allowed to depend on
the Mac mini because it watches ordinary service, host, container, and cost
signals.

`homelab-smoke-signal` is the small independent alarm on NAS. It fetches and
caches targets from `homelab-functions`, then watches Grafana, Homepage,
`homelab-functions`, and generated Mac runtime service health checks. It sends
one grouped Home Assistant phone alert when the Mac stack is broadly down.

## Mac Mini Notes

The deploy workflow runs `scripts/ensure-macmini-node-exporter` before starting
the Compose stack. That script installs Homebrew `node_exporter`, writes
`--web.listen-address=127.0.0.1:9100`, excludes `/Volumes` from the filesystem
collector (so a Time Machine SMB mount cannot stall scrapes past the 10s
timeout), disables the thermal collector, points the textfile collector at
`$HOME/homelab-ops/textfile`, installs the `com.homelab.ssd-metrics`
LaunchAgent, restarts the brew service, and verifies the `/metrics` endpoint.
The LaunchAgent runs `hl-ssd-metrics` every 60 seconds and writes
`ssd.prom` with MaclabData mount, size, and avail gauges. Prometheus scrapes
node_exporter from inside Docker through `host.docker.internal:9100`. OrbStack
maps that name to the host loopback; the process itself stays bound to
`127.0.0.1`.

## Grafana sign-in

Authentik is the only interactive login for Grafana
(`https://grafana.home.feocco.com`). Grafana is an OIDC client of the
`Grafana` application in `services/authentik/blueprints/60-grafana-oidc.yaml`.
Only the `homelab-owners` group may sign in, and it maps to Grafana Server
Admin. A user outside the group gets no role and Grafana refuses the login.

- Grafana's own login form is off and `/login` redirects to Authentik. There
  is no local browser break-glass.
- The local `admin` account stays only as a non-interactive credential
  (`GRAFANA_ADMIN_PASSWORD`, an Actions secret) for HTTP basic on `/api/*`,
  which `scripts/check-macmini-monitor-health` uses. Provisioned dashboards,
  alert rules and the phone contact point do not use it.
- `/api/health` stays anonymous for the health probes.
- The OIDC client id and secret live once in the private overlay
  `~/homelab-private-config/macmini/shared.env` as `GRAFANA_OIDC_CLIENT_ID` and
  `GRAFANA_OIDC_CLIENT_SECRET`. The repo declares the empty keys for
  `authentik` and `homelab-monitor`. Rotate the pair in the overlay, then
  redeploy both services.
