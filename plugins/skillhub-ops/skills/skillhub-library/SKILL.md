---
name: skillhub-library
description: >
  Operate a SkillHub skills registry with the agents-store CLI: publish a skill from any project folder,
  keep every project in sync with the library, add a library skill to a project, pin a version, give a
  person a read-only key, and check what is installed and what can be updated. Use when the user asks to
  "publish this skill", "push the skill to the library", "update the skill in all projects", "add a skill
  from the library", "which skills are installed", "give a colleague a key to the library", "what is on the
  shared shelf", "pin a skill version", or mentions a shelf, the skills repository or agents-store.
  Russian examples: «залей skill», «залей skill в библиотеку», «обнови skill во всех проектах»,
  «полка», «ключ библиотеки», «добавь skill из библиотеки в проект».
---

# SkillHub library

A SkillHub registry stores skills (folders with a `SKILL.md`) that many projects install. The default registry is the AGENTS.STORE library at https://skills.agents.store; a team can run its own. The `agents-store` CLI (npm package `agents-store`) installs and updates skills. This plugin adds the safe workflows around it: publishing through git, syncing projects from a list file, and a status report.

## The five concepts

| Concept | What it is |
|---|---|
| **Shelf** | A namespace of the registry with its own member list. One shared shelf holds what everyone may use; one shelf per client holds that client's skills. A skill is addressed as `<shelf>/<skill>`. |
| **Key** | An API token (`sk_...`) that carries its account's rights. It is issued at `<registry>/dashboard/tokens`, stored with `agents-store auth set <key>` and can be read-only. A read-only key installs and updates skills but cannot publish. |
| **Visibility** | Skills are published `namespace-only`: members of the shelf see them, anonymous visitors get 403. Nothing here makes a skill public. |
| **Version** | Every publish is a new version. A project either follows the latest (`<shelf>/<skill>`) or pins one (`<shelf>/<skill>@<version>`). |
| **Skills repository** | A private git repository holding `shelves.json` (`{"shared": "...", "clients": [...]}`) and `skills/<shelf>/<skill>/`. It is the source of truth: a server timer publishes every change on its `main` to the registry. **Publishing = git push.** |

## Files and where they live

- Machine config `~/.config/agents-store/skillhub.json` (override the path with `SKILLHUB_CONFIG`): `registry`, `skillsRepo`, `checkout`. Written by `/skillhub-ops:setup`. No repository URL is built into the plugin.
- Project list `<project>/.agents-store-skills.json`: `{"skills": ["<shelf>/<skill>", "<shelf>/<skill>@<version>"]}`. Commit it; it is how a project says what it uses.
- Installed skills `<project>/.claude/skills/<skill>/`. The CLI writes a marker `.skillhub/metadata.json` into each one. **A folder without the marker is the project's own skill and is never touched.**

## Commands

| Command | Use |
|---|---|
| `/skillhub-ops:setup` | First run on a machine: CLI, config, how to store a key, `whoami` |
| `/skillhub-ops:publish <skill-dir>` | Copy a skill into the skills repository, commit, push |
| `/skillhub-ops:sync` | Install and update the project's listed skills |
| `/skillhub-ops:add <shelf>/<skill>[@version]` | Add an entry to the list and sync |
| `/skillhub-ops:status` | Read-only report |

Every writer is a dry run first: it prints the plan (`TARGET`, `PRECHECK`, `CHANGE`, `BACKUP`, `IMPACT`, `VALIDATE`, `ROLLBACK`, `APPLY`) and changes nothing until it is re-run with `--yes`. Show the plan to the user and apply only after their yes.

## Workflows

**Publish from any project folder.** The skill lives in the project it was written in (for example `.claude/skills/<name>/`). Run `/skillhub-ops:publish .claude/skills/<name>` (dry run), read the plan, then `--yes`. The script clones or fast-forwards the checkout, validates the skill, copies it to `skills/<shelf>/<name>/`, commits `feat(skills): <shelf>/<name>` and pushes. The registry shows the new version within a few minutes.

**Improve once, updated everywhere.** Edit the skill, publish it (a new version), then run `/skillhub-ops:sync` in each project that follows the latest. Projects that pin a version stay on it until the pin is changed with `/skillhub-ops:add <shelf>/<skill>@<new-version>`.

**Local edits inside a project.** An installed library skill that was edited in place is refused by the CLI as "local changes". Publish the edit first so everyone gets it, or replace it with the library version using `--force`. Never choose `--force` for the user.

**Give a person a read-only key.** A key carries the rights of the account that issued it, so access is decided by the shelf's member list, not by the key text. Add the person's account to the shelf as a member (or give the shelf a read-only role where the registry offers one). The person then opens `<registry>/dashboard/tokens`, issues a key there (read-only when the dashboard offers the choice), stores it with `agents-store auth set <key>` in their own terminal and runs `/skillhub-ops:setup`. They can run `/skillhub-ops:add` and `/skillhub-ops:sync`, but not publish. Never ask for a key in chat and never write one into a file of a project.

**What is public and what is not.** Published skills are `namespace-only`. Anonymous visitors get 403, shelf members read. The skills repository is private. The shared shelf is for skills that mention no client: the publish script stops with exit 3 when a skill for the shared shelf names a client shelf, unless `--allow-client-names` is passed on purpose.

**Where versions live.** In the registry (each publish is a version), in the marker of each installed skill (`.skillhub/metadata.json`, field `version`) and in the git history of the skills repository (one commit per publish). `/skillhub-ops:status` compares the installed version with the registry.

## Security notes

- A key never goes into a command argument of these scripts, a chat message, a commit or a project file. Scripts mask anything shaped like `sk_...` and credentials inside URLs in what they print.
- Install a skill only from a shelf you trust: a skill is instructions your agent follows. Read a new skill's `SKILL.md` before the first sync into a project.
- The CLI is run with no stdin, so it cannot prompt for or read anything from the session.
- A version in the list is validated (`^[0-9A-Za-z][0-9A-Za-z._-]*$`), so an entry cannot smuggle a flag into the CLI call.

## References

- [`references/workflows.md`](references/workflows.md) - step-by-step recipes and exit codes of the scripts.
- [`references/files-and-formats.md`](references/files-and-formats.md) - the config, the list file, `shelves.json` and the marker.
- [`references/troubleshooting.md`](references/troubleshooting.md) - symptom to cause.

For worked walkthroughs with demo data see the `examples` skill of this plugin.
