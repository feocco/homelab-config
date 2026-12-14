# Nest Web Snapshot

Runtime config for [feocco/nest-web-snapshot](https://github.com/feocco/nest-web-snapshot):
full-resolution (1920x1080) stills of Google/Nest cameras, copied from the
Google Home web live view by a headed Chrome with a persistent, signed-in
profile. homelab-functions calls it first for camera snapshots and falls back
to Home Assistant WebRTC (`SNAPSHOT_SOURCES` in its env).

- API: `http://maclabs-mac-mini.taildf3445.ts.net:8114`, tailnet only, every
  route except `/health` and `/ready` needs `Authorization: Bearer $NEST_WEB_SNAPSHOT_TOKEN`.
  `GET /cameras`, `GET /snapshot/{camera}` (JPEG plus `X-Snapshot-*` headers),
  `GET /status`, `POST|DELETE /signin`. `/health` is 200 while the process is up;
  `/ready` is 503 only when a Google session that worked has been signed out (not before the first sign-in) and is what the `nest_web_snapshot_signed_out`
  alert probes.
- Chrome runs with `mem_limit: 2g` and `pids_limit: 512`.
- Profile: `data/profile` (mode 700). Not backed up and never copied anywhere:
  it holds a Google session.

## Sign in (first deploy, or when the Google session expired alert fires)

1. `curl -X POST -H "Authorization: Bearer $NEST_WEB_SNAPSHOT_TOKEN" http://maclabs-mac-mini.taildf3445.ts.net:8114/signin`
2. The response has `url` (port 8115, tailnet only) and a random `password`
   for this window only. Open `url` on a tailnet device and sign in to Google in
   the browser shown. Without the password the view refuses the connection.
3. The window closes itself once Google Home loads signed in (or after 15
   minutes). `/health` then shows `signed_in: true`.

Deploy checks:

```bash
LC_ALL=C ./scripts/validate-service-rollout --service nest-web-snapshot --host macmini --check config --mode strict
./scripts/homelab-deploy --host macmini nest-web-snapshot --dry-run
```
