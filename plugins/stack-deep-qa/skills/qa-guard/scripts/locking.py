"""Cross-process exclusive lock on `<path>.lock`.

The lock lives on a sibling file, never on the data file itself, so the data file can be
replaced or appended to while the lock is held. POSIX uses `fcntl.flock`, Windows
`msvcrt.locking`; both are polled so a stuck holder ends in `LockTimeout`, not a hang.
"""
from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path
from typing import Iterator, Optional

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
    import msvcrt

POLL_S = 0.01


class LockTimeout(RuntimeError):
    """The lock was still held by someone else when the timeout ran out."""


def _try_lock(fd: int) -> bool:
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:  # pragma: no cover - Windows
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:  # pragma: no cover - Windows
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def locked(path: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """Hold an exclusive lock on `<path>.lock` for the duration of the block."""
    path = Path(path)
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout_s
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise LockTimeout("could not lock %s within %.1fs" % (lock_path.name, timeout_s))
            time.sleep(POLL_S)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def try_hold(path: Path) -> "Optional[int]":
    """Open `path` (created 0600, not truncated) and take a non-blocking exclusive lock on it for as long as the returned descriptor is open:
    the descriptor, or None when another holder has it. The caller closes it with `release`; the kernel releases it at process exit."""
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    if _try_lock(fd):
        return fd
    os.close(fd)
    return None


def release(fd: int) -> None:
    try:
        _unlock(fd)
    finally:
        os.close(fd)
