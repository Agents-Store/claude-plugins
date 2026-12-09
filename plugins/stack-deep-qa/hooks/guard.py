#!/usr/bin/env python3
"""PreToolUse hook of stack-deep-qa: the second layer behind `qa_guard.py`.

It denies a scanner that is started outside the guard (`qa_guard.py run ... -- <tool>` is the only
sanctioned way) and asks the human before a change to the QA scope, an approval, a run's ledger or the cached ownership
proof, before a `--yes` that installs, downloads or writes into the project, and before a browser driver that is
started outside the guard in a project under test.
It reads command text only. It is a defence against the agent's own mistakes and against injected
instructions, not a sandbox: a command built at run time (a variable, a script written to disk,
`xargs`, `eval`) is not seen.

Standard library only and no import from the plugin: the hook must keep working when the plugin is
converted for another agent and its scripts move. Every pattern here runs in linear time on
hostile input (no unbounded run before something that can fail), the command text is read by a
tokenizer of its own because `shlex` takes quadratic time on a long word, and a work budget bounds
the nested command strings, container commands and wrapper chains it unpacks. The hook never exits
non-zero and prints either one JSON object or nothing.
"""
from __future__ import annotations

import json
import os.path
import posixpath
import re
import sys
from collections import deque
from typing import Deque, Dict, FrozenSet, List, Optional, Tuple

sys.dont_write_bytecode = True

# Must equal `set(tools.TOOL_MIN_CLASS)` in skills/qa-guard/scripts/tools.py (a test holds it to that).
ATTACK_TOOLS: FrozenSet[str] = frozenset((
    "zap-baseline.py", "zap.sh", "zap", "zap-full-scan.py", "zap-api-scan.py", "nuclei", "schemathesis", "st",
    "cats", "nikto", "wapiti", "ffuf", "gobuster", "feroxbuster", "nmap", "masscan", "garak",
    "sqlmap", "dalfox", "sstimap", "sstimap.py", "commix", "commix.py", "ssrfmap", "ssrfmap.py", "strix",
    "shannon", "k6", "hydra", "msfconsole", "wfuzz", "dirb", "slowhttptest", "siege", "vegeta", "locust", "wrk"))
# Must equal `tools.AMBIGUOUS_NAMES`: scanner names that are also ordinary words; text that only mentions one asks nothing.
AMBIGUOUS_NAMES: FrozenSet[str] = frozenset((
    "st", "cats", "zap", "k6", "siege", "locust", "hydra", "shannon", "strix", "wrk", "vegeta"))
ZAP_IMAGES: FrozenSet[str] = frozenset(("zaproxy", "zap-stable", "zap-weekly", "zap-bare"))
READ_ONLY: FrozenSet[str] = frozenset(("cat", "head", "tail", "less", "more", "grep", "rg", "wc", "stat", "ls",
                                       "diff", "file", "sha256sum"))
READ_ONLY_GIT: FrozenSet[str] = frozenset(("diff", "log", "show", "status", "blame"))

DENY_MESSAGE = "stack-deep-qa: run {} through qa_guard.py run, so scope, rate limit and ledger apply."
SCOPE_MESSAGE = "stack-deep-qa: this changes the QA scope or an approval; only the human confirms it."
UNREADABLE_MESSAGE = ("stack-deep-qa: could not read this command; confirm it does not run a scanner "
                      "around the guard.")
CONSENT_MESSAGE = ("stack-deep-qa: --yes is the human's consent to install, download or write into the project; "
                   "the human confirms it.")
DRIVER_MESSAGE = "stack-deep-qa: drive the browser through qa_guard.py run, so scope, rate limit and ledger apply."

# script basename -> the subcommand whose `--yes` is the human's consent (the three commands the skills document)
CONSENT: Dict[str, str] = {"provision.py": "install", "static_scan.py": "update-db", "codify.py": "write"}
_DRIVER_PROGRAM = "playwright-cli"
_DRIVER_PACKAGE_RE = re.compile(r"@playwright/cli(@[^/]*)?", re.IGNORECASE)

_MAX_UNWRAP = 32
_STATE_DIR = ".deep-qa"
_SHELLS = frozenset(("bash", "sh", "zsh", "dash", "ksh", "fish", "pwsh", "powershell", "cmd"))
_SHELL_VALUE = frozenset(("-o", "+o", "-O", "+O", "--rcfile", "--init-file"))
# words that open a command inside a compound command: `if x; then nuclei; fi`, `{ nuclei; }`
_KEYWORDS = frozenset(("if", "then", "else", "elif", "while", "until", "do", "!", "{", "}"))

# wrapper -> (options that take a value, number of positional words to skip before the command);
# the same table as `tools._WRAPPERS`, kept in step by the parity test.
_WRAPPERS: Dict[str, Tuple[FrozenSet[str], int]] = {
    "env": (frozenset(("-u", "--unset", "-C", "--chdir")), 0),
    "sudo": (frozenset(("-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t", "-T", "-D", "-R", "--user", "--group",
                        "--close-from", "--host", "--prompt", "--other-user", "--role", "--type",
                        "--command-timeout", "--chdir", "--chroot")), 0),
    "doas": (frozenset(("-u", "-C")), 0),
    "nice": (frozenset(("-n", "--adjustment")), 0),
    "nohup": (frozenset(), 0),
    "timeout": (frozenset(("-k", "--kill-after", "-s", "--signal")), 1),
    "time": (frozenset(("-f", "--format", "-o", "--output")), 0),
    "stdbuf": (frozenset(("-i", "-o", "-e", "--input", "--output", "--error")), 0),
    "ionice": (frozenset(("-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid")), 0),
    "exec": (frozenset(("-a",)), 0),
    "command": (frozenset(), 0),
    "setsid": (frozenset(), 0),
    "xargs": (frozenset(("-a", "--arg-file", "-d", "--delimiter", "-E", "-I", "-L", "-n", "--max-args", "-P",
                         "--max-procs", "-s", "--max-chars", "--process-slot-var")), 0),
    "flock": (frozenset(("-w", "--timeout", "--wait", "-E", "--conflict-exit-code")), 1),
    "watch": (frozenset(("-n", "--interval")), 0),
    "busybox": (frozenset(), 0),
    "strace": (frozenset(("-o", "-e", "-p", "-s", "-u", "-E", "-a", "-b", "-I", "-O", "-P", "-S", "-X")), 0),
    "chroot": (frozenset(("--userspec", "--groups")), 1),
    # launchers (security review H1): each runs the command that follows its own options and positional words
    "taskset": (frozenset(), 1),
    "chrt": (frozenset(("-T", "-P", "-D", "--sched-runtime", "--sched-period", "--sched-deadline")), 1),
    "numactl": (frozenset(("-C", "--physcpubind", "-N", "--cpunodebind", "-m", "--membind", "-i", "--interleave",
                           "-p", "--preferred", "-w", "--weighted-interleave", "-S", "--shm", "-s", "--shmmap")), 0),
    "unbuffer": (frozenset(), 0),
    "setpriv": (frozenset(("--reuid", "--regid", "--ruid", "--rgid", "--euid", "--egid", "--groups", "--inh-caps",
                           "--ambient-caps", "--bounding-set", "--securebits", "--pdeathsig", "--selinux-label",
                           "--apparmor-profile", "--landlock-access", "--seccomp-filter", "--reset-env-var")), 0),
    "cpulimit": (frozenset(("-l", "--limit", "-p", "--pid", "-e", "--exe", "-P", "--path")), 0),
    "nsenter": (frozenset(("-t", "--target", "-S", "--setuid", "-G", "--setgid")), 0),
    "unshare": (frozenset(("--propagation", "-S", "--setuid", "-G", "--setgid", "--map-user", "--map-group",
                           "--map-users", "--map-groups", "--monotonic", "--boottime", "-R", "--root", "-w", "--wd")), 0),
}
_NPX_VALUE = frozenset(("-p", "--package"))
_NPX_CALL = _NPX_VALUE | frozenset(("-c", "--call"))
_ENV_SPLIT = frozenset(("-S", "--split-string"))
_COMMAND_VALUE = frozenset(("-c", "--command"))           # `su`, `script` and `flock` run STRING in a shell
_EXEC_FLAGS = frozenset(("-exec", "-execdir", "-ok", "-okdir"))      # `find` runs the command that follows
_HOLE = "\x00"          # stands for the command a substitution produced, in the segment that goes on after it
_PIPX_VALUE = frozenset(("--spec", "--python", "--pip-args", "--index-url"))
_UVX_VALUE = frozenset(("--from", "--with", "-p", "--python", "--index", "--default-index", "--index-url",
                        "--extra-index-url", "--with-requirements", "--env-file", "--directory", "--project"))
_UV_RUN_VALUE = frozenset((
    "--with", "--with-editable", "--with-requirements", "--extra", "--group", "--no-group", "--only-group",
    "-p", "--python", "--project", "--directory", "--env-file", "--package", "--index", "--default-index",
    "--index-url", "--extra-index-url", "-f", "--find-links", "--config-file", "--from", "--cache-dir"))
_POETRY_VALUE = frozenset(("-C", "--directory", "-P", "--project"))
_PYTHON_VALUE = frozenset(("-W", "-X", "--check-hash-based-pycs"))
_DOCKER_VALUE = frozenset((
    "-e", "-v", "-p", "-w", "-u", "--name", "--network", "--entrypoint", "--env-file", "--mount", "--platform",
    "--workdir", "--user", "--volume", "--publish",
    "--add-host", "--cap-add", "--cap-drop", "--cpus", "-m", "--memory", "--memory-swap", "--hostname", "-h", "--label", "-l",
    "--pull", "--restart", "--security-opt", "--tmpfs", "--ulimit", "--device", "--dns", "--group-add",
    "--cidfile", "--log-driver", "--pid", "--ipc", "--shm-size", "--gpus", "--pids-limit"))
_DOCKER_GLOBAL_VALUE = frozenset(("-H", "--host", "--context", "-c", "--config", "-l", "--log-level"))
_SSH_VALUE = frozenset(("-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-O", "-o", "-p",
                        "-Q", "-R", "-S", "-W", "-w"))

_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PYTHON_RE = re.compile(r"(python[0-9.]*|pythonw|py)")
_VERSION_CUT_RE = re.compile(r"[=<>!~\[;@ ]")
_WORD_SPECIAL_RE = re.compile(r"[\s'\"\\]")
_DQUOTE_RE = re.compile(r"[\"\\]")
_BLANKS_RE = re.compile(r"[ \t\r\f\v]+")
_OPERATORS_RE = re.compile(r"[;&|()<>`\n]+")
_AMP_REDIRECT_RE = re.compile(r"&(?=>)|(?<=[<>])&")      # the `&` of `&>`, `&>>`, `>&`, `<&`
_CLOBBER_RE = re.compile(r"(?<=>)\|")                    # the `|` of `>|`
_FD_RE = re.compile(r"[0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\}")  # the descriptor in front of a redirection: `2>`, `{fd}>`
_UNQUOTED_RE = re.compile(r"[^ \t\r\f\v\n;&|()<>`'\"\\]+")
_SUBST_RE = re.compile(r"\$\(|`")
_ANSI_QUOTE_RE = re.compile(r"['\\]")
_NAMES_SPLIT_RE = re.compile(r"[\s;&|()<>`'\"$=\\,:{}\[\]]+")
_EMBEDDED_RE = re.compile(r"(?<![\w.-])\.deep-qa(?=/)")      # matched on lower-cased text
_SUBSHELL_LEADERS = _KEYWORDS | {"time"}                  # a `(` right after these opens a subshell, not an argument
_TAIL_RE = re.compile(r"[^\s'\"`,;()\[\]{}<>|&]*")
_TAIL_LIMIT = 512


class _Syntax(Exception):
    """A string given to `env -S` with an unclosed quote or a trailing backslash."""


class _Fd(str):
    """A descriptor number or `{name}` that stood right before a redirection operator, quotes and blanks excluded."""
    __slots__ = ()


class _Piped(list):
    """A segment of words that stands right after a `|` (a pipe, not `||`): its standard input is the pipe."""
    __slots__ = ()


class _Budget(Exception):
    """The work budget for one command is spent."""


# --- reading a command line ------------------------------------------------------------------------


def _charge(budget: List[int], amount: int) -> None:
    budget[0] -= amount
    if budget[0] < 0:
        raise _Budget()


def _base(word: str) -> str:
    """Lower-case basename of a program word, without a `.exe` suffix."""
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _is_assign(word: str) -> bool:
    eq = word.find("=")
    return eq > 0 and _NAME_RE.fullmatch(word, 0, eq) is not None


def _read_bodies(text: str, start: int, pending: List[Tuple[str, bool, bool, List[str]]],
                 bodies: List[Tuple[str, List[str]]], extras: List[str]) -> int:
    """Read the heredoc bodies that begin at `start`, in order; return the index after the last one.

    A body runs to the first line equal to its delimiter (leading tabs stripped for `<<-`), or to the end
    of the text when no line is. Each body is kept with the segment of its `<<`. A body whose delimiter was not
    quoted and that holds `$(` or a backtick is added whole to `extras`: the shell runs its substitutions, and
    the tokenizer that reads quotes inside `$(...)` reads the text around them. Linear: every line is looked at once.
    """
    pos, size = start, len(text)
    for word, strip, quoted, segment in pending:
        first = pos
        while True:
            newline = text.find("\n", pos)
            line = text[pos:size if newline < 0 else newline]
            if (line.lstrip("\t") if strip else line) == word:
                body = text[first:pos]
                pos = size if newline < 0 else newline + 1
                break
            if newline < 0:
                body = text[first:]
                pos = size
                break
            pos = newline + 1
        bodies.append((body, segment))
        if not quoted and ("$(" in body or "`" in body):
            extras.append(body)
    pending.clear()
    return pos


def _split(text: str, budget: List[int], comments: bool = True
           ) -> Tuple[List[List[str]], List[str], List[Tuple[str, List[str]]], bool, Optional[str]]:
    """Split a command string into segments of words, the way a POSIX shell reads it.

    A segment ends at `;`, `&`, `|`, `(`, `)`, a backtick or a newline (a run of such characters is one
    separator). A redirection (`>`, `>>`, `<`, and with an ampersand `N>&M`, `N<&M`, `&>`, `&>>`) stays in the
    segment as a word of its own, without the ampersand. A `#` that starts a word outside quotes is a comment
    to the end of the line. Quotes and
    backslashes work as in a shell; `$'...'` and `$"..."` lose the `$`. The words around a `$(...)` or a
    backtick pair are one command: `echo $(date) st` is the segments `echo $ st` and `date`.
    A `$(` or a backtick inside double quotes starts a command of its own: the second return value lists those
    commands, each opened by its `$(` or backtick. A heredoc (`<<WORD`, `<<-WORD`, quoted or not; `<<<` is a
    here-string; `<<` inside `((` is a shift) puts the text from the next line to its delimiter line in the
    third return value, with the segment that holds its `<<`: the body is text, not commands, except that an
    unquoted delimiter lets the shell run its substitutions (a body that holds one joins `extras`, whole).
    A `#` after the `)` that closes a subshell, a `((...))` command or a `case` pattern starts a comment; after the
    closer of `$(`, `$((`, `<(`, `>(` or a backtick pair, or after a `(` that follows a word, it is a word part.
    The fourth return value says that the text is not well formed: a group (`(`, `$(`, a backtick) was left open,
    or a `)` closed nothing and no `case` came before it. With `comments` False a `#` is never a comment.
    A quote left open stops the reader: the segments and bodies it finished before that keep their place in the
    return values, and the fifth return value is the text it did not read, from the start of the segment it was in
    (None when it read to the end). A backslash at the very end of the text is a word of its own, as in bash.
    A word of digits (or `{name}`) that stands right before a redirection operator is an `_Fd`.
    Linear: every step consumes at least one character and looks at each character a bounded
    number of times.
    """
    _charge(budget, len(text))
    segments: List[List[str]] = []
    extras: List[str] = []
    bodies: List[Tuple[str, List[str]]] = []
    current: List[str] = []
    placed = False                       # `current` is already in `segments` (a command that goes on after `$(...)`)
    parts: List[str] = []
    started = False
    pending: List[Tuple[str, bool, bool, List[str]]] = []   # heredocs whose body starts at the next line:
    #                                                         (delimiter, strips tabs, quoted, segment of its `<<`)
    quoted = False                        # the word being read has a quote or a backslash in it
    arithmetic = 0                        # open `((` : a `<<` there is a shift
    boundary = True                       # a new word certainly starts here (a `#` is then a comment)
    arm: Optional[bool] = None            # set after `<<`: the next word is a delimiter (True: `<<-`)
    stack: List[Tuple[str, Optional[List[str]], bool, bool]] = []   # open `(`, `((`, `$(` and backtick: kind, outer, placed,
    #                                                                 joins (the word goes on after its closer: `$(`, `<(`, `>(`, a `(` after a word)
    pos, size = 0, len(text)
    ansi = False
    seen_case = False                     # a `case` word came before: a `)` that closes nothing is a pattern
    stray = False                         # a `)` closed nothing and no `case` came before it
    ticks = 0                             # open backtick pairs on `stack`
    halted = False                        # a quote was left open: the rest of the text is not read
    seg_start = 0                         # where the segment being read begins (the last separator seen)

    def end_word(before_redirect: bool = False) -> None:
        nonlocal parts, started, arm, quoted, seen_case
        word = "".join(parts)
        seen_case = seen_case or word == "case"
        if before_redirect and not quoted and _FD_RE.fullmatch(word):
            word = _Fd(word)
        parts, started = [], False
        current.append(word)
        if arm is not None:
            pending.append((word, arm, quoted, current))
            arm = None
        quoted = False

    def end_segment() -> None:
        nonlocal current, placed, seg_start
        if current and not placed and current != [_HOLE]:
            segments.append(current)
        current, placed = [], False
        seg_start = pos

    while pos < size:
        char = text[pos]
        if char in " \t\r\f\v":
            if started:
                end_word()
            pos = _BLANKS_RE.match(text, pos).end()          # type: ignore[union-attr]
            boundary = True
        elif char in ";&|()<>`\n":
            if started:
                end_word(char in "<>")
            arm = None                                       # `<<` without a word after it names no delimiter
            end = _OPERATORS_RE.match(text, pos).end()       # type: ignore[union-attr]
            operator = text[pos:end]
            boundary = operator[-1] in ";&|<>\n"             # a run with a parenthesis or a backtick decides below
            body_follows = bool(pending) and "\n" in operator
            if body_follows:                                 # the line ends: the heredoc bodies follow it
                cut = pos + operator.index("\n") + 1
                operator = text[pos:cut]
                end = _read_bodies(text, cut, pending, bodies, extras)
                boundary = True
            operator = _AMP_REDIRECT_RE.sub("", operator)    # `2>&1`, `&>`: redirections, not the `&` operator
            operator = _CLOBBER_RE.sub("", operator)         # `>|`: a redirection, not a pipe
            heredoc = (not body_follows and not arithmetic and operator.endswith("<<")
                       and not operator.endswith("<<<"))
            if not operator.strip("<>"):
                current.append(operator)
            elif "(" in operator or ")" in operator or "`" in operator:
                dollar = pos > 0 and text[pos - 1] == "$"
                after_word = bool(current) and not all(word in _SUBSHELL_LEADERS for word in current)
                if current and current[-1] == "!" and pos > 0 and text[pos - 1] == "!":
                    after_word = True                                       # `!(` with no blank is an extglob group: its `)` ends no word
                for index, symbol in enumerate(operator):
                    if symbol == "(":
                        if index == 0 and dollar and current:               # `$(`: the words around it are one command
                            if not placed:
                                segments.append(current)
                            stack.append(("(", current, True, True))
                            current, placed = [], False
                            boundary = False                                # after an opener the reader does not tell: `#` is literal
                        elif index and operator[index - 1] == "(":          # `((`: arithmetic, `<<` is a shift
                            end_segment()
                            stack.append(("((", None, False, False))
                            arithmetic += 1
                            boundary = False
                        else:                                               # a subshell, `<(`, `>(`, or a `(` after a word
                            joins = after_word if index == 0 else operator[index - 1] in "<>"
                            end_segment()
                            stack.append(("(", None, False, joins))
                            boundary = False
                    elif symbol == ")":
                        end_segment()
                        boundary = True                                     # a subshell, `((...))` or a `case` pattern ends here:
                        stray = stray or not (stack and stack[-1][0] in ("(", "((") or seen_case)
                        if stack and stack[-1][0] in ("(", "(("):           # the next word starts, `#` begins a comment
                            kind, outer, outer_placed, joins = stack.pop()
                            arithmetic -= kind == "(("
                            boundary = not joins                            # the closer of `$(`, `$((`, `<(`, `>(`: the word goes on
                            if outer is not None:
                                current, placed = outer, outer_placed
                    elif symbol == "`":
                        if stack and stack[-1][0] == "`":
                            end_segment()
                            _kind, outer, outer_placed, _joins = stack.pop()
                            ticks -= 1
                            current, placed = outer or [], outer_placed       # type: ignore[assignment]
                        else:
                            ticks += 1
                            if current:
                                if not placed:
                                    segments.append(current)
                                stack.append(("`", current, True, True))
                            else:
                                stack.append(("`", [_HOLE], False, True))
                            current, placed = [], False
                        boundary = False                                    # a backtick pair is a word part: `#` after it is literal
                    elif symbol in ";&|\n":
                        end_segment()
                        boundary = True
                if operator[-1] in "<>":                                   # `$(x)>file`: the redirection stays
                    current.append(operator[len(operator.rstrip("<>")):])
                    boundary = True
            else:
                end_segment()
                if "|" in operator and "||" not in operator:                # `a | b`: b reads the pipe
                    current = _Piped()
                if operator[-1] in "<>":                                   # `a;>out k6`: the redirection opens the next command
                    current.append(operator[len(operator.rstrip("<>")):])
            if heredoc:
                arm = False
                if end < size and text[end] == "-":                         # `<<-`: leading tabs of the body do not count
                    arm = True
                    end += 1
                    boundary = False
            pos = end
        elif char == "'":
            boundary = False
            if ansi:                                         # `$'...'`: a backslash escapes the next character
                i = pos + 1
                while True:
                    match = _ANSI_QUOTE_RE.search(text, i)
                    if match is None:
                        halted = True
                        break
                    if text[match.start()] == "'":
                        break
                    i = match.start() + 2
                if halted:
                    break
                parts.append(text[pos + 1:match.start()])
                pos = match.end()
                ansi = False
                quoted = True
            else:
                end = text.find("'", pos + 1)
                if end < 0:
                    halted = True
                    break
                parts.append(text[pos + 1:end])
                pos = end + 1
            started = quoted = True
        elif char == '"':
            boundary = False
            i = pos + 1
            buffer: List[str] = []
            while True:
                match = _DQUOTE_RE.search(text, i)
                if match is None:
                    halted = True
                    break
                k = match.start()
                buffer.append(text[i:k])
                if text[k] == '"':
                    break
                if k + 1 >= size:
                    halted = True
                    break
                escaped = text[k + 1]
                if escaped in '"\\$`':
                    buffer.append(escaped)
                elif escaped != "\n":
                    buffer.append("\\" + escaped)
                i = k + 2
            if halted:
                break
            inner = text[pos + 1:k]
            if "$(" in inner or "`" in inner:
                for found in _SUBST_RE.finditer(inner):
                    if found.start() == 0 or inner[found.start() - 1] != "\\":
                        extras.append(inner[found.start():])
                        break
            parts.append("".join(buffer))
            started = quoted = True
            pos = k + 1
        elif char == "\\":
            boundary = False
            if pos + 1 >= size:                               # a lone backslash at the very end is a literal word
                parts.append("\\")
                started = quoted = True
            elif text[pos + 1] != "\n":                       # a backslash before a newline joins the lines
                parts.append(text[pos + 1])
                started = quoted = True
            pos += 2
        elif char == "#" and boundary and comments:                    # a word that starts with `#`: a comment to the end of the line
            end = text.find("\n", pos)
            end = size if end < 0 else end
            if ticks:                                        # inside backticks a comment ends at the closing backtick
                tick = text.find("`", pos, end)
                end = end if tick < 0 else tick
            pos = end
        else:
            boundary = False
            match = _UNQUOTED_RE.match(text, pos)
            chunk = match.group()                             # type: ignore[union-attr]
            pos = match.end()                                 # type: ignore[union-attr]
            if chunk.endswith("$") and pos < size and text[pos] in "'\"":
                chunk = chunk[:-1]                            # `$'nuclei'` is `nuclei`
                ansi = text[pos] == "'"
            parts.append(chunk)
            started = True
    if halted:                                           # the segment in progress is unread text, not a segment
        return segments, extras, bodies, True, text[seg_start:]
    if started:
        end_word()
    end_segment()
    return segments, extras, bodies, bool(stack) or stray, None


def _split_words(text: str) -> List[str]:
    """Words of a string given to `env -S`: quotes and backslashes, white space between words."""
    words: List[str] = []
    parts: List[str] = []
    started = False
    i, size = 0, len(text)
    while i < size:
        match = _WORD_SPECIAL_RE.search(text, i)
        if match is None:
            parts.append(text[i:])
            started = True
            break
        k = match.start()
        if k > i:
            parts.append(text[i:k])
            started = True
        char = text[k]
        if char == "'":
            end = text.find("'", k + 1)
            if end < 0:
                raise _Syntax()
            parts.append(text[k + 1:end])
            started = True
            i = end + 1
        elif char == '"':
            i = k + 1
            while True:
                special = _DQUOTE_RE.search(text, i)
                if special is None:
                    raise _Syntax()
                parts.append(text[i:special.start()])
                started = True
                if text[special.start()] == '"':
                    i = special.end()
                    break
                if special.end() >= size:
                    raise _Syntax()
                escaped = text[special.end()]
                parts.append(escaped if escaped in '"\\$`' else "\\" + escaped)
                i = special.end() + 1
        elif char == "\\":
            if k + 1 >= size:
                raise _Syntax()
            parts.append(text[k + 1])
            started = True
            i = k + 2
        else:                                                 # white space ends a word
            if started:
                words.append("".join(parts))
                parts, started = [], False
            i = k + 1
    if started:
        words.append("".join(parts))
    return words


# --- looking through wrappers ----------------------------------------------------------------------


def _scan_options(words: List[str], i: int, value_opts: FrozenSet[str]
                  ) -> Tuple[int, List[Tuple[str, Optional[str], int, int]]]:
    """Leading options of `words[i:]`: the index after them and every option met.

    Same rules as `tools._scan_options`: a short-option cluster takes the next word when its last letter
    takes a value, and its own tail when a value-taking letter is followed by more letters.
    Each option is `(name, value, first word index, index after its words)`.
    """
    found: List[Tuple[str, Optional[str], int, int]] = []
    while i < len(words):
        word = words[i]
        if word == "--":
            return i + 1, found
        if not word.startswith("-") or word == "-":
            return i, found
        if word.startswith("--"):
            name, eq, value = word.partition("=")
            if eq:
                found.append((name, value, i, i + 1))
                i += 1
            elif name in value_opts:
                found.append((name, words[i + 1] if i + 1 < len(words) else None, i, i + 2))
                i += 2
            else:
                found.append((name, None, i, i + 1))
                i += 1
            continue
        for k in range(1, len(word)):
            letter = "-" + word[k]
            if letter not in value_opts:
                continue
            if k + 1 < len(word):
                found.append((letter, word[k + 1:], i, i + 1))
                i += 1
            else:
                found.append((letter, words[i + 1] if i + 1 < len(words) else None, i, i + 2))
                i += 2
            break
        else:
            i += 1
    return i, found


def _package_tool(spec: str) -> str:
    """The program a package spec runs: `@scope/name@1.2` and `name==1.2` both give `name`."""
    if spec.startswith("@") and "/" in spec:
        spec = spec.split("/", 1)[1]
    cut = _VERSION_CUT_RE.search(spec)
    return _base(spec[:cut.start()] if cut else spec)


def _python(words: List[str], i: int) -> Tuple[str, Optional[int]]:
    """What `python ...` runs (module, script or itself) and the index of its script word, if any."""
    name = _base(words[i])
    j = i + 1
    while j < len(words):
        word = words[j]
        if word == "-m" and j + 1 < len(words):
            return _base(words[j + 1].split(".", 1)[0]), None
        if word.startswith("-m") and not word.startswith("--") and len(word) > 2:
            return _base(word[2:].split(".", 1)[0]), None
        if word.startswith("-c") and not word.startswith("--"):
            return name, None
        if word == "--":
            return (_base(words[j + 1]), j + 1) if j + 1 < len(words) else (name, None)
        if word == "-":
            return name, None
        if not word.startswith("-"):
            return _base(word), j
        j += 2 if word in _PYTHON_VALUE else 1
    return name, None


def _shell_string(words: List[str], i: int) -> Optional[str]:
    """The command string of `shell [options] -c STRING`, or None."""
    j = i + 1
    run_string = False
    while j < len(words):
        word = words[j]
        if word == "--":
            j += 1
            break
        if len(word) < 2 or word[0] not in "-+":
            break
        if word in _SHELL_VALUE:
            j += 2
            continue
        if word[0] == "-" and not word.startswith("--"):
            if "c" in word[1:]:
                run_string = True
            if word[-1] in "oO":
                j += 1
        j += 1
    return words[j] if run_string and j < len(words) else None


def _is_redirect(word: str) -> bool:
    """Whether a word is the operator of a redirection (`>`, `>>`, `<`, `<<`, `<<<`, `<>`); its target is the next word."""
    return bool(word) and not word.strip("<>")


def _redirect_end(words: List[str], i: int, loose: bool) -> int:
    """The index after the redirection that starts at `words[i]` (its operator, or its descriptor number and operator,
    and the target), or `i` when none does. The tokenizer marks a descriptor that touched its operator (`2>`); with
    `loose` a bare number before an operator counts too (at a command position it can only be one)."""
    size = len(words)
    if i >= size:
        return i
    if _is_redirect(words[i]):
        return min(i + 2, size)
    if i + 1 < size and _is_redirect(words[i + 1]) and (isinstance(words[i], _Fd) or (loose and _FD_RE.fullmatch(words[i]))):
        return min(i + 3, size)
    return i


def _drop_redirects(words: List[str]) -> List[str]:
    """`words` without the redirections the tokenizer marked (bash does not pass them to the command)."""
    kept: List[str] = []
    i = 0
    while i < len(words):
        k = _redirect_end(words, i, False)
        if k == i:
            kept.append(words[i])
            i += 1
        else:
            i = k
    return kept


class _Peel:
    """What one segment really runs, after the wrappers."""
    __slots__ = ("name", "words", "image", "children", "strings", "unreadable", "guard_args", "script_args")

    def __init__(self) -> None:
        self.name: Optional[str] = None            # lower-case basename of the program that runs
        self.words: List[str] = []                 # the words from that program on
        self.image: Optional[str] = None           # last path component of a container image
        self.children: List[List[str]] = []        # container commands, read as segments of their own
        self.strings: List[str] = []               # command strings to read: `-c STRING`, ssh, `env -S`...
        self.unreadable: Optional[str] = None      # text of a command the hook could not unpack
        self.guard_args: Optional[List[str]] = None  # words after `qa_guard.py` when python runs it
        self.script_args: Optional[List[str]] = None  # words after the script when python runs one


def _uv_run_command(words: List[str], i: int) -> Optional[int]:
    """Index of the command word of `uv [options] run [options] COMMAND ...` (`words[i]` is `uv`), or None."""
    j = _scan_options(words, i + 1, _UV_RUN_VALUE)[0]
    if j < len(words) and words[j] == "run":
        k = _scan_options(words, j + 1, _UV_RUN_VALUE)[0]
        return k if k < len(words) else None
    return None


def _poetry_run_command(words: List[str], i: int) -> Optional[int]:
    """Index of the command word of `poetry [options] run COMMAND ...`, or None."""
    j = _scan_options(words, i + 1, _POETRY_VALUE)[0]
    return j + 1 if j + 1 < len(words) and words[j] == "run" else None


def _peel(words: List[str], budget: List[int]) -> _Peel:
    """Look through assignments, keywords, redirections and wrappers to the program a segment runs (mirrors `tools.tool_of`).

    A redirection before the command word (`2>&1 k6`, `>out nuclei`, `<<<x st`) is skipped with its target; after it, the
    redirections are dropped from the words, since bash does not hand them to the program.
    """
    p = _Peel()
    i = 0
    for _ in range(_MAX_UNWRAP):
        while i < len(words):
            if _is_assign(words[i]) or words[i] in _KEYWORDS:
                i += 1
                continue
            after = _redirect_end(words, i, True)
            if after == i:
                break
            i = after
        if i >= len(words):
            return p
        words = words[:i + 1] + _drop_redirects(words[i + 1:])
        name = _base(words[i])
        if name in _WRAPPERS:
            value_opts, positional = _WRAPPERS[name]
            if name == "env":
                j, options = _scan_options(words, i + 1, value_opts | _ENV_SPLIT)
                split = next((o for o in options if o[0] in _ENV_SPLIT and o[1] is not None), None)
                if split is not None:
                    string, first, after = split[1], split[2], split[3]
                    _charge(budget, len(words) + len(string or ""))
                    try:
                        inner = _split_words(string or "")
                    except _Syntax:
                        p.unreadable = string
                        return p
                    words = words[:first] + inner + words[after:]
                    continue
            elif name == "flock":                 # `flock FILE -c STRING` and `flock -c STRING FILE` run a string
                j, options = _scan_options(words, i + 1, value_opts | _COMMAND_VALUE)
                strings = [o[1] for o in options if o[0] in _COMMAND_VALUE and o[1] is not None]
                runs_string = any(o[0] in _COMMAND_VALUE for o in options)
                if j + 1 < len(words):
                    attached = _command_option(words[j + 1])
                    if attached is not None:
                        runs_string = True
                        strings.append(attached or (words[j + 2] if j + 2 < len(words) else ""))
                if runs_string:
                    p.name, p.words = name, words[i:]
                    p.strings.extend(strings)
                    return p
            else:
                j, _options = _scan_options(words, i + 1, value_opts)
            if name == "command" and any(words[k] in ("-v", "-V") for k in range(i + 1, j)):
                p.name, p.words = "command", words[i:]
                return p
            j += positional
            if j >= len(words):
                p.name, p.words = name, words[i:]
                return p
            i = j
            continue
        p.words = words[i:]
        p.name = name
        if name in CONSENT:                                     # a consent script run as a program (`uv run provision.py ...`)
            p.script_args = words[i + 1:]
        if name in ("npx", "bunx"):
            j, options = _scan_options(words, i + 1, _NPX_CALL)
            calls = [o[1] for o in options if o[0] in ("-c", "--call") and o[1] is not None]
            if calls:
                p.strings.extend(calls)
            elif j < len(words):
                p.name, p.words = _package_tool(words[j]), words[j:]
        elif name in ("pnpm", "yarn"):
            if i + 1 < len(words) and (words[i + 1] == "dlx" or (name == "pnpm" and words[i + 1] == "exec")):
                j, _options = _scan_options(words, i + 2, _NPX_VALUE)
                if j < len(words):
                    p.name, p.words = _package_tool(words[j]), words[j:]
        elif name == "pipx" and i + 1 < len(words) and words[i + 1] == "run":
            j, _options = _scan_options(words, i + 2, _PIPX_VALUE)
            if j < len(words):
                p.name, p.words = _package_tool(words[j]), words[j:]
                p.script_args = words[j + 1:]                   # `pipx run provision.py install --yes` is a script run
                if _base(words[j]) == "qa_guard.py":
                    p.guard_args = words[j + 1:]
        elif name == "uv" and _uv_run_command(words, i) is not None:      # `uv run [options] COMMAND ...`
            i = _uv_run_command(words, i)  # type: ignore[assignment]
            continue
        elif name == "poetry" and _poetry_run_command(words, i) is not None:   # `poetry run COMMAND ...`
            i = _poetry_run_command(words, i)  # type: ignore[assignment]
            continue
        elif name == "uvx" or (name == "uv" and words[i + 1:i + 3] == ["tool", "run"]):
            j, _options = _scan_options(words, i + (1 if name == "uvx" else 3), _UVX_VALUE)
            if j < len(words):
                p.name, p.words = _package_tool(words[j]), words[j:]
        elif _PYTHON_RE.fullmatch(name):
            program, script = _python(words, i)
            p.name = program
            if script is not None:
                p.script_args = words[script + 1:]
                if _base(words[script]) == "qa_guard.py":
                    p.guard_args = words[script + 1:]
        elif name in ("docker", "podman"):
            _container(words, i, p)
        elif name in _SHELLS:
            string = _shell_string(words, i)
            if string is not None:
                p.strings.append(string)
        elif name == "find":                                    # `find ... -exec CMD ;`: each CMD is a command
            p.children.extend(_exec_commands(words, i + 1))
        elif name in ("su", "script"):                          # `-c STRING`, `--command=STRING`: a shell string
            p.strings.extend(_command_strings(words, i + 1))
        elif name == _HOLE or name == "$":                      # the program is whatever a substitution printed
            p.unreadable = " ".join(words[i:])
        elif name == "ssh":
            j, _options = _scan_options(words, i + 1, _SSH_VALUE)
            if j < len(words):                                  # words[j] is the host
                k, _options = _scan_options(words, j + 1, _SSH_VALUE)
                if k < len(words):
                    p.strings.append(" ".join(words[k:]))
        return p
    p.name, p.words = None, []
    p.unreadable = " ".join(words[i:])                          # a wrapper chain longer than the cap
    return p


def _container(words: List[str], i: int, p: _Peel) -> None:
    """`docker|podman [options] [container] run|create [options] IMAGE [COMMAND...]`."""
    j, _options = _scan_options(words, i + 1, _DOCKER_GLOBAL_VALUE)
    if j < len(words) and words[j] == "container":
        j += 1
    if j >= len(words) or words[j] not in ("run", "create"):
        return
    j, options = _scan_options(words, j + 1, _DOCKER_VALUE)
    entrypoint = None
    for option, value, _first, _after in options:
        if option == "--entrypoint" and value:
            entrypoint = value
    if j >= len(words):
        return
    p.image = words[j].split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0].lower()
    command = words[j + 1:]
    if entrypoint:
        p.children.append([entrypoint] + command)
    if command:
        p.children.append(command)


def _command_option(word: str) -> Optional[str]:
    """None when `word` is not the command option of `su`, `script` or `flock`; else the value attached to it.

    Same rules as `tools._command_option`: `-c`, `--command`, `--command=STRING` and a cluster of letters that
    holds a `c` (`-qc`, `-cSTRING`). The value is "" when the next word is the value.
    """
    if word == "--command":
        return ""
    if word.startswith("--command="):
        return word[len("--command="):]
    if len(word) > 1 and word[0] == "-" and word[1:].isalpha() and "c" in word:
        return word[word.index("c") + 1:]
    return None


def _command_strings(words: List[str], start: int) -> List[str]:
    """The command strings given to `su` or `script` by their command option, wherever it stands."""
    strings: List[str] = []
    k = start
    while k < len(words):
        attached = _command_option(words[k])
        if attached is None:
            k += 1
        elif attached:
            strings.append(attached)
            k += 1
        else:
            strings.append(words[k + 1] if k + 1 < len(words) else "")
            k += 2
    return strings


def _exec_commands(words: List[str], start: int) -> List[List[str]]:
    """The commands after each `-exec`, `-execdir`, `-ok` and `-okdir` of a `find`, up to their `;` or `{} +`."""
    commands: List[List[str]] = []
    for k in range(start, len(words)):
        if words[k] not in _EXEC_FLAGS:
            continue
        end = k + 1
        while end < len(words) and not (words[end] == ";" or (words[end] == "+" and words[end - 1] == "{}")):
            end += 1
        if end > k + 1:
            commands.append(words[k + 1:end])
        if len(commands) >= _MAX_UNWRAP:
            break
    return commands


def _guard_subcommand(p: _Peel) -> Optional[List[str]]:
    """The first two words after `qa_guard.py [--root DIR]` when python runs the guard, else None."""
    args = p.guard_args
    if args is None:
        return None
    k = 0
    while k < len(args) and (args[k] == "--root" or args[k].startswith("--root=")):
        k += 2 if args[k] == "--root" else 1
    return args[k:k + 2]


class _Scan:
    """Every segment of a command, the commands inside it, and the texts that could not be read."""

    def __init__(self) -> None:
        self.segments: List[List[str]] = []
        self.peels: List[_Peel] = []
        self.unreadable: List[str] = []
        self.scanner_line = False            # text that is not run (a heredoc body, what the reader could not finish) names a scanner
        self.consent_line = False            # a heredoc text body has a line that is a consent command


def _scanner_word(word: str) -> bool:
    name = _base(word)
    return name in ATTACK_TOOLS or name in ZAP_IMAGES


def _mentions_scanner(text: str) -> bool:
    """Whether a scanner name (an ambiguous one too) stands anywhere in `text`."""
    return any(_scanner_word(word) for word in _NAMES_SPLIT_RE.split(text) if word)


def _consent_command(p: _Peel) -> bool:
    """Whether a segment is `python SCRIPT [--root DIR] SUBCOMMAND ...` with `--yes` as a word of its own.

    SCRIPT is a key of `CONSENT` and SUBCOMMAND is its value (ruling T15-d2): the first word after the script once
    its `--root VALUE` or `--root=VALUE` is skipped. `--yes` counts as one whole argument after quote removal.
    """
    if p.name is None or p.script_args is None or p.name not in CONSENT:
        return False
    args = p.script_args
    k = 0
    while k < len(args) and (args[k] == "--root" or args[k].startswith("--root=")):
        k += 2 if args[k] == "--root" else 1
    return k < len(args) and args[k] == CONSENT[p.name] and "--yes" in args[k + 1:]


def _body_has_consent_line(body: str, budget: List[int]) -> bool:
    """Whether a line of a heredoc text body is a consent command (the scanner rule's reading of a body that is not run)."""
    _charge(budget, len(body))
    if not any(_base(word) in CONSENT for word in _NAMES_SPLIT_RE.split(body) if word):
        return False
    for line in body.split("\n"):
        if any(_base(word) in CONSENT for word in _NAMES_SPLIT_RE.split(line) if word):
            if any(_consent_command(peel) for peel in _scan(line, False).peels):
                return True
    return False


def _body_has_scanner_line(body: str, budget: List[int], blind: bool = False) -> bool:
    """Whether a line of a heredoc text body starts, after the usual wrappers, with a scanner (ambiguous names too).

    Misreading a `<<` as a heredoc can only turn the lines after it into such a body, so those lines still ask.
    A line with an open quote is read word by word. With `blind`, a `#` is no comment in any line (text the reader could
    not finish). Linear: each line is read once.
    """
    _charge(budget, len(body))
    if not any(_scanner_word(word) for word in _NAMES_SPLIT_RE.split(body) if word):
        return False
    for line in body.split("\n"):
        if not any(_scanner_word(word) for word in _NAMES_SPLIT_RE.split(line) if word):
            continue
        scan = _scan(line, False, blind)
        if _direct_attack(scan) is not None:
            return True
        if scan.unreadable:
            try:
                peel = _peel(line.split(), [4 * len(line) + 4096])
            except _Budget:
                return True
            if peel.name in ATTACK_TOOLS or (peel.image is not None and (peel.image in ATTACK_TOOLS or peel.image in ZAP_IMAGES)):
                return True
    return False


def _reads_stdin(words: List[str]) -> bool:
    """Whether the shell `words[0]` reads its script from standard input: no `-c`, and no script file unless `-s`."""
    rest: List[str] = []
    skip = False
    for index in range(1, len(words)):                      # a redirection, its target and its fd number are not arguments
        word = words[index]
        if skip:
            skip = False
        elif word and word.strip("<>") == "":
            skip = True
        elif not (word.isdigit() and index + 1 < len(words) and words[index + 1].strip("<>") == ""):
            rest.append(word)
    j = 0
    option_s = False
    while j < len(rest):
        word = rest[j]
        if word == "--":
            j += 1
            break
        if len(word) < 2 or word[0] not in "-+":
            break
        if word in _SHELL_VALUE:
            j += 2
            continue
        if word[0] == "-" and not word.startswith("--"):
            if "c" in word[1:]:
                return False
            option_s = option_s or "s" in word[1:]
            if word[-1] in "oO":
                j += 1
        j += 1
    return option_s or j >= len(rest)


def _reads_script_from_stdin(peel: _Peel) -> bool:
    """Whether a segment is a shell, or `python`, that takes its program from standard input."""
    if peel.name in _SHELLS:
        return _reads_stdin(peel.words)
    if peel.name is not None and _PYTHON_RE.fullmatch(peel.name):
        return peel.script_args is None and not any(word.startswith("-c") and not word.startswith("--")
                                                    for word in peel.words[1:])
    return False


def _scan(command: str, net: bool = True, blind: bool = False) -> _Scan:
    """Read `command`. With `net`, a text the tokenizer stops on (an unclosed quote, group or trailing backslash) is
    also read line by line like a heredoc text body, comments ignored: a line that starts with a scanner asks (ruling T4-r6)."""
    result = _Scan()
    budget = [4 * len(command) + 4096]
    queue: Deque[Tuple[str, object, int]] = deque([("text", command, 0)])
    try:
        while queue:
            kind, payload, depth = queue.popleft()
            if depth > _MAX_UNWRAP:
                result.unreadable.append(payload if isinstance(payload, str) else " ".join(payload))  # type: ignore[arg-type]
                continue
            if kind == "text":
                found, extras, bodies, unclosed, rest = _split(payload, budget, not blind)   # type: ignore[arg-type]
                if rest is not None or (unclosed and net):    # bash refuses such a text: what it would run is unknown
                    result.unreadable.append(payload)         # type: ignore[arg-type]
                    if net and not result.scanner_line:
                        # the segments read before the stop keep their decision (below); the text left unread asks on
                        # any scanner name in it, and every line of the whole text that starts with one asks
                        unread = payload if rest is None else rest
                        if _mentions_scanner(unread) or _body_has_scanner_line(payload, budget, True):   # type: ignore[arg-type]
                            result.scanner_line = True
                for extra in extras:
                    queue.append(("text", extra, depth + 1))
            else:
                found, bodies = [payload], []                 # type: ignore[list-item]
            peeled: Dict[int, _Peel] = {}
            for words in found:
                _charge(budget, len(words) + 1)
                peel = _peel(words, budget)
                peeled[id(words)] = peel
                result.segments.append(words)
                result.peels.append(peel)
                if peel.unreadable is not None:
                    result.unreadable.append(peel.unreadable)
                for child in peel.children:
                    queue.append(("words", child, depth + 1))
                for string in peel.strings:
                    queue.append(("text", string, depth + 1))
            for words in found:                                # a here-string is a body that follows its `<<<`
                for index in range(len(words) - 1):
                    if words[index] == "<<<" and isinstance(words[index + 1], str):
                        owner_peel = peeled.get(id(words))
                        if owner_peel is not None and _reads_script_from_stdin(owner_peel):
                            bodies.append((words[index + 1], words))
            chain_scanner = chain_consent = False              # what the pipeline to the left of a `|` names (linear: one pass)
            for words in found:                                # a stdin-reading shell or python at the end of a pipe
                if not isinstance(words, _Piped):
                    chain_scanner = chain_consent = False
                elif _reads_script_from_stdin(peeled[id(words)]):
                    result.scanner_line = result.scanner_line or chain_scanner
                    result.consent_line = result.consent_line or chain_consent
                for word in words:
                    chain_scanner = chain_scanner or _mentions_scanner(word)
                    chain_consent = chain_consent or any(
                        _base(piece) in CONSENT for piece in _NAMES_SPLIT_RE.split(word) if piece)
            for body, owner in bodies:                        # a shell reads its script from its heredoc; others get text
                owner_peel = peeled.get(id(owner))
                if owner_peel is not None and owner_peel.name in _SHELLS and _reads_stdin(owner_peel.words):
                    queue.append(("text", body, depth + 1))
                else:
                    result.unreadable.append(body)            # not run, but read for scanner names
                    if not result.scanner_line and _body_has_scanner_line(body, budget):
                        result.scanner_line = True
                    if not result.consent_line and _body_has_consent_line(body, budget):
                        result.consent_line = True
    except _Budget:
        result.unreadable.append(command)
    return result


def segments(command: str) -> List[List[str]]:
    """The segments of `command`, including those of every command string and container command inside it.

    An unparseable command gives no segments for the part that cannot be read.
    """
    return _scan(command).segments


# --- the two questions ------------------------------------------------------------------------------


def _guard_run(peel: _Peel) -> bool:
    sub = _guard_subcommand(peel)
    return sub is not None and sub[:1] == ["run"]


def _direct_attack(scan: _Scan) -> Optional[str]:
    for peel in scan.peels:
        if _guard_run(peel):
            continue
        if peel.name in ATTACK_TOOLS:
            return peel.name
        if peel.image is not None and (peel.image in ATTACK_TOOLS or peel.image in ZAP_IMAGES):
            return peel.image
    return None


def direct_attack(command: str) -> Optional[str]:
    """The scanner `command` starts outside the guard, or None."""
    return _direct_attack(_scan(command))


def _rest_is_guarded(rest: List[str], whole: bool) -> bool:
    """Whether the components after `.deep-qa` name guarded state; `whole` also guards the folder itself.

    The components are lower-case: on a case-insensitive file system `.DEEP-QA/Scope.yml` is the same file.
    """
    if not rest:
        return whole
    first = rest[0]
    if first == "scope.yml":
        return len(rest) == 1
    if first == "approvals":
        return True
    if first == "runs":
        return whole if len(rest) == 1 else rest[-1] == "ledger.jsonl"
    if first == "cache":                                     # the ownership proof; the folder itself is not guarded
        return len(rest) == 2 and rest[1] == "ownership.json"
    return False


def path_is_guarded(file_path: str) -> bool:
    """Whether a path (a whole argument or a tool's `file_path`) is guarded state or the state folder."""
    lowered = file_path.lower()
    if _STATE_DIR not in lowered:
        return False
    parts = posixpath.normpath(lowered.replace("\\", "/")).split("/")
    if _STATE_DIR not in parts:
        return False
    first = parts.index(_STATE_DIR)
    last = len(parts) - 1 - parts[::-1].index(_STATE_DIR)
    return _rest_is_guarded(parts[first + 1:], True) or (last != first and _rest_is_guarded(parts[last + 1:], True))


def _embedded_guarded(text: str) -> bool:
    """Whether `text` holds a path to guarded state somewhere inside it (`open('.deep-qa/scope.yml', 'a')`)."""
    text = text.lower()
    if _STATE_DIR not in text:
        return False
    for match in _EMBEDDED_RE.finditer(text):
        tail = _TAIL_RE.match(text[match.end():match.end() + _TAIL_LIMIT]).group()   # type: ignore[union-attr]
        path = posixpath.normpath(_STATE_DIR + tail.replace("\\", "/"))
        if path == _STATE_DIR or path.startswith(_STATE_DIR + "/"):
            if _rest_is_guarded(path.split("/")[1:], False):
                return True
    return False


def _word_is_guarded(word: str) -> bool:
    return _STATE_DIR in word.lower() and (path_is_guarded(word) or _embedded_guarded(word))


def _git_subcommand(words: List[str]) -> Optional[str]:
    """The git subcommand of `git [options] SUBCOMMAND ...`."""
    j = 1
    while j < len(words):
        word = words[j]
        if word in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"):
            j += 2
        elif word.startswith("-"):
            j += 1
        else:
            return word
    return None


def _is_read_only(peel: _Peel) -> bool:
    if peel.name in READ_ONLY:
        return True
    if peel.name == "git" and _git_subcommand(peel.words) in READ_ONLY_GIT:
        # `git diff --output=FILE` writes; `--output-indicator-new` does not
        return not any(w == "--output" or w.startswith("--output=") for w in peel.words)
    return False


def _grants_approval(words: List[str]) -> bool:
    """Whether a segment holds the consecutive words `approve` `grant` or `scope` `confirm`, wherever they stand.

    Not only after a recognised `qa_guard.py`: a nested `run -- python3 qa_guard.py approve grant`, a renamed
    copy of the guard and a path held in a variable all grant an approval (or confirm the scope) the same way.
    """
    return any((a, b) in (("approve", "grant"), ("scope", "confirm")) for a, b in zip(words, words[1:]))


def _touches(scan: _Scan) -> bool:
    for words, peel in zip(scan.segments, scan.peels):
        if _grants_approval(words):
            return True
        mentioned = False
        redirected = False
        for word in words:
            if word and word.strip("<>") == "":
                redirected = ">" in word
                continue
            if _word_is_guarded(word):
                if redirected:
                    return True
                mentioned = True
            redirected = False
        if mentioned and not _is_read_only(peel):
            return True
    return any(_embedded_guarded(text) for text in scan.unreadable)


def touches_guarded_state(command: str) -> bool:
    """Whether `command` changes (or may change) the QA scope, an approval or a run's ledger."""
    return _touches(_scan(command))


def _names_a_scanner(text: str) -> bool:
    return any(name in ATTACK_TOOLS and name not in AMBIGUOUS_NAMES
               for name in (_base(word) for word in _NAMES_SPLIT_RE.split(text) if word))


def _runs_driver(p: _Peel) -> bool:
    """Whether a segment starts `playwright-cli`, directly or as `npx|pnpm dlx|bunx [-y] playwright-cli|@playwright/cli`."""
    if p.name == _DRIVER_PROGRAM:
        return True
    return bool(p.words) and _DRIVER_PACKAGE_RE.fullmatch(p.words[0]) is not None


def _project_under_test(event: Dict[str, object]) -> bool:
    """Whether the hook's working directory holds a `.deep-qa` folder (no `cwd`, or an unreadable one, says no)."""
    cwd = event.get("cwd")
    return isinstance(cwd, str) and bool(cwd) and os.path.isdir(os.path.join(cwd, _STATE_DIR))


# --- the hook ---------------------------------------------------------------------------------------


def _output(decision: str, reason: str) -> Dict[str, object]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": reason}}


def decide(event: object) -> Optional[Dict[str, object]]:
    """The hook's answer for a PreToolUse event, or None to stay silent."""
    if not isinstance(event, dict):
        return None
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    tool = event.get("tool_name")
    if tool == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str) or not command:
            return None
        scan = _scan(command)
        found = _direct_attack(scan)
        if found is not None:
            return _output("deny", DENY_MESSAGE.format(found))
        if _touches(scan):
            return _output("ask", SCOPE_MESSAGE)
        if scan.scanner_line or any(_names_a_scanner(text) for text in scan.unreadable):
            return _output("ask", UNREADABLE_MESSAGE)
        if scan.consent_line or any(_consent_command(peel) for peel in scan.peels):
            return _output("ask", CONSENT_MESSAGE)
        if any(_runs_driver(peel) and not _guard_run(peel) for peel in scan.peels) and _project_under_test(event):
            return _output("ask", DRIVER_MESSAGE)
        return None
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        for key in ("file_path", "notebook_path"):
            path = tool_input.get(key)
            if isinstance(path, str) and path_is_guarded(path):
                return _output("ask", SCOPE_MESSAGE)
    return None


def main() -> int:
    try:
        event = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
    except Exception:                                           # unreadable input: let the call through
        print("stack-deep-qa guard: could not read the hook input; allowing the call", file=sys.stderr)
        return 0
    try:
        out = decide(event)
    except Exception as exc:                                    # never fail the call because the hook broke
        print("stack-deep-qa guard: internal error (%s); allowing the call" % type(exc).__name__, file=sys.stderr)
        return 0
    if out is not None:
        sys.stdout.write(json.dumps(out) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
