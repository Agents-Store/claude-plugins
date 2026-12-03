#!/usr/bin/env bash
# Tests of skillhub-publish.sh against a local bare repository (no network, no registry).
set -u
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
PUB="$SCRIPTS/skillhub-publish.sh"

new_env() { # a fresh origin, config and skill source; sets ORIGIN CHECKOUT SRC
  local n="$1"
  ORIGIN="$T_TMP/$n/origin.git"; CHECKOUT="$T_TMP/$n/checkout"; SRC="$T_TMP/$n/src/demo-skill"
  mkdir -p "$T_TMP/$n/src"
  git init -q --bare "$ORIGIN"
  local seed="$T_TMP/$n/seed"
  git clone -q "$ORIGIN" "$seed" 2>/dev/null
  printf '{"shared": "library", "clients": ["acme-corp", "demo-client"]}\n' >"$seed/shelves.json"
  mkdir -p "$seed/skills/library" "$seed/skills/acme-corp"
  : >"$seed/skills/library/.gitkeep"; : >"$seed/skills/acme-corp/.gitkeep"
  git -C "$seed" add -A && git -C "$seed" commit -q -m "chore: seed" && git -C "$seed" push -q origin main
  mkdir -p "$SRC/references" "$SRC/.skillhub"
  printf -- '---\nname: demo-skill\ndescription: A demo skill that greets Example Inc.\n---\n\n# Demo\nHello.\n' >"$SRC/SKILL.md"
  printf 'reference text\n' >"$SRC/references/notes.md"
  printf '{"registry":"x","namespace":"library","slug":"demo-skill","version":"1.0.0"}\n' >"$SRC/.skillhub/metadata.json"
  printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s"}\n' "$ORIGIN" "$CHECKOUT" >"$SKILLHUB_CONFIG"
}
origin_head() { git --git-dir="$ORIGIN" rev-parse main; }
origin_has() { git --git-dir="$ORIGIN" cat-file -e "main:$1" 2>/dev/null; }

# -- 1. a dry run changes nothing ------------------------------------------------------
new_env dry
before="$(origin_head)"
run "$PUB" "$SRC"
assert_eq "dry run exits 0" 0 "$RC"
for b in TARGET PRECHECK CHANGE BACKUP IMPACT VALIDATE ROLLBACK APPLY; do assert_contains "dry run prints $b" "$OUT" "$b"; done
assert_contains "dry run says it is a dry run" "$OUT" "dry run"
assert_eq "dry run leaves origin untouched" "$before" "$(origin_head)"
check "dry run copies nothing into the checkout" test ! -e "$CHECKOUT/skills/library/demo-skill"
assert_eq "dry run makes no commit in the checkout" "$before" "$(git -C "$CHECKOUT" rev-parse HEAD)"
assert_contains "dry run names the target path" "$OUT" "skills/library/demo-skill"

# -- 2. --yes commits and pushes the right path -------------------------------------------
run "$PUB" "$SRC" --yes
assert_eq "--yes exits 0" 0 "$RC"
check "origin has SKILL.md under skills/<shelf>/<name>" origin_has skills/library/demo-skill/SKILL.md
check "origin has the references" origin_has skills/library/demo-skill/references/notes.md
check ".skillhub is not published" bash -c "! git --git-dir='$ORIGIN' cat-file -e 'main:skills/library/demo-skill/.skillhub/metadata.json'"
assert_eq "default commit message" "feat(skills): library/demo-skill" "$(git --git-dir="$ORIGIN" log -1 --format=%s main)"
assert_contains "mentions the delay of the registry" "$OUT" "within a few minutes"
assert_contains "prints a runnable rollback" "$OUT" "revert --no-edit"
run "$PUB" "$SRC" --yes
assert_contains "a second identical publish is a no-op" "$OUT" "nothing to publish"
printf 'more\n' >>"$SRC/references/notes.md"
run "$PUB" "$SRC" --yes --message "fix(skills): clarify notes"
assert_eq "--message sets the commit subject" "fix(skills): clarify notes" "$(git --git-dir="$ORIGIN" log -1 --format=%s main)"
rm "$SRC/references/notes.md"
run "$PUB" "$SRC" --yes
check "a removed file disappears from the repository" bash -c "! git --git-dir='$ORIGIN' cat-file -e 'main:skills/library/demo-skill/references/notes.md'"

# -- 3. the client-name guard ------------------------------------------------------------------
new_env guard
printf '\nThis was built for ACME-CORP originally.\n' >>"$SRC/SKILL.md"
before="$(origin_head)"
run "$PUB" "$SRC" --yes
assert_eq "client name on the shared shelf: exit 3" 3 "$RC"
assert_contains "the refusal names the shelf" "$OUT" "acme-corp"
assert_eq "nothing was pushed" "$before" "$(origin_head)"
run "$PUB" "$SRC" --yes --allow-client-names
assert_eq "--allow-client-names publishes" 0 "$RC"
new_env guard2
printf '\nbuilt for acme-corp\n' >>"$SRC/SKILL.md"
run "$PUB" "$SRC" --yes --shelf acme-corp
assert_eq "the client's own shelf is not guarded" 0 "$RC"
check "published under the client shelf" origin_has skills/acme-corp/demo-skill/SKILL.md
new_env guard3
printf '\nthe acme-corporate style guide\n' >>"$SRC/SKILL.md"
run "$PUB" "$SRC"
assert_eq "a longer word is not a match" 0 "$RC"

# -- 4. a rejected push is rebased once -----------------------------------------------------
# A pre-push hook in the checkout lets "someone else" push first, once; the real push is then rejected.
race_hook() { # race_hook FILE-TO-WRITE
  git clone -q "$ORIGIN" "$T_TMP/$1.other" 2>/dev/null
  cat >"$CHECKOUT/.git/hooks/pre-push" <<H
#!/usr/bin/env bash
n=\$(cat "$T_TMP/$1.count" 2>/dev/null || echo 0); echo \$((n + 1)) >"$T_TMP/$1.count"
if [ "\$n" -eq 0 ]; then
  cd "$T_TMP/$1.other" && git pull -q origin main && mkdir -p "\$(dirname "$2")" && echo other >"$2" \
    && git add -A && git commit -q -m "feat: someone else" && git push -q origin main
fi
exit 0
H
  chmod +x "$CHECKOUT/.git/hooks/pre-push"
}
new_env race
"$PUB" "$SRC" >/dev/null 2>&1                      # dry run: clones the checkout
race_hook race "other/file.txt"
run "$PUB" "$SRC" --yes
assert_eq "rejected push: exit 0 after one rebase" 0 "$RC"
assert_contains "tells about the rebase" "$OUT" "rebasing once"
check "our skill is on origin" origin_has skills/library/demo-skill/SKILL.md
check "the other commit is kept" origin_has other/file.txt
assert_eq "history is linear (no merge commit)" 0 "$(git --git-dir="$ORIGIN" rev-list --merges main | wc -l | tr -d ' ')"
assert_eq "pushed exactly twice" 2 "$(cat "$T_TMP/race.count")"

# -- 5. a rebase conflict aborts with exit 1 ---------------------------------------------------
new_env conflict
"$PUB" "$SRC" >/dev/null 2>&1
race_hook conflict "skills/library/demo-skill/SKILL.md"
run "$PUB" "$SRC" --yes
assert_eq "rebase conflict: exit 1" 1 "$RC"
assert_contains "clear message about the abort" "$OUT" "rebase was aborted"
check "no rebase is left in progress" bash -c "[ ! -d '$CHECKOUT/.git/rebase-merge' ] && [ ! -d '$CHECKOUT/.git/rebase-apply' ]"
assert_eq "origin keeps the other commit as its head" "feat: someone else" "$(git --git-dir="$ORIGIN" log -1 --format=%s main)"

# -- 6. validation -----------------------------------------------------------------------------
new_env sym
ln -s /nonexistent-target "$SRC/link"
run "$PUB" "$SRC" --yes
assert_eq "symlink: exit 1" 1 "$RC"
assert_contains "symlink: says so" "$OUT" "symlink"
new_env badname
sed -i 's/^name: demo-skill/name: Bad_Name/' "$SRC/SKILL.md"
run "$PUB" "$SRC"
assert_eq "invalid skill name: exit 1" 1 "$RC"
new_env nodesc
printf -- '---\nname: demo-skill\n---\n' >"$SRC/SKILL.md"
run "$PUB" "$SRC"
assert_eq "missing description: exit 1" 1 "$RC"
new_env shelf
run "$PUB" "$SRC" --shelf nobody
assert_eq "unknown shelf: exit 1" 1 "$RC"
assert_contains "unknown shelf: names the known ones" "$OUT" "library"
new_env tok
printf '{"registry": "https://skills.example.com", "skillsRepo": "file://user:sk_live_secret99@example.com/none.git", "checkout": "%s"}\n' "$T_TMP/tok/never" >"$SKILLHUB_CONFIG"
run "$PUB" "$SRC"
assert_not_contains "a token inside the repository URL is masked" "$OUT" "sk_live_secret99"

t_summary
