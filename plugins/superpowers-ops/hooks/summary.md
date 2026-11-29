# Development process (plugin superpowers-ops)

A project's own testing, review or process rule wins over this summary. Full rules: read the skill
`superpowers-ops:dev-process`.

## TDD by kind of work: do not ask, say it in one line with the reason

| Work | Mode |
|---|---|
| A bug fix, business logic, all risky work (below) | TDD |
| Layout, any other code (scripts, glue, integrations without business logic) | no TDD |
| No code (a skill, a command, a rule, a doc, a plugin to enable, a setting) | no test, one check |

- The user's own «with TDD» or «without TDD» wins over the table.
- Plan header: `Testing: TDD`, `Testing: no TDD` or `Testing: mixed` (then every task names its own mode).
- No TDD: do not load `superpowers:test-driven-development`. Code still gets a test after the change, one that can
  fail. Text and settings get one check, not a test.

## Reviews by size and risk

| Work | Runs | Review |
|---|---|---|
| A quick edit, never a risky one | directly | none: read your own diff |
| Up to 8 tasks, nothing risky | inline, `superpowers:executing-plans` | one, of the whole branch, at the end |
| More than 8 tasks, or anything risky | `superpowers:subagent-driven-development` | every task, and the whole branch at the end |

- Risky: money and payments, access rights and sign-in, database migrations, personal data, secrets, guard hooks.
  Risk wins over size.
- Every review runs as the agent `superpowers-ops:code-reviewer` (model `opus`), never as `general-purpose`. Pass no `model`
  to a subagent.
- Re-review only after a Critical finding (the reviewer's grade or your own re-grade), at most one per task and one
  after the final review. Check every other fix yourself by its diff and test output.
- A Critical finding still open after the re-review: fix it yourself with a test that reproduces it; if it still
  fails, stop and ask the user.

## Tests

- While working run only the tests of what changed (the suite of the code, of its callers, the one you added). A
  subagent brief says «no full run».
- The whole run happens once, at the end of the whole work, before the pull request or the push.
- A change to docs, comments or rule text needs only the suites that read those files, or none.

## Quick lane

- A small, fully specified, non-risky edit (one or two files, about a hundred lines, no design choice) skips
  brainstorming, plan, worktree, tracker item and subagent review.
- Not quick: a deploy or a push to the main branch, env or secrets, guards, permissions or settings, CI, migrations,
  a write to an external system, anything risky.
- First line «Быстрая правка: <что меняю>» or its equivalent in the user's language («Quick edit: …»), the TDD mode
  named without asking; commit by path, no push.
- A third file or a design choice appears: stop, say so in one line, take the normal process.
- The user picks it with `/superpowers-ops:quick` or a message starting «быстро:» or «швидко:».

## Models for subagents

Simple and mechanical work (implementation from a detailed plan, reading, running tests): `sonnet`. Judgement (review,
design, hard debugging): `opus`.

- Pass no `model` to a subagent. One without a model of its own runs on the session's model; to give every such agent
  `sonnet`, set `CLAUDE_CODE_SUBAGENT_MODEL=sonnet` in the settings `env`.
- A model in an agent's definition (`opus` of `code-reviewer`) still wins, while `CLAUDE_CODE_SUBAGENT_MODEL_FORCE`
  is unset. Do not set FORCE: it silently moves every review to the forced model.
- A project's own agent files: `model: sonnet` by default, `opus` for any agent that reviews or designs.
