# payloadcms-dev — Learnings

Accumulated fixes, discoveries, and corrections for this plugin. Each entry is filed when `plugin-creator:feedback` or `plugin-creator:wrap-up` runs after a real session uncovered something worth remembering.

Format:
```
## [DATE] — [skill-name]: Brief description

**Problem:** What went wrong.
**Fix:** What was changed.
**Root cause:** Why the original was wrong.
**Severity:** Critical / Major / Minor.
```

---

## 2026-06-16 — globals, authentication, localization, data-management, admin-customization, official-plugins, deployment: full docs-taxonomy coverage (v1.1.0)

**Feature:** Added 7 new skills to close every gap against the current Payload v3 documentation taxonomy (sourced from `payloadcms.com/llms.txt`), plus a `jobs-queue` refresh for declarative job schedules.
**Implementation:**
- `skills/globals/` — `GlobalConfig`, global access/hooks, `findGlobal`/`updateGlobal` (note: versioned globals use `versions.max`, not collections' `maxPerDoc`).
- `skills/authentication/` — Cookie/JWT/API-key/custom (OAuth/SSO) strategies, auth operations, verification & forgot-password emails, token data.
- `skills/localization/` — `localization` config, localized fields/relationships, fallback locales, `locale`/`fallbackLocale` queries, admin i18n.
- `skills/data-management/` — Trash (`trash: true` + `deletedAt`), Query Presets (`enableQueryPresets`), Folders (`folders: true`), Group By (`admin.groupBy`).
- `skills/admin-customization/` (+ `references/component-slots.md`, `references/react-hooks.md`) — custom RSC/client components, custom views, dashboard widgets, admin React hooks, document locking, CSS.
- `skills/official-plugins/` (+ `references/plugin-catalog.md`) — installing/configuring `@payloadcms/plugin-*` (SEO, form-builder, nested-docs, search, stripe, multi-tenant, redirects, sentry, import-export, MCP) + Ecommerce plugin.
- `skills/deployment/` — production build, Vercel/Docker/self-host, building without a DB (`next build --experimental-build-mode compile`), preventing API abuse, performance.
- `skills/jobs-queue/SKILL.md` — added a "Declarative job schedules (`schedule`)" subsection.
- Updated README (16 → 23 skills), the `payloadcms-developer` agent (skill list + routing table), `plugin.json` + `marketplace.json` (v1.1.0, expanded description, new keywords).
**Rationale:** v1.0.0 had no dedicated coverage for localization, authentication strategies, globals, admin/custom components, official plugins, deployment, or the 2025 data features (trash/presets/folders/group-by) — all first-class Payload areas. A gap analysis against `llms.txt` confirmed these were the only missing top-level topics.
**Research note:** Payload v3 **removed** the v2 top-level `rateLimit` buildConfig option (the docs property is flagged outdated in payloadcms/payload#10321); the `deployment` skill directs rate limiting to Next.js middleware / a reverse proxy instead. The official `production/building-without-db` URL 404s — the canonical v3 mechanism is the Next.js `--experimental-build-mode` flag.

## [2026-08-09] — doc-alignment: docs-alignment pass vs Payload 3.87.1

**Feature:** Full accuracy pass against Payload 3.87.1 (npm `latest`, 2026-08-07) across 18 skills/references; version bumped to 1.2.0.
**Implementation:**
- `fields` — reworked the `import { slugField } from 'payload'` example around the website-template pattern (text field + `beforeValidate` hook). *Correction 2026-08-09: the core `slugField` export is real — payload@3.87.1 exports it from the main entry (present since at least 3.80.0), so `import { slugField } from 'payload'` compiles; it is `@experimental` and undocumented, which is why the DIY pattern remains the recommended stable path.* Added the `virtual: 'author.name'` string-path form (queryable virtual relationship fields) and the new per-field admin toggles `disableBulkEdit` / `disableGroupBy` / `disableListColumn` / `disableListFilter`. (Critical)
- `lexical-editor` — replaced the nonexistent `lexicalToHTML` + `populationPromises` API with `convertLexicalToHTML` (`@payloadcms/richtext-lexical/html`) and `convertLexicalToHTMLAsync` + `getPayloadPopulateFn` (`/html-async`), plus `getRestPopulateFn` and the "generally not recommended" `lexicalHTMLField()` notes. (Critical)
- `adapters` — fixed the Azure export name (`azureStorage`, not `azureBlobStorage`; compile error), promoted GCS to the official `@payloadcms/storage-gcs` / `gcsStorage()`, added the new official `@payloadcms/storage-r2` (`r2Storage()`, Workers R2 bindings) and `@payloadcms/db-d1-sqlite` (`sqliteD1Adapter()`, Cloudflare D1), and noted 3.87.0 `chunkLargeFiles` >5GB Azure client uploads. (Major)
- `cli-recipes` + `graphql-api.md` — `generate:graphql-schema` does not exist on the `payload` bin; GraphQL schema generation is `pnpm payload-graphql generate:schema` (`@payloadcms/graphql` bin). Added `payload run` (env-loading tsx script runner; replaces the `pnpm tsx` recipe), `generate:db-schema`, `payload info`, and `jobs:run` / `jobs:handle-schedules`. (Major)
- `jobs-queue` + `local-api.md` + `rest-api.md` — corrected the run endpoint to `GET /api/payload-jobs/run?limit&queue&allQueues` gated by `jobs.access.run` + CRON_SECRET (was `POST` + `Authorization: JWT`; *correction 2026-08-09: the endpoint registers only `method: 'get'` — plain POST never reaches the handler, only via the `X-Payload-HTTP-Method-Override: GET` header*); documented bin-script workers, `handle-schedules` endpoint, `payload.jobs.runByID/cancel/cancelByID/handleSchedules`, `processingOrder` (FIFO/LIFO per queue), `shouldAutoRun(payload)`, `disableScheduling`, `payload-jobs-stats` global, seconds-precision cron, required `queue` in ScheduleConfig, and the schedulePublish⇄jobs-runner dependency. (Major)
- `nextjs-integration` / `setup` / `scaffold` / README — Next.js support is 15/16 (`>=15.2.9` tested minors, `>=16.2.6 <17`); Next 14 is no longer supported. Node engines are `^18.20.2 || >=20.9.0` (20 LTS+ recommended, not a hard 20.9 floor); Slate adapter exists for v2 migration (lexical is default/recommended, not "only supported"). (Major)
- `globals` — REST global update is `POST /api/globals/{slug}`, not PATCH. (Major)
- `local-api.md` — removed nonexistent `payload.logout` (logout/refresh are `@payloadcms/next/auth` server functions); added `payload.findDistinct`, `restoreGlobalVersion`, and the `trash` / `select` / `populate` universal options. (Major)
- `admin-customization` (+ component-slots) — added the new Dashboard Widgets capability (`admin.dashboard.widgets` + `defaultLayout`, built-in collections widget auto-included). (Major)
- Minor folds: `qs-esm` replaces `qs` in queries/REST examples; REST `select`/`populate`/`joins`/`trash` params; `@payloadcms/sdk` noted as the official typed REST client; `disableBulkDelete` + `livePreview.openByDefault` (3.86); queryPresets `filterConstraints`/`labels`; folders `collectionOverrides` + per-collection object form; MCP plugin options refresh (per-collection `overrideResponse`/`description`, `overrideApiKeyCollection`, `overrideAuth`, `mcp.handlerOptions`, `serverInfo`); Ecommerce plugin concrete Beta facts (required `access`/`customers`, Addresses collection, `stripeAdapter`, no native shipping/taxes/subscriptions); form-builder translations (3.86); `templates/plugin` starter mention; extra repo templates noted.
**Rationale:** Last alignment was 2026-06-16 (~v3.85.1). Releases 3.85.2→3.87.1 plus doc restructuring introduced one compile-breaking fabrication (lexicalToHTML — slugField was initially also flagged as fabricated but turned out to be a real, `@experimental` core export; corrected 2026-08-09) and one wrong export (azureBlobStorage), stale CLI/jobs surfaces, and outdated Next/Node support claims. Payload 4.0 is in canary (admin redesign, hierarchies in core, TanStack adapter) — this plugin continues to target the stable v3 line; revisit folders/data-management and admin-customization when 4.0 ships.

## [2026-08-09] — fact-check: corrections from adversarial doc verification

**Problem:** Two claims from the v1.2.0 doc-alignment pass were refuted against the payload@3.87.1 tarball: (1) `fields/SKILL.md` (and the v1.2.0 LEARNINGS entry) flatly stated "Payload core does not export a `slugField` helper" / "would not compile" — in fact `payload` re-exports `slugField` from its main entry since at least 3.80.0 (a `RowField` with a slug text field + `generateSlug` checkbox; options `name`/`useAsSlug`/`slugify`/`disableUnique`/`checkboxName`/`overrides`), just JSDoc-tagged `@experimental` and undocumented; (2) `jobs-queue/SKILL.md` and `api-reference/references/rest-api.md` documented the jobs run endpoint as "GET or POST /api/payload-jobs/run" — the endpoint registers only `method: 'get'`, and core dispatch skips non-matching methods, so plain POST never reaches the handler (POST works only via the `X-Payload-HTTP-Method-Override: GET` header).
**Fix:** Reworded the slug section: core `slugField` export acknowledged as real-but-experimental/undocumented, DIY website-template pattern kept as the recommended stable path with an explicit note that the local helper shadows the core export; changed "GET or POST" to "GET" in both jobs files with the method-override note; amended the v1.2.0 LEARNINGS wording (slugField was not a fabrication; run endpoint is GET-only). Version 1.2.0 → 1.2.1.
**Root cause:** The v1.2.0 alignment relied on the official v3 docs, where `slugField` is absent (undocumented `@experimental` export — docs absence was mistaken for code absence), and generalized the run endpoint's method from the override-header mechanism instead of checking the registered `method: 'get'` in `dist/queues/endpoints/run.js`.
**Severity:** Major

## [2026-10-03] — doc-alignment: alignment vs Payload 3.90.2 (v1.3.0)

**Problem:** The plugin was aligned to 3.87.1. Releases 3.88.0 → 3.90.2 changed things the skills teach: `stripePlugin({ rest: false })` no longer compiles (and `rest: true` throws at startup), `payload-jobs` became a closed collection (3.89.0, breaking), 3.90.0 (security release) hid API keys after generation, tightened uploads and Form Builder access, bumped Lexical to 0.50, and `@payloadcms/next` now needs `next >=16.3.3` (15.5.x unsupported). `create-payload-app` also gained an interactive "coding agent" prompt that hangs a non-interactive scaffold.
**Fix:**
- `official-plugins` (+ `references/plugin-catalog.md`) — Stripe `rest` is an optional `{ allowedMethods, access? }` object (omit it to disable the proxy; typechecked against `@payloadcms/plugin-stripe@3.90.2`); Form Builder access defaults and the `forms.emails` field override; MCP plugin fail-safe key access, `disabled`, `experimental.tools`. (Critical)
- `jobs-queue`, `api-reference/references/rest-api.md`, `examples/.../jobs-worker.md` — closed `payload-jobs` collection, `jobs.jobsCollectionOverrides` (`@experimental`) for read-only admin access, explicit `overrideAccess: true` in examples (Payload 4 canary flips the Local API default), new "Concurrency Control" section (`jobs.enableConcurrencyControl`, `concurrency`; needs a migration on SQL adapters). (Major)
- `authentication`, `collections`, `api-reference`, `examples/.../auth-only-api.md`, `troubleshoot` — API keys are shown once since 3.90.0; `auth.useAPIKey: { reveal: true }` restores revealing; "API Keys Since 3.90" and "Upgrade to 3.90" blocks (password change revokes other sessions, `resetPasswordRequestedAt` + migration, `schedulePublish` user shape); symptom table of what breaks after 3.89/3.90. (Major)
- `adapters`, `collections` — "Upload hardening (3.90.0)" table (Azure private containers and `containerAccess`, GCS CORS header, `_objectKey` per-upload folders, 50 MiB `upload.requestSizeLimit` plus the 20 MiB per-file `upload.limits.fileSize` default (413 on excess), strict SVG/XML and `allowRestrictedFileTypes`, trusted origins and `externalFileHeaderFilter` context, `skipSafeFetch`, `prefix` field). The existing Azure example omitted the required `allowContainerCreate` and `baseURL` options and did not compile — fixed. (Major)
- `lexical-editor` — import types from `@payloadcms/richtext-lexical/lexical`, never install `lexical` / `@lexical/*` (Payload pins 0.50.0). (Major)
- `nextjs-integration`, `setup`, `commands/scaffold.md`, README — `@payloadcms/next` 3.90.x requires `next >=16.3.3 <17` (or patched 15.2/15.3/15.4 lines; 15.5.x unsupported); non-interactive scaffold needs `--no-agent` (or `-a claude|codex|cursor`) plus `-n`, `-t`, `-d`, `--db-accept-recommended`; Node 18 and 20 are end-of-life, recommend 22/24 LTS; `blank-tanstack` exists only on the repo's `main` (Payload 4 canary) branch, not on 3.x. (Major)
- `deployment` — link to the official "Building without a DB connection" page (it exists now; the 2026-06-16 note about a 404 is historical), `generate` vs `generate-env` wording corrected, 3.90 upgrade bullet. (Minor)
- `admin-customization` — pointer to the UI-components docs and `Banner type="warning"` (3.89). (Minor)
**Root cause:** Plugin examples tracked docs prose, not the published type definitions. Both compile-breaking snippets (Stripe `rest`, Azure options) would have been caught by typechecking the snippet against the current package; the unknown-breaking class (changed defaults) needs a read of the release notes of every minor since the last alignment.
**Verification note:** snippets for Stripe, Azure, Form Builder, MCP, jobs overrides/concurrency, upload options and the Lexical import were typechecked against the 3.90.2 packages; the scaffold flags were run (`--no-agent` skips the prompt, `--agent claude` writes `.claude/skills/payload`). Payload 4 remains canary — not for production; this plugin targets v3.
**Severity:** Critical

## 2026-11-24 — refresh: alignment vs Payload 3.94.1 (v1.4.0)

**Problem:** The plugin was aligned to 3.90.2. Releases 3.91.0 → 3.94.1 raised the published floors: `payload` engines are now `^22.23.5 || ^24.22.3 || >=26.13.1` (the plugin still said `^18.20.2 || >=20.9.0`, so `/scaffold` accepted Node 20), `@payloadcms/next` needs `next >=16.4.5 <17` plus patched React 19 (the plugin said `>=16.3.3`), `@payloadcms/email-nodemailer` moved to nodemailer 10 (3.91), and 3.93.0 is a further security release. Payload 4.0 is now published as beta, not only canary.
**Fix:** `setup`, `commands/scaffold.md`, README — new Node range, templates pin Payload 3.94.x with Next 16.4.6; `nextjs-integration`, README, `troubleshoot` — new `next`/`react` peer ranges and an "Unsupported engine" row; `adapters` — nodemailer 10 note (own `transport` needs `nodemailer@^10`, drop `@types/nodemailer`); `deployment` — 3.93 security-release bullet; README — 4.0 beta/canary wording.
**Source:** GitHub release notes of payloadcms/payload v3.91.0–v3.94.1 (2026-10-15 … 2026-11-20); `npm view payload@3.94.1 engines`, `@payloadcms/next@3.94.1 peerDependencies`, templates/blank `package.json` at v3.94.1.
**Not changed on purpose:** `skills/*/evals/triggers.json` (queries, no version facts); Lexical (still 0.50.0); `slugField` text (3.94.0 fixes a 3.90.2-era required-validation regression in the core helper — no plugin wording depended on it). Proposals (`auth.passwordHashIterations`, `defaultAdminPanelUserAccess`, field access `id`) listed in the PR, not coded.
**Severity:** Major

## 2026-11-24 — new features: Payload 3.92–3.94 additions (v1.5.0)

**Feature:** Added the four items proposed in the 1.4.0 refresh PR (#44), verified against the `payload@3.94.1` package and the GitHub releases and security advisories.
**Implementation:**
- `authentication`, `adapters` — `auth.passwordHashIterations` (`100000 | 600000`, 3.93) for runtimes that cap PBKDF2 such as Cloudflare Workers, with the sign-in trade-off for existing 600,000-iteration hashes.
- `access-control`, `collections` — `defaultAdminPanelUserAccess` helper exported from `payload` (3.94): admits only users of the `admin.user` collection; not a `Where`-returning function.
- `access-control` — field access receives the document `id` (3.92) with an owner-or-admin example. Correction to the proposal: the argument already existed in the types and was not newly added; 3.92 fills it in during document-level permission evaluation.
- `access-control`, `collections`, `troubleshoot` — security checklist for 3.93 (block field read access enforced in queries, block rows limited to the field's configured types, `pasteURL` applied to remote-URL uploads) and a troubleshoot row.
**Source:** releases v3.92.0, v3.93.0, v3.94.0 of payloadcms/payload; `payload@3.94.1` types and `dist/auth`; advisories GHSA-j4q6-g29w-5cmg and GHSA-wc63-5fg7-7r49; Payload authentication and field-access docs.
**Severity:** Minor

## 2026-12-09 — refresh: alignment vs Payload 3.95.0 (v1.5.2)

**Problem:** The plugin was aligned to 3.94.1. 3.94.2 (2026-11-24) is a security release (scheduled-publish authorization, nested relationship filters and draft queries disclosing unreadable related documents, cloud-storage prefix overwrites, admin server-function metadata, MongoDB operator-key and relationship-sort bypasses) and changed the default access of framework collections to the `admin.user` collection. 3.95.0 (2026-12-08) added the `all` operator on Postgres and SQLite; the queries skill listed `all` without saying it threw on Drizzle adapters before.
**Fix:** `deployment` — 3.94.2 security-release bullet; `queries` — `all` operator support by adapter; `troubleshoot` — rows for the `all` error on Drizzle and for narrower results after 3.94.2; README, `setup`, `nextjs-integration` — verified against 3.95.x (engines and `next` peer ranges unchanged from 3.94.1; template still pins Next 16.4.6).
**Source:** GitHub releases v3.94.2 and v3.95.0 of payloadcms/payload; repository security advisories published 2026-11-24 and 2026-12-04; payload PR 20233; `payload@3.95.0` types and `npm view` engines and peer dependencies.
**Not changed on purpose:** test files (no checked fact changed); `afterInit`/`afterHotReload` root hooks, the MCP plugin trailing-slash fix and the SDK `fallbackLocale` change are listed as proposals or minor fixes only.
**Severity:** Major

## 2026-12-10 — refresh: alignment vs Payload 3.96.0 (v1.5.3)

**Problem:** The plugin was aligned to 3.95.0. 3.96.0 (2026-12-10) is a regular release: a `useTabsField` active-tab control backported to 3.x, a changed upgrade flow in `create-payload-app` (new `--payload-version` option), and mongoose kept on 8.x in `@payloadcms/db-mongodb`. Nothing the skills teach was removed or changed.
**Fix:** `setup`, `nextjs-integration`, `deployment`, README — version statements moved to 3.96.x (engines `^22.23.5 || ^24.22.3 || >=26.13.1` and the `next` peer range unchanged; template still pins Next 16.4.6); the non-interactive scaffold flags were re-run against `create-payload-app@3.96.0 --help` and still hold.
**Source:** GitHub release v3.96.0 of payloadcms/payload; PRs 20207 and 19865; `npm view` engines and peer dependencies of 3.96.0.
**Not changed on purpose:** test files (no checked fact changed); `useTabsField` and `--payload-version` are listed as proposals.
**Severity:** Minor
