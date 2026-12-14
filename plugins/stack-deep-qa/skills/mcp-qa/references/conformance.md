# The conformance suite

The official suite runs against the endpoint `up` wrote. One run uses one requirement set, which also fixes the wire: `--requirements 2026-07-28` is the stateless lifecycle,
`--requirements 2025-11-25` the stateful one. A server that speaks both is run twice. The command is the `conformance` command of `mcp_cmd.py`; it is an active scan, so the
guard asks for the class `active-scan`, and the suite's container has no network of its own: it joins the namespace of the target (or of the run's forwarder) and reaches nothing else.
Whether the suite makes any other outbound call, an update check for one, is UNVERIFIED; it cannot, because it has no route (the live task, Task 19, confirms).

`--scenario S` runs one scenario. Whether the runner accepts `--scenario` together with `--requirements` is UNVERIFIED; if it refuses, run without `--scenario`: every scenario
leaves its own result folder and the importer sorts them.

## Where the result is

The suite writes `results/server-<scenario>-<timestamp>/checks.json` in its working folder, which is `runs/<run>/mcp/conformance/<n>/` (read-write, a subfolder of the surface folder,
never the surface folder itself). The importer reads `checks.json` and nothing else: the suite's own `--output json` is not relied on (UNVERIFIED for the `server` command). Next to
the results, `invocation.json` says the requirement set, the era, the scenario and whether the server is bridged.

## What counts

`mcp_results.classify_check(scenario, check, bridged=...)` sorts every check:

| Result | Meaning |
|---|---|
| `pass` | the check's status is `SUCCESS`, `INFO` or `WARNING` |
| `fail` | a failed `wire-schema-valid` in any scenario, or a failed check of a structure scenario: `tools-list`, `resources-list`, `prompts-list`, `caching`, `dns-rebinding-protection` |
| `not_applicable` | a failure in a scenario bound to the suite's own reference server, or a `SKIPPED` check |
| `skipped_bridge` | elicitation, sampling and roots scenarios of a bridged server: `mcp-proxy` does not carry a request from the server to the client |
| `unknown` | a status the importer does not know (none, a boolean, an empty or a new word): never a pass, noted and not scored |
| `harness_error` | `wire-schema-harness-error` failed: the suite's own message was invalid, a failed run, never a finding against the server |

Why `not_applicable`: most scenarios call tools, resources and prompts by fixed names that only the suite's reference server has (`test_simple_text`, `test_image_content`, ...).
Against a server of its own they fail by construction: `tools-call-*`, `resources-read-*`, `resources-templates-read`, `prompts-get-*`, `input-required-*`, `tasks-*`,
`completion-complete`, `server-stateless`, `sep-2164-resource-not-found`, `server-sse-multiple-streams` and the header and schema scenarios. A scenario the table does not know is not scored
either: a false defect costs more than a missed one. The importer lists what it set aside, with the reason, as `set_aside`; the report says it.

A bridged stdio server is measured through `mcp-proxy`, which re-serializes the messages: a `wire-schema-valid` failure there is still a finding of the combination; whether the
proxy repairs an invalid message before the suite sees it is UNVERIFIED.

| Oracle | Check | Level | Severity |
|---|---|---|---|
| `wire-schema` | `wire-schema-valid` failed: a message of the server does not fit the schema of the spec | 1 | high |
| `protocol-violation` | any other failed check of a structure scenario | 1 | medium |

A run whose results say the protocol version is not supported (`-32022`, a failed `server/discover`) is an era mismatch: no candidate, a failed run with the other requirement set as
the hint.

```bash
RUN=<run id>
python3 skills/mcp-qa/scripts/mcp_results.py candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/mcp"
```
