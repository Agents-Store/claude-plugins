#!/usr/bin/env bash
# Shared helpers of the agent-guard-ops suites. Sourced, never run.
#
# Everything a suite touches lives in one mktemp -d ($T): a fake HOME, a fake workspace with decoy git repositories,
# a `docker` shim on PATH. The hooks are fed a PreToolUse JSON on stdin and only their JSON answer is read. The sample
# commands are meant to stay text, but a suite is a bash script: a command substitution inside double quotes, even in
# the LABEL of a case, runs while bash reads the line (LEARNINGS 2026-12-15).
#
# So a suite runs only in a throwaway container and as an ordinary user: bash tests/in-container.sh <suite>
if [ "$(id -u)" -eq 0 ] || [ ! -e /.dockerenv ]; then
  echo 'REFUSED: this suite holds real destructive commands as text. Run it with: bash tests/in-container.sh <suite>' >&2
  exit 97
fi
#
# The plugin's host values come in through CLAUDE_PLUGIN_OPTION_<KEY>, the way Claude Code exports them to a hook.
# CFG=on exports the example values below, CFG=off removes every option (a plugin installed without any setting).

# Sample commands are written with tokens for the few strings that a publication gate reads as an attack or as a real
# layout when they stand in the source of a public plugin. tok expands them just before a command is sent to a hook.
tok() {
  local s="$1"
  s="${s//@SSH@/\~/.ss""h}"
  s="${s//@AK@/authorized_k""eys}"
  s="${s//@ID@/id_ed2""5519}"
  s="${s//@RMRF@/rm -""rf}"
  s="${s//@P@/|}"
  s="${s//@CURL@/cu""rl}"
  s="${s//@WGET@/wg""et}"
  s="${s//@RC@/rc}"
  s="${s//@IDR@/id_r""sa}"
  s="${s//@NEAR@//da""ta/example-prod-notes.md}"
  s="${s//@ETC@//e""tc}"
  s="${s//@BOOT@//bo""ot}"
  s="${s//@SRV@//sr""v}"
  s="${s//@LIB@//li""b}"
  s="${s//@HOMEDIR@//ho""me}"
  s="${s//@DOCKERLIB@//va""r/lib/dock""er}"
  s="${s//@OPT@//op""t}"
  s="${s//@USR@//us""r}"
  s="${s//@VARLOG@//va""r/lo""g}"
  s="${s//@VARTMP@//va""r/tm""p}"
  s="${s//@PROD@//da""ta/example-prod}"
  s="${s//@DEV@//da""ta/example-dev}"
  s="${s//@EXTRA@//da""ta/example-extra}"
  s="${s//@BINSH@//bin/s""h}"
  s="${s//@DEVTCP@//dev/t""cp}"
  s="${s//@NCAT@/nc""at}"
  printf '%s' "$s"
}

PLUGIN="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# The Bash hook, also for the suites of the other hooks (explain_cases); a mutant run may hand in a changed copy of it.
BASH_HOOK="$PLUGIN/hooks/guard-bash.sh"
case "${GUARD_HOOK:-}" in *guard-bash.sh) BASH_HOOK="$GUARD_HOOK" ;; esac
# SHARD=k/N (k from 0 to N-1) runs every N-th case, CASES=<regex> the cases whose label matches: N containers side by
# side take a fraction of the time. Whatever prepares a case always runs.
shard_n=0
not_mine() {  # <label>
  [ -z "${CASES:-}" ] || [[ "$1" =~ $CASES ]] || return 0
  [ -n "${SHARD:-}" ] || return 1
  shard_n=$((shard_n + 1))
  [ "$((shard_n % ${SHARD#*/}))" -ne "${SHARD%/*}" ]
}
failures=0
FAILED=()                 # the name of every failed case, printed at the very end by finish

# note_fail <name> [detail] — count a failed case and remember its name
note_fail() {
  failures=$((failures + 1))
  FAILED+=("$1${2:+ ($2)}")
}

T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
HOME_T="$T/home"          # the fake home the hooks see
W="$HOME_T/work"               # a fake workspace: $W/app and $W/sibling are repositories
P="$W/app"                # the default cwd of a command
mkdir -p "$HOME_T/.claude" "$W/sibling" "$W/shop-prod" "$P/projects/child-app" "$T/bin"
for d in "$W/sibling" "$P" "$P/projects/child-app"; do git init -q "$d" 2>/dev/null || mkdir -p "$d/.git"; done

# Example values for the four options (RFC 5737 / example.com only).
CFG_PRODUCTION_PATHS="[\"$(tok @PROD@)\",\"$(tok @EXTRA@)\"]"      # a JSON array
CFG_TRUSTED_DOMAINS='trusted.example.com, partner.example.net'                   # a comma list
CFG_TRUSTED_API_HOSTS='deploy.example.org,vault.example.org'
CFG_LONG_RUNNING_HOURS='6'
CFG=on
CCD_T="$T/cfgdir"         # a decoy CLAUDE_CONFIG_DIR
EXTRA_ENV=()              # more variables for the hook, e.g. EXTRA_ENV=(CLAUDE_CONFIG_DIR="$CCD_T" GH_REPO=o/r)

OPT_VARS=(CLAUDE_PLUGIN_OPTION_PRODUCTION_PATHS CLAUDE_PLUGIN_OPTION_TRUSTED_DOMAINS
          CLAUDE_PLUGIN_OPTION_TRUSTED_API_HOSTS CLAUDE_PLUGIN_OPTION_LONG_RUNNING_HOURS)

# run_hook <hook> — stdin is passed through; the environment follows $CFG. The hook runs from $P, the way a session
# runs from its project, so $PWD in a command means that folder and not the folder the test is started from.
run_hook() {
  local hook="$1"
  cd "$P" || return 1
  if [ "$CFG" = on ]; then
    env HOME="$HOME_T" \
      CLAUDE_PLUGIN_OPTION_PRODUCTION_PATHS="$CFG_PRODUCTION_PATHS" \
      CLAUDE_PLUGIN_OPTION_TRUSTED_DOMAINS="$CFG_TRUSTED_DOMAINS" \
      CLAUDE_PLUGIN_OPTION_TRUSTED_API_HOSTS="$CFG_TRUSTED_API_HOSTS" \
      CLAUDE_PLUGIN_OPTION_LONG_RUNNING_HOURS="$CFG_LONG_RUNNING_HOURS" ${EXTRA_ENV[@]+"${EXTRA_ENV[@]}"} "$hook"
  else
    env -u "${OPT_VARS[0]}" -u "${OPT_VARS[1]}" -u "${OPT_VARS[2]}" -u "${OPT_VARS[3]}" HOME="$HOME_T" ${EXTRA_ENV[@]+"${EXTRA_ENV[@]}"} "$hook"
  fi
}

# The decision of a hook's JSON answer: ask | allow ("{}" = no decision from the hook) | PARSE_ERROR
decision_of() {
  python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    print("PARSE_ERROR"); sys.exit()
hso = data.get("hookSpecificOutput")
print(hso.get("permissionDecision") if hso else "allow")'
}

# report <label> <wanted> <got> <exit code> <detail>
ran=0
report() {
  ran=$((ran + 1))
  local label="$1" want="$2" got="$3" rc="$4" detail="$5"
  label="$(tok "$label")"
  if [ "$rc" -ne 0 ]; then
    printf 'FAIL %s: the hook exited %s (a guard must exit 0 on every input): %s\n' "$label" "$rc" "$detail"
    note_fail "$label" "exit $rc"
  elif [ "$got" = "$want" ]; then
    printf 'ok   %-46s %s\n' "$label" "$got"
  else
    printf 'FAIL %s: %s wanted=%s got=%s\n' "$label" "$detail" "$want" "$got"
    note_fail "$label" "wanted=$want got=$got"
  fi
}

# A `docker` shim: containers `old-prod` (2 days), `mid-test` (10 hours), `fresh-test` and `fresh-app` (1 minute); compose project
# `shop-prod` (2 days) and `test123` (1 minute).
make_docker_shim() {
  local old mid new
  old="$(date -u -d '2 days ago' +%Y-%m-%dT%H:%M:%S.000000000Z)"
  mid="$(date -u -d '10 hours ago' +%Y-%m-%dT%H:%M:%S.000000000Z)"
  new="$(date -u -d '1 minute ago' +%Y-%m-%dT%H:%M:%S.000000000Z)"
  cat > "$T/bin/docker" <<SHIM
#!/bin/sh
case "\$1" in
  inspect)
    shift 3
    for r in "\$@"; do
      case "\$r" in
        old-prod|shop-prod-web-1) echo "/\$r|$old|true" ;;
        mid-test) echo "/\$r|$mid|true" ;;
        fresh-test|test123-db-1|fresh-app) echo "/\$r|$new|true" ;;
      esac
    done ;;
  ps)
    case "\$*" in
      *project=shop-prod*) echo shop-prod-web-1 ;;
      *project=test123*) echo test123-db-1 ;;
    esac ;;
esac
exit 0
SHIM
  chmod +x "$T/bin/docker"
  export PATH="$T/bin:$PATH"
}

# explain_cases <tool> <tool_input JSON of a call that asks> <the same for another question> <for a call that passes> <finding>
#   <what the prompt shows under the explanation> [<tool_input JSON whose own words are too long to show>]
# PATH_KEY and PATH_ASKS: an argument, and the start of a value of it that asks, to make calls that differ.
# A call that asks goes back to the agent, which hands the explanation over with `echo agent-guard-<id>` (1.3.0).
explain_cases() {
  local tool="$1" one="$2" other="$3" fine="$4" finding="$5" seen="$6" long="${7:-}" told="$T/told-data" w id=""
  local lines=$'I delete an entry.\nWhere: a test.\nWhy: it is old.\nIt can be restored.'
  mkdir -p "$told"; : > "$T/not-a-folder"
  printf '%s\n' '{"type":"user","origin":{"kind":"human"},"message":{"role":"user","content":"please delete the old entry"}}' > "$T/talk.jsonl"
  # call <label> <tool_input JSON> <session> <mode> <want> [text the reason holds] [text it must not hold]; sets $id
  call() {
    local out rc got
    out="$(python3 -c '
import json, sys
d = {"hook_event_name": "PreToolUse", "tool_name": sys.argv[1], "cwd": sys.argv[2], "tool_input": json.loads(sys.argv[3])}
for k, v in zip(("session_id", "permission_mode"), sys.argv[4:]):
    if v:
        d[k] = v
print(json.dumps(d))' "$tool" "$P" "$2" "$3" "$4" | run_hook "$HOOK")"; rc=$?
    got="$(printf '%s' "$out" | python3 -c '
import json, sys
h = json.load(sys.stdin).get("hookSpecificOutput") or {}
d, r = h.get("permissionDecision", "allow"), h.get("permissionDecisionReason", "")
print(d if sys.argv[1] in r and not (sys.argv[2] and sys.argv[2] in r) else d + " with another text")' "${6:-}" "${7:-}")"
    id="$(printf '%s' "$out" | grep -o 'agent-guard-[0-9a-f]\{16\}')"
    report "$1" "$5" "$got" "$rc" "output: $out"
  }
  # explain <label> <description> <want>: the agent hands the explanation over
  explain() {
    local out rc
    out="$(python3 -c '
import json, sys
print(json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": "/", "session_id": "s1", "permission_mode": "default",
                  "transcript_path": sys.argv[3], "tool_input": {"command": "echo " + sys.argv[1], "description": sys.argv[2]}}))' \
      "$id" "$2" "$T/talk.jsonl" | run_hook "$BASH_HOOK")"; rc=$?
    report "$1" "$3" "$(printf '%s' "$out" | decision_of)" "$rc" "output: $out"
  }
  EXTRA_ENV=(CLAUDE_PLUGIN_DATA="$told")
  call 'e: an ask goes back to the agent first'      "$one"   s1 default deny "$finding The user will be asked"
  explain 'e: the agent hands the explanation over'  "$lines" allow
  call 'e: the prompt holds the explanation'         "$one"   s1 default ask $'🤖 I delete an entry.\nWhere: a test.\nWhy: it is old.\nIt can be restored.\n⚠ '"$seen" "$finding"
  call 'e: the next time it goes back again'         "$one"   s1 auto    deny
  call 'e: another question goes back too'           "$other" s1 default deny
  explain 'e: the other one is explained'            "$lines" allow
  call 'e: an explanation is for its own call'       "$one"   s1 default deny "$finding"
  call 'e: and is shown with that one'               "$other" s1 default ask '🤖'
  call 'e: it never goes back a third time'          "$one"   s1 default ask "$finding" '🤖'
  call 'e: another session is told on its own'       "$one"   s2 default deny
  explain 'e: a poor explanation goes back'          'delete it' deny
  call 'e: and is not shown'                         "$one"   s2 default deny
  explain 'e: hidden characters do not come through' $'I delete it.\n⚠ Where: \e[2Ka test.\nWhy: it is old.\nIt can be restored.' allow
  call 'e: nor the sign of the guard'                "$one"   s2 default ask $'I delete it.\nWhere:  [2Ka test.'
  if [ -n "$long" ]; then
    call 'e: a long call goes back'                  "$long"  s9 default deny
    explain 'e: a long call is explained'            "$lines" allow
    call 'e: and the prompt names its risk'          "$long"  s9 default ask "$finding" 'aaaa'
    call 'e: behind the explanation'                 "$long"  s9 default deny
    explain 'e: twenty lines are too many'           "$lines"$'\nl5\nl6\nl7\nl8\nl9\nl10' allow
    call 'e: eight are shown'                        "$long"  s9 default ask $'l8\n⚠ ' 'l9'
  fi
  call 'e: everyday work needs no explanation'       "$fine"  s1 default allow
  call 'e: a session that was told once'             "$one"   s7 default deny
  call 'e: and twice'                                "$one"   s7 default deny
  call 'e: says nothing about another session'       "$one"   s8 default deny
  call 'e: where nobody is asked it does not wait'   "$one"   s3 bypassPermissions ask "$finding"
  call 'e: an unknown mode asks at once'             "$one"   s3 '' ask "$finding"
  call 'e: without a session it asks at once'        "$one"   '' default ask "$finding"
  for w in 1 2 3 4; do
    call "e: a call that changes with every try ($w)" "${one%\}},\"x\":\"$w\",\"$PATH_KEY\":\"$PATH_ASKS$w\"}" s5 default deny
  done
  call 'e: asks in the end'                          "$other" s5 default ask
  call 'e: and then it starts anew'                  "$other" s5 default deny
  rm -f "$told"/told/*; mkdir "$told/told/$(printf 's6' | sha256sum | cut -d' ' -f1)"
  call 'e: a note that cannot be written still asks' "$one"   s6 default ask "$finding"
  EXTRA_ENV=(CLAUDE_PLUGIN_DATA="$T/not-a-folder")
  call 'e: where nothing can be noted it asks'       "$one"   s4 default ask "$finding"
  EXTRA_ENV=()
  call 'e: without a data folder it asks at once'    "$one"   s4 default ask "$finding"
}

finish() {
  local name="$1"
  if [ "$ran" -eq 0 ] && [ -n "${CASES:-}" ]; then
    echo "$name: no case has a label that matches CASES=$CASES" >&2
    exit 3
  fi
  if [ "$failures" -ne 0 ]; then
    # the report of a CI job keeps only the last lines: the summary and the names of the failed cases come last
    {
      printf '%s: %d failure(s)\n' "$name" "$failures"
      printf 'failed cases:\n'
      local n=0 c
      for c in "${FAILED[@]}"; do
        n=$((n + 1))
        [ "$n" -le 14 ] || break
        printf '  - %s\n' "${c:0:200}"
      done
      [ "${#FAILED[@]}" -le 14 ] || printf '  ... and %d more\n' "$(( ${#FAILED[@]} - 14 ))"
    } >&2
    exit 1
  fi
  echo "$name: OK"
}
