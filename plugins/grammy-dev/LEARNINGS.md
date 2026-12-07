# grammy-dev — Learnings

Accumulated feedback and fixes for the grammy-dev plugin. Populated by `/plugin-creator:feedback` and `/plugin-creator:wrap-up`.

Format per entry:

```markdown
## [DATE] — [skill-name]: Brief description

**Problem:** What went wrong
**Fix:** What was changed
**Root cause:** Why the original was wrong
**Severity:** Critical / Major / Minor
```

## 2026-12-06 — refresh: grammY 1.48 (Bot API 10.5) and a full review

**Problem:** The Deno Workers recipe imported `UserFromGetMe`, which `@grammyjs/types` 5.2 removed. The free hosted session storage was recommended although its backend is offline. Deno Deploy was recommended after its shutdown had been announced. The MongoDB session example did not type-check. The Workers free CPU limit, the Supabase function URL and the descriptions of two ecosystem plugins (`emoji`, `stateless-question`) were wrong.
**Fix:** Moved version references to grammY 1.48; used `BotFullInfo` and noted that `username` is now optional; added a troubleshooting entry for the old type name; replaced the free storage section with the file adapter; marked Deno Deploy and the Deno runtime as winding down; added the secret token to the Supabase recipe; updated Node.js LTS lines, entity types and ephemeral callback replies.
**Root cause:** Upstream changes since 1.46, plus claims that had never been type-checked against the published packages.
**Source:** https://github.com/grammyjs/grammY/releases · https://core.telegram.org/bots/api-changelog · https://github.com/grammyjs/storages/issues/297 · https://deno.com/blog/cloudflare · https://developers.cloudflare.com/workers/platform/limits/ · https://github.com/nodejs/Release
**Severity:** Major
