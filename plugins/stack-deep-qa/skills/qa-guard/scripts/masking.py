"""Masking of credentials in text: one place for the guard and for the deep-qa scripts.

`redact_text` hides URL userinfo, `Bearer`/`Basic` credentials and secret-named query values. `mask_text`
goes further: it also hides the value after a secret flag and the value after a secret-sounding name in
`NAME=value`, `NAME: value` and `"name": "value"` (a quoted value, a token, an object or array, a whole
header line); `true`, `false` and `null` are kept. `mask_text` is a fixed point. The guard writes wrapped
command lines through these (`qa_guard.redact_argv`), `findings.py` masks finding text through them, and
this module imports nothing from the plugin, so the guard never depends on deep-qa.

Every pattern is linear on hostile text of up to a megabyte: it starts only where a run of its characters
starts and a failed scan consumes what it scanned.

Secrets are also masked by value: `secret_values` collects the values behind the `${VAR}` references of a scope's
roles and of its targets' ownership tokens (and their URL-encoded, base64 and JSON-escaped forms), and `mask_values`
hides every occurrence of them in a text. The guard owns the values, so the guard's own ledger fields and the
deep-qa scripts share one definition of what a secret value is.
"""
from __future__ import annotations

import base64
import json
import re
import unicodedata
import urllib.parse
from typing import Any, Callable, FrozenSet, Iterable, List, Mapping, Optional, Set, Tuple

SECRET_FLAGS_SHORT = frozenset(("-H", "-u", "-b"))
SECRET_FLAGS_LONG = frozenset(("--header", "--user", "--password", "--pass", "--token", "--api-key",
                               "--secret", "--cookie"))
_SENSITIVE = r"(?:token|secret|passw|key|auth|cookie|session)"
_NAME_RE = re.compile(_SENSITIVE, re.IGNORECASE)
_SCHEME_AUTH_RE = re.compile(r"\b(Bearer|Basic)(\s+)((?:\\\r?\n|[^\s\"',;])+)", re.IGNORECASE)    # a backslash-newline continues the credential
# A reference to a value that lives elsewhere: `${NAME}` (environment) or `{{name}}` (template). Only
# `mask_text_keep_refs` leaves one visible, and only when it is the whole value.
_REF = r"(?:\$\{[A-Za-z_][A-Za-z0-9_]*\}|\{\{[A-Za-z_][A-Za-z0-9_.-]*\}\})"
_REF_RE = re.compile(_REF)
_REF_USERINFO_RE = re.compile(r"%s(?::%s)?" % (_REF, _REF))
_REF_VALUE_RE = re.compile(r"(?:(?:bearer|basic|token|digest|jwt)[ \t]+)?%s" % _REF, re.IGNORECASE)
# `redact_text` also runs on agent-written text of up to a megabyte, so every pattern below starts only
# where a run of its characters starts and scans each run once (linear time on hostile input).
# One backslash escape: `\\ ` is a space inside the word, `\\"` a quote, and a backslash before a line break (`\\` then LF or CR LF) continues the word.
_ESC = r"\\(?:\r?\n|[^\n])"
# User-info is read up to the first unescaped `@`: a backslash escapes the next character (an escaped space or `@`, a backslash-newline), which is how a
# shell reads it, so a password with an escaped space does not end the user-info early and leave its tail visible. When no unescaped `@` follows
# (`user:pass\@host`, the password ends in a backslash), the first `@` ends it, as before.
_USERINFO_RE = re.compile(r"(?<![a-z0-9+.-])([a-z0-9+.-]+://)(?:(?:%s|[^/?#\s@\\])*@|[^/?#\s@]*@)" % _ESC, re.IGNORECASE)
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
# One shell word: quoted segments (a double-quoted one may hold `\\"`), backslash escapes and bare characters, so a value glued to other text is masked whole.
_FLAG_VALUE = r"""(?:"(?:[^"\\\n]|%s)*"|'[^'\n]*'|%s|\S)+""" % (_ESC, _ESC)
# Header flags carry `Name: value` text that the pair shapes already cover.
_LONG_FLAGS = "|".join(re.escape(f) for f in sorted(SECRET_FLAGS_LONG - {"--header"}))
# `-b` (curl's cookie flag) is a secret flag only as a whole word: `ffuf -bs 5` and `-b2` are other tools' flags. Its value is the next
# word or follows `=`; the other short flags (`-u`) also take a value glued to them (`-uJane:pw`).
_ATTACHED_FLAGS = "|".join(re.escape(f) for f in sorted(SECRET_FLAGS_SHORT - {"-H", "-b"}))
_LONG_FLAG_RE = re.compile(r"(?<![\w-])(%s)([ \t]+|=)(%s)" % (_LONG_FLAGS, _FLAG_VALUE), re.IGNORECASE)
_SHORT_FLAG_RE = re.compile(r"(?<![\w-])(%s)((?:[ \t]*)(?:=[ \t]*)?)(%s)" % (_ATTACHED_FLAGS, _FLAG_VALUE))
# curl also takes the cookie glued to the flag (`-bNAME=VALUE`, `-b"..."`) or grouped with other flags (`-sbNAME=VALUE`): `cookie_flag` reads
# those, one word at a time, and only a value that looks like a cookie counts, so another tool's `-bs 5` and `-b2` stay as they are.
_WORD_FLAG_RE = re.compile(r"(?<![\w-])(-b)((?:[ \t]+(?:=[ \t]*)?)|(?:=[ \t]*))(%s)" % _FLAG_VALUE)
_STEM_RUN_RE = re.compile(r"(?<![\w.-])(?=[\w.-]*?%s)[\w.-]+" % _SENSITIVE, re.IGNORECASE)
_AFTER_NAME_RE = re.compile(r"""(["']?)[ \t]*([:=])[ \t]*""")
_QUOTED_VALUE_RES = {'"': re.compile(r'"(?:[^"\\\n]|%s)*"' % _ESC), "'": re.compile(r"'(?:[^'\\\n]|%s)*'" % _ESC)}
# The text of a header up to the quote that wraps it: an escaped character never ends it, a line break does.
_WRAPPED_RES = {q: re.compile(r"(?:[^%s\\\r\n]|\\[^\r\n])*" % q) for q in "\"'"}
_TOKEN_RE = re.compile(r"""(?:%s|[^\s,;&"'}\]])+""" % _ESC)
# The end of a line of text, where a backslash before the line break continues the line (the value of an unquoted `Name: value` header).
_LINE_RE = re.compile(r"(?:[^\r\n\\]|\\\r?\n|\\[^\r\n]|\\(?![\s\S]))*")
MASK = "***"
KEPT_VALUES = ("true", "false", "null")


def _kept(value: str) -> bool:
    return value.strip().strip("\"'").lower() in KEPT_VALUES


def _mask_flag(m: "re.Match[str]", refs: bool = False) -> str:
    if _kept(m.group(3)) or (refs and _is_ref_value(m.group(3))):
        return m.group(0)
    return m.group(1) + m.group(2) + MASK


def _eol(text: str, start: int) -> int:
    return _LINE_RE.match(text, start).end()           # type: ignore[union-attr]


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


_CLUSTER_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789#")
_FLAG_TOKEN_RE = re.compile(r"(?<![\w-])-[A-Za-z0-9#](?:\\[^\n]|\S)*")
_FLAG_VALUE_RE = re.compile(_FLAG_VALUE)


def cookie_flag(word: str) -> Optional[Tuple[str, int]]:
    """Whether `word` starts with curl's cookie flag, alone or grouped with other short flags: `-b`, `-sb`, `-4sb`, `-LSsvkfsb`, `-#sb` (letters,
    digits and `#` of any number, ending in `b`). `("next", len(word))`: the whole word is a cluster of two or more such letters and the cookie
    is the next word. `("attached", end)`: the cookie is glued to the flag and starts at `end`: after `=` (`-vsb=VALUE`), at a quote (`-b"NAME=VALUE"`,
    `-sb"NAME=VALUE"`), or at the name (`-bNAME=VALUE`, `-sbNAME=VALUE`; the flag ends at the first `b` that has a letter before it, or at a leading
    `b`; the name is anything before the first `=`, whitespace included: curl takes the whole rest of the word as the cookie). None for anything else, such as another tool's `-bs` and a bare `-b`
    (a word of its own). Linear in the length of `word`."""
    n = len(word)
    if n < 3 or word[0] != "-" or word[1] not in _CLUSTER_CHARS:
        return None
    k = 1
    while k < n and word[k] in _CLUSTER_CHARS:
        k += 1
    cluster = word[1:k]
    ends_in_b = cluster.endswith("b")
    if k == n:
        return ("next", n) if ends_in_b else None
    if ends_in_b and word[k] in "\"'":
        return ("attached", k)
    if ends_in_b and len(cluster) >= 2 and word[k] == "=":
        return ("attached", k + 1)
    p = 0 if cluster[0] == "b" else cluster.find("b", 1)
    if p < 0:
        return None
    start = 1 + p + 1
    eq = word.find("=", start)
    if eq <= start:
        return None
    return ("attached", start)


def _cookie_shaped(text: str, pos: int) -> bool:
    """Whether a value starts at `pos` that looks like a cookie: a quote, or a name (anything but whitespace) followed by `=`."""
    if pos >= len(text):
        return False
    if text[pos] in "\"'":
        return True
    end = pos
    while end < len(text) and text[end] != "=" and not text[end].isspace():
        end += 2 if text[end] == "\\" else 1                    # `a\ b=VALUE`: an escaped space is part of the name
    return end > pos and end < len(text) and text[end] == "="


def _mask_grouped_cookie_flags(text: str, refs: bool = False) -> str:
    """Mask the cookie of `curl -sb VALUE`, `-sbNAME=VALUE`, `-Lb"NAME=VALUE"` and `-vsb=VALUE` (`cookie_flag`); the next word counts only when it
    looks like a cookie, so `ls -lb x` stays. One pass: each flag token is read once."""
    out: List[str] = []
    pos = 0
    for token in _FLAG_TOKEN_RE.finditer(text):
        if token.start() < pos:
            continue
        found = cookie_flag(token.group(0))
        if found is None:
            continue
        kind, end = found
        if kind == "attached":
            start = token.start() + end
        else:
            start = token.end()
            while start < len(text) and text[start] in " \t":
                start += 1
            if start == token.end() or not _cookie_shaped(text, start):
                continue
        value = _FLAG_VALUE_RE.match(text, start)
        if value is None or value.end() == start or (refs and _is_ref_value(text[start:value.end()])):
            continue
        out.append(text[pos:start])
        out.append(MASK)
        pos = value.end()
    out.append(text[pos:])
    return "".join(out)


def _mask_once(text: str, refs: bool = False) -> str:
    text = _redact(text, refs)
    text = _LONG_FLAG_RE.sub(lambda m: _mask_flag(m, refs), text)
    text = _SHORT_FLAG_RE.sub(lambda m: _mask_flag(m, refs), text)
    text = _WORD_FLAG_RE.sub(lambda m: _mask_flag(m, refs), text)
    text = _mask_grouped_cookie_flags(text, refs)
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


# ---------------------------------------------------------------- masking by value

MIN_SECRET_LEN = 6
_VAR_NAME_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
_PERCENT_RE = re.compile(r"%[0-9A-F]{2}")


def _json_forms(text: str) -> Set[str]:
    """`text` as the inside of a JSON string, with and without `\\uXXXX` escapes and with the escaped slash some servers write."""
    forms = {json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1]}
    forms |= {form.replace("/", "\\/") for form in forms if "/" in form}
    return forms


_HTML_SPECIALS = (("&", ("&amp;",)), ("<", ("&lt;",)), (">", ("&gt;",)), ('"', ("&quot;", "&#34;")), ("'", ("&#39;", "&apos;", "&#x27;")))


def _markup_forms(text: str) -> Set[str]:
    """`text` as an XML or HTML attribute or text node may spell it: each of `& < > " '` that it holds raw, or as one of its entities, the same way at every occurrence
    (an attribute escapes the quote, a text node does not). `&` goes first so that the `&` of an entity is never escaped again. At most 96 forms, whatever the length."""
    forms = {text}
    for char, spellings in _HTML_SPECIALS:
        if char in text:
            forms |= {form.replace(char, spelling) for form in forms for spelling in spellings}
    return forms


def value_forms(value: str) -> FrozenSet[str]:
    """Every spelling of one secret value that a target is likely to echo: the value, its URL-encoded forms (`quote`,
    `quote_plus` and the lower-case hex of each), its base64 forms (standard and URL-safe, with and without padding), and
    each of those as the inside of a JSON string, and the value as XML or HTML escapes it (`&amp;`, `&lt;`, `&gt;`, `&quot;`, `&#39;`, `&apos;`: a JUnit file, a
    `uiautomator` dump or a MobSF report spells `P&ss"w` as `P&amp;ss&quot;w`). A value shorter than `MIN_SECRET_LEN` has no forms."""
    if not isinstance(value, str) or len(value) < MIN_SECRET_LEN:
        return frozenset()
    raw = value.encode("utf-8")
    encoded = base64.b64encode(raw).decode("ascii")
    urlsafe = base64.urlsafe_b64encode(raw).decode("ascii")
    quoted = {urllib.parse.quote(value, safe=""), urllib.parse.quote(value), urllib.parse.quote_plus(value)}
    quoted |= {_PERCENT_RE.sub(lambda m: m.group(0).lower(), form) for form in quoted}
    bases = {value, encoded, encoded.rstrip("="), urlsafe, urlsafe.rstrip("=")} | quoted
    forms: Set[str] = set(bases)
    for base in bases:
        forms |= _json_forms(base)
    forms |= _markup_forms(value)
    return frozenset(form for form in forms if len(form) >= MIN_SECRET_LEN and form.strip("*"))


def _referenced(text: object, environ: Mapping[str, str]) -> List[str]:
    """The environment values behind the `${VAR}` references in `text`; a variable that is unset or empty gives none."""
    if not isinstance(text, str):
        return []
    return [environ[name] for name in _VAR_NAME_RE.findall(text) if environ.get(name)]


def secret_values(scope: Any, environ: Mapping[str, str]) -> FrozenSet[str]:
    """The secret values of a scope, as they must be hidden: for every role, the value behind each `${VAR}` of each of its
    fields; for every target, its `ownership.token` (and the values behind any `${VAR}` in it). Each value comes with its
    `value_forms`; a value shorter than `MIN_SECRET_LEN` is left out. `scope` is read by its `roles` (a sequence of
    mappings) and `targets` (objects with an optional `ownership` that has a `token`), so this module imports nothing
    from the scope code. The result never lists a variable name and holds no value that is not a secret."""
    values: List[str] = []
    for role in getattr(scope, "roles", None) or ():
        if isinstance(role, Mapping):
            for field in role.values():
                values += _referenced(field, environ)
    for target in getattr(scope, "targets", None) or ():
        token = getattr(getattr(target, "ownership", None), "token", None)
        if isinstance(token, str):
            values += _referenced(token, environ)
            if "${" not in token:
                values.append(token)
    found: Set[str] = set()
    for value in values:
        found |= value_forms(value)
    return frozenset(found)


def mask_values(text: str, values: Iterable[str]) -> str:
    """`text` with every occurrence of each of `values` replaced by `***`, longest value first so that a value inside a
    longer one never leaves the rest of the longer one visible. A value shorter than `MIN_SECRET_LEN` is ignored (it
    would hide ordinary words). The result is a fixed point."""
    if not isinstance(text, str) or not text:
        return text
    present = sorted({v for v in values if isinstance(v, str) and len(v) >= MIN_SECRET_LEN and v in text},
                     key=lambda v: (-len(v), v))
    for value in present:
        text = text.replace(value, MASK)
    return text


def mask_values_deep(node: Any, values: Iterable[str]) -> Any:
    """A copy of a JSON-shaped value (lists, dicts, strings, numbers) with `mask_values` applied to every string and every
    dict key. The one recursive walk the guard's ledger and the deep-qa scripts share."""
    values = frozenset(values)
    if not values:
        return node

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return mask_values(item, values)
        if isinstance(item, list):
            return [walk(x) for x in item]
        if isinstance(item, dict):
            return {(mask_values(k, values) if isinstance(k, str) else k): walk(v) for k, v in item.items()}
        return item

    return walk(node)
