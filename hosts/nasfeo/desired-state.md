# nasfeo desired state

This is the written desired state for nasfeo. `scripts/nasfeo-drift` checks it.
The machine-readable copy is `hosts/nasfeo/desired-state.yaml`.
The checker reads that file and `hosts/nasfeo/services.yaml` with the
Python standard library. The Mac mini runner does not need PyYAML.

The Mac mini runner runs the check every 30 minutes. The check still reports
when the NAS is down, because it does not run on nasfeo.

SSH uses the Mac mini runner's existing host config for `nasfeo` and
requires a known host key. Set `NASFEO_SSH_USER` on that runner only when
the config does not already choose the user.

The drift key must be present and SSH must work. That is the
`drift-ssh-access` check. If SSH fails on every address, the checker
reports one loud failure with the reason (`auth refused`, `host key
mismatch`, or `key missing`) and does not mark every SSH-dependent check
as failed.

## Host

- DSM web UI on port 5000 returns HTTP 200.
- `/volume1` is mounted read-write. The checker reads `/proc/mounts`.
  `/volume1` is owned by root, so a write test as the SSH user is not
  the signal.
- RAID reports healthy (`[UU]` in `/proc/mdstat`, no failed disks).

## Packages

These Package Center packages are installed and running:

- Tailscale
- Docker
- Git
- CodecPack
- Node.js (any `Node.js` package id)
- PHP 7.4
- Synology Application Service
- Photo Station
- Moments (package id `SynologyMoments`)

Package Center trust level is Synology-only. The checker reads
`pkg_source_trust_level` from `/etc/synoinfo.conf` by parsing `key="value"`.
Value `0` is Synology-only. A failed remote read reports the exit code.
A missing key is a checker error. Synology package commands use
`/usr/syno/bin/synopkg`, because that directory is not on the SSH PATH.

The checker starts a package only after `/usr/syno/bin/synopkg status`
confirms it is stopped. A status string such as `not started` is stopped. On DSM 6.2.4,
`synopkg status` exits 4 and prints `package status is stopped but unit is
active` with `Status: [310]` while the package is running. The checker
treats the package as running only when the exit code is 4 and the output
contains both `[310]` and `unit is active`. It does not install a
missing package and it does not downgrade a package.

## Tailnet and runner

- Tailnet node `nasfeo` is online: the Tailscale API returns exactly one
  matching device, `connectedToControl` is present and true, and `lastSeen`
  is present and no older than 15 minutes.
- Key expiry for that node is disabled.
- GitHub runner `nasfeo-homelab` is online with labels `self-hosted`,
  `nasfeo`, `docker`, and `homelab`.

If the GitHub runners API returns 403, the checker treats the runner
container `github-runner-homelab` as the live signal, reads only `LABELS`,
and still requires the labels declared in
`github-runner/docker-compose.yml`. Any other runners API error fails the
check. Public logs print the container state, never the container
environment.

## Containers

Every enabled service in `hosts/nasfeo/services.yaml` is running. If a
container has a health check, that check is healthy. The runner container
`github-runner-homelab` is included.

Docker commands on the NAS run as `sudo -n /usr/local/bin/docker`, because
`docker` is not on the SSH PATH and the socket is root-only.

A managed container is redeployed through the Deploy workflow only when
`docker inspect` reports that the container does not exist. Any other
inspect error is unknown and takes no action. A stopped container is
started. The checker does not dispatch Deploy while the nasfeo runner is
offline, because that job runs on the nasfeo runner.

## Schedules and photos

- DSM Task Scheduler task `hl-snapshot hourly (docker, home-assistant-backup)`
  is enabled in `/usr/syno/etc/scheduled_tasks` (`state=enabled`). The
  checker matches that exact name.
- DSM Task Scheduler task `hl-runner-watchdog` is enabled in that same
  file.
- Photo share `/volume1/photo` exists and is not empty.

## Remediation

Each check remediates only after that check has failed 2 consecutive
runs. A new failure during an open incident waits for its own two runs.
Each check may try at most 3 times. The checker skips remediation when:

- a maintenance file exists
- the maintenance state cannot be read
- a Deploy workflow run is in progress
- the Deploy workflow state cannot be read
- `--dry-run` is set

A check that stays failed for 5 consecutive runs sends one notice,
whether remediation ran, was skipped, or waited behind a Deploy.

Allowed actions:

- start a stopped package
- start a stopped container
- restart the runner container only when a successful `docker top` listing
  shows it idle
- dispatch the Deploy workflow for a confirmed missing managed container,
  one dispatch at a time, with a saved cooldown
- disable Tailscale key expiry through the Tailscale API when exactly one
  device matches

Forbidden actions:

- delete or overwrite data
- downgrade packages
- restore large datasets
- install missing packages

Joe is notified through homelab-functions `notify_joe` with
`source_bot` set to `Engineer Bot` after a check has failed for 5
consecutive runs. The checker sends one notice for the checks that are
due, marks a check notified only when that notice is delivered, and
retries only when delivery failed. A later, different failure gets its
own notice.

## Pause the checker

Create the maintenance file on the Mac mini runner, or the NAS watchdog
maintenance file named in the YAML spec. Remove the file to resume.
