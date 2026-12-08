# Streaming Sessions

Private Codex session snapshot search service.

- LAN HTTPS URL: `https://streaming-sessions.home.feocco.com`
- Local API port: `127.0.0.1:8110`
- Source repo: `feocco/streaming-sessions`
- Image: `ghcr.io/feocco/streaming-sessions:latest`

The service runs API and materializer containers. The materializer projects
session snapshot records from Kafka into Postgres for the API and CLI.

The Codex collector container was removed on 2026-12-07 because Codex is no
longer in use. Existing snapshots in Postgres and Kafka are unchanged, and
`data/collector_state.sqlite` stays in the nightly backup. To restore
collection, revert the commit that removed `streaming-sessions-collector`
and mount the host Codex directory from the Mac mini private overlay.

Secrets:

- `STREAMING_SESSIONS_API_TOKEN`
- `DATABASE_URL`
