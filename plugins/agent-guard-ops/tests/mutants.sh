#!/usr/bin/env bash
# Mutant check of the guards (the rule: a new check is proven by switching it off in a COPY of the hook and watching its
# suite go red). Each line of MUTANTS is: <suite> <hook> <name> <python or sed expression applied to the copy>.
# The copy lives in a mktemp -d; the real hooks are never touched. Exit 0 when EVERY mutant was caught (its suite
# failed), 1 when one survived. Run: bash tests/in-container.sh mutants.sh   (several minutes: JOBS=4 mutants at a time)
set -uo pipefail
# the stop of common.sh, repeated: without it every suite would refuse to start and every mutant would look "caught"
if [ "$(id -u)" -eq 0 ] || [ ! -e /.dockerenv ]; then
  echo 'REFUSED: run the mutants with: bash tests/in-container.sh mutants.sh' >&2
  exit 97
fi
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
mutant $B guard-bash.sh "self: plugin folder is a guard path (bash)"  'r"(^|/)agent-guard-ops(/|$)|"' 'r"(^|/)nothing-here(/|$)|"'
mutant $B guard-bash.sh "self: git checkout/restore/rm/mv of its files" 'if git_sub in ("checkout", "restore", "rm", "mv", "switch"):' 'if False:'
mutant $B guard-bash.sh "self: gh pr merge in the marketplace"        'if words[:2] == ["pr", "merge"]:' 'if False:'
mutant $B guard-bash.sh "self: gh pr merge in a clone of it"          'state = cwd_marketplace_state()' 'state = False'
mutant $B guard-bash.sh "self: gh api merge endpoint"                 'if m and is_marketplace(m.group(1), m.group(2)):
                return "gh api merges' 'if False:
                return "gh api merges'
mutant $B guard-bash.sh "self: graphql merge mutation"                'if re.search(r"\b(mergePullRequest|enablePullRequestAutoMerge)\b", raw):' 'if False:'
mutant $B guard-bash.sh "self: curl merge endpoint"                   'method = curl_writes(tokens) if prog == "curl" else wget_writes(tokens) if prog == "wget" else "PUT"' 'method = None'
mutant $F guard-files.sh "self: plugin folder is a guard path (files)" 'r"(^|/)agent-guard-ops(/|$)|"' 'r"(^|/)nothing-here(/|$)|"'
mutant $M guard-mcp.sh "self: merge in the marketplace (MCP)"          'if tool == "merge_pull_request":' 'if False:'
mutant $M guard-mcp.sh "self: write of its files (MCP)"                'if tool in SELF_WRITE_TOOLS and any(SELF_PATH_RE.search(p) for p in written_paths(args)):' 'if False:'
mutant $M guard-mcp.sh "self: push_files file list (MCP)"              'paths.extend(f["path"] for f in files if isinstance(f, dict) and isinstance(f.get("path"), str))' 'pass'
# host values come from the options
mutant $B guard-bash.sh "config: production_paths"                    '+ tuple(option_paths("production_paths"))' '+ ()'
mutant $F guard-files.sh "config: production_paths (files)"            '+ tuple(option_paths("production_paths"))' '+ ()'
mutant $B guard-bash.sh "config: trusted_domains"                      'return tuple(option_hosts("trusted_domains"))' 'return ()'
mutant $B guard-bash.sh "config: trusted_api_hosts (trust)"            'return tuple(option_hosts("trusted_api_hosts"))' 'return ()'
mutant $B guard-bash.sh "config: DELETE on a trusted API host"        'or hl in trusted_api_hosts() or hl.endswith' 'or hl.endswith'
mutant $B guard-bash.sh "config: Dokploy-style route on a trusted host" '        if hl in trusted_api_hosts() and route_changes(prog, tokens, method):
            m = re.search' '        if False:
            m = re.search'
mutant $B guard-bash.sh "config: that route only for a request that changes something" 'return bool(method) and method != "GET"' 'return True'
mutant $B guard-bash.sh "config: long_running_hours"                   'LONG_LIVED_SECONDS = long_running_seconds()' 'LONG_LIVED_SECONDS = 6 * 3600'
mutant $B guard-bash.sh "config: a JSON array is read"                 'if raw[0] in "[\"":' 'if False:'
mutant $B guard-bash.sh "config: a comma or newline list is read"      'return [x.strip() for x in re.split(r"[,\n]", raw) if x.strip()]' 'return []'
# review round
mutant $B guard-bash.sh "plugin: disable/uninstall/remove/configure of the guard" 'if sub in ("disable", "uninstall", "remove", "rm", "configure") and (not names or any(GUARD_NAME in n for n in names)):' 'if False:'
mutant $B guard-bash.sh "plugin: the same command with no plugin name" 'and (not names or any(GUARD_NAME in n for n in names)):' 'and (any(GUARD_NAME in n for n in names)):'
mutant $B guard-bash.sh "plugin: marketplace remove" 'if sub == "marketplace" and names[:1] in (["remove"], ["rm"]):' 'if False:'
mutant $B guard-bash.sh "plugin: the plural spelling" 'if words[:1] in (["plugin"], ["plugins"]) and len(words) > 1:' 'if words[:1] in (["plugin"],) and len(words) > 1:'
mutant $B guard-bash.sh "config dir: CLAUDE_CONFIG_DIR paths (bash)" '    + config_paths("settings.json", "settings.local.json", "plugins", "hooks", "CLAUDE.md", ".claude.json")
' ''
mutant $F guard-files.sh "config dir: CLAUDE_CONFIG_DIR paths (files)" '    + config_paths("settings.json", "settings.local.json", "plugins", "hooks", "CLAUDE.md", ".claude.json")
' ''
mutant $B guard-bash.sh "gh: options skipped with their values" '        if t in GH_VALUE_OPTS:
            i += 2
            continue' '        if False:
            i += 2
            continue'
mutant $B guard-bash.sh "gh: GH_REPO set inline or through env" 'assigned = env_assignments(pre, "gh").get("GH_REPO", "")' 'assigned = ""'
mutant $B guard-bash.sh "gh: GH_REPO of the hook environment" 'else os.environ.get("GH_REPO", "")' 'else ""'
mutant $B guard-bash.sh "git: -C moves the base" 'if tok == "-C" and i + 1 < len(tokens):' 'if False:'
mutant $B guard-bash.sh "git: --work-tree= moves the base" 'elif tok.startswith("--work-tree="):' 'elif False:'
mutant $B guard-bash.sh "git: a folder holding the guard folder" 'GUARD_FILE_RE.search(os.path.realpath(p)) or holds_guard_folder(p))' 'GUARD_FILE_RE.search(os.path.realpath(p)))'
mutant $B guard-bash.sh "mv/rm of the guard folder or its container" 'if prog in ("mv", "rm", "rmdir", "unlink", "shred"):' 'if False:'
mutant $B guard-bash.sh "mv: only the sources count" '            args = args[:-1]' '            pass'
mutant $B guard-bash.sh "find: a pure folder of repositories is wide whatever the filters" 'return shape_only or not is_repository(p)' 'return shape_only'
mutant $B guard-bash.sh "find: a repository with a nested clone is judged like a repository" 'return shape_only or not is_repository(p)' 'return True'
mutant $B guard-bash.sh "find: a repository is wide when nothing filters (type, depth)" 'return shape_only and bool(precious_dir(r))' 'return False'
mutant $M guard-mcp.sh "mcp: push_files whose file list cannot be read" 'if tool == "push_files" and not (isinstance(args.get("files"), list) and all(' 'if False and not (isinstance(args.get("files"), list) and all('
# fix round 2
mutant $B guard-bash.sh "variable path: the text of the argument is matched" 'return bool(GUARD_FILE_RE.search(arg))' 'return False'
mutant $B guard-bash.sh "plugin: --all reaches the guards" 'if sub in ("disable", "uninstall", "remove", "rm") and any(t in ("-a", "--all") for t in tokens[1:]):' 'if False:'
mutant $B guard-bash.sh "plugin: a flag before the word plugin" 'return words[k:]' 'return words[0:] if k == 0 else []'
mutant $B guard-bash.sh "plugin: help text passes" 'if any(t in ("-h", "--help") for t in tokens[1:]):' 'if False:'
mutant $B guard-bash.sh "gh: a variable or a missing repo value asks" 'if repo == "?" or re.search(r"[$`(]", repo):' 'if False:'
mutant $B guard-bash.sh "gh: the clone counts with a hook-env GH_REPO" 'if not hit and (not repo or from_env):' 'if not hit and (not repo):'
mutant $B guard-bash.sh "gh: an unknown directory asks" 'hit = state is not False' 'hit = state is True'
mutant $B guard-bash.sh "gh: -R is read only where an option stands" 'i += 2 if t in GH_VALUE_OPTS else 1' 'i += 1'
mutant $B guard-bash.sh "gh: assignments only before the program" 'if program_name(t) == prog and not ASSIGNMENT_RE.match(t):' 'if False:'
mutant $B guard-bash.sh "httpie: the method word decides (GET passes)" 'return httpie_method(tokens) not in ("GET", "HEAD")' 'return True'
mutant $B guard-bash.sh "httpie: a POST asks" 'return httpie_method(tokens) not in ("GET", "HEAD")' 'return False'
mutant $B guard-bash.sh "httpie: an undecided method keeps the check on" '    return "UNKNOWN"' '    return "GET"'
mutant $B guard-bash.sh "scratch: a throwaway clone in /tmp" '    if scratch(p):
        return False  # a throwaway clone in /tmp is meant to be removed' '    if False:
        return False'
mutant $B guard-bash.sh "git mv: only the sources count" 'paths = paths[:-1]  # the sources: `git mv notes.md plugins/` is everyday work' 'pass'
# built-in defaults of the host
mutant $B guard-bash.sh "default: a top-level folder is precious (rm -rf)" '    if len(parts) == 1:
        return p' '    if False:
        return p'
mutant $B guard-bash.sh "default: a repository is precious (rm -rf)"   '    if holds_repository(p):
        return p' '    if False:
        return p'
mutant $B guard-bash.sh "default: the home is derived from \$HOME"     'candidates = [os.environ.get("HOME")]' 'candidates = []'
mutant $B guard-bash.sh "default: system directories"                  'slash(*SYSTEM_DIR_NAMES)' '()'
mutant $B guard-bash.sh "nginx: the check is on"                        'risk = nginx_risk(tokens[1:])' 'risk = None'
mutant $B guard-bash.sh "nginx: letters are read one by one (-tc)"      'for k, ch in enumerate(a[1:], 1):' 'for k, ch in enumerate(a[1:2], 1):'
mutant $B guard-bash.sh "nginx: a value letter ends the word (-sreopen)" '                    return "-s " + value
                break' '                    return "-s " + value'
mutant $B guard-bash.sh "nginx: a glued value is read (-squit)"         'value = a[k + 1:] or (args[i + 1]' 'value = "" or (args[i + 1]'
mutant $B guard-bash.sh "nginx: -s stop asks"                           'if ch == "s" and value in ("stop", "quit"):' 'if False:'
mutant $B guard-bash.sh "nginx: -e takes a value (-e/tmp/pp.log)"   'if ch in "se":' 'if ch in "s":'
mutant $B guard-bash.sh "nginx: silent inside docker exec"              'if prog in NGINX_PROGRAMS and not IN_CONTAINER:' 'if prog in NGINX_PROGRAMS:'
# groups, subshells, function bodies and case arms (2026-12-16); the names hold no dollar sign, they are bash text
mutant $B guard-bash.sh "groups: a bare ( splits the command"          '            kinds.append(True)
            if "".join(current).strip():' '            kinds.append(True)
            current.append(ch); i += 1; continue
            if "".join(current).strip():'
mutant $B guard-bash.sh "groups: { and } are reserved words"           '"until", "!", "{", "}")' '"until", "!")'
mutant $B guard-bash.sh "groups: function NAME is skipped"             'elif t[0] == "function":' 'elif False:'
mutant $B guard-bash.sh "groups: coproc runs its command"              'elif t[0] == "coproc":' 'elif False:'
mutant $B guard-bash.sh "groups: exec runs its command"                'elif prog == "exec":' 'elif False:'
mutant $B guard-bash.sh "groups: a cd in a subshell ends with it"      '                        CWD = inner' '                        pass'
mutant $B guard-bash.sh "groups: a subshell is read both ways"         'for subshells_end in ((True, False) if any(piece[2] for piece in pieces) else (True,)):' 'for subshells_end in (True,):'
mutant $B guard-bash.sh "groups: a ( … ) group is one pipe stage"      'if j > 0 and (closes or (groups[j] > groups[idx] and groups[j - 1] > groups[idx])):' 'if False:'
mutant $B guard-bash.sh "groups: a } closes a pipe stage"              'closes = segments[j][0] == ")" or segments[j][1].split()[:1] == ["}"]' 'closes = segments[j][0] == ")"'
mutant $B guard-bash.sh "groups: a { opens a group"                    '                group += 1
            elif word == "}":' '                group += 0
            elif word == "}":'
mutant $B guard-bash.sh "groups: psql inside a group is found"         'tokens = strip_wrappers(shlex.split(text, posix=True))  # psql inside' 'tokens = (shlex.split(text, posix=True))  # psql inside'
mutant $B guard-bash.sh "groups: a redirection in front is read"       'while tokens and LEAD_REDIRECT_RE.match(tokens[0]):' 'while False:'
mutant $B guard-bash.sh "groups: the amp of a redirection ends nothing"  'if ch == "&" and (current and current[-1] in ("<", ">") or' 'if False and (current and current[-1] in ("<", ">") or'
mutant $B guard-bash.sh "groups: a pipe of both streams is a pipe"     '            flush("|")  # `|&` pipes both streams' '            flush("&")  # `|&` pipes both streams'
mutant $B guard-bash.sh "groups: a bare redirection takes its word"    'if target == "" and tokens:' 'if False:'
mutant $B guard-bash.sh "groups: an empty piece keeps the depth"       'return [(op, s.strip(), d, g) for op, s, d, g in segments]' 'return [(op, s.strip(), d, g) for op, s, d, g in segments if s.strip()]'
mutant $B guard-bash.sh "groups: case opens on its word"               '            if word == "case" and model:' '            if False:'
mutant $B guard-bash.sh "groups: a case pattern is no pipe"            '        if state == "pattern":' '        if False:'
mutant $B guard-bash.sh "groups: a case pattern runs nothing"          'del current[pattern_at:]' 'pass'
mutant $B guard-bash.sh "groups: two semicolons start the next pattern" 'if state == "body" and command.startswith((";;", ";&"), i):' 'if False:'
mutant $B guard-bash.sh "groups: a test is kept whole"                 '            elif word == "[[" and model:' '            elif False:'
mutant $B guard-bash.sh "groups: a comment runs nothing"               'if model and ch == "#" and start and not backtick and not (kinds and not kinds[-1]):' 'if False:'
mutant $B guard-bash.sh "groups: a command starts inside a substitution" '            cmd_from = len(current)  # a command starts inside $( … )' '            pass'
mutant $B guard-bash.sh "groups: a heredoc shell is found inside a group" '            pieces = split_segments_depth(before)' '            pieces = [(None, re.split(r"[|;&]", before)[-1], 0, 0)]'
mutant $B guard-bash.sh "groups: a heredoc feeds a whole group"        'texts += stage_before(segs, [group for _op, _text, _depth, group in pieces], len(segs) - 1)[0]' 'texts += []'
mutant $B guard-bash.sh "groups: a case follows only its level"        'state = cases[-1][0] if cases and cases[-1][1] == level else None' 'state = cases[-1][0] if cases else None'
mutant $B guard-bash.sh "groups: an escaped blank starts no word"      '                current.append(command[i + 1])
                start = False' '                current.append(command[i + 1])
                start = command[i + 1] in WORD_ENDS'
mutant $B guard-bash.sh "groups: a hash after a backtick is no comment" 'and start and not backtick and' 'and start and'
mutant $B guard-bash.sh "groups: a case left open is read again"       '    if model and cases:
        raise _Confused' '    if False:
        raise _Confused'
mutant $B guard-bash.sh "groups: an operator in a pattern is read again" '            if ch in ";&`\n(":' '            if False:'
mutant $B guard-bash.sh "groups: a test without its end is read again" '        j += 1
    return None' '        j += 1
    return n'
mutant $B guard-bash.sh "groups: substitutions stay in their word"     'if ch == "(" and current and current[-1] in "$<>":' 'if False:'
mutant $B guard-bash.sh "groups: a ( after a pipe keeps the pipe"      '            if "".join(current).strip():' '            if True:'
mutant $B guard-bash.sh "groups: a cd behind { is followed"            '    while tokens and (tokens[0] in RESERVED_PREFIXES or LEAD_REDIRECT_RE.match(tokens[0])):' '    while False:'
mutant $B guard-bash.sh "groups: a cd behind a redirection is followed" 'while tokens and (tokens[0] in RESERVED_PREFIXES or LEAD_REDIRECT_RE.match(tokens[0])):' 'while tokens and (tokens[0] in RESERVED_PREFIXES):'
wait
for v in $(seq 1 "$n"); do cat "$D/$v.verdict"; done
# grep reads the files itself: `! cat … | grep -q` exited 0 when grep stopped early and cat died of SIGPIPE (pipefail)
if grep -q '^\(SURVIVED\|BAD\)' "$D"/*.verdict; then
  exit 1
fi
exit 0
