# nasfeo desired state

This is the written desired state for nasfeo. `scripts/nasfeo-drift` checks it.
The machine-readable copy is `hosts/nasfeo/desired-state.yaml`.

The Mac mini runner runs the check every 30 minutes. The check still reports
when the NAS is down, because it does not run on nasfeo.

SSH uses the Mac mini runner's existing host config for `nasfeo`. Set
`NASFEO_SSH_USER` on that runner only when the config does not already
choose the user.

## Host

- DSM web UI on port 5000 returns HTTP 200.
- `/volume1` is writable.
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
- Moments

Package Center trust level is Synology-only.

The checker starts a stopped package. It does not install a missing package
and it does not downgrade a package.

## Tailnet and runner

- Tailnet node `nasfeo` is online.
- Key expiry for that node is disabled.
- GitHub runner `nasfeo-homelab` is online with labels `self-hosted`,
  `nasfeo`, `docker`, and `homelab`.

If the GitHub runners API returns 403, the checker treats the runner
container `github-runner-homelab` as the live signal and still requires the
labels declared in `github-runner/docker-compose.yml`.

## Containers

Every enabled service in `hosts/nasfeo/services.yaml` is running. If a
container has a health check, that check is healthy. The runner container
`github-runner-homelab` is included.

A missing managed container is redeployed through the Deploy workflow.
A stopped container is started.

## Schedules and photos

- DSM Task Scheduler task `hl-snapshot hourly` is enabled.
- DSM Task Scheduler task `hl-runner-watchdog` is enabled.
- Photo share `/volume1/photo` exists and is not empty.

## Remediation

Remediation starts only after 2 consecutive failed runs. Each incident may
try at most 3 times. The checker skips remediation when:

- a maintenance file exists
- a Deploy workflow run is in progress
- `--dry-run` is set

Allowed actions:

- start a stopped package
- start a stopped container
- restart the runner container only when it is idle
- dispatch the Deploy workflow for a missing managed container
- disable Tailscale key expiry through the Tailscale API

Forbidden actions:

- delete or overwrite data
- downgrade packages
- restore large datasets
- install missing packages

Joe is notified through homelab-functions `notify_joe` with
`source_bot` set to `Engineer Bot` only when remediation fails.

## Pause the checker

Create the maintenance file on the Mac mini runner, or the NAS watchdog
maintenance file named in the YAML spec. Remove the file to resume.
