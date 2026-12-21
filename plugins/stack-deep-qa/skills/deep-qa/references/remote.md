# Remote: running the plugin on a leased Docker host

A Docker host (`lease.py create --purpose docker-host`, see [leases](leases.md)) is a rented machine with Docker and nothing else open but ssh. The plugin never points this machine's `docker` at it: **no `DOCKER_HOST=ssh://`, no tunnel, no `ssh -L`, no port on this server**, and the refusal of a remote engine in `publish.py` stays (`publish.refuse_remote_engine` answers a `DOCKER_HOST` set on this server with `remote Docker engine: run the work on a leased Docker host (remote.py)`). Instead the work runs ON the machine. `scripts/remote.py` copies the project and the plugin there, runs the plugin's own commands there over ssh, and fetches the run folder back. The guard, its ledger and the sandbox all run on the machine, so every port stays on its loopback. The older backends (`remote-kvm`, `mac-ssh`) keep their forwards only with the owner's yes; nothing in this file changes them.

Every ssh call is built by `lease.ssh_argv` and the copy by `lease.PUSH`: the lease's private known-hosts file, one key, no agent, no forward, the shared `sshopts` set. `remote.py` has no ssh options of its own.

## The session

The steps RS1 to RS6 of the orchestrator ([SKILL.md](../SKILL.md), "Remote session") are: rent (`lease.py create --purpose docker-host`, the price and the owner's yes first), prepare, `push` and `secrets`, the Run steps through `exec`, `pull`, then `lease.py delete` and `lease.py sweep`. The sandbox of a remote run is started, stopped and reset by `exec` ON the machine (`sandbox.py up`, `down` and `reset` through `exec`, never locally), and so is every scanner, inside the guard's `run` wrapper there.

The doctor reads the session back without changing anything: `docker_host` (a Docker host can be rented when the Scaleway keys and `DEEP_QA_SSH_KEY` are set, and any open Docker-host lease is named by id) and `no_open_port` (no container labelled `deep-qa.*` publishes a port, no ssh forward of this plugin runs (no `ssh -L` process built with the `sshopts` option set), no publisher record of a local run is open). A run pulled into `.deep-qa/remote/` is not a record of this machine.

## Commands

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" push --lease "$LEASE" --project "$PROJECT" --state
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease "$LEASE" -- python3 {PLUGIN}/skills/deep-qa/scripts/state.py new-run --mode standard --lease "$LEASE"
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease "$LEASE" -- python3 {PLUGIN}/skills/qa-guard/scripts/qa_guard.py --root . scope confirm --run "$REMOTE_RUN" --answer "$ANSWER"
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" secrets --lease "$LEASE" --names DEMO_ADMIN_PASSWORD,DEMO_USER_PASSWORD
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" secrets --lease "$LEASE" --names DEMO_ADMIN_PASSWORD,DEMO_USER_PASSWORD --yes
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease "$LEASE" -- python3 {PLUGIN}/skills/deep-qa/scripts/sandbox.py up --run "$REMOTE_RUN" --env-file {SECRETS}
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" status --lease "$LEASE"
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" pull --lease "$LEASE" --run "$REMOTE_RUN"
```

Every subcommand takes `--lease ID` and refuses a lease that is not in this project's lease records (exit 2), is not a Docker host (exit 2), is deleted (exit 4) or is past its deadline (exit 4). Nothing is started for a lease that is refused.

## One lease for the server half and Android

A Docker host rented with `lease.py create --purpose docker-host --with-android --max-hourly-eur 0.2` (sizing and cap: [leases](leases.md)) is bare metal with KVM, so one machine serves a project's server half (the sandbox's Docker containers) and its Android emulator. `remote.py` accepts the record as it is (`purpose` `docker-host`, `engine` `ssh`; `android` is extra), and nothing in it checks that the machine has no emulator.

- **Everything runs on the lease.** The emulator is started by `device.py up --backend local-kvm` through `remote.py exec` (`-- python3 {PLUGIN}/skills/mobile-qa/scripts/device.py up --run "$REMOTE_RUN" --backend local-kvm`): the run, the guard and its ledger, the sandbox's loopback ports and the emulator are on one machine and `adb reverse` reaches the sandbox over its loopback. No tunnel, no port on this server, no change to how `device.py up` works.
- **Evidence comes back with `pull`.** Preparing the Android parts on the lease (the emulator libraries and the `kvm` group, the pinned Android tools) is the job of the plugin's own command after `push`; a by-hand `apt` line never belongs in a run plan.
- **Unverified until the first live session:** the emulator surviving the end of an `exec` session on Ubuntu 24.04, the free disk of the chosen offer, and the memory of a machine that also runs the sandbox.

## The layout on the machine

`~/deep-qa-run/<lease>/` under the login user:

| Path | What |
|---|---|
| `project/` | the project, as `git archive HEAD` made it |
| `plugin/` | the plugin: `git archive HEAD` of its checkout, or, for an install without git, its regular files |
| `secrets.env` | the values `secrets` wrote, mode 0600 |
| `project/.deep-qa/` | the guard's state on the machine: the run, its ledger and its confirmation are made there |

## `push`

- Sends the project and the plugin through `tar | ssh`, and prints `{"lease", "project_sha", "plugin_sha", "bytes", "ignore_lines"}` (plus `ignore_skipped` when there is something to list). The project needs a git work tree with a commit and is sent as `git archive HEAD`.
- **The state folder stays out of images.** In the copy that goes to the machine (never in the local project), `.deep-qa/` becomes the last line of the root `.dockerignore` (made when the project has none) and of every `*.dockerignore` file, unless an ignore file already ends with that line, so a build there cannot copy `scope.yml` or `env/` into an image. `ignore_lines` lists the files changed or made, and the ledger note counts them. A link or an oversized file named like an ignore file is not followed or changed and is listed in `ignore_skipped`. A build context outside the project (`..`) or an additional context outside it stays a refusal of `sandbox.py up`.
- **The plugin.** When the plugin's folder is its own git checkout, it is sent as `git archive HEAD` and `plugin_sha` is that commit. A plugin installed from a marketplace has no `.git`: then the plugin folder's regular files are sent (`.git`, `__pycache__` and `*.pyc` are skipped; a link, a device or a fifo anywhere in it is refused, exit 2, and nothing is sent) and `plugin_sha` is `sha256:<hex>` of a canonical listing: the JSON array of `[path, mode, sha256 of the content]` of every file, sorted by path, the mode being `0755` for an executable file and `0644` otherwise. The same content gives the same identity on every push.
- **Only what git archives leaves.** A project with a file that is neither tracked nor ignored is refused (exit 2) and nothing is sent: commit it or ignore it. A tracked file that differs from `HEAD` is not sent in its edited form; the commit is what runs.
- `.deep-qa/` never travels with the project. `--state` sends `.deep-qa/scope.yml` and the plain files of `.deep-qa/env/` except `pilot.env` (a pilot's Compose file and seed), every file mode 0600 in a 0700 folder, and nothing else from `.deep-qa/`: no `cache/`, `leases/`, `approvals/` or `runs/`. The files of `env/` follow the rules of `scope.yml` (plain files, no link, at most 1 MiB each), have a plain name (letters, digits, `.`, `_`, `-`), are at most 50, and any other name that starts with a dot is skipped; a name that ends in `.env` or holds `.env.` (`pilot.env.bak`, `local.env`, `.env`, and the leftover `.pilot.env.<hex>.tmp` of an interrupted `pilot_env.py`, dot-names included) is refused (exit 2) before anything leaves, and a stuck leftover is removed by hand; a link, a folder or a file that breaks a rule is refused (exit 2) before anything leaves. A second `push --state` makes the remote `env/` match the local one. A second `push` replaces the project's files and keeps the runs already made on the machine.
- A push without the confirmed scope is safe by construction: the run and its confirmation are made ON the machine, so its guard asks for anything above `observe` until a human confirms there. The controller runs `state.py new-run` and `qa_guard.py scope confirm` through `exec`, in its own session, so the hook's ask reaches the owner.
- It records the lease and the engine (`ssh`) on the local run (`state.py bind`) **after every archive was sent**: a push that failed part way leaves the run unbound. A run that is bound to another lease, or that has no readable `plan.json`, is refused (exit 2) before anything is sent.

## `secrets`

- Reads the named variables from **this command's environment** (`--names A,B`, at most 50) or the names and values of **one file** (`--env-file FILE`, at most 500 names; the two options exclude each other) and writes them to `secrets.env` on the machine, over ssh standard input. FILE must be a plain file directly inside the project's `.deep-qa/env/`, with no link on the path and at most 256 KiB; its lines are `NAME=value` or `NAME='value'`, a blank line or a `#` line is skipped, a name twice is refused, and a refusal never quotes a line. The file is `pilot.env` of `pilot_env.py`, which is never committed and reaches a lease this way only. A value is never an argument, never printed, never in the ledger (which holds the names only).
- **Consent.** Without `--yes` it prints the names it would send and exits 3. `--yes` is the human's consent to put those values on a rented machine, and the PreToolUse hook asks before `remote.py secrets ... --yes` as it asks before `lease.py create --yes`. `push`, `pull` and `status` are infrastructure: the hook lets them through, and `remote.py` logs them itself.
- **No production secret reaches a lease.** A value with the shape of a live credential (`secrets_scrub.production_shaped`: a live Stripe key, a Telegram bot token, the table of vendor formats of the repository's scrub, a JWT, a private key) is refused, and so are this plugin's own credentials (`SCW_*`, `DEEP_QA_SSH_KEY`). The refusal names the variable, never the value. A value that `sandbox.py up --env-file` could not read back (it holds a single quote, a line break or a NUL character) is refused too, with exit 2 before anything is sent, so the `secrets.env` that `secrets` writes is always one that `up --env-file` accepts.
- **A name that changes how a command runs is refused** (compared without regard to case): `PATH`, `HOME`, `SHELL`, `IFS`, `ENV`, `BASH_ENV`, `PS4`, `PROMPT_COMMAND`, `SHELLOPTS`, `BASHOPTS`, `CDPATH`, `GLOBIGNORE`, `TMPDIR`, `NODE_OPTIONS`, `NODE_PATH`, `PERL5LIB`, `PERL5OPT`, `RUBYOPT`, `RUBYLIB`, `JAVA_TOOL_OPTIONS`, `_JAVA_OPTIONS`, and every name that starts with `LD_`, `DYLD_`, `PYTHON`, `GIT_`, `DOCKER_`, `SSH_`, `DEEP_QA_`, `SCW_` or `BASH_FUNC_`. Names an application uses (`NODE_ENV`, `DATABASE_URL`) pass.
- `exec --with-secrets` loads the file into that one command's environment. A command that reads the file itself takes its path instead: the word `{SECRETS}` in an `exec` argument is the absolute path of `secrets.env` (a path, never a value), and the command is not started (exit 98) when the file is missing. `sandbox.py up --env-file {SECRETS}` is the one that matters: the sandbox gives every `docker compose` command a fixed, allow-listed environment, so a value loaded by `--with-secrets` never reaches Compose, while `--env-file` puts the values into the environment of Compose only, never on a command line, in a note or in `env.json`, and hides them by value from what the sandbox relays.
- **Only generated or demo values go to a lease.** No production secret reaches a lease: that is the plan's rule, and the shape check above catches only the formats it knows. Use a demo account's password or a key made for this run.
- **The values loaded by `--with-secrets` are not scrubbed from `exec` output.** What `exec` hides are the secret values that the project's scope names (`${VAR}` of a role) in this machine's environment; a value that only `secrets.env` holds can appear in what a command prints, so a command that prints its environment must not be run with `--with-secrets`.

## `exec`

- Runs the command in `project/` with `DEEP_QA_PLUGIN` set to the remote plugin's path and standard input closed. The exit code is the command's own (255 is ssh's; 97 means the project folder is missing, 98 that `--with-secrets`, or a `{SECRETS}` word, found no `secrets.env`).
- **It takes an argument list.** Every word is quoted with `shlex.quote`; a raw string never reaches the remote shell, so `;`, `$(...)` and quotes in a word stay data. The word `{PLUGIN}`, anywhere in an argument, is replaced by the remote plugin's absolute path before the word is quoted (`{PLUGIN}/skills/deep-qa/scripts/state.py`). Type it as it is: a `$DEEP_QA_PLUGIN` typed here would be expanded by this machine's shell, not the remote one.
- **Everything it prints is untrusted.** Every line of the remote output, standard error included, passes `termtext.clean` (escape sequences, OSC 52 and OSC 8 links, controls and invisible characters become visible tokens) and has the scope's secret values hidden. A line is cleaned whole: one longer than 64 KiB is never printed in pieces (a value or an escape sequence could straddle the cut), it is read to its end and replaced by one marker line that names the stream and says how many bytes were dropped.
- The run's ledger on this machine gets one note: the command's name (not its arguments), the number of words, whether secrets were loaded and the exit code.
- **The hook reads `exec` as a launcher.** The PreToolUse hook judges the command after `--` as if it were typed here: a scanner or a scanner behind `env`, `timeout`, `sh -c`, a package runner or a container is denied, and `{PLUGIN}/skills/qa-guard/scripts/qa_guard.py ... run ... -- COMMAND` is the guard's own wrapper and stays allowed. Run every scanner on the machine through the guard there; `exec` does not make it safe to start one bare. A hand-written `ssh` to the lease's host is judged on its inner command, as before. The line the machine's login shell gets is `exec -- WORDS`, so no word of COMMAND is read as an option of `exec` (without the `--`, bash would run `nuclei` for `exec -c nuclei`); the hook reads past a leading `--`, `-c`, `-l`, `-cl`, `-lc` or `-a NAME` to the program all the same, and denies any other first word that starts with `-`. Note that the remote login shell must be bash (`prepare --purpose docker-host` fails unless it is; the setup scripts of a lease run with `bash`): `exec --` is not a form dash knows. A guard-wrapped `tg_http.py exec` or `tg_user.py exec` behind `exec --` is still denied, as before. The reading is of this machine's text only: the machine's own state (`.deep-qa` there) is judged by the guard that runs there.

## `pull`

- Fetches the run's folder from the machine's `.deep-qa` (the report, the SARIF and the evidence are inside it) into `.deep-qa/remote/<lease>` here, as `runs`, then the run id. That folder must not exist: a pulled run is never overwritten (exit 2).
- **What stays on the machine.** The derived folders of a run are left out of the archive at the source (`DERIVED_FOLDERS` in `remote.py`, today `node_modules`: `pw_project.py init` makes `web/project/node_modules` as a link to the provisioned `web-node` install, which is not a result and is never copied). The summary names them in `left_out` (paths below the run folder, at most 50, with `left_out_total`).
- **Safe unpacking.** The machine's answer is data. The archive is checked entry by entry before anything is written: no absolute path, no `..`, no control character in a name, no name twice, at most 50,000 entries, 256 MiB for one file and 2 GiB in all (each refused with exit 4). A link, a device, a fifo or any other entry that is not a plain file or folder is **skipped, never created**; the summary names each in `skipped` (`{"path", "kind"}`, at most 50, with `skipped_total`) and a warning on standard error says so. It is unpacked into a staging folder with new files only, mode 0600 for files and 0700 for folders whatever the archive says, and renamed into place when complete. Nothing is left behind on a refusal.
- **The ledger is verified** with the guard's own `ledger.verify`. A chain that does not verify, a missing ledger or an empty one writes `incomplete.json` beside the run (the reason, the entry count, the first bad entry) and exits 5: the run's findings are not to be trusted, and its files are kept as evidence.

## `status`

Prints the lease record (without its address), the machine's free and total disk (of `~/deep-qa-run` once it exists, of the home folder before the first push), and the count of containers labelled `deep-qa.run` and `deep-qa.tool` (`null` when Docker did not answer). Run it before and after a session; the machine is deleted with `lease.py delete` when the session ends.

## Exit codes

0 ok; 2 bad input or a lease that is refused; 3 `secrets` without `--yes`; 4 a refusal (a deleted or expired lease, an unsafe archive) or a failed remote step; 5 unreadable state or a ledger that does not verify. `exec` returns the remote command's code instead.

## Not covered

The script has been run against a fake ssh only (a local shell in a temporary home folder): the first run against a real leased machine is a live session. Docker on the machine is never reached from here, so a sandbox started there is reached by commands that also run there.
