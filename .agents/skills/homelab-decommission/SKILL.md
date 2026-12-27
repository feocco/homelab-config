---
name: homelab-decommission
description: Use when retiring a homelab service and you need to plan, apply, or verify that every remaining trace is gone with scripts/homelab-decommission.
---

# Homelab decommission

Use `scripts/homelab-decommission` after a service is already retired. Plan is
the default and is read-only. `--apply` needs a verified backup. Details live
in `docs/decommission.md`.

## Verify exit codes

`--verify` has three outcomes:

- Exit 0: every surface was checked and no leftovers remain. The tool prints
  `verify: zero traces`.
- Exit 1: leftovers remain. The tool names each leftover.
- Exit 2: leftovers are gone and at least one surface is unchecked. The tool
  prints `verify: incomplete` and lists each unchecked surface with the
  reason.

Exit 2 is incomplete. Do not treat it as a pass. `unchecked` means the path
or live API was not reachable. It does not mean the surface is gone.

The tool also lists unchecked surfaces when leftovers remain, so one run
shows the full picture. Leftovers still exit 1 in that case.

Backup copies are read from the runtime homelab-backup compose `/app/data`
bind, resolved the same way deploy resolves it. A leftover
`services/homelab-backup/data` dir is a separate surface when it still
exists. A missing or unreadable declared path is unchecked, so `--verify`
exits 2.
