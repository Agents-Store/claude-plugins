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
export AGENTS_STORE_TOKEN="sk_live_topsecret999"
run "$STATUS" --dir "$P"
assert_eq "exits 0" 0 "$RC"
assert_contains "whoami is shown" "$OUT" "Jane Doe"
assert_contains "installed version is shown" "$OUT" "installed 1.2.0"
assert_contains "a missing skill is reported" "$OUT" "demo/beta  [follows latest]  not installed"
assert_contains "an own skill is reported as conflict" "$OUT" "CONFLICT"
assert_contains "an unlisted library skill is reported" "$OUT" "demo/stray"
assert_contains "the update check uses --check" "$(cat "$FAKE_LOG")" "skill|update|demo/alpha|--agent|claude-code|--dir|$P/.claude/skills|--check|"
assert_not_contains "the key is never printed" "$OUT" "topsecret999"
assert_not_contains "credentials in the repository URL are masked" "$OUT" "pw123"
assert_eq "read-only: the project is unchanged" "$before" "$(find "$P" -type f | sort | xargs cat | md5sum)"
unset AGENTS_STORE_TOKEN

t_summary
