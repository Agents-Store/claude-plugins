#!/usr/bin/env bash
# Tests of skillhub-add.sh: the list file and the hand-over to the sync. No network.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
ADD="$SCRIPTS/skillhub-add.sh"

new_project() { P="$T_TMP/$1/demo-project"; mkdir -p "$P"; : >"$FAKE_LOG"; }
list() { jq -c '.skills' "$P/.agents-store-skills.json"; }

new_project fresh
run "$ADD" demo/zeta --dir "$P"
assert_eq "dry run exits 0" 0 "$RC"
check "dry run does not create the list" test ! -e "$P/.agents-store-skills.json"
assert_eq "dry run does not call the CLI" "" "$(cat "$FAKE_LOG")"
for b in TARGET PRECHECK CHANGE BACKUP IMPACT VALIDATE ROLLBACK APPLY; do assert_contains "plan prints $b" "$OUT" "$b"; done

run "$ADD" demo/zeta --dir "$P" --yes
assert_eq "--yes exits 0" 0 "$RC"
assert_eq "the list is created" '["demo/zeta"]' "$(list)"
assert_contains "the sync ran for the project" "$(cat "$FAKE_LOG")" "skill|add|demo/zeta|--scope|project|--agent|claude-code"
run "$ADD" demo/alpha --dir "$P" --yes
run "$ADD" other/mid@1.4.0 --dir "$P" --yes
assert_eq "the list stays sorted" '["demo/alpha","demo/zeta","other/mid@1.4.0"]' "$(list)"
run "$ADD" demo/alpha --dir "$P" --yes
assert_eq "no duplicates" '["demo/alpha","demo/zeta","other/mid@1.4.0"]' "$(list)"
run "$ADD" other/mid@1.5.0 --dir "$P" --yes
assert_eq "a new version of the same skill replaces the old entry" '["demo/alpha","demo/zeta","other/mid@1.5.0"]' "$(list)"
run "$ADD" other/mid --dir "$P" --yes
assert_eq "unpinning replaces the pinned entry" '["demo/alpha","demo/zeta","other/mid"]' "$(list)"
check "the previous list is kept as .bak" test -f "$P/.agents-store-skills.json.bak"

new_project keep
printf '{"note": "keep me", "skills": ["demo/b"]}\n' >"$P/.agents-store-skills.json"
run "$ADD" demo/a --dir "$P" --yes
assert_eq "other keys of the file survive" "keep me" "$(jq -r .note "$P/.agents-store-skills.json")"
assert_eq "entries added to an existing list" '["demo/a","demo/b"]' "$(list)"

for bad in 'demo/alpha@--force' 'demo/alpha@1 --force' 'nope' '../x/y' 'Demo/alpha'; do
  new_project bad
  run "$ADD" "$bad" --dir "$P" --yes
  assert_eq "bad entry '$bad' refused with exit 2" 2 "$RC"
  check "bad entry '$bad' writes nothing" test ! -e "$P/.agents-store-skills.json"
done
new_project broken
printf 'not json' >"$P/.agents-store-skills.json"
run "$ADD" demo/a --dir "$P" --yes
assert_eq "an invalid list file is refused" 1 "$RC"
assert_eq "an invalid list file is left alone" "not json" "$(cat "$P/.agents-store-skills.json")"

t_summary
