# Streaming Sessions

Private Codex session snapshot search service.

- LAN HTTPS URL: `https://streaming-sessions.home.feocco.com`
- Local API port: `127.0.0.1:8110`
- Source repo: `feocco/streaming-sessions`
- Image: `ghcr.io/feocco/streaming-sessions:latest`

The service runs API, collector, and materializer containers. The collector
mounts the host Codex directory read-only from `CODEX_HOST_DIR` and publishes
compacted session snapshot JSON records to Kafka. The real host path lives in
the macmini private overlay (`streaming-sessions.env`); tracked config leaves
`CODEX_HOST_DIR` empty so a missing overlay fails closed. The deploy runner
overrides `$HOME`, so the mount must not be derived from `$HOME` or `~`.
The materializer projects snapshots into Postgres for the API and CLI.

Secrets:

- `STREAMING_SESSIONS_API_TOKEN`
- `DATABASE_URL`
