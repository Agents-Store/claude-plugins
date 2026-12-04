#!/usr/bin/env bash
# skillhub-sync.sh [--yes] [--dir PROJECT] [--force] [--no-preview] [--only <shelf>/<skill>[@version]]
# Installs and updates the library skills a project lists in PROJECT/.agents-store-skills.json.
# Dry run unless --yes. One rule for every replace: an installed folder is replaced only when its files still
# match the hashes in its marker (.skillhub/metadata.json); an edited folder is refused unless --force.
# A folder without a marker is the project's own skill: never touched.
# What an update changes is shown, not guessed: a dry run with a key downloads every added or updated skill into a private
# temporary folder (never into the project; the CLI runs with a throwaway HOME, so this machine's inventory is untouched)
# and lists the files added, removed and changed with a capped diff; --yes prints the same for what it installed.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

usage() { echo "usage: skillhub-sync.sh [--yes] [--dir PROJECT] [--force] [--no-preview] [--only <shelf>/<skill>[@version]]" >&2; exit 2; }

YES=0; FORCE=0; DIR="."; ONLY=""; PREVIEW=1
while [ $# -gt 0 ]; do
  case "$1" in
    --yes) YES=1; shift ;;
    --force) FORCE=1; shift ;;
    --no-preview) PREVIEW=0; shift ;;
    --dir) [ $# -ge 2 ] || usage; DIR="$2"; shift 2 ;;
    --only) [ $# -ge 2 ] || usage; ONLY="$2"; shift 2 ;;
    *) usage ;;
  esac
done

sh_need jq
# One private scratch folder (mode 700) for the preview and the before-and-after snapshots; it is removed on every way out.
WORK=""; PVHOME=""
cleanup() { [ -z "$WORK" ] || rm -rf -- "$WORK"; [ -z "$PVHOME" ] || rm -rf -- "$PVHOME"; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
make_work() { # a failed mktemp leaves WORK empty and returns 1: no path is ever built from an empty WORK
  [ -n "$WORK" ] && return 0
  WORK="$(mktemp -d)" && [ -n "$WORK" ] && [ -d "$WORK" ] || { WORK=""; return 1; }
  # shellcheck disable=SC2034  # SH_SCRATCH is read by sh_tree_report in lib.sh
  chmod 700 "$WORK" && mkdir -p "${WORK:?}/scratch" && SH_SCRATCH="$WORK/scratch"
}
make_pvhome() { # the throwaway HOME of the preview CLI: its own private folder, not a child of the stage folders
  [ -n "$PVHOME" ] && return 0
  PVHOME="$(mktemp -d)" && [ -n "$PVHOME" ] && [ -d "$PVHOME" ] || { PVHOME=""; return 1; }
  chmod 700 "$PVHOME" && sh_preview_home "$PVHOME"
}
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
declare -a COORDS=() VERSIONS=() SLUGS=() ENTRY_TEXT=()
declare -A SEEN_SLUG=()
while IFS= read -r entry; do
  [ -n "$entry" ] || continue
  if ! sh_parse_entry "$entry"; then
    sh_say "refused entry: '$entry' (expected <shelf>/<skill> or <shelf>/<skill>@<version>)" >&2
    BAD=1; continue
  fi
  if [ -n "${SEEN_SLUG[$E_SLUG]:-}" ]; then
    [ "${SEEN_SLUG[$E_SLUG]}" = "$entry" ] && continue
    sh_say "refused entries '${SEEN_SLUG[$E_SLUG]}' and '$entry': both install into the same skill folder .claude/skills/$E_SLUG" >&2
    BAD=1; continue
  fi
  SEEN_SLUG[$E_SLUG]="$entry"
  COORDS+=("$E_COORD"); VERSIONS+=("$E_VERSION"); SLUGS+=("$E_SLUG"); ENTRY_TEXT+=("$entry")
done <<<"$ENTRIES"
[ "$BAD" -eq 0 ] || sh_die 1 "the list contains invalid entries; nothing was changed"

# --only: keep a single entry of the list (the one skillhub-add.sh just wrote).
if [ -n "$ONLY" ]; then
  sh_parse_entry "$ONLY" || sh_die 2 "bad --only entry '$ONLY'"
  KEEP=-1
  for i in "${!COORDS[@]}"; do [ "${ENTRY_TEXT[$i]}" = "$ONLY" ] && KEEP="$i"; done
  [ "$KEEP" -ge 0 ] || sh_die 1 "--only entry '$ONLY' is not in $LIST"
  COORDS=("${COORDS[$KEEP]}"); VERSIONS=("${VERSIONS[$KEEP]}"); SLUGS=("${SLUGS[$KEEP]}"); ENTRY_TEXT=("${ENTRY_TEXT[$KEEP]}")
fi

# Plan: one action per entry. ACTIONS: add | update | keep | conflict | blocked.
# USE_FORCE[i]=1 means the CLI call carries --force; REASON[i] is the line shown in the plan.
declare -a ACTIONS=() NOTES=() USE_FORCE=()
CONFLICTS=0; BLOCKED=0
declare -a NEW_DIRS=() REPLACED_DIRS=()
marker_field() { sh_marker_jq "$1" -r --arg k "$2" '.[$k] // ""'; }
for i in "${!COORDS[@]}"; do
  coord="${COORDS[$i]}"; ver="${VERSIONS[$i]}"; slug="${SLUGS[$i]}"; dir="$SKILLS_DIR/$slug"
  USE_FORCE[i]=0
  if [ ! -e "$dir" ]; then
    ACTIONS[i]="add"; NOTES[i]="new"; NEW_DIRS+=("$dir")
    continue
  fi
  if [ ! -e "$dir/.skillhub/metadata.json" ] && [ ! -L "$dir/.skillhub/metadata.json" ] && [ ! -L "$dir/.skillhub" ]; then
    ACTIONS[i]="conflict"; NOTES[i]="$dir has no .skillhub/metadata.json: it is this project's own skill, never touched"
    CONFLICTS=$((CONFLICTS + 1)); continue
  fi
  if ! sh_marker_ok "$dir"; then
    ACTIONS[i]="conflict"; NOTES[i]="$dir has a .skillhub marker that is not trusted ($(sh_marker_problem "$dir")): treated as this project's own skill, never touched"
    CONFLICTS=$((CONFLICTS + 1)); continue
  fi
  ns="$(marker_field "$dir" namespace)"; sl="$(marker_field "$dir" slug)"; cur="$(sh_marker_version "$dir")"
  if [ "$ns/$sl" != "$coord" ]; then
    ACTIONS[i]="conflict"; NOTES[i]="$dir was installed from $(sh_qname "${ns:-?}")/$(sh_qname "${sl:-?}"), not $coord"
    CONFLICTS=$((CONFLICTS + 1)); continue
  fi
  if [ -n "$ver" ] && [ "$ver" = "$cur" ]; then
    ACTIONS[i]="keep"; NOTES[i]="already at pinned $ver"; continue
  fi
  if sh_skill_unchanged "$dir"; then EDITED=0; else EDITED=1; fi
  if sh_in_inventory "$ns" "$sl" "$dir"; then INV=1; else INV=0; fi
  if [ "$EDITED" -eq 1 ] && [ "$FORCE" -eq 0 ]; then
    if [ "$INV" -eq 1 ] && [ -z "$ver" ]; then
      # The CLI itself refuses local edits on update and says so; let it.
      ACTIONS[i]="update"; NOTES[i]="installed $cur, follows latest (the CLI refuses local edits)"
    else
      ACTIONS[i]="blocked"; NOTES[i]="local changes — publish them or re-run with --force"
      BLOCKED=$((BLOCKED + 1))
    fi
    continue
  fi
  if [ "$INV" -eq 1 ] && [ -z "$ver" ]; then
    ACTIONS[i]="update"; NOTES[i]="installed $cur, follows latest"
    [ "$FORCE" -eq 1 ] && USE_FORCE[i]=1
  else
    ACTIONS[i]="add"; USE_FORCE[i]=1
    if [ -n "$ver" ]; then
      NOTES[i]="installed $cur, pinned to $ver"
      [ "$INV" -eq 1 ] || NOTES[i]="${NOTES[$i]}; re-installed: not in this machine's inventory"
    else
      NOTES[i]="re-installed: not in this machine's inventory (installed $cur)"
    fi
    if [ "$EDITED" -eq 1 ]; then NOTES[i]="${NOTES[$i]}; local edits replaced because of --force"; fi
  fi
  REPLACED_DIRS+=("$dir")
done

# argv of the CLI call for entry i (printed shell-quoted, run as an array).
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
  if [ "${#ARGV[@]}" -gt 0 ] && [ "${USE_FORCE[$i]}" -eq 1 ]; then ARGV+=(--force); fi
}

# Library skills that are installed but not listed: reported, never removed.
declare -a UNLISTED=()
if [ -z "$ONLY" ] && [ -d "$SKILLS_DIR" ]; then
  for d in "$SKILLS_DIR"/*/; do
    sh_marker_ok "${d%/}" || continue
    c="$(sh_qname "$(sh_marker_jq "${d%/}" -r '(.namespace // "") + "/" + (.slug // "")')")"
    found=0
    for listed in "${COORDS[@]}"; do [ "$listed" = "$c" ] && found=1; done
    [ "$found" -eq 1 ] || UNLISTED+=("$c")
  done
fi

IS_GIT=0
git -C "$PROJECT" rev-parse --git-dir >/dev/null 2>&1 && IS_GIT=1

# --- the preview (dry run only): download what would be installed into the scratch folder and describe it ---------------------------

declare -a PREVIEW_TEXT=()
PREVIEW_NOTE=""; PREVIEW_ACTIVE=0
HAS_INSTALL=0
for i in "${!COORDS[@]}"; do case "${ACTIONS[$i]}" in add|update) HAS_INSTALL=1 ;; esac; done
if [ "$YES" -eq 0 ] && [ "$HAS_INSTALL" -eq 1 ]; then
  if [ "$PREVIEW" -eq 0 ]; then
    PREVIEW_NOTE="preview: switched off (--no-preview); the plan shows what the list says, not what the new versions contain"
  elif ! sh_cli_present; then
    PREVIEW_NOTE="preview: skipped, the agents-store CLI is missing (run skillhub-setup.sh); the plan shows what the list says, not what the new versions contain"
  elif ! sh_preview_auth; then
    PREVIEW_NOTE="preview: skipped, it needs a key (store one with: agents-store auth set <key>, or set AGENTS_STORE_REGISTRY and AGENTS_STORE_TOKEN); the plan shows what the list says, not what the new versions contain"
  elif ! make_work || ! make_pvhome; then
    PREVIEW_NOTE="preview: skipped, no private temporary folder could be made"
  else
    PREVIEW_ACTIVE=1
    PREVIEW_NOTE="preview: downloads each added or updated skill into a private temporary folder (mode 700, removed at exit), never into the project; the CLI runs with a throwaway HOME, so this machine's inventory is not touched; the $PV_SRC key is used"
    for i in "${!COORDS[@]}"; do
      case "${ACTIONS[$i]}" in add|update) ;; *) continue ;; esac
      stage="${WORK:?}/stage/$i"; mkdir -p "$stage"
      pargs=(skill add "${COORDS[$i]}" --scope project --agent claude-code)
      [ -z "${VERSIONS[$i]}" ] || pargs+=(--version "${VERSIONS[$i]}")
      if sh_preview_cli "${PVHOME:?}" "$stage" "${pargs[@]}"; then
        if [ -d "$stage/.claude/skills/${SLUGS[$i]}" ]; then
          PREVIEW_TEXT[i]="$(sh_tree_report "$SKILLS_DIR/${SLUGS[$i]}" "$stage/.claude/skills/${SLUGS[$i]}" "    " "would be installed")"
        else
          PREVIEW_TEXT[i]="    preview unavailable: the download did not produce the skill folder"
        fi
      else
        PREVIEW_TEXT[i]="    preview unavailable: $(printf '%s' "$SH_OUT" | head -n 2 | tr '\n' ' ')"
      fi
    done
  fi
fi

sh_block TARGET "project: $PROJECT" "list: $LIST (${#COORDS[@]} entr$([ "${#COORDS[@]}" -eq 1 ] && echo y || echo ies)${ONLY:+, only $ONLY})" "registry: ${AGENTS_STORE_REGISTRY:-default of the CLI}"
PRE=("every list entry is valid" "own skills (no marker) are never touched: $CONFLICTS conflict(s)" "installed folders are replaced only when their files still match the marker hashes: $BLOCKED blocked by local changes")
[ "${#UNLISTED[@]}" -eq 0 ] || PRE+=("installed but not listed (reported only): ${UNLISTED[*]}")
[ -z "$PREVIEW_NOTE" ] || PRE+=("$PREVIEW_NOTE")
if [ "$IS_GIT" -eq 1 ]; then
  if [ -n "$(git -C "$PROJECT" status --porcelain -- .claude/skills 2>/dev/null)" ]; then
    PRE+=("WARNING: uncommitted changes under .claude/skills; commit them first so the rollback is clean")
  fi
else
  PRE+=("the project is not a git repository: replaced folders cannot be restored")
fi
sh_block PRECHECK "${PRE[@]}"
CH=()
for i in "${!COORDS[@]}"; do
  coord="${COORDS[$i]}"
  case "${ACTIONS[$i]}" in
    conflict|keep|blocked) CH+=("${ACTIONS[$i]}: $coord - ${NOTES[$i]}") ;;
    *)
      build_argv "$i"; CH+=("${ACTIONS[$i]}: $coord - ${NOTES[$i]}" "    agents-store $(sh_q "${ARGV[@]}")")
      if [ -n "${PREVIEW_TEXT[$i]:-}" ]; then
        while IFS= read -r pl; do CH+=("$pl"); done <<<"${PREVIEW_TEXT[$i]}"
      fi ;;
  esac
done
sh_block CHANGE "${CH[@]}"
sh_block BACKUP "the project's git history (commit .claude/skills before a sync)" "$([ "$FORCE" -eq 1 ] && echo "--force is ON: local changes of listed skills will be replaced")"
IMP=("only the listed skills in $SKILLS_DIR change; the project's own skills and unlisted library skills stay"
  "a replaced folder loses its local edits only with --force; its old content stays in git if it was committed"
  "an update or a pin move changes the instructions the agent follows in this project")
[ "$PREVIEW_ACTIVE" -eq 0 ] || IMP+=("this dry run contacted the registry to download the new versions into a temporary folder that is already removed: the project and this machine's CLI inventory did not change")
sh_block IMPACT "${IMP[@]}"
RB=()
[ "${#NEW_DIRS[@]}" -eq 0 ] || RB+=("rm -r -- $(sh_q "${NEW_DIRS[@]}")")
if [ "${#REPLACED_DIRS[@]}" -gt 0 ] && [ "$IS_GIT" -eq 1 ]; then RB+=("git -C $(sh_q "$PROJECT") checkout -- $(sh_q "${REPLACED_DIRS[@]}")"); fi
sh_block VALIDATE "skillhub-status.sh --dir $(sh_q "$PROJECT")"
if [ "${#RB[@]}" -eq 0 ]; then
  sh_block ROLLBACK "true"
else
  RBL="${RB[0]}"; for ((k = 1; k < ${#RB[@]}; k++)); do RBL="$RBL && ${RB[$k]}"; done
  sh_block ROLLBACK "$RBL"
fi
APPLY_LINE="skillhub-sync.sh --dir $(sh_q "$PROJECT")"
[ "$FORCE" -eq 0 ] || APPLY_LINE="$APPLY_LINE --force"
[ -z "$ONLY" ] || APPLY_LINE="$APPLY_LINE --only $(sh_q "$ONLY")"
sh_block APPLY "$APPLY_LINE --yes"

if [ "$YES" -ne 1 ]; then
  echo; echo "dry run: nothing was installed or updated. Re-run with --yes to apply."
  [ "$PREVIEW_ACTIVE" -eq 0 ] || echo "(the preview downloaded the new versions into a private temporary folder; it is already removed.)"
  [ "$CONFLICTS" -eq 0 ] && [ "$BLOCKED" -eq 0 ] || exit 1
  exit 0
fi

sh_cli_present || sh_die 1 "the agents-store CLI is missing; run skillhub-setup.sh first"
FAILED=0
echo
for i in "${!COORDS[@]}"; do
  coord="${COORDS[$i]}"
  case "${ACTIONS[$i]}" in
    conflict) sh_say "CONFLICT $coord: ${NOTES[$i]}"; continue ;;
    blocked) sh_say "BLOCKED  $coord: ${NOTES[$i]}"; continue ;;
    keep) sh_say "ok       $coord: ${NOTES[$i]}"; continue ;;
  esac
  build_argv "$i"
  rc=0
  # The folder as it is now, kept in the scratch folder, so what the run changes can be shown afterwards.
  SNAP=""
  if make_work && [ -n "$WORK" ] && mkdir -p "${WORK:?}/prev"; then
    if [ -d "$SKILLS_DIR/${SLUGS[$i]}" ]; then
      cp -a -- "$SKILLS_DIR/${SLUGS[$i]}" "${WORK:?}/prev/$i" && SNAP="$WORK/prev/$i"
    else
      mkdir -p "${WORK:?}/prev/$i.absent" && SNAP="$WORK/prev/$i.absent"
    fi
  fi
  if [ "${ACTIONS[$i]}" = add ]; then
    # add installs relative to the working directory, so it runs inside the project.
    SH_OUT="$(cd "$PROJECT" && "${SH_CLI[@]}" "${ARGV[@]}" </dev/null 2>&1)" || rc=$?
    SH_OUT="$(printf '%s' "$SH_OUT" | sh_mask)"
  else
    sh_cli_run "${ARGV[@]}" || rc=$?
  fi
  if [ "$rc" -eq 0 ]; then
    sh_say "done     $coord: ${NOTES[$i]}"
    if [ -n "$SNAP" ] && [ -d "$SKILLS_DIR/${SLUGS[$i]}" ]; then
      case "$SNAP" in *.absent) NOLD="${WORK:?}/none" ;; *) NOLD="$SNAP" ;; esac
      sh_tree_report "$NOLD" "$SKILLS_DIR/${SLUGS[$i]}" "           " "installed"
    else
      echo "           (no before-and-after summary: the previous folder could not be snapshotted)"
    fi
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
[ "$FAILED" -eq 0 ] && [ "$CONFLICTS" -eq 0 ] && [ "$BLOCKED" -eq 0 ] || exit 1
exit 0
