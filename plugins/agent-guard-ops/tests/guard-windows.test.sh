#!/usr/bin/env bash
# agent-guard-ops: the three hooks on a Windows host, where Claude Code runs them with Git Bash. Two things differ from
# Linux and macOS there:
#   - there is no system Python by a fixed path, and `python3` on PATH is often the Microsoft Store alias, which prints
#     an install hint and fails, while the real interpreter answers to `python`;
#   - Windows caps a whole command line at 32,767 characters ("Argument list too long", exit 126).
# A guard that cannot start its analysis asks about everything, so the user ends up approving every command blindly.
# Each hook is copied into the temp dir with its system-Python path pointed at a file that does not exist (as on
# Windows), shims on PATH play the Windows interpreters, and the guard must still decide: everyday work passes, a
# risky call asks. GUARD_HOOK (a mutant copy of one hook) replaces the hook of the same name.
# Run: bash tests/guard-windows.test.sh
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

REAL_PY="$(command -v python3)"
WIN="$T/win"
mkdir -p "$WIN/store" "$WIN/capped" "$WIN/hooks"

# The Microsoft Store alias: an install hint on stderr, exit 9009, nothing run.
cat > "$WIN/store/python3" <<'SHIM'
#!/bin/sh
echo "Python was not found; run without arguments to install from the Microsoft Store" >&2
exit 9009
SHIM
# A real Python behind the Windows cap on the length of a whole command line, under both names.
cat > "$WIN/capped/python" <<SHIM
#!/bin/sh
len=0
for a in "\$@"; do len=\$((len + \${#a} + 1)); done
if [ "\$len" -gt 32767 ]; then echo "\$0: Argument list too long" >&2; exit 126; fi
exec "$REAL_PY" "\$@"
SHIM
cp "$WIN/capped/python" "$WIN/capped/python3"
chmod +x "$WIN/store/python3" "$WIN/capped/python" "$WIN/capped/python3"

# The hooks as a Windows host runs them: the system-Python path leads nowhere.
for h in guard-bash.sh guard-files.sh guard-mcp.sh; do
  src="$PLUGIN/hooks/$h"
  case "${GUARD_HOOK:-}" in *"$h") src="$GUARD_HOOK" ;; esac
  if "$REAL_PY" - "$src" "$WIN/hooks/$h" "$WIN/none/python3" <<'PY'
import sys
src, dst, nowhere = sys.argv[1:4]
s = open(src, encoding="utf-8").read()
if "/usr/bin/python3" not in s:
    sys.exit(1)
open(dst, "w", encoding="utf-8").write(s.replace("/usr/bin/python3", nowhere))
PY
  then
    chmod +x "$WIN/hooks/$h"
  else
    echo "FAIL $h: no system-Python path to point away, so this suite cannot play a Windows host"
    note_fail "$h: no system-Python path"
  fi
done

payload_bash() {
  "$REAL_PY" -c 'import json, sys; print(json.dumps({"tool_name": "Bash", "cwd": sys.argv[1], "tool_input": {"command": sys.argv[2]}}))' "$P" "$(tok "$1")"
}
payload_file() {
  "$REAL_PY" -c 'import json, sys; print(json.dumps({"tool_name": sys.argv[1], "cwd": sys.argv[3], "tool_input": {"file_path": sys.argv[2]}}))' "$1" "$2" "$P"
}
payload_mcp() {
  "$REAL_PY" -c 'import json, sys; print(json.dumps({"tool_name": sys.argv[1], "tool_input": json.loads(sys.argv[2])}))' "$1" "$2"
}

# win_check <PATH of the scenario> <hook> <label> <payload> <want>
win_check() {
  local path="$1" hook="$2" label="$3" payload="$4" want="$5" out got rc
  EXTRA_ENV=(PATH="$path")
  out="$(printf '%s' "$payload" | run_hook "$WIN/hooks/$hook")"; rc=$?
  EXTRA_ENV=()
  got="$(printf '%s' "$out" | decision_of)"
  report "$label" "$want" "$got" "$rc" "output: $out"
}

scenario() {
  local path="$1"
  win_check "$path" guard-bash.sh  "Bash: everyday command"             "$(payload_bash 'ls -la')" allow
  win_check "$path" guard-bash.sh  "Bash: @RMRF@ ~/.claude"              "$(payload_bash '@RMRF@ ~/.claude')" ask
  win_check "$path" guard-files.sh "Write: a file of the project"        "$(payload_file Write "$P/notes.md")" allow
  win_check "$path" guard-files.sh "Edit: the project's settings"       "$(payload_file Edit "$P/.claude/settings.json")" ask
  win_check "$path" guard-mcp.sh   "MCP: a private repository"          "$(payload_mcp mcp__github__create_repository '{"name":"x","private":true}')" allow
  win_check "$path" guard-mcp.sh   "MCP: a repository not made private" "$(payload_mcp mcp__github__create_repository '{"name":"x"}')" ask
}

echo "=== python3 is the Microsoft Store alias, the real interpreter is python (behind the command-line cap)"
scenario "$WIN/store:$WIN/capped:$PATH"

echo "=== python3 is a real interpreter behind the Windows command-line cap"
scenario "$WIN/capped:$PATH"

finish guard-windows.test.sh
