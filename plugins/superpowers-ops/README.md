# superpowers-ops

A development process on top of the `superpowers` plugin.
It answers the questions superpowers leaves to you: when TDD, how many reviews, which tests to run and when,
and how to make a small edit without the whole ceremony.

## What it gives

| Part | What it does |
|---|---|
| Skill `dev-process` | The full rules: TDD by kind of work, reviews by size and risk, what gets a test, which tests run when, the quick lane, which model a subagent runs on |
| Skill `quick` | `/superpowers-ops:quick <what to change>`: a small, fully specified edit without brainstorming, plan, tracker item or subagent review |
| Skill `examples` | Worked scenarios: a layout change, a bug fix, a risky change, a quick edit |
| Agent `code-reviewer` | The reviewer every review runs as: `superpowers-ops:code-reviewer`, model `opus` |
| Hook `SessionStart` | A short summary of the rules in the context of every session |
| Hook `PostToolUse` on `Skill` | Repeats the rules right after a superpowers skill that starts implementation loads |
| Hook `UserPromptSubmit` | A message that starts with «быстро» or «швидко» chooses the quick lane |

## The rules in five lines

1. TDD is chosen by the kind of work and said in one line, never asked.
2. Up to 8 tasks without risk: inline, one review of the whole branch at the end. More, or anything risky: a review
   of every task and of the whole branch.
3. A re-review only after a Critical finding; every other fix is checked by its diff and test output.
4. While working run only the tests of what changed; the whole run once, at the end.
5. A small, fully specified, non-risky edit takes the quick lane.

A project's own testing or review rule always wins over this plugin.

## Prerequisites

- The `superpowers` plugin from the `claude-plugins-official` marketplace. It is declared as a dependency, and this
  marketplace allows it in `allowCrossMarketplaceDependenciesOn`, so installing `superpowers-ops` installs it too.
  If the dependency is missing, install `superpowers@claude-plugins-official` first.
- `jq` for the hooks; without it they stay silent and never block.

## Install

Enable it in the project's `.claude/settings.json`:

```json
{
  "enabledPlugins": { "superpowers-ops@agents-store-claude-plugins": true }
}
```
