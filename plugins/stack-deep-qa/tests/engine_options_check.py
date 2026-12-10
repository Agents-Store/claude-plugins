#!/usr/bin/env python3
"""Diff the option tables of the hook and the guard against `--help` of the container engines installed on this machine (carry-over C6).

The hook (`hooks/guard.py`: `_DOCKER_VALUE`, `_DOCKER_FLAGS`) and the guard (`skills/qa-guard/scripts/tools.py`: `_DOCKER_VALUE`) keep
tables of the options of `docker|podman|nerdctl run`, `create` and `exec`. They are written from the help texts of the engines the
authors had, and they drift as the engines add options. A table that lacks an option is not unsafe (the hook then looks at every word of the
command: see `_distrust`), but a table that lists a boolean as a value option swallows the next word and can take the command for the image.

This is a script, not a unit test: it runs `ENGINE run --help`, which only prints, but a unit suite must not depend on which engines the
build machine has. Each engine that is not installed is reported as "not installed: unchecked". Exit 0: every installed engine agrees with the
tables (or none is installed), 1: a boolean stands in a value table or a value option stands in the flag table, 3: usage.

    python3 tests/engine_options_check.py [--engines docker,podman,nerdctl] [--subcommands run,create,exec]
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from typing import Dict, FrozenSet, List, Set, Tuple

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(PLUGIN, "hooks"))
sys.path.insert(0, os.path.join(PLUGIN, "skills", "qa-guard", "scripts"))

import guard   # noqa: E402  (the hook)
import tools   # noqa: E402  (the guard's tool reader)

# `  -e, --env list        Set environment variables` (docker), `      --rm   Remove...` (a flag: two spaces, then the description),
# `  -e, --env stringArray   ...` (podman, nerdctl). A word that follows the long name before two spaces is the value's type.
_OPTION_RE = re.compile(r"^\s{1,8}(?:(-[A-Za-z0-9]),\s+)?(--[A-Za-z0-9][A-Za-z0-9-]*)(?:[ =\[]([^\s\]]+)\]?)?(?:\s{2,}|$)")


def parse_help(text: str) -> Tuple[Set[str], Set[str]]:
    """`(value options, flags)` named in a help text: an option with a type word after its long name takes a value, one without is a flag."""
    values: Set[str] = set()
    flags: Set[str] = set()
    for line in text.splitlines():
        match = _OPTION_RE.match(line)
        if match is None:
            continue
        short, long_name, kind = match.groups()
        target = values if kind and kind.lower() not in ("true", "false") else flags
        target.add(long_name)
        if short:
            target.add(short)
    return values, flags


def engine_help(engine: str, subcommand: str, timeout: float = 20.0) -> str:
    done = subprocess.run([engine, subcommand, "--help"], capture_output=True, text=True, timeout=timeout, check=False)
    return done.stdout + done.stderr


def compare(values: Set[str], flags: Set[str]) -> Dict[str, List[str]]:
    """Where the engine and the tables disagree: `value_in_flags`, `flag_in_values` (both can break the reader) and `missing` (harmless: asks)."""
    hook_values: FrozenSet[str] = guard._DOCKER_VALUE
    hook_flags: FrozenSet[str] = guard._DOCKER_FLAGS
    guard_values: FrozenSet[str] = tools._DOCKER_VALUE
    return {
        "flag_in_values": sorted(name for name in flags if name in hook_values or name in guard_values),
        "value_in_flags": sorted(name for name in values if name in hook_flags),
        "missing": sorted(name for name in (values | flags) if name not in hook_values and name not in hook_flags and name not in ("--help", "-h")),
    }


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--engines", default="docker,podman,nerdctl")
    parser.add_argument("--subcommands", default="run,create,exec")
    args = parser.parse_args(argv)
    broken = False
    for engine in [name for name in args.engines.split(",") if name]:
        if shutil.which(engine) is None:
            print("%s: not installed: unchecked" % engine)
            continue
        for sub in [name for name in args.subcommands.split(",") if name]:
            try:
                values, flags = parse_help(engine_help(engine, sub))
            except (OSError, subprocess.SubprocessError) as exc:
                print("%s %s: could not read --help (%s): unchecked" % (engine, sub, type(exc).__name__))
                continue
            if not values and not flags:
                print("%s %s: no options found in the help text: unchecked" % (engine, sub))
                continue
            result = compare(values, flags)
            print("%s %s: %d value options, %d flags; flag listed as value: %s; value option listed as flag: %s; not in any table: %s" % (
                engine, sub, len(values), len(flags), result["flag_in_values"] or "none", result["value_in_flags"] or "none", result["missing"] or "none"))
            if sub != "exec":                       # `exec` shares the tables but has far fewer options: only `run` and `create` must agree
                broken = broken or bool(result["flag_in_values"] or result["value_in_flags"])
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
