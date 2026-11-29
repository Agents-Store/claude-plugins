#!/usr/bin/env bash
# Mutant check of the guards (the rule: a new check is proven by switching it off in a COPY of the hook and watching its
# suite go red). Each line of MUTANTS is: <suite> <hook> <name> <python or sed expression applied to the copy>.
# The copy lives in a mktemp -d; the real hooks are never touched. Exit 0 when EVERY mutant was caught (its suite
# failed), 1 when one survived. Run: bash tests/mutants.sh   (several minutes: JOBS=4 mutants at a time)
set -uo pipefail
PLUGIN="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
D="$(mktemp -d)"; trap 'rm -rf "$D"' EXIT

# mutant <suite> <hook> <name> <old> <new>   (replaces an exact text of the hook, which must exist exactly once, in a
# copy, and runs the suite against the copy; up to JOBS mutants run at the same time)
JOBS="${JOBS:-4}"
n=0
mutant() {
  local suite="$1" hook="$2" name="$3" old="$4" new="$5"
  [ -z "${ONLY:-}" ] || [[ "$name" == *"$ONLY"* ]] || return 0   # ONLY=<part of a name> runs just those mutants
  n=$((n + 1))
  local copy="$D/$n-$hook" log="$D/$n.log" verdict="$D/$n.verdict"
  if ! python3 - "$PLUGIN/hooks/$hook" "$copy" "$old" "$new" <<'PY'
import sys
src, dst, old, new = sys.argv[1:5]
s = open(src).read()
if s.count(old) != 1:
    sys.exit(1)
open(dst, "w").write(s.replace(old, new))
PY
  then
    echo "BAD       $name: the text to switch off is not in $hook exactly once" > "$verdict"
    return
  fi
  chmod +x "$copy"
  (
    if GUARD_HOOK="$copy" bash "$PLUGIN/tests/$suite" >"$log" 2>&1; then
      echo "SURVIVED  $name (the suite did not notice)" > "$verdict"
    else
      echo "caught    $name ($(grep -c '^FAIL' "$log") failing case(s))" > "$verdict"
    fi
  ) &
  while [ "$(jobs -rp | wc -l)" -ge "$JOBS" ]; do wait -n; done
}

B=guard-bash.test.sh; M=guard-mcp.test.sh; F=guard-files.test.sh
# the plugin guards itself
mutant $B guard-bash.sh "self: plugin folder is a guard path (bash)"  'r"(^|/)claude-guard-ops(/|$)|"' 'r"(^|/)nothing-here(/|$)|"'
mutant $B guard-bash.sh "self: git checkout/restore/rm/mv of its files" 'if git_sub in ("checkout", "restore", "rm", "mv", "switch"):' 'if False:'
mutant $B guard-bash.sh "self: gh pr merge in the marketplace"        'if words[:2] == ["pr", "merge"]:' 'if False:'
mutant $B guard-bash.sh "self: gh pr merge in a clone of it"          'hit = any(names_marketplace(w) for w in words[2:]) or cwd_is_marketplace()' 'hit = any(names_marketplace(w) for w in words[2:])'
mutant $B guard-bash.sh "self: gh api merge endpoint"                 'if m and is_marketplace(m.group(1), m.group(2)):
                return "gh api merges' 'if False:
                return "gh api merges'
mutant $B guard-bash.sh "self: graphql merge mutation"                'if re.search(r"\b(mergePullRequest|enablePullRequestAutoMerge)\b", raw):' 'if False:'
mutant $B guard-bash.sh "self: curl merge endpoint"                   'method = curl_writes(tokens) if prog == "curl" else wget_writes(tokens) if prog == "wget" else "PUT"' 'method = None'
mutant $F guard-files.sh "self: plugin folder is a guard path (files)" 'r"(^|/)claude-guard-ops(/|$)|"' 'r"(^|/)nothing-here(/|$)|"'
mutant $M guard-mcp.sh "self: merge in the marketplace (MCP)"          'if tool == "merge_pull_request":' 'if False:'
mutant $M guard-mcp.sh "self: write of its files (MCP)"                'if tool in SELF_WRITE_TOOLS and any(SELF_PATH_RE.search(p) for p in written_paths(args)):' 'if False:'
mutant $M guard-mcp.sh "self: push_files file list (MCP)"              'paths.extend(f["path"] for f in files if isinstance(f, dict) and isinstance(f.get("path"), str))' 'pass'
# host values come from the options
mutant $B guard-bash.sh "config: production_paths"                    '+ tuple(option_paths("production_paths"))' '+ ()'
mutant $F guard-files.sh "config: production_paths (files)"            '+ tuple(option_paths("production_paths"))' '+ ()'
mutant $B guard-bash.sh "config: trusted_domains"                      'return tuple(option_hosts("trusted_domains"))' 'return ()'
mutant $B guard-bash.sh "config: trusted_api_hosts (trust)"            'return tuple(option_hosts("trusted_api_hosts"))' 'return ()'
mutant $B guard-bash.sh "config: DELETE on a trusted API host"        'or hl in trusted_api_hosts() or hl.endswith' 'or hl.endswith'
mutant $B guard-bash.sh "config: Dokploy-style route on a trusted host" '        if hl in trusted_api_hosts():
            m = re.search' '        if False:
            m = re.search'
mutant $B guard-bash.sh "config: long_running_hours"                   'LONG_LIVED_SECONDS = long_running_seconds()' 'LONG_LIVED_SECONDS = 6 * 3600'
mutant $B guard-bash.sh "config: a JSON array is read"                 'if raw[0] in "[\"":' 'if False:'
mutant $B guard-bash.sh "config: a comma or newline list is read"      'return [x.strip() for x in re.split(r"[,\n]", raw) if x.strip()]' 'return []'
# built-in defaults of the host
mutant $B guard-bash.sh "default: a repository is precious (rm -rf)"   '    if holds_repository(p):
        return p' '    if False:
        return p'
mutant $B guard-bash.sh "default: the home is derived from \$HOME"     'candidates = [os.environ.get("HOME")]' 'candidates = []'
mutant $B guard-bash.sh "default: system directories"                  'slash(*SYSTEM_DIR_NAMES)' '()'
wait
for v in $(seq 1 "$n"); do cat "$D/$v.verdict"; done
! cat "$D"/*.verdict | grep -q '^\(SURVIVED\|BAD\)'
exit $?
