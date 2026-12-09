#!/usr/bin/env python3
"""social-ops guard: nothing is published without a person.

PreToolUse hook for Bash and for the tools of this plugin's `postiz` MCP server. Reads the hook JSON on stdin,
prints the decision JSON on stdout, always exits 0.

- `social.py schedule … --yes` (or any prefix of --yes) asks the person; when the command is one plain call the
  question names the brand, the week file, the number of posts and the approval code (social.py sends only when the
  code still matches the texts the dry run showed), otherwise it shows the whole command. `social.py channels …
  --yes` (it moves the brand boundary) asks the same way. Both are denied when SOCIAL_OPS_HEADLESS=1, the scheduled
  runs, where nobody is there to answer.
- In such a run a command that touches the Postiz key, the toolkit or the SOCIAL_OPS_HEADLESS flag is denied; with
  a person, a direct use of the toolkit asks. The Postiz client refuses writes in such a run by itself as well.
- Outside social.py, a command that names the Postiz key is denied, one that writes to the Postiz API (curl or wget
  with a body, a form or a write method, httpie with a write method) is denied, and any other one that names Postiz
  (its address, its API paths) asks with the whole command shown; in a run without a person it is denied. Auto mode
  sends everyday commands to a classifier, not to the person, so "asks" is what puts the person back in the loop.
  This is a seatbelt: a script file that reads the key itself is not seen here.
- Of the Postiz MCP tools only the reading ones pass; every other tool, including ones a later Postiz adds, is denied.
- Input that cannot be read asks.
"""
import json
import os
import re
import shlex
import sys
from urllib.parse import urlparse

MCP_PREFIX = "mcp__plugin_social-ops_postiz__"
READ_TOOLS = {
    "integrationList",
    "groupList",
    "postsListTool",
    "integrationAnalyticsTool",
    "postAnalyticsTool",
    "mediaListTool",
    "mediaStatusTool",
    "integrationSchema",
}

WRITE_MARKERS = [
    r"(?:^|\s)(?:-X|--request)\s*['\"]?(?:POST|PUT|PATCH|DELETE)\b",
    r"(?:^|\s)--data(?:-\w+)?\b",
    r"(?:^|\s)-d(?:\s|['\"@])",
    r"(?:^|\s)-F(?:\s|['\"])",
    r"(?:^|\s)--form(?:-string)?\b",
    r"(?:^|\s)(?:-T|--upload-file)\b",
    r"(?:^|\s)--(?:post-data|post-file|body-data|body-file|method|json)\b",
    r"(?:^|\s)(?:POST|PUT|PATCH|DELETE)(?:\s|$)",   # httpie: http POST <url>
]
KEY = re.compile(r"POSTIZ_API_KEY")


def answer(kind, reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": kind,
                                   "permissionDecisionReason": reason}}


def headless(environ):
    return environ.get("SOCIAL_OPS_HEADLESS", "") not in ("", "0", "false", "no")


YES = r"(?<![\w-])--y(?:e(?:s)?)?(?![\w-])"   # --yes and every prefix of it
COMPOUND = re.compile(r"[;&|`\n]|\$\(|<\(|>\(")
TOOLKIT = re.compile(r"socialkit|PostizClient|create_post")
HEADLESS_ONLY = re.compile(r"SOCIAL_OPS_HEADLESS|POSTIZ_API_KEY")
MAX_SHOWN = 600


def mentions_postiz(command, environ):
    if re.search(r"POSTIZ_URL|/api/public/v1|/api/mcp\b", command):
        return True
    host = urlparse(environ.get("POSTIZ_URL", "")).hostname
    return bool(host) and host in command


PYTHONS = {"python3", "python"}
PLUGIN_SCRIPT = "${CLAUDE_PLUGIN_ROOT}/scripts/social.py"
OWN_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "social.py")
EXPANDS = set("$`*?[{~")
READ_ONLY = {"init", "doctor", "health", "channels", "schedule"}  # without --yes


def unquoted(command):
    """The command as the shell would split it, joined back: quotes and backslashes no longer hide a word."""
    try:
        return " ".join(shlex.split(command))
    except ValueError:
        return command


def plain_call(command):
    """The arguments after social.py when the command is exactly `python3 <this plugin's social.py> <args>`: one
    statement, the plain interpreter, this plugin's own script, no backslash and no argument the shell would expand.
    None otherwise."""
    if COMPOUND.search(command) or "\\" in command:
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if len(argv) < 3 or argv[0] not in PYTHONS or argv[1] not in (PLUGIN_SCRIPT, OWN_SCRIPT):
        return None
    if any(EXPANDS & set(token) for token in argv[2:]):
        return None
    return argv[2:]


def reading(rest):
    """A plain call that only reads or dry-runs: init, doctor, health, channels or schedule, without --yes."""
    if rest is None:
        return False
    if rest[:1] == ["--dir"]:
        rest = rest[2:]
    return bool(rest) and rest[0] in READ_ONLY and not any(t.startswith("--y") for t in rest)


def plain_week(rest):
    """(week file, approval code) of `schedule <week> --yes --expect <code>` in any order, else None."""
    if not rest or rest[0] != "schedule" or len(rest) != 5 or rest.count("--yes") != 1 or rest.count("--expect") != 1:
        return None
    i = rest.index("--expect")
    code = rest[i + 1] if i + 1 < len(rest) else ""
    week = [t for j, t in enumerate(rest[1:], 1) if t != "--yes" and j not in (i, i + 1)]
    if not re.fullmatch(r"[0-9a-f]{12}", code) or len(week) != 1 or week[0].startswith("-"):
        return None
    return week[0], code


def week_summary(week, cwd):
    """'brand putlive, 3 posts' from the week file, or a warning when it cannot be read."""
    try:
        path = week if os.path.isabs(week) else os.path.join(cwd or os.getcwd(), week)
        if os.path.getsize(path) > 2_000_000:
            raise ValueError("too large")
        with open(path) as fh:
            data = json.load(fh)
        pending = [i for i in data.get("items", []) if i.get("status", "draft") not in ("scheduled", "rejected")]
        return f"brand {data.get('brand')!s}, {len(pending)} posts"
    except Exception:
        return "the week file could not be read: check it before you approve"


def plain_customer(rest):
    if not rest or rest[0] != "channels" or len(rest) != 4 or rest.count("--customer") != 1 \
            or rest.count("--yes") != 1:
        return None
    i = rest.index("--customer")
    customer = rest[i + 1] if i + 1 < len(rest) else ""
    return customer if customer and not customer.startswith("-") else None


def shown(command):
    return command if len(command) <= MAX_SHOWN else command[:MAX_SHOWN] + " …"


def check_social(command, texts, environ, cwd=None):
    """Any command that mentions social.py. Fails closed: only a verified plain call of a reading subcommand passes."""
    rest = plain_call(command)
    publish = any(re.search(r"\bschedule\b", t) and re.search(YES, t) for t in texts)
    boundary = any(re.search(r"\bchannels\b", t) and re.search(YES, t) for t in texts)
    if not publish and not boundary and reading(rest):
        return {}
    what = "scheduling posts" if publish else "changing the brand's channels" if boundary else \
        "a social.py call that is not one plain call of this plugin's script"
    if headless(environ):
        return answer("deny", f"social-ops: {what} needs a person, and this is a run without one "
                              "(SOCIAL_OPS_HEADLESS=1). Use plain reading calls of social.py only.")
    plain = plain_week(rest) if publish else None
    if plain:
        week, code = plain
        return answer("ask", f"social-ops: schedule {week} in Postiz ({week_summary(week, cwd)}, approval code "
                             f"{code})? Only the texts of the dry run that printed this code are sent; they will be "
                             "published at their dates.")
    customer = plain_customer(rest) if boundary and not publish else None
    if customer:
        return answer("ask", f"social-ops: write the Postiz channels of the group {customer} into this "
                             "brand's channels.json? Posts may go only to the channels listed there.")
    return answer("ask", f"social-ops: this is {what}. Read all of it before you approve: {shown(command)}")


def check_bash(command, environ, cwd=None):
    texts = [command, unquoted(command)]
    names_key = any(KEY.search(t) for t in texts)
    postiz = names_key or any(mentions_postiz(t, environ) for t in texts)
    # The denies come first: mentioning social.py must never weaken them.
    if postiz and any(re.search(p, t) for p in WRITE_MARKERS for t in texts):
        return answer("deny", "social-ops: writes to Postiz go only through `social.py schedule <week file>`, "
                              "which checks the brand's channels and asks a person.")
    if names_key:
        return answer("deny", "social-ops: the Postiz key is used by social.py only; a command that names it could "
                              "post past the week file. Check the keys with `social.py doctor`.")
    if headless(environ) and (postiz or any(TOOLKIT.search(t) or HEADLESS_ONLY.search(t) for t in texts)):
        return answer("deny", "social-ops: in a run without a person Postiz, its key, the toolkit and the "
                              "SOCIAL_OPS_HEADLESS flag are not touched; use the social.py commands.")
    if any("social.py" in t for t in texts):
        return check_social(command, texts, environ, cwd)
    if any(TOOLKIT.search(t) for t in texts):
        return answer("ask", "social-ops: this command uses the Postiz toolkit directly, past the week file and "
                             f"its checks. Read it before you approve: {shown(command)}")
    if postiz:
        return answer("ask", "social-ops: this command talks to Postiz past social.py and its checks. Read it before "
                             f"you approve: {shown(command)}")
    return {}


def check_mcp(tool_name):
    tool = tool_name[len(MCP_PREFIX):]
    if tool in READ_TOOLS:
        return {}
    return answer("deny", f"social-ops: the Postiz tool {tool} can change or publish posts; through this plugin "
                          "Postiz is only read, and posts are scheduled from the week file with a person's yes.")


def decide(payload, environ):
    tool_name = payload.get("tool_name", "")
    tool_input = payload.get("tool_input") or {}
    if tool_name == "Bash":
        return check_bash(str(tool_input.get("command", "")), environ, payload.get("cwd"))
    if tool_name.startswith(MCP_PREFIX):
        return check_mcp(tool_name)
    return {}


def main():
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            raise ValueError("not an object")
        result = decide(payload, os.environ)
    except Exception as err:  # a guard that cannot read its input asks
        result = answer("ask", f"social-ops guard could not read the tool call ({type(err).__name__}); check it.")
    sys.stdout.write(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
