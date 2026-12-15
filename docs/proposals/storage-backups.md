# Proposal: scheduled backups, then maybe a shared Postgres

Status: scheduled backups shipped. This page keeps the original shape.
Shared Postgres stays deferred. The live inventory is `docs/storage-guide.md`.
The schedule is `services/homelab-backup/README.md`.

## 1. Scheduled backups (original shape)

This is the shape that was proposed. It is not a plan to build another
backup system. The live service already writes the weekly archive to S3
`db-backups/`.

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

The service and the S3 archive shipped. Writing to S3 uses the existing
bucket and lifecycle.

## 2. Shared Postgres (deferred)

Trigger: a second new service needs Postgres, or a feature outgrows SQLite.

Shape: one `homelab-postgres` (current major version, pinned by digest)
on the Mac mini Docker network, no published port. Each service gets its own
database and role, created by a checked-in script from the `storage:`
declaration, with the password in Actions secrets. Existing upstream-app
databases (Authentik, Mealie, Pirate Radio, streaming-sessions) stay where
they are. Moving any of them is a separate major-tier migration.

Tier: the new instance is normal ops. Moving existing data into it is major.
