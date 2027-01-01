# LEARNINGS.md — n8n-dev

Accumulated fixes and discoveries for the n8n-dev plugin.

## 2026-04-08 — n8n-native-mcp: @builderHint model defaults ignored

**Problem:** When creating an AI workflow with OpenAI Chat Model node, `gpt-4o` was used despite `get_node_types` returning `@builderHint Always default to latest mini model gpt-5-mini`. GPT-4o was retired in Feb 2026.
**Fix:** Added guidance in Step 4 (Write Code) to explicitly follow `@builderHint` annotations from type definitions for model selection and other defaults.
**Root cause:** The skill didn't emphasize that `@builderHint` is actionable guidance, not just documentation.
**Severity:** Major

## 2026-04-08 — n8n-native-mcp: IF node conditions.options metadata missing

**Problem:** Workflows created via native MCP `create_workflow_from_code` with IF/Switch nodes lacked `conditions.options` metadata. The workflow saved successfully but failed validation when later updated via external MCP (`n8n_update_partial_workflow`), blocking credential assignment and other edits.
**Fix:** Added "IF / Switch Node Metadata" section to Best Practices with correct `conditions.options` structure and unary operator `singleValue: true` guidance.
**Root cause:** The native MCP SDK doesn't auto-generate the metadata that n8n UI adds automatically. The skill had no guidance on this required structure.
**Severity:** Major

## 2026-04-08 — n8n-mcp-tools-expert: Credential assignment to workflow nodes undocumented

**Problem:** After creating credentials via `n8n_manage_credentials`, there was no documented pattern for assigning them to workflow nodes. The user had to discover the `updateNode` operation format by trial and error.
**Fix:** Added "Assigning Credentials to Workflow Nodes" subsection to Credential Management with a complete create → assign example using `n8n_update_partial_workflow`.
**Root cause:** The credential and workflow management sections were documented independently with no cross-reference for the most common combined workflow.
**Severity:** Minor

## 2026-09-30 — api-reference, troubleshoot, setup: `/api/v1` appended twice

**Problem:** Every curl recipe built `$N8N_API_URL/api/v1/...`, but the workspace catalogue (and `n8n-mcp` itself) stores `N8N_API_URL` with `/api/v1` already on the end, so each recipe hit `/api/v1/api/v1/...` and got 404. The native-MCP snippets had the same flaw: `${N8N_API_URL}/mcp-server/http`.
**Fix:** The skills derive `N8N_BASE` once (`${N8N_API_URL%/}`, then strip `/api/v1`) and build every path from it — root, root with `/`, and `…/api/v1` all return 200. The native-MCP snippets now read `${N8N_NATIVE_MCP_URL}`, since `.mcp.json` cannot strip a suffix.
**Root cause:** The skills were written for a root URL; `n8n-mcp` normalizes both forms, so the external MCP never exposed the mismatch.
**Severity:** Major — every documented REST call failed against the workspace's own `.env`.

## 2026-10-03 — core skills: hybrid sync with czlonkowski/n8n-skills

**Problem:** The seven core skills had been adapted by hand from n8n-skills in April and then drifted: the Python skill still described the Pyodide runtime removed in n8n 2.0 (188 hits), `$env` appeared as a normal way to pass secrets, the layout (`references/` subfolders) differed from upstream, and seven upstream skills (agents, error handling, sub-workflows, binary data, Code tool, multi-instance, self-hosting) were missing.
**Fix:** Added `scripts/sync-n8n-skills.sh` and `.github/workflows/sync-n8n-skills.yml`. Every upstream skill directory is mirrored verbatim except the six local ones (`n8n-native-mcp`, `api-reference`, `cli-recipes`, `setup`, `troubleshoot`, `examples`). First run: v1.35.0 (`19cd793`) — 15 skills, flat layout, `LICENSE-n8n-skills`. That includes the upstream router `using-n8n-mcp-skills`, which was not on the list of expected skills. The scrub findings in the verbatim files (compose service names, `REPLACE_WITH_*` placeholders in env templates, `url.host`) are baselined by value digest in their own commit, never edited in place.
**Root cause:** A hand-adapted copy cannot follow an upstream that ships a release every few weeks, and a vendored file edited locally is overwritten by the next sync.
**Severity:** Major

## 2026-10-03 — n8n-native-mcp, setup, troubleshoot, api-reference, cli-recipes, examples, agent: n8n 2.x semantics and the live native tool surface

**Problem:** The native MCP guide documented a 16-tool surface under names and schemas that no longer exist: the SDK reference tool and the execution reader were renamed in n8n 2.34, the node-suggestion tool was removed (replaced by `get_workflow_best_practices`), `get_node_types` takes `nodeId` objects (not `id`), `update_workflow` takes an atomic operation list (not SDK code), `execute_workflow` takes `executionMode` and `inputs` (not `mode` / `inputData`). The server has 54 tools; agents, data tables, version history, folders and pin-data tests were undocumented. `n8n-developer` listed `tools:` without any MCP tool, so the agent could not call the servers it documents. The CLI recipes used the deprecated `update:workflow`, the API reference the deprecated `activate`/`deactivate` routes and a 37-endpoint count that contradicted the bundled spec (60 operations), the setup skill sent users to a "Create MCP Token" screen that is now Settings > Instance-level MCP > Connect.
**Fix:** `n8n-native-mcp` rewritten against the live tool schemas (all 54 tools grouped; access and "Available in MCP" gating; first-class Agents flow; minimum n8n versions). `setup`: 28 external / 54 native tools, `N8N_MCP_ACCESS_TOKEN`, OAuth path, version table, health-check shape. `api-reference`: publish/unpublish, archive, history, `publishIfActive`, data-table columns and folders documented (the spec behind it was refreshed in the next entry). `cli-recipes`: `publish:workflow` / `unpublish:workflow`, `--published` / `--version` / `--activeState`, no `mysqldb`, the npm-install warning for n8n 3.0, `@n8n/cli`. `troubleshoot` and the example scenarios: short node-type form for `get_node`, current `typeVersion` values, model names only inside an `example-only` block, publish wording. `n8n-developer`: `tools:` removed so it inherits all tools.
**Root cause:** The skills were written against n8n 1.x / early 2.x behaviour and never re-checked against the live server.
**Severity:** Major — documented calls failed against a current instance.

## 2026-10-03 — pending upstream: items to send to czlonkowski/n8n-skills

These are defects or gaps in the **vendored** files. They are not fixed here (the next sync would overwrite a local edit). Nothing has been filed upstream yet.

- **Credential assignment worked example (carried over from the 2026-04-08 entry).** v1.35.0 shows the nested-by-type form (`updates: {credentials: {httpHeaderAuth: {id, name}}}`, `n8n-mcp-tools-expert/SKILL.md`) but not the create-then-assign sequence with `n8n_manage_credentials` followed by `n8n_update_partial_workflow` `updateNode`, nor the note that the key in `updates.credentials` must equal the credential type the node expects. Still correct for n8n 2.x.
- **`$env` documented as a normal way to pass values.** n8n 2.0 blocks `$env` in expressions and Code nodes by default (`N8N_BLOCK_ENV_ACCESS_IN_NODE=true`). `n8n-expression-syntax/SKILL.md` (the `$env` section), `EXAMPLES.md`, `COMMON_MISTAKES.md`, `n8n-workflow-patterns/webhook_processing.md` and `http_api_integration.md` still show `{{$env.…}}` as a working pattern, and `n8n-code-javascript/BUILTIN_FUNCTIONS.md` calls the block "a common production hardening". Suggest: say "blocked by default since n8n 2.0, opt-in", and use credentials or `$vars` in the examples.
- **`n8n-validation-expert/FALSE_POSITIVES.md`** uses `n8n-nodes-base.cron`; the Cron and Interval nodes are removed in n8n 3.0 — `n8n-nodes-base.scheduleTrigger`.
- **`PUBLISH_FORBIDDEN` (n8n 2.39+)** is not mentioned in `n8n-mcp-tools-expert`: editing a published workflow needs the `workflow:publish` permission (and `workflow:activate` scope), otherwise `n8n_update_partial_workflow` fails with that code and may roll back.
- **Minor:** `n8n-mcp-tools-expert` quotes "2,700+ templates" while the n8n-mcp README says 2,352 (do not hard-code), and `WORKFLOW_GUIDE.md` counts 19 diff operations while the live tool lists 21.

## 2026-10-03 — api-reference: OpenAPI spec regenerated from the n8n 2.41.6 sources

**Problem:** `references/n8n-api.json` was a v1.1.1 snapshot with 60 operations (11 tags): no publish/unpublish, archive, history, folders, evaluations, roles or data-table columns, and `activate`/`deactivate` as the only way to change the published state. The skill text had to carry a hand-written "Changes in n8n 2.x" section for everything the spec lacked.
**Fix:** Sparse checkout of `packages/cli/src/public-api` from n8n-io/n8n at tag `n8n@2.41.6`, `npx @redocly/cli bundle` on both entry files (`openapi.yml`, 57 operations; `openapi.decorator-routes.generated.yml`, 97 operations; only the two folder paths appear in both, with different methods), merge of `paths` and `components` (no schema collisions) into one document: 154 operations, 26 tags, sorted paths, upstream `servers` (relative `/api/v1` and `{url}/api/v1` with the `example.com` default), `info.x-bundled-from` records the source. The skill's tag tables are generated from it and carry each operation's `x-required-scope`. The two vendor-example rules the old file already tripped (`uuid`, `high-entropy`) are covered by the existing file-wide baseline lines; no new baseline line was needed.
**Root cause:** The old file had been taken from an older playground and never refreshed; the real spec is split over two entry files, so it looked like only one of them could be bundled.
**Severity:** Major — the documented surface did not match a current instance.

## 2026-10-03 — examples: record-driven workflow sketches moved in from `stack-composable-stack-v1`

**Problem:** The stack plugin's `background-job` skill carried three n8n workflow sketches (scheduled sync, webhook processing, error recovery) next to its Trigger.dev code. They are n8n content, but `n8n-workflow-patterns` cannot take them: it is vendored from `czlonkowski/n8n-skills` and overwritten by `scripts/sync-n8n-skills.sh`. The sketches also said "Retry Original Workflow" without a way to do it, and the stack's PostgREST text read `{{ $env.… }}` in an expression, which n8n 2.x blocks by default.
**Fix:** New local file `skills/examples/references/background-processing-patterns.md` (`examples` is one of the six local skills in the sync script's LOCAL list), linked from `examples/SKILL.md` as scenario 4. The error-recovery sketch retries through `POST /executions/{executionId}/retry` (present in the bundled 2.41.6 API reference, with `loadWorkflow`), and the credentials section says to use credentials and fixed URLs instead of `$env`. No vendored file was touched.
**Root cause:** Content about one tool lived in the stack plugin because no local, sync-safe place for n8n workflow sketches existed.
**Severity:** Minor

## 2026-10-04 — plugin-test L1: vendored n8n skills are skipped, not edited

**Problem:** The L1 runner (`skill-snippets`, `skill-links`) flagged 13 spots. One is in a local skill (`api-reference/SKILL.md`, a `[...]` placeholder). The other 12 are in vendored skills: 10 ```json fences that are not strict JSON (`connections` fragments without braces, `// comments`) in `n8n-agents`, `n8n-error-handling` and `n8n-workflow-patterns`, the queue-mode compose fragment in `n8n-self-hosting/TASK_RUNNERS.md` (`*n8n` is the `x-n8n` anchor of `assets/docker-compose.queue.yml`, not defined in the block), and the link `../../n8n-expression-syntax/SKILL.md` in `n8n-workflow-patterns/webhook_processing.md`.
**Fix:** The local fence is relabelled ```jsonc. The vendored files stay exactly as upstream ships them: every skill directory that `scripts/sync-n8n-skills.sh` mirrors (all except the six local ones) is listed under `[skip]` for `skill-snippets` and `skill-links` in `tests/plugins/n8n-dev/plugin-test.toml`. A label or link fixed in those directories is overwritten by the next `rsync --delete`, and once `skill-snippets` is blocking the weekly sync PR would fail CI.
**Root cause:** Upstream labels pseudo-JSON as ```json and uses a relative link that is valid only from the skill's parent directory. Fix it upstream (czlonkowski/n8n-skills), not here.
**Severity:** Minor

## 2026-12-02 — refresh: n8n 3.4.2, n8n-mcp 2.104.2, @n8n/cli 1.4.1

**Problem:** The plugin was aligned with n8n 2.41.6, n8n-mcp 2.91.0 and @n8n/cli 0.20.0. Since then n8n 3.0 removed npm installs and many legacy nodes and changed defaults (task runner timeout, unverified community packages, CSP, storage directory), the public API grew from 154 to 195 operations (new Agent, AiPreference and CredentialTypePolicy tags, dependency routes, `promotions/connections` replaced by `promotions/environments`, opt-in rate limits and idempotency keys), the native MCP server replaced `delete_agent` with `archive_agent` and added agent-session, skills, preference, dependency and migration-report tools, n8n-mcp gained `n8n_manage_variables` and a patched Node.js requirement, and the CLI publish and unpublish commands began applying changes to a running instance.
**Fix:** `api-reference`: the spec was re-bundled from tag `n8n@3.4.2` (same procedure as 2026-10-03; every operation now lives in the generated decorator-routes file), the tag tables were regenerated with the new scopes and routes, new tags added, rate-limit and idempotency notes replaced the "no official rate limits" line. `cli-recipes`: npm installs are gone in 3.x, publish and unpublish no longer always need a restart, `@n8n/cli` is 1.4.1. `n8n-native-mcp` and `setup`: tool groups and counts, `archive_agent`, session tools, `update_credential_description`, `publish_workflow` name and description, "Workflows enabled" page name, 29 external tools with `n8n_manage_variables`, Node.js requirement. `troubleshoot`: a section for the symptoms of an upgrade to 3.x. `n8n-developer` and the README: versions and counts.
**Root cause:** A pinned version moved across a major release; every number and tool list in the plugin was a snapshot of 2.41.
**Severity:** Major — a 3.x user would get npm install advice, a deleted agent tool, removed API routes and a wrong restart rule.
**Sources:** n8n docs v3.0 breaking changes and MCP tools reference (2026-12-02), n8n release notes 2.47.0 / 2.49.0 / 2.50.0 / 3.0.0, n8n sources at tags `n8n@2.41.6` and `n8n@3.4.2`, n8n-mcp releases 2.92.0 to 2.104.2, `@n8n/cli` 1.4.1 package.

## 2026-12-06 — refresh: n8n 3.4.4, n8n-mcp 2.106.0

**Problem:** n8n-mcp 2.106.0 is the first release built on n8n 3.x, so `npx n8n-mcp` against a 2.x instance now reports removed nodes as errors. The chatbot scenario still used the legacy HTTP Request Tool node, which n8n 3.0 removed. n8n 3.4.4 makes the native MCP node tools return a node's default version instead of the latest one. Deleting a published workflow answers 409 and the plugin did not say so.
**Fix:** `examples` (chatbot scenario): `n8n-nodes-base.httpRequestTool` with `$fromAI()`. `setup` and the README: pin `n8n-mcp@2.105` for n8n 2.x; built-in node count. `troubleshoot`: `NODE_REMOVED` and the published-workflow delete error. `api-reference`: the 409 on delete. `n8n-native-mcp`: default node version.
**Root cause:** Upstream moved to the 3.x node set; the earlier 3.x review did not check the node types used by the example scenarios.
**Severity:** Major — the chatbot example failed on a 3.x instance.
**Sources:** n8n releases 3.4.3 and 3.4.4 and the sources at tag `n8n@3.4.4`, n8n-mcp CHANGELOG 2.105.0 and 2.106.0 (2026-12-06).

## 2026-12-08 — refresh: n8n 3.5.4, @n8n/cli 1.5.0

**Problem:** n8n 3.5 changed the public API: `PUT /promotions/settings` became `PATCH` (partial update, new `requireApproval` setting), and the Agent, ExecutionLimits and Promotions tags gained nine operations (agent run, stop, executions and version history; instance execution limits; promotion reviews), so the bundled spec and its 195-operation tables described 3.4. n8n package export and import now also need the `aiPreference:*` scopes when a package carries Preferences. The native `update_workflow` tool gained a `setNodeNotes` operation that the operation table did not list. `cli-recipes` still named `@n8n/cli` 1.4.1.
**Fix:** `api-reference`: spec re-bundled from tag `n8n@3.5.4` with the 2026-10-03 procedure (the same script reproduces the old 3.4.4 bundle byte for byte), Agent, N8nPackage and Promotions tables regenerated, new ExecutionLimits table, overview and notes updated to 204 operations across 31 tags. `n8n-native-mcp`: `setNodeNotes` (3.5+). `cli-recipes`: `@n8n/cli` 1.5.0. README and `n8n-developer`: counts and version.
**Root cause:** A minor n8n release moved the API surface the plugin bundles as a snapshot.
**Severity:** Minor — one documented route (`PUT /promotions/settings`) no longer exists in 3.5; everything else was missing, not wrong.
**Sources:** n8n releases 3.5.0 to 3.5.4 and 3.4.5 (GitHub, 2026-12-01 to 2026-12-07), n8n sources at tags `n8n@3.4.4` and `n8n@3.5.4` (`packages/cli/src/public-api/v1`, `packages/cli/src/modules/mcp`), `@n8n/cli` 1.4.1 and 1.5.0 npm packages.

## 2026-12-12 — refresh: n8n 3.5.6, n8n-mcp 2.107.0

**Problem:** n8n 3.5 made Webhook 2.3 and Form Trigger 2.8 the default node versions, and n8n-mcp releases before 2.107.0 reject them; the troubleshoot advice for a version mismatch (autofix or edit `typeVersion`) would have changed a valid workflow. n8n's 2026-12-10 security advisories are fixed in 3.5.6 and 2.50.9 and the plugin named no patched release. The guide, the agent and the chatbot scenario said an LLM node's `@builderHint` names the model to use; the hint only describes how to choose one (already so on 2.50.9), and node defaults are not a recommendation.
**Fix:** `setup`: n8n-mcp 2.107.0+ for 3.5 instances; patched n8n releases. `troubleshoot`: the `exceeds maximum supported version` error. `n8n-native-mcp`, `n8n-developer`, `examples` (chatbot scenario): take models from the live model list.
**Root cause:** A patch release carried security fixes, the n8n-mcp node database follows one n8n line, and the earlier reviews did not re-read the model hint after it changed.
**Severity:** Major — an unpatched instance allows code execution on the host; the version error leads to a wrong edit.
**Sources:** n8n releases 3.5.5 and 3.5.6, the n8n GitHub security advisories GHSA-wmc2-39vm-5q69 and GHSA-crff-57pm-j5ph, `model-builder-hints.ts` at tags `n8n@2.50.9` to `n8n@3.5.6`, n8n-mcp CHANGELOG 2.107.0 and both node databases (2026-12-12).

## 2026-12-15 — refresh: n8n 3.6.4, @n8n/cli 1.6.0

**Problem:** n8n 3.6 changed what the plugin states. The public API grew from 204 to 224 operations (Skill tag, execution limit policies and usage, a Promote check, `isArchived`), the promotion settings routes changed scope and a promote can now push nothing. The native MCP server runs "When Executed by Another Workflow" triggers (`workflowInputs`), edits pinned data and lets the instance raise the code length limit. MySQL 2.7, Nextcloud 1.2 and Wait 1.3 are newer than the node database of n8n-mcp 2.107.0, so the autofix would lower them. "3.5.6 or newer" as the patched release also named 3.6.0, which is affected. The guides said only published workflows with certain triggers can be made Available in MCP; the server asks only for the switch and a workflow that is not archived.
**Fix:** `api-reference`: spec re-bundled from tag `n8n@3.6.4`, tables and notes updated. `n8n-native-mcp`: sub-workflow inputs, pin data operations, code limit, access rule, Agents tool count. `setup` and `troubleshoot`: access rule, node versions unknown to n8n-mcp, patched releases per line. `cli-recipes`: `@n8n/cli` 1.6.0. README and `n8n-developer`: counts and version.
**Root cause:** A minor release moved the API and MCP surface; the access rule was carried over from early documentation and never checked in the sources.
**Severity:** Major — a 3.6.0 instance passed the security advice, and the autofix would rewrite a valid MySQL node.
**Sources:** n8n releases 3.6.0 to 3.6.4, 3.5.7 and 3.5.8 (GitHub, 2026-12-08 to 2026-12-14), n8n sources at tags `n8n@3.5.4` and `n8n@3.6.4` (`packages/cli/src/public-api`, `packages/cli/src/modules/mcp`, `packages/nodes-base/nodes`), the advisories GHSA-wmc2-39vm-5q69 and GHSA-crff-57pm-j5ph, the `n8n-mcp` 2.107.0 and `@n8n/cli` 1.6.0 npm packages (checked 2026-12-15).

## 2027-01-01 — refresh: n8n 3.7.9, n8n-mcp 2.109.0, @n8n/cli 1.7.1

**Problem:** n8n 3.7 changed what the plugin states. The public API has 227 operations (publication status, workflow list sorting, execution limit scopes and project usage), the deprecated `POST /workflows/{id}/run` left the spec, and the instance execution limit no longer takes `defaultProjectMaxExecutions`, so the documented `PUT` body is rejected. The native `create_workflow_from_code` validates the code itself and the server says not to call `validate_workflow` first; the SDK reference is one guide with new section names. Security advisories of 2026-12-23 are fixed in 3.7.5 and 2.50.19 and not on 3.5 or 3.6, so the releases the setup skill called patched are not. n8n-mcp 2.108.0 closed the MySQL, Nextcloud and Wait gap, and 2.109.0 rejects the new send-and-wait node versions of 3.7.
**Fix:** `api-reference`: spec re-bundled from tag `n8n@3.7.9` (the same procedure reproduces the 3.6.4 bundle byte for byte), tables and notes updated. `n8n-native-mcp` and `examples`: create-then-fix flow for 3.7+, SDK sections, `availableInMCP` filter, `nodeResults`. `setup`: patched releases, n8n-mcp versions per n8n line. `troubleshoot`: node version errors. `cli-recipes`: `@n8n/cli` 1.7.1 and the custom API path. README and `n8n-developer`: counts and version.
**Root cause:** A minor release moved the API and MCP surface, and a new advisory batch replaced the patched releases.
**Severity:** Major — the security advice passed a vulnerable 3.6 instance, and the documented execution limit body fails on 3.7.
**Sources:** n8n releases 3.6.5 to 3.6.8 and 3.7.0 to 3.7.9, the advisories GHSA-2mww-g3mx-q2gq, GHSA-74cg-w924-5fhq, GHSA-35pc-7m6h-6c56 and GHSA-p92p-r46p-g8gw, n8n sources at tags `n8n@3.6.4` and `n8n@3.7.9` (`packages/cli/src/public-api`, `packages/cli/src/modules/mcp`, `packages/nodes-base/nodes`), the n8n-mcp changelog and the 2.107.0 and 2.109.0 node databases, the `@n8n/cli` 1.6.0 and 1.7.1 npm packages (checked 2027-01-01).
