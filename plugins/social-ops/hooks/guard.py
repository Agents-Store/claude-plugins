#!/usr/bin/env python3
"""social-ops guard: nothing is published without a person.

PreToolUse hook for Bash and for the tools of this plugin's `postiz` MCP server. Reads the hook JSON on stdin,
prints the decision JSON on stdout, always exits 0.

- `social.py schedule … --yes` asks the person (the reason names the week file); it is denied when
  SOCIAL_OPS_HEADLESS=1, the scheduled runs, where nobody is there to answer.
- A command that writes to the Postiz API any other way (curl or wget with a body, a form or a write method) is
  denied: scheduling goes through the week file and its checks only.
- Of the Postiz MCP tools only the reading ones pass; every other tool, including ones a later Postiz adds, is denied.
- Input that cannot be read asks.
"""
import json
import os
import re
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
    r"(?:^|\s)--(?:post-data|post-file|body-data|body-file|method)\b",
]


def answer(kind, reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": kind,
                                   "permissionDecisionReason": reason}}


def headless(environ):
    return environ.get("SOCIAL_OPS_HEADLESS", "") not in ("", "0", "false", "no")


def mentions_postiz(command, environ):
    if re.search(r"POSTIZ_URL|/api/public/v1|/api/mcp\b", command):
        return True
    host = urlparse(environ.get("POSTIZ_URL", "")).hostname
    return bool(host) and host in command


def check_bash(command, environ):
    if "social.py" in command and re.search(r"\bschedule\b", command) \
            and re.search(r"(?<![\w-])--yes(?![\w-])", command):
        found = re.search(r"\bschedule\s+['\"]?([^\s'\"]+)", command)
        week = found.group(1) if found else "the week file"
        if headless(environ):
            return answer("deny", f"social-ops: scheduling {week} needs a person, and this is a headless run "
                                  "(SOCIAL_OPS_HEADLESS=1). Leave the drafts for the approve skill.")
        return answer("ask", f"social-ops: schedule the approved drafts of {week} in Postiz? They will be "
                             "published at their dates.")
    if mentions_postiz(command, environ) and any(re.search(p, command) for p in WRITE_MARKERS):
        return answer("deny", "social-ops: writes to Postiz go only through `social.py schedule <week file>`, "
                              "which checks the brand's channels and asks a person.")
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
        return check_bash(str(tool_input.get("command", "")), environ)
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
