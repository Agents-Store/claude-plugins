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
from typing import List

GUARD_SCRIPTS = Path(__file__).resolve().parents[2] / "qa-guard" / "scripts"
MAX_JSON_BYTES = 16 * 1024 * 1024

if not GUARD_SCRIPTS.is_dir():
    sys.stderr.write("qa-guard skill missing next to deep-qa: install the whole plugin\n")
    sys.exit(2)

if str(GUARD_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(GUARD_SCRIPTS))

import paths  # noqa: E402,F401  (re-exported)


def guard_argv(*args: str) -> List[str]:
    """The command line that runs the guard with `args`."""
    return [sys.executable, "-B", str(GUARD_SCRIPTS / "qa_guard.py"), *args]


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
