# Scenario: publish a skill to the shared shelf

Alex Example wrote `release-notes` inside `demo-project` (`.claude/skills/release-notes/`) and wants the whole team to have it.

1. Dry run:

   ```
   /skillhub-ops:publish .claude/skills/release-notes
   ```

   Output (shortened):

   ```
   TARGET
     skill: release-notes
     shelf: library
     checkout: ~/skills-repo (main at 3f2a9c1)
   PRECHECK
     SKILL.md has name and description; name matches ^[a-z0-9][a-z0-9._-]{0,63}$; no symlinks
     shelf 'library' is listed in shelves.json
     client-name guard: no client shelf is named in the skill text
   CHANGE
     skills/library/release-notes: 2 new, 0 changed, 0 removed file(s)
   ROLLBACK
     git -C ~/skills-repo revert --no-edit <commit-sha> && git -C ~/skills-repo push origin main
   dry run: the skills repository was not changed.
   ```

2. The agent shows the plan and asks. Alex says yes; the agent re-runs the same command with `--yes`.

3. The script copies the folder (without `.skillhub/` and `.git`), commits `feat(skills): library/release-notes`, pushes, and prints:

   ```
   published: library/release-notes in commit 9be41d07c2aa
   The registry gets the new version from the server within a few minutes.
   ```

4. A few minutes later the agent checks with `agents-store skill search release-notes`. The skill is visible to shelf members; an anonymous visitor would get 403.

If Alex changes his mind, the printed ROLLBACK line reverts the commit; the server publishes the reverted content as a newer version.
