# laundry-monitor

Runtime config for the `laundry-monitor` app repo.

The service runs on `macmini`, reads washer and dryer power from Home Assistant,
and sends mobile notifications for laundry lifecycle workflows. The primary
workflow reminds both household phones when a washer load has not moved to the dryer
within 6 hours, then repeats every 8 hours until cleared or the dryer starts.
Washer and dryer completion notifications are enabled for both phones.

Secrets live in GitHub Actions secrets and the local ignored `.env` file:

- `HA_URL`
- `HA_LONG_LIVED_TOKEN`

The two phone notify entity IDs are identity values, not credentials, so they
are not Actions secrets. They live only in the Mac mini private overlay
`~/homelab-private-config/macmini/laundry-monitor.env` (mode 600), which
`scripts/render-service-env` adds to the rendered `.env`.

Non-secret thresholds live in `.env.config`.

## Operations

The service exposes:

- `GET /health` on `127.0.0.1:8102` for blackbox monitoring.
- `GET /v1/status` for washer, dryer, transfer-reminder, validation, and
  lifecycle summary state.
- persistent runtime state in `data/state.json`.

Expected monitoring coverage:

- Prometheus `blackbox-http` probe for `service="laundry-monitor"`.
- Docker restart alert coverage for the `laundry-monitor` container.
- `homelab-sre-agent` mapping with SRE enabled and autofix disabled.

Useful checks on `macmini`:

```sh
docker ps --filter name=laundry-monitor
docker logs --tail 200 laundry-monitor
curl -fsS http://127.0.0.1:8102/health
curl -fsS http://127.0.0.1:8102/v1/status
```

If reminders do not fire, check `/v1/status` first:

- `appliances.*.fresh` should be true during active power updates. Idle dryer
  readings may be stale without making global health fail.
- `washer_to_dryer.waiting_since` should be set after a washer finish.
- `washer_to_dryer.next_reminder_at` should advance after each repeated
  reminder.
- `validation.pending` should be empty during normal production operation.

Common failure modes:

- `HA_LONG_LIVED_TOKEN` invalid or expired: the container logs show Home
  Assistant connection/authentication errors and `/health` is degraded.
- missing Home Assistant entities: confirm
  `sensor.smartthings_outletv4_power` and `sensor.dryer_plug_power` exist.
- notification actions ignored: verify `mobile_app_notification_action` events
  are reaching Home Assistant and the app logs show action handling.
- image pull failures: confirm `ghcr.io/feocco/laundry-monitor:latest` exists
  and has the expected package visibility for the runtime host.
- port binding failures: confirm no other local service uses `8102`.
