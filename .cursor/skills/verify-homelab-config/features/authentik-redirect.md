# Authentik redirect

An Authentik route answers an unauthenticated GET of `/` with a redirect to the homelab IdP. The IdP host is `auth.home.feocco.com`. A same-host Location under `/outpost.goauthentik.io/` also counts, because Caddy's forward auth sends the browser there first.

## Sub-features

- `redirect-forward-auth` covers `route_auth: authentik_forward_auth`.
- `redirect-oidc` covers `route_auth: authentik_oidc`.
- `redirect-reject` fails a 200 and fails a redirect to any other host.

## How to get to it (user POV)

- Open `https://homelab-functions.home.feocco.com/` with no cookie. `homelab-functions` is `authentik_forward_auth`.
- Open `https://reader.home.feocco.com/` with no cookie. `pirate-radio` is `authentik_oidc` on that hostname.
- Do not use `/health` or `/v1/` on `homelab-functions`. Those paths skip forward auth.
- `tailnet_open`, `api_token`, and `idp` routes are not this feature.

## Driving it with verify-homelab-config

Preconditions:

- `scripts/verify-homelab-config doctor` exits 0 and lists `homelab-functions` and `pirate-radio` with `authentik_redirect=yes`.
- For `live`, the host can resolve those names. No Authentik password is required. The check stops at the redirect.

- **Fixture forward auth.** Run `scripts/verify-homelab-config self-test`. The transcript contains `PASS authentik_redirect gated` with a Location on `auth.home.feocco.com`.
- **Fixture outpost.** The same transcript contains `PASS authentik_redirect outpost` with a Location under `/outpost.goauthentik.io/`.
- **Fixture OIDC.** The same transcript contains `PASS authentik_redirect oidc` with a Location on `auth.home.feocco.com`.
- **Reject a bare 200.** The same transcript contains `FAIL authentik_redirect no-redirect`.
- **Reject another host.** The same transcript contains `FAIL authentik_redirect evil` and a Location on `evil.example`.
- **Probe the homelab.** Run `scripts/verify-homelab-config live`. `homelab-functions` and `pirate-radio` each have `PASS authentik_redirect`. Exit code is 0.
- **Proof.** Keep the transcript. `self-test: ok` and exit 0 are required for the fixture. A missing `FAIL` line is a failed proof even when the process exits 0. The script exits 0 only when those `FAIL` lines are present.

## Gotchas

- Following the redirect lands on Authentik and hides the status the check needs. The script does not follow it.
- A Location of `https://evil.example/outpost.goauthentik.io/start` is not a pass. The outpost path counts only on the route host.
- `open` in the fixture is `tailnet_open`. It must not gain an `authentik_redirect` line.
- The fixture does not run Caddy or Authentik. `live` is the deployed proof.
