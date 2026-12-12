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
| `mobile/flows/<name>.yaml` of every `android` or `ios` flow with that spec whose newest JUnit case passed, and the subflows it runs | `.maestro/deep-qa/<name>.yaml` (subflows: the same path below `.maestro/deep-qa/`) |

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
- Before a Maestro flow is copied, `maestro_cmd.check_flow` reads it again as `maestro_cmd.py check` would: the scope's app, the closed list of commands, no
  script, deep links only of the manifest in the app model. A flow that fails is not copied, and `plan` lists it in `refused` as `{flow, reason}`; the
  other flows still go. This needs the scope (the app's id) and the pinned `yq`, and is done only when a Maestro flow has passed. The file copied is the flow
  file as it is now, byte for byte, with its `appId` header; it adds no dev dependency, because Maestro is a tool of the project, not a package. A flow file
  edited after it ran is still the file that is checked and copied: run it again if it changed.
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
test file, each spec (`--surface web`), each Hurl file (`--surface api`) and each Maestro flow (`--surface android` or `ios`), with `detail`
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
