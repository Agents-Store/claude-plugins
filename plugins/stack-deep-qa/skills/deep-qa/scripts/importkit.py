"""The base that every importer shares: reading a tool's files, one-line masked text, signatures, candidate ids, and the shape of a run.

The importers of the plugin (`api_results`, `pw_results`, `static_import`, `dast_import`, `mobile_results` and, from plan 5, `mcp_results`, `mcp_lint`, `cli_results`,
`tg_results`) read what a tool left in a run's folder and write `candidates/<surface>-<name>.json`. They are read-only importers: they start no process and open no
socket, so this module and `termtext` start none either; the only write is `write_candidates`, inside the run folder.

- `Skip` is the exception for a file that is not read. `read_plain(path, limit, base=..., truncate=...)` reads a regular file that is not a link (and below `base` with no
  link on the way); `read_json(path, base=...)` reads bounded JSON from one.
- `clip(text, limit)` is one masked line (escape sequences and invisible characters cut by `termtext.visible`, secret values and credential shapes masked);
  `signature(text)` is the stable signature of a failure; `sha16(*parts)` the 16 hex digits of the sha256 of the parts joined by `|`.
- `candidate(surface, prefix, screen, oracle, signature, **fields)` is a candidate whose id is the prefix and 8 hex digits of `sha16(surface|screen|oracle|signature)`.
- `mask_parsed(value, scope)` masks a PARSED tree: every string leaf (and key) goes through `termtext.clean` first and is then masked in the form a reader sees AND
  in the forms a markup or terminal layer could have hidden it in (entities, zero-width characters). Results are masked on the parsed form, never on bytes (CARRY5 C1).
- `write_candidates(run_dir, surface, name, payload)` writes `candidates/<surface>-<name>.json`; `finish(payload)` prints the summary and returns the exit code (5
  when no result could be read: a run that left no report is not a pass).

Standard library only.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import hashlib
import html
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, Optional

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from common import confine_out, loads_bounded, write_json_atomic  # noqa: E402
import findings  # noqa: E402
import secrets_scrub  # noqa: E402
import termtext  # noqa: E402

TEXT_CHARS = 300
SIGNATURE_CHARS = 200
JSON_BYTES = 8 * 1024 ** 2
JSON_DEPTH = 32
MAX_TREE_NODES = 200000
MAX_TREE_DEPTH = 64
_SPACE = re.compile(r"\s+")
_NUMBER = re.compile(r"(?<![A-Za-z_\d])\d+(?:\.\d+)?")
_HEX = re.compile(r"\b(?:0x[0-9a-f]+|(?=[0-9a-f]*\d)[0-9a-f]{8,})\b", re.I)
_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


class Skip(Exception):
    """A file that is not read."""


# ---------------------------------------------------------------- reading files that a tool wrote

def _chain_plain(base: Optional[Path], path: Path) -> None:
    """`Skip` when a folder between `base` and `path` is a link: a folder that leads out of the run is never read from."""
    if base is None:
        return
    try:
        parts = path.relative_to(base).parts[:-1]
    except ValueError:
        raise Skip("outside the folder") from None
    here = base
    for part in parts:
        here = here / part
        try:
            if stat.S_ISLNK(os.lstat(str(here)).st_mode):
                raise Skip("a link on the way")
        except OSError:
            raise Skip("cannot be read") from None


def read_plain(path: Path, limit: int, *, base: Optional[Path] = None, truncate: bool = False) -> bytes:
    """The bytes of a regular file that is not a link (and below `base` with no link on the way): at most `limit` of them (`Skip` for a bigger file, unless
    `truncate` is set: then its first `limit`)."""
    path = Path(path)
    _chain_plain(Path(base) if base is not None else None, path)
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise Skip("cannot be opened as a plain file") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (info.st_size > limit and not truncate):
            raise Skip("not a plain file within the limit")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read(limit)
    finally:
        if fd >= 0:
            os.close(fd)


def read_json(path: Path, *, base: Optional[Path] = None) -> object:
    """The parsed JSON of a plain file of at most `JSON_BYTES` bytes nested at most `JSON_DEPTH` deep; `Skip` for anything else. Invalid UTF-8 is read with replacement."""
    try:
        return loads_bounded(read_plain(path, JSON_BYTES, base=base).decode("utf-8", "replace"), JSON_DEPTH)
    except (ValueError, RecursionError):
        raise Skip("not JSON within the limits") from None


# ---------------------------------------------------------------- text, signatures and ids

def clip(text: object, limit: int = TEXT_CHARS, *, values: bool = True) -> str:
    """One masked line of at most `limit` characters. The text is cut to what a reader sees first (`termtext.visible`), then secret values are masked on it
    (`values`, before the white space is collapsed: a value may hold a space), then credential shapes. `None` is empty."""
    shown = termtext.visible("" if text is None else text)
    if values:
        shown = secrets_scrub.scrub_values(shown)
    return secrets_scrub.scrub(_SPACE.sub(" ", shown).strip())[:limit]


def signature(text: str) -> str:
    """A stable signature of a failure: the first non-empty line of `text`, escape sequences and invisible characters cut, numbers and long hex ids written as N,
    white space collapsed, masked and cut to `SIGNATURE_CHARS`."""
    for line in secrets_scrub.scrub_values(termtext.visible(text)).split("\n"):
        if line.strip():
            line = _HEX.sub("N", _SPACE.sub(" ", line.strip()))
            return secrets_scrub.scrub(_NUMBER.sub("N", line))[:SIGNATURE_CHARS]
    return "empty"


def sha16(*parts: str) -> str:
    """The first 16 hex digits of the sha256 of the parts joined by `|`."""
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def candidate(surface: str, prefix: str, screen: str, oracle: str, signature: str, **fields: Any) -> Dict[str, Any]:
    """A candidate: `id` is `prefix` (`MCP-`, `CLI-`, `TG-`, ...) and 8 hex digits of `sha16(surface|screen|oracle|signature)`; `surface`, `route` (the screen),
    `oracle` and `signature` are set from the arguments and `fields` adds the rest. ValueError for a prefix that is not one of `findings.CANDIDATE_PREFIXES`."""
    if prefix not in tuple(p + "-" for p in findings.CANDIDATE_PREFIXES):
        raise ValueError("a candidate id prefix is one of %s" % ", ".join(p + "-" for p in findings.CANDIDATE_PREFIXES))
    made: Dict[str, Any] = {"id": prefix + sha16(surface, screen, oracle, signature)[:8], "surface": surface, "route": screen, "oracle": oracle, "signature": signature}
    made.update(fields)
    return made


# ---------------------------------------------------------------- masking a parsed tree

def _views(text: str):
    """The forms of one string that a layer between the target and the importer could have hidden a secret in: the text as a reader sees it (every hidden
    character removed, so a value split by a zero-width character re-forms), then that text with its markup entities decoded, up to three rounds (`P&amp;amp;ss`)."""
    joined = termtext.visible(text)
    yield joined
    for _ in range(3):
        decoded = html.unescape(joined)
        if decoded == joined:
            return
        joined = decoded
        yield joined


def _mask_string(text: str, scope: Optional[Path]) -> str:
    """One string of a parsed tree, cleaned and masked. The cleaned text (visible tokens for what was removed) is masked as it stands; when a secret value hides in
    one of its other forms (see `_views`), the masked form of THAT view is shown instead, cleaned again (the tokens of the first cleaning are lost, the secret is not shown)."""
    cleaned = termtext.clean(text).text
    for view in _views(text):
        if secrets_scrub.scrub_values(view, scope) != view:
            # the view was decoded AFTER it was cut, so it can hold a character that only the decoding made (`&#x202e;`, `&#27;`): it is cleaned again, then masked again
            return secrets_scrub.scrub(termtext.clean(secrets_scrub.scrub(view, scope)).text, scope)
    return secrets_scrub.scrub(cleaned, scope)


def mask_parsed(value: Any, scope: Optional[Path] = None) -> Any:
    """A copy of a parsed JSON tree with every string (keys included) cleaned (`termtext.clean`) and masked. `scope` is the project root whose secret values apply
    (default: the project of the enclosing `secrets_scrub.active` block). A tree deeper than `MAX_TREE_DEPTH` or with more than `MAX_TREE_NODES` nodes is refused
    (ValueError)."""
    budget = [MAX_TREE_NODES]

    def walk(item: Any, depth: int) -> Any:
        budget[0] -= 1
        if budget[0] < 0 or depth > MAX_TREE_DEPTH:
            raise ValueError("a parsed tree that is too large or too deep is not masked")
        if isinstance(item, str):
            return _mask_string(item, scope)
        if isinstance(item, list):
            return [walk(x, depth + 1) for x in item]
        if isinstance(item, dict):
            made: Dict[Any, Any] = {}
            for key, child in item.items():
                name = _mask_string(key, scope) if isinstance(key, str) else key
                while name in made:
                    name = "%s~" % name
                made[name] = walk(child, depth + 1)
            return made
        return item

    return walk(value, 0)


# ---------------------------------------------------------------- writing the result

def write_candidates(run_dir: Path, surface: str, name: str, payload: object) -> Path:
    """Write `payload` as `<run>/candidates/<surface>-<name>.json` (the name reduced to letters, digits and `._-`), atomically, and return the path.
    ValueError for a surface that is not a plain word or a path that is not a plain file inside the run's `candidates/`."""
    if not isinstance(surface, str) or re.fullmatch(r"[a-z][a-z0-9-]{0,30}", surface) is None:
        raise ValueError("a surface is a short lowercase word")
    safe = _NAME_UNSAFE.sub("_", name)[:80].strip(".") or "result"
    folder = Path(run_dir) / "candidates"
    out = confine_out(Path(run_dir), str(folder / ("%s-%s.json" % (surface, safe))))
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(out, payload)
    return out


def finish(payload: Dict[str, Any], *, hint: str = "run the tool first") -> int:
    """Print `payload` (the summary of an import) as one JSON line and return the exit code: 0, or 5 when `payload["files"]` is 0 (no result of the run could be
    read: a run that left no report is not a pass)."""
    sys.stdout.write(json.dumps(payload) + "\n")
    if not payload.get("files"):
        sys.stderr.write("no result of the run could be read: %s; a run that left no report is not a pass\n" % hint)
        return 5
    return 0
