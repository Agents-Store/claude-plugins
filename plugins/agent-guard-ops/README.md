# agent-guard-ops

Safety guards for Claude Code, shipped as three `PreToolUse` hooks. They **ask** before the riskiest operations and say nothing about everyday work, so a prompt always means something and is not approved out of habit.

The hooks never deny: the decision is `ask`, the user can always approve. A hook that cannot read its input, or fails, asks as well, because a crashing guard that stays silent is a silent allow.

## What asks

| Risk | Asks before | Passes |
|---|---|---|
| **Irreversible deletion** | recursive removal of a repository or of a folder of repositories, a home directory, a system or production path, Claude's memory; `find ... -delete` under such a path; Docker volumes and every `prune`; `compose down -v`; `DROP` and `TRUNCATE`; force push, branch deletion, `reset --hard`, `clean -f`, a whole-tree `checkout .`; stopping or removing a container that has been up longer than `long_running_hours`, or any container on another Docker daemon (`-H`, `--context`, `DOCKER_HOST`); Dokploy, GitHub, Infisical, Cloudflare and Directus deletions | `rm -rf node_modules`, `dist`, a path in `/tmp`, one file's checkout, fresh test containers; `rm` of a `${D:?}` path and of a scratch glob with its own prefix (`/tmp/build-run.*`); `reset --hard`, `clean -f` and a whole-tree checkout in a clone with its own `.git` under `/tmp` or a job's `tmp`, named by `git -C <absolute path>` or the folder the command starts in (no `cd` in the command); `DROP DATABASE` of a literal test database (`shop_test`) |
| **Takeover of the host or of the guards** | writes into the system directories, `~/.ssh`, `~/.config`, Claude Code's settings, plugins and hooks, a project's `.claude/settings*.json` and `.claude/hooks/`, `.mcp.json`, git hooks, and every path in `production_paths`; the plugin's own files; a pipe of a download into a shell; privileged or `docker.sock` containers; crontab, users, firewall; stopping docker, ssh, nginx (also `nginx -s stop`); nginx run with a configuration of its own (`-c`, `-p`, `-g`, even with `-t`), which hands the host's nginx temp folders to another user; `apt` without `NEEDRESTART_MODE=l`; making a repository public; collaborators, deploy keys, branch protection | code, docs, rules, memory, scratch files; `crontab -l`; reading a git setting (`git config core.hooksPath`); the gh credential helper (`credential.helper='!gh auth git-credential'`); `chmod 700 <file>` (the mode is not a path) |
| **Secrets leaving the machine** | a secrets file (`.env*` except `.env.example`, `settings.local.json`, `.mcp.json`, SSH keys, `*.pem`, credentials) sent by curl, wget, scp, rsync or gist; a variable named `...KEY`, `...TOKEN`, `...SECRET`, `...PASSWORD` sent to a host that is not its own service; `env`, `printenv` or `cat .env` piped into a sender; a raw `nc` to another machine; Google Drive `share_file`; a new GitHub repository that is not private | a key sent to a trusted host, writes to localhost; `.env.*.example` and `.sample`; `nc -z` port probes of a literal host without a proxy; a key sent to a host you approved it for once: the guard remembers each key and host you say yes to, on this machine only |
| **The guards themselves** | an edit or write of any file under a folder named `agent-guard-ops` (a copy of the Agents Store repository, the plugin cache), a write there through the GitHub MCP, and the merge of a pull request in `Agents-Store/claude-plugins` (a merge cannot be tied to the plugin without the network, so every merge there asks) | any other plugin's files, reading the guard files |

Commands the guard cannot fully read (`$(...)`, heredocs, `eval`) are **not** asked: the permission rules and the auto-mode classifier judge them. A guard that asks on every substitution gets approved blindly.

## The three hooks

| Hook | Matcher | File |
|---|---|---|
| Bash | `Bash` | `hooks/guard-bash.sh` |
| MCP tools | `mcp__.*` | `hooks/guard-mcp.sh` |
| File tools | `Edit\|Write\|MultiEdit\|NotebookEdit` | `hooks/guard-files.sh` |

They need `bash`, `git` (for the merge check) and `python3` 3.7 or newer (the hooks use `subprocess.run(capture_output=..., text=...)`). Python is started by its full system path first (a pyenv shim in a folder whose `.python-version` is not installed would exit 1 and make the guard ask about everything); `PATH` is only the fallback.

The MCP guard covers Dokploy (deletion, exposure, takeover), GitHub (a repository that is not private, the guards' own files), Directus and Plane deletions, Google Drive sharing and trashing, Cloudflare and Sentry deletions. Read-only tools of every other server are untouched.

## Options

The hooks hold no host name, no domain and no path of any machine. What belongs to one machine is an option of the plugin, asked once in the dialog that appears when the plugin is enabled (list options are not shown in the `/config` panel; to see or change them later use `claude plugin configure agent-guard-ops`, which saves values from stdin with `--values-stdin`) and stored in the user's settings under `pluginConfigs`. Claude Code exports each option to the hooks as `CLAUDE_PLUGIN_OPTION_<KEY>`. Project and local settings cannot set them, so a cloned repository cannot widen the guard.

| Option | Type | Default | Meaning |
|---|---|---|---|
| `production_paths` | list of strings | empty | Absolute paths where production lives. A write or deletion there asks, on top of the built-in system paths. |
| `trusted_domains` | list of strings | empty | Domain suffixes of your own services. A key may go to them and to any subdomain. |
| `trusted_api_hosts` | list of strings | empty | Exact hosts of your own APIs. A key may go there, and a DELETE request there asks. Not needed for a vendor's API: approve the first send of a key there once, and the guard remembers it. |
| `long_running_hours` | number | `6` | A container up longer than this counts as production. |

A list is read as a JSON array (`["/srv/<app>", "/srv/<db>"]`) or as a plain text split on commas and newlines. A value that cannot be read leaves the built-in defaults in force; it never makes the hook fail. Leaving every option empty is a valid install: the system paths and the public API hosts built into the guard (GitHub, Cloudflare, Stripe, OpenAI, Google, Anthropic and similar) still apply.

Example for a machine with one application folder and its own domain:

```json
{
  "pluginConfigs": {
    "agent-guard-ops@agents-store-claude-plugins": {
      "options": {
        "production_paths": ["/srv/<app>", "/srv/<app-db>"],
        "trusted_domains": ["example.com"],
        "trusted_api_hosts": ["deploy.example.org"],
        "long_running_hours": 12
      }
    }
  }
}
```

The settings file itself is a guarded path: a write to `~/.claude/settings.json` (or to `$CLAUDE_CONFIG_DIR/settings.json` when that variable moves Claude's configuration), by the file tools or by a shell command, asks. So do `claude plugin disable`, `uninstall`, `remove` and `configure` for this plugin (or with no plugin name), and `claude plugin marketplace remove`: one command each would otherwise switch the guards off or rewrite their options.

## Limits

This is a tripwire for the agent's own commands, not a sandbox. Not modelled: what a script file does once it runs, functions and aliases defined earlier in the session, variables set earlier in the same command, git aliases, arithmetic evaluation. A command inside `{ … }`, `( … )`, a function body or a case arm, and what `exec` or `coproc` runs, is read like any other; a case pattern is not a command, and a text that does not fit that model is read again without it. The text of a comment is checked as a command too, so a comment that holds a guarded command now asks. `$'…'` strings are decoded before the checks read them, and the substitutions inside backticks, `eval`, `sh -c` and an unquoted heredoc body are read as well; a heredoc body is checked as commands when a shell or `ssh` stands anywhere in the pipeline it feeds (`bash -c` included), also after the body, in a group or a substitution, and quoted, as a glob, a brace list or `$'…'`; a program named by a parameter or a backquote (`$S <<EOF`), and `eval`, `source` and `.`, count as a shell, and a parameter inside a name is read as a glob (`ba${X}sh`). A command that takes the guard more than 10 seconds to read asks. Claude Code's permission rules (`permissions` in `settings.json`) are the real boundary. See the header of `hooks/guard-bash.sh` for the full list.

## Tests

`tests/` holds three shell suites, one per hook, that feed each hook a PreToolUse payload on stdin and read only its JSON answer. The sample commands in them are real destructive commands, so a suite runs only in a throwaway container, as an ordinary user, without network and without any folder of the host; started anywhere else, or as root, it refuses. `tests/in-container.sh` does that (it needs Docker).

```bash
bash tests/in-container.sh guard-bash.test.sh
bash tests/in-container.sh guard-mcp.test.sh
bash tests/in-container.sh guard-files.test.sh
bash tests/in-container.sh old-bash.test.sh   # every hook under bash 3.2 (skips where /bin/bash is newer)
bash tests/in-container.sh mutants.sh         # switches each check off in a copy of the hook: its suite must fail
```

## Installation

```bash
claude plugin marketplace add Agents-Store/claude-plugins
claude plugin install agent-guard-ops@agents-store-claude-plugins
```
