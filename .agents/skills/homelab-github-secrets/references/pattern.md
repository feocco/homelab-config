# Homelab GitHub Secrets Pattern

## Data Flow

```text
ignored local services/<service>/.env
  -> scripts/set-service-secrets
  -> GitHub Actions secrets on feocco/homelab-config
  -> generated workflow env block
  -> scripts/render-service-env on the deploying host
  -> <runtime-tree>/services/<service>/.env
  -> Compose env_file
  -> container environment
```

Runtime tree: `/volume1/docker/homelab-config` on nasfeo,
`${HOME}/homelab-config-runtime` on macmini. Overlay and tracked config are
also render inputs; see `AGENTS.md`.

## Files

- `<service>/.env.example`: committed contract of required app/runtime env keys.
- `<service>/.env`: ignored local source of values for upload.
- `service-secrets.yaml`: committed manifest of which keys are managed as GitHub Actions secrets.
- `.github/workflows/deploy.yml`: contains a generated env block between `BEGIN GENERATED SERVICE SECRETS` and `END GENERATED SERVICE SECRETS`.

## Why Generated Workflow Env Is Required

GitHub Actions does not let shell scripts read arbitrary repository secrets by name during a workflow run. Secrets must be explicitly referenced in workflow YAML, for example:

```yaml
MY_SERVICE__API_KEY: ${{ secrets.MY_SERVICE__API_KEY }}
```

`HOST_PORT` is tracked config (see `services/hello-nas/.env.config`), not a secret.

The manifest still helps because `scripts/generate-service-secret-workflow-env` writes those explicit references deterministically.

