#!/usr/bin/env bash
# Safety tests of rbrowser: what it asks Docker to do, never a real container. Each block is one property of the
# plugin's safety contract; the comment names it.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

SECRET_ENV_VALUE="sk-test-session-secret-0123456789"
export OPENAI_API_KEY="$SECRET_ENV_VALUE"   # a stand-in for the caller's environment: it must never reach a container

start() { run "$RBROWSER" start --password-only "$@"; }
sdir() { echo "$RBROWSER_STATE_DIR/$1"; }

# ---- 1. password: random, 20+ characters, 0600 file, --env-file, never on a command line, never printed unasked
reset_world
start --name alpha --url https://example.com
assert_eq "start exits 0" 0 "$RC"
ENVF="$(sdir alpha)/env"
check "env file exists" test -f "$ENVF"
assert_eq "env file mode is 600" 600 "$(stat -c %a "$ENVF")"
assert_eq "session directory mode is 700" 700 "$(stat -c %a "$(sdir alpha)")"
assert_eq "meta file mode is 600" 600 "$(stat -c %a "$(sdir alpha)/meta")"
PWF="$(sdir alpha)/pw"
check "password file exists" test -f "$PWF"
assert_eq "password file mode is 600" 600 "$(stat -c %a "$PWF")"
PW="$(cat "$PWF")"
check "password has 20 or more characters" test "${#PW}" -ge 20
check "password is letters and digits only" bash -c "[[ '$PW' =~ ^[A-Za-z0-9]+$ ]]"
BROWSER_RUN="$(run_call_for lscr.io/linuxserver/chromium)"
check "the browser gets its settings through --env-file" has_arg "$BROWSER_RUN" "$ENVF"
check_not "the password is not in the env file" grep -qF "$PW" "$ENVF"
check_not "the env file has no PASSWORD key" grep -q '^PASSWORD=' "$ENVF"
check "the env file points the image at the mounted password file" grep -qx 'FILE__PASSWORD=/tmp/rbo-password' "$ENVF"
check "the password file is mounted read-only into the browser" has_arg "$BROWSER_RUN" "$PWF:/tmp/rbo-password:ro"
check "the browser run uses the --env-file flag" has_arg "$BROWSER_RUN" "--env-file"
check_not "the password is in no argument of any docker or curl call" grep -qF "$PW" "$CALLS"
assert_not_contains "start does not print the password" "$OUT" "$PW"
run "$RBROWSER" link alpha
assert_not_contains "link does not print the password by default" "$OUT" "$PW"
assert_contains "link prints the screen address" "$OUT" "https://stub-demo-words-here.trycloudflare.com"
assert_contains "link prints the login" "$OUT" "signin"
assert_contains "link warns about sharing" "$OUT" "Share them only with that person"
run "$RBROWSER" link alpha --password
assert_contains "link --password prints it on request" "$OUT" "PASSWORD $PW"
reset_world
start --name beta
PW2="$(cat "$(sdir beta)/pw")"
check "two sessions get different passwords" test "$PW" != "$PW2"
check "the env file carries the debugging flag and the language" grep -q '^CHROME_CLI=--remote-debugging-port=9222 --user-data-dir=/config/cdp-profile --lang=en-US about:blank$' "$(sdir beta)/env"

# ---- 2. CDP is never published or tunnelled; the tunnel targets only the screen; no -p at all
reset_world
start --name gamma
ALL_RUNS="$(calls_of run)"
# every argument of every run call is looked at: -p..., --publish..., -P are all port publishing
published_args() { awk -F"$US" '{ for (i = 1; i <= NF; i++) if ($i ~ /^-p/ || $i ~ /^--publish/ || $i == "-P") print $i }' <<<"$1"; }
assert_eq "no run call has an argument that publishes a port" "" "$(published_args "$ALL_RUNS")"
check "the publish detector sees -p8080:80" bash -c "[ -n \"\$(awk -F'$US' '{ for (i = 1; i <= NF; i++) if (\$i ~ /^-p/ || \$i ~ /^--publish/ || \$i == \"-P\") print \$i }' <<<'docker${US}run${US}-p8080:80${US}x')\" ]"
TUNNEL_RUN="$(run_call_for cloudflare/cloudflared)"
check "the tunnel call exists" test -n "$TUNNEL_RUN"
check "the tunnel targets the screen address only" has_arg "$TUNNEL_RUN" "http://127.0.0.1:3000"
check_not "the tunnel call never mentions the debugging port" grep -qF 9222 <<<"$TUNNEL_RUN"
check "the tunnel shares the browser's network namespace" has_arg "$TUNNEL_RUN" "container:$(printf 'c%063d' 1)"
assert_eq "the tunnel call has exactly one --url" 1 "$(grep -o -- "${US}--url${US}" <<<"$TUNNEL_RUN" | wc -l | tr -d ' ')"
assert_eq "no container uses a network of its own" 0 "$(grep -c -E -- "${US}--network${US}(bridge|host|[^c][^${US}]*)${US}" <<<"$ALL_RUNS" || true)"
check_not "no container uses host networking" grep -qE -- "network=host|${US}host${US}" <<<"$ALL_RUNS"
check_not "the script calls no network create" grep -qF "${US}network${US}" "$CALLS"
check_not "the debugging port is never an argument of a host curl call" bash -c "grep \"^curl${US}\" \"$CALLS\" | grep -qF 9222"

# ---- 3. teardown only by the session label; nothing else is touched
reset_world
start --name delta
IDD="$(session_id delta)"
OTHER="$(add_fake_container "rbo-${IDD}-browser" "rbo.managed=1" "rbo.session=someone-else-aaaaaa" "rbo.owner=$(id -u)")"
UNRELATED="$(add_fake_container "plain-app" "com.example.app=1")"
NAMEKIN="$(add_fake_container "rbo-delta-browser" "unrelated=yes")"
assert_eq "three own containers exist" 3 "$(grep -c "rbo.session=${IDD}\$" "$STUB_DIR"/ct/* | grep -c ':1$')"
: >"$CALLS"
run "$RBROWSER" stop delta
assert_eq "stop exits 0" 0 "$RC"
assert_eq "own containers are gone" 0 "$(grep -l "rbo.session=${IDD}\$" "$STUB_DIR"/ct/* 2>/dev/null | wc -l | tr -d ' ')"
check "another session's container survives, even with a look-alike name" test -e "$STUB_DIR/ct/$OTHER"
check "an unrelated container survives" test -e "$STUB_DIR/ct/$UNRELATED"
check "a container with a look-alike name but no label survives" test -e "$STUB_DIR/ct/$NAMEKIN"
check "the session directory is deleted" test ! -e "$(sdir delta)"
check "teardown selects by the session label" grep -qF "${US}--filter${US}label=rbo.session=${IDD}${US}" "$CALLS"
check_not "teardown never filters by name" grep -qE "${US}(--filter${US}name=|name=)" "$CALLS"
RMCALL="$(calls_of rm)"
check "teardown removes with rm -f" has_arg "$RMCALL" "-f"
check_not "teardown never kills, prunes or stops by name" grep -qE "${US}(kill|prune|system|volume|stop|restart)${US}" "$CALLS"
check_not "the script contains no pkill, killall or prune" grep -qE '(^|[^a-z_-])(pkill|killall)( |$)|docker +(system|volume|image|container) +prune|[^_a-z]prune' "$RBROWSER"
assert_eq "the guard on the directory removal is in the script" 1 "$(grep -c 'rm -rf "${dir:?}"' "$RBROWSER")"

# the directory guard: a session whose directory lies outside the state root, or without an id, is not removed
reset_world
mkdir -p "$T_TMP/decoy"; : >"$T_TMP/decoy/keep.txt"
mkdir -p "$RBROWSER_STATE_DIR"; chmod 700 "$RBROWSER_STATE_DIR"
ln -s "$T_TMP/decoy" "$RBROWSER_STATE_DIR/linked"
printf 'ID=linked-abc123\nNAME=linked\n' >"$T_TMP/decoy/meta"
run "$RBROWSER" stop linked
check "a symlinked session leaves its target alone" test -e "$T_TMP/decoy/keep.txt"
mkdir -p "$RBROWSER_STATE_DIR/noid"; : >"$RBROWSER_STATE_DIR/noid/keep.txt"; printf 'NAME=noid\n' >"$RBROWSER_STATE_DIR/noid/meta"
run "$RBROWSER" stop noid
assert_eq "a session without an id is not stopped" 1 "$RC"
check "a session without an id keeps its directory" test -e "$RBROWSER_STATE_DIR/noid/keep.txt"
for badname in ../etc 'A' 'a b' '-x' '' 'a/b' "$(printf 'x%.0s' $(seq 1 40))"; do
  run "$RBROWSER" stop "$badname"
  assert_eq "stop refuses the name '$badname'" 1 "$RC"
  run "$RBROWSER" start --password-only --name "$badname"
  assert_eq "start refuses the name '$badname'" 1 "$RC"
done
check "nothing was created for the bad names" test "$(count_containers)" = 0

# ---- 4. the profile lives on tmpfs only
reset_world
start --name eps
BROWSER_RUN="$(run_call_for lscr.io/linuxserver/chromium)"
check "the profile directory is a tmpfs" has_arg "$BROWSER_RUN" "/config:rw,size=3g"
check "the tmpfs flag is --tmpfs" has_arg "$BROWSER_RUN" "--tmpfs"
assert_eq "the browser's only mount is the read-only password file" 1 "$(grep -oE "${US}(-v|--volume|--mount)(=|${US})" <<<"$BROWSER_RUN" | wc -l | tr -d ' ')"
check_not "the browser's configuration directory is no bind mount" grep -qE "/config:/|:/config" <<<"${BROWSER_RUN//\/config:rw,size=3g/}"
DRIVER_RUN="$(run_call_for node:)"
check "only the work directory is mounted into the driver" has_arg "$DRIVER_RUN" "$(sdir eps)/w:/w"
run "$RBROWSER" stop eps
check "nothing of the session is left on disk" test ! -e "$(sdir eps)"

# ---- 5. pinned image tags and a pinned playwright-core
reset_world
start --name zeta
for img in lscr.io/linuxserver/chromium cloudflare/cloudflared node; do
  call="$(run_call_for "$img:")"
  case "$call" in *"$US$img:"[0-9a-f.]*[0-9a-z]"$US"*) ok "$img is pinned to a version tag" ;; *) bad "$img is pinned to a version tag" "$call" ;; esac
done
check_not "no run call uses a latest tag" grep -qF ":latest${US}" <<<"$(calls_of run)"
check_not "the script itself has no :latest default" grep -qE 'IMAGE="\$\{[A-Z_]+:-[^}]*:latest' "$RBROWSER"
PKG="$SCRIPTS/driver/package.json"
check "playwright-core is pinned exactly" bash -c "jq -e '.dependencies[\"playwright-core\"] | test(\"^[0-9]+\\\\.[0-9]+\\\\.[0-9]+\$\")' '$PKG'"
assert_eq "the lock file holds the same version" "$(jq -r '.dependencies["playwright-core"]' "$PKG")" "$(jq -r '.packages["node_modules/playwright-core"].version' "$SCRIPTS/driver/package-lock.json")"
check "the lock file carries an integrity hash" bash -c "jq -e '.packages[\"node_modules/playwright-core\"].integrity | startswith(\"sha512-\")' '$SCRIPTS/driver/package-lock.json'"
check "the driver installs from the lock with scripts off" grep -q 'npm ci --ignore-scripts' "$RBROWSER"
reset_world
RBROWSER_BROWSER_IMAGE=lscr.io/linuxserver/chromium:latest run "$RBROWSER" start --password-only --name pinned
assert_eq "an unpinned image override is refused" 1 "$RC"
assert_eq "an unpinned image override creates nothing" 0 "$(count_containers)"
RBROWSER_DRIVER_IMAGE=node run "$RBROWSER" start --password-only --name pinned2
assert_eq "an image without a tag is refused" 1 "$RC"

# ---- 6. seccomp: not unconfined by default, opt-in only
reset_world
start --name eta
check_not "no seccomp=unconfined by default" grep -qF "seccomp=unconfined" "$CALLS"
check "no-new-privileges is on for the browser" has_arg "$(run_call_for lscr.io/linuxserver/chromium)" "no-new-privileges"
reset_world
start --name theta --seccomp-unconfined
check "--seccomp-unconfined adds it to the browser" has_arg "$(run_call_for lscr.io/linuxserver/chromium)" "seccomp=unconfined"
check_not "--seccomp-unconfined adds it to nothing else" grep -qF "seccomp=unconfined" <<<"$(run_call_for node:)$(run_call_for cloudflare/cloudflared)"

# ---- 7. --no-tunnel: no tunnel container, no link
reset_world
start --name iota --no-tunnel
START_OUT="$OUT"
assert_eq "--no-tunnel starts" 0 "$RC"
check_not "no tunnel image is run" grep -qF "cloudflare/cloudflared" <<<"$(calls_of run)"
assert_eq "two containers only" 2 "$(count_containers)"
run "$RBROWSER" link iota
assert_eq "link refuses a session without a tunnel" 1 "$RC"
assert_contains "link explains why" "$OUT" "no screen link"
assert_contains "start says nobody can sign in" "$START_OUT" "none (--no-tunnel)"
check_not "no probe of a screen address was made" grep -q "^curl${US}" "$CALLS"
run "$RBROWSER" status iota
assert_contains "status says no screen" "$OUT" "screen: none"

# ---- 8. every container carries the session label
reset_world
start --name kappa
IDK="$(session_id kappa)"
assert_eq "three run calls" 3 "$(calls_of run | wc -l | tr -d ' ')"
while IFS= read -r call; do
  check "run call carries the session label" has_arg "$call" "rbo.session=$IDK"
  check "run call carries the managed label" has_arg "$call" "rbo.managed=1"
  check "run call carries the owner label" has_arg "$call" "rbo.owner=$(id -u)"
done < <(calls_of run)
check "the id is the name plus a random suffix" bash -c "[[ '$IDK' =~ ^kappa-[0-9a-f]{6}\$ ]]"

# ---- 9. no session environment leaks into the containers
check_not "the caller's secret is on no command line" grep -qF "$SECRET_ENV_VALUE" "$CALLS"
check_not "no environment variable is forwarded by name only" grep -qE "${US}-e${US}[A-Za-z_]+${US}" "$CALLS"
DR="$(run_call_for node:)"
assert_eq "the driver gets only HOME and the npm cache" "HOME=/tmp npm_config_cache=/tmp/.npm" "$(grep -o -- "${US}-e${US}[^${US}]*" <<<"$DR" | sed "s/${US}-e${US}//" | tr '\n' ' ' | sed 's/ $//')"
check "the driver runs without capabilities" has_arg "$DR" "ALL"
check "the driver has a read-only root" has_arg "$DR" "--read-only"
check "the driver has a memory cap" has_arg "$DR" "512m"
check "the browser has a memory cap" has_arg "$(run_call_for lscr.io/linuxserver/chromium)" "4g"

# ---- 10. a failed start removes what it made
reset_world
STUB_CDP_RC=1 run "$RBROWSER" start --password-only --name lambda
assert_eq "start fails when the debugging port never opens" 1 "$RC"
assert_eq "no container is left" 0 "$(count_containers)"
check "no directory is left" test ! -e "$(sdir lambda)"
reset_world
STUB_NO_URL=1 run "$RBROWSER" start --password-only --name mu
assert_eq "start fails when the tunnel prints no address" 1 "$RC"
assert_eq "no container is left after a tunnel failure" 0 "$(count_containers)"
reset_world
STUB_NPM_RC=1 run "$RBROWSER" start --password-only --name nu
assert_eq "start fails when the driver cannot install" 1 "$RC"
assert_eq "no container is left after an install failure" 0 "$(count_containers)"

# ---- 11. the lock check: a screen that answers without a login is refused
reset_world
STUB_PROBE_CODE=200 run "$RBROWSER" start --password-only --name xi
assert_eq "start refuses a screen that answers 200 without a login" 1 "$RC"
assert_contains "the refusal is explained" "$OUT" "without a login"
assert_eq "the open screen is torn down" 0 "$(count_containers)"
# fail closed, step 1: the screen must prove its lock on the loopback BEFORE any tunnel container exists
for case_ in "noauth-200:STUB_LOCAL_NOAUTH=200" "noauth-000:STUB_LOCAL_NOAUTH=000" "auth-401:STUB_LOCAL_AUTH=401" "auth-000:STUB_LOCAL_AUTH=000"; do
  reset_world
  RC=0; OUT="$(env "${case_#*:}" "$RBROWSER" start --password-only --name pi 2>&1)" || RC=$?
  assert_eq "local lock check (${case_%%:*}) fails the start" 1 "$RC"
  assert_contains "local lock check (${case_%%:*}) says no tunnel was started" "$OUT" "no tunnel was started"
  assert_eq "local lock check (${case_%%:*}): no tunnel container was ever created" 0 "$(calls_of run | grep -c 'cloudflared' || true)"
  assert_eq "local lock check (${case_%%:*}): nothing is left" 0 "$(count_containers)"
done
# fail closed, step 2: a public address that never answers 401 takes the tunnel and the session down
for code in 000 404 502 530; do
  reset_world
  STUB_PROBE_CODE=$code run "$RBROWSER" start --password-only --name rho
  assert_eq "a public address stuck at $code fails the start" 1 "$RC"
  assert_contains "the $code failure says the tunnel was removed" "$OUT" "the tunnel and the session were removed"
  assert_eq "the tunnel container is gone after $code" 0 "$(count_containers)"
  check "the session directory is gone after $code" test ! -e "$(sdir rho)"
  check "the tunnel was removed through docker rm (by id)" bash -c "grep -qF \"docker${US}rm${US}-f${US}-v${US}\" \"$CALLS\""
done
# the local check passes the password to curl through stdin, never as an argument
reset_world
run "$RBROWSER" start --password-only --name sigma
assert_eq "a start with both checks passing succeeds" 0 "$RC"
check_not "the password is in no argument of the local lock check" bash -c "grep -F \"127.0.0.1:3000\" \"$CALLS\" | grep -qF \"$(cat "$(sdir sigma)/pw")\""
reset_world
STUB_PROBE_CODE=401 run "$RBROWSER" start --password-only --name omicron
assert_eq "a locked screen (401) passes" 0 "$RC"
run "$RBROWSER" status omicron
assert_contains "status reports the lock check" "$OUT" "lock check: OK"
STUB_PROBE_CODE=200 run "$RBROWSER" status omicron
assert_contains "status warns about an open screen" "$OUT" "WARNING the screen answered 200"
check_not "the probes carry no credentials" bash -c "grep \"^curl${US}\" \"$CALLS\" | grep -qE \"(--user|${US}-u${US}|netrc|Authorization)\""
check "the probes were made" grep -q "^curl${US}" "$CALLS"

# ---- 12. time limit: an expired session is stopped the next time rbrowser runs
reset_world
start --name pi --ttl 1
assert_contains "start tells about the time limit" "$OUT" "expires on its own after 1 h"
IDP="$(session_id pi)"
sed -i 's/^EXPIRES=.*/EXPIRES=1/' "$(sdir pi)/meta"
start --name rho
assert_contains "the next start reaps the expired session" "$OUT" "ran out of time"
check "the expired session's directory is gone" test ! -e "$(sdir pi)"
check_not "the expired session's containers are gone" grep -lq "rbo.session=${IDP}\$" "$STUB_DIR"/ct/*
check "the new session is untouched" test -d "$(sdir rho)"
start --name sigma --ttl 0
assert_contains "ttl 0 means no limit" "$(grep '^EXPIRES=' "$(sdir sigma)/meta")" "EXPIRES=0"

# ---- 13. stop --all-mine: all of mine, orphans included, nothing of anyone else
reset_world
start --name tau
start --name ups
ORPHAN="$(add_fake_container "orphan-b" "rbo.managed=1" "rbo.session=lost-ffffff" "rbo.owner=$(id -u)")"
THEIRS="$(add_fake_container "their-b" "rbo.managed=1" "rbo.session=other-user-aaaaaa" "rbo.owner=99999")"
PLAIN="$(add_fake_container "plain" "app=1")"
run "$RBROWSER" status
assert_contains "status lists sessions" "$OUT" "SESSION  tau"
assert_contains "status points out the orphan" "$OUT" "ORPHAN   containers labelled rbo.session=lost-ffffff"
assert_not_contains "status does not list other users' sessions" "$OUT" "other-user-aaaaaa"
run "$RBROWSER" stop --all-mine
assert_eq "stop --all-mine exits 0" 0 "$RC"
check "my sessions are gone" test ! -e "$(sdir tau)" -a ! -e "$(sdir ups)"
check "the orphan is removed" test ! -e "$STUB_DIR/ct/$ORPHAN"
check "another user's session survives" test -e "$STUB_DIR/ct/$THEIRS"
check "an unrelated container survives" test -e "$STUB_DIR/ct/$PLAIN"
check_not "--all-mine never uses a name filter or prune" grep -qE "${US}(prune|name=[^${US}]*)${US}" "$CALLS"

# ---- 14. start argument checks
reset_world
for badurl in 'javascript:alert(1)' 'file:///etc/passwd' 'https://example.com/a b' 'ftp://example.com' $'https://example.com/\nPASSWORD=x'; do
  run "$RBROWSER" start --password-only --name u1 --url "$badurl"
  assert_eq "start refuses the url $(printf '%q' "$badurl")" 1 "$RC"
done
run "$RBROWSER" start --password-only --name u2 --lang 'en; rm -rf /'
assert_eq "start refuses a bad language" 1 "$RC"
run "$RBROWSER" start --password-only --name u3 --tz 'Etc/UTC; x'
assert_eq "start refuses a bad time zone" 1 "$RC"
run "$RBROWSER" start --password-only --name u4 --ttl abc
assert_eq "start refuses a bad ttl" 1 "$RC"
run "$RBROWSER" start --password-only --bogus
assert_eq "start refuses an unknown option" 1 "$RC"
assert_eq "none of them created anything" 0 "$(count_containers)"
start --name dup
run "$RBROWSER" start --password-only --name dup
assert_eq "a second session with the same name is refused" 1 "$RC"
assert_eq "the first session is untouched by the refused duplicate" 3 "$(count_containers)"
start --name lang1 --lang ru --url https://example.com/path?a=1
check "the language and the start address reach the browser flags" grep -q '^CHROME_CLI=.*--lang=ru https://example.com/path?a=1$' "$(sdir lang1)/env"

# ---- 15. drive forwards only what it should
reset_world
start --name drv
: >"$CALLS"
RB_N=500 RB_TAB=console ANTHROPIC_API_KEY=zzz-secret-zzz run "$RBROWSER" drive drv tabs
assert_eq "drive exits 0" 0 "$RC"
assert_contains "drive prints the driver's answer" "$OUT" "OK stub"
EXEC="$(calls_of exec)"
check "RB_N is forwarded" has_arg "$EXEC" "RB_N=500"
check "RB_TAB is forwarded" has_arg "$EXEC" "RB_TAB=console"
check "the host work dir is passed for screenshots" has_arg "$EXEC" "RB_HOST_W=$(sdir drv)/w"
check_not "other variables are not forwarded" grep -qE "zzz-secret|ANTHROPIC" "$CALLS"
check_not "no stdin for an ordinary command" has_arg "$EXEC" "-i"
: >"$CALLS"
run "$RBROWSER" drive drv run -
check "stdin is attached only for run -" has_arg "$(calls_of exec)" "-i"
: >"$CALLS"
run "$RBROWSER" drive drv --tab example click Save
check "the command and its arguments reach the driver" has_arg "$(calls_of exec)" "Save"
run "$RBROWSER" drive nope tabs
assert_eq "drive on a missing session fails" 1 "$RC"
run "$RBROWSER" drive drv
assert_eq "drive without a command fails" 1 "$RC"
run "$RBROWSER" path drv
assert_eq "path prints the work directory" "$(sdir drv)/w" "$OUT"
check "the driver files are in the work directory" test -f "$(sdir drv)/w/drive.mjs" -a -f "$(sdir drv)/w/lib.mjs" -a -f "$(sdir drv)/w/package-lock.json"

# ---- 16. the screen's hardening reaches the browser: no command channel, no sudo, uploads only
reset_world
start --name hard
HENV="$(sdir hard)/env"
for v in HARDEN_DESKTOP=true DISABLE_SUDO=true DISABLE_TERMINALS=true DISABLE_OPEN_TOOLS=true SELKIES_COMMAND_ENABLED=false \
         SELKIES_FILE_TRANSFERS=upload SELKIES_ENABLE_SHARING=false CUSTOM_USER=signin FILE__PASSWORD=/tmp/rbo-password; do
  check "the env file sets $v" grep -qx "$v" "$HENV"
done
check_not "downloads to the person's machine are not enabled" grep -qE '^SELKIES_FILE_TRANSFERS=.*download' "$HENV"
# exactly the expected keys: nothing from the caller's environment and nothing unreviewed
EXPECTED_KEYS="CHROME_CLI CUSTOM_USER DISABLE_OPEN_TOOLS DISABLE_SUDO DISABLE_TERMINALS FILE__PASSWORD HARDEN_DESKTOP PGID PUID SELKIES_COMMAND_ENABLED SELKIES_ENABLE_SHARING SELKIES_FILE_TRANSFERS SELKIES_UI_SIDEBAR_SHOW_FILES TITLE TZ"
assert_eq "the env file holds exactly the expected keys" "$EXPECTED_KEYS" "$(cut -d= -f1 "$HENV" | sort | tr '\n' ' ' | sed 's/ $//')"
check_not "the caller's secret is not in the env file" grep -qF "$SECRET_ENV_VALUE" "$HENV"
check_not "the caller's secret is in no file of the session" grep -rqF "$SECRET_ENV_VALUE" "$(sdir hard)"
check_not "the password is in no env line" grep -qF "$(cat "$(sdir hard)/pw")" "$HENV"

# ---- 17. the time limit is enforced by every command, and an expired session is not driven
for cmd in "status" "path live" "link live" "stop live2" "start fresh"; do
  reset_world
  start --name old --ttl 1; start --name live; start --name live2
  sed -i 's/^EXPIRES=.*/EXPIRES=1/' "$(sdir old)/meta"
  # shellcheck disable=SC2086
  run "$RBROWSER" $cmd
  check "'$cmd' reaps the expired session (directory)" test ! -e "$(sdir old)"
  assert_eq "'$cmd' reaps the expired session (containers)" 0 "$(grep -l "rbo.session=old-" "$STUB_DIR"/ct/* 2>/dev/null | wc -l | tr -d ' ')"
  check "'$cmd' leaves the other sessions alone" test -d "$(sdir live)"
done
reset_world
start --name old --ttl 1; start --name live
sed -i 's/^EXPIRES=.*/EXPIRES=1/' "$(sdir old)/meta"
run "$RBROWSER" stop old
assert_eq "stop of an expired session by name still works" 0 "$RC"
assert_contains "and says it was stopped" "$OUT" "stopped old"
# an expired session whose containers survive is not driven
reset_world
start --name old --ttl 1
sed -i 's/^EXPIRES=.*/EXPIRES=1/' "$(sdir old)/meta"
export STUB_RM_KEEP="$(grep -l "rbo.session=old-" "$STUB_DIR"/ct/* | xargs -n1 basename | tr '\n' ' ')"
: >"$CALLS"
run "$RBROWSER" drive old tabs
assert_eq "drive on an expired session fails" 1 "$RC"
assert_contains "and says why" "$OUT" "ran out of time"
check_not "the driver was not called" grep -qF "drive.mjs" "$CALLS"
unset STUB_RM_KEEP

# ---- 18. errors on the way out: survivors keep the directory, one failure does not stop the rest
reset_world
start --name keep1
KEEP_IDS="$(grep -l "rbo.session=keep1-" "$STUB_DIR"/ct/* | xargs -n1 basename | tr '\n' ' ')"
export STUB_RM_KEEP="$KEEP_IDS"
run "$RBROWSER" stop keep1
assert_eq "stop fails when containers survive" 1 "$RC"
assert_contains "and says so" "$OUT" "survived"
check "the directory is kept for another try" test -d "$(sdir keep1)"
unset STUB_RM_KEEP
run "$RBROWSER" stop keep1
assert_eq "a second stop finishes the job" 0 "$RC"
check "and removes the directory" test ! -e "$(sdir keep1)"
# --all-mine goes on past a failing session
reset_world
start --name bad1; start --name good1
export STUB_RM_KEEP="$(grep -l "rbo.session=bad1-" "$STUB_DIR"/ct/* | xargs -n1 basename | tr '\n' ' ')"
run "$RBROWSER" stop --all-mine
assert_eq "--all-mine exits non-zero when one session failed" 1 "$RC"
check "--all-mine still stopped the next session (directory)" test ! -e "$(sdir good1)"
assert_eq "--all-mine still stopped the next session (containers)" 0 "$(grep -l "rbo.session=good1-" "$STUB_DIR"/ct/* 2>/dev/null | wc -l | tr -d ' ')"
check "the failing session is kept" test -d "$(sdir bad1)"
unset STUB_RM_KEEP
# the reaper does not die on a session it cannot stop
reset_world
start --name old --ttl 1; start --name live
sed -i 's/^EXPIRES=.*/EXPIRES=1/' "$(sdir old)/meta"
export STUB_RM_KEEP="$(grep -l "rbo.session=old-" "$STUB_DIR"/ct/* | xargs -n1 basename | tr '\n' ' ')"
run "$RBROWSER" status live
assert_eq "status still works when the reaper cannot stop an expired session" 0 "$RC"
assert_contains "and still reports the live one" "$OUT" "SESSION  live"
unset STUB_RM_KEEP
# a failed start whose containers cannot be removed keeps its directory
reset_world
export STUB_RM_KEEP="$(printf 'c%063d' 1)"
STUB_CDP_RC=1 run "$RBROWSER" start --password-only --name stuck
assert_eq "a failed start fails" 1 "$RC"
check "its directory is kept while a container survived" test -d "$(sdir stuck)"
assert_contains "and it says how to finish" "$OUT" "rbrowser stop stuck"
unset STUB_RM_KEEP
run "$RBROWSER" stop stuck
assert_eq "stop then cleans it" 0 "$RC"

# ---- 19. the state directory: created 700 by the script, never chmod-ed, never a foreign one
reset_world
start --name root1
assert_eq "a new state directory is created with mode 700" 700 "$(stat -c %a "$RBROWSER_STATE_DIR")"
DECOY="$T_TMP/decoy-root"
mkdir "$DECOY"; chmod 755 "$DECOY"
RBROWSER_STATE_DIR="$DECOY" run "$RBROWSER" start --password-only --name own1
assert_eq "an existing directory of mine is used" 0 "$RC"
assert_eq "and its mode is left alone" 755 "$(stat -c %a "$DECOY")"
rm -rf "${DECOY:?}"; mkdir "$DECOY"; chmod 755 "$DECOY"
if [ "$(id -u)" = 0 ]; then
  chown 12345 "$DECOY"
  RBROWSER_STATE_DIR="$DECOY" run "$RBROWSER" start --password-only --name foreign1
  assert_eq "a state directory owned by someone else is refused" 1 "$RC"
  assert_contains "with a clear message" "$OUT" "not owned by you"
  assert_eq "its mode is not touched" 755 "$(stat -c %a "$DECOY")"
  check "no session was created in it" test -z "$(ls -A "$DECOY")"
  RBROWSER_STATE_DIR="$DECOY" run "$RBROWSER" status
  assert_eq "status refuses it too" 1 "$RC"
else
  ok "(skipped: the foreign-owner case needs root to chown a decoy)"
fi
rm -rf "${DECOY:?}"; mkdir "$T_TMP/real-root"; ln -s "$T_TMP/real-root" "$DECOY"
RBROWSER_STATE_DIR="$DECOY" run "$RBROWSER" start --password-only --name link1
assert_eq "a state directory that is a symbolic link is refused" 1 "$RC"
check "nothing was created behind the link" test -z "$(ls -A "$T_TMP/real-root")"

# ---- 20. pin check: the tag is what follows the colon in the last path segment
reset_world
RBROWSER_BROWSER_IMAGE="localhost:5000/chromium" run "$RBROWSER" start --password-only --name pin1
assert_eq "an image with only a registry port is not pinned" 1 "$RC"
assert_contains "and the refusal says so" "$OUT" "not pinned"
RBROWSER_BROWSER_IMAGE="registry.example.com:5000/team/chromium:latest" run "$RBROWSER" start --password-only --name pin2
assert_eq "a latest tag behind a registry port is refused" 1 "$RC"
RBROWSER_BROWSER_IMAGE="localhost:5000/chromium:1.2.3-ls1" run "$RBROWSER" start --password-only --name pin3
assert_eq "a registry port plus a version tag is accepted" 0 "$RC"

# ---- 21. the e-mail gate: a screen link needs one (or an explicit --password-only), and only the gate's own answer passes
GATE_TAIL_A="tunnel${US}--no-autoupdate${US}--url${US}http://127.0.0.1:3000${US}--allowed-mail${US}alice@example.com${US}"
reset_world
run "$RBROWSER" start --name g1
assert_eq "a tunnel session without --allowed-mail is refused" 1 "$RC"
assert_contains "the refusal says what to do" "$OUT" "--allowed-mail ADDRESS"
assert_contains "the refusal names the explicit way out" "$OUT" "--password-only"
assert_eq "the refusal creates no container" 0 "$(count_containers)"
check "the refusal creates no session directory" test ! -e "$(sdir g1)"
check_not "the refusal makes no docker call" grep -q "^docker${US}" "$CALLS"
run "$RBROWSER" start --name g2 --no-tunnel
assert_eq "--no-tunnel needs neither flag" 0 "$RC"
run "$RBROWSER" start --name g3 --password-only
assert_eq "--password-only starts a tunnel session" 0 "$RC"
check_not "--password-only passes no --allowed-mail to the tunnel" bash -c "grep -F cloudflared \"$CALLS\" | grep -qF -- '--allowed-mail'"
assert_eq "--password-only is recorded" password "$(sed -n 's/^GATE=//p' "$(sdir g3)/meta")"
run "$RBROWSER" link g3
assert_contains "link of a password-only session says there is no e-mail gate" "$OUT" "no e-mail gate"
assert_not_contains "link of a password-only session shows no e-mail steps" "$OUT" "STEP 1"
reset_world
run "$RBROWSER" start --name g4 --allowed-mail alice@example.com --allowed-mail '*@example.org'
assert_eq "start with two allowed addresses succeeds" 0 "$RC"
TUN="$(run_call_for cloudflare/cloudflared)"
check "the tunnel gets each address as its own argument, flag first, after the url" bash -c '[[ "$1" == *"$2" ]]' _ "$TUN" "tunnel${US}--no-autoupdate${US}--url${US}http://127.0.0.1:3000${US}--allowed-mail${US}alice@example.com${US}--allowed-mail${US}*@example.org${US}"
assert_eq "the gate and the addresses are in the meta file (0600)" "mail alice@example.com,*@example.org 600" "$(sed -n 's/^GATE=//p' "$(sdir g4)/meta") $(sed -n 's/^ALLOWED_MAILS=//p' "$(sdir g4)/meta") $(stat -c %a "$(sdir g4)/meta")"
assert_not_contains "start does not print the addresses" "$OUT" "alice@example.com"
assert_contains "start warns about a whole-domain entry" "$OUT" "*@domain"
check_not "the addresses are in no curl call" bash -c "grep \"^curl${US}\" \"$CALLS\" | grep -qF example"
run "$RBROWSER" link g4
assert_contains "link names the allowed addresses" "$OUT" "alice@example.com, *@example.org"
assert_contains "link tells the order: address, code, screen login" "$OUT" "STEP 1"
assert_contains "link step 2 is the code from the e-mail" "$OUT" "STEP 2   enter the one-time code"
assert_contains "link step 3 is the screen login" "$OUT" "STEP 3   then the screen's own login"
assert_not_contains "link still hides the password" "$OUT" "$(cat "$(sdir g4)/pw")"
run "$RBROWSER" status g4
assert_contains "status shows the gate and its addresses" "$OUT" "e-mail gate: allowed alice@example.com, *@example.org"
assert_contains "status reports the gate as the lock" "$OUT" "asks for an e-mail code first"
STUB_GATE_CODE=401 STUB_GATE_LOC= run "$RBROWSER" status g4
assert_contains "status warns when the gate is missing" "$OUT" "WARNING the screen address answered without the e-mail gate"
# bad values are refused before anything is made
for bad in 'a b@example.com' 'a@example.com,b@example.com' '$(id)@example.com' 'a@example' '-x@example.com' '*@' '@example.com' 'a@exa mple.com' 'a;b@example.com' '`id`@example.com' "a'b@example.com" $'a@example.com\nb@example.com' '*@*.com' 'a*@example.com' 'a@example.com --url x' 'a@-example.com' ''; do
  reset_world
  run "$RBROWSER" start --name bad1 --allowed-mail "$bad"
  assert_eq "the address $(printf '%q' "$bad") is refused" 1 "$RC"
  assert_eq "the refused address $(printf '%q' "$bad") creates nothing" 0 "$(count_containers)"
done
reset_world
run "$RBROWSER" start --name bad2 --allowed-mail alice@example.com --password-only
assert_eq "--allowed-mail with --password-only is refused" 1 "$RC"
run "$RBROWSER" start --name bad3 --allowed-mail alice@example.com --no-tunnel
assert_eq "--allowed-mail with --no-tunnel is refused" 1 "$RC"
run "$RBROWSER" start --name bad4 --allowed-mail
assert_eq "--allowed-mail without a value is refused" 1 "$RC"
assert_eq "none of these made a container" 0 "$(count_containers)"
# fail closed: the public address must show the gate's own answer; the screen's 401 means the gate is missing
for case_ in "401|" "200|" "403|" "302|https://example.com/login" "302|https://login.trycloudflare.com.evil.example/authorize?x=1" "302|" "301|https://login.trycloudflare.com/authorize?x=1" "302|https://example.com/?next=https://login.trycloudflare.com/authorize?x=1"; do
  reset_world
  STUB_GATE_CODE="${case_%%|*}" STUB_GATE_LOC="${case_#*|}" run "$RBROWSER" start --name gate1 --allowed-mail alice@example.com
  assert_eq "an answer of ${case_%%|*} to ${case_#*|} is not the gate: the start fails" 1 "$RC"
  assert_contains "the failure says the gate is missing" "$OUT" "without the e-mail gate"
  assert_eq "nothing is left after answer ${case_%%|*}" 0 "$(count_containers)"
  check "no session directory is left after answer ${case_%%|*}" test ! -e "$(sdir gate1)"
done
for code in 000 404 502 530; do
  reset_world
  STUB_GATE_CODE=$code STUB_GATE_LOC= run "$RBROWSER" start --name gate2 --allowed-mail alice@example.com
  assert_eq "a gated address stuck at $code fails the start" 1 "$RC"
  assert_contains "the $code failure says the gate never showed" "$OUT" "never showed its e-mail gate"
  assert_eq "nothing is left after $code" 0 "$(count_containers)"
done
# the plain 401 of the screen does not pass a gated start, and the gate answer does not pass a password-only start
reset_world
STUB_PROBE_CODE=401 STUB_GATE_CODE=401 STUB_GATE_LOC= run "$RBROWSER" start --name gate3 --allowed-mail alice@example.com
assert_eq "a bare 401 does not satisfy a gated start" 1 "$RC"
reset_world
STUB_PROBE_CODE=302 run "$RBROWSER" start --name gate4 --password-only
assert_eq "a 302 does not satisfy a password-only start (it expects the screen's 401)" 1 "$RC"
# the password stays the second lock: the loopback proof runs first and still stops a gated start
reset_world
STUB_LOCAL_NOAUTH=200 run "$RBROWSER" start --name gate5 --allowed-mail alice@example.com
assert_eq "a screen without its own login fails a gated start" 1 "$RC"
assert_eq "no tunnel was created for it" 0 "$(calls_of run | grep -c 'cloudflared' || true)"

t_summary
