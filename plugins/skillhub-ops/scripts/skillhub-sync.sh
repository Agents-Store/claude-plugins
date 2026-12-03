#!/usr/bin/env bash
# skillhub-sync.sh [--yes] [--dir PROJECT] [--force]
# Installs and updates the library skills a project lists in PROJECT/.agents-store-skills.json.
# Dry run unless --yes. A skill folder without the CLI marker is the project's own: never touched.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

usage() { echo "usage: skillhub-sync.sh [--yes] [--dir PROJECT] [--force]" >&2; exit 2; }

YES=0; FORCE=0; DIR="."
while [ $# -gt 0 ]; do
  case "$1" in
    --yes) YES=1; shift ;;
    --force) FORCE=1; shift ;;
    --dir) [ $# -ge 2 ] || usage; DIR="$2"; shift 2 ;;
    *) usage ;;
  esac
done

sh_need jq
PROJECT="$(sh_abs_dir "$DIR")" || sh_die 1 "project directory not found: $DIR"
LIST="$PROJECT/.agents-store-skills.json"
SKILLS_DIR="$PROJECT/.claude/skills"
[ -f "$LIST" ] || sh_die 1 "no $LIST (add a skill with skillhub-add.sh first)"
sh_load_config
sh_cli_init

if ! ENTRIES="$(sh_list_entries "$LIST" 2>&1)"; then
  sh_die 1 "$LIST is not valid: expected {\"skills\": [\"<shelf>/<skill>\", ...]} ($ENTRIES)"
fi

# Validate every entry first: one bad line stops the whole run before anything is touched.
BAD=0
declare -a COORDS=() VERSIONS=() SLUGS=()
while IFS= read -r entry; do
  [ -n "$entry" ] || continue
  if sh_parse_entry "$entry"; then
    COORDS+=("$E_COORD"); VERSIONS+=("$E_VERSION"); SLUGS+=("$E_SLUG")
  else
    sh_say "refused entry: '$entry' (expected <shelf>/<skill> or <shelf>/<skill>@<version>)" >&2
    BAD=1
  fi
done <<<"$ENTRIES"
[ "$BAD" -eq 0 ] || sh_die 1 "the list contains invalid entries; nothing was changed"

# Plan: one action per entry.
declare -a ACTIONS=() NOTES=()
CONFLICTS=0
marker_field() { jq -r --arg k "$2" '.[$k] // ""' "$1/.skillhub/metadata.json" 2>/dev/null; }
for i in "${!COORDS[@]}"; do
  coord="${COORDS[$i]}"; ver="${VERSIONS[$i]}"; slug="${SLUGS[$i]}"
  dir="$SKILLS_DIR/$slug"
  if [ ! -e "$dir" ]; then
    ACTIONS[i]="add"; NOTES[i]="new"
  elif [ ! -f "$dir/.skillhub/metadata.json" ]; then
    ACTIONS[i]="conflict"; NOTES[i]="$dir has no .skillhub/metadata.json: it is this project's own skill, never touched"
    CONFLICTS=$((CONFLICTS + 1))
  else
    ns="$(marker_field "$dir" namespace)"; sl="$(marker_field "$dir" slug)"; cur="$(marker_field "$dir" version)"
    if [ "$ns/$sl" != "$coord" ]; then
      ACTIONS[i]="conflict"; NOTES[i]="$dir was installed from ${ns:-?}/${sl:-?}, not $coord"
      CONFLICTS=$((CONFLICTS + 1))
    elif [ -z "$ver" ]; then
      ACTIONS[i]="update"; NOTES[i]="installed $cur, follows latest"
    elif [ "$ver" = "$cur" ]; then
      ACTIONS[i]="keep"; NOTES[i]="already at pinned $ver"
    else
      ACTIONS[i]="add"; NOTES[i]="installed $cur, pinned to $ver"
    fi
  fi
done

# argv of the CLI call for entry i (printed as a shell-quoted line, run as an array).
declare -a ARGV=()
build_argv() {
  local i="$1" coord="${COORDS[$1]}" ver="${VERSIONS[$1]}"
  ARGV=()
  case "${ACTIONS[$i]}" in
    add)
      ARGV=(skill add "$coord" --scope project --agent claude-code)
      [ -z "$ver" ] || ARGV+=(--version "$ver")
      ;;
    update)
      ARGV=(skill update "$coord" --agent claude-code --dir "$SKILLS_DIR")
      ;;
  esac
  if [ "$FORCE" -eq 1 ] && [ "${#ARGV[@]}" -gt 0 ]; then ARGV+=(--force); fi
}

# Library skills that are installed but not listed: reported, never removed.
declare -a UNLISTED=()
if [ -d "$SKILLS_DIR" ]; then
  for d in "$SKILLS_DIR"/*/; do
    [ -f "${d}.skillhub/metadata.json" ] || continue
    c="$(jq -r '(.namespace // "") + "/" + (.slug // "")' "${d}.skillhub/metadata.json" 2>/dev/null)"
    found=0
    for listed in "${COORDS[@]}"; do [ "$listed" = "$c" ] && found=1; done
    [ "$found" -eq 1 ] || UNLISTED+=("$c")
  done
fi

sh_block TARGET "project: $PROJECT" "list: $LIST (${#COORDS[@]} entries)" "registry: ${AGENTS_STORE_REGISTRY:-default of the CLI}"
PRE=("every list entry is valid" "own skills (no marker) are never touched: $CONFLICTS conflict(s)")
[ "${#UNLISTED[@]}" -eq 0 ] || PRE+=("installed but not listed (reported only): ${UNLISTED[*]}")
if git -C "$PROJECT" rev-parse --git-dir >/dev/null 2>&1; then
  if [ -n "$(git -C "$PROJECT" status --porcelain -- .claude/skills 2>/dev/null)" ]; then
    PRE+=("WARNING: uncommitted changes under .claude/skills; commit them first so the rollback is clean")
  fi
else
  PRE+=("the project is not a git repository: there is no rollback by git")
fi
sh_block PRECHECK "${PRE[@]}"
CH=()
for i in "${!COORDS[@]}"; do
  coord="${COORDS[$i]}"
  if [ "${ACTIONS[$i]}" = conflict ] || [ "${ACTIONS[$i]}" = keep ]; then
    CH+=("${ACTIONS[$i]}: $coord - ${NOTES[$i]}")
  else
    build_argv "$i"
    CH+=("${ACTIONS[$i]}: $coord - ${NOTES[$i]}" "    agents-store $(printf '%q ' "${ARGV[@]}")")
  fi
done
sh_block CHANGE "${CH[@]}"
sh_block BACKUP "the project's git history (commit .claude/skills before a sync)" "$([ "$FORCE" -eq 1 ] && echo "--force is ON: local changes of listed skills will be replaced")"
sh_block IMPACT "only listed library skills in $SKILLS_DIR change" "a skill with local changes is refused unless --force is passed"
sh_block VALIDATE "skillhub-status.sh --dir $PROJECT"
sh_block ROLLBACK "git -C $PROJECT checkout -- .claude/skills && git -C $PROJECT clean -fd -- .claude/skills"
sh_block APPLY "skillhub-sync.sh --dir $PROJECT$([ "$FORCE" -eq 1 ] && echo " --force") --yes"

if [ "$YES" -ne 1 ]; then
  echo; echo "dry run: nothing was installed or updated. Re-run with --yes to apply."
  [ "$CONFLICTS" -eq 0 ] || exit 1
  exit 0
fi

sh_cli_present || sh_die 1 "the agents-store CLI is missing; run skillhub-setup.sh first"
FAILED=0
echo
for i in "${!COORDS[@]}"; do
  coord="${COORDS[$i]}"
  case "${ACTIONS[$i]}" in
    conflict) sh_say "CONFLICT $coord: ${NOTES[$i]}"; continue ;;
    keep) sh_say "ok       $coord: ${NOTES[$i]}"; continue ;;
  esac
  build_argv "$i"
  # add installs relative to the working directory, so it runs inside the project.
  if [ "${ACTIONS[$i]}" = add ]; then
    rc=0
    SH_OUT="$(cd "$PROJECT" && "${SH_CLI[@]}" "${ARGV[@]}" </dev/null 2>&1)" || rc=$?
    SH_OUT="$(printf '%s' "$SH_OUT" | sh_mask)"
  else
    rc=0; sh_cli_run "${ARGV[@]}" || rc=$?
  fi
  if [ "$rc" -eq 0 ]; then
    sh_say "done     $coord"
  else
    FAILED=1
    if printf '%s' "$SH_OUT" | grep -qi 'local changes'; then
      sh_say "FAILED   $coord: local changes — publish them or re-run with --force"
    else
      sh_say "FAILED   $coord (exit $rc)"
    fi
    printf '%s\n' "$SH_OUT" | sed 's/^/           /'
  fi
done
[ "${#UNLISTED[@]}" -eq 0 ] || sh_say "installed but not listed (left as they are): ${UNLISTED[*]}"
[ "$FAILED" -eq 0 ] && [ "$CONFLICTS" -eq 0 ] || exit 1
exit 0
