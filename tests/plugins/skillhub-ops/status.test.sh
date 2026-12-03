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

t_summary
