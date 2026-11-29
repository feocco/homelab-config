# Proposal: scheduled backups, then maybe a shared Postgres

Status: proposal. Nothing here is deployed.

## 1. Scheduled backups (recommended next)

Problem: no store has a scheduled backup or a tested restore. The S3
`db-backups/` prefix has a 365-day lifecycle but nothing writes to it.

Shape:

- Each service declares its stores in `ops.yaml`, for example
  `storage: [{kind: sqlite, path: data/notifications.sqlite3}]` or
  `{kind: postgres, container: mealie-postgres, database: mealie}`.
  A validator in `test-deploy-tooling` checks the field.
- A small `homelab-backup` job on the Mac mini runs nightly: `sqlite3
  .backup` for SQLite and `pg_dump -Fc` for Postgres, compresses, keeps 7
  local copies, and uploads to S3 `db-backups/<service>/` with the existing
  scoped writer credentials.
- A monthly restore drill restores one random store into a throwaway
  container, runs a row-count or health query, and records the result through
  homelab-functions `record_workflow_report`. A failed drill sends a phone notification.
- Prometheus scrapes last-success timestamps so Grafana and the SRE agent see
  a stale backup.

Tier: new service and new secret mapping are normal ops. Writing to S3 uses
an existing bucket and lifecycle.

## 2. Shared Postgres (deferred)

Trigger: a second new service needs Postgres, or a feature outgrows SQLite.

Shape: one `homelab-postgres` (current major version, pinned by digest)
on the Mac mini Docker network, no published port. Each service gets its own
database and role, created by a checked-in script from the `storage:`
declaration, with the password in Actions secrets. Existing upstream-app
databases (Authentik, Mealie, Pirate Radio, streaming-sessions) stay where
they are. Moving any of them is a separate major-tier migration.

Tier: the new instance is normal ops once scheduled backups exist. Moving
existing data into it is major.
