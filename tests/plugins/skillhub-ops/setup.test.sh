#!/usr/bin/env bash
# Tests of skillhub-setup.sh: dry run by default, the config, and a key is never accepted. No network.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
SETUP="$SCRIPTS/skillhub-setup.sh"
rm -f "$SKILLHUB_CONFIG"; : >"$FAKE_LOG"

run "$SETUP" --registry https://skills.example.com --skills-repo git@example.com:acme/skills.git --checkout "$T_TMP/co"
assert_eq "dry run exits 0" 0 "$RC"
check "dry run writes no config" test ! -e "$SKILLHUB_CONFIG"
assert_contains "the key hint names the registry" "$OUT" "agents-store auth set <key> --registry https://skills.example.com"
assert_not_contains "no recommendation of agents-store login" "$OUT" "agents-store login"
assert_eq "a dry run makes no registry call at all" "" "$(cat "$FAKE_LOG")"
assert_contains "IMPACT is honest about the registry" "$OUT" "the registry is contacted only after --yes"
run "$SETUP" --registry https://skills.example.com --skills-repo git@example.com:acme/skills.git --checkout "$T_TMP/co" --yes
assert_eq "--yes exits 0" 0 "$RC"
assert_eq "config registry" "https://skills.example.com" "$(jq -r .registry "$SKILLHUB_CONFIG")"
assert_eq "config skillsRepo" "git@example.com:acme/skills.git" "$(jq -r .skillsRepo "$SKILLHUB_CONFIG")"
assert_eq "config checkout" "$T_TMP/co" "$(jq -r .checkout "$SKILLHUB_CONFIG")"
run "$SETUP" --registry https://skills.example.com --yes
assert_eq "re-running keeps the repository setting" "git@example.com:acme/skills.git" "$(jq -r .skillsRepo "$SKILLHUB_CONFIG")"
check "the previous config is kept in a timestamped backup" bash -c "ls '$SKILLHUB_CONFIG'.bak.* >/dev/null 2>&1"
for bad in "--token sk_live_abc123" "sk_live_abc123" "--key x"; do
  # shellcheck disable=SC2086
  run "$SETUP" $bad
  assert_eq "a key argument is refused ($bad)" 2 "$RC"
  assert_not_contains "the refused key is not echoed ($bad)" "$OUT" "abc123"
done
run "$SETUP" --registry "not a url"
assert_eq "a bad registry URL is refused" 2 "$RC"

# -- --yes: whoami after the config exists, against the configured registry ---------------------------------------
: >"$FAKE_LOG"
AGENTS_STORE_REGISTRY=https://other.example.com run "$SETUP" --registry https://skills.example.com --yes
assert_contains "whoami runs after --yes" "$(cat "$FAKE_LOG")" "argv=whoami|--registry|https://skills.example.com| "
assert_not_contains "whoami ignores the registry of the environment" "$(cat "$FAKE_LOG")" "registry=https://other.example.com"

# -- https only ---------------------------------------------------------------------------------------------------------
run "$SETUP" --registry http://skills.example.com
assert_eq "an http registry is refused" 2 "$RC"
printf '{"registry": "http://skills.example.com", "skillsRepo": "", "checkout": ""}\n' >"$SKILLHUB_CONFIG"
run "$SETUP" --skills-repo git@example.com:acme/skills.git
assert_eq "an http registry from the old config is refused too" 2 "$RC"

# -- the CLI install uses a version range ------------------------------------------------------------------------------------
mkdir -p "$T_TMP/bin"; : >"$T_TMP/npm.log"
printf '#!/usr/bin/env bash\nprintf "%%s|" "$@" >>"%s"\n' "$T_TMP/npm.log" >"$T_TMP/bin/npm"; chmod +x "$T_TMP/bin/npm"
rm -f "$SKILLHUB_CONFIG"
PATH="$T_TMP/bin:$PATH" AGENTS_STORE_CLI=agents-store-not-installed run "$SETUP" --registry https://skills.example.com --yes
assert_contains "npm installs a ranged version" "$(cat "$T_TMP/npm.log")" "install|-g|agents-store@^0.2.0|"
assert_contains "npm uninstall is named separately" "$OUT" "npm uninstall -g agents-store"

# -- the printed ROLLBACK line restores the previous config ----------------------------------------------------------------
rm -f "$SKILLHUB_CONFIG"; rm -f "$SKILLHUB_CONFIG".bak.*
run "$SETUP" --registry https://skills.example.com --skills-repo git@example.com:acme/one.git --yes
RB="$(rollback_line "$OUT")"
check "a first setup: the rollback line removes the new config" bash -c "$RB && [ ! -e '$SKILLHUB_CONFIG' ]"
run "$SETUP" --registry https://skills.example.com --skills-repo git@example.com:acme/one.git --yes
sleep 1
run "$SETUP" --registry https://skills.example.com --skills-repo git@example.com:acme/two.git --yes
RB="$(rollback_line "$OUT")"
assert_eq "the config was changed" "git@example.com:acme/two.git" "$(jq -r .skillsRepo "$SKILLHUB_CONFIG")"
run_rollback "$RB" >/dev/null 2>&1
assert_eq "the executed rollback restored the previous config" "git@example.com:acme/one.git" "$(jq -r .skillsRepo "$SKILLHUB_CONFIG")"
case "$RB" in *"<"*|*"("*) bad "the rollback line has no placeholder or parenthetical" "$RB" ;; *) ok "the rollback line has no placeholder or parenthetical" ;; esac

t_summary
