# Scenario: first setup on a new machine

Jane Doe joins Acme Corp and wants the team's skill library in her projects.

1. The agent loads the `skillhub-library` skill and runs the dry run:

   ```
   /skillhub-ops:setup --registry https://skills.example.com --skills-repo git@example.com:acme/skills.git --checkout ~/skills-repo
   ```

   The plan shows `TARGET` (config path, registry, repository, checkout), `PRECHECK` (`node: v22.x`, `npm: 10.x`, `agents-store CLI: missing`), `CHANGE` (install the CLI, write the config) and a `ROLLBACK` line `mv <config>.bak <config>`. Nothing was written.

2. Jane agrees. The agent re-runs with `--yes`. The CLI is installed with `npm install -g agents-store` and the config is written.

3. The script prints how to store the key. The agent does **not** ask Jane for it:

   > Open https://skills.example.com/dashboard/tokens, create a key, then run `agents-store auth set <key>` in your own terminal and tell me when it is done.

4. Jane stores the key. The agent runs `/skillhub-ops:status`; `whoami` prints `Jane Doe <jane@example.com>` and the skill list part says there is no `.agents-store-skills.json` yet, with the hint to use `/skillhub-ops:add`.

Result: the machine is ready; no key was ever typed into the chat or a file.
