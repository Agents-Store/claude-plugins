#!/usr/bin/env bash
#
# guard-mcp.sh: PreToolUse guard for MCP tools (matcher `mcp__.*`), agent-guard-ops plugin.
#
# Every dangerous operation asks first: `ask`, never a hard deny, so the user can always approve. Only the riskiest
# ones ask (deletion, takeover, data leaving), so that hundreds of everyday calls run without a prompt. Deploys,
# creates and updates go to the auto-mode classifier. This hook asks before:
#
#   Dokploy        calls that delete, stop, expose or take over: ...delete/remove/clean/prune/kill/stop/setup/reset...,
#                  saveEnvironment (replaces the whole env), saveExternalPort, container and volume file writes,
#                  Traefik and server settings, and every write to servers, users, organizations, SSH keys, git
#                  providers, registries, certificates, DNS providers, ports and mounts.
#   GitHub         create_repository that is not private (the code would be public).
#   Directus       action delete.
#   Plane          action delete.
#   Google Drive   share_file (data leaves), trash_file.
#   Cloudflare     names that delete, remove, purge or destroy.
#   Sentry         names that delete or remove (delete_..., remove_...) and submit_feedback_to_sentry_team (text leaves
#                  for Sentry's own team); creates and updates go to the classifier.
#
# Read-only tools of every other server (web search, docs, CMS reads...) are untouched. `{}` is "no decision from
# this hook" (the permission rules and the auto-mode classifier still decide), not an allow. Any internal failure
# asks: a crash must never be a silent allow (exit codes other than 2 let the call through).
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
  ask_json "guard-mcp.sh: python3 is not on PATH, so this MCP call could not be checked — approve manually if you trust it."
  exit 0
fi

# `read`, not `$(cat <<'PYEOF' … )`: bash 3.2 (the /bin/bash of macOS) parses a heredoc inside `$(…)` as shell text,
# so the Python below was a syntax error there, and bash exits 2 on it, which Claude Code takes as a block of
# every call. `read` stops at the end of the heredoc with status 1, hence `|| true`.
IFS= read -r -d '' py_script <<'PYEOF' || true
import hashlib
import json
import os
import re
import sys
import time


def emit(obj):
    print(json.dumps(obj))


def ask(reason):
    emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                 "permissionDecisionReason": reason}})


# --- a prompt the user can read ---------------------------------------------------------------------------------------
# These tools have no `description` the prompt could show, and a text the agent writes between two calls may never reach
# the user. So the call goes back to the agent with the finding, the agent hands the explanation over as the description
# of `echo agent-guard-<id>` (guard-bash.sh keeps it), and the same call then asks, with that explanation in the prompt.
# It goes back twice at most, and after four refusals in a row (a call that changes with every try) the prompt comes too,
# explained or not.
PROMPTING_MODES = ("default", "acceptEdits", "plan", "auto")
EXPLAIN_TRIES = 2
EXPLAIN_ROW = 4
EXPLAIN_HOW = (
    " The user will be asked about this call, so make it readable first. Run the Bash command `echo agent-guard-{}` with "
    "a `description` of four short lines in the language the user writes in: 1. what will be done, with this risk and any "
    "other one in it; 2. where: which system, production or a test; 3. why the task needs it now; 4. whether it can be "
    "undone, and how. Plain words for somebody who does not read code: no flags, no paths, no names of programs. Then "
    "make the same call again: the user reads those lines in the prompt. If the task does not need this step, leave it "
    "out; do not do the same thing another way (a script, a shell command, another tool).")


def note_file(folder, *parts):
    """The file that notes what the agent was told: a hash, so it holds no word of the command."""
    return os.path.join(folder, hashlib.sha256("\0".join(parts).encode("utf-8", "replace")).hexdigest())


def told_count(path, seconds):
    """How often the agent was told (the size of the note); 0 without a note, or when it is older than that."""
    try:
        st = os.stat(path)
    except OSError:
        return 0
    return st.st_size if time.time() - st.st_mtime < seconds else 0


def forget(path):
    """Removes a note; a call that ran at the same time may have been faster."""
    try:
        os.remove(path)
    except OSError:
        pass


def ask_user(reason, payload, key, what):
    """An ask that a person answers; `key` tells one question from another, `what` is what the call would do in its own
    words, shown under the explanation; a long one could hide the risk, so then the finding stands there. The plain ask where nobody is asked and where nothing can be noted (no session, no data folder)."""
    folder, session = os.environ.get("CLAUDE_PLUGIN_DATA", ""), str(payload.get("session_id") or "")
    if not folder.startswith("/") or not session or payload.get("permission_mode") not in PROMPTING_MODES:
        ask(reason)
        return
    folder = os.path.join(folder, "told")
    note, row = note_file(folder, session, key), note_file(folder, session)
    name = os.path.basename(note)[:16]
    text = os.path.join(folder, name + ".txt")
    told, in_a_row, explained = told_count(note, 86400), told_count(row, 600), ""
    if told_count(text, 86400):
        try:
            with open(text, encoding="utf-8") as fh:
                explained = fh.read()
        except OSError:
            pass  # a call that ran at the same time has used it
    if not explained and told < EXPLAIN_TRIES and in_a_row < EXPLAIN_ROW:
        try:
            os.makedirs(folder, exist_ok=True)
            for path, count in ((note, told), (row, in_a_row)):
                with open(path, "w") as fh:
                    fh.write("." * (count + 1))  # the size is the count
        except OSError:
            ask(reason)
            return
        emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                     "permissionDecisionReason": reason + EXPLAIN_HOW.format(name)}})
        return
    if explained:
        # the agent's words, marked as such, then what this hook has seen
        what = "".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in what)
        reason = "🤖 {}\n⚠ {}".format(explained, what if len(what) <= 300 else reason)
    for path in (note, row, text):
        forget(path)
    ask(reason)


def camel_prefix(name, prefixes):
    """True when `name` is one of `prefixes`, or starts with one followed by an upper-case letter (camelCase):
    `allByCompose` starts with `all`, `isolatedDeployment` does not start with `is`."""
    for p in prefixes:
        if name == p:
            return True
        if name.startswith(p) and len(name) > len(p) and name[len(p)].isupper():
            return True
    return False


# Dokploy tool = <router>-<action>. The same verdicts as the Bash guard's dokploy_dangerous() (a curl to a Dokploy API).
DOKPLOY_READ_PREFIXES = ("one", "all", "get", "read", "list", "search", "by", "validate", "check", "have", "is", "can",
                         "load", "inspect", "count", "preview", "test")
DOKPLOY_READ_ACTIONS = ("health", "publicIp", "queueList", "membersByRole", "templates", "withSSHKey", "homeStats",
                        "onboardingStatus", "session", "analyzeLogs", "suggest", "status", "serverStatus",
                        "buildServers", "networksToSync", "security", "githubProviders", "gitlabProviders",
                        "giteaProviders", "bitbucketProviders")
DOKPLOY_READ_ROUTERS = ("overview",)
DOKPLOY_DANGER_RE = re.compile(r"(delete|remove|clean|prune|kill|drop|setup|reset|deactivate|disconnect|revoke|stop)", re.I)
DOKPLOY_DANGER_ACTIONS = ("saveEnvironment", "saveExternalPort", "writeContainerFile", "uploadFileToContainer",
                          "writeVolumeFile", "updateTraefikConfig", "updateMiddlewareTraefikConfig",
                          "updateWebServerTraefikConfig", "updateTraefikFile", "writeTraefikEnv", "updateTraefikPorts",
                          "toggleDashboard", "updateServer", "updateServerIp", "saveSSHPrivateKey", "changePassword",
                          "stop")
DOKPLOY_DANGER_ROUTERS = ("server", "settings", "user", "organization", "sshKey", "customRole", "sso", "scim",
                          "licenseKey", "stripe", "admin", "cluster", "swarm", "certificates", "gitProvider", "github",
                          "gitlab", "gitea", "bitbucket", "registry", "vaultProvider", "dnsProvider", "forwardAuth",
                          "port", "mounts")


def dokploy(tool, args):
    router, _, action = tool.partition("-")
    if router in DOKPLOY_READ_ROUTERS or action in DOKPLOY_READ_ACTIONS or camel_prefix(action, DOKPLOY_READ_PREFIXES):
        return None
    if not (DOKPLOY_DANGER_RE.search(action) or action in DOKPLOY_DANGER_ACTIONS or router in DOKPLOY_DANGER_ROUTERS):
        return None  # a deploy, a create, an update of an app: the auto-mode classifier judges it
    hint = {
        "saveEnvironment": "it replaces the whole env block",
        "setup": "it installs and reconfigures a server, which can take over a host that other projects share",
        "saveExternalPort": "it opens a database port to the internet",
    }.get(action, "it deletes, exposes or takes over infrastructure")
    return "Dokploy {} — {}".format(tool, hint)


# GitHub: merges, pushes and file writes are everyday work (the classifier and deploy-verify.md judge deploys).
# What this guard stops is code becoming public (and, below, the plugin's own files being changed).
# The guard guards itself: a write into the plugin's folder in the marketplace repository it is published from, and
# every merge in that repository (whether a pull request touches the plugin cannot be told without the network).
MARKETPLACE_REPO = ("agents-store", "claude-plugins")
SELF_PATH_RE = re.compile(r"(^|/)agent-guard-ops(/|$)")
SELF_WRITE_TOOLS = ("create_or_update_file", "push_files", "delete_file")


def written_paths(args):
    paths = []
    if isinstance(args.get("path"), str):
        paths.append(args["path"])
    files = args.get("files")
    if isinstance(files, list):
        paths.extend(f["path"] for f in files if isinstance(f, dict) and isinstance(f.get("path"), str))
    return paths


def github(tool, args):
    if tool == "create_repository" and args.get("private") is not True:
        return "GitHub create_repository {} without private: true — the code would be public".format(args.get("name", "?"))
    owner, repo = str(args.get("owner", "")).lower(), str(args.get("repo", "")).lower()
    if (owner, repo) == MARKETPLACE_REPO:
        if tool == "merge_pull_request":
            return "GitHub merge_pull_request in the marketplace repository — a merge there can change the guards themselves"
        if tool == "push_files" and not (isinstance(args.get("files"), list) and all(
                isinstance(f, dict) and isinstance(f.get("path"), str) for f in args["files"])):
            return "GitHub push_files in the marketplace repository with a file list that cannot be read — it may write the guards themselves"
        if tool in SELF_WRITE_TOOLS and any(SELF_PATH_RE.search(p) for p in written_paths(args)):
            return "GitHub {} writes a file of the guards themselves in the marketplace repository".format(tool)
    return None


def directus(tool, args):
    if str(args.get("action", "")).lower() == "delete":
        return "Directus {} delete removes data or schema of the live site".format(tool)
    return None


def plane(tool, args):
    if str(args.get("action", "")).lower() == "delete":
        return "Plane {} delete removes it for everyone".format(tool)
    return None


def drive(tool, args):
    if tool == "share_file":
        return "Google Drive share_file gives someone else access to a file (data leaves)"
    if tool == "trash_file":
        return "Google Drive trash_file deletes a file"
    return None


CLOUDFLARE_DANGER = re.compile(r"(delete|remove|purge|destroy)", re.I)


def cloudflare(tool, args):
    if CLOUDFLARE_DANGER.search(tool):
        return "Cloudflare {} deletes DNS records, Workers, buckets or account settings".format(tool)
    return None


# Sentry (its MCP server `sentry mcp`, getsentry/toolkit, and the plugin's remote one) names tools by verb. Only the
# riskiest ask: a deletion, and feedback that sends text to Sentry's own team.
SENTRY_ASK = re.compile(r"^(delete_|remove_|submit_feedback_)")


def sentry(tool, args):
    if SENTRY_ASK.match(tool):
        return "Sentry {} deletes from the organization or sends text to Sentry's team".format(tool)
    return None


def route(server):
    """The checker for an MCP server name (`dokploy`, `plugin_dokploy-dev_dokploy`, `claude_ai_Google_Drive`…)."""
    s = server.lower()
    # By substring, so a server added under another prefix (plugin_x_dokploy, my-trigger) is still checked.
    if "dokploy" in s:
        return dokploy
    if "github" in s:
        return github
    if "directus" in s:
        return directus
    if s == "plane" or s.endswith("_plane") or s.startswith("plane"):
        return plane
    if "google_drive" in s or "google-drive" in s:
        return drive
    if "cloudflare" in s:
        return cloudflare
    if "sentry" in s:
        return sentry
    return None


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        emit({})
        return
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        ask("guard-mcp.sh: hook payload was not valid JSON ({}); approve manually.".format(exc))
        return
    name = payload.get("tool_name")
    if not isinstance(name, str) or not name.startswith("mcp__"):
        emit({})
        return
    parts = name.split("__", 2)
    if len(parts) != 3:
        ask("guard-mcp.sh: cannot read the MCP tool name {!r}; approve manually.".format(name))
        return
    _, server, tool = parts
    checker = route(server)
    if checker is None:
        emit({})
        return
    args = payload.get("tool_input")
    if not isinstance(args, dict):
        args = {}
    reason = checker(tool, args)
    if reason:
        ask_user(reason + " ({}).".format(name), payload, name + json.dumps(args, sort_keys=True),
                 "{} {}".format(tool, json.dumps(args, ensure_ascii=False)))
    else:
        emit({})


try:
    main()
except Exception as exc:  # never a silent allow
    ask("guard-mcp.sh: internal error ({}); approve manually.".format(exc))
sys.exit(0)
PYEOF

# -I: no current directory on sys.path, PYTHON* variables ignored — a planted json.py cannot run inside this hook.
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
  { [ -n "${HOME:-}" ] && printf '%s guard-mcp.sh failed twice (exit %s)\n' "$(date -u +%FT%TZ)" "$py_status" \
    >>"${HOME}/.claude/guard-errors.log"; } 2>/dev/null
  ask_json "guard-mcp.sh: the check failed twice (exit ${py_status}), see ~/.claude/guard-errors.log; approve manually."
  exit 0
fi

printf '%s\n' "$py_out"
exit 0
