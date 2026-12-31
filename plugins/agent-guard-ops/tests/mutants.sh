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
    GUARD_HOOK="$copy" bash "$PLUGIN/tests/$suite" >"$log" 2>&1; rc=$?
    if [ "$rc" -eq 0 ]; then
      echo "SURVIVED  $name (the suite did not notice)" > "$verdict"
    elif [ "$rc" -eq 3 ]; then
      echo "BAD       $name: no case ran" > "$verdict"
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
mutant $B guard-bash.sh "self: gh pr merge in the marketplace"        'if any(w[:2] == ["pr", "merge"] for w in (words, gh_words(args_x), gh_words_pr(args), gh_words_pr(args_x))):' 'if False:'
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
mutant $B guard-bash.sh "gh: the clone counts with a hook-env GH_REPO" 'if not hit and (not repo or from_env):' 'if not hit and (not repo):'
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
mutant $B guard-bash.sh "groups: a cd in a subshell ends with it"      '                    CWD = inner' '                    pass'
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
mutant $B guard-bash.sh "groups: a heredoc shell is found inside a group" '        pieces = split_segments_depth(context[:at], aside=False)' '        pieces = [(None, re.split(r"[|;&]", context[:at])[-1], 0, 0)]'
mutant $B guard-bash.sh "groups: a heredoc feeds a whole group"        '                more, first = stage_before(segs, groups, first)
                texts += more
            while' '                more = []
                texts += more
            while'
mutant $B guard-bash.sh "groups: a case follows only its level"        'state = cases[-1][0] if cases and cases[-1][1] == level else None' 'state = cases[-1][0] if cases else None'
mutant $B guard-bash.sh "groups: an escaped blank starts no word"      '                current.append(command[i + 1])
                start = False' '                current.append(command[i + 1])
                start = command[i + 1] in WORD_ENDS'
# "groups: a hash after a backtick is no comment" went in 1.0.6: the text of a comment is read as commands in its place,
# so taking a `#` inside backticks for a comment no longer changes any decision (an equivalent mutant).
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
mutant $B guard-bash.sh "quotes: a word goes on after a substitution" '            start = False  # the word goes on after $( … ): `$(true)#x` is one word, its # no comment' '            start = True'
mutant $B guard-bash.sh "quotes: an operator before ]] ends a test" 'command[j - 1] in WORD_ENDS and _word_at(command, j) == "]]"' 'command[j - 1] in " \t\n" and _word_at(command, j) == "]]"'
mutant $B guard-bash.sh "quotes: a test reads ANSI-C quotes" '            quote = "$'\''" if ch == "'\''" and was_bare else ch
        elif ch == "\\":
            bare = was_bare and' '            quote = ch
        elif ch == "\\":
            bare = was_bare and'
mutant $B guard-bash.sh "quotes: a test pairs a double dollar" '            bare = not was_bare  # `$$` is one parameter: the quote after it is a plain one' '            bare = True'
mutant $B guard-bash.sh "quotes: a test keeps a dollar across a continued line" '            bare = was_bare and command[j + 1:j + 2] == "\n"  # a line continuation keeps a bare $ bare' '            pass'
mutant $B guard-bash.sh "quotes: the checks read the decoded word" 'ansi_c_decode(command[i + 1:end])' '(command[i + 1:end])'
mutant $B guard-bash.sh "quotes: a decoded quote stays quoted" '.replace("'\''", "'\''\\'\'''\''") + "'\''"' ' + "'\''"'
mutant $B guard-bash.sh "quotes: a double dollar opens no ANSI-C string" '        bare = ch == "$" and not was_bare  # `$$` is one parameter: a quote after it is a plain one' '        bare = ch == "$"'
mutant $B guard-bash.sh "quotes: a continued line keeps the dollar" '                bare = was_bare  # `$\<NL>'\''…'\''` is still `$'\''…'\''`' '                pass'
mutant $B guard-bash.sh "quotes: a locale string drops its dollar" '            current.pop()  # $"…" is a double-quoted string' '            pass  # $"…" is a double-quoted string'
mutant $B guard-bash.sh "quotes: hex and unicode escapes are decoded" '        elif c in "xuU":' '        elif False:'
mutant $B guard-bash.sh "quotes: braced hex escapes are decoded" '        elif c == "x" and body[i + 2:i + 3] == "{":' '        elif False:'
mutant $B guard-bash.sh "quotes: octal escapes are decoded" '        elif c in "01234567":' '        elif False:'
mutant $B guard-bash.sh "quotes: an ANSI-C string ends at an unescaped quote" '    while i < n and command[i] != "'\''" and not (in_backtick and command[i] == "`"):
        i += 2 if command[i] == "\\" else 1' '    while i < n and command[i] != "'\''" and not (in_backtick and command[i] == "`"):
        i += 1'
mutant $B guard-bash.sh "quotes: a backtick ends an ANSI-C string inside backticks" ' and not (in_backtick and command[i] == "`"):' ':'
mutant $B guard-bash.sh "quotes: a quote inside backticks ends at the backtick" '            quote = None  # bash ends a backtick substitution at the first unescaped backtick, quotes or not' '            pass'
mutant $B guard-bash.sh "substitutions: the end that knows quotes is read" '            if end != j:' '            if False:'
mutant $B guard-bash.sh "substitutions: a comment hides a paren" '        elif ch == "#" and text[i - 1] in WORD_ENDS:
            j = text.find("\n", i)  # what may be a comment: a `)` in it closes nothing' '        elif False:
            j = text.find("\n", i)  # what may be a comment: a `)` in it closes nothing'
mutant $B guard-bash.sh "substitutions: backticks are unescaped" '            inner = re.sub(r"\\([$`\\])", r"\1", text[i + 1:j])' '            inner = text[i + 1:j]'
mutant $B guard-bash.sh "substitutions: nested backticks are read" '            inner = re.sub(r"\\([$`\\])", r"\1", text[i + 1:j])
            out.append(inner)
            out.extend(substitutions(inner))' '            inner = re.sub(r"\\([$`\\])", r"\1", text[i + 1:j])
            out.append(inner)'
mutant $B guard-bash.sh "substitutions: an escaped backtick does not end one" '                j += 2 if text[j] == "\\" else 1  # bash ends it at the first backtick no backslash escapes' '                j += 1'
mutant $B guard-bash.sh "eval: the text without backslashes is read" '    if plain != body:
        texts += [plain] + substitutions(plain)' '    if False:
        texts += [plain] + substitutions(plain)'
mutant $B guard-bash.sh "eval: substitutions in eval and sh -c are read" '    texts = [body] + substitutions(body)
    plain =' '    texts = [body]
    plain ='
mutant $B guard-bash.sh "quotes: a backslash pairs inside a quote inside backticks" '        if quote and quote_bt and ch == "\\" and command[i + 1:i + 2] not in ("", "\n"):' '        if False:'
mutant $B guard-bash.sh "comments: a dropped comment is read as commands" '            aside(command[i + 1:n if j < 0 else j])  # read as commands too: bash may not take it for a comment' '            pass'
mutant $B guard-bash.sh "comments: set-aside pieces keep their place" '        if side:
            segments.extend(side)
            del side[:]' '        if False:
            segments.extend(side)
            del side[:]'
mutant $B guard-bash.sh "comments: set-aside pieces stand a subshell deeper" 'side.append((None if k == 0 else op, s, depth + 1 + d, group + g))' 'side.append((None if k == 0 else op, s, depth + d, group + g))'
mutant $B guard-bash.sh "tests: a test with an inner end is read as commands" '                    aside(command[i + 2:end - 2])  # bash may have ended the test inside: that inside is read too' '                    pass'
mutant $B guard-bash.sh "tests: only a test with an inner end is read" '                if _inner_end(command[i + 2:end - 2]):' '                if True:'
mutant $B guard-bash.sh "substitutions: remembered per text" '    if text not in _SUBSTITUTIONS:' '    if True:'
mutant $B guard-bash.sh "substitutions: an unclosed one keeps its last character" '            inner = text[i + 2:j - 1] if not depth else text[i + 2:j]  # never closed: all of the rest' '            inner = text[i + 2:j - 1]'
mutant $B guard-bash.sh "substitutions: a default word holds a paren" '        elif ch == "{" and (was_bare or braces):' '        elif False:'
mutant $B guard-bash.sh "substitutions: a case pattern closes nothing" '        elif ch == ")" and cases and cases[-1] == depth:
            pass  # the end of a case pattern' '        elif False:
            pass  # the end of a case pattern'
mutant $B guard-bash.sh "substitutions: a continued line keeps the dollar" '            bare = was_bare and text[i + 1:i + 2] == "\n"  # `$\<NL>'\''…'\''` is still `$'\''…'\''`' '            pass'
mutant $B guard-bash.sh "substitutions: they run in the folder of their command" 'check_segment(seg) or (
                CWD != start_cwd and check_substitutions_here(seg))' 'check_segment(seg)'
mutant $B guard-bash.sh "substitutions: a cd in one ends with it" '            CWD = here  # a substitution runs in a subshell: its cd ends with it' '            pass'
mutant $B guard-bash.sh "heredocs: a marker in quotes or a comment opens nothing" '            if not (plain[at] and plain[at + 1]) or command[m.end():m.end() + 1] not in WORD_ENDS:' '            if command[m.end():m.end() + 1] not in WORD_ENDS:'
mutant $B guard-bash.sh "heredocs: a delimiter ends with its word" '            if not (plain[at] and plain[at + 1]) or command[m.end():m.end() + 1] not in WORD_ENDS:' '            if not (plain[at] and plain[at + 1]):'
mutant $B guard-bash.sh "heredocs: a body starts after its command line" 'if e >= m.end() and lv == level[at]), None)' 'if e >= m.end()), None)'
mutant $B guard-bash.sh "heredocs: an unquoted body's substitutions run" '    return [] if quoted else substitutions(text)' '    return []'
mutant $B guard-bash.sh "heredocs: a quoted body adds nothing" '    return [] if quoted else substitutions(text)' '    return substitutions(text)'
mutant $B guard-bash.sh "heredocs: a body a shell reads is checked" '        return [text]
    return [] if quoted' '        return []
    return [] if quoted'
# `ssh` is named twice, in SHELL_WORD_RE and in SHELL_NAMES, which the word loop of _names_shell reads since 1.0.7;
# a mutant that drops it from one is covered by the other, so it cannot fail (the cases of ssh reading a body
# stay in the suite).
mutant $B guard-bash.sh "heredocs: a shell in the heredoc's pipeline reads the body" '    if any(_names_shell(piece) for piece in _pipeline_of(context, at)):' '    if False:'
mutant $B guard-bash.sh "heredocs: the lines a heredoc continues count" '    while k > 0 and text[k - 1] == "\\":' '    while False:'
mutant $B guard-bash.sh "heredocs: what follows << counts" '        after = split_segments_depth(context[at:], aside=False)' '        after = []'
mutant $B guard-bash.sh "heredocs: a command after the heredoc's pipeline reads nothing" '            if k and op != "|":
                break' '            if False:
                break'
mutant $B guard-bash.sh "heredocs: a command before the heredoc's pipeline reads nothing" '            while first > 0 and segs[first][0] == "|":' '            while first > 0:'
mutant $B guard-bash.sh "heredocs: a group in front of the heredoc is read whole" '            if not segs[first][1] or segs[first][1].split()[:1] == ["}"] or segs[first][0] == ")":' '            if False:'
mutant $B guard-bash.sh "heredocs: substitutions in a shell's body are read" '[sub for body in body_texts for sub in substitutions(body)]' '[]'
mutant $B guard-bash.sh "heredocs: a comment hides a marker" '        elif ch == "#" and (i == 0 or command[i - 1] in WORD_ENDS):
            stack.append("comment")' '        elif False:
            stack.append("comment")'
mutant $B guard-bash.sh "heredocs: single quotes hide a marker" '        elif ch == "'\''":
            stack.append("ansi" if was_bare else "sq")' '        elif False:
            stack.append("ansi" if was_bare else "sq")'
mutant $B guard-bash.sh "heredocs: double quotes hide a marker" '        elif ch == '\''"'\'':
            stack.append("dq")
            counts.append(0)
        elif ch == "#"' '        elif False:
            stack.append("dq")
            counts.append(0)
        elif ch == "#"'
mutant $B guard-bash.sh "heredocs: code goes on inside a quoted substitution" ' or ch == "$" and nxt in ("(", "{") and top == "dq":' ':'
mutant $B guard-bash.sh "heredocs: arithmetic expansion opens no heredoc" '            if command[i + 1:i + 3] == "((":' '            if False:'
mutant $B guard-bash.sh "heredocs: an arithmetic command opens no heredoc" '        elif ch == "(" and nxt == "(" and (i == 0 or command[i - 1] in WORD_ENDS):' '        elif False:'
mutant $B guard-bash.sh "heredocs: a default word hides a marker" '{"(": "sub", "{": "param", "[": "brk"}[nxt]' '{"(": "sub", "{": "sub", "[": "brk"}[nxt]'
mutant $B guard-bash.sh "heredocs: a continued line keeps the dollar" '            if nxt == "\n" and top in CODE_FRAMES:' '            if False:'
mutant $B guard-bash.sh "heredocs: a backtick ends a quote inside backticks" '        elif "bt" in stack and ch == "`":' '        elif False:'
# The line-by-line reading adds the text after a heredoc's body the way the scan does; it only matters where the
# scan misreads a heredoc, and no such case is known, so a mutant of it cannot fail.
mutant $B guard-bash.sh "heredocs: a group left open is read whole" '            return [context]  # inside { … } or ( … ): the group'\''s end and its pipe come later; read all of it' '            pass'
mutant $B guard-bash.sh "heredocs: a brace opens a group" '    return braces > 0 or bool(pieces and pieces[-1][2] > 0)' '    return bool(pieces and pieces[-1][2] > 0)'
mutant $B guard-bash.sh "heredocs: a subshell opens a group" '    return braces > 0 or bool(pieces and pieces[-1][2] > 0)' '    return braces > 0'
mutant $B guard-bash.sh "heredocs: an open parenthesis counts" '    return before.count("(") > before.count(")") or before.count("`") % 2 == 1' '    return before.count("`") % 2 == 1'
mutant $B guard-bash.sh "heredocs: an open backtick counts" '    return before.count("(") > before.count(")") or before.count("`") % 2 == 1' '    return before.count("(") > before.count(")")'
mutant $B guard-bash.sh "heredocs: the pipeline of a heredoc in a substitution is read whole" '    if _unclosed(context[:at]):
        return [context]' '    if False:
        return [context]'
mutant $B guard-bash.sh "groups: a newline after a pipe ends nothing" '        if ch == "\n" and pending_op in ("|", "&&", "||") and not "".join(current).strip():' '        if False:'
mutant $B guard-bash.sh "heredocs: quotes are taken out of a shell name" '    plain = re.sub(r"[\"'\''\\]", "", _ansi_plain(text.replace("\\\n", "")))' '    plain = _ansi_plain(text)'
mutant $B guard-bash.sh "heredocs: an ANSI-C name is decoded" '    plain = re.sub(r"[\"'\''\\]", "", _ansi_plain(text.replace("\\\n", "")))' '    plain = re.sub(r"[\"'\''\\]", "", text.replace("\\\n", ""))'
mutant $B guard-bash.sh "heredocs: the lines after the body still count" '        context += "\n" + "\n".join(lines[k + 1:])  # the splitter decides where its pipeline ends' '        context += ""'
mutant $B guard-bash.sh "heredocs: a brace list can name a shell" '        words = _brace_words(word)' '        words = [word]'
mutant $B guard-bash.sh "heredocs: too many brace words may hold a shell" '            return True  # too many words to tell; one of them may be a shell' '            continue'
mutant $B guard-bash.sh "heredocs: a number range is expanded" '            if re.fullmatch(r"-?\d+", a) and re.fullmatch(r"-?\d+", b):' '            if False:'
mutant $B guard-bash.sh "heredocs: a letter range is expanded" '            elif len(a) == 1 and len(b) == 1:' '            elif False:'
mutant $B guard-bash.sh "heredocs: a redirection is not the program" '    program = strip_wrappers(WORD_REDIRECT_RE.sub(" ", plain).split())[:1]' '    program = strip_wrappers(plain.split())[:1]'
mutant $B guard-bash.sh "heredocs: a glob can name a shell" '                                       and any(fnmatch.fnmatchcase(name, base) for name in SHELL_NAMES)):' '                                       and False):'
mutant $B guard-bash.sh "heredocs: a whole word of a shell name counts" '            if base in SHELL_NAMES or (any(c in base for c in "*?[")' '            if (any(c in base for c in "*?[")'
# The bound in _brace_words on a range's length (a long number or letter range is too many words) only keeps the
# guard from building millions of words; without it the same range still ends as too many words, later and
# slower, so a mutant of it cannot fail a case.
mutant $B guard-bash.sh "heredocs: a program in a parameter may be a shell" '    return bool(program) and ("$" in program[0] or "`" in program[0]' '    return bool(program) and (False or "`" in program[0]'
mutant $B guard-bash.sh "heredocs: a backquoted program may be a shell" '    return bool(program) and ("$" in program[0] or "`" in program[0]' '    return bool(program) and ("$" in program[0] or False'
mutant $B guard-bash.sh "heredocs: eval, source and a dot run what they get" '                              or program[0] in ("eval", "source", ".", "su", "script"))' '                              or program[0] in ("su", "script"))'
mutant $B guard-bash.sh "heredocs: a stepped range is a sequence" '            if len(by) > 1 or (by and not re.fullmatch(r"-?\d+", by[0])):' '            if by:'
mutant $B guard-bash.sh "heredocs: a parameter in a word is read as a glob" '    globbed = [w for w in re.split(r"[\s;&|()<>`]+", EXPANSION_RE.sub("*", WORD_REDIRECT_RE.sub(" ", plain)))' '    globbed = [w for w in re.split(r"[\s;&|()<>`]+", "")'
mutant $B guard-bash.sh "heredocs: a bare parameter argument is no shell" '               if "*" in w and re.search(r"[A-Za-z]", w.rsplit("/", 1)[-1])]' '               if "*" in w]'
mutant $B guard-bash.sh "heredocs: a parameter anywhere in the program word" '    return bool(program) and ("$" in program[0] or "`" in program[0]' '    return bool(program) and (program[0].startswith(("$", "`"))'
mutant $B guard-bash.sh "rm: \${VAR:?} is a variable"                   'words = [plain_params(t) for t in tokens[1:] if not t.startswith("-")]' 'words = [t for t in tokens[1:] if not t.startswith("-")]'
mutant $B guard-bash.sh "rm: specific scratch glob"                      '            if scratch_glob(t):
                continue' '            if False:
                continue'
mutant $B guard-bash.sh "rm: \${VAR:?} in resolve (cp into \${HOME:?}/.claude)" '    path = os.path.expandvars(expand_params(path))
    if not path:' '    path = os.path.expandvars(path)
    if not path:'
mutant $B guard-bash.sh "rm: \${1:?} positional parameter" '[A-Za-z_][A-Za-z0-9_]*|[0-9]+):?\?' '[A-Za-z_][A-Za-z0-9_]*):?\?'
mutant $B guard-bash.sh "rm: jobs root is precious" '(len(rel) in (2, 3) or' '(len(rel) == 3 or'
mutant $B guard-bash.sh "rm: the var/tmp root is precious" '"var/lib", "var/tmp", "home"' '"var/lib", "home"'
mutant $B guard-bash.sh "rm: scratch glob: relative glob asks" '    if not (path.startswith("/") or path == "~" or path.startswith("~/")):' '    if False:'
mutant $B guard-bash.sh "rm: scratch glob: \$ and backtick" '    if "$" in path or "`" in path:' '    if False:'
mutant $B guard-bash.sh "rm: scratch glob: .. anywhere" '    if ".." in path:' '    if False:'
mutant $B guard-bash.sh "rm: scratch glob: brace expansion" '    if "{" in path or "}" in path:' '    if False:'
mutant $B guard-bash.sh "rm: scratch glob: parent must be scratch" '    if parent not in SCRATCH_ROOTS and not job_tmp:' '    if False:'
mutant $B guard-bash.sh "rm: scratch glob: only the last component" '    if "/" in rest:' '    if False:'
mutant $B guard-bash.sh "rm: scratch glob: leading dots are stripped" 'prefix = lit.lstrip(".")' 'prefix = lit'
mutant $B guard-bash.sh "rm: scratch glob: prefix of 3 characters" '    if len(prefix) < 3:' '    if len(prefix) < 0:'
mutant $B guard-bash.sh "rm: scratch glob: prefix not tmp" '    if prefix.lower().startswith("tmp"):' '    if False:'
mutant $B guard-bash.sh "rm: scratch glob: shared scratch names" '    if any(fnmatch.fnmatchcase(name, rest) for name in SHARED_SCRATCH_NAMES):' '    if False:'
mutant $B guard-bash.sh "rm: scratch glob: only * and ? (classes, extglob)" '    if any(c in rest for c in "[]()\\"):' '    if False:'
mutant $B guard-bash.sh "rm: scratch glob: shared families, name starts with one" '    if any(lit.startswith(f) for f in SHARED_SCRATCH_FAMILIES):' '    if False:'
mutant $B guard-bash.sh "rm: scratch glob: shared families, a family starts with the prefix" '    if any(f.startswith(lit) for f in SHARED_SCRATCH_FAMILIES):' '    if False:'
mutant $B guard-bash.sh "rm: braces are split" '        alts = brace_alternatives(w)' '        alts = [w]'
mutant $B guard-bash.sh "rm: brace limit of 64" '            if len(out) > BRACE_LIMIT + 4:  # a range may add its endpoints to the words it makes' '            if False:'
mutant $B guard-bash.sh "rm: an open brace asks" '        else:
            return None  # a `{` that is never closed' '        else:
            pass'
mutant $B guard-bash.sh "rm: cd follows \${VAR:?}" 'target = os.path.expandvars(expand_params(args[0]))' 'target = os.path.expandvars(args[0])'
mutant $B guard-bash.sh "rm: scratch glob: variables are expanded first" '    path = os.path.expandvars(expand_params(path))
    if not (path' '    if not (path'
mutant $B guard-bash.sh "rm: \${NAME:-w} uses the value when set" '            return value if is_set else arg' '            return m.group(0)'
mutant $B guard-bash.sh "rm: \${NAME:-w} uses the word when unset" '            return value if is_set else arg' '            return value if is_set else m.group(0)'
mutant $B guard-bash.sh "rm: \${NAME:+w} gives the word" '            return arg if is_set else m.group(0)' '            return m.group(0)'
mutant $B guard-bash.sh "rm: \${NAME%pat} cuts the value" '        return strip_affix(value, arg, kind)' '        return m.group(0)'
mutant $B guard-bash.sh "gh: a variable repository asks" '    if any(v != "?" and re.search(r"[$`(]", v) for v in values + after_dd + [repo]):' '    if False:'
mutant $B guard-bash.sh "gh: a variable repository says how to avoid the prompt" 'write the repository literally ' 'write it '
mutant $B guard-bash.sh "rm: brace range is a range" '        return NOT_A_RANGE
    lo, hi' '        return None
    lo, hi'
mutant $B guard-bash.sh "rm: brace range limit counted first" '        if count > BRACE_LIMIT:
            return None
        pad' '        if False:
            return None
        pad'
mutant $B guard-bash.sh "rm: brace range step" '    step = (abs(int(stp)) if stp else 1) or 1' '    step = 1'
mutant $B guard-bash.sh "rm: brace range goes down" '        sign = 1 if b >= a else -1
        out = []' '        sign = 1
        out = []'
mutant $B guard-bash.sh "rm: brace range zero padding" '        width = max(len(lo), len(hi)) if pad else 0' '        width = 0'
mutant $B guard-bash.sh "rm: brace range plus sign with padding asks" '        if pad and ("+" in lo or "+" in hi):
            return None' '        if False:
            return None'
mutant $B guard-bash.sh "rm: brace range too many words asks" '            pieces = brace_sequence(body)
            if pieces is None:
                return None' '            pieces = brace_sequence(body)
            if False:
                return None'
mutant $B guard-bash.sh "nested: a word with a dollar-brace is nested" 'if re.search(r"\$\{|\$\(|`", word[m.end():i]):' 'if re.search(r"\$\{x|\$\(|`", word[m.end():i]):'
mutant $B guard-bash.sh "nested: the word ends at its own brace" '            depth += {"{": 1, "}": -1}.get(word[i], 0)' '            depth += {"{": 1}.get(word[i], 0)'
mutant $B guard-bash.sh "deadline: the ask reaches Claude Code" 'except GuardStop as stop:
    ask(stop.reason)' 'except GuardStop as stop:
    pass'
mutant $B guard-bash.sh "gh: a cluster walks its letters" '    for j in range(1, len(t)):
        if t[j] in GH_VALUE_LETTERS:' '    for j in range(1, 1):
        if t[j] in GH_VALUE_LETTERS:'
mutant $B guard-bash.sh "gh: a cluster value takes the rest of the token" '            if rest:
                return 1, t[j], rest' '            if False:
                return 1, t[j], rest'
mutant $B guard-bash.sh "gh: the second look at the arguments" ' or gh_argument_names_marketplace(args)' ''
mutant $B guard-bash.sh "nested: the ? operator is an operator" '(?::?[-=+?]|%%?|##?)")

' '(?::?[-=+]|%%?|##?)")

'
mutant $B guard-bash.sh "nested: every word is checked first" '    if nested_expansion(word):
        raise GuardStop(' '    if False:
        raise GuardStop('
mutant $B guard-bash.sh "gh: options skipped with their values" '        opt = gh_option(args, i)
        if opt:
            i += opt[0]
            continue' '        opt = gh_option(args, i)
        if opt:
            i += 1
            continue'
mutant $B guard-bash.sh "gh: -R is read only where an option stands" '        i += opt[0] if opt else 1
    return found, []' '        i += 1
    return found, []'
mutant $B guard-bash.sh "gh merge: the last -R wins" 'flag = values[-1] if values else ""' 'flag = values[0] if values else ""'
mutant $B guard-bash.sh "gh merge: --repo= is read" '        name, eq, value = t.partition("=")
        if eq:
            return 1, name, value' '        name, eq, value = t.partition("=")
        if eq:
            return 1, name, None'
mutant $B guard-bash.sh "rm: brace range letters" '    letters = [chr(a + sign * step * k) for k in range(abs(b - a) // step + 1)]' '    letters = [chr(a), chr(b)]'
mutant $B guard-bash.sh "rm: a letter range over a backslash or backtick asks" '    if any(c in "\\`" for c in letters):' '    if False:'
mutant $B guard-bash.sh "gh merge: -Rvalue is read" '            rest = t[j + 1:]
            if len(rest) > 1' '            rest = ""
            if len(rest) > 1'
mutant $B guard-bash.sh "gh merge: -R=value drops the =" '            if len(rest) > 1 and rest[0] == "=":' '            if False:'
mutant $B guard-bash.sh "gh merge: a bare = is the value, not stripped to nothing" '            if len(rest) > 1 and rest[0] == "=":' '            if rest[:1] == "=":'
mutant $B guard-bash.sh "gh: the second look spares the text of -b" '        if i > 0 and args[i - 1] in MERGE_TEXT_OPTS:
            continue' '        if False:
            continue'
mutant $B guard-bash.sh "gh: the second look spares --body=" '        if tok.startswith(("--subject=", "--body=")) or (tok[:1] == "-" and tok[1:2] in ("t", "b") and tok[:2] != "--"):
            continue' '        if False:
            continue'
mutant $B guard-bash.sh "gh: the second look finds a slug in any case" '        if MARKETPLACE_SLUG not in urllib.parse.unquote(tok).lower():' '        if MARKETPLACE_SLUG not in urllib.parse.unquote(tok):'
mutant $B guard-bash.sh "gh: an odd repository value asks" 'if brace_unreadable or repo == "?" or (repo and not GH_REPO_RE.fullmatch(repo)):' 'if brace_unreadable or repo == "?":'
mutant $B guard-bash.sh "gh: pr merge is found by the cluster reading too" 'if any(w[:2] == ["pr", "merge"] for w in (words, gh_words(args_x), gh_words_pr(args), gh_words_pr(args_x))):' 'if words[:2] == ["pr", "merge"]:'
mutant $B guard-bash.sh "gh: gist create looks at every non-option word" '
                                                or any(sensitive(a) for a in args if not a.startswith("-"))):' '):'
mutant $B guard-bash.sh "r4: -R values before the last are looked at" 'for v in values + after_dd + [repo]):' 'for v in [repo]):'
mutant $B guard-bash.sh "r4: the double dash stops the options" '        if args[i] == "--":
            return found, args[i + 1:]' '        if args[i] == "--":
            i += 1
            continue'
mutant $B guard-bash.sh "r4: gh tokens are brace-expanded" '            alts = brace_alternatives(a)
            if alts is None:
                brace_unreadable = True' '            alts = [a]
            if alts is None:
                brace_unreadable = True'
mutant $B guard-bash.sh "r4: a brace gh cannot read asks" 'if brace_unreadable or repo == "?"' 'if repo == "?"'
mutant $B guard-bash.sh "r4: special parameters are names" 'PARAM_OP_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*])(:?' 'PARAM_OP_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*|[0-9]+)(:?'
mutant $B guard-bash.sh "r4: range endpoints as written" 'return out + [e for e in dict.fromkeys((lo, hi, str(a), str(b))) if e not in out]' 'return out'
mutant $B guard-bash.sh "r4: a non-range reads its endpoints" '                    pieces = ends[:2]' '                    i += 1
                    continue'
mutant $B guard-bash.sh "r4: gh pr merge is read on the expanded text too" '            for reading in ([args] if args_x == args else [args, args_x]):' '            for reading in [args]:'
mutant $B guard-bash.sh "r4: a pull request selector of a variable asks" '    if any(re.search(r"[$`(]", w) for w in words[2:]):' '    if False:'
# The false-alarm work of 1.0.3 had its own splitter for groups and subshells, a second time limit and a wrapper
# retry; 1.0.5 to 1.0.7 replaced all three, so their mutants went with them (their cases stay in the suite).
# The shells added in 1.1.0 (ash, mksh, yash, posh, csh, tcsh, fish) are named twice, in SHELL_WORD_RE and in
# SHELL_NAMES, like ssh: a mutant of one is covered by the other. A wrapper _names_shell cannot read (`sudo -s`)
# counts as a shell, but such a command asks on its own as well, so a mutant of that cannot fail either.
mutant $B guard-bash.sh "heredocs: su and script read stdin" '                              or program[0] in ("eval", "source", ".", "su", "script"))' '                              or program[0] in ("eval", "source", "."))'
mutant $B guard-bash.sh "t4 git: a job tmp root is no scratch clone" '            parts[:len(hp)] == hp and parts[len(hp):len(hp) + 2] == [".claude", "jobs"] and len(parts) >= len(hp) + 5' '            parts[:len(hp)] == hp and parts[len(hp):len(hp) + 2] == [".claude", "jobs"] and len(parts) >= len(hp) + 4'
mutant $B guard-bash.sh "t4 nc: a -z probe passes" '    return any("z" in c for c in shorts) or "zero-io" in longs' '    return False'
mutant $B guard-bash.sh "t5 git add: an example env file" '                (base.startswith(".env") and not SAFE_ENV_RE.match(base))' '                (base.startswith(".env"))'
mutant $B guard-bash.sh "t5 env: an example after any parts" 'SAFE_ENV_RE = re.compile(r"^\.env(\.[\w-]+)*\.(example|sample|template|dist)$")' 'SAFE_ENV_RE = re.compile(r"^\.env\.(example|sample|template|dist)$")'
mutant $B guard-bash.sh "t5 hosts: us.sentry.io" '"api.trigger.dev", "us.sentry.io",' '"api.trigger.dev",'
mutant $B guard-bash.sh "t5 chmod: the mode is no path" '            paths = paths[1:]  # the mode, owner or group comes first' '            pass  # the mode, owner or group comes first'
mutant $B guard-bash.sh "t5 chmod: a reference keeps every path" '        if args and not any(t.startswith("--reference") for t in tokens[1:]) and (' '        if args and ('
mutant $B guard-bash.sh "t5 crontab: redirections are no arguments" '    cron_args = [t for t in tokens[1:] if not REDIRECT_RE.match(t) and not LEAD_REDIRECT_RE.match(t)]' '    cron_args = tokens[1:]'
mutant $B guard-bash.sh "t5 git config: a key alone reads" '                if i + 1 >= len(git_args0) and "=" not in t:' '                if False:'
mutant $B guard-bash.sh "t5 git: the gh credential helper" '    "credential.helper": ("", "!gh auth git-credential", "!/usr/bin/gh auth git-credential",' '    "credential.helper": ("", "!/usr/bin/gh auth git-credential",'
mutant $M guard-mcp.sh "t5 dokploy: provider lists (MCP)" '"security", "githubProviders", "gitlabProviders",' '"security",'
mutant $B guard-bash.sh "t3 sql: every statement is read" '    for stmt in sql.split(";"):' '    for stmt in sql.split(";")[:1]:'
mutant $B guard-bash.sh "t3 sql: a pipe stage prints its arguments" '        return " ".join(w for w in words[1:] if not re.match(r"^-[neE]+$", w))' '        return text'
# git_in_scratch refuses a relative or unexpanded `-C` before it looks at the folder; such a folder never has a
# `.git` of its own at the hook's time either, so a mutant of that refusal cannot fail. Nor can one of the /tmp
# root rule of scratch_like: the suite cannot make /tmp itself a repository.
mutant $B guard-bash.sh "r git: a scratch clone passes" '        return False
    return True


BRACE_LIMIT' '        return False
    return False


BRACE_LIMIT'
mutant $B guard-bash.sh "r git: a command that moves folders makes it unknown" '    if GIT_ELSEWHERE_RE.search(COMMAND_TEXT) or MOVES_FOLDERS_RE.search(COMMAND_TEXT):' '    if GIT_ELSEWHERE_RE.search(COMMAND_TEXT):'
mutant $B guard-bash.sh "r git: a git dir in the command makes it unknown" '    if GIT_ELSEWHERE_RE.search(COMMAND_TEXT) or MOVES_FOLDERS_RE.search(COMMAND_TEXT):' '    if MOVES_FOLDERS_RE.search(COMMAND_TEXT):'
mutant $B guard-bash.sh "r git: --git-dir and -c make it unknown" '        elif tok in GIT_GLOBAL_OPTS_WITH_VALUE or tok.startswith(("--git-dir", "--work-tree", "--config-env", "-c")):' '        elif False:'
mutant $B guard-bash.sh "r git: a .git that is a link is no clone of its own" '    if os.path.islink(dot) or not os.path.isdir(dot):' '    if not os.path.isdir(dot):'
mutant $B guard-bash.sh "r git: core.worktree in the clone's config" '            if len(text) > 65536 or re.search(r"worktree|\[\s*include", text, re.I):' '            if False:'
mutant $B guard-bash.sh "r nc: a program to run is no probe" '    if any(set(c) & set("eclLxX") for c in shorts):' '    if False:'
mutant $B guard-bash.sh "r nc: a proxy is no probe" 'or n.startswith("proxy") for n in longs):' 'for n in longs):'
mutant $B guard-bash.sh "r sql: a test database may be dropped" '        if not (m and TEST_WORD_RE.search(m.group(2))):' '        if True:'
mutant $B guard-bash.sh "r sql: test is a whole word" 'TEST_WORD_RE = re.compile(r"(?:^|[-_.])(?:tests?|e2e|ci)(?:$|[-_.0-9])", re.I)' 'TEST_WORD_RE = re.compile(r"test|e2e|ci", re.I)'
mutant $B guard-bash.sh "r sql: an escape is not read" '    if "\\" in sql:
        return True' '    if False:
        return True'
mutant $B guard-bash.sh "r git: the gh helper of a URL" '    if k.startswith("credential.") and k.endswith(".helper"):' '    if False:'
mutant $B guard-bash.sh "r shells: the -c string of every shell is read" '    if prog0 in SHELL_PROGRAMS and depth < 3:' '    if prog0 in ("bash", "sh", "zsh", "dash", "ksh") and depth < 3:'
mutant $B guard-bash.sh "r shells: a pipe into every shell asks" 'INTERPRETERS = SHELL_PROGRAMS + (' 'INTERPRETERS = ("bash", "sh", "zsh", "dash", "ksh") + ('
mutant $B guard-bash.sh "r rm: other users' Claude folders are shared" 'for _uid in sorted({0, 1, 1000, 1001, 65534, os.getuid()}):' 'for _uid in sorted({0, os.getuid()}):'
mutant $B guard-bash.sh "r nc: a name built at run time is no probe" 'nc_probe(tokens[1:]) and not any(c in raw for c in "$`"):' 'nc_probe(tokens[1:]):'
mutant $B guard-bash.sh "r git: an include in the clone's config" 'r"worktree|\[\s*include"' 'r"worktree"'
# Five mutants of the false-alarm work's round 4 (tokens after `--`, a URL's slug decoded, letter range endpoints, the
# literal text of a non-range, gh pr merge read on the original text) cannot fail on top of 1.0.7: the marketplace
# check of 1.0.5 to 1.0.7 reads every token whole and asks the same cases on its own. Their cases stay in the suite.
mutant $B guard-bash.sh "d docker: another daemon counts as remote" '    if REMOTE or not docker_elsewhere(tokens):' '    if True:'
mutant $B guard-bash.sh "d docker: DOCKER_HOST in the command" '    return bool(DOCKER_ELSEWHERE_RE.search(COMMAND_TEXT))' '    return False'
mutant $B guard-bash.sh "d docker: a host option in a cluster" '            if not tok.startswith("--") and any(ch in "Hc" for ch in tok[1:]):' '            if False:'
mutant $B guard-bash.sh "d docker: a cluster takes the next word" '        elif tok.startswith("-") and not tok.startswith("--") and len(tok) > 2 and tok[-1] in "Hcl":' '        elif False:'
# The quick exit of the wrapper never takes a PreToolUse payload: its own event name is checked first, and a
# command's text is JSON-escaped, so no command can carry the after-call event name; a mutant of that check
# cannot fail.
mutant $B guard-bash.sh "m: an approved pair passes" '        if pairs and not pairs <= approved_sends():' '        if pairs:'
mutant $B guard-bash.sh "m: every pair must be approved" '        if pairs and not pairs <= approved_sends():' '        if pairs and not pairs & approved_sends():'
mutant $B guard-bash.sh "m: the ask leaves a note" '        os.replace(tmp, os.path.join(folder, tid + ".json"))' '        pass'
mutant $B guard-bash.sh "m: the hook after the call remembers" '            remember_approval(payload)' '            pass'
mutant $B guard-bash.sh "m: the note is taken after the call" '            if path == note or time.time() - os.path.getmtime(path) > 86400:' '            if time.time() - os.path.getmtime(path) > 86400:'
mutant $B guard-bash.sh "m: the quick exit only without a note" '        [ -f "${CLAUDE_PLUGIN_DATA}/pending/$tid.json" ] && noted=1' '        true'
mutant $B guard-bash.sh "m: only a prompting mode remembers" '            if payload.get("permission_mode") in PROMPTING_MODES:' '            if True:'
mutant $B guard-bash.sh "m: the ask names every pair" '", ".join("${} to {}".format(k, h) for k, h in sorted(pairs))' '"${} to {}".format(*sorted(pairs)[0])'
# 1.2.0: refusals that go back to the agent, temporary branches, harmless commands. Their cases have one-letter labels:
#   CASES='^[a-z]: ' ONLY='1.2 ' bash tests/in-container.sh mutants.sh   runs these mutants against these cases only
mutant $B guard-bash.sh "1.2 hint: it refuses, it does not ask" '    if not isinstance(reason, Hint):' '    if True:'
mutant $B guard-bash.sh "1.2 hint: a prefix keeps it a hint" '    return type(reason)(prefix + reason)' '    return prefix + reason'
mutant $B guard-bash.sh "1.2 hint: a merge in an unknown folder" '        if state is None:' '        if False:'
mutant $B guard-bash.sh "1.2 hint: the marketplace clone asks" '        hit = state
' '        hit = False
'
mutant $B guard-bash.sh "1.2 sql: only when every risky statement names a variable" 'all(VAR_DROP_RE.match(s) for s in sql.split(";") if sql_risky(s))' 'any(VAR_DROP_RE.match(s) for s in sql.split(";") if sql_risky(s))'
mutant $B guard-bash.sh "1.2 pkill: children of a process pass" 'not (prog0 == "pkill" and kills_children(tokens[1:])):' 'not False:'
mutant $B guard-bash.sh "1.2 pkill: never the children of init" 'all(int(p) > 2 for p in parents.split(","))' 'all(int(p) > 1 for p in parents.split(","))'
mutant $B guard-bash.sh "1.2 pkill: an unknown option is not read past" '        else:
            return False
    return bool(re.fullmatch(r"[0-9]+(?:,[0-9]+)*", parents))' '        else:
            i += 1
    return bool(re.fullmatch(r"[0-9]+(?:,[0-9]+)*", parents))'
mutant $B guard-bash.sh "1.2 push: temporary branches pass" '    if git_sub == "push" and not push_to_temporary(git_args):' '    if git_sub == "push":'
mutant $B guard-bash.sh "1.2 push: temporary branches pass by :name" '    if git_sub == "push" and not push_to_temporary(git_args) and any(' '    if git_sub == "push" and any('
mutant $B guard-bash.sh "1.2 push: every destination counts" 'or not TEMP_BRANCH_RE.fullmatch(dst):
            return False
    return True' 'or not TEMP_BRANCH_RE.fullmatch(dst):
            return False
        return True'
mutant $B guard-bash.sh "1.2 push: the whole destination counts" 'or not TEMP_BRANCH_RE.fullmatch(dst):' 'or not TEMP_BRANCH_RE.search(dst):'
mutant $B guard-bash.sh "1.2 push: a forced push needs its destination" '        elif not colon:
            return False' '        elif not colon:
            dst, src = spec, ""'
mutant $B guard-bash.sh "1.2 push: the source is literal" '        if not re.fullmatch(r"[A-Za-z0-9._/@^~-]*", src) or not TEMP' '        if not TEMP'
mutant $B guard-bash.sh "1.2 push: only plain options" '            if t not in PUSH_PLAIN_OPTIONS:' '            if False:'
mutant $B guard-bash.sh "1.2 push: the remote is a name" '    if len(words) < 2 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", words[0]):' '    if len(words) < 2:'
mutant $B guard-bash.sh "1.2 switch: a new branch passes" 'not (git_sub == "switch" and makes_new_branch(tokens, git_args, depth)):' 'not False:'
mutant $B guard-bash.sh "1.2 switch: an existing branch asks" '    return res.returncode == 1  # 0' '    return res.returncode in (0, 1)  # 0'
mutant $B guard-bash.sh "1.2 switch: no repository asks" '    return res.returncode == 1  # 0' '    return res.returncode != 0  # 0'
mutant $B guard-bash.sh "1.2 switch: a discard option asks" '    if any(t == "-f" or names_long_option(t, "force", "discard-changes") or short_cluster_has(t, "f", "bBcCo") for t in args):' '    if False:'
mutant $B guard-bash.sh "1.2 switch: a shell of its own asks" '    if depth or REMOTE or IN_CONTAINER or GIT_ELSEWHERE_RE' '    if REMOTE or IN_CONTAINER or GIT_ELSEWHERE_RE'
mutant $B guard-bash.sh "1.2 switch: a git dir asks" 'or IN_CONTAINER or GIT_ELSEWHERE_RE.search(COMMAND_TEXT) or ELSEWHERE' 'or IN_CONTAINER or ELSEWHERE'
mutant $B guard-bash.sh "1.2 switch: another folder or user asks" ' or ELSEWHERE_WORDS_RE.search(COMMAND_TEXT):' ':'
mutant $B guard-bash.sh "1.2 switch: a second name asks" '    if any(t != "-C" and re.match(r"-[A-Za-z]*C", t) for t in args):' '    if False:'
mutant $B guard-bash.sh "1.2 switch: a name made earlier asks" '    if COMMAND_TEXT.find(names[0]) != COMMAND_TEXT.find("-C " + names[0]) + 3:' '    if False:'
mutant $B guard-bash.sh "1.2 git: the editor that does nothing" 'not git_value_safe(key, val) and not quiet_editor:' 'not git_value_safe(key, val):'
mutant $B guard-bash.sh "1.2 docker: the processes of the host still ask" 't in ("--pid=host", "--userns=host") or (' 't in ("--userns=host",) or ('
mutant $B guard-bash.sh "1.2 docker: the same with a space" '                t in ("--pid", "--userns") and i + 1' '                t in ("--userns",) and i + 1'
mutant $B guard-bash.sh "1.2 timer: an own timer passes" '        if stops_own_timer(tokens[1:]):' '        if False:'
mutant $B guard-bash.sh "1.2 timer: systemd must call every one transient" 'res.stdout.split() == ["yes"] * len(units)' '"yes" in res.stdout.split()'
mutant $B guard-bash.sh "1.2 timer: timers only" '[A-Za-z0-9:_.@-]*\.timer", u)' '[A-Za-z0-9:_.@-]*", u)'
mutant $B guard-bash.sh "1.2 timer: stop only" '    if args[:1] != ["stop"] or not units' '    if not units'
mutant $B guard-bash.sh "1.2 timer: this server only" '    if REMOTE or IN_CONTAINER or XARGS_RE.search(COMMAND_TEXT):' '    if IN_CONTAINER or XARGS_RE.search(COMMAND_TEXT):'
mutant $B guard-bash.sh "1.2 timer: not in a container" '    if REMOTE or IN_CONTAINER or XARGS_RE.search(COMMAND_TEXT):' '    if REMOTE or XARGS_RE.search(COMMAND_TEXT):'
mutant $B guard-bash.sh "1.2 timer: words that xargs adds" '    if REMOTE or IN_CONTAINER or XARGS_RE.search(COMMAND_TEXT):' '    if REMOTE or IN_CONTAINER:'
mutant $B guard-bash.sh "1.2 timer: a redirection is still a write" '        if stops_own_timer(tokens[1:]):
            return check_system_writes(prog, tokens, raw)' '        if stops_own_timer(tokens[1:]):
            return None'
mutant $B guard-bash.sh "1.2 push: words that xargs adds" '    if XARGS_RE.search(COMMAND_TEXT):' '    if False:'
mutant $B guard-bash.sh "1.2 nft: a second command in the same words" '    if any(c in t for t in args for c in ";{}\n"):' '    if False:'
mutant $B guard-bash.sh "1.2 nft: options in front of list" '    while args and NFT_FLAGS_RE.fullmatch(args[0]):' '    while False:'
mutant $B guard-bash.sh "1.2 nft: list only" '    return args[:1] == ["list"]' '    return True'
mutant $B guard-bash.sh "1.2 iptables: a command glued to its chain" '    if any(c not in "LS" for c in commands) or any(' '    if any('
mutant $B guard-bash.sh "1.2 iptables: a long option that changes" '"append", "check", "delete", "delete-chain", "insert", "replace", "flush", "zero",' '"append",'
mutant $B guard-bash.sh "1.2 hint: kill of what pgrep finds" '    if prog0 == "kill" and KILL_BY_NAME_RE' '    if False and KILL_BY_NAME_RE'
mutant $B guard-bash.sh "1.2 hint: the same through xargs" 'KILL_BY_NAME_RE.search(COMMAND_TEXT if via_xargs else raw_segment)' 'KILL_BY_NAME_RE.search(raw_segment)'
mutant $B guard-bash.sh "1.2 hint: dropdb is DROP DATABASE" '    if prog == "dropdb":' '    if False:'
mutant $B guard-bash.sh "1.2 hint: a merge through the API" '            if re.search(r"/pulls/[^/\s' '            if False and re.search(r"/pulls/[^/\s'
mutant $B guard-bash.sh "1.2 iptables: its version" '    if args and all(t in ("-V", "--version", "-h", "--help") for t in args):' '    if False:'
mutant $B guard-bash.sh "1.2 shell: a syntax check passes" 'and without_redirects(args) == ["-n"]:' 'and False:'
mutant $B guard-bash.sh "1.2 shell: a syntax check and nothing else" 'and without_redirects(args) == ["-n"]:' 'and "-n" in args:'
mutant $B guard-bash.sh "1.2 shell: +n is no script file" 'and not (a.startswith("+") and prog in SHELL_PROGRAMS)]' ']'
mutant $B guard-bash.sh "1.2 words: a substitution behind an assignment" 'shlex.split(without_assigned_substitutions(raw_segment), posix=True)' 'shlex.split(raw_segment, posix=True)'
mutant $B guard-bash.sh "1.2 words: the command behind the substitution" 'text = m.group(1) + "$_" + text[_paren_end(text, m.end()):]' 'text = m.group(1) + "$_"'
mutant $B guard-bash.sh "1.2 scp: the key it signs in with stays here" '    args = scp_files(tokens[1:]) if prog == "scp" else [' '    args = ['
mutant $B guard-bash.sh "1.2 scp: no option behind the first file" '    return args[i:]


def check_copy_out' '    return [a for k, a in enumerate(args) if k >= i and args[k - 1] != "-i"]


def check_copy_out'
mutant $B guard-bash.sh "1.2 scp: no option behind --" '        if args[i] == "--":
            return args[i + 1:]
        for k, ch' '        for k, ch'
mutant $B guard-bash.sh "1.2 key: one key to its own service" '        if ONE_KEY_RE.fullmatch(m.group(1) or "") and' '        if False and'
mutant $B guard-bash.sh "1.2 key: every host must be trusted" 'and all(host_trusted(h, trusted_suffixes()) for h in remote):' 'and any(host_trusted(h, trusted_suffixes()) for h in remote):'
mutant $B guard-bash.sh "1.2 key: nothing behind the one key" '        if ONE_KEY_RE.fullmatch(m.group(1) or "") and' '        if ONE_KEY_RE.match(m.group(1) or "") and'
mutant $B guard-bash.sh "1.2 job: a clone in the folder of a job" '    return not scratch(p) and not scratch_like(p) and' '    return not scratch(p) and'
mutant $B guard-bash.sh "1.2 job: a folder of clones there" 'or scratch(p) or scratch_like(p) or os.path.basename(p) in NOT_A_WORKSPACE:' 'or scratch(p) or os.path.basename(p) in NOT_A_WORKSPACE:'
mutant $B guard-bash.sh "1.2 job: its files are no secrets by their place" 'under(p, SENSITIVE_DIRS) and not scratch_like(p))' 'under(p, SENSITIVE_DIRS))'
mutant $B guard-bash.sh "1.2 ssh: the substitutions of a remote command" '                for text in nested_texts(remote_cmd):' '                for text in [remote_cmd]:'
mutant $B guard-bash.sh "1.2 redirect: the word behind a bare one" 'and HARMLESS_TARGET_RE.fullmatch(args[i + 1]):' 'and True:'
mutant $B guard-bash.sh "1.2 redirect: a target with more in it" 'if not m or re.search(r"[\s;]", target):' 'if not m:'
mutant $B guard-bash.sh "1.2 hint: dropdb, the options behind the name" '                value = not value and bool(DROPDB_VALUE_RE.fullmatch(t))' '                value = False'
mutant $B guard-bash.sh "1.2 hint: dropdb, every word is a name" '            if value or t.startswith("-"):' '            if value or t.startswith("-") or t == "shop":'
mutant $B guard-bash.sh "1.2 hint: the children of init" '(?!\"?0*[012]\b)' ''
mutant $B guard-bash.sh "1.2 hint: dropdb, a glued value" 'r"-[^-hpU]*[hpU]|--' 'r"-[^-]*[hpU]|--'
# 1.3.0: a prompt explains itself in the language of the user
mutant $B guard-bash.sh "1.3 explain: never goes back" '    if in_a_row < EXPLAIN_ROW and (told == 0 or told < EXPLAIN_TRIES and not done):' '    if False:'
mutant $B guard-bash.sh "1.3 explain: a good explanation asks at once" '    if in_a_row < EXPLAIN_ROW and (told == 0 or told < EXPLAIN_TRIES and not done):' '    if in_a_row < EXPLAIN_ROW and (told < EXPLAIN_TRIES and not done):'
mutant $B guard-bash.sh "1.3 explain: goes back only once" '    if in_a_row < EXPLAIN_ROW and (told == 0 or told < EXPLAIN_TRIES and not done):' '    if in_a_row < EXPLAIN_ROW and told == 0:'
mutant $B guard-bash.sh "1.3 explain: goes back for ever" 'EXPLAIN_TRIES = 2' 'EXPLAIN_TRIES = 99'
mutant $B guard-bash.sh "1.3 explain: the answered question is forgotten" '    forget(note)
    forget(row)' '    forget(row)'
mutant $B guard-bash.sh "1.3 explain: a command that changes with every try" 'in_a_row < EXPLAIN_ROW and' 'True and'
mutant $B guard-bash.sh "1.3 explain: the row ends with the prompt" '    forget(note)
    forget(row)' '    forget(note)'
mutant $B guard-bash.sh "1.3 explain: a note per session" 'note_file(folder, session, re.sub(r"\d+", "0", reason)), note_file(folder, session)' 'note_file(folder, re.sub(r"\d+", "0", reason)), note_file(folder, session)'
mutant $B guard-bash.sh "1.3 explain: a note per finding" 'note_file(folder, session, re.sub(r"\d+", "0", reason)), note_file(folder, session)' 'note_file(folder, session, "x"), note_file(folder, session)'
mutant $B guard-bash.sh "1.3 explain: a number in the finding" 'note_file(folder, session, re.sub(r"\d+", "0", reason)), note_file(folder, session)' 'note_file(folder, session, reason), note_file(folder, session)'
mutant $B guard-bash.sh "1.3 explain: where nobody is asked" 'or not session or payload.get("permission_mode") not in PROMPTING_MODES:
        ask(reason)' 'or not session:
        ask(reason)'
mutant $B guard-bash.sh "1.3 explain: a call without a session" '    if not folder or not session or' '    if not folder or'
mutant $B guard-bash.sh "1.3 explain: four parts" '>= 2) >= 4' '>= 2) >= 1'
mutant $B guard-bash.sh "1.3 explain: a part has letters" 'if sum(ch.isalpha() for ch in p) >= 2) >= 4' 'if True) >= 4'
mutant $B guard-bash.sh "1.3 explain: the language of the user" '            and script in (None, script_of(text)))' '            and True)'
mutant $B guard-bash.sh "1.3 explain: no words of the user, any language" '            and script in (None, script_of(text)))' '            and script == script_of(text))'
mutant $B guard-bash.sh "1.3 language: the newest messages first" 'at = data.rfind(b"\n", 0, end) + 1' 'at = data.find(b"\n", 0, end) + 1'
mutant $B guard-bash.sh "1.3 language: names of programs are Latin" 'max(others)[0] >= 0.3 * sum(counts.values())' 'max(others)[0] >= 0.9 * sum(counts.values())'
mutant $B guard-bash.sh "1.3 language: another agent is not the user" '    if origin and origin.get("kind") != "human" or note and not origin:' '    if note and not origin:'
mutant $B guard-bash.sh "1.3 language: a summary is not the user" '("isMeta", "isCompactSummary", "isSidechain")' '("isMeta", "isSidechain")'
mutant $B guard-bash.sh "1.3 language: a brief is not the user" '("isMeta", "isCompactSummary", "isSidechain")' '("isMeta", "isCompactSummary")'
mutant $B guard-bash.sh "1.3 language: a text of the harness is not the user" '("isMeta", "isCompactSummary", "isSidechain")' '("isCompactSummary", "isSidechain")'
mutant $B guard-bash.sh "1.3 language: what was sent to the model is not the user" 'if row.get("type") not in ("user", "attachment") or any(' 'if any('
mutant $B guard-bash.sh "1.3 language: an interrupted call" 'text.startswith(("/", "[Request interrupted"))' 'text.startswith("/")'
mutant $B guard-bash.sh "1.3 language: a shell command of the user" '|local-command|bash|ide)' '|local-command|ide)'
mutant $B guard-bash.sh "1.3 language: the file open in the editor" '|local-command|bash|ide)' '|local-command|bash)'
mutant $B guard-bash.sh "1.3 language: no blanks between words" ' or len(NO_BLANKS_RE.findall(text)) >= 6:' ':'
mutant $B guard-bash.sh "1.3 language: a broken row" '                    except (ValueError, TypeError, AttributeError, RecursionError):
                        continue' '                    except (ValueError, TypeError, AttributeError, RecursionError):
                        break'
mutant $B guard-bash.sh "1.3 language: a row nested too deep" 'AttributeError, RecursionError):' 'AttributeError):'
mutant $B guard-bash.sh "1.3 language: a very long row" 'if end - at < ROW_LIMIT else b""' 'if True else b""'
mutant $B guard-bash.sh "1.3 language: what was pasted does not count" 'text = " ".join(PASTED_RE.sub(" ", str(text or "")).split())' 'text = " ".join(str(text or "").split())'
mutant $B guard-bash.sh "1.3 language: a slash command does not count" 'text.startswith(("/", "[Request interrupted"))' 'text.startswith("[Request interrupted")'
mutant $B guard-bash.sh "1.3 language: words typed while the agent works" 'or b'\''"queued_command"'\'' in line)' 'or False)'
mutant $B guard-bash.sh "1.3 language: a short answer does not count" 'text)) >= 3 or' 'text)) >= 1 or'
mutant $B guard-bash.sh "1.3 language: the hint quotes that language" 'said = next((w for w in words if script_of(w) == script), "")' 'said = ""'
mutant $B guard-bash.sh "1.3 echo: the explanation of another call" '    if explains:' '    if False:'
mutant $B guard-bash.sh "1.3 echo: refused for ever" '        if told < EXPLAIN_TRIES:' '        if True:'
mutant $M guard-bash.sh "1.3 echo: eight lines" 'if line][:8])' 'if line])'
mutant $M guard-mcp.sh "1.3 guard-mcp.sh: a long call names its risk" 'what if len(what) <= 300 else reason' 'what'
mutant $M guard-mcp.sh "1.3 guard-mcp.sh: the arguments are shown" '"{} {}".format(tool, json.dumps(args, ensure_ascii=False))' 'tool'
mutant $F guard-files.sh "1.3 guard-files.sh: an explanation is for one edit" 'p + json.dumps(args, sort_keys=True), shown)' 'p, shown)'
mutant $F guard-files.sh "1.3 guard-files.sh: a link is shown with its target" 'shown = p if target == p else' 'shown = p if True else'
mutant $F guard-files.sh "1.3 guard-files.sh: a line break in a name" 're.compile(r"(?s)' 're.compile(r"'
mutant $B guard-bash.sh "1.3 echo: a command behind it" 'explains = re.fullmatch(' 'explains = re.match('
mutant $B guard-bash.sh "1.3 echo: a poor explanation" '    if not explained(text, script):
        tries' '    if False:
        tries'
mutant $M guard-bash.sh "1.3 echo: nothing is kept" 'fh.write("\n".join([line for line in lines if line][:8])[:1200])' 'pass'
mutant $B guard-bash.sh "1.3 prompt: the finding when nothing was explained" '    ask("⚠ " + piece if done and piece' '    ask("⚠ " + piece if piece'
mutant $B guard-bash.sh "1.3 prompt: only the piece when it was explained" '    ask("⚠ " + piece if done and piece' '    ask("⚠ " + piece if False and piece'
mutant $B guard-bash.sh "1.3 prompt: a remembered yes is said in full" 'if done and piece and not YES_IS_REMEMBERED else text)' 'if done and piece else text)'
mutant $B guard-bash.sh "1.3 prompt: a long piece is cut" '            if len(piece) > PIECE_LIMIT:' '            if False:'
mutant $B guard-bash.sh "1.3 prompt: a risk behind the cut" 'piece[:PIECE_LIMIT] + "…", ""' 'piece[:PIECE_LIMIT] + "…", piece[:PIECE_LIMIT]'
mutant $B guard-bash.sh "1.3 prompt: hidden characters are written out" 'ch if ch.isprintable() else ch.encode' 'ch if True else ch.encode'
mutant $M guard-bash.sh "1.3 echo: hidden characters" 'ch if ch.isprintable() and ch != "⚠"' 'ch if ch != "⚠"'
mutant $M guard-bash.sh "1.3 echo: the sign of the guard" 'ch if ch.isprintable() and ch != "⚠"' 'ch if ch.isprintable()'
mutant $B guard-bash.sh "1.3 notes: an older day is dropped" '                if not told_count(path, 86400):' '                if False:'
mutant $B guard-bash.sh "1.3 notes: today stays" '                if not told_count(path, 86400):' '                if True:'
mutant $B guard-bash.sh "1.3 notes: one that cannot be removed" '        os.remove(path)
    except OSError:' '        os.remove(path)
    except ValueError:'
mutant $B guard-bash.sh "1.3 notes: no word of the command" 'hashlib.sha256("\0".join(parts).encode("utf-8", "replace")).hexdigest())' 're.sub(r"\W", "_", "".join(parts))[:200])'
for pair in "$M guard-mcp.sh" "$F guard-files.sh"; do
  set -- $pair
  C='    if not explained and told < EXPLAIN_TRIES and in_a_row < EXPLAIN_ROW:'
  mutant "$1" "$2" "1.3 $2: never goes back" "$C" '    if False:'
  mutant "$1" "$2" "1.3 $2: an explanation ends it" "$C" '    if told < EXPLAIN_TRIES and in_a_row < EXPLAIN_ROW:'
  mutant "$1" "$2" "1.3 $2: goes back for ever" "$C" '    if not explained and in_a_row < EXPLAIN_ROW:'
  mutant "$1" "$2" "1.3 $2: goes back only once" 'EXPLAIN_TRIES = 2' 'EXPLAIN_TRIES = 1'
  mutant "$1" "$2" "1.3 $2: a call that changes with every try" "$C" '    if not explained and told < EXPLAIN_TRIES:'
  mutant "$1" "$2" "1.3 $2: the prompt shows the explanation" '    if explained:' '    if False:'
  mutant "$1" "$2" "1.3 $2: the answered question is forgotten" '    for path in (note, row, text):' '    for path in (row, text):'
  mutant "$1" "$2" "1.3 $2: the row ends with the prompt" '    for path in (note, row, text):' '    for path in (note, text):'
  mutant "$1" "$2" "1.3 $2: the explanation is used once" '    for path in (note, row, text):' '    for path in (note, row):'
  mutant "$1" "$2" "1.3 $2: a note per session" 'note_file(folder, session, key), note' 'note_file(folder, key), note'
  mutant "$1" "$2" "1.3 $2: a note per question" 'note_file(folder, session, key), note' 'note_file(folder, session, "x"), note'
  mutant "$1" "$2" "1.3 $2: where nobody is asked" ' or payload.get("permission_mode") not in PROMPTING_MODES:' ':'
  mutant "$1" "$2" "1.3 $2: a call without a session" 'or not session or' 'or'
  mutant "$1" "$2" "1.3 $2: nothing can be noted" '        except OSError:
            ask(reason)
            return' '        except OSError:
            pass'
done
mutant $B guard-bash.sh "1.3 language: a queued line nobody typed" '!= "human" or note and not origin:' '!= "human":'
wait
for v in $(seq 1 "$n"); do cat "$D/$v.verdict"; done
# grep reads the files itself: `! cat … | grep -q` exited 0 when grep stopped early and cat died of SIGPIPE (pipefail)
if grep -q '^\(SURVIVED\|BAD\)' "$D"/*.verdict; then
  exit 1
fi
exit 0
