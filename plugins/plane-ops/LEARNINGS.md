# LEARNINGS.md

Accumulated fixes and discoveries for the `plane-ops` plugin. Append entries chronologically (newest first). Format:

```
## [DATE] — [skill-name]: Brief description

**Problem:** What went wrong
**Fix:** What was changed
**Root cause:** Why the original was wrong
**Severity:** Critical / Major / Minor
```

## 2026-12-24 — refresh: Plane 1.5.3, and deleting a work item takes its sub-work items

**Problem:** `/epic delete` said the children of a deleted epic should be kept, and the delete confirmation did not name sub-work items. Plane soft-deletes the whole sub-work item tree; 1.5.3 only spares items created by other people when the deleter is not a project admin. 1.5.3 also leaves out relations to work items the caller cannot view, requires a sprint owner to be an active project member, and turns off API tokens at the first proven sign-in of an unverified account.
**Fix:** `/epic`, the work-items skill and `plane_guard.py` say sub-work items are deleted too; `/relate` reads the relation back; `/cycles`, `/create-sprint` and the sprint-planning skill carry the sprint rules; connector-bootstrap explains a key that stopped working.
**Source:** GitHub release makeplane/plane v1.5.3 (2026-12-21) and the v1.5.2...v1.5.3 diff; `Issue.parent` cascade in the v1.5.3 source; plane-mcp-server is still 0.3.7 (its source repository was made private on 2026-12-18, so later reviews read the PyPI wheel).
**Severity:** Major

## 2026-12-15 — refresh: Plane 1.5.2 hides guest-visible emails and trims inline styles

**Problem:** Plane 1.5.2 removes other users' `email` from external API `expand` results for workspace guests and keeps only five CSS properties in inline `style` attributes of rich text. The plugin matched assignees by email and rendered an email column without saying the field can be missing (true for project members since 1.5.1), and did not say that page styling is removed on save.
**Fix:** `/assign`, `/members` and the work-items skill say the email can be absent for a guest token; the pages-publishing skill lists the style properties that survive.
**Source:** GitHub release makeplane/plane v1.5.2 (2026-12-15) and the v1.5.1...v1.5.2 diff; plane-mcp-server is still 0.3.7.
**Severity:** Minor

## 2026-11-28 — refresh: plane-mcp-server 0.3.7 and Plane 1.5.1

**Problem:** The plugin was aligned with plane-mcp-server 0.3.3 and Plane 1.4.2. In 0.3.7 `member` gained `remove_from_project` (destructive), `view` and `dashboard` appeared with their own delete actions, so the guard stayed silent for them and its matcher never started for `member`, `view` or `dashboard`. `initiative(action=list)` became paged (`cursor`, `per_page`, `next_cursor`), while the text said it returns every initiative. The 0.3.7 PQL reference no longer states a limit of 5 conditions, while the text gave it as a fact for every server. Plane 1.5.x made intake `duplicate_to` (same project) and points estimates (numeric only) stricter and fixed the time a snoozed intake item returns.
**Fix:** `plane_guard.py` and the `hooks.json` matcher cover `remove_from_project`, `delete_widget`, `view` and `dashboard` (tests pin the server's 0.3.7 destructive set); the initiative list is documented as paged and the epic command follows `next_cursor`; the 5-condition limit is labelled as belonging to servers before 0.3.7; the estimation and intake-triage skills carry the Plane 1.5.x facts. New features (views, dashboards, subscribers, project roles, clearing `parent`, reading description images) are left to the pull request as proposals.
**Source:** PyPI plane-mcp-server 0.3.3 and 0.3.7 (wheel diff, 2026-11-24 release); GitHub releases makeplane/plane v1.4.3, v1.5.0, v1.5.1 (2026-11-25).
**Severity:** Major

## 2026-10-03 — all skills, commands, agents, hooks: 2.0.0 speaks the Plane MCP resource tools natively (breaking)

**Problem:** Plane MCP 0.3.0 replaced 177 per-operation tools (`list_cycles`, `create_work_item`, `add_work_items_to_cycle`, `create_epic`, ...) with 30 resource tools that take an `action` parameter (`cycle(action="list")`). The plugin still wrote every call in the old names, so on a current server the connector probe reported Plane as not connected, the destructive-action guard matched only `delete_*` and silently stopped firing, and the PreToolUse `prompt` hook could only answer ok/not-ok, so a Plane delete was either denied for good or never asked about. Epics, filtering and aggregates were done client-side because the plugin did not know PQL, `workitem(action=count, group_by=...)`, releases or `project_estimate`.
**Fix:** 2.0.0 rewrites all 17 skills, 44 commands, 2 agents and the evals to `resource(action=..., params)` with the parameter names the server declares (`workitem_id`, `state`, `labels`, `add_ids`, ...); 1061 calls were checked against the `ACTIONS` declarations of plane-mcp-server 0.3.3 (0 undeclared actions or parameters). Epics are work items of the type "Epic" (`workitem_type(action=resolve, name="Epic")`, then `workitem(action=create, type_id=...)`); PQL replaces client-side filtering in backlog, find, my-work, standup, health and velocity; `workitem(action=count, group_by=...)` gives burndown, velocity, WIP, throughput and taxonomy aggregates (counts are items, not points, so every `fields=` list that sums points also fetches `estimate_point`); release notes come from `release` / `get_changelog`. `connector-bootstrap` probes the resource tools first and keeps the legacy names only as a fallback table for servers older than 0.3.0. The guard is now a stdlib `command` hook (`hooks/plane_guard.py`) that answers `permissionDecision: "ask"` for delete, `remove_projects`, detach and for `manage_workitems` calls that take work items out of a container (`remove_ids` for cycle, module, milestone, initiative and release, `unlink_ids` for customer), with a test suite (`hooks/test_plane_guard.py`, 24 tests) that also pins its table of destructive actions to the server's. Behaviours the plugin could not verify (intake `status=1` becoming a backlog item, the `snoozed_till` / `duplicate_to` formats, `blocks()` direction, `isEpic()`, "deleting an epic keeps its children") are labelled "per the tool description, confirm on your instance". Breaking: the per-operation names are gone from the text, so older connectors work through the fallback table only.
**Root cause:** The plugin followed a server surface that changed shape underneath it, and nothing tied its text to the server's tool declarations. The first guard fix tested a customer removal with `remove_ids`, a parameter `customer(action=manage_workitems)` rejects (it declares `link_ids` / `unlink_ids`), so the test passed against an input the real server never accepts.
**Severity:** Critical
