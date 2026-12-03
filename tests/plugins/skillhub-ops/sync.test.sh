#!/usr/bin/env bash
# Tests of skillhub-sync.sh with a fake agents-store CLI (AGENTS_STORE_CLI). No network.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
SYNC="$SCRIPTS/skillhub-sync.sh"

new_project() { # new_project NAME ENTRY... ; sets P
  local n="$1"; shift
  P="$T_TMP/$n/demo-project"; mkdir -p "$P/.claude/skills"; : >"$FAKE_LOG"
  jq -n '$ARGS.positional | {skills: .}' --args "$@" >"$P/.agents-store-skills.json"
}
install_marker() { # install_marker SLUG NAMESPACE VERSION
  mkdir -p "$P/.claude/skills/$1/.skillhub"
  printf '{"registry":"https://skills.example.com","namespace":"%s","slug":"%s","version":"%s"}\n' "$2" "$1" "$3" >"$P/.claude/skills/$1/.skillhub/metadata.json"
  printf -- '---\nname: %s\n---\n' "$1" >"$P/.claude/skills/$1/SKILL.md"
}
log() { cat "$FAKE_LOG"; }

printf '{"registry": "https://skills.example.com", "skillsRepo": "", "checkout": ""}\n' >"$SKILLHUB_CONFIG"

# -- new skills -------------------------------------------------------------------------------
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
assert_not_contains "no --force by default" "$(log)" "--force"
assert_contains "the CLI gets /dev/null as stdin" "$(log)" "stdin_bytes=0"
assert_contains "the registry of the config reaches the CLI" "$(log)" "registry=https://skills.example.com"

# -- installed: unpinned updates, pinned re-adds without --force -----------------------------------
new_project upd demo/alpha demo/beta@2.0.0 demo/same@3.0.0
install_marker alpha demo 1.0.0; install_marker beta demo 1.2.0; install_marker same demo 3.0.0
run "$SYNC" --dir "$P" --yes
assert_eq "update run exits 0" 0 "$RC"
assert_contains "installed + unpinned: skill update" "$(log)" "argv=skill|update|demo/alpha|--agent|claude-code|--dir|$P/.claude/skills| "
assert_contains "installed + pinned: skill add with the version" "$(log)" "argv=skill|add|demo/beta|--scope|project|--agent|claude-code|--version|2.0.0| "
assert_not_contains "pinned re-add has no --force" "$(log)" "--force"
assert_not_contains "already at the pinned version: no call" "$(log)" "demo/same"
new_project force demo/alpha demo/beta@2.0.0
install_marker alpha demo 1.0.0; install_marker beta demo 1.2.0
run "$SYNC" --dir "$P" --yes --force
assert_contains "--force reaches the update" "$(log)" "skill|update|demo/alpha|--agent|claude-code|--dir|$P/.claude/skills|--force| "
assert_contains "--force reaches the pinned add" "$(log)" "--version|2.0.0|--force| "

# -- the project's own skill is never touched ----------------------------------------------------------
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
install_marker alpha elsewhere 1.0.0
run "$SYNC" --dir "$P" --yes
assert_eq "same slug from another shelf: conflict, exit 1" 1 "$RC"
assert_eq "same slug from another shelf: not touched" "" "$(log)"

# -- local changes ---------------------------------------------------------------------------------------------
new_project lc demo/alpha demo/beta
install_marker alpha demo 1.0.0
export FAKE_LOCAL_CHANGES=alpha
run "$SYNC" --dir "$P" --yes
unset FAKE_LOCAL_CHANGES
assert_eq "local changes: exit 1" 1 "$RC"
assert_contains "local changes: the readable message" "$OUT" "local changes — publish them or re-run with --force"
check "local changes: the next skill is still tried" grep -q "demo/beta" "$FAKE_LOG"

# -- injection and bad lists -------------------------------------------------------------------------------------
for bad in 'demo/alpha@--force' 'demo/alpha@1.0 --force' 'demo/alpha@' '../etc/passwd' 'Demo/Alpha' 'demo/alpha;id' '-x/alpha' 'demo/-alpha'; do
  new_project inj "$bad"
  run "$SYNC" --dir "$P" --yes
  assert_eq "refused entry '$bad': exit 1" 1 "$RC"
  assert_eq "refused entry '$bad': no CLI call" "" "$(log)"
done
new_project inj2 demo/alpha 'demo/beta@--force'
run "$SYNC" --dir "$P" --yes
assert_eq "one bad entry stops the whole run" "" "$(log)"
new_project notarray; printf '{"skills": "demo/alpha"}\n' >"$P/.agents-store-skills.json"
run "$SYNC" --dir "$P" --yes
assert_eq "skills must be an array: exit 1" 1 "$RC"
run "$SYNC" --dir "$T_TMP/nowhere"
assert_eq "missing project: exit 1" 1 "$RC"

# -- the token is masked ----------------------------------------------------------------------------------------------
new_project tok demo/alpha
export FAKE_LEAK_TOKEN=1 FAKE_LOCAL_CHANGES=alpha
run "$SYNC" --dir "$P" --yes
unset FAKE_LEAK_TOKEN FAKE_LOCAL_CHANGES
assert_not_contains "a token in the CLI output is masked" "$OUT" "sk_live_abcDEF123-xyz"
assert_contains "the mask is visible" "$OUT" "sk_***"
new_project tok2 demo/alpha
export FAKE_LEAK_TOKEN=1
run "$SYNC" --dir "$P" --yes
unset FAKE_LEAK_TOKEN
assert_not_contains "a token is masked on success too" "$OUT" "sk_live_abcDEF123-xyz"

# -- library skills that are not listed are reported only --------------------------------------------------------------
new_project unl demo/alpha
install_marker stray demo 0.9.0
run "$SYNC" --dir "$P" --yes
assert_contains "unlisted library skill is reported" "$OUT" "demo/stray"
check "unlisted library skill is left in place" test -f "$P/.claude/skills/stray/SKILL.md"
assert_not_contains "unlisted library skill gets no CLI call" "$(log)" "stray"

# -- stdin of the script never reaches the CLI --------------------------------------------------------------------------
new_project stdin demo/alpha demo/beta
install_marker beta demo 0.1.0
RC=0; OUT="$("$SYNC" --dir "$P" --yes <<<"junk that must not be read" 2>&1)" || RC=$?
assert_eq "stdin is cut off from every CLI call (add and update)" 2 "$(grep -c 'stdin_bytes=0' "$FAKE_LOG")"

t_summary
