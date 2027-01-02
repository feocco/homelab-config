---
name: homelab-service-scaffold
description: "Use when Codex needs to scaffold a new homelab Python service repo with docs, pyproject.toml, Docker, GHCR publishing, env examples, package files, tests, and optional persistent state."
---

# Homelab Service Scaffold

Use this skill to create a new Python homelab service repo that fits Joe's
current Docker/GHCR/homelab-config workflow.

## Workflow

1. Pick the service name, package name, description, port, and whether it needs
   Home Assistant, xAI Grok, or persistent state.
2. Run the bundled generator:

```bash
python3 <path-to-this-skill>/scripts/scaffold_homelab_service.py \
  --name my-service \
  --description "Short service description" \
  --output-dir "$HOME/code/my-service"
```

The generator lives in this skill's own `scripts/` directory; resolve the path
relative to wherever this SKILL.md was loaded from (canonical copy:
`homelab-config/.agents/skills/homelab-service-scaffold/scripts/`). Run it
inside a `homelab-config` checkout, because it reads the model config and rule
from there.

Useful flags:

- `--package my_service` to override the Python package name.
- `--port 8080` for HTTP services with a non-default port.
- `--with-home-assistant` to include Home Assistant env placeholders and
  `homelab-functions` dependency.
- `--with-xai` to include an `XAI_API_KEY` placeholder and the Grok model and
  reasoning effort from `config/model-config.yaml`. Before deploying, run
  `scripts/detect-grok-releases` in `homelab-config` and confirm that xAI
  lists that model for the service's key.
- `--stateful` to add `data/.gitkeep` and state docs.

Every generated repo gets a copy of `.cursor/rules/pstack-models.mdc`, so its
coding agents use the same Grok model.

## After Generation

Validate the generated repo before handing it off:

```bash
cd "$HOME/code/my-service"
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest
docker build .
```

For deployment work, use `$homelab-docker-deploy` after the app repo is ready.
Do not put real secrets in the generated `.env.example`; local values belong in
ignored `.env` files or private `homelab-config` runtime config.
