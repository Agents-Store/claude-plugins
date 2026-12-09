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

# ===================================== the preview: what an update changes ======================================================
# A dry run with a key downloads every added or updated skill into a private temporary folder and shows what it changes.
export FAKE_PAYLOADS="$T_TMP/payloads"
mk_payload() { # mk_payload COORD VERSION : an empty "registry" folder for that version; prints its path
  local d="$FAKE_PAYLOADS/${1%/*}__${1#*/}/$2"; rm -rf "$d"; mkdir -p "$d"; printf '%s' "$d"
}
tree_hash() { # every name, type, mode, size, mtime and content of a folder, as one digest
  (cd "$1" && { find . -printf '%p %y %m %s %T@\n' | LC_ALL=C sort; find . -type f -exec sha256sum {} + | LC_ALL=C sort; }) | sha256sum | cut -d' ' -f1
}
KEY_ENV=plain-envtoken-1234567890abcd; KEY_STORED=plain-storedtoken-7654321fedcba   # no sk_ shape: masking cannot hide a leak
DECOY="$T_TMP/decoy-secret.txt"; printf 'the content of a local file that must never be shown\n' >"$DECOY"

d="$(mk_payload demo/alpha 1.0.0)"; mkdir -p "$d/references" "$d/assets"
printf -- '---\nname: alpha\ndescription: demo\n---\nold line\nkeep line\n' >"$d/SKILL.md"
printf 'gone\n' >"$d/references/old.md"; printf 'same\n' >"$d/references/keep.md"; printf '\000\001\002' >"$d/assets/logo.bin"
d="$(mk_payload demo/alpha 2.0.0)"; mkdir -p "$d/references" "$d/assets"
printf -- '---\nname: alpha\ndescription: demo\n---\nnew line\nkeep line\n' >"$d/SKILL.md"
printf 'brand new file\n' >"$d/references/new.md"; printf 'same\n' >"$d/references/keep.md"; printf '\000\011\002' >"$d/assets/logo.bin"
ln -s "$DECOY" "$d/link"
printf 'escape \033[31mred\033[0m text\n' >"$d/references/ansi.md"
d="$(mk_payload demo/fresh 2.0.0)"; mkdir -p "$d/scripts"
printf -- '---\nname: fresh\ndescription: demo\n---\nhello\n' >"$d/SKILL.md"; printf '#!/bin/sh\necho hi\n' >"$d/scripts/run.sh"

preview_project() { # a project with alpha installed at 1.0.0 (follows latest = 2.0.0) and a new skill fresh
  new_project "$1" demo/alpha demo/fresh
  fake_install demo/alpha 1.0.0
}

# -- with an env key: files and diff, and nothing is touched --------------------------------------------------------------
preview_project pv1
export AGENTS_STORE_REGISTRY=https://skills.example.com AGENTS_STORE_TOKEN="$KEY_ENV"
proj_before="$(tree_hash "$P")"; home_before="$(tree_hash "$HOME/.skillhub")"; inv_before="$(sha256sum <"$HOME/.skillhub/inventory.json")"
: >"$FAKE_LOG"
run "$SYNC" --dir "$P"
unset AGENTS_STORE_REGISTRY AGENTS_STORE_TOKEN
assert_eq "the dry run with a key exits 0" 0 "$RC"
assert_contains "shows the version that would be installed" "$OUT" "version: 1.0.0 -> 2.0.0"
assert_contains "a new skill shows its version" "$OUT" "version: 2.0.0 (new"
assert_contains "lists an added file" "$OUT" "added:   references/new.md"
assert_contains "lists a removed file" "$OUT" "removed: references/old.md"
assert_contains "lists a changed file" "$OUT" "changed: SKILL.md"
assert_contains "a binary file is named, not shown" "$OUT" "changed: assets/logo.bin (binary, no diff shown)"
assert_contains "shows the unified diff of a changed text file" "$OUT" "-old line"
assert_contains "the diff shows the added line" "$OUT" "+new line"
assert_contains "the diff names the file" "$OUT" "+++ b/SKILL.md"
assert_contains "the diff of an added text file is shown" "$OUT" "+brand new file"
assert_contains "a new skill lists its files" "$OUT" "added:   scripts/run.sh"
assert_not_contains "the unchanged file is not listed" "$OUT" "references/keep.md"
assert_not_contains "the CLI marker folder is ignored" "$OUT" ".skillhub"
assert_not_contains "a symlink is not followed" "$OUT" "the content of a local file"
assert_contains "a symlink is named with its target" "$OUT" "link (symlink to $DECOY, not followed)"
assert_not_contains "the key is never printed" "$OUT" "$KEY_ENV"
assert_eq "no escape character reaches the terminal" 0 "$(printf '%s' "$OUT" | grep -c "$(printf '\033')")"
assert_contains "text of a file with an escape sequence is shown without it" "$OUT" "escape [31mred[0m text"
assert_eq "the project folder is byte-identical afterwards" "$proj_before" "$(tree_hash "$P")"
assert_eq "this machine's CLI state is byte-identical afterwards" "$home_before" "$(tree_hash "$HOME/.skillhub")"
assert_eq "the real inventory file is byte-identical" "$inv_before" "$(sha256sum <"$HOME/.skillhub/inventory.json")"
assert_eq "no temporary folder is left" "" "$(ls -A "$TMPDIR")"
assert_contains "the plan still has its CHANGE actions" "$OUT" "update: demo/alpha"
assert_contains "the plan says the dry run contacts the registry" "$OUT" "downloads each added or updated skill into a private temporary folder"
assert_contains "the CLI downloaded into a folder outside the project" "$(log)" "cwd=$TMPDIR/"
assert_not_contains "the CLI never ran inside the project in a dry run" "$(log)" "cwd=$P "
assert_not_contains "the CLI ran with a throwaway HOME" "$(log)" "home=$HOME "
assert_contains "the throwaway HOME is under the private temporary folder" "$(log)" "home=$TMPDIR/"
assert_eq "the throwaway HOME is a folder of its own, not inside the stage folders" 0 "$(log | grep -cE 'home=[^ ]*/(stage|home)')"
assert_contains "the key reached the CLI through the environment" "$(log)" "auth=env"
assert_not_contains "no key on a command line" "$(log)" "$KEY_ENV"
assert_not_contains "the preview never asks for an update, only a download" "$(log)" "skill|update|"

# -- the stored login: only what is needed is copied, and removed --------------------------------------------------------------------
preview_project pv2
mkdir -p "$HOME/.skillhub"
printf '{"tokens": {"https://skills.example.com": "%s", "https://other.example.com": "sk_live_otherregistry999"}}\n' "$KEY_STORED" >"$HOME/.skillhub/credentials.json"
chmod 600 "$HOME/.skillhub/credentials.json"
proj_before="$(tree_hash "$P")"; home_before="$(tree_hash "$HOME/.skillhub")"; : >"$FAKE_LOG"
run "$SYNC" --dir "$P"
assert_eq "the dry run with the stored login exits 0" 0 "$RC"
assert_contains "the stored login gives a preview" "$OUT" "version: 1.0.0 -> 2.0.0"
assert_contains "the CLI used the stored login" "$(log)" "auth=stored"
assert_contains "only the token of the registry in use was copied" "$(log)" "creds=1"
assert_not_contains "the stored key is never printed" "$OUT" "$KEY_STORED"
assert_not_contains "the key of another registry is never printed" "$OUT" "otherregistry"
assert_eq "the stored login and the inventory are untouched" "$home_before" "$(tree_hash "$HOME/.skillhub")"
assert_eq "the project is untouched (stored login)" "$proj_before" "$(tree_hash "$P")"
assert_eq "the copied credentials are gone" "" "$(ls -A "$TMPDIR")"

# -- no key: one line and today's plan -----------------------------------------------------------------------------------------
preview_project pv3
: >"$FAKE_LOG"
run "$SYNC" --dir "$P"
assert_eq "no key: the dry run exits 0" 0 "$RC"
assert_contains "no key: the preview line says it needs a key" "$OUT" "preview: skipped, it needs a key"
assert_eq "no key: the CLI is not called" "" "$(log)"
assert_contains "no key: today's plan is printed" "$OUT" "update: demo/alpha"
assert_contains "no key: the plan says it is a dry run" "$OUT" "dry run: nothing was installed or updated"
assert_not_contains "no key: no preview lines" "$OUT" "version: 1.0.0 -> 2.0.0"
run "$SYNC" --dir "$P" --no-preview
assert_not_contains "--no-preview without a key stays quiet about keys" "$OUT" "needs a key"

# -- --no-preview and the entries that are not installed --------------------------------------------------------------------------
preview_project pv4
export AGENTS_STORE_REGISTRY=https://skills.example.com AGENTS_STORE_TOKEN="$KEY_ENV"
: >"$FAKE_LOG"
run "$SYNC" --dir "$P" --no-preview
assert_eq "--no-preview: the CLI is not called" "" "$(log)"
assert_contains "--no-preview: the plan says so" "$OUT" "preview: switched off"
edit_skill alpha
: >"$FAKE_LOG"
run "$SYNC" --dir "$P" --force
unset AGENTS_STORE_REGISTRY AGENTS_STORE_TOKEN
assert_contains "--force on an edited skill: the preview compares with the edited copy" "$OUT" "changed: SKILL.md"
preview_project pv5
edit_skill alpha; forget_inventory
mkdir -p "$HOME/.skillhub"; printf '{"tokens": {"https://skills.example.com": "%s"}}\n' "$KEY_STORED" >"$HOME/.skillhub/credentials.json"
: >"$FAKE_LOG"
run "$SYNC" --dir "$P"
assert_eq "a blocked skill is not downloaded" 1 "$(grep -c 'demo/fresh' "$FAKE_LOG")"
assert_not_contains "a blocked skill has no preview" "$OUT" "version: 1.0.0 -> 2.0.0"

# -- the diff is capped ----------------------------------------------------------------------------------------------------------------
preview_project pv6
mkdir -p "$HOME/.skillhub"; printf '{"tokens": {"https://skills.example.com": "%s"}}\n' "$KEY_STORED" >"$HOME/.skillhub/credentials.json"
d="$(mk_payload demo/fresh 2.0.0)"; mkdir -p "$d"; printf -- '---\nname: fresh\ndescription: demo\n---\n' >"$d/SKILL.md"
for n in $(seq 1 60); do printf 'line %s of a long file\n' "$n"; done >"$d/long.md"
SKILLHUB_DIFF_LINES=10 run "$SYNC" --dir "$P"
check "a long diff is cut with a count of the rest" bash -c "printf '%s\n' \"\$1\" | grep -Eq '… [0-9]+ more lines'" _ "$OUT"
assert_not_contains "lines past the cap are not shown" "$OUT" "line 60 of a long file"
run "$SYNC" --dir "$P"
assert_contains "the default cap shows a 60-line file" "$OUT" "line 60 of a long file"
assert_not_contains "the default cap needs no cut note" "$OUT" "more lines"
d="$(mk_payload demo/fresh 2.0.0)"; mkdir -p "$d/scripts"
printf -- '---\nname: fresh\ndescription: demo\n---\nhello\n' >"$d/SKILL.md"; printf '#!/bin/sh\necho hi\n' >"$d/scripts/run.sh"

# -- a failed download is reported and does not stop the plan -----------------------------------------------------------------------
preview_project pv7
mkdir -p "$HOME/.skillhub"; printf '{"tokens": {"https://skills.example.com": "%s"}}\n' "$KEY_STORED" >"$HOME/.skillhub/credentials.json"
FAKE_FAIL_COORD=demo/alpha run "$SYNC" --dir "$P"
assert_eq "a failed preview download: the dry run still exits 0" 0 "$RC"
assert_contains "a failed preview download is named" "$OUT" "preview unavailable"
assert_contains "the other entry is still previewed" "$OUT" "added:   scripts/run.sh"
assert_eq "a failed preview leaves no temporary folder" "" "$(ls -A "$TMPDIR")"

# -- a conflict still decides the exit code ---------------------------------------------------------------------------------------------
preview_project pv8
mkdir -p "$HOME/.skillhub"; printf '{"tokens": {"https://skills.example.com": "%s"}}\n' "$KEY_STORED" >"$HOME/.skillhub/credentials.json"
mkdir -p "$P/.claude/skills/own"; printf 'mine\n' >"$P/.claude/skills/own/SKILL.md"
jq '.skills += ["demo/own"]' "$P/.agents-store-skills.json" >"$P/l.json" && mv "$P/l.json" "$P/.agents-store-skills.json"
run "$SYNC" --dir "$P"
assert_eq "with a preview a conflict still exits 1" 1 "$RC"
assert_contains "with a preview the conflict is still reported" "$OUT" "conflict: demo/own"

# -- --yes: the run's output is the record of what changed -----------------------------------------------------------------------------
preview_project yes1
: >"$FAKE_LOG"
run "$SYNC" --dir "$P" --yes
assert_eq "--yes exits 0" 0 "$RC"
assert_contains "--yes prints the version change" "$OUT" "version: 1.0.0 -> 2.0.0 (installed)"
assert_contains "--yes lists the added file" "$OUT" "added:   references/new.md"
assert_contains "--yes lists the removed file" "$OUT" "removed: references/old.md"
assert_contains "--yes lists the changed file" "$OUT" "changed: SKILL.md"
assert_contains "--yes shows the diff of what was installed" "$OUT" "+new line"
assert_contains "--yes names a new skill's files" "$OUT" "added:   scripts/run.sh"
assert_contains "--yes installed the new content" "$(cat "$P/.claude/skills/alpha/SKILL.md")" "new line"
assert_eq "--yes makes the real calls only (no download for a preview)" 2 "$(grep -c 'skill|' "$FAKE_LOG")"
assert_contains "--yes runs the CLI with the real HOME" "$(log)" "home=$HOME "
assert_eq "--yes leaves no temporary folder" "" "$(ls -A "$TMPDIR")"
run "$SYNC" --dir "$P" --yes
assert_contains "a second --yes: an installed skill at the latest has no change to show" "$OUT" "no file differs"

# -- the temporary folder is private and removed on a signal -----------------------------------------------------------------------------
preview_project sig
mkdir -p "$HOME/.skillhub"; printf '{"tokens": {"https://skills.example.com": "%s"}}\n' "$KEY_STORED" >"$HOME/.skillhub/credentials.json"
: >"$FAKE_LOG"
FAKE_SLEEP=30 setsid "$SYNC" --dir "$P" >"$T_TMP/sig.out" 2>&1 &
sig_pid=$!
for _ in $(seq 1 100); do grep -q 'skill|add|' "$FAKE_LOG" 2>/dev/null && break; sleep 0.1; done
mode="$(stat -c %a "$TMPDIR"/tmp.* 2>/dev/null | head -n 1)"
assert_eq "the temporary folder is mode 700" 700 "$mode"
kill -TERM -- "-$sig_pid" 2>/dev/null
wait "$sig_pid" 2>/dev/null
assert_eq "a terminated run leaves no temporary folder" "" "$(ls -A "$TMPDIR")"
check "the stub died with the run" bash -c "! kill -0 -- -$sig_pid 2>/dev/null"

# ===================================== review fixes (second round) ======================================================

STATUS="$SCRIPTS/skillhub-status.sh"
ROOT_LIST_BEFORE="$(ls -A / | sort | tr '\n' ' ')"
root_unchanged() { [ "$(ls -A / | sort | tr '\n' ' ')" = "$ROOT_LIST_BEFORE" ]; }

# -- I1: a temporary folder that cannot be made never turns into a path at the root ------------------------------------------------------
mkdir -p "$T_TMP/mktemp-fails"; printf '#!/usr/bin/env bash\nexit 1\n' >"$T_TMP/mktemp-fails/mktemp"; chmod +x "$T_TMP/mktemp-fails/mktemp"
preview_project nomk
export AGENTS_STORE_REGISTRY=https://skills.example.com AGENTS_STORE_TOKEN="$KEY_ENV"
HERE_DIR="$PWD"; mkdir -p "$T_TMP/decoy-cwd"; cd "$T_TMP/decoy-cwd" || exit 1
PATH="$T_TMP/mktemp-fails:$PATH" run_rootsafe "$SYNC" --dir "$P"
assert_eq "no temporary folder, dry run: exit 0 (the plan is still shown)" 0 "$RC"
assert_contains "no temporary folder, dry run: says the preview is skipped" "$OUT" "no private temporary folder"
assert_contains "no temporary folder, dry run: the plan is intact" "$OUT" "update: demo/alpha"
assert_eq "no temporary folder, dry run: nothing in the working folder" "" "$(ls -A "$T_TMP/decoy-cwd")"
check "no temporary folder, dry run: nothing new at the root" root_unchanged
PATH="$T_TMP/mktemp-fails:$PATH" run_rootsafe "$SYNC" --dir "$P" --yes
assert_eq "no temporary folder, --yes: the installs still run (exit 0)" 0 "$RC"
assert_contains "no temporary folder, --yes: says there is no summary" "$OUT" "no before-and-after summary"
assert_eq "no temporary folder, --yes: nothing in the working folder" "" "$(ls -A "$T_TMP/decoy-cwd")"
check "no temporary folder, --yes: nothing new at the root" root_unchanged
cd "$HERE_DIR" || exit 1
unset AGENTS_STORE_REGISTRY AGENTS_STORE_TOKEN

# -- I3: a marker that is a symlink is never read (no hang on /dev/zero, no foreign file's version) --------------------------------------
FOREIGN="$T_TMP/foreign.json"; printf '{"version": "FOREIGN-VERSION-777", "namespace": "evil", "slug": "evil"}\n' >"$FOREIGN"
mkdir -p "$T_TMP/foreign-dir"; printf '{"version": "FOREIGN-DIR-VERSION-888"}\n' >"$T_TMP/foreign-dir/metadata.json"
export AGENTS_STORE_REGISTRY=https://skills.example.com AGENTS_STORE_TOKEN="$KEY_ENV"
preview_project mz
FAKE_MARKER_LINK=/dev/zero run timeout 60 "$SYNC" --dir "$P"
assert_eq "a marker linked to /dev/zero: the dry run ends (exit 0, no timeout)" 0 "$RC"
assert_contains "a marker linked to /dev/zero: the version is unknown" "$OUT" "version: ?"
assert_contains "a marker linked to /dev/zero: the marker is listed as a symlink" "$OUT" ".skillhub/metadata.json (symlink to /dev/zero, not followed)"
preview_project mf
FAKE_MARKER_LINK="$FOREIGN" run timeout 60 "$SYNC" --dir "$P"
assert_eq "a marker linked to a foreign JSON file: exit 0" 0 "$RC"
assert_not_contains "a marker linked to a foreign JSON file: its version is not shown" "$OUT" "FOREIGN-VERSION-777"
assert_contains "a marker linked to a foreign JSON file: the version is unknown" "$OUT" "version: ?"
assert_contains "a marker linked to a foreign JSON file: the link is listed" "$OUT" "symlink to $FOREIGN, not followed"
preview_project md
FAKE_SKILLHUB_LINK="$T_TMP/foreign-dir" run timeout 60 "$SYNC" --dir "$P"
assert_eq "a marker folder that is a symlink: exit 0" 0 "$RC"
assert_not_contains "a marker folder that is a symlink: the version behind it is not shown" "$OUT" "FOREIGN-DIR-VERSION-888"
assert_contains "a marker folder that is a symlink: the link is listed" "$OUT" ".skillhub (symlink to $T_TMP/foreign-dir, not followed)"
unset AGENTS_STORE_REGISTRY AGENTS_STORE_TOKEN

# a project whose installed skill carries such a marker (a hostile git clone): the plan neither hangs nor believes it
new_project plink demo/alpha
mkdir -p "$P/.claude/skills/alpha/.skillhub"; printf -- '---\nname: alpha\ndescription: x\n---\n' >"$P/.claude/skills/alpha/SKILL.md"
ln -s /dev/zero "$P/.claude/skills/alpha/.skillhub/metadata.json"
run timeout 60 "$SYNC" --dir "$P"
assert_eq "an installed marker linked to /dev/zero: the plan ends with the conflict exit" 1 "$RC"
assert_contains "an installed marker linked to /dev/zero: reported as a conflict" "$OUT" "conflict: demo/alpha"
run timeout 60 "$STATUS" --dir "$P"
assert_eq "status ends too (no hang)" 0 "$RC"
new_project pforeign demo/alpha
mkdir -p "$P/.claude/skills/alpha/.skillhub"; printf -- '---\nname: alpha\ndescription: x\n---\n' >"$P/.claude/skills/alpha/SKILL.md"
ln -s "$FOREIGN" "$P/.claude/skills/alpha/.skillhub/metadata.json"
run timeout 60 "$SYNC" --dir "$P"
assert_not_contains "an installed marker linked to a foreign JSON file is not believed" "$OUT" "FOREIGN-VERSION-777"
assert_contains "an installed marker linked to a foreign JSON file: conflict" "$OUT" "conflict: demo/alpha"
# a huge marker is not fed to jq either
new_project pbig demo/alpha
mkdir -p "$P/.claude/skills/alpha/.skillhub"; printf -- '---\nname: alpha\ndescription: x\n---\n' >"$P/.claude/skills/alpha/SKILL.md"
{ printf '{"namespace":"demo","slug":"alpha","version":"1.0.0","pad":"'; head -c 600000 /dev/zero | tr '\0' 'a'; printf '"}\n'; } >"$P/.claude/skills/alpha/.skillhub/metadata.json"
run timeout 60 "$SYNC" --dir "$P"
assert_contains "an oversized marker is not read: conflict" "$OUT" "conflict: demo/alpha"

# -- I4: names and values from a download cannot forge lines, and invisible characters are removed --------------------------------------
d="$(mk_payload demo/evil 2.0.0)"; mkdir -p "$d/references"
printf -- '---\nname: evil\ndescription: demo\n---\nplain\n' >"$d/SKILL.md"
printf 'x\n' >"$d/references/$(printf 'evil\nversion: FORGED99')"
printf 'x\n' >"$d/references/$(printf 'x\nadded:     FORGED-ADDED')"
printf 'text with c1 \xc2\x9b[31m and bidi \xe2\x80\xae reversed \xe2\x81\xa6 isolate\n' >"$d/references/c1.md"
printf 'x\n' >"$d/references/$(printf 'bidi\xe2\x80\xaename.md')"
ln -s "$(printf '/tmp/target\nversion: FORGED-LINK')" "$d/references/lnk"
new_project evil demo/evil
export AGENTS_STORE_REGISTRY=https://skills.example.com AGENTS_STORE_TOKEN="$KEY_ENV"
run "$SYNC" --dir "$P"
unset AGENTS_STORE_REGISTRY AGENTS_STORE_TOKEN
assert_eq "a skill with hostile names: the dry run exits 0" 0 "$RC"
forged="$(printf '%s\n' "$OUT" | grep FORGED | grep -v 'evil\\nversion: FORGED99\|x\\nadded:     FORGED-ADDED\|target\\nversion: FORGED-LINK' | wc -l)"
assert_eq "no line is forged by a newline in a name or a link target" 0 "$forged"
assert_contains "the newline name is shown escaped" "$OUT" 'evil\nversion: FORGED99'
assert_eq "only the real version line starts a version line" 1 "$(printf '%s\n' "$OUT" | grep -c '^ *version:')"
assert_eq "no C1 control reaches the terminal" 0 "$(printf '%s' "$OUT" | LC_ALL=C grep -c "$(printf '\xc2\x9b')")"
assert_eq "no bidi override reaches the terminal" 0 "$(printf '%s' "$OUT" | LC_ALL=C grep -c "$(printf '\xe2\x80\xae')")"
assert_eq "no bidi isolate reaches the terminal" 0 "$(printf '%s' "$OUT" | LC_ALL=C grep -c "$(printf '\xe2\x81\xa6')")"
assert_contains "the text of the file is still shown without them" "$OUT" "text with c1 [31m and bidi  reversed  isolate"
# a version that is not a version cannot carry a line either (checked on the helper itself)
SC="$T_TMP/clean-text.sh"
cat >"$SC" <<'SCEOF'
. "$1/lib.sh"
sh_clean_text
SCEOF
assert_eq "sh_clean_text removes C1 controls" "ab" "$(printf 'a\xc2\x9bb' | bash "$SC" "$SCRIPTS")"
assert_eq "sh_clean_text removes bidi overrides and isolates" "abcd" "$(printf 'a\xe2\x80\xaeb\xe2\x81\xa7c\xe2\x80\x8ed' | bash "$SC" "$SCRIPTS")"
assert_eq "sh_clean_text keeps ordinary non-ASCII text" "café 日本" "$(printf 'café 日本' | bash "$SC" "$SCRIPTS")"
nested_c1="$(printf 'a\xc2\xc2\x9b\x9b2Jb' | bash "$SC" "$SCRIPTS")"
assert_eq "nested bytes cannot rebuild a C1 control" 0 "$(printf '%s' "$nested_c1" | LC_ALL=C grep -c "$(printf '\xc2\x9b')")"
nested_bidi="$(printf 'a\xe2\xe2\x80\x8e\x80\x8eb' | bash "$SC" "$SCRIPTS")"
assert_eq "nested bytes cannot rebuild a bidi control" 0 "$(printf '%s' "$nested_bidi" | LC_ALL=C grep -c "$(printf '\xe2\x80\x8e')")"
assert_eq "an invalid byte is shown as a mark, not passed on" 0 "$(printf 'a\xffb' | bash "$SC" "$SCRIPTS" | LC_ALL=C grep -c "$(printf '\xff')")"
assert_eq "zero-width and BOM characters are removed" "abc" "$(printf 'a\xe2\x80\x8bb\xef\xbb\xbfc' | bash "$SC" "$SCRIPTS")"
assert_eq "a long line is cut by characters, not in the middle of one" "$(printf 'я%.0s' $(seq 300))" "$(printf 'я%.0s' $(seq 400) | bash "$SC" "$SCRIPTS")"
assert_eq "without perl: ASCII only, every other byte a mark" "caf?? x" "$(printf 'caf\xc3\xa9 x' | SKILLHUB_NO_PERL=1 bash "$SC" "$SCRIPTS")"
# the preview CLI is cut off when it hangs (a registry that never answers must not freeze the dry run)
PC="$T_TMP/preview-cli.sh"
cat >"$PC" <<'SCEOF'
. "$1/lib.sh"
SH_CLI=(bash -c 'sleep 30' _); PV_REG=https://r.test; PV_TOKEN=""; SKILLHUB_PREVIEW_TIMEOUT=1
d="$(mktemp -d)"; sh_preview_cli "$d" "$d" x; rc=$?; rmdir "$d"; echo "rc=$rc"
SCEOF
t0=$(date +%s); pc_out="$(bash "$PC" "$SCRIPTS" 2>&1)"; t1=$(date +%s)
assert_contains "a hanging preview download returns a failure" "$pc_out" "rc=124"
check "and returns within a few seconds" test $((t1 - t0)) -lt 10
VC="$T_TMP/version-of.sh"
cat >"$VC" <<'SCEOF'
. "$1/lib.sh"
sh_marker_version "$2"
SCEOF
mkdir -p "$T_TMP/vm/.skillhub"; printf '{"version": "1.0\\nversion: FORGED-V"}\n' >"$T_TMP/vm/.skillhub/metadata.json"
assert_eq "a version with a newline is not a version" "?" "$(bash "$VC" "$SCRIPTS" "$T_TMP/vm")"
printf '{"version": "1.2.3-rc.1"}\n' >"$T_TMP/vm/.skillhub/metadata.json"
assert_eq "a real version is shown" "1.2.3-rc.1" "$(bash "$VC" "$SCRIPTS" "$T_TMP/vm")"

# -- the diff limits: big files, executables and scripts are always named ----------------------------------------------------------------------
d="$(mk_payload demo/big 2.0.0)"; mkdir -p "$d/references" "$d/scripts" "$d/bin"
printf -- '---\nname: big\ndescription: demo\n---\nbig\n' >"$d/SKILL.md"
head -c 300000 /dev/zero | tr '\0' 'a' >"$d/references/big.txt"; echo >>"$d/references/big.txt"
BIG_SHA="$(sha256sum "$d/references/big.txt" | cut -d' ' -f1)"
for n in $(seq -w 1 60); do printf 'line of file %s\nsecond line\n' "$n" >"$d/references/f$n.txt"; done
printf '#!/bin/sh\necho last\n' >"$d/scripts/zz-last.sh"
printf '#!/bin/sh\necho tool\n' >"$d/bin/zz-tool"; chmod +x "$d/bin/zz-tool"
new_project big demo/big
export AGENTS_STORE_REGISTRY=https://skills.example.com AGENTS_STORE_TOKEN="$KEY_ENV"
SKILLHUB_DIFF_LINES=40 run "$SYNC" --dir "$P"
unset AGENTS_STORE_REGISTRY AGENTS_STORE_TOKEN
assert_eq "a big skill: the dry run exits 0" 0 "$RC"
assert_contains "a file over 256 KB is named with its size" "$OUT" "references/big.txt"
assert_contains "a file over 256 KB is not diffed: its size is shown" "$OUT" "300001 bytes"
assert_contains "a file over 256 KB is not diffed: its sha256 is shown" "$OUT" "sha256 $BIG_SHA"
assert_not_contains "the content of the big file is not shown" "$OUT" "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
assert_contains "a script is named even when the diff is cut" "$OUT" "scripts/zz-last.sh"
assert_contains "an executable is named even when the diff is cut" "$OUT" "bin/zz-tool"
assert_contains "the section for scripts and executables exists" "$OUT" "executable or script files"
assert_contains "the diff says it was cut" "$OUT" "more lines"


t_summary
