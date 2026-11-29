#!/usr/bin/env bash
# tests/skill-reminder.test.sh: fixture test for the PostToolUse hook hooks/skill-reminder.sh. Superpowers skills that
# start implementation get the TDD choice by kind of work (no question), the review by size and risk through the
# code-reviewer agent, and the test boundaries in additionalContext; requesting-code-review gets only the review rule;
# finishing-a-development-branch gets the one whole run; every other skill, odd input and a missing jq: silence, exit 0.
# No network, writes nothing outside mktemp -d. Bash 3.2 / BSD userland.
# Run: bash tests/skill-reminder.test.sh. Mutant: REMINDER_HOOK=<copy of the hook> bash tests/skill-reminder.test.sh
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); printf '  ok  %s\n' "$1"; }
bad() { FAIL=$((FAIL + 1)); printf '  FAIL %s\n' "$1"; }
assert_contains() { case "$2" in *"$1"*) ok "$3" ;; *) bad "$3 - missing: $1" ;; esac; }
assert_absent()   { case "$2" in *"$1"*) bad "$3 - present: $1" ;; *) ok "$3" ;; esac; }

HOOK="${REMINDER_HOOK:-$ROOT/hooks/skill-reminder.sh}"
run() { printf '%s' "$1" | bash "$HOOK"; }
ctx() { run "{\"tool_name\":\"Skill\",\"tool_input\":{\"skill\":\"$1\"}}" | jq -r '.hookSpecificOutput.additionalContext // empty'; }

[ -x "$HOOK" ] && ok "the hook is executable" || bad "the hook is not executable (chmod +x)"

echo "skills that start implementation"
for s in writing-plans executing-plans subagent-driven-development test-driven-development systematic-debugging; do
  out="$(ctx "superpowers:$s")"
  assert_contains "Do not ask the user about TDD" "$out" "$s: TDD is chosen by kind of work, no question"
  assert_absent "AskUserQuestion" "$out" "$s: no menu about TDD"
  assert_contains "Testing: no TDD" "$out" "$s: the mode goes into the plan header"
  assert_contains "Testing: mixed" "$out" "$s: mixed mode"
  assert_contains "run only the tests of what changed" "$out" "$s: only the tests of the change"
  assert_contains "Work with no code in it" "$out" "$s: work with no code gets one check"
  assert_contains "change with nothing risky needs no brainstorming" "$out" "$s: a risky change is not quick"
  assert_contains "or risky work (money and payments, access rights and sign-in, database migrations, personal data, secrets, guard hooks), goes to subagent-driven-development with a review of every task" "$out" "$s: risky work gets a review of every task"
  assert_contains "takes its mode from the lists above" "$out" "$s: mixed - each task takes its own mode"
  assert_contains "No TDD: layout and any other code" "$out" "$s: settings are not on the no-TDD list"
  assert_contains "your own re-grade, either is enough" "$out" "$s: whose Critical grade counts"
  assert_contains "still open, or new, after that re-review" "$out" "$s: Critical after the re-review"
  assert_contains "up to 8 tasks" "$out" "$s: up to 8 tasks inline, one review"
  assert_contains "superpowers-ops:code-reviewer agent" "$out" "$s: the review runs as code-reviewer"
  assert_contains "never as general-purpose" "$out" "$s: never general-purpose"
  assert_contains "only after a Critical finding" "$out" "$s: re-review only after Critical"
  assert_contains "a project's own testing or review rule wins" "$out" "$s: the project's own rule wins"
done
out="$(run '{"tool_input":{"skill":"superpowers:writing-plans"}}')"
[ "$(printf '%s' "$out" | jq -r '.hookSpecificOutput.hookEventName')" = PostToolUse ] \
  && ok "valid hook JSON, event PostToolUse" || bad "valid hook JSON"

echo "review outside a plan"
out="$(ctx superpowers:requesting-code-review)"
assert_contains "superpowers-ops:code-reviewer agent" "$out" "requesting-code-review: the review runs as code-reviewer"
assert_contains "never as general-purpose" "$out" "requesting-code-review: never general-purpose"
assert_absent "about TDD" "$out" "requesting-code-review: nothing about TDD"

echo "end of the work"
out="$(ctx superpowers:finishing-a-development-branch)"
assert_contains "full test suite with no filter" "$out" "finishing: the one whole run"
assert_absent "about TDD" "$out" "finishing: nothing about the TDD choice"

echo "everything else is silent"
for input in '{"tool_input":{"skill":"superpowers:brainstorming"}}' '{"tool_input":{"skill":"remember"}}' '{}' 'not json'; do
  out="$(run "$input")"; rc=$?
  [ -z "$out" ] && [ "$rc" = 0 ] && ok "silence, exit 0: $input" || bad "silence, exit 0: $input (rc=$rc out=$out)"
done

echo "no jq: silence and exit 0"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin"; for c in bash env cat; do ln -s "$(command -v "$c")" "$T/bin/$c"; done
printf '%s' '{"tool_input":{"skill":"superpowers:writing-plans"}}' > "$T/in.json"   # from a file: without jq the hook exits without reading input
out="$(env -i PATH="$T/bin" bash "$HOOK" < "$T/in.json")"; rc=$?
[ -z "$out" ] && [ "$rc" = 0 ] && ok "no jq: silence, exit 0" || bad "no jq: silence, exit 0 (rc=$rc out=$out)"

printf '\nskill-reminder: passed %d, failed %d\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
