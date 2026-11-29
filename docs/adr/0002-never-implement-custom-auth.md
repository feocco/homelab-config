# ADR 0002: Never build custom auth; reuse the homelab IdP when auth is needed

- Status: Accepted (security review, 2026-11-01, with the conditions below)
- Amends: [ADR 0001](0001-unified-homelab-identity.md)

## Context

`waiting.home.feocco.com` shipped with its own sign-in form that took a shared
API token and set an app-signed session cookie. That is custom authentication:
a second credential store and session system next to Authentik, with no MFA,
no central logout, and no group policy. ADR 0001 only describes multi-user apps
that are native OIDC clients, so it gave owner-only tools no sanctioned path.

## Decision

Homelab principle: **never build custom auth. If a service needs auth, reuse
the homelab IdP (Authentik).** Services with nothing sensitive can stay open on
the tailnet, and shared-functions calls use the existing tokens. Auth is not
required everywhere. Each Caddy route declares `route_auth`:

| Value | Use |
| --- | --- |
| `authentik_oidc` | Multi-user apps that own per-user data (ADR 0001 contract). |
| `authentik_forward_auth` | Owner-only tools with sensitive content. Caddy gates the route through the Authentik embedded outpost; the app has no login code. |
| `idp` | Authentik itself. |
| `tailnet_open` | Nothing sensitive; open on the tailnet. Listed in the check's allowlist. |
| `api_token` | Machine API using existing bearer tokens. Listed in the check's allowlist. |

Forward-auth rules:

- Caddy strips every client-supplied `X-Authentik-*` header on every request,
  then copies identity headers only from Authentik's auth response. Apps behind
  `authentik_forward_auth` may trust `X-Authentik-*` only because the app port
  binds to the host and is reachable only through Caddy.
- `route_auth_bypass_paths` may list only `/health` (exact match) and
  `/v<N>/*` bearer-token API prefixes. The app must enforce its bearer token on
  every route under the prefix, proven by app tests. `/docs`, `/openapi.json`
  and every browser page stay behind forward auth.
- Fail closed: a missing or empty identity header returns 401. Apps never fall
  back to a default user.
- Isolation: a forward-auth app publishes ports only on literal `127.0.0.1`,
  never uses `network_mode`, and sits alone on its Compose project network, so
  nothing but Caddy can reach it and set headers. That project network may
  declare an explicit IPAM subnet in `10.87.0.0/16` (one `/24` per service)
  when Docker's default address pools cannot allocate another auto network;
  it must not join an external or shared network. `scripts/tests/check-idp-isolation`
  enforces this for every service listed below.
- When a forward-auth app is also reachable without Caddy (a
  `tailscale-serve` port, or other containers via `host.docker.internal`),
  set `route_proxy_secret_env` in its `ops.yaml`. Caddy then adds
  `X-Homelab-Proxy-Auth` from its environment in the authenticated handle,
  where the value comes from the host-shared private overlay
  (`<host>/shared.env`, one copy that both Caddy and the app render),
  after `forward_auth`, and strips client copies at site level. The app
  compares it in constant time before trusting any `X-Authentik-*` header,
  and answers 401 when the secret is unset or wrong (HL-SEC-011).
- The authenticated handle drops the client `Authorization` header after
  `forward_auth`, so Basic credentials reach Authentik and never the app. The
  bypass handle keeps it for bearer callers.
- Accepted residual (HL-SEC-011, low): the Authentik embedded outpost's access
  log records the full request path, so a client that calls
  `/outpost.goauthentik.io/start?rd=<url>` directly with a capability link in
  `rd` leaves that link in the authentik-server log. The normal signed-out
  redirect does not log it. The log stays on the Mac mini, readable only from
  the tailnet, and the links are read-only, need a homelab-owners session and
  expire within 7 days.
- A forged client `X-Authentik-Username` is stripped by Caddy; this is verified
  live on each new forward-auth route.
- The ADR 0001 rule "proxy-supplied identity headers are never trusted" still
  holds for `authentik_oidc` apps. It does not apply to forward-auth apps, whose
  only identity source is the Caddy-stripped, Authentik-set header.

`scripts/tests/check-route-auth` enforces this in CI.

## Services using forward auth

- `fleet-catchup`
- `homelab-functions`
- `honeymoon-planner`
- `waiting`

## Consequences

- Each forward-auth app needs an Authentik proxy provider (forward auth, single
  application), an application with a group binding, and membership in the
  embedded outpost. Waiting, Fleet Catch-Up and Honeymoon Planner are defined in
  `services/authentik/blueprints/40-waiting-forward-auth.yaml`. That blueprint
  replaces the embedded outpost provider list, so every forward-auth provider
  is named there. It applies on the next authentik deploy.
- The allowlist is seeded with every currently open route. The check never
  forces auth onto an existing service; it only stops new routes from shipping
  without an explicit choice.
