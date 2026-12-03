"""Locations and identifier patterns for the state kept in `<project under test>/.deep-qa/`.

Nothing here touches the disk. Every other script builds its paths through these helpers, so
a hostile run id or target id is refused in one place. The id patterns use `$`, which also
matches before a trailing newline: validate with `.fullmatch(...)`, never `.match(...)`.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Callable

STATE_DIR = ".deep-qa"
RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$", re.ASCII)
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
FLOW_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
SURFACES = ("web", "android", "ios", "api", "mcp", "cli", "telegram", "security")


def state_dir(root: Path) -> Path:
    return Path(root) / STATE_DIR


def scope_file(root: Path) -> Path:
    return state_dir(root) / "scope.yml"


def draft_file(root: Path) -> Path:
    return state_dir(root) / "scope.draft.yml"


def approvals_dir(root: Path) -> Path:
    return state_dir(root) / "approvals"


def cache_dir(root: Path) -> Path:
    return state_dir(root) / "cache"


def runs_dir(root: Path) -> Path:
    return state_dir(root) / "runs"


def run_dir(root: Path, run_id: str) -> Path:
    """The directory of one run; ValueError unless `run_id` is exactly a generated run id."""
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return runs_dir(root) / run_id


def new_run_id(now: float, rand: Callable[[int], bytes] = os.urandom) -> str:
    """`YYYYMMDD-HHMMSS-xxxx` in UTC: the time of `now` plus two random bytes in hex."""
    return "%s-%s" % (time.strftime("%Y%m%d-%H%M%S", time.gmtime(now)), rand(2).hex())
