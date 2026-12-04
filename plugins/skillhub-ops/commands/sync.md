---
description: Install and update the library skills a project lists in .agents-store-skills.json, showing what each update changes; the project's own skills are never touched
argument-hint: "[--dir PROJECT] [--force] [--no-preview] [--only ENTRY] [--yes]"
allowed-tools: ["Bash", "Read", "Skill"]
---

# Sync a project with the library

Load `${CLAUDE_PLUGIN_ROOT}/skills/skillhub-library/SKILL.md` first. The script reads `.agents-store-skills.json` of the project and installs what is new, updates what follows the latest version and moves pinned skills to their version. It is a **dry run unless `--yes` is present**: run it without `--yes`, show the plan, apply only after the user agrees.

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-sync.sh $ARGUMENTS
```

The plan has eight blocks; show them as they are:

- `TARGET` - the project, the list file, the registry.
- `PRECHECK` - every entry is valid, two entries never share a skill folder, own skills (no `.skillhub/metadata.json` marker) are reported as conflicts, folders edited since install are reported as blocked, uncommitted changes under `.claude/skills`, library skills that are installed but not listed.
- `CHANGE` - one action per entry with the exact CLI call and, in the dry run when a key is available, a preview of what the new version contains: the version that would be installed, the files added, removed and changed against the installed copy (the CLI's `.skillhub/` marker folder is ignored), and a unified diff of the changed and added text files capped at 200 lines per skill (`SKILLHUB_DIFF_LINES` changes the cap; the rest is counted as "... N more lines"). Binary files, symlinks and files over 256 KB (named with their size and sha256) are not diffed, and every file name is shown escaped. The executable files and everything under `scripts/` are always named, even where the cap cuts the diff. **The diff is capped, so it can hide later files: the file lists and the "executable or script files" list are complete, the diff is not. A skill is instructions the agent follows; for anything that matters, read the downloaded files themselves, not only this preview.**
- `BACKUP` - the project's git history; commit `.claude/skills` before a sync.
- `IMPACT` - the dry run now contacts the registry when it previews (downloads into a private temporary folder, never into the project); only listed library skills change; an installed folder is replaced only when its files still match the hashes in its marker, otherwise it is blocked unless `--force` is passed.
- `VALIDATE` - `/skillhub-ops:status` for the same project.
- `ROLLBACK` - one runnable line that undoes only this run: `rm -r -- <the folders this run created>` and `git -C <project> checkout -- <the folders it replaced>`; never the whole `.claude/skills`.
- `APPLY` - the same command with `--yes`.

To apply after the user's yes:

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-sync.sh $ARGUMENTS --yes
```

## The preview

With a key (`AGENTS_STORE_TOKEN` with the registry, or the one stored by `agents-store auth set`) the dry run downloads each added or updated skill into a private temporary folder (mode 700, removed on every way out) and compares it with the installed copy. The CLI runs there with a throwaway `HOME`, so this machine's CLI inventory (`~/.skillhub/inventory.json`) is not touched; the key travels only in that process's environment, and a stored login is copied in as the one token of the registry in use. Without a key the plan says "preview: skipped, it needs a key" and stays as before. `--no-preview` keeps a dry run offline. A download that fails is reported as "preview unavailable" and does not stop the plan.

With `--yes` the same summary and diff are printed for every skill that was added or replaced (taken against a snapshot of the previous folder made just before), so the output of the run is the record of what changed.

## Rules

- Never add `--force` on your own. When a skill reports "local changes - publish them or re-run with --force", offer the user the choice: publish the local edits to the library first (`/skillhub-ops:publish`), or replace them with `--force`.
- A skill that came with `git clone` has a marker but is not in this machine's inventory; if its files are unchanged the sync re-installs it with `add --force` ("re-installed: not in this machine's inventory"), if they were edited it is blocked.
- A folder in `.claude/skills` without the marker is the project's own skill: the script reports a conflict and exits 1; rename one of the two.
