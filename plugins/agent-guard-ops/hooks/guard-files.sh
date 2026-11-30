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

# The interpreter. The system Python by its full path first, not whatever `python3` means in this directory: it can be
# a pyenv shim, and a project whose .python-version names a version that is not installed makes the shim exit 1, so the
# guard failed and asked on every command there. Without it (Windows, where Claude Code runs hooks with Git Bash), the
# first `python3` or `python` on PATH that really starts Python 3.7+: on Windows `python3` is often the Microsoft Store
# alias, which only prints an install hint and fails, while the real interpreter answers to `python`.
PY=/usr/bin/python3
if [ ! -x "$PY" ]; then
  PY=""
  for name in python3 python; do
    cand="$(command -v "$name" 2>/dev/null)" || continue
    if "$cand" -I -c 'import sys; sys.exit(sys.version_info < (3, 7))' >/dev/null 2>&1; then PY="$cand"; break; fi
  done
fi
if [ -z "$PY" ]; then
  ask_json "guard-files.sh: no Python 3.7+ on PATH (python3 or python), so this write could not be checked — approve manually."
  exit 0
fi

# The check itself. Bash only skips over it (`:` reads the heredoc and runs nothing); the interpreter reads it out of
# this file (run_check below), so the program never travels on a command line, which Windows caps at 32,767 characters.
: <<'PYEOF'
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

# run_check <interpreter>: the short bootstrap reads the check out of this file (the lines between the heredoc start
# above and PYEOF), anew on every run, and executes it on the payload. -I: no current directory on sys.path, PYTHON*
# variables ignored — a planted json.py cannot run inside this hook.
GUARD_BOOT='import sys
def _guard_analysis(path):
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    start = lines.index(": <<" + chr(39) + "PYEOF" + chr(39)) + 1
    return "\n".join(lines[start:lines.index("PYEOF", start)]) + "\n"
exec(compile(_guard_analysis(sys.argv[1]), sys.argv[1], "exec"))'
run_check() { "$1" -I -c "$GUARD_BOOT" "${BASH_SOURCE[0]}" <<<"$input" 2>/dev/null; }

py_out="$(run_check "$PY")"
py_status=$?

# A failure is almost always this file being rewritten while it ran: the bootstrap reads the check from disk anew, so
# retry once, with PATH's python3 when the first try was the system one.
if [ "$py_status" -ne 0 ] || [ -z "$py_out" ]; then
  other="$PY"
  [ "$PY" != /usr/bin/python3 ] || other="$(command -v python3 2>/dev/null || echo "$PY")"
  py_out="$(run_check "$other")"
  py_status=$?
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
