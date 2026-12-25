#!/usr/bin/env python3
"""PreToolUse hook of stack-deep-qa: the second layer behind `qa_guard.py`.

It denies a scanner that is started outside the guard (`qa_guard.py run ... -- <tool>` is the only
sanctioned way) and asks the human before a change to the QA scope, an approval, a run's ledger, the cached ownership
proof or the rate-limit buckets, a hand-made change to `.deep-qa/mcp-baseline/` (the approved MCP listings: a baseline written by hand would bless a poisoned listing) or to `.deep-qa/snapshots/` (the terminal screens a human accepted), before a `--yes` that installs, downloads or writes into the project, and before a browser driver that is
started outside the guard in a project under test. The mobile developer tools (`adb`, `emulator`, `xcrun`, `maestro`, the mitmproxy family) and an `ssh` with a
tunnel option are asked about in the same place and never denied; writes to `.deep-qa/leases.json` and `.deep-qa/leases/` ask everywhere, and so does
`lease.py create --yes`; so does any command word whose path names the state-home folder of the lease key files (`deep-qa`, then `leases`, or `deep-qa` itself under `state`), for a read as well as a write.
It reads command text only. It is a defence against the agent's own mistakes and against injected
instructions, not a sandbox: a command built at run time (a variable, a script written to disk,
`xargs`, `eval`) is not seen.

Standard library only and no import from the plugin: the hook must keep working when the plugin is
converted for another agent and its scripts move. Its tokenizer is `hook_tokens.py`, loaded by its path from the folder
that holds this file (the converter copies every file under `hooks/`). Every pattern here runs in linear time on
hostile input (no unbounded run before something that can fail), the command text is read by a
tokenizer of its own because `shlex` takes quadratic time on a long word, and a work budget bounds
the nested command strings, container commands and wrapper chains it unpacks. A command text longer than `MAX_COMMAND_CHARS` is not
read at all: the hook asks at once, because a decision that outlasts Claude Code's 10 s timeout counts as no decision. For the same reason
the hook keeps its own clock (`DEADLINE_SECONDS`): a read that is not done in time ends as an `ask`, and an internal error in a judged call asks too. No path function runs
on a word of the command. The hook never exits non-zero and prints either one JSON object or nothing.
"""
from __future__ import annotations

import fnmatch
import importlib.util
import errno
import json
import os.path
import posixpath
import re
import sys
import time
from collections import deque
from typing import Any, Deque, Dict, FrozenSet, List, Optional, Tuple

sys.dont_write_bytecode = True

# The tokenizer lives in `hook_tokens.py`, next to this file (ledger 411). It is loaded by its path and not through `sys.path`, so a
# file of that name elsewhere never takes its place, and nothing outside the plugin is imported. When it cannot be loaded the
# hook allows the call, as it does for any internal error (`main` says so on stderr).
TOKENS_FILE = "hook_tokens.py"


def _load_tokens() -> Any:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), TOKENS_FILE)
    spec = importlib.util.spec_from_file_location("stack_deep_qa_hook_tokens", path)
    if spec is None or spec.loader is None:
        raise ImportError("no loader for " + TOKENS_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


try:
    _tokens: Any = _load_tokens()
    _Syntax, _Fd, _Piped, _Budget = _tokens.Syntax, _tokens.Fd, _tokens.Piped, _tokens.Budget
    _charge, _split, _split_words = _tokens.charge, _tokens.split, _tokens.split_words
    _Deadline, _check_deadline, _DEADLINE = _tokens.Deadline, _tokens.check_deadline, _tokens.DEADLINE
    _FD_RE, _KEYWORDS, _HOLE = _tokens.FD_RE, _tokens.KEYWORDS, _tokens.HOLE
    TOKENS_ERROR: Optional[str] = None
except Exception as _exc:                                      # a missing, damaged or incomplete file: fail open
    _tokens = None
    TOKENS_ERROR = type(_exc).__name__

# With `DEV_TOOLS`, must equal `set(tools.TOOL_MIN_CLASS)` in skills/qa-guard/scripts/tools.py (a test holds it to that).
ATTACK_TOOLS: FrozenSet[str] = frozenset((
    "zap-baseline.py", "zap.sh", "zap", "zap-full-scan.py", "zap-api-scan.py", "nuclei", "schemathesis", "st",
    "cats", "nikto", "wapiti", "ffuf", "gobuster", "feroxbuster", "nmap", "masscan", "garak",
    "sqlmap", "dalfox", "sstimap", "sstimap.py", "commix", "commix.py", "ssrfmap", "ssrfmap.py", "strix",
    "shannon", "k6", "hydra", "msfconsole", "wfuzz", "dirb", "slowhttptest", "siege", "vegeta", "locust", "wrk",
    "conformance"))
# The developer tools of the mobile half. With `ATTACK_TOOLS` they must equal `set(tools.TOOL_MIN_CLASS)` (a test holds them to that). They are
# ordinary work in other projects, so the hook never denies them: it asks about one only where a browser driver is asked about, in a project under test.
DEV_TOOLS: FrozenSet[str] = frozenset(("adb", "emulator", "xcrun", "maestro", "mitmproxy", "mitmdump", "mitmweb",
                                       "inspector", "mcp-inspector", "mcpdo", "mcp-proxy", "tui-test", "tmux", "bats"))
# Must equal `tools.AMBIGUOUS_NAMES`: scanner names that are also ordinary words; text that only mentions one asks nothing.
AMBIGUOUS_NAMES: FrozenSet[str] = frozenset((
    "st", "cats", "zap", "k6", "siege", "locust", "hydra", "shannon", "strix", "wrk", "vegeta", "emulator",
    "inspector", "conformance", "tmux", "bats"))
ZAP_IMAGES: FrozenSet[str] = frozenset(("zaproxy", "zap-stable", "zap-weekly", "zap-bare"))
READ_ONLY: FrozenSet[str] = frozenset(("cat", "head", "tail", "less", "more", "grep", "rg", "wc", "stat", "ls",
                                       "diff", "file", "sha256sum"))
READ_ONLY_GIT: FrozenSet[str] = frozenset(("diff", "log", "show", "status", "blame"))

DENY_MESSAGE = "stack-deep-qa: run {} through qa_guard.py run, so scope, rate limit and ledger apply."
SCOPE_MESSAGE = "stack-deep-qa: this changes the QA scope or an approval; only the human confirms it."
UNREADABLE_MESSAGE = ("stack-deep-qa: could not read this command; confirm it does not run a scanner "
                      "around the guard.")
CONSENT_MESSAGE = ("stack-deep-qa: --yes is the human's consent to install, download or write into the project; "
                   "the human confirms it.")
DRIVER_MESSAGE = "stack-deep-qa: drive the browser through qa_guard.py run, so scope, rate limit and ledger apply."
DEVICE_MESSAGE = ("stack-deep-qa: run adb, xcrun simctl, maestro, the emulator, mitmproxy, the MCP Inspector, mcp-proxy, tui-test, tmux or bats on the app through qa_guard.py run, "
                  "so scope, rate limit and ledger apply.")
TUNNEL_MESSAGE = "stack-deep-qa: this ssh command opens a tunnel or runs a local command; only the human confirms it."
LEASE_KEY_MESSAGE = "stack-deep-qa: this command names the folder of the lease key files; only lease.py handles them, and the human confirms anything else."
TOO_LONG_MESSAGE = "stack-deep-qa: this command is too long to read; confirm it does not run a scanner around the guard."
TOO_COMPLEX_MESSAGE = ("stack-deep-qa: this command was too complex to read in time; confirm it does not run a scanner "
                       "around the guard.")
DEADLINE_SECONDS = 5.0                       # the hook's own wall-clock limit for one decision (Claude Code's timeout is 10 s and counts a timed-out hook as no decision)
MAX_COMMAND_CHARS = 1 << 18                  # 256 KiB: a longer command text asks at once, unread (the hook's own timeout is 10 s)

PAID_MESSAGE = ("stack-deep-qa: this command rents a paid machine or calls a cloud provider's API with a write; only lease.py creates machines, "
                "and the human confirms anything else.")
# script basename -> the subcommands whose `--yes` is the human's consent (the four commands the skills document, and `lease.py forget`: it marks a lease closed without a delete,
# so it edits the record of money; and `mcp_baseline.py accept` of plan 5: it writes the tool-listing baseline that later runs compare against, so it is not an importer;
# and `remote.py secrets` of plan 6: it puts the values of the named variables on a rented machine)
CONSENT: Dict[str, FrozenSet[str]] = {"provision.py": frozenset(("install",)), "static_scan.py": frozenset(("update-db",)), "codify.py": frozenset(("write",)),
                                      "lease.py": frozenset(("create", "forget")), "mcp_baseline.py": frozenset(("accept",)), "remote.py": frozenset(("secrets",))}
_DRIVER_PROGRAM = "playwright-cli"
_DRIVER_PACKAGE_RE = re.compile(r"@playwright/cli(@[^/]*)?", re.IGNORECASE)
_DRIVER_FILE_RE = re.compile(r"playwright-cli\.[cm]?[jt]s", re.IGNORECASE)    # the package's entry file, run as `node .../playwright-cli.js`
# Modules that never execute what they read from standard input (`json.tool` only parses JSON); any other `python -m MODULE` may.
STDIN_SAFE_MODULES: FrozenSet[str] = frozenset(("json.tool",))
_SCRIPT_RUNNERS = frozenset(("node", "nodejs", "bun", "deno", "tsx", "ts-node"))
_INTERPRETER_RE = re.compile(r"python[0-9.]*|pypy[0-9.]*|perl|ruby|php|lua|pwsh|powershell")

# One backslash escape as `$'...'`, `printf`, `printf %b` and `echo -e` read it: `\xH`/`\xHH`, `\uH`..`\uHHHH`, `\UH`..`\UHHHHHHHH`, an octal number, or any other
# single character. The octal forms differ: `printf` and `$'...'` take `\nnn` (1 to 3 digits); `echo -e` takes `\0` and up to 3 more digits; `printf %b` (and
# the `echo` of dash, which has no `-e`) takes both in one text, `\0nnn` and `\nnn`. Each match consumes at least two characters.
_ESCAPE_HEAD = r"\\(?:x(?P<x>[0-9a-fA-F]{1,2})|u(?P<u>[0-9a-fA-F]{1,4})|U(?P<U>[0-9a-fA-F]{1,8})|(?P<o>%s)|(?P<c>.))"
_ESCAPE_RES = {
    "echo": re.compile(_ESCAPE_HEAD % "0[0-7]{0,3}", re.DOTALL),
    "printf": re.compile(_ESCAPE_HEAD % "[0-7]{1,3}", re.DOTALL),
    "b": re.compile(_ESCAPE_HEAD % "0[0-7]{0,3}|[1-7][0-7]{0,2}", re.DOTALL),
}
_ESCAPE_CHARS = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\",
                 "'": "'", '"': '"', "?": "?"}


def _decode_escapes(text: str, style: str) -> str:
    """`text` with its backslash escapes decoded the way a shell would (`style`: `echo` for `echo -e`, `printf` for `printf` and `$'...'`, `b` for
    `printf %b`): a character that has no escape stays as typed, a decoded NUL or a code above U+10FFFF becomes a space, and everything else is the
    character the shell would produce, so that a typed `\\n`, `\\x0a`, `\\012`, `\\u0a` or `\\073` is a break and `\\nuclei` is a newline and `uclei`. The caller
    scans the typed text as well: a decoder never replaces what was written. Linear: every match consumes at least two characters."""
    if "\\" not in text:
        return text

    def one(match: "re.Match[str]") -> str:
        kind, value = match.lastgroup, match.group(match.lastgroup)       # type: ignore[arg-type]
        if kind == "c":
            return _ESCAPE_CHARS.get(value, match.group(0))
        code = int(value, 8 if kind == "o" else 16)
        return " " if code == 0 or code > 0x10FFFF else chr(code)
    return _ESCAPE_RES[style].sub(one, text)


def _text_variants(text: str) -> Tuple[str, ...]:
    """The text as typed, then as `echo -e`, `printf` and `printf %b` decode it; a view that equals an earlier one is dropped (the text has no
    backslash, or the styles agree on it), so it is scanned once."""
    if "\\" not in text:
        return (text,)
    views = [text]
    for style in ("echo", "printf", "b"):
        view = _decode_escapes(text, style)
        if view not in views:
            views.append(view)
    return tuple(views)


_MAX_UNWRAP = 32
_STATE_DIR = ".deep-qa"
_SHELLS = frozenset(("bash", "sh", "zsh", "dash", "ksh", "csh", "fish", "pwsh", "powershell", "cmd", "mksh", "tcsh", "ash", "yash", "rbash"))
_SHELL_VALUE = frozenset(("-o", "+o", "-O", "+O", "--rcfile", "--init-file"))

# wrapper -> (options that take a value, number of positional words to skip before the command);
# the same table as `tools._WRAPPERS`, kept in step by the parity test.
_WRAPPERS: Dict[str, Tuple[FrozenSet[str], int]] = {
    "env": (frozenset(("-u", "--unset", "-C", "--chdir")), 0),
    "sudo": (frozenset(("-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t", "-T", "-D", "-R", "--user", "--group",
                        "--close-from", "--host", "--prompt", "--other-user", "--role", "--type",
                        "--command-timeout", "--chdir", "--chroot")), 0),
    "doas": (frozenset(("-u", "-C")), 0),
    "nice": (frozenset(("-n", "--adjustment")), 0),
    "nohup": (frozenset(), 0),
    "timeout": (frozenset(("-k", "--kill-after", "-s", "--signal")), 1),
    "time": (frozenset(("-f", "--format", "-o", "--output")), 0),
    "stdbuf": (frozenset(("-i", "-o", "-e", "--input", "--output", "--error")), 0),
    "ionice": (frozenset(("-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid")), 0),
    "exec": (frozenset(("-a",)), 0),
    "command": (frozenset(), 0),
    "setsid": (frozenset(), 0),
    "xargs": (frozenset(("-a", "--arg-file", "-d", "--delimiter", "-E", "-I", "-L", "-n", "--max-args", "-P",
                         "--max-procs", "-s", "--max-chars", "--process-slot-var")), 0),
    "flock": (frozenset(("-w", "--timeout", "--wait", "-E", "--conflict-exit-code")), 1),
    "watch": (frozenset(("-n", "--interval")), 0),
    "busybox": (frozenset(), 0),
    "strace": (frozenset(("-o", "-e", "-p", "-s", "-u", "-E", "-a", "-b", "-I", "-O", "-P", "-S", "-X")), 0),
    "chroot": (frozenset(("--userspec", "--groups")), 1),
    # launchers (security review H1): each runs the command that follows its own options and positional words
    "taskset": (frozenset(), 1),
    "chrt": (frozenset(("-T", "-P", "-D", "--sched-runtime", "--sched-period", "--sched-deadline")), 1),
    "numactl": (frozenset(("-C", "--physcpubind", "-N", "--cpunodebind", "-m", "--membind", "-i", "--interleave",
                           "-p", "--preferred", "-w", "--weighted-interleave", "-S", "--shm", "-s", "--shmmap")), 0),
    "unbuffer": (frozenset(), 0),
    "setpriv": (frozenset(("--reuid", "--regid", "--ruid", "--rgid", "--euid", "--egid", "--groups", "--inh-caps",
                           "--ambient-caps", "--bounding-set", "--securebits", "--pdeathsig", "--selinux-label",
                           "--apparmor-profile", "--landlock-access", "--seccomp-filter", "--reset-env-var")), 0),
    "cpulimit": (frozenset(("-l", "--limit", "-p", "--pid", "-e", "--exe", "-P", "--path")), 0),
    "nsenter": (frozenset(("-t", "--target", "-S", "--setuid", "-G", "--setgid")), 0),
    "unshare": (frozenset(("--propagation", "-S", "--setuid", "-G", "--setgid", "--map-user", "--map-group",
                           "--map-users", "--map-groups", "--monotonic", "--boottime", "-R", "--root", "-w", "--wd")), 0),
    # more launchers (final fix wave A4, security review M1): each runs the command that follows its own options and positional words
    "proxychains": (frozenset(("-f",)), 0),
    "proxychains4": (frozenset(("-f",)), 0),
    "torsocks": (frozenset(("-a", "--address", "-P", "--port", "-u", "--user", "-p", "--pass")), 0),
    "parallel": (frozenset(("-j", "--jobs", "-n", "--max-args", "-N", "-a", "--arg-file", "--arg-file-sep", "-S", "--sshlogin", "--sshloginfile",
                            "--slf", "-d", "--delimiter", "-E", "--eof", "-I", "-L", "-l", "--max-lines", "--timeout", "--retries", "--results",
                            "--joblog", "--tmpdir", "--colsep", "-C", "--load", "--memfree", "--delay", "--halt", "--sqlmaster", "--wd",
                            "--workdir", "--env")), 0),
    "systemd-run": (frozenset(("--unit", "-u", "-p", "--property", "--description", "--slice", "--uid", "--gid", "-E", "--setenv", "--working-directory",
                               "--nice", "--service-type", "-M", "--machine", "-H", "--host", "--on-active", "--on-boot", "--on-startup",
                               "--on-unit-active", "--on-unit-inactive", "--on-calendar", "--timer-property", "--root-directory")), 0),
    "builtin": (frozenset(), 0),
    "runuser": (frozenset(("-u", "--user", "-g", "--group", "-G", "--supp-group", "-s", "--shell")), 0),
    "gdb": (frozenset(("-ex", "--eval-command", "-x", "--command", "-d", "--directory", "-cd", "--cd", "-s", "--symbols", "-e", "--exec", "-c", "--core",
                       "-p", "--pid", "-iex", "-ix", "--init-eval-command", "--init-command", "-D", "--data-directory", "-l", "-b")), 0),
    "valgrind": (frozenset(), 0),
    "ltrace": (frozenset(("-o", "--output", "-e", "-p", "-u", "-s", "-n", "-a", "-l", "-A", "-F", "-w")), 0),
    "perf": (frozenset(("-o", "--output", "-e", "--event", "-F", "--freq", "-p", "--pid", "-t", "--tid", "-C", "--cpu", "-G", "--cgroup", "-r", "--repeat",
                        "-D", "--delay", "-j", "--field-separator")), 1),
    "sshpass": (frozenset(("-p", "-f", "-d", "-P")), 0),
    "fakeroot": (frozenset(("-l", "--lib", "-f", "--faked", "-i", "-s")), 0),
    "eatmydata": (frozenset(), 0),
    "catchsegv": (frozenset(), 0),
    "faketime": (frozenset(("-f",)), 1),
    "cgexec": (frozenset(("-g",)), 0),
    "screen": (frozenset(("-S", "-t", "-c", "-p", "-e", "-s", "-T", "-h")), 0),
    "firejail": (frozenset(), 0),
    "xvfb-run": (frozenset(("-n", "--server-num", "-s", "--server-args", "-f", "--auth-file", "-e", "--error-file")), 0),
    "trickle": (frozenset(("-d", "-u", "-w", "-t", "-l", "-n", "-L")), 0),
    "dumb-init": (frozenset(("-r", "--rewrite")), 0),
    "tini": (frozenset(("-e", "-p")), 0),
    "toybox": (frozenset(), 0),
    "chronic": (frozenset(), 0),
    "ssh-agent": (frozenset(("-a", "-E", "-P", "-t")), 0),
    "dbus-launch": (frozenset(), 0),
    # launchers the plan 3 reviews found unread (plan 4, task 2, carry-over C1); their options are from their manual pages (`ctr` from its own `--help`, 2.2.5), not from a binary: an
    # option that is in no table is read as a flag, and a launcher that is not listed stays outside the hook (README). An option with an optional argument
    # (`systemd-nspawn --private-users[=...]`, `--volatile[=...]`) is no value option: its argument is given with `=`, so the next word is not its value
    "pkexec": (frozenset(("-u", "--user")), 0),
    "coproc": (frozenset(), 0),
    "lxc-attach": (frozenset(("-n", "--name", "-P", "--lxcpath", "-f", "--rcfile", "-s", "--namespaces", "-u", "--uid", "-g", "--gid", "-a", "--arch",
                              "-v", "--set-var", "--keep-var", "-o", "--logfile", "-l", "--logpriority", "-L", "--pty-log")), 0),
    "systemd-nspawn": (frozenset(("-D", "--directory", "--template", "-i", "--image", "--oci-bundle", "--root-hash", "--root-hash-sig", "--verity-data",
                                  "--pivot-root", "--chdir", "-u", "--user", "-M", "--machine", "--hostname", "--uuid", "--slice", "--property",
                                  "--personality", "--private-users-ownership", "--kill-signal", "--settings", "--network-interface",
                                  "--network-macvlan", "--network-ipvlan", "--network-veth-extra", "--network-bridge", "--network-zone", "-p", "--port",
                                  "--capability", "--drop-capability", "--system-call-filter", "--rlimit", "--oom-score-adjust", "--cpu-affinity",
                                  "--resolv-conf", "--timezone", "--link-journal", "--bind", "--bind-ro", "--tmpfs", "--overlay", "--overlay-ro", "-E",
                                  "--setenv", "--set-credential", "--load-credential", "--console", "--bind-user", "--ambient-capability", "-Z", "--selinux-context", "-L",
                                  "--selinux-apifs-context")), 0),
    # subcommand launchers: the command stands after the subcommand (`_LAUNCH_SUBCOMMANDS`) and its positional words (the count includes the subcommand),
    # with their own options between them
    "ctr": (frozenset(("-a", "--address", "-n", "--namespace", "--timeout", "--connect-timeout", "--log-uri", "--fifo-dir", "--cgroup", "--platform",
                       "--uidmap", "--gidmap", "--cpus", "--cpu-shares", "--cpuset-cpus", "--cpuset-mems", "--runtime", "--runtime-config-path",
                       "--runc-binary", "--runc-root", "--snapshotter", "--snapshotter-label", "--config", "-c", "--cwd", "--env", "--env-file",
                       "--label", "--annotation", "--mount", "--sandbox", "--with-ns", "--pid-file", "--gpus", "--memory-limit", "--cap-add",
                       "--cap-drop", "--seccomp-profile", "--apparmor-default-profile", "--apparmor-profile", "--blockio-config-file",
                       "--blockio-class", "--rdt-class", "--hostname", "--user", "-u", "--cpu-quota", "--cpu-period", "--rootfs-propagation",
                       "--device")), 3),
    "crictl": (frozenset(("-c", "--config", "-r", "--runtime-endpoint", "--image-endpoint", "--timeout")), 2),
    "lxc": (frozenset(("--project", "--env", "--user", "--group", "--cwd", "--mode")), 2),
    "incus": (frozenset(("--project", "--env", "--user", "--group", "--cwd", "--mode")), 2),
    "machinectl": (frozenset(("-H", "--host", "-M", "--machine", "-p", "--property", "-E", "--setenv", "--uid", "--working-directory", "-s", "--signal",
                              "-o", "--output", "-n", "--lines")), 2),
}
# subcommand launchers of `_WRAPPERS`: the words that start a command (the first positional word); any other subcommand (`lxc list`, `ctr images ls`) runs none
_READ_SINCE_PLAN4: FrozenSet[str] = frozenset(("pkexec", "coproc", "lxc-attach", "systemd-nspawn", "ctr", "crictl", "lxc", "incus", "machinectl"))   # not wrappers at b6fd46c8
_LAUNCH_SUBCOMMANDS: Dict[str, FrozenSet[str]] = {
    "ctr": frozenset(("run",)), "crictl": frozenset(("exec",)), "lxc": frozenset(("exec",)), "incus": frozenset(("exec",)), "machinectl": frozenset(("shell",)),
}
_NPX_VALUE = frozenset(("-p", "--package"))
_NPX_CALL = _NPX_VALUE | frozenset(("-c", "--call"))
# plan 6, task 1: the package runners that read like `npx` (`npm exec`, `npm x`, `bun x`), `deno run npm:PACKAGE`, and a bare bin after `pnpm` or `yarn`. The options that take a value stand
# before the subcommand (`npm --prefix app exec nuclei`, `bun --cwd app x nuclei`, `deno -L debug run npm:nuclei`, `pnpm --filter web nuclei`, `yarn --cwd app nuclei`).
_NPM_VALUE = frozenset(("--prefix", "-C", "-w", "--workspace", "--userconfig", "--globalconfig", "--registry", "--cache", "--loglevel", "--otp", "--tag", "--before",
                       "--script-shell", "--scope", "--location"))
_BUN_VALUE = frozenset(("--cwd", "--config", "-c", "--env-file", "--tsconfig-override", "--define", "-d", "--loader", "-l", "--preload", "-r", "--port", "--filter", "-F"))
_DENO_VALUE = frozenset(("-c", "--config", "--import-map", "--lock", "--cert", "--location", "--seed", "--v8-flags", "-L", "--log-level", "--preload", "--require", "--ext"))
_PM_VALUE = frozenset(("-C", "--dir", "-F", "--filter", "--filter-prod", "--reporter", "--workspace-concurrency", "--loglevel", "--registry", "--prefix", "--store-dir",
                       "--virtual-store-dir", "--network-concurrency", "--cwd", "--modules-folder", "--cache-folder", "--global-folder", "--link-folder", "--mutex",
                       "--network-timeout", "--proxy", "--https-proxy"))
# the subcommands of pnpm and yarn (v1 and Berry): any other word right after the options is the name of a bin the package manager runs
_PNPM_COMMANDS = frozenset((
    "add", "approve-builds", "audit", "bin", "bugs", "cache", "cat-file", "cat-index", "completion", "config", "c", "create", "dedupe", "deploy", "deprecate", "dist-tag",
    "dlx", "docs", "doctor", "env", "exec", "fetch", "find-hash", "get", "help", "i", "ignored-builds", "import", "info", "init", "install", "install-test", "it", "licenses",
    "link", "ln", "list", "ls", "ll", "la", "login", "logout", "m", "multi", "outdated", "owner", "pack", "patch", "patch-commit", "patch-remove", "peers", "ping", "prune",
    "publish", "query", "rb", "rebuild", "recursive", "remove", "restart", "rm", "root", "run", "run-script", "sbom", "search", "self-update", "server", "set", "setup", "show",
    "star", "stars", "start", "stop", "store", "t", "team", "test", "token", "tst", "un", "undeprecate", "uninstall", "unlink", "unpublish", "unset", "up", "update", "upgrade",
    "v", "view", "whoami", "why", "with", "dislink"))
_YARN_COMMANDS = frozenset((
    "access", "add", "audit", "autoclean", "bin", "cache", "check", "config", "constraints", "create", "dedupe", "dlx", "exec", "explain", "generate-lock-entry", "global", "help",
    "import", "info", "init", "install", "licenses", "link", "list", "login", "logout", "node", "npm", "outdated", "owner", "pack", "patch", "patch-commit", "plugin", "policies",
    "prune", "publish", "rebuild", "remove", "run", "search", "set", "stage", "start", "tag", "team", "test", "unlink", "unplug", "up", "upgrade", "upgrade-interactive", "version",
    "versions", "why", "workspace", "workspaces"))
_BIN_WORD_RE = re.compile(r"[\w.@+:/-]+")
_BUN_COMMANDS = frozenset((
    "x", "run", "install", "i", "add", "a", "remove", "rm", "update", "upgrade", "link", "unlink", "pm", "build", "test", "init", "create", "c", "repl", "outdated", "audit", "why",
    "patch", "publish", "info", "exec", "dev", "start", "pack", "completions", "feedback", "help", "ci"))
_YARN_FOREACH_VALUE = frozenset(("--from", "--include", "--exclude", "-j", "--jobs"))
_SOURCE_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".mts", ".py", ".sh")
# `env -S` and every abbreviation GNU env accepts of `--split-string` (`--s` is the shortest: no other long option of env starts with an `s`), spaced or with `=`
_ENV_SPLIT = frozenset(("-S",) + tuple("--split-string"[:n] for n in range(3, len("--split-string") + 1)))
_COMMAND_VALUE = frozenset(("-c", "--command"))           # `su`, `script` and `flock` run STRING in a shell
_EXEC_FLAGS = frozenset(("-exec", "-execdir", "-ok", "-okdir"))      # `find` runs the command that follows
_PIPX_VALUE = frozenset(("--spec", "--python", "--pip-args", "--index-url"))
_UVX_VALUE = frozenset(("--from", "--with", "-p", "--python", "--index", "--default-index", "--index-url",
                        "--extra-index-url", "--with-requirements", "--env-file", "--directory", "--project"))
_UV_RUN_VALUE = frozenset((
    "--with", "--with-editable", "--with-requirements", "--extra", "--group", "--no-group", "--only-group",
    "-p", "--python", "--project", "--directory", "--env-file", "--package", "--index", "--default-index",
    "--index-url", "--extra-index-url", "-f", "--find-links", "--config-file", "--from", "--cache-dir"))
_POETRY_VALUE = frozenset(("-C", "--directory", "-P", "--project"))
_PYTHON_VALUE = frozenset(("-W", "-X", "--check-hash-based-pycs"))
_DOCKER_VALUE = frozenset((
    "-e", "-v", "-p", "-w", "-u", "--name", "--network", "--entrypoint", "--env-file", "--mount", "--platform",
    "--workdir", "--user", "--volume", "--publish",
    "--add-host", "--cap-add", "--cap-drop", "--cpus", "-m", "--memory", "--memory-swap", "--hostname", "-h", "--label", "-l",
    "--pull", "--restart", "--security-opt", "--tmpfs", "--ulimit", "--device", "--dns", "--group-add",
    "--cidfile", "--log-driver", "--pid", "--ipc", "--shm-size", "--gpus", "--pids-limit",
    # the rest of `docker run --help` (engine 29.8.2), `docker create`, their hidden aliases, and the value options of podman and nerdctl
    "--annotation", "-a", "--attach", "--blkio-weight", "--blkio-weight-device", "--cgroup-parent", "--cgroupns", "--cpu-period", "--cpu-quota",
    "--cpu-rt-period", "--cpu-rt-runtime", "-c", "--cpu-shares", "--cpuset-cpus", "--cpuset-mems", "--detach-keys", "--device-cgroup-rule",
    "--device-read-bps", "--device-read-iops", "--device-write-bps", "--device-write-iops", "--dns-option", "--dns-search", "--domainname",
    "--env", "--expose", "--health-cmd", "--health-interval", "--health-retries", "--health-start-interval", "--health-start-period",
    "--health-timeout", "--ip", "--ip6", "--isolation", "--label-file", "--link", "--link-local-ip", "--log-opt", "--mac-address",
    "--memory-reservation", "--memory-swappiness", "--net", "--network-alias", "--net-alias", "--oom-score-adj", "--runtime", "--stop-signal",
    "--stop-timeout", "--storage-opt", "--sysctl", "--umask", "--userns", "--uts", "--volume-driver", "--volumes-from", "--kernel-memory",
    "--secret", "--pod", "--cgroup-conf", "--hooks-dir", "--image-volume", "--passwd-entry", "--seccomp-policy", "--subuidname",
    "--subgidname", "--timeout", "--tz", "--unsetenv", "--chrootdirs", "--gidmap", "--uidmap", "--sdnotify", "--systemd", "--personality",
    "--requires", "--retry", "--retry-delay", "--authfile", "--cert-dir", "--creds", "--arch", "--os", "--variant", "--pidfile",
    "--conmon-pidfile", "--init-path", "--env-merge", "--decryption-key", "--cgroup-manager", "--ipfs-address"))
_DOCKER_GLOBAL_VALUE = frozenset((
    "-H", "--host", "--context", "-c", "--config", "-l", "--log-level", "--tlscacert", "--tlscert", "--tlskey",
    # podman and nerdctl
    "--root", "--runroot", "--storage-driver", "--storage-opt", "--url", "--connection", "--identity", "--cgroup-manager", "--conmon",
    "--events-backend", "--hooks-dir", "--namespace", "-n", "--address", "--snapshotter", "--data-root", "--cni-path", "--cni-netconfpath",
    "--imagestore", "--tmpdir", "--runtime", "--network-cmd-path", "--network-config-dir", "--module", "--ssh"))
# options of `docker|podman|nerdctl run|create|exec` that take no value (an option in neither table is unknown: the reader then looks at every word, see `_distrust`)
_DOCKER_FLAGS = frozenset((
    "-d", "--detach", "-i", "--interactive", "-P", "--publish-all", "-q", "--quiet", "-t", "--tty", "--help", "--init", "--no-healthcheck",
    "--oom-kill-disable", "--privileged", "--read-only", "--rm", "--sig-proxy", "--use-api-socket", "--replace", "--read-only-tmpfs", "--no-hosts",
    "--rmi", "--rootfs", "--env-host", "--disable-content-trust", "--http-proxy", "--no-tty", "--no-TTY", "-T", "--build", "--no-build", "--no-deps",
    "--service-ports", "--use-aliases", "--remove-orphans", "--quiet-pull", "--interactive", "--detach"))
_EXEC_FLAGS_KNOWN = _DOCKER_FLAGS - frozenset(("--rootfs",))            # `docker|podman|nerdctl exec` has no `--rootfs`
_MAX_ROOTFS_PASSES = 8                                                  # `--rootfs` occurrences of one `run` that are read again
_ENGINES = frozenset(("docker", "podman", "nerdctl"))
_EXEC_VALUE = frozenset(("-e", "--env", "--env-file", "-u", "--user", "-w", "--workdir", "--detach-keys", "--index"))
_COMPOSE_VALUE = frozenset(("-f", "--file", "-p", "--project-name", "--profile", "--env-file", "--project-directory", "--ansi", "--parallel",
                            "--progress"))
_COMPOSE_RUN_VALUE = _DOCKER_VALUE | frozenset(("--env-from-file", "--index"))
_COMPOSE_STARTERS = frozenset(("up", "start", "restart", "create"))      # `compose SUBCOMMAND SERVICE...` starts services by name
_KUBECTL_WORDS = frozenset(("exec", "run", "debug", "attach", "create", "rsh"))
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_SSH_VALUE = frozenset(("-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-O", "-o", "-p",
                        "-Q", "-R", "-S", "-W", "-w"))
_NSC_VALUE = frozenset(("--endpoint", "--keychain", "--region", "--container_name", "--unique_tag", "--log_level", "-o", "--output"))      # `nsc` options that take the next word, global ones and those of `nsc ssh`
_NSC_FLAGS = frozenset(("-T", "-t", "-A", "-h", "--disable-pty", "--force-pty", "--ssh_agent", "--oneshot", "--log_actions", "--help"))   # options that take none
_SSH_FORWARD_OPTIONS = frozenset(("-L", "-R", "-D", "-w", "-W"))          # a tunnel to or from this machine (`-W` forwards standard input and output)
# `-o KEY=value` or `-o "KEY value"` of a setting that opens a tunnel or runs a local command (ssh_config keywords are case-insensitive)
_SSH_FORWARD_SETTING_RE = re.compile(r"\s*(?:ProxyCommand|LocalCommand|PermitLocalCommand|RemoteForward|LocalForward|DynamicForward|Tunnel|TunnelDevice)(?![A-Za-z0-9_])", re.IGNORECASE)


def _nsc_walk(words: List[str], i: int, stage: int, goal: str) -> Tuple[List[int], bool]:
    """Walk the words of an `nsc` command from `i`. Options are read by the tables above; an option nobody listed may take the next word or not, so both readings are followed (at most 64 states).
    `goal` `subcommand`: the indexes where the first positional word is `ssh`; `goal` `command`: the indexes where the command of `nsc ssh` may start, given that the stage 0 positional is the
    instance id (`stage` 1: the id is already read). Returns `(indexes, an agent or one-shot option was seen)`. A state is `(word index, stage)`, each visited once, so the work is at most twice the number
    of words plus two: linear, with no cap that a long run of options could spend."""
    found: List[int] = []
    carried = False
    stack = [(i, stage)]
    seen: set = set()
    while stack:
        idx, st = stack.pop()
        if (idx, st) in seen or idx >= len(words):
            continue
        seen.add((idx, st))
        word = words[idx]
        if word == "--":
            if idx + 1 < len(words):
                if goal == "subcommand" or st == 0:
                    stack.append((idx + 1, st))
                    if goal == "command" and st == 0:           # the id after `--`, then the command
                        stack[-1] = (idx + 1, 0)
                else:
                    found.append(idx + 1)
            continue
        if word.startswith("-") and word != "-":
            name = word.partition("=")[0]
            if name in ("--ssh_agent", "--oneshot") or (not word.startswith("--") and "A" in word[1:] and word[1:].isalpha()):
                carried = True
            if "=" in word or name in _NSC_FLAGS or (not word.startswith("--") and word[1:].isalpha() and set(word[1:]) <= set("TtAh")):
                stack.append((idx + 1, st))
            elif name in _NSC_VALUE:
                stack.append((idx + 2, st))
            else:
                stack.append((idx + 1, st))
                stack.append((idx + 2, st))
            continue
        if goal == "subcommand":
            if word == "ssh":
                found.append(idx)
            elif re.fullmatch(r"[a-z][a-z-]*", word) is None:       # a word that is no plain subcommand name (a quote, a substitution) may stand before it
                stack.append((idx + 1, st))
        elif st == 0:
            stack.append((idx + 1, 1))
        else:
            found.append(idx)
    return sorted(set(found)), carried


_NSC_MAX_SUBS = 8                                          # readings of the `ssh` subcommand that are followed; past them the text after the first `ssh` is read as the command
_NSC_PLAIN = 8                                             # candidate starts kept for words that name no known program (one string each)
_NSC_HEAD = 64                                             # words read from every candidate start but the earliest
_NSC_TAIL = 6                                              # the last candidate starts, always read


def _nsc_ssh(words: List[str], i: int) -> Tuple[Optional[int], List[int], bool]:
    """For `nsc ...` with its words from `i`: `(index of the ssh subcommand or None, every index where the remote command may start, whether the agent or a one-shot instance is asked for)`.
    A flag nobody listed may take the next word as its value or not, so a run of flag-and-value pairs gives one candidate start per pair: `_nsc_strings` keeps their number bounded."""
    subs, _carried = _nsc_walk(words, i, 0, "subcommand")
    if not subs:
        return None, [], False
    starts: set = set()
    carried = False
    for sub in subs[:_NSC_MAX_SUBS]:
        oneshot = any(w == "--oneshot" for w in words[sub + 1:])
        here, flag = _nsc_walk(words, sub + 1, 1 if oneshot else 0, "command")
        starts.update(here)
        carried = carried or flag or oneshot
    if len(subs) > _NSC_MAX_SUBS:
        starts.add(subs[0] + 1)
    return subs[0], sorted(starts), carried


_NSC_COMPLEX = 64                                          # distinct words with shell syntax or an assignment kept as candidate starts; more is read as unreadable
_COMPLEX_WORD_RE = re.compile(r"[\s;|&$`()<>\\'\"{}*?!#~]")


def _nsc_key(word: str) -> Tuple[str, bool]:
    """What kind of word may start a command, as `(key, complex)`: a known program, a developer tool or a consent script by its name (also when it is the first token of a word that
    holds a whole command string); an assignment or a word with shell syntax by its exact text (`complex`); any other plain word by nothing (`""`): it names no program the hook acts on."""
    first = word.split(None, 1)[0] if word.strip() else word
    base = _base(first)
    if base in _PROGRAM_NAMES or base in DEV_TOOLS or base in CONSENT or base.endswith((".py", ".sh")):
        return base, False
    if _is_assign(word) or _COMPLEX_WORD_RE.search(word) is not None:
        return "~" + word, True
    return "", False


def _nsc_strings(words: List[str], starts: List[int]) -> Tuple[List[str], bool]:
    """`(the command strings of an `nsc ssh`, whether there were more candidates than are read)`, bounded however many starts there are. The earliest start gives its whole text (a tool named
    anywhere after it is seen there); every other start gives its first `_NSC_HEAD` words, and only the first start of each known program name, of each distinct word with shell syntax or an
    assignment (at most `_NSC_COMPLEX`) and the first `_NSC_PLAIN` plain ones are kept. A command that runs a scanner or a developer tool starts at a word of that tool's own name (or at a wrapper
    before it, or at a string that holds it), so the first start of that kind is read and decides alone: the work is linear in the length of the command, never a string per pair. When the distinct
    words with shell syntax pass `_NSC_COMPLEX` the second answer is True and the caller asks."""
    if not starts:
        return [], False
    texts = [" ".join(words[starts[0]:])]
    tail = set(starts[-_NSC_TAIL:])                            # flags stand before the command, so the real start is among the last candidates: they are always read, whatever stands before them
    seen: Dict[str, int] = {}
    complex_kept = 0
    overflow = False
    for start in starts[1:]:
        if start in tail:
            texts.append(" ".join(words[start:start + _NSC_HEAD]))
            continue
        key, odd = _nsc_key(words[start])
        if odd:
            if key in seen:
                continue
            if complex_kept >= _NSC_COMPLEX:
                overflow = True
                continue
            complex_kept += 1
            seen[key] = 1
        else:
            count = seen.get(key, 0)
            if count >= (_NSC_PLAIN if key == "" else 1):
                continue
            seen[key] = count + 1
        texts.append(" ".join(words[start:start + _NSC_HEAD]))
    return texts, overflow


def _ssh_forwards(options: List[Tuple[str, Optional[str], int, int]]) -> bool:
    """Whether the options of one `ssh` command open a tunnel or run a local command: `-L`, `-R`, `-D`, `-w`, or `-o` of a setting that does."""
    for name, value, _first, _after in options:
        if name in _SSH_FORWARD_OPTIONS:
            return True
        if name == "-o" and value is not None and _SSH_FORWARD_SETTING_RE.match(value) is not None:
            return True
    return False

_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PYTHON_RE = re.compile(r"(python[0-9.]*|pypy[0-9.]*|pythonw|py)")
_VERSION_CUT_RE = re.compile(r"[=<>!~\[;@ ]")
_NAMES_SPLIT_RE = re.compile(r"[\s;&|()<>`'\"$=\\,:{}\[\]]+")
_EMBEDDED_RE = re.compile(r"(?<![\w.-])\.deep-qa(?=/)")      # matched on lower-cased text
_TAIL_RE = re.compile(r"[^\s'\"`,;()\[\]{}<>|&]*")
_TAIL_LIMIT = 512


def _base(word: str) -> str:
    """Lower-case basename of a program word, without a `.exe` suffix."""
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _is_assign(word: str) -> bool:
    eq = word.find("=")
    return eq > 0 and _NAME_RE.fullmatch(word, 0, eq) is not None


# --- looking through wrappers ----------------------------------------------------------------------


def _scan_options(words: List[str], i: int, value_opts: FrozenSet[str]
                  ) -> Tuple[int, List[Tuple[str, Optional[str], int, int]]]:
    """Leading options of `words[i:]`: the index after them and every option met.

    Same rules as `tools._scan_options`: a short-option cluster takes the next word when its last letter
    takes a value, and its own tail when a value-taking letter is followed by more letters.
    Each option is `(name, value, first word index, index after its words)`.
    """
    found: List[Tuple[str, Optional[str], int, int]] = []
    while i < len(words):
        word = words[i]
        if word == "--":
            return i + 1, found
        if not word.startswith("-") or word == "-":
            return i, found
        if word.startswith("--"):
            name, eq, value = word.partition("=")
            if eq:
                found.append((name, value, i, i + 1))
                i += 1
            elif name in value_opts:
                found.append((name, words[i + 1] if i + 1 < len(words) else None, i, i + 2))
                i += 2
            else:
                found.append((name, None, i, i + 1))
                i += 1
            continue
        if word in value_opts:                            # a single-dash long option (`-ex`, `-cd`): the whole word is the option
            found.append((word, words[i + 1] if i + 1 < len(words) else None, i, i + 2))
            i += 2
            continue
        for k in range(1, len(word)):
            letter = "-" + word[k]
            if letter not in value_opts:
                continue
            if k + 1 < len(word):
                found.append((letter, word[k + 1:], i, i + 1))
                i += 1
            else:
                found.append((letter, words[i + 1] if i + 1 < len(words) else None, i, i + 2))
                i += 2
            break
        else:
            i += 1
    return i, found


# The launchers read since plan 4 and `perf` state a grammar of their own (kind B): their options may follow the subcommand and the positional words
# (`perf record -o FILE COMMAND`, `lxc exec c1 --env A=1 -- COMMAND`). Every other launcher with positional words is kind A (`timeout 5 COMMAND`,
# `taskset 1 COMMAND`, `chrt 1 COMMAND`, `flock FILE COMMAND`, `faketime WHEN COMMAND`, `chroot DIR COMMAND`): its options stand before them, and the first
# word after them is the program whatever it starts with (GNU `timeout 5 -x/sh` runs `-x/sh`), a bare `--` right after them ending the options.
_KIND_B: FrozenSet[str] = frozenset(("perf", "pkexec", "lxc-attach", "systemd-nspawn", "ctr", "crictl", "lxc", "incus", "machinectl"))
_WRAPPERS_AT_B6FD: FrozenSet[str] = frozenset(("perf",))                 # the kind B launchers b6fd46c8 already read: their previous reading is kept
_INTERPRETERS: FrozenSet[str] = frozenset(("node", "nodejs", "ruby", "perl", "php", "bun", "deno", "tsx", "ts-node", "lua", "awk", "gawk", "tclsh"))
_COPROC_PROGRAMS: FrozenSet[str] = frozenset(("find", "ssh", "su", "script", "sg", "npx", "bunx", "npm", "bun", "deno", "pnpm", "yarn", "pipx", "uv", "uvx", "poetry", "kubectl", "oc",
                                              "docker-compose", "podman-compose"))
# every name the reader looks through, or reads as a scanner: a dash-leading word that ends in one of them may be that program
_PROGRAM_NAMES: FrozenSet[str] = (ATTACK_TOOLS | ZAP_IMAGES | _SHELLS | _ENGINES | _INTERPRETERS | _COPROC_PROGRAMS | frozenset(_WRAPPERS)
                                  | frozenset(("python", "python3", "pythonw", "py", "docker-compose", "podman-compose", "kubectl", "oc")))


def _coproc_name(word: str) -> bool:
    """Whether the word after `coproc`, which has another word after it, is the coprocess's NAME (`coproc NAME { COMMAND; }`, and `coproc NAME COMMAND`, which
    bash runs as the command NAME but which is read as the common spelling): a shell identifier that is no scanner, launcher, shell, container engine or
    interpreter. A text that reads one way can never hide a scanner behind the other: `coproc nuclei` and `coproc env nuclei` keep their program."""
    if _NAME_RE.fullmatch(word) is None:
        return False
    name = _base(word)
    return not (name in _PROGRAM_NAMES or _PYTHON_RE.fullmatch(name) is not None)


def _dash_program(word: str, value_opts: FrozenSet[str]) -> bool:
    """Whether a word that stands where a kind B launcher expects an option is more likely a program path: it starts with `-` and either its basename is a
    name the reader looks through or reads as a scanner (a scanner, a launcher, a shell, an interpreter, a container engine), or it holds a `/` and is no
    known option with its value attached (`--cwd=/r`, `-o/tmp/f`)."""
    if len(word) < 2 or word[0] != "-" or word == "--":
        return False
    name = _base(word)
    if name in _PROGRAM_NAMES or _PYTHON_RE.fullmatch(name) is not None:
        return True
    if "/" not in word:
        return False
    head = word.split("=", 1)[0] if word.startswith("--") else word[:2]
    return head not in value_opts


def _scan_options_b(words: List[str], i: int, value_opts: FrozenSet[str]) -> Tuple[int, int]:
    """`_scan_options` for a kind B launcher: the index after the options, and the index of the first word among them that `_dash_program` reads as a program
    (-1 when none). Linear."""
    end = min(_scan_options(words, i, value_opts)[0], len(words))
    for k in range(i, end):
        if _dash_program(words[k], value_opts):
            return end, k
    return end, -1


def _flag_dash_program(p: "_Peel", word: str) -> None:
    """A word was read where an option is expected and is more likely a program path: the segment asks, and a scanner basename is denied."""
    p.suspect = True
    name = _base(word)
    if (name in ATTACK_TOOLS or name in ZAP_IMAGES) and p.image is None:
        p.image = name


def _package_tool(spec: str) -> str:
    """The program a package spec runs: `@scope/name@1.2` and `name==1.2` both give `name`."""
    if spec.startswith("@") and "/" in spec:
        spec = spec.split("/", 1)[1]
    cut = _VERSION_CUT_RE.search(spec)
    return _base(spec[:cut.start()] if cut else spec)


def _known_program(tool: str) -> bool:
    """Whether a name is a scanner, a developer tool or a program the reader looks through (a shell, an interpreter, a launcher, a container engine)."""
    return tool in _PROGRAM_NAMES or tool in DEV_TOOLS or _PYTHON_RE.fullmatch(tool) is not None


def _reread_program(tool: str) -> bool:
    """Whether the program a package runner starts is read again as if it were typed (a shell with its `-c` string, an interpreter with its module, a launcher, a container engine, a
    consent script): every known program but a scanner, which is already named."""
    return (_known_program(tool) and tool not in ATTACK_TOOLS and tool not in ZAP_IMAGES and tool not in DEV_TOOLS) or tool in CONSENT or tool in ("qa_guard.py", "nsc")


def _runner_options(words: List[str], i: int, name: str) -> Optional[Tuple[int, FrozenSet[str]]]:
    """For a package runner that reads like `npx` (`npx`, `bunx`, `npm exec`, `npm x`, `bun x`): the index of the first word after the runner's own words, and the options that
    take a value there; None when `words[i]` is no such runner (`npm install`, `bun run`, a bare `npm`)."""
    if name in ("npx", "bunx"):
        return i + 1, _NPX_CALL
    if name == "npm":
        j = _scan_options(words, i + 1, _NPM_VALUE)[0]
        if j < len(words) and words[j] in ("exec", "x"):
            return j + 1, _NPX_CALL | _NPM_VALUE
    elif name == "bun":
        j = _scan_options(words, i + 1, _BUN_VALUE)[0]
        if j < len(words) and words[j] == "x":
            return j + 1, _NPX_CALL
    return None


def _deno_specifier(words: List[str], i: int) -> Optional[int]:
    """The index of the word that `deno [options] run [options] npm:PACKAGE` (or `jsr:PACKAGE`) and `deno [options] x [options] PACKAGE` run, or None."""
    j = _scan_options(words, i + 1, _DENO_VALUE)[0]
    if j >= len(words) or words[j] not in ("run", "x"):
        return None
    k = _scan_options(words, j + 1, _DENO_VALUE)[0]
    if k >= len(words):
        return None
    if words[k][:4].lower() in ("npm:", "jsr:"):
        return k if words[k][4:].lstrip("/") else None
    return k if words[j] == "x" else None


def _deno_package(word: str) -> str:
    """The program a `deno run` or `deno x` word starts: `npm:@scope/name@1` gives `name`; with a subpath (`npm:name/bin`, `jsr:@std/x/tool.ts`) the package, unless the package is no
    tool and a segment of the subpath is one (the bin the subpath names)."""
    if word[:4].lower() not in ("npm:", "jsr:"):
        return _package_tool(word)
    parts = word[4:].lstrip("/").split("/")
    cut = 2 if parts[0].startswith("@") else 1
    package = _package_tool("/".join(parts[:cut]))
    if package in (ATTACK_TOOLS | DEV_TOOLS):
        return package
    for segment in parts[cut:]:
        name = _base(segment)
        for suffix in _SOURCE_SUFFIXES:
            if name.endswith(suffix):
                name = name[:-len(suffix)]
        if name in (ATTACK_TOOLS | DEV_TOOLS):
            return name
    return package


def _bun_bin(words: List[str], i: int) -> Optional[int]:
    """The index of the word `bun [options] run [options] BIN` or `bun [options] BIN` starts (a script, a file or a bin of `node_modules/.bin`), or None: `x` and the subcommands are no bin."""
    j = _scan_options(words, i + 1, _BUN_VALUE)[0]
    if j < len(words) and words[j] == "run":
        j = _scan_options(words, j + 1, _BUN_VALUE)[0]
    elif j < len(words) and words[j] in _BUN_COMMANDS:
        return None
    return j if j < len(words) and _BIN_WORD_RE.fullmatch(words[j]) else None


def _yarn_command(words: List[str], k: int) -> Optional[int]:
    """The bin of a yarn command that stands at `words[k]` inside a workspace form: `run BIN`, `exec BIN`, or a bare bin that is no subcommand."""
    if k >= len(words):
        return None
    if words[k] in ("run", "exec"):
        j = _scan_options(words, k + 1, _PM_VALUE)[0]
        return j if j < len(words) else None
    return k if _BIN_WORD_RE.fullmatch(words[k]) and words[k] not in _YARN_COMMANDS else None


def _pm_bin(words: List[str], i: int, name: str) -> Optional[Tuple[int, bool]]:
    """The index of the bin that `pnpm` or `yarn` runs: after `dlx` or `exec`, after `yarn run`, in the Berry forms (`yarn workspace W [run|exec] BIN`,
    `yarn workspaces foreach [options] [run|exec] BIN`), or the first word after the options when it is no subcommand of the package manager. The flag says that the word is
    a package spec (after `dlx` and `exec`: `@scope/name@1`), not the path or the name of a bin."""
    sub = _scan_options(words, i + 1, _PM_VALUE)[0]
    if sub >= len(words):
        return None
    word = words[sub]
    if word in ("dlx", "exec"):
        j = _scan_options(words, sub + 1, _NPX_VALUE)[0]
        return (j, True) if j < len(words) else None
    if name == "yarn":
        if word == "run":
            j = _scan_options(words, sub + 1, _PM_VALUE)[0]
            return (j, False) if j < len(words) else None
        if word == "workspace":
            k = _yarn_command(words, sub + 2)
            return (k, False) if k is not None else None
        if word == "workspaces" and sub + 1 < len(words) and words[sub + 1] == "foreach":
            k = _yarn_command(words, _scan_options(words, sub + 2, _PM_VALUE | _YARN_FOREACH_VALUE)[0])
            return (k, False) if k is not None else None
    if _BIN_WORD_RE.fullmatch(word) and word not in (_PNPM_COMMANDS if name == "pnpm" else _YARN_COMMANDS):
        return sub, False
    return None


def _remote_exec_start(args: Sequence[str]) -> Optional[int]:
    """For the words after `remote.py` (`[--root DIR] exec --lease ID [--timeout SECONDS] [--with-secrets] [--] COMMAND...`): the index of the first word of COMMAND, or None when the subcommand is not `exec` or
    no command follows. The word after `--lease` is its value, and so is the word after `--timeout` when it is a number (what is not a number is no value: the script refuses it, and the reader keeps reading from it as before), `--lease=ID`, `--timeout=N` and `--with-secrets` are options, and `--` ends them; without `--` the first word that is no option starts COMMAND, as
    `argparse` takes it for `remote.py`. Any other word that starts with `-` is no option of the script (it refuses it), and is skipped so that what follows is still read. Mirrors `tools._remote_exec_start`."""
    k = 0
    while k < len(args) and (args[k] == "--root" or args[k].startswith("--root=")):
        k += 2 if args[k] == "--root" else 1
    if k >= len(args) or args[k] != "exec":
        return None
    k += 1
    while k < len(args):
        word = args[k]
        if word == "--":
            return k + 1 if k + 1 < len(args) else None
        if word == "--lease" or (word == "--timeout" and k + 1 < len(args) and args[k + 1].isascii() and args[k + 1].isdigit()):
            k += 2
        elif word.startswith("-") and len(word) > 1:
            k += 1
        else:
            return k
    return None


def _exec_program_start(words: Sequence[str], k: int) -> Optional[int]:
    """The index of the program in `words[k:]`, the command of `remote.py exec`, past a leading run of the options of bash's `exec` (`--`, `-c`, `-l`, `-cl`, `-lc`, `-a NAME`, `-aNAME`): a remote
    shell that was given `exec -c nuclei` runs `nuclei`, so a reader that took `-c` for the program would let a scanner through. None when only options follow. A word after the run that still
    starts with `-` is no option that is known: it is the program for the reader (the hook denies it, fail closed). Mirrors `tools._exec_program_start`, which a test holds equal."""
    while k < len(words):
        word = words[k]
        if word == "--" or (len(word) > 1 and word[0] == "-" and set(word[1:]) <= set("cl")):
            k += 1
        elif re.fullmatch(r"-[cl]*a", word):
            k += 2
        elif re.fullmatch(r"-[cl]*a.+", word):
            k += 1
        else:
            return k
    return None


def _python(words: List[str], i: int) -> Tuple[str, Optional[int], Optional[str]]:
    """What `python ...` runs (module, script or itself), the index of the word that names the script or the module, and the
    module's full dotted name (None for a script, `-c` or standard input).

    A short flag may be grouped (`-Im`, `-uBm`, `-OOm`, `-Wignore`): the letters are read left to right, `m` starts a module (its name
    is the rest of the word or the next word), `c` starts code, and `W` and `X` take the rest of the word or the next word as a value."""
    name = _base(words[i])
    j = i + 1
    while j < len(words):
        word = words[j]
        if word == "--":
            return (_base(words[j + 1]), j + 1, None) if j + 1 < len(words) else (name, None, None)
        if word == "-":
            return name, None, None
        if not word.startswith("-"):
            return _base(word), j, None
        if word.startswith("--"):
            j += 2 if word in _PYTHON_VALUE else 1
            continue
        for k in range(1, len(word)):
            letter = word[k]
            if letter == "m":
                if k + 1 < len(word):
                    return _base(word[k + 1:].split(".", 1)[0]), j, word[k + 1:]
                if j + 1 < len(words):
                    return _base(words[j + 1].split(".", 1)[0]), j + 1, words[j + 1]
                return name, None, None
            if letter == "c":
                return name, None, None
            if letter in "WX":                           # a value: the rest of the word, or the next word
                j += 1 if k + 1 < len(word) else 2
                break
        else:
            j += 1
    return name, None, None


def _shell_string(words: List[str], i: int) -> Optional[str]:
    """The command string of `shell [options] -c STRING`, or None."""
    j = i + 1
    run_string = False
    while j < len(words):
        word = words[j]
        if word == "--":
            j += 1
            break
        if len(word) < 2 or word[0] not in "-+":
            break
        if word in _SHELL_VALUE:
            j += 2
            continue
        if word[0] == "-" and not word.startswith("--"):
            if "c" in word[1:]:
                run_string = True
            if word[-1] in "oO":
                j += 1
        j += 1
    return words[j] if run_string and j < len(words) else None


def _is_redirect(word: str) -> bool:
    """Whether a word is the operator of a redirection (`>`, `>>`, `<`, `<<`, `<<<`, `<>`); its target is the next word."""
    return bool(word) and not word.strip("<>")


def _redirect_end(words: List[str], i: int, loose: bool) -> int:
    """The index after the redirection that starts at `words[i]` (its operator, or its descriptor number and operator,
    and the target), or `i` when none does. The tokenizer marks a descriptor that touched its operator (`2>`); with
    `loose` a bare number before an operator counts too (at a command position it can only be one)."""
    size = len(words)
    if i >= size:
        return i
    if _is_redirect(words[i]):
        return min(i + 2, size)
    if i + 1 < size and _is_redirect(words[i + 1]) and (isinstance(words[i], _Fd) or (loose and _FD_RE.fullmatch(words[i]))):
        return min(i + 3, size)
    return i


def _drop_redirects(words: List[str]) -> List[str]:
    """`words` without the redirections the tokenizer marked (bash does not pass them to the command)."""
    kept: List[str] = []
    i = 0
    while i < len(words):
        k = _redirect_end(words, i, False)
        if k == i:
            kept.append(words[i])
            i += 1
        else:
            i = k
    return kept


class _Peel:
    """What one segment really runs, after the wrappers."""
    __slots__ = ("name", "words", "image", "children", "strings", "unreadable", "guard_args", "script_args", "consent_name", "module", "suspect", "opaque",
                 "forward", "dev_name", "script_tool", "via_runner", "via_remote", "remote_stdin", "remote_option")

    def __init__(self) -> None:
        self.name: Optional[str] = None            # lower-case basename of the program that runs
        self.words: List[str] = []                 # the words from that program on
        self.image: Optional[str] = None           # last path component of a container image
        self.children: List[List[str]] = []        # container commands, read as segments of their own
        self.strings: List[str] = []               # command strings to read: `-c STRING`, ssh, `env -S`...
        self.unreadable: Optional[str] = None      # text of a command the hook could not unpack
        self.guard_args: Optional[List[str]] = None  # words after `qa_guard.py` when python runs it
        self.script_args: Optional[List[str]] = None  # words after the script (or the module) when python runs one
        self.consent_name: Optional[str] = None    # `provision.py` for `python -m provision` (the script a module stands for)
        self.module: Optional[str] = None          # the module of `python -m MODULE`, as typed
        self.suspect = False                       # an option the reader does not know stands before words that name an ambiguous scanner: ask
        self.opaque: Optional[List[str]] = None    # the words the previous reading took for the arguments of the program (a launcher read since b6fd46c8): path words stay judged
        self.forward = False                       # an `ssh` command with a tunnel option or a local-command setting
        self.dev_name = False                      # `coproc adb ...`: the word read as the coprocess's NAME is a developer tool, and bash runs it as the program
        self.via_runner = False                    # a package runner started the program (`npx python3 ...`, `pnpm sh ...`) and it was read again as if typed
        self.via_remote = False                    # `remote.py exec ... -- COMMAND` started the program and it was read again as if typed: text fed to it is also read as it was when `remote.py` was the program
        self.remote_option: Optional[str] = None   # ... and the word at the program's place still starts with `-` (`-x`): not an option of bash's `exec` the reader knows, so the segment is denied, fail closed
        self.remote_stdin = False                  # ... and the segment, with `remote.py` as its program, took its program from standard input (`python -m remote`, `npx python3 remote.py`): it still does, as before the re-read
        self.script_tool: Optional[str] = None     # `node .../node_modules/.bin/inspector ...`: the plan 5 tool that the script `node` runs stands for (`_node_script_tool`)


def _uv_run_command(words: List[str], i: int) -> Optional[int]:
    """Index of the command word of `uv [options] run [options] COMMAND ...` (`words[i]` is `uv`), or None."""
    j = _scan_options(words, i + 1, _UV_RUN_VALUE)[0]
    if j < len(words) and words[j] == "run":
        k = _scan_options(words, j + 1, _UV_RUN_VALUE)[0]
        return k if k < len(words) else None
    return None


def _uv_run_module(words: List[str], i: int) -> Optional[int]:
    """Index of the module word of `uv [options] run [options] -m|--module MODULE ...` (`words[i]` is `uv`), or None."""
    j = _scan_options(words, i + 1, _UV_RUN_VALUE)[0]
    if j < len(words) and words[j] == "run":
        k = _scan_options(words, j + 1, _UV_RUN_VALUE)[0]
        if k < len(words) and any(w in ("--module",) or w.startswith("--module=") or (w.startswith("-") and not w.startswith("--")
                                                                                      and w.endswith("m"))
                                  for w in words[j + 1:k]):
            return k
    return None


def _poetry_run_command(words: List[str], i: int) -> Optional[int]:
    """Index of the command word of `poetry [options] run COMMAND ...`, or None."""
    j = _scan_options(words, i + 1, _POETRY_VALUE)[0]
    return j + 1 if j + 1 < len(words) and words[j] == "run" else None


# `node SCRIPT` where the script is a tool of the plan 5 rows (`tools._script_tool`: the same names, the same options of `node`, the same package path). A script that is only named like a
# scanner (`node conformance.js`) is the project's own file and is not denied; the scanner `conformance` counts when the script lies inside its package or is its `.bin` link.
_PLAN5_NAMES: FrozenSet[str] = frozenset(("inspector", "mcp-inspector", "mcpdo", "conformance", "mcp-proxy", "tui-test", "tmux", "bats"))
_NODE_VALUE = frozenset(("-r", "--require", "--import", "--loader", "--experimental-loader", "--input-type", "-C", "--conditions", "--env-file", "--title"))
_NODE_EVAL = frozenset(("-e", "--eval", "-p", "--print", "-c", "--check"))
_SCRIPT_SUFFIX_RE = re.compile(r"\.(?:m|c)?js$", re.IGNORECASE)
_NODE_MODULES_RE = re.compile(r"(?:^|/)node_modules/(?:@[^/]+/)?([^/]+)/")
_NODE_BIN_RE = re.compile(r"(?:^|/)node_modules/\.bin/")


def _node_script_tool(words: List[str], i: int) -> Optional[str]:
    """The plan 5 tool that `node [options] SCRIPT` runs (`words[i]` is `node`), or None. Linear."""
    j, options = _scan_options(words, i + 1, _NODE_VALUE | _NODE_EVAL)
    if any(o[0] in _NODE_EVAL for o in options) or j >= len(words) or len(words[j]) > _MAX_PATH_WORD:
        return None
    word = words[j].replace("\\", "/")
    packages = _NODE_MODULES_RE.findall(word)
    if packages and packages[-1].lower() in _PLAN5_NAMES:
        return packages[-1].lower()
    name = _SCRIPT_SUFFIX_RE.sub("", _base(word))
    if name in _PLAN5_NAMES and (name not in ATTACK_TOOLS or _NODE_BIN_RE.search(word) is not None):
        return name
    return None


def _peel(words: List[str], budget: List[int]) -> _Peel:
    """Look through assignments, keywords, redirections and wrappers to the program a segment runs (mirrors `tools.tool_of`).

    A redirection before the command word (`2>&1 k6`, `>out nuclei`, `<<<x st`) is skipped with its target; after it, the
    redirections are dropped from the words, since bash does not hand them to the program.
    """
    p = _Peel()
    i = 0
    for _ in range(_MAX_UNWRAP):
        while i < len(words):
            if _is_assign(words[i]) or words[i] in _KEYWORDS:
                i += 1
                continue
            after = _redirect_end(words, i, True)
            if after == i:
                break
            i = after
        if i >= len(words):
            return p
        words = words[:i + 1] + _drop_redirects(words[i + 1:])
        name = _base(words[i])
        if name in _WRAPPERS:
            value_opts, positional = _WRAPPERS[name]
            stopped = False                                                     # a kind B launcher met a word it reads as the program (`_dash_program`)
            if name == "env":
                j, options = _scan_options(words, i + 1, value_opts | _ENV_SPLIT)
                split = next((o for o in options if o[0] in _ENV_SPLIT and o[1] is not None), None)
                if split is not None:
                    string, first, after = split[1], split[2], split[3]
                    _charge(budget, len(words) + len(string or ""))
                    try:
                        inner = _split_words(string or "")
                    except _Syntax:
                        p.unreadable = string
                        return p
                    words = words[:first] + inner + words[after:]
                    continue
            elif name == "flock":                 # `flock FILE -c STRING` and `flock -c STRING FILE` run a string
                j, options = _scan_options(words, i + 1, value_opts | _COMMAND_VALUE)
                strings = [o[1] for o in options if o[0] in _COMMAND_VALUE and o[1] is not None]
                runs_string = any(o[0] in _COMMAND_VALUE for o in options)
                if j + 1 < len(words):
                    attached = _command_option(words[j + 1])
                    if attached is not None:
                        runs_string = True
                        strings.append(attached or (words[j + 2] if j + 2 < len(words) else ""))
                if runs_string:
                    p.name, p.words = name, words[i:]
                    p.strings.extend(strings)
                    return p
            else:
                if name in _KIND_B:
                    j, flag = _scan_options_b(words, i + 1, value_opts)
                    if flag >= 0:
                        _flag_dash_program(p, words[flag])
                        if name not in _WRAPPERS_AT_B6FD:
                            j, stopped = flag, True                             # a launcher read since plan 4: the word is the program
                else:
                    j, _options = _scan_options(words, i + 1, value_opts)
                if name == "runuser":                                       # `runuser -l USER -c STRING` runs a shell string, `-u USER COMMAND` a command
                    p.strings.extend(_command_strings(words, i + 1))
            if name == "command" and any(words[k] in ("-v", "-V") for k in range(i + 1, j)):
                p.name, p.words = "command", words[i:]
                return p
            if name == "coproc" and j + 1 < len(words) and _coproc_name(words[j]):
                p.dev_name = _base(words[j]) in DEV_TOOLS
                j += 1                                                          # `coproc NAME COMMAND`, `coproc NAME { COMMAND; }`: the word is the name
            if name in _LAUNCH_SUBCOMMANDS and not (j < len(words) and words[j] in _LAUNCH_SUBCOMMANDS[name]):
                p.name, p.words = name, words[i:]                               # `lxc list`, `ctr images ls`: no command follows
                return p
            skipped = j + positional
            if name in _KIND_B:
                if not stopped:
                    for _ in range(positional):
                        if j >= len(words):
                            break
                        end, flag = _scan_options_b(words, j + 1, value_opts)
                        if flag >= 0:
                            _flag_dash_program(p, words[flag])
                            if name not in _WRAPPERS_AT_B6FD or flag == j + 1:
                                j = flag                                        # the program (for `perf`: the word the previous reading took for it)
                                break
                        j = end
            else:
                j = skipped
                if positional and j < len(words) and words[j] == "--":
                    j += 1                                                      # the end of the options right after the positional words
            if p.opaque is None and (name in _READ_SINCE_PLAN4 or j != skipped):
                # a launcher that was no wrapper before, or a program the previous reading took to be another word (a `--`, options between the positional
                # words): the previous reading took the words from there on for the arguments of one program, so path words among them are still judged as
                # such (never weaker)
                p.opaque = words[i if name in _READ_SINCE_PLAN4 else min(skipped, len(words)):]
            if j >= len(words):
                p.name, p.words = name, words[i:]
                return p
            i = j
            continue
        p.words = words[i:]
        p.name = name
        if name in ("node", "nodejs"):
            p.script_tool = _node_script_tool(words, i)
        if name in CONSENT:                                     # a consent script run as a program (`uv run provision.py ...`)
            p.script_args = words[i + 1:]
        elif name == "qa_guard.py":                             # the guard run as a program: `./qa_guard.py run ... -- COMMAND`
            p.guard_args = words[i + 1:]
        target: Optional[int] = None                           # the word a package runner starts, when it is a program that is read again as if typed
        runner = _runner_options(words, i, name) if name in ("npx", "bunx", "npm", "bun") else None
        if runner is not None:
            j, options = _scan_options(words, runner[0], runner[1])
            calls = [o[1] for o in options if o[0] in ("-c", "--call") and o[1] is not None]
            if calls:
                p.strings.extend(calls)
            elif j < len(words):
                p.name, p.words, target = _package_tool(words[j]), words[j:], j
        elif name == "deno" and _deno_specifier(words, i) is not None:                 # `deno run npm:PACKAGE`, `deno run jsr:PACKAGE`, `deno x PACKAGE`
            k = _deno_specifier(words, i)
            p.name, p.words, target = _deno_package(words[k]), words[k:], k             # type: ignore[index]
        elif name == "bun" and _bun_bin(words, i) is not None:                          # `bun run BIN`, `bun BIN`: a bin of node_modules/.bin, read when it is a program the reader knows
            k = _bun_bin(words, i)
            if _known_program(_package_tool(words[k])):                                 # type: ignore[index]
                p.name, p.words, target = _package_tool(words[k]), words[k:], k         # type: ignore[index]
        elif name in ("pnpm", "yarn"):
            found_bin = _pm_bin(words, i, name)
            if found_bin is not None:                                                   # `pnpm BIN`, `yarn BIN`, `pnpm dlx BIN`, `yarn run BIN`, `yarn workspace W BIN`, ...
                j = found_bin[0]
                p.name, p.words, target = (_package_tool(words[j]) if found_bin[1] else _base(words[j])), words[j:], j
        elif name == "pipx" and i + 1 < len(words) and words[i + 1] == "run":
            j, _options = _scan_options(words, i + 2, _PIPX_VALUE)
            if j < len(words):
                p.name, p.words, target = _package_tool(words[j]), words[j:], j
                p.script_args = words[j + 1:]                   # `pipx run provision.py install --yes` is a script run
                if _base(words[j]) == "qa_guard.py":
                    p.guard_args = words[j + 1:]
        elif name == "uv" and _uv_run_module(words, i) is not None:       # `uv run -m MODULE ...` is `python -m MODULE ...`
            module = words[_uv_run_module(words, i)]                       # type: ignore[index]
            p.name = _base(module.split(".", 1)[0])
            p.module = module
            p.script_args = words[_uv_run_module(words, i) + 1:]           # type: ignore[operator]
            stem = module.rsplit(".", 1)[-1].lower()
            if stem + ".py" in CONSENT:
                p.consent_name = stem + ".py"
            elif stem == "qa_guard":
                p.guard_args = p.script_args
        elif name == "uv" and _uv_run_command(words, i) is not None:      # `uv run [options] COMMAND ...`
            i = _uv_run_command(words, i)  # type: ignore[assignment]
            continue
        elif name == "poetry" and _poetry_run_command(words, i) is not None:   # `poetry run COMMAND ...`
            i = _poetry_run_command(words, i)  # type: ignore[assignment]
            continue
        elif name == "uvx" or (name == "uv" and words[i + 1:i + 3] == ["tool", "run"]):
            j, _options = _scan_options(words, i + (1 if name == "uvx" else 3), _UVX_VALUE)
            if j < len(words):
                p.name, p.words, target = _package_tool(words[j]), words[j:], j
        elif _PYTHON_RE.fullmatch(name):
            program, script, module = _python(words, i)
            p.name = program
            if script is not None:
                p.script_args = words[script + 1:]
                p.module = module
                if module is not None:                           # `python -m codify write --yes` is `codify.py write --yes`
                    stem = module.rsplit(".", 1)[-1].lower()
                    if stem + ".py" in CONSENT:
                        p.consent_name = stem + ".py"
                    elif stem == "qa_guard":
                        p.guard_args = words[script + 1:]
                elif _base(words[script]) == "qa_guard.py":
                    p.guard_args = words[script + 1:]
        elif name in _ENGINES:
            _container(words, i, p)
        elif name in ("docker-compose", "podman-compose"):
            _compose(words, i + 1, p)
        elif name in ("kubectl", "oc"):
            _kubectl(words, i, p)
        elif name in _SHELLS:
            string = _shell_string(words, i)
            if string is not None:
                p.strings.append(string)
        elif name == "find":                                    # `find ... -exec CMD ;`: each CMD is a command
            p.children.extend(_exec_commands(words, i + 1))
        elif name in ("su", "script", "sg"):                    # `-c STRING`, `--command=STRING`: a shell string
            p.strings.extend(_command_strings(words, i + 1))
        elif name == _HOLE or name == "$":                      # the program is whatever a substitution printed
            p.unreadable = " ".join(words[i:])
        elif name == "ssh":
            j, options = _scan_options(words, i + 1, _SSH_VALUE)
            p.forward = _ssh_forwards(options)
            if j < len(words):                                  # words[j] is the host; ssh reads options after it too
                k, options = _scan_options(words, j + 1, _SSH_VALUE)
                p.forward = p.forward or _ssh_forwards(options)
                if k < len(words):
                    p.strings.append(" ".join(words[k:]))
        elif name == "nsc":                                     # `nsc [global options] ssh [options] INSTANCE [--] COMMAND...`: a remote shell, read like `ssh HOST COMMAND...`
            found, starts, carried = _nsc_ssh(words, i + 1)
            if found is None and "ssh" in words[i + 1:]:
                p.unreadable = " ".join(words[i:])              # the subcommand cannot be told: the human is asked
                p.forward = True
            elif found is not None:
                p.forward = p.forward or carried                # the agent forwarded to the instance, or an instance that is created and paid for by the call: the human confirms it
                texts, overflow = _nsc_strings(words, starts)
                p.strings.extend(texts)
                if overflow:                                    # more candidates than are read: the whole text is unreadable (a scanner named in it asks), and the human is asked in a project
                    p.unreadable = " ".join(words[i:])
                    p.forward = True
        if p.script_args is not None and (p.consent_name or p.name) == "remote.py":      # `remote.py exec --lease ID -- COMMAND` runs COMMAND on a leased machine: it is read as if it were typed here
            start = _remote_exec_start(p.script_args)
            start = None if start is None else _exec_program_start(p.script_args, start)
            if start is not None:
                p.via_remote = True
                p.remote_option = p.remote_option or (p.script_args[start] if len(p.script_args[start]) > 1 and p.script_args[start][0] == "-" else None)      # an option of `exec` the reader does not know: it is denied below, fail closed
                p.remote_stdin = _reads_script_from_stdin(p)         # what the segment answered with `remote.py` as its program (`python -m remote`, `npx python3 remote.py`): text fed to it is still read as a script
                if p.opaque is None:
                    p.opaque = words[i:]                             # the words `remote.py` took for its arguments: path words among them stay judged (never weaker than reading them as the script's)
                i = len(words) - len(p.script_args) + start
                p.script_args = p.guard_args = p.module = p.consent_name = None
                continue
        if target is not None and p.name is not None and _reread_program(p.name):
            words = words[:target] + [p.name] + words[target + 1:]   # the program a runner starts is read as if it were typed: a shell with its string, an interpreter with its module
            p.script_args = p.guard_args = p.module = None           # what the runner's own branch set (`pipx run`) is read again from the program
            p.via_runner = True
            i = target
            continue
        return p
    p.name, p.words = None, []
    p.unreadable = " ".join(words[i:])                          # a wrapper chain longer than the cap
    if any(_base(word) in _SHELLS or _base(word) in _SCRIPT_RUNNERS or _INTERPRETER_RE.fullmatch(_base(word)) for word in words[i:]):
        p.suspect = True                                        # ... and a shell or an interpreter in it reads standard input, a here-string or a pipe that nobody read: ask, never silent
    return p


def _walk_options(words: List[str], i: int, value_opts: FrozenSet[str], flag_opts: FrozenSet[str]
                  ) -> Tuple[int, List[Tuple[str, Optional[str], int, int]], bool]:
    """Leading options of `words[i:]` as `_scan_options` reads them, and whether one was met that is in neither table (a long option, or a letter
    of a short cluster). The caller does not trust what follows an unknown option. Linear."""
    found: List[Tuple[str, Optional[str], int, int]] = []
    unknown = False
    while i < len(words):
        word = words[i]
        if word == "--":
            return i + 1, found, unknown
        if not word.startswith("-") or word == "-":
            return i, found, unknown
        if word.startswith("--"):
            name, eq, value = word.partition("=")
            known = name in value_opts or name in flag_opts
            if eq and name not in value_opts and value.lower() not in ("true", "false"):
                known = False                                 # a value given to an option that takes none: the reader cannot place what follows
            unknown = unknown or not known
            if eq:
                found.append((name, value, i, i + 1))
                i += 1
            elif name in value_opts:
                found.append((name, words[i + 1] if i + 1 < len(words) else None, i, i + 2))
                i += 2
            else:
                found.append((name, None, i, i + 1))
                i += 1
            continue
        if word in value_opts:
            found.append((word, words[i + 1] if i + 1 < len(words) else None, i, i + 2))
            i += 2
            continue
        for k in range(1, len(word)):
            letter = "-" + word[k]
            if letter in value_opts:
                if k + 1 < len(word):
                    found.append((letter, word[k + 1:], i, i + 1))
                    i += 1
                else:
                    found.append((letter, words[i + 1] if i + 1 < len(words) else None, i, i + 2))
                    i += 2
                break
            unknown = unknown or letter not in flag_opts
        else:
            i += 1
    return i, found, unknown


def _image_name(word: str) -> str:
    """The last path component of a container image reference, without its `@digest` and `:tag`, lower case."""
    return word.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0].lower()


def _distrust(p: _Peel, words: List[str]) -> None:
    """A container command whose options the reader could not place (an option that no table lists, a subcommand out of reach): look at every word.

    A word that is a scanner's name, or an image of one (`name:tag`, `@digest`, any registry path), makes the segment start that scanner: denied
    for a distinctive name, asked about for an ordinary word (`st`, `k6`); a text that names a distinctive scanner anywhere asks. Linear."""
    text = " ".join(words)
    p.unreadable = text if p.unreadable is None else p.unreadable + "\n" + text
    for word in words:
        if _URL_RE.match(word):
            continue
        for name in (_base(word), _image_name(word)):
            if name in ATTACK_TOOLS or name in ZAP_IMAGES:
                if name in AMBIGUOUS_NAMES:
                    p.suspect = True
                elif p.image not in ATTACK_TOOLS and p.image not in ZAP_IMAGES:
                    p.image = name


def _engine_run(words: List[str], start: int, p: _Peel, value_opts: FrozenSet[str], flag_opts: FrozenSet[str], nested: bool = False) -> None:
    """`[options] IMAGE [COMMAND...]` of `run`/`create` (and of `compose run`, where the image is the service)."""
    j, options, unknown = _walk_options(words, start, value_opts, flag_opts)
    entrypoint = None
    for option, value, _first, _after in options:
        if option == "--entrypoint" and value:
            entrypoint = value
    if j < len(words):
        image = _image_name(words[j])
        if not (p.image in ATTACK_TOOLS or p.image in ZAP_IMAGES) or image in ATTACK_TOOLS or image in ZAP_IMAGES:
            p.image = image                          # another reading of the same command (see `--rootfs`) never hides a scanner image already found
        command = words[j + 1:]
        if entrypoint:
            p.children.append([entrypoint] + command)
        if command:
            p.children.append(command)
    if not nested and any(option == "--rootfs" for option, _value, _first, _after in options):
        # podman and nerdctl: `--rootfs` is a flag, and the word after it is the root file system, where options stop. Docker has no such flag,
        # and the first wave read that word as the option's value: every such reading is kept (the word skipped, the rest read as options,
        # image and command), so a form that was denied stays denied, and every word after it is looked at as well. Every occurrence is read, not
        # only those before the first path (`--rootfs /a --rootfs /b IMAGE sh -c 'nuclei ...'`), the first `_MAX_ROOTFS_PASSES` of them; the rest
        # reach the look at every word below.
        passes = 0
        for index in range(start, len(words)):
            if words[index] == "--rootfs" or words[index].startswith("--rootfs="):
                if passes >= _MAX_ROOTFS_PASSES:
                    break
                passes += 1
                _check_deadline()
                _engine_run(words, index + 2, p, value_opts, flag_opts, True)
                if words[index] != "--rootfs":                   # `--rootfs=/r` carries its own path: the command may start right after it
                    _engine_run(words, index + 1, p, value_opts, flag_opts, True)
        _distrust(p, words[start:])
    if unknown:
        _distrust(p, words[start:])


def _engine_exec(words: List[str], start: int, p: _Peel) -> None:
    """`exec [options] CONTAINER COMMAND [ARG...]` (and `compose exec [options] SERVICE COMMAND...`): the command is read like any other. `exec` has no
    `--rootfs` (it is a flag of `run` in podman and nerdctl): there it is an option the reader does not know, so it looks at every word."""
    j, _options, unknown = _walk_options(words, start, _EXEC_VALUE, _EXEC_FLAGS_KNOWN)
    if j + 1 < len(words):
        p.children.append(words[j + 1:])
    if unknown:
        _distrust(p, words[start:])


def _compose(words: List[str], start: int, p: _Peel) -> None:
    """`compose [options] run|exec ...` (after `docker`, or `docker-compose` as the program)."""
    j, _options = _scan_options(words, start, _COMPOSE_VALUE)
    if j < len(words) and words[j] == "run":
        _engine_run(words, j + 1, p, _COMPOSE_RUN_VALUE, _DOCKER_FLAGS)
    elif j < len(words) and words[j] == "exec":
        _engine_exec(words, j + 1, p)
    elif j < len(words) and words[j] in _COMPOSE_STARTERS:
        _distrust(p, words[j + 1:])                       # `compose up nuclei`: a service named like a scanner starts it (the image is in the file)
    elif any(word in ("run", "exec") for word in words[j:]):
        _distrust(p, words[j:])


def _container(words: List[str], i: int, p: _Peel) -> None:
    """`docker|podman|nerdctl [options] [container] run|create|exec|compose ...`."""
    j, _options = _scan_options(words, i + 1, _DOCKER_GLOBAL_VALUE)
    if j < len(words) and words[j] == "container":
        j += 1
    if j >= len(words):
        return
    sub = words[j]
    if sub in ("run", "create"):
        _engine_run(words, j + 1, p, _DOCKER_VALUE, _DOCKER_FLAGS)
    elif sub == "exec":
        _engine_exec(words, j + 1, p)
    elif sub == "compose":
        _compose(words, j + 1, p)
    elif sub == "machine" and j + 1 < len(words) and words[j + 1] == "ssh":
        _distrust(p, words[j + 2:])                       # `podman machine ssh [NAME] COMMAND...`: the machine's name is optional, so every word counts
    elif any(word in ("run", "create", "exec", "compose") for word in words[j:]):      # a global option the table lacks put the subcommand out of reach
        _distrust(p, words[j:])


def _kubectl(words: List[str], i: int, p: _Peel) -> None:
    """`kubectl|oc ... exec|run|debug|attach ... [--image IMAGE] -- COMMAND`: the command after `--` and the image are read."""
    rest = words[i + 1:]
    if not any(word in _KUBECTL_WORDS for word in rest):
        return
    if "--" in rest:
        cut = i + 1 + rest.index("--")
        if cut + 1 < len(words):
            p.children.append(words[cut + 1:])
        head = words[i + 1:cut]
    else:
        head = rest
        if "exec" in head or "rsh" in head:                   # the old form without `--` (`oc rsh POD COMMAND`): the command is not marked, so every word counts
            _distrust(p, head)
    for index, word in enumerate(head):
        image = word[len("--image="):] if word.startswith("--image=") else (head[index + 1] if word == "--image" and index + 1 < len(head) else None)
        if image:
            p.image = _image_name(image)


def _command_option(word: str) -> Optional[str]:
    """None when `word` is not the command option of `su`, `script` or `flock`; else the value attached to it.

    Same rules as `tools._command_option`: `-c`, `--command`, `--command=STRING` and a cluster of letters that
    holds a `c` (`-qc`, `-cSTRING`). The value is "" when the next word is the value.
    """
    if word == "--command":
        return ""
    if word.startswith("--command="):
        return word[len("--command="):]
    if len(word) > 1 and word[0] == "-" and word[1:].isalpha() and "c" in word:
        return word[word.index("c") + 1:]
    return None


def _command_strings(words: List[str], start: int) -> List[str]:
    """The command strings given to `su` or `script` by their command option, wherever it stands."""
    strings: List[str] = []
    k = start
    while k < len(words):
        attached = _command_option(words[k])
        if attached is None:
            k += 1
        elif attached:
            strings.append(attached)
            k += 1
        else:
            strings.append(words[k + 1] if k + 1 < len(words) else "")
            k += 2
    return strings


def _exec_commands(words: List[str], start: int) -> List[List[str]]:
    """The commands after each `-exec`, `-execdir`, `-ok` and `-okdir` of a `find`, up to their `;` or `{} +`."""
    commands: List[List[str]] = []
    for k in range(start, len(words)):
        if words[k] not in _EXEC_FLAGS:
            continue
        end = k + 1
        while end < len(words) and not (words[end] == ";" or (words[end] == "+" and words[end - 1] == "{}")):
            end += 1
        if end > k + 1:
            commands.append(words[k + 1:end])
        if len(commands) >= _MAX_UNWRAP:
            break
    return commands


def _guard_subcommand(p: _Peel) -> Optional[List[str]]:
    """The first two words after `qa_guard.py [--root DIR]` when python runs the guard, else None."""
    args = p.guard_args
    if args is None:
        return None
    k = 0
    while k < len(args) and (args[k] == "--root" or args[k].startswith("--root=")):
        k += 2 if args[k] == "--root" else 1
    return args[k:k + 2]


class _Scan:
    """Every segment of a command, the commands inside it, and the texts that could not be read."""

    def __init__(self) -> None:
        self.segments: List[List[str]] = []
        self.peels: List[_Peel] = []
        self.unreadable: List[str] = []
        self.scanner_line = False            # text that is not run (a heredoc body, what the reader could not finish) names a scanner
        self.consent_line = False            # a heredoc text body has a line that is a consent command
        self.paid_line = False               # text that is run by a shell the hook could not read (a pipe into a shell, a body, the rest past the unwrap cap) rents a paid machine
        self.dev_line = False                # a pipeline feeds a shell text that names a developer tool (`echo 'adb shell ...' | sh`)


def _scanner_word(word: str) -> bool:
    name = _base(word)
    return name in ATTACK_TOOLS or name in ZAP_IMAGES


def _mentions_dev_tool(text: str) -> bool:
    """Whether a developer tool name (`DEV_TOOLS`) stands anywhere in `text`, read as `_mentions_scanner` reads a scanner."""
    return any(_base(word) in DEV_TOOLS for variant in _text_variants(text) for word in _NAMES_SPLIT_RE.split(variant) if word)


def _mentions_scanner(text: str) -> bool:
    """Whether a scanner name (an ambiguous one too) stands anywhere in `text`; a typed escape of a line break or a semicolon (`\\n`,
    `\\x0a`, `\\012`, `\\u000a`, `\\073`) counts as one."""
    return any(_scanner_word(word) for variant in _text_variants(text) for word in _NAMES_SPLIT_RE.split(variant) if word) or _mentions_scan_script(text)


def _guarded_command(p: _Peel) -> Optional[List[str]]:
    """The command after the `--` of `qa_guard.py [--root DIR] run ... -- COMMAND`, else None."""
    sub = _guard_subcommand(p)
    if sub is None or sub[:1] != ["run"] or p.guard_args is None or "--" not in p.guard_args:
        return None
    command = p.guard_args[p.guard_args.index("--") + 1:]
    return command or None


def _consent_command(p: _Peel, depth: int = 0) -> bool:
    """Whether a segment is `python SCRIPT [--root DIR] SUBCOMMAND ...` with `--yes` as a word of its own.

    SCRIPT is a key of `CONSENT` (or a module of that name: `python -m codify`) and SUBCOMMAND is its value:
    the first word after the script once its `--root VALUE` or `--root=VALUE` is skipped. `--yes` counts as one whole argument
    after quote removal. The command a guarded run wraps (`qa_guard.py run ... -- COMMAND`) is read the same way: the guard
    runs the command, so the consent it carries is as real as when typed alone.
    """
    wrapped = _guarded_command(p)
    if wrapped is not None:
        if depth >= _MAX_UNWRAP:
            return True                                         # nested deeper than the cap: the human decides
        try:
            return _consent_command(_peel(wrapped, [4 * len(wrapped) + 4096]), depth + 1)
        except _Budget:
            return True
    name = p.consent_name or p.name
    if name is None or p.script_args is None or name not in CONSENT:
        return False
    args = p.script_args
    k = 0
    while k < len(args) and (args[k] == "--root" or args[k].startswith("--root=")):
        k += 2 if args[k] == "--root" else 1
    return k < len(args) and args[k] in CONSENT[name] and "--yes" in args[k + 1:]


# A paid machine is created by `lease.py create --yes` alone. Every other way to rent one asks: the `nsc` and `scw` CLIs with a `create` or `run` word, and an HTTP client that writes to the
# API of Scaleway or Namespace (a read, a plain GET, stays silent).
_PAID_CLI = frozenset(("nsc", "scw"))
_PAID_VERBS = frozenset(("create", "run"))
_PAID_HTTP = frozenset(("curl", "wget", "http", "https", "xh", "xhs", "httpie", "wget2", "aria2c"))
_PAID_HOST_RE = re.compile(r"(?:^|[/@.])(?:scaleway\.com|namespace\.so|namespacelabs\.(?:com|net|cloud|dev))(?:[:/?#\s\"']|$)", re.IGNORECASE)
_HTTP_METHOD_WORDS = frozenset(("post", "put", "patch", "delete"))
_HTTP_BODY_OPTIONS = ("-d", "--data", "--data-raw", "--data-binary", "--data-ascii", "--data-urlencode", "--json", "-F", "--form", "--form-string", "-T", "--upload-file",
                      "--post-data", "--post-file", "--body-data", "--body-file", "--method")
_HTTP_METHOD_OPTIONS = ("-X", "--request", "--method")


def _http_writes(words: List[str]) -> bool:
    """Whether the words of an HTTP client command send a body or name a method other than GET and HEAD (`-X POST`, `-XPOST`, `--request=DELETE`, `--method=POST`, `-d`, `--data*`, `--json`, `-F`,
    `--post-data`, a bare `POST` word of httpie). A shell variable or a glued short option is read as typed; a method nobody can read is a write."""
    for i, word in enumerate(words):
        lowered = word.lower()
        if lowered in _HTTP_METHOD_WORDS:
            return True
        for option in _HTTP_METHOD_OPTIONS:
            if word == option or (option.startswith("--") and word.startswith(option + "=")) or (not option.startswith("--") and word.startswith(option) and word != option):
                value = words[i + 1] if word == option and i + 1 < len(words) else word[len(option):].lstrip("=")
                if value.upper() not in ("GET", "HEAD", "OPTIONS"):
                    return True
        if len(word) > 2 and word[0] == "-" and word[1] != "-" and word[1:].isalpha():          # a cluster of short options: `-sSd`, `-sXPOST`, `-sXDELETE`, `-XGET`
            cut = word.find("X")                                          # `X` takes the rest of the word (or the next word) as the method: its letters are not options (`-XGET` is no `-T`)
            if any(letter in "dFT" for letter in (word[1:] if cut < 0 else word[1:cut])):
                return True
            if cut >= 0:
                tail = word[cut + 1:] or (words[i + 1] if i + 1 < len(words) else "")
                if tail.upper() not in ("GET", "HEAD", "OPTIONS"):
                    return True
        for option in _HTTP_BODY_OPTIONS:
            if word == option or (option.startswith("--") and word.startswith(option + "=")) or (not option.startswith("--") and len(option) == 2 and word.startswith(option)):
                return True
    return False


def _paid_command(p: _Peel, depth: int = 0) -> bool:
    """Whether a segment rents a paid machine or writes to a provider's API by hand: `nsc` or `scw` with a `create` or `run` word anywhere after it (`nsc create`, `nsc run`, `nsc cluster create`,
    `scw apple-silicon server create`, `scw elastic-metal server create`; a word of the device side after `ssh` counts too, which only asks more), or `curl`, `wget`, `http`, `https`, `xh` that names
    `api.scaleway.com` (or a Namespace host) and sends a body or a method other than GET. The command a guarded run wraps is read the same way."""
    wrapped = _guarded_command(p)
    if wrapped is not None:
        if depth >= _MAX_UNWRAP:
            return True
        try:
            return _paid_command(_peel(wrapped, [4 * len(wrapped) + 4096]), depth + 1)
        except _Budget:
            return True
    if p.unreadable is not None and _paid_text(p.unreadable):
        return True                                           # the rest of a chain past the unwrap cap, or a string the hook could not unpack: read as flat text
    if p.name is None:
        return False
    name = _base(p.name)
    words = p.words[1:] if p.words else []
    if name in _PAID_CLI:
        return any(word in _PAID_VERBS for word in words)
    if name in _PAID_HTTP:
        return any(_PAID_HOST_RE.search(word) for word in words) and _http_writes(words)
    return False


_PAID_SPLIT_RE = re.compile(r"[\s;&|()<>`'\"\\]+")        # `/`, `:`, `?`, `=` and `$` stay in a word: a URL is one word


class _PaidText:
    """A flat reading of text that a shell may run and the hook could not parse as commands (the rest of a chain past the unwrap cap, what a pipe feeds a shell, a text the tokenizer stopped
    on): `nsc` or `scw` followed anywhere by a `create` or `run` word, or an HTTP client next to a paid provider's host and a word that writes (`_http_writes`). The text is read as typed and
    as `echo -e`, `printf` and `printf %b` decode it. Feed it the words of a command or a whole text; the flags only grow, so one object can read a whole pipeline. Linear."""

    def __init__(self) -> None:
        self.cli = self.http = self.host = self.hit = False

    def feed(self, words: List[str]) -> bool:
        tokens: List[str] = []                       # whole words, URLs and `-X POST` pairs intact
        for word in words:
            for view in _text_variants(word):
                tokens.extend(token for token in _PAID_SPLIT_RE.split(view) if token)
                for name in _NAMES_SPLIT_RE.split(view):          # `X=nsc create`, `$(nsc create)`: a program name is a word of its own
                    if not name:
                        continue
                    if _base(name) in _PAID_CLI:
                        self.cli = True
                    elif self.cli and name in _PAID_VERBS:
                        self.hit = True
                    if _base(name) in _PAID_HTTP:
                        self.http = True
        for token in tokens:
            if _PAID_HOST_RE.search(token) is not None:
                self.host = True
        if self.http and self.host and not self.hit and _http_writes(tokens):
            self.hit = True
        return self.hit


def _paid_text(text: str) -> bool:
    """Whether `text`, read flat (`_PaidText`), rents a paid machine or writes to a provider's API."""
    return _PaidText().feed([text])


def _mentions_paid(text: str) -> bool:
    """Whether a paid CLI or an HTTP client (`_PAID_CLI`, `_PAID_HTTP`) stands anywhere in `text`, read as `_mentions_scanner` reads a scanner."""
    return any(_base(word) in _PAID_CLI or _base(word) in _PAID_HTTP for variant in _text_variants(text) for word in _NAMES_SPLIT_RE.split(variant) if word)


# The programs whose heredoc body is text, not a script: `cat` and `tee` write it to a file or to the output, `git commit -F -` and `gh ... --body-file -` take it as a message. A body whose owner is
# anything else (`ssh host <<EOF`, `sh - <<EOF`, an interpreter, a program the hook does not know) is read as commands, and so is every body when the command also holds something that can run text
# (`_may_run_text`): the text may reach it through a pipe, a substitution, a process substitution or a file that the same command runs. A body that is written to a file by itself and run by a later
# command (`cat > x.sh <<'EOF'` now, `sh x.sh` in another call) is read only as far as the hook can see: a known gap, not a promise.
_LITERAL_OWNERS = frozenset(("cat", "tee", "git", "gh"))
_TEXT_RUNNERS = frozenset(("eval", "source", ".", "ssh", "xargs", "docker", "podman", "kubectl", "oc", "lxc", "lxc-attach", "ctr", "nerdctl", "crictl", "machinectl", "systemd-nspawn", "chroot",
                           "su", "sg", "script", "watch", "at", "batch", "parallel", "find", "awk", "gawk", "mawk", "make", "expect", "tclsh", "pkexec", "nsenter", "unshare", "bwrap", "setpriv"))


def _may_run_text(p: _Peel, nested: bool = False) -> bool:
    """Whether a segment is, or may be, a program that runs text it is given: a shell, an interpreter, `eval`, `source`, `ssh`, a container or a launcher of commands, a word that is an expansion
    (`$x`, a substitution), a command the reader could not unpack, or one that carries a command string or a container command of its own. Fail closed: what is not on the list of literal owners
    and may run text is read. In a text that is itself a substitution (`nested`), the lone `$` that opens it is no command."""
    if nested and p.words == ["$"]:
        return False
    if p.unreadable is not None or p.strings or p.children:
        return True
    name = p.name
    if name is None:
        return bool(p.words) and ("$" in p.words[0] or "`" in p.words[0])
    return (name in _SHELLS or name in _TEXT_RUNNERS or name in _SCRIPT_RUNNERS or _INTERPRETER_RE.fullmatch(name) is not None or _PYTHON_RE.fullmatch(name) is not None
            or "$" in name or "`" in name or name.startswith("("))


# `git` and `gh` own a literal body (a commit or PR message) until something makes one of them run text: an alias that starts with `!` is a shell command (`git -c 'alias.x=!sh' x <<EOF`,
# `git config alias.x '!sh'`, the same through `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_n` and `GIT_CONFIG_VALUE_n`, `GIT_CONFIG_PARAMETERS`, or `gh alias set x '!sh'` and then `gh x <<EOF`).
# Such a command counts as a text runner for the whole call, as `ssh` and `eval` do (`_may_run_text`). An alias set by an earlier call is not seen: a known gap, not chased.
_GIT_CONFIG_ENV_RE = re.compile(r"GIT_CONFIG_(KEY_[0-9]+|VALUE_[0-9]+|PARAMETERS)=(.*)", re.DOTALL)


def _alias_runs_text(words: List[str], p: _Peel) -> bool:
    """Whether a segment sets or uses a `git` or `gh` alias that can run a shell command: a `GIT_CONFIG_*` assignment word anywhere in it (`env`, `export` and a prefix included) whose key
    starts `alias.` or whose value starts with `!`; a `git` command with a word that starts `alias.`, `-calias.` or `--config-env=alias.`, or one with `=!` in it (`-c core.pager=!sh`); a `gh alias set`
    or `gh alias import`. Linear."""
    for word in words:
        match = _GIT_CONFIG_ENV_RE.fullmatch(word) if "GIT_CONFIG_" in word else None
        if match is not None:
            kind, value = match.group(1), match.group(2).lower()
            if (kind.startswith("KEY_") and value.startswith("alias.")) or (kind.startswith("VALUE_") and value.startswith("!")) or (kind == "PARAMETERS" and ("alias." in value or "!" in value)):
                return True
    if p.name == "git":
        for word in p.words[1:]:
            low = word.lower()
            if low.startswith(("alias.", "-calias.", "--config-env=alias.")) or "=!" in low:
                return True
    if p.name == "gh":
        rest = p.words[1:4]
        return "alias" in rest and any(word in ("set", "import") for word in rest)
    return False


def _body_has_paid_line(body: str, budget: List[int]) -> bool:
    """Whether a line of a heredoc body that may be run as a script (see `_LITERAL_OWNERS`) is a command whose program is a paid CLI with a paid verb, or an HTTP client that writes to a paid API: each
    line that names one is read as a command line. A body that only a literal owner holds and nothing in the command runs is text and is never read here (its substitutions, when the delimiter is
    not quoted, are read as commands by the tokenizer). Each line read is charged, so that many lines cost the budget and not the clock."""
    _charge(budget, len(body))
    if not _mentions_paid(body):
        return False
    for line in body.split("\n"):
        if _mentions_paid(line):
            _charge(budget, len(line) + 64)
            if any(_paid_command(peel) for peel in _scan(line, False).peels):
                return True
    return False


def _body_has_consent_line(body: str, budget: List[int]) -> bool:
    """Whether a line of a heredoc text body is a consent command (the scanner rule's reading of a body that is not run)."""
    _charge(budget, len(body))
    if not any(_base(word) in CONSENT for word in _NAMES_SPLIT_RE.split(body) if word):
        return False
    for line in body.split("\n"):
        if any(_base(word) in CONSENT for word in _NAMES_SPLIT_RE.split(line) if word):
            if any(_consent_command(peel) for peel in _scan(line, False).peels):
                return True
    return False


def _body_has_scanner_line(body: str, budget: List[int], blind: bool = False) -> bool:
    """Whether a line of a heredoc text body starts, after the usual wrappers, with a scanner (ambiguous names too).

    Misreading a `<<` as a heredoc can only turn the lines after it into such a body, so those lines still ask.
    A line with an open quote is read word by word. With `blind`, a `#` is no comment in any line (text the reader could
    not finish). Linear: each line is read once.
    """
    _charge(budget, len(body))
    if not _mentions_scanner(body):
        return False
    for line in body.split("\n"):
        if not _mentions_scanner(line):
            continue
        scan = _scan(line, False, blind)
        if _direct_attack(scan) is not None:
            return True
        if scan.unreadable:
            try:
                peel = _peel(line.split(), [4 * len(line) + 4096])
            except _Budget:
                return True
            if peel.name in ATTACK_TOOLS or (peel.image is not None and (peel.image in ATTACK_TOOLS or peel.image in ZAP_IMAGES)):
                return True
    return False


def _reads_stdin(words: List[str]) -> bool:
    """Whether the shell `words[0]` reads its script from standard input: no `-c`, and no script file unless `-s`."""
    rest: List[str] = []
    skip = False
    for index in range(1, len(words)):                      # a redirection, its target and its fd number are not arguments
        word = words[index]
        if skip:
            skip = False
        elif word and word.strip("<>") == "":
            skip = True
        elif not (word.isdigit() and index + 1 < len(words) and words[index + 1].strip("<>") == ""):
            rest.append(word)
    j = 0
    option_s = False
    while j < len(rest):
        word = rest[j]
        if word == "--":
            j += 1
            break
        if len(word) < 2 or word[0] not in "-+":
            break
        if word in _SHELL_VALUE:
            j += 2
            continue
        if word[0] == "-" and not word.startswith("--"):
            if "c" in word[1:]:
                return False
            option_s = option_s or "s" in word[1:]
            if word[-1] in "oO":
                j += 1
        j += 1
    return option_s or j >= len(rest)


def _gives_code_option(words: List[str]) -> bool:
    """Whether the interpreter's own options (the words after `words[0]`, up to `--`, a lone `-` (the script is standard input), `-m` or the first word that is no option) carry a `-c`:
    the code is then given, and a `-config` that follows a script name is the script's argument and no such option. `-m MODULE` (also `-msh` and a cluster that holds the `m`, as `-Bm`)
    takes the rest of the line as the module's arguments, so a `-c` after it gives the interpreter no code: the scan stops there, as it does at a word that is no option."""
    for word in words[1:]:
        if word in ("--", "-") or not word.startswith("-"):
            return False
        if word.startswith("-c"):
            return True
        if not word.startswith("--") and _cluster_runs_module(word):
            return False
    return False


def _cluster_runs_module(word: str) -> bool:
    """Whether a single-dash option word of Python holds the `m` that runs a module (`-m`, `-msh`, `-Bm`): the letters are read in order, and the rest of the word after a
    letter that takes its value attached (`-Xfrozen_modules=off`, `-Wmodule`) is that value, no option."""
    for letter in word[1:]:
        if letter == "m":
            return True
        if letter in "WXQ":
            return False
    return False


def _reads_script_from_stdin(peel: _Peel) -> bool:
    """Whether a segment is a shell, or `python`, that takes its program from standard input."""
    if peel.remote_stdin:                            # `python -m remote exec ...`: the module read standard input as a script before `remote.py exec` was read through
        return True
    if peel.via_runner and peel.words and _PYTHON_RE.fullmatch(_base(peel.words[0])):
        # a Python that a package runner starts (`npx python3 script.py <<< TEXT`) asks whenever text is fed to it and it has no `-c` code: the runner may start another program
        # than the one that is read, and the reader has never judged such a script (the answer at 1ccacf14, kept)
        return not _gives_code_option(peel.words)
    if peel.module is not None:                      # `python -m MODULE` runs the module; `code`, `pdb`, `runpy` and the like execute standard input (a module named like a shell is no shell)
        return peel.module.lower() not in STDIN_SAFE_MODULES
    if peel.name in _SHELLS:
        return _reads_stdin(peel.words)
    if peel.name is not None and _PYTHON_RE.fullmatch(peel.name):
        return peel.script_args is None and not any(word.startswith("-c") and not word.startswith("--")
                                                    for word in peel.words[1:])
    return False


def _container_reads_stdin(peel: _Peel, budget: List[int], shells_only: bool) -> bool:
    """Whether a command a segment hands to a container or a remote host (`docker run -i alpine sh`, `docker exec -i c sh`, `kubectl exec -i p -- sh`) is a
    shell, or with `shells_only` False also `python`, that takes its program from standard input: the text the segment's here-string, heredoc or pipe
    feeds it is then a script, read as the shell inside the container reads it. Every child command is peeled once, charged."""
    for child in peel.children:
        _charge(budget, len(child) + 1)
        inner = _peel(child, budget)
        if inner.name in _SHELLS and _reads_stdin(inner.words):
            return True
        if not shells_only and _reads_script_from_stdin(inner):
            return True
    return False


def _scan(command: str, net: bool = True, blind: bool = False) -> _Scan:
    """Read `command`. With `net`, a text the tokenizer stops on (an unclosed quote, group or trailing backslash) is
    also read line by line like a heredoc text body, comments ignored: a line that starts with a scanner asks."""
    result = _Scan()
    budget = [8 * len(command) + 4096]
    queue: Deque[Tuple[str, object, int]] = deque([("text", command, 0)])
    runs_text = False                                      # something in the command (any depth) may run text it is given: then every heredoc body is read
    candidates: List[Tuple[str, Optional[str]]] = []      # the heredoc bodies that no shell is known to run, with the program that owns each: read for paid commands once the whole command is known
    try:
        while queue:
            _check_deadline()
            kind, payload, depth = queue.popleft()
            if depth > _MAX_UNWRAP:
                deep = payload if isinstance(payload, str) else " ".join(payload)
                result.unreadable.append(deep)  # type: ignore[arg-type]
                result.paid_line = result.paid_line or _paid_text(deep)  # type: ignore[arg-type]
                continue
            if kind == "text":
                found, extras, bodies, unclosed, rest = _split(payload, budget, not blind)   # type: ignore[arg-type]
                if rest is not None or (unclosed and net):    # bash refuses such a text: what it would run is unknown
                    result.unreadable.append(payload)         # type: ignore[arg-type]
                    if net and not result.paid_line:
                        _charge(budget, len(payload))             # type: ignore[arg-type]
                        result.paid_line = _paid_text(payload if rest is None else rest)   # type: ignore[arg-type]
                    if net and not result.scanner_line:
                        # the segments read before the stop keep their decision (below); the text left unread asks on
                        # any scanner name in it, and every line of the whole text that starts with one asks
                        unread = payload if rest is None else rest
                        if _mentions_scanner(unread) or _body_has_scanner_line(payload, budget, True):   # type: ignore[arg-type]
                            result.scanner_line = True
                for extra in extras:
                    queue.append(("text", extra, depth + 1))
            else:
                found, bodies = [payload], []                 # type: ignore[list-item]
            peeled: Dict[int, _Peel] = {}
            reads_stdin: Dict[int, bool] = {}                  # per segment, computed once: what the here-strings and pipes ask
            reads_shell: Dict[int, bool] = {}

            def stdin_script(words: List[str]) -> bool:
                """Whether the segment is a shell or `python` that takes its program from standard input (once per segment, charged)."""
                key = id(words)
                if key not in reads_stdin:
                    _charge(budget, len(words) + 1)
                    peel = peeled.get(key)
                    reads_stdin[key] = peel is not None and (_reads_script_from_stdin(peel) or _container_reads_stdin(peel, budget, False))
                return reads_stdin[key]

            def stdin_shell(words: List[str]) -> bool:
                key = id(words)
                if key not in reads_shell:
                    _charge(budget, len(words) + 1)
                    peel = peeled.get(key)
                    reads_shell[key] = peel is not None and ((peel.name in _SHELLS and _reads_stdin(peel.words))
                                                             or _container_reads_stdin(peel, budget, True))
                return reads_shell[key]
            for words in found:
                _charge(budget, len(words) + 1)
                peel = _peel(words, budget)
                peeled[id(words)] = peel
                runs_text = runs_text or _may_run_text(peel, depth > 0 and kind == "text") or _alias_runs_text(words, peel)
                result.segments.append(words)
                result.peels.append(peel)
                if peel.unreadable is not None:
                    result.unreadable.append(peel.unreadable)
                for child in peel.children:
                    queue.append(("words", child, depth + 1))
                for string in peel.strings:
                    queue.append(("text", string, depth + 1))
            for words in found:                                # a here-string is a body that follows its `<<<`
                for index in range(len(words) - 1):
                    if words[index] == "<<<" and isinstance(words[index + 1], str) and stdin_script(words):
                        bodies.append((words[index + 1], words))
            chain_scanner = chain_consent = chain_dev = False  # what the pipeline to the left of a `|` names (linear: one pass)
            chain_paid = _PaidText()
            for words in found:                                # a stdin-reading shell or python at the end of a pipe
                if words == [_HOLE]:                           # the command word a bare backtick pair stands for (plan 5): it joins no chain and cuts none, as before it had a segment
                    continue
                if not isinstance(words, _Piped):
                    chain_scanner = chain_consent = chain_dev = False
                    chain_paid = _PaidText()
                elif stdin_script(words):
                    result.scanner_line = result.scanner_line or chain_scanner
                    result.consent_line = result.consent_line or chain_consent
                    result.dev_line = result.dev_line or chain_dev
                    result.paid_line = result.paid_line or chain_paid.hit
                # every word counts, the plugin's own importers included: nothing that a pipe feeds to a shell is data (the words of a
                # parsed command are never what decides it; only this pipeline-to-shell check and the unreadable texts read them as text)
                _charge(budget, len(words) + 1)
                chain_paid.feed(words)
                for word in words:
                    chain_scanner = chain_scanner or _mentions_scanner(word)
                    chain_dev = chain_dev or _mentions_dev_tool(word)
                    chain_consent = chain_consent or any(
                        _base(piece) in CONSENT for piece in _NAMES_SPLIT_RE.split(word) if piece)
            known_shell: Dict[int, bool] = {}                  # per segment, computed once: the shell the hook has always read (the segment's own program)

            def own_shell(words: List[str]) -> bool:
                key = id(words)
                if key not in known_shell:
                    _charge(budget, len(words) + 1)
                    peel = peeled.get(key)
                    known_shell[key] = peel is not None and peel.opaque is None and peel.name in _SHELLS and _reads_stdin(peel.words)
                return known_shell[key]
            for body, owner in bodies:                        # a shell reads its script from its heredoc; others get text
                shell = stdin_shell(owner)
                if shell:
                    queue.append(("text", body, depth + 1))
                # a text that no shell is known to run is read for scanner names; so is a text that a shell reads only by a reading the hook did not make
                # before plan 4 (a launcher it did not know, a shell inside a container), because that text asked before and must never be judged less
                owner_peel = peeled.get(id(owner))
                if not shell or not own_shell(owner) or (owner_peel is not None and (owner_peel.via_runner or owner_peel.via_remote)):      # a program a package runner or `remote.py exec` started: its text is read as before the re-read too
                    result.unreadable.append(body)
                    if not result.scanner_line and _body_has_scanner_line(body, budget):
                        result.scanner_line = True
                    if not result.consent_line and _body_has_consent_line(body, budget):
                        result.consent_line = True
                    peel = peeled.get(id(owner))
                    candidates.append((body, None if peel is None or peel.via_remote else peel.name))        # `remote.py` is no literal owner: a paid line in the text it was fed is read, as before the re-read
        if candidates and not result.paid_line:
            for body, owner in candidates:
                if (runs_text or _base(owner or "") not in _LITERAL_OWNERS) and _body_has_paid_line(body, budget):
                    result.paid_line = True
                    break
    except _Budget:
        result.unreadable.append(command)
        result.scanner_line = result.scanner_line or _mentions_scanner(command)      # a blown budget never lowers a class: a scanner or a developer tool the text names is still asked about
        result.dev_line = result.dev_line or _mentions_dev_tool(command)
        result.paid_line = result.paid_line or _paid_text(command)
    return result


def segments(command: str) -> List[List[str]]:
    """The segments of `command`, including those of every command string and container command inside it.

    An unparseable command gives no segments for the part that cannot be read.
    """
    return _scan(command).segments


# --- the two questions ------------------------------------------------------------------------------


def _guard_run(peel: _Peel) -> bool:
    sub = _guard_subcommand(peel)
    return sub is not None and sub[:1] == ["run"]


# The plugin's own scripts whose `exec` sends traffic (`tools.TG_EXEC_CLASS`, the same names and the same word): `tg_http.py exec` sends active traffic, `tg_user.py exec` sends a message as the
# test user. A hand start is denied as a scanner is. Their `run`, `judge` and `op` are not.
_SCAN_SCRIPT_NAMES: FrozenSet[str] = frozenset(("tg_http.py", "tg_http", "tg_user.py", "tg_user"))
_SCAN_SCRIPT_MESSAGE = "tg_http.py exec or tg_user.py exec"
_REMOTE_OPTION = "a command that starts with an option behind `remote.py exec` (the machine's `exec` would read it as one)"


def _module_places(words: Sequence[str]) -> List[int]:
    """The indexes of the words that hold a module named `tg_http` (its last dotted segment): `-m MODULE`, `-mMODULE`, a cluster (`-Imtg_http`, `-uBm tg_http`: letters read left to right, `m` takes the rest of
    the word or the next word, `c`, `W` and `X` end the reading), `--module MODULE` and `--module=MODULE`. The mirror of `tools._tg_http_modules`, read over the words of any segment: a form the peel did not
    take for a Python module (`uv run --module=scripts.tg_http exec`) is still found. Linear."""
    found: List[int] = []
    for at, word in enumerate(words):
        if len(word) < 2 or word[0] != "-":
            continue
        module: Optional[str] = None
        where = at
        if word.startswith("--"):
            if word == "--module" and at + 1 < len(words):
                module, where = words[at + 1], at + 1
            elif word.startswith("--module="):
                module = word[len("--module="):]
        else:
            for k in range(1, len(word)):
                letter = word[k]
                if letter == "m":
                    if k + 1 < len(word):
                        module = word[k + 1:]
                    elif at + 1 < len(words):
                        module, where = words[at + 1], at + 1
                    break
                if letter in "cWX":
                    break
        if module is not None and module.rsplit(".", 1)[-1].lower() in _SCAN_SCRIPT_NAMES:
            found.append(where)
    return found


def _scan_script_exec(p: _Peel) -> bool:
    """Whether a segment starts `tg_http.py exec` outside the guard: `python SCRIPT ... exec`, `python -m tg_http ... exec`, `uv run`, `./tg_http.py exec` (the program itself). The word `exec` anywhere after
    the script counts, as `tools.tg_http_class` reads it."""
    if p.name in _SCAN_SCRIPT_NAMES:
        return "exec" in p.words[1:]
    places = _module_places(p.words)
    if places and "exec" in p.words[places[0] + 1:]:               # the module forms of any program, as the gate's reader finds them (the first place reads to the end: the rest are inside it)
        return True
    if p.script_args is not None:
        if p.module is not None:
            named = p.module.rsplit(".", 1)[-1].lower() in _SCAN_SCRIPT_NAMES
        else:
            at = len(p.words) - len(p.script_args) - 1
            named = at >= 0 and _base(p.words[at]) in _SCAN_SCRIPT_NAMES
        return named and "exec" in p.script_args
    return False


def _mentions_scan_script(text: str) -> bool:
    """Whether `text` (a string or a body the hook could not read as commands) names `tg_http.py` and the word `exec`: read as `_mentions_scanner` reads a scanner."""
    for variant in _text_variants(text):
        words = [word for word in _NAMES_SPLIT_RE.split(variant) if word]
        if "exec" in words and any(_base(word) in _SCAN_SCRIPT_NAMES for word in words):
            return True
        places = _module_places(words)
        if places and "exec" in words[places[0] + 1:]:
            return True
    return False


def _guard_word(word: str) -> bool:
    """Whether a word names the guard: the script (`qa_guard.py`, `/g/qa_guard.py`) or a module whose last dotted segment is `qa_guard` (`python3 -m qa_guard`)."""
    name = _base(word)
    return name == "qa_guard.py" or name.rsplit(".", 1)[-1].lower() == "qa_guard"


def _segment_runs_scan_script(words: Sequence[str], guarded: bool) -> bool:
    """Whether the raw words of a segment start `tg_http.py exec` outside the guard: the script (by basename) or a module named `tg_http` stands somewhere and `exec` after the first such place. The guard
    wraps it (and the segment is excused) only when `guarded` (the segment's own program, as the peel reads it, is `qa_guard.py ... run`, as `_guard_run` says) and a `qa_guard.py` word with a `run` and a
    `--` after it stands before the place. The peel can lose the words (`uv run -mtg_http exec --run R` reads `exec` as the shell builtin and the program as `--run`'s value), so the segment is read as
    `tools._tg_http_classes` reads the argv. Linear: the first `qa_guard.py` word before the place has the widest window, so it decides, and its window is cut once."""
    places = sorted(set(_module_places(words)).union(at for at, word in enumerate(words) if _base(word) in _SCAN_SCRIPT_NAMES))
    if not places or "exec" not in words[places[0] + 1:]:
        return False
    if not guarded:
        return True
    first = places[0]
    at = next((k for k in range(first) if _guard_word(words[k])), None)
    if at is not None:
        window = words[at + 1:first]
        if "run" in window and "--" in window:
            return False
    return True


def _direct_attack(scan: _Scan) -> Optional[str]:
    for words, peel in zip(scan.segments, scan.peels):
        if _segment_runs_scan_script(words, _guard_run(peel) and not peel.via_remote):      # behind `remote.py exec` the raw words keep the answer they had: a guard-wrapped `tg_http.py exec` there is still denied
            return _SCAN_SCRIPT_MESSAGE
    for peel in scan.peels:
        if peel.remote_option is not None:
            return _REMOTE_OPTION
        if _guard_run(peel):
            continue
        if _scan_script_exec(peel):
            return _SCAN_SCRIPT_MESSAGE
        if peel.name in ATTACK_TOOLS:
            return peel.name
        if peel.image is not None and (peel.image in ATTACK_TOOLS or peel.image in ZAP_IMAGES):
            return peel.image
        if peel.script_tool in ATTACK_TOOLS:
            return peel.script_tool
    return None


def direct_attack(command: str) -> Optional[str]:
    """The scanner `command` starts outside the guard, or None."""
    return _direct_attack(_scan(command))


_GUARDED_NAMES = ("scope.yml", "approvals", "runs", "cache", "leases.json", "leases", "mcp-baseline", "snapshots")


_GLOB_LIMIT = 64


def _glob_names(component: str, names: Tuple[str, ...]) -> bool:
    """Whether a path component with shell glob characters (`b*`, `bucke?s`, `[b]uckets`) matches one of `names`.

    `fnmatch` takes quadratic time on a long pattern and on a run of unclosed brackets, so it never sees attacker-length text: a glob
    longer than `_GLOB_LIMIT` characters, or with a `[` that nothing closes, counts as matching (the hook asks). Linear."""
    if not any(char in component for char in "*?["):
        return False
    if len(component) > _GLOB_LIMIT:
        return True
    open_class = False
    for char in component:
        if char == "[":
            open_class = True
        elif char == "]":
            open_class = False
    return open_class or any(fnmatch.fnmatchcase(name, component) for name in names)


def _rest_is_guarded(rest: List[str], whole: bool) -> bool:
    """Whether the components after `.deep-qa` name guarded state; `whole` also guards the folder itself.

    The components are lower-case: on a case-insensitive file system `.DEEP-QA/Scope.yml` is the same file.
    """
    if not rest:
        return whole
    first = rest[0]
    if first not in _GUARDED_NAMES and _glob_names(first, _GUARDED_NAMES):     # `.deep-qa/c*`: the shell expands it to the guarded names
        return whole
    if first == "scope.yml":
        return len(rest) == 1
    if first == "approvals":
        return True
    if first == "mcp-baseline":                              # the human-approved listings of MCP servers: a baseline written by hand would bless a poisoned listing (plan 5, PF-24)
        return True
    if first == "snapshots":                                 # the terminal screens a human accepted as the baseline of `tui-snapshot-diff`: one written by hand would make a broken screen the expected one (plan 5, Task 11)
        return True
    if first == "leases.json":                               # the lease records
        return len(rest) == 1
    if first == "leases":                                    # the folder of the key files (mode 0600) and the deadline's environment
        return True
    if first == "runs":
        return whole if len(rest) == 1 else rest[-1] == "ledger.jsonl"
    if first == "cache":                                     # the ownership proof and the rate-limit buckets; `cache` itself as a whole path
        if len(rest) == 1:
            return whole
        return rest[1] == "buckets" or (len(rest) == 2 and rest[1] == "ownership.json") or _glob_names(rest[1], ("buckets", "ownership.json"))
    return False


def path_is_guarded(file_path: str) -> bool:
    """Whether a path (a whole argument or a tool's `file_path`) is guarded state or the state folder."""
    lowered = file_path.lower()
    if _STATE_DIR not in lowered:
        return False
    parts = posixpath.normpath(lowered.replace("\\", "/")).split("/")
    if _STATE_DIR not in parts:
        return False
    first = parts.index(_STATE_DIR)
    last = len(parts) - 1 - parts[::-1].index(_STATE_DIR)
    return _rest_is_guarded(parts[first + 1:], True) or (last != first and _rest_is_guarded(parts[last + 1:], True))


_MAX_PATH_WORD = 4096          # a longer word is never resolved (a path call takes time that grows with its length): the hook asks
_STATE_LEVELS = 64
_SOURCES_TOO = frozenset(("rm", "rmdir", "unlink", "shred", "truncate", "mv"))      # every operand is removed, moved or overwritten
_DESTINATION_ONLY = frozenset(("cp", "ln", "rsync", "install"))                     # the last operand (or the `-t` value) is written
_FILE_WRITERS = frozenset(("tee", "touch", "chmod", "chown", "chgrp", "dd", "patch", "sed", "perl"))
_WRITERS = _SOURCES_TOO | _DESTINATION_ONLY | _FILE_WRITERS | frozenset(("tar", "unzip", "find"))
_TARGET_DIR_OPTIONS = frozenset(("-t", "--target-directory"))
_INPLACE_RE = re.compile(r"-[A-Za-z]*i|--in-place")
_FIND_WRITES = frozenset(("-delete", "-exec", "-execdir", "-ok", "-okdir"))
_FIND_FILES = frozenset(("-fprint", "-fprint0", "-fprintf", "-fls"))


def _ancestor_text(path: str) -> bool:
    """Whether `path` (as text) is the state folder or a folder above guarded files: `.deep-qa`, `.deep-qa/runs`, `.deep-qa/runs/<run>` or the
    contents of that run (`.deep-qa/runs/<run>/*`). `approvals` and `cache` are guarded as a whole elsewhere."""
    lowered = path.lower()
    if _STATE_DIR not in lowered:
        return False
    parts = posixpath.normpath(lowered.replace("\\", "/")).split("/")
    for index, part in enumerate(parts):
        if part != _STATE_DIR:
            continue
        rest = parts[index + 1:]
        if not rest or (rest[0] == "runs" and (len(rest) <= 2 or (len(rest) == 3 and _glob_names(rest[2], ("ledger.jsonl", "env.json"))))):
            return True
    return False


def _state_root(cwd: object) -> Optional[str]:
    """The folder at or above `cwd` that holds a `.deep-qa` folder, or None (no `cwd` says none)."""
    if not isinstance(cwd, str) or not cwd or not os.path.isabs(cwd):
        return None
    folder = cwd
    for _ in range(_STATE_LEVELS):
        if os.path.isdir(os.path.join(folder, _STATE_DIR)):
            return folder
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent
    return None


def _write_targets(peel: _Peel) -> List[Tuple[str, bool]]:
    """The path words a writing command changes, each with whether the command removes, moves or overwrites it whole (`True`: a folder above
    guarded files counts too). Words only; nothing is resolved here."""
    name, words = peel.name, peel.words[1:]
    if name == "dd":
        return [(word[3:], False) for word in words if word.startswith("of=")]
    if name in ("tar", "unzip"):
        found: List[Tuple[str, bool]] = []
        for index, word in enumerate(words):
            if word in ("-C", "-d", "--directory") and index + 1 < len(words):
                found.append((words[index + 1], True))
            elif word.startswith("--directory="):
                found.append((word.split("=", 1)[1], True))
            elif word.startswith("-C") and len(word) > 2 and not word.startswith("--"):
                found.append((word[2:], True))
        return found
    if name == "find":
        if not any(word in _FIND_WRITES for word in words):
            return [(words[index + 1], False) for index, word in enumerate(words[:-1]) if word in _FIND_FILES]
        paths: List[Tuple[str, bool]] = []
        for word in words:
            if word.startswith("-") or word in ("!", "(", ")"):
                break
            paths.append((word, True))
        return paths + [(words[index + 1], False) for index, word in enumerate(words[:-1]) if word in _FIND_FILES]
    if name in ("sed", "perl") and not any(_INPLACE_RE.fullmatch(word) or word.startswith("-i") or word.startswith("--in-place") for word in words
                                          if word.startswith("-")):
        return []
    operands: List[str] = []
    target_dir: Optional[str] = None
    index = 0
    while index < len(words):
        word = words[index]
        if word == "--":
            operands.extend(words[index + 1:])
            break
        if word in _TARGET_DIR_OPTIONS and index + 1 < len(words):
            target_dir = words[index + 1]
            index += 1
        elif word.startswith("--target-directory="):
            target_dir = word.split("=", 1)[1]
        elif word.startswith("-t") and not word.startswith("--") and len(word) > 2 and name in ("cp", "mv", "ln", "install"):
            target_dir = word[2:]
        elif not word.startswith("-") or word == "-":
            operands.append(word)
        index += 1
    if name in ("chmod", "chown", "chgrp") and operands:
        operands = operands[1:]                                                 # the mode or the owner
    if name in _SOURCES_TOO:
        found = [(word, True) for word in operands]
    elif name in _DESTINATION_ONLY:
        found = [(operands[-1], True)] if operands and target_dir is None else []
    else:
        found = [(word, False) for word in operands]
    if target_dir is not None:
        found.append((target_dir, True))
    return found


# Programs whose arguments are never opened for writing: the read-only commands of `READ_ONLY`, and a few that print or change directory.
_QUIET: FrozenSet[str] = READ_ONLY | frozenset(("echo", "printf", "cd", "pwd", "true", "false", "test", "[", "which", "type", "whoami", "date", "sleep",
                                                 "tree", "du", "df", "id", "uname", "basename", "dirname", "realpath", "readlink"))
_QUOTED_PATH_RE = re.compile(r"""['"]([^'"\s$`*?\[{]{1,4096})['"]""")
_SHAPE_BAD_RE = re.compile(r"[\s$`*?\[{(){}<>|&;]")
_MAX_QUOTED = 8


_MAX_GLUED = 16                    # starting points tried in one glued option word
_MAX_COMPONENT = 255               # the longest file name the kernel opens: a slashless suffix longer than this names nothing


def _glued_values(word: str, cwd: object) -> List[Tuple[str, bool]]:
    """The paths that a value glued to a short option may be (`-oPATH`, `-outPATH`, `-o=PATH`; the option's own letters are not told apart from the
    path's first ones). A word with a `/`: every suffix that starts within the first `_MAX_GLUED` characters and holds that `/` (a suffix with
    whitespace, `$`, a glob or a bracket is no path). A word without one: every suffix that names something that exists in `cwd` (`-onotes`,
    `-outmylink`; one that starts at the second character is the shortest option, the longest starts `_MAX_COMPONENT` characters from the end, since a
    longer name cannot exist). The caller bounds the word (4096 characters) and the clock; this reads at most `_MAX_GLUED` suffixes of a word with a
    slash and `_MAX_COMPONENT` of one without."""
    found: List[Tuple[str, bool]] = []
    if "/" in word:
        slash = word.index("/")
        for start in range(2, min(slash, 2 + _MAX_GLUED) + 1):
            tail = word[start:]
            if tail and _SHAPE_BAD_RE.search(tail) is None:
                found.append((tail, False))
    elif isinstance(cwd, str) and os.path.isabs(cwd):
        for start in range(max(2, len(word) - _MAX_COMPONENT), len(word)):
            tail = word[start:]
            if _SHAPE_BAD_RE.search(tail) is None and os.path.lexists(os.path.join(cwd, tail)):
                found.append((tail, False))
    return found


def _generic_paths(peel: _Peel, cwd: object = None) -> List[Tuple[str, bool]]:
    """The path-shaped words of a command that is not read-only and not in the writer table: a program of any kind may write what its operands
    name (`curl -o`, `wget -O`, `sort -o`, `yq -i`, `sponge`, `ed`, `git checkout --`, `mkdir`, `split`, a script), so every operand counts, a
    `--option=PATH` value too, a value glued to a short option (`-oPATH`, `-outPATH`) when what follows looks like a path (it holds a `/`, or names
    something that exists in `cwd`), and a quoted path inside a word (`python3 -c "open('PATH', 'w')"`, at most eight a word). A word with whitespace, `$`,
    a glob or a bracket is not a path the hook can read, a URL is not one, and a word over 4096 characters cannot name anything."""
    return _generic_words(peel.words[1:], cwd)


def _generic_words(operands: List[str], cwd: object = None) -> List[Tuple[str, bool]]:
    """`_generic_paths` for the operands of one program, given as words."""
    found: List[Tuple[str, bool]] = []
    for word in operands:
        if len(word) > _MAX_PATH_WORD or "://" in word:
            continue
        if word.startswith("-"):
            _name, eq, value = word.partition("=")
            if eq and value and _SHAPE_BAD_RE.search(value) is None:
                found.append((value, False))
            if not word.startswith("--") and len(word) > 2:           # `-o=PATH` and `-oa=b/PATH` as well: the text after the first `=` is one reading, not the only one
                _check_deadline()
                found.extend(_glued_values(word, cwd))
            continue
        if _SHAPE_BAD_RE.search(word) is None:
            found.append((word, False))
        elif "'" in word or '"' in word:
            for count, quoted in enumerate(_QUOTED_PATH_RE.findall(word)):
                if count >= _MAX_QUOTED:
                    break
                found.append((quoted, False))
    return found


def _redirect_targets(words: List[str]) -> List[Tuple[str, bool]]:
    """The words after a `>`, `>>`, `&>` or `>|` of a segment."""
    found: List[Tuple[str, bool]] = []
    redirected = False
    for word in words:
        if word and word.strip("<>") == "":
            redirected = ">" in word
            continue
        if redirected:
            found.append((word, False))
        redirected = False
    return found


_MAX_FOLLOWS = 40                  # links followed for one word: the kernel's own limit, so a legitimate path never needs more
_MAX_LINK_CHARS = 1 << 18          # path and link-target text read for the whole command (a project under test), or for one word (anywhere else)


class _TooComplex(Exception):
    """A path has more links than the kernel follows, or the command's links hold more text than the hook reads: it cannot be judged in time."""


def _link_budget() -> List[int]:
    return [_MAX_LINK_CHARS]


def _bounded_realpath(path: str, budget: List[int]) -> str:
    """`os.path.realpath` of an absolute path with a bound on the work: at most `_MAX_FOLLOWS` links followed, link text counted against `budget`
    (the whole command's), the deadline looked at on every follow. `_TooComplex` beyond that, and for any error but "not a link" and "not there".
    A component that does not exist is kept as written, as `realpath` keeps it; `..` is applied to the resolved path, after the link before it."""
    _check_deadline()
    budget[0] -= len(path)
    if budget[0] < 0:
        raise _TooComplex()
    pending = path.split("/")[::-1]
    resolved = "/"
    follows = 0
    while pending:
        part = pending.pop()
        if not part or part == ".":
            continue
        if part == "..":
            resolved = posixpath.dirname(resolved)
            continue
        candidate = resolved + part if resolved == "/" else resolved + "/" + part
        try:
            target = os.readlink(candidate)
        except OSError as exc:
            if exc.errno in (errno.EINVAL, errno.ENOENT, errno.ENOTDIR):
                resolved = candidate
                continue
            raise _TooComplex()
        follows += 1
        budget[0] -= len(target) + 1
        if follows > _MAX_FOLLOWS or budget[0] < 0:
            raise _TooComplex()
        _check_deadline()
        if target.startswith("/"):
            resolved = "/"
        pending.extend(target.split("/")[::-1])
    return resolved


def _resolves_into_guarded(path: str, cwd: object, root: Optional[str], whole: bool, budget: List[int]) -> bool:
    """Whether `path`, with every link in it followed (relative to `cwd`), is guarded state; with `whole`, also a folder above it, or above
    the state folder itself. A path it cannot resolve (`$`, a glob, no `cwd` for a relative one) keeps the text rule."""
    if any(char in path for char in "$`*?[{") or "\x00" in path:
        return False
    path = os.path.expanduser(path) if path.startswith("~") else path
    if not os.path.isabs(path):
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            return False
        path = os.path.join(cwd, path)
    real = _bounded_realpath(path, budget)
    if path_is_guarded(real):
        return True
    if not whole:
        return False
    if _ancestor_text(real):
        return True
    if root is not None:
        state = os.path.join(root, _STATE_DIR)
        folder = real.rstrip("/")
        return state == folder or state.startswith(folder + "/")
    return False


def _writes_guarded_state(scan: "_Scan", event: Dict[str, object]) -> bool:
    """Whether a writing command of `scan` changes guarded state through a link, or removes, moves, overwrites or links a folder above it.

    Only the words a writing command changes are looked at (redirect targets, and the operands of `tee`, `mv`, `cp`, `rm`, `ln`, `sed -i`, ...),
    relative to the event's `cwd`. In a project under test (a `.deep-qa` folder at or above `cwd`) a word over 4096 characters, or more path and link
    text than `_MAX_LINK_CHARS` in one command, is not resolved: the hook asks; so does a deadline that passes. Anywhere else a word that cannot be
    judged is skipped and the next one is still resolved, with a budget of its own. Linear in the words."""
    cwd = event.get("cwd")
    root = _state_root(cwd)
    targets: List[Tuple[str, bool]] = []
    for words, peel in zip(scan.segments, scan.peels):
        targets.extend(_redirect_targets(words))
        if peel.name in _WRITERS:
            targets.extend(_write_targets(peel))
            if peel.name in ("tar", "unzip"):            # an archive is written or read through any operand, `-C` or not
                targets.extend(_generic_paths(peel, cwd))
        elif peel.name is not None and peel.name not in _QUIET and not _is_read_only(peel):
            targets.extend(_generic_paths(peel, cwd))
        if peel.opaque is not None:
            targets.extend(_generic_words(peel.opaque[1:], cwd))
    for word, whole in targets:
        if whole and _ancestor_text(word):
            return True
    if root is not None and any(len(word) > _MAX_PATH_WORD for word, _whole in targets):
        return True
    shared = _link_budget()                          # a project under test: one budget for the command, and a command past it asks
    for word, whole in targets:
        _check_deadline()
        if len(word) > _MAX_PATH_WORD:
            continue
        try:
            if _resolves_into_guarded(word, cwd, root, whole, shared if root is not None else _link_budget()):
                return True
        except _TooComplex:
            if root is not None:
                raise                                # the links cannot be judged in time, so the human is asked
            # no project under test: this word cannot be judged, the next one still is (its budget is its own)
    return False


def _tool_path_guarded(path: str, event: Dict[str, object]) -> bool:
    """A `file_path` of a writing tool: its text, then the path with every link followed (relative to `cwd`)."""
    if path_is_guarded(path):
        return True
    cwd = event.get("cwd")
    root = _state_root(cwd)
    if len(path) > _MAX_PATH_WORD:
        return root is not None
    try:
        return _resolves_into_guarded(path, cwd, root, False, _link_budget())
    except _TooComplex:
        if root is not None:
            raise
        return False


def _embedded_guarded(text: str) -> bool:
    """Whether `text` holds a path to guarded state somewhere inside it (`open('.deep-qa/scope.yml', 'a')`)."""
    text = text.lower()
    if _STATE_DIR not in text:
        return False
    for match in _EMBEDDED_RE.finditer(text):
        tail = _TAIL_RE.match(text[match.end():match.end() + _TAIL_LIMIT]).group()   # type: ignore[union-attr]
        path = posixpath.normpath(_STATE_DIR + tail.replace("\\", "/"))
        if path == _STATE_DIR or path.startswith(_STATE_DIR + "/"):
            if _rest_is_guarded(path.split("/")[1:], False):
                return True
    return False


def _word_is_guarded(word: str) -> bool:
    return _STATE_DIR in word.lower() and (path_is_guarded(word) or _embedded_guarded(word))


def _git_subcommand(words: List[str]) -> Optional[str]:
    """The git subcommand of `git [options] SUBCOMMAND ...`."""
    j = 1
    while j < len(words):
        word = words[j]
        if word in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"):
            j += 2
        elif word.startswith("-"):
            j += 1
        else:
            return word
    return None


def _is_read_only(peel: _Peel) -> bool:
    if peel.name in READ_ONLY:
        return True
    if peel.name == "git" and _git_subcommand(peel.words) in READ_ONLY_GIT:
        # `git diff --output=FILE` writes; `--output-indicator-new` does not
        return not any(w == "--output" or w.startswith("--output=") for w in peel.words)
    return False


def _grants_approval(words: List[str]) -> bool:
    """Whether a segment holds the consecutive words `approve` `grant` or `scope` `confirm`, wherever they stand.

    Not only after a recognised `qa_guard.py`: a nested `run -- python3 qa_guard.py approve grant`, a renamed
    copy of the guard and a path held in a variable all grant an approval (or confirm the scope) the same way.
    """
    return any((a, b) in (("approve", "grant"), ("scope", "confirm")) for a, b in zip(words, words[1:]))


def _touches(scan: _Scan) -> bool:
    for words, peel in zip(scan.segments, scan.peels):
        if _grants_approval(words):
            return True
        mentioned = False
        redirected = False
        for word in words:
            if word and word.strip("<>") == "":
                redirected = ">" in word
                continue
            if _word_is_guarded(word):
                if redirected:
                    return True
                mentioned = True
            redirected = False
        if mentioned and (peel.opaque is not None or not _is_read_only(peel)):
            return True
    return any(_embedded_guarded(text) for text in scan.unreadable)


def touches_guarded_state(command: str) -> bool:
    """Whether `command` changes (or may change) the QA scope, an approval or a run's ledger."""
    return _touches(_scan(command))


def _names_a_scanner(text: str) -> bool:
    return any(name in ATTACK_TOOLS and name not in AMBIGUOUS_NAMES
               for variant in _text_variants(text) for name in (_base(word) for word in _NAMES_SPLIT_RE.split(variant) if word)) or _mentions_scan_script(text)


def _runs_driver(p: _Peel) -> bool:
    """Whether a segment starts `playwright-cli`, directly, as `npx|pnpm dlx|bunx [-y] playwright-cli|@playwright/cli`, or as
    `node .../playwright-cli.js` (the package's entry file under a script runner)."""
    if p.name == _DRIVER_PROGRAM or (p.name is not None and _DRIVER_FILE_RE.fullmatch(p.name)):      # the entry file run directly too
        return True
    if p.name in _SCRIPT_RUNNERS and any(_DRIVER_FILE_RE.fullmatch(_base(word)) for word in p.words[1:]):
        return True
    return bool(p.words) and _DRIVER_PACKAGE_RE.fullmatch(p.words[0]) is not None


# The folder of the lease key files lives in the user's state home: `${XDG_STATE_HOME:-~/.local/state}/deep-qa/leases/<hash>/<id>.env` (the project's own `.deep-qa/leases/` no
# longer holds a key, and a read of a project's `.deep-qa` stays silent; a write there asks through the guarded state). A word names the state-home folder when, after braces
# are expanded and `//`, `/./` and `..` are folded away, two components in a row are `deep-qa` (no leading dot, or a glob whose literal part has `deep` or `qa` and that can
# name it) and `leases` (or a glob whose literal part has `lease` and that can name it), or when the path ends at `deep-qa` right under a `state` component or a
# state-home variable (`$XDG_STATE_HOME/deep-qa`: a recursive read of the parent). Never `stack-deep-qa`: the component must be the whole name.
_LEASE_RUN_SPLIT_RE = re.compile(r"[\s'\"`;|&<>()]+")
_LEASE_TRANSLATE = str.maketrans({"\\": "/", "=": "/", ":": "/"})
_LEASE_GLOB_LIMIT = 64
_LEASE_BRACE_RE = re.compile(r"\{([^{}]*)\}")
_LEASE_MAX_ALTERNATIVES = 32
_LEASE_MAX_VARIANTS = 64
_GLOB_PART_RE = re.compile(r"\[[^\]]*\]|[*?]")


def _glob_can_name(component: str, name: str, needles: Tuple[str, ...]) -> bool:
    """Whether a path component with glob characters can name `name` and has a literal part that holds one of `needles` (`lease*`, `[l]eases`; never `*` or `l?ases` for
    `lease`: a glob with no telling literal names nothing here). A glob longer than 64 characters or with a `[` that nothing closes names nothing."""
    if not any(char in component for char in "*?[") or len(component) > _LEASE_GLOB_LIMIT:
        return False
    if component.count("[") != component.count("]") or component.rfind("[") > component.rfind("]"):
        return False
    literal = _GLOB_PART_RE.sub("", re.sub(r"\[([^\]!^])\]", r"\1", component))        # `[l]eases` is the literal `leases`
    return any(needle in literal for needle in needles) and fnmatch.fnmatchcase(name, component)


def _lease_outer(component: str) -> bool:
    return component == "deep-qa" or _glob_can_name(component, "deep-qa", ("deep", "qa"))


def _lease_inner(component: str) -> bool:
    return component == "leases" or _glob_can_name(component, "leases", ("lease",))


def _lease_state_home(component: str) -> bool:
    return component == "state" or "xdg_state_home" in component


def _lease_variants(run: str) -> Optional[List[str]]:
    """`run` with its brace lists expanded (`deep-qa/{cache,leases}` gives two paths), or None when there are too many alternatives or variants to read."""
    variants = [run]
    for _ in range(8):
        grown: List[str] = []
        changed = False
        for variant in variants:
            match = _LEASE_BRACE_RE.search(variant)
            if match is None:
                grown.append(variant)
                continue
            changed = True
            alternatives = match.group(1).split(",")
            if len(alternatives) > _LEASE_MAX_ALTERNATIVES:
                return None
            grown.extend(variant[:match.start()] + alternative + variant[match.end():] for alternative in alternatives)
            if len(grown) > _LEASE_MAX_VARIANTS:
                return None
        variants = grown
        if not changed:
            return variants
    return None


# The work of the check is bounded twice, besides the hook's own deadline: a run (a word cut at white space, quotes and `; | & < > ( )`) may hold at most `_LEASE_RUN_WORK`
# components summed over its brace variants, and one decision at most `_LEASE_TOTAL_WORK` over all its words. Beyond that the hook asks as it does for any command too
# complex to read in time (`_TooComplex`); a plain path never gets near the caps.
_LEASE_RUN_WORK = 8192
_LEASE_TOTAL_WORK = 100000
_LEASE_CLOCK_EVERY = 256


def _run_names_lease_folder(parts: List[str]) -> bool:
    stack: List[str] = []
    for count, component in enumerate(parts):
        if count % _LEASE_CLOCK_EVERY == 0:
            _check_deadline()
        if component in ("", "."):
            continue
        if component == "..":
            if stack:
                stack.pop()
            continue
        stack.append(component)
        if len(stack) >= 2 and _lease_outer(stack[-2]) and _lease_inner(component):
            return True
    return len(stack) >= 2 and stack[-1] == "deep-qa" and _lease_state_home(stack[-2])


def _names_lease_folder(text: str, budget: Optional[List[int]] = None) -> bool:
    """Whether `text` holds a path to the lease key folder of the state home (see above), inside a longer word or not. Linear in the text; a brace list with more than 32
    alternatives, or more than 64 paths, asks (a word that holds `deep` or `qa`). `budget` is the one-element list that holds the components still to be read in this decision
    (default: a fresh `_LEASE_TOTAL_WORK`); a run or a decision over its cap raises `_TooComplex`, and the hook's deadline `_Deadline`."""
    lowered = text.lower().replace("\\", "/")
    if "deep" not in lowered and "qa" not in lowered:
        return False
    if budget is None:
        budget = [_LEASE_TOTAL_WORK]
    for run in _LEASE_RUN_SPLIT_RE.split(lowered):
        if "deep" not in run and "qa" not in run:
            continue
        _check_deadline()
        variants = _lease_variants(run)
        if variants is None:
            return True
        used = 0
        for variant in variants:
            parts = variant.translate(_LEASE_TRANSLATE).split("/")
            used += len(parts)
            budget[0] -= len(parts)
            if used > _LEASE_RUN_WORK or budget[0] < 0:
                raise _TooComplex()
            if _run_names_lease_folder(parts):
                return True
    return False


# Must equal `tools._EMULATOR_PROGRAM_RE` (a test holds it to that): the emulator binaries other than `emulator` itself
_EMULATOR_PROGRAM_RE = re.compile(r"emulator(?:64)?(?:-[A-Za-z][A-Za-z0-9_.-]*)?|qemu-system-[A-Za-z0-9_.-]+")


def _runs_dev_tool(p: _Peel) -> bool:
    """Whether a segment runs `adb`, `xcrun`, `emulator` (or another emulator binary: `emulator-headless`, `qemu-system-...`), `maestro`, `mitmproxy`, `mitmdump` or `mitmweb` (by its
    program, or the image of a container)."""
    return (p.name in DEV_TOOLS or p.image in DEV_TOOLS or p.dev_name or p.script_tool in DEV_TOOLS
            or (p.name is not None and _EMULATOR_PROGRAM_RE.fullmatch(p.name) is not None))


def _project_under_test(event: Dict[str, object]) -> bool:
    """Whether the hook's working directory holds a `.deep-qa` folder (no `cwd`, or an unreadable one, says no)."""
    cwd = event.get("cwd")
    return isinstance(cwd, str) and bool(cwd) and os.path.isdir(os.path.join(cwd, _STATE_DIR))


# --- the hook ---------------------------------------------------------------------------------------


def _output(decision: str, reason: str) -> Dict[str, object]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": reason}}


def decide(event: object) -> Optional[Dict[str, object]]:
    """The hook's answer for a PreToolUse event, or None to stay silent."""
    if _tokens is None or not isinstance(event, dict):
        return None
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    tool = event.get("tool_name")
    if tool == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str) or not command:
            return None
        if len(command) > MAX_COMMAND_CHARS:                    # fail closed: a text this long is not read, and reading it must never outlast the 10 s timeout
            return _output("ask", TOO_LONG_MESSAGE)
        _DEADLINE[0] = time.monotonic() + DEADLINE_SECONDS      # the hook bounds its own time: a decision that outlasts 10 s counts as none
        try:
            scan = _scan(command)
            found = _direct_attack(scan)
            if found is not None:
                return _output("deny", DENY_MESSAGE.format(found))
            if time.monotonic() > _DEADLINE[0]:
                return _output("ask", TOO_COMPLEX_MESSAGE)
            return _decide_scanned(event, scan)
        finally:
            _DEADLINE[0] = 0.0
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        _DEADLINE[0] = time.monotonic() + DEADLINE_SECONDS
        try:
            for key in ("file_path", "notebook_path"):
                path = tool_input.get(key)
                if isinstance(path, str) and _tool_path_guarded(path, event):
                    return _output("ask", SCOPE_MESSAGE)
        except (_TooComplex, _Deadline):
            return _output("ask", TOO_COMPLEX_MESSAGE)
        finally:
            _DEADLINE[0] = 0.0
    return None


def _decide_scanned(event: Dict[str, object], scan: _Scan) -> Optional[Dict[str, object]]:
    """The answer for a Bash command once it is read and starts no scanner."""
    try:
        if _touches(scan) or _writes_guarded_state(scan, event):
            return _output("ask", SCOPE_MESSAGE)
    except (_TooComplex, _Deadline):                 # the links of the command could not be judged within their bounds
        return _output("ask", TOO_COMPLEX_MESSAGE)
    try:
        budget = [_LEASE_TOTAL_WORK]
        if any(_names_lease_folder(word, budget) for words in scan.segments for word in words) or any(_names_lease_folder(text, budget) for text in scan.unreadable):
            return _output("ask", LEASE_KEY_MESSAGE)              # read or write, in every folder: nothing legitimate names it, `lease.py` handles it from Python
    except (_TooComplex, _Deadline):                              # more brace variants times components than the cap, or the hook's clock ran out
        return _output("ask", TOO_COMPLEX_MESSAGE)
    if scan.scanner_line or any(_names_a_scanner(text) for text in scan.unreadable) or any(peel.suspect for peel in scan.peels):
        return _output("ask", UNREADABLE_MESSAGE)
    if scan.consent_line or any(_consent_command(peel) for peel in scan.peels):
        return _output("ask", CONSENT_MESSAGE)
    if scan.paid_line or any(_paid_command(peel) for peel in scan.peels):
        return _output("ask", PAID_MESSAGE)                       # money: in every project, under test or not
    if any(_runs_driver(peel) and not _guard_run(peel) for peel in scan.peels) and _project_under_test(event):
        return _output("ask", DRIVER_MESSAGE)
    device = scan.dev_line or any(_runs_dev_tool(peel) and not _guard_run(peel) for peel in scan.peels)
    if (device or any(peel.forward and not _guard_run(peel) for peel in scan.peels)) and _project_under_test(event):
        return _output("ask", DEVICE_MESSAGE if device else TUNNEL_MESSAGE)
    return None


def _judged(event: object) -> bool:
    """Whether `event` is a call the hook judges (a command, or a file the tool writes)."""
    return isinstance(event, dict) and event.get("tool_name") in ("Bash", "Write", "Edit", "MultiEdit", "NotebookEdit")


def main() -> int:
    if _tokens is None:
        print("stack-deep-qa guard: could not load %s (%s); allowing the call" % (TOKENS_FILE, TOKENS_ERROR), file=sys.stderr)
        return 0
    try:
        event = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
    except Exception:                                           # unreadable input: let the call through
        print("stack-deep-qa guard: could not read the hook input; allowing the call", file=sys.stderr)
        return 0
    try:
        out = decide(event)
    except Exception as exc:                                    # the hook broke on a command or a path it had to judge: ask, never allow
        print("stack-deep-qa guard: internal error (%s)" % type(exc).__name__, file=sys.stderr)
        out = _output("ask", UNREADABLE_MESSAGE) if _judged(event) else None
    if out is not None:
        sys.stdout.write(json.dumps(out) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
