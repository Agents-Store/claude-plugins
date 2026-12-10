# Shared helpers of the remote-browser-ops tests. Sourced by the *.test.sh files.
# docker and curl are stand-ins found through PATH; everything lives in one mktemp -d directory that the
# trap removes. No network, no containers.

set -u
exec </dev/null
T_HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$T_HERE/../../.." && pwd)"
SCRIPTS="${RBO_SCRIPTS:-$REPO_ROOT/plugins/remote-browser-ops/scripts}"
RBROWSER="$SCRIPTS/rbrowser"

T_PASS=0; T_FAIL=0
T_TMP="$(mktemp -d)"
trap 't_cleanup' EXIT
t_cleanup() { rm -rf "${T_TMP:?}"; }

export HOME="$T_TMP/home"; mkdir -p "$HOME"
export RBROWSER_STATE_DIR="$T_TMP/state"
export STUB_DIR="$T_TMP/stub"; mkdir -p "$STUB_DIR"
export RBROWSER_POLL_SLEEP=0
export PATH="$T_HERE/stub:$PATH"
US=$'\x1f'
CALLS="$STUB_DIR/calls.log"

ok() { T_PASS=$((T_PASS + 1)); printf 'ok   %s\n' "$1"; }
bad() { T_FAIL=$((T_FAIL + 1)); printf 'FAIL %s\n' "$1"; [ -z "${2:-}" ] || printf '     %s\n' "$2"; }
check() { local name="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$name"; else bad "$name"; fi; }
check_not() { local name="$1"; shift; if "$@" >/dev/null 2>&1; then bad "$name"; else ok "$name"; fi; }
assert_eq() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1" "expected '$2', got '$3'"; fi; }
assert_contains() { case "$2" in *"$3"*) ok "$1" ;; *) bad "$1" "missing '$3' in: $(printf '%s' "$2" | head -c 400)" ;; esac; }
assert_not_contains() { case "$2" in *"$3"*) bad "$1" "unexpected '$3' in: $(printf '%s' "$2" | head -c 400)" ;; *) ok "$1" ;; esac; }
t_summary() { printf '\n%s: %d passed, %d failed\n' "$(basename "$0")" "$T_PASS" "$T_FAIL"; [ "$T_FAIL" -eq 0 ]; }
# Run a command, keep stdout+stderr in $OUT and the status in $RC.
run() { RC=0; OUT="$("$@" 2>&1)" || RC=$?; }

# Forget everything the stand-ins saw and drop all fake containers and sessions.
reset_world() { rm -rf "${STUB_DIR:?}"/* "${RBROWSER_STATE_DIR:?}"; mkdir -p "$STUB_DIR/ct"; : >"$CALLS"; }

# Calls of one docker subcommand, one per line (arguments separated by the unit separator).
calls_of() { grep -F "docker${US}$1${US}" "$CALLS" || true; }
# Is the exact argument present in the line?
has_arg() { case "$1" in *"$US$2$US"*) return 0 ;; *) return 1 ;; esac; }
# The fake containers: how many exist, and their labels.
count_containers() { find "$STUB_DIR/ct" -type f 2>/dev/null | wc -l | tr -d ' '; }
# The first `run` call whose arguments include the given image text.
run_call_for() { calls_of run | grep -F -- "$1" | head -n 1 || true; }
# The id label of the only session directory.
session_id() { sed -n 's/^ID=//p' "$RBROWSER_STATE_DIR/$1/meta"; }
# Add a stand-in container with the given labels, as if another session or another program had made it.
add_fake_container() { # name label...
  local n=$(($(cat "$STUB_DIR/counter" 2>/dev/null || echo 0) + 1)) name="$1"; shift
  echo "$n" >"$STUB_DIR/counter"
  local id; id="$(printf 'f%063d' "$n")"
  { echo "name=$name"; echo "net="; for l in "$@"; do echo "label=$l"; done; } >"$STUB_DIR/ct/$id"
  echo "$id"
}
