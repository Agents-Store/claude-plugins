# agent-guard-ops

Safety guards for Claude Code, shipped as three `PreToolUse` hooks. They **ask** before the riskiest operations and say nothing about everyday work, so a prompt always means something and is not approved out of habit.

The decision about a risky operation is always `ask`: the user can approve it. A refusal (`deny`) goes to the agent and never forbids the operation: the command has to be written clearer, or explained to the user first. See "What goes back to the agent" and "Every prompt is explained". A hook that cannot read its input, or fails, asks as well, because a crashing guard that stays silent is a silent allow.

## What asks

| Risk | Asks before | Passes |
|---|---|---|
| **Irreversible deletion** | recursive removal of a repository or of a folder of repositories, a home directory, a system or production path, Claude's memory; `find ... -delete` under such a path; Docker volumes and every `prune`; `compose down -v`; `DROP` and `TRUNCATE`; force push, branch deletion, `reset --hard`, `clean -f`, a whole-tree `checkout .`; stopping or removing a container that has been up longer than `long_running_hours`, or any container on another Docker daemon (`-H`, `--context`, `DOCKER_HOST`); Dokploy, GitHub, Infisical, Cloudflare and Directus deletions | `rm -rf node_modules`, `dist`, a path in `/tmp`, one file's checkout, fresh test containers; `rm` of a `${D:?}` path and of a scratch glob with its own prefix (`/tmp/build-run.*`); `reset --hard`, `clean -f` and a whole-tree checkout in a clone with its own `.git` under `/tmp` or a job's `tmp`, named by `git -C <absolute path>` or the folder the command starts in (no `cd` in the command); `DROP DATABASE` of a literal test database (`shop_test`); deleting or overwriting a remote branch (or tag) that is temporary by its name (`tmp/…`, `scratch/…`, `diag-…`), written out as the destination; `git switch -C` of a branch that does not exist yet; a clone inside a job's own `tmp` folder |
| **Takeover of the host or of the guards** | writes into the system directories, `~/.ssh`, `~/.config`, Claude Code's settings, plugins and hooks, a project's `.claude/settings*.json` and `.claude/hooks/`, `.mcp.json`, git hooks, and every path in `production_paths`; the plugin's own files; a pipe of a download into a shell; privileged or `docker.sock` containers, `--pid=host`; crontab, users, firewall; stopping docker, ssh, nginx (also `nginx -s stop`); nginx run with a configuration of its own (`-c`, `-p`, `-g`, even with `-t`), which hands the host's nginx temp folders to another user; `apt` without `NEEDRESTART_MODE=l`; making a repository public; collaborators, deploy keys, branch protection | code, docs, rules, memory, scratch files; `crontab -l`; reading a git setting (`git config core.hooksPath`); the gh credential helper (`credential.helper='!gh auth git-credential'`); `chmod 700 <file>` (the mode is not a path); `docker run --ipc=host` (browsers in a container need it); `git -c core.editor=true`; `systemctl stop <name>.timer` of a timer that `systemd-run` made; listing the firewall (`nft -s list …`, `iptables -S`); a syntax check through a pipe (`… \| sh -n`) |
| **Secrets leaving the machine** | a secrets file (`.env*` except `.env.example`, `settings.local.json`, `.mcp.json`, SSH keys, `*.pem`, credentials) sent by curl, wget, scp, rsync or gist; a variable named `...KEY`, `...TOKEN`, `...SECRET`, `...PASSWORD` sent to a host that is not its own service; `env`, `printenv` or `cat .env` piped into a sender; a raw `nc` to another machine; Google Drive `share_file`; a new GitHub repository that is not private | a key sent to a trusted host, writes to localhost; `.env.*.example` and `.sample`; `nc -z` port probes of a literal host without a proxy; a key sent to a host you approved it for once: the guard remembers each key and host you say yes to, on this machine only; the key `scp -i` signs in with; one key read out of an env file for its own service (`$(grep '^NAME=' .env \| cut -d= -f2-)`) |
| **The guards themselves** | an edit or write of any file under a folder named `agent-guard-ops` (a copy of the Agents Store repository, the plugin cache), a write there through the GitHub MCP, and the merge of a pull request in `Agents-Store/claude-plugins` (a merge cannot be tied to the plugin without the network, so every merge there asks) | any other plugin's files, reading the guard files |

Commands the guard cannot fully read (`$(...)`, heredocs, `eval`) are **not** asked: the permission rules and the auto-mode classifier judge them. A guard that asks on every substitution gets approved blindly.

## What goes back to the agent

Some commands are not dangerous as far as anyone can tell: they are only written so that the guard cannot see what they do. A prompt would make a person decide about a variable. The Bash guard refuses the form of such a command instead, tells the agent how to write it, and nobody is asked. Nothing has run. The clearer command is checked like every other one, so a dangerous one still asks.

| Written like this | The agent is told to |
|---|---|
| `gh pr merge "$N"`, `gh pr merge 12 -R "$R"`, a merge after `cd "$DIR"`, the merge endpoint of `gh api` with a variable | write the number and `-R owner/repo` literally; the marketplace repository then asks |
| `DROP DATABASE $DB`, `dropdb "$DB"` | write the name literally; a test database is dropped, every other one asks |
| `pkill -f <pattern>`, `killall <name>`, `kill $(pgrep -f <pattern>)` | list the matches with `pgrep -af`, stop its own process with `kill <pid>`, the children of one with `pkill -P <pid>` |

## Every prompt is explained

A prompt shows a command, and not every user reads code. So a call that asks goes back to the agent first, with what the guard found and how to explain it: four short lines about what will be done, where (which system, production or a test), why now, and whether it can be undone. Nobody was asked and nothing ran. The same call then asks.

- **Bash:** the explanation is the `description` of the call, which Claude Code shows above the command. The prompt then adds only `⚠` and the piece of the command that asks. The English finding of the guard is shown instead when that piece is longer than 300 characters (the risk may stand behind the cut), when a yes will be remembered, and when the agent did not explain the call: a description that is too short or in another writing system than the user's goes back a second time, never a third.
- **MCP and file tools** have no description, and a text the agent writes between two calls may never reach the user. So the agent hands the four lines over as the description of `echo agent-guard-<id>`, a command that does nothing; the Bash guard checks them the same way, and the prompt then shows them behind `🤖`, and under them `⚠` with the tool and its arguments or the path of the file (the English finding when that is longer than 300 characters). An explanation belongs to one call with exactly these arguments.
- **The language** is the one the user writes in. No option names it: the hook reads the last three messages the user typed in this session from the transcript, on this machine, takes the writing system most of them are in (Cyrillic, Latin, Arabic …) and quotes the newest of those to the agent. Between two languages of one system it relies on that quote.
- **It asks at once, as before,** where nobody answers a prompt (`bypassPermissions`, `dontAsk`), where the hook has no session or no data folder to note that it has asked for the explanation, when the command took too long to read, and after four refusals in a row, so a call that changes with every try still reaches the user. The note is a hash and holds no word of the command, only the four lines for an MCP or file tool are kept as text; all of it is dropped with the prompt and no longer counts after a day.
- **What the hook cannot check** is whether the explanation is true, or whether it names a second risk of the same command: the guard stops at the first one it finds. What stands behind `⚠` is always taken from the call by the hook, never from the agent's words: compare the two.

The command itself stays in the prompt: Claude Code shows it, a hook cannot hide it.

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

The suite of the Bash guard takes a few minutes. `SHARD=k/8` (k from 0 to 7) runs every eighth case, so eight containers side by side finish in well under a minute; `CASES='^b: '` runs the cases whose label matches, and `ONLY='1.2 push'` the mutants whose name holds that text.

## Installation

```bash
claude plugin marketplace add Agents-Store/claude-plugins
claude plugin install agent-guard-ops@agents-store-claude-plugins
```
