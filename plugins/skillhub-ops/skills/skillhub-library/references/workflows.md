# Workflows and script behaviour

All scripts live in `${CLAUDE_PLUGIN_ROOT}/scripts/`. Writers are dry runs until `--yes`.

## skillhub-setup.sh

`[--registry URL] [--skills-repo URL] [--checkout PATH] [--yes]`

1. Checks `node`, `npm` and the `agents-store` CLI.
2. With `--yes`: installs the CLI with `npm install -g agents-store` when it is missing and writes the config (the old one is kept as `.bak`).
3. Prints how to store a key. The script refuses a key as an argument (exit 2).
4. Runs `agents-store whoami`, read-only. A failure here means no valid key is stored yet.

## skillhub-publish.sh

`<skill-dir> [--shelf NAME] [--message TEXT] [--yes] [--allow-client-names]`

| Step | Detail |
|---|---|
| Validate | `SKILL.md` with frontmatter `name` and `description`; name matches `^[a-z0-9][a-z0-9._-]{0,63}$`; no symlinks in the folder |
| Checkout | cloned into `checkout` when missing, else `git pull --ff-only`; refused when it has uncommitted changes or is not on `main` |
| Shelf | defaults to `shared` from `shelves.json`; must be the shared shelf or one of `clients` |
| Guard | on the shared shelf, a client shelf name in the skill text (whole word, case-insensitive) stops the run with exit 3 |
| Copy | `skills/<shelf>/<name>/` is replaced; `.skillhub/` and `.git` are not copied |
| Apply | commit `feat(skills): <shelf>/<name>` (or `--message`), push to `main`; a rejected push triggers one `git pull --rebase` and a second push; a conflict aborts the rebase and exits 1 |

Exit codes: `0` ok (also "nothing to publish"), `1` error or conflict, `2` usage, `3` client-name guard.

Rollback of a publish is a new commit that reverts it: `git -C <checkout> revert --no-edit <sha> && git -C <checkout> push origin main`. The server timer then publishes the reverted content as a newer version; versions already installed elsewhere are not deleted.

## skillhub-sync.sh

`[--yes] [--dir PROJECT] [--force]`

| Situation | Call |
|---|---|
| not installed | `skill add <coord> --scope project --agent claude-code [--version v]` |
| installed, unpinned | `skill update <coord> --agent claude-code --dir <project>/.claude/skills` |
| installed, pinned to another version | `skill add <coord> --scope project --agent claude-code --version v` |
| installed, already at the pinned version | nothing |
| folder without marker, or marker of another shelf | conflict, never touched, exit 1 |

`--force` is appended only when the user passes it. Library skills that are installed but not listed are reported, never removed. Exit `1` when any skill failed or conflicted.

## skillhub-add.sh

`<shelf>/<skill>[@version] [--dir PROJECT] [--yes]` - updates the list (sorted, unique; the same skill with a new version replaces the old entry), keeps the previous list as `.bak`, then runs the sync for the project.

## skillhub-status.sh

`[--dir PROJECT]` - read-only. Prints the config, `whoami`, each listed skill with installed version, update check (`skill update <coord> --check`), local changes, and unlisted library skills.
