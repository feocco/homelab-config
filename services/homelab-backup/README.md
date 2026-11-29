# homelab-backup

Nightly backups of every store declared under `storage:` in a service's
`ops.yaml`, with a monthly restore drill. See `docs/storage-guide.md` for
which store to use and `docs/proposals/storage-backups.md` for the design.

## What it does

- **Nightly at `BACKUP_AT` (03:30, America/New_York):** for each store in
  `stores.json`:
  - Postgres: `docker exec <container> pg_dump -Fc`, so the dump always uses
    the server's own `pg_dump`. Row counts per table are recorded first.
  - SQLite: online backup API on the mounted data directory (`mode=ro`),
    `PRAGMA integrity_check` on the copy, row counts, gzip.
  - Writes `<UTC stamp>.<ext>` and `<UTC stamp>.manifest.json` (size,
    sha256, counts) under `data/<service>/<store>/`, keeps
    `BACKUP_KEEP_LOCAL` (7) copies, and uploads both files to
    `s3://<bucket>/db-backups/<service>/<store>/` with SSE-S3 when the S3
    settings are present. The bucket's lifecycle keeps them 365 days.
- **Restore drill on day `BACKUP_DRILL_DAY` (1st) of each month:** for every
  store, fetch the latest backup (from S3 when configured, else local),
  check its sha256, restore it to a scratch place, and compare row counts with
  the manifest. SQLite restores to a temp file and must match exactly.
  Postgres restores into a throwaway container from the same image with no
  network, which is deleted afterwards; counts must match within 1%.
- Failures send one phone notification through homelab-functions. Every drill
  is recorded with `record_workflow_report` (`homelab-backup-drill`).

## Commands

Run inside the container (`docker exec homelab-backup python /app/backup.py ...`):

| Command | Does |
| --- | --- |
| `list` | Show the store inventory |
| `backup [--store S]` | Back up now |
| `drill [--store S] [--local]` | Restore drill now |
| `restore --store S --to PATH` | SQLite: write the latest backup to PATH. Postgres: copy the dump to PATH for `pg_restore`. Never overwrites. |

Restoring over a live database is a manual, major-tier step: stop the owning
service, restore into an empty file or database, then point the service at it.

## Adding a store

Add a line to the owning service's `ops.yaml`, then regenerate:

    storage:
      - sqlite:data/<file>.sqlite3
      - postgres:<container>:<database>:<user>

    scripts/generate-backup-inventory

A new SQLite directory also needs a volume in `docker-compose.yml`
(`../<service>/<dir>:/stores/<service>/<dir>`).
`scripts/tests/check-homelab-backup` fails if either is missing.

## Secrets

All optional, set as `HOMELAB_BACKUP__*` Actions secrets: `AWS_ACCESS_KEY_ID`,
`AWS_SECRET_ACCESS_KEY`, `BACKUP_S3_BUCKET` (the writer may only put and get
under `db-backups/`), and `HOMELAB_FUNCTIONS_TOKEN` for alerts. Without the
S3 settings, backups stay local.

## Security

No ports. The Docker socket is mounted to run `pg_dump` and the drill
containers, which is root-equivalent on the host; the code only execs
`pg_dump`, `psql`, `pg_isready` and `pg_restore`, and only creates containers
labeled `homelab-backup-drill`. Backups contain application data, including
Authentik's; they stay on the host and in the private bucket.
