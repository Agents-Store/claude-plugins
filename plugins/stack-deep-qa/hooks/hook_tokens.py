"""The command-line tokenizer of the stack-deep-qa hook: a command string in, segments of words out.

Split out of `guard.py` (ledger 411) and loaded by it through its file path, next to it: the hook still imports nothing from the
plugin's skills, and when this file cannot be loaded the hook allows the call, as it does for any internal error. Standard library
only. `split` reads a command the way a POSIX shell does (quotes, backslashes, operators, redirections, `$(...)`, backticks,
heredocs, comments); `split_words` reads the string given to `env -S`. Every pattern runs in linear time on hostile input, and the
work budget (`charge`) bounds what the callers unpack.
"""
from __future__ import annotations

import re
import time
from typing import List, Optional, Tuple

KEYWORDS = frozenset(("if", "then", "else", "elif", "while", "until", "do", "!", "{", "}"))
HOLE = "\x00"          # stands for the command a substitution produced, in the segment that goes on after it
_WORD_SPECIAL_RE = re.compile(r"[\s'\"\\]")
_DQUOTE_RE = re.compile(r"[\"\\]")
_BLANKS_RE = re.compile(r"[ \t\r\f\v]+")
_OPERATORS_RE = re.compile(r"[;&|()<>`\n]+")
_AMP_REDIRECT_RE = re.compile(r"&(?=>)|(?<=[<>])&")      # the `&` of `&>`, `&>>`, `>&`, `<&`
_CLOBBER_RE = re.compile(r"(?<=>)\|")                    # the `|` of `>|`
FD_RE = re.compile(r"[0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\}")  # the descriptor in front of a redirection: `2>`, `{fd}>`
_UNQUOTED_RE = re.compile(r"[^ \t\r\f\v\n;&|()<>`'\"\\]+")
_SUBST_RE = re.compile(r"\$\(|`")
_ANSI_QUOTE_RE = re.compile(r"['\\]")
_SUBSHELL_LEADERS = KEYWORDS | {"time"}                  # a `(` right after these opens a subshell, not an argument
_COMMAND_LEADERS = _SUBSHELL_LEADERS | {"coproc"}        # a backtick pair right after these (alone) is the command word


class Syntax(Exception):
    """A string given to `env -S` with an unclosed quote or a trailing backslash."""


class Fd(str):
    """A descriptor number or `{name}` that stood right before a redirection operator, quotes and blanks excluded."""
    __slots__ = ()


class Piped(list):
    """A segment of words that stands right after a `|` (a pipe, not `||`): its standard input is the pipe."""
    __slots__ = ()


class Budget(Exception):
    """The work budget for one command is spent."""


class Deadline(Budget):
    """The hook's wall-clock deadline for one decision has passed (`DEADLINE`)."""


DEADLINE: List[float] = [0.0]       # `time.monotonic()` value after which every `charge` raises `Deadline`; 0 means none


def check_deadline() -> None:
    if DEADLINE[0] and time.monotonic() > DEADLINE[0]:
        raise Deadline()


def charge(budget: List[int], amount: int) -> None:
    budget[0] -= amount
    if budget[0] < 0:
        raise Budget()
    check_deadline()


def read_bodies(text: str, start: int, pending: List[Tuple[str, bool, bool, List[str]]],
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


def split(text: str, budget: List[int], comments: bool = True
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
    A word of digits (or `{name}`) that stands right before a redirection operator is an `Fd`.
    Linear: every step consumes at least one character and looks at each character a bounded
    number of times.
    """
    charge(budget, len(text))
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
        if before_redirect and not quoted and FD_RE.fullmatch(word):
            word = Fd(word)
        parts, started = [], False
        current.append(word)
        if arm is not None:
            pending.append((word, arm, quoted, current))
            arm = None
        quoted = False

    def end_segment() -> None:
        nonlocal current, placed, seg_start
        if current and not placed:                            # a lone HOLE too: a bare backtick pair is a command word, as `$(...)` is (its `$` is a segment)
            segments.append(current)
        current, placed = [], False
        seg_start = pos

    steps = 0
    while pos < size:
        steps += 1
        if not steps & 1023:                                 # the wall clock is looked at every thousand steps
            check_deadline()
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
                end = read_bodies(text, cut, pending, bodies, extras)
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
                                if all(word in _COMMAND_LEADERS for word in current):
                                    segments.append([HOLE])                 # `{ `cmd`; }`, `if `cmd`; then`, `! `cmd``, `time `cmd``: after a leading keyword the pair is the command word, as the `$` of `$(` is. It is a
                                    #                                         segment of its own: the words after the pair stay on the keyword's segment, so `{ `date` nuclei -u x; }` reads as it always did
                                if not placed:
                                    segments.append(current)
                                stack.append(("`", current, True, True))
                            else:
                                stack.append(("`", Piped([HOLE]) if isinstance(current, Piped) else [HOLE], False, True))     # a pipe still feeds the command word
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
                    current = Piped()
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


def split_words(text: str) -> List[str]:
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
                raise Syntax()
            parts.append(text[k + 1:end])
            started = True
            i = end + 1
        elif char == '"':
            i = k + 1
            while True:
                special = _DQUOTE_RE.search(text, i)
                if special is None:
                    raise Syntax()
                parts.append(text[i:special.start()])
                started = True
                if text[special.start()] == '"':
                    i = special.end()
                    break
                if special.end() >= size:
                    raise Syntax()
                escaped = text[special.end()]
                parts.append(escaped if escaped in '"\\$`' else "\\" + escaped)
                i = special.end() + 1
        elif char == "\\":
            if k + 1 >= size:
                raise Syntax()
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
