# Shared helpers of the skillhub-ops tests. Sourced by the *.test.sh files.
# Everything lives in one mktemp -d directory that the trap removes; no network, no real registry.

set -u
exec </dev/null
T_HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$T_HERE/../../.." && pwd)"
SCRIPTS="${SKILLHUB_SCRIPTS:-$REPO_ROOT/plugins/skillhub-ops/scripts}"

T_PASS=0; T_FAIL=0
T_TMP="$(mktemp -d)"
# Every temporary folder of a script under test lands here, so a test can prove that nothing is left behind.
export TMPDIR="$T_TMP/tmp"; mkdir -p "$TMPDIR"
trap 't_cleanup' EXIT
t_cleanup() {
  [ -z "${T_AGENT_PID:-}" ] || kill "$T_AGENT_PID" 2>/dev/null   # an ssh-agent this test started, by its PID
  rm -rf "$T_TMP"
}

# Isolated environment: own HOME, own git config, fixed identity, a fake CLI.
export HOME="$T_TMP/home"; mkdir -p "$HOME"
export GIT_CONFIG_GLOBAL="$T_TMP/gitconfig" GIT_CONFIG_NOSYSTEM=1
git config --global init.defaultBranch main
git config --global protocol.file.allow always
export GIT_AUTHOR_NAME="Jane Doe" GIT_AUTHOR_EMAIL="jane@example.com"
export GIT_COMMITTER_NAME="Jane Doe" GIT_COMMITTER_EMAIL="jane@example.com"
export SKILLHUB_CONFIG="$T_TMP/skillhub.json"
export AGENTS_STORE_CLI="$T_HERE/fake-agents-store"
export FAKE_LOG="$T_TMP/cli.log"
unset AGENTS_STORE_REGISTRY AGENTS_STORE_TOKEN

# Real ssh-keygen, throw-away keys in the test's own folder: make_key NAME LABEL -> $KEYS/NAME and NAME.pub.
KEYS="$T_TMP/keys"; mkdir -p "$KEYS"
make_key() { ssh-keygen -q -t ed25519 -N '' -C "$2" -f "$KEYS/$1" </dev/null >/dev/null 2>&1; }
key_fpr() { ssh-keygen -l -f "$1" | awk '{print $2}'; }   # key_fpr KEY.pub -> SHA256:...
pub_line() { cut -d' ' -f1,2 "$1"; }                         # the public key without its comment
SIGN_KEY="$KEYS/library-signer"; make_key library-signer jane-laptop

ok() { T_PASS=$((T_PASS + 1)); printf 'ok   %s\n' "$1"; }
bad() { T_FAIL=$((T_FAIL + 1)); printf 'FAIL %s\n' "$1"; [ -z "${2:-}" ] || printf '     %s\n' "$2"; }
check() { # check NAME CONDITION-COMMAND...
  local name="$1"; shift
  if "$@" >/dev/null 2>&1; then ok "$name"; else bad "$name"; fi
}
assert_eq() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1" "expected '$2', got '$3'"; fi; }
assert_contains() { # name haystack needle
  case "$2" in *"$3"*) ok "$1" ;; *) bad "$1" "missing '$3' in: $(printf '%s' "$2" | head -c 400)" ;; esac
}
assert_not_contains() {
  case "$2" in *"$3"*) bad "$1" "unexpected '$3' in: $(printf '%s' "$2" | head -c 400)" ;; *) ok "$1" ;; esac
}
t_summary() {
  printf '\n%s: %d passed, %d failed\n' "$(basename "$0")" "$T_PASS" "$T_FAIL"
  [ "$T_FAIL" -eq 0 ]
}
# Run a command, keep stdout+stderr in $OUT and the status in $RC.
run() { RC=0; OUT="$("$@" 2>&1)" || RC=$?; }

# The one runnable line under the ROLLBACK header of a printed plan (the line right after the header).
rollback_line() { printf '%s\n' "$1" | awk '/^ROLLBACK$/ { getline; sub(/^  /, ""); print; exit }'; }
# Execute a printed ROLLBACK line in a subshell (it is a plain shell command line by contract).
run_rollback() { bash -c "$1"; }

# Run a command with the root of the file system read-only (only the test's own folder stays writable). A script under test
# that builds a path from an empty variable would write into "/" as root; here that fails with an error instead of leaving
# files behind. Same $RC / $OUT as run. Without the privilege to make a mount namespace the command runs as it is.
run_rootsafe() {
  RC=0
  if unshare -m true 2>/dev/null; then
    OUT="$(unshare -m bash -c 'd="$1"; shift
      mount --make-rprivate / && mount --bind / / && mount -o remount,ro,bind / \
        && mount --bind "$d" "$d" && mount -o remount,rw,bind "$d" || exit 99
      exec "$@"' _ "$T_TMP" "$@" 2>&1)" || RC=$?
  else
    OUT="$("$@" 2>&1)" || RC=$?
  fi
}
