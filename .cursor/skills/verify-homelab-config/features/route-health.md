# Route health

Route health is the unauthenticated GET of each HTTPS route's `health_path`. Status 200 is the pass. The script does not follow a redirect to manufacture that 200.

## Sub-features

- `health-live` probes every deployed route that declares `health_path`.
- `health-fixture` proves a 200 passes and a 500 fails, on the local fixture.

## How to get to it (user POV)

- Open `https://<route-hostname><health_path>` with no cookie and no token.
- The hostname and path come from `route_hostname`, `route_https`, and `health_path` in `services/<service>/ops.yaml`.
- Routes with `route_redirect_to` are not health targets.

## Driving it with verify-homelab-config

Preconditions:

- `scripts/verify-homelab-config doctor` exits 0.
- For `live`, the host can resolve `*.home.feocco.com`.
- For `self-test`, nothing is listening that you need to keep. The script picks its own port.

- **List health URLs.** Read the doctor lines. Run `scripts/verify-homelab-config doctor`. Each line with `health=https://` is a health target. Exit code is 0.
- **Probe the fixture.** Run `scripts/verify-homelab-config self-test`. The transcript contains `PASS health gated` and `FAIL health bad-health`, then `self-test: ok`, and the process exits 0.
- **Probe the homelab.** Run `scripts/verify-homelab-config live`. Every `health` line for a deployed route is `PASS` with `status=200`. Exit code is 0.
- **Proof.** Keep `artifacts/verify-homelab-config/<run-id>/transcript.txt`. The file still exists after the process exits.

## Gotchas

- Homepage's `health_path` is `/`. The health URL is `https://home.feocco.com/`.
- Authentik's `health_path` is `/-/health/ready/`. A 200 on `/` is not the health check.
- Forward-auth bypasses `/health` on `homelab-functions`, so that health URL can return 200 without a login. The redirect check uses `/`, not `/health`.
- A fixture pass does not mean the homelab returned 200.
