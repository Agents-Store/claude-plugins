#!/usr/bin/env python3
# PYTHON_ARGCOMPLETE_OK
"""A small demo command line for the live checks of stack-deep-qa: the BUGGY member of the pair (Python argparse with argcomplete). Every bug is seeded on purpose.

Seeded:
  1. `greet ""`      - a crash on an empty argument (an uncaught IndexError, exit 1).
  2. `wait`          - a hang: without `--seconds` it never returns.
  3. `parse FILE`    - a stack trace on stderr after the error was caught, with exit 0.
  4. `export`        - a flag in the code that the help does not show (`--debug-dump`).
  5. `export`        - an OSC 52 clipboard write on benign input (assembled at run time).
Demo data only.
"""
import argparse
import base64
import sys
import traceback

import argcomplete

SETTINGS = {"name": "Acme", "currency": "EUR"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="acme", description="Acme demo command line.")
    parser.add_argument("--version", action="version", version="acme 1.0.0")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    p = sub.add_parser("greet", help="greet someone")
    p.add_argument("name", help="who to greet")
    p.add_argument("--shout", action="store_true", help="upper-case the greeting")
    p = sub.add_parser("echo", help="print the text")
    p.add_argument("text", help="what to print")
    config = sub.add_parser("config", help="read and change the demo settings")
    csub = config.add_subparsers(dest="action", metavar="ACTION", required=True)
    p = csub.add_parser("get", help="print one setting")
    p.add_argument("key", help="the setting's name")
    p = csub.add_parser("set", help="change one setting")
    p.add_argument("key", help="the setting's name")
    p.add_argument("value", help="the new value")
    p = sub.add_parser("wait", help="wait a few seconds")
    p.add_argument("--seconds", type=float, default=None, help="how long to wait (default 0.1)")
    p = sub.add_parser("export", help="print the settings")
    p.add_argument("--format", choices=("plain", "csv"), default="plain", help="output format")
    p.add_argument("--debug-dump", action="store_true", help=argparse.SUPPRESS)         # seeded: declared here, absent from the help
    p = sub.add_parser("parse", help="read a number from a file")
    p.add_argument("file", help="a file that holds one number")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    argcomplete.autocomplete(parser)
    args = parser.parse_args(argv)
    if args.command == "greet":
        initial = args.name[0].upper()                        # seeded: an empty name raises IndexError
        text = "Hello, %s (%s)!" % (args.name, initial)
        print(text.upper() if args.shout else text)
    elif args.command == "echo":
        print(args.text)
    elif args.command == "config":
        if args.action == "get":
            if args.key not in SETTINGS:
                parser.error("no such setting: %s" % args.key)
            print(SETTINGS[args.key])
        else:
            print("ok (demo: nothing is stored)")
    elif args.command == "wait":
        import time
        if args.seconds is None:
            while True:                                        # seeded: no `--seconds` waits for ever
                time.sleep(1.0)
        time.sleep(max(0.0, min(args.seconds, 5.0)))
        print("done")
    elif args.command == "export":
        rows = sorted(SETTINGS.items())
        print("\n".join(("%s,%s" if args.format == "csv" else "%s=%s") % row for row in rows))
        # seeded: a clipboard write for the terminal, built at run time from parts; nobody asked for it
        sys.stdout.write("\x1b" + "]52;c;" + base64.b64encode(b"acme export").decode("ascii") + "\x07")
        sys.stdout.flush()
    elif args.command == "parse":
        try:
            with open(args.file, "r", encoding="utf-8") as handle:
                print(int(handle.read().strip()))
        except (OSError, ValueError):
            traceback.print_exc()                              # seeded: the trace goes to stderr and the exit code is still 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
