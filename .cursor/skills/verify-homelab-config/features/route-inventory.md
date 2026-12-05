# Route inventory

Route inventory is the read-only list of HTTPS routes the smoke will probe. It is the step you run when a later probe fails and you need to see the URL the script derived.

## Sub-features

- `inventory-list` prints one line per route.
- `inventory-authentik` fails when an Authentik route cannot be probed at `/`.

## How to get to it (user POV)

- From a checkout of this repo, ask which hostnames the next smoke will hit.
- There is no web page for this list. The command is the view.

## Driving it with verify-homelab-config

Preconditions:

- The checkout contains `services/*/ops.yaml` and `hosts/*/services.yaml`.
- No server is required.

- **List routes.** Run `scripts/verify-homelab-config doctor`. Exit code is 0. The last line is `doctor: ok routes=` followed by the route count. Each earlier line names a service, a hostname, `auth`, `health`, and `authentik_redirect=yes` or `no`.
- **Confirm the IdP routes.** The same output includes `homelab-functions` with `authentik_redirect=yes` and `pirate-radio` with `authentik_redirect=yes`.
- **Confirm open routes stay open in the list.** The same output includes `homepage` with `authentik_redirect=no`.
- **Proof.** Save the command stdout. Doctor writes no transcript. The stdout is the proof.

## Gotchas

- A service with `route_exempt_reason` and no `route_hostname` is absent. `bedtime` is one of those. Do not treat its absence as a failed health check.
- Disabled host entries are absent. Doctor reads the same route set Caddy uses.
- Doctor does not open a socket. A green doctor does not mean the homelab is up.
