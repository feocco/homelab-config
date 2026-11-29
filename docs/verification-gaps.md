# Verification gaps

Inventory of live verification for Git repos whose services are enabled in
this repo. Later comment-removal work should read this page before editing
an app repo.

Checked against `origin/main` at `cf4b978167c81b29f347fedd58d42c651259b44b`
on 29 Nov 2026. Scope is `enabled: true` in `hosts/macmini/services.yaml` or
`hosts/nasfeo/services.yaml`, joined to the Compose image and
`services/homelab-sre-agent/config/services.yaml` `source.repo`. This pass did not
SSH to either host and did not probe tailnet health URLs, so "running" here
means the host manifest enables the service. `homelab-functions` MCP was
unavailable.

Live verification is a check that runs the service and asserts behavior: a
`/verify` skill, or a Playwright suite. A blackbox `http_2xx` probe, a unit
test, and a typecheck are recorded separately. A behavior-bearing refactor
is blocked where no live verification exists. A comment-only deletion is
not blocked.

Prometheus blackbox targets below are the checked-in
`services/homelab-monitor/prometheus/prometheus.yml` `blackbox-http` job.
They assert HTTP 2xx. They do not assert behavior.

## In scope

Enabled app repos, plus this repo:

`feocco/homelab-config`, `feocco/homelab-functions`, `feocco/pirate-radio`,
`feocco/hass-janitor`, `feocco/homelab-sre-agent`,
`feocco/homelab-log-watcher`, `feocco/mealie-planner`, `feocco/bedtime`,
`feocco/plant-monitor`, `feocco/laundry-monitor`,
`feocco/instacart-history-service`, `feocco/streaming-sessions`,
`feocco/waiting`, `feocco/home-ops`, `feocco/honeymoon-planner`,
`feocco/homelab-smoke-signal`.

`honeymoon-planner` and `homelab-smoke-signal` were not on the expected
candidate list. Both are enabled (`macmini` and `nasfeo`).

`dog-bowl-monitor` and `deploy-gate` were candidates and are excluded below.

## Gap table

| Repo | What exists | What is missing | Comment-driven changes |
| --- | --- | --- | --- |
| homelab-config | On pull requests and pushes to `main`, `.github/workflows/workflow-policy.yml` runs workflow-policy checks, `scripts/tests/check-workflow-policy`, `scripts/tests/check-route-auth`, and `scripts/tests/check-idp-isolation`. `scripts/test-deploy-tooling` exists and is not called by any workflow. | Typecheck, Playwright, a `/verify` skill, a CI run of `scripts/test-deploy-tooling`, and a CI smoke of a deployed service. | Behavior-bearing refactors are blocked. Comment-only deletions are not. |
| homelab-functions | `.github/workflows/tests.yml` runs pytest on pull requests. `.cursor/skills/verify-homelab-functions` drives a local process (health, docs, bearer auth, notify, MCP, Pebble). Blackbox probes `http://host.docker.internal:8091/health`. | Ruff and pyright on `main`. Playwright. The test workflow does not run on push to `main`. The verify skill is not a CI job. | Behavior-bearing refactors are not blocked: use the verify skill. Comment-only deletions are not. Do not open another ruff/pyright pull request; [#19](https://github.com/feocco/homelab-functions/pull/19) is open. |
| pirate-radio | `.github/workflows/ci.yml` runs `npm test` (vitest) and `npm run build` (`tsc`) on pull requests and pushes to `main`. `npm run qa` is Playwright and is not in that workflow. `.cursor/skills/verify-pirate-radio` drives a local reader. Blackbox probes port `8103/health`. | Playwright in CI. | Behavior-bearing refactors are not blocked: use the verify skill or `npm run qa`. Comment-only deletions are not. Do not open another Playwright CI pull request; [#37](https://github.com/feocco/pirate-radio/pull/37) is open. |
| hass-janitor | `tests/test_hass_janitor.py` is on `main`. `.github/workflows/container.yml` only builds and pushes the image, on push to `main`. Blackbox probes port `8092/health`. | CI tests, typecheck, Playwright, a `/verify` skill. | Behavior-bearing refactors are blocked. Comment-only deletions are not. Do not open another pytest/ruff/pyright pull request; [#10](https://github.com/feocco/hass-janitor/pull/10) is open. |
| homelab-sre-agent | `tests/` is on `main` (`test_sre_agent.py`, `test_dashboard.py`, `test_routing_metadata.py`). `container.yml` only builds and pushes the image. `.cursor/skills/verify-homelab-sre-agent` drives local HTTP with mocked GitHub, Docker logs, and diagnostics. Blackbox probes port `8094/health`. | CI tests, ruff, and pyright on `main`. Playwright. | Behavior-bearing refactors are not blocked: use the verify skill. Comment-only deletions are not. Do not open another tests/ruff/pyright pull request; [#26](https://github.com/feocco/homelab-sre-agent/pull/26) is open. |
| homelab-log-watcher | `tests/test_log_watcher.py` and a pytest extra are on `main`. `container.yml` only builds and pushes the image, on push to `main`. Runs on macmini and nasfeo. Blackbox probes the macmini port `8093/health` only. | CI tests, typecheck, Playwright, a `/verify` skill, a nasfeo health probe. | Behavior-bearing refactors are blocked. Comment-only deletions are not. |
| mealie-planner | `tests/` is on `main`. `container.yml` runs `python -m pytest` and then publishes the image, on push to `main` only. Blackbox probes port `8097/health`. | A pull-request test job, typecheck, Playwright, a `/verify` skill. | Behavior-bearing refactors are blocked. Comment-only deletions are not. |
| bedtime | `tests/` is on `main`. `container.yml` only builds and pushes the image, on push to `main`. `.cursor/skills/verify-bedtime` drives the local process, `/health`, `/docs`, and `/openapi.json`. Blackbox probes port `8104/health`. | CI tests, ruff, and pyright on `main`. A Playwright CI suite. | Behavior-bearing refactors are not blocked: use the verify skill. Comment-only deletions are not. Do not open another pytest/ruff/pyright pull request; [#3](https://github.com/feocco/bedtime/pull/3) is open. |
| plant-monitor | `tests/` is on `main`. `container.yml` only builds and pushes the image, on push to `main`. Blackbox probes port `8088/health`. | CI tests, typecheck, Playwright, a `/verify` skill. | Behavior-bearing refactors are blocked. Comment-only deletions are not. |
| laundry-monitor | `tests/` is on `main`. `container.yml` only builds and pushes the image, on push to `main`. Blackbox probes port `8102/health`. | CI tests, typecheck, Playwright, a `/verify` skill. | Behavior-bearing refactors are blocked. Comment-only deletions are not. |
| instacart-history-service | `tests/` is on `main`. `container.yml` only builds and pushes the image, on push to `main`. Blackbox probes port `8100/health`. | CI tests, typecheck, Playwright, a `/verify` skill. | Behavior-bearing refactors are blocked. Comment-only deletions are not. |
| streaming-sessions | `tests/` is on `main`, including Docker-backed integration tests. `container.yml` only builds and pushes the image, on push to `main`. `monitoring: false`. No blackbox target. | CI tests, typecheck, a deployed health probe, Playwright, a `/verify` skill. | Behavior-bearing refactors are blocked. Comment-only deletions are not. |
| waiting | `container.yml` runs pytest on pull requests and on pushes to `main` before the image build. `.cursor/skills/verify-waiting` drives the local demo inbox, including a Playwright screenshot. Blackbox probes port `8106/health`. | Ruff and pyright on `main`. | Behavior-bearing refactors are not blocked: use the verify skill. Comment-only deletions are not. Do not open another pytest/ruff/pyright pull request; [#5](https://github.com/feocco/waiting/pull/5) is open. Pytest already runs in `container.yml`. |
| home-ops | Enabled on macmini. The Compose image is `ghcr.io/feocco/home-ops:f5c9570ed24ab82d73a1c037e1b768ec122903e7`, which is the head of open [pull request #1](https://github.com/feocco/home-ops/pull/1), not `main`. That commit has `tests/`, a `verify` extra that depends on Playwright, and `.cursor/skills/verify-home-ops`. Its `container.yml` only publishes the image. `main` is a stub README. `monitoring: false`. | CI tests, typecheck, a blackbox probe. The verify skill is not on `main`. | Behavior-bearing edits to commit `f5c9570` are not blocked if they use that skill. Comment-only deletions are not. `main` has no application code. |
| honeymoon-planner | Enabled on macmini. `package.json` has `npm test` (`tsx --test src/lib/*.test.ts`). `container.yml` does not run it. The image build on push to `main` runs `npm run build` (Next). Blackbox probes port `43127/health`. No pull-request workflow. | A CI test job, Playwright, a `/verify` skill. Typecheck does not run on pull requests. | Behavior-bearing refactors are blocked. Comment-only deletions are not. |
| homelab-smoke-signal | Enabled on nasfeo. `container.yml` runs pytest and then publishes the image, on push to `main` only. `monitoring: false`. No blackbox target. | A pull-request test job, typecheck, a deployed health probe, Playwright, a `/verify` skill. | Behavior-bearing refactors are blocked. Comment-only deletions are not. |

## Open verification pull requests

These are open pull requests from Joe's GitHub account through the Cursor
GitHub App. None were merged at check time. Build on them. Do not open a
second pull request for the same gate.

| Repo | Pull request | State | What it adds |
| --- | --- | --- | --- |
| waiting | https://github.com/feocco/waiting/pull/5 | open | pytest, ruff, and pyright workflow. Pytest already runs in `container.yml` on `main`. |
| bedtime | https://github.com/feocco/bedtime/pull/3 | open, draft | pytest, ruff, and pyright. None of those run on `main`. |
| homelab-sre-agent | https://github.com/feocco/homelab-sre-agent/pull/26 | open | pytest, ruff, and pyright. None of those run on `main`. |
| hass-janitor | https://github.com/feocco/hass-janitor/pull/10 | open | pytest, ruff, and pyright. None of those run on `main`. |
| homelab-functions | https://github.com/feocco/homelab-functions/pull/19 | open | ruff and pyright. Pytest already runs on pull requests. |
| pirate-radio | https://github.com/feocco/pirate-radio/pull/37 | open | Playwright reader suite on pull requests. Vitest and `tsc` already run on `main`. |
| streamdeck-cursor | https://github.com/feocco/streamdeck-cursor/pull/23 | open | typecheck and tests in GitHub Actions. |
| cursor-spend-grafana | https://github.com/feocco/cursor-spend-grafana/pull/4 | open | ruff, pyright, and `dev/test_collector.py` against Postgres. |

`streamdeck-cursor` and `cursor-spend-grafana` are not in the gap table.
Neither name appears in a host manifest, a Compose image, or the SRE
service list.

## Excluded

| Repo or set | Why |
| --- | --- |
| feocco/fleet-catchup | Being built tonight. Private repo created 29 Nov 2026. Not in either host manifest. |
| Employer repos | Skipped by instruction. Not in either host manifest. A skill search happened to see `feocco/nokia-oh-jira-confluence`. That repo was not inventoried. |
| feocco/hello-nas | Skipped by instruction. It is enabled on macmini, and blackbox probes port `8099/health`. |
| Dartsnut repos | Skipped by instruction. `stockfish-evaluator` is enabled on macmini from `feocco/dartsnut-widget-tools`. `feocco/dartsnut-board` is not a homelab service in this catalog. |
| feocco/dog-bowl-monitor | Not running. `hosts/macmini/services.yaml` has `enabled: false`. `services/dog-bowl-monitor/README.md` says the service is paused. |
| feocco/deploy-gate | Not running. Private repo of scrubbed Actions logs for evals. No Compose service and no host-manifest entry. |
| feocco/streamdeck-cursor | Checked only. Not deployed. Open verification pull request is listed above. |
| feocco/cursor-spend-grafana | Checked only. Not deployed. Open verification pull request is listed above. |

Third-party images (Authentik, Homepage, Homebox, Mealie, Caddy, Prometheus,
Grafana, Kafka, Postgres, Portainer) stay inside the `homelab-config` row.
They have no separate app repo in this inventory.
