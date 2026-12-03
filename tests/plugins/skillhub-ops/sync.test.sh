#!/usr/bin/env bash
# Tests of skillhub-sync.sh with a fake agents-store CLI that behaves like 0.2.0 (inventory, markers with file hashes,
# "already installed" without --force, "not installed" for update outside the inventory). No network.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
SYNC="$SCRIPTS/skillhub-sync.sh"
printf '{"registry": "https://skills.example.com", "skillsRepo": "", "checkout": ""}\n' >"$SKILLHUB_CONFIG"

new_project() { # new_project NAME ENTRY... ; sets P
  local n="$1"; shift
  P="$T_TMP/$n/demo-project"; mkdir -p "$P/.claude/skills"; rm -rf "$HOME/.skillhub"; : >"$FAKE_LOG"
  jq -n '$ARGS.positional | {skills: .}' --args "$@" >"$P/.agents-store-skills.json"
}
fake_install() { # fake_install COORD VERSION : a real-looking install (marker with hashes + inventory)
  (cd "$P" && "$AGENTS_STORE_CLI" skill add "$1" --scope project --agent claude-code --version "$2" >/dev/null); : >"$FAKE_LOG"
}
edit_skill() { printf 'local edit\n' >>"$P/.claude/skills/$1/SKILL.md"; }
forget_inventory() { rm -rf "$HOME/.skillhub"; }   # a folder that came with git clone: marker yes, inventory no
log() { cat "$FAKE_LOG"; }
version_of() { jq -r .version "$P/.claude/skills/$1/.skillhub/metadata.json"; }
LC_MSG="local changes — publish them or re-run with --force"

# -- new skills ---------------------------------------------------------------------------------
new_project new demo/alpha demo/beta@1.2.0
run "$SYNC" --dir "$P"
assert_eq "dry run exits 0" 0 "$RC"
assert_eq "dry run never calls the CLI" "" "$(log)"
for b in TARGET PRECHECK CHANGE BACKUP IMPACT VALIDATE ROLLBACK APPLY; do assert_contains "plan prints $b" "$OUT" "$b"; done
assert_contains "plan shows the unpinned add" "$OUT" "skill add demo/alpha --scope project --agent claude-code"
run "$SYNC" --dir "$P" --yes
assert_eq "--yes exits 0" 0 "$RC"
assert_contains "new unpinned skill: argv" "$(log)" "argv=skill|add|demo/alpha|--scope|project|--agent|claude-code| "
assert_contains "new pinned skill: argv" "$(log)" "argv=skill|add|demo/beta|--scope|project|--agent|claude-code|--version|1.2.0| "
assert_contains "add runs inside the project" "$(log)" "cwd=$P argv=skill|add|"
assert_not_contains "no --force for a new skill" "$(log)" "--force"
assert_contains "the CLI gets /dev/null as stdin" "$(log)" "stdin_bytes=0"
assert_contains "the registry of the config reaches the CLI" "$(log)" "registry=https://skills.example.com"
assert_eq "beta is installed at the pinned version" "1.2.0" "$(version_of beta)"

# -- in the inventory, unchanged ---------------------------------------------------------------------
new_project upd demo/alpha demo/same@1.0.0
fake_install demo/alpha 1.0.0; fake_install demo/same 1.0.0
run "$SYNC" --dir "$P" --yes
assert_eq "unpinned, installed: exit 0" 0 "$RC"
assert_contains "unpinned: skill update" "$(log)" "argv=skill|update|demo/alpha|--agent|claude-code|--dir|$P/.claude/skills| "
assert_not_contains "unpinned: no --force" "$(log)" "--force"
assert_eq "unpinned: moved to the latest" "2.0.0" "$(version_of alpha)"
assert_not_contains "already at the pinned version: no call" "$(log)" "demo/same"

new_project pin demo/beta@2.0.0
fake_install demo/beta 1.2.0
run "$SYNC" --dir "$P" --yes
assert_eq "pin moved, unchanged folder: exit 0" 0 "$RC"
assert_contains "pin moved, unchanged: add --version --force" "$(log)" "argv=skill|add|demo/beta|--scope|project|--agent|claude-code|--version|2.0.0|--force| "
assert_eq "pin moved: now at 2.0.0" "2.0.0" "$(version_of beta)"

# -- in the inventory, edited --------------------------------------------------------------------------
new_project pinedit demo/beta@2.0.0
fake_install demo/beta 1.2.0; edit_skill beta
run "$SYNC" --dir "$P" --yes
assert_eq "pin moved, edited folder: exit 1" 1 "$RC"
assert_contains "pin moved, edited: the readable message" "$OUT" "$LC_MSG"
assert_eq "pin moved, edited: the CLI is not called" "" "$(log)"
assert_contains "pin moved, edited: the edit survives" "$(cat "$P/.claude/skills/beta/SKILL.md")" "local edit"
run "$SYNC" --dir "$P"
assert_eq "the dry run shows the refusal too (exit 1)" 1 "$RC"
run "$SYNC" --dir "$P" --yes --force
assert_eq "--force replaces the edited folder" 0 "$RC"
assert_contains "--force: add --version --force" "$(log)" "--version|2.0.0|--force| "
assert_not_contains "--force: the edit is gone" "$(cat "$P/.claude/skills/beta/SKILL.md")" "local edit"

new_project updedit demo/alpha
fake_install demo/alpha 1.0.0; edit_skill alpha
run "$SYNC" --dir "$P" --yes
assert_eq "unpinned, edited: the CLI refuses, exit 1" 1 "$RC"
assert_contains "unpinned, edited: the readable message" "$OUT" "$LC_MSG"
run "$SYNC" --dir "$P" --yes --force
assert_contains "--force reaches the update" "$(log)" "skill|update|demo/alpha|--agent|claude-code|--dir|$P/.claude/skills|--force| "
assert_eq "--force update succeeds" 0 "$RC"

# -- marker present, not in this machine's inventory (came with git clone) -----------------------------------
new_project clone demo/alpha demo/beta@2.0.0
fake_install demo/alpha 1.0.0; fake_install demo/beta 1.2.0; forget_inventory
run "$SYNC" --dir "$P" --yes
assert_eq "clone, unchanged: exit 0" 0 "$RC"
assert_contains "clone, unpinned: add --force, no update" "$(log)" "argv=skill|add|demo/alpha|--scope|project|--agent|claude-code|--force| "
assert_not_contains "clone: update is never called (it needs the inventory)" "$(log)" "skill|update|"
assert_contains "clone, pinned: add --version --force" "$(log)" "demo/beta|--scope|project|--agent|claude-code|--version|2.0.0|--force| "
assert_contains "clone: logged as re-installed" "$OUT" "re-installed: not in this machine's inventory"
new_project cloneedit demo/alpha
fake_install demo/alpha 1.0.0; edit_skill alpha; forget_inventory
run "$SYNC" --dir "$P" --yes
assert_eq "clone, edited: exit 1" 1 "$RC"
assert_contains "clone, edited: the readable message" "$OUT" "$LC_MSG"
assert_eq "clone, edited: the CLI is not called" "" "$(log)"
run "$SYNC" --dir "$P" --yes --force
assert_eq "clone, edited, --force: replaced" 0 "$RC"
new_project nofiles demo/alpha
fake_install demo/alpha 1.0.0; forget_inventory
jq 'del(.files)' "$P/.claude/skills/alpha/.skillhub/metadata.json" >"$P/m.json" && mv "$P/m.json" "$P/.claude/skills/alpha/.skillhub/metadata.json"
run "$SYNC" --dir "$P" --yes
assert_eq "a marker without file hashes cannot prove 'unchanged': refused" 1 "$RC"
assert_eq "a marker without file hashes: the CLI is not called" "" "$(log)"

# -- the project's own skill and foreign shelves are never touched ----------------------------------------------
new_project own demo/gamma demo/alpha
mkdir -p "$P/.claude/skills/gamma"; printf 'my own skill\n' >"$P/.claude/skills/gamma/SKILL.md"
run "$SYNC" --dir "$P" --yes
assert_eq "own skill: conflict, exit 1" 1 "$RC"
assert_contains "own skill: reported" "$OUT" "CONFLICT demo/gamma"
assert_not_contains "own skill: the CLI never sees it" "$(log)" "demo/gamma"
assert_eq "own skill: content unchanged" "my own skill" "$(cat "$P/.claude/skills/gamma/SKILL.md")"
check "own skill: the other skill is still synced" grep -q "demo/alpha" "$FAKE_LOG"
run "$SYNC" --dir "$P"
assert_eq "own skill: a dry run reports the conflict too" 1 "$RC"
new_project other demo/alpha
fake_install elsewhere/alpha 1.0.0
run "$SYNC" --dir "$P" --yes --force
assert_eq "same slug from another shelf: conflict, exit 1, even with --force" 1 "$RC"
assert_eq "same slug from another shelf: not touched" "" "$(log)"

# -- injection and bad lists -----------------------------------------------------------------------------------------
for bad in 'demo/alpha@--force' 'demo/alpha@1.0 --force' 'demo/alpha@' '../etc/passwd' 'Demo/Alpha' 'demo/alpha;id' '-x/alpha' 'demo/-alpha'; do
  new_project inj "$bad"
  run "$SYNC" --dir "$P" --yes
  assert_eq "refused entry '$bad': exit 1" 1 "$RC"
  assert_eq "refused entry '$bad': no CLI call" "" "$(log)"
done
new_project inj2 demo/alpha 'demo/beta@--force'
run "$SYNC" --dir "$P" --yes
assert_eq "one bad entry stops the whole run" "" "$(log)"
new_project nonstr demo/alpha
printf '{"skills": ["demo/alpha", 42, null, {"a": 1}]}\n' >"$P/.agents-store-skills.json"
run "$SYNC" --dir "$P" --yes
assert_eq "non-string entries are refused: exit 1" 1 "$RC"
assert_eq "non-string entries: no CLI call" "" "$(log)"
new_project dupslug demo/alpha other/alpha
run "$SYNC" --dir "$P" --yes
assert_eq "two shelves with the same skill name: exit 1" 1 "$RC"
assert_contains "two shelves with the same skill name: says why" "$OUT" "same skill folder"
assert_eq "two shelves with the same skill name: no CLI call" "" "$(log)"
new_project notarray; printf '{"skills": "demo/alpha"}\n' >"$P/.agents-store-skills.json"
run "$SYNC" --dir "$P" --yes
assert_eq "skills must be an array: exit 1" 1 "$RC"
run "$SYNC" --dir "$T_TMP/nowhere"
assert_eq "missing project: exit 1" 1 "$RC"

# -- --only syncs one entry ----------------------------------------------------------------------------------------------
new_project only demo/alpha demo/beta
run "$SYNC" --dir "$P" --yes --only demo/beta
assert_eq "--only: exit 0" 0 "$RC"
assert_contains "--only: the named entry is synced" "$(log)" "demo/beta"
assert_not_contains "--only: the others are left alone" "$(log)" "demo/alpha"
run "$SYNC" --dir "$P" --yes --only demo/nothere
assert_eq "--only with an entry that is not in the list: exit 1" 1 "$RC"

# -- the token is masked -------------------------------------------------------------------------------------------------
new_project tok demo/alpha
fake_install demo/alpha 1.0.0; edit_skill alpha
export FAKE_LEAK_TOKEN=1
run "$SYNC" --dir "$P" --yes
unset FAKE_LEAK_TOKEN
assert_not_contains "a token in the CLI output is masked (failure)" "$OUT" "sk_live_abcDEF123-xyz"
assert_contains "the mask is visible" "$OUT" "sk_***"
new_project tok2 demo/alpha
export FAKE_LEAK_TOKEN=1
run "$SYNC" --dir "$P" --yes
unset FAKE_LEAK_TOKEN
assert_not_contains "a token is masked on success too" "$OUT" "sk_live_abcDEF123-xyz"
echo "task_queue_id and risk_level stay as they are" | bash -c ". '$SCRIPTS/lib.sh'; sh_mask" >"$T_TMP/m.out"
assert_eq "the mask leaves short words that merely contain sk_ alone" "task_queue_id and risk_level stay as they are" "$(cat "$T_TMP/m.out")"
printf '%s\n' "url?t%3Dsk_live_abcDEF123-xyz" "x_sk_live_abcDEF123-xyz" "TOKEN=sk_live_abcDEF123-xyz" | bash -c ". '$SCRIPTS/lib.sh'; sh_mask" >"$T_TMP/m2.out"
assert_not_contains "a token glued to a letter, an underscore or %3D is masked too" "$(cat "$T_TMP/m2.out")" "abcDEF123"

# -- library skills that are not listed are reported only -----------------------------------------------------------------
new_project unl demo/alpha
fake_install demo/stray 0.9.0
run "$SYNC" --dir "$P" --yes
assert_contains "unlisted library skill is reported" "$OUT" "demo/stray"
check "unlisted library skill is left in place" test -f "$P/.claude/skills/stray/SKILL.md"
assert_not_contains "unlisted library skill gets no CLI call" "$(log)" "stray"

# -- stdin of the script never reaches the CLI -----------------------------------------------------------------------------
new_project stdin demo/alpha demo/beta
fake_install demo/beta 0.1.0
RC=0; OUT="$("$SYNC" --dir "$P" --yes <<<"junk that must not be read" 2>&1)" || RC=$?
assert_eq "stdin is cut off from every CLI call (add and update)" 2 "$(grep -c 'stdin_bytes=0' "$FAKE_LOG")"

# -- the printed ROLLBACK line undoes what the run did -------------------------------------------------------------------------
new_project rb1 demo/alpha demo/beta
run "$SYNC" --dir "$P" --yes
RB="$(rollback_line "$OUT")"
assert_contains "rollback names the exact new folders" "$RB" "$P/.claude/skills/alpha"
assert_not_contains "rollback never cleans the whole skills folder" "$RB" "clean"
check "after the sync the folders exist" test -d "$P/.claude/skills/beta"
run_rollback "$RB" >/dev/null 2>&1
check "the executed rollback removed the new folders" bash -c "[ ! -e '$P/.claude/skills/alpha' ] && [ ! -e '$P/.claude/skills/beta' ]"
new_project rb2 'demo/beta@2.0.0' demo/own
mkdir -p "$P/.claude/skills/own"; printf 'mine\n' >"$P/.claude/skills/own/SKILL.md"
git -C "$P" init -q; fake_install demo/beta 1.2.0
git -C "$P" add -A; git -C "$P" commit -q -m "chore: before sync"
run "$SYNC" --dir "$P" --yes --only demo/beta@2.0.0
assert_eq "git project: pinned move applied" "2.0.0" "$(version_of beta)"
RB="$(rollback_line "$OUT")"
assert_contains "rollback restores replaced folders from git" "$RB" "git -C"
printf 'untracked\n' >"$P/.claude/skills/own/extra.txt"
run_rollback "$RB" >/dev/null 2>&1
assert_eq "the executed rollback restored the old version" "1.2.0" "$(version_of beta)"
check "the rollback left the project's other files alone" test -f "$P/.claude/skills/own/extra.txt"

t_summary
