"""What every command wrapper around a pinned tool needs, in one place: the exit-code exception, the run and scope lookups,
a file argument that stays inside the project, the one tool-run folder numbering, and the `main` skeleton.

`api_cmd.py` and `zap_cmd.py` use it, and so will the wrappers that follow (Nuclei, dalfox). Exit codes: 0 ok, 2 usage,
3 ask, 4 deny or unavailable, 5 bad state, 124 timeout, 125-127 as the guard reports them.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import os
import re
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence, Tuple, Type

from common import paths
from masking import plain_text
import qa_guard
import secrets_scrub

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)


class Stop(Exception):
    """A command that cannot go on: carries the exit code."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def warn(text: str) -> None:
    sys.stderr.write("%s\n" % text)


def need_run(root: Path, run_id: str) -> Path:
    """The run folder; Stop 2 for an id that is not a run id or a run that does not exist."""
    try:
        folder = paths.run_dir(root, run_id)
    except ValueError:
        raise Stop(2, "invalid run id")
    if not folder.is_dir():
        raise Stop(2, "no such run: start one with state.py new-run")
    return folder


def need_scope(root: Path):
    """The project's parsed scope; Stop with the guard's own code when it is missing or invalid."""
    try:
        return qa_guard.need_scope(root)
    except qa_guard.Exit as exc:
        raise Stop(exc.code, exc.message or "scope.yml is not usable")


def file_arg(root: Path, value: str, what: str, limit: int) -> Path:
    """The regular file that the command-line option `what` names, resolved (links followed), at most `limit` bytes.

    Stop 2, always a usage error: the file does not exist or is not a regular file; it is larger than `limit`; or it lies
    **outside the project** `root` once its links are followed. A file outside the project is refused because the wrapper mounts
    or reads it for a container: an argument must not be able to hand a tool a file of this host's other folders."""
    base = Path(root).resolve()
    path = (base / value).resolve()
    if not path.is_file():
        raise Stop(2, "%s is not a file: %s" % (what, plain_text(value, 80)))
    try:
        path.relative_to(base)
    except ValueError:
        raise Stop(2, "%s is outside the project: %s (keep the file inside the project folder; a link that leads out does not count)"
                   % (what, plain_text(value, 80)))
    if path.stat().st_size > limit:
        raise Stop(2, "%s is larger than %d bytes" % (what, limit))
    return path


def container_name(path: Path, what: str) -> str:
    """The file name a container path can carry; Stop 2 otherwise."""
    if _NAME_RE.fullmatch(path.name) is None:
        raise Stop(2, "%s has a name the container cannot take: rename %s" % (what, plain_text(path.name, 60)))
    return path.name


def run_main(build_parser: Callable[[], argparse.ArgumentParser], argv: Optional[Sequence[str]],
             extra_exits: Optional[Mapping[Type[Exception], int]] = None) -> int:
    """The `main` of a command wrapper: parse, resolve `--root`, check the state folder, run `args.func(args, root, environ)`
    inside `secrets_scrub.active(root)` and turn the failures into exit codes (`Stop` its own, a state-folder problem 5, a
    ValueError 2, an OSError 5, and `extra_exits` for the wrapper's own exceptions)."""
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    try:
        if not root.is_dir():
            raise Stop(2, "--root is not a directory")
        paths.check_state_dir(root)
        with secrets_scrub.active(root):
            return int(args.func(args, root, os.environ))
    except Stop as exc:
        warn(exc.message)
        return exc.code
    except paths.StateDirError as exc:
        warn(str(exc))
        return 5
    except ValueError as exc:
        warn(str(exc))
        return 2
    except OSError as exc:
        warn("cannot read or write state: %s" % type(exc).__name__)
        return 5
    except Exception as exc:  # the wrapper's own refusals
        for kind, code in (extra_exits or {}).items():
            if isinstance(exc, kind):
                warn(str(exc))
                return code
        raise


def out_dir(base: Path, create: bool) -> Tuple[int, Path]:
    """The next numbered folder `base/<n>/`; created (with `base`) only when `create` is set."""
    taken = [int(p.name) for p in base.iterdir() if p.name.isdigit()] if base.is_dir() else []
    n = max(taken, default=0) + 1
    if create:
        os.makedirs(str(base), mode=0o755, exist_ok=True)
        while True:
            try:
                os.mkdir(str(base / str(n)), 0o755)
                break
            except FileExistsError:
                n += 1
    return n, base / str(n)
