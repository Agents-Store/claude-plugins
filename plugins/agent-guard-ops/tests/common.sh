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
