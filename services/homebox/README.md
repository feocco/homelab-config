# Homebox

Homebox runs on the Mac mini at `https://inventory.home.feocco.com`.
Caddy terminates HTTPS and proxies to the loopback-only Homebox port. The
Mac mini also exposes port 8105 to owner Tailnet clients through Tailscale
Serve.

## Runtime

- Image: `ghcr.io/sysadminsmedia/homebox:latest`
- Container: `homebox`
- Local URL: `http://127.0.0.1:8105`
- Tailnet URL: `http://maclabs-mac-mini.taildf3445.ts.net:8105`
- HTTPS URL: `https://inventory.home.feocco.com`
- Status API: `GET /api/v1/status`

The status API accepts unauthenticated requests and returns Homebox build,
health, registration, login, and telemetry settings. Other inventory API
endpoints require a bearer token or an authenticated application session.

## Accounts

Homebox requires registration for the first account. The owner account now
exists, so the tracked config sets `HBOX_OPTIONS_ALLOW_REGISTRATION=false`
to close open self-registration. Local password login stays enabled with
`HBOX_OPTIONS_ALLOW_LOCAL_LOGIN=true`. With registration closed, the login
page hides the register link and `POST /api/v1/users/register` returns 403
unless the request carries a group invite token.

## Sign-in

Authentik is the sign-in for people. Homebox is an OIDC client of the `Homebox`
application in `services/authentik/blueprints/70-oidc-apps.yaml` (generated
from `services/authentik/oidc-apps.yaml`). The login page shows
"Sign in with Authentik"; Homebox appends `/api/v1/users/login/oidc/callback`
to the request host, which is the one redirect URI Authentik accepts.

- Only members of the `homelab-owners` Authentik group can sign in
  (`HBOX_OIDC_ALLOWED_GROUPS`). Homebox creates a new empty group for any
  OIDC identity it cannot match, and `HBOX_OPTIONS_ALLOW_REGISTRATION=false`
  does not stop that, so this allow-list is what keeps strangers out.
- An OIDC identity is matched by issuer and subject. The first time, Homebox
  falls back to the email address, case-insensitively, and links the existing
  local account to that identity. The Homebox owner's email must therefore
  equal the owner's Authentik email, or the first OIDC login creates a second,
  empty group.
- Local password login stays on (`HBOX_OPTIONS_ALLOW_LOCAL_LOGIN=true`). It
  authenticates against Homebox's own password store and bypasses Authentik
  (no group policy, no OIDC), and is kept on purpose for the API and scripts,
  which sign in with a password or use the bot's API key. Registration stays off.
- `HBOX_OIDC_CLIENT_ID` and `HBOX_OIDC_CLIENT_SECRET` are Actions secrets.
  They are generated and published by `scripts/authentik-sa app onboard homebox`.
- Homebox reads the provider's discovery document once at startup. Deploy
  Authentik first so the provider exists, then Homebox; if Homebox started
  earlier, redeploy it. Until then the OIDC button errors and local login
  still works.

### Bot account for scripts

`app onboard homebox` creates a local user, `Inventory Bot`, as a regular
member of the owner's group (not a new group) and stores its credential on the
bot box at `<secrets root>/service-onboarding/homebox/bot.env`
(`HOMEBOX_URL`, `HOMEBOX_BOT_EMAIL`, `HOMEBOX_BOT_PASSWORD`,
`HOMEBOX_BOT_API_KEY`). Scripts send the API key as a Bearer token, or log in
with the password at `POST /api/v1/users/login`. The key lasts a year and is
replaced automatically by a rerun inside its last 30 days.

No owner credential is involved. A `service-onboarding` host job takes an online
backup of the database to `services/homebox/.local/db-backups/` and inserts one
single-use, 10-minute group invitation (hash only) for the sole owner's group;
the bot registers through the normal API with it, then the invitation is
deleted. Each write briefly stops and restarts the container (a few seconds). Undo: delete the bot user and its API key in Homebox, or restore the
backup with the container stopped.

## Storage

Homebox stores its SQLite database, uploaded files, and generated config under
`/data`. The Compose bind mount persists that directory at `services/homebox/data`.
The image already configures its SQLite and file-storage paths for `/data`, so
the runtime config does not override those settings.

`HBOX_AUTH_API_KEY_PEPPER` is the only required secret. Homebox refuses to
start unless it contains at least 32 bytes. Keep the value stable because
rotating it invalidates issued API keys. Generate it with
`openssl rand -base64 48`.

Back up the whole `data/` directory while the container is stopped, or use a
SQLite-safe backup method before copying the database. Bot onboarding keeps its
pre-change copies in `.local/db-backups/` beside it (git-ignored, mode 600).
