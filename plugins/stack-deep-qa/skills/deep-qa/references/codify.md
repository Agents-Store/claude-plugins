# Codify: regression tests on a branch of the project

`scripts/codify.py` turns the flows that passed in a run into the project's own regression tests. It is the
last step of a run and happens only with the human's consent: it needs `--yes`, and the agent passes `--yes`
only after the human answered the question below. Nothing is pushed, fetched or reset, the main worktree is
never touched, and `package.json` is never edited.

## What is copied where

| Source (in `.deep-qa/runs/<run>/`) | Destination (in the project) |
|---|---|
| `web/project/specs/<spec>` of every web flow with status `passed` | `<test dir>/deep-qa/specs/<spec>` |
| the helpers under `web/project/specs/` that a passed spec imports by a relative path, and the ones they import (at most 100) | `<test dir>/deep-qa/specs/` (same layout) |
| `web/project/deep-qa-fixture.ts` and `policy.ts`, once, when any spec is copied | `<test dir>/deep-qa/` |
| `api/flows/<name>.hurl` whose newest report says `success: true` | `tests/hurl/deep-qa/<name>.hurl` |
| `mobile/maestro/<n>/flows/<name>.yaml`, the copy the run kept, of every `android` or `ios` flow whose spec is `mobile/flows/<name>.yaml` and whose newest JUnit case passed (run `<n>`), and the subflows it runs | `.maestro/deep-qa/<name>.yaml` (subflows: the same path below `.maestro/deep-qa/`) |

- `<test dir>` is the `testDir` of the first of `playwright.config.ts`, `.js`, `.mjs`, `.cjs` in the project root,
  without a leading `./`. A missing file, no `testDir`, an absolute path or one with `..` gives `e2e`.
- The layout under `deep-qa/` is kept, so the `../deep-qa-fixture` import of a spec still resolves.
- The copied fixture has `export const REQUIRE_POLICY = false`: in the project's own CI the specs run without the
  run's browser policy. The run's copy keeps `true`.
- The newest Hurl report is the highest-numbered `api/hurl/<n>/report.json`. If that report cannot be read (a link,
  not JSON, too big) no older report decides for a flow it might have named: the flow is not copied, and `plan`
  counts it in `skipped`.
- A Maestro flow's name is the stem of its spec (`mobile/flows/<name>.yaml`); it is the name the JUnit report calls the flow by. The newest report is
  the highest-numbered `mobile/maestro/<n>/report.xml` that names the flow, and the flow is copied only when every case of that name in it passed: a failed,
  skipped or unknown case is never copied, whatever the flow's own `status` says. A report that is there but cannot be read (a link, a `<!DOCTYPE`,
  not XML) stops the search for older ones, as for Hurl; a run folder with no report names no flow and is passed over. Both count in `skipped`.
- What is copied is what ran. `maestro_cmd.py test` keeps a private copy of the flows it ran in `mobile/maestro/<n>/flows/`, next to the report. For a flow whose
  newest report passed it, `plan` reads that copy (and the subflows it runs) once, the way `maestro_cmd.py` does: regular files, no link on the way, at most
  256 KiB each, into a private folder; `maestro_cmd.check_flow` judges those bytes (the scope's app, the closed list of commands, no script, deep links only of the
  manifest in the app model); and those bytes are what is written to `.maestro/deep-qa/<name>.yaml`, `appId` header and all. `write` checks the bytes against
  the digest `plan` took. The flow file in `mobile/flows/` (and every subflow) must still be byte for byte the copy: if not, the flow is not copied and `refused` says
  "edited since its run" (run it again). A flow whose run kept no copy, or a copy that is a link or too big, or one that fails the check, is refused with its reason;
  the other flows still go. This needs the scope (the app's id) and the pinned `yq`, and only when a Maestro flow has passed. A Maestro flow adds no dev
  dependency, because Maestro is a tool of the project, not a package.
- An MCP server of the run (`runs/<run>/mcp/` with a complete `inventory/tools.json`) is generated, not copied (`scripts/mcp_codify.py`): for a **Python** server
  `tests/deep_qa/test_mcp_<name>.py`, for a **TypeScript** one `tests/deep-qa/mcp-<name>.test.ts`. The language is what `detect.py` finds for the server's name
  (`mcp-python`, `mcp-ts`; the only MCP framework of the project when no name matches). **Go, Rust and every other server** is `unsupported`: `plan` lists it under
  `mcp.unsupported` with the reason and writes nothing (run the Inspector against the real process and the conformance structure scenarios instead). The file holds
  (a) a `tools/list` snapshot, the SHA-256 of `{name, description, inputSchema}` of every tool, (b) a smoke call with plain arguments (placeholders by type: it fails when the SDK raises or
  there is no answer; an error result is an answer, and a tool that raises for a placeholder needs real arguments in `CALLS`) and one with a wrong-typed argument per tool, which must come back as an
  error (`isError`, or an exception of the SDK), and (c) one negative test per confirmed probe
  finding (command, argument and path injection, SSRF, resource limits, error leakage; `auth-boundary` and `dns-rebinding` need the HTTP deploy path and are not generated). A negative test
  builds its input at run time from fragments and **fails until the server is fixed**. **No generated test calls a tool that looks destructive** (`mcp_probe.looks_destructive`: a name that implies
  write, delete, exec, send, pay or admin, or a `destructiveHint`): such a tool stays in the listing snapshot, is named in `NOT_CALLED` and in the plan's `mcp.notes`, and a confirmed finding on one
  gets a note and no test. A parameter name of anything but letters, digits, `_`, `.` and `-` (at most 64) is the server's text and gets no test either: nothing the server wrote is put into a
  comment, a title or a statement of the file, only into JSON-escaped or `repr` literals. The server object is found by pattern (`NAME = FastMCP(...)`, `MCPServer(...)`;
  `export function createXServer`); when it is not exactly one the file holds `SERVER = ""` or a stub factory and skips or throws until it is set. The Python client is `mcp`'s
  `Client(server)` or `fastmcp`'s (the one the server's own module imports), in memory, under `pytest-asyncio`; the TypeScript one is `createMcpHandler` with a
  `StreamableHTTPClientTransport` whose `fetch` is the handler's, under vitest. Each file names the spec revision and era of the run and its dev dependencies, which `plan` prints with
  `dev_dependencies`: `mcp` 2.3.0 or `fastmcp` 4.2.9 and `pytest-asyncio` 1.5.0; `@modelcontextprotocol/client` 2.5.0, `@modelcontextprotocol/server` 2.5.0 and `vitest` 5.1.2 (read from the
  package indexes on 2026-12-14; the generated tests have been run against a stand-in SDK, not the real ones: UNVERIFIED until Task 19). `plan` writes the generated files to `runs/<run>/mcp/codify/`
  and `write` checks their digest like any source.
- The two dev dependencies the specs need are printed with the versions the plugin pinned: `@playwright/test` and
  `@axe-core/playwright`. Add them to the project's `package.json` yourself.

## Consent

Show the human `plan`, then ask once: "Create the local branch `deep-qa/<run>` with these N regression tests?" The
answer is yes or no for the whole list. Without `--yes`, `write` prints the plan, names the branch and the files and
exits 3, changing nothing.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/codify.py" plan --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/codify.py" write --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/codify.py" write --run "$RUN" --yes
```

## What `write --yes` checks, and in what order

Every check runs before the first git change; any failure exits 4 and names the file, never its content.

1. The project root is the top level of a git repository and `HEAD` exists.
2. The branch `deep-qa/<run>` and the folder `.deep-qa/codify/<run>` do not exist.
3. No destination is in `HEAD`, and no folder on the way to it is a file there: an existing file is never overwritten.
4. Every source is a regular file inside the run folder (no link on the way), at most 1 MiB, strict UTF-8, and holds
   no secret value: `${VAR}` and `{{name}}` references are fine, a literal next to one is not. The fixture and the
   policy module meet the same check as every other file.
5. The fixture holds `export const REQUIRE_POLICY = true` exactly once.

Then it runs `git worktree add -b deep-qa/<run> .deep-qa/codify/<run> HEAD`, copies the files, runs `git add` and
`git commit` there (your hooks and signing run as usual), and logs one `test.generated` ledger entry per codified
test file, each spec (`--surface web`), each Hurl file (`--surface api`), each Maestro flow (`--surface android` or `ios`) and each MCP test file (`--surface mcp`), with `detail`
`{path, branch}`; the helpers, the fixture, the policy module and the subflows get no entry. The report lists them under the generated tests. A failure after the worktree exists (a hook, no git identity, the ledger) exits 1 and leaves the
worktree and the branch for you to look at.

Exit codes: 0 done, 1 git or the ledger failed after the checks, 2 usage, 3 needs `--yes`, 4 refused or nothing
to codify, 5 unreadable state.

## Review, keep or drop

```bash
git -C ".deep-qa/codify/$RUN" log -1 --stat
git merge "deep-qa/$RUN"
git worktree remove ".deep-qa/codify/$RUN"
git branch -D "deep-qa/$RUN"
```

Look at the commit, then either merge the branch the way the project merges, or drop it: remove the worktree, then
delete the branch. Dropping it loses nothing but the copy; the run folder keeps the originals.
