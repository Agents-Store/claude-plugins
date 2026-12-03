#!/usr/bin/env bash
# skillhub-status.sh [--dir PROJECT]
# Read-only report: config (no secrets), who the stored key belongs to, every listed skill with its
# installed version, whether an update exists, local changes, and library skills that are not listed.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

usage() { echo "usage: skillhub-status.sh [--dir PROJECT]" >&2; exit 2; }
DIR="."
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) [ $# -ge 2 ] || usage; DIR="$2"; shift 2 ;;
    *) usage ;;
  esac
done
sh_need jq
PROJECT="$(sh_abs_dir "$DIR")" || sh_die 1 "project directory not found: $DIR"
sh_load_config
sh_cli_init
SKILLS_DIR="$PROJECT/.claude/skills"
LIST="$PROJECT/.agents-store-skills.json"

echo "== config"
echo "config file:        $(sh_config_file) ($([ -f "$(sh_config_file)" ] && echo present || echo absent))"
sh_say "registry:           ${CFG_REGISTRY:-<not set, the CLI default is used>}"
sh_say "skills repository:  ${CFG_SKILLS_REPO:-<not set>}"
sh_say "checkout:           ${CFG_CHECKOUT:-<not set>}"
if [ -n "${AGENTS_STORE_TOKEN:-}" ]; then echo "key:                set in AGENTS_STORE_TOKEN (value not shown)"; else echo "key:                from 'agents-store auth set' (value not shown)"; fi

echo; echo "== who am I"
if sh_cli_present; then
  if sh_whoami; then sh_say "$SH_OUT"; else sh_say "$SH_OUT"; echo "whoami failed: store a key with 'agents-store auth set <key>'"; fi
else
  echo "the agents-store CLI is missing; run skillhub-setup.sh"
fi

echo; echo "== skills of $PROJECT"
declare -a COORDS=()
if [ -f "$LIST" ]; then
  if ENTRIES="$(sh_list_entries "$LIST" 2>&1)"; then
    while IFS= read -r entry; do
      [ -n "$entry" ] || continue
      if ! sh_parse_entry "$entry"; then sh_say "invalid entry in the list: '$entry'"; continue; fi
      COORDS+=("$E_COORD")
      dir="$SKILLS_DIR/$E_SLUG"
      pin="${E_VERSION:+pinned $E_VERSION}"; pin="${pin:-follows latest}"
      if [ ! -e "$dir" ]; then
        sh_say "$E_COORD  [$pin]  not installed (run skillhub-sync.sh)"
        continue
      fi
      if [ ! -f "$dir/.skillhub/metadata.json" ]; then
        sh_say "$E_COORD  [$pin]  CONFLICT: $dir is the project's own skill (no marker); the sync never touches it"
        continue
      fi
      cur="$(jq -r '.version // "?"' "$dir/.skillhub/metadata.json" 2>/dev/null)"
      EDIT_NOTE=""
      sh_skill_unchanged "$dir" || EDIT_NOTE=" [LOCAL CHANGES: publish them or sync with --force]"
      if [ -n "$E_VERSION" ]; then
        # A pinned entry never follows the registry: say where it stands against its pin, do not look for updates.
        if [ "$cur" = "$E_VERSION" ]; then
          line="$E_COORD  [pinned to $E_VERSION, installed $cur (as pinned)]"
        else
          line="$E_COORD  [pinned to $E_VERSION, installed $cur (the sync will move it to the pin)]"
        fi
        sh_say "$line$EDIT_NOTE"
        continue
      fi
      line="$E_COORD  [$pin]  installed $cur"
      if sh_cli_present; then
        if sh_cli_run skill update "$E_COORD" --agent claude-code --dir "$SKILLS_DIR" --check; then
          if printf '%s' "$SH_OUT" | grep -qiE 'up[ -]to[ -]date|already|nothing to'; then
            line="$line, up to date"
          else
            line="$line, update check: $(printf '%s' "$SH_OUT" | head -n 3 | tr '\n' ' ')"
          fi
        else
          line="$line, update check failed: $(printf '%s' "$SH_OUT" | head -n 2 | tr '\n' ' ')"
        fi
      fi
      line="$line$EDIT_NOTE"
      sh_say "$line"
    done <<<"$ENTRIES"
  else
    sh_say "$LIST is not valid: $ENTRIES"
  fi
else
  echo "no $LIST (add a skill with skillhub-add.sh)"
fi

echo; echo "== library skills installed but not listed"
n=0
if [ -d "$SKILLS_DIR" ]; then
  for d in "$SKILLS_DIR"/*/; do
    [ -f "${d}.skillhub/metadata.json" ] || continue
    c="$(jq -r '(.namespace // "") + "/" + (.slug // "")' "${d}.skillhub/metadata.json" 2>/dev/null)"
    found=0
    for listed in "${COORDS[@]}"; do [ "$listed" = "$c" ] && found=1; done
    if [ "$found" -eq 0 ]; then sh_say "$c  (version $(jq -r '.version // "?"' "${d}.skillhub/metadata.json"))"; n=$((n + 1)); fi
  done
fi
[ "$n" -gt 0 ] || echo "none"
exit 0
