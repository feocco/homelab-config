# homelab-backup-nas

The NAS side of homelab backups: the primary copy (GFS retention), the NAS's
own `files:` stores, the weekly encrypted archive to S3 and the restore
drills. It runs `services/homelab-backup/backup.py` with `BACKUP_ROLE=nas`;
see `services/homelab-backup/README.md` for the schedule, commands, secrets
and security notes.

Backups live in `data/` next to this file on the NAS
(`<deploy base>/services/homelab-backup-nas/data`).
