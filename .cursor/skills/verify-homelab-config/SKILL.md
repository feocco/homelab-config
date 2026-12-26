---
name: verify-homelab-config
description: Post-deploy smoke for feocco/homelab-config HTTPS routes. Checks each route health status and, for Authentik routes, the unauthenticated redirect. Use after a homelab deploy, or when route_auth or health_path changes need proof.
---

# Verify homelab config

Drive route smoke with `scripts/verify-homelab-config`. The repo does not start an application server. The script reads `services/*/ops.yaml`, then probes deployed hostnames or a local fixture.

## Launch

From the repo root:

```bash
scripts/verify-homelab-config self-test
```

Ready means the process prints `self-test: ok` and exits 0. The command binds a fixture HTTP server on `127.0.0.1` at an ephemeral port, probes it, and stops that server before exiting. It does not migrate data or seed the homelab.

`live` does not start services. Run it only against a homelab that is already deployed. It sends unauthenticated GET requests and follows no redirects.

## Doctor

```bash
scripts/verify-homelab-config doctor
```

Exit 0 means the checkout parsed, every HTTPS route is listed, and every Authentik route can be probed at `/` without hitting a forward-auth bypass. Run doctor before `live` when a probe result looks wrong.

## Drive

Use `scripts/verify-homelab-config`. Do not follow redirects. A 200 that arrives only after a redirect is not a health pass. An Authentik pass is status 301, 302, 303, 307, or 308 whose Location is `auth.home.feocco.com`, or a same-host path under `/outpost.goauthentik.io/`.

`self-test` needs no secrets and no homelab host. `live` is the post-deploy run. It needs DNS and a network path to `*.home.feocco.com`. It does not send a token.

Recipes are in `features/`.

## Evidence

The script writes `artifacts/verify-homelab-config/<run-id>/transcript.txt`. Each line names the check, the service, the status, and the Location. Leave that directory in place. Cleanup does not delete it.

A proof includes the command, the transcript, and the exit code. `self-test` must show the gated fixture passing, and must show the 500, the plain 200, and the non-Authentik Location failing. `live` must show each deployed route. A fixture run does not prove the homelab.

## Cleanup

`self-test` stops the fixture server it started. Do not kill a process by name. `live` starts no process. Keep `artifacts/verify-homelab-config/`.

## Helpers

`scripts/verify-homelab-config` is the helper.

```bash
scripts/verify-homelab-config doctor
scripts/verify-homelab-config self-test
scripts/verify-homelab-config live
scripts/verify-homelab-config self-test --evidence-dir artifacts/verify-homelab-config/manual
```

SRE catalog generation uses a separate programmatic check. See [sre-services-catalog.md](features/sre-services-catalog.md).

Compose logging uses a separate programmatic check. See [compose-logging.md](features/compose-logging.md).

`doctor` prints one route per line. `self-test` exits 0 only when the fixture passes and the negative cases fail. `live` exits 1 when a required check fails.
