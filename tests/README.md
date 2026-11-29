# Plugin tests — L1 "Contract" and L2 "Behavior"

Runner: `scripts/plugin_test.py`. It checks the text of every plugin against snapshots
of reality, with no model and no keys. The test data lives here, outside the plugins:
users do not get it when they install a plugin, and it does not reach the mirrors.

```
tests/plugins/<plugin-directory>/
  plugin-test.toml          # optional: exclusions and opt-ins
  snapshots/mcp/<server>.tools.json
  snapshots/cli/<tool>.json
  hooks/<case>.json
```

## Running

```bash
python3 scripts/plugin_test.py                          # all plugins, ci mode
python3 scripts/plugin_test.py --plugin <name>          # one plugin
python3 scripts/plugin_test.py --changed origin/main --strict   # as in a pull request
python3 scripts/plugin_test.py --check skill-snippets   # one check
python3 scripts/plugin_test.py --mode server --env-file <workspace>/.env   # with keys
python3 scripts/plugin_test.py --repo <workspace>/claude-plugins-private   # the private repo
python3 scripts/plugin_test.py --repo <workspace>/claude-plugins-private \
  --with-repo <workspace>/claude-public-plugins   # a dependency lives in another repository
python3 scripts/plugin_test.py --plugin <name> --verbose   # also print skipped / info
```

Exit codes: 0 clean, 1 there is a `fail`, 2 only `warn` / `infra`.

`--with-repo` is one more repository where plugins are looked up by name (references like `` `plugin:skill` ``,
names like `mcp__plugin_<p>_…`); the neighbouring repository of the workspace is found automatically. `--verbose` adds
`skipped` and `info` (snapshot writes) to the output; they do not affect the exit code.

## Statuses

All checks are blocking (`blocking`) except `skill-budget` (permanently) and `behavior` (until the owner
decides after L2 calibration): for those, `fail` is downgraded to `warn`.
For a blocking check, `fail` stays `fail`, and under `--strict` (how CI runs it)
its `warn` also becomes `fail`. `infra` is an environment failure (network, a server that did not start, no
toolchain, snapshot drift of an unpinned MCP server) — it never blocks: exit code 2.
The statuses are the `STATUS` constant in `scripts/plugin_test/model.py`; they change only by a commit.

## Checks

| ID | What it checks | Mode |
|---|---|---|
| `manifest` | `plugin-test.toml` parses: TOML syntax, known keys, types and values; an error is a finding with the file path, not a traceback | ci |
| `skill-links` | relative Markdown links lead to files of the plugin; `` `plugin:skill` `` points to an existing skill, command or agent | ci |
| `skill-snippets` | ```` ```json ````, ```` ```yaml ```` parse, ```` ```bash ```` passes `bash -n` (`<placeholder>` is replaced with a word) | ci |
| `skill-budget` | always-loaded tokens (`claude plugin details`) and a SKILL.md longer than 500 lines — a warning only | ci |
| `mcp-names` | every `mcp__plugin_<p>_<server>__<tool>` is in the `tools/list` snapshot | ci |
| `mcp-list` | a server from `.mcp.json` starts and its `tools/list` matches the snapshot | stdio with `start = "ci"` — ci; everything else — server |
| `hook-fixtures` | command hooks on fixtures: exit code and fields of the JSON reply | ci |
| `cli-flags` | subcommands and `--flags` in bash blocks are in the `--help` snapshot (opt-in) | ci |
| `api-paths` | the method and path of curl recipes are in the OpenAPI specification (opt-in) | ci |
| `unit` | the plugin's own tests from `[[unit]]` | ci |
| `eval-files` | `skills/<s>/evals/evals.json` and `triggers.json` in skill-creator format; a native case in `tests/plugins/<p>/evals/<case>/` has `graders/` | ci |
| `eval-coverage` | every skill that the model invokes has a `triggers.json` with ≥ 5 "should" and ≥ 5 "should not" entries | ci |

## `plugin-test.toml`

Values are dummy only (`dummy`, `https://example.com`) or `${VAR}`: the file is public.

```toml
[mcp.<server>]
start = "ci"            # ci | server (default) | never
env = { API_KEY = "dummy" }   # dummy values to start in CI
snapshot = "names"      # full (default) | names — only names and required:
                        # for self-hosted servers whose tools/list carries instance data

[cli.<tool>]
bin = "<tool>"          # default — the table name
version = "1.2.3"       # the version the snapshot was taken from
commands = ["login", "secrets set"]   # whose flags to snapshot

[[api]]
spec = "skills/<skill>/references/openapi.json"   # relative to the plugin directory
base_vars = { API = "/rest/api/3", API_ROOT = "" } # variable → path prefix

[[unit]]
name = "<plugin> unittest"
run = "python3 -m unittest discover -s tests"
cwd = "plugins/<plugin>"   # relative to the repository root; default — the plugin directory
needs = ["python3"]
timeout = 600

[budget]
always_on_tokens = 3000    # the skill-budget threshold; raise it only with a reason

[behavior]
threshold = 0.8            # the L2 case score threshold; default 0.8

[behavior.case."q-<skill>-<id>"]
threshold = 0.6            # a per-case threshold — only with a reason in a comment (calibration triage)

[skip]
# A targeted exclusion — a glob relative to the plugin directory; the reason goes in a comment.
"skill-snippets" = ["skills/legacy/SKILL.md"]   # vendored, changed only by a sync
```

## Snippets that must not be checked

A block whose last preceding non-empty line is `<!-- plugin-test: skip -->`
is skipped. Mark an example with comments or `...` as ```` ```jsonc ````,
and a session transcript as ```` ```console ````.

## Hook fixtures

```json
{
  "event": "PreToolUse",
  "matcher": "<exactly as in hooks.json; may be omitted if the event has a single entry>",
  "index": 0,
  "stdin": {"hook_event_name": "PreToolUse", "tool_name": "mcp__plugin_x_y__z", "tool_input": {}},
  "expect": {"exit": 0, "json": {"hookSpecificOutput.permissionDecision": "ask"},
             "stdout_contains": "…", "stdout_empty": true}
}
```

## Snapshots

A snapshot is a file in the repository; L1 in CI does not go to the network for it. To update:

```bash
python3 scripts/plugin_test.py --mode server --env-file <workspace>/.env \
  --plugin <name> --check mcp-list --check cli-flags --update-snapshots
./scripts/scrub-check.sh --no-lint tests/plugins/<name>
```

Values from the env file are replaced with `${NAME}` in the snapshot; scrub-check after writing is mandatory.

## The `[upstream]` section

Which product, and which version of it, the plugin tracks. It is read by the version check (`scripts/plugin_upstream.py`)
and by the `/plugin-creator:refresh` update (spec `docs/superpowers/specs/2026-11-13-plugin-refresh-design.md` in the workspace).

```toml
[upstream]
reviewed = 2026-11-20                 # date of the last full refresh — a TOML date without quotes
skip_paths = ["skills/n8n-*/*"]       # vendored paths: refresh does not edit them
[[upstream.source]]
kind = "npm"
id = "next"
pinned = "16.3.8"                     # the version the plugin was verified against
[[upstream.source]]
kind = "docs"
url = "https://nextjs.org/docs"
```

| `kind` | `id` | What is checked |
|---|---|---|
| `npm` | package | the latest version in the npm registry |
| `pypi` | package | the latest version on PyPI |
| `github-release` | `owner/repo` | the latest GitHub release and its notes (security, CVE, GHSA) |
| `github-tag` | `owner/repo` | the highest semver tag |
| `docker` | image | the highest semver tag on Docker Hub |
| `docs` | — (`url`) | not checked at night: quarterly rotation only |

MCP servers and CLIs are not listed here — `mcp-list` and `cli-flags` already check them. `pinned` and `reviewed` are written by
`/plugin-creator:refresh`; do not edit them by hand without a reason.

### Version check

```bash
python3 scripts/plugin_upstream.py queue --repo . --nightly-report <nightly L1 report .json> --out queue.json
```

No model and no keys: npm registry, PyPI, GitHub (through `gh api`), Docker Hub. The queue is the plugins that have a reason,
in priority order. Reasons: `security` (security, CVE or GHSA in the release notes), `major`, `minor` (and
an unrecognized version, `unparsed`), `mcp-drift` / `cli-drift` (from the nightly `mcp-list` / `cli-flags`), `quarterly`
(`reviewed` is older than 90 days), `never-reviewed` (no `reviewed`), `patch`. A prerelease is not a reason.
If the registry did not answer (or the `id` is wrong), the reason is `source-error`: the plugin is not queued because of it, exit code 0;
each such source is a line `<plugin>: источник <kind:id> не ответил` ("source <kind:id> did not answer"; the tool prints this text in Russian) in stderr (for the nightly service, in `<repo>.watch.log`).
A plugin whose skills are all under `skip_paths` is not checked.

## L2 cases

The source is files in skill-creator format next to the skill; they ship with the plugin, so an edit means a new version.

```
plugins/<p>/skills/<s>/evals/
  evals.json      # quality cases (skill-creator): {skill_name, evals: [{id, prompt, expected_output, files, expectations}]}
  triggers.json   # triggering: [{"query": "…", "should_trigger": true}, …]
tests/plugins/<p>/evals/<case>/   # rare: a native claude plugin eval case (prompt.md + graders/*.md)
```

- `evals.json`: `id` is a number or a string of Latin letters, digits and `_ . -`, unique; `prompt` is non-empty;
  the expectations are `expectations` (strings) **or** `assertions` (objects with `text`); without them the judge uses
  `expected_output`. A case with a non-empty `files` does not go to L2. Under `--strict` (CI) such a case is a `fail`: move the data into the prompt or make a native case.
- `triggers.json`: exactly the keys `query` and `should_trigger`; ≥ 5 `true` and ≥ 5 `false`, at most 20 in total;
  `false` means "almost, but not quite": a neighbouring skill, shared words, a task of a neighbouring plugin. A skill with
  `disable-model-invocation: true` needs no set, and `should_trigger: true` for it is an error.
  At least 2 of the `true` queries are in Russian (with Cyrillic); fewer gives a `warn` "запросов «должен» по-русски: N" (the tool prints this text in Russian; "N queries that should trigger are in Russian") (under `--strict`, a `fail`); a skill the model does not invoke gets no warning.
- The sets are written by `/plugin-creator:evals` (the `skill-creator` method).

### Running L2

L2 calls a model and spends the subscription, so it runs only explicitly and only on the server:

```bash
python3 scripts/plugin_test.py --plugin <name> --check behavior --mode server [--state-dir <dir>]
```

- It needs a `claude auth login` sign-in with a claude.ai subscription. `ANTHROPIC_API_KEY` never reaches the run.
- L2 measures skills, not agents: runs use a copy of the plugin without `agents/` (an agent in the sandbox takes the turn from Skill and spoils the answer), and its `plugin.json` has no `dependencies` either.
- Triggering: 1 run per query; a failure is rechecked with two more runs. A miss counts at 2 failures out of 3.
- Quality: 3 runs with the plugin and 3 without, so the delta is visible. The default threshold is 0.8; set your own in `[behavior]`.
- `--state-dir` keeps the history `l2-history.jsonl`. Without it there is no "regression" finding («регресс»).
- `--state-dir` also keeps `l2-usage.json` — the last snapshot of the subscription windows (5 hours and a week: usage, status, reset time); it is written after every call. If the snapshot is already above the stop threshold and the reset is still ahead (when the reset time is unknown, a snapshot younger than 5 hours holds for the 5-hour window and younger than a day for the week; a snapshot from the future, or with a reset further away than the window length, does not hold), the plugin does not start: `L2 не прогнан` ("L2 not run") and `L2 остановлен` ("L2 stopped"), and `claude` is not called. A broken or foreign file is ignored.
- Findings: a miss, below threshold and regression are `fail` (while `behavior` is advisory, they are `warn`). "Does not help" («не помогает»), "unstable" («нестабильно») and "L2 stopped" («L2 остановлен») are `info`. "L2 not run" («L2 не прогнан») and "L2 failure" («L2 сбой») (a limit, a window, a sign-in, a failed call, a run with an error) are `infra`. The error of a single run (API, network, 5xx) never becomes a verdict: such a run is not judged, and the case score is computed from the clean ones. The finding texts are printed by the tool in Russian; the Russian words in quotes above are the exact texts.
- At night L2 runs only with `PLUGIN_TEST_L2=1` (off by default), after L1: the carry-over, the changed plugins and the slice of the weekly rotation (`scripts/plugin_test_l2plan.py`). A new plugin does not start after 07:00 UTC (`PLUGIN_TEST_L2_UNTIL`); a call already running may finish 45 minutes later. It stops at the subscription limit.
- The subscription stop thresholds — 0.9 for the 5-hour window and 0.8 for the week — can be overridden in the runner environment for waves and manual runs: `PLUGIN_TEST_L2_FIVE_HOUR_STOP` and `PLUGIN_TEST_L2_SEVEN_DAY_STOP` (a number in (0, 1]; `1.0` means stop only at the real limit); the nightly run does not set them and lives on the defaults.
- A cheap rerun for wave triage and manual runs uses two runner environment variables: `PLUGIN_TEST_L2_SKILLS=<skill>[,<skill>…]` runs only the triggering and the quality of the named skills of the plugin (native cases in `tests/plugins/<p>/evals` do not run; a plugin that has none of them is not run — one line in stderr, and unknown names are named in stderr too); `PLUGIN_TEST_L2_QUICK=1` (only the value `1`) runs quality as a single run without the "without the plugin" arm — so there is no delta, no "does not help" and no "regression", the `L2_BELOW` threshold stays, and quality scores are not written to `l2-history.jsonl` (triggering is unchanged and is written as usual). The final calibration of a plugin and the nightly run set neither of them: full 3+3 runs, and the history is written. Do not pass the report of such a run to `plugin_test_l2plan.py record` or `plugin_test_issue.py`: it is incomplete but looks complete.
- Triage of failed quality cases uses `PLUGIN_TEST_L2_KEEP=<directory>` (waves and manual runs; the nightly run goes under `env -i` and does not set it): after each `claude plugin eval` call, before the traces are cleaned up, the model answers and the judge verdicts are copied to `<directory>/<plugin>/<case>.json` — one file per case, the runs as a list (case, tree, arm, run number, answer, whether the skill triggered, graders with pass/fail, the judge's votes and explanation, score, run error); a rerun overwrites the file, and the write is atomic. The judge in the CLI does not write a reason — only "judge votes: PASS FAIL PASS" and the text of the expectation itself, so you can see which expectation failed but not why. The environment, headers, credentials and tool calls are not copied; free text passes through `report.Redactor` and a filter for secret-like strings. The files do not reach findings, history, `l2-latest`, issues or stdout (stderr gets one line per plugin). **For triage only:** the files hold model answers — keep the directory outside the repository and delete it after the analysis; old case files are not deleted, so use a fresh directory for each triage round. It works together with `PLUGIN_TEST_L2_SKILLS` and `PLUGIN_TEST_L2_QUICK`.
- Live smoke test of the engine: `PLUGIN_TEST_L2_LIVE=1 python3 -m unittest scripts/tests/test_plugin_test_l2_live.py -v`.
