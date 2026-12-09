#!/usr/bin/env bash
# skillhub-add.sh <shelf>/<skill>[@version] [--dir PROJECT] [--yes]
# Adds a library skill to PROJECT/.agents-store-skills.json (sorted, unique) and runs the sync for that one entry.
# Dry run unless --yes.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

usage() { echo "usage: skillhub-add.sh <shelf>/<skill>[@version] [--dir PROJECT] [--yes]" >&2; exit 2; }

ENTRY=""; DIR="."; YES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) [ $# -ge 2 ] || usage; DIR="$2"; shift 2 ;;
    --yes) YES=1; shift ;;
    -*) usage ;;
    *) [ -z "$ENTRY" ] || usage; ENTRY="$1"; shift ;;
  esac
done
[ -n "$ENTRY" ] || usage
sh_parse_entry "$ENTRY" || sh_die 2 "bad entry '$ENTRY': use <shelf>/<skill> or <shelf>/<skill>@<version>"
NEW_COORD="$E_COORD"; NEW_SLUG="$E_SLUG"; NEW_VERSION="$E_VERSION"
sh_need jq
PROJECT="$(sh_abs_dir "$DIR")" || sh_die 1 "project directory not found: $DIR"
LIST="$PROJECT/.agents-store-skills.json"
TS="$(date +%Y%m%dT%H%M%S)-$$"
BACKUP="$LIST.bak.$TS"

if [ -f "$LIST" ]; then
  OLD_ENTRIES="$(sh_list_entries "$LIST" 2>&1)" || sh_die 1 "$LIST is not valid: expected {\"skills\": [...]} ($OLD_ENTRIES)"
  while IFS= read -r old; do
    [ -n "$old" ] || continue
    sh_parse_entry "$old" || sh_die 1 "$LIST holds an invalid entry '$old'; fix it first, nothing was changed"
    if [ "$E_SLUG" = "$NEW_SLUG" ] && [ "$E_COORD" != "$NEW_COORD" ]; then
      sh_die 1 "the list already has $E_COORD, which installs into the same skill folder as $NEW_COORD"
    fi
  done <<<"$OLD_ENTRIES"
  BASE="$(cat "$LIST")"
else
  BASE='{"skills": []}'
fi
# Same shelf/skill with another version is replaced, never duplicated.
NEW="$(printf '%s' "$BASE" | jq --arg e "$ENTRY" --arg c "$NEW_COORD" \
  '.skills = (([.skills[] | select((split("@")[0]) != $c)] + [$e]) | unique)')"

sh_block TARGET "project: $PROJECT" "list file: $LIST" "entry: $ENTRY"
sh_block PRECHECK "entry format valid; every entry already in the list is valid" "list file: $([ -f "$LIST" ] && echo present || echo "absent, it will be created")"
sh_block CHANGE "list after the change:" "$(printf '%s' "$NEW" | jq -c '.skills')"
sh_block BACKUP "$([ -f "$LIST" ] && echo "the old list is copied to $BACKUP" || echo "nothing to back up, the file is new")"
FOLLOW="the project follows $NEW_COORD, latest version"
[ -z "$NEW_VERSION" ] || FOLLOW="the project follows $NEW_COORD pinned at $NEW_VERSION"
sh_block IMPACT "$FOLLOW" "after the list is written, the sync runs for only this entry (--only); other entries are not touched" \
  "the skill's instructions are installed into .claude/skills and followed by the agent in this project"
sh_block VALIDATE "skillhub-status.sh --dir $(sh_q "$PROJECT")"
if [ -f "$LIST" ]; then
  sh_block ROLLBACK "mv -- $(sh_q "$BACKUP" "$LIST")"
else
  sh_block ROLLBACK "rm -- $(sh_q "$LIST")"
fi
sh_block APPLY "skillhub-add.sh $(sh_q "$ENTRY") --dir $(sh_q "$PROJECT") --yes"

if [ "$YES" -ne 1 ]; then
  echo; echo "dry run: the list file was not changed. Re-run with --yes to apply."
  exit 0
fi

[ ! -f "$LIST" ] || cp -p -- "$LIST" "$BACKUP"
tmp="$(mktemp "$LIST.XXXXXX")" && [ -n "$tmp" ] && [ -f "$tmp" ] || sh_die 1 "could not make a temporary file next to $LIST; the list was not changed"
if ! printf '%s\n' "$NEW" | jq '.' >"$tmp" || ! mv -- "$tmp" "$LIST"; then
  rm -f -- "$tmp"
  sh_die 1 "could not write $LIST; the list was not changed"
fi
echo; echo "list updated: $LIST"
exec "$HERE/skillhub-sync.sh" --dir "$PROJECT" --only "$ENTRY" --yes
