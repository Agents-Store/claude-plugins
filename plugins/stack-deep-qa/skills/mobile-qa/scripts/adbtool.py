"""Every adb command line of the device wrapper: always `adb -s <serial> ...`, and, for what touches the app, the guard's `run`.

`adb_argv` names the serial of `runs/<run>/device.json` first and takes no option of its own, so a command cannot name another
device, another server (`-H`, `-L`) or no device at all. `guarded` wraps the same argv in `qa_guard.py run --target app:<package>
--surface android --class <class>`; the class is the one the guard's own table gives (`tools.required_class`: `observe` for a read
only form, `mutate` for everything else it does not know, `active-scan` for Monkey), so the wrapper and the gate always agree.
Starting the emulator, the tunnels and `adb reverse` are the run's infrastructure and are not wrapped (`device.py`).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from pathlib import Path
from typing import List, Sequence

import common
import tools
from devstate import Device, check_serial

ADB = "adb"


def adb_argv(dev: Device, *args: str) -> List[str]:
    """`adb -s <serial> ARGS`; ValueError for a serial that is not `emulator-<n>`, no argument, or an argument list that starts with an option."""
    check_serial(dev.serial)
    words = [str(a) for a in args]
    if not words or words[0].startswith("-"):
        raise ValueError("adb takes a command after the serial, never an option of its own")
    return [ADB, "-s", dev.serial] + words


def required_class(argv: Sequence[str]) -> str:
    found = tools.required_class(list(argv))
    return found if found is not None else "mutate"


def guarded(root: Path, run_id: str, dev: Device, args: Sequence[str], *, timeout: float) -> List[str]:
    """The guard's command line for one adb command on the run's device, at the class the command needs."""
    argv = adb_argv(dev, *args)
    return common.guarded(Path(root), "app:" + dev.app, required_class(argv), run_id, "android", timeout, argv)
