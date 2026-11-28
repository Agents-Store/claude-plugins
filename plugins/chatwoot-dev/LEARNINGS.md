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
