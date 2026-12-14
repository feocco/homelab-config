# Storage guide

Which store holds which data, and the conventions every new store follows.
Bots use this to add storage for new features without waiting on the owner.
The tier rule (what is normal and what is major) lives in the engineering
charter and in `.github/risk-paths.yml`; this page says where data goes.

## Pick a store

| Data | Store | Example today |
| --- | --- | --- |
| One service's own state: settings, queues, small history | Service-owned SQLite file in `services/<service>/data/` | mealie-planner, instacart-history-service, homebox |
| Records several bots read or audit: notifications, actions, workflow reports, feedback, alert state | A table in the homelab-functions ledger (`data/notifications.sqlite3`), reached only through the homelab-functions API | `notifications`, `notification_actions`, `workflow_reports` |
| Relational data with several writers, large volume or an upstream app that requires it | A Postgres database and role for that service | Authentik, Mealie, Pirate Radio, streaming-sessions |
| Events with more than one consumer, or that need replay | A Kafka topic on the existing broker | `ai-sessions.snapshots.v1` |
| Numeric metrics over time | Prometheus (exporter or `/metrics`), charts in Grafana | homelab-monitor |
| Logs | Container stdout. homelab-log-watcher reads them; do not copy logs into a database | all services |
| Files and blobs | `services/<service>/data/` on the host; off-host copies in S3 | Pirate Radio audio, Mealie images |
| Secrets | Actions secrets and host private overlays only. Never in any store above | `POSTGRES_PASSWORD` |

Rules of thumb:

- Start with the smallest store that fits. Most bot features need one SQLite
  table, not a new service.
- If other bots need the data, put it behind the homelab-functions API rather
  than letting them open another service's file.
- Choose Postgres only when SQLite's single writer or file size is the real
  limit, or when an upstream app requires it.
- Kafka is a pipe, not a system of record. Anything that must survive goes to
  SQLite or Postgres as well.

## Conventions

**Naming.** SQLite files are `<service>.sqlite3` or `<purpose>.sqlite3`.
Tables in the shared ledger start with the feature name
(`notification_feedback`, `credit_provider_state`). Postgres databases and
roles are the service name in snake_case. Kafka topics are
`<domain>.<event>.v<N>`; a breaking payload change gets a new `v<N+1>` topic.
Prometheus metrics follow `<service>_<thing>_<unit>`.

**Ownership.** One service owns each store and is the only writer. Its
README gets a short `Data` section that names the files, tables or topics,
the owner, the retention and the backup.

**Migrations.** Each schema change is a numbered migration recorded in a
`schema_migrations` table (or `PRAGMA user_version`). Migrations must be
idempotent and run on process start. Before applying, the service or the
deploy step takes a backup: `sqlite3 <file> ".backup <file>.pre-v<N>"`, or
`pg_dump -Fc` for Postgres. The PR's Rollback section names that backup and
how to restore it.

**Additive is normal tier.** New tables, nullable or defaulted columns,
indexes, a new topic, or a new SQLite file or Postgres database for a new
service ship as normal ops when they follow the migration rule above.
Destructive or lossy changes are major: dropping, renaming or narrowing
tables and columns, rewriting existing rows, `DELETE` or `TRUNCATE` in a
migration, deleting a store or its backups, moving volumes, shortening
retention, or exposing data publicly. Repos with migrations run a
`Destructive migration guard` check that fails on those statements unless
the owner adds the `destructive-change-approved-by-joe` label (homelab-functions first).

**Retention.** Say it up front. Defaults: ledger rows kept indefinitely
(small), Prometheus 30 days (`PROMETHEUS_RETENTION_TIME`), Kafka topics 7
days unless the topic sets `retention.ms`, S3 `deploy-gate/` and `db-backups/`
365 days. Shortening a retention is major tier.

**Backups.** Every store with data you cannot regenerate is declared in its
service's `ops.yaml` (`storage:` with `sqlite:<path>`,
`postgres:<container>:<database>:<user>` or `files:<path>[:nas-only]`).
`homelab-backup` on the Mac mini dumps databases nightly and files weekly and
keeps 3 copies. `homelab-backup-nas` pulls them to the NAS every night, which
is the primary copy (GFS: 14 daily, 8 weekly, 12 monthly), and backs up the
NAS's own `files:` stores. Once a week it uploads one zstd-compressed,
age-encrypted archive of everything not marked `nas-only` to S3 `db-backups/`.
Restore drills run monthly from the NAS and quarterly from S3. See
`services/homelab-backup/README.md`.

**Snapshots.** Backups do not cover untracked files or a bad delete. nasfeo
(`docker` and `home-assistant-backup` shares) and the Mac mini keep hourly
snapshots; schedule, retention, restore steps and the restore test are in
[Snapshots and restores](snapshots.md). Never restore a whole share while services
run; copy single files back.

**Secrets.** Database passwords and connection strings go through
`set-service-secrets` and the host private overlay. Bind database ports to
the Docker network only; never publish them on the tailnet.

## Inventory (November 2026)

| Store | Host | Kind | Backup | Restore tested |
| --- | --- | --- | --- | --- |
| homelab-functions `notifications.sqlite3` (notifications, actions, workflow reports) | Mac mini | SQLite | Nightly (homelab-backup) | Monthly drill |
| homelab-functions `pebble-events.sqlite3` | Mac mini | SQLite | Nightly | Monthly drill |
| homelab-functions `pebble-audio/` (Pebble ring recordings and JSON sidecars, kept permanently, about 11 to 15 MB per hour of speech) | Mac mini | Files | Nightly (`BACKUP_NIGHTLY_FILES`), weekly in the encrypted S3 archive (irreplaceable) | Monthly drill (file count and bytes) |
| homelab-sre-agent `sre-agent.sqlite3` | Mac mini | SQLite | Nightly | Monthly drill |
| mealie-planner, instacart-history-service, homebox, streaming-sessions collector | Mac mini | SQLite | Nightly | Monthly drill |
| authentik-postgres (16) | Mac mini | Postgres | Nightly | Monthly drill |
| mealie-postgres (17) | Mac mini | Postgres | Nightly | Monthly drill |
| pirate-radio-postgres (17) | Mac mini | Postgres | Nightly | Monthly drill |
| streaming-sessions-postgres (18) | Mac mini | Postgres | Nightly | Monthly drill |
| Mealie recipe images and users, Authentik media, Pirate Radio `state.json` | Mac mini | Files | Weekly | Monthly drill (file count and bytes) |
| Pirate Radio audio library | Mac mini | Files | Weekly, NAS only (regenerable, mp3 does not compress) | Monthly drill |
| Pirate Radio `playwright-profile` | Mac mini | Browser cache | Not backed up (re-login with `pirate-radio-reauth-browser`) | n/a |
| nest-web-snapshot `data/profile` | Mac mini | Signed-in Google browser profile | Never backed up or copied (it holds a Google session); sign in again with `POST /signin` | n/a |
| streaming-sessions-kafka (KRaft, auto-create off) | Mac mini | Kafka | Not needed (rebuildable stream) | n/a |
| Prometheus (30d) and Grafana | Mac mini | TSDB and Grafana DB | Dashboards are provisioned from this repo | n/a |
| Smoke signal and tailnet probe `data/` | NAS | Files | Nightly on the NAS (homelab-backup-nas) | Monthly drill |
| Portainer volume | NAS | Docker volume | Not backed up (Portainer config is not the source of truth; deploys come from this repo) | n/a |
| S3 `deploy-gate/`, `db-backups/` | AWS | Object store, 365-day lifecycle | Is itself the off-host copy: one weekly encrypted archive from homelab-backup-nas | Quarterly drill |

There is no Loki and no Redis. Logs stay in Docker; caches stay in process.

## Shared Postgres?

Not now. The four Postgres instances belong to upstream apps that pin
different major versions, and moving their data is a major-tier migration
with little gain. A shared instance would also put Authentik's database next
to experiments. Bot-built features fit SQLite or the homelab-functions ledger
today. The gap that matters is backups. Revisit a shared instance when two
new services need Postgres; the proposal lists the trigger and the shape.
