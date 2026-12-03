#!/usr/bin/env bash
# shellcheck disable=SC2034,SC2088
# Shared helpers of the skillhub-ops scripts. Sourced, never run on its own.
# Nothing here prints a token: every line shown to the user goes through sh_mask.

SH_ENTRY_RE='^[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9._-]*$'
SH_VERSION_RE='^[0-9A-Za-z][0-9A-Za-z._-]*$'
SH_SKILL_NAME_RE='^[a-z0-9][a-z0-9._-]{0,63}$'
SH_SHELF_RE='^[a-z0-9][a-z0-9_-]*$'

sh_die() { # sh_die CODE MESSAGE...
  local code="$1"; shift
  printf 'error: %s\n' "$*" | sh_mask >&2
  exit "$code"
}

# Hide registry tokens (sk_...) and credentials inside URLs (//user:pass@host).
sh_mask() {
  # No condition on the character before sk_ (a token glued to a letter or to %3D must still be hidden);
  # the 12-character minimum keeps short words such as task_queue_id readable.
  sed -E -e 's/sk_[A-Za-z0-9_-]{12,}/sk_***/g' -e 's#(://)[^/@[:space:]]+@#\1***@#g'
}

sh_say() { printf '%s\n' "$*" | sh_mask; }

# One block of the mutation plan: sh_block NAME LINE...
sh_block() {
  local name="$1"; shift
  printf '\n%s\n' "$name"
  local l
  for l in "$@"; do printf '  %s\n' "$l" | sh_mask; done
}

sh_need() { command -v "$1" >/dev/null 2>&1 || sh_die 1 "$1 is required but not on PATH"; }

sh_config_file() { printf '%s' "${SKILLHUB_CONFIG:-$HOME/.config/agents-store/skillhub.json}"; }

sh_expand_home() { # a leading ~ becomes $HOME
  case "$1" in
    "~") printf '%s' "$HOME" ;;
    "~/"*) printf '%s/%s' "$HOME" "${1#"~/"}" ;;
    *) printf '%s' "$1" ;;
  esac
}

# Loads CFG_REGISTRY, CFG_SKILLS_REPO, CFG_CHECKOUT, CFG_SIGNING_KEY from the machine config.
sh_load_config() {
  local f; f="$(sh_config_file)"
  CFG_REGISTRY=""; CFG_SKILLS_REPO=""; CFG_CHECKOUT=""; CFG_SIGNING_KEY=""
  [ -f "$f" ] || return 0
  sh_need jq
  jq -e 'type == "object"' "$f" >/dev/null 2>&1 || sh_die 1 "config $f is not a JSON object"
  CFG_REGISTRY="$(jq -r '.registry // ""' "$f")"
  CFG_SKILLS_REPO="$(jq -r '.skillsRepo // ""' "$f")"
  CFG_CHECKOUT="$(sh_expand_home "$(jq -r '.checkout // ""' "$f")")"
  CFG_SIGNING_KEY="$(sh_expand_home "$(jq -r '.signingKey // ""' "$f")")"
}

# The CLI as an argv array in SH_CLI. AGENTS_STORE_CLI replaces the binary (tests).
sh_cli_init() {
  SH_CLI=("${AGENTS_STORE_CLI:-agents-store}")
  # The machine config decides the registry, even when the environment names another one.
  if [ -n "${CFG_REGISTRY:-}" ]; then export AGENTS_STORE_REGISTRY="$CFG_REGISTRY"; fi
}

sh_cli_present() { command -v "${AGENTS_STORE_CLI:-agents-store}" >/dev/null 2>&1; }

# Run the CLI with no stdin, output masked, exit status kept. Output goes to $SH_OUT.
sh_cli_run() {
  local rc=0
  SH_OUT="$("${SH_CLI[@]}" "$@" </dev/null 2>&1)" || rc=$?
  SH_OUT="$(printf '%s' "$SH_OUT" | sh_mask)"
  return "$rc"
}

# Validates one list entry; sets E_COORD, E_SLUG, E_VERSION (empty = follow latest).
sh_parse_entry() {
  local entry="$1"
  E_COORD="${entry%%@*}"; E_VERSION=""
  case "$entry" in *@*) E_VERSION="${entry#*@}" ;; esac
  [[ "$E_COORD" =~ $SH_ENTRY_RE ]] || return 1
  if [[ "$entry" == *@* ]]; then [[ "$E_VERSION" =~ $SH_VERSION_RE ]] || return 1; fi
  E_SLUG="${E_COORD#*/}"
  return 0
}

# Prints the entries of PROJECT/.agents-store-skills.json, one per line.
sh_list_entries() { # sh_list_entries FILE
  jq -er '.skills | if type == "array" then .[] | if type == "string" then . else "<not-a-string>" end else error("skills is not an array") end' "$1"
}

sh_abs_dir() { (cd "$1" 2>/dev/null && pwd) || return 1; }

# Shell-quoted words for a printed command line (every path goes through this).
sh_q() { printf '%q ' "$@" | sed 's/ $//'; }

# whoami against the configured registry (explicit flag, whatever the environment says).
sh_whoami() {
  if [ -n "${CFG_REGISTRY:-}" ]; then sh_cli_run whoami --registry "$CFG_REGISTRY"; else sh_cli_run whoami; fi
}

# Do the files of an installed skill still match the hashes in its marker? 0 = unchanged.
# Same rule as the CLI: sha256 of every regular file except .skillhub/metadata.json, keyed by relative path.
# A marker without a "files" map cannot prove anything: it counts as changed.
sh_skill_unchanged() { # sh_skill_unchanged DIR
  local dir="$1" marker="$1/.skillhub/metadata.json" want have
  want="$(jq -c '.files // empty' "$marker" 2>/dev/null)" || return 1
  [ -n "$want" ] || return 1
  have="$(cd "$dir" && find . -type f ! -path ./.skillhub/metadata.json -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum 2>/dev/null \
    | jq -R -s 'split("\n") | map(select(length > 0) | capture("^(?<h>[0-9a-f]{64})  \\./(?<p>.*)$")) | map({(.p): .h}) | add // {}')" || return 1
  jq -en --argjson a "$want" --argjson b "$have" '$a == $b' >/dev/null 2>&1
}

# Is NS/SLUG installed at DIR according to this machine's inventory (~/.skillhub/inventory.json)? 0 = yes.
sh_in_inventory() { # sh_in_inventory NS SLUG DIR
  local inv="$HOME/.skillhub/inventory.json" d want
  [ -f "$inv" ] || return 1
  want="$(realpath -m -- "$3")"
  while IFS= read -r d; do
    [ -n "$d" ] || continue
    [ "$(realpath -m -- "$d")" = "$want" ] && return 0
  done < <(jq -r --arg ns "$1" --arg s "$2" '.items[]? | select(.namespace == $ns and .slug == $s) | .targets[]?.installDir' "$inv" 2>/dev/null)
  return 1
}

# ---- the signing key ---------------------------------------------------------------------------------------------------
# The skills library publishes only commits signed (SSH signature) by a key in its allowed-signers list, so the publish
# signs its commit with the key named by "signingKey" in the machine config: a private key file, or a public key file
# whose private half is held by ssh-agent. Nothing here creates, copies or prints a private key.

# sh_signing_key_info KEY: sets SK_STATE (unset | missing | unreadable | ok) and, when ok, SK_PUB ("<type> <base64>"),
# SK_LABEL (the first word of the key comment, or <label>) and SK_FPR (SHA256:...).
sh_signing_key_info() {
  local key="${1:-}" line="" pub_re type b64 comment
  SK_STATE="unset"; SK_PUB=""; SK_LABEL="<label>"; SK_FPR=""
  [ -n "$key" ] || return 1
  SK_STATE="missing"
  [ -f "$key" ] || return 1
  SK_STATE="unreadable"
  sh_need ssh-keygen
  pub_re='^(ssh-[a-z0-9-]+|ecdsa-sha2-[a-z0-9]+|sk-ssh-[a-z0-9@.-]+|sk-ecdsa-[a-z0-9@.-]+)[[:space:]]+[A-Za-z0-9+/=]+'
  IFS= read -r line <"$key" 2>/dev/null || true
  if ! [[ "$line" =~ $pub_re ]]; then
    # A private key: derive the public half (an empty passphrase makes a locked key fail at once instead of prompting).
    line="$(ssh-keygen -y -P '' -f "$key" </dev/null 2>/dev/null)" || line=""
    if ! [[ "$line" =~ $pub_re ]] && [ -f "$key.pub" ]; then IFS= read -r line <"$key.pub" 2>/dev/null || true; fi
    [[ "$line" =~ $pub_re ]] || return 1
  fi
  read -r type b64 comment <<<"$line"
  SK_PUB="$type $b64"
  comment="${comment%% *}"
  [ -z "$comment" ] || SK_LABEL="$comment"
  SK_FPR="$(ssh-keygen -l -f /dev/stdin <<<"$SK_PUB" 2>/dev/null | awk '{print $2}')"
  [ -n "$SK_FPR" ] || return 1
  SK_STATE="ok"
  return 0
}

# The line the library administrator adds to the allowed-signers list.
sh_allowed_signers_line() { printf '%s namespaces="git" %s' "$SK_LABEL" "$SK_PUB"; }

# Why the key cannot be used, as one line for the plan or the refusal.
sh_signing_key_problem() { # sh_signing_key_problem KEY
  case "$SK_STATE" in
    unset) echo "no signingKey is set in $(sh_config_file)" ;;
    missing) echo "signingKey points to $1, which does not exist" ;;
    unreadable) echo "signingKey $1 is not a usable SSH key (a locked private key needs its public half next to it as $1.pub)" ;;
    *) echo "the signing key is usable" ;;
  esac
}

# What to tell a person who has no usable signing key: what to create, where to put it, why.
sh_signing_key_howto() {
  cat <<TXT
The skills library publishes only signed commits: its server publishes a commit only when it is signed with an SSH key that is
in the library's allowed-signers list. To publish from this machine:
  1. create a key:  ssh-keygen -t ed25519 -f ~/.config/agents-store/skills-signing-key -C <label>
  2. put its path into $(sh_config_file) as "signingKey": "~/.config/agents-store/skills-signing-key"
     (or run: skillhub-setup.sh --signing-key ~/.config/agents-store/skills-signing-key --yes)
  3. give the public line that skillhub-setup.sh prints to the library administrator, so the key is added to the allowed-signers list
TXT
}

# ---- the preview: what an update changes ---------------------------------------------------------------------------------------
# Text that came from a downloaded skill is data, never a terminal command: control characters (the escape character
# above all) are removed, long lines are cut, and anything shaped like a token is masked.
sh_clean_text() { LC_ALL=C tr -d '\000-\010\013-\037\177' | LC_ALL=C cut -b1-300 | sh_mask; }

sh_marker_version() { jq -r '.version // "?"' "$1/.skillhub/metadata.json" 2>/dev/null || echo "?"; }

# Which key a CLI call would use, decided the way the CLI decides it (the registry from the environment or the CLI's own
# config, the token from the matching environment variable, else the stored login), without printing any of it.
# Sets PV_REG, PV_TOKEN (an environment token, may be empty) and PV_SRC (env | stored). Returns 1 when there is no key.
sh_preview_auth() {
  PV_REG=""; PV_TOKEN=""; PV_SRC=""
  local reg="" tok="" cfg="$HOME/.skillhub/config.json" cred="$HOME/.skillhub/credentials.json"
  if [ -n "${AGENTS_STORE_REGISTRY:-}" ]; then reg="$AGENTS_STORE_REGISTRY"; tok="${AGENTS_STORE_TOKEN:-}"
  elif [ -n "${SKILLHUB_REGISTRY:-}" ]; then reg="$SKILLHUB_REGISTRY"; tok="${SKILLHUB_TOKEN:-}"
  else
    [ ! -f "$cfg" ] || reg="$(jq -r '.registry // ""' "$cfg" 2>/dev/null || true)"
    reg="${reg:-https://skills.agents.store}"; tok="${AGENTS_STORE_TOKEN:-}"
  fi
  while [ "${reg%/}" != "$reg" ]; do reg="${reg%/}"; done
  PV_REG="$reg"
  if [ -n "$tok" ]; then PV_TOKEN="$tok"; PV_SRC="env"; return 0; fi
  if [ -f "$cred" ] && jq -e --arg r "$reg" '.tokens[$r] | strings | length > 0' "$cred" >/dev/null 2>&1; then PV_SRC=stored; return 0; fi
  return 1
}

# sh_preview_home DIR: a throwaway HOME for the CLI, so its inventory (HOME/.skillhub/inventory.json) is never this
# machine's. A stored login is copied in as the token of the one registry in use, nothing else; DIR is removed by the caller.
sh_preview_home() {
  local h="$1" cred="$HOME/.skillhub/credentials.json"
  mkdir -p "$h/.skillhub" && chmod 700 "$h" "$h/.skillhub" || return 1
  if [ "$PV_SRC" = stored ]; then
    ( umask 077; jq --arg r "$PV_REG" '{tokens: {($r): .tokens[$r]}}' "$cred" >"$h/.skillhub/credentials.json" ) || return 1
  fi
}

# sh_preview_cli HOME STAGE ARGS...: run the CLI in STAGE with the throwaway HOME; the key travels in the environment of that
# one process only (never in an argument). Output (cleaned) in $SH_OUT, status returned.
sh_preview_cli() {
  local h="$1" stage="$2" rc=0; shift 2
  SH_OUT="$(
    cd "$stage" || exit 1
    export HOME="$h" AGENTS_STORE_REGISTRY="$PV_REG"
    unset SKILLHUB_REGISTRY SKILLHUB_TOKEN AGENTS_STORE_TOKEN
    [ -z "$PV_TOKEN" ] || export AGENTS_STORE_TOKEN="$PV_TOKEN"
    exec "${SH_CLI[@]}" "$@" </dev/null 2>&1
  )" || rc=$?
  SH_OUT="$(printf '%s' "$SH_OUT" | sh_clean_text)"
  return "$rc"
}

# sh_tree_list DIR: the regular files and symlinks of a skill folder, NUL-separated, sorted; the CLI marker folder
# .skillhub is ignored.
sh_tree_list() {
  [ -d "$1" ] || return 0
  (cd "$1" && find . \( -type f -o -type l \) ! -path './.skillhub/*' -print0 | LC_ALL=C sort -z)
}

# sh_tree_same A B: 0 when two entries are the same (a symlink only equals a symlink with the same target).
sh_tree_same() {
  if [ -L "$1" ] || [ -L "$2" ]; then
    [ -L "$1" ] && [ -L "$2" ] && [ "$(readlink "$1")" = "$(readlink "$2")" ]
    return
  fi
  cmp -s "$1" "$2"
}

# sh_tree_report OLD NEW INDENT LABEL: what NEW changes against OLD (OLD may be an absent folder = a new skill), as lines
# on stdout: the version, the files added / removed / changed, and a unified diff of the changed and added text files,
# capped at SKILLHUB_DIFF_LINES lines (default 200). Symlinks and binary files are named, never read or shown.
# SH_SCRATCH must name a private folder.
sh_tree_report() {
  local old="$1" new="$2" ind="$3" label="$4" cap="${SKILLHUB_DIFF_LINES:-200}" f rel n kind pad note total
  local -a olds=() news=() added=() removed=() changed=()
  local -A in_old=() in_new=() note_of=()
  [[ "$cap" =~ ^[0-9]+$ ]] || cap=200
  mapfile -d '' -t olds < <(sh_tree_list "$old")
  mapfile -d '' -t news < <(sh_tree_list "$new")
  for f in "${olds[@]}"; do in_old[$f]=1; done
  for f in "${news[@]}"; do in_new[$f]=1; done
  for f in "${olds[@]}"; do [ -n "${in_new[$f]:-}" ] || removed+=("$f"); done
  for f in "${news[@]}"; do
    if [ -z "${in_old[$f]:-}" ]; then added+=("$f"); elif ! sh_tree_same "$old/$f" "$new/$f"; then changed+=("$f"); fi
  done

  local oldv="" newv; newv="$(sh_marker_version "$new")"
  [ ! -f "$old/.skillhub/metadata.json" ] || oldv="$(sh_marker_version "$old")"
  if [ -n "$oldv" ]; then printf '%sversion: %s -> %s (%s)\n' "$ind" "$oldv" "$newv" "$label" | sh_clean_text
  elif [ -d "$old" ]; then printf '%sversion: %s (%s)\n' "$ind" "$newv" "$label" | sh_clean_text
  else printf '%sversion: %s (new, %s)\n' "$ind" "$newv" "$label" | sh_clean_text; fi
  if [ $((${#added[@]} + ${#removed[@]} + ${#changed[@]})) -eq 0 ]; then
    printf '%sno file differs from the installed copy\n' "$ind"; return 0
  fi

  # The diff goes through a scratch file so a huge skill never sits in a shell variable. A symlink is never read (it could
  # point at any file of this machine); a binary file is only named.
  local d="$SH_SCRATCH/diff.txt" out; : >"$d"
  for f in "${changed[@]}"; do
    rel="${f#./}"
    if [ -L "$old/$f" ] || [ -L "$new/$f" ]; then note_of[$f]="symlink"; continue; fi
    out="$(diff -u --label "a/$rel" --label "b/$rel" "$old/$f" "$new/$f" 2>/dev/null | head -n 1)"
    if [[ "$out" == "Binary files "* ]]; then note_of[$f]="binary"; continue; fi
    diff -u --label "a/$rel" --label "b/$rel" "$old/$f" "$new/$f" >>"$d" 2>/dev/null || true
  done
  for f in "${added[@]}"; do
    rel="${f#./}"
    if [ -L "$new/$f" ]; then note_of[$f]="symlink"; continue; fi
    out="$(diff -u --label /dev/null --label "b/$rel" /dev/null "$new/$f" 2>/dev/null | head -n 1)"
    if [[ "$out" == "Binary files "* ]]; then note_of[$f]="binary"; continue; fi
    diff -u --label /dev/null --label "b/$rel" /dev/null "$new/$f" >>"$d" 2>/dev/null || true
  done

  printf '%sfiles: %d added, %d removed, %d changed\n' "$ind" "${#added[@]}" "${#removed[@]}" "${#changed[@]}"
  for kind in added removed changed; do
    local -a list=()
    case "$kind" in added) list=("${added[@]}") ;; removed) list=("${removed[@]}") ;; changed) list=("${changed[@]}") ;; esac
    n=0
    for f in "${list[@]}"; do
      n=$((n + 1))
      if [ "$n" -gt 40 ]; then printf '%s  … %d more %s files\n' "$ind" $((${#list[@]} - 40)) "$kind"; break; fi
      pad="$kind:"; while [ "${#pad}" -lt 8 ]; do pad="$pad "; done
      note=""
      case "${note_of[$f]:-}" in
        symlink) [ -L "$new/$f" ] && note=" (symlink to $(readlink "$new/$f"), not followed)" || note=" (symlink, not followed)" ;;
        binary) note=" (binary, no diff shown)" ;;
      esac
      [ "$kind" != removed ] || note=""
      printf '%s  %s %s%s\n' "$ind" "$pad" "${f#./}" "$note" | sh_clean_text
    done
  done

  total="$(wc -l <"$d" | tr -d ' ')"
  if [ "$total" -gt 0 ]; then
    printf '%sdiff of the changed and added text files:\n' "$ind"
    head -n "$cap" "$d" | sh_clean_text | sed "s/^/$ind  /"
    [ "$total" -le "$cap" ] || printf '%s  … %d more lines\n' "$ind" $((total - cap))
  fi
  rm -f "$d"
}
