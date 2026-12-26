# Compose logging

Compose logging is the checked-in `logging` block on every discovered Compose service. This check loads those files with `yaml.safe_load`, compares normalized driver and options to `docs/compose-logging-policy.yaml`, and dumps a stable identity map so a later cut of repeated logging blocks can be proven against the current resolved config.

## Sub-features

- `logging-policy` requires every discovered container to match the default block or exactly one declared exception.
- `logging-resolve` dumps canonical resolved logging JSON with `--dump-resolved`.
- `logging-compare` proves two repo roots resolve identically with `--compare-resolved`.

## How to get to it (user POV)

- Read `docs/compose-logging-policy.yaml` for the default `local` `10m` / `1` / `false` block and the six current exceptions.
- Read a service `docker-compose.yml` `logging` mapping. Authentik already shares options through a YAML anchor.
- There is no web page for this policy. The command is the view.
- Before a cut that replaces repeated logging blocks with anchors or `x-` / `<<` merges, dump the current tree. After the cut, compare the candidate root to that baseline root.

## Driving it with verify-homelab-config

This feature does not use `scripts/verify-homelab-config`. Drive it with the Compose logging check.

Preconditions:

- Check out `feocco/homelab-config` with `hosts/*/services.yaml`, the discovered Compose files, `github-runner/docker-compose.yml`, and `docs/compose-logging-policy.yaml` present.
- Put the repo root on the working directory.

Discovery and resolve contract:

- Compose files come from every `hosts/*/services.yaml` `path`, including `enabled: false`, plus `github-runner/docker-compose.yml`. Shared paths are deduplicated. `docker-compose.yml` wins over `compose.yml`.
- The skill asset `.agents/skills/homelab-docker-deploy/assets/docker-compose.service.yml` is not discovered. Do not glob `services/*/docker-compose.yml`.
- Each file is loaded with `yaml.safe_load`. Anchors, aliases, and `<<` merge keys resolve. Broken aliases and broken merges fail.
- Top-level `include` or a service `extends` fails.
- A Compose override file next to a discovered Compose file fails. `compose up` would merge it.
- Logging scalars normalize the way Compose does: YAML 1.1 bool tokens stay as written (`false` and `no` stay distinct), int to a decimal string, str unchanged. Missing keys stay missing. Missing `compress` is not treated as `"false"`. `${...}` is not interpolated.
- Unquoted `max-file: 1` matches quoted `"1"`.
- Dump identity is `"<compose_relpath>:<service>"`. The value includes `container_name` when present and the normalized logging. Dump omits policy.
- `--compare-resolved` reloads both repo roots. It does not trust printed dump JSON.

- **Run the check.** `scripts/tests/check-compose-logging`. Exit 0. The same check runs in `scripts/verify --job deploy-tooling` through `scripts/test-deploy-tooling --offline`.
- **Self-test only.** `scripts/tests/check-compose-logging --self-test`. Exit 0.
- **Dump resolved logging.** `scripts/tests/check-compose-logging --dump-resolved`. Prints sorted-key JSON.
- **Prove zero drift before and after a cut.** Keep a baseline tree, apply the candidate rewrite, then compare the two repo roots:

```bash
git worktree add /tmp/compose-logging-baseline main
scripts/tests/check-compose-logging --dump-resolved /tmp/compose-logging-baseline
scripts/tests/check-compose-logging --dump-resolved .
scripts/tests/check-compose-logging --compare-resolved /tmp/compose-logging-baseline .
```

`--compare-resolved` takes two repo roots, not dump JSON files. Exit 0 means every container identity, `container_name`, and normalized logging mapping matches. After compare, run the default policy check on the candidate.

- **Proof.** Keep the command, stdout/stderr, and exit code. `--compare-resolved` of a tree against itself must pass.

## Gotchas

- This check proves checked-in Compose YAML. It does not prove live Docker daemon log opts, runtime `${...}` interpolation, or a later policy change.
- Service keys must stay unique across discovered files. An exception that matches no container, or whose container now uses default logging, fails.
- `include` and `extends` fail because Compose 1.29.2 cannot deploy `include`, and `extends` can hide logging in another file.
- Override files fail because `homelab-deploy` runs `compose up` in the service directory with no `-f`, and Compose merges those files.
- `compose.yml`, `compose.yaml`, and `docker-compose.yaml` beside `docker-compose.yml` fail because `docker compose` may load the alternate file instead.
- Do not modify Compose files as part of running this check. The check is read-only.
