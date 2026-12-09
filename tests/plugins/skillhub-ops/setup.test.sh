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

# -- --yes keeps the fields it does not manage (keyExpires, anything else) ------------------------------------------------
printf '{"registry": "https://skills.example.com", "keyExpires": "2027-01-01", "teamNote": "x"}\n' >"$SKILLHUB_CONFIG"
run "$SETUP" --registry https://skills.example.com --checkout "$T_TMP/co2" --yes
assert_eq "setup --yes keeps keyExpires" "2027-01-01" "$(jq -r .keyExpires "$SKILLHUB_CONFIG")"
assert_eq "setup --yes keeps a field it does not know" "x" "$(jq -r .teamNote "$SKILLHUB_CONFIG")"
assert_eq "and still writes what it manages" "$T_TMP/co2" "$(jq -r .checkout "$SKILLHUB_CONFIG")"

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

# ===================================== the signing key ================================================================
# The library publishes only signed commits: setup reports the key and prints the line for the administrator; it never creates a key.
EXPECTED_LINE="jane-laptop namespaces=\"git\" $(pub_line "$SIGN_KEY.pub")"
rm -f "$SKILLHUB_CONFIG"
before_keys="$(ls -A "$KEYS" | tr '\n' ' ')"
run "$SETUP" --registry https://skills.example.com --signing-key "$SIGN_KEY"
assert_eq "dry run with a signing key exits 0" 0 "$RC"
assert_contains "reports the key as present" "$OUT" "signing key: $SIGN_KEY (present)"
assert_contains "reports the fingerprint" "$OUT" "$(key_fpr "$SIGN_KEY.pub")"
assert_contains "prints the allowed-signers line for the administrator" "$OUT" "$EXPECTED_LINE"
assert_not_contains "never prints private key material" "$OUT" "PRIVATE KEY"
check "a dry run does not write the key into the config" test ! -e "$SKILLHUB_CONFIG"
run "$SETUP" --registry https://skills.example.com --signing-key "$SIGN_KEY" --yes
assert_eq "--yes with --signing-key exits 0" 0 "$RC"
assert_eq "the config holds signingKey" "$SIGN_KEY" "$(jq -r .signingKey "$SKILLHUB_CONFIG")"
run "$SETUP" --registry https://skills.example.com --yes
assert_eq "re-running without --signing-key keeps the key" "$SIGN_KEY" "$(jq -r .signingKey "$SKILLHUB_CONFIG")"
assert_contains "the key from the config is reported" "$OUT" "signing key: $SIGN_KEY (present)"
assert_contains "the line is printed from the config too" "$OUT" "$EXPECTED_LINE"
assert_eq "setup created no key file" "$before_keys" "$(ls -A "$KEYS" | tr '\n' ' ')"

# a key comment with control characters cannot carry them into the printed line
printf '%s %s %s\n' "$(cut -d' ' -f1 "$SIGN_KEY.pub")" "$(cut -d' ' -f2 "$SIGN_KEY.pub")" "$(printf 'evil\033[2Jname')" >"$KEYS/odd.pub"
run "$SETUP" --registry https://skills.example.com --signing-key "$KEYS/odd.pub"
assert_eq "no escape character in the printed line" 0 "$(printf '%s' "$OUT" | LC_ALL=C grep -c "$(printf '\033')")"
assert_contains "the label keeps only safe characters" "$OUT" "evil2Jname namespaces=\"git\""
rm -f "$KEYS/odd.pub"

printf '{"registry": "https://skills.example.com", "skillsRepo": "", "checkout": "", "signingKey": "%s"}\n' "$KEYS/not-created" >"$SKILLHUB_CONFIG"
run "$SETUP"
assert_eq "a missing key file is a report, not a failure" 0 "$RC"
assert_contains "reports the key as missing" "$OUT" "signing key: $KEYS/not-created (missing)"
assert_contains "says how to create it" "$OUT" "ssh-keygen -t ed25519 -f"
assert_not_contains "no allowed-signers line without a key" "$OUT" 'namespaces="git"'
check "setup did not create the missing key" test ! -e "$KEYS/not-created"

printf '{"registry": "https://skills.example.com", "skillsRepo": "", "checkout": ""}\n' >"$SKILLHUB_CONFIG"
run "$SETUP"
assert_contains "no signingKey: reported as not configured" "$OUT" "signing key: not configured"
assert_contains "no signingKey: says the library publishes only signed commits" "$OUT" "only signed commits"
assert_contains "no signingKey: how to put it into the config" "$OUT" "--signing-key"
run "$SETUP" --signing-key "bad key path"
assert_eq "a signing key path with a space is refused" 2 "$RC"

# a public key file (the private half is held by ssh-agent) is accepted and gives the same line
run "$SETUP" --signing-key "$SIGN_KEY.pub"
assert_contains "a public key file gives the line too" "$OUT" "$EXPECTED_LINE"

# -- review fixes: a temporary file that cannot be made stops the setup before the config is replaced ---------------------------------------
mkdir -p "$T_TMP/mktemp-fails"; printf '#!/usr/bin/env bash\nexit 1\n' >"$T_TMP/mktemp-fails/mktemp"; chmod +x "$T_TMP/mktemp-fails/mktemp"
rm -f "$SKILLHUB_CONFIG"
PATH="$T_TMP/mktemp-fails:$PATH" run_rootsafe "$SETUP" --registry https://skills.example.com --yes
assert_eq "no temporary file: exit 1" 1 "$RC"
assert_contains "no temporary file: says so" "$OUT" "could not make a temporary file"
assert_not_contains "no temporary file: no false success line" "$OUT" "config written"
check "no temporary file: no config was written" test ! -e "$SKILLHUB_CONFIG"

t_summary
