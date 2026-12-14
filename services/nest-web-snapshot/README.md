# Nest Web Snapshot

Runtime config for [feocco/nest-web-snapshot](https://github.com/feocco/nest-web-snapshot):
full-resolution (1920x1080) stills of Google/Nest cameras, copied from the
Google Home web live view by a headed Chrome with a persistent, signed-in
profile. homelab-functions calls it first for camera snapshots and falls back
to Home Assistant WebRTC (`SNAPSHOT_SOURCES` in its env).

- API: `http://maclabs-mac-mini.taildf3445.ts.net:8112`, tailnet only, every
  route except `/health` needs `Authorization: Bearer $NEST_WEB_SNAPSHOT_TOKEN`.
  `GET /cameras`, `GET /snapshot/{camera}` (JPEG plus `X-Snapshot-*` headers),
  `POST|DELETE /signin`.
- Profile: `data/profile` (mode 700). Not backed up and never copied anywhere:
  it holds a Google session.

## Sign in (first deploy, or when `/health` says `signed_in: false`)

1. `curl -X POST -H "Authorization: Bearer $NEST_WEB_SNAPSHOT_TOKEN" http://maclabs-mac-mini.taildf3445.ts.net:8112/signin`
2. Open `SIGNIN_URL` (port 8113, tailnet only) on a tailnet device and sign in
   to Google in the browser shown.
3. The window closes itself once Google Home loads signed in (or after 15
   minutes). `/health` then shows `signed_in: true`.

Deploy checks:

```bash
LC_ALL=C ./scripts/validate-service-rollout --service nest-web-snapshot --host macmini --check config --mode strict
./scripts/homelab-deploy --host macmini nest-web-snapshot --dry-run
```
