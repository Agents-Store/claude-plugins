---
description: Add a library skill to a project - writes the entry into .agents-store-skills.json (sorted, unique) and runs the sync
argument-hint: "<shelf>/<skill>[@version] [--dir PROJECT] [--yes]"
allowed-tools: ["Bash", "Read", "Skill"]
---

# Add a library skill to a project

Load `${CLAUDE_PLUGIN_ROOT}/skills/skillhub-library/SKILL.md` first. `<shelf>/<skill>` follows the latest version; `<shelf>/<skill>@<version>` pins one. The script is a **dry run unless `--yes` is present**: run it without `--yes`, show the plan, apply only after the user agrees.

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-add.sh $ARGUMENTS
```

The plan has eight blocks; show them as they are:

- `TARGET` - the project, the list file and the entry.
- `PRECHECK` - the entry format and whether the list file exists.
- `CHANGE` - the list as it will be after the change.
- `BACKUP` - the old list is kept as `.agents-store-skills.json.bak`.
- `IMPACT` - the project follows (or pins) the skill; the sync then installs it into `.claude/skills`.
- `VALIDATE` - `/skillhub-ops:status` for the project.
- `ROLLBACK` - runnable: `mv <list>.bak <list>` (or `rm <list>` when the file is new); remove the installed folder with `rm -r <project>/.claude/skills/<skill>` only if the user wants it gone.
- `APPLY` - the same command with `--yes`.

To apply after the user's yes:

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-add.sh $ARGUMENTS --yes
```
