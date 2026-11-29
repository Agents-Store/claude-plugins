#!/usr/bin/env bash
# tests/quick-prefix.test.sh: fixture test for the UserPromptSubmit hook hooks/quick-prefix.sh. A message that starts
# with «быстро» / «швидко» gets the quick-lane rule in additionalContext, with the TDD choice made without a question;
# «быстро» in the middle, similar words, odd input and a missing jq: silence, exit 0.
# No network, writes nothing outside mktemp -d.
# Run: bash tests/quick-prefix.test.sh. Mutant: QUICK_HOOK=<copy of the hook> bash tests/quick-prefix.test.sh
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); printf '  ok  %s\n' "$1"; }
bad() { FAIL=$((FAIL + 1)); printf '  FAIL %s\n' "$1"; }

HOOK="${QUICK_HOOK:-$ROOT/hooks/quick-prefix.sh}"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
prompt_json() { jq -cn --arg p "$1" '{hook_event_name: "UserPromptSubmit", prompt: $p}'; }
run() { printf '%s' "$1" | bash "$HOOK"; }
ctx() { run "$(prompt_json "$1")" | jq -r '.hookSpecificOutput.additionalContext // empty' 2>/dev/null; }

[ -x "$HOOK" ] && ok "the hook is executable" || bad "the hook is not executable (chmod +x)"

echo "a prefix chooses the quick lane"
for p in 'быстро: поправь опечатку в README' 'Быстро, добавь строку' 'БЫСТРО — переименуй ключ' '  быстро поменяй текст' \
         'швидко: виправ помилку' 'быстро'; do
  out="$(ctx "$p")"
  case "$out" in
    *AskUserQuestion*) bad "context has no TDD menu: $p (out=$out)" ;;
    *superpowers-ops:dev-process*"do not ask about TDD"*) ok "context has the rule and the TDD choice without a question: $p" ;;
    *) bad "context has the rule and the TDD choice without a question: $p (out=$out)" ;;
  esac
done
case "$(ctx 'быстро: x')" in *"text or settings only gets one check, no test"*) ok "an edit with no code: one check, no test" ;;
  *) bad "an edit with no code: one check, no test" ;; esac
case "$(ctx 'быстро: x')" in *"anything risky: money and payments, access rights and sign-in, personal data"*) ok "a risky edit is not quick" ;;
  *) bad "a risky edit is not quick" ;; esac
case "$(ctx 'быстро: x')" in *"with «С TDD» the failing test comes first"*) ok "with TDD the failing test comes first" ;;
  *) bad "with TDD the failing test comes first" ;; esac
out="$(run "$(prompt_json 'быстро: x')")"
[ "$(printf '%s' "$out" | jq -r '.hookSpecificOutput.hookEventName' 2>/dev/null)" = UserPromptSubmit ] \
  && ok "valid hook JSON, event UserPromptSubmit" || bad "valid hook JSON (out=$out)"

echo "no prefix: silence"
for input in "$(prompt_json 'сделай быстро правку')" "$(prompt_json 'быстрота реакции')" "$(prompt_json 'quick: fix')" \
             "$(prompt_json '')" '{"prompt":5}' '{}' 'not json'; do
  out="$(run "$input")"; rc=$?
  [ -z "$out" ] && [ "$rc" = 0 ] && ok "silence, exit 0: $input" || bad "silence, exit 0: $input (rc=$rc out=$out)"
done

echo "no jq: silence and exit 0"
mkdir -p "$T/bin"; for c in bash env cat; do ln -s "$(command -v "$c")" "$T/bin/$c"; done
prompt_json 'быстро: x' > "$T/in.json"   # from a file: the hook exits without reading input, a pipe would give SIGPIPE
out="$(env -i PATH="$T/bin" bash "$HOOK" < "$T/in.json")"; rc=$?
[ -z "$out" ] && [ "$rc" = 0 ] && ok "no jq: silence, exit 0" || bad "no jq: silence, exit 0 (rc=$rc out=$out)"

printf '\nquick-prefix: passed %d, failed %d\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
