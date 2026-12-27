# Decommission a service

Use this when a service is already retired and you need every remaining trace
gone. The lever is `scripts/homelab-decommission`. It is the counterpart of
`scripts/authentik-sa app onboard`.

Onboarding adds a service in a repeatable order. Decommission inventories the
same surfaces, then removes them. Plan is the default. Nothing mutates until
you pass `--apply`.

## Run plan, read it, apply, verify

1. Run the read-only plan.

```bash
./scripts/homelab-decommission <service> --plan
```

2. Read the table. Each row is one surface, what the tool found, and the
   action it would take. `unchecked` means the path or live API was not
   reachable from this machine. A missing runtime root, declared backup
   data dir, host home, or box-secrets root is `unchecked`. An unreadable
   secrets root, secrets subfolder, or deploy-state folder is also
   `unchecked`. `none` means the path was checked and empty. Do not treat
   `unchecked` as gone.
   Backup copies come from the `homelab-backup` service `/app/data` bind
   in the runtime compose file, resolved the same way deploy resolves it.
   Another service's `/app/data` bind does not count. A missing
   `homelab-backup` service is `unchecked`. If
   `services/homelab-backup/data` still exists at a different path, that
   leftover dir is a separate surface. A `state.json` that is corrupt,
   unreadable, or not a JSON object is `unchecked`.

3. Take a backup directory the tool can write. `--apply` refuses unless that
   backup exists, its size and checksum are recorded, and a restore smoke
   test extracted the archive.

```bash
./scripts/homelab-decommission <service> --apply --backup-dir /path/to/backup
```

`--remove` is the default end state: zero traces. `--keep-data` archives
runtime data to `--archive-to`, records the backup in
`hosts/retired-services.yaml`, then removes everything else.
`hosts/<host>/retired-services.yaml` stays. Deploy uses that list to
compose-down leftover stacks.

4. Verify. `--verify` uses three exit codes. Exit 0 means every surface was
   checked and no leftovers remain. It prints `verify: zero traces`. Exit 1
   means leftovers remain, and the tool names each leftover. Unchecked
   surfaces are listed in the same run. Leftovers win, so the exit is 1
   even when a declared path is missing or unreadable. Exit 2 means
   leftovers are gone and at least one surface is unchecked. It prints
   `verify: incomplete` and lists each unchecked surface with the reason.
   An unexpected exception also exits 2. Unchecked is not gone. Exit 2 is
   incomplete, not a pass.

`--offline` skips live API and `gh` lookups and reads `--live-dir`
fixtures instead. With `--offline`, a missing DNS, Actions secrets, or
code-search fixture is `unchecked`.

```bash
./scripts/homelab-decommission <service> --verify
```

Git edits go through a draft pull request the tool opens. The tool never
pushes to `main`. Live `--apply` runs only on the Docker host.

## What the plan inventories

The plan checks git on the current checkout and live state when it can reach
it:

- service directory and host enablement
- Compose stacks, Tailscale serve, Caddy source
- Authentik blueprints and live objects
- DNS (`route_dns` names plus a DoH lookup)
- Prometheus scrape and blackbox targets, and the loaded Prometheus config
  compared by job names, targets, and service labels
- Grafana rules in provisioning files and in the Grafana DB
- SRE, smoke-signal, log-watcher, and Homepage catalogs
- generated and hand-written docs pages
- deploy workflow choices and Actions secret names
- host overlay key names (never values) and box secret files
- runtime dirs, deploy state, image history, named volumes, containers,
  local images, dangling images, and homelab-backup copies from the
  runtime compose `/app/data` bind, plus a leftover
  `services/homelab-backup/data` dir when that path still exists
- GHCR package. A token without `read:packages` is `unchecked`
- app repo state, open PRs, other-repo hits from a paged code search, Home
  Assistant entities from `/api/states`, and developer checkouts under
  `~/Documents` and `~/.cursor/projects`

Live Authentik, Grafana, and Home Assistant reads take tokens from the
environment, then `$HOME/homelab-private-config/<host>/`, then runtime
`services/*/.env`. The tool never prints those values.
- runtime SRE catalog drift and Homepage catalog leftovers

`--apply` runs in this order: stop and back up, catalog, live objects,
packages, archive the app repo last. Each step reads current state, so a
second run is a no-op.

`--apply` refuses while the service is still enabled on a host. Running this
tool against a service that is still in use is a major change.

`--remove-dev-checkouts` deletes developer checkouts. Without that flag,
`--plan` only reports them.

These git mentions stay on purpose:

- `hosts/macmini/retired-services.yaml` keeps the Streaming Sessions stack
  names so deploy can still compose-down leftovers. `--verify` treats that
  file as the intended record.
- `docs/verification-gaps.md` keeps the Streaming Sessions retirement row as
  verification history.
- Regression tests keep the retired names so a later change cannot bring the
  hostname, docs page, Homepage tile, or leftover stacks back:
  `scripts/tests/check-caddy-routes`, `scripts/tests/check-docs-site`,
  `scripts/tests/check-homepage-catalog`, and
  `scripts/tests/check-stop-removed-services`.
- `feocco/homelab-changelog`, deploy-gate logs, and the incident-worker
  absence test stay as history in those other repos. `--plan` names them.
  `--verify` does not fail on those retained hits. `--apply` does not edit
  other repos.

Merge the deploy reload PR before this decommission lever. That PR reloads
Prometheus, restarts Grafana, copies git-owned runtime config, and recreates
Homepage.

## Why deploy reloads Prometheus and deletes Grafana rules

A scrape-target change used to leave Prometheus running the old config until
someone posted `/-/reload`. Grafana kept a provisioned rule in its DB after
the file dropped it, unless provisioning included `deleteRules`.

Deploy now reloads Prometheus when `prometheus.yml` or `blackbox.yml`
changes, even if the deploy did not name `homelab-monitor`. It then checks
that the loaded config matches the runtime file. Grafana restarts on the
same path when provisioning changes, including `deleteRules`. The Kafka GC
uid stays. The next retirement adds that service's rule uids to
`deleteRules`. After this change merges, deploy from `main` so reload,
restart, and Homepage recreate take effect.

`scripts/sync-runtime-checkout` copies git-owned files under
`services/*/config`. That is how the runtime SRE catalog stops staying a
stale copy. Homepage is force-recreated on deploy so a catalog change does
not leave a cached tile.

Generated docs pages for retired services are deleted by
`scripts/generate-docs-service-index` (PR 211). Decommission inventories
those pages and calls that generator. It does not replace the generator.
