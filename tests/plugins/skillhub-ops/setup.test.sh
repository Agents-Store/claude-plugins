#!/usr/bin/env bash
# Tests of skillhub-setup.sh: dry run by default, the config, and a key is never accepted. No network.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
SETUP="$SCRIPTS/skillhub-setup.sh"
rm -f "$SKILLHUB_CONFIG"

run "$SETUP" --registry https://skills.example.com --skills-repo git@example.com:acme/skills.git --checkout "$T_TMP/co"
assert_eq "dry run exits 0" 0 "$RC"
check "dry run writes no config" test ! -e "$SKILLHUB_CONFIG"
assert_contains "dry run explains how to store a key" "$OUT" "agents-store auth set <key>"
assert_contains "whoami runs read-only" "$OUT" "whoami"
run "$SETUP" --registry https://skills.example.com --skills-repo git@example.com:acme/skills.git --checkout "$T_TMP/co" --yes
assert_eq "--yes exits 0" 0 "$RC"
assert_eq "config registry" "https://skills.example.com" "$(jq -r .registry "$SKILLHUB_CONFIG")"
assert_eq "config skillsRepo" "git@example.com:acme/skills.git" "$(jq -r .skillsRepo "$SKILLHUB_CONFIG")"
assert_eq "config checkout" "$T_TMP/co" "$(jq -r .checkout "$SKILLHUB_CONFIG")"
run "$SETUP" --registry https://skills.example.com --yes
assert_eq "re-running keeps the repository setting" "git@example.com:acme/skills.git" "$(jq -r .skillsRepo "$SKILLHUB_CONFIG")"
check "the previous config is kept as .bak" test -f "$SKILLHUB_CONFIG.bak"
for bad in "--token sk_live_abc123" "sk_live_abc123" "--key x"; do
  # shellcheck disable=SC2086
  run "$SETUP" $bad
  assert_eq "a key argument is refused ($bad)" 2 "$RC"
  assert_not_contains "the refused key is not echoed ($bad)" "$OUT" "abc123"
done
run "$SETUP" --registry "not a url"
assert_eq "a bad registry URL is refused" 2 "$RC"

t_summary
