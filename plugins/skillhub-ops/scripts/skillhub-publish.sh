#!/usr/bin/env bash
# skillhub-publish.sh <skill-dir> [--shelf NAME] [--message TEXT] [--yes] [--allow-client-names]
# Publishes a skill by git: the folder is copied into skills/<shelf>/<name>/ of the skills
# repository checkout, committed and pushed. A server timer publishes every change on main
# to the registry, so publishing = git push. Dry run unless --yes.
# Exit codes: 0 ok, 1 error or conflict, 2 usage, 3 the skill text names a client shelf.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

usage() { echo "usage: skillhub-publish.sh <skill-dir> [--shelf NAME] [--message TEXT] [--yes] [--allow-client-names]" >&2; exit 2; }

SKILL_DIR=""; SHELF=""; MESSAGE=""; YES=0; ALLOW=0
while [ $# -gt 0 ]; do
  case "$1" in
    --shelf) [ $# -ge 2 ] || usage; SHELF="$2"; shift 2 ;;
    --message) [ $# -ge 2 ] || usage; MESSAGE="$2"; shift 2 ;;
    --yes) YES=1; shift ;;
    --allow-client-names) ALLOW=1; shift ;;
    -*) usage ;;
    *) [ -z "$SKILL_DIR" ] || usage; SKILL_DIR="$1"; shift ;;
  esac
done
[ -n "$SKILL_DIR" ] || usage
sh_need jq; sh_need git; sh_need tar

# --- configuration -------------------------------------------------------------------
sh_load_config
[ -n "$CFG_SKILLS_REPO" ] && [ -n "$CFG_CHECKOUT" ] \
  || sh_die 1 "skillsRepo and checkout are not set in $(sh_config_file); run skillhub-setup.sh --skills-repo <git-url> --checkout <path> --yes"
CHECKOUT="$CFG_CHECKOUT"

# --- validate the skill --------------------------------------------------------------
[ -d "$SKILL_DIR" ] || sh_die 1 "not a directory: $SKILL_DIR"
SRC="$(sh_abs_dir "$SKILL_DIR")"
[ -f "$SRC/SKILL.md" ] || sh_die 1 "$SRC/SKILL.md is missing"
if [ -n "$(find "$SRC" -path "$SRC/.git" -prune -o -type l -print -quit)" ]; then
  sh_die 1 "the skill folder contains a symlink; replace it with a real file or remove it"
fi
fm_value() { # value of a top-level frontmatter key; folded blocks (> or |) count as present
  awk -v key="$1" '
    NR == 1 { if ($0 != "---") exit 1; next }
    $0 == "---" { exit }
    index($0, key ":") == 1 {
      v = substr($0, length(key) + 2); sub(/^[ \t]+/, "", v); sub(/[ \t\r]+$/, "", v)
      gsub(/^["\x27]|["\x27]$/, "", v); print v; found = 1; exit
    }
    END { if (!found) exit 1 }' "$SRC/SKILL.md"
}
NAME="$(fm_value name)" || sh_die 1 "SKILL.md has no frontmatter field 'name'"
fm_value description >/dev/null || sh_die 1 "SKILL.md has no frontmatter field 'description'"
[[ "$NAME" =~ $SH_SKILL_NAME_RE ]] || sh_die 1 "skill name '$NAME' must match $SH_SKILL_NAME_RE"

# --- the skills repository checkout --------------------------------------------------
PRE=()
if [ -d "$CHECKOUT/.git" ]; then
  [ -z "$(git -C "$CHECKOUT" status --porcelain)" ] \
    || sh_die 1 "the checkout $CHECKOUT has uncommitted changes; clean it first"
  if ! OUT="$(git -C "$CHECKOUT" pull --ff-only 2>&1)"; then
    sh_die 1 "git pull --ff-only failed in $CHECKOUT: $OUT"
  fi
  PRE+=("checkout updated (git pull --ff-only)")
else
  [ ! -e "$CHECKOUT" ] || [ -z "$(ls -A "$CHECKOUT" 2>/dev/null)" ] \
    || sh_die 1 "$CHECKOUT exists, is not empty and is not a git checkout"
  mkdir -p "$(dirname "$CHECKOUT")"
  if ! OUT="$(git clone -- "$CFG_SKILLS_REPO" "$CHECKOUT" 2>&1)"; then
    sh_die 1 "git clone failed: $OUT"
  fi
  PRE+=("checkout cloned from the skills repository")
fi
BRANCH="$(git -C "$CHECKOUT" rev-parse --abbrev-ref HEAD)"
[ "$BRANCH" = main ] || sh_die 1 "the checkout is on '$BRANCH'; the registry follows main (git -C $CHECKOUT switch main)"

# --- shelves -------------------------------------------------------------------------
SHELVES_FILE="$CHECKOUT/shelves.json"
[ -f "$SHELVES_FILE" ] || sh_die 1 "$SHELVES_FILE is missing: the skills repository must list its shelves"
jq -e '.shared | type == "string"' "$SHELVES_FILE" >/dev/null 2>&1 || sh_die 1 "shelves.json needs a \"shared\" string"
SHARED="$(jq -r '.shared' "$SHELVES_FILE")"
mapfile -t CLIENTS < <(jq -r '(.clients // [])[] | strings' "$SHELVES_FILE")
[ -n "$SHELF" ] || SHELF="$SHARED"
[[ "$SHELF" =~ $SH_SHELF_RE ]] || sh_die 1 "shelf name '$SHELF' is not valid"
KNOWN=0
[ "$SHELF" = "$SHARED" ] && KNOWN=1
for c in "${CLIENTS[@]}"; do [ "$c" = "$SHELF" ] && KNOWN=1; done
[ "$KNOWN" -eq 1 ] || sh_die 1 "shelf '$SHELF' is not in shelves.json (shared: $SHARED; clients: ${CLIENTS[*]:-none})"
PRE+=("shelf '$SHELF' is listed in shelves.json")

# --- guard: a shared skill must not name a client ------------------------------------
if [ "$SHELF" = "$SHARED" ] && [ "$ALLOW" -eq 0 ]; then
  HITS=()
  for c in "${CLIENTS[@]}"; do
    [ -n "$c" ] || continue
    if grep -rIiwqF --exclude-dir=.git --exclude-dir=.skillhub -e "$c" -- "$SRC"; then HITS+=("$c"); fi
  done
  if [ "${#HITS[@]}" -gt 0 ]; then
    {
      echo "refused: the skill text names client shelf(s): ${HITS[*]}"
      echo "A skill on the shared shelf is visible to every member. Either publish it to that client's shelf"
      echo "(--shelf <client>), remove the name, or re-run with --allow-client-names if the mention is intended."
    } >&2
    exit 3
  fi
  PRE+=("client-name guard: no client shelf is named in the skill text")
fi

DEST_REL="skills/$SHELF/$NAME"
DEST="$CHECKOUT/$DEST_REL"
HEAD_BEFORE="$(git -C "$CHECKOUT" rev-parse --short HEAD 2>/dev/null || echo none)"

# --- stage the new tree and compare it with what the repository holds ----------------
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/new"
(cd "$SRC" && tar -cf - --exclude=./.skillhub --exclude=./.git .) | (cd "$WORK/new" && tar -xf -)
if [ -d "$DEST" ]; then
  mkdir -p "$WORK/old"; (cd "$DEST" && tar -cf - .) | (cd "$WORK/old" && tar -xf -)
else
  mkdir -p "$WORK/old"
fi
DIFF="$(cd "$WORK" && diff -rq old new || true)"
ADDED=$(printf '%s\n' "$DIFF" | grep -c '^Only in new' || true)
REMOVED=$(printf '%s\n' "$DIFF" | grep -c '^Only in old' || true)
CHANGED=$(printf '%s\n' "$DIFF" | grep -c '^Files ' || true)
STAT="$(cd "$WORK" && git diff --no-index --shortstat old new 2>/dev/null || true)"

COMMIT_MSG="${MESSAGE:-feat(skills): $SHELF/$NAME}"
sh_block TARGET "skill: $NAME" "shelf: $SHELF" "source: $SRC" "skills repository: $CFG_SKILLS_REPO" "checkout: $CHECKOUT (main at $HEAD_BEFORE)" "registry: ${CFG_REGISTRY:-default of the CLI}"
sh_block PRECHECK "SKILL.md has name and description; name matches $SH_SKILL_NAME_RE; no symlinks" "${PRE[@]}"
if [ "$ADDED$REMOVED$CHANGED" = "000" ]; then
  sh_block CHANGE "no difference: $DEST_REL already holds exactly this content"
else
  sh_block CHANGE "$DEST_REL: $ADDED new, $CHANGED changed, $REMOVED removed file(s)" "${STAT:-no line statistics}" "commit message: $COMMIT_MSG"
fi
sh_block BACKUP "git history of the skills repository: the previous state stays in main at $HEAD_BEFORE"
sh_block IMPACT "after the push the registry gets the new version from the server within a few minutes" \
  "members of '$SHELF' see it; visibility stays namespace-only (anonymous visitors get 403)" \
  "projects that follow the latest version get it on their next sync; pinned projects keep theirs"
sh_block VALIDATE "after a few minutes: agents-store skill search $NAME, then skillhub-status.sh in a project that lists it"
ROLLBACK_SHA='<commit-sha>'
sh_block ROLLBACK "git -C $CHECKOUT revert --no-edit $ROLLBACK_SHA && git -C $CHECKOUT push origin main   (the sha is printed after --yes)"
APPLY_LINE="skillhub-publish.sh $SKILL_DIR"
[ "$SHELF" = "$SHARED" ] || APPLY_LINE="$APPLY_LINE --shelf $SHELF"
[ -z "$MESSAGE" ] || APPLY_LINE="$APPLY_LINE --message '$MESSAGE'"
[ "$ALLOW" -eq 0 ] || APPLY_LINE="$APPLY_LINE --allow-client-names"
sh_block APPLY "$APPLY_LINE --yes"

if [ "$YES" -ne 1 ]; then
  echo; echo "dry run: the skills repository was not changed. Re-run with --yes to publish."
  exit 0
fi
if [ "$ADDED$REMOVED$CHANGED" = "000" ]; then
  echo; echo "nothing to publish."
  exit 0
fi

# --- apply ---------------------------------------------------------------------------
# DEST is built only from validated parts: skills/<shelf>/<name> inside the checkout.
case "$DEST" in "$CHECKOUT"/skills/?*/?*) ;; *) sh_die 1 "refusing an unexpected destination: $DEST" ;; esac
rm -rf -- "$DEST"
mkdir -p "$DEST"
(cd "$WORK/new" && tar -cf - .) | (cd "$DEST" && tar -xf -)
git -C "$CHECKOUT" add -A -- "$DEST_REL"
if git -C "$CHECKOUT" diff --cached --quiet; then
  echo; echo "nothing to publish."
  exit 0
fi
echo; git -C "$CHECKOUT" diff --cached --stat | sh_mask
if ! OUT="$(git -C "$CHECKOUT" commit -q -m "$COMMIT_MSG" 2>&1)"; then
  sh_die 1 "git commit failed: $OUT"
fi
SHA="$(git -C "$CHECKOUT" rev-parse HEAD)"

if ! OUT="$(git -C "$CHECKOUT" push origin main 2>&1)"; then
  echo "push rejected; rebasing once onto the remote main ..."
  if ! OUT="$(git -C "$CHECKOUT" pull --rebase origin main 2>&1)"; then
    git -C "$CHECKOUT" rebase --abort >/dev/null 2>&1 || true
    {
      echo "error: the rebase failed (conflict or unreachable remote): $(printf '%s' "$OUT" | tail -n 3 | sh_mask)"
      echo "The rebase was aborted. Your commit $SHA is still in $CHECKOUT, not pushed."
      echo "Someone changed the same skill. Reset the checkout and re-run:"
      echo "  git -C $CHECKOUT reset --hard origin/main"
    } >&2
    exit 1
  fi
  if ! OUT="$(git -C "$CHECKOUT" push origin main 2>&1)"; then
    sh_die 1 "push failed again after the rebase: $(printf '%s' "$OUT" | tail -n 3)"
  fi
  SHA="$(git -C "$CHECKOUT" rev-parse HEAD)"
fi
echo "published: $SHELF/$NAME in commit ${SHA:0:12}"
echo "The registry gets the new version from the server within a few minutes."
echo "ROLLBACK: git -C $CHECKOUT revert --no-edit ${SHA:0:12} && git -C $CHECKOUT push origin main" | sh_mask
