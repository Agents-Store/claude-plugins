---
description: Set up this machine for a SkillHub registry - check node, npm and the agents-store CLI, write the machine config, explain how to store a key, and run whoami
argument-hint: "[--registry URL] [--skills-repo URL] [--checkout PATH] [--yes]"
allowed-tools: ["Bash", "Read", "Skill"]
---

# SkillHub setup

Load `${CLAUDE_PLUGIN_ROOT}/skills/skillhub-library/SKILL.md` first: it explains the registry, shelves, keys and the skills repository. Then run the script with the user's arguments. It is a **dry run unless `--yes` is present**, so run it once without `--yes`, show the plan, and apply only after the user agrees.

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-setup.sh $ARGUMENTS
```

The script prints the eight blocks of the plan; show them to the user as they are:

- `TARGET` - the config file, the registry, the skills repository and the local checkout.
- `PRECHECK` - node, npm, the CLI and the existing config.
- `CHANGE` - the CLI install (only when it is missing) and the config write.
- `BACKUP` - the old config is copied to `skillhub.json.bak` first.
- `IMPACT` - this machine only; no registry or git remote is touched.
- `VALIDATE` - `agents-store whoami`, read-only.
- `ROLLBACK` - runnable: `mv <config>.bak <config>` (or `rm <config>` if there was none before).
- `APPLY` - the same command with `--yes`.

To apply after the user's yes:

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-setup.sh $ARGUMENTS --yes
```

## Rules

- Never ask the user to paste a key into the chat and never pass one to the script. The key is stored by the user with `agents-store auth set <key>` in their own terminal; it is issued at `<registry>/dashboard/tokens`.
- A failed `whoami` right after setup only means that no key is stored yet.
