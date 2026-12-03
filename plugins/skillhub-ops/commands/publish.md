---
description: Publish a skill folder to a shelf of the skills registry through the skills repository (git push), with a client-name guard and a rebase on a rejected push
argument-hint: "<skill-dir> [--shelf NAME] [--message TEXT] [--yes] [--allow-client-names]"
allowed-tools: ["Bash", "Read", "Skill"]
---

# Publish a skill

Load `${CLAUDE_PLUGIN_ROOT}/skills/skillhub-library/SKILL.md` first. Publishing is a `git push` to the skills repository; a server timer then publishes every change on `main` to the registry, so the new version appears within a few minutes. The script is a **dry run unless `--yes` is present**: run it without `--yes`, show the plan, apply only after the user agrees.

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-publish.sh $ARGUMENTS
```

The plan has eight blocks; show them as they are:

- `TARGET` - the skill, the shelf, the source folder, the skills repository and the checkout.
- `PRECHECK` - `SKILL.md` has `name` and `description`, the name format, no symlinks, the shelf is listed in `shelves.json`, the client-name guard.
- `CHANGE` - files added, changed and removed under `skills/<shelf>/<name>/`, and the commit message.
- `BACKUP` - the git history of the skills repository; nothing else is needed.
- `IMPACT` - members of the shelf see the new version after the server timer ran; projects that follow the latest version get it on their next sync, pinned ones keep theirs.
- `VALIDATE` - after a few minutes, `agents-store skill search <name>`, then `/skillhub-ops:status` in a project.
- `ROLLBACK` - runnable: `git -C <checkout> revert --no-edit <sha> && git -C <checkout> push origin main`; after `--yes` the script prints the real sha.
- `APPLY` - the same command with `--yes`.

To apply after the user's yes:

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-publish.sh $ARGUMENTS --yes
```

## Exit codes and what to do

- `3` - the skill text names a client shelf while the target is the shared shelf. Do not add `--allow-client-names` on your own: ask the user whether the skill belongs on that client's shelf (`--shelf <client>`), whether the name should be removed, or whether the mention is intended.
- `1` with "rebase was aborted" - someone changed the same skill. Tell the user the one reset command the script printed, then re-run.
- A rejected push is rebased once automatically.
