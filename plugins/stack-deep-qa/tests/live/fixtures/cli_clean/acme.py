#!/usr/bin/env python3
# PYTHON_ARGCOMPLETE_OK
"""A small demo command line for the live checks of stack-deep-qa: the CLEAN member of the pair (Python argparse with argcomplete).

`acme greet NAME`, `acme echo TEXT`, `acme config get KEY`, `acme config set KEY VALUE`, `acme wait [--seconds N]`, `acme export [--format plain|csv]`, `acme parse FILE`.
Every command answers a bad argument with a usage line and exit 2, never a trace. Demo data only.
"""
import argparse
import sys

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
    p.add_argument("--seconds", type=float, default=0.1, help="how long to wait (default 0.1)")
    p = sub.add_parser("export", help="print the settings")
    p.add_argument("--format", choices=("plain", "csv"), default="plain", help="output format")
    p = sub.add_parser("parse", help="read a number from a file")
    p.add_argument("file", help="a file that holds one number")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    argcomplete.autocomplete(parser)
    args = parser.parse_args(argv)
    if args.command == "greet":
        if not args.name.strip():
            parser.error("the name is empty")
        text = "Hello, %s!" % args.name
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
        time.sleep(max(0.0, min(args.seconds, 5.0)))
        print("done")
    elif args.command == "export":
        rows = sorted(SETTINGS.items())
        print("\n".join(("%s,%s" if args.format == "csv" else "%s=%s") % row for row in rows))
    elif args.command == "parse":
        try:
            with open(args.file, "r", encoding="utf-8") as handle:
                print(int(handle.read().strip()))
        except (OSError, ValueError) as exc:
            parser.error("cannot read a number from %s: %s" % (args.file, exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
