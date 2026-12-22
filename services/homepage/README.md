# Homepage

Generated homelab front door sourced from `homelab-config`.

- Primary LAN URL: `https://home.feocco.com`
- Legacy LAN aliases: `http://home.arpa` and `http://homepage.home.arpa`
  redirect through Caddy when those DNS records still exist.
- Config files in `config/` are generated during deploy
- The top search bar filters service and bookmark tiles. `custom.js` and
  `custom.css` live in `services/homepage/` and are copied into `config/` at
  generate time. Do not restore a DuckDuckGo search widget.
- Service tiles come from `dashboard_*` fields in service `ops.yaml` files
- External/manual links come from `manual-links.yaml`
- The Home Assistant tile href is `{{HOMEPAGE_VAR_HA_EXTERNAL_URL}}`. Homepage
  substitutes `HOMEPAGE_VAR_HA_EXTERNAL_URL` from the rendered `.env`.
- Tile, bookmark, and section icons are vendored in `icons/` and mounted at
  `/app/public/icons`. Homepage would otherwise load them from the jsDelivr
  dashboard-icons CDN, which 403s because that repo is larger than jsDelivr's
  50 MB package limit. `scripts/check-dashboard-icons` fails CI if a tile,
  bookmark, or layout group is missing an icon, a file is missing, or an
  icon still points at that CDN.
- Remote access links in `manual-links.yaml` use browser protocol handlers such
  as `ssh://` and `vnc://`; client machines must allow those handlers.
- Generated service tiles for enabled Mac mini HTTP services include Homepage
  `siteMonitor` checks against `host.docker.internal:<port><health_path>`.
  These green/red dots are best-effort UI hints; Grafana and Prometheus remain
  the monitoring source of truth.
- Docker socket access is intentionally not mounted

Preview the generated config without writing tracked files:

```bash
tmpdir="$(mktemp -d)"
./scripts/generate-homepage-config --output "$tmpdir"
```
