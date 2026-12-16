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
check "the previous list is kept in a timestamped backup" bash -c "ls '$P'/.agents-store-skills.json.bak.* >/dev/null 2>&1"
assert_contains "the plan names the backup in the rollback line" "$(rollback_line "$OUT")" ".agents-store-skills.json.bak."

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

# -- the printed ROLLBACK line restores the list --------------------------------------------------------------
new_project rb
printf '{"skills": ["demo/b"]}\n' >"$P/.agents-store-skills.json"
run "$ADD" demo/a --dir "$P" --yes
RB="$(rollback_line "$OUT")"
assert_eq "the list now has both" '["demo/a","demo/b"]' "$(list)"
run_rollback "$RB" >/dev/null 2>&1
assert_eq "the executed rollback restored the old list" '["demo/b"]' "$(list)"
new_project rbnew
run "$ADD" demo/a --dir "$P" --yes
run_rollback "$(rollback_line "$OUT")" >/dev/null 2>&1
check "for a new list the rollback removes the file" test ! -e "$P/.agents-store-skills.json"
new_project rbdry
run "$ADD" demo/a --dir "$P"
check "the dry run prints a runnable rollback line" test -n "$(rollback_line "$OUT")"

# -- only the new entry is synced -----------------------------------------------------------------------------------------
new_project only
printf '{"skills": ["demo/b"]}\n' >"$P/.agents-store-skills.json"
: >"$FAKE_LOG"
run "$ADD" demo/a --dir "$P" --yes
assert_contains "the new entry is synced" "$(cat "$FAKE_LOG")" "demo/a"
assert_not_contains "the other entries are not touched" "$(cat "$FAKE_LOG")" "demo/b"
assert_contains "the plan says so" "$OUT" "only this entry"

# -- validation of the existing list ----------------------------------------------------------------------------------------
new_project nonstr
printf '{"skills": ["demo/b", 7, null]}\n' >"$P/.agents-store-skills.json"
run "$ADD" demo/a --dir "$P" --yes
assert_eq "non-string entries in the list: refused" 1 "$RC"
assert_eq "non-string entries in the list: file untouched" '["demo/b",7,null]' "$(list)"
new_project badold
printf '{"skills": ["demo/b", "Not Valid"]}\n' >"$P/.agents-store-skills.json"
run "$ADD" demo/a --dir "$P" --yes
assert_eq "an invalid old entry: refused" 1 "$RC"
new_project sameslug
printf '{"skills": ["demo/alpha"]}\n' >"$P/.agents-store-skills.json"
run "$ADD" other/alpha --dir "$P" --yes
assert_eq "the same skill folder from another shelf: refused" 1 "$RC"
assert_eq "the same skill folder from another shelf: list untouched" '["demo/alpha"]' "$(list)"

# -- review fixes: a temporary file that cannot be made stops the add before the list or the sync is touched ----------------------------------
mkdir -p "$T_TMP/mktemp-fails"; printf '#!/usr/bin/env bash\nexit 1\n' >"$T_TMP/mktemp-fails/mktemp"; chmod +x "$T_TMP/mktemp-fails/mktemp"
new_project nomk
printf '{"skills": ["demo/b"]}\n' >"$P/.agents-store-skills.json"
PATH="$T_TMP/mktemp-fails:$PATH" run_rootsafe "$ADD" demo/a --dir "$P" --yes
assert_eq "no temporary file: exit 1" 1 "$RC"
assert_contains "no temporary file: says so" "$OUT" "could not make a temporary file"
assert_eq "no temporary file: the list is unchanged" '["demo/b"]' "$(list)"
assert_eq "no temporary file: the sync did not run" "" "$(cat "$FAKE_LOG")"

t_summary
