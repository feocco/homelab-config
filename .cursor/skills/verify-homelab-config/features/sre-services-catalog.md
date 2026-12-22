# SRE services catalog

The SRE services catalog is `services/homelab-sre-agent/config/services.yaml`. `homelab-sre-agent` loads it with `load_catalog` in `homelab_sre_agent/metadata.py`. This check reimplements that resolver and then applies a stricter schema so Nightly Audit Engineer can generate the file from the service catalog with zero behavioral drift.

## Sub-features

- `catalog-schema` rejects unknown keys, wrong types, bad repo refs, missing deploy paths, and shadowed containers.
- `catalog-resolve` dumps canonical resolved `ServiceMetadata` JSON with `--dump-resolved`.
- `catalog-compare` proves two catalogs resolve identically with `--compare-resolved`.

## How to get to it (user POV)

- Read `services/homelab-sre-agent/config/services.yaml`. The agent mounts that file at `/app/config/services.yaml`.
- There is no web page for this catalog. The command is the view.
- Intentional exceptions that must survive generation unless explicitly approved: `bedtime` `issue_repo` (`feocco/homelab-config` while `source.repo` is `feocco/bedtime`), `homebox` `source.repo` (`feocco/homelab-config`), per-service `sre.autofix` and `sre.repo_daily_limit`, and any `sre.routing` entries.

## Driving it with verify-homelab-config

This feature does not use `scripts/verify-homelab-config`. Drive it with the catalog check.

Preconditions:

- Check out `feocco/homelab-config`. If `services/homelab-sre-agent/config/services.yaml` is absent, run `scripts/generate-sre-services` first.
- Put the repo root on the working directory.

`load_catalog` contract:

- Top-level mapping with `defaults` (`issue_repo`, `deploy_repo`, default `feocco/homelab-config`) and `services` (`name -> dict`).
- Per service: `name`; `containers` (default `(name,)`); `images` (default `()`); `source.repo` / `source.path_hint`; `issue_repo` = explicit or `source.repo` or default; `deploy.repo` / `deploy.path`; `runbook_url`; `labels` (default `("homelab-sre",)`); `sre.enabled` / `sre.autofix` (default false); `sre.repo_daily_limit` (default 1, `>= 0`); `sre.routing.operational_dependencies` as `(dependency, pattern, reason)` with default reason `"{dependency} matched an operational dependency routing rule."`.
- `ServiceCatalog.match` prefers an exact `container_name` in `service.containers` in service order, then `fnmatch(image, pattern)` across `service.images` in service order.

Strict invariants on top of that resolver:

- Unknown top-level, per-service, `source`, `deploy`, `sre`, or `sre.routing` keys fail.
- `sre.enabled` and `sre.autofix` must be YAML booleans when present; `autofix: true` requires `enabled: true`.
- `sre.repo_daily_limit` must be a non-negative int, not a bool.
- Repo refs match `^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`.
- `source.path_hint` is a clean relative path. `deploy.path` is a directory in the repo.
- `runbook_url` is `https://`. A `https://github.com/feocco/homelab-config/(tree|blob)/main/<relpath>` URL must exist in the repo.
- `containers` are non-empty and unique within and across services. `images` are non-empty and unique within a service. `labels` are non-empty, unique within a service, and include `homelab-sre`.
- Routing rules, when present, have non-empty `dependency`, `pattern`, and `reason`. Regex-like patterns must compile. Runtime matching is `fnmatch`.
- Every declared container matches back to its own service.

- **Run the check.** `scripts/tests/check-sre-services-catalog`. Exit 0. The same check runs in `scripts/verify --job deploy-tooling` through `scripts/test-deploy-tooling --offline`.
- **Self-test only.** `scripts/tests/check-sre-services-catalog --self-test`. Exit 0.
- **Dump resolved metadata.** `scripts/tests/check-sre-services-catalog --dump-resolved`. Prints sorted-key JSON.
- **Prove zero drift before generating.** Keep a baseline, generate or edit the candidate, then compare:

```bash
git show main:services/homelab-sre-agent/config/services.yaml > /tmp/services-baseline.yaml && scripts/tests/check-sre-services-catalog --compare-resolved /tmp/services-baseline.yaml services/homelab-sre-agent/config/services.yaml
```

Exit 0 means every resolved field matches. A mismatch prints per-service field diffs and exits non-zero.

- **Proof.** Keep the command, stdout/stderr, and exit code. `--compare-resolved` of a file against itself must pass.

## Gotchas

- `load_catalog` ignores unknown keys and coerces some types. This check does not. A generator typo that the agent would silently drop still fails here.
- `bedtime` `issue_repo`, `homebox` `source.repo`, per-service `sre.autofix` / `repo_daily_limit`, and `sre.routing` must survive `--compare-resolved` identically unless the change is explicitly approved.
- Image overlap across services is allowed. Container overlap is not. Match walks containers first, then images, in service order.
- Do not modify `services.yaml` as part of running this check. The check is read-only.
