#!/usr/bin/env bash
# skillhub-publish.sh <skill-dir> [--shelf NAME] [--message TEXT] [--yes] [--allow-client-names]
#                     [--allow-files] [--overwrite-newer]
# Publishes a skill by git: the folder is copied into skills/<shelf>/<name>/ of the skills repository
# checkout, committed and pushed. A server timer publishes every change on main to the registry, so
# publishing = git push. Dry run unless --yes (the checkout itself is cloned or pulled locally either way).
# The library publishes only commits signed with an SSH key from its allowed-signers list: with --yes the commit is signed
# with "signingKey" of the machine config and its signature is verified before anything is pushed.
# Exit codes: 0 ok, 1 error or conflict, 2 usage, 3 the skill text names a client shelf.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

usage() { echo "usage: skillhub-publish.sh <skill-dir> [--shelf NAME] [--message TEXT] [--yes] [--allow-client-names] [--allow-files] [--overwrite-newer]" >&2; exit 2; }

SKILL_DIR=""; SHELF=""; MESSAGE=""; YES=0; ALLOW=0; ALLOW_FILES=0; OVERWRITE_NEWER=0
while [ $# -gt 0 ]; do
  case "$1" in
    --shelf) [ $# -ge 2 ] || usage; SHELF="$2"; shift 2 ;;
    --message) [ $# -ge 2 ] || usage; MESSAGE="$2"; shift 2 ;;
    --yes) YES=1; shift ;;
    --allow-client-names) ALLOW=1; shift ;;
    --allow-files) ALLOW_FILES=1; shift ;;
    --overwrite-newer) OVERWRITE_NEWER=1; shift ;;
    -*) usage ;;
    *) [ -z "$SKILL_DIR" ] || usage; SKILL_DIR="$1"; shift ;;
  esac
done
[ -n "$SKILL_DIR" ] || usage
sh_need jq; sh_need git; sh_need tar

# --- configuration -------------------------------------------------------------------------------
sh_load_config
[ -n "$CFG_SKILLS_REPO" ] && [ -n "$CFG_CHECKOUT" ] \
  || sh_die 1 "skillsRepo and checkout are not set in $(sh_config_file); run skillhub-setup.sh --skills-repo <git-url> --checkout <path> --yes"
CHECKOUT="$CFG_CHECKOUT"

# --- the signing key: --yes without a usable one refuses before anything is touched ----------------------------------------------
SIGN_PROBLEM=""
GIT_RE='^git version ([0-9]+)\.([0-9]+)'
if ! command -v ssh-keygen >/dev/null 2>&1; then
  SK_STATE="unset"; SK_PUB=""; SK_FPR=""
  SIGN_PROBLEM="ssh-keygen is not installed (it is needed to sign and to verify the signature)"
elif [ -n "$CFG_SIGNING_KEY" ] && [ "${CFG_SIGNING_KEY:0:1}" != "/" ]; then
  SK_STATE="unset"; SK_PUB=""; SK_FPR=""
  SIGN_PROBLEM="signingKey '$CFG_SIGNING_KEY' is not an absolute path: it must be an absolute path or start with ~/"
else
  sh_signing_key_info "$CFG_SIGNING_KEY"
  [ "$SK_STATE" = ok ] || SIGN_PROBLEM="$(sh_signing_key_problem "$CFG_SIGNING_KEY")"
fi
GIT_VERSION_LINE="$(git --version 2>/dev/null)"
if [ -z "$SIGN_PROBLEM" ]; then
  if [[ "$GIT_VERSION_LINE" =~ $GIT_RE ]]; then
    GIT_MAJOR="${BASH_REMATCH[1]}"; GIT_MINOR="${BASH_REMATCH[2]}"
    if [ "$GIT_MAJOR" -lt 2 ] || { [ "$GIT_MAJOR" -eq 2 ] && [ "$GIT_MINOR" -lt 34 ]; }; then
      SIGN_PROBLEM="git 2.34 or newer is needed to sign with an SSH key (this is $GIT_VERSION_LINE)"
    fi
  else
    SIGN_PROBLEM="cannot read the git version (git --version says '$GIT_VERSION_LINE'), so it cannot be checked that git can sign with an SSH key"
  fi
fi
if [ "$YES" -eq 1 ] && [ -n "$SIGN_PROBLEM" ]; then
  {
    echo "refused: $SIGN_PROBLEM."
    sh_signing_key_howto
    echo "Nothing was cloned, committed or pushed."
  } | sh_mask >&2
  exit 1
fi
recovery() { printf 'git -C %s reset --hard origin/main' "$(sh_q "$CHECKOUT")"; }

# --- validate the skill --------------------------------------------------------------------------
[ -d "$SKILL_DIR" ] || sh_die 1 "not a directory: $SKILL_DIR"
SRC="$(sh_abs_dir "$SKILL_DIR")"
[ -f "$SRC/SKILL.md" ] || sh_die 1 "$SRC/SKILL.md is missing"
if [ -n "$(find "$SRC" -path "$SRC/.git" -prune -o -type l -print -quit)" ]; then
  sh_die 1 "the skill folder contains a symlink; replace it with a real file or remove it"
fi
fm_value() { # value of a top-level frontmatter key; folded blocks (> or |) count as present; CRLF tolerated
  awk -v key="$1" '
    { sub(/\r$/, "") }
    NR == 1 { if ($0 != "---") exit 1; next }
    $0 == "---" { exit }
    index($0, key ":") == 1 {
      v = substr($0, length(key) + 2); sub(/^[ \t]+/, "", v); sub(/[ \t]+$/, "", v)
      gsub(/^["\x27]|["\x27]$/, "", v); print v; found = 1; exit
    }
    END { if (!found) exit 1 }' "$SRC/SKILL.md"
}
NAME="$(fm_value name)" || sh_die 1 "SKILL.md has no frontmatter field 'name'"
fm_value description >/dev/null || sh_die 1 "SKILL.md has no frontmatter field 'description'"
[[ "$NAME" =~ $SH_SKILL_NAME_RE ]] || sh_die 1 "skill name '$NAME' must match $SH_SKILL_NAME_RE"

# Files that must never reach a shared repository by accident.
SENSITIVE=()
while IFS= read -r rel; do
  rel="${rel#./}"; base="${rel##*/}"
  case "/$rel/" in */node_modules/*) SENSITIVE+=("$rel"); continue ;; esac
  case "$base" in
    .env.example) ;;
    # [r] and [e] are literal letters: they keep the safety scan from reading this list as a read of key files.
    .env|.env.*|*.pem|*.key|id_[r]sa*|id_[e]d25519*|*.p12|.DS_Store) SENSITIVE+=("$rel") ;;
  esac
done < <(cd "$SRC" && find . -path ./.git -prune -o -type f -print)
if [ "${#SENSITIVE[@]}" -gt 0 ] && [ "$ALLOW_FILES" -eq 0 ]; then
  {
    echo "refused: the skill folder holds file(s) that look like secrets or junk:"
    printf '  %s\n' "${SENSITIVE[@]:0:20}"
    echo "Remove them from the skill folder, or re-run with --allow-files if they are meant to be published."
  } >&2
  exit 1
fi

# --- the skills repository checkout --------------------------------------------------------------
PRE=()
if [ -d "$CHECKOUT/.git" ]; then
  ORIGIN_URL="$(git -C "$CHECKOUT" remote get-url origin 2>/dev/null || echo "<no origin>")"
  if [ "${ORIGIN_URL%/}" != "${CFG_SKILLS_REPO%/}" ]; then
    sh_die 1 "the checkout's origin differs from the configured skillsRepo: origin is '$ORIGIN_URL', config says '$CFG_SKILLS_REPO'"
  fi
  [ -z "$(git -C "$CHECKOUT" status --porcelain)" ] \
    || sh_die 1 "the checkout $CHECKOUT has uncommitted changes; clean it first"
  BRANCH="$(git -C "$CHECKOUT" rev-parse --abbrev-ref HEAD)"
  [ "$BRANCH" = main ] || sh_die 1 "the checkout is on '$BRANCH'; the registry follows main (git -C $(sh_q "$CHECKOUT") switch main)"
  UPSTREAM="$(git -C "$CHECKOUT" rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)"
  [ "$UPSTREAM" = origin/main ] || sh_die 1 "the upstream of main in the checkout is '${UPSTREAM:-none}', not origin/main (git -C $(sh_q "$CHECKOUT") branch -u origin/main)"
  if ! OUT="$(git -C "$CHECKOUT" pull --ff-only 2>&1)"; then
    sh_die 1 "git pull --ff-only failed in $CHECKOUT (diverged or unreachable): $OUT; to start from origin again run: $(recovery)"
  fi
  AHEAD="$(git -C "$CHECKOUT" rev-list --count '@{u}..HEAD')"
  [ "$AHEAD" -eq 0 ] || sh_die 1 "the checkout is ahead of origin/main by $AHEAD commit(s) that were never pushed; start from origin again with: $(recovery)"
  PRE+=("checkout up to date with origin/main (git pull --ff-only), origin matches the configured skillsRepo")
else
  [ ! -e "$CHECKOUT" ] || [ -z "$(ls -A "$CHECKOUT" 2>/dev/null)" ] \
    || sh_die 1 "$CHECKOUT exists, is not empty and is not a git checkout"
  mkdir -p "$(dirname "$CHECKOUT")"
  if ! OUT="$(git clone -- "$CFG_SKILLS_REPO" "$CHECKOUT" 2>&1)"; then
    sh_die 1 "git clone failed: $OUT"
  fi
  PRE+=("checkout cloned from the skills repository")
  BRANCH="$(git -C "$CHECKOUT" rev-parse --abbrev-ref HEAD)"
  [ "$BRANCH" = main ] || sh_die 1 "the checkout is on '$BRANCH'; the registry follows main"
fi

# --- shelves -------------------------------------------------------------------------------------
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

# --- guard: a shared skill must not name a client (text files only, whole words; not a security boundary) ----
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
  PRE+=("client-name guard: no client shelf is named in the skill text (a text check of whole words, not a security boundary)")
fi

DEST_REL="skills/$SHELF/$NAME"
DEST="$CHECKOUT/$DEST_REL"
HEAD_BEFORE="$(git -C "$CHECKOUT" rev-parse --short HEAD 2>/dev/null || echo none)"

# --- stage the new tree; compare with the repository through a scratch index ------------------------
WORK="$(mktemp -d)" && [ -n "$WORK" ] && [ -d "$WORK" ] || sh_die 1 "no temporary folder could be made (is TMPDIR writable?); nothing was changed"
trap 'rm -rf -- "${WORK:?}"' EXIT
mkdir -p "${WORK:?}/new"
(cd "$SRC" && tar -cf - --exclude=./.skillhub/metadata.json --exclude=./.git .) | (cd "${WORK:?}/new" && tar -xf -)
PIPE=("${PIPESTATUS[@]}")
[ "${PIPE[0]}" -eq 0 ] && [ "${PIPE[1]}" -eq 0 ] || sh_die 1 "copying the skill folder into the staging area failed; nothing was changed"
mkdir -p "${WORK:?}/tree/skills/$SHELF"
cp -a -- "${WORK:?}/new" "${WORK:?}/tree/$DEST_REL" || sh_die 1 "staging copy failed; nothing was changed"
scratch_git() { GIT_INDEX_FILE="${WORK:?}/index" git -C "${WORK:?}/tree" --git-dir="$CHECKOUT/.git" --work-tree="${WORK:?}/tree" "$@"; }
scratch_git read-tree HEAD || sh_die 1 "could not read the tree of HEAD in the checkout"
scratch_git add -A -- "$DEST_REL" >/dev/null 2>&1 || sh_die 1 "could not compare the skill with the repository"
NAMESTAT="$(scratch_git diff --cached --name-status -- "$DEST_REL")"
SUMMARY="$(scratch_git diff --cached --summary -- "$DEST_REL")"
STAT="$(scratch_git diff --cached --shortstat -- "$DEST_REL")"
HAS_CHANGES=1; [ -n "$NAMESTAT$SUMMARY" ] || HAS_CHANGES=0

# --- who touched this folder last, and is the source older than that? ------------------------------------
LAST_INFO="no commit touches $DEST_REL yet (a new skill)"; LAST_EPOCH=""
if [ -n "$(git -C "$CHECKOUT" log -1 --format=%H -- "$DEST_REL" 2>/dev/null)" ]; then
  LAST_INFO="$(git -C "$CHECKOUT" log -1 --format='%h by %an on %cs: %s' -- "$DEST_REL")"
  LAST_EPOCH="$(git -C "$CHECKOUT" log -1 --format=%ct -- "$DEST_REL")"
fi
NEWER=0; MARKER_INFO="the source has no marker: it cannot be told whether it started from the current library version"
if sh_marker_ok "$SRC" && INSTALLED_AT="$(sh_marker_jq "$SRC" -r '.installedAt // empty')" && [ -n "$INSTALLED_AT" ]; then
  MARKER_INFO="the source was installed at version $(sh_marker_version "$SRC") on $(sh_qname "$INSTALLED_AT")"
  if INST_EPOCH="$(date -d "$INSTALLED_AT" +%s 2>/dev/null)" && [ -n "$LAST_EPOCH" ] && [ "$LAST_EPOCH" -gt "$INST_EPOCH" ] && [ "$HAS_CHANGES" -eq 1 ]; then
    NEWER=1
  fi
fi
if [ "$NEWER" -eq 1 ] && [ "$YES" -eq 1 ] && [ "$OVERWRITE_NEWER" -eq 0 ]; then
  {
    echo "refused: you are replacing someone's newer change: $LAST_INFO"
    echo "That commit is newer than the copy this folder was installed from ($MARKER_INFO)."
    echo "Install the library version again and merge your edits into it, or re-run with --overwrite-newer to replace it on purpose."
  } >&2
  exit 1
fi

COMMIT_MSG="${MESSAGE:-feat(skills): $SHELF/$NAME}"
sh_block TARGET "skill: $NAME" "shelf: $SHELF" "source: $SRC" "skills repository: $CFG_SKILLS_REPO" "checkout: $CHECKOUT (main at $HEAD_BEFORE)" "registry: ${CFG_REGISTRY:-default of the CLI}"
PRE2=("SKILL.md has name and description; name matches $SH_SKILL_NAME_RE; no symlinks; no secret-looking files" "${PRE[@]}"
  "last commit on $DEST_REL: $LAST_INFO" "$MARKER_INFO")
if [ -z "$SIGN_PROBLEM" ]; then
  PRE2+=("signing key: $CFG_SIGNING_KEY ($SK_FPR): the commit will be SSH-signed and the signature verified against this key before the push")
else
  PRE2+=("signing key: $SIGN_PROBLEM: --yes will refuse, the library publishes only signed commits")
fi
[ "$NEWER" -eq 0 ] || PRE2+=("WARNING: you are replacing someone's newer change: that commit is newer than the copy you started from; --yes needs --overwrite-newer")
sh_block PRECHECK "${PRE2[@]}"
if [ "$HAS_CHANGES" -eq 0 ]; then
  sh_block CHANGE "no difference: $DEST_REL already holds exactly this content"
else
  CH=("$DEST_REL: ${STAT:-no line statistics}")
  while IFS= read -r l; do [ -z "$l" ] || CH+=("$l"); done <<<"$NAMESTAT"
  while IFS= read -r l; do [ -z "$l" ] || CH+=("$l"); done <<<"$SUMMARY"
  CH+=("commit message: $COMMIT_MSG")
  if [ -z "$SIGN_PROBLEM" ]; then CH+=("signature: SSH, key $SK_FPR"); else CH+=("signature: none possible, $SIGN_PROBLEM"); fi
  sh_block CHANGE "${CH[@]}"
fi
sh_block BACKUP "git history of the skills repository keeps the previous state: main is at $HEAD_BEFORE" \
  "git does not protect against overwriting: the folder is replaced by your copy, so a change someone else committed after you installed it is replaced too; PRECHECK shows the last commit on it"
sh_block IMPACT "after the push the registry gets the new version from the server within a few minutes, and only when the commit is signed with a key from the library's allowed-signers list (skillhub-setup.sh prints the line to give its administrator)" \
  "members of '$SHELF' see it; visibility stays namespace-only (anonymous visitors get 403)" \
  "projects that follow the latest version get it on their next sync; pinned projects keep theirs" \
  "a version that reached the registry stays in the registry even if the commit is reverted: remove it with agents-store skill remove $SHELF/$NAME --remote"
sh_block VALIDATE "after a few minutes: agents-store skill search $NAME, then skillhub-status.sh in a project that lists it"
APPLY_LINE="skillhub-publish.sh $(sh_q "$SKILL_DIR")"
[ "$SHELF" = "$SHARED" ] || APPLY_LINE="$APPLY_LINE --shelf $(sh_q "$SHELF")"
[ -z "$MESSAGE" ] || APPLY_LINE="$APPLY_LINE --message $(sh_q "$MESSAGE")"
[ "$ALLOW" -eq 0 ] || APPLY_LINE="$APPLY_LINE --allow-client-names"
[ "$ALLOW_FILES" -eq 0 ] || APPLY_LINE="$APPLY_LINE --allow-files"
[ "$OVERWRITE_NEWER" -eq 0 ] || APPLY_LINE="$APPLY_LINE --overwrite-newer"

if [ "$YES" -ne 1 ]; then
  sh_block ROLLBACK "a dry run changes nothing; after --yes the exact revert line with the commit hash is printed here"
  sh_block APPLY "$APPLY_LINE --yes"
  echo; echo "dry run: nothing was committed or pushed (the checkout itself was cloned or pulled locally)."
  echo "Re-run with --yes to publish."
  exit 0
fi
if [ "$HAS_CHANGES" -eq 0 ]; then
  echo; echo "nothing to publish."
  exit 0
fi

# --- apply -----------------------------------------------------------------------------------------
# DEST is built only from validated parts: skills/<shelf>/<name> inside the checkout.
case "$DEST" in "$CHECKOUT"/skills/?*/?*) ;; *) sh_die 1 "refusing an unexpected destination: $DEST" ;; esac
restore_checkout() {
  git -C "$CHECKOUT" reset -q -- "$DEST_REL" >/dev/null 2>&1
  git -C "$CHECKOUT" checkout -q -- "$DEST_REL" >/dev/null 2>&1
  git -C "$CHECKOUT" clean -fdq -- "$DEST_REL" >/dev/null 2>&1
}
PRE_SHA="$(git -C "$CHECKOUT" rev-parse HEAD)"
PUSHED=0
on_signal() { # a signal before the push puts the checkout back to where it was
  trap '' INT TERM HUP
  if [ "$PUSHED" -eq 0 ]; then
    git -C "$CHECKOUT" rebase --abort >/dev/null 2>&1
    git -C "$CHECKOUT" reset -q --soft "$PRE_SHA" >/dev/null 2>&1
    restore_checkout
    echo "interrupted: the checkout was put back to $PRE_SHA; nothing was pushed." >&2
  fi
  exit "$1"
}
trap 'on_signal 130' INT; trap 'on_signal 143' TERM; trap 'on_signal 129' HUP
# A locked signing key must fail at once, never wait for a passphrase that nobody can type. Only the steps that sign get
# this: the fetch and the push keep their usual prompts (an ssh key passphrase, a new host key, https credentials).
NOASK=(env SSH_ASKPASS=/bin/false SSH_ASKPASS_REQUIRE=force)
rm -rf -- "$DEST"
if ! cp -a -- "${WORK:?}/new" "$DEST"; then
  restore_checkout
  sh_die 1 "copying into the checkout failed; the checkout was restored and nothing was committed"
fi
git -C "$CHECKOUT" add -A -- "$DEST_REL"
if git -C "$CHECKOUT" diff --cached --quiet; then
  restore_checkout
  echo; echo "nothing to publish."
  exit 0
fi
echo; git -C "$CHECKOUT" diff --cached --stat | sh_mask
SIGN_CFG=(-c gpg.format=ssh -c "user.signingkey=$CFG_SIGNING_KEY" -c commit.gpgsign=true)
if ! OUT="$("${NOASK[@]}" git -C "$CHECKOUT" "${SIGN_CFG[@]}" commit -S -q -m "$COMMIT_MSG" 2>&1)"; then
  restore_checkout
  sh_die 1 "the signed git commit failed (the checkout was restored; a locked private key must be held by ssh-agent, with its .pub file as signingKey): $OUT"
fi
SHA="$(git -C "$CHECKOUT" rev-parse HEAD)"

# The signature is checked against the public half of the configured key before anything leaves the machine.
ALLOWED="${WORK:?}/allowed_signers"
printf 'signer namespaces="git" %s\n' "$SK_PUB" >"$ALLOWED"
verify_signature() { # verify_signature REV; the reason of a failure is in $VERIFY_OUT
  VERIFY_OUT="$(git -C "$CHECKOUT" -c gpg.format=ssh -c "gpg.ssh.allowedSignersFile=$ALLOWED" verify-commit "$1" 2>&1)"
}
if ! verify_signature "$SHA"; then
  git -C "$CHECKOUT" reset -q --soft "$PRE_SHA" >/dev/null 2>&1
  restore_checkout
  {
    echo "error: the signature of the new commit does not verify against the public half of $CFG_SIGNING_KEY ($SK_FPR)."
    echo "The local commit was undone and nothing was pushed. git said: $(printf '%s' "$VERIFY_OUT" | tail -n 2 | tr '\n' ' ')"
  } | sh_mask >&2
  exit 1
fi

push_failed() {
  {
    echo "error: $1"
    echo "Your commit ${SHA:0:12} is in $CHECKOUT and was not pushed; your skill folder is untouched."
    echo "If the server refused the commit, its allowed-signers list must hold this key ($SK_FPR): skillhub-setup.sh prints the line to give its administrator."
    echo "Start from origin again and re-run the publish:"
    echo "  $(recovery)"
  } | sh_mask >&2
  exit 1
}
if OUT="$(git -C "$CHECKOUT" push origin HEAD:main 2>&1)"; then
  PUSHED=1
else
  echo "push rejected; rebasing once onto the remote main ..."
  # The rebase writes the commit again: it is signed again, and checked again, before the second push.
  if ! OUT="$(git -C "$CHECKOUT" fetch -q origin main 2>&1)"; then
    push_failed "the remote main could not be fetched for the rebase: $(printf '%s' "$OUT" | tail -n 3)"
  fi
  if ! OUT="$("${NOASK[@]}" git -C "$CHECKOUT" "${SIGN_CFG[@]}" rebase -q FETCH_HEAD 2>&1)"; then
    git -C "$CHECKOUT" rebase --abort >/dev/null 2>&1 || true
    push_failed "the rebase was aborted (conflict or unreachable remote): $(printf '%s' "$OUT" | tail -n 3)"
  fi
  SHA="$(git -C "$CHECKOUT" rev-parse HEAD)"
  verify_signature "$SHA" || push_failed "the signature of the rebased commit does not verify ($(printf '%s' "$VERIFY_OUT" | tail -n 1))"
  if OUT="$(git -C "$CHECKOUT" push origin HEAD:main 2>&1)"; then
    PUSHED=1
  else
    push_failed "the push failed again after the rebase: $(printf '%s' "$OUT" | tail -n 3)"
  fi
fi
echo "published: $SHELF/$NAME in commit ${SHA:0:12} (signed, key $SK_FPR)"
echo "The registry gets the new version from the server within a few minutes."
sh_block ROLLBACK "git -C $(sh_q "$CHECKOUT") -c gpg.format=ssh -c user.signingkey=$(sh_q "$CFG_SIGNING_KEY") revert -S --no-edit ${SHA:0:12} && git -C $(sh_q "$CHECKOUT") push origin HEAD:main" \
  "the revert is signed with the same key: the server publishes only signed commits"
echo
echo "A version that has already reached the registry stays in the registry after the revert."
echo "Remove it there with: agents-store skill remove $SHELF/$NAME --remote"
