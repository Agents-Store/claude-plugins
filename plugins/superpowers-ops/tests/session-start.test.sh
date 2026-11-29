#!/usr/bin/env bash
# tests/session-start.test.sh: test for the SessionStart hook hooks/session-start.sh. It prints valid JSON whose
# additionalContext is the summary (hooks/summary.md) and stays under the 10 000 character limit of additionalContext
# ("summary length"); the summary still carries the rules that matter; a missing jq or summary file: silence, exit 0.
# No network, writes nothing outside mktemp -d.
# Run: bash tests/session-start.test.sh. Mutant: SESSION_HOOK=<copy of the hook> bash tests/session-start.test.sh
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); printf '  ok  %s\n' "$1"; }
bad() { FAIL=$((FAIL + 1)); printf '  FAIL %s\n' "$1"; }

HOOK="${SESSION_HOOK:-$ROOT/hooks/session-start.sh}"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
run() { printf '%s' '{"hook_event_name":"SessionStart","source":"startup"}' | bash "$HOOK"; }

[ -x "$HOOK" ] && ok "the hook is executable" || bad "the hook is not executable (chmod +x)"

echo "summary length"
out="$(run)"; rc=$?
[ "$rc" = 0 ] && ok "exit 0" || bad "exit 0 (rc=$rc)"
printf '%s' "$out" | jq -e . >/dev/null 2>&1 && ok "valid JSON" || bad "valid JSON (out=$out)"
[ "$(printf '%s' "$out" | jq -r '.hookSpecificOutput.hookEventName' 2>/dev/null)" = SessionStart ] \
  && ok "event SessionStart" || bad "event SessionStart"
text="$(printf '%s' "$out" | jq -r '.hookSpecificOutput.additionalContext // empty' 2>/dev/null)"
n="${#text}"
[ "$n" -gt 500 ] && ok "additionalContext is not empty ($n characters)" || bad "additionalContext is not empty ($n characters)"
[ "$n" -lt 10000 ] && ok "additionalContext is under 10 000 characters ($n)" || bad "additionalContext is under 10 000 characters ($n)"

echo "the summary carries the rules"
for needle in "superpowers-ops:dev-process" "TDD by kind of work" "Reviews by size and risk" "superpowers-ops:code-reviewer" \
              "Re-review only after a Critical finding" "once, at the end of the whole work" "Quick lane" "Быстрая правка"; do
  case "$text" in *"$needle"*) ok "has: $needle" ;; *) bad "has: $needle" ;; esac
done

echo "no jq or no summary: silence and exit 0"
mkdir -p "$T/bin"; for c in bash env cat dirname; do ln -s "$(command -v "$c")" "$T/bin/$c"; done
out="$(env -i PATH="$T/bin" bash "$HOOK" </dev/null)"; rc=$?
[ -z "$out" ] && [ "$rc" = 0 ] && ok "no jq: silence, exit 0" || bad "no jq: silence, exit 0 (rc=$rc out=$out)"
mkdir -p "$T/copy"; cp "$HOOK" "$T/copy/session-start.sh"   # a copy next to no summary.md
out="$(bash "$T/copy/session-start.sh" </dev/null)"; rc=$?
[ -z "$out" ] && [ "$rc" = 0 ] && ok "no summary file: silence, exit 0" || bad "no summary file: silence, exit 0 (rc=$rc out=$out)"

printf '\nsession-start: passed %d, failed %d\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
