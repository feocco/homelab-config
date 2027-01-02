# Adopting new Grok releases

`config/model-config.yaml` holds the default Grok model, reasoning effort and
context for coding agents and homelab services. `.cursor/rules/pstack-models.mdc`
copies those values, and the service scaffold reads them. Deploys do not read
the config, so editing it changes no running service.

This note lives in `config/` because any change under `docs/` redeploys
`homelab-docs`.

## Detect a release

Run `scripts/detect-grok-releases` with `XAI_API_KEY` and `CURSOR_API_KEY` in
the environment. The script reads `https://api.grok.com/v1/models` and
`https://api.cursor.com/v1/models` and writes nothing. `--xai-catalog` and
`--cursor-catalog` accept saved responses.

The script reports whether each catalog lists the configured model. For each
newer Grok release it prints `candidate` or `hold` with the reasons.

- A release is newer when its version is higher, or when it is the stable
  release of the configured beta.
- Only ids shaped like `grok-N`, `grok-N.M` and their `-beta` or `-preview`
  forms count. TTS, speech-to-text, image, embedding and multi-agent models
  and moving aliases such as `latest` are ignored. A release with another id
  shape needs a person to look at it.
- The script holds a release when its input or output price is unknown or
  above `max_input_usd_per_mtok` or `max_output_usd_per_mtok`.
- The script holds a Cursor release that does not offer the configured
  reasoning effort and context. The Cursor catalog has no prices, so the
  script uses the xAI price for the same id.

## Adopt a release automatically

The steps below are a plan. Nothing runs them on a schedule yet.

1. Run `scripts/detect-grok-releases` once a week from a scheduled job. A new
   GitHub workflow is a major change under `.github/risk-paths.yml`.
2. Estimate the added monthly cost from the last 30 days of token usage. Hold
   the release when the estimate is above `max_added_usd_per_month`, which is
   the engineering charter's limit for new recurring spend. Compare list
   prices, because a promotional beta price can end.
3. Open one pull request per release that updates `config/model-config.yaml`
   and the `# parent` line in `.cursor/rules/pstack-models.mdc`. Name the
   branch after the release so a rerun finds the open pull request.
4. Merge that pull request after the required checks pass.
5. Set the same model as the default for cloud agents, Projects and
   automations. `inherit-parent` follows whatever model the parent uses, and a
   launch that omits the model gets the account or Project default.
   `PATCH /v1/automations/{id}` changes an automation's model.
6. Move services in a separate pull request, one service at a time, only
   after that service's own key lists the release. Update its
   `services/*/.env.config`, `.env.example` and any test that pins the old
   value, such as `scripts/tests/check-availability-alerts`. Check that the
   service is healthy before moving the next one.

Cursor can list a release before xAI does. In that case the single `model`
value can move for coding agents while services wait for step 6.

## Roll back

Revert the pull request that changed the model. If services moved, revert
their pull request and let the deploy run. Never fall back to another vendor.
