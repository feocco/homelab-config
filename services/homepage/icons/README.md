# Homepage icons

Vendored copies of the icons shown on the homelab front door.

Homepage would otherwise load bare names such as `github.png` from
`https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons`. That repository is
over 1 GB, and jsDelivr's package limit is 50 MB, so those requests often
return 403 even when a HEAD request looks fine. These files are served
same-origin from `/icons/` by the Homepage container.

Sources:

- PNG files: [homarr-labs/dashboard-icons](https://github.com/homarr-labs/dashboard-icons) (MIT)
- `mdi-*.svg`: [Pictogrammers Material Design Icons](https://github.com/Templarian/MaterialDesign) (Apache-2.0)
- `si-*.svg`: [Simple Icons](https://github.com/simple-icons/simple-icons) (CC0-1.0)

SVG fills are set to `#94a3b8` so the glyphs stay visible on both the dark and
light Homepage themes. Add a new icon by dropping the file in this directory
and setting `dashboard_icon` (or `icon` in `manual-links.yaml`) to the short
name. The generator and `scripts/check-dashboard-icons` take care of the rest.
