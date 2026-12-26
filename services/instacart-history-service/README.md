# Instacart History Service

Internal Instacart order-history and ingredient recommendation service.

- App repo: `feocco/instacart-history-service`
- Image: `ghcr.io/feocco/instacart-history-service:latest`
- Local health on Mac mini: `http://127.0.0.1:8100/health`
- Tailnet route: `http://maclabs-mac-mini.taildf3445.ts.net:8100/`
- Persistent data: `./data/instacart_history.sqlite3`

The service stores imported Instacart order-history exports, maps Mealie
ingredients to historically purchased Instacart products, and can call
`mealie-planner` through `MEALIE_PLANNER_BASE_URL`.

Required secrets are tracked in `service-secrets.yaml`: `OPENAI_API_KEY` and
`INSTACART_HISTORY_API_TOKEN`. Optional secrets: `INSTACART_HISTORY_READ_TOKEN`,
`GMAIL_ADDRESS`, and `GMAIL_APP_PASSWORD`.

`instacart-history-ingest` runs the same image with
`instacart-history-ingest --loop --interval-hours 24` and shares `./data`.
It writes through the idempotent receipt ingest path. `/health` reports
`newest_order_date`, `age_days`, and `stale`. A stale database or a failed
ingest logs `ERROR`, which `homelab-log-watcher` already turns into an
incident.

Before a live backfill, copy `data/instacart_history.sqlite3` to
`data/instacart_history.sqlite3.pre-ingest-backfill`.

`INSTACART_HISTORY_INGEST_TOKEN` is not an Actions secret. Engineer Bot
provisions it on the Mac mini in the host private overlay:

```text
${HOME}/homelab-private-config/macmini/instacart-history-service.env
```

Add one line, `INSTACART_HISTORY_INGEST_TOKEN=`, with a generated value that
is not written to git, chat, or this README. Mode 600. Then redeploy
`instacart-history-service` so `scripts/render-service-env` copies the overlay
into the service `.env`. Confirm the key is present by name and length only.
The ingest token may `POST /v1/import/order` and nothing else.
