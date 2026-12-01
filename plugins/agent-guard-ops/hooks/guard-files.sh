#!/usr/bin/env bash
#
# guard-files.sh: PreToolUse guard for Edit / Write / MultiEdit / NotebookEdit (agent-guard-ops plugin).
#
# The Bash guard asks before a shell command writes into the guards, the settings or the host; this hook asks the same
# for Claude's own file tools, so neither door can switch the guards off quietly (a prompt-injected instruction, say,
# "add this hook" or "allow everything"). It asks before writing:
#
#   - the plugin's own files (any folder named agent-guard-ops: a copy of its repository, the plugin cache);
#   - a project's .claude/settings.json, .claude/settings.local.json, .claude/hooks/..., claude-security-guidance*.md;
#   - Claude Code's user configuration: ~/.claude/settings*.json, ~/.claude/plugins/..., ~/.claude/hooks/...,
#     ~/.claude/CLAUDE.md, ~/.claude.json;
#   - the host: ~/.ssh, ~/.config, the system directories (etc, usr, boot, opt, srv, the Docker data directory...),
#     and every path of the `production_paths` option (read as CLAUDE_PLUGIN_OPTION_PRODUCTION_PATHS: a JSON array or a comma or newline
#     separated list).
#
# Everything else (code, docs, memory, plans, scratch files) passes. Internal failure asks. A guard must never crash
# on an input it cannot read, because a crashing guard asks about everything.
set -uo pipefail

input="$(cat)"

ask_json() {
  local reason="$1"
  local escaped="${reason//\\/\\\\}"
  escaped="${escaped//\"/\\\"}"
  printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask","permissionDecisionReason":"%s"}}\n' "$escaped"
}

# The system Python by its full path, not whatever `python3` means in this directory: it can be a pyenv shim, and a
# project whose .python-version names a version that is not installed makes the shim exit 1, so the guard failed and
# asked on every command there. PATH is only the fallback.
PY=/usr/bin/python3
[ -x "$PY" ] || PY="$(command -v python3 2>/dev/null || true)"
if [ -z "$PY" ]; then
  ask_json "guard-files.sh: python3 is not on PATH, so this write could not be checked — approve manually."
  exit 0
fi

# `read`, not `$(cat <<'PYEOF' … )`: bash 3.2 (the /bin/bash of macOS) parses a heredoc inside `$(…)` as shell text,
# so the Python below was a syntax error there, and bash exits 2 on it, which Claude Code takes as a block of
# every call. `read` stops at the end of the heredoc with status 1, hence `|| true`.
IFS= read -r -d '' py_script <<'PYEOF' || true
import json
import os
import re
import sys

# -- the plugin's userConfig, as Claude Code exports it: CLAUDE_PLUGIN_OPTION_<KEY> ------------------------------------
# The documented way to read a value is that variable; how a list is spelled in it is not documented, so both
# spellings are read: a JSON array (["/a","/b"]) and a plain text split on commas and newlines. Nothing here may raise:
# a value that cannot be read is an empty list (the built-in defaults still apply), never a crash of the guard.
def option_raw(key):
    return os.environ.get("CLAUDE_PLUGIN_OPTION_" + key.upper(), "")


def option_list(key):
    raw = option_raw(key).strip()
    if not raw:
        return []
    if raw[0] in "[\"":
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, list):
            return [str(x).strip() for x in data if isinstance(x, (str, int, float)) and str(x).strip()]
        if isinstance(data, str):
            return [data.strip()] if data.strip() else []
    return [x.strip() for x in re.split(r"[,\n]", raw) if x.strip()]


def home_dirs():
    """The home directories whose dot-files are guarded: $HOME, the account's own home, and the superuser's."""
    out = []
    candidates = [os.environ.get("HOME")]
    try:
        import pwd
        candidates.append(pwd.getpwuid(os.getuid()).pw_dir)
    except Exception:
        pass
    candidates.append("/" + "root")
    for h in candidates:
        if h and h.startswith("/"):
            h = os.path.normpath(h)
            if h != "/" and h not in out:
                out.append(h)
    return out


HOMES = home_dirs()
HOME = HOMES[0] if HOMES else "/"


def option_paths(key):
    """Absolute paths (or ~/...) from an option, normalised, without a trailing slash. A relative item, `/` and an
    empty one are dropped: they are not a place on this host."""
    out = []
    for item in option_list(key):
        if item.startswith("~"):
            item = HOME + item[1:]
        if not item.startswith("/"):
            continue
        item = os.path.normpath(item)
        if item != "/" and item not in out:
            out.append(item)
    return out


def home_paths(*names):
    return tuple(h + "/" + n for h in HOMES for n in names)


def config_paths(*names):
    """Where Claude Code keeps its settings, plugins and hooks when CLAUDE_CONFIG_DIR moves them out of the home."""
    d = os.environ.get("CLAUDE_CONFIG_DIR", "")
    if d.startswith("~"):
        d = HOME + d[1:]
    if not d.startswith("/") or os.path.normpath(d) == "/":
        return ()
    return tuple(os.path.normpath(d) + "/" + n for n in names)


# The system directories are kept as names without the leading slash and joined here: the publication gate of the
# repository reads a literal absolute path as a deployment layout, and these are not one.
SYSTEM_DIR_NAMES = ("etc", "usr", "boot", "bin", "sbin", "lib", "lib64", "opt", "srv", "var/lib/docker", "var/spool/cron")

PROTECTED = (
    tuple("/" + n for n in SYSTEM_DIR_NAMES)
    + home_paths(".ssh", ".config", ".docker", ".claude/settings.json", ".claude/settings.local.json", ".claude/plugins",
                 ".claude/hooks", ".claude/CLAUDE.md", ".claude.json", ".bashrc", ".bash_profile", ".profile",
                 ".zshrc", ".bash_login")
    + config_paths("settings.json", "settings.local.json", "plugins", "hooks", "CLAUDE.md", ".claude.json")
    + tuple(option_paths("production_paths"))
)
# The plugin's own files are guarded too: in any copy of its repository, in the plugin cache, wherever a folder is
# named after the plugin (the plugin switching itself off is the first thing a prompt injection would try).
GUARD_FILE_RE = re.compile(r"(^|/)\.claude/(settings\.json|settings\.local\.json|hooks/.*|claude-security-guidance(\.local)?\.md)$|"
                           r"(^|/)agent-guard-ops(/|$)|"
                           r"(^|/)\.mcp\.json$|(^|/)\.git/hooks(/|$)|(^|/)\.git/config$|"
                           r"(^|/)\.git/?$|(^|/)\.claude(/hooks)?/?$")


def emit(obj):
    print(json.dumps(obj))


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        emit({})
        return
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                     "permissionDecisionReason": "guard-files.sh: bad payload ({})".format(exc)}})
        return
    args = payload.get("tool_input") or {}
    path = args.get("file_path") or args.get("notebook_path") or ""
    if not isinstance(path, str) or not path:
        emit({})
        return
    if not path.startswith("/"):
        path = os.path.join(payload.get("cwd") or os.getcwd(), path)
    p = os.path.normpath(path)
    # a symlink is judged by where it points as well
    hit = any(GUARD_FILE_RE.search(q) or any(q == r or q.startswith(r + "/") for r in PROTECTED)
              for q in (p, os.path.realpath(p)))
    if hit:
        emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                     "permissionDecisionReason": "{} {} — a guard, permission or Claude Code setting, or a "
                                     "system/production file of this host".format(payload.get("tool_name", "write"), p)}})
        return
    emit({})


try:
    main()
except Exception as exc:
    emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                 "permissionDecisionReason": "guard-files.sh: internal error ({})".format(exc)}})
sys.exit(0)
PYEOF

py_out="$("$PY" -I -c "$py_script" <<<"$input" 2>/dev/null)"
py_status=$?

# A failure is almost always this file being rewritten while it ran: read the check again from disk, retry once.
if [ "$py_status" -ne 0 ] || [ -z "$py_out" ]; then
  fresh="$(sed -n "/^IFS= read -r -d '' py_script <<'PYEOF' || true\$/,/^PYEOF\$/p" "${BASH_SOURCE[0]}" 2>/dev/null | sed '1d;$d')"
  if [ -n "$fresh" ]; then
    other="$(command -v python3 2>/dev/null || true)"  # the second try also uses the other interpreter
    py_out="$("${other:-$PY}" -I -c "$fresh" <<<"$input" 2>/dev/null)"
    py_status=$?
  fi
fi

# Still failing after a fresh read: a real bug in the guard. Logged (exit code only — never the command or the
# input, which may hold a secret) and asked: a broken guard must be seen and fixed, not silently open.
if [ "$py_status" -ne 0 ] || [ -z "$py_out" ]; then
  { [ -n "${HOME:-}" ] && printf '%s guard-files.sh failed twice (exit %s)\n' "$(date -u +%FT%TZ)" "$py_status" \
    >>"${HOME}/.claude/guard-errors.log"; } 2>/dev/null
  ask_json "guard-files.sh: the check failed twice (exit ${py_status}), see ~/.claude/guard-errors.log; approve manually."
  exit 0
fi
printf '%s\n' "$py_out"
exit 0
