# Remote: running the plugin on a leased Docker host

A Docker host (`lease.py create --purpose docker-host`, see [leases](leases.md)) is a rented machine with Docker and nothing else open but ssh. The plugin never points this machine's `docker` at it: **no `DOCKER_HOST=ssh://`, no tunnel, no `ssh -L`, no port on this server**, and the refusal of a remote engine in `publish.py` stays. Instead the work runs ON the machine. `scripts/remote.py` copies the project and the plugin there, runs the plugin's own commands there over ssh, and fetches the run folder back. The guard, its ledger and the sandbox all run on the machine, so every port stays on its loopback.

Every ssh call is built by `lease.ssh_argv` and the copy by `lease.PUSH`: the lease's private known-hosts file, one key, no agent, no forward, the shared `sshopts` set. `remote.py` has no ssh options of its own.

## Commands

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" push --lease "$LEASE" --project "$PROJECT" --state
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease "$LEASE" -- python3 {PLUGIN}/skills/deep-qa/scripts/state.py new-run --mode standard --lease "$LEASE"
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease "$LEASE" -- python3 {PLUGIN}/skills/qa-guard/scripts/qa_guard.py --root . scope confirm --run "$REMOTE_RUN" --answer "$ANSWER"
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" secrets --lease "$LEASE" --names DEMO_ADMIN_PASSWORD,DEMO_USER_PASSWORD
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" secrets --lease "$LEASE" --names DEMO_ADMIN_PASSWORD,DEMO_USER_PASSWORD --yes
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease "$LEASE" --with-secrets -- python3 {PLUGIN}/skills/deep-qa/scripts/sandbox.py up --run "$REMOTE_RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" status --lease "$LEASE"
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" pull --lease "$LEASE" --run "$REMOTE_RUN"
```

Every subcommand takes `--lease ID` and refuses a lease that is not in this project's lease records (exit 2), is not a Docker host (exit 2), is deleted (exit 4) or is past its deadline (exit 4). Nothing is started for a lease that is refused.

## The layout on the machine

`~/deep-qa-run/<lease>/` under the login user:

| Path | What |
|---|---|
| `project/` | the project, as `git archive HEAD` made it |
| `plugin/` | the plugin, as `git archive HEAD` of its checkout made it |
| `secrets.env` | the values `secrets` wrote, mode 0600 |
| `project/.deep-qa/` | the guard's state on the machine: the run, its ledger and its confirmation are made there |

## `push`

- Sends `git archive HEAD` of the project and of the plugin through `tar | ssh`, and prints `{"lease", "project_sha", "plugin_sha", "bytes"}`. Both need a git work tree with a commit; the plugin is sent at the commit of its checkout.
- **Only what git archives leaves.** A project with a file that is neither tracked nor ignored is refused (exit 2) and nothing is sent: commit it or ignore it. A tracked file that differs from `HEAD` is not sent in its edited form; the commit is what runs.
- `.deep-qa/` never travels with the project. `--state` sends exactly `.deep-qa/scope.yml`, mode 0600, and nothing else from it: no `cache/`, `leases/`, `approvals/` or `runs/`. A second `push` replaces the project's files and keeps the runs already made on the machine.
- A push without the confirmed scope is safe by construction: the run and its confirmation are made ON the machine, so its guard asks for anything above `observe` until a human confirms there. The controller runs `state.py new-run` and `qa_guard.py scope confirm` through `exec`, in its own session, so the hook's ask reaches the owner.
- It records the lease and the engine (`ssh`) on the local run (`state.py bind`), and refuses a run that is bound to another lease.

## `secrets`

- Reads the named variables from **this command's environment** and writes them to `secrets.env` on the machine, over ssh standard input. A value is never an argument, never printed, never in the ledger (which holds the names only).
- **Consent.** Without `--yes` it prints the names it would send and exits 3. `--yes` is the human's consent to put those values on a rented machine.
- **No production secret reaches a lease.** A value with the shape of a live credential (`secrets_scrub.production_shaped`: a live Stripe key, a Telegram bot token, the table of vendor formats of the repository's scrub, a JWT, a private key) is refused, and so are this plugin's own credentials (`SCW_*`, `DEEP_QA_SSH_KEY`). The refusal names the variable, never the value.
- `exec --with-secrets` loads the file into that one command's environment.

## `exec`

- Runs the command in `project/` with `DEEP_QA_PLUGIN` set to the remote plugin's path and standard input closed. The exit code is the command's own (255 is ssh's; 97 means the project folder is missing, 98 that `--with-secrets` found no `secrets.env`).
- **It takes an argument list.** Every word is quoted with `shlex.quote`; a raw string never reaches the remote shell, so `;`, `$(...)` and quotes in a word stay data. The word `{PLUGIN}`, anywhere in an argument, is replaced by the remote plugin's absolute path before the word is quoted (`{PLUGIN}/skills/deep-qa/scripts/state.py`). Type it as it is: a `$DEEP_QA_PLUGIN` typed here would be expanded by this machine's shell, not the remote one.
- **Everything it prints is untrusted.** Every line of the remote output, standard error included, passes `termtext.clean` (escape sequences, OSC 52 and OSC 8 links, controls and invisible characters become visible tokens) and has the scope's secret values hidden.
- The run's ledger on this machine gets one note: the command's name (not its arguments), the number of words, whether secrets were loaded and the exit code.

## `pull`

- Fetches the run's folder from the machine's `.deep-qa` (the report, the SARIF and the evidence are inside it) into `.deep-qa/remote/<lease>` here, as `runs`, then the run id. That folder must not exist: a pulled run is never overwritten (exit 2).
- **Safe unpacking.** The machine's answer is data. The archive is checked entry by entry before anything is written: regular files and folders only (a link, device or fifo is refused, exit 4), no absolute path, no `..`, no control character in a name, no name twice, at most 50,000 entries, 256 MiB for one file and 2 GiB in all. It is unpacked into a staging folder with new files only, mode 0600 for files and 0700 for folders whatever the archive says, and renamed into place when complete. Nothing is left behind on a refusal.
- **The ledger is verified** with the guard's own `ledger.verify`. A chain that does not verify, a missing ledger or an empty one writes `incomplete.json` beside the run (the reason, the entry count, the first bad entry) and exits 5: the run's findings are not to be trusted, and its files are kept as evidence.

## `status`

Prints the lease record (without its address), the machine's free and total disk, and the count of containers labelled `deep-qa.run` and `deep-qa.tool` (`null` when Docker did not answer). Run it before and after a session; the machine is deleted with `lease.py delete` when the session ends.

## Exit codes

0 ok; 2 bad input or a lease that is refused; 3 `secrets` without `--yes`; 4 a refusal (a deleted or expired lease, an unsafe archive) or a failed remote step; 5 unreadable state or a ledger that does not verify. `exec` returns the remote command's code instead.

## Not covered

The script has been run against a fake ssh only (a local shell in a temporary home folder): the first run against a real leased machine is a live session. Docker on the machine is never reached from here, so a sandbox started there is reached by commands that also run there.
