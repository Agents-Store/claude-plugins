# Learnings

## 2026-09-26 — CONNECTORS.md: reference to a renamed plugin

**Problem:** CONNECTORS.md pointed at the `deep-research` plugin for its fallback pattern; that plugin is now `deep-research-ops`.
**Fix:** Reference updated. Patch bump.
**Root cause:** Cross-plugin reference by name; the rename happened in another plugin.
**Severity:** Minor

## 2026-10-03 — n8n-provisioner agent, template-discovery, single-workflow-import: MCP tools cut off, template fallback, stale API shapes

**Problem:** The agent had a `tools:` allowlist (Read, Write, Edit, Grep, Glob, Bash), which removes every MCP tool, so it could not call n8n-mcp at all. `get_template` and `n8n_deploy_template` read the local n8n-mcp database (about 2,350 of 12,900 templates), so valid library templates such as 2947 answered "not found". TEMPLATE_API.md described the public API wrongly (category IDs, response keys, flat/wrapped endpoints swapped), the skills sent parameters the tools do not have (a detail-level argument, `id` instead of `templateId`, a tag list on deploy, an `active` flag on create), called a security audit a health check, and pointed at the retired `n8n` plugin, a missing GitHub repo and dead community sites.
**Fix:** Removed the allowlist. Template search/get fall back from n8n-mcp to `api.n8n.io` (curl); templates not in the local database are imported through `n8n_create_workflow` with only `name, nodes, connections, settings`. API shapes, parameter names, deploy options, tags (`addTag`), health (`n8n_health_check`) versus security audit (`n8n_audit_instance`), the n8n 2.x publish model, API-key wording, community-node installation, node deprecations (2.0 and 3.0), GitHub and community source data were rewritten from live checks. Minor bump.
**Root cause:** The plugin was written against n8n 1.x and a template database snapshot, with tool shapes recalled rather than read from `tools_documentation`; the agent allowlist was copied from a template without MCP in mind.
**Severity:** Critical

## 2026-12-04 — refresh: n8n 3.4.4, n8n-mcp 2.106.0, template library and community sources

**Problem:** The plugin was aligned with n8n 2.41.6 and n8n-mcp 2.91.0. n8n 3.x is now the stable line, so nodes removed in 3.0 block an import instead of breaking "on upgrade", and autofix does not replace them. n8n 2.44+ refuses to save deprecated nodes. 3.x is no longer published to npm (the version check used `npm view`), refuses to delete a published workflow, requires a Slack signing secret and blocks unverified community packages by default. API key scopes exist on all plans since 2.14.0. The template API grew to about 14,100 templates and its page limit is 250, not 100; about 6% of sampled results are paid. n8nflow.net is down.
**Fix:** `workflow-analysis` Step 6 rewritten around the target major version; `single-workflow-import`, `troubleshoot`, `instance-readiness`, `credential-planning`, `batch-provisioning`, the agent, `deploy-template`, CONNECTORS and the README updated to match; `$env` is stated as blocked by default; the template payload snippet always sends `settings`; template counts, limits, repository figures and the platform list refreshed. The `credential-planning` description now covers creating and linking credentials, after a trigger miss on that request.
**Source:** n8n docs (3.0 breaking changes, API authentication, rate limits), n8n sources at tag `n8n@3.4.4`, n8n-mcp changelog and package 2.106.0, live checks of `api.n8n.io`, GitHub and the community sites (2026-12-04).
**Root cause:** A pinned version moved across a major release, and counts and third-party sites were snapshots.
**Severity:** Major

## 2026-12-09 — refresh: n8n 3.5.5, stable image tag

**Problem:** `instance-readiness` named 3.4.x as the current `n8nio/n8n:stable` image; the tag now points to 3.5.5.
**Fix:** The example in the "Is the instance current?" row now says 3.5.x on 2026-12-09. The release notes for 3.5.0 to 3.5.5 hold no change to the Public API, template library, publish model or removed-node list that the plugin describes, so nothing else changed.
**Source:** n8n GitHub releases `n8n@3.5.0` to `n8n@3.5.5` and the Docker Hub tag listing for `n8nio/n8n` (2026-12-09); n8n-mcp 2.106.0 is still the latest npm release.
**Root cause:** A dated "current version" example moved with the stable line.
**Severity:** Minor

## 2026-12-12 — refresh: n8n 3.5.6, n8n-mcp 2.107.0

**Problem:** n8n 3.5 made Webhook 2.3 and Form Trigger 2.8 the defaults. n8n-mcp 2.106.0, the release the plugin named for 3.x, rejects them as too high, and its autofix proposes lowering them.
**Fix:** `troubleshoot` has a row for the error; `workflow-analysis`, `instance-readiness` and the README name n8n-mcp 2.107.0 for n8n 3.5. The n8n 3.5.6 changes touch nothing the plugin describes.
**Source:** n8n-mcp changelog 2.107.0, the node databases and autofix code of packages 2.106.0 and 2.107.0, n8n releases and the `n8n@3.5.5...n8n@3.5.6` comparison (2026-12-12).
**Root cause:** The n8n-mcp node database follows one n8n minor line, and the plugin named only the major.
**Severity:** Minor
