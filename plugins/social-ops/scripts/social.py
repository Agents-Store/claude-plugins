#!/usr/bin/env python3
"""social-ops command line. Publishing is only `schedule <week file> --yes`, which the plugin's guard hook makes
wait for a person.

  social.py init                          create social/ in the current project
  social.py doctor                        keys present, Postiz answers
  social.py channels --customer <slug>    show the brand's channels; --yes writes social/channels.json
  social.py schedule <week file>          dry run: every text and the approval code, sends nothing
  social.py schedule <week file> --yes --expect <code>
                                          schedule exactly what the dry run showed
  social.py health                        stuck or failed posts, disconnected channels (exit 1 on a problem)
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from socialkit import boundary, env as envmod, postiz, workspace  # noqa: E402


def client_for(ws: Path) -> postiz.PostizClient:
    url, key = envmod.postiz_settings(ws)
    return postiz.PostizClient(url, key)


def brand_channels(client: postiz.PostizClient, customer: str) -> list:
    return [
        {"id": i["id"], "identifier": i.get("identifier", ""), "name": i.get("name", "")}
        for i in client.integrations()
        if (i.get("customer") or {}).get("name") == customer and not i.get("disabled")
    ]


def write_channels(ws: Path, client: postiz.PostizClient, customer: str) -> list:
    channels = brand_channels(client, customer)
    (Path(ws) / "channels.json").write_text(json.dumps({"brand": customer, "channels": channels}, indent=2) + "\n")
    return channels


def cmd_init(args) -> int:
    root = Path(args.dir).parent if args.dir else Path.cwd()
    print(f"workspace: {workspace.init(root)}")
    return 0


def cmd_doctor(args) -> int:
    ws = workspace.find_workspace(args.dir)
    try:
        client = client_for(ws)
        count = len(client.integrations())
    except (envmod.MissingKey, envmod.UnsafeConfig) as err:
        print(f"FAIL {err}")
        return 1
    except postiz.PostizError as err:
        print(f"FAIL {err}")
        return 1
    print(f"ok   keys present, Postiz answers, {count} channels in the organization")
    print(f"ok   this brand may use {len(boundary.allowed_channels(ws))} channels (channels.json)")
    return 0


def cmd_channels(args) -> int:
    ws = workspace.find_workspace(args.dir)
    client = client_for(ws)
    if args.yes:
        channels = write_channels(ws, client, args.customer)
        print(f"wrote {ws / 'channels.json'}: {len(channels)} channels")
    else:
        channels = brand_channels(client, args.customer)
        print("dry run (pass --yes to write channels.json):")
    for c in channels:
        print(f"  {c['id']}  {c['identifier']}  {c['name']}")
    return 0


def cmd_schedule(args) -> int:
    from socialkit import week
    if args.yes and postiz.headless():
        print("error: scheduling needs a person; this is a run without one (SOCIAL_OPS_HEADLESS)", file=sys.stderr)
        return 1
    path = Path(args.week)
    ws = week.workspace_of(path)  # the week file's own workspace, never another brand's
    named = args.dir or os.environ.get("SOCIAL_DIR")
    if named and Path(named).resolve() != ws.resolve():
        print(f"error: {path} belongs to another workspace than {named}", file=sys.stderr)
        return 1
    if args.yes and not args.expect:
        print("error: --yes needs --expect <approval code> from the dry run the person read", file=sys.stderr)
        return 1
    client = client_for(ws) if args.yes else None  # the dry run sends nothing and needs no keys
    result = week.schedule_week(path, client, boundary.allowed_channels(ws), week.utcnow(), dry_run=not args.yes,
                                brand=boundary.brand(ws), expect=args.expect)
    print(week.describe(result, dry_run=not args.yes))
    return 0 if not result.rejected else 2


def cmd_health(args) -> int:
    from socialkit import health, week
    ws = workspace.find_workspace(args.dir)
    client = client_for(ws)
    problems = health.check(client, boundary.allowed_channels(ws), week.utcnow())
    for p in problems:
        print(f"{p.kind}: {p.detail}")
    if not problems:
        print("ok   no stuck or failed posts, every channel connected")
    return 1 if problems else 0


def week_errors():
    from socialkit import week
    return week.NotApproved, week.NotInDrafts


def main(argv=None) -> int:
    # allow_abbrev=False everywhere: "--ye" must not mean "--yes" (the guard hook matches the full flag)
    parser = argparse.ArgumentParser(prog="social.py", description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", help="the social/ workspace (default: SOCIAL_DIR, then ./social)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", allow_abbrev=False).set_defaults(fn=cmd_init)
    sub.add_parser("doctor", allow_abbrev=False).set_defaults(fn=cmd_doctor)
    p = sub.add_parser("channels", allow_abbrev=False)
    p.add_argument("--customer", required=True, help="the brand's group (customer) name in Postiz")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(fn=cmd_channels)
    p = sub.add_parser("schedule", allow_abbrev=False)
    p.add_argument("week", help="social/drafts/YYYY-Www.json")
    p.add_argument("--yes", action="store_true", help="schedule for real (the guard asks a person)")
    p.add_argument("--expect", help="the approval code the dry run printed")
    p.set_defaults(fn=cmd_schedule)
    sub.add_parser("health", allow_abbrev=False).set_defaults(fn=cmd_health)
    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except (envmod.MissingKey, envmod.UnsafeConfig, postiz.PostizError, postiz.HeadlessRefused,
            boundary.ForeignChannel, *week_errors()) as err:
        print(f"error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
