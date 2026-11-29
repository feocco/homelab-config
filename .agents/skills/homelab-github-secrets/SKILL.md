---
name: homelab-github-secrets
description: "Use when Codex needs to add, update, validate, or troubleshoot runtime environment variables and GitHub Actions secrets for Joe Feocco's homelab-config deployment workflow. Trigger for requests involving service .env files, .env.example contracts, service-secrets.yaml, gh secret set, generated host-scoped deploy workflow secret mappings, or pairing secret updates with the homelab-docker-deploy skill."
---

# Homelab GitHub Secrets

## Core Rule

Keep secret values out of git, but keep the secret contract and non-secret
runtime config in git.

- `.env.example` documents the runtime keys a service expects.
- `<service>/.env.config` stores tracked non-secret runtime values such as
  ports, local service URLs, paths, cooldowns, log levels, and booleans.
- Required Actions secrets, optional secrets, and private-overlay values
  follow `AGENTS.md`.
- Ignored local `.env` files are the upload source for required Actions
  secrets, not for every `service-secrets.yaml` key.
- `scripts/render-service-env` writes `services/<service>/.env` on the host
  that deploys the service.

Use this skill alongside `homelab-docker-deploy`: deployment config should not be considered ready until required secrets are uploaded and render validation passes.

## Workflow

1. Work in `$HOME/code/homelab-config`.
2. Confirm the service exists in the intended `hosts/<host>/services.yaml` and
   has `services/<service>/.env.example`.
3. Put non-secret runtime values in `<service>/.env.config`:

```dotenv
SERVICE_HOST=0.0.0.0
SERVICE_PORT=8099
LOG_LEVEL=INFO
```

4. Name Actions secrets in `service-secrets.yaml`. Use `env:` only when the service cannot start without the value. See `AGENTS.md`.

```yaml
services:
  my-service:
    env:
      - API_KEY
```

5. Upload required Actions secrets from the ignored local `.env`. Optional secrets and private-overlay values follow `AGENTS.md`.
6. Run:

```bash
./scripts/set-service-secrets <service> --repo feocco/homelab-config
./scripts/generate-service-secret-workflow-env
./scripts/check-service-secrets
./scripts/test-deploy-tooling
```

7. Commit `.env.config`, host overrides, `service-secrets.yaml`, generated
   workflow changes, and script/config changes. Never commit `<service>/.env`.
8. Push or PR `homelab-config`, watch the deploy workflow, and validate the
   target host runtime without printing secret values.

For a secret-value-only update where no config commit is needed, run:

```bash
./scripts/set-service-secrets <service> --repo feocco/homelab-config --dispatch
```

This uploads the ignored local `.env` secret values and dispatches the deploy workflow for that service so the container restarts with the new runtime environment.

## Naming Convention

Use service-prefixed GitHub secret names:

```text
<SERVICE_PREFIX>__<ENV_KEY>
```

Examples:

- `hello-nas` + `HELLO_NAS_MESSAGE` -> `HELLO_NAS__HELLO_NAS_MESSAGE`
- `my-service` + `API_KEY` -> `MY_SERVICE__API_KEY`

The app/container still receives the plain env key (`API_KEY`), because `render-service-env` maps the prefixed GitHub secret back into `<service>/.env`.

## Scripts

Prefer the repo scripts over hand-editing.

- `scripts/set-service-secrets <service> --repo feocco/homelab-config`: reads ignored `<service>/.env` and uploads values to GitHub Actions secrets.
- `scripts/set-service-secrets <service> --repo feocco/homelab-config --dispatch`: uploads values and runs the deploy workflow with `force_recreate=true` for that service.
- `scripts/generate-service-secret-workflow-env`: regenerates the marked
  host-scoped `env:` blocks in `.github/workflows/deploy.yml` from
  `service-secrets.yaml` and `hosts/<host>/services.yaml`.
- `scripts/render-service-env --host <host> --all`: used by the deploy workflow
  to write host runtime `.env` files from `.env.config`, host overrides, and
  GitHub secrets.
- `scripts/check-service-secrets`: verifies `service-secrets.yaml`,
  `.env.config`, host `.env.config`, `.env.example`, and generated workflow
  mappings are in sync.

If `service-secrets.yaml` or host service enablement changes, always regenerate
and check the workflow env blocks before committing.

## Validation

Use non-secret validation by checking presence, permissions, and hashes. Do not print real secret values in chat or logs.

Rendered env is `<runtime-tree>/services/<service>/.env` (`/volume1/docker/homelab-config` on nasfeo, `${HOME}/homelab-config-runtime` on macmini). nasfeo check:

```bash
file_hash=$(sudo awk -F= '$1=="MY_KEY"{sub(/^[^=]*=/,""); printf "%s",$0}' /volume1/docker/homelab-config/services/my-service/.env | sha256sum | awk '{print $1}')
container_hash=$(sudo /usr/local/bin/docker exec my-service sh -c 'printf "%s" "$MY_KEY" | sha256sum' | awk '{print $1}')
test "$file_hash" = "$container_hash" && echo "MY_KEY matches runtime .env"
```

Also check:

```bash
sudo stat -c "%a %n" /volume1/docker/homelab-config/services/my-service/.env
```

Expected mode is `600`.

## Guardrails

- Do not commit real `.env` files.
- Do not add ordinary config values to `service-secrets.yaml`. Values that are not Actions secrets follow `AGENTS.md`.
- Do not print secret values to prove validation.
- Do not rely on scripts to dynamically fetch arbitrary GitHub secrets during a workflow run; GitHub requires secret references to appear in workflow YAML before the job starts.
- Use `generate-service-secret-workflow-env` to maintain those explicit
  host-scoped workflow references programmatically.
- Treat `service-secrets.yaml`, `.env.config`, and `.env.example` drift as a deploy blocker.
