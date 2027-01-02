# chatwoot-dev — Learnings

Accumulated fixes and discoveries for this plugin. Format:

## [DATE] — [skill-name]: Brief description

**Problem:** What went wrong
**Fix:** What was changed
**Root cause:** Why the original was wrong
**Severity:** Critical / Major / Minor

## 2026-10-03 — setup, troubleshoot, api-reference: send `api-access-token`, not `api_access_token`

**Problem:** Every example sent the underscore header `api_access_token` and the docs said it was the only valid spelling. Behind nginx (default `underscores_in_headers off`) or Caddy 2.6.4+ the header is dropped before it reaches Chatwoot, so a valid token gets `401`.
**Fix:** All examples now send the hyphenated `api-access-token`; `pagination-errors.md` explains the proxy behaviour and a two-spelling diagnostic is in `troubleshoot`. The official CLI made the same change in v0.7.0 (chatwoot/cli#41).
**Root cause:** Rack turns both spellings into `HTTP_API_ACCESS_TOKEN`, which is the only thing Chatwoot reads (`access_token_auth_helper.rb`), so the underscore form has no advantage and a real proxy failure mode. "Never Bearer" was also dropped: Chatwoot v4.19.0 (not yet released on 2026-10-03) accepts `Authorization: Bearer`.
**Severity:** Major

## 2026-11-24 — refresh: Bearer and three `develop`-only endpoints are in releases now (aligned to v4.20.1)

**Problem:** The text still said v4.18.0 was the latest release, that `Authorization: Bearer` was something to avoid "until v4.19.0", and that two Application and one Platform operation exist only on `develop`. It also listed the portal routes with `{id}`.
**Fix:** Bearer is described as accepted by v4.19.0+ (`401` on older instances); `GET /portals/{portal_slug}`, `update_last_seen` and Platform `POST /users/{id}/token` are marked v4.19.0; the release counts are 125 / 18 / 12 / 1 (v4.20.1); the portal parameter is `{portal_slug}` with a note that it is the slug, not the numeric id; the webhook event allow-list is re-checked against v4.20.1. Source: release notes v4.19.0, v4.20.0, v4.20.1 and the swagger and `access_token_auth_helper.rb` at those tags (github.com/chatwoot/chatwoot).
**Root cause:** The plugin was written one release before v4.19.0 shipped; the portal route was always looked up by slug, only the spec's parameter name was wrong (corrected in v4.20.0). Webhook signing, the allow-list and CLI v0.7.0 are unchanged.
**Severity:** Minor

**Follow-up (same refresh):** the `troubleshoot` description now also names `502` and a self-hosted instance, matching the body table that already covered `404`/`502` behind a proxy; the Russian "HTML instead of JSON, sometimes 502" trigger case missed in two quick L2 runs, and on the unmodified plugin it missed in one of two.

## 2026-11-24 — new features documented: contact export, private-network webhooks, upgrade notes, rate-limit buckets (v4.20.1)

**Problem:** The v4.20 line added things the plugin did not cover: `POST /data_exports`, the SSRF filter on webhook deliveries (private receivers are refused unless `SAFE_FETCH_ALLOW_PRIVATE_NETWORK` is set), new self-hosted requirements, and rate-limit rules that were only visible in the server code. The bundled OpenAPI snapshot was a `develop` build that lacked the export call.
**Fix:** `application-api.md` has a Contact export section; `webhooks-automation` and `troubleshoot` explain the private-network refusal; `troubleshoot` has an upgrade-requirements table; `pagination-errors.md` lists the rate-limit buckets; the four bundled specs are now the v4.20.1 release files (125 / 18 / 12 / 1 operations). Source: v4.20.0 and v4.20.1 release notes, swagger, `lib/safe_fetch.rb`, `lib/webhooks/trigger.rb` and `config/initializers/rack_attack.rb` at v4.20.1 (github.com/chatwoot/chatwoot).
**Root cause:** The refresh that aligned the plugin to v4.20.1 corrected existing facts only; the additions were proposed separately.
**Severity:** Minor

## 2026-11-28 — refresh: v4.20.2 webhook events, JSON 429, security upgrade target

**Problem:** The text said the server accepts 12 webhook events and that a throttled request is a bare `429`, listed the rate-limit buckets of v4.20.1, and named v4.20.1 as the upgrade target and the latest release.
**Fix:** `webhooks-automation` adds `article_created`, `article_updated`, `article_deleted` (v4.20.2) with the publish and autosave behaviour; `pagination-errors.md` and `troubleshoot` describe the JSON `429` with `Retry-After`, the new `POST /conversations/filter` bucket (1000 per minute, `RATE_LIMIT_CONVERSATIONS_FILTER`) and point to v4.20.2 as the target for its security fixes; the snapshot notes say v4.20.2 is newer but adds no operation (125 / 18 / 12 / 1 counted at both tags). The vendored specs stay the v4.20.1 files. Source: release notes v4.20.2, `app/models/webhook.rb` and `config/initializers/rack_attack.rb` at v4.20.1 and v4.20.2, PRs #16686, #16750, #16810 (github.com/chatwoot/chatwoot).
**Root cause:** v4.20.2 changed server behaviour that the v4.20.1 text had checked against the code, and the allow-list, rate-limit buckets and release notes were quoted by version.
**Severity:** Minor

## 2026-12-02 — refresh: v4.20.3 names-only `message_type`, security upgrade target

**Problem:** `pagination-errors.md` said a create call may pass `message_type` as `"incoming"` or `"outgoing"` without saying that it must, and the text named v4.20.2 as the latest release and the security upgrade target.
**Fix:** `pagination-errors.md`, `troubleshoot` (symptom row and the v4.20 upgrade table) now say that from v4.20.3 a create call accepts only the type name and rejects an integer, a numeric string or an unknown value with `422`; `troubleshoot` points to v4.20.3 (19 application security fixes and hardening changes) as the upgrade target; the snapshot notes, Bearer note and webhook allow-list and SSRF-filter checks name v4.20.3 (webhook model and safe-fetch code unchanged; 125 / 18 / 12 / 1 operations unchanged, the only spec change is an optional `response_window_days` field in the inbox CSAT settings). The vendored specs stay the v4.20.1 files. Source: release notes v4.20.3, the v4.20.2...v4.20.3 comparison and PR #16887 (github.com/chatwoot/chatwoot).
**Root cause:** The v4.20.2 text was written against the code of that release; v4.20.3 tightened the message builder and shipped a new security batch.
**Severity:** Minor

## 2026-12-24 — refresh: Chatwoot v4.21.0 and CLI v0.8.1

**Problem:** The CLI text described `reply` as a message to the contact with no preview, while v0.8.0 emails everyone on an email thread. The server text missed the v4.21.0 changes (private storage for exports, `SLACK_SIGNING_SECRET`, deprecated export endpoints, Platform and Public API restrictions, export routes now in the spec) and named v4.20.3 as the upgrade target. It also said an empty export body covers every contact and that one assignment call takes both agent and team.
**Fix:** `cli-recipes` documents email recipients, `--dry-run`, JSON output on writes and the `assign` fixes and requires v0.8.1; `setup`, `troubleshoot`, the triage scenario and the agent follow. The API guides describe the v4.21.0 behaviour; the upgrade target is v4.21.0. Exports cover resolved contacts only, and agent and team are assigned in two requests. Vendored specs stay the v4.20.1 files. Source: release notes v4.21.0 and CLI v0.8.0/v0.8.1, `docs/release-notes/export-api-deprecations.md`, the controllers and services at v4.21.0 (github.com/chatwoot/chatwoot, github.com/chatwoot/cli).
**Root cause:** New releases on 2026-12-17 and 2026-12-24; the export and assignment statements had not been checked against the server code.
**Severity:** Major

## 2026-12-31 — refresh: CLI v0.9.0, daily update check, snooze dates, upstream skill approvals

**Problem:** The CLI text named v0.8.1 as the newest release it knew, did not say that the CLI now contacts GitHub to look for updates, gave `snooze --until` without saying that a date with no offset is UTC, and pointed to the upstream agent skill without saying that it now asks for approval on fewer writes than this plugin.
**Fix:** `cli-recipes` and `setup` name v0.9.0, describe the daily check and `CHATWOOT_NO_UPDATE_CHECK=1`, and say where the upstream skill differs; `cli-recipes` gives the date formats and the UTC rule. This plugin still asks before every write. The minimum CLI version stays v0.8.1. Source: release notes CLI v0.8.2 and v0.9.0, the v0.8.1...v0.9.0 comparison and the `--help` output of the v0.9.0 binary (github.com/chatwoot/cli).
**Root cause:** Two CLI releases on 2026-12-26. Date parsing is the same as in v0.8.1; v0.8.2 is where the help started to state it.
**Severity:** Minor
