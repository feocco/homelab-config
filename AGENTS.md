# AGENTS.md

## Repo-Specific Decisions

- Never build custom auth. If a service needs auth, reuse the homelab IdP
  (Authentik): `route_auth: authentik_forward_auth` in Caddy or
  `route_auth: authentik_oidc`. Services with nothing sensitive may stay open
  on the tailnet (`tailnet_open`), and shared-functions calls keep their
  existing bearer tokens (`api_token`). Both must be listed in the allowlist in
  `scripts/tests/check-route-auth`, which CI runs. The check never forces auth
  onto a service.
- This repo owns private Docker runtime config only. App repos own source,
  Dockerfiles, tests, and GHCR publishing.
- Use Docker Compose and host manifests, not Kubernetes.
- Default app/compute services to `macmini`; keep NAS infrastructure,
  storage-adjacent services, Portainer, Pi-hole, and the NAS runner on
  `nasfeo`.
- Run one `homelab-log-watcher` per Docker host. The central
  `homelab-sre-agent` runs on `macmini`.

## Engineering Charter

- Every bot doing software work here follows the homelab engineering charter
  (shared skill `homelab-engineering-charter`). Tiers: normal ops ship after
  the required checks pass; audited ops (host, OS, Docker daemon, Tailscale
  policy) need a second bot's review of the plan and an audit log entry;
  major changes wait for Joe's yes.
- `.github/risk-paths.yml` lists the paths, content and actions for each tier.
  The author bot sets `Tier:` from it; CI does not enforce tiers yet.
- Fill in every section of `.github/pull_request_template.md`. Required checks
  on main: `Validate workflow policy` and `PR evidence`. `Auth guard` and the
  rest of `.github/workflows/gates.yml` also run on every PR.
- Adding auth is normal ops. Removing or weakening it is never done by a bot:
  `scripts/check-auth-not-weakened` fails the PR unless Joe adds the
  `auth-change-approved-by-joe` label.
- Additive storage for new functionality (new tables, columns, indexes,
  topics, or a new database in an approved store) is normal ops when the
  migration is numbered, idempotent and takes a pre-migration backup, and the
  PR's Rollback names that backup. Destructive or lossy changes (drop, rename,
  narrow, rewrite rows, delete a store or backups, shorten retention, expose
  data) are major. `docs/storage-guide.md` says which store to use.
- DNS and route changes that follow the documented `route_*` patterns are
  normal ops. Keep them small and run `dispatch-route-dns --mode check` first.
- Manage secrets through Actions secrets and host overlays only, never in chat,
  code, PRs or logs. No guard-skipping flags, `[skip ci]` or break-glass
  Compose.
- This repo is public. Never commit personal info, secret values, public IPs
  or publicly reachable destinations; the Public Content job enforces it.
- Do not hand-write changelog entries. Put one `Changelog:` line in the PR;
  the generator in `feocco/homelab-changelog` builds the changelog from it.

## Local CI

- `scripts/ci-local` runs the checks CI can already run locally. With no
  arguments it runs every local job: pr-evidence fixtures, auth-guard,
  workflow-policy, deploy-tooling (`scripts/test-deploy-tooling --offline`),
  public-content, and the drift guard. `scripts/ci-local --list` prints the
  jobs. `scripts/ci-local <job>` runs one. It refuses a dirty tree.
- `.cursor/hooks.json` is a fast local check for a Cursor runtime that
  loads project hooks and runs them on shell commands. It is not
  enforcement. The hook script (`.cursor/hooks/ci-local-gate`) runs
  `scripts/ci-local` and, for `gh pr create`, `scripts/check-pr-evidence
  --body-file`. Failure exits 2 with `permission: deny` (`failClosed: true`,
  timeout 900 seconds). A probe with a failing tree
  (`98afdd758617122a1fc6c3ce8cf3602925280c57`, an extra `echo extra` run
  step) showed this cloud agent's Shell tool never ran that script. `git
  push` to a closed local port exited 128 from git itself. `gh pr create`
  exited 1 because the integration cannot call `createPullRequest`. Running
  the script directly on those same commands exited 2 and denied.
  `ManagePullRequest` did not consult the hook; it refused only because the
  branch was not on the remote. Required GitHub checks stay the real gate.
- Later in the same session the project hook did deny a Shell command
  whose text was `git push` (drift-guard, exit 2) before git started. The
  same runtime had skipped it on the earlier probe, so that hook is still
  not a gate. A push whose shell text did not match the project-hook
  pattern still reached git, and the pre-push hook rejected that push.
- `scripts/ci-local --install` wires `.githooks/pre-push` into the hook
  path git will actually run, without changing `core.hooksPath`. When that
  path is Cursor's dispatcher directory, the command links `pre-push` to
  the dispatcher and points the dispatcher's original hooks directory at
  `.githooks/pre-push`. A clone with no `core.hooksPath` gets the link in
  `.git/hooks`. `git config core.hooksPath .githooks` is the direct setup.
  The hook runs `scripts/ci-local`. A delete-only push skips it. `gh pr
  create` and `ManagePullRequest` do not run it. After `--install`, a git
  push that reached the git binary was rejected: drift-guard failed on
  tree `8e3f04077194effb4ae41ad462170175fd9f69df`, git exited 1 with
  `failed to push some refs`, and the local remote did not receive the
  branch. The failing commit was not pushed to origin.
- `scripts/ci-local` may skip work when this clean tree hash already passed.
  The cache is under `${XDG_CACHE_HOME:-$HOME/.cache}/homelab-ci-local`, not
  in the repo. Hooks always execute `scripts/ci-local`; they do not trust a
  stamp file. GitHub Actions ignores the cache.
  Residual risk: a process running as the same user can write a forged cache
  entry for a tree hash. A dirty tree cannot hit the cache, and a forged
  entry does not affect GitHub-hosted CI.
- The PR template has a `Local CI:` line. Record
  `scripts/ci-local passed on <tree-hash>`, or `n/a: CI-only change` when
  the change cannot be proven by the local jobs.
- Each listed CI job's only `run` step is `scripts/ci-local <job>`.
  `scripts/ci-local drift-guard` fails if that stops being true, or if a
  required check is renamed. Required check names stay
  `PR evidence`, `Auth guard`, `Validate workflow policy`,
  `Validate deploy tooling`, and `Public-content guard`.

## Agent Workflows

- Before service discovery, deploy planning, or source-of-truth questions, run
  `./scripts/list-homelab-services` to compare host manifests, Compose images,
  monitoring coverage, and SRE metadata.
- Service catalog output is generated from `services/*/ops.yaml`, host
  manifests, Compose, monitoring, and SRE metadata. Do not hand-maintain a
  parallel catalog file. Use `./scripts/generate-service-catalog --format json`
  to inspect the catalog. Homepage runtime config is generated during deploy;
  do not commit generated files under `services/homepage/config/`.
- Services whose runtime config is generated (Caddy, Homepage,
  homelab-functions, homelab-docs) declare their extra deploy triggers as a
  flat `redeploy_on:` regex list in their own `ops.yaml`; do not hardcode new
  trigger paths in `scripts/homelab-deploy`.
- Caddy routes are generated from flat `route_*` fields in service `ops.yaml`
  files. Use `./scripts/generate-caddy-config`, `./scripts/sync-unifi-dns`,
  and `./scripts/sync-cloudflare-dns`; do not hand-edit or commit
  `services/caddy/Caddyfile`.
- Use `./scripts/dispatch-route-dns --mode check|apply --watch` for credentialed
  UniFi and Cloudflare DNS operations. Do not ask the user to enter individual
  route records in either provider when the workflow is available.
- Friend-facing HTTPS routes use `route_tailscale_service: svc:<name>` and a
  matching `hosts/<host>/tailscale-serve.yaml` `named_services` entry with its
  actual TailVIP. Keep raw TCP 443 pointed at Caddy; never reintroduce a direct
  app-port friend path that bypasses TLS SNI or application authentication.
- Homelab identity architecture lives in `docs/authentication.md` and
  `docs/adr/0001-unified-homelab-identity.md`; Authentik operations live in
  `services/authentik/README.md`. Use the repo-local
  `homelab-authentik-app-integration` skill when adding OIDC to an application.
- Authentik blueprints are durable provider configuration. If a setting cannot
  be blueprint-managed, add a checked-in apply/check script like
  `scripts/configure-authentik-settings`; do not leave unexplained UI-only
  identity changes.
- When a service should be reachable from the public internet without
  Tailscale, use the Mealie-style split-horizon pattern only for that service:
  keep the Cloudflare Tunnel/Access public DNS path intact with
  `route_public_dns: cloudflare-tunnel`, use UniFi DNS for LAN access, and use
  `route_dns_alias_target` if public Cloudflare AAAA records would otherwise
  leak through locally.
- Default route convention for every user-facing service: a
  `*.home.feocco.com` hostname with `route_https: true` and `route_dns: unifi`
  (Caddy + UniFi LAN DNS + Cloudflare DNS-only tailnet A record). Extra
  hostnames for the same service use `route_extra_hostnames:`. Do not invent
  new networking paths; the convention is defined once in
  `services/caddy/README.md` and enforced by
  `scripts/tests/check-route-convention`.
- Non-secret identifiers that must stay out of this public repo (a bucket
  name) go under `optional_vars:`: they are wired from an Actions repo
  **variable** (`vars.<PREFIX>__<KEY>`), use no secret slot (the repo limit is
  100), and render like `optional_env`.
- Secrets a service can run without go under `optional_env:` in
  `service-secrets.yaml`. They are wired into deploy.yml by the generator and
  rendered into `.env` only when the Actions secret exists and is non-empty, so
  an unset value never fails a deploy. Use `env:` only when the service cannot
  start without the value. Multi-line values (PEM keys) are rendered as one
  escaped, double-quoted line that docker compose expands back.
- Before declaring a new required secret, set it, then confirm with
  `scripts/check-declared-secrets-set --names-file <(gh secret list -R feocco/homelab-config --json name -q '.[].name') --strict`
  (names only). In a `--all` render a missing secret skips just that service
  (`.render-env-skipped`) and homelab-deploy refuses to deploy it.
- For new Mac mini user-facing HTTP services, default to a LAN HTTPS route
  under `home.feocco.com` unless the service is a worker, disabled, not
  user-facing, or has incompatible base-URL assumptions. Use
  `./scripts/list-https-route-candidates`, add only `route_*` fields, sync
  UniFi and Cloudflare DNS, deploy Caddy plus the service as a canary on the
  production host, then run strict config and live validation.
- Homepage display metadata belongs in optional flat `dashboard_*` fields in
  each service `ops.yaml`. External/manual links belong in
  `services/homepage/manual-links.yaml`.
- Dashboard-visible Mac mini `Runtime Services` should follow the backend app
  service card convention: expose `GET /health`, declare `http_port`,
  `port_env`, `health_path`, `live_base_url`, `tailnet: true`, and
  `monitoring: true`, and let Homepage add the generated status dot. If a
  service has a backend health endpoint but should not get a LAN HTTPS route,
  declare `route_exempt_reason` in `ops.yaml`.
- When migrating a backend service card to human docs, add `docs_path`,
  `openapi_path`, and `api_framework` in `ops.yaml`; report framework/API
  divergence before changing the service.
- Classify deployment work before editing runtime config:
  - App code changed only: commit/push the app repo, publish the image, then
    run `./scripts/redeploy-image --host <host> <service>` from this repo. Do
    not edit this repo unless the runtime shape changed. Deploys explicitly
    pull only `ghcr.io/feocco/*` Compose services; third-party images are
    manual or image-reference updates.
  - Runtime config changed: make the matching homelab-config change for env,
    secrets, ports, volumes, host placement, image references, commands,
    monitoring, dashboards, links, or SRE metadata.
  - Third-party or config-only service changed: this repo usually owns the
    durable change.
- Inspect `git status --short --branch` before deployment work.
- Validate deployment changes with `LC_ALL=C ./scripts/test-deploy-tooling`.
- Every enabled service must have `services/<service>/ops.yaml`;
  `test-deploy-tooling` fails otherwise. Validate the declared rollout outcome
  with
  `LC_ALL=C ./scripts/validate-service-rollout --service <service> --host <host> --check config`.
  Use `--check live` after deployment for manifests that declare live proof.
- Real (non-dry-run) deploys run strict config validation automatically before
  `compose up`; `--skip-config-validate` is an emergency-only escape. Each
  guard flag skips exactly one guard: `--allow-dirty` (dirty worktree),
  `--canary` (non-main branch), `--allow-foreign-host` (not the macmini
  production host).
- When secrets or `.env.config` files change, run:
  `LC_ALL=C ./scripts/generate-service-secret-workflow-env`,
  `LC_ALL=C ./scripts/check-service-secrets`, and
  `LC_ALL=C ./scripts/test-deploy-tooling`.
- Identity fingerprints that must not be public (personal emails, GitHub App
  IDs, diagnostic bucket names, HA notify entity IDs) belong in
  `$HOME/homelab-private-config/<host>/<service>.env` on each runner host.
  `scripts/render-service-env` prefers that private overlay over tracked
  `.env.config`. Do not add those values as new GitHub Actions secrets unless
  necessary; this repo is near the Actions secret count limit.
- This repo is public. The `Public Content` workflow fails a change that adds a
  secret (gitleaks), a public IP, a non-placeholder email, a listed personal
  name or place, or a new internet-facing `*.feocco.com` hostname. Run
  `scripts/check-public-content` before pushing. `*.home.feocco.com` names and
  private/tailnet IPs are fine.
- Prefer host-aware commands, for example
  `./scripts/homelab-deploy --host macmini <service> --dry-run`.
- Do not treat a dirty or unpushed deploy as durable production state.
  Commit and push before a durable deploy.
- Treat branch deploys as temporary canaries on the target production host, not
  arbitrary local Docker contexts. Use `--canary`, then merge and redeploy from
  `main` when the canary should become production truth.
- If you must leave temporary runtime state behind, say so explicitly in the
  final answer.
- Final answers for deploy work must say what was committed, pushed, and
  deployed.

## Runtime And Deployment Notes

- Mac services bind Docker ports to `127.0.0.1` and expose selected ports
  through `hosts/macmini/tailscale-serve.yaml`.
- Mac containers should call other Mac-hosted services through
  `host.docker.internal`.
- NAS-to-Mac calls should use the Mac mini Tailnet name.
- Setting `enabled: false` in a host manifest does not stop an already-running
  container. Stop old containers manually after the new host is verified.
- `scripts/homelab-deploy` writes local deploy provenance to
  `.homelab-deploy-state/<host>/<service>.json` in the runtime tree. This is
  evidence only; `main` remains the source of truth.
- See `docs/deployment-source-of-truth.md` for the branch, dirty deploy, and
  emergency runtime edit model.

## Footguns

- Do not hand-edit generated secret blocks in `.github/workflows/deploy.yml`.
  Update `service-secrets.yaml` or host manifests, then run the generator.
- Never commit real `.env` files or runtime `data/` contents.

## Cursor Cloud specific instructions

- This repo is bash/python CLI tooling + deploy config; there is no
  long-running app to start and no language dependency manifests. Standard
  commands live in `docs/operator-runbook.md` (owner deploy) and the
  `## Agent Workflows` section above (validate/secrets).
- `.cursor/hooks.json` is not a gate on this cloud agent. One Shell
  `git push` ran git (exit 128); a later one was denied by the project
  hook before git started. `ManagePullRequest` does not run the hook.
  `scripts/ci-local --install` chains `.githooks/pre-push` through the
  platform git dispatcher without replacing `core.hooksPath`, and that
  git hook rejected a push of a failing tree. Required GitHub checks are
  the gate for a push or a pull request. See `## Local CI`.
- Secret-sort scripts export `LC_ALL=C` themselves via `lib-service-secrets`.
  The generated secret block in `.github/workflows/deploy.yml` is sorted under
  C collation (underscore sorts after letters). Under `en_US.UTF-8`, bare
  `sort` would reorder keys and make `./scripts/check-service-secrets` /
  `./scripts/generate-service-secret-workflow-env` falsely report the block as
  stale. Prefixing with `LC_ALL=C` is still fine and harmless.
- The `tailscale` CLI binary must be on `PATH` for the test suite to pass:
  `./scripts/test-deploy-tooling` runs `apply-tailscale-serve --dry-run`, which
  checks `command -v tailscale` before its dry-run branch. The startup update
  script installs the static `tailscale` CLI; the daemon is not needed.
- To exercise a real deploy offline (no Docker daemon, no GHCR access), put fake
  `docker`/`docker-compose` shims on `PATH` and deploy to a temp
  `--deploy-base-dir` with `--allow-dirty --canary` (needed off `main`). This is
  the same offline pattern `./scripts/test-deploy-tooling` uses; it renders the
  runtime `.env`, runs `compose up`, and writes the provenance JSON.
