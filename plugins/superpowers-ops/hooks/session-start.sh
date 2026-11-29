#!/usr/bin/env bash
# SessionStart hook (startup|resume|clear|compact): puts hooks/summary.md, the short summary of the development
# process rules, into the session context as additionalContext (the limit is 10 000 characters).
# Never blocks: without jq or without the file it exits 0 silently.
# Test: tests/session-start.test.sh.
# Source: code.claude.com/docs/en/hooks (SessionStart -> hookSpecificOutput.additionalContext).
command -v jq >/dev/null 2>&1 || exit 0
SUMMARY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/summary.md"
[ -r "$SUMMARY" ] || exit 0
jq -cRs '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: .}}' < "$SUMMARY" 2>/dev/null
exit 0
