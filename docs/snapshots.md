# Snapshots and restores

Backups (see the [storage guide](storage-guide.md)) cover databases and declared
data stores. Snapshots cover everything else on the hosts: untracked files,
leftover `.env` copies, and "I deleted it an hour ago". Neither host had
snapshots before the December 4, 2026 runtime prune incident
([eng-gates#43](https://github.com/feocco/eng-gates/issues/43)).

## What exists (December 4, 2026)

| Host | What | Schedule | Retention | Where |
| --- | --- | --- | --- | --- |
| nasfeo | Btrfs share snapshots of `docker` (runtime checkout, backup data, runner dirs) and `home-assistant-backup` | Hourly at minute 07, skipped 03:00 to 05:59 | 24 hourly, 14 daily (06:07), 8 weekly (Sunday 06:07) | `/volume1/@sharesnap/<share>/GMT-*` |
| macmini | APFS local snapshots of the Data volume, taken by a login-user LaunchAgent (no root) | Every 10 minutes it checks; a snapshot is taken when the newest is 55 minutes old | Newest 24, thinned early when free space falls below 30 GB | `tmutil listlocalsnapshots /` |
| nasfeo | `TimeMachine` shared folder for the Mac mini, 750 GB quota, SMB Time Machine on, user `timemachine` limited to that share | Time Machine's own hourly | Time Machine's own | `/volume1/TimeMachine` |

Cost: $0. The NAS volume has about 3.4 TB free. Snapshots are copy-on-write, so
they only hold blocks that changed.

**Collision rule.** homelab-backup runs at 03:30 on the Mac mini and 04:30 on the
NAS (weekly S3 upload and monthly drills on top). The NAS snapshot task creates
and prunes nothing from 03:00 to 05:59, so it never overlaps that window.

**Mac mini space guard.** The Mac mini disk runs about 80 percent full.
`hl-mac-snapshot` deletes local snapshots, oldest first, whenever free space on
the Data volume is below 30 GB, until it is at least 35 GB, and takes no new
snapshot until then. It covers every `com.apple.TimeMachine.*` local snapshot,
including ones Time Machine makes. The OrbStack VM disk and the live Postgres
data directories are excluded from Time Machine copies (the databases are
dumped nightly by homelab-backup); snapshots still contain them, which is why the
guard exists.

## Restore

### One file or folder on the NAS

Snapshots are read-only copies under `/volume1/@sharesnap/<share>/`. List them,
then copy back with sudo (do not restore a whole share while services run).

```sh
sudo synosharesnapshot list docker desc=hl-hourly
sudo cp -a /volume1/@sharesnap/docker/GMT-05-2026.12.04-21.12.47/homelab-config/<path> /volume1/docker/homelab-config/<path>
```

### One file on the Mac mini

```sh
tmutil listlocalsnapshots /                       # com.apple.TimeMachine.<date>.local
mkdir -p /tmp/snapmnt
mount_apfs -o rdonly,nobrowse -s com.apple.TimeMachine.<date>.local /System/Volumes/Data /tmp/snapmnt
cp -p "/tmp/snapmnt${HOME}/<path>" "${HOME}/<path>"
umount /tmp/snapmnt
```

### Whole Mac mini

From the Time Machine backup on the NAS, in macOS Recovery.

### Databases

Keep using homelab-backup dumps. A snapshot of a running Postgres is
crash-consistent, not a replacement for `pg_dump`.

## Restore test

Run after any change to the schedule. Use a canary, never a whole-share restore.

1. Write `snapshot-canary/hello.txt` under `/volume1/docker` (NAS) and `~` (Mac).
2. Take a snapshot (`synosharesnapshot create docker desc=hl-canary-test`, `tmutil localsnapshot`).
3. Delete the canary.
4. Copy it back from the snapshot as above and compare `sha256sum`.
5. Remove the canary, the test snapshot (`synosharesnapshot delete`, `tmutil deletelocalsnapshots <date>`).

## Time Machine to the NAS

The target is ready. Attaching it needs an administrator password on the Mac
mini (`tmutil setdestination` requires root; encryption is chosen in System
Settings).

1. System Settings, General, Time Machine, Add Backup Disk, pick `TimeMachine` on nasfeo.
2. Sign in as `timemachine`. Turn on Encrypt Backup and set the encryption password.
3. Store both passwords in the owner's password vault.
4. After the first backup (about 90 GB), check free space with `df -h /System/Volumes/Data`.

The `timemachine` user is denied on the `docker` share with
`synoshare --setuser docker NA + timemachine`. Without that, `everyone` has read
access on the `docker` share's ACL and any NAS user could read it over SMB.

## Rollback

- NAS: delete DSM Task Scheduler task `hl-snapshot hourly (docker, home-assistant-backup)`, then
  `sudo synosharesnapshot delete <share> <snapshot>` for each snapshot; remove
  `/usr/local/bin/hl-snapshot`.
- NAS Time Machine: turn off Time Machine in File Services, SMB, Advanced; delete the
  `timemachine` user and the `TimeMachine` share; `synoshare --setuser docker NA - timemachine`.
- Mac mini: `launchctl bootout gui/$(id -u)/com.homelab.mac-snapshot`, remove the
  plist and `~/homelab-ops`, `tmutil deletelocalsnapshots <date>` for each snapshot.

## Scripts

Both live outside the repo checkout on purpose, so the runtime prune never touches them.
The NAS copy is `/usr/local/bin/hl-snapshot` (run by DSM Task Scheduler as root). The
Mac mini copy is `~/homelab-ops/bin/hl-mac-snapshot` (run by
`~/Library/LaunchAgents/com.homelab.mac-snapshot.plist`, `StartInterval` 600).

### hl-snapshot (nasfeo)

```bash
#!/bin/bash
# hl-snapshot: tiered Btrfs share snapshots for nasfeo (DSM 6.2, no Snapshot Replication package).
# Runs hourly from DSM Task Scheduler at minute 07 as root: hl-snapshot tick
# Tiers (retention): hourly 24, daily 14 (06:xx), weekly 8 (Sunday 06:xx).
# Skips 03:00-05:59 so it never overlaps homelab-backup (Mac 03:30, NAS pull/prune 04:30).
# Snapshots live in /volume1/@sharesnap/<share>/GMT-*; restore by copying files back.
export PATH=/usr/syno/bin:/usr/syno/sbin:/usr/sbin:/usr/bin:/sbin:/bin
SHARES="docker home-assistant-backup"
KEEP_hourly=${HL_KEEP_HOURLY:-24}; KEEP_daily=${HL_KEEP_DAILY:-14}; KEEP_weekly=${HL_KEEP_WEEKLY:-8}
MIN_FREE_GB=${HL_MIN_FREE_GB:-200}
LOG=/var/log/hl-snapshot.log
log(){ echo "$(date '+%F %T') $*" >> "$LOG"; }
trim(){ [ "$(wc -l < "$LOG" 2>/dev/null || echo 0)" -gt 2000 ] && tail -n 1000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"; return 0; }

list_tier(){ # oldest first
  synosharesnapshot list "$1" "desc=hl-$2" 2>/dev/null | grep '^GMT' \
   | awk '{k=$0; sub(/^GMT-[0-9]+-/,"",k); print k" "$0}' | sort | awk '{print $2}'
}
prune(){ # share tier keep
  local n; n=$(list_tier "$1" "$2" | wc -l)
  [ "$n" -le "$3" ] && return 0
  list_tier "$1" "$2" | head -n $((n-$3)) | while read -r s; do
    synosharesnapshot delete "$1" "$s" >/dev/null 2>&1 && log "pruned $1 $2 $s" || log "WARN prune failed $1 $2 $s"
  done
}
take(){ # share tier
  local out; out=$(synosharesnapshot create "$1" "desc=hl-$2" 2>&1) \
    && log "created $1 $2: $out" || log "ERROR create $1 $2: $out"
}

case "$1" in
  tick)
    h=${HL_TEST_HOUR:-$((10#$(date +%H)))}; dow=${HL_TEST_DOW:-$(date +%w)}
    if [ "$h" -ge 3 ] && [ "$h" -le 5 ]; then exit 0; fi
    free_gb=$(df -BG --output=avail /volume1 | tail -1 | tr -dc 0-9)
    if [ "${free_gb:-0}" -lt "$MIN_FREE_GB" ]; then log "SKIP low space ${free_gb}G free"; exit 1; fi
    tiers="hourly"; [ "$h" -eq 6 ] && tiers="hourly daily"; [ "$h" -eq 6 ] && [ "$dow" -eq 0 ] && tiers="hourly daily weekly"
    for s in $SHARES; do
      for t in $tiers; do take "$s" "$t"; done
      for t in hourly daily weekly; do k=KEEP_$t; prune "$s" "$t" "${!k}"; done
    done
    trim ;;
  list) for s in $SHARES; do echo "== $s"; for t in hourly daily weekly; do echo "-- $t: $(list_tier "$s" "$t" | wc -l)"; done; done ;;
  *) echo "usage: $0 tick|list" >&2; exit 2 ;;
esac
```

### hl-mac-snapshot (macmini)

```bash
#!/bin/bash
# hl-mac-snapshot: hourly APFS local snapshots of the Mac mini Data volume, run as the login user (no root).
# Run by launchd every 10 minutes: hl-mac-snapshot tick
#  - guard: if free space < HL_LOW_GB, delete oldest local snapshots until free >= HL_OK_GB (no new snapshot that tick)
#  - snapshot: `tmutil localsnapshot` when the newest one is >= 55 minutes old
#  - retention: newest HL_KEEP (24) snapshots
# Covers all com.apple.TimeMachine.* local snapshots, including ones Time Machine makes.
# Restore: see docs/storage-guide.md ("Snapshots and restores").
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
VOL=/System/Volumes/Data
KEEP=${HL_KEEP:-24}; LOW_GB=${HL_LOW_GB:-30}; OK_GB=${HL_OK_GB:-35}; MIN_AGE_S=${HL_MIN_AGE_S:-3300}
LOG=${HL_LOG:-$HOME/homelab-ops/logs/hl-mac-snapshot.log}
mkdir -p "$(dirname "$LOG")"
log(){ echo "$(date '+%F %T') $*" >> "$LOG"; }
trim(){ [ "$(wc -l < "$LOG")" -gt 2000 ] && tail -n 1000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"; return 0; }
free_gb(){ df -g "$VOL" | awk 'NR==2{print $4}'; }
dates(){ tmutil listlocalsnapshotdates / 2>/dev/null | grep -E '^[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{6}$' | sort; }
epoch(){ date -j -f '%Y-%m-%d-%H%M%S' "$1" +%s 2>/dev/null; }
del(){ tmutil deletelocalsnapshots "$1" >/dev/null 2>&1 && log "deleted $1 ($2)" || log "WARN delete failed $1"; }

case "$1" in
  tick)
    low=0
    if [ "$(free_gb)" -lt "$LOW_GB" ]; then
      low=1; log "GUARD free=$(free_gb)G < ${LOW_GB}G: thinning snapshots"
      for d in $(dates); do
        [ "$(free_gb)" -ge "$OK_GB" ] && break
        del "$d" guard
      done
      log "GUARD done free=$(free_gb)G snapshots=$(dates | wc -l | tr -d ' ')"
    fi
    if [ "$low" -eq 0 ]; then
      newest=$(dates | tail -1); age=999999
      [ -n "$newest" ] && age=$(( $(date +%s) - $(epoch "$newest") ))
      if [ "$age" -ge "$MIN_AGE_S" ]; then
        out=$(tmutil localsnapshot 2>&1) && log "created: ${out##*date: } free=$(free_gb)G" || log "ERROR create: $out"
      fi
      n=$(dates | wc -l | tr -d ' ')
      if [ "$n" -gt "$KEEP" ]; then
        dates | head -n $((n-KEEP)) | while read -r d; do del "$d" retention; done
      fi
    fi
    trim ;;
  list) echo "free: $(free_gb)G (guard below ${LOW_GB}G)"; echo "snapshots: $(dates | wc -l | tr -d ' ')"; dates ;;
  *) echo "usage: $0 tick|list" >&2; exit 2 ;;
esac
```
