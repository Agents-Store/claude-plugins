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
  printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s", "signingKey": "%s"}\n' "$ORIGIN" "$CHECKOUT" "$SIGN_KEY" >"$SKILLHUB_CONFIG"
}
signed_ok() { # signed_ok REV : verifies a commit of origin against an allowed-signers list built from $SIGN_KEY.pub
  printf 'jane namespaces="git" %s\n' "$(pub_line "$SIGN_KEY.pub")" >"$T_TMP/allowed_signers"
  git --git-dir="$ORIGIN" -c gpg.format=ssh -c gpg.ssh.allowedSignersFile="$T_TMP/allowed_signers" verify-commit "$1"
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
assert_contains "prints a runnable rollback" "$OUT" "revert -S --no-edit"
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

# ===================================== review fixes =====================================================

last_rollback_line() { printf '%s\n' "$1" | awk '/^ROLLBACK$/ { getline; sub(/^  /, ""); l = $0 } END { print l }'; }

# -- I1: the checkout must not be ahead of origin; the upstream must be origin/main ------------------------------
new_env ahead
"$PUB" "$SRC" >/dev/null 2>&1
printf 'x\n' >"$CHECKOUT/stray.txt"; git -C "$CHECKOUT" add -A; git -C "$CHECKOUT" commit -q -m "local only"
before="$(origin_head)"
run "$PUB" "$SRC" --yes
assert_eq "checkout ahead of origin: exit 1" 1 "$RC"
assert_contains "checkout ahead: says ahead" "$OUT" "ahead"
assert_contains "checkout ahead: one-line recovery" "$OUT" "reset --hard origin/main"
assert_eq "checkout ahead: nothing pushed" "$before" "$(origin_head)"
new_env upstream
"$PUB" "$SRC" >/dev/null 2>&1
git -C "$CHECKOUT" remote add other "$ORIGIN"; git -C "$CHECKOUT" fetch -q other; git -C "$CHECKOUT" branch -q -u other/main
run "$PUB" "$SRC" --yes
assert_eq "upstream is not origin/main: exit 1" 1 "$RC"
assert_contains "upstream is not origin/main: says so" "$OUT" "origin/main"
git -C "$CHECKOUT" branch -q --unset-upstream
run "$PUB" "$SRC" --yes
assert_eq "no upstream: exit 1" 1 "$RC"
new_env pushref
"$PUB" "$SRC" >/dev/null 2>&1
printf '#!/usr/bin/env bash\ncat >"%s"\nexit 0\n' "$T_TMP/pushref.stdin" >"$CHECKOUT/.git/hooks/pre-push"; chmod +x "$CHECKOUT/.git/hooks/pre-push"
run "$PUB" "$SRC" --yes
assert_contains "the push sends HEAD to refs/heads/main" "$(cat "$T_TMP/pushref.stdin")" "HEAD "
assert_contains "the push targets refs/heads/main" "$(cat "$T_TMP/pushref.stdin")" " refs/heads/main "
new_env pushfail
"$PUB" "$SRC" >/dev/null 2>&1
printf '#!/usr/bin/env bash\nexit 1\n' >"$CHECKOUT/.git/hooks/pre-push"; chmod +x "$CHECKOUT/.git/hooks/pre-push"
run "$PUB" "$SRC" --yes
assert_eq "a push that fails twice: exit 1" 1 "$RC"
assert_contains "a push that fails twice: the same recovery as the rebase path" "$OUT" "reset --hard origin/main"
rm -f "$CHECKOUT/.git/hooks/pre-push"
run "$PUB" "$SRC" --yes
assert_eq "afterwards the ahead checkout is refused, never silently reused" 1 "$RC"
assert_contains "afterwards: says ahead" "$OUT" "ahead"

# -- I2: the checkout must come from the configured repository ---------------------------------------------------------
new_env remote
"$PUB" "$SRC" >/dev/null 2>&1
git init -q --bare "$T_TMP/remote/other.git"
printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s", "signingKey": "%s"}\n' "$T_TMP/remote/other.git" "$CHECKOUT" "$SIGN_KEY" >"$SKILLHUB_CONFIG"
run "$PUB" "$SRC" --yes
assert_eq "origin differs from skillsRepo: exit 1" 1 "$RC"
assert_contains "origin differs: prints the checkout's origin" "$OUT" "$ORIGIN"
assert_contains "origin differs: prints the configured repository" "$OUT" "other.git"

# -- I7: the file names, the sensitive files ----------------------------------------------------------------------------------
new_env names
run "$PUB" "$SRC"
assert_contains "CHANGE lists an added file by name" "$OUT" "skills/library/demo-skill/SKILL.md"
check "CHANGE marks it as added (A)" bash -c "printf '%s\n' \"\$1\" | grep -Eq '^ +A[[:space:]]+skills/library/demo-skill/SKILL.md'" _ "$OUT"
run "$PUB" "$SRC" --yes
printf 'more\n' >>"$SRC/references/notes.md"; rm "$SRC/SKILL.md.tmp" 2>/dev/null
printf '#!/bin/sh\n' >"$SRC/run.sh"
run "$PUB" "$SRC" --yes
chmod +x "$SRC/run.sh"; rm "$SRC/references/notes.md"
run "$PUB" "$SRC"
check "CHANGE marks a changed mode" bash -c "printf '%s\n' \"\$1\" | grep -q 'mode change 100644 => 100755'" _ "$OUT"
check "CHANGE marks a removed file (D)" bash -c "printf '%s\n' \"\$1\" | grep -Eq '^ +D[[:space:]]+skills/library/demo-skill/references/notes.md'" _ "$OUT"
check "the dry run left the checkout tree untouched" bash -c "[ -f '$CHECKOUT/skills/library/demo-skill/references/notes.md' ] && [ -z \"\$(git -C '$CHECKOUT' status --porcelain)\" ]"
for f in .env .env.local keys/server.pem deploy.key id_rsa id_rsa.pub id_ed25519 cert.p12 node_modules/x/index.js .DS_Store; do
  new_env sens
  mkdir -p "$(dirname "$SRC/$f")"; printf 'secret\n' >"$SRC/$f"
  run "$PUB" "$SRC" --yes
  assert_eq "sensitive file $f: exit 1" 1 "$RC"
  assert_contains "sensitive file $f: named" "$OUT" "$f"
done
new_env sens2
printf 'EXAMPLE=1\n' >"$SRC/.env.example"; printf 'secret\n' >"$SRC/.env"
run "$PUB" "$SRC"
assert_eq ".env is refused even in a dry run" 1 "$RC"
run "$PUB" "$SRC" --yes --allow-files
assert_eq "--allow-files publishes them" 0 "$RC"
new_env sens3
printf 'EXAMPLE=1\n' >"$SRC/.env.example"
run "$PUB" "$SRC" --yes
assert_eq ".env.example is not sensitive" 0 "$RC"

# -- I8: the last commit on the folder, and replacing someone's newer change ----------------------------------------------------------
new_env newer
GIT_COMMITTER_DATE="2026-06-01T12:00:00Z" GIT_AUTHOR_DATE="2026-06-01T12:00:00Z" run "$PUB" "$SRC" --yes --message "feat(skills): library/demo-skill v2 by Jane"
printf '{"registry":"x","namespace":"library","slug":"demo-skill","version":"1.0.0","installedAt":"2026-01-01T00:00:00Z"}\n' >"$SRC/.skillhub/metadata.json"
printf 'my local edit\n' >>"$SRC/SKILL.md"
before="$(origin_head)"
run "$PUB" "$SRC"
assert_eq "newer change: the dry run exits 0" 0 "$RC"
assert_contains "PRECHECK shows the last commit subject" "$OUT" "feat(skills): library/demo-skill v2 by Jane"
assert_contains "PRECHECK shows the last commit author" "$OUT" "Jane Doe"
assert_contains "newer change: loud warning" "$OUT" "you are replacing someone's newer change"
run "$PUB" "$SRC" --yes
assert_eq "newer change: --yes alone is refused" 1 "$RC"
assert_contains "newer change: names the flag" "$OUT" "--overwrite-newer"
assert_eq "newer change: nothing pushed" "$before" "$(origin_head)"
run "$PUB" "$SRC" --yes --overwrite-newer
assert_eq "newer change: --yes --overwrite-newer proceeds" 0 "$RC"
new_env notnewer
GIT_COMMITTER_DATE="2026-06-01T12:00:00Z" run "$PUB" "$SRC" --yes
printf '{"registry":"x","namespace":"library","slug":"demo-skill","version":"1.0.0","installedAt":"2099-01-01T00:00:00Z"}\n' >"$SRC/.skillhub/metadata.json"
printf 'my local edit\n' >>"$SRC/SKILL.md"
run "$PUB" "$SRC" --yes
assert_eq "installed after the last commit: no refusal" 0 "$RC"
assert_not_contains "installed after the last commit: no warning" "$OUT" "newer change"

# -- the printed ROLLBACK line after --yes undoes the commit ----------------------------------------------------------------------------
new_env rb
run "$PUB" "$SRC" --yes
RB="$(last_rollback_line "$OUT")"
assert_contains "rollback is a revert and a push of HEAD:main" "$RB" "push origin HEAD:main"
assert_contains "the registry copy stays: said plainly" "$OUT" "stays in the registry"
assert_contains "the registry copy: the removal command" "$OUT" "agents-store skill remove library/demo-skill --remote"
check "origin has the skill before the rollback" origin_has skills/library/demo-skill/SKILL.md
run_rollback "$RB" >/dev/null 2>&1
check "the executed rollback removed it from origin" bash -c "! git --git-dir='$ORIGIN' cat-file -e 'main:skills/library/demo-skill/SKILL.md'"
assert_contains "the printed rollback signs the revert with the same key" "$RB" "gpg.format=ssh"
assert_contains "the printed rollback names the signing key" "$RB" "$SIGN_KEY"
check "the revert commit made by the printed rollback is signed and verifies" bash -c "$(declare -f signed_ok pub_line); ORIGIN='$ORIGIN'; SIGN_KEY='$SIGN_KEY'; T_TMP='$T_TMP'; signed_ok main"
new_env rbdry
run "$PUB" "$SRC"
assert_not_contains "a dry run prints no placeholder rollback" "$OUT" "<commit-sha>"

# -- minor fixes -------------------------------------------------------------------------------------------------------------------------------
new_env crlf
sed -i 's/$/\r/' "$SRC/SKILL.md"
run "$PUB" "$SRC" --yes
assert_eq "CRLF frontmatter is accepted" 0 "$RC"
new_env quoted
mkdir -p "$T_TMP/quoted/with space"; cp -a "$SRC" "$T_TMP/quoted/with space/demo-skill"
run "$PUB" "$T_TMP/quoted/with space/demo-skill"
assert_contains "the APPLY line is shell-quoted" "$OUT" 'with\ space'
new_env meta
printf '{"examples": []}\n' >"$SRC/.skillhub/examples.json"
run "$PUB" "$SRC" --yes
check "only .skillhub/metadata.json is excluded (examples.json is published)" origin_has skills/library/demo-skill/.skillhub/examples.json
check "metadata.json is not published" bash -c "! git --git-dir='$ORIGIN' cat-file -e 'main:skills/library/demo-skill/.skillhub/metadata.json'"
new_env wording
run "$PUB" "$SRC"
assert_contains "dry-run wording tells the checkout was cloned or pulled locally" "$OUT" "cloned or pulled locally"

# ===================================== signed commits (the library publishes only signed commits) ======================
signing_refusal_ok() { # the refusal tells how to create a key, where to put it and why
  assert_contains "$1: says the library publishes only signed commits" "$OUT" "only signed commits"
  assert_contains "$1: shows how to create a key" "$OUT" "ssh-keygen -t ed25519 -f"
  assert_contains "$1: shows the config field" "$OUT" "signingKey"
}

# -- a signed commit is pushed and verifies ------------------------------------------------------------------------------
new_env sign
run "$PUB" "$SRC" --yes
assert_eq "signed publish exits 0" 0 "$RC"
check "the pushed commit carries an SSH signature" bash -c "git --git-dir='$ORIGIN' cat-file commit main | grep -q '^gpgsig -----BEGIN SSH SIGNATURE-----'"
check "the pushed commit verifies against the public half of the key" signed_ok main
assert_contains "the output names the key fingerprint" "$OUT" "$(key_fpr "$SIGN_KEY.pub")"
assert_contains "the output says the commit is signed" "$OUT" "signed"
make_key other-signer mallory
printf 'mallory namespaces="git" %s\n' "$(pub_line "$KEYS/other-signer.pub")" >"$T_TMP/allowed_other"
check "a list without the key does not accept the commit" bash -c "! git --git-dir='$ORIGIN' -c gpg.format=ssh -c gpg.ssh.allowedSignersFile='$T_TMP/allowed_other' verify-commit main"
check "the temporary allowed-signers file is gone" bash -c "[ -z \"\$(ls -A '$TMPDIR')\" ]"

# -- the dry run says what will happen -----------------------------------------------------------------------------------
new_env signdry
run "$PUB" "$SRC"
assert_eq "dry run with a key exits 0" 0 "$RC"
assert_contains "the plan names the key fingerprint" "$OUT" "$(key_fpr "$SIGN_KEY.pub")"
assert_contains "the plan says the commit will be signed" "$OUT" "will be SSH-signed"
assert_not_contains "the plan never prints the private key" "$OUT" "PRIVATE KEY"
new_env signdry2
printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s"}\n' "$ORIGIN" "$CHECKOUT" >"$SKILLHUB_CONFIG"
run "$PUB" "$SRC"
assert_eq "dry run without a key still works (exit 0)" 0 "$RC"
assert_contains "dry run without a key: the plan says --yes will refuse" "$OUT" "--yes will refuse"
for b in TARGET PRECHECK CHANGE BACKUP IMPACT VALIDATE ROLLBACK APPLY; do assert_contains "dry run without a key still prints $b" "$OUT" "$b"; done

# -- no key: --yes refuses before touching anything ----------------------------------------------------------------------------
new_env nokey
printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s"}\n' "$ORIGIN" "$CHECKOUT" >"$SKILLHUB_CONFIG"
before="$(origin_head)"
run "$PUB" "$SRC" --yes
assert_eq "no signingKey: --yes exits 1" 1 "$RC"
signing_refusal_ok "no signingKey"
assert_eq "no signingKey: nothing pushed" "$before" "$(origin_head)"
check "no signingKey: the checkout was not even cloned" test ! -e "$CHECKOUT"
new_env nokey2
printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s", "signingKey": "%s"}\n' "$ORIGIN" "$CHECKOUT" "$KEYS/not-created" >"$SKILLHUB_CONFIG"
before="$(origin_head)"
run "$PUB" "$SRC" --yes
assert_eq "signingKey names a missing file: --yes exits 1" 1 "$RC"
signing_refusal_ok "missing key file"
assert_contains "missing key file: names the path" "$OUT" "$KEYS/not-created"
assert_eq "missing key file: nothing pushed" "$before" "$(origin_head)"
check "missing key file: the checkout was not cloned" test ! -e "$CHECKOUT"
check "the script never creates the key itself" test ! -e "$KEYS/not-created"
new_env nokey3
printf 'this is not a key\n' >"$KEYS/garbage"
printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s", "signingKey": "%s"}\n' "$ORIGIN" "$CHECKOUT" "$KEYS/garbage" >"$SKILLHUB_CONFIG"
run "$PUB" "$SRC" --yes
assert_eq "a file that is not a key: --yes exits 1" 1 "$RC"
check "a file that is not a key: nothing was touched" test ! -e "$CHECKOUT"
ssh-keygen -q -t ed25519 -N 'secret-passphrase' -C locked -f "$KEYS/locked" </dev/null >/dev/null 2>&1; rm -f "$KEYS/locked.pub"
new_env nokey4
printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s", "signingKey": "%s"}\n' "$ORIGIN" "$CHECKOUT" "$KEYS/locked" >"$SKILLHUB_CONFIG"
run "$PUB" "$SRC" --yes
assert_eq "a locked private key without its .pub: --yes exits 1" 1 "$RC"
assert_contains "a locked private key: says the public half is needed" "$OUT" ".pub"

# -- ~ in signingKey is expanded --------------------------------------------------------------------------------------------------
new_env tilde
mkdir -p "$HOME/keys"; cp "$SIGN_KEY" "$HOME/keys/signer"; cp "$SIGN_KEY.pub" "$HOME/keys/signer.pub"; chmod 600 "$HOME/keys/signer"
printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s", "signingKey": "~/keys/signer"}\n' "$ORIGIN" "$CHECKOUT" >"$SKILLHUB_CONFIG"
run "$PUB" "$SRC" --yes
assert_eq "signingKey with ~ works" 0 "$RC"
check "signingKey with ~: the commit verifies" signed_ok main

# -- a signature that does not verify: the local commit is undone, nothing is pushed ---------------------------------------------
REAL_KEYGEN="$(command -v ssh-keygen)"
mkdir -p "$T_TMP/shim"
cat >"$T_TMP/shim/ssh-keygen" <<SHIM
#!/usr/bin/env bash
# Signs with another key whenever git asks for a signature: the commit is signed, but not by the configured key.
args=("\$@"); sign=0
for a in "\$@"; do [ "\$a" = sign ] && sign=1; done
if [ "\$sign" -eq 1 ]; then for i in "\${!args[@]}"; do [ "\${args[\$i]}" = -f ] && args[\$((i + 1))]="$KEYS/other-signer"; done; fi
exec "$REAL_KEYGEN" "\${args[@]}"
SHIM
chmod +x "$T_TMP/shim/ssh-keygen"
new_env badsig
"$PUB" "$SRC" >/dev/null 2>&1                          # dry run: clones the checkout
before="$(origin_head)"
PATH="$T_TMP/shim:$PATH" run "$PUB" "$SRC" --yes
assert_eq "a signature that does not verify: exit 1" 1 "$RC"
assert_contains "the message says the signature does not verify" "$OUT" "does not verify"
assert_contains "the message says the commit was undone" "$OUT" "undone"
assert_eq "a bad signature: nothing pushed" "$before" "$(origin_head)"
assert_eq "a bad signature: the checkout is back at origin" "$before" "$(git -C "$CHECKOUT" rev-parse HEAD)"
assert_eq "a bad signature: the checkout is clean" "" "$(git -C "$CHECKOUT" status --porcelain)"
check "a bad signature: the copied skill is gone from the checkout" test ! -e "$CHECKOUT/skills/library/demo-skill"
run "$PUB" "$SRC" --yes
assert_eq "afterwards a correct run publishes (the checkout was left reusable)" 0 "$RC"
check "afterwards the commit verifies" signed_ok main

# -- a rebase after a rejected push keeps the commit signed -------------------------------------------------------------------------
new_env signrace
"$PUB" "$SRC" >/dev/null 2>&1
race_hook signrace "other/file.txt"
run "$PUB" "$SRC" --yes
assert_eq "signed publish with a rejected push: exit 0" 0 "$RC"
assert_contains "signed publish with a rejected push: rebased once" "$OUT" "rebasing once"
check "the rebased tip is still signed and verifies" signed_ok main
check "the other commit is kept" origin_has other/file.txt

# -- the no-passphrase-prompt setting reaches only the signing steps, never the transport --------------------------------------
new_env askenv
"$PUB" "$SRC" >/dev/null 2>&1
race_hook askenv "other/ask.txt"
REAL_GIT="$(command -v git)"; mkdir -p "$T_TMP/gitshim"
cat >"$T_TMP/gitshim/git" <<SH
#!/usr/bin/env bash
printf '%s|%s\n' "\$*" "\${SSH_ASKPASS_REQUIRE:-unset}" >>"$T_TMP/gitshim.log"
exec "$REAL_GIT" "\$@"
SH
chmod +x "$T_TMP/gitshim/git"; : >"$T_TMP/gitshim.log"
PATH="$T_TMP/gitshim:$PATH" run "$PUB" "$SRC" --yes
assert_eq "askenv: published after one rebase" 0 "$RC"
check "askenv: the signed commit ran without a passphrase prompt" grep -Eq ' commit -S .*\|force$' "$T_TMP/gitshim.log"
check "askenv: the rebase that re-signs ran without a prompt" grep -Eq ' rebase .*\|force$' "$T_TMP/gitshim.log"
check "askenv: a push may still prompt (ssh key passphrase, host key, credentials)" bash -c "grep ' push ' '$T_TMP/gitshim.log' | grep -q '|unset\$' && ! grep ' push ' '$T_TMP/gitshim.log' | grep -q '|force\$'"
check "askenv: the fetch before the rebase may still prompt" bash -c "grep -E ' (fetch|pull) ' '$T_TMP/gitshim.log' | grep -q '|unset\$' && ! grep -E ' (fetch|pull) ' '$T_TMP/gitshim.log' | grep -q '|force\$'"
check "askenv: the rebased tip verifies" signed_ok main

# ===================================== review fixes (second round) ======================================================

# -- I1: a temporary folder that cannot be made stops the script; nothing is written at the root, in the cwd or in TMPDIR -------------
new_env notmp
"$PUB" "$SRC" >/dev/null 2>&1                                      # a dry run clones the checkout
mkdir -p "$T_TMP/decoy-cwd" "$T_TMP/mktemp-fails"
printf '#!/usr/bin/env bash\nexit 1\n' >"$T_TMP/mktemp-fails/mktemp"; chmod +x "$T_TMP/mktemp-fails/mktemp"
before="$(origin_head)"
HERE_DIR="$PWD"; cd "$T_TMP/decoy-cwd" || exit 1
PATH="$T_TMP/mktemp-fails:$PATH" run_rootsafe "$PUB" "$SRC" --yes
cd "$HERE_DIR" || exit 1
assert_eq "no temporary folder, --yes: exit 1" 1 "$RC"
assert_contains "no temporary folder, --yes: says so" "$OUT" "no temporary folder"
assert_eq "no temporary folder: nothing was written into the working folder" "" "$(ls -A "$T_TMP/decoy-cwd")"
assert_eq "no temporary folder: nothing pushed" "$before" "$(origin_head)"
cd "$T_TMP/decoy-cwd" || exit 1
PATH="$T_TMP/mktemp-fails:$PATH" run_rootsafe "$PUB" "$SRC"
cd "$HERE_DIR" || exit 1
assert_eq "no temporary folder, dry run: exit 1" 1 "$RC"
assert_contains "no temporary folder, dry run: says so" "$OUT" "no temporary folder"
for f in /new /tree /index /allowed_signers; do check "nothing was created at $f" test ! -e "$f"; done
assert_eq "a clean checkout is left behind" "" "$(git -C "$CHECKOUT" status --porcelain)"

# -- I2: the printed rollback is signed (see the rollback test above) -------------------------------------------------------------------

# -- relative signingKey is refused; the git version is checked; a missing ssh-keygen is a plan line ---------------------------------------
new_env rel
printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s", "signingKey": "keys/relative"}\n' "$ORIGIN" "$CHECKOUT" >"$SKILLHUB_CONFIG"
run "$PUB" "$SRC" --yes
assert_eq "relative signingKey: --yes exits 1" 1 "$RC"
assert_contains "relative signingKey: the message asks for an absolute path or ~/" "$OUT" "start with ~/"
check "relative signingKey: nothing was cloned" test ! -e "$CHECKOUT"
run "$PUB" "$SRC"
assert_eq "relative signingKey: the dry run exits 0" 0 "$RC"
assert_contains "relative signingKey: the plan says why --yes will refuse" "$OUT" "absolute path"

REAL_GIT="$(command -v git)"
mkdir -p "$T_TMP/gitshim"
fake_git_version() { # fake_git_version TEXT : a git that reports TEXT for --version and is the real one otherwise
  printf '#!/usr/bin/env bash\n[ "${1:-}" = --version ] && { echo "%s"; exit 0; }\nexec "%s" "$@"\n' "$1" "$REAL_GIT" >"$T_TMP/gitshim/git"; chmod +x "$T_TMP/gitshim/git"
}
new_env oldgit
fake_git_version "git version 2.33.1"
PATH="$T_TMP/gitshim:$PATH" run "$PUB" "$SRC" --yes
assert_eq "git older than 2.34: --yes exits 1" 1 "$RC"
check "git older than 2.34: nothing was cloned" test ! -e "$CHECKOUT"
PATH="$T_TMP/gitshim:$PATH" run "$PUB" "$SRC"
assert_eq "git older than 2.34: the dry run exits 0" 0 "$RC"
assert_contains "git older than 2.34: the plan says --yes will refuse" "$OUT" "--yes will refuse"
assert_contains "git older than 2.34: names the needed version" "$OUT" "2.34"
new_env oddgit
fake_git_version "git version unknown-build"
PATH="$T_TMP/gitshim:$PATH" run "$PUB" "$SRC" --yes
assert_eq "an unreadable git version: --yes exits 1" 1 "$RC"
assert_contains "an unreadable git version: says so" "$OUT" "cannot read the git version"
check "an unreadable git version: nothing was cloned" test ! -e "$CHECKOUT"
rm -f "$T_TMP/gitshim/git"
fake_git_version "git version 2.50.1 (Apple Git-155)"
new_env applegit
PATH="$T_TMP/gitshim:$PATH" run "$PUB" "$SRC"
assert_not_contains "a vendor suffix after the version is fine" "$OUT" "--yes will refuse"
rm -f "$T_TMP/gitshim/git"

# no ssh-keygen on PATH: reported in the plan, --yes refuses
mkdir -p "$T_TMP/nokeygen"
for c in bash env git jq tar awk sed grep cat head tail find sort mktemp mkdir cp rm mv date tr cut wc dirname basename realpath ls chmod readlink diff cmp xargs sha256sum stat tee sleep uniq printf true false ln touch; do
  b="$(command -v "$c" 2>/dev/null)" && [ -x "$b" ] && ln -sf "$b" "$T_TMP/nokeygen/$c"
done
new_env nokeygen
PATH="$T_TMP/nokeygen" run "$PUB" "$SRC" --yes
assert_eq "no ssh-keygen: --yes exits 1" 1 "$RC"
check "no ssh-keygen: nothing was cloned" test ! -e "$CHECKOUT"
PATH="$T_TMP/nokeygen" run "$PUB" "$SRC"
assert_eq "no ssh-keygen: the dry run still works (exit 0)" 0 "$RC"
assert_contains "no ssh-keygen: the plan says so" "$OUT" "ssh-keygen"
assert_contains "no ssh-keygen: the plan says --yes will refuse" "$OUT" "--yes will refuse"

# -- the signature is verified again after the rebase: a wrong second signature pushes nothing --------------------------------------------
cat >"$T_TMP/shim/ssh-keygen-second" <<SHIM
#!/usr/bin/env bash
# Signs correctly the first time git asks and with another key afterwards.
args=("\$@"); sign=0
for a in "\$@"; do [ "\$a" = sign ] && sign=1; done
if [ "\$sign" -eq 1 ]; then
  n=\$(cat "$T_TMP/second.count" 2>/dev/null || echo 0); echo \$((n + 1)) >"$T_TMP/second.count"
  if [ "\$n" -ge 1 ]; then for i in "\${!args[@]}"; do [ "\${args[\$i]}" = -f ] && args[\$((i + 1))]="$KEYS/other-signer"; done; fi
fi
exec "$REAL_KEYGEN" "\${args[@]}"
SHIM
mkdir -p "$T_TMP/shim2"; cp "$T_TMP/shim/ssh-keygen-second" "$T_TMP/shim2/ssh-keygen"; chmod +x "$T_TMP/shim2/ssh-keygen"
new_env rebasebad
"$PUB" "$SRC" >/dev/null 2>&1
race_hook rebasebad "other/file.txt"
rm -f "$T_TMP/second.count"
PATH="$T_TMP/shim2:$PATH" run "$PUB" "$SRC" --yes
assert_eq "a wrong signature after the rebase: exit 1" 1 "$RC"
assert_contains "a wrong signature after the rebase: says it does not verify" "$OUT" "does not verify"
assert_eq "a wrong signature after the rebase: origin keeps only the other commit" "feat: someone else" "$(git --git-dir="$ORIGIN" log -1 --format=%s main)"
check "a wrong signature after the rebase: our skill was not pushed" bash -c "! git --git-dir='$ORIGIN' cat-file -e 'main:skills/library/demo-skill/SKILL.md'"

# -- a refused push after signing points at the allowed-signers list -----------------------------------------------------------------------
new_env refused
"$PUB" "$SRC" >/dev/null 2>&1
printf '#!/usr/bin/env bash\necho "remote: commit is not signed by an allowed key" >&2\nexit 1\n' >"$CHECKOUT/.git/hooks/pre-push"; chmod +x "$CHECKOUT/.git/hooks/pre-push"
run "$PUB" "$SRC" --yes
assert_eq "a refused push: exit 1" 1 "$RC"
assert_contains "a refused push: the hint names the allowed-signers list" "$OUT" "allowed-signers"
assert_contains "a refused push: the hint shows the key fingerprint" "$OUT" "$(key_fpr "$SIGN_KEY.pub")"

# -- a locked key without an agent fails fast and leaves a clean checkout -------------------------------------------------------------------
cp "$KEYS/locked" "$KEYS/locked2"; ssh-keygen -y -P secret-passphrase -f "$KEYS/locked" >"$KEYS/locked2.pub" 2>/dev/null
new_env locked
printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s", "signingKey": "%s"}\n' "$ORIGIN" "$CHECKOUT" "$KEYS/locked2" >"$SKILLHUB_CONFIG"
"$PUB" "$SRC" >/dev/null 2>&1
before="$(origin_head)"
run timeout 60 setsid "$PUB" "$SRC" --yes
assert_eq "a locked key without an agent: exit 1 (no hang)" 1 "$RC"
assert_contains "a locked key without an agent: a clear message" "$OUT" "signed git commit failed"
assert_eq "a locked key: nothing pushed" "$before" "$(origin_head)"
assert_eq "a locked key: the checkout is clean" "" "$(git -C "$CHECKOUT" status --porcelain)"
assert_eq "a locked key: the checkout is at origin" "$before" "$(git -C "$CHECKOUT" rev-parse HEAD)"

# -- a signal during signing restores the checkout --------------------------------------------------------------------------------------------
mkdir -p "$T_TMP/shim3"
cat >"$T_TMP/shim3/ssh-keygen" <<SHIM
#!/usr/bin/env bash
for a in "\$@"; do [ "\$a" = sign ] && { echo started >"$T_TMP/signing.started"; sleep 30; exit 1; }; done
exec "$REAL_KEYGEN" "\$@"
SHIM
chmod +x "$T_TMP/shim3/ssh-keygen"
new_env sigterm
"$PUB" "$SRC" >/dev/null 2>&1
before="$(origin_head)"; rm -f "$T_TMP/signing.started"
PATH="$T_TMP/shim3:$PATH" setsid "$PUB" "$SRC" --yes >"$T_TMP/sigterm.out" 2>&1 &
sp=$!
for _ in $(seq 1 100); do [ -e "$T_TMP/signing.started" ] && break; sleep 0.1; done
kill -TERM -- "-$sp" 2>/dev/null
wait "$sp" 2>/dev/null
assert_eq "a signal during signing: the checkout is clean" "" "$(git -C "$CHECKOUT" status --porcelain)"
assert_eq "a signal during signing: the checkout is at origin" "$before" "$(git -C "$CHECKOUT" rev-parse HEAD)"
check "a signal during signing: the copied skill is gone from the checkout" test ! -e "$CHECKOUT/skills/library/demo-skill"
assert_eq "a signal during signing: no temporary folder is left" "" "$(ls -A "$TMPDIR")"
check "the stub died with the run" bash -c "! kill -0 -- -$sp 2>/dev/null"

# -- a public key file plus ssh-agent signs --------------------------------------------------------------------------------------------------
if command -v ssh-agent >/dev/null 2>&1 && command -v ssh-add >/dev/null 2>&1; then
  eval "$(ssh-agent -s -a "$T_TMP/agent.sock")" >/dev/null
  T_AGENT_PID="$SSH_AGENT_PID"
  ssh-add -q "$SIGN_KEY" 2>/dev/null
  new_env agent
  printf '{"registry": "https://skills.example.com", "skillsRepo": "%s", "checkout": "%s", "signingKey": "%s"}\n' "$ORIGIN" "$CHECKOUT" "$SIGN_KEY.pub" >"$SKILLHUB_CONFIG"
  run "$PUB" "$SRC" --yes
  assert_eq "a .pub signingKey with ssh-agent: exit 0" 0 "$RC"
  check "a .pub signingKey with ssh-agent: the commit verifies" signed_ok main
  kill "$SSH_AGENT_PID" 2>/dev/null; T_AGENT_PID=""; unset SSH_AGENT_PID SSH_AUTH_SOCK
fi

t_summary
