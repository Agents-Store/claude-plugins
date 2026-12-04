#!/usr/bin/env bash
# Tests of skillhub-status.sh: read-only, no secrets, uses the fake CLI. No network.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
STATUS="$SCRIPTS/skillhub-status.sh"

P="$T_TMP/demo-project"; mkdir -p "$P/.claude/skills/alpha/.skillhub" "$P/.claude/skills/stray/.skillhub" "$P/.claude/skills/mine"
printf '{"registry":"r","namespace":"demo","slug":"alpha","version":"1.2.0"}\n' >"$P/.claude/skills/alpha/.skillhub/metadata.json"
printf '{"registry":"r","namespace":"demo","slug":"stray","version":"0.9.0"}\n' >"$P/.claude/skills/stray/.skillhub/metadata.json"
printf '{"skills": ["demo/alpha", "demo/beta", "demo/mine"]}\n' >"$P/.agents-store-skills.json"
printf '{"registry": "https://skills.example.com", "skillsRepo": "https://user:pw123@example.com/skills.git", "checkout": "/tmp/none"}\n' >"$SKILLHUB_CONFIG"
: >"$FAKE_LOG"
before="$(find "$P" -type f | sort | xargs cat | md5sum)"
export AGENTS_STORE_TOKEN="plain-topsecret-999-abcdef"
run "$STATUS" --dir "$P"
assert_eq "exits 0" 0 "$RC"
assert_contains "whoami is shown" "$OUT" "Jane Doe"
assert_contains "installed version is shown" "$OUT" "installed 1.2.0"
assert_contains "a missing skill is reported" "$OUT" "demo/beta  [follows latest]  not installed"
assert_contains "an own skill is reported as conflict" "$OUT" "CONFLICT"
assert_contains "an unlisted library skill is reported" "$OUT" "demo/stray"
assert_contains "the update check uses --check" "$(cat "$FAKE_LOG")" "skill|update|demo/alpha|--agent|claude-code|--dir|$P/.claude/skills|--check|"
assert_not_contains "the key is never printed" "$OUT" "plain-topsecret-999-abcdef"
assert_not_contains "credentials in the repository URL are masked" "$OUT" "pw123"
assert_eq "read-only: the project is unchanged" "$before" "$(find "$P" -type f | sort | xargs cat | md5sum)"
unset AGENTS_STORE_TOKEN
assert_contains "whoami asks the configured registry" "$(cat "$FAKE_LOG")" "argv=whoami|--registry|https://skills.example.com| "

# -- pinned entries are labelled, not checked for "updates" -------------------------------------------------------------
P="$T_TMP/pin-project"; mkdir -p "$P/.claude/skills"; rm -rf "$HOME/.skillhub"
(cd "$P" && "$AGENTS_STORE_CLI" skill add demo/pa --scope project --agent claude-code --version 1.2.0 >/dev/null \
  && "$AGENTS_STORE_CLI" skill add demo/pb --scope project --agent claude-code --version 1.0.0 >/dev/null)
printf '{"skills": ["demo/pa@1.2.0", "demo/pb@2.0.0"]}\n' >"$P/.agents-store-skills.json"
: >"$FAKE_LOG"
run "$STATUS" --dir "$P"
assert_contains "pinned and in sync: labelled" "$OUT" "demo/pa  [pinned to 1.2.0"
assert_contains "pinned and in sync: says it is pinned" "$OUT" "pinned to 1.2.0, installed 1.2.0 (as pinned)"
assert_contains "pinned and different: says what the sync will do" "$OUT" "pinned to 2.0.0, installed 1.0.0 (the sync will move it to the pin)"
assert_not_contains "no update check is run for a pinned entry" "$(cat "$FAKE_LOG")" "demo/pa|"
assert_not_contains "no update-available wording for pinned entries" "$OUT" "update available"
assert_not_contains "an unedited skill shows no local-changes note" "$OUT" "LOCAL CHANGES"
printf 'edit\n' >>"$P/.claude/skills/pa/SKILL.md"
run "$STATUS" --dir "$P"
assert_contains "an edited skill is flagged (hash comparison)" "$OUT" "demo/pa  [pinned to 1.2.0, installed 1.2.0 (as pinned)] [LOCAL CHANGES"

# -- the key's expiry day: shown, and a warning 14 days ahead ---------------------------------------------------------
P="$T_TMP/exp-project"; mkdir -p "$P"
day_in() { date -u -d "@$(( $(date -u -d "$(date -u +%F)" +%s) + $1 * 86400 ))" +%F; }
printf '{"registry": "https://skills.example.com"}\n' >"$SKILLHUB_CONFIG"
AGENTS_STORE_TOKEN_EXPIRES="$(day_in 60)" run "$STATUS" --dir "$P"
assert_contains "a far expiry is shown with the days left" "$OUT" "key expires:        $(day_in 60) (60 days left)"
assert_not_contains "and gives no warning" "$OUT" "WARNING"
AGENTS_STORE_TOKEN_EXPIRES="$(day_in 10)" run "$STATUS" --dir "$P"
assert_contains "10 days left: a warning" "$OUT" "WARNING: the library key expires on $(day_in 10), in 10 days"
assert_eq "a warning does not change the exit code" 0 "$RC"
AGENTS_STORE_TOKEN_EXPIRES="$(day_in 14)" run "$STATUS" --dir "$P"
assert_contains "exactly 14 days: still a warning" "$OUT" "WARNING: the library key expires on $(day_in 14), in 14 days"
AGENTS_STORE_TOKEN_EXPIRES="$(day_in 15)" run "$STATUS" --dir "$P"
assert_not_contains "15 days: no warning" "$OUT" "WARNING"
AGENTS_STORE_TOKEN_EXPIRES="$(day_in -1)" run "$STATUS" --dir "$P"
assert_contains "a past day: expired" "$OUT" "WARNING: the library key expired on $(day_in -1)"
printf '{"registry": "https://skills.example.com", "keyExpires": "%s"}\n' "$(day_in 5)" >"$SKILLHUB_CONFIG"
run env -u AGENTS_STORE_TOKEN_EXPIRES "$STATUS" --dir "$P"
assert_contains "the config's keyExpires is used without the env" "$OUT" "WARNING: the library key expires on $(day_in 5), in 5 days"
AGENTS_STORE_TOKEN_EXPIRES="$(day_in 60)" run "$STATUS" --dir "$P"
assert_contains "the env wins over the config" "$OUT" "(60 days left)"
printf '{"registry": "https://skills.example.com"}\n' >"$SKILLHUB_CONFIG"
run env -u AGENTS_STORE_TOKEN_EXPIRES "$STATUS" --dir "$P"
assert_contains "no day anywhere: unknown" "$OUT" "key expires:        unknown"
AGENTS_STORE_TOKEN_EXPIRES='2027-13-99$(id)' run "$STATUS" --dir "$P"
assert_contains "a value that is not a day: unreadable" "$OUT" "key expires:        unreadable"
assert_not_contains "and it is not echoed" "$OUT" "(id)"

t_summary
