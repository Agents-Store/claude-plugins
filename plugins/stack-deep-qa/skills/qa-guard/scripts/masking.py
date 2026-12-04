"""Masking of credentials in text: one place for the guard and for the deep-qa scripts.

`redact_text` hides URL userinfo, `Bearer`/`Basic` credentials and secret-named query values. `mask_text`
goes further: it also hides the value after a secret flag and the value after a secret-sounding name in
`NAME=value`, `NAME: value` and `"name": "value"` (a quoted value, a token, an object or array, a whole
header line); `true`, `false` and `null` are kept. `mask_text` is a fixed point. The guard writes wrapped
command lines through these (`qa_guard.redact_argv`), `findings.py` masks finding text through them, and
this module imports nothing from the plugin, so the guard never depends on deep-qa.

Every pattern is linear on hostile text of up to a megabyte: it starts only where a run of its characters
starts and a failed scan consumes what it scanned.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Callable, List, Optional, Tuple

SECRET_FLAGS_SHORT = frozenset(("-H", "-u", "-b"))
SECRET_FLAGS_LONG = frozenset(("--header", "--user", "--password", "--pass", "--token", "--api-key",
                               "--secret", "--cookie"))
_SENSITIVE = r"(?:token|secret|passw|key|auth|cookie|session)"
_NAME_RE = re.compile(_SENSITIVE, re.IGNORECASE)
_SCHEME_AUTH_RE = re.compile(r"\b(Bearer|Basic)(\s+)([^\s\"',;]+)", re.IGNORECASE)
# A reference to a value that lives elsewhere: `${NAME}` (environment) or `{{name}}` (template). Only
# `mask_text_keep_refs` leaves one visible, and only when it is the whole value.
_REF = r"(?:\$\{[A-Za-z_][A-Za-z0-9_]*\}|\{\{[A-Za-z_][A-Za-z0-9_.-]*\}\})"
_REF_RE = re.compile(_REF)
_REF_USERINFO_RE = re.compile(r"%s(?::%s)?" % (_REF, _REF))
_REF_VALUE_RE = re.compile(r"(?:(?:bearer|basic|token|digest)[ \t]+)?%s" % _REF, re.IGNORECASE)
# `redact_text` also runs on agent-written text of up to a megabyte, so every pattern below starts only
# where a run of its characters starts and scans each run once (linear time on hostile input).
_USERINFO_RE = re.compile(r"(?<![a-z0-9+.-])([a-z0-9+.-]+://)[^/?#\s@]*@", re.IGNORECASE)
_QUERY_NAME_RE = re.compile(r"(?<![^=&#\s])(?=[^=&#\s]*?%s)([^=&#\s]*)=" % _SENSITIVE, re.IGNORECASE)
_QUERY_VALUE_RE = re.compile(r"[^&#\s]*")


_ESCAPED_CATEGORIES = frozenset(("Cc", "Cf", "Cs", "Zl", "Zp"))
MAX_PLAIN_CHARS = 200


def plain_text(value: object, limit: int = MAX_PLAIN_CHARS) -> str:
    """`value` as one line a human can trust: no character that moves the cursor, breaks the line or reorders text.

    Every character of the Unicode categories Cc, Cf, Cs, Zl and Zp (controls, newlines, bidi and zero-width
    marks, surrogates, line and paragraph separators) is printed as a visible escape (`\\x1b`, `\\u202e`).
    A value longer than `limit` characters is cut and ends with `...[cut]`. For text that comes from a file the
    human did not write, such as a cloned `scope.yml`."""
    text = value if isinstance(value, str) else str(value)
    cut = len(text) > limit
    out = []
    for char in text[:limit]:
        if unicodedata.category(char) in _ESCAPED_CATEGORIES:
            code = ord(char)
            out.append("\\x%02x" % code if code < 0x100 else "\\u%04x" % code if code < 0x10000 else "\\U%08x" % code)
        else:
            out.append(char)
    return "".join(out) + ("...[cut]" if cut else "")


def _redact_query(text: str, refs: bool = False) -> str:
    """Hide the value of every `?name=value`, `&name=value` or `;name=value` whose name holds a sensitive stem."""
    out: List[str] = []
    pos = 0
    for m in _QUERY_NAME_RE.finditer(text):
        if m.start() < pos:
            continue
        run = m.group(1)
        if m.start() > 0 and text[m.start() - 1] == "&":
            tail = run
        else:
            cuts = [i for i in (run.find("?"), run.find(";")) if i >= 0]
            if not cuts:
                continue
            tail = run[min(cuts) + 1:]
        if _NAME_RE.search(tail) is None:
            continue
        value_end = _QUERY_VALUE_RE.match(text, m.end()).end()
        out.append(text[pos:m.end()])
        out.append(text[m.end():value_end] if refs and _is_ref_value(text[m.end():value_end]) else "***")
        pos = value_end
    out.append(text[pos:])
    return "".join(out)


def _is_ref_value(value: str) -> bool:
    """Whether `value` (quotes around it are ignored) is exactly one reference, with an optional scheme word."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return _REF_VALUE_RE.fullmatch(value) is not None


def _redact(text: str, refs: bool) -> str:
    def userinfo(m: "re.Match[str]") -> str:
        whole = m.group(0)
        if refs and _REF_USERINFO_RE.fullmatch(whole[len(m.group(1)):-1]):
            return whole
        return m.group(1) + "***@"

    def scheme(m: "re.Match[str]") -> str:
        if refs and _REF_RE.fullmatch(m.group(3)):
            return m.group(0)
        return m.group(1) + m.group(2) + "***"

    text = _USERINFO_RE.sub(userinfo, text)
    text = _SCHEME_AUTH_RE.sub(scheme, text)
    return _redact_query(text, refs)


def redact_text(text: str) -> str:
    """Hide URL userinfo, `Bearer`/`Basic` credentials and secret-named query values in one string."""
    return _redact(text, False)


# Every pattern here is linear on hostile text of up to MAX_INPUT_BYTES: it starts only where a run of its
# characters starts, and a failed scan consumes what it scanned. Pair names are found by `_STEM_RUN_RE`
# (a run of name characters that holds a sensitive stem), never by a pattern that scans before the stem.
# One shell word: quoted segments and bare characters, so a value glued to other text is masked whole.
_FLAG_VALUE = r"""(?:"[^"\n]*"|'[^'\n]*'|\S)+"""
# Header flags carry `Name: value` text that the pair shapes already cover.
_LONG_FLAGS = "|".join(re.escape(f) for f in sorted(SECRET_FLAGS_LONG - {"--header"}))
_SHORT_FLAGS = "|".join(re.escape(f) for f in sorted(SECRET_FLAGS_SHORT - {"-H"}))
_LONG_FLAG_RE = re.compile(r"(?<![\w-])(%s)([ \t]+|=)(%s)" % (_LONG_FLAGS, _FLAG_VALUE), re.IGNORECASE)
_SHORT_FLAG_RE = re.compile(r"(?<![\w-])(%s)((?:[ \t]*)(?:=[ \t]*)?)(%s)" % (_SHORT_FLAGS, _FLAG_VALUE))
_STEM_RUN_RE = re.compile(r"(?<![\w.-])(?=[\w.-]*?%s)[\w.-]+" % _SENSITIVE, re.IGNORECASE)
_AFTER_NAME_RE = re.compile(r"""(["']?)[ \t]*([:=])[ \t]*""")
_QUOTED_VALUE_RES = {'"': re.compile(r'"(?:[^"\\\n]|\\.)*"'), "'": re.compile(r"'(?:[^'\\\n]|\\.)*'")}
# The text of a header up to the quote that wraps it: an escaped character never ends it, a line break does.
_WRAPPED_RES = {q: re.compile(r"(?:[^%s\\\r\n]|\\[^\r\n])*" % q) for q in "\"'"}
_TOKEN_RE = re.compile(r"""[^\s,;&"'}\]]+""")
_EOL_RE = re.compile(r"[\r\n]")
MASK = "***"
KEPT_VALUES = ("true", "false", "null")


def _kept(value: str) -> bool:
    return value.strip().strip("\"'").lower() in KEPT_VALUES


def _mask_flag(m: "re.Match[str]", refs: bool = False) -> str:
    if _kept(m.group(3)) or (refs and _is_ref_value(m.group(3))):
        return m.group(0)
    return m.group(1) + m.group(2) + MASK


def _eol(text: str, start: int) -> int:
    m = _EOL_RE.search(text, start)
    return m.start() if m else len(text)


def _bracket_end(text: str, j: int) -> int:
    """The index just past the bracket that closes the `{` or `[` at `j`, or the end of the text when it never
    closes. One forward pass: it counts `{`/`[` against `}`/`]` and skips double- and single-quoted strings
    (a backslash escapes the next character), so a bracket inside a string closes nothing."""
    depth = 0
    i = j
    n = len(text)
    while i < n:
        c = text[i]
        if c in "\"'":
            i += 1
            while i < n and text[i] != c:
                i += 2 if text[i] == "\\" else 1
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _value_span(text: str, j: int, sep: str, quoted_name: bool, wrapper: str,
                header: bool = False, refs: bool = False) -> Optional[Tuple[int, str]]:
    """`(end, replacement)` for the value that starts at `j` after a secret name, or None when there is none.

    A quoted value keeps its quotes and loses its content; an object or array value is masked to its matching
    close bracket, across lines, or to the end of the text when it never closes; an unclosed quote and an
    unquoted `Name: value` header value are masked to the end of the line (or to the quote that wraps the
    header, as in `-H 'Cookie: ...'`); any other value is one token. `header` is true for an `Authorization`
    name (`Proxy-Authorization` too): its value is a scheme followed by parameters, so it is masked to the end
    like a `Name: value` header, whichever separator (`:` or `=`) follows the name."""
    if j >= len(text) or text[j] in "\r\n":
        return None
    ch = text[j]
    if refs and _REF_RE.match(text, j):
        # a value that starts with a reference never takes the object-or-token path: a header value runs to the
        # end of the line, any other value to the end of its word, so text glued to the reference is part of it
        if (sep == ":" or header) and not quoted_name:
            return (_WRAPPED_RES[wrapper].match(text, j).end() if wrapper else _eol(text, j)), MASK
        end = _REF_RE.match(text, j).end()
        tail = _TOKEN_RE.match(text, end)
        return (tail.end() if tail else end), MASK
    if ch in "\"'":
        closed = _QUOTED_VALUE_RES[ch].match(text, j)
        if closed is not None:
            return closed.end(), ch + MASK + ch
        return _eol(text, j), ch + MASK
    if ch in "{[":
        return _bracket_end(text, j), MASK
    if (sep == ":" or header) and not quoted_name:
        return (_WRAPPED_RES[wrapper].match(text, j).end() if wrapper else _eol(text, j)), MASK
    token = _TOKEN_RE.match(text, j)
    return (token.end(), MASK) if token else None


def _mask_pairs(text: str, refs: bool = False) -> str:
    """Mask the value after every secret-named `NAME=value`, `NAME: value` and `"name": "value"`."""
    out: List[str] = []
    pos = 0
    for m in _STEM_RUN_RE.finditer(text):
        if m.start() < pos:
            continue
        after = _AFTER_NAME_RE.match(text, m.end())
        if after is None:
            continue
        wrapper = text[m.start() - 1] if m.start() > 0 and text[m.start() - 1] in "\"'" else ""
        found = _value_span(text, after.end(), after.group(2), after.group(1) != "", wrapper,
                            m.group(0).lower().endswith("authorization"), refs)
        if found is None or _kept(text[after.end():found[0]]):
            continue
        if refs and _is_ref_value(text[after.end():found[0]]):
            continue
        out.append(text[pos:after.end()])
        out.append(found[1])
        pos = found[0]
    out.append(text[pos:])
    return "".join(out)


MAX_PASSES = 6


def _stable(step: "Callable[[str], str]", text: str) -> str:
    """Re-run `step` until it changes nothing, so the result is a fixed point of `step` and of whatever wraps
    it; each pass is linear, and a text that has not settled after MAX_PASSES becomes the mask alone."""
    for _ in range(MAX_PASSES):
        following = step(text)
        if following == text:
            return text
        text = following
    return MASK


def _mask_once(text: str, refs: bool = False) -> str:
    text = _redact(text, refs)
    text = _LONG_FLAG_RE.sub(lambda m: _mask_flag(m, refs), text)
    text = _SHORT_FLAG_RE.sub(lambda m: _mask_flag(m, refs), text)
    return _mask_pairs(text, refs)


def mask_text(text: str) -> str:
    """`text` with every credential value replaced by `***`: URL userinfo, `Bearer`/`Basic` credentials,
    secret-named query values, the value after a secret flag, and the value (quoted, a token, an object or
    array, or a whole header line) after a secret-sounding name in `NAME=value`, `NAME: value` and
    `"name": "value"`. `true`, `false` and `null` are kept. The result is a fixed point:
    `mask_text(mask_text(x)) == mask_text(x)`."""
    return _stable(_mask_once, text)


def _mask_once_keep_refs(text: str) -> str:
    return _mask_once(text, True)


def mask_text_keep_refs(text: str) -> str:
    """Like `mask_text`, except that a sensitive value that is exactly one `${NAME}` or `{{name}}` reference stays
    visible: quoted or not, alone or after `Bearer`, `Basic`, `Token` or `Digest`, as a secret flag's value, a
    query value, or URL userinfo made of references. A value that holds a reference and anything else is a secret
    and is masked whole. `mask_text_keep_refs(text) == text` therefore reads "this text holds no secret value":
    credentials in configuration are references, never values. The result is a fixed point."""
    return _stable(_mask_once_keep_refs, text)
