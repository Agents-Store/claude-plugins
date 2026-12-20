# Pilots: running the plugin against a real project

A pilot runs the plugin on a real project of the owner's, on a leased Docker host, and brings back findings, a calibration record and an audit. This file is the protocol. The controller's session follows it; subagents do the long runs. A pilot is named by a label (P1 to P5) in every public file; the map from a label to a project stays outside git.

What a pilot produces stays in the pilot project's `.deep-qa/` on this machine (and on the lease until `pull`): findings, report, `calibration.json`, `compare.json`, the audit. None of it enters the plugin repository, a pull request or a public file. The plugin receives only generalised fixes, each with its own test and demo data (`example.com`, `Acme Corp`, `demo-shop`).

## The protocol

1. **A fresh clone.** Work from a fresh clone of the project at its default branch, never from a working copy that holds local changes. Never copy any `.env*` file of a local clone to a lease: `remote.py push` sends only `git archive HEAD`, and nothing from a clone's `.env*` is read by `pilot.py`.
2. **Scope draft, then the owner's menu, then confirm.** Draft the scope (`qa_guard.py scope draft`), show it to the owner as a menu and let them confirm it; the controller runs `scope confirm` in the main session, where the hook's ask reaches the owner. A production domain is `env: production` and has the class `observe` only: anything above needs an ownership proof and an explicit entry, and a pilot asks for neither. **The owner sets `lease_budget_eur` in the scope menu**: the draft writes 0, and 0 refuses every `lease.py create`.
3. **The remote session.** The controller prices the lease, asks the owner, creates it, prepares it as a Docker host and pushes the project and the plugin (`remote.py push --state`); the run and its confirmation are made on the lease through `remote.py exec` ([remote](remote.md), [leases](leases.md)). No subagent creates a lease. This machine opens no port.
4. **The environment.** The pilot's agent session writes a pilot-local Compose file and a seed under the pilot project's `.deep-qa/env/`, never in the plugin repository. The values come from `pilot_env.py`, which writes `.deep-qa/env/pilot.env` (mode 0600) and prints names only; it never reads or writes the project's own `.env` or `.env.*`. The seed runs through `remote.py exec` (or `sandbox.py seed`) after the stack is up. A third party's integration is switched off by its own dev switch (`pilot_env.py --set NAME=false`, switches only) or left without a key. A pilot is done when the environment step was attempted and its outcome recorded: if the stack could not be built, the pilot ends as "environment not built", with the reason and the parts that were reached.
5. **The surfaces.** The surfaces of the plan run on the local copy (web, API, MCP, CLI, Telegram without live Telegram, mobile where the lease carries it), each under the guard and the budgets of [modes](modes.md).
6. **Production: observe only.** A black-box pass of the production domain at the class `observe`: reads and public pages, no write, no scan.
7. **Compare.** Match the findings with the owner's own reports and notes, which the owner keeps in a folder of Markdown files. `compare` reads that folder and changes nothing in it.
8. **Calibrate.** Write the run's rate, backoff, stage-time and budget record.
9. **Audit.** Check the ledger and the scope.
10. **Pull, then delete.** After `pull`, read its summary: `left_out` and `skipped` say what did not come back. A failing `pull` is fixed and repeated **before** the delete. Delete is the controller's own step and comes last, after the audit. Run `lease.py sweep` once for each lease kind used (the default kind, and `--kind namespace-macos` for a Namespace Mac), and expect none of the run's machines.

The commands, in order of use (`$LEASE` and `$RUN` are the ids that `lease.py` and `state.py` print; on the lease the run id is the remote one):

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/pilot_env.py" --root "$PILOT" --compose "$PILOT/.deep-qa/env/compose.yml"
python3 "${CLAUDE_SKILL_DIR}/scripts/pilot_env.py" --root "$PILOT" --compose "$PILOT/.deep-qa/env/compose.yml" --force --set SEND_UPDATES=false
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease "$LEASE" -- python3 {PLUGIN}/skills/deep-qa/scripts/sandbox.py seed --run "$RUN" --service app -- ./seed.sh
python3 "${CLAUDE_SKILL_DIR}/scripts/pilot.py" --root "$PILOT" compare --findings "$PILOT/.deep-qa/runs/$RUN/findings.jsonl" --baseline "$BASELINE"
python3 "${CLAUDE_SKILL_DIR}/scripts/pilot.py" --root "$PILOT" calibrate --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/pilot.py" --root "$PILOT" audit --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease "$LEASE" -- python3 {PLUGIN}/skills/deep-qa/scripts/pilot.py audit --run "$REMOTE_RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" pull --lease "$LEASE" --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" delete --lease "$LEASE"
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" sweep
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" sweep --kind namespace-macos
```

## The tools

- **`pilot_env.py`** is its own script because it writes a file, and the guard's importer list works per file: `pilot.py` (audit, calibrate, compare) only reads and is listed there, `pilot_env.py` is not. It reads the variable names of the Compose file (the `${NAME}` and `$NAME` it interpolates, read as text only: `include`, `extends` and `env_file` are not followed) and of `.env.example` or `.env.sample`, and gives each a local value: a secret gets `secrets.token_urlsafe(32)`; a URL or host gets the name of the Compose service on the sandbox's network (a password inside the URL is the generated password of that service); a third party's key (a vendor's name in the variable's name, or `API_KEY`, `BOT_TOKEN`, `CLIENT_SECRET`) stays empty; anything else takes the example's default or the process environment's value. `--set NAME=VALUE` is for switches only: a NAME that holds a sensitive stem of the guard's masking table (token, secret, passw, key, auth, cookie, session) is refused. A default, a `--set` value or an environment value that has the shape of a live credential is refused (exit 4, the name and never the value) and nothing is written. It writes only `.deep-qa/env/pilot.env` of the pilot project (mode 0600, folder 0700): there is no `--out`, no link may stand on that path (`.deep-qa` itself included), an existing file is not replaced without `--force`, and `--force` replaces only that plain file, so the scope, an approval or a ledger cannot be reached.
- **`audit`** passes (exit 0) when the ledger verifies and no action above `observe` names a target whose `env` is `production`, `unknown` or missing, and when no such action lacks a target id. Otherwise it exits 5 with the sequence numbers of the offending entries and a reason name (`production-target`, `no-target`, `no-confirmation`, `unknown-target`, `scope-unavailable`, `no-ledger`) and never their text. The `env` of a target comes from the scope whose sha256 is in the run's `scope.confirmed` entry: the current `.deep-qa/scope.yml`, or a saved text given with `--scope`. When neither has that hash the audit cannot judge and exits 5. To audit a run that lives on a lease, run the same command there through `remote.py exec` (the form above, with the remote run id) and read its JSON; `pilot.py` has no transport of its own and starts no process.
- **`calibrate`** writes `calibration.json` in the run folder: per target the actions per second (from the `action.start` times, whole seconds), the `backoff` entries as the 429 count (the agent reported them), the `duration_s` of its actions per stage (a stage is a surface), and the budget of the run state. HTTP requests per second are not in the ledger and are not reported.
- **`compare`** reads the Markdown files below the baseline folder (headings and list items, nothing else) and the run's findings. An item matches a finding by the URL path, or by at least two shared lower-case words of four letters or more in the item and the finding's title and route. It lists the findings that match no item (new), those that match one (known) and the items that no finding matches (missed). It writes `compare.json` in the run folder and prints counts and item titles, never a baseline's text beyond one title per item.

## The release gates of the plan

The plugin enters the catalogue only when all of these hold (spec section 12):

- the confirmed findings have their evidence and a reproduction;
- the ledgers hold no action of the attack classes outside the scope (`audit` is clean for every pilot run);
- the generated regression tests pass without an LLM;
- iOS was verified live on a rented Mac (Namespace), amended by owner decision 4 of 2026-12-17 (no paid cloud device service);
- no rented machine is forgotten (`lease.py sweep` shows none for each kind used);
- the private adapter's own check is separate and does not hold the public release.

A pilot that finds a defect in the plugin fixes it in its own task only when the fix is smaller than a day; otherwise the defect goes to the ledger of the task and the pilot continues around it.
