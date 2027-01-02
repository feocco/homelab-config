# homelab-functions

This service deploys the public `ghcr.io/feocco/homelab-functions:latest`
image on the Mac mini.

Runtime-only files stay outside the public app repo:

- `.env` contains Home Assistant connection details and the local function API token.
- `config/service-catalog.json` and `config/smoke-signal-targets.json` are
  generated during deploy from `homelab-config` service metadata.
- `config/feedback-routes.json` is copied at deploy from the Mac mini private
  overlay `~/homelab-private-config/macmini/homelab-functions/feedback-routes.json`
  (mode 600). The existing `./config:/app/config:ro` mount makes that file
  readable at `/app/config/feedback-routes.json`. The image and Compose file
  leave the process as root, so a mode 600 runtime copy is readable without
  widening the private overlay. Deploy validates the JSON schema before
  copying. A failed validation keeps any existing runtime copy and fails
  that service deploy. Do not commit the private file. Deploy does not set
  `FEEDBACK_SOURCE_BOT_REQUIRED`.

The registry is a JSON object keyed by bot or service id. Webhook `url` values
must be `https://` URLs. Placeholders only:

```json
{
  "example-bot": {
    "owner": "Example Bot",
    "url": "https://hooks.example.test/feedback",
    "key": "replace_me"
  },
  "example-service": {
    "owner": "Example Service"
  }
}
```

A service entry with no `url` keeps feedback on the existing Engineer Bot
intake. If the private file is absent, deploy continues, prints
`no registry: feedback falls back to Engineer Bot`, and removes any stale
runtime copy.

Changes under this directory trigger the homelab deploy workflow for this service
when the service is enabled in the target host services file.
