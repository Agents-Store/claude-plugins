"""Shared helpers of the deep-qa scripts: where the guard lives, and JSON files that never half-write.

`qa-guard` is a sibling skill folder, so the guard is found relative to this file and works the
same in the Claude source and in every converted mirror. Importing this module puts the guard's
scripts on `sys.path` and re-exports `paths`.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import tempfile
from pathlib import Path
from typing import Callable, List, Optional

GUARD_SCRIPTS = Path(__file__).resolve().parents[2] / "qa-guard" / "scripts"
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_JSON_DEPTH = 64

if not GUARD_SCRIPTS.is_dir():
    sys.stderr.write("qa-guard skill missing next to deep-qa: install the whole plugin\n")
    sys.exit(2)

if str(GUARD_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(GUARD_SCRIPTS))

import paths  # noqa: E402,F401  (re-exported)


def guard_argv(*args: str) -> List[str]:
    """The command line that runs the guard with `args`."""
    return [sys.executable, "-B", str(GUARD_SCRIPTS / "qa_guard.py"), *args]


OUT_FOLDERS = ("candidates", "verify")
OUT_REFUSED_NAMES = ("ledger.jsonl", "env.json", "flows.json")


def confine_out(run_dir: Path, raw: str) -> Path:
    """The file an importer may write for `--out RAW`: inside `runs/<run>/candidates/` or `runs/<run>/verify/`.

    `raw` resolves against the current folder. Refused (ValueError, which the scripts turn into exit 2): a path whose
    parent folder, symlinks followed, is not one of the two folders or a plain folder below them, a name that is the
    run's `ledger.jsonl`, `env.json` or `flows.json`, an existing symlink, an existing folder.
    """
    base = os.path.realpath(str(run_dir))
    target = os.path.abspath(raw)
    parent = os.path.realpath(os.path.dirname(target))
    name = os.path.basename(target)
    inside = any(parent == os.path.join(base, folder) or parent.startswith(os.path.join(base, folder) + os.sep)
                 for folder in OUT_FOLDERS)
    if not inside or not name or name in OUT_REFUSED_NAMES or os.path.islink(target) or os.path.isdir(target):
        raise ValueError("--out must be a new or plain file inside runs/<run>/%s/ (never ledger.jsonl, env.json or "
                         "flows.json, a symlink or a folder)" % "/ or runs/<run>/".join(OUT_FOLDERS))
    return Path(os.path.join(parent, name))


def write_json_atomic(path: Path, data: object) -> None:
    """Write `data` as JSON next to `path`, flush it to disk, then rename it over `path`."""
    path = Path(path)
    text = json.dumps(data, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path, default: object) -> object:
    """The parsed file; `default` only when the file does not exist, ValueError for anything unreadable."""
    path = Path(path)
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return default
    if size > MAX_JSON_BYTES:
        raise ValueError("%s is larger than %d bytes" % (path.name, MAX_JSON_BYTES))
    try:
        return json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return default
    except (ValueError, RecursionError):
        raise ValueError("%s is not valid JSON" % path.name) from None


def _refuse_constant(name: str) -> object:
    raise ValueError("%s is not valid JSON" % name)


def loads_bounded(text: str, max_depth: int = MAX_JSON_DEPTH, object_pairs_hook: Optional[Callable] = None) -> object:
    """Parse JSON text that came from a tool or a target: brackets nested deeper than `max_depth` are refused
    before `json.loads` runs (one pass over the text, brackets inside strings do not count), and `NaN` and
    `Infinity` are refused. `object_pairs_hook` is passed to `json.loads`. ValueError for anything else that is not JSON."""
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > max_depth:
                raise ValueError("JSON nested deeper than %d levels" % max_depth)
        elif char in "]}":
            depth -= 1
    try:
        return json.loads(text, parse_constant=_refuse_constant, object_pairs_hook=object_pairs_hook)
    except RecursionError:
        raise ValueError("JSON nested too deeply") from None


def read_bounded_json(path: Path, max_bytes: int = MAX_JSON_BYTES, max_depth: int = MAX_JSON_DEPTH) -> object:
    """The parsed JSON file at `path`: at most `max_bytes` of strict UTF-8, nested at most `max_depth` levels.
    ValueError when it is larger, not UTF-8, too deep or not JSON; OSError when it cannot be read."""
    path = Path(path)
    with open(str(path), "rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("%s is larger than %d bytes" % (path.name, max_bytes))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("%s is not UTF-8" % path.name) from None
    try:
        return loads_bounded(text, max_depth)
    except ValueError as exc:
        raise ValueError("%s: %s" % (path.name, exc)) from None
