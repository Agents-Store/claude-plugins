#!/usr/bin/env bash
# skillhub-setup.sh [--registry URL] [--skills-repo URL] [--checkout PATH] [--signing-key PATH] [--yes]
# Checks node, npm and the agents-store CLI, writes the machine config, reports the signing key of the publish
# (and prints the allowed-signers line for the library administrator; it never creates a key), explains how to
# store a key and asks the registry who you are (read-only). Dry run unless --yes.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

usage() { echo "usage: skillhub-setup.sh [--registry URL] [--skills-repo URL] [--checkout PATH] [--signing-key PATH] [--yes]" >&2; exit 2; }

REGISTRY_ARG=""; REPO_ARG=""; CHECKOUT_ARG=""; SIGNING_ARG=""; YES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --registry) [ $# -ge 2 ] || usage; REGISTRY_ARG="$2"; shift 2 ;;
    --skills-repo) [ $# -ge 2 ] || usage; REPO_ARG="$2"; shift 2 ;;
    --checkout) [ $# -ge 2 ] || usage; CHECKOUT_ARG="$2"; shift 2 ;;
    --signing-key) [ $# -ge 2 ] || usage; SIGNING_ARG="$2"; shift 2 ;;
    --yes) YES=1; shift ;;
    --token|--key|sk_*) sh_die 2 "never pass a key to this script; store it with: agents-store auth set <key>" ;;
    *) usage ;;
  esac
done
case "$REGISTRY_ARG$REPO_ARG$CHECKOUT_ARG$SIGNING_ARG" in *sk_[A-Za-z0-9]*) sh_die 2 "that looks like a key; never pass a key to this script" ;; esac

if [ -n "$REGISTRY_ARG" ]; then
  [[ "$REGISTRY_ARG" =~ ^https://[^[:space:]]+$ ]] || sh_die 2 "--registry must be an https:// URL: the key is sent to it"
fi
if [ -n "$REPO_ARG" ]; then
  [[ "$REPO_ARG" =~ ^[^[:space:]-][^[:space:]]*$ ]] || sh_die 2 "--skills-repo must be a git URL or path without spaces"
fi
if [ -n "$CHECKOUT_ARG" ]; then
  [[ "$CHECKOUT_ARG" =~ ^[^[:space:]-][^[:space:]]*$ ]] || sh_die 2 "--checkout must be a path without spaces"
fi

if [ -n "$SIGNING_ARG" ]; then
  [[ "$SIGNING_ARG" =~ ^[^[:space:]-][^[:space:]]*$ ]] || sh_die 2 "--signing-key must be a path without spaces"
fi

sh_need jq
CFG_FILE="$(sh_config_file)"
sh_load_config
REGISTRY="${REGISTRY_ARG:-${CFG_REGISTRY:-https://skills.agents.store}}"
SKILLS_REPO="${REPO_ARG:-$CFG_SKILLS_REPO}"
[[ "$REGISTRY" =~ ^https://[^[:space:]]+$ ]] || sh_die 2 "the registry '$REGISTRY' is not an https:// URL: the key is sent to it; fix it with --registry"
TS="$(date +%Y%m%dT%H%M%S)-$$"
BACKUP="$CFG_FILE.bak.$TS"
CHECKOUT_RAW="${CHECKOUT_ARG:-}"
if [ -z "$CHECKOUT_RAW" ]; then
  if [ -f "$CFG_FILE" ]; then CHECKOUT_RAW="$(jq -r '.checkout // ""' "$CFG_FILE")"; fi
fi

# The signing key of the publish: the argument, else the config. Only reported here, never created.
SIGNING_RAW="$SIGNING_ARG"
if [ -z "$SIGNING_RAW" ] && [ -f "$CFG_FILE" ]; then SIGNING_RAW="$(jq -r '.signingKey // ""' "$CFG_FILE")"; fi
SK_STATE="unset"; SIGN_NOTE="signing key: not configured"
if [ -n "$SIGNING_RAW" ]; then
  if ! command -v ssh-keygen >/dev/null 2>&1; then
    SK_STATE="no-tool"; SIGN_NOTE="signing key: $SIGNING_RAW (cannot be checked: ssh-keygen is missing)"
  elif sh_signing_key_info "$(sh_expand_home "$SIGNING_RAW")"; then
    SIGN_NOTE="signing key: $SIGNING_RAW (present), fingerprint $SK_FPR"
  elif [ "$SK_STATE" = missing ]; then
    SIGN_NOTE="signing key: $SIGNING_RAW (missing)"
  else
    SIGN_NOTE="signing key: $SIGNING_RAW (not a usable SSH key: a locked private key needs its public half next to it as <key>.pub)"
  fi
fi

NODE_V="missing"; NPM_V="missing"
command -v node >/dev/null 2>&1 && NODE_V="$(node --version 2>/dev/null || echo unknown)"
command -v npm >/dev/null 2>&1 && NPM_V="$(npm --version 2>/dev/null || echo unknown)"
CLI_BIN="${AGENTS_STORE_CLI:-agents-store}"
CLI_STATE="missing"
if command -v "$CLI_BIN" >/dev/null 2>&1; then CLI_STATE="present"; fi

sh_block TARGET \
  "machine config: $CFG_FILE" \
  "registry: $REGISTRY" \
  "skills repository: ${SKILLS_REPO:-<not set>}" \
  "local checkout: ${CHECKOUT_RAW:-<not set>}"
sh_block PRECHECK \
  "node: $NODE_V" "npm: $NPM_V" "agents-store CLI: $CLI_STATE" \
  "config file: $([ -f "$CFG_FILE" ] && echo present || echo absent)" \
  "$SIGN_NOTE"
CHANGE_LINES=()
[ "$CLI_STATE" = missing ] && CHANGE_LINES+=("install the CLI with: npm install -g agents-store@^0.2.0")
CHANGE_LINES+=("write the config file with registry, skillsRepo, checkout${SIGNING_RAW:+ and signingKey}")
sh_block CHANGE "${CHANGE_LINES[@]}"
if [ -f "$CFG_FILE" ]; then
  sh_block BACKUP "the previous config is copied to $BACKUP before it is replaced" "no key is read or written by this script"
else
  sh_block BACKUP "no config exists yet, nothing to back up" "no key is read or written by this script"
fi
IMPACT_LINES=("this machine: writes the config file that the other scripts of the plugin read")
[ "$CLI_STATE" != missing ] || IMPACT_LINES+=("with --yes the CLI is installed globally with npm: this changes this machine's global node packages")
IMPACT_LINES+=("the registry is contacted only after --yes: whoami sends the stored key to $REGISTRY" "no git remote is touched")
sh_block IMPACT "${IMPACT_LINES[@]}"
sh_block VALIDATE "agents-store whoami --registry $REGISTRY runs at the end of --yes (read-only)"
if [ -f "$CFG_FILE" ]; then
  sh_block ROLLBACK "mv -- $(sh_q "$BACKUP" "$CFG_FILE")"
else
  sh_block ROLLBACK "rm -- $(sh_q "$CFG_FILE")"
fi
APPLY_LINE="skillhub-setup.sh"
[ -z "$REGISTRY_ARG" ] || APPLY_LINE="$APPLY_LINE --registry $(sh_q "$REGISTRY_ARG")"
[ -z "$REPO_ARG" ] || APPLY_LINE="$APPLY_LINE --skills-repo $(sh_q "$REPO_ARG")"
[ -z "$CHECKOUT_ARG" ] || APPLY_LINE="$APPLY_LINE --checkout $(sh_q "$CHECKOUT_ARG")"
[ -z "$SIGNING_ARG" ] || APPLY_LINE="$APPLY_LINE --signing-key $(sh_q "$SIGNING_ARG")"
sh_block APPLY "$APPLY_LINE --yes"
[ "$CLI_STATE" != missing ] || printf '\nnpm: if this run installs the CLI, remove it separately with: npm uninstall -g agents-store\n'

if [ "$YES" -eq 1 ]; then
  if [ "$CLI_STATE" = missing ]; then
    command -v npm >/dev/null 2>&1 || sh_die 1 "npm is missing; install Node.js first, then re-run"
    echo; echo "installing agents-store ..."
    npm install -g "agents-store@^0.2.0" </dev/null 2>&1 | sh_mask || sh_die 1 "npm install -g agents-store failed"
    CLI_STATE=present
  fi
  mkdir -p "$(dirname "$CFG_FILE")"
  [ ! -f "$CFG_FILE" ] || cp -p -- "$CFG_FILE" "$BACKUP"
  tmp="$(mktemp "$CFG_FILE.XXXXXX")" && [ -n "$tmp" ] && [ -f "$tmp" ] || sh_die 1 "could not make a temporary file next to $CFG_FILE; the config was not changed"
  # Merge into the existing object: fields this script does not manage (keyExpires, a team's own) survive.
  OLD_JSON='{}'; [ ! -f "$CFG_FILE" ] || OLD_JSON="$(jq -c 'if type == "object" then . else {} end' "$CFG_FILE" 2>/dev/null || echo '{}')"
  if ! jq -n --argjson old "$OLD_JSON" --arg r "$REGISTRY" --arg s "$SKILLS_REPO" --arg c "$CHECKOUT_RAW" --arg k "$SIGNING_RAW" \
    '($old | del(.signingKey)) + {registry: $r, skillsRepo: $s, checkout: $c} + (if $k == "" then {} else {signingKey: $k} end)' >"$tmp" || ! mv -- "$tmp" "$CFG_FILE"; then
    rm -f -- "$tmp"
    sh_die 1 "could not write $CFG_FILE; the config was not changed"
  fi
  echo; echo "config written: $CFG_FILE"
else
  echo; echo "dry run: nothing was installed or written. Re-run with --yes to apply."
fi

echo
echo "Signing key for publishing (the library publishes only signed commits; this script never creates a key):"
if [ "$SK_STATE" = ok ]; then
  echo "  $SIGN_NOTE"
  echo "  give this line to the library administrator, who adds it to the allowed-signers list:"
  echo "  $(sh_allowed_signers_line)"
else
  echo "  $SIGN_NOTE"
  sh_signing_key_howto | sed 's/^/  /'
fi

echo
echo "Store your key (it is never passed to this script):"
echo "  1. open $REGISTRY/dashboard/tokens and create a key (read-only is enough to install skills)"
echo "  2. run: agents-store auth set <key> --registry $REGISTRY"

if [ "$YES" -eq 1 ] && [ "$CLI_STATE" = present ]; then
  CFG_REGISTRY="$REGISTRY"; sh_cli_init
  echo; echo "agents-store whoami --registry $REGISTRY (read-only):"
  if sh_whoami; then sh_say "$SH_OUT"; else sh_say "$SH_OUT"; echo "whoami failed: no valid key is stored yet (see above)."; fi
fi
