# auburn-citizen-alerts <!-- public-content: allow -->

Runtime config for the private `feocco/auburn-citizen-alerts` poller. <!-- public-content: allow -->
Companion app PR: https://github.com/feocco/auburn-citizen-alerts/pull/1 <!-- public-content: allow -->

The service runs on `macmini` (`maclabs-mac-mini`) because the article source
returns HTTP 429 to datacenter IPs. The companion repo publishes
`ghcr.io/feocco/auburn-citizen-alerts:6faced6759ae5f531336dd0a08a6f5aaa03c8a45`. <!-- public-content: allow -->
This folder owns the runtime environment contract and the persistent `data/`
volume.

The poller notifies Joe through the existing homelab-functions broker, the
same `HOMELAB_FUNCTIONS_URL` / `HOMELAB_FUNCTIONS_TOKEN` names plant-monitor
uses, calling `homelab.notify_joe`:

- `HOMELAB_FUNCTIONS_URL=http://host.docker.internal:8091`
- `HOMELAB_FUNCTIONS_TOKEN` from the deploy job env
  `AUBURN_CITIZEN_ALERTS__HOMELAB_FUNCTIONS_TOKEN`, filled from the existing <!-- public-content: allow -->
  Actions secret `HOMELAB_FUNCTIONS__HOMELAB_FUNCTIONS_TOKEN`

Seen-article state lives in `/data/state.json` on the mounted volume
(`./data:/data`) so a restart does not re-notify. Poll interval is
`POLL_INTERVAL_SECONDS=1800`. The image runs as uid `10001`, so the host
`data/` directory must be writable by that user.

`DRY_RUN=true` in this unmerged config so a canary cannot send a real push.
Flip it to `false` only after merge, when live alerts should start.

The companion image contract:

- image `ghcr.io/feocco/auburn-citizen-alerts:6faced6759ae5f531336dd0a08a6f5aaa03c8a45` <!-- public-content: allow -->
- volume `/data`, `STATE_PATH=/data/state.json`
- env `FEED_URL`, `STATE_PATH`, `POLL_INTERVAL_SECONDS`,
  `HOMELAB_FUNCTIONS_URL`, `HOMELAB_FUNCTIONS_TOKEN`, `DRY_RUN`, `LOG_LEVEL`,
  `USER_AGENT`, `REQUEST_TIMEOUT_SECONDS`
- dry run: `python -m auburn_citizen_alerts dry-run` <!-- public-content: allow -->
- no HTTP health endpoint

## Operations

```bash
LC_ALL=C ./scripts/validate-service-rollout --service auburn-citizen-alerts --host macmini --check config --mode strict <!-- public-content: allow -->
./scripts/homelab-deploy --host macmini auburn-citizen-alerts --dry-run <!-- public-content: allow -->
```

Before the first real deploy, confirm the existing Actions secret
`HOMELAB_FUNCTIONS__HOMELAB_FUNCTIONS_TOKEN` is set. This session cannot list
Actions secret names. This config PR does not merge or deploy the service.
