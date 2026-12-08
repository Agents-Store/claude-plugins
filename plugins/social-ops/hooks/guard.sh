#!/usr/bin/env bash
# Runs guard.py with the system Python first: a pyenv shim on PATH fails in a folder whose .python-version names a
# version that is not installed, and a hook that crashes lets the tool call through. When no Python can run the
# guard, it asks instead. GUARD_PYTHONS overrides the list (tests).
input="$(cat)"
for py in ${GUARD_PYTHONS:-/usr/bin/python3 python3}; do
  if out="$(printf '%s' "$input" | "$py" -B "$(dirname "$0")/guard.py" 2>/dev/null)" && [ -n "$out" ]; then
    printf '%s' "$out"
    exit 0
  fi
done
printf '%s' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask","permissionDecisionReason":"social-ops: the guard could not run (no working python3); check this call yourself."}}'
