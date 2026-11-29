#!/usr/bin/env bash
# UserPromptSubmit hook: a message that starts with «быстро» (or «швидко», any case, then a space, «:», «,», «.»,
# «!» or a dash) is the user choosing the quick lane, so the quick-lane rule of the skill superpowers-ops:dev-process
# is repeated next to it. Any other message: no output.
# Never blocks: without jq or with odd input it exits 0 silently.
# Test: tests/quick-prefix.test.sh.
# Source: code.claude.com/docs/en/hooks (UserPromptSubmit -> hookSpecificOutput.additionalContext).
command -v jq >/dev/null 2>&1 || exit 0

jq -c 'select((.prompt // "") | type == "string" and test("^\\s*(быстро|швидко)([\\s:,.!—–-]|$)"; "i"))
  | {hookSpecificOutput: {hookEventName: "UserPromptSubmit", additionalContext:
      ("The user started this message with «быстро»: the quick lane of the skill superpowers-ops:dev-process applies to it. "
       + "No brainstorming, no plan, no worktree, no tracker item, no subagent review. "
       + "First line «Быстрая правка: <что меняю>»; if the edit has code, do not ask about TDD: add «С TDD» or "
       + "«Без TDD» with the reason to that line, chosen by the kind of work (skill dev-process, TDD by kind of work); with «С TDD» the failing test comes first. "
       + "An edit of text or settings only gets one check, no test. "
       + "Run only the tests of what changed, commit by path, do not push, report in two lines: what changed and the commit. "
       + "If the request hits an exclusion of that rule (deploy or push to the main branch, env or secrets, guards, permissions "
       + "or settings, CI, migrations, writes to external systems, or anything risky: money and payments, access rights "
       + "and sign-in, personal data) or grows past two files or a design choice, "
       + "say so in one line and take the normal process.")}}' 2>/dev/null
exit 0
