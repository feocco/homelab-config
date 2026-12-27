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
   action it would take. `unchecked` means the live API was not reachable
   from this machine. Do not treat `unchecked` as gone.

3. Take a backup directory the tool can write. `--apply` refuses unless that
   backup exists, its size and checksum are recorded, and a restore smoke
   test extracted the archive.

```bash
./scripts/homelab-decommission <service> --apply --backup-dir /path/to/backup
```

`--remove` is the default end state: zero traces. `--keep-data` archives
runtime data to `--archive-to`, records the backup in
`hosts/retired-services.yaml`, then removes everything else.

4. Verify. `--verify` exits non-zero and names each leftover.

```bash
./scripts/homelab-decommission <service> --verify
```

Git edits stay in the working tree. Open a normal pull request. The tool
does not push.

## What the plan inventories

The plan checks git on the current checkout and live state when it can reach
it:

- service directory and host enablement
- Compose stacks, Tailscale serve, Caddy source
- Authentik blueprints and live objects
- DNS (`route_dns` names plus a DoH lookup)
- Prometheus scrape and blackbox targets, and the loaded Prometheus config
- Grafana rules in provisioning files and in the Grafana DB
- SRE, smoke-signal, log-watcher, and Homepage catalogs
- generated and hand-written docs pages
- deploy workflow choices and Actions secret names
- host overlay key names (never values) and box secret files
- runtime dirs, named volumes, containers, local images, GHCR package
- app repo state, open PRs, other-repo code search, Home Assistant entities

`--apply` runs in this order: stop and back up, catalog, live objects,
packages, archive the app repo last. Each step reads current state, so a
second run is a no-op.

`--apply` refuses while the service is still enabled on a host. Running this
tool against a service that is still in use is a major change.

## Why deploy reloads Prometheus and deletes Grafana rules

A scrape-target change used to leave Prometheus running the old config until
someone posted `/-/reload`. Grafana kept a provisioned rule in its DB after
the file dropped it, unless provisioning included `deleteRules`.

A `homelab-monitor` deploy now reloads Prometheus when `prometheus.yml` or
`blackbox.yml` changes, then checks that the loaded config matches the
runtime file. Grafana provisioning includes `deleteRules` for
`homelab_kafka_gc_pressure`. After this change merges, deploy
`homelab-monitor` from `main` so the reload path and the `deleteRules` entry
take effect.

Generated docs pages for retired services are deleted by
`scripts/generate-docs-service-index` (PR 211). Decommission inventories
those pages and calls that generator. It does not replace the generator.
