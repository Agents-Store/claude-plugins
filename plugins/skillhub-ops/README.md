# skillhub-ops

Operate a SkillHub skills registry with the `agents-store` CLI. Publish a skill from any project folder, keep every project in sync with the library, add a library skill to a project, give a person a read-only key, and see what is installed and what can be updated.

The default registry is the AGENTS.STORE library at https://skills.agents.store. A team can run its own registry; the plugin reads it from a machine config and hard-codes no repository URL.

## Type

Operations (`-ops`), Level 1 - scripts, commands and knowledge, no MCP server, no environment variables of its own.

## Concepts

| Concept | Meaning |
|---|---|
| Shelf | A registry namespace with its own member list: one shared shelf, one shelf per client |
| Key | An API token (`sk_...`) issued at `<registry>/dashboard/tokens`, stored with `agents-store auth set <key>`; carries its account's rights and can be read-only |
| Visibility | Skills are published `namespace-only`: shelf members see them, anonymous visitors get 403 |
| Version | Every publish is a new version; a project follows the latest or pins `@<version>` |
| Skills repository | A private git repository with `shelves.json` and `skills/<shelf>/<skill>/`. A server timer publishes every change on its `main` to the registry, so **publishing = git push** |

## Commands

| Command | Description |
|---|---|
| `/skillhub-ops:setup [--registry URL] [--skills-repo URL] [--checkout PATH] [--yes]` | Check node, npm and the CLI, write the machine config, explain how to store a key, run `whoami` |
| `/skillhub-ops:publish <skill-dir> [--shelf NAME] [--message TEXT] [--yes] [--allow-client-names]` | Copy a skill into the skills repository checkout, commit, push |
| `/skillhub-ops:sync [--dir PROJECT] [--force] [--yes]` | Install and update the skills a project lists in `.agents-store-skills.json` |
| `/skillhub-ops:add <shelf>/<skill>[@version] [--dir PROJECT] [--yes]` | Add an entry to the list (sorted, unique) and run the sync |
| `/skillhub-ops:status [--dir PROJECT]` | Read-only: config, `whoami`, installed versions, updates, local changes, unlisted skills |

Writers are a dry run until `--yes` and print the eight-block plan (`TARGET`, `PRECHECK`, `CHANGE`, `BACKUP`, `IMPACT`, `VALIDATE`, `ROLLBACK`, `APPLY`) with a runnable rollback line.

## Skills

| Skill | Description |
|---|---|
| `skillhub-library` | The concepts, files, workflows and security notes of the library |
| `examples` | Four walkthroughs with demo data |

## Prerequisites

- Node.js and npm (for `npm install -g agents-store`; `/skillhub-ops:setup` does it with `--yes`)
- `git` and `jq`
- A key for the registry, stored by you with `agents-store auth set <key>`; the plugin never takes a key as an argument
- For publishing: write access to the skills repository

## Machine config

`~/.config/agents-store/skillhub.json` (override with the `SKILLHUB_CONFIG` variable):

```json
{
  "registry": "https://skills.example.com",
  "skillsRepo": "git@example.com:acme/skills.git",
  "checkout": "~/skills-repo"
}
```

## Safety

- Every writer is a dry run first; `--yes` applies.
- The client-name guard stops a skill for the shared shelf that names a client shelf (exit 3).
- A skill folder without the CLI marker `.skillhub/metadata.json` is the project's own and is never touched.
- `--force` is never added unless the user passes it.
- The CLI runs with no stdin; anything shaped like `sk_...` and credentials inside URLs are masked in all output.

## Tests

`python3 scripts/plugin_test.py --plugin skillhub-ops --strict` runs the shell suites under `tests/plugins/skillhub-ops/` (local bare repositories and a fake CLI, no network).
