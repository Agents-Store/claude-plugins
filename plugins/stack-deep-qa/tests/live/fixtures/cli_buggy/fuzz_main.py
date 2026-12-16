"""The smallest `main(argv)` of the buggy command line, for the Hypothesis fuzz check: one command with the seeded crash and no hang. Demo data only."""
import argparse


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="acme")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    p = sub.add_parser("greet")
    p.add_argument("name")
    args = parser.parse_args(argv)
    initial = args.name[0].upper()                      # seeded: an empty name raises IndexError
    print("Hello, %s (%s)!" % (args.name, initial))
    return 0
