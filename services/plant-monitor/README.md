# Plant Monitor

This service deploys the public `ghcr.io/feocco/plant-monitor:latest` image on the Mac mini.

Runtime-only files stay outside the public app repo:

- `.env` contains Home Assistant connection details.
- `plants.yaml` contains the reviewed local plant/entity mapping.
- `data/` contains notification and monitor state.

Changes under this directory trigger the homelab deploy workflow for this service when the service is enabled in the target host services file.
