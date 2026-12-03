# Scenario: when the script says no

## The client-name guard (exit 3)

John Doe publishes `invoice-helper` to the shared shelf. Its `SKILL.md` contains the sentence "Originally built for Acme-Corp".

```
refused: the skill text names client shelf(s): acme-corp
A skill on the shared shelf is visible to every member. Either publish it to that client's shelf
(--shelf <client>), remove the name, or re-run with --allow-client-names if the mention is intended.
```

The agent does not add `--allow-client-names`. It asks John which of the three he wants. He removes the sentence, the dry run passes, and the publish continues. Had the skill been meant for Acme Corp only, `--shelf acme-corp` would skip the guard because that shelf is the client's own.

## Local changes

Someone edited `.claude/skills/release-notes/SKILL.md` inside `demo-project` by hand. The sync prints:

```
FAILED   library/release-notes: local changes - publish them or re-run with --force
```

The agent offers two choices and waits: publish the edit first (`/skillhub-ops:publish .claude/skills/release-notes` - the checkout takes the edited folder as the new version), or replace it with the library version using `--force`. It never picks `--force` itself.

## An own skill with the same name

`demo-project` has its own `.claude/skills/deploy/` (no `.skillhub/metadata.json`) and the list now contains `library/deploy`.

```
CONFLICT library/deploy: .../.claude/skills/deploy has no .skillhub/metadata.json: it is this project's own skill, never touched
```

The script exits 1 and leaves the folder alone. The user renames the own skill (or removes the entry) and re-runs.

## A rejected push

Two people publish at the same time. The second push is rejected, the script runs `git pull --rebase` once and pushes again. If both changed the same file it aborts the rebase, prints `The rebase was aborted`, names the one `git reset --hard origin/main` command for the cache checkout, and exits 1. The source folder is never modified.
