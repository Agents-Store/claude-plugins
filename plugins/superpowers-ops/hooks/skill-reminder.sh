#!/usr/bin/env bash
# PostToolUse hook on Skill: right after a superpowers skill that starts implementation loads, it repeats the rules of
# the skill superpowers-ops:dev-process next to the skill text: choose TDD by the kind of work without asking, review
# by size and risk with the code-reviewer agent, run only the tests of what changed, the whole run once at the end.
# requesting-code-review gets only the review rule. finishing-a-development-branch gets the one whole run.
# Every other skill: no output.
# Never blocks: without jq or with odd input it exits 0 silently.
# Test: tests/skill-reminder.test.sh.
# Source: code.claude.com/docs/en/hooks (PostToolUse -> hookSpecificOutput.additionalContext).
command -v jq >/dev/null 2>&1 || exit 0
skill="$(jq -r '.tool_input.skill // empty' 2>/dev/null)" || exit 0

head='Development process rules (plugin superpowers-ops, skill superpowers-ops:dev-process; a project'"'"'s own testing or review rule wins over them)'

review='Every review runs as the superpowers-ops:code-reviewer agent (model opus by its definition), never as general-purpose, even where a template says so; pass no model to any subagent. A re-review runs only after a Critical finding (Critical by the grade of the reviewer or by your own re-grade, either is enough), at most one per task and one after the final review; check every other fix yourself by its diff and test output. A Critical finding still open, or new, after that re-review: fix it yourself with a test that reproduces it; if it still fails, stop and ask the user.'

case "$skill" in
  superpowers:writing-plans|superpowers:executing-plans|superpowers:subagent-driven-development|superpowers:test-driven-development|superpowers:systematic-debugging) ;;
  superpowers:requesting-code-review)
    jq -n --arg h "$head" --arg r "$review" '{hookSpecificOutput: {hookEventName: "PostToolUse", additionalContext:
      ($h + ", they win over the skill: " + $r)}}'
    exit 0 ;;
  superpowers:finishing-a-development-branch)
    jq -n --arg h "$head" '{hookSpecificOutput: {hookEventName: "PostToolUse", additionalContext:
      ($h + ": this is the one whole test run of the work: run the project'"'"'s full test suite with no filter, plus the full suite of each package the work touched. On a failure re-run only the failing suites, then the whole run once more.")}}'
    exit 0 ;;
  *) exit 0 ;;
esac

jq -n --arg h "$head" --arg s "$skill" --arg r "$review" '{hookSpecificOutput: {hookEventName: "PostToolUse", additionalContext:
  ($h + " for " + $s + ", they win over the skill: "
   + "(1) Do not ask the user about TDD: choose by the kind of work and say it in one line with the reason (the user may change it; their own «with TDD» or «without TDD» wins). TDD: bug fixes, business logic, money and payments, access rights and sign-in, database migrations, personal data, secrets, guard hooks. No TDD: layout and any other code; its test comes after the code and must be able to fail. Write Testing: TDD, Testing: no TDD or Testing: mixed (then each task takes its mode from the lists above and names it) into the plan header; a mode already there stays. For work with no TDD do not load superpowers:test-driven-development; every implementer brief carries the Testing: line of its own task. Work with no code in it (a skill, a rule, a doc, a plugin, a setting) gets no test, only one check (skill dev-process, What gets a test). "
   + "(2) While working run only the tests of what changed: the tests of the changed code and of what calls it (a filter of the test runner, or the one test file); «the full suite» in a superpowers prompt means the suites of that task. A change to docs, comments or rule text needs no test run. "
   + "(3) The whole test run (the project'"'"'s full suite, no filter) happens once, when the work is done. "
   + "(4) A small, fully specified change with nothing risky needs no brainstorming or plan. Work of up to 8 tasks without risk runs inline with executing-plans and gets one review of the whole branch at the end. More than 8 tasks, or risky work (money and payments, access rights and sign-in, database migrations, personal data, secrets, guard hooks), goes to subagent-driven-development with a review of every task and of the whole branch. "
   + "(5) " + $r)}}'
