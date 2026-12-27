# homelab-backup

Backups of every store declared under `storage:` in a service's `ops.yaml`.
The same `backup.py` runs in two containers:

- `homelab-backup` (Mac mini, `BACKUP_ROLE=mac`) takes the backups.
- `homelab-backup-nas` (NAS, `BACKUP_ROLE=nas`) holds the primary copy,
  sends the weekly off-site archive to S3 (zstd -19 for databases and text, zstd -3 for media that does not compress), and runs the restore drills.

See `docs/storage-guide.md` for which store to use and
`docs/proposals/storage-backups.md` for the original design.

## Schedule

| When (America/New_York) | Where | What |
| --- | --- | --- |
| Nightly 03:30 | Mac mini | Postgres: `docker exec <db> pg_dump -Fc -Z0` piped through zstd. SQLite: online backup API, `PRAGMA integrity_check`, zstd. Row counts go in the manifest. |
| Sundays 03:30 | Mac mini | `files:` stores: tar + zstd (file count and bytes in the manifest). |
| Nightly 03:30 | Mac mini | `files:` stores named in `BACKUP_NIGHTLY_FILES` (comma-separated `service/name`; default in `.env.config`: `homelab-functions/pebble-audio`), so the NAS pulls them the same night. Remove a name to put that store back on the weekly run. |
| Always | Mac mini | Keeps the last `BACKUP_KEEP_LOCAL` (3) copies per store. Serves them on port 8108 (tailnet via tailscale serve) to the NAS with a bearer token. |
| Nightly 04:30 | NAS | Pull every new backup (sha256 checked), back up the NAS's own `files:` stores, prune with GFS `BACKUP_GFS` (14 daily, 8 weekly, 12 monthly). |
| Sundays 04:30 | NAS | One tar of the latest copy of every store not marked `nas-only`, zstd -19, age-encrypted, PUT to `s3://<bucket>/db-backups/weekly/` (or `monthly/` on the first Sunday) as `BACKUP_S3_STORAGE_CLASS` (Glacier Instant Retrieval by default) with SSE-S3. |
| 1st of the month | NAS | Restore drill from the NAS copy. |
| 1st of Jan, Apr, Jul, Oct | NAS | Restore drill from the latest S3 archive (download, decrypt, decompress, drill). |

Drills: SQLite must match row counts exactly and pass `integrity_check`.
Postgres restores into a throwaway container from the same image with no
network, deleted afterwards; counts must match within 1%. Files must match
file count and bytes. Every run writes a homelab-functions workflow report,
including a successful nightly backup. A failed run also sends one phone
notification. `GET /health` returns 503 when `last_backup_utc` is older than
30 hours (`BACKUP_STALE_HOURS`) or the homelab-functions URL and token are
unset, so the existing blackbox probe pages. A container that has not
finished a backup yet, or whose stamp cannot be parsed, stays 200.

## Commands

`docker exec homelab-backup python /src/backup.py ...` on the Mac mini, or
`docker exec homelab-backup-nas env PYTHONPATH=/opt/pydeps python /src/backup.py ...` on the NAS:

| Command | Does |
| --- | --- |
| `list` | Show the store inventory |
| `backup [--store S] [--files]` | Back up now (Mac mini: add `--files` for `files:` stores) |
| `pull` | NAS: pull new backups now |
| `offsite [--monthly]` | NAS: build and upload the S3 archive now |
| `drill [--store S] [--source local\|s3]` | Restore drill now |
| `restore --store S --to PATH` | Write the latest backup, decompressed, to PATH (SQLite file, `pg_restore` dump or tar). Never overwrites. |

Restoring over a live store is a manual, major-tier step: stop the owning
service, restore into an empty file, database or directory, then point the
service at it. To restore from S3 by hand: download the object, decrypt it
with the age identity (`age -d -i key.txt`), then `zstd -d | tar -x`; each
store has its raw file and manifest inside.

## Adding a store

Add a line to the owning service's `ops.yaml`, then regenerate:

    storage:
      - sqlite:data/<file>.sqlite3
      - postgres:<container>:<database>:<user>
      - files:data/<dir or file>            # weekly on the Mac mini (nightly if in BACKUP_NIGHTLY_FILES), nightly on the NAS
      - files:data/<dir>:nas-only           # never sent to S3 (sensitive or worthless off-site)

    scripts/generate-backup-inventory

SQLite and files stores also need a volume in the backup container's
`docker-compose.yml`. Mount the directory that holds the store
(`../<service>/<dir>:/stores/<service>/<dir>`, `:ro` for files). A file
store such as `files:data/state.json` mounts that parent directory, not
the file. A single-file bind pins the inode and goes stale when the file
is replaced. NAS services support `files:` only.
`scripts/tests/check-homelab-backup` fails if the mount is missing or is a
single file.

## Secrets

All optional:

- `HOMELAB_BACKUP__BACKUP_PULL_TOKEN` and `HOMELAB_BACKUP_NAS__BACKUP_PULL_TOKEN`:
  the same random value. Without it the pull API refuses everything.
- `HOMELAB_BACKUP_NAS__AWS_ACCESS_KEY_ID` and `__AWS_SECRET_ACCESS_KEY`:
  a writer that may only put and get under `db-backups/`. The bucket name is the Actions **variable** `HOMELAB_BACKUP_NAS__BACKUP_S3_BUCKET` (`optional_vars`), not a secret.
- `HOMELAB_BACKUP_NAS__BACKUP_AGE_IDENTITY` (private key, read only by the
  quarterly S3 drill). The public key, `BACKUP_AGE_RECIPIENT`, is in
  `services/homelab-backup-nas/.env.config`.
  A recovery copy of the identity lives in the owner's password vault; without
  it the S3 archives cannot be read.
- `HOMELAB_FUNCTIONS_TOKEN` on both for alerts and workflow reports. Without
  the URL and token, backups still run and `/health` returns 503.

## Security

The pull API listens on 127.0.0.1:8108 and the tailnet (tailscale serve),
needs the bearer token for everything but `/health`, serves only files that
match `<stamp>.<ext>` inside a store directory, and is read-only. Both
containers mount the Docker socket, which is root-equivalent on the host: the
Mac mini one only execs `pg_dump` and `psql`; drills only create containers
labeled `homelab-backup-drill` with no network. Backups contain application
data, including Authentik's; the NAS copy is plain (on the NAS volume), the S3
copy is encrypted on the NAS before upload.

`homelab-backup-nas` installs `pyrage` (age) at start from
`services/homelab-backup/requirements-nas.txt` with pinned hashes,
wheels only, no dependencies.
