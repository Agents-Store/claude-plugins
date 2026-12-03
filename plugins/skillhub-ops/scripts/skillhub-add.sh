#!/usr/bin/env bash
# skillhub-add.sh <shelf>/<skill>[@version] [--dir PROJECT] [--yes]
# Adds a library skill to PROJECT/.agents-store-skills.json (sorted, unique) and runs the sync.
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
sh_need jq
PROJECT="$(sh_abs_dir "$DIR")" || sh_die 1 "project directory not found: $DIR"
LIST="$PROJECT/.agents-store-skills.json"

if [ -f "$LIST" ]; then
  jq -e '.skills | type == "array"' "$LIST" >/dev/null 2>&1 \
    || sh_die 1 "$LIST is not valid: expected {\"skills\": [...]}"
  BASE="$(cat "$LIST")"
else
  BASE='{"skills": []}'
fi
# Same shelf/skill with another version is replaced, never duplicated.
NEW="$(printf '%s' "$BASE" | jq --arg e "$ENTRY" --arg c "$E_COORD" \
  '.skills = (([.skills[] | select((split("@")[0]) != $c)] + [$e]) | unique)')"

sh_block TARGET "project: $PROJECT" "list file: $LIST" "entry: $ENTRY"
sh_block PRECHECK "entry format valid" "list file: $([ -f "$LIST" ] && echo present || echo absent, will be created)"
sh_block CHANGE "list after the change:" "$(printf '%s' "$NEW" | jq -c '.skills')"
sh_block BACKUP "$([ -f "$LIST" ] && echo "the old list is kept as $LIST.bak" || echo "nothing to back up, the file is new")"
FOLLOW="the project follows $E_COORD, latest version"
[ -z "$E_VERSION" ] || FOLLOW="the project follows $E_COORD pinned at $E_VERSION"
sh_block IMPACT "$FOLLOW" "then skillhub-sync.sh installs it into .claude/skills"
sh_block VALIDATE "skillhub-status.sh --dir $PROJECT"
if [ -f "$LIST" ]; then
  sh_block ROLLBACK "mv $LIST.bak $LIST"
else
  sh_block ROLLBACK "rm $LIST"
fi
sh_block APPLY "skillhub-add.sh $ENTRY --dir $PROJECT --yes"

if [ "$YES" -ne 1 ]; then
  echo; echo "dry run: the list file was not changed. Re-run with --yes to apply."
  exit 0
fi

[ -f "$LIST" ] && cp -p "$LIST" "$LIST.bak"
tmp="$(mktemp "$LIST.XXXXXX")"
printf '%s\n' "$NEW" | jq '.' >"$tmp"
mv "$tmp" "$LIST"
echo; echo "list updated: $LIST"
exec "$HERE/skillhub-sync.sh" --dir "$PROJECT" --yes
