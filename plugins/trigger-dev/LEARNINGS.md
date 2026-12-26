# Trigger.dev Plugin Learnings

## 2026-04-07 — setup/deployment: Missing per-environment connection keys and project ref

**Problem:** Plugin documented only 3 env vars (TRIGGER_SECRET_KEY, TRIGGER_API_URL, TRIGGER_ACCESS_TOKEN). No guidance on storing separate keys per environment (dev/staging/production) or project ref as an env var.
**Fix:** Added recommended convention: TRIGGER_DEV_SECRET_KEY, TRIGGER_STAGE_SECRET_KEY, TRIGGER_PROD_SECRET_KEY for per-env key storage, and TRIGGER_PROJECT_REF for project identifier. Updated environment-setup.md reference, setup/SKILL.md, README.md, and deployment/SKILL.md with complete 7-var tables and .env examples.
**Root cause:** Official Trigger.dev docs use a single TRIGGER_SECRET_KEY with value swapping per env. Plugin lacked a practical convention for managing multiple environments simultaneously.
**Severity:** Major

## 2026-04-07 — setup/deployment: Remove TRIGGER_SECRET_KEY in favor of per-env keys

**Problem:** TRIGGER_SECRET_KEY was still listed alongside TRIGGER_DEV_SECRET_KEY, TRIGGER_STAGE_SECRET_KEY, TRIGGER_PROD_SECRET_KEY, creating redundancy. The per-env vars replace TRIGGER_SECRET_KEY entirely.
**Fix:** Removed TRIGGER_SECRET_KEY from all tables and .env examples. Updated SDK configure() examples to use per-env vars directly.
**Root cause:** First iteration kept the official var alongside convention vars; the convention vars fully replace it.
**Severity:** Minor
**Superseded 2026-10-03:** `TRIGGER_SECRET_KEY` is the variable the SDK reads and the MCP `initialize_project` tool prints, and the plugin uses it in many places. The per-environment variables are storage; `TRIGGER_SECRET_KEY` is set to the key of the environment being targeted. README and the setup references now say so.

## 2026-04-09 — deployment: Missing --api-url flag and post-deploy verification

**Problem:** Self-hosted deploy section said "ensure you're logged in" but didn't show the `--api-url` flag. Agent tried a non-existent self-hosted deploy flag. Also, no guidance to verify tasks after deploy — env var issues caused silent runtime failures (`undefined` in URLs).
**Fix:** Rewrote self-hosted deploy section with explicit `--api-url` and `TRIGGER_ACCESS_TOKEN` examples. Added complete deploy flags table. Added "Post-Deploy Verification" section requiring trigger + log check for every deploy.
**Root cause:** Skill assumed cloud-centric workflow where login profiles handle routing. Self-hosted needs explicit `--api-url`. Skill also had no verification step — deploy success != runtime success.
**Severity:** Major

## 2026-04-09 — config-and-build: syncEnvVars not flagged as required, missing @trigger.dev/build dependency

**Problem:** `syncEnvVars` was documented as just another optional extension. No warning that without it, `process.env` vars are `undefined` at runtime. Also, no mention that `@trigger.dev/build` package must be installed before using any extensions — deploy fails with module not found error.
**Fix:** Added install instruction for `@trigger.dev/build` at top of Build Extensions section. Rewrote syncEnvVars section with bold warning that it's required for any task using `process.env`, added practical pattern for syncing from `.env` file.
**Root cause:** Skill treated env var sync as a nice-to-have rather than a deployment prerequisite. The `@trigger.dev/build` dependency was assumed to be pre-installed.
**Severity:** Critical

## 2026-04-13 — deployment: TRIGGER_SECRET_KEY as TRIGGER_ACCESS_TOKEN fallback for self-hosted

**Problem:** CLI profile token (PAT) couldn't find a project that exists on the self-hosted instance. MCP tools (using TRIGGER_SECRET_KEY) could see it. Agent spent multiple iterations debugging auth.
**Fix:** Added Option B to self-hosted deploy: use `TRIGGER_ACCESS_TOKEN=$TRIGGER_SECRET_KEY` when the CLI profile token lacks project access. Added diagnostic tip for "Project not found" error.
**Root cause:** Skill only documented PAT tokens for TRIGGER_ACCESS_TOKEN. On self-hosted instances, the project secret key also works as an access token and avoids org/permission mismatches.
**Severity:** Major

## 2026-04-13 — deployment: Runtime env vars not propagated by deploy.env on self-hosted

**Problem:** `deploy.env` in trigger.config.ts did not propagate env vars to self-hosted runtime containers. Tasks failed with `TypeError: Failed to parse URL from undefined/...`. Agent had to discover the REST API endpoint manually.
**Fix:** Added "Self-Hosted Runtime Environment Variables" section with REST API method (`POST /api/v1/projects/{ref}/envvars/{env}`) and dashboard UI alternative. Documented the common `undefined` URL symptom.
**Root cause:** Skill assumed `deploy.env` or `syncEnvVars` always works. On self-hosted, runtime env vars may need to be set via API or dashboard separately.
**Severity:** Critical

## 2026-04-13 — task-development: External SDK clients crash deploy when initialized at module top level

**Problem:** `const openai = new OpenAI()` at module level caused deploy to fail with "Missing credentials" because `OPENAI_API_KEY` is not available during the Docker build phase.
**Fix:** Added Critical Rule #6: lazy-initialize external SDK clients. Included bad/good code examples showing the singleton getter pattern.
**Root cause:** Trigger.dev imports and validates task files during the Docker build step. Any top-level code that reads env vars will fail because build-time env != runtime env.
**Severity:** Major

## 2026-04-24 — mcp-patterns/observability/managed-prompts: Upgrade plugin to trigger.dev v4.4.4 (33 MCP tools)

**Feature:** Document the full 33-tool catalogue of the Trigger.dev MCP server as of v4.4.4 — the 11 new v4.4.4 tools (profile, query/analytics, dev server, span details, task schema) plus the 7 Managed Prompts tools confirmed by tool-schema introspection. Add two dedicated skills (`observability`, `managed-prompts`) for the feature areas with the most new surface.

**Implementation:**
- `skills/mcp-patterns/SKILL.md` + `references/mcp-tools-reference.md` — 9 tool sections now (added Profile, Query & Analytics, Dev Server, Managed Prompts); split `get_current_worker` + `get_task_schema`; added `get_span_details`, pagination for `get_run_details`, `install-mcp` flags, annotations note.
- `skills/observability/SKILL.md` + `references/trql-reference.md` — new skill covering TRQL, `runs`/`metrics`/`llm_metrics` tables, SDK + REST API usage, dashboards, automatic LLM cost tracking.
- `skills/managed-prompts/SKILL.md` + `references/managed-prompts-reference.md` — new skill covering the slug/version/override model, all 7 MCP tools, hotfix workflow; SDK-side stub marked TODO pending `/docs/prompts` publication.
- `skills/cli-recipes/SKILL.md`, `skills/setup/SKILL.md` — replaced old `mcp` wizard with `install-mcp` + full flag table; added platform-notifications flag.
- `skills/config-and-build/SKILL.md` — added task-level / global TTL defaults with precedence rule.
- `skills/task-development/SKILL.md` — added TTL section with per-trigger / task / global precedence.
- `skills/troubleshoot/SKILL.md` — added Query & Dashboards symptom table and MCP annotations tip.
- `skills/examples/SKILL.md`, `skills/examples/references/mcp/tool-patterns.md` — added dev-server lifecycle, TRQL analysis, LLM cost, profile switch, and prompt-override patterns.
- `agents/trigger-developer.md` — routed `observability` and `managed-prompts`, updated self-hosted note.
- `README.md` — extended skills table to 12 rows, updated tech stack + sources list.
- `plugin.json` + marketplace `version` bumped `1.1.0` → `1.2.0`; added `trql`, `managed-prompts`, `observability` keywords.

**Superseded 2026-10-03:** the live server exposes 41 tools (see the 2026-10-03 entry).

**Rationale:** Plugin documented only the pre-v4.4.4 14-tool MCP set. The live MCP server ships 33 tools — 11 added in v4.4.4 (profile, query/dashboards, dev server, span details, task schema) and 7 Managed Prompts tools that are live but not yet covered on trigger.dev/docs. Agents using the plugin against v4.4.4 instances lacked guidance on more than half of the available tools and were blind to the query/dashboards and prompt-override workflows entirely. This gap was surfaced by the user on 2026-04-24 with a pointer to the v4.4.4 changelog.

## 2026-04-22 — deployment/troubleshoot: Container registry login workflow missing for self-hosted staging/prod deploys

**Feature:** Document the full container registry login workflow for self-hosted Trigger.dev deploys — `docker login` (interactive + non-interactive via `--password-stdin`), the distinction between server-side `DEPLOY_REGISTRY_*` env vars and the client-side `DOCKER_REGISTRY_*` convention, registry credential verification, and CI/CD patterns with a `docker login` step before `trigger.dev deploy`.
**Implementation:**
- `skills/deployment/SKILL.md` — new "Container Registry Login (Self-Hosted Only)" section between "Self-Hosted Deploy" and "Self-Hosted Runtime Environment Variables"; updated CI/CD GitHub Actions snippet to include docker login step; added required secrets list.
- `skills/deployment/references/self-hosted-infrastructure.md` — expanded "Container Registry" section with server-side `DEPLOY_REGISTRY_*` table, client-side `DOCKER_REGISTRY_*` convention, htpasswd rotation steps, verification curl commands.
- `skills/deployment/references/ci-cd-patterns.md` — added docker login step to self-hosted GitHub Actions and staging+prod examples; added registry vars rows to Generic CI table.
- `skills/troubleshoot/SKILL.md` — replaced single "Push failed" row with four distinct error symptoms (`denied`, `unauthorized`, `no basic auth credentials`, `localhost:5000` pushes); added "Registry Push Failures (Self-Hosted)" sub-section with interactive + non-interactive login recipes and cred verification; updated Self-Hosted Issues row.
- Version bumped `1.0.4` → `1.1.0` in plugin.json and marketplace.json.
**Rationale:** Original deployment skill stated "The CLI automatically discovers the container registry from the server" but never explained that auth still depends on local Docker credentials. Users on fresh laptops and CI runners hit `unauthorized: authentication required` at the push step with no guidance. Also, the official `DEPLOY_REGISTRY_*` (server) vs ad-hoc `DOCKER_REGISTRY_*` (client) distinction was undocumented — leading users to think the CLI reads these env vars, which it doesn't. This gap was identified during a live deploy session (2026-04-22) where the agent had to research the workflow from scratch after the user asked what to do with the self-hosted registry host (`registry.<trigger-host>`) at staging/prod deploy time.

## 2026-10-03 — all skills: freshness pass against Trigger.dev 4.7.2 (1.2.0 -> 1.3.0)

**Problem:** The plugin targeted server 4.4.4 and a 33-tool MCP. Several commands and snippets were broken: `install-mcp --readonly` (the flag exists only on `mcp`), `defineConfig` without the required `maxDuration`, `prismaExtension` without `mode`, `@trigger.dev/build/extensions/python` and `/vercel` (no such paths), a `defaultMachine` config key and a URL key that do not exist, global hooks in `defineConfig`, `wait.forToken` on arbitrary strings, AI SDK v4 examples, `batchTriggerAndWait` results used as an array, and an agent `tools:` allowlist that cut off every MCP tool. MCP parameter names had drifted (`taskIdentifier`, `traceCursor`, `dashboardId`, `format`), 8 tools were undocumented, and `initialize_project` was described as writing files.
**Fix:** `mcp --readonly` documented with the 15 tools it hides; `maxDuration` and Prisma `mode` in every example; real build-extension paths; `tasks.*` hooks in `init.ts`; `wait.createToken` flow; `ai.toolExecute` with AI SDK v5+; `const { runs } = await batchTriggerAndWait(...)`; the agent's `tools:` line removed; 41-tool reference rewritten from the live schemas and the CLI source (outputs are text, not JSON); CLI sections for `init --yes`, `dev start`, `deploy --external-id`, `env`, `skills` (with `install-rules` as an alias); CI pins the CLI to the SDK/server version; self-hosted stack now lists ClickHouse, Electric and s2, no shared default credentials since 4.5.6 (`generate-secrets.sh`), `MANAGED_WORKER_SECRET`, and the checkpoint caveat; new skills `ai-chat-agents` and `scheduled-tasks` (skeleton). Baseline stays server 4.4.4: features from 4.5-4.7 say which server version they need.
**Root cause:** The plugin was written against 4.4.4 and the docs pages it relied on (the `install-mcp` page attributes `--readonly` to the wrong command; the `mcp-tools` page lists 24 of 41 tools); nothing re-checked the commands against the installed CLI.
**Severity:** Critical

## 2026-10-03 — task-development: record-driven task patterns moved in from `stack-composable-stack-v1`

**Problem:** The stack plugin (`background-job`, `nocodb-to-trigger`) was the only place that showed how to write tasks that process records held in another system — and its code was v3-era: `@trigger.dev/sdk/v3` imports, an inline `queue: { name, concurrencyLimit }` object, and `Promise.all` around `triggerAndWait` (the docs forbid it), plus an n8n Code node reading `process.env` for the secret key, which n8n 2.x blocks.
**Fix:** Variant A of the stack split (decision 2026-09-06): new `skills/task-development/references/record-driven-tasks.md` — payload of ids, status lifecycle with `onFailure`, idempotency key per record and version, `batchTriggerAndWait` fan-out under a `queue()`, AI-processing machine settings, and how to trigger from outside (REST, backend, MCP). Every snippet type-checks against `@trigger.dev/sdk` 4.7.2 under `tsc --strict`, and `TriggerTaskRequestBody` accepts `options.idempotencyKey`. `task-development/SKILL.md` links the file; one new eval covers it. The MCP trigger-and-monitor recipe from the stack was already in `mcp-patterns` and was not duplicated.
**Root cause:** The stack plugin was written before this plugin covered v4 and nothing tied the two together; each carried its own copy of the task code.
**Severity:** Minor

## 2026-10-03 — scheduled-tasks, realtime, task-development: schedules guide, Next.js token handoff, backend triggering moved in from `stack-directus-nextjs-trigger-dev` (1.4.0 -> 1.5.0)

**Problem:** `scheduled-tasks` was a skeleton ("this skill is being expanded"). The stack plugin carried the real content, and much of it was wrong for 4.7.2: a `schedules:attach` CLI command and "schedules are not active until attached" (the CLI answers `unknown command`; a declarative cron syncs on `dev` and `deploy`), "dev does not fire schedules" (it does, while the dev CLI runs), the MCP tool `run_task` (it is `trigger_task`), and nothing about the spread window that server 4.6.0 applies to new schedules (a daily `0 9 * * *` starts minutes late). `realtime` showed hooks with no `baseURL`, which on a self-hosted server means Trigger.dev Cloud (the client falls back from `config.baseURL` to the `TRIGGER_API_URL` environment variable to `https://api.trigger.dev`, and a browser bundle has no `TRIGGER_API_URL` to read), did not mention that the token from a trigger handle is short-lived and read-only for that run (15 minutes in the docs; the SDK signs a 1 hour token itself when the server sends no `x-trigger-jwt`) or the `refreshAccessToken` option, and the stack's `TriggerProvider` does not exist (the context is `TriggerAuthContext`). `triggering-patterns` had no recipe for a route handler or Server Action and no way to wait for a result outside a task (`tasks.triggerAndPoll` is not a property of `tasks`; `triggerAndWait` and `triggerAndSubscribe` throw `can only be used from inside a task.run()`).
**Fix:** `scheduled-tasks` rewritten: no attach step, `environments`, the payload, cron syntax, the spread `window` (server >= 4.6.0, `"0m"` for an exact start), imperative per-user schedules (`deduplicationKey` required and scoped to the project, not the environment), `ttl` for frequent schedules, idempotent runs (check by occurrence, upsert on a natural key, child idempotency keys, `lastTimestamp` is not a success cursor), testing, "when a schedule does not fire". `task-development/references/scheduled-tasks.md` keeps only the REST form. `realtime` gained "From a Next.js App with Self-Hosted Trigger.dev" (token handoff, `baseURL`, `{ publicAccessToken: { expirationTime } }` as the fourth `trigger()` argument, `refreshAccessToken` with an authorizing server function, `TriggerAuthContext.Provider`). `triggering-patterns` gained "From a Route Handler or Server Action (Next.js)" (type-only task import, `batchTrigger` with per-item keys, the build-time error explained, `TRIGGER_API_URL` must be set where the trigger runs, key TTL) and "Waiting for a Result Outside a Task" (`runs.poll`). Evals: three for `scheduled-tasks`, one each for `realtime` and `task-development`. All TypeScript snippets type-check with `tsc --strict` against `@trigger.dev/sdk` and `@trigger.dev/react-hooks` 4.7.2; the CLI claims were run on `trigger.dev` 4.7.2 (`schedules:attach` and `--self-hosted` answer `unknown command` and `unknown option`; `deploy --help` has no "self").
**Root cause:** The stack plugin was written before this plugin covered v4 and carried its own copy of the task code, checked against nothing. The docs page for scheduled tasks was also changed since (the Schedules page moved onto the Tasks page, windows were added).
**Severity:** Major

**Update 2026-10-03 (review):** (a) `references/advanced-tasks.md` described debounce `leading` backwards ("executes immediately") and left out `maxDelay`: both modes wait for the delay, `leading` runs with the first trigger's data and `trailing` with the last, `maxDelay` (server >= 4.4.0) bounds the total wait, and `delay` must stay well below it or the trigger is rejected. (b) The `realtime` example `refreshRunToken(runId)` minted a read token for any run id with the authorization only in a comment: it now authenticates, checks the owner's tag on the run with `runs.retrieve`, and says why (or scopes the token to the owner's tag). (c) The handle token's lifetime: the server's `x-trigger-jwt` is used as is (docs: 15 minutes), otherwise the SDK signs the token itself with `expirationTime ?? "1h"` (`apiClient` in 4.7.2), so the `publicAccessToken` request option applies only in the second case. (d) CI examples use Node 22 (Node 20 is end of life) and `actions/checkout` and `actions/setup-node` v7; the route-handler recipe authenticates the caller first; the declarative-schedule note says `dev` or `deploy` syncs it.

## 2026-12-08 — refresh: Trigger.dev 4.7.2 → 4.9.4

**Problem:** The plugin described CLI/SDK 4.7.2. Since then the MCP server grew from 41 to 55 tools (`replay_run`, two dashboard writers, four alert tools, seven hosted-webhook tools) and `--readonly` hides 23 write tools, not 15; `trigger_task` no longer adds a 10-minute `ttl` by itself (CLI 4.9.0); `env get` / `env pull` no longer return secret values (CLI 4.9.4); `deploy --env` follows the environment of an API key in `TRIGGER_ACCESS_TOKEN` and rejects a mismatch (CLI 4.7.5); `runtime: "bun"` is deprecated in favour of `"bun-1.4"` and rejected from 2027-01-05; `runs.subscribeToRun` ends by itself after the run finishes (SDK 4.8.2); the SDK asks the server to mint a handle's public token instead of signing it locally (SDK 4.8.2); self-hosted upgrades past 4.7.2 carry breaking changes (sessions permissions, the retired `clickhouse` event store, 37-day ClickHouse event retention, `hasRemoteMcp`, images without a package manager); 4.7.7, 4.8.5 and 4.9.4 are runtime security releases that only take effect after a redeploy.
**Fix:** Tool counts and `--readonly` lists corrected everywhere; the 14 newer tools summarized in `mcp-patterns` (full parameter docs left as a proposal); `ttl` default, `env` secret behaviour, `--env`/key matching, `--prod`, `bun-1.4`, the subscription end and the token-minting path rewritten; upgrade-notes table extended to 4.9.x; a "redeploy after a runtime security release" note in `deployment`; image tag examples moved to v4.9.4. The realtime eval's token expectation follows the new minting path.
**Source:** https://github.com/triggerdotdev/trigger.dev/releases (v4.7.3–v4.9.4); `trigger.dev` and `@trigger.dev/sdk` 4.9.4 packages (MCP tool registry, CLI `--help`, `apiClient`).
**Severity:** Major

## 2026-12-10 — refresh: Trigger.dev 4.9.4 → 4.9.6

**Problem:** 4.9.5 removed the Electric service from self-hosted installs (the webapp serves realtime itself, `ELECTRIC_ORIGIN`, `REALTIME_BACKEND_NATIVE_ENABLED` and `REALTIME_BACKEND_DEFAULT` are no longer read) and made several features follow environment variables only; 4.9.6 is a runtime security release (December 2026 Node.js fixes for node-22, node-24 and node-26) and makes `deploy` use a short-lived deploy-only key when logged in. The plugin still listed Electric as part of the stack, pinned image tag v4.9.4 and named 4.9.4 as the latest security release.
**Fix:** Electric marked as present up to 4.9.4 in the stack lists; upgrade-notes table gained 4.9.5 and 4.9.6 rows and 4.9.6 joined the security releases; the redeploy note names 4.9.6; image tag examples moved to v4.9.6; the deploy auth section describes the two-hour deploy key. MCP tool count (55) and the `--readonly` list (23 tools) re-checked against the 4.9.6 package and unchanged.
**Source:** https://github.com/triggerdotdev/trigger.dev/releases (v4.9.5, v4.9.6); `trigger.dev` 4.9.6 package (MCP tool registry).
**Severity:** Major

## 2026-12-26 — refresh: Trigger.dev 4.9.6 → 4.9.10

**Problem:** 4.9.7 raised the CLI's Node.js floor to 22.22 (the plugin said 18.20+); 4.9.8 gave MCP tools new annotations (not every write tool is destructive) and made `deploy` read only build-available environment variables; 4.9.9 stopped the Vercel integration from setting `TRIGGER_SECRET_KEY` and added a server default TTL; 4.9.10 is a security release for `node-26`. The TTL text also said `ttl: 0` never expires and that the default is "10m" everywhere.
**Fix:** Node.js floor in README, setup and the CI note; TTL defaults and the meaning of `ttl: 0`; annotation guidance; the build-variable behaviour of `deploy`; upgrade-notes rows for 4.9.7-4.9.10 and the security release; `initialize_project` without a dev key; image tags v4.9.10. MCP tool count (55) and the `--readonly` list (23 tools) re-checked against the 4.9.10 package and unchanged.
**Source:** https://github.com/triggerdotdev/trigger.dev/releases (v4.9.7-v4.9.10); https://trigger.dev/docs/runs and /docs/limits (TTL); `trigger.dev` 4.9.6 and 4.9.10 packages (diffed).
**Severity:** Major
