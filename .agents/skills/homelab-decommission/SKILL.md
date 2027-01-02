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
- Exit 1: leftovers remain. The tool names each leftover. Unchecked
  surfaces are listed too. Leftovers win, so the exit is 1 even when a
  declared path is missing or unreadable.
- Exit 2: leftovers are gone and at least one surface is unchecked. The tool
  prints `verify: incomplete` and lists each unchecked surface with the
  reason. An unexpected exception also exits 2.

Exit 2 is incomplete. Do not treat it as a pass. `unchecked` means the path
or live API was not reachable. It does not mean the surface is gone.

`--offline` skips live API and `gh` lookups and reads `--live-dir` fixtures
instead. A missing DNS, Actions secrets, or code-search fixture is
unchecked. `--verify` then exits 2 if no leftovers remain.

Backup copies are read from the `homelab-backup` service `/app/data` bind
in the runtime compose file, resolved the same way deploy resolves it.
Another service's `/app/data` bind is ignored. A missing `homelab-backup`
service, a missing or unreadable declared path, or a `state.json` that is
corrupt, unreadable, or not a JSON object is unchecked. If leftovers also
remain, `--verify` still exits 1 and lists the unchecked surface.
