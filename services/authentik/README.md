# Authentik

Authentik is the homelab identity provider at
`https://auth.home.feocco.com`. Caddy owns HTTPS; only Authentik HTTP port 9000
is published to host loopback. The stack intentionally has no 9443 host port,
Docker socket, or proxy outpost.

The homelab-wide trust model and application adoption contract are documented
in `docs/authentication.md` and
`docs/adr/0001-unified-homelab-identity.md`. This file is the operational
runbook for the deployed provider.

## Configuration ownership

The mounted `blueprints/` directory owns the Feocco Home brand, verified local
enrollment, email recovery, Google verified-email linking, member/admin groups,
and Pirate Radio OIDC application. Secrets are rendered into the ignored `.env`
through the normal service-secret workflow.
The database container receives only its explicit Postgres settings; SMTP,
Google, bootstrap, and OIDC secrets are limited to the Authentik processes.

- `docker-compose.yml` and `ops.yaml` own the pinned runtime shape and image.
- `blueprints/` owns provider configuration that Authentik can reconcile.
- `.env.config`, `.env.example`, `ops.yaml`, and `service-secrets.yaml` own the
  configuration and secret-name contracts; real values stay outside git.
- `scripts/configure-authentik-settings` owns the tenant setting that Authentik
  cannot represent in a blueprint.
- The Authentik database owns runtime users, credentials, group membership,
  enrolled MFA devices, and sessions.

Do not leave a durable provider, flow, source, application, group, or policy as
an unexplained UI-only change. Add it to a blueprint, or document and automate
the exception when the Authentik model cannot be blueprint-managed.

## Break-glass access

The independent `akadmin` user is break-glass only. Its password is generated
locally, hashed with `ak hash_password`, and supplied only as
`AUTHENTIK_BOOTSTRAP_PASSWORD_HASH`. Store the ignored plaintext handoff file in
a password manager before deleting it.

Joe's normal account, not `akadmin`, owns routine group and user management.
Confirm break-glass access after material identity changes without using it as
the daily administrative session.

## Validation

Validate readiness at `/-/health/ready/` and SMTP with:

```bash
docker compose exec authentik-worker ak test_email joe@example.com
```

After configuration or image changes, also verify blueprint application,
verified local enrollment, Google login, account linking, central profile
editing, application login/logout, and recovery email delivery. Run:

```bash
LC_ALL=C ./scripts/validate-service-rollout --service authentik --host macmini --check config --mode strict
LC_ALL=C ./scripts/validate-service-rollout --service authentik --host macmini --check live --mode strict
```

## Account policy

Google's authorized callback is
`https://auth.home.feocco.com/source/oauth/callback/google/`. First-time Google
users must choose a username and are placed in `pirate-radio-users`. The source
policy rejects a Google profile unless `verified_email` is true before
`email_link` matching is allowed.

Local accounts remain inactive until email verification succeeds. Group
definitions and application policy bindings belong in blueprints; membership
for individual people is runtime identity data managed through Authentik.
Mutable username, name, and email attributes are never application identity
keys.

## User profile and application logout

The central self-service profile is
`https://auth.home.feocco.com/if/user/#/settings`. Authentik stores the global
"users can change username" switch on its internally managed tenant model, so
the setting cannot be owned by a blueprint. Apply and verify the one exception
with:

```bash
./scripts/configure-authentik-settings --apply
./scripts/configure-authentik-settings --check
```

`homelab-deploy` runs the apply command after each Authentik deployment, so a
fresh host converges automatically; the explicit commands remain useful for
inspection and repair.

Pirate Radio's OIDC provider uses its own invalidation flow with Authentik's
built-in User Logout stage. Its account menu first revokes the application
session, then visits the provider end-session endpoint without requesting a
post-logout redirect. This prevents an active Authentik SSO session from
immediately signing the browser back in without retaining an ID token in the
application session solely to satisfy redirect validation.

## Adding an OIDC application

1. Define `<app>-users` and, only when needed, `<app>-admins` groups.
2. For an app Authentik can configure through the manifest, follow
   "Onboarding a service" below. Pirate Radio and Grafana predate it and keep
   their hand-written blueprints (30 and 60).
3. Implement native authorization code with PKCE in the application. Use
   `(issuer, subject)` as identity and keep row authorization application-owned.
4. Use the `homelab-authentik-app-integration` skill to coordinate the app,
   provider, route, validation, and rollout changes.

Do not add a proxy outpost or forward-auth path for an application that can use
native OIDC.

## Onboarding a service

`scripts/authentik-sa app` is the one repeatable path for putting a service
behind Authentik OIDC and giving it a bot account. Services that keep their
own login, such as Mealie, use `auth: bot-only` and skip the blueprint, OIDC,
and `route_auth` steps. The manifest is `oidc-apps.yaml`; it holds names, URLs
and variable names, no values.

```bash
scripts/authentik-sa app render            # write blueprints/70-oidc-apps.yaml
scripts/authentik-sa app check             # drift + service contract (CI runs this)
scripts/authentik-sa app onboard homebox --dry-run
scripts/authentik-sa app onboard homebox   # idempotent; safe to rerun
scripts/authentik-sa app onboard mealie --dry-run
scripts/authentik-sa app onboard mealie
```

What each piece owns:

- The **blueprint** (generated) creates or updates the provider, application,
  logout flow and the group policy binding. Authentik has no admin API token by
  design, so the blueprint is the reconcile path, the same as blueprints 30
  and 60. The app is bound to one group; `check` fails an app without one.
  `check` also fails a group outside the allow-list (`ALLOWED_GROUPS` in
  `scripts/lib/authentik_apps.py`, today only `homelab-owners`) and a
  `redirect_uri` whose host differs from the `launch_url` host. Widening the
  allow-list is a code change that needs Joe's yes.
- `app onboard` runs on the bot box, reports each step as
  `ok | would-create | created | would-update | updated | pending | blocked`,
  and changes nothing on a rerun:
  1. `blueprint`: the committed blueprint matches the manifest.
  2. `client-credentials`: generates a client id and secret once into
     `<secrets root>/service-onboarding/<slug>/oidc.env` (700 dir, 600 file),
     then mirrors them to the four Actions secrets (Authentik's and the
     service's). The box copy is the source of truth; if it is lost while the
     Actions secrets exist the step blocks, and `--rotate-client-secret`
     regenerates both.
  3. `authentik-provider`: reads the OIDC discovery document and compares the
     issuer. `pending` until the Authentik deploy applies the blueprint.
  4. `service-oidc`: reads the service's own status. `pending` until the
     service deploys with OIDC on.
  5. `owner-identity`: a read-only host job compares the service's owner
     email with the Authentik group members' emails, case-insensitively, and
     blocks on a mismatch or an ambiguous owner. Only match, mismatch, ambiguous
     or error reaches the public run log, never an address.
  6. `bot-account`: runs the service's adapter (`ADAPTERS` in
     `scripts/lib/authentik_apps.py`). It needs no owner credential. For
     Homebox, a stored credential that works means nothing more to do (keys
     within 30 days of expiry are replaced and the old key deleted). Otherwise
     the box generates a random invitation token and sends only its SHA-256 to
     the `service-onboarding` workflow on the Mac mini runner (main only), which
     takes an online SQLite backup to
     `services/homebox/.local/db-backups/homebox-<stamp>.db` (700/600, git-ignored),
     picks the one group owned by the sole owner user (refusing if that is
     ambiguous), and inserts one single-use, 10-minute invitation for it. Docker
     on macOS does not share SQLite's WAL memory with the host, so the host job
     runs `docker stop` and `docker start` on the service container (a few seconds,
     plain docker, never compose) around each write. The
     box registers the bot with `POST /api/v1/users/register`, signs in, mints
     the API key, then a second host job deletes the invitation and verifies
     the bot is a member of the owner's group. The token plaintext never leaves
     the box. Rolling back: delete the bot user and its key in Homebox, or
     restore the backup with the container stopped.
     For Mealie, `auth: bot-only` skips steps 1 to 4. The host job confirms
     group `Home` and household `Family` on the live instance, creates a
     non-admin user through Mealie's own repository code in the `mealie`
     container, signs in on `http://127.0.0.1:9925`, and mints the token with
     `POST /api/users/api-tokens`. The token returns to the box sealed to a
     one-time public key and is written to
     `<secrets root>/mealie-chef-token` (700 dir, 600 file). A rerun reuses
     that file. `--rotate-client-secret` mints a replacement. The public
     Access hostname is not used, and Joe's owner password is not used.
- `--dry-run` is read-only: `gh secret list`, discovery, status and a login
  with the stored credential, never a write. `--until <step>` stops after a step (before
  the host jobs: `--until client-credentials`); `--check-owner-identity` also dispatches the
  read-only identity job during a dry run.
- Output is the handoff: file paths and key names, never a value. Every change
  is recorded in the audit log without values.

To onboard another OIDC service: add an entry to `oidc-apps.yaml`, declare the
client id and secret in the service's `ops.yaml` and `service-secrets.yaml`
(and Authentik's), set `route_auth: authentik_oidc`, run `app render` and
`scripts/generate-service-secret-workflow-env`, add an adapter if the service
needs a bot account, then `app onboard <slug> --dry-run` followed by the real
run. A bot-only service sets `auth: bot-only` and a bot adapter, and leaves
its existing login and route alone. Improve the tool in place rather than
working around it.

## Service accounts

Bots and services that call a forward-auth app use their own Authentik
service account, never a person's login and never an unauthenticated URL.
There is one account per consumer, named `sa-<consumer>`.

- `service-accounts.yaml` lists each account, the apps it may call, and where
  its app password is stored. It holds no values.
- `scripts/authentik-sa render` generates `blueprints/50-service-accounts.yaml`
  (users of type `service_account`, one group per account, one policy binding
  per app) and the account choices in
  `.github/workflows/authentik-service-accounts.yml`. `scripts/authentik-sa
  check` fails CI on drift, on an application with a provider but no binding
  (it would admit every user), and on a hand-written blueprint that puts a
  service account in a group. On the host, `list` exits non-zero when any
  service account is in a group other than its own or in a superuser group,
  or when it or its group holds any RBAC role,
  so a membership added by hand in the UI is caught.
- Blueprint 50 also adds a deny stage to `default-authentication-flow` that
  runs only for service accounts, so they cannot get an interactive session
  at `auth.home.feocco.com`, with or without their app password.
- Credentials are app passwords: expiring, 45 days, rotated at day 30, with a
  short grace window for the previous one. Rotation runs on the 1st of each
  month. `rotate` is a no-op that reports `unchanged` when the current
  managed app password is younger than `rotate_after_days` (never less than
  30), unless Authentik's expiry is within 31 days or already past; then
  rotate proceeds as a safety override, even if the password is still under
  30 days old. That 31-day override is what makes a 1 February issue get
  replaced on 1 March (28 or 29 days later, 16 or 17 days of life left)
  instead of waiting until April, when the password would already be dead.
  `list` exits non-zero and says why when any account's current managed app
  password is within 16 days of expiry or already expired. The weekly list
  stays at 16 days so a healthy password does not fail and phone Joe during
  the second half of its life. The monthly rotate, not the weekly list, is
  what closes the short-month gap.
  Grace-window leftovers from a finished rotation are ignored. To replace a
  password early, `revoke` it first, then `rotate`. `rotate` first applies blueprint 50
  (a deploy does not restart Authentik, so a new blueprint would otherwise wait
  for the hourly discovery) and prunes the account's expired app passwords.
  Applying blueprint 50 also re-applies blueprint 40 (its required
  `metaapplyblueprint` entry), and 40's outpost entry replaces the embedded
  outpost's provider list, so a forward-auth provider added by hand in the UI
  is undone by a rotation. No Authentik admin API token exists; writes happen
  only through `ak shell` in the `authentik-service-accounts` workflow on the
  macmini runner.

Lifecycle, from the bot box:

```bash
scripts/authentik-sa rotate sa-example    # issue or rotate, write the box secret, smoke test
scripts/authentik-sa smoke sa-example     # HTTPS only; refuses http://
scripts/authentik-sa fetch sa-example <https url of a forward-auth app>   # caller helper
scripts/authentik-sa list                 # accounts, groups, last_login, token ids and expiry (no values); fails if a current password is within 16 days of expiry or already expired, or the host job failed
scripts/authentik-sa watchdog             # dead-man: fails if the weekly check has not passed in 8 days, its newest run failed, or a run is stuck
scripts/authentik-sa revoke sa-example    # delete every app password and session
scripts/authentik-sa prune                # delete expired managed app passwords
scripts/authentik-sa delete sa-example    # after dropping the manifest entry and applying blueprint 50: delete the user, its group, tokens and sessions
```

Weekly check and alerts (quiet: only failures, near-expiry and missed runs
reach Joe, never a success):

- `.github/workflows/authentik-sa-weekly-check.yml` runs `host-apply --action
  list` on the macmini runner every Monday. It never rotates and reads no
  secret. When the list fails (a password within 16 days of expiry, expired,
  not expiring, or an account with extra groups or roles) or the job fails
  before it lists, `host-notify` pushes one notification to Joe through the
  `homelab-functions` container, using the token already in that container.
- `.github/workflows/authentik-sa-watchdog.yml` runs daily. A GitHub-hosted
  job still evaluates the dead-man check when both home runners are down.
  `authentik-sa watchdog` fails when the weekly check has not passed in 8
  days, its newest run failed, or a run has been queued or running for over
  6 hours. A second job on the nasfeo runner runs the same check and, on
  failure, `host-notify --container homelab-smoke-signal` pushes to Joe
  through that container's existing token. That is the missed-run alert:
  Joe's Gmail filter archives GitHub's failed-workflow emails, so those do
  not count. If the whole Mac mini is down, homelab-smoke-signal already
  pages for the outage.
- On the bot box, `rotate`, `list` and `watchdog` take `--notify`: on a
  non-zero exit they push to Joe with `$HOMELAB_FUNCTIONS_TOKEN`. Box `list`
  exits non-zero whenever the host run failed, and `rotate` refuses to mint a
  password when the host list it relies on failed or did not report the
  account. The rotation routine stays monthly on the 1st.

`rotate` generates the value in-process, writes it to the
`authentik-service-accounts` environment (main only) from stdin, and
dispatches the workflow, which passes it to `docker exec -e SA_KEY` by name.
Box consumers then read `$HOME/agent-data/secrets/authentik-sa/<name>.env`
(600 inside a 700 root). For a box-only account the environment copy is
deleted after the host applies it. Each action appends a line without
values to the box audit log; Authentik Events record token changes and
every login.

Callers must use `https://` URLs and must load the credential through
`scripts/authentik-sa fetch <name> <https-url>` (or code with the same
HTTPS-only refusal), never a hand-built `curl -u`: HSTS protects browsers,
not scripts.

Callers send HTTP Basic (`<name>:<app password>`) on every request and do not
keep the outpost cookie, so a revoked password stops working within about 60
seconds (the outpost's header cache). Caddy drops the `Authorization` header
before the app sees it.

Retire an account by setting `retired: true` and rendering: the account is
deactivated and its bindings are removed. Revoke first.

To remove an account completely, delete its entry from `service-accounts.yaml`,
run `scripts/authentik-sa render`, merge and deploy so blueprint 50 no longer
manages the user (a removed blueprint entry does not delete the Authentik
object), take an Authentik Postgres backup, then run
`scripts/authentik-sa delete <name>`. `delete` refuses if the name is still in
the manifest, if the user is not a service account, or if it has groups or
roles other than its own group. It emits `last_login` and recent event action
names (no values) before deleting. The workflow account choice always offers
`none`, which list, prune and delete use; delete passes the name in the free-text
`delete_account` input, because the choice only lists accounts still in the
manifest and GitHub rejects any other value.

## Backup, recovery, and upgrades

Authentik's Postgres database is the durable source for accounts, credentials,
membership, MFA enrollment, and sessions. Before upgrades or material identity
changes, write a timestamped custom-format dump to secure storage outside the
repo and runtime tree:

```bash
docker compose exec -T authentik-postgres \
  pg_dump -U authentik -d authentik --format=custom \
  > /secure/backup/path/authentik-$(date +%Y%m%d-%H%M%S).dump
```

Keep the database volume during rollback. Recovery should stop the server and
worker, restore a verified dump into Postgres, and restart with an image version
compatible with that database. Perform a restore drill before treating backups
as proven.

For upgrades, update the pinned Authentik image in both `docker-compose.yml`
and `ops.yaml`, review the upstream migration notes, take the database backup,
deploy as a production-host canary, and run the full validation above. Merge to
`main` and redeploy only after local and Google login paths pass.

## External provider boundaries

The Google Cloud project owns the OAuth client and authorized callback; the
blueprint owns how Authentik consumes it. Tailscale administration owns service
approval and grants; route manifests and host configuration own the intended
TailVIP mapping. Reconcile those provider-side actions with git and validation
rather than treating console state as durable configuration.
