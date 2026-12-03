---
description: Install and update the library skills a project lists in .agents-store-skills.json; the project's own skills are never touched
argument-hint: "[--dir PROJECT] [--force] [--yes]"
allowed-tools: ["Bash", "Read", "Skill"]
---

# Sync a project with the library

Load `${CLAUDE_PLUGIN_ROOT}/skills/skillhub-library/SKILL.md` first. The script reads `.agents-store-skills.json` of the project and installs what is new, updates what follows the latest version and moves pinned skills to their version. It is a **dry run unless `--yes` is present**: run it without `--yes`, show the plan, apply only after the user agrees.

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-sync.sh $ARGUMENTS
```

The plan has eight blocks; show them as they are:

- `TARGET` - the project, the list file, the registry.
- `PRECHECK` - every entry is valid, own skills (no `.skillhub/metadata.json` marker) are reported as conflicts, uncommitted changes under `.claude/skills`, library skills that are installed but not listed.
- `CHANGE` - one action per entry with the exact CLI call.
- `BACKUP` - the project's git history; commit `.claude/skills` before a sync.
- `IMPACT` - only listed library skills change; a skill with local changes is refused unless `--force` is passed.
- `VALIDATE` - `/skillhub-ops:status` for the same project.
- `ROLLBACK` - runnable: `git -C <project> checkout -- .claude/skills && git -C <project> clean -fd -- .claude/skills`.
- `APPLY` - the same command with `--yes`.

To apply after the user's yes:

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-sync.sh $ARGUMENTS --yes
```

## Rules

- Never add `--force` on your own. When a skill reports "local changes - publish them or re-run with --force", offer the user the choice: publish the local edits to the library first (`/skillhub-ops:publish`), or replace them with `--force`.
- A folder in `.claude/skills` without the marker is the project's own skill: the script reports a conflict and exits 1; rename one of the two.
