# Homelab route smoke map

This directory is the source for verifying homelab HTTPS routes after a deploy. Read the index, then use the matching feature file as the recipe.

## Baseline preconditions

- Check out `feocco/homelab-config` with `services/*/ops.yaml` present.
- Put the repo root on the working directory so `scripts/verify-homelab-config` resolves.
- Run `scripts/verify-homelab-config doctor` and require exit 0 before `live`.
- `self-test` builds its own fixture. Do not reuse a server you did not start.
- `live` reads the deployed homelab. Do not run it against a shared session you cannot afford to touch with GET requests. The requests are unauthenticated and do not log in.

## Driving conventions

- Start from the doctor output unless a recipe names the fixture.
- Treat every command as literal.
- Run checks through `scripts/verify-homelab-config`.
- Do not follow redirects in a hand-written curl that you compare with the script. The script already refuses to follow them.
- Do not delete `artifacts/verify-homelab-config/` during cleanup.

## Proof and skip reporting

- Record the command, the transcript path, and the exit code.
- A health pass is status 200 on the health URL, with no redirect followed.
- An Authentik pass is a redirect to `auth.home.feocco.com` or to `/outpost.goauthentik.io/` on the same host.
- `tailnet_open`, `api_token`, and `idp` routes do not take an Authentik pass. Say they were health-checked.
- A fixture transcript does not verify a deployed hostname. Say which mode ran.
- Report an unreachable `live` path with the command and the error from the transcript.

## Feature entry contract

Each feature file starts with an H1 and one paragraph. It then uses four H2 sections, in order.

1. `Sub-features`
2. `How to get to it (user POV)`
3. `Driving it with verify-homelab-config`
4. `Gotchas`

## Features

- [Route health](./route-health.md) covers the unauthenticated health GET for every HTTPS route that declares `health_path`.
- [Authentik redirect](./authentik-redirect.md) covers the unauthenticated redirect for `authentik_forward_auth` and `authentik_oidc` routes.
- [Route inventory](./route-inventory.md) covers the doctor listing before a live probe.
- [SRE services catalog](./sre-services-catalog.md) covers the strict `services.yaml` schema, `load_catalog` resolution, and `--compare-resolved` drift proof.
- [Compose logging](./compose-logging.md) covers the checked-in Compose logging policy, YAML resolve, and `--compare-resolved` drift proof.
