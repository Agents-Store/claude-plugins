#!/usr/bin/env bash
# agent-guard-ops: every hook still decides when the shell that runs it is bash 3.2, the /bin/bash of macOS.
# Claude Code starts a hook as `bash <hook>`, and on a Mac without a newer bash on PATH that is 3.2. Bash 3.2 reads a
# heredoc inside `$(…)` as shell text, so the Python of a hook captured with `$(cat <<'PYEOF' … )` was a syntax
# error there; bash exits 2 on it, which Claude Code takes as a BLOCK, and every Bash call of the session stopped.
# OLD_BASH picks the shell (default /bin/bash); where it is bash 4 or newer and OLD_BASH is not set, the suite has
# nothing to prove and says so. Run: bash tests/old-bash.test.sh   (or OLD_BASH=/path/to/bash-3.2 bash tests/…)
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

OLD="${OLD_BASH:-/bin/bash}"
major="$("$OLD" -c 'echo "${BASH_VERSINFO[0]}"' 2>/dev/null || echo none)"
if [ -z "${OLD_BASH:-}" ] && [ "$major" != 3 ]; then
  echo "old-bash.test.sh: skip — $OLD is bash $major, not 3.x (set OLD_BASH to a bash 3.2 to run it)"
  exit 0
fi
echo "=== the hooks under $OLD (bash $major)"

# check <hook> <label> <payload json> <want> — the hook run the way Claude Code runs it: `bash <hook>`
check() {
  local hook="$1" label="$2" payload="$3" want="$4" out got rc
  payload="$(tok "$payload")"
  out="$(cd "$P" && printf '%s' "$payload" | env HOME="$HOME_T" "$OLD" "$PLUGIN/hooks/$hook" 2>&1)"; rc=$?
  got="$(printf '%s' "$out" | decision_of)"
  report "$hook: $label" "$want" "$got" "$rc" "output: $out"
}

check guard-bash.sh  "crontab -r asks"     '{"tool_name":"Bash","tool_input":{"command":"crontab -r"}}' ask
check guard-bash.sh  "git status passes"   '{"tool_name":"Bash","tool_input":{"command":"git status"}}' allow
check guard-mcp.sh   "share_file asks"     '{"tool_name":"mcp__claude_ai_Google_Drive__share_file","tool_input":{}}' ask
check guard-mcp.sh   "a find passes"       '{"tool_name":"mcp__demo-cms__findPosts","tool_input":{}}' allow
check guard-files.sh "a system file asks"  '{"tool_name":"Write","tool_input":{"file_path":"@ETC@/example.conf"}}' ask
check guard-files.sh "a repo file passes"  "{\"tool_name\":\"Write\",\"tool_input\":{\"file_path\":\"$P/README.md\"}}" allow

finish old-bash.test.sh
