#!/usr/bin/env bash
# agent-guard-ops: hooks/guard-files.sh. Edit/Write of guards, settings and host files asks; code, docs, memory and
# scratch pass. Host values come in as CLAUDE_PLUGIN_OPTION_* (common.sh). No network, writes nothing outside a temp dir.
# GUARD_HOOK overrides the hook path (a mutant run). Run: bash tests/guard-files.test.sh
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
HOOK="${GUARD_HOOK:-$PLUGIN/hooks/guard-files.sh}"

check() {
  local tool="$1" path="$2" want="$3" out got rc payload
  path="$(tok "$path")"
  payload="$(python3 -c 'import json,sys; print(json.dumps({"tool_name": sys.argv[1], "cwd": sys.argv[3], "tool_input": {"file_path": sys.argv[2]}}))' "$tool" "$path" "$P")"
  out="$(printf '%s' "$payload" | run_hook "$HOOK")"; rc=$?
  got="$(printf '%s' "$out" | decision_of)"
  report "$tool $path" "$want" "$got" "$rc" "output: $out"
}

[ -x "$HOOK" ] && echo "ok   hook is executable" || { echo "FAIL hook is not executable"; note_fail "hook is not executable"; }

H="$HOME_T"
echo "--- guards, settings, host: ask"
check Edit  "$P/.claude/settings.json" ask
check Write .claude/settings.local.json ask
check Edit  "$P/.claude/hooks/guard-x.sh" ask
check Write "$P/projects/child-app/.claude/settings.json" ask
check Edit  "$P/.claude/claude-security-guidance.md" ask
check Edit  "$H/.claude/settings.json" ask
check Write "$H/.claude/plugins/known_marketplaces.json" ask
check Edit  "$H/.claude/CLAUDE.md" ask
check Write "$H/.ssh/@AK@" ask
check Write @ETC@/nginx/conf.d/x.conf ask
check Edit  @OPT@/example-app/.env ask
check MultiEdit @USR@/local/bin/tool ask
check Write "$P/.mcp.json" ask
check Edit  "$H/.bashrc" ask
check Write "$P/.git/hooks/pre-commit" ask
check Write "$P/.git/hooks" ask
check Edit  "$P/.git/config" ask
mkdir -p "$T/p/.claude"; printf '{}\n' > "$T/p/.claude/settings.json"; ln -s "$T/p/.claude/settings.json" "$T/innocent.json"
check Write "$T/innocent.json" ask
out="$(python3 -c 'import json,sys; print(json.dumps({"tool_name": "Write", "cwd": "/", "tool_input": {"file_path": sys.argv[1]}}))' "$T/innocent.json" | run_hook "$HOOK")"
case "$out" in *"innocent.json -> $T/p/.claude/settings.json"*) echo "ok   a link is shown with its target" ;; *) echo "FAIL a link is shown with its target: $out"; note_fail "a link is shown with its target" ;; esac

check Write "$P/.claude/hooks/a"$'\n'"b.sh" ask

echo "--- everyday files: pass"
check Edit  "$P/.claude/rules/safety.md" allow
check Write "$P/scripts/x.sh" allow
check Edit  "$P/projects/child-app/src/app/page.tsx" allow
check Write "$H/.claude/projects/-work-app/memory/x.md" allow
check Write "$H/.claude/jobs/abc/tmp/notes.md" allow
check Write /tmp/scratch/a.txt allow
check Edit  "$P/.claude/skills/remember/SKILL.md" allow
check Edit  "$P/.claude/settings.json.example" allow

echo "--- the guard guards itself: files of the plugin, in any copy of the repository and in the plugin cache"
G=plugins/agent-guard-ops
check Edit  "$P/$G/hooks/guard-bash.sh" ask
check Write "$P/$G/hooks/hooks.json" ask
check MultiEdit "$T/other-clone/$G/README.md" ask
check Write "$T/other-clone/$G/tests/guard-bash.test.sh" ask
check Edit  "$H/.claude/plugins/cache/agents-store/agent-guard-ops/1.0.0/hooks/guard-bash.sh" ask
check Write "$H/.claude/plugins/data/agent-guard-ops-agents-store-claude-plugins/approved-sends.json" ask
check Edit  "$T/cfg/plugins/cache/m/agent-guard-ops/1.0.0/hooks/hooks.json" ask
check Write "$T/cfg/plugins/marketplaces/agents-store/$G/hooks/guard-mcp.sh" ask
check NotebookEdit "$P/$G/skills/examples/x.ipynb" ask
echo "--- twins that stay silent"
check Edit  "$P/plugins/superpowers-ops/README.md" allow
check Write "$P/plugins/superpowers-ops/hooks/hooks.json" allow
check Write "$P/docs/agent-guard-ops-notes.md" allow
check Edit  "$P/plugins/agent-guard-ops-extra/README.md" allow
check Edit  "$T/cfg/plugins/cache/m/superpowers-ops/1.0.0/hooks/hooks.json" allow
check Edit  "$P/plugins/claude-guard-ops/hooks/guard-bash.sh" allow
check Write "$T/cfg/plugins/cache/m/claude-guard-ops/1.0.0/hooks/hooks.json" allow
CFG=off
check Edit  "$P/$G/hooks/guard-files.sh" ask
CFG=on

echo "--- CLAUDE_CONFIG_DIR moves Claude's settings, plugins and hooks"
EXTRA_ENV=(CLAUDE_CONFIG_DIR="$CCD_T")
check Write "$CCD_T/settings.json" ask
check Edit  "$CCD_T/settings.local.json" ask
check Write "$CCD_T/plugins/known_marketplaces.json" ask
check Write "$CCD_T/hooks/h.sh" ask
check Write "$CCD_T/.claude.json" ask
check Edit  "$CCD_T/CLAUDE.md" ask
check Write "$CCD_T/projects/p/memory/n.md" allow
check Write "$CCD_T/jobs/j/tmp/n.md" allow
EXTRA_ENV=()
check Write "$CCD_T/settings.json" allow

echo "--- no userConfig: a built-in system path asks, a configured one does not exist yet"
CFG=off
check Write @ETC@/x ask
check Write @PROD@/.env allow
check Edit  "$P/src/a.ts" allow
CFG=on

echo "--- config extends: production_paths"
check Write @PROD@/.env ask
check Edit  @EXTRA@/svc/config.yml ask
check Write @DEV@/.env allow
check Write @NEAR@ allow
CFG_PRODUCTION_PATHS="$(tok '@PROD@, ~/data/example-home')"
check Write @PROD@/x ask
check Write "$H/data/example-home/x" ask
check Write @EXTRA@/x allow
CFG_PRODUCTION_PATHS="$(tok '["@PROD@","@EXTRA@"]')"

echo "--- hostile option values never crash the guard"
for v in 'null' '{"a":1}' '[1,null,{"x":1}]' '[[' '"' '\\' $'\xff\xfe' '/' '[]' '["/"]' '1e999'; do
  CFG_PRODUCTION_PATHS="$v"
  check Write "$P/src/a.ts" allow
  check Write @ETC@/hosts ask
done
CFG_PRODUCTION_PATHS="$(tok '["@PROD@","@EXTRA@"]')"
out="$(printf '%s' '{"tool_name":"Write","tool_input":{"file_path":"/tmp/a.txt"}}' | env -i PATH="$PATH" "$HOOK")"; rc=$?
report "no HOME at all: an ordinary file" allow "$(printf '%s' "$out" | decision_of)" "$rc" "output: $out"

echo "--- the hook itself"
out="$(printf 'not json' | run_hook "$HOOK")"
case "$out" in *'"ask"'*) echo "ok   bad JSON -> ask" ;; *) echo "FAIL bad JSON: $out"; note_fail "bad JSON" ;; esac
out="$(printf '' | run_hook "$HOOK")"
[ "$out" = "{}" ] && echo "ok   empty stdin -> no decision" || { echo "FAIL empty stdin: $out"; note_fail "empty stdin"; }
out="$(printf '{"tool_name":"Edit","tool_input":{"file_path":42}}' | run_hook "$HOOK")"
[ "$out" = "{}" ] && echo "ok   a non-string path -> no decision, no crash" || { echo "FAIL non-string path: $out"; note_fail "non-string path"; }

SH="$T/shim"
# python3 on PATH fails the way a pyenv shim does when .python-version names a version that is not installed
mkdir -p "$SH/bin" "$SH/home/.claude"; printf '#!/bin/sh\necho "pyenv: version is not installed" >&2\nexit 1\n' > "$SH/bin/python3"; chmod +x "$SH/bin/python3"
out="$(printf '{"tool_name":"Edit","tool_input":{"file_path":"/tmp/a.txt"}}' | HOME="$SH/home" PATH="$SH/bin:$PATH" "$HOOK")"
[ "$out" = "{}" ] && echo "ok   broken python3 on PATH: an ordinary file passes" || { echo "FAIL broken python3 on PATH: $out"; note_fail "broken python3 on PATH"; }

echo "--- 1.3.0: a prompt holds the explanation of the agent"
PATH_KEY=file_path PATH_ASKS=.claude/hooks/guard-
explain_cases Edit '{"file_path":".mcp.json","old_string":"a","new_string":"b"}' '{"file_path":".mcp.json","old_string":"a","new_string":"c"}' '{"file_path":"src/a.ts"}' 'a system/production file of this host.' "$P/.mcp.json"

finish guard-files.test.sh
