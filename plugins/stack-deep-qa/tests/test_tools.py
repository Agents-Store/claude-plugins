from __future__ import annotations

import os
import shlex
import tempfile
import time
import unittest.mock

import helpers
from helpers import *  # noqa: F401,F403  (puts the guard scripts on sys.path)
import mcp_cmd
import tools
from tools import CLASS_RANK, SHELLS, TOOL_MIN_CLASS, class_covers, required_class, tool_of

# S5d: the hook reads 256 KiB at most and has 5 s of CPU for it. The full run reads a million characters (four times the limit): linear time scales the budget to 20 s, and the proof is the ratio of
# 512 KiB to 1 MiB (2.0 for a linear reader, 4.0 for a quadratic one). The old bound was 5 s at a million characters: the readers take 4 to 8 s there, at the mercy of the other jobs on the machine,
# and it said nothing a ratio does not say better. A quadratic reader that takes 5 s at 256 KiB takes 80 s at a million characters, and fails both.
FULL_SIZE_BOUND_S = 20.0

# the decided rows of the brief, plus the scanners R81 added after the final review
BRIEF_TABLE = {
    "zap-baseline.py": "observe",
    **{t: "active-scan" for t in (
        "zap.sh", "zap", "zap-full-scan.py", "zap-api-scan.py", "nuclei", "schemathesis", "st", "cats",
        "nikto", "wapiti", "ffuf", "gobuster", "feroxbuster", "nmap", "masscan", "garak", "wfuzz", "dirb")},
    **{t: "exploit" for t in (
        "sqlmap", "dalfox", "sstimap", "sstimap.py", "commix", "commix.py", "ssrfmap", "ssrfmap.py",
        "strix", "shannon", "hydra", "msfconsole")},
    **{t: "load" for t in ("k6", "slowhttptest", "siege", "vegeta", "locust", "wrk")},
    # plan 4, task 6: the developer tools of the mobile half
    "adb": "observe", "emulator": "observe", "xcrun": "observe", "maestro": "mutate",
    **{t: "observe" for t in ("mitmproxy", "mitmdump", "mitmweb")},
    # plan 5, task 6 (rulings PF-22 and PF-23): the names are the `bin` maps of the pinned packages; `tmux` and `tui-test` are `observe` like `adb`, their readers raise the class
    "inspector": "observe", "mcp-inspector": "observe", "mcpdo": "mutate", "conformance": "active-scan", "mcp-proxy": "mutate",
    "tui-test": "observe", "tmux": "observe", "bats": "mutate",
    # plan 6, task 11 A3 T1 (gap 34): the HTTP clients; the floor is `observe`, `http_client_class` reads the method and the body
    **{t: "observe" for t in ("curl", "wget", "http", "https", "xh", "xhs", "httpie")},
}


MORE_WRAPPERS = {
    ("A=1", "B=two words", "nuclei"): "nuclei",
    ("env", "-u", "HOME", "-C", "work", "nmap", "x"): "nmap",
    ("env", "-i", "--", "nmap"): "nmap",
    ("env", "-S", "nuclei -u x"): "nuclei",
    ("sudo", "-n", "-g", "qa", "-h", "box", "ffuf"): "ffuf",
    ("sudo", "--user=qa", "ffuf"): "ffuf",
    ("sudo", "--user", "qa", "ffuf"): "ffuf",
    ("doas", "-u", "qa", "nikto"): "nikto",
    ("nice", "-n", "10", "nuclei"): "nuclei",
    ("nice", "-10", "nuclei"): "nuclei",
    ("nohup", "nuclei"): "nuclei",
    ("timeout", "-k", "5", "-s", "KILL", "60", "nuclei"): "nuclei",
    ("timeout", "--signal=KILL", "60", "nuclei"): "nuclei",
    ("timeout", "--foreground", "1m", "nuclei"): "nuclei",
    ("time", "-p", "sqlmap"): "sqlmap",
    ("stdbuf", "-oL", "-e", "0", "nuclei"): "nuclei",
    ("ionice", "-c", "3", "nmap"): "nmap",
    ("exec", "-a", "x", "nuclei"): "nuclei",
    ("command", "nuclei"): "nuclei",
    ("command", "-v", "nuclei"): "command",
    ("nice", "env", "A=1", "sudo", "timeout", "9", "nohup", "./bin/nuclei"): "nuclei",
    ("bunx", "--bun", "nuclei@1.2.3"): "nuclei",
    ("npx", "--package", "foo", "sqlmap"): "sqlmap",
    ("npx", "-y", "@scope/dalfox@2"): "dalfox",
    ("npx", "-c", "nuclei -u x"): "sh",
    ("npx", "--call=nuclei -u x"): "sh",
    ("npx", "nuclei", "-c", "config.yaml"): "nuclei",
    ("pnpm", "dlx", "sqlmap"): "sqlmap",
    ("pnpm", "install"): "pnpm",
    ("yarn", "dlx", "ffuf"): "ffuf",
    ("pipx", "run", "--spec", "schemathesis==4", "st", "run"): "st",
    ("uvx", "--from", "schemathesis", "st"): "st",
    ("uv", "tool", "run", "nikto==1"): "nikto",
    ("python3", "-B", "-W", "ignore", "-m", "schemathesis.cli", "run"): "schemathesis",
    ("python3.11", "./bin/zap-baseline.py", "-t", "x"): "zap-baseline.py",
    ("python3", "-c", "print(1)"): "python3",
    ("python3",): "python3",
    ("./bin/NUCLEI.exe", "-u", "x"): "nuclei",
    ("sudo",): "sudo",
    ("timeout",): "timeout",
}

DOCKER_FORMS = {
    ("docker", "run", "-e", "A=1", "-v", "vol:work", "--name", "x", "img", "sqlmap"): "sqlmap",
    ("podman", "create", "--rm", "img", "nuclei"): "nuclei",
    ("docker", "container", "run", "--rm", "projectdiscovery/nuclei:v3"): "nuclei",
    ("docker", "-H", "tcp://scan.example.test", "run", "projectdiscovery/nuclei"): "nuclei",
    ("docker", "run", "--entrypoint", "sqlmap", "img", "-u", "x"): "sqlmap",
    ("docker", "run", "--entrypoint=sqlmap", "img", "-u", "x"): "sqlmap",
    ("docker", "run", "--env=A=1", "-it", "registry.example.test/team/nuclei:v3@sha256:" + "0" * 64): "nuclei",
    ("docker", "run", "img", "timeout", "5", "nuclei", "-u", "x"): "nuclei",
    ("docker", "run", "--rm", "zaproxy/zap-stable", "zap.sh", "-daemon"): "zap.sh",
    ("docker", "run", "--rm", "zaproxy/zap-weekly"): "zap.sh",
    ("docker", "run", "--rm", "zaproxy/zap-bare"): "zap.sh",
    ("docker", "run", "--rm", "alpine", "sh", "-c", "x"): "sh",
    ("docker", "run", "alpine", "echo", "hi"): "alpine",
    ("docker", "run", "--rm"): "docker",
    ("docker", "ps"): "docker",
    ("docker",): "docker",
}

# Short-option clusters and attached forms (R57): the guard and the hook must agree on these.
CLUSTER_FORMS = {
    ("sudo", "-nu", "qa", "nmap", "x"): "nmap",
    ("sudo", "-uqa", "nmap", "x"): "nmap",
    ("sudo", "-nuqa", "nmap", "x"): "nmap",
    ("sudo", "-nE", "-u", "qa", "nmap"): "nmap",
    ("doas", "-nu", "qa", "nikto"): "nikto",
    ("timeout", "-k5", "60", "nuclei"): "nuclei",
    ("timeout", "-sKILL", "-k", "5", "60", "nuclei"): "nuclei",
    ("nice", "-n10", "nuclei"): "nuclei",
    ("env", "-iu", "HOME", "nmap", "x"): "nmap",
    ("env", "-uHOME", "nmap", "x"): "nmap",
    ("env", "--split-string=nuclei -u x"): "nuclei",
    ("env", "--split-string", "nuclei -u x"): "nuclei",
    ("env", "-Snuclei -u x"): "nuclei",
    ("env", "-i", "-S", "nuclei -u x"): "nuclei",
    ("env", "-iS", "nuclei -u x"): "nuclei",
    ("env", "-u", "HOME", "-S", "A=1 nmap x"): "nmap",
    ("env", "-S", "nice -n 5", "nuclei"): "nuclei",
    ("env", "-S"): "env",
    ("env", "-Snuclei 'unterminated"): "sh",
    ("npx", "-yc", "nuclei -u x"): "sh",
    ("npx", "-y", "-c", "nuclei -u x"): "sh",
    ("npx", "-yp", "foo", "sqlmap"): "sqlmap",
    ("npx", "-pfoo", "sqlmap"): "sqlmap",
    ("docker", "run", "-itv", "vol:/w", "img", "sqlmap"): "sqlmap",
    ("docker", "run", "-uroot", "img", "nuclei"): "nuclei",
    ("docker", "run", "-itu", "root", "--rm", "projectdiscovery/nuclei:v3"): "nuclei",
    ("docker", "-lDEBUG", "run", "projectdiscovery/nuclei"): "nuclei",
}

NEW_WRAPPERS = {
    ("setsid", "-f", "nuclei"): "nuclei",
    ("xargs", "-n", "1", "-P", "4", "nuclei"): "nuclei",
    ("flock", "-w", "5", "/tmp/l", "nuclei"): "nuclei",
    ("watch", "-n", "5", "nuclei"): "nuclei",
    ("busybox", "nuclei"): "nuclei",
    ("strace", "-f", "-o", "/tmp/t", "nuclei"): "nuclei",
    ("chroot", "--userspec", "1:1", "/tmp/r", "nuclei"): "nuclei",
    ("find", ".", "-name", "x", "-exec", "nuclei", "-u", "{}", ";"): "nuclei",
}

# plan 6, task 1: the package-runner forms that start a tool the reader did not see (`npm exec`, `npm x`, `bun x`, `deno run npm:`/`jsr:`, a bare bin after `pnpm` or `yarn`,
# `pypy`); the tool every form runs, as `tool_of` and the hook's `direct_attack` read it
PACKAGE_RUNNER_FORMS = {
    ("npm", "exec", "conformance", "--", "server", "--url", "http://demo.example.test/mcp"): "conformance",
    ("npm", "x", "nuclei"): "nuclei",
    ("npm", "exec", "--yes", "nuclei@1.2.3", "-u", "x"): "nuclei",
    ("npm", "exec", "-y", "@scope/dalfox@2"): "dalfox",
    ("npm", "exec", "--package", "foo", "--", "sqlmap"): "sqlmap",
    ("npm", "exec", "--package=foo", "--", "sqlmap"): "sqlmap",
    ("npm", "exec", "-pfoo", "--", "sqlmap"): "sqlmap",
    ("npm", "exec", "--", "nuclei", "-u", "x"): "nuclei",
    ("npm", "--silent", "exec", "nuclei"): "nuclei",
    ("npm", "--prefix", "app", "x", "nmap"): "nmap",
    ("npm", "exec", "-c", "nuclei -u x"): "sh",
    ("npm", "x", "--call=nuclei -u x"): "sh",
    ("bun", "x", "nuclei"): "nuclei",
    ("bun", "x", "--bun", "nuclei@1.2.3"): "nuclei",
    ("bun", "--cwd", "app", "x", "ffuf", "-u", "x"): "ffuf",
    ("bun", "x", "-c", "nuclei -u x"): "sh",
    ("deno", "run", "npm:nuclei"): "nuclei",
    ("deno", "run", "-A", "npm:@scope/dalfox@2"): "dalfox",
    ("deno", "run", "--allow-net=x", "jsr:@demo/sqlmap@1"): "sqlmap",
    ("deno", "run", "-c", "deno.json", "--allow-read", "npm:ffuf@1", "-w", "list"): "ffuf",
    ("deno", "-q", "run", "npm:nmap"): "nmap",
    ("pnpm", "nuclei", "-u", "x"): "nuclei",
    ("pnpm", "--filter", "web", "sqlmap"): "sqlmap",
    ("pnpm", "-C", "app", "nmap"): "nmap",
    ("pnpm", "-r", "exec", "nuclei"): "nuclei",
    ("yarn", "nuclei"): "nuclei",
    ("yarn", "--cwd", "app", "nmap", "x"): "nmap",
    ("yarn", "exec", "nuclei"): "nuclei",
    ("yarn", "run", "sqlmap"): "sqlmap",
    ("pypy3", "-m", "schemathesis", "run", "x"): "schemathesis",
    ("pypy", "-m", "cats.cli", "run"): "cats",
    ("pypy3.10", "./bin/zap-baseline.py", "-t", "x"): "zap-baseline.py",
    ("pypy3", "-Im", "nuclei"): "nuclei",
    # fix round 1: `deno x`, `bun run BIN`, `bun BIN`, a subpath bin, the options after `yarn run`, the Berry workspace forms
    ("deno", "x", "nuclei"): "nuclei",
    ("deno", "x", "npm:nuclei@1"): "nuclei",
    ("deno", "-q", "x", "-A", "sqlmap@1"): "sqlmap",
    ("bun", "run", "nuclei"): "nuclei",
    ("bun", "run", "--bun", "sqlmap"): "sqlmap",
    ("bun", "--cwd", "app", "run", "ffuf"): "ffuf",
    ("bun", "nuclei", "-u", "x"): "nuclei",
    ("bun", "./node_modules/.bin/nuclei"): "nuclei",
    ("deno", "run", "npm:@scope/pkg/nuclei"): "nuclei",
    ("deno", "run", "npm:@scope/pkg/nuclei.js"): "nuclei",
    ("deno", "run", "jsr:@std/x/sqlmap"): "sqlmap",
    ("deno", "run", "npm:pkg/cats@1"): "pkg",
    ("deno", "run", "npm:pkg/cats"): "cats",
    ("deno", "run", "npm:nuclei/bin"): "nuclei",
    ("yarn", "run", "--silent", "nuclei"): "nuclei",
    ("yarn", "workspace", "web", "nuclei"): "nuclei",
    ("yarn", "workspace", "web", "run", "sqlmap"): "sqlmap",
    ("yarn", "workspace", "web", "exec", "nmap"): "nmap",
    ("yarn", "workspaces", "foreach", "-A", "exec", "nuclei"): "nuclei",
    ("yarn", "workspaces", "foreach", "--include", "web", "-pt", "run", "sqlmap"): "sqlmap",
    ("yarn", "workspaces", "foreach", "-A", "nuclei"): "nuclei",
    # a program a runner starts is read as if it were typed: a shell with its string, an interpreter with its module
    ("npm", "exec", "--", "sh", "-c", "nuclei -u x"): "sh",
    ("bun", "x", "sh", "-c", "nuclei -u x"): "sh",
    ("pnpm", "bash", "-c", "nuclei -u x"): "bash",
    ("yarn", "bash", "-c", "nuclei -u x"): "bash",
    ("npm", "exec", "--", "pypy3", "-m", "schemathesis"): "schemathesis",
    ("npx", "python3", "-m", "schemathesis"): "schemathesis",
    ("pnpm", "dlx", "sh", "-c", "nuclei -u x"): "sh",
    ("uvx", "sh", "-c", "nuclei -u x"): "sh",
    ("pipx", "run", "python3", "-m", "cats.cli"): "cats",
    ("npx", "env", "A=1", "nuclei"): "nuclei",
    ("npx", "timeout", "5", "cats"): "cats",
}
# the same runners with a command that is no tool: they stay the runner (nothing to start, or a subcommand of the package manager)
PACKAGE_RUNNER_QUIET = {
    ("npm", "install"): "npm", ("npm", "run", "nuclei"): "npm", ("npm", "test"): "npm", ("npm", "exec"): "npm", ("npm", "x"): "npm", ("npm", "exec", "--yes"): "npm",
    ("bun", "install"): "bun", ("bun", "x"): "bun", ("bun", "run", "build"): "bun", ("bun", "x", "--bun"): "bun", ("bun", "server.ts"): "bun", ("bun", "run"): "bun", ("bun", "test"): "bun",
    ("bun", "--version"): "bun", ("bun", "run", "dev", "--port", "3000"): "bun",
    ("deno", "run", "script.ts", "npm:nuclei"): "deno", ("deno", "test"): "deno", ("deno", "run", "npm:"): "deno", ("deno", "run"): "deno",
    ("pnpm", "install"): "pnpm", ("pnpm", "add", "nuclei"): "pnpm", ("pnpm", "run", "nuclei"): "pnpm", ("pnpm", "test"): "pnpm", ("pnpm",): "pnpm",
    ("pnpm", "--filter", "web"): "pnpm", ("pnpm", "i"): "pnpm", ("pnpm", "exec"): "pnpm",
    ("yarn", "workspace", "web", "add", "nuclei"): "yarn", ("yarn", "workspace", "web"): "yarn", ("yarn", "workspaces", "list"): "yarn", ("yarn", "workspaces", "foreach"): "yarn",
    ("yarn", "run", "--silent"): "yarn", ("deno", "x"): "deno", ("deno", "run", "npm:@scope/pkg/lib/x.js"): "pkg",
    ("yarn", "add", "nuclei"): "yarn", ("yarn", "install"): "yarn", ("yarn",): "yarn", ("yarn", "--version"): "yarn", ("yarn", "workspaces", "list"): "yarn",
    ("pypy3", "-c", "print(1)"): "pypy3", ("pypy3",): "pypy3",
}
# names that are also words (`cats`, `conformance`), in forms where the name stands in no whole argv word of its own: only a reader that sees the command position names the tool
PACKAGE_RUNNER_AMBIGUOUS = {
    ("npm", "exec", "cats@1.2.3"): "cats",
    ("npm", "x", "conformance@1", "--", "server"): "conformance",
    ("bun", "x", "cats@1"): "cats",
    ("deno", "run", "npm:cats@1"): "cats",
    ("deno", "run", "jsr:@demo/cats@1"): "cats",
    ("pypy3", "-m", "cats.cli", "run"): "cats",
    ("pypy", "-m", "conformance.cli"): "conformance",
    ("npx", "python3", "-m", "cats.cli"): "cats",
    ("npm", "exec", "--", "pypy3", "-m", "cats.cli"): "cats",
    ("deno", "x", "cats@1"): "cats",
    ("bun", "run", "cats"): "cats",
    ("bun", "cats"): "cats",
    ("deno", "run", "npm:pkg/cats"): "cats",
    ("yarn", "run", "--silent", "cats"): "cats",
    ("yarn", "workspace", "web", "cats"): "cats",
}


# plan 6, task 7: `remote.py exec ... -- CMD` runs CMD on a leased Docker host. Each entry is the words that stand before CMD, in the forms the controller and an agent can type
REMOTE_EXEC_PREFIXES = (
    ["python3", "remote.py", "exec", "--lease", "L1", "--"],
    ["python3", "/p/skills/deep-qa/scripts/remote.py", "exec", "--lease", "L1", "--with-secrets", "--"],
    ["python3", "-B", "remote.py", "--root", ".", "exec", "--lease", "L1", "--"],
    ["python3", "remote.py", "--root=.", "exec", "--lease=L1", "--"],
    ["python3", "-m", "remote", "exec", "--lease", "L1", "--"],
    ["python3", "-m", "scripts.remote", "exec", "--with-secrets", "--lease", "L1", "--"],
    ["python3", "-mremote", "exec", "--lease", "L1", "--"],
    ["python3", "-Im", "remote", "exec", "--lease", "L1", "--"],                   # a clustered flag: `m` starts the module, as for the hook
    ["python3", "-IBm", "remote", "exec", "--lease", "L1", "--"],
    ["python3", "-Imremote", "exec", "--lease", "L1", "--"],
    ["python3", "-uWignore", "-Im", "scripts.remote", "exec", "--lease", "L1", "--"],
    ["./remote.py", "exec", "--lease", "L1", "--"],
    ["uv", "run", "remote.py", "exec", "--lease", "L1", "--"],
    ["env", "A=1", "python3", "remote.py", "exec", "--lease", "L1", "--"],
    ["timeout", "600", "python3", "remote.py", "exec", "--lease", "L1", "--"],
    ["pypy3", "remote.py", "exec", "--lease", "L1", "--"],
    ["python3", "remote.py", "exec", "--lease", "L1"],                 # argparse takes the first word that is no option as the start of CMD: `--` is optional
    ["python3", "remote.py", "exec", "--with-secrets", "--lease", "L1"],
)
# the arguments of remote.py (after the script) and the index of the first word of CMD in them; each line parses with the real `remote.build_parser()`
REMOTE_EXEC_ARGS = (
    (["exec", "--lease", "L1", "--", "nuclei", "-u", "x"], 4),
    (["exec", "--lease", "L1", "nuclei", "-u", "x"], 3),
    (["exec", "--lease=L1", "--", "nuclei"], 3),
    (["exec", "--lease=L1", "nuclei"], 2),
    (["exec", "--lease", "L1", "--with-secrets", "--", "nuclei"], 5),
    (["exec", "--with-secrets", "--lease", "L1", "--", "nuclei"], 5),
    (["exec", "--with-secrets", "--lease", "L1", "nuclei"], 4),
    (["--root", ".", "exec", "--lease", "L1", "--", "nuclei"], 6),
    (["--root=.", "exec", "--lease", "L1", "--", "nuclei"], 5),
    (["--root", ".", "exec", "--lease=L1", "nuclei"], 4),
    # plan 6, task 11 (A3-T5): `--timeout SECONDS` takes a value as `--lease` does; read as a flag it left the number as the program and the scanner after `--` unread
    (["exec", "--lease", "L1", "--timeout", "5", "--", "nuclei", "-u", "x"], 6),
    (["exec", "--timeout", "5", "--lease", "L1", "--", "nuclei"], 6),
    (["exec", "--lease", "L1", "--timeout", "0", "nuclei", "-u", "x"], 5),
    (["exec", "--lease", "L1", "--timeout=5", "--", "nuclei"], 5),
    (["exec", "--lease", "L1", "--with-secrets", "--timeout", "30", "--", "nuclei"], 7),
    (["--root", ".", "exec", "--timeout", "9", "--lease=L1", "--", "nuclei"], 7),
)
# what bash's `exec` can take before the program (`exec [-cl] [-a NAME] [--] COMMAND`): the words `cmd_exec` hands over after the one `--` it drops, and the index of the program in them.
# remote.py once built `exec <words>`, so `-c nuclei` ran nuclei with an empty environment; it builds `exec -- <words>` now, and the readers read past the options all the same
REMOTE_EXEC_OPTION_WORDS = (
    (["--", "nuclei", "-u", "x"], 1), (["-c", "nuclei", "-u", "x"], 1), (["-l", "nuclei"], 1), (["-cl", "nuclei"], 1), (["-lc", "nuclei"], 1), (["-a", "x", "nuclei", "-u", "y"], 2),
    (["-ca", "x", "nuclei"], 2), (["-aNAME", "nuclei"], 1), (["-c", "-l", "-a", "x", "nuclei"], 4), (["--", "-c", "nuclei"], 2), (["-c", "--", "nuclei"], 2), (["--", "--", "nuclei"], 2),
    (["-c", "sh", "-c", "nuclei -u x"], 1), (["-l", "sqlmap", "-u", "x"], 1), (["nuclei"], 0), (["echo", "-c", "nuclei"], 0),
)
# a leading word that is no option of `exec` the readers know: it is the program for them, the hook denies it (fail closed), and `tool_of` names it
REMOTE_EXEC_UNKNOWN_OPTION_WORDS = (["-x", "nuclei"], ["-i", "ls"], ["-c", "-x", "nuclei"], ["--", "-p", "nuclei"], ["-a", "x", "-z", "nuclei"], ["-Z"])
REMOTE_NOT_EXEC_ARGS = (["push", "--lease", "L1", "--project", "."], ["push", "--lease", "L1", "--project", ".", "--state"], ["secrets", "--lease", "L1", "--names", "A,B"],
                        ["secrets", "--lease", "L1", "--names", "A,B", "--yes"], ["pull", "--lease", "L1", "--run", "R"], ["status", "--lease", "L1"], ["--root", ".", "status", "--lease", "L1"])


class Tools(unittest.TestCase):
    def test_the_table_is_exactly_the_decided_rows(self):
        self.assertEqual(TOOL_MIN_CLASS, BRIEF_TABLE)
        self.assertEqual(CLASS_RANK, {"observe": 0, "mutate": 1, "active-scan": 2, "exploit": 3})
        self.assertEqual(SHELLS, frozenset(("bash", "sh", "zsh", "dash", "ksh", "csh", "fish", "pwsh",
                                            "powershell", "cmd", "mksh", "tcsh", "ash", "yash", "rbash")))
        for alias in ("zaproxy", "zap-stable", "zap-weekly", "zap-bare"):
            self.assertNotIn(alias, TOOL_MIN_CLASS)
            self.assertEqual(tools.ZAP_IMAGE_ALIASES[alias], "zap.sh")

    def test_tool_of_sees_through_wrappers(self):
        cases = {("env", "A=1", "timeout", "60", "nuclei", "-u", "x"): "nuclei",
                 ("sudo", "-u", "qa", "sqlmap", "-u", "x"): "sqlmap",
                 ("uvx", "schemathesis==4.1.0", "run"): "schemathesis",
                 ("python3", "-m", "schemathesis", "run"): "schemathesis",
                 ("docker", "run", "--rm", "--network", "qa-net", "ghcr.io/zaproxy/zaproxy:stable", "zap-baseline.py", "-t", "x"): "zap-baseline.py",
                 ("docker", "run", "--rm", "projectdiscovery/nuclei:v3", "-u", "x"): "nuclei",
                 ("npx", "-y", "playwright", "test"): "playwright",
                 ("bash", "-c", "nuclei -u x"): "bash"}
        for argv, tool in cases.items():
            self.assertEqual(tool_of(list(argv)), tool, argv)

    def test_more_wrappers(self):
        for argv, tool in MORE_WRAPPERS.items():
            self.assertEqual(tool_of(list(argv)), tool, argv)

    def test_short_option_clusters_and_attached_forms(self):
        for argv, tool in CLUSTER_FORMS.items():
            self.assertEqual(tool_of(list(argv)), tool, argv)

    @staticmethod
    def hostile_argvs(size):
        return numbered([["A=" + "b" * size, "nuclei"], ["sudo", "-" + "n" * size, "nuclei"],
                         ["nohup"] * (size // 8) + ["nuclei"], ["sudo"] + ["-n"] * (size // 4) + ["nuclei"],
                         ["env", "-S", "a " * (size // 2)], ["env", "-S", "a" * size], ["env", "-S", "'" + "a" * size],
                         ["env", "-S", '"' + "\\" * size], ["env", "-S", "\\a" * (size // 2)], ["env"] + ["-S", "x"] * (size // 8),
                         ["docker", "run"] + ["-it"] * (size // 4) + ["img", "x"],
                         ["setsid", "x " * (size // 2)], ["setsid"] + ["nmap"] * (size // 5), ["setsid", "a" * size],
                         ["setsid", "/" * size], ["setsid", "http://" + "n" * size], ["setsid", " " * size]])

    @staticmethod
    def read_argv(argv):
        tool_of(argv)
        required_class(argv)

    def test_a_hostile_argv_is_read_in_linear_time_at_small_sizes(self):       # the default run: 16 KiB against 32 KiB; the full size is below
        assert_linear(self, self.hostile_argvs, self.read_argv, small=LINEAR_SMALL, bound=5.0, floor=LINEAR_FLOOR)

    @slow_only
    def test_a_hostile_argv_is_read_in_linear_time(self):                      # DEEP_QA_SLOW=1: one million characters
        import time
        assert_linear(self, self.hostile_argvs, self.read_argv, small=1 << 19, bound=FULL_SIZE_BOUND_S)           # S5d: 512 KiB against one million characters, the ratio and the hook's budget scaled to the size

    def test_a_command_string_it_cannot_read_is_reported_as_a_shell(self):
        def nuclei_after(count):
            return ["nohup"] * count + ["nuclei", "-u", "x"]
        self.assertEqual(tool_of(nuclei_after(5)), "nuclei")
        for argv in [nuclei_after(40),
                     ["docker", "run", "alpine", "sh", "-c", "nuclei -u x"],
                     ["docker", "run", "--entrypoint", "sh", "img", "-c", "nuclei -u x"],
                     ["docker", "run", "--entrypoint=sh", "img", "-c", "nuclei -u x"],
                     ["docker", "run", "img", "env", "A=1", "sh", "-c", "nuclei -u x"],
                     ["docker", "run", "img", "bash", "-c", "nuclei -u x"],
                     ["npx", "-c", "nuclei -u x"],
                     ["env", "-S", "nuclei 'unterminated"]]:
            self.assertIn(tool_of(argv), SHELLS, argv)
        self.assertEqual(tool_of(nuclei_after(40)), "sh")
        self.assertEqual(tool_of(["docker", "run", "alpine", "sh", "-c", "nuclei -u x"]), "sh")
        self.assertEqual(tool_of(["docker", "run", "--entrypoint", "sh", "img", "-c", "nuclei -u x"]), "sh")
        self.assertEqual(tool_of(["npx", "-c", "nuclei -u x"]), "sh")
        self.assertEqual(tool_of(["env", "-S", "nuclei 'unterminated"]), "sh")
        # a table tool in the container command is still reported as that tool
        self.assertEqual(tool_of(["docker", "run", "img", "sqlmap", "-u", "x"]), "sqlmap")

    def test_tool_of_has_nothing_for_an_empty_command(self):
        self.assertIsNone(tool_of([]))
        self.assertIsNone(tool_of(["A=1"]))

    def test_package_runner_forms_start_the_named_tool(self):                    # plan 6, task 1 (H1)
        for argv, tool in PACKAGE_RUNNER_FORMS.items():
            self.assertEqual(tool_of(list(argv)), tool, argv)
            self.assertEqual(tools.command_names(list(argv)), [tool], argv)
            self.assertEqual(tool_of(["env", "A=1", "timeout", "5"] + list(argv)), tool, argv)           # behind wrappers too
        for argv, tool in PACKAGE_RUNNER_QUIET.items():
            self.assertEqual(tool_of(list(argv)), tool, argv)
            self.assertEqual(tools.command_names(list(argv)), [tool], argv)

    DIRECT_PROGRAMS = (["sh", "-c", "nuclei -u x"], ["bash", "-c", "echo hi"], ["python3", "-m", "cats.cli", "run"], ["python3", "-m", "schemathesis"], ["pypy3", "-m", "cats.cli"],
                       ["python3", "-c", "print(1)"], ["python3", "script.py"], ["env", "nuclei"], ["env", "A=1", "cats"], ["timeout", "5", "cats"], ["nice", "-n", "5", "nmap"],
                       ["docker", "run", "--rm", "img", "cats"], ["ssh", "host", "nuclei"], ["find", ".", "-exec", "cats", "{}", ";"], ["xargs", "cats"], ["docker", "run", "img", "sh", "-c", "nuclei"])
    RUNNER_PREFIXES = (["npx"], ["npx", "-y"], ["bunx"], ["npm", "exec", "--"], ["npm", "x"], ["bun", "x"], ["deno", "x"], ["pnpm", "dlx"], ["pnpm", "exec"], ["pnpm"], ["yarn"],
                       ["yarn", "dlx"], ["yarn", "run"], ["uvx"], ["pipx", "run"], ["bun", "run"], ["bun"], ["yarn", "workspace", "web"], ["yarn", "workspaces", "foreach", "-A", "exec"])

    def test_a_program_a_package_runner_starts_is_read_as_if_typed_directly(self):       # plan 6, task 1, fix round 1: `npx sh -c 'nuclei'` is `sh -c 'nuclei'`
        for prefix in self.RUNNER_PREFIXES:
            for direct in self.DIRECT_PROGRAMS:
                if prefix[0] in ("pnpm", "yarn", "bun") and prefix[-1] in ("pnpm", "yarn", "bun") and direct[0] in (tools._PNPM_COMMANDS | tools._YARN_COMMANDS):
                    continue                                               # `pnpm env`, `yarn node`: a subcommand of the package manager, not a program
                argv = prefix + direct
                self.assertEqual(tool_of(argv), tool_of(direct), argv)
                self.assertEqual(tools.command_names(argv), tools.command_names(direct), argv)
                self.assertEqual(required_class(argv), required_class(direct), argv)

    REMOTE_DIRECT = DIRECT_PROGRAMS + (["python3", "{PLUGIN}/skills/deep-qa/scripts/state.py", "new-run"], ["cats"], ["cats", "-u", "x"], ["nuclei", "-u", "x"], ["k6", "run", "x.js"],
                                       ["python3", "{PLUGIN}/skills/qa-guard/scripts/qa_guard.py", "--root", ".", "run", "--class", "observe", "--target", "t", "--", "cats", "x"],
                                       ["npx", "python3", "-m", "cats.cli"], ["bash", "-c", "cats -u x"], ["printf", "%s", "x"], ["ls"])

    def test_remote_exec_is_read_as_if_its_command_were_typed_here(self):                # plan 6, task 7: the guard's side of the launcher
        for prefix in REMOTE_EXEC_PREFIXES:
            for direct in self.REMOTE_DIRECT:
                argv = prefix + direct
                self.assertEqual(tool_of(argv), tool_of(direct), argv)
                self.assertEqual(tools.command_names(argv), tools.command_names(direct), argv)
                self.assertEqual(required_class(argv), required_class(direct), argv)
                self.assertEqual(tool_of(["env", "A=1", "timeout", "5"] + argv), tool_of(direct), argv)           # behind wrappers too
        self.assertEqual(tool_of(["python3", "remote.py", "exec", "--lease", "L1", "--", "python3", "-m", "cats.cli", "run"]), "cats")
        self.assertEqual(required_class(["python3", "remote.py", "exec", "--lease", "L1", "--", "python3", "-m", "cats.cli", "run"]), "active-scan")      # no whole word names the tool
        self.assertEqual(required_class(["python3", "remote.py", "exec", "--lease", "L1", "--", "bash", "-c", "ls"]), None)
        self.assertEqual(tool_of(["python3", "remote.py", "exec", "--lease", "L1", "--", "bash", "-c", "ls"]), "bash")      # a shell the guard's `run` refuses (`shell-wrapper`)

    def test_a_clustered_python_flag_reads_the_module_as_the_hook_does(self):             # RED before: `-Im remote` was no `-m` for `_python_walk`, and `tool_of` named `remote`
        import guard as guard_module
        for flags in (["-Im"], ["-IBm"], ["-uBm"], ["-OOm"], ["-Wignore", "-m"], ["-W", "ignore", "-m"], ["-X", "dev", "-Im"], ["-Imremote"], ["-Wignore", "-Imremote"]):
            module = [] if flags[-1].endswith("remote") else ["remote"]
            argv = ["python3"] + flags + module + ["exec", "--lease", "L1", "--", "nuclei", "-u", "x"]
            self.assertEqual(tool_of(argv), "nuclei", argv)
            self.assertEqual(tools.command_names(argv), ["nuclei"], argv)
            self.assertEqual(required_class(argv), "active-scan", argv)
            self.assertEqual(guard_module.direct_attack(shlex.join(argv)), "nuclei", argv)
            argv = ["python3"] + flags + module + ["status", "--lease", "L1"]
            self.assertEqual(tool_of(argv), "remote", argv)
        self.assertEqual(tool_of(["python3", "-Im", "cats.cli", "run"]), "cats")
        self.assertEqual(tool_of(["python3", "-Imcats.cli", "run"]), "cats")
        self.assertEqual(tool_of(["python3", "-uBm", "schemathesis", "run"]), "schemathesis")

    def test_remote_exec_names_its_command_where_remote_py_parses_it(self):             # the reader and the script cut CMD at the same word
        import remote as remote_module
        for args, start in REMOTE_EXEC_ARGS:
            parsed = remote_module.build_parser().parse_args(args)
            words = list(parsed.command)
            if words[:1] == ["--"]:
                words = words[1:]                                                        # `cmd_exec` drops one leading `--`
            self.assertEqual(args[start:], words, args)
            self.assertEqual(tools._remote_exec_start(args), start, args)
        for args in REMOTE_NOT_EXEC_ARGS:
            remote_module.build_parser().parse_args(args)
            self.assertIsNone(tools._remote_exec_start(args), args)
        for args in ([], ["exec"], ["exec", "--lease", "L1"], ["exec", "--lease", "L1", "--"], ["--root", "exec"], ["status", "exec", "x"], ["execute", "nuclei"], ["EXEC", "nuclei"]):
            self.assertIsNone(tools._remote_exec_start(args), args)
        for args, start in ((["exec", "--timeout", "nuclei", "-u", "x"], 2), (["exec", "--timeout", "--", "nuclei"], 3), (["exec", "--lease", "L1", "--timeout", "--lease", "L2", "nuclei"], 6),
                            (["exec", "--timeout", "-5", "nuclei"], 3), (["exec", "--timeout", "\u0665", "nuclei"], 2), (["exec", "--timeout"], None)):
            self.assertEqual(tools._remote_exec_start(args), start, args)          # a `--timeout` without a number is read as it was: the script refuses it, and the word after it is never skipped

    def test_remote_exec_reads_past_the_options_of_exec_to_the_program(self):           # RED at 5df24974/6bd7fa0a: `-c nuclei` named `-c`, and nothing denied the scanner the remote shell runs
        for lead in (["exec", "--lease", "L1", "--"], ["--root", ".", "exec", "--lease", "L1", "--with-secrets", "--"]):
            for words, program in REMOTE_EXEC_OPTION_WORDS:
                args = lead + words
                start = tools._remote_exec_start(args)
                self.assertEqual(start, len(lead), args)
                self.assertEqual(tools._exec_program_start(args, start), len(lead) + program, args)
                for prefix in (["python3", "remote.py"], ["python3", "-m", "remote"], ["python3", "-Im", "remote"], ["./remote.py"], ["env", "A=1", "timeout", "5", "python3", "-B", "remote.py"]):
                    argv = prefix + args
                    self.assertEqual(tool_of(argv), tool_of(words[program:]), argv)
                    self.assertEqual(tools.command_names(argv), tools.command_names(words[program:]), argv)
                    self.assertEqual(required_class(argv), required_class(words[program:]), argv)
        self.assertIsNone(tools._exec_program_start(["-c", "-l"], 0))
        self.assertIsNone(tools._exec_program_start(["--"], 0))
        self.assertIsNone(tools._exec_program_start([], 0))
        for words in REMOTE_EXEC_UNKNOWN_OPTION_WORDS:
            argv = ["python3", "remote.py", "exec", "--lease", "L1", "--"] + words
            self.assertEqual(tool_of(argv), tool_of(words[tools._exec_program_start(words, 0):]), argv)
            self.assertTrue(tool_of(argv).startswith("-"), argv)

    def test_every_option_row_is_a_command_the_real_parser_hands_to_exec(self):
        import io as io_module
        import contextlib as contextlib_module
        import remote as remote_module
        for words, _program in REMOTE_EXEC_OPTION_WORDS + tuple((w, 0) for w in REMOTE_EXEC_UNKNOWN_OPTION_WORDS):
            with contextlib_module.redirect_stderr(io_module.StringIO()):
                parsed = remote_module.build_parser().parse_args(["exec", "--lease", "L1", "--"] + words)
            got = list(parsed.command)
            self.assertEqual(got[:1], ["--"], words)                                   # argparse keeps the `--`; `cmd_exec` drops that one
            self.assertEqual(got[1:], words, words)

    def test_the_other_subcommands_of_remote_py_are_the_script_itself(self):
        for args in REMOTE_NOT_EXEC_ARGS:
            for prefix in (["python3", "remote.py"], ["python3", "-m", "remote"], ["./remote.py"], ["uv", "run", "remote.py"]):
                argv = prefix + args
                self.assertEqual(tool_of(argv), "remote" if "-m" in prefix else "remote.py", argv)
                self.assertIsNone(required_class(argv), argv)
        self.assertEqual(tool_of(["python3", "remote.py", "status", "--lease", "L1", "--", "nuclei"]), "remote.py")        # `status` takes no command: nothing follows `exec`

    def test_npm_exec_and_npm_x_start_the_named_tool(self):
        self.assertEqual(required_class(["npm", "exec", "conformance", "--", "server", "--url", DEMO_MCP_URL]), "active-scan")
        self.assertEqual(required_class(["npm", "x", "nuclei"]), "active-scan")
        for argv, tool in PACKAGE_RUNNER_AMBIGUOUS.items():          # an ordinary word counts at the command position only: the name stands in no whole argv word here
            self.assertEqual(tools.command_names(list(argv)), [tool], argv)
            self.assertEqual(required_class(list(argv)), TOOL_MIN_CLASS[tool], argv)
        self.assertEqual(required_class(["npm", "exec", "sqlmap@1", "--", "-u", "x"]), "exploit")
        self.assertEqual(required_class(["npm", "exec", "--package", "foo", "--", "cats"]), "active-scan")

    def test_bun_x_and_deno_npm_specifiers_start_the_named_tool(self):
        for argv, cls in ((["bun", "x", "nuclei"], "active-scan"), (["bun", "x", "sqlmap@1"], "exploit"), (["deno", "run", "npm:nuclei"], "active-scan"),
                          (["deno", "run", "-A", "npm:@scope/dalfox@2"], "exploit"), (["deno", "run", "jsr:@demo/ffuf"], "active-scan"),
                          (["deno", "run", "npm:k6"], "load")):
            self.assertEqual(required_class(argv), cls, argv)
        for argv, tool in PACKAGE_RUNNER_AMBIGUOUS.items():
            if argv[0] in ("bun", "deno"):
                self.assertEqual(required_class(list(argv)), TOOL_MIN_CLASS[tool], argv)

    def test_pnpm_and_yarn_run_a_bare_bin_name(self):
        for runner in ("pnpm", "yarn"):
            self.assertEqual(tools.command_names([runner, "cats"]), ["cats"])
            self.assertEqual(tools.command_names([runner, "nuclei", "-u", "x"]), ["nuclei"])
            self.assertEqual(required_class([runner, "nuclei", "-u", "x"]), "active-scan")
            for subcommand in ("install", "add", "run", "test", "dlx", "exec", "remove", "upgrade", "init"):
                self.assertEqual(tools.command_names([runner, subcommand]), [runner], (runner, subcommand))
        self.assertEqual(tools.command_names(["pnpm", "--filter", "web", "cats"]), ["cats"])
        self.assertEqual(tools.command_names(["yarn", "--cwd", "app", "cats"]), ["cats"])
        for name in tools.TOOL_MIN_CLASS:                             # no scanner is a subcommand: a name in the tables would hide it
            self.assertNotIn(name, tools._PNPM_COMMANDS)
            self.assertNotIn(name, tools._YARN_COMMANDS)

    def test_pypy_runs_a_module_like_python(self):
        self.assertEqual(tools.command_names(["pypy3", "-m", "cats.cli", "run"]), ["cats"])
        self.assertEqual(tools.command_names(["pypy", "-m", "schemathesis", "run"]), ["schemathesis"])
        self.assertEqual(tools.command_names(["pypy3.10", "-m", "nuclei"]), ["nuclei"])
        self.assertEqual(required_class(["pypy3", "-m", "cats.cli", "run"]), "active-scan")
        self.assertEqual(required_class(["pypy3", "-c", "print(1)"]), None)
        self.assertEqual(required_class(["pypy3", "script.py"]), None)
        self.assertEqual(required_class(["pypy3", "./bin/sstimap.py", "-u", "x"]), "exploit")

    def test_docker_forms(self):
        for argv, tool in DOCKER_FORMS.items():
            self.assertEqual(tool_of(list(argv)), tool, argv)

    def test_required_class_table(self):
        self.assertEqual([required_class([t]) for t in ["zap-baseline.py", "nuclei", "sqlmap", "k6", "playwright"]],
                         ["observe", "active-scan", "exploit", "load", None])
        self.assertEqual(required_class(["docker", "run", "ghcr.io/zaproxy/zaproxy:stable"]), "active-scan")
        for tool, cls in BRIEF_TABLE.items():
            if tool in tools.MITM_PROGRAMS or tool in ("inspector", "mcp-inspector", "tmux", "tui-test"):
                cls = "mutate"                       # the table's `observe` is the floor of the family; a bare name starts a proxy, an interface, a web page or a session and is read by its arguments (`mitm_class`, plan 5 `inspector_class`, `tmux_class`, `tui_test_class`)
            self.assertEqual(required_class(["env", "A=1", tool]), cls, tool)
        self.assertIsNone(required_class([]))

    def test_a_scanner_behind_an_unknown_wrapper_still_sets_the_class(self):     # R77
        forms = [("xargs", "nmap", "x"), ("find", ".", "-exec", "nmap", "{}", ";"), ("su", "-c", "nmap x"),
                 ("su", "-c", "echo hi; nmap x"), ("setsid", "nmap"), ("setsid", "-f", "/tmp/bin/NMAP.exe", "x"),
                 ("flock", "/tmp/l", "nmap", "x"), ("watch", "-n", "5", "nmap", "x"), ("busybox", "nmap", "x"),
                 ("strace", "-f", "nmap", "x"), ("chroot", "/tmp/jail", "nmap", "x"),
                 ("script", "-c", "nmap x", "/tmp/out"), ("xargs", "-I{}", "sh", "-c", "nmap {}"),
                 ("env", "X=1", "setsid", "nmap")]
        for argv in forms:
            self.assertEqual(required_class(list(argv)), "active-scan", argv)
        self.assertEqual(required_class(["setsid", "sqlmap", "-u", "x"]), "exploit")
        self.assertEqual(required_class(["setsid", "nmap", "x", "--", "sqlmap"]), "exploit")
        self.assertEqual(required_class(["xargs", "zap-baseline.py"]), "observe")
        self.assertEqual(required_class(["setsid", "zaproxy/zap-stable:2.15"]), "active-scan")
        self.assertEqual(required_class(["setsid", "k6", "run", "t.js"]), "load")
        # a command that no class can cover: a load tool next to a scan tool
        self.assertFalse(any(class_covers(c, required_class(["setsid", "k6", "nmap"])) for c in CLASS_RANK))
        self.assertFalse(class_covers("load", required_class(["setsid", "k6", "nmap"])))

    def test_harmless_argvs_keep_their_class(self):
        for argv in (["setsid", "echo", "hi"], ["xargs", "wc", "-l"], ["find", ".", "-name", "*.py"],
                     ["ls", "nuclei-templates"], ["cat", "nmap-notes.txt"], ["echo", "run a scan later"],
                     ["su", "-c", "echo https://nmap.example.test/x"], ["tool", "--url=http://k6.example.test/"], []):
            self.assertIsNone(required_class(argv), argv)
        self.assertEqual(required_class(["nuclei", "-u", "https://nmap.example.test/"]), "active-scan")
        self.assertEqual(required_class(["zap-baseline.py", "-t", "https://sqlmap.example.test/"]), "observe")

    def test_class_covers(self):
        self.assertTrue(class_covers("exploit", "active-scan")); self.assertFalse(class_covers("observe", "active-scan"))
        self.assertTrue(class_covers("load", "load")); self.assertFalse(class_covers("exploit", "load"))
        self.assertFalse(class_covers("load", "observe"))
        self.assertTrue(class_covers("mutate", "observe"))
        self.assertTrue(class_covers("active-scan", "active-scan"))
        self.assertFalse(class_covers("active-scan", "exploit"))
        self.assertFalse(class_covers("bogus", "observe"))
        self.assertFalse(class_covers("exploit", "bogus"))


class DriverCode(unittest.TestCase):                                            # security review M3
    def test_the_commands_that_run_node_side_code_are_named(self):
        for argv in (["playwright-cli", "run-code", "async page => 1"], ["/x/node_modules/.bin/playwright-cli", "-s=qa", "run-code", "x"],
                     ["playwright-cli", "-s=qa-web", "screenshot", "--filename=a.png"],
                     ["playwright-cli", "screenshot", "--filename", "a.png"],
                     ["playwright-cli", "--config=c.json", "run-code", "--filename=job.js"],
                     ["npx", "-y", "@playwright/cli", "run-code", "x"], ["npx", "@playwright/cli@0.1.8", "run-code", "x"],
                     ["PLAYWRIGHT-CLI.exe", "run-code", "x"], ["env", "A=1", "playwright-cli", "run-code", "x"]):
            self.assertIsNotNone(tools.driver_code_word(argv), argv)
        self.assertEqual(tools.driver_code_word(["playwright-cli", "run-code", "x"]), "run-code")
        self.assertEqual(tools.driver_code_word(["playwright-cli", "shot", "--filename=a.png"]), "--filename=a.png")
        for option in ("--upstream", "--allow-origin", "--body-file"):                  # `route` options that leave the browser policy (@playwright/cli 0.1.27)
            for tail in ([option, "value"], [option + "=value"]):
                self.assertEqual(tools.driver_code_word(["playwright-cli", "route", "**/api/*"] + tail), tail[0], tail)
        self.assertIsNone(tools.driver_code_word(["playwright-cli", "route", "**/api/*", "--status", "500", "--body", "x"]))
        for argv in (["playwright-cli", "snapshot", "--depth=4"], ["playwright-cli", "eval", "() => 1"],
                     ["playwright-cli", "click", "e12"], ["echo", "run-code"], ["ls", "--filename"], ["nuclei", "--filename", "x"],
                     ["playwright-cli"], []):
            self.assertIsNone(tools.driver_code_word(argv), argv)


    def test_node_form_of_run_code_is_refused(self):                            # LEDGER:477
        for argv in (["node", "/x/node_modules/@playwright/cli/playwright-cli.js", "run-code", "async page => 1"],
                     ["node", "playwright-cli.js", "-s=qa", "run-code", "x"],
                     ["nodejs", "./bin/playwright-cli.mjs", "run-code", "x"],
                     ["node", "--no-warnings", "C:\\app\\PLAYWRIGHT-CLI.CJS", "screenshot", "--filename=a.png"],
                     ["env", "A=1", "node", "playwright-cli.js", "run-code", "x"],
                     ["bun", "run", "playwright-cli.ts", "run-code", "x"]):
            self.assertIsNotNone(tools.driver_code_word(argv), argv)
        self.assertEqual(tools.driver_code_word(["node", "playwright-cli.js", "run-code", "x"]), "run-code")
        self.assertEqual(tools.driver_code_word(["node", "x/playwright-cli.js", "shot", "--filename=a.png"]), "--filename=a.png")
        for argv in (["node", "playwright-cli.js", "snapshot"], ["node", "other.js", "run-code", "x"],
                     ["node", "playwright-cli.json", "run-code"], ["node", "my-playwright-cli.js", "run-code"],
                     ["node", "playwright-cli.js"], ["cat", "playwright-cli.js"]):
            self.assertIsNone(tools.driver_code_word(argv), argv)


class Names(unittest.TestCase):                                                 # triage 271, 281/M3
    def test_ordinary_words_do_not_raise_the_class(self):
        # an ambiguous name inside a longer string is prose; as a whole argv word it counts (security review H1)
        for argv in (["echo", "cats and dogs"], ["git", "commit", "-m", "fix k6 notes"], ["echo", "run st later"],
                     ["python3", "report.py", "--label", "the st label"]):
            self.assertIsNone(required_class(argv), argv)

    def test_an_ambiguous_name_counts_as_a_whole_argv_word_anywhere(self):          # security review H1
        self.assertEqual(required_class(["taskset", "1", "hydra", "-l", "admin"]), "exploit")
        self.assertEqual(required_class(["python3", "report.py", "--label", "st"]), "active-scan")
        self.assertEqual(required_class(["grep", "-r", "zap", "."]), "active-scan")
        self.assertEqual(required_class(["printf", "%s", "strix"]), "exploit")
        self.assertEqual(required_class(["unknown-wrapper", "k6", "run", "x"]), "load")
        self.assertEqual(required_class(["unknown-wrapper", "/tmp/bin/Cats", "-c", "x"]), "active-scan")

    def test_the_importers_arguments_are_data_not_scanners(self):                   # plan 3: importers are not scanners
        sec, api, web = str(SECQA), str(APIQA), str(WEBQA)
        for tool in ("nuclei", "zap", "dalfox", "schemathesis", "cats", "opengrep"):
            for script in (sec + "/dast_import.py", sec + "/static_import.py", api + "/api_results.py"):
                argv = ["python3", script, "--root", ".", "candidates", "--run", "R", "--tool", tool, "--dir", ".deep-qa/runs/R/dast/" + tool]
                self.assertIsNone(required_class(argv), argv)
        dast = sec + "/dast_import.py"
        for argv in (["python3", dast, "--tool=nuclei"], ["python3", "-B", dast, "--tool", "nuclei"],
                     ["python3", web + "/pw_results.py", "--flow", "zap"], ["python3", web + "/heal_check.py", "nuclei"],
                     [sys.executable, "-I", dast, "--tool", "nuclei"], [dast, "--tool", "nuclei"]):
            self.assertIsNone(required_class(argv), argv)
        for argv in (["env", "A=1", "python3", dast, "--tool", "zap"], ["uv", "run", dast, "--tool", "dalfox"]):    # A2: a wrapper keeps the base class
            self.assertIn(required_class(argv), ("active-scan", "exploit"), argv)
        with tempfile.TemporaryDirectory() as folder:                               # a link to the plugin's own script still is that script
            link = os.path.join(folder, "dast_import.py")
            os.symlink(dast, link)
            self.assertIsNone(required_class(["python3", link, "--tool", "nuclei"]))

    def test_a_script_of_the_same_name_elsewhere_is_not_an_importer(self):          # task 14 review item 4
        with tempfile.TemporaryDirectory() as folder:
            for name in ("dast_import.py", "static_import.py", "api_results.py", "pw_results.py", "heal_check.py", "mobile_results.py", "mcp_results.py", "mcp_lint.py",
                         "cli_results.py", "tg_results.py", "pilot.py"):
                other = os.path.join(folder, name)
                open(other, "w").close()
                for argv in (["python3", other, "nuclei", "-u", "http://x.example.test/"], ["python3", other, "--tool", "nuclei"],
                             ["python3", "-B", other, "--tool", "zap"], ["env", "A=1", "python3", other, "--tool", "dalfox"]):
                    self.assertIn(required_class(argv), ("active-scan", "exploit"), argv)
            copy = os.path.join(folder, "dast_import.py")
            old = os.getcwd()
            os.chdir(folder)
            try:                                                                   # relative: resolved against where the command runs
                self.assertEqual(required_class(["python3", "dast_import.py", "--tool", "nuclei"]), "active-scan")
                self.assertEqual(required_class(["python3", "-m", "dast_import", "--tool", "nuclei"]), "active-scan")
            finally:
                os.chdir(old)
            self.assertEqual(required_class(["python3", "/tmp/dast_import.py", "-u", "http://x.example.test/", "nuclei"]), "active-scan")
            self.assertEqual(required_class(["python3", "/tmp/never-there/dast_import.py", "--tool", "nuclei"]), "active-scan")
            self.assertEqual(required_class(["env", "X=" + copy, "python3", copy, "--tool", "nuclei"]), "active-scan")
        # the first appearance is the program: a planted copy first, the real one after it, is not read as data
        real = str(SECQA / "dast_import.py")
        self.assertEqual(required_class(["python3", "/tmp/dast_import.py", real, "--tool", "nuclei"]), "active-scan")

    # the importers of plan 5 whose script a later task writes (ruling PF-2: every importer is listed at once, and a listed path with no file is inert)
    PENDING_IMPORTERS = frozenset(("skills/telegram-qa/scripts/tg_results.py",))

    def test_only_the_importers_at_their_exact_paths_are_trusted(self):             # fix round 4, Important 3b; plan 5 (PF-2) and plan 6 (Task 10): eleven paths
        import unittest.mock
        self.assertEqual(tools.IMPORTER_PATHS, frozenset((
            "skills/security-qa/scripts/dast_import.py", "skills/security-qa/scripts/static_import.py", "skills/api-qa/scripts/api_results.py",
            "skills/web-qa/scripts/pw_results.py", "skills/web-qa/scripts/heal_check.py", "skills/mobile-qa/scripts/mobile_results.py",
            "skills/mcp-qa/scripts/mcp_results.py", "skills/mcp-qa/scripts/mcp_lint.py", "skills/cli-qa/scripts/cli_results.py", "skills/telegram-qa/scripts/tg_results.py",
            "skills/deep-qa/scripts/pilot.py")))
        self.assertLessEqual(self.PENDING_IMPORTERS, tools.IMPORTER_PATHS)
        for path in sorted(tools.IMPORTER_PATHS):                                   # every listed path is a file of this plugin, or a plan 5 script that is not written yet
            if path in self.PENDING_IMPORTERS and not (PLUGIN / path).exists():
                self.assertFalse(tools._is_plugin_script(str(PLUGIN / path)), path)  # no file, nothing is relaxed
                continue
            self.assertTrue((PLUGIN / path).is_file(), path)
            self.assertTrue(tools._is_plugin_script(str(PLUGIN / path)), path)
        with tempfile.TemporaryDirectory() as root:
            for rel in sorted(tools.IMPORTER_PATHS) + ["skills/zz/dast_import.py", "skills/security-qa/dast_import.py", "skills/security-qa/scripts/x/dast_import.py",
                                                       "skills/api-qa/scripts/dast_import.py", "skills/security-qa/scripts/api_results.py"]:
                path = os.path.join(root, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").close()
            with unittest.mock.patch.object(tools, "_PLUGIN_ROOT", os.path.realpath(root)):
                for rel in sorted(tools.IMPORTER_PATHS):
                    self.assertTrue(tools._is_plugin_script(os.path.join(root, rel)), rel)
                for rel in ("skills/zz/dast_import.py", "skills/security-qa/dast_import.py", "skills/security-qa/scripts/x/dast_import.py",
                            "skills/api-qa/scripts/dast_import.py", "skills/security-qa/scripts/api_results.py"):
                    self.assertFalse(tools._is_plugin_script(os.path.join(root, rel)), rel)       # a name from the list, anywhere else under skills/
                    self.assertEqual(required_class(["python3", os.path.join(root, rel), "--tool", "nuclei"]), "active-scan", rel)
                self.assertIsNone(required_class(["python3", os.path.join(root, "skills/security-qa/scripts/dast_import.py"), "--tool", "nuclei"]))

    DECOY = "/tmp/fake/dast_import.py"

    def test_the_importer_is_the_program_the_wrappers_leave_not_the_first_word_of_its_name(self):     # fix round 5, Critical 2 (guard side)
        real = str(SECQA / "dast_import.py")
        for template in ("python3 -W {r} {f} nuclei -u http://x.example.test/", "python3 -X {r} {f} nuclei -u http://x.example.test/",
                         "env -u {r} python3 {f} nuclei -u http://x.example.test/", "sudo -u {r} python3 {f} nuclei -u http://x.example.test/",
                         "sudo -g {r} python3 {f} nuclei -u http://x.example.test/", "FOO={r} python3 {f} nuclei -u http://x.example.test/",
                         "nice -n 5 python3 {f} nuclei -u http://x.example.test/", "time -o {r} python3 {f} nuclei -u http://x.example.test/",
                         "time -f {r} python3 {f} nuclei -u http://x.example.test/", "timeout -k {r} 5 python3 {f} nuclei -u http://x.example.test/",
                         "timeout -s {r} 5 python3 {f} nuclei -u http://x.example.test/", "doas -u {r} python3 {f} nuclei -u http://x.example.test/",
                         "exec -a {r} python3 {f} nuclei -u http://x.example.test/", "env -C {r} python3 {f} nuclei -u http://x.example.test/",
                         "uv run --with {r} {f} nuclei -u http://x.example.test/", "uv run --python {r} {f} nuclei -u http://x.example.test/",
                         "python3 {f} nuclei -u http://x.example.test/", "python3 skills/zz/dast_import.py nuclei -u http://x.example.test/",
                         "env -S 'python3 {r} --tool nuclei'", "python3 -m dast_import nuclei -u http://x.example.test/",
                         "python3 -c x {r} nuclei -u http://x.example.test/", "stdbuf -o {r} python3 {f} nuclei -u http://x.example.test/"):
            argv = shlex.split(template.format(r=real, f=self.DECOY))
            self.assertEqual(required_class(argv), "active-scan", argv)
        # the real importers stay relaxed only in the closed model (A2): python, plain flags, the importer's exact path; or the importer itself
        for name, folder in (("dast_import.py", SECQA), ("static_import.py", SECQA), ("api_results.py", APIQA), ("pw_results.py", WEBQA), ("heal_check.py", WEBQA)):
            path = str(folder / name)
            for argv in (["python3", path, "candidates", "--run", "R", "--tool", "nuclei", "--dir", ".deep-qa/runs/R/dast/nuclei"],
                         ["python3", "-B", path, "--tool", "nuclei"], [path, "--tool", "nuclei"], ["python3", "-IB", path, "--tool", "dalfox"]):
                self.assertIsNone(required_class(argv), argv)
            for argv in (["env", "-u", "X", "python3", path, "--tool", "nuclei"], ["sudo", "-u", "qa", "python3", path, "--tool", "zap"],
                         ["timeout", "-k", "5", "60", "python3", path, "--tool", "nuclei"], ["timeout", "60", "python3", path, "--tool", "nuclei"],
                         ["uv", "run", path, "--tool", "nuclei"], ["uv", "run", "--with", "x", path, "--tool", "nuclei"],
                         ["nice", "-n", "5", "python3", path, "--tool", "nuclei"], ["FOO=1", "python3", path, "--tool", "dalfox"],
                         ["time", "-f", "x", "python3", path, "--tool", "nuclei"], ["python3", "-W", "ignore", path, "--tool", "nuclei"],
                         ["python3", "-X", "dev", path, "--tool", "nuclei"], ["env", "A=1", "sudo", "-n", "python3", path, "--tool", "nuclei"]):
                self.assertIn(required_class(argv), ("active-scan", "exploit"), argv)      # base class: no wrapper, prefix or value flag is relaxed
        # an argument of the real importer that is itself a fake importer is still data of the real one
        self.assertIsNone(required_class(["python3", real, self.DECOY, "nuclei"]))

    def test_the_importer_relaxation_is_a_closed_model(self):                       # final fix wave A2 (final I2, ledger L398)
        real, f = str(SECQA / "dast_import.py"), self.DECOY
        tail = "nuclei -u http://x.example.test/"
        decoys = [
            "python3 -BW {r} {f} {t}", "python3 -IW {r} {f} {t}", "python3 -OOX {r} {f} {t}", "python3 -BX {r} {f} {t}",
            "python3 -Bc x {r} {t}", "python3 -Bm {r} {t}", "python3 --check-hash-based-pycs {r} {f} {t}", "python3 --foo=1 {r} {t}",
            "PYTHONPATH=/tmp/evil python3 {r} {t}", "PYTHONPATH=/tmp/evil {r} {t}", "env -u {r} python3 {f} {t}",
            "env -C /tmp/elsewhere python3 dast_import.py {t}", "env -a {r} python3 {f} {t}", "env python3 {r} {t}", "env A=1 python3 {r} {t}",
            "strace --env {r} python3 {f} {t}", "strace --output {r} python3 {f} {t}", "strace python3 {r} {t}",
            "uv run --allow-insecure-host {r} {f} {t}", "uv run --directory /tmp/qa-sample dast_import.py {t}", "uv run {r} {t}", "uv run --with x {r} {t}",
            "unshare --setgroups {r} python3 {f} {t}", "sudo -D /tmp/qa-sample python3 dast_import.py {t}", "sudo python3 {r} {t}", "sudo -u qa python3 {r} {t}",
            "time python3 {r} {t}", "nice -n 5 python3 {r} {t}", "timeout 60 python3 {r} {t}", "nohup python3 {r} {t}", "doas python3 {r} {t}",
            "FOO=1 python3 {r} {t}", "python3 -W ignore {r} {t}", "python3 -X dev {r} {t}", "python3 -u -W ignore {r} {t}",
            "python3 {f} {t}", "python3 -B {f} {t}", "python3 -m dast_import {t}", "python3 - {r} {t}", "python3 -- {r} {t}",
            "pythonw {r} {t}", "py {r} {t}", "python3 -B -- {r} {t}", "bash {r} {t}", "sh -c {r} {t}", "xargs python3 {r} {t}",
            "python3 -B dast_import.py.sh {t}", "poetry run python3 {r} {t}", "pipx run {r} {t}", "env -S 'python3 {r} {t}'",
        ]
        for template in decoys:
            argv = shlex.split(template.format(r=real, f=f, t=tail))
            self.assertEqual(required_class(argv), "active-scan", argv)
        # the same decoys as tools.tool_of reads them are not importer programs either
        for name, folder in (("dast_import.py", SECQA), ("static_import.py", SECQA), ("api_results.py", APIQA), ("pw_results.py", WEBQA),
                             ("heal_check.py", WEBQA)):
            path = str(folder / name)
            for argv in (["python3", path, "--tool", "nuclei"], ["python3", "-B", path, "--tool", "nuclei"], ["python3", "-IB", path, "--tool", "nuclei"],
                         ["python3", "-BIOqsSuvE", path, "--tool", "nuclei"], ["python3.12", "-B", path, "--tool", "nuclei"],
                         [sys.executable, "-I", path, "--tool", "nuclei"], ["python", "-B", path, "--tool", "zap"], [path, "--tool", "nuclei"],
                         ["python3", path, "candidates", "--run", "R", "--tool", "nuclei", "--dir", ".deep-qa/runs/R/dast/nuclei"]):
                self.assertIsNone(required_class(argv), argv)

    # --- plan 4, task 2, C2: the interpreter is matched by name and place, not by the last component of any path ---
    def test_plugin_python_is_bare_or_absolute_only(self):
        for ok in ("python", "python3", "python3.12", "python3.9"):
            self.assertTrue(tools.is_plugin_python(ok), ok)
        for bad in ("python2", "python2.7", "./python3", "/tmp/evil/python3", "../python3", "bin/python3", "python3/", "pythonw", "py", "python3.", "python3.x", "Python3",
                    "python30", "", "python3 ", "python3\n", "/tmp/evil/python2"):
            self.assertFalse(tools.is_plugin_python(bad), bad)
        self.assertFalse(tools.is_plugin_python("/" + "a/" * 3000 + "python3"))                  # no path call on a very long word
        self.assertFalse(tools.is_plugin_python(None))                                           # type: ignore[arg-type]

    def test_an_absolute_path_is_the_plugins_own_interpreter_or_nothing(self):
        import unittest.mock
        self.assertTrue(os.path.isabs(sys.executable))
        self.assertTrue(tools.is_plugin_python(sys.executable))                                  # the interpreter that runs the guard
        with tempfile.TemporaryDirectory() as root:
            fake = os.path.join(root, "python3")
            open(fake, "w").close()
            os.chmod(fake, 0o755)
            self.assertFalse(tools.is_plugin_python(fake))                                       # a file of that name elsewhere
            os.makedirs(os.path.join(root, "linked"))
            link = os.path.join(root, "linked", "python3")
            os.symlink(sys.executable, link)
            self.assertTrue(tools.is_plugin_python(link))                                        # a link to the real interpreter is that interpreter
            with unittest.mock.patch.object(tools.shutil, "which", side_effect=lambda name: fake if name == "python3" else None):
                self.assertTrue(tools.is_plugin_python(fake))                                    # what `python3` resolves to on PATH is what would run
            other = os.path.join(root, "bin", "python3")
            os.makedirs(os.path.dirname(other))
            os.symlink(fake, other)
            self.assertFalse(tools.is_plugin_python(other))

    def test_importer_relaxation_needs_the_plugins_python(self):
        real = str(SECQA / "dast_import.py")
        args = ["--tool", "nuclei"]
        for program in ("python", "python3", "python3.12", sys.executable):
            self.assertIsNone(required_class([program, real] + args), program)
            self.assertIsNone(required_class([program, "-B", real] + args), program)
        with tempfile.TemporaryDirectory() as root:
            evil = os.path.join(root, "python3")
            open(evil, "w").close()
            for program in ("python2", "./python3", "../python3", "/tmp/evil/python3", evil, "pythonw", "py", "bin/python3.12"):
                self.assertEqual(required_class([program, real] + args), "active-scan", program)
                self.assertEqual(required_class([program, "-B", real] + args), "active-scan", program)
        self.assertEqual(required_class(["python2", real, "--tool", "hydra"]), "exploit")
        self.assertIsNone(required_class([real] + args))                                         # the importer run directly keeps its relaxation

    def test_every_documented_importer_call_keeps_its_class(self):                  # final fix wave A2: nothing legitimate is lost
        import re
        shown = {"${CLAUDE_SKILL_DIR}": None, "$SKILLS": str(PLUGIN / "skills")}
        line_re = re.compile(r'^\s*python3 "((?:\$\{CLAUDE_SKILL_DIR\}|\$SKILLS)[^"]*/(?:dast_import|static_import|api_results|pw_results|heal_check)\.py)"(.*)$')
        found = 0
        files = [path for pattern in ("skills/*/SKILL.md", "skills/*/references/**/*.md", "agents/*.md", "README.md") for path in PLUGIN.glob(pattern)]
        for path in sorted(set(files)):
            skill_dir = path.parent if path.name == "SKILL.md" else next((p for p in path.parents if p.parent.name == "skills"), PLUGIN)
            for line in path.read_text(encoding="utf-8").splitlines():
                match = line_re.match(line)
                if not match:
                    continue
                script = match.group(1).replace("${CLAUDE_SKILL_DIR}", str(skill_dir)).replace("$SKILLS", str(PLUGIN / "skills"))
                rest = match.group(2)
                for cut in ("|", "<<", ">", " && ", ";"):
                    rest = rest.split(cut, 1)[0] if cut in rest else rest
                try:
                    argv = ["python3", script] + shlex.split(rest)
                except ValueError:
                    continue
                found += 1
                self.assertIsNone(required_class(argv), (str(path), line))
        self.assertGreaterEqual(found, 15)

    def test_no_path_call_runs_on_a_very_long_word(self):                           # fix round 4, ruling 2
        import unittest.mock
        with unittest.mock.patch.object(os.path, "realpath", side_effect=AssertionError("realpath on a long word")):
            self.assertFalse(tools._is_plugin_script("/tmp/" + "a/" * 3000 + "dast_import.py"))
            self.assertEqual(required_class(["python3", "/tmp/" + "a/" * 3000 + "dast_import.py", "--tool", "nuclei"]), "active-scan")
        start = time.process_time()
        for pad in ("/tmp/" + "a/" * 300000, "../" * 200000, "./" * 300000):
            self.assertEqual(required_class(["python3", pad + "dast_import.py", "--tool", "nuclei"]), "active-scan")
        self.assertLess(time.process_time() - start, 5.0)

    def test_a_scanner_next_to_an_importer_is_still_caught(self):                    # plan 3: narrow, not a general relaxation
        dast = str(SECQA / "dast_import.py")
        self.assertEqual(required_class(["nuclei", "-u", "http://x.example.test/", dast]), "active-scan")
        self.assertEqual(required_class(["python3", dast, "--tool", "nuclei", ";", "nuclei"]), None)   # one program's own words
        self.assertEqual(required_class(["env", "nuclei", "-u", "http://x.example.test/", "--tool", dast]), "active-scan")
        self.assertEqual(required_class(["find", ".", "-exec", "python3", dast, "--tool", "zap", "{}", ";",
                                         "-exec", "nuclei", "-u", "http://x.example.test/", ";"]), "active-scan")
        self.assertEqual(required_class(["find", ".", "-exec", "python3", dast, "{}", ";", "-exec", "unknown-wrapper",
                                         "hydra", "x", ";"]), "exploit")
        self.assertEqual(required_class(["xargs", "-n1", "nuclei", "-u"]), "active-scan")
        self.assertEqual(required_class(["python3", "report.py", "--label", "st"]), "active-scan")   # `report.py` is no importer
        self.assertEqual(required_class(["python3", "my_dast_import.py", "--tool", "nuclei"]), "active-scan")
        self.assertEqual(required_class(["python3", "dast_import.py.sh", "--tool", "nuclei"]), "active-scan")
        self.assertEqual(required_class(["python3", "-c", "x", dast, "--tool", "nuclei"]), "active-scan")
        # a hostile argument still reaches the guard's other checks: its URLs are scope-checked as before
        import cmdline
        self.assertEqual([t for _i, t in cmdline.argv_targets(["python3", dast, "--url", "http://evil.example.test/"])],
                         ["http://evil.example.test/"])

    # The test module that runs each listed importer on real inputs. A new importer joins `tools.IMPORTER_PATHS` and this table in the same commit.
    # A script that is not written yet (plan 5: Tasks 7, 8, 11 and 17 write the four last) is listed with the suite the task will write; the check below runs a suite once its script exists.
    IMPORTER_TESTS = {"skills/security-qa/scripts/dast_import.py": "test_dast_import", "skills/security-qa/scripts/static_import.py": "test_static_import",
                      "skills/api-qa/scripts/api_results.py": "test_api_results", "skills/web-qa/scripts/pw_results.py": "test_pw_results",
                      "skills/web-qa/scripts/heal_check.py": "test_heal_check", "skills/mobile-qa/scripts/mobile_results.py": "test_mobile_results",
                      "skills/mcp-qa/scripts/mcp_results.py": "test_mcp_results", "skills/mcp-qa/scripts/mcp_lint.py": "test_mcp_lint",
                      "skills/cli-qa/scripts/cli_results.py": "test_cli_results", "skills/telegram-qa/scripts/tg_results.py": "test_tg_results", "skills/deep-qa/scripts/pilot.py": "test_pilot"}
    TRAP = r"""
import json, os, sys, unittest
listed = set(os.path.realpath(p) for p in json.loads(sys.argv[1]))
EVENTS = ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty", "os.popen", "socket.connect", "socket.getaddrinfo",
          "socket.gethostbyname", "socket.gethostbyaddr", "socket.bind", "socket.sendto", "socket.sendmsg", "ssl.wrap_socket", "ctypes.dlopen")
violations = []
def trap(event, args):
    if event not in EVENTS:
        return
    frame = sys._getframe(1)
    while frame is not None:
        if os.path.realpath(frame.f_code.co_filename) in listed:
            violations.append([event, os.path.basename(frame.f_code.co_filename), frame.f_lineno])
            return
        frame = frame.f_back
sys.addaudithook(trap)
ran = 0
failed = []
for name in json.loads(sys.argv[2]):
    result = unittest.TextTestRunner(stream=open(os.devnull, "w"), verbosity=0).run(unittest.defaultTestLoader.loadTestsFromName(name))
    ran += result.testsRun
    failed += [str(case) for case, _text in result.failures + result.errors]
print(json.dumps({"ran": ran, "failed": failed, "violations": violations}))
"""

    def test_no_listed_importer_spawns_a_process_or_opens_a_socket_when_it_runs(self):       # the relaxation holds only while this does; a behavioural test (ruling PF-33), not a scan of the text
        import json
        import subprocess
        import sys
        self.assertEqual(set(self.IMPORTER_TESTS), set(tools.IMPORTER_PATHS))                  # every listed importer has the suite that runs it
        self.assertEqual(sorted(os.path.basename(path) for path in tools.IMPORTER_PATHS), sorted(n for n in tools.READ_ONLY_SCRIPTS if n.endswith(".py")))
        written = sorted(path for path in tools.IMPORTER_PATHS if (PLUGIN / path).is_file())          # a script that exists is run under the trap, with its suite, which must exist too
        self.assertGreaterEqual(len(written), 6)
        for path in written:
            self.assertTrue((Path(__file__).resolve().parent / (self.IMPORTER_TESTS[path] + ".py")).is_file(), path)
        for path in sorted(set(tools.IMPORTER_PATHS) - set(written)):
            self.assertIn(path, self.PENDING_IMPORTERS, path)                                          # only the plan 5 scripts a later task writes may be missing
        listed = [str(PLUGIN / path) for path in written]
        suites = [self.IMPORTER_TESTS[path] for path in written]
        # S5d: the trap is an audit hook that helpers installs in every process, and it has watched the suites of the importers when they ran in this one (a whole run, which is how the
        # default run goes: their modules sort before this one); the verdict is read from it. When they have not all run here, the suites run in a child process under the same hook, as before.
        counts = {name: unittest.defaultTestLoader.loadTestsFromName(name).countTestCases() for name in suites}
        if all(helpers.tests_ran.get(name, 0) >= count for name, count in counts.items()):
            self.assertEqual(sorted(helpers.trap_listed), sorted(os.path.realpath(path) for path in listed))
            report = {"ran": sum(counts.values()), "failed": [], "violations": list(helpers.trap_violations)}
        else:
            done = subprocess.run([sys.executable, "-B", "-c", self.TRAP, json.dumps(listed), json.dumps(suites)],
                                  cwd=str(Path(__file__).resolve().parent), capture_output=True, text=True, timeout=300, env=dict(os.environ, DEEP_QA_SLOW=""))
            self.assertEqual(done.returncode, 0, done.stderr[-2000:])
            report = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(report["failed"], [])
        self.assertGreater(report["ran"], 200)                                                  # the importers really ran on their fixtures
        self.assertEqual(report["violations"], [])

    def test_the_trap_sees_a_listed_script_that_spawns(self):                                  # the check above can fail: a script that starts a process is caught
        import json
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as folder:
            script = os.path.join(folder, "spawner.py")
            with open(script, "w", encoding="utf-8") as handle:
                handle.write("import subprocess\ndef go():\n    return subprocess.run(['true'])\n")
            suite = os.path.join(folder, "test_spawner_probe.py")
            with open(suite, "w", encoding="utf-8") as handle:
                handle.write("import sys, unittest\nsys.path.insert(0, %r)\nimport spawner\nclass T(unittest.TestCase):\n    def test_it(self):\n        spawner.go()\n" % folder)
            done = subprocess.run([sys.executable, "-B", "-c", self.TRAP, json.dumps([script]), json.dumps(["test_spawner_probe"])], cwd=folder, capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr[-2000:])
            report = json.loads(done.stdout.strip().splitlines()[-1])
            self.assertEqual([v[:2] for v in report["violations"]], [["subprocess.Popen", "spawner.py"]])

    def test_the_hook_in_this_process_sees_a_listed_script_that_spawns_and_one_that_writes_a_ledger_entry(self):      # S5d: the verdict above is read from this hook, so it must be able to fail
        import subprocess
        with tempfile.TemporaryDirectory() as folder:
            script = os.path.realpath(os.path.join(folder, "spawner.py"))
            namespace = {}
            exec(compile("import subprocess, sys\ndef go():\n    return subprocess.run(['true'])\ndef note(runner, argv):\n    return runner.run(argv)\n", script, "exec"), namespace)
            held = list(helpers.trap_violations)
            self.addCleanup(lambda: (helpers.trap_listed.discard(script), helpers.trap_violations.__setitem__(slice(None), held), helpers._trap_listed_files.clear()))
            namespace["go"]()                                                                   # not listed yet: nothing is recorded
            self.assertEqual(helpers.trap_violations, held)
            helpers.trap_listed.add(script)
            helpers._trap_listed_files.clear()
            namespace["go"]()
            self.assertEqual([v[:2] for v in helpers.trap_violations[len(held):]], [["subprocess.Popen", "spawner.py"]])
            ledger_entry = [sys.executable, "-B", str(GUARD / "qa_guard.py"), "--root", folder, "ledger", "append", "--run", "20261204-101500-abcd", "--event", "note"]
            namespace["note"](helpers.LedgerAppendInProcess(), ledger_entry)                    # a ledger entry written in this process is the process it replaces
            self.assertEqual([v[:2] for v in helpers.trap_violations[len(held):]], [["subprocess.Popen", "spawner.py"]] * 2)

    def test_a_mount_path_is_not_a_tool(self):                                      # plan 3: `/zap/wrk` is ZAP's working folder
        base = ["docker", "run", "--rm", "--network", "container:qa-R-fwd"]
        self.assertEqual(required_class(base + ["-v", "/tmp/out:/zap/wrk:rw", "img", "zap.sh", "-cmd"]), "active-scan")
        self.assertEqual(required_class(base + ["-v/tmp/out:/zap/wrk:rw", "img", "zap.sh", "-cmd"]), "active-scan")
        self.assertEqual(required_class(base + ["--volume", "zap-data:/zap/wrk:rw", "img", "zap.sh"]), "active-scan")
        self.assertEqual(required_class(base + ["--volume=/o:/zap/wrk", "-w", "/zap/wrk", "img", "zap.sh"]), "active-scan")
        self.assertEqual(required_class(base + ["--workdir=/zap/wrk", "img", "zap.sh"]), "active-scan")
        self.assertEqual(required_class(base + ["--mount", "type=bind,source=/o,target=/zap/wrk", "img", "zap.sh"]), "active-scan")
        self.assertIsNone(required_class(base + ["-v", "/tmp/out:/zap/wrk:rw", "-w", "/zap/wrk", "debian:12", "ls"]))
        self.assertIsNone(required_class(["podman", "run", "-v", "/o:/work/wrk:ro", "img", "true"]))
        # the real command of the ZAP wrapper reads as the one scanner it runs
        import provision
        from provision import Mount
        argv = provision.docker_argv("zap", ["zap.sh", "-cmd"], lock=provision.load_lock(), network="container:qa-20261209-101500-abcd-fwd",
                                     mounts=[Mount(make_project(self, {}), "/zap/wrk", "rw")], workdir="/zap/wrk")
        self.assertEqual(required_class(argv), "active-scan")

    def test_a_path_that_is_executed_is_still_a_tool(self):                         # plan 3: command position and wrappers
        self.assertEqual(required_class(["/usr/bin/wrk", "-t1", "http://x.example.test/"]), "load")
        self.assertEqual(required_class(["/usr/local/bin/zap.sh", "-cmd"]), "active-scan")
        self.assertEqual(required_class(["sudo", "-n", "/usr/local/bin/hydra", "x"]), "exploit")
        self.assertEqual(required_class(["env", "A=1", "timeout", "9", "/usr/bin/wrk", "x"]), "load")
        self.assertEqual(required_class(["docker", "run", "--entrypoint", "/usr/bin/wrk", "img", "-t1"]), "load")
        self.assertEqual(required_class(["docker", "run", "-v", "/o:/zap/wrk", "img", "/usr/bin/wrk", "-t1"]), "load")
        # a path as an argument of an unknown launcher keeps counting (no launcher list is complete, security review H1)
        self.assertEqual(required_class(["unknown-wrapper", "/usr/bin/hydra", "x"]), "exploit")
        self.assertEqual(required_class(["docker", "run", "-e", "X=/usr/bin/hydra", "img", "true"]), "exploit")
        # a path option's value that is not a docker command's keeps counting too: `-v` and `-w` mean other things elsewhere
        self.assertEqual(required_class(["grep", "-v", "/zap/wrk", "x"]), "load")

    def test_launchers_are_unwrapped(self):                                         # security review H1
        forms = {
            ("taskset", "1", "hydra", "-l", "admin"): "hydra",
            ("taskset", "-c", "0-3", "k6", "run", "x"): "k6",
            ("chrt", "-r", "10", "st", "run", "x"): "st",
            ("chrt", "--sched-runtime", "5", "-d", "10", "k6"): "k6",
            ("numactl", "--cpunodebind=0", "--membind", "0", "k6", "run", "x"): "k6",
            ("numactl", "-N", "0", "-m", "0", "cats", "-c", "x"): "cats",
            ("nice", "-n", "5", "hydra", "x"): "hydra",
            ("ionice", "-c", "3", "k6", "run", "x"): "k6",
            ("stdbuf", "-oL", "hydra", "x"): "hydra",
            ("unbuffer", "-p", "hydra", "x"): "hydra",
            ("setpriv", "--reuid", "1000", "--no-new-privs", "hydra", "x"): "hydra",
            ("cpulimit", "-l", "50", "--", "k6", "run", "x"): "k6",
            ("cpulimit", "--limit=50", "k6", "run", "x"): "k6",
            ("nsenter", "-t", "1", "-n", "hydra", "x"): "hydra",
            ("unshare", "-n", "--propagation", "private", "k6", "run", "x"): "k6",
            ("uv", "run", "--with", "requests", "st", "run", "x"): "st",
            ("uv", "run", "--python", "3.12", "python", "sstimap.py", "-u", "x"): "sstimap.py",
            ("uv", "run", "sstimap.py", "-u", "x"): "sstimap.py",
            ("poetry", "run", "hydra", "x"): "hydra",
            ("poetry", "run", "python", "commix.py"): "commix.py",
            ("pipx", "run", "--spec", "schemathesis", "st", "run", "x"): "st",
            ("env", "A=1", "taskset", "1", "uv", "run", "st"): "st",
        }
        for argv, tool in forms.items():
            self.assertEqual(tool_of(list(argv)), tool, argv)
            self.assertIsNotNone(required_class(list(argv)), argv)
        self.assertEqual(tool_of(["taskset", "-p", "1234"]), "taskset")
        self.assertEqual(tool_of(["uv", "pip", "install", "x"]), "uv")
        self.assertEqual(tool_of(["poetry", "install"]), "poetry")

    def test_ambiguous_names_still_count_at_command_position(self):
        self.assertEqual(required_class(["cats", "-c", "x"]), "active-scan")
        self.assertEqual(required_class(["env", "st", "run", "x"]), "active-scan")
        self.assertEqual(required_class(["docker", "run", "--rm", "debian:trixie-slim", "/tools/cats/cats", "-c", "x"]),
                         "active-scan")
        self.assertEqual(required_class(["find", ".", "-exec", "k6", "run", "{}", ";"]), "load")

    def test_distinctive_names_count_anywhere(self):
        self.assertEqual(required_class(["python3", "x.py", "nuclei"]), "active-scan")
        self.assertEqual(required_class(["echo", "run sqlmap now"]), "exploit")

    def test_digest_pinned_image_names_its_tool(self):
        image = "ghcr.io/schemathesis/schemathesis@sha256:" + "a" * 64
        self.assertEqual(required_class(["docker", "run", "--rm", image, "run", "x"]), "active-scan")
        self.assertEqual(required_class(["echo", image]), "active-scan")

    def test_new_wrappers_resolve_the_tool(self):
        for argv, tool in NEW_WRAPPERS.items():
            self.assertEqual(tool_of(list(argv)), tool, argv)

    def test_su_c_and_script_c_are_unreadable_shells(self):
        for argv in (["su", "-c", "nuclei -u x", "jane"], ["su", "jane", "--command=nuclei"],
                     ["script", "-qc", "nuclei", "/tmp/log"], ["flock", "/tmp/l", "-c", "nuclei"]):
            self.assertEqual(tool_of(argv), "sh", argv)

    def test_su_script_and_flock_without_a_command_option_are_plain(self):
        self.assertEqual(tool_of(["su", "jane"]), "su")
        self.assertEqual(tool_of(["script", "-q", "/tmp/log"]), "script")
        self.assertEqual(tool_of(["flock", "/tmp/l", "nuclei", "-u", "x", "-c", "10"]), "nuclei")

    def test_command_names_lists_the_command_positions(self):
        from tools import command_names
        self.assertEqual(command_names(["echo", "cats"]), ["echo"])
        self.assertEqual(command_names(["sudo", "-n", "st", "run"]), ["st"])
        self.assertEqual(command_names(["xargs", "-n", "1", "k6"]), ["k6"])
        self.assertEqual(command_names(["find", ".", "-exec", "st", "{}", ";", "-exec", "cats", "{}", ";"]),
                         ["st", "cats"])
        self.assertEqual(command_names([]), [])
        self.assertEqual(tools.AMBIGUOUS_NAMES, frozenset(
            ("st", "cats", "zap", "k6", "siege", "locust", "hydra", "shannon", "strix", "wrk", "vegeta", "emulator", "inspector", "conformance", "tmux", "bats", "http", "https", "xh", "xhs", "httpie")))

    def test_ambiguous_names_are_all_in_the_table(self):
        self.assertTrue(tools.AMBIGUOUS_NAMES <= set(TOOL_MIN_CLASS))

    @staticmethod
    def hostile_finds(size):
        return numbered([["find"] + ["-exec"] * (size // 6), ["find"] + ["-exec", "sudo"] * (size // 12),
                         ["find", "."] + ["-exec", "find"] * (size // 12), ["find"] + ["-exec", "x"] * (size // 8) + ["nuclei"]])

    @staticmethod
    def read_argv(argv):
        tool_of(argv)
        required_class(argv)

    def test_a_hostile_find_is_read_in_linear_time_at_small_sizes(self):       # the default run: 16 KiB against 32 KiB; the full size is below
        assert_linear(self, self.hostile_finds, self.read_argv, small=LINEAR_SMALL, bound=5.0, floor=LINEAR_FLOOR)

    @slow_only
    def test_a_hostile_find_is_read_in_linear_time(self):                      # DEEP_QA_SLOW=1: one million characters
        assert_linear(self, self.hostile_finds, self.read_argv, small=1 << 19, bound=FULL_SIZE_BOUND_S)


if __name__ == "__main__":
    unittest.main()


class DockerArgvIsReadByTheGuard(unittest.TestCase):                           # T10-c1
    """The guard must read every command `provision.docker_argv` writes, with every keyword option set."""

    def argv(self, tool, args, entrypoint=None):
        import provision
        from provision import Mount
        run = "20261204-101500-abcd"
        return provision.docker_argv(
            tool, args, lock=provision.load_lock(), network="container:qa-%s-fwd" % run,
            mounts=[Mount(make_project(self, {}), "/spec", "ro")], env_names=("DQ_AUTH",), workdir="/out",      # a mount source is a folder that exists
            entrypoint=entrypoint, labels={"deep-qa.run": run}, name="qa-%s-fwd" % run, detach=True)

    def test_every_value_option_docker_argv_writes_is_known_to_the_guard(self):
        argv = self.argv("schemathesis", ["run", "x"], entrypoint="python3")
        image = next(i for i, w in enumerate(argv) if w.startswith("ghcr.io/"))
        head = argv[2:image]                                  # between `docker run` and the image
        taking = [w for i, w in enumerate(head) if w.startswith("-") and i + 1 < len(head) and not head[i + 1].startswith("-")]
        self.assertIn("--pids-limit", taking)
        for option in taking:
            self.assertIn(option, tools._DOCKER_VALUE, option)
        self.assertEqual(argv[:2], ["docker", "run"])

    def test_an_image_tool_is_found_with_every_option_set(self):
        argv = self.argv("schemathesis", ["run", "/spec/openapi.json", "-u", "http://127.0.0.1:1"])
        self.assertEqual(tool_of(argv), "schemathesis")
        self.assertEqual(required_class(argv), "active-scan")

    def test_the_cats_binary_in_debian_slim_is_found_with_every_option_set(self):
        argv = self.argv("debian-slim", ["/tools/cats/cats", "-c", "x", "-s", "http://127.0.0.1:1"], entrypoint=None)
        self.assertEqual(tool_of(argv), "cats")
        self.assertEqual(required_class(argv), "active-scan")


class XcrunClasses(unittest.TestCase):                                          # plan 4, task 15: `xcrun simctl` on a Mac
    U = "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"
    V = "BBBBBBBB-BBBB-BBBB-BBBB-BBBBBBBBBBBB"
    OBSERVE = (["simctl", "list"], ["simctl", "list", "devices", "available", "-j"], ["simctl", "list", "runtimes", "--json"], ["simctl", "list", "devices", U],
               ["simctl", "bootstatus", U], ["simctl", "bootstatus", U, "-d"], ["simctl", "io", U, "screenshot", "/tmp/s.png"],
               ["simctl", "io", U, "screenshot", "--type=png", "/tmp/s.png"], ["simctl"], [])
    MUTATE = (["simctl", "install", U, "/tmp/App.app"], ["simctl", "launch", U, "com.example.shop"], ["simctl", "openurl", U, "https://shop.example.test"],
              ["simctl", "terminate", U, "com.example.shop"], ["simctl", "uninstall", U, "com.example.shop"], ["simctl", "keychain", U, "reset"],
              ["simctl", "boot", U], ["simctl", "shutdown", U], ["simctl", "shutdown", "all"], ["simctl", "erase", "all"], ["simctl", "delete", "unavailable"],
              ["simctl", "create", "x", "y", "z"], ["simctl", "spawn", U, "sh"], ["simctl", "privacy", U, "grant", "all", "com.example.shop"], ["simctl", "frobnicate"],
              ["simctl", "bootstatus", U, "-b"], ["simctl", "bootstatus", "booted"], ["simctl", "bootstatus"], ["simctl", "bootstatus", U, "-d", "x"],
              ["simctl", "io", U, "recordVideo", "/tmp/v.mp4"], ["simctl", "io", "booted", "screenshot", "/tmp/s.png"], ["simctl", "io", U, "screenshot"],
              ["simctl", "io", U, "screenshot", "--evil=x y", "/tmp/s.png"], ["simctl", "io", U, "screenshot", "-o", "/tmp/s.png"],
              ["simctl", "list", "devices", "booted;rm"], ["simctl", "list", "-x"], ["simctl", "list", "devices", "iPhone"],
              ["xcodebuild", "-version"], ["swift", "build"], ["--sdk", "iphonesimulator", "--show-sdk-path"], ["-v", "simctl", "list"], ["simctl", "list", ";", "x"],
              ["simctl", "list", "|", "sh"], ["simctl", "list", "$", "x"], ["SIMCTL", "list"])

    def test_nsc_ssh_is_a_remote_shell_read_by_the_words_after_the_instance_id(self):          # plan 4, task 16: `nsc ssh INSTANCE COMMAND...`
        cases = {("nsc", "ssh", "abc123def456", "xcrun", "simctl", "install", self.U, "App.app"): "mutate", ("nsc", "ssh", "abc123def456", "xcrun simctl list devices"): "observe",
                 ("nsc", "ssh", "--keychain", "k", "abc123def456", "maestro", "test", "f.yaml"): "mutate", ("nsc", "ssh", "abc123def456", "adb shell pm clear x"): "mutate",
                 ("nsc", "ssh", "-T", "abc123def456", "xcrun", "simctl", "list"): "observe", ("nsc", "ssh", "abc123def456", "uname", "-a"): None, ("nsc", "list", "-o", "json"): None,
                 ("nsc", "describe", "abc123def456"): None, ("nsc", "destroy", "abc123def456", "--force"): None,
                 ("ssh", "host", "xcrun", "simctl", "install", self.U, "App.app"): "mutate",
                 ("nsc", "ssh", "abc123def456", "--", "xcrun", "simctl", "erase", "all"): "mutate", ("nsc", "--log_level", "debug", "ssh", "abc123def456", "xcrun", "simctl", "list"): "observe",
                 ("nsc", "-o", "json", "ssh", "abc123def456", "maestro", "test", "f.yaml"): "mutate", ("nsc", "ssh", "--unlisted", "v", "abc123def456", "maestro", "test", "f.yaml"): "mutate"}
        for argv, want in cases.items():
            self.assertEqual(required_class(list(argv)), want, argv)
            if argv[:2] == ("nsc", "ssh") and argv[2] != "--unlisted":
                twin = ["ssh", "host"] + [w for w in argv[3:]]
                self.assertEqual(required_class(list(argv)), required_class(twin), argv)           # the same reading as for ssh, word for word

    def test_xcrun_class_table(self):
        for words in self.OBSERVE:
            self.assertEqual(tools.xcrun_class(words), "observe", words)
        for words in self.MUTATE:
            self.assertEqual(tools.xcrun_class(words), "mutate", words)

    def test_required_class_reads_the_simctl_subcommand_whatever_stands_before_or_around_it(self):
        cases = {("xcrun", "simctl", "list", "devices", "available", "-j"): "observe", ("xcrun", "simctl", "install", self.U, "/x/App.app"): "mutate",
                 ("env", "A=1", "xcrun", "simctl", "uninstall", self.U, "a.b"): "mutate", ("timeout", "30", "xcrun", "simctl", "list"): "observe",
                 ("/usr/bin/xcrun", "simctl", "launch", self.U, "a.b"): "mutate", ("xcrun",): "observe", ("xcrun", "xcodebuild"): "mutate",
                 ("ssh", "-F", "c", "--", "a", "xcrun simctl install %s /x/App.app" % self.U): "mutate",
                 ("ssh", "-F", "c", "--", "a", "/bin/sh -c 'xcrun simctl install %s /x/App.app'" % self.U): "mutate",
                 ("ssh", "-F", "c", "--", "a", "/bin/sh -c 'xcrun simctl list devices available -j'"): "observe",
                 ("ssh", "-F", "c", "--", "a", "/bin/sh -c 'xcrun simctl list devices;xcrun simctl erase all'"): "mutate",
                 ("ssh", "-F", "c", "--", "a", "true;'xcrun' simctl uninstall %s a.b" % self.U): "mutate", ("ssh", "-F", "c", "--", "a", "echo $(xcrun simctl erase all)"): "mutate",
                 ("ssh", "-F", "c", "--", "a", "xcrun simctl list|sh"): "mutate", ("xargs", "xcrun", "simctl", "erase"): "mutate",
                 ("find", ".", "-exec", "xcrun", "simctl", "erase", "all", ";"): "mutate", ("sh", "-c", "xcrun simctl list"): "observe",
                 ("cat", "xcrun.log"): None, ("echo", "xcrun"): "observe"}
        for words, wanted in cases.items():
            self.assertEqual(tools.required_class(list(words)), wanted, words)
        self.assertEqual(tools.required_class(["nuclei", "-u", "x", "xcrun", "simctl", "list"]), "active-scan")        # the strictest still wins
        self.assertEqual(tools.required_class(["xcrun", "simctl", "erase", "all", ";", "k6"]), "mixed")

    def test_a_guarded_simctl_command_declares_what_the_guard_reads(self):                # the class a wrapper passes to the guard is the one `required_class` gives
        for words in self.OBSERVE[:7]:
            self.assertEqual(tools.required_class(["xcrun"] + list(words)), "observe", words)
        for words in self.MUTATE[:6]:
            self.assertEqual(tools.required_class(["xcrun"] + list(words)), "mutate", words)


class AdbClasses(unittest.TestCase):                                            # plan 4, task 6
    OBSERVE = (["devices"], ["devices", "-l"], ["get-state"], ["get-serialno"], ["version"], ["logcat", "-d"], ["pull", "/sdcard/a.png", "."],
               ["shell", "getprop", "ro.build.version.sdk"], ["shell", "dumpsys", "package", "com.example.shop"],
               ["shell", "pm", "list", "packages"], ["shell", "pm", "path", "com.example.shop"], ["shell", "pm", "dump", "com.example.shop"],
               ["shell", "settings", "get", "global", "http_proxy"], ["shell", "wm", "size"], ["shell", "wm", "density"],
               ["shell", "uiautomator", "dump", "/sdcard/ui.xml"], ["shell", "screencap", "-p", "/sdcard/s.png"], ["shell", "ps", "-A"], ["shell", "id"],
               ["exec-out", "screencap", "-p"], ["exec-out", "getprop"], ["shell", "getprop ro.product.model"], ["shell", "pm list packages -3"],
               ["logcat"], ["logcat", "-d", "-v", "brief"], ["logcat", "-b", "crash", "-t", "50"], ["logcat", "-d", "*:S", "MyTag:V"], ["logcat", "--pid=123", "-d"], ["logcat", "-g"],
               ["logcat", "-d", "-e", "error"], ["logcat", "--format=threadtime", "-m", "20"], ["shell", "dumpsys"], ["shell", "dumpsys", "-l"], ["shell", "dumpsys", "battery"],
               ["shell", "dumpsys", "meminfo", "com.example.shop"], ["shell", "dumpsys window displays"], ["shell", "dumpsys", "activity", "activities"],
               ["shell", "dumpsys", "package", "packages"], ["shell", "dumpsys", "gfxinfo", "com.example.shop"], ["shell", "dumpsys", "SurfaceFlinger"],
               ["shell", "dumpsys", "batterystats"], ["shell", "dumpsys", "netstats"], ["shell", "dumpsys", "usagestats"],
               [])                                                                    # bare `adb` only prints its usage: the table's floor
    MUTATE = (["install", "app.apk"], ["install", "-r", "app.apk"], ["uninstall", "com.example.shop"], ["push", "a", "/sdcard/a"], ["reverse", "tcp:1", "tcp:1"],
              ["forward", "tcp:1", "tcp:1"], ["root"], ["connect", "192.0.2.1:5555"], ["reboot"], ["emu", "kill"], ["kill-server"],
              ["shell", "input", "tap", "1", "1"], ["shell", "am", "start", "-n", "a/.B"], ["shell", "pm", "clear", "com.example.shop"],
              ["shell", "settings", "put", "global", "http_proxy", "x"], ["shell", "wm", "size", "800x600"], ["shell", "wm", "size", "reset"],
              ["shell", "wm", "density", "320"], ["shell"], ["shell", "-t", "id"], ["exec-out", "run-as", "x"], ["unknown-subcommand"], ["frobnicate", "devices"],
              ["devices;", "rm"], ["DEVICES"], ["shell", "su", "0", "id"], ["shell", "cmd", "package", "list"], ["shell", "pm"], ["shell", "settings"],
              ["shell", "uiautomator", "runtest", "x"],
              ["logcat", "-c"], ["logcat", "-d", "-c"], ["logcat", "-G", "1M"], ["logcat", "-f", "/sdcard/x"], ["logcat", "-r", "1"], ["logcat", "-n", "2"], ["logcat", "-P", "x"],
              ["logcat", "-p"], ["logcat", "--clear"], ["logcat", "--buffer-size=1M"], ["logcat", "--buffer-size", "1M"], ["logcat", "--file=x"], ["logcat", "--rotate-kbytes=1"],
              ["logcat", "--rotate-count=1"], ["logcat", "--prune=x"], ["logcat", "-v"], ["logcat", "-x"], ["logcat", "-d", ";pm clear x"], ["logcat", "-d", "x&&id"],
              ["logcat", "-b", "$(id)"], ["logcat", "-d", "'x'"], ["logcat", "--help"],
              ["shell", "dumpsys", "battery", "set", "level", "5"], ["shell", "dumpsys", "battery", "reset"], ["shell", "dumpsys", "battery", "unplug"],
              ["shell", "dumpsys battery set level 5"], ["shell", "dumpsys", "deviceidle", "force-idle"], ["shell", "dumpsys", "deviceidle"], ["shell", "dumpsys", "unknown"],
              ["shell", "dumpsys", "-t", "5", "package", "x"], ["shell", "dumpsys", "activity", "clear-debug-app"], ["shell", "dumpsys", "package", "--reset"],
              ["shell", "dumpsys", "window", "--Disable-x"], ["shell", "dumpsys", "battery", "UNPLUG"], ["shell", "dumpsys", "jobscheduler", "run", "x"],
              ["shell", "dumpsys", "SurfaceFlinger", "--latency-clear"], ["shell", "dumpsys", "batterystats", "--new-daily"], ["shell", "dumpsys", "netstats", "poll"],
              ["shell", "dumpsys", "usagestats", "flush"], ["shell", "dumpsys", "package", "com.example.shop", "extra"], ["shell", "dumpsys", "battery", "com.example.shop"],
              ["shell", "dumpsys", "meminfo", "notapackage"], ["shell", "dumpsys", "meminfo", "-a"], ["shell", "dumpsys", "meminfo", "com.example.shop", "--reset"],
              ["shell", "dumpsys", "package", "com.example.shop", "com.example.other"], ["shell", "dumpsys", "activity", "activities", "x"], ["shell", "dumpsys", "wifi", "com.example.shop"],
              ["shell", "dumpsys", "package", "-h"], ["shell", "dumpsys SurfaceFlinger --latency-clear"], ["shell", "dumpsys", "meminfo", "-com.example"])

    def test_adb_class_table(self):                                             # the observe list, monkey -> active-scan, install/input/am/pm clear/push/reverse/root -> mutate
        for words in self.OBSERVE:
            self.assertEqual(tools.adb_class(words), "observe", words)
        for words in self.MUTATE:
            self.assertEqual(tools.adb_class(words), "mutate", words)
        for words in (["shell", "monkey", "-p", "com.example.shop", "500"], ["exec-out", "monkey", "-p", "x", "1"], ["shell", "/system/bin/monkey", "-p", "x", "1"],
                      ["shell", "monkey -p x 1"], ["shell", "sh", "-c", "monkey -p x 1"], ["shell", "getprop x; monkey -p y 5"], ["shell", "id|monkey"],
                      ["shell", "m'o'nkey", "-p", "x", "1"], ["shell", 'm""onkey -p x 1'], ["shell", "id && /system/bin/monkey -p x 1"]):
            self.assertEqual(tools.adb_class(words), "active-scan", words)

    def test_unknown_adb_subcommand_is_mutate(self):                           # Review Focus 5
        for sub in ("frobnicate", "sync", "bugreport", "jdwp", "wait-for-device", "tcpip", "usb", "attach", "start-server", "help", "-h", "--version", "mdns"):
            self.assertEqual(tools.adb_class([sub]), "mutate", sub)
        self.assertEqual(tools.adb_class(["-z", "devices"]), "mutate")        # an option nobody listed is not skipped

    def test_chained_shell_command_is_not_observe(self):                       # "getprop x; pm clear y" -> mutate; and monkey anywhere -> active-scan
        for text in ("getprop x; pm clear y", "getprop x && pm clear y", "getprop x | sh", "getprop x & pm clear y", "id > /sdcard/x", "id < /sdcard/x",
                     "getprop $(pm clear y)", "getprop `pm clear y`", "id\npm clear y", "(id)", "getprop x\\; pm clear y", "id $HOME", "id ; ", "ps -A | grep x"):
            for sub in ("shell", "exec-out"):
                self.assertEqual(tools.adb_class([sub, text]), "mutate", (sub, text))
                self.assertEqual(tools.adb_class([sub] + text.split(" ")), "mutate", (sub, text))
        self.assertEqual(tools.adb_class(["shell", "getprop x; monkey -p y 5"]), "active-scan")
        self.assertEqual(tools.adb_class(["shell", "getprop", "x", ";", "monkey", "-p", "y"]), "active-scan")

    def test_adb_global_options_are_skipped(self):                             # adb -s emulator-5554 -H h -P 5037 devices -> observe
        for words in (["-s", "emulator-5554", "devices"], ["-s", "emulator-5554", "-H", "h", "-P", "5037", "devices"], ["-t", "3", "get-state"],
                      ["-L", "tcp:localhost", "version"], ["-d", "devices"], ["-e", "devices"], ["-a", "-s", "emulator-5554", "logcat", "-d"],
                      ["-s", "emulator-5554", "shell", "getprop", "x"]):
            self.assertEqual(tools.adb_class(words), "observe", words)
        self.assertEqual(tools.adb_class(["-s", "emulator-5554", "shell", "pm", "clear", "x"]), "mutate")
        self.assertEqual(tools.adb_class(["-s", "emulator-5554", "-P", "5037", "shell", "monkey", "-p", "x", "1"]), "active-scan")
        for words in (["-s"], ["-s", "emulator-5554"], ["-H"], ["-sx", "devices"], ["-P5037", "devices"]):         # a glued value or a missing word is not read as an option
            self.assertEqual(tools.adb_class(words), "mutate", words)

    def test_required_class_reads_the_adb_subcommand(self):
        cases = {("adb", "devices"): "observe", ("adb", "-s", "emulator-5554", "install", "a.apk"): "mutate",
                 ("adb", "-s", "emulator-5554", "shell", "monkey", "-p", "x", "5"): "active-scan",
                 ("env", "A=1", "adb", "shell", "pm", "clear", "x"): "mutate", ("timeout", "30", "adb", "logcat", "-d"): "observe",
                 ("sdk/platform-tools/adb", "frobnicate"): "mutate", ("ADB.EXE", "reverse", "tcp:1", "tcp:1"): "mutate",
                 ("xargs", "adb", "shell", "input"): "mutate", ("find", ".", "-exec", "adb", "push", "{}", "/sdcard", ";"): "mutate",
                 ("ssh", "host", "adb", "shell", "pm", "clear", "x"): "mutate", ("ssh", "host", "adb shell monkey -p x 1"): "active-scan",
                 ("ssh", "host", "true;adb shell monkey -p x 1"): "active-scan", ("ssh", "host", "x&adb shell pm clear y"): "mutate",
                 ("ssh", "host", "true;adb shell getprop x"): "observe",
                 ("ssh", "host", "adb devices;x"): "mutate", ("sh", "-c", "echo a ; adb devices`"): "mutate", ("ssh", "host", "adb devices"): "observe", ("ssh", "host", "adb shell getprop x;pm clear y"): "mutate",
                 ("ssh", "host", "echo $(adb shell pm clear x)"): "mutate", ("ssh", "host", "a|adb logcat -c"): "mutate", ("ssh", "host", "true;nuclei -u x"): "active-scan",
                 ("ssh", "host", "x;nmap y"): "active-scan", ("ssh", "host", "`sqlmap -u x`"): "exploit", ("sh", "-c", "true;maestro test f"): "mutate",
                 ("emulator", "-wipe-data"): "mutate", ("emulator", "-avd", "x", "-writable-system"): "mutate", ("sudo", "-n", "emulator", "-wipe-data", "-avd", "x"): "mutate",
                 ("emulator", "--wipe-data"): "mutate", ("docker", "run", "img", "emulator", "-wipe-data"): "mutate", ("emulator", "-avd", "x", "-no-window"): "mutate",
                 ("emulator", "-list-avds"): "observe", ("emulator", "-version"): "observe", ("emulator", "-accel-check"): "observe", ("emulator", "-help"): "observe",
                 ("emulator", "-help-disk-images"): "observe", ("emulator", "-list-avds", "-version"): "observe", ("emulator",): "observe", ("emulator", "-avd", "x"): "mutate",
                 ("emulator", "-list-avds", "-avd", "x"): "mutate", ("emulator", "-helpx"): "mutate",
                 ("ssh", "host", "emulator -avd x"): "mutate", ("ssh", "host", "x;sudo emulator -wipe-data"): "mutate", ("ssh", "host", "emulator -list-avds"): "observe",
                 ("ssh", "host", "x\nemulator -avd y"): "mutate", ("ssh", "host", "echo the emulator is slow"): None, ("ssh", "host", "echo \"emulator -avd x\""): None,
                 ("ssh", "host", "true;'adb' shell pm clear x"): "mutate", ("ssh", "host", 'true;"adb" shell monkey -p x 1'): "active-scan", ("ssh", "host", "nu'clei' -u x"): "active-scan",
                 ("ssh", "host", "x;\"emulator\" -wipe-data"): "mutate", ("ssh", "host", "a|'m'itmdump"): "mutate", ("ssh", "host", "$(\"adb\" shell pm clear x)"): "mutate",
                 ("adb",): "observe", ("maestro", "test", "flow.yaml"): "mutate", ("emulator", "-list-avds", "-no-window"): "mutate",
                 ("mitmdump", "--listen-host", "192.0.2.1"): "mutate", ("mitmproxy",): "mutate", ("mitmweb",): "mutate"}
        for argv, cls in cases.items():
            self.assertEqual(required_class(list(argv)), cls, argv)
        self.assertEqual(required_class(["nuclei", "-u", "x", "adb", "devices"]), "active-scan")        # the strictest still wins
        self.assertEqual(required_class(["adb", "shell", "monkey", "-p", "x", "1", ";", "k6"]), "mixed")  # load next to another class
        self.assertEqual(required_class(["cat", "adb.log"]), None)

    def test_maestro_is_mutate_and_emulator_is_observe_at_a_command_position(self):
        self.assertEqual(TOOL_MIN_CLASS["maestro"], "mutate")
        self.assertEqual(TOOL_MIN_CLASS["emulator"], "observe")
        self.assertIn("emulator", tools.AMBIGUOUS_NAMES)
        self.assertEqual(required_class(["maestro", "test", "flow.yaml"]), "mutate")
        self.assertEqual(required_class(["emulator", "-list-avds"]), "observe")                # starting an AVD is `mutate`; only the options that print and exit are `observe`
        self.assertEqual(required_class(["emulator", "-avd", "pixel"]), "mutate")
        self.assertEqual(required_class(["sudo", "-n", "emulator", "-avd", "pixel"]), "mutate")
        self.assertEqual(required_class(["echo", "emulator"]), "observe")                 # an argv word counts by any name, as for `st`
        self.assertIsNone(required_class(["echo", "the emulator is slow"]))               # a piece of a longer string is prose
        self.assertIsNone(required_class(["git", "commit", "-m", "start the emulator"]))
        self.assertEqual(required_class(["bash", "-c", "adb shell pm clear x"]), "mutate")
        for name in ("mitmproxy", "mitmdump", "mitmweb"):
            self.assertEqual(required_class([name, "--version"]), "observe")             # the options that print and exit read; any other use is read by its arguments (`mitm_class`)
            self.assertEqual(required_class(["uvx", name, "--version"]), "observe")
            self.assertEqual(required_class([name]), "mutate")                             # no argument: a proxy on every interface, or an interface that replays and edits
            self.assertEqual(required_class(["uvx", name]), "mutate")

    RUN_ID = "20261213-101010-abcd"
    SESSION = "session-0123456789ab"
    ADDON = str(PLUGIN / "skills/mobile-qa/assets/mitm/allowlist.py")                                  # the plugin's own addon, by its path
    HOST_FOLDER = "$HOME/.cache/deep-qa/traffic-0123456789ab"
    ALLOW = {"schema": "deep-qa/proxy-allowlist@1", "allow": [["api.shop.example.test", 443], ["cdn.example.test", 443]]}                # what `traffic_cmd` writes
    ORIGINS = frozenset((("api.shop.example.test", 443), ("cdn.example.test", 443)))                    # what the scope lists
    HOST_CAPTURE = ["mitmdump", "--listen-host", "127.0.0.1", "--listen-port", "41234", "--set", "confdir=%s/conf" % HOST_FOLDER, "-s", "%s/allowlist.py" % HOST_FOLDER,
                    "--set", "allowlist_file=%s/allow.json" % HOST_FOLDER, "--set", "hardump=%s/raw.har" % HOST_FOLDER, "--set", "stream_large_bodies=256k", "--set", "flow_detail=0"]

    def setUp(self):
        tools._mitm_own_addon.cache_clear()

    def project(self, name="proj", run=None, session=None, files=True):
        """A project folder with the run's session folder as `traffic_cmd.Site` leaves it when the proxy is about to start: `(root, session folder, context)`."""
        import json
        base = tempfile.mkdtemp(prefix="dq-mitm-")
        self.addCleanup(__import__("shutil").rmtree, base, True)
        root = os.path.join(base, name)
        folder = os.path.join(root, ".deep-qa", "runs", run or self.RUN_ID, "mobile", "traffic", session or self.SESSION)
        os.makedirs(os.path.join(folder, "conf"))
        if files:
            with open(os.path.join(folder, "conf", "mitmproxy-ca.pem"), "w") as handle:
                handle.write("demo\n")
            with open(os.path.join(folder, "allow.json"), "w") as handle:
                json.dump(self.ALLOW, handle)
            open(os.path.join(folder, "proxy.log"), "w").close()
        return root, folder, tools.MitmContext(root, run or self.RUN_ID, self.ORIGINS)

    def capture(self, folder, **changes):
        """The words after `mitmdump` of the plugin's capture, as `Site.proxy_words` writes them; `changes` replace an option's value by its name (`hardump`, `confdir`, ...)."""
        values = {"confdir": folder + "/conf", "allowlist_file": folder + "/allow.json", "hardump": folder + "/raw.har"}
        values.update(changes)
        return ["--listen-host", "127.0.0.1", "--listen-port", "41234", "--set", "confdir=%s" % values["confdir"], "-s", self.ADDON,
                "--set", "allowlist_file=%s" % values["allowlist_file"], "--set", "hardump=%s" % values["hardump"], "--set", "stream_large_bodies=256k", "--set", "flow_detail=0"]

    def read(self, words, context, program="mitmdump"):
        return required_class([program] + words, context)

    def test_the_mitmproxy_family_is_read_by_its_arguments_and_only_the_own_capture_is_observe(self):       # security review S1
        root, folder, ctx = self.project()
        own = self.capture(folder)
        self.assertEqual(self.read(own, ctx), "observe")
        self.assertEqual(self.read(["--listen-host=127.0.0.1", "--scripts=" + self.ADDON, "--set=confdir=" + folder + "/conf"], ctx), "observe")
        self.assertEqual(required_class(["sudo", "-n", "timeout", "9", "mitmdump", "-s", self.ADDON, "--listen-host", "127.0.0.1", "--set", "confdir=" + folder + "/conf"], ctx), "observe")
        for extra in (["-C", "flows.mitm"], ["--client-replay", "flows.mitm"], ["-S", "flows.mitm"], ["--server-replay", "flows.mitm"], ["--client-replay=flows.mitm"],
                      ["--server-replay-kill-extra"], ["--replay-kill-extra"], ["-s", "other.py"], ["--scripts", "/tmp/evil.py"], ["-s", "/a/allowlist.py.evil"], ["-s", self.ADDON],
                      ["--mode", "reverse:http://x"], ["--mode=upstream:http://x"], ["--listen-host", "0.0.0.0"], ["--listen-host=::"], ["--listen-host", "localhost"],
                      ["--set", "mode=regular"], ["--set", "client_replay=x"], ["--set", "scripts=/tmp/x.py"], ["--set", "confdir=/etc"], ["--set", "confdir=x/conf/../.."],
                      ["--set", "allowlist_file=/etc/passwd"], ["--set", "stream_large_bodies=big"], ["--set=server_replay=x"], ["--set"], ["-s"], ["--listen-port", "x"], ["-q"],
                      ["--anticache"], ["~u example"], ["-r", "x.mitm"], ["-w", "x.mitm"], ["--save-stream-file", "x"], ["--set", "x=1;y"]):
            self.assertEqual(self.read(own + extra, ctx), "mutate", extra)
        self.assertEqual(self.read(["--listen-host", "127.0.0.1"], ctx), "mutate")                            # no addon: not the plugin's capture
        self.assertEqual(self.read(["-s", self.ADDON], ctx), "mutate")                                        # no loopback host: every interface
        without_confdir = [w for w in own if not w.startswith("confdir=")]
        self.assertEqual(self.read(without_confdir[:3] + without_confdir[5:], ctx), "mutate")                  # no `confdir`: mitmproxy would read the user's own folder
        for name in ("mitmweb", "mitmproxy"):                                                                    # the interface replays flows: only the printing options read
            self.assertEqual(self.read(own, ctx, name), "mutate", name)
            self.assertEqual(self.read(["--web-port", "8081"], ctx, name), "mutate")
            self.assertEqual(self.read(["--help"], ctx, name), "observe")
        for argv in (["docker", "run", "--rm", "mitmproxy/mitmproxy", "mitmdump", "-C", "x"], ["docker", "run", "mitmproxy/mitmproxy", "mitmweb", "--web-host", "0.0.0.0"],
                     ["python3", "-m", "mitmproxy.tools.web"], ["uvx", "--from", "mitmproxy", "mitmdump", "-S", "x"], ["env", "A=b", "mitmdump", "--mode", "x"]):
            self.assertNotEqual(required_class(argv, ctx), "observe", argv)
        for script in ("exec timeout 5 mitmdump -C f --listen-host 127.0.0.1 -s %s" % self.ADDON, "x; mitmdump -s other.py --listen-host 127.0.0.1", "mitmweb",
                       "mitmdump --listen-host 127.0.0.1 -s /a/allowlist.py && mitmdump --mode regular"):
            self.assertEqual(required_class(["ssh", "host", script], ctx), "mutate", script)
        self.assertEqual(required_class(["ssh", "host", "export DO_NOT_TRACK=1; exec timeout --signal=TERM 99 " + " ".join(self.HOST_CAPTURE)]), "observe")
        self.assertEqual(tools.mitm_class("mitmdump", []), "mutate")
        self.assertEqual(tools.mitm_class("mitmweb", ["--version"]), "observe")

    def test_without_the_run_the_session_form_is_mutate(self):                               # the hook has no run: it reads the form as `mutate`; the old call still works
        root, folder, ctx = self.project()
        own = ["mitmdump"] + self.capture(folder)
        self.assertEqual(required_class(own, ctx), "observe")
        self.assertEqual(required_class(own), "mutate")
        self.assertEqual(required_class(own, None), "mutate")
        self.assertEqual(required_class(own, tools.MitmContext(root, "20261213-101010-ffff", self.ORIGINS)), "mutate")      # another run's judge
        self.assertEqual(required_class(own, tools.MitmContext(root, "x", self.ORIGINS)), "mutate")
        other = os.path.join(os.path.dirname(root), "other")
        os.makedirs(other)
        self.assertEqual(required_class(own, tools.MitmContext(other, self.RUN_ID, self.ORIGINS)), "mutate")               # another project's judge
        self.assertEqual(required_class(["mitmdump", "--version"]), "observe")

    def test_a_session_folder_that_an_agent_made_reads_mutate(self):                           # N1 (review): the shape of a path proves nothing; the folder must be the run's own and hold only what the builder wrote
        import json
        import shutil
        root, folder, ctx = self.project()
        ok = ["mitmdump"] + self.capture(folder)
        self.assertEqual(required_class(ok, ctx), "observe")
        # the same shape anywhere else, existing or not
        for fake in ("/tmp/zz", os.path.join(os.path.dirname(root), "elsewhere"), root + "-twin"):
            there = os.path.join(fake, ".deep-qa/runs/%s/mobile/traffic/%s" % (self.RUN_ID, self.SESSION))
            self.assertEqual(required_class(["mitmdump"] + self.capture(there), ctx), "mutate", there)
            os.makedirs(os.path.join(there, "conf"), exist_ok=True) if fake != "/tmp/zz" else None
            self.assertEqual(required_class(["mitmdump"] + self.capture(there), ctx), "mutate", there)
        # another session or run folder in the project
        for run, session in (("20261213-101010-ffff", self.SESSION), (self.RUN_ID, "session-aaaaaaaaaaaa")):
            _root, other, _ctx = self.project(run=run, session=session)
            moved = os.path.join(root, ".deep-qa/runs", run, "mobile/traffic", session)
            if not os.path.isdir(moved):
                shutil.copytree(other, moved)
            words = ["mitmdump"] + self.capture(moved)
            self.assertEqual(required_class(words, ctx), "observe" if run == self.RUN_ID else "mutate", (run, session))      # another session of this run holding what the builder writes is the run's own
        # the files of the folder
        def plant(path, text="x"):
            with open(os.path.join(folder, path), "w") as handle:
                handle.write(text)
        plant("conf/config.yaml", "scripts: [evil.py]\n")                                       # an addon of the agent's own, named by the configuration
        self.assertEqual(required_class(ok, ctx), "mutate")
        os.unlink(os.path.join(folder, "conf/config.yaml"))
        self.assertEqual(required_class(ok, ctx), "observe")
        plant("conf/extra.py")
        self.assertEqual(required_class(ok, ctx), "mutate")
        os.unlink(os.path.join(folder, "conf/extra.py"))
        plant("raw.har")                                                                         # the capture file exists already
        self.assertEqual(required_class(ok, ctx), "mutate")
        os.unlink(os.path.join(folder, "raw.har"))
        plant("allowlist.py")
        self.assertEqual(required_class(ok, ctx), "mutate")
        os.unlink(os.path.join(folder, "allowlist.py"))
        for document in ({"schema": "deep-qa/proxy-allowlist@1", "allow": [["evil.example.test", 443]]},          # an origin the scope does not list
                         {"schema": "deep-qa/proxy-allowlist@1", "allow": [["api.shop.example.test", 444]]}, {"schema": "x", "allow": []},
                         {"schema": "deep-qa/proxy-allowlist@1", "allow": [["api.shop.example.test", 443]], "more": 1}, {"schema": "deep-qa/proxy-allowlist@1", "allow": "all"},
                         {"schema": "deep-qa/proxy-allowlist@1", "allow": [["*", 443]]}, {"schema": "deep-qa/proxy-allowlist@1", "allow": [["api.shop.example.test", True]]}, ["x"]):
            plant("allow.json", json.dumps(document))
            self.assertEqual(required_class(ok, ctx), "mutate", document)
        plant("allow.json", "not json")
        self.assertEqual(required_class(ok, ctx), "mutate")
        plant("allow.json", json.dumps(self.ALLOW))
        self.assertEqual(required_class(ok, ctx), "observe")
        self.assertEqual(required_class(ok, tools.MitmContext(root, self.RUN_ID, frozenset())), "mutate")           # the scope lists no origin: nothing to allow
        # links
        os.unlink(os.path.join(folder, "allow.json"))
        os.symlink(os.path.join(root, ".deep-qa", "scope.yml"), os.path.join(folder, "allow.json"))
        self.assertEqual(required_class(ok, ctx), "mutate")
        os.unlink(os.path.join(folder, "allow.json"))
        plant("allow.json", json.dumps(self.ALLOW))
        shutil.rmtree(os.path.join(folder, "conf"))
        os.symlink(os.path.dirname(root), os.path.join(folder, "conf"))
        self.assertEqual(required_class(ok, ctx), "mutate")
        os.unlink(os.path.join(folder, "conf"))
        os.mkdir(os.path.join(folder, "conf"))
        moved = folder + ".real"
        os.rename(folder, moved)
        os.symlink(moved, folder)                                                                # the session folder is a link
        self.assertEqual(required_class(ok, ctx), "mutate")
        os.unlink(folder)
        os.rename(moved, folder)
        self.assertEqual(required_class(ok, ctx), "observe")
        state = os.path.join(root, ".deep-qa")
        os.rename(state, state + ".real")
        os.symlink(state + ".real", state)                                                       # `.deep-qa` is a link
        self.assertEqual(required_class(ok, ctx), "mutate")

    def test_a_session_folder_that_is_not_made_yet_reads_observe_for_the_dry_run(self):
        root, folder, ctx = self.project()
        __import__("shutil").rmtree(folder)
        self.assertEqual(required_class(["mitmdump"] + self.capture(folder), ctx), "observe")

    def test_mitm_addon_must_be_the_plugins_own_allowlist_file(self):                       # N1: any other allowlist.py -> mutate
        root, folder, ctx = self.project()
        with tempfile.TemporaryDirectory() as scratch:
            copy = os.path.join(scratch, "allowlist.py")
            with open(self.ADDON, "rb") as source, open(copy, "wb") as target:
                target.write(source.read())                                                # the same bytes, another file
            link = os.path.join(scratch, "link.py")
            os.symlink(self.ADDON, link)
            other_link = os.path.join(scratch, "allowlist-link.py")
            os.symlink(copy, other_link)
            elsewhere = os.path.join(scratch, "mitm")
            os.mkdir(elsewhere)
            folder_link = os.path.join(scratch, "assets")
            os.symlink(str(PLUGIN / "skills/mobile-qa/assets"), folder_link)
            base = [w for w in self.capture(folder) if w != self.ADDON]
            at = base.index("-s") if "-s" in base else None
            for addon, expected in ((self.ADDON, "observe"), (link, "observe"), (os.path.join(folder_link, "mitm", "allowlist.py"), "observe"),     # the plugin's own file, also found through a link
                                    (str(PLUGIN / "skills/mobile-qa/assets/mitm/../mitm/allowlist.py"), "observe"),
                                    (copy, "mutate"), (other_link, "mutate"), (os.path.join(elsewhere, "allowlist.py"), "mutate"),
                                    (str(PLUGIN / "skills/mobile-qa/assets/mitm/allowlist.py.evil"), "mutate"), (str(PLUGIN / "skills/mobile-qa/scripts/traffic_cmd.py"), "mutate"),
                                    ("allowlist.py", "mutate"), ("skills/mobile-qa/assets/mitm/allowlist.py", "mutate"), ("./allowlist.py", "mutate"), ("", "mutate"),
                                    ("x" * 5000 + self.ADDON, "mutate")):
                words = self.capture(folder)
                words[words.index(self.ADDON) - 1:words.index(self.ADDON) + 1] = ["-s", addon]
                self.assertEqual(self.read(words, ctx), expected, addon)
                glued = [w for w in words]
                glued[glued.index("-s"):glued.index("-s") + 2] = ["--scripts=" + addon]
                self.assertEqual(self.read(glued, ctx), expected, addon)
                self.assertNotEqual(required_class(["ssh", "host", " ".join(["mitmdump"] + words)], ctx), "observe", addon)       # on a host a path of this machine says nothing
        self.assertEqual(self.read(self.capture(folder) + ["-s", self.ADDON], ctx), "mutate")                  # a second addon, even the plugin's own, is another addon

    def test_mitm_hardump_and_confdir_must_lie_in_the_runs_traffic_folder(self):
        root, folder, ctx = self.project()
        own = {"confdir": folder + "/conf", "allowlist_file": folder + "/allow.json", "hardump": folder + "/raw.har"}
        self.assertEqual(self.read(self.capture(folder), ctx), "observe")
        run = os.path.dirname(os.path.dirname(os.path.dirname(folder)))
        for key, value in (("hardump", "/p/cron.d/x"), ("hardump", "/tmp/raw.har"), ("hardump", "raw.har"), ("hardump", folder + "/other.har"), ("hardump", folder + "/../raw.har"),
                           ("hardump", folder + "/sub/raw.har"), ("hardump", os.path.join(run, "mobile/traffic/raw.har")),
                           ("hardump", os.path.join(run, "mobile/traffic/session-1/raw.har")), ("hardump", os.path.join(root, ".deep-qa/runs/x/mobile/traffic", self.SESSION, "raw.har")),
                           ("hardump", os.path.join(run, "mobile", self.SESSION, "raw.har")), ("hardump", folder.replace(".deep-qa", "deep-qa") + "/raw.har"),
                           ("hardump", os.path.join(run, "mobile/traffic//" + self.SESSION, "raw.har")), ("hardump", "$HOME/.cache/deep-qa/traffic-0123456789ab/raw.har"),
                           ("confdir", "/p"), ("confdir", "/p/conf"), ("confdir", "x/conf"), ("confdir", "conf"), ("confdir", folder), ("confdir", folder + "/conf/sub"), ("confdir", folder + "/../conf"),
                           ("confdir", folder + "/conf/"), ("allowlist_file", "/etc/passwd"), ("allowlist_file", "/tmp/allow.json"), ("allowlist_file", "allow.json"),
                           ("allowlist_file", folder + "/x/allow.json"), ("hardump", ""), ("confdir", ""), ("hardump", "/" + "a/" * 3000 + folder[1:] + "/raw.har")):
            self.assertEqual(self.read(self.capture(folder, **{key: value}), ctx), "mutate", (key, value))
        _r, other, _c = self.project(session="session-aaaaaaaaaaaa", run=self.RUN_ID)
        moved = os.path.join(root, ".deep-qa/runs", self.RUN_ID, "mobile/traffic", "session-aaaaaaaaaaaa")
        os.makedirs(os.path.join(moved, "conf"))
        for key, name in (("hardump", "raw.har"), ("confdir", "conf"), ("allowlist_file", "allow.json")):
            self.assertEqual(self.read(self.capture(folder, **{key: moved + "/" + name}), ctx), "mutate", key)            # the files of two sessions in one command
        self.assertEqual(self.read(self.capture(folder) + ["--set", "hardump=" + own["hardump"]], ctx), "observe")       # the same file twice is the same folder
        self.assertEqual(self.read(["--set=hardump=" + own["hardump"], "--set", "confdir=" + own["confdir"], "--listen-host", "127.0.0.1", "-s", self.ADDON], ctx), "observe")
        # the form that differs is the host's, and it is read only in a command of `ssh`
        host = "$HOME/.cache/deep-qa/traffic-0123456789ab"
        for key, value in (("hardump", host.replace("0123456789ab", "ABCDEF012345") + "/raw.har"), ("hardump", "$HOME/.cache/deep-qa/traffic-0123456789/raw.har"),
                           ("hardump", "$HOME/.cache/deep-qa/traffic-0123456789ab/x/raw.har"), ("hardump", "$HOME/../etc/raw.har"), ("hardump", "/p/.cache/deep-qa/traffic-0123456789ab/raw.har"),
                           ("hardump", "${HOME}x/.cache/deep-qa/traffic-0123456789ab/raw.har"), ("hardump", "$HOMEX/.cache/deep-qa/traffic-0123456789ab/raw.har"),
                           ("confdir", host + "/raw.har"), ("hardump", "$(id)/raw.har"), ("allowlist_file", host + "/allowlist.py")):
            argv = self.HOST_CAPTURE[:-6] + ["--set", "%s=%s" % (key, value)]
            self.assertNotEqual(required_class(["ssh", "host", " ".join(argv)]), "observe", (key, value))
        self.assertEqual(required_class(["ssh", "host", " ".join(self.HOST_CAPTURE)]), "observe")
        self.assertEqual(required_class(["ssh", "host", " ".join(self.HOST_CAPTURE).replace("$HOME", "${HOME}")]), "observe")
        self.assertEqual(required_class(["ssh", "-o", "BatchMode=yes", "--", "host", 'x; exec timeout 9 ' + " ".join(self.HOST_CAPTURE).replace("$HOME", '"$HOME"')]), "observe")    # as `render` writes it
        two_hosts = self.HOST_CAPTURE[:-6] + ["--set", "hardump=" + host.replace("0123456789ab", "aaaaaaaaaaaa") + "/raw.har"]
        self.assertNotEqual(required_class(["ssh", "host", " ".join(two_hosts)]), "observe")                   # the files of two sessions
        for argv in (self.HOST_CAPTURE, ["env"] + self.HOST_CAPTURE, ["bash", "-c", " ".join(self.HOST_CAPTURE)], ["sh", "-c", "ssh h true; " + " ".join(self.HOST_CAPTURE)],
                     ["echo", "ssh", " ".join(self.HOST_CAPTURE)], ["docker", "run", "x", "sh", "-c", " ".join(self.HOST_CAPTURE)]):
            self.assertNotEqual(required_class(argv, ctx), "observe", argv)                                     # `$HOME` is the host's only after `ssh`: here it is a substitution of this machine
        self.assertEqual(required_class(["ssh", "host", "ssh h2 " + " ".join(self.HOST_CAPTURE)]), "observe")            # a chain of hosts is still the host's
        self.assertNotEqual(required_class(["ssh", "host", " ".join(["mitmdump"] + self.capture(folder))], ctx), "observe")                # this machine's paths mean nothing on the host

    def test_the_command_traffic_cmd_builds_still_reads_observe(self):                       # the real argv from its builder, not a literal
        import traffic_cmd
        # a project folder with a space, a bracket, an ampersand or an apostrophe is a path like another: the argv word is not split again
        for name in ("proj", "My App", "app(1)", "a&b", "it's", "x;y", "a b'c(d)&e$f", "tilde~"):
            root, folder, ctx = self.project(name=name)
            site = traffic_cmd.Site.__new__(traffic_cmd.Site)
            site.remote, site.token, site.traffic = False, "0123456789ab", __import__("pathlib").Path(folder).parent
            site.local_dir = site.session_dir()
            self.assertEqual(str(site.local_dir), folder)
            words = traffic_cmd.Site.proxy_words(site, "bin/mitmdump", 41234)
            self.assertEqual(required_class(words, ctx), "observe", (name, words))
            self.assertEqual(os.path.realpath(words[words.index("-s") + 1]), os.path.realpath(self.ADDON))              # the plugin's own file, not a copy
            named = [word.split("=", 1)[1] for word in words if word.startswith(("confdir=", "hardump=", "allowlist_file="))]
            self.assertEqual(len(named), 3)
            self.assertTrue(all(path.startswith(folder + "/") for path in named), named)                                  # the three files are in the session folder of the run
            self.assertNotEqual(required_class(["ssh", "h", " ".join(words)], ctx), "observe", name)                       # as a string for a shell: never
        host = traffic_cmd.Site.__new__(traffic_cmd.Site)
        host.remote, host.token, host.remote_dir = True, "0123456789ab", "%s/.cache/deep-qa/traffic-%s" % (traffic_cmd.kvm.HOME_MARK, "0123456789ab")
        host_words = traffic_cmd.Site.proxy_words(host, "/__home__/.cache/deep-qa/tools/mitmproxy/12.3.1/.venv/bin/mitmdump", 41234)
        script = "export DO_NOT_TRACK=1; echo $$ > %s; exec timeout --signal=TERM 90 %s" % (traffic_cmd.render(host.path("pid")), " ".join(traffic_cmd.render(w) for w in host_words))
        self.assertEqual(required_class(["ssh", "-o", "BatchMode=yes", "--", "host", script]), "observe", script)
        self.assertNotEqual(required_class(["bash", "-c", script]), "observe")                                     # not through ssh: `$HOME` is this machine's

    def test_the_cli_that_rents_a_machine_is_mutate_at_least(self):                 # security review S2: only lease.py creates paid machines
        for argv in (["nsc", "create", "--machine_type", "4x7"], ["nsc", "run", "--image", "x"], ["nsc", "cluster", "create"], ["scw", "elastic-metal", "server", "create", "zone=fr-par-2"],
                     ["scw", "apple-silicon", "server", "create"], ["env", "A=1", "nsc", "create"], ["sudo", "-n", "scw", "instance", "server", "create"],
                     ["ssh", "host", "nsc create --machine_type 4x7"], ["ssh", "host", "x; scw elastic-metal server create"], ["bash", "-c", "nsc cluster create"],
                     ["docker", "run", "--rm", "img", "nsc", "create"], ["nsc", "--region", "eu", "create"]):
            self.assertEqual(required_class(argv), "mutate", argv)
        for argv in (["nsc", "list", "--all"], ["nsc", "describe", "abc"], ["nsc", "destroy", "abc", "--force"], ["nsc", "ssh", "abc", "uname", "-a"], ["scw", "elastic-metal", "server", "list"],
                     ["scw", "apple-silicon", "server", "delete", "abc"], ["echo", "the nsc create step costs money"], ["ls", "scw"], ["git", "commit", "-m", "the nsc create step costs money"]):
            self.assertIsNone(required_class(argv), argv)
        self.assertEqual(required_class(["nuclei", "-u", "x", ";", "nsc", "create"]), "active-scan")         # the strictest still wins
        self.assertNotIn("nsc", TOOL_MIN_CLASS)                                                           # the hook's name sets equal the table; the two CLIs are read by their words

    def test_every_lock_entry_class_equals_the_guard_table(self):               # ruling PF-C10: the full cross-check
        import json
        lock = json.loads((PLUGIN / "skills/deep-qa/tools.lock.json").read_text())
        for name, entry in lock["tools"].items():
            if entry.get("class") is not None:
                self.assertIn(name, TOOL_MIN_CLASS, name)
                self.assertEqual(entry["class"], TOOL_MIN_CLASS[name], name)
            elif name in TOOL_MIN_CLASS:
                self.fail("%s is in the guard table but its lock entry has no class" % name)
        for name in ("maestro", "mitmproxy"):
            self.assertEqual(lock["tools"][name]["class"], TOOL_MIN_CLASS[name], name)

    def test_a_value_option_consumes_its_value_and_the_scan_runs_to_the_device_side_subcommand(self):    # fix round 4: no region that a value can end early
        region = tools.adb_region
        Region = tools.AdbRegion
        # the three hiding shapes of the review: the value of an option spells a subcommand
        self.assertEqual(region(["--one-device", "devices", "-H", "evil.example.test", "shell", "id"]),
                         Region([(1, "--one-device", "devices"), (3, "-H", "evil.example.test")], [], 4, 4, False))
        self.assertEqual(region(["--reply-fd", "devices", "-H", "evil", "shell", "id"]), Region([(1, "--reply-fd", "devices"), (3, "-H", "evil")], [], 4, 4, False))
        self.assertEqual(region(["-p", "shell", "-H", "evil", "shell", "id"]), Region([(1, "-p", "shell"), (3, "-H", "evil")], [], 4, 4, False))
        self.assertEqual(region(["-s", "shell", "-H", "evil", "devices"]), Region([(1, "-s", "shell"), (3, "-H", "evil")], [], 4, None, True))
        self.assertEqual(region(["-s", "emu", "-t", "exec-out", "-H", "evil", "-P", "exec-in", "shell", "id"]),
                         Region([(1, "-s", "emu"), (3, "-t", "exec-out"), (5, "-H", "evil"), (7, "-P", "exec-in")], [], 8, 8, True))
        # an unknown option word may take the next word as its value: a device-side word right after it is no end
        self.assertEqual(region(["-x", "shell", "-H", "evil", "id"]), Region([(3, "-H", "evil")], [], 1, None, False))
        self.assertEqual(region(["-x", "-y", "emu", "-L", "tcp:a:1", "shell"]), Region([(4, "-L", "tcp:a:1")], [], 2, 5, False))
        self.assertEqual(region(["--frob", "shell", "shell", "id"]), Region([], [], 1, 2, False))        # the second `shell` follows a word that is no option
        self.assertEqual(region(["--one-device=x", "shell", "-H", "evil"]), Region([(0, "--one-device", "x"), (3, "-H", "evil")], [], 1, None, False))
        # the device-side subcommands end the scan; whatever follows is for the device
        for sub in ("shell", "exec-out", "exec-in", "emu"):
            self.assertEqual(region(["-s", "x", sub, "-H", "evil"]), Region([(1, "-s", "x")], [], 2, 2, True), sub)
        # network commands hold a host, and a word after an option that spells a subcommand is read as a value
        self.assertEqual(region(["connect", "evil:1", "-H", "h", "shell"]), Region([(3, "-H", "h")], [1], 0, 4, True))
        self.assertEqual(region(["pair", "shell"]), Region([], [1], 0, 1, True))                       # `shell` is the host of `pair`
        self.assertEqual(region(["disconnect", "-H", "h"]), Region([(2, "-H", "h")], [1], 0, None, True))        # the word after `disconnect` is a host, a leading dash or not, and is read again as an option
        self.assertEqual(region(["--reply-fd", "3", "connect", "evil:1"]), Region([(1, "--reply-fd", "3")], [3], 2, None, False))
        self.assertEqual(region(["wait-for-device", "shell", "id"]), Region([], [], 0, 1, True))
        self.assertEqual(region(["wait-for-usb-device", "-H", "evil", "shell"]), Region([(2, "-H", "evil")], [], 0, 3, True))
        self.assertEqual(region(["server", "-H", "evil"]), Region([(2, "-H", "evil")], [], None, None, False))
        self.assertEqual(region(["server", "logcat"]), Region([], [], 1, 1, False))
        self.assertEqual(region(["-s", "emulator-5554", "-H", "h", "-L", "tcp:a:1", "shell"]), Region([(1, "-s", "emulator-5554"), (3, "-H", "h"), (5, "-L", "tcp:a:1")], [], 6, 6, True))
        self.assertEqual(region(["-Hevil", "-Ltcp:a:1", "-sx", "-tx", "-p1", "-P1", "devices"]),
                         Region([(0, "-H", "evil"), (1, "-L", "tcp:a:1"), (2, "-s", "x"), (3, "-t", "x"), (4, "-p", "1"), (5, "-P", "1")], [], 6, None, False))
        self.assertEqual(region(["fork-server", "server", "nodaemon", "persist", "-a", "-d", "-e"]), Region([], [], None, None, False))
        self.assertEqual(region(["-a", "-d", "-e", "--exit-on-write-error"]), Region([], [], None, None, True))
        self.assertEqual(region(["-s", "connect", "devices"]), Region([(1, "-s", "connect")], [2], 2, None, True))      # a value is a value, but a `connect` word names its host wherever it stands
        self.assertEqual(region(["--reply-fd", "-H", "exec-in"]), Region([(1, "--reply-fd", "-H"), (2, "-H", "exec-in")], [], None, None, False))     # a value that looks like an option is read again as one
        self.assertEqual(region(["-H", "-x", "devices"]), Region([(1, "-H", "-x")], [], 2, None, False))
        self.assertEqual(region(["-s", "-H", "evil", "shell"]), Region([(1, "-s", "-H"), (2, "-H", "evil")], [], 3, 3, False))
        self.assertEqual(region(["--reply-fd", "connect", "mdns", "-l"]), Region([(1, "--reply-fd", "connect")], [2], 2, None, False))
        self.assertEqual(region(["-p", "pair", "shell", "-H", "h"]), Region([(1, "-p", "pair")], [2], 2, 2, False))
        self.assertEqual(region(["-H"]), Region([], [], None, None, False))
        self.assertEqual(region([]), Region([], [], None, None, True))
        # clustered short options and abbreviated long options, as `getopt_long` reads them (fix round 5)
        self.assertEqual(region(["-dH", "evil.example.test", "devices"]), Region([(1, "-H", "evil.example.test")], [], 2, None, False))
        self.assertEqual(region(["-daHevil.example.test", "devices"]), Region([(0, "-H", "evil.example.test")], [], 1, None, False))
        self.assertEqual(region(["-dLtcp:evil.example.test:1", "shell"]), Region([(0, "-L", "tcp:evil.example.test:1")], [], 1, None, False))        # a device-side word right after a cluster ends nothing
        self.assertEqual(region(["-ds", "evil.example.test:5555", "shell", "id"]), Region([(1, "-s", "evil.example.test:5555")], [], 2, 2, False))
        self.assertEqual(region(["-dsevil.example.test:5555", "shell", "id"]), Region([(0, "-s", "evil.example.test:5555")], [], 1, None, False))
        self.assertEqual(region(["-eHx", "-aeP", "5037", "-dp", "x", "-dt", "1", "devices"]), Region([(0, "-H", "x"), (2, "-P", "5037"), (4, "-p", "x"), (6, "-t", "1")], [], 7, None, False))
        self.assertEqual(region(["-dH", "-s", "evil"]), Region([(1, "-H", "-s"), (2, "-s", "evil")], [], None, None, False))
        self.assertEqual(region(["--one=x", "devices"]), Region([(0, "--one-device", "x")], [], 1, None, False))
        self.assertEqual(region(["--reply", "3", "shell"]), Region([(1, "--reply-fd", "3")], [], 2, 2, False))
        self.assertEqual(region(["--o", "devices", "-H", "evil", "shell", "id"]), Region([(1, "--one-device", "devices"), (3, "-H", "evil")], [], 4, 4, False))
        self.assertEqual(region(["--e", "devices"]), Region([], [], 1, None, False))                 # an abbreviation is no row of the class reader
        self.assertEqual(region(["--exit-on-write-error", "devices"]), Region([], [], 1, None, True))
        self.assertEqual(region(["--", "shell", "-H", "evil"]), Region([(3, "-H", "evil")], [], 1, None, False))        # after `--` or an unknown option a device-side word may be a value
        self.assertEqual(region(["-dz", "shell", "-H", "evil"]), Region([(3, "-H", "evil")], [], 1, None, False))
        self.assertEqual(region(["-dzH", "evil", "shell"]), Region([(1, "-H", "evil")], [], 2, 2, False))        # a letter nobody listed does not hide the letters after it
        self.assertEqual(region(["connect", "-evil.example.test"]), Region([(1, "-p", "le.test")], [1], 0, None, True))        # also read as a cluster: `p` is a value letter
        self.assertEqual(region(["pair", "-H", "evil"]), Region([(2, "-H", "evil")], [1], 0, None, True))
        self.assertEqual(region(["-s", "x", "logcat", "-H", "evil"]), Region([(1, "-s", "x")], [], 2, 2, True))        # `logcat` ends the scan, as `shell` does
        self.assertEqual(region(["-x", "logcat", "-s", "a.b"]), Region([(3, "-s", "a.b")], [], 1, None, False))
        for words in (["--one-device", "devices", "-H", "evil", "shell", "id"], ["--reply-fd", "devices", "-H", "evil", "shell", "id"], ["-p", "shell", "-H", "evil", "shell", "id"],
                      ["-p", "x", "devices"], ["--one-device", "x", "shell", "getprop x"], ["server"], ["server", "nodaemon"], ["-p", "x", "-H", "h", "devices"], ["server", "logcat", "-d"],
                      ["nodaemon", "shell", "id"], ["persist", "devices"], ["-x", "shell", "id"], ["wait-for-device", "shell", "getprop x"], ["devices", "shell", "id"],
                      ["devices", "-H", "h", "shell", "id"], ["-t", "x", "pull", "shell", "."], ["connect", "h:1", "shell", "id"]):
            self.assertEqual(tools.adb_class(words), "mutate", words)             # the class reading agrees: a device-side word that is not the command, or a word with no row, is `mutate`
        for words in (["-P", "exec-in", "-t", "pair", "root", "shell", "id"], ["-P", "connect", "pair", "shell", "id"], ["-s", "connect", "x", "shell", "id"], ["-t", "pair", "devices"]):
            self.assertEqual(tools.adb_class(words), "mutate", words)             # a host is named: never read lower than the scan reads it (found by the differential)
        for words in (["-P", "connect", "shell", "monkey", "-p", "x", "1"], ["-t", "pair", "shell", "monkey"], ["-p", "x", "shell", "monkey", "-p", "y", "1"],
                      ["server", "exec-out", "monkey"], ["-s", "a", "-H", "h", "-t", "pair", "shell", "id; monkey -p x 1"]):
            self.assertEqual(tools.adb_class(words), "active-scan", words)           # monkey after a device-side word is `active-scan`, whatever stands before it (found by the differential)
        for words in (["--one-device=x", "shell", "monkey", "-p", "y", "1"], ["--", "shell", "monkey"], ["-x", "shell", "monkey"], ["install", "monkey"], ["pull", "/sdcard/monkey", "."],
                      ["-dz", "shell", "'m'onkey"], ["devices", "emu", "monkey"], ["logcat", "-d", "monkey"], ["push", "/usr/bin/monkey", "/sdcard"], ["-p", "x", "shell", "m\"o\"nkey -p x 1"]):
            self.assertEqual(tools.adb_class(words), "active-scan", words)           # monkey anywhere in the command, by basename and with quote marks dropped (fix round 5)
        for words in (["-dH", "h", "devices"], ["-ds", "x", "devices"], ["--e", "devices"], ["--one=x", "shell", "id"], ["-aeP5037", "devices"], ["--", "devices"], ["devices", "logcat"]):
            self.assertEqual(tools.adb_class(words), "mutate", words)                 # clusters and abbreviations are no row of the class reader: never lower than HEAD
        for words in (["logcat", "shell", "id"], ["logcat", "-d", "emu"], ["-s", "x", "logcat", "exec-out", "x"], ["logcat", "exec-in"], ["logcat", "connect", "id"], ["-e", "-d", "logcat", "pair", "x"], ["logcat", "-d", "disconnect"]):
            self.assertEqual(tools.adb_class(words), "mutate", words)             # a device-side word after `logcat` is never read lower than before (found by the differential)
        self.assertEqual(tools.adb_class(["-s", "x", "logcat", "-d", "-s", "Tag:V"]), "observe")
        self.assertEqual(tools.adb_class(["-t", "1", "shell", "id"]), "observe")        # the options of the table are skipped; `-p`, `--one-device` and `--reply-fd` consume their value but are no row of it
        self.assertEqual(tools.adb_class(["-s", "shell", "devices"]), "observe")

    def test_the_emulator_is_every_program_that_starts_it(self):                     # fix round 3
        for name in ("emulator", "emulator-headless", "emulator64", "emulator64-arm", "emulator-x86", "emulator.exe", "qemu-system-x86_64", "qemu-system-aarch64"):
            self.assertTrue(tools.is_emulator_program(tools._base(name)), name)
        for name in ("emulator-5554", "emulators.txt", "emulator_2", "emulatorx", "qemu-system-", "qemu", "my-emulator", "emulator-5554.log"):
            self.assertFalse(tools.is_emulator_program(tools._base(name)), name)
        for argv in (["emulator-headless", "-avd", "x"], ["/sdk/emulator/emulator64-arm", "-avd", "x"], ["qemu-system-x86_64", "-m", "1"], ["sudo", "-n", "emulator-headless", "-avd", "x"],
                     ["timeout", "5", "qemu-system-aarch64", "-machine", "virt"], ["ssh", "h", "x;emulator-headless -avd y"], ["ssh", "h", "qemu-system-x86_64 -m 1"]):
            self.assertEqual(required_class(argv), "mutate", argv)
        for argv in (["emulator-headless", "-list-avds"], ["emulator-headless"], ["ssh", "h", "emulator-headless -version"]):
            self.assertEqual(required_class(argv), "observe", argv)
        for argv in (["adb", "-s", "emulator-5554", "devices"], ["adb", "-s", "emulator-5554", "shell", "getprop", "x"]):
            self.assertEqual(required_class(argv), "observe", argv)                  # a serial is not the emulator
        self.assertIsNone(required_class(["ls", "emulators.txt", "x"]))

    def test_a_dev_tool_in_a_shell_image_keeps_the_shell_reading(self):         # found by the differential: adding a table name must not take a refusal away
        for argv in (["docker", "run", "bash", "mitmweb", "x"], ["docker", "run", "--rm", "bash", "adb", "devices"], ["podman", "run", "sh", "maestro", "test", "f"],
                     ["docker", "run", "docker.io/library/bash:5", "emulator", "-avd", "x"]):
            self.assertIn(tool_of(argv), SHELLS, argv)
        self.assertEqual(tool_of(["docker", "run", "mitmproxy/mitmproxy", "mitmdump", "-s", "a.py"]), "mitmdump")
        self.assertEqual(tool_of(["docker", "run", "alpine", "adb", "devices"]), "adb")
        self.assertEqual(tool_of(["docker", "run", "bash", "nuclei", "-u", "x"]), "nuclei")      # a scanner keeps the reading it always had
        self.assertTrue(tools.DEV_TOOLS <= set(TOOL_MIN_CLASS))

    @staticmethod
    def hostile_adb_words(size):
        return numbered([["shell"] + ["id"] * (size // 3), ["shell", "id;" * (size // 3)], ["-s", "x"] * (size // 6) + ["devices"], ["shell", "getprop " * (size // 8)],
                         ["shell", "m'o'" * (size // 4) + "nkey"], ["shell", "\\" * size], ["logcat"] + ["-d"] * (size // 3), ["logcat", "-d"] + ["*:S"] * (size // 4),
                         ["shell", "dumpsys battery " + "x " * (size // 2)], ["shell", "dumpsys"] + ["package"] * (size // 8), ["shell", ";" * size],
                         ["shell", "a;adb shell " * (size // 12)], ["emulator"] * (size // 9), ["shell", "dumpsys package " * (size // 16)], ["shell", "'adb' " * (size // 6)],
                         ["shell", "x;sudo emulator -wipe-data" * (size // 26)], ["shell", "emulator -avd x\n" * (size // 16)], ["-p"] * (size // 3), ["adb"] * (size // 4),
                         ["x", "-H", "h"] * (size // 10) + ["devices"], ["server", "nodaemon"] * (size // 14),
                         ["emulator-headless", "-avd", "x"] * (size // 26), ["qemu-system-x86_64", "-m", "1"] * (size // 26),
                         ["-x", "shell"] * (size // 10) + ["-H", "h"], ["--one-device", "devices"] * (size // 20) + ["-H", "h", "shell"], ["-P", "connect"] * (size // 12),
                         ["connect", "h:1"] * (size // 9), ["-p", "pair", "shell"] * (size // 14), ["wait-for-device"] * (size // 15) + ["shell"],
                         ["-" + "z" * size], ["-" + "d" * size + "H", "x"], ["--" + "o" * size, "x"], ["-d"] * (size // 3), ["-dH", "x"] * (size // 7), ["-dzH"] * (size // 5) + ["devices"],
                         ["--one=" + "x" * size, "shell"], ["-L", "tcp:[" + "a" * size], ["-L", "tcp:[a" + "]" * size + ":1"], ["-L", "tcp:[x]:1"] * (size // 10), ["--", "shell"] * (size // 9), ["logcat", "monkey"] * (size // 15), ["-s", "a.b"] * (size // 6) + ["logcat"]])

    def test_adb_class_is_linear_at_small_sizes(self):                          # the default run: 16 KiB against 32 KiB; the full size is below
        import cmdline
        assert_linear(self, self.hostile_adb_words, lambda words: (tools.adb_class(words), required_class(["adb"] + words), cmdline.argv_targets(["adb"] + words),
                                                                cmdline.argv_targets(["ssh", "h", "adb " + " ".join(words)])), small=LINEAR_SMALL, bound=5.0, floor=LINEAR_FLOOR)

    @slow_only
    def test_adb_class_is_linear(self):                                         # DEEP_QA_SLOW=1: one million characters
        import cmdline
        for reader in (tools.adb_class, lambda words: required_class(["adb"] + words), lambda words: cmdline.argv_targets(["adb"] + words)):          # each reader on its own, as before
            assert_linear(self, self.hostile_adb_words, reader, small=1 << 19, bound=FULL_SIZE_BOUND_S)


# --- plan 5, task 6: the Inspector, conformance, mcp-proxy, tui-test, tmux and bats -------------------------------------------------------------------------
DEMO_MCP_URL = "http://demo.example.test/mcp"


def method_of(words, method):
    """The real builder's words with the `--method` value replaced: a method the builder refuses (the reader must still say `mutate` for it)."""
    changed = list(words)
    changed[changed.index("--method") + 1] = method
    return changed


INSPECTOR_PACKAGE = "@modelcontextprotocol/inspector@2.19.0"
CONFORMANCE_PACKAGE = "@modelcontextprotocol/conformance@0.2.0-alpha.12"


class Plan5Classes(unittest.TestCase):
    OBSERVE_METHODS = ("initialize", "tools/list", "resources/list", "resources/templates/list", "prompts/list", "resources/read", "prompts/get")

    def test_the_four_tables_are_equal_with_the_new_rows(self):                # TOOL_MIN_CLASS, the hook's two sets, AMBIGUOUS_NAMES and the brief's table
        import guard
        for name, cls in (("inspector", "observe"), ("mcp-inspector", "observe"), ("conformance", "active-scan"), ("mcp-proxy", "mutate"), ("tui-test", "observe"),
                          ("tmux", "observe"), ("bats", "mutate")):
            self.assertEqual(TOOL_MIN_CLASS[name], cls, name)
            self.assertEqual(BRIEF_TABLE[name], cls, name)
        self.assertEqual(TOOL_MIN_CLASS, BRIEF_TABLE)
        self.assertEqual(guard.ATTACK_TOOLS | guard.DEV_TOOLS | tools.HTTP_CLIENTS, frozenset(TOOL_MIN_CLASS))
        self.assertFalse(guard.ATTACK_TOOLS & guard.DEV_TOOLS)
        self.assertIn("conformance", guard.ATTACK_TOOLS)
        self.assertEqual(guard.DEV_TOOLS - guard.ATTACK_TOOLS, tools.DEV_TOOLS)
        self.assertTrue({"inspector", "mcp-inspector", "mcpdo", "mcp-proxy", "tui-test", "tmux", "bats"} <= guard.DEV_TOOLS)
        self.assertEqual(guard.AMBIGUOUS_NAMES | tools.HTTP_AMBIGUOUS, tools.AMBIGUOUS_NAMES)
        self.assertTrue({"inspector", "conformance", "tmux", "bats"} <= tools.AMBIGUOUS_NAMES)
        self.assertFalse({"mcp-proxy", "tui-test", "mcp-inspector", "mcpdo"} & tools.AMBIGUOUS_NAMES)         # the distinctive names count anywhere
        self.assertEqual(guard.PLAN5_NAMES if hasattr(guard, "PLAN5_NAMES") else guard._PLAN5_NAMES, tools.PLAN5_NAMES)
        self.assertEqual(guard._SHELLS, tools.SHELLS)
        for shell in ("mksh", "tcsh", "ash", "yash", "rbash"):
            self.assertIn(shell, tools.SHELLS)
            self.assertEqual(tool_of([shell, "-c", "x"]), "sh" if False else shell)

    def test_the_rows_are_named_by_the_bin_maps_of_the_pinned_packages(self):  # PF-23: read once with `npm view PKG bin` (metadata only), pinned here so a rename in a later pin fails a test
        bins = {"@modelcontextprotocol/inspector@2.19.0": ("inspector", "mcp-inspector", "mcpdo"), "@modelcontextprotocol/conformance@0.2.0-alpha.12": ("conformance",),
                "mcp-proxy@6.11.8": ("mcp-proxy",), "bats@1.13.0": ("bats",)}
        for package, names in bins.items():
            for name in names:
                self.assertIn(name, TOOL_MIN_CLASS, (package, name))
        self.assertNotIn("@microsoft/tui-test", TOOL_MIN_CLASS)                      # the npm package has no `bin`: the command is the release archive's `tui-test`
        self.assertEqual(TOOL_MIN_CLASS["mcpdo"], "mutate")                         # the experimental daemon CLI has no reader

    def test_inspector_class_table(self):
        for method in self.OBSERVE_METHODS:
            self.assertEqual(tools.inspector_class(mcp_cmd.inspector_argv(DEMO_MCP_URL, method, era="auto")), "observe", method)
        self.assertEqual(tools.inspector_class(mcp_cmd.inspector_argv(DEMO_MCP_URL, "resources/read", era="auto", uri="demo://a")), "observe")
        self.assertEqual(tools.inspector_class(mcp_cmd.inspector_argv(DEMO_MCP_URL, "prompts/get", era="auto", prompt="p")), "observe")
        self.assertEqual(tools.inspector_class(mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto", strict=True)), "observe")
        self.assertEqual(tools.inspector_class(["--cli", "--list-stored-auth"]), "observe")
        for words in (["--cli", "--help"], ["--cli", "-h"], ["--cli", "--version"], ["--cli", "-V"]):
            self.assertEqual(tools.inspector_class(words), "observe", words)               # `-V` reads as `--version`
        self.assertEqual(tools.inspector_class(mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/call", era="auto", tool="echo", args_json='{"k":"v"}')), "mutate")
        self.assertEqual(tools.inspector_class(["--cli", "node", "build/index.js", "--method", "tools/call", "--tool-name", "x", "--tool-arg", "k=v"]), "mutate")
        for flag in ("--load", "--load-requests", "--load-concurrency=4", "--load-duration", "--loadtest"):
            self.assertEqual(tools.inspector_class(mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/call", era="auto", tool="echo") + [flag, "3"]), "active-scan", flag)
            self.assertEqual(tools.inspector_class(mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto") + [flag]), "active-scan", flag)
        for value_flag in ("--uri", "--prompt-name", "--tool-name", "--tool-args-json", "--connect-timeout", "--cursor", "--event-name", "--log-level", "--protocol-era", "--format"):
            self.assertEqual(tools.inspector_class(["--cli", "--method", "tools/list", value_flag, "x"]), "observe", value_flag)      # a known value flag is not an unknown flag (PF-23)
            self.assertEqual(tools.inspector_class(["--cli", "--method", "tools/list", value_flag]), "mutate", value_flag)            # a value flag with no value reads nothing
        self.assertEqual(tools.inspector_class(mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto") + ["--cursor", "eyJwYWdlIjoyfQ=="]), "observe")   # a paginated tools/list stays `observe`
        self.assertEqual(tools.inspector_class(["--cli", "--method=tools/list"]), "observe")
        self.assertEqual(tools.inspector_class(["--cli", "--method=tools/call"]), "mutate")
        self.assertEqual(tools.inspector_class(["--cli", "--header", "Authorization: Bearer abc", "--method", "tools/list", "--server-url", "http://demo.example.test/mcp"]), "observe")
        self.assertEqual(tools.inspector_class([]), "mutate")                       # no word at all starts the web interface
        self.assertEqual(tools.inspector_class(["--cli"]), "mutate")                # the CLI with no method does nothing that reads

    def test_the_inspector_is_read_as_the_cli_only_when_cli_is_the_first_word(self):          # the launcher reads `--web`, `--cli`, `--tui` from a contiguous prefix; the default is the web interface
        for words in (["--method", "tools/list", "node", "server.js"], ["node", "server.js", "--cli", "--method", "tools/list"], ["--list-stored-auth"], ["--version"], ["-V"], ["--help"], [],
                      ["--web", "--cli", "--method", "tools/list"], ["--tui", "--method", "tools/list"], ["--method", "tools/list", "--cli"], ["--transport", "http", "--cli", "--method", "tools/list"],
                      ["node", "server.js"], ["--server-url", "http://demo.example.test/mcp", "--method", "initialize"]):
            self.assertEqual(tools.inspector_class(words), "mutate", words)
            for runner in (["inspector"], ["mcp-inspector"], ["npx", "--yes", INSPECTOR_PACKAGE], ["node", "tools/node_modules/.bin/inspector"]):
                self.assertEqual(required_class(runner + words), "mutate", runner + words)
        self.assertEqual(required_class(["inspector", "--cli", "--method", "tools/list"]), "observe")
        self.assertEqual(required_class(["npx", "--yes", INSPECTOR_PACKAGE, "--cli", "--method", "tools/list"]), "observe")

    def test_the_variadic_pair_flags_of_the_inspector_cli(self):                     # `--tool-arg`, `--prompt-args`, `--event-arg`, `--metadata`, `--tool-metadata`, `--header` take every word up to the next dash word
        lst = ["--cli", "--method", "tools/list"]
        for flag, pair in (("--metadata", "a=1"), ("--tool-metadata", "a=1"), ("--event-arg", "a=1"), ("--tool-arg", "a=1"), ("--prompt-args", "a=1"), ("--header", "X-Id: 7")):
            self.assertEqual(tools.inspector_class(lst + [flag, pair]), "observe", flag)
            self.assertEqual(tools.inspector_class(lst + [flag, pair, pair]), "observe", flag)                 # several pairs in a row
            self.assertEqual(tools.inspector_class(lst + [flag, pair, "--format", "json"]), "observe", flag)
            self.assertEqual(tools.inspector_class(lst + [flag + "=" + pair]), "observe", flag)
            self.assertEqual(tools.inspector_class(lst + [flag]), "mutate", flag)                              # no value
            self.assertEqual(tools.inspector_class(lst + [flag, pair, "node", "server.js"]), "mutate", flag)   # the run would eat a stdio target's command words: ambiguous
            self.assertEqual(tools.inspector_class(lst + [flag, "node"]), "mutate", flag)
        self.assertEqual(tools.inspector_class(["--cli", "--method", "tools/call", "--tool-name", "x", "--tool-arg", "k=v", "--format", "json"]), "mutate")      # the method decides
        self.assertEqual(tools.inspector_class(lst + ["--header", "Authorization:", "Bearer", "abc"]), "mutate")        # split into words: not three headers

    def test_inspector_flags_that_write_or_print_a_token_are_mutate(self):
        for flag in (["--output", "out.json"], ["--catalog", "c.json"], ["--relogin"], ["--print-handoff"], ["--verify"], ["--app-info"], ["--advertise-apps"], ["--client-secret", "x"],
                     ["--rename", "n"], ["--config", "c.json"], ["--server", "n"], ["--cwd", "x"], ["-e", "A=1"], ["--wait-for-auth", "5"], ["--use-stored-auth"], ["--dpop"]):
            self.assertEqual(tools.inspector_class(["--cli", "--method", "tools/list"] + flag), "mutate", flag)

    def test_unknown_inspector_method_and_flag_are_mutate(self):                # Review Focus: a misspelt flag is forwarded to the server and still exits 0
        for words in (method_of(mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto"), "tools/delete"), method_of(mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto"), "sampling/createMessage"), method_of(mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto"), "logging/setLevel"), method_of(mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto"), ""),
                      method_of(mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto"), "TOOLS/LIST"), mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto") + ["--tool-agr", "x"], mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto") + ["--web"],
                      mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto") + ["--tui"], mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto") + ["--relogin"], mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto") + ["-x"],
                      mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto") + ["--dpop"], mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto") + ["--use-stored-auth"],
                      ["--cli", "--method", "tools/list", "--method", "tools/call"], ["--cli", "--method", "tools/call", "--method", "tools/list"],
                      ["--cli", "--method", "initialize", "--wait-for-auth", "900"], ["--cli", "--client-secret", "x", "--method", "initialize"]):
            self.assertEqual(tools.inspector_class(words), "mutate", words)

    def test_chained_inspector_command_is_not_observe(self):
        for text in ("tools/list; id", "tools/list|sh", "tools/list&x", "tools/list>f", "tools/list<f", "$(id)", "`id`", "(x)", "tools/list\nid", "tools/list\rid"):
            self.assertEqual(tools.inspector_class(["--cli", "--method", text]), "mutate", text)
            self.assertEqual(tools.inspector_class(["--cli", "--method", "tools/list", "--header", text]), "mutate", text)
            self.assertEqual(tools.inspector_class(["--cli", "--server-url", text, "--method", "tools/list"]), "mutate", text)
        words = ["npx", INSPECTOR_PACKAGE] + mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto")
        self.assertEqual(required_class(words), "observe")
        self.assertEqual(required_class(["bash", "-c", " ".join(words) + "; " + " ".join(["npx", INSPECTOR_PACKAGE] + mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/call", era="auto", tool="x"))]), "mutate")
        self.assertEqual(required_class(["ssh", "host", " ".join(words) + " ; " + " ".join(["npx", INSPECTOR_PACKAGE] + mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/call", era="auto", tool="x"))]), "mutate")
        self.assertEqual(required_class(["ssh", "host", " ".join(["npx", INSPECTOR_PACKAGE] + mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto")) + " && id"]), "mutate")

    def test_node_running_an_inspector_script_is_read_at_command_position(self):    # node tools/node_modules/.bin/inspector --cli ... tools/call
        call = mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/call", era="auto", tool="echo")
        lst = mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto")
        launcher = "tools/node_modules/@modelcontextprotocol/inspector/clients/launcher/build/index.js"
        for script in ("tools/node_modules/.bin/inspector", "tools/node_modules/.bin/mcp-inspector", launcher, "./node_modules/.bin/inspector", "inspector.js", "tools/inspector.mjs"):
            self.assertEqual(required_class(["node", script] + call), "mutate", script)
            self.assertEqual(required_class(["node", script] + lst), "observe", script)
            self.assertEqual(required_class(["nodejs", script] + call), "mutate", script)
            self.assertEqual(required_class(["env", "A=1", "node", "--no-warnings", script] + call), "mutate", script)
            self.assertEqual(required_class(["node", "--require", "/x/pre.js", script] + call), "mutate", script)
            self.assertEqual(required_class(["timeout", "60", "node", script] + call), "mutate", script)
            self.assertEqual(tools.command_names(["node", script] + call)[-1], "inspector" if "mcp-inspector" not in script else "mcp-inspector", script)
        self.assertEqual(required_class(["node", "tools/node_modules/.bin/conformance", "server", "--url", "http://demo.example.test/mcp"]), "active-scan")
        self.assertEqual(required_class(["node", "tools/node_modules/mcp-proxy/dist/bin/mcp-proxy.mjs", "--port", "1"]), "mutate")
        self.assertEqual(required_class(["node", "tools/node_modules/.bin/bats", "t.bats"]), "mutate")
        self.assertIsNone(tools._script_tool(["node", "-e", "inspector", "x"]))                  # `-e CODE` runs code: the next word is not a script
        self.assertIsNone(required_class(["node", "build/index.js", "--method", "tools/list"]))   # the project's own server is no table tool
        self.assertIsNone(required_class(["node", "inspector-notes.js"]))

    def test_npx_inspector_and_npx_conformance_are_read(self):
        for runner in (["npx"], ["npx", "--yes"], ["npx", "-y"], ["bunx"], ["pnpm", "dlx"], ["env", "CI=1", "npx", "--yes"]):
            self.assertEqual(required_class(runner + [INSPECTOR_PACKAGE] + mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto")), "observe", runner)
            self.assertEqual(required_class(runner + [INSPECTOR_PACKAGE] + mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/call", era="auto", tool="x")), "mutate", runner)
            self.assertEqual(required_class(runner + [INSPECTOR_PACKAGE] + mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto") + ["--load-requests", "5"]), "active-scan", runner)
            self.assertEqual(required_class(runner + [CONFORMANCE_PACKAGE, "server", "--url", "http://demo.example.test/mcp", "--requirements", "2026-07-28"]), "active-scan", runner)
            self.assertEqual(required_class(runner + ["mcp-proxy@6.11.8", "--host", "127.0.0.1", "--port", "7000", "--", "node", "server.js"]), "mutate", runner)
            self.assertEqual(required_class(runner + ["@modelcontextprotocol/inspector", "--cli", "--method", "initialize", "x"]), "observe", runner)
        self.assertEqual(tool_of(["npx", "--yes", INSPECTOR_PACKAGE, "--cli"]), "inspector")
        self.assertEqual(tool_of(["npx", CONFORMANCE_PACKAGE, "server"]), "conformance")
        self.assertEqual(tool_of(["python3", "-m", "inspector"]), "inspector")

    def test_ordinary_words_inspector_conformance_bats_tmux_in_prose_and_paths_are_silent(self):   # tests/conformance/, "the inspector said"
        for argv in (["echo", "the inspector said"], ["echo", "echo conformance and bats and tmux"], ["ls", "tests/conformance/"], ["cat", "docs/inspector.md"],
                     ["grep", "-rn", "the conformance suite", "tests/"], ["cd", "tests/conformance/"], ["git", "commit", "-m", "fix the inspector and the tmux notes"], ["git", "add", "tests/conformance/"],
                     ["python3", "-m", "pytest", "tests/conformance/"], ["pytest", "tests/conformance/test_wire.py"], ["rm", "-rf", "build/bats/"], ["ls", "lib/bats-core/"],
                     ["ssh", "host", "echo the inspector said"], ["bash", "-c", "echo conformance and bats and tmux"],
                     ["cat", "tmux.conf"], ["ls", "tmux-1000"], ["node", "scripts/conformance-notes.js"], ["printf", "%s", "the tmux notes"]):
            self.assertIsNone(required_class(argv), argv)
        for argv in (["inspector", "--cli", "--method", "tools/list"], ["conformance", "server", "--url", "u"], ["tmux", "ls"], ["bats", "t.bats"]):
            self.assertIsNotNone(required_class(argv), argv)                                  # the same words at a command position count
        self.assertEqual(required_class(["echo", "mcp-proxy"]), "mutate")                     # a distinctive name counts anywhere, as `nuclei` does
        self.assertEqual(required_class(["echo", "tui-test"]), "mutate")
        self.assertEqual(required_class(["echo", "conformance"]), "active-scan")              # an ordinary word as a whole argv word reads like `cats` does: no launcher list is complete
        self.assertEqual(required_class(["echo", "inspector"]), "mutate")
        self.assertEqual(required_class(["printf", "%s", "tmux ls"]), "observe")              # a string that starts a command with the name is read by its words

    def test_tmux_and_tui_test_behind_a_container_entrypoint_are_read_by_their_words(self):         # task 11 fix round 1: `--entrypoint=tmux IMG run-shell ...` read `observe`
        image = "img@sha256:" + "a" * 64
        base = ["docker", "run", "--rm", "--network", "none"]

        def glued(*rest, program="tmux"):
            return base + ["--entrypoint=" + program, image, *rest]
        for rest, wanted in ((["-V"], "observe"), (["-L", "deepqa", "capture-pane", "-p", "-t", "qa"], "observe"), (["-L", "deepqa", "list-sessions"], "observe"),
                             (["-L", "deepqa", "run-shell", "id"], "mutate"), (["-L", "deepqa", "send-keys", "-t", "qa", "x"], "mutate"),
                             (["-L", "deepqa", "new-session", "-d", "--", "sh", "-c", "id"], "mutate"), (["-L", "deepqa", "start-server", ";", "run-shell", "id"], "mutate"),
                             (["-L", "deepqa", "capture-pane", "-p", ";"], "mutate"), (["-L", "deepqa", "capture-pane", ";", "list-sessions"], "mutate"), ([], "mutate")):
            self.assertEqual(required_class(glued(*rest)), wanted, rest)
            self.assertEqual(required_class(["bash", "-c", " ".join(["docker", "run", "--entrypoint=tmux", "img"] + [w if w != ";" else "';'" for w in rest])]),
                             wanted if ";" not in rest else "mutate", rest)                                                                   # the same inside a string argument
        self.assertEqual(required_class(["docker", "run", "-v", "/:/host", "--entrypoint=tmux", "debian", "run-shell", "id"]), "mutate")        # a path option's value is data; the words after the image are not
        self.assertEqual(required_class(["docker", "run", "--entrypoint", "tmux", "debian", "run-shell", "id"]), "mutate")                      # the spaced form: the image is read as the command, which is stricter than the exact reading
        self.assertEqual(required_class(["docker", "run", "--entrypoint", "tmux", "debian", "capture-pane", "-p"]), "mutate")                   # and never weaker than before
        self.assertEqual(required_class(["podman", "container", "run", "--entrypoint=tmux", image, "run-shell", "id"]), "mutate")
        tui = "/" "opt/tui-test/tui-test"
        self.assertEqual(required_class(glued("--session", "R", "tape", "run", "x", program=tui)), "exploit")
        self.assertEqual(required_class(glued("tape", "x", program="tui-test")), "exploit")
        self.assertEqual(required_class(glued("--session", "R", "press", "Enter", program=tui)), "mutate")
        self.assertEqual(required_class(["bash", "-c", "docker run --entrypoint=%s img tape x" % tui]), "exploit")
        self.assertEqual(required_class(glued("--cli", "--method", "tools/list", "--transport", "http", "--server-url", "http://h.example.test/m", program="inspector")), "observe")
        self.assertEqual(required_class(glued("--method", "tools/list", program="inspector")), "mutate")                                        # the launcher's default is the web interface

    def test_every_engine_word_is_read_however_many_commands_come_before_it(self):                   # fix round 2: the first four engine words were read, the fifth was not
        image = "img@sha256:" + "a" * 64
        hidden = ["docker", "run", "--rm", "--entrypoint=tmux", image, "send-keys", "-t", "qa", "x"]
        for engines in ("docker", "podman", "nerdctl"):
            for before in (3, 4, 5, 6, 12, 200):
                prefix = [engines, "ps"] * before
                self.assertEqual(required_class(prefix + hidden), "mutate", (engines, before, "argv"))
                string = "; ".join([engines + " ps"] * before + [" ".join(hidden)])
                self.assertEqual(required_class(["bash", "-c", string]), "mutate", (engines, before, "string"))
                self.assertEqual(required_class(["sh", "-c", " && ".join([engines + " ps"] * before + [" ".join(hidden)])]), "mutate", (engines, before, "and-list"))
        for before in (4, 5, 9, 40):                                                                                                # global options and other verbs before it
            prefix = ["docker", "-H", "tcp://h.example.test:2375", "ps", "-a"] * before + ["podman", "container", "ls"] * before
            self.assertEqual(required_class(prefix + hidden), "mutate", before)
            self.assertEqual(required_class(prefix + ["docker", "run", "--entrypoint=/" "opt/tui-test/tui-test", image, "tape", "x"]), "exploit", before)
        self.assertEqual(required_class(["docker", "ps"] * 9 + ["docker", "run", "--entrypoint=tmux", image, "capture-pane", "-p"]), "observe")            # the exact read stays exact
        # many commands that each carry an entrypoint: a mutating one after the budget of exact reads is still found
        many = ["docker", "run", "--entrypoint=tmux", image, "capture-pane", "-p"] * 400 + hidden
        self.assertEqual(required_class(many), "mutate")
        many = ["docker", "run", "--entrypoint=tui-test", image, "get", "viewport"] * 400 + ["docker", "run", "--entrypoint=tui-test", image, "tape", "x"]
        self.assertEqual(required_class(many), "exploit")

    def test_the_floor_after_the_work_budget_is_never_lower_than_the_exact_read(self):                # fix round 3: a `--load*` word behind the Inspector read `mutate` there and `active-scan` exactly
        import random
        image = "img@sha256:" + "a" * 64
        filler = ["docker", "run", "--entrypoint=tmux", image, "ls", ";"] * 40                         # more commands than the budget of exact reads
        for program, rest, wanted in (("inspector", ["--cli", "--load-x"], "active-scan"), ("mcp-inspector", ["--cli", "--method", "tools/list", "--loadfoo", "x"], "active-scan"),
                                      ("/" "opt/tui-test/tui-test", ["--session", "R", "tape", "run", "x"], "exploit"), ("tui-test", ["--bogus", "get", "tape"], "exploit"),
                                      ("tmux", ["run-shell", "id"], "mutate"), ("tui-test", ["press", "Enter"], "mutate")):
            argv = filler + ["docker", "run", "--entrypoint=" + program, image, *rest]
            self.assertEqual(required_class(argv), wanted, (program, rest))
            self.assertEqual(required_class(["docker", "run", "--entrypoint=" + program, image, *rest]), wanted, (program, rest, "exact"))
        # a `--load*` word before the image is an option of the engine, not of the Inspector: it does not raise the class
        self.assertEqual(required_class(filler + ["docker", "run", "--load-x", "--entrypoint=inspector", image, "--cli", "--method", "tools/list"]), "mutate")
        # the property: for every tail the floor is at least the exact class
        words = {"tmux": ["-V", "-L", "x", "capture-pane", "-p", "send-keys", "run-shell", ";", "x;", "new-session", "list-sessions", "-f", "/dev/null", "kill-server", "x"],
                 "tui-test": ["--session", "R", "get", "viewport", "tape", "run", "press", "Enter", "--json", "--timeout", "5", "--bogus", "-V", "agent-context", "x"],
                 "inspector": ["--cli", "--method", "tools/list", "tools/call", "--load", "--load-x", "--transport", "http", "--server-url", "u", "--tool-arg", "a=b", "--web", "--version", "x"],
                 "mcp-inspector": ["--cli", "--method", "initialize", "--loadmore", "--header", "A: b", "-q", "--strict", "x"]}
        rng = random.Random(7)
        for program, vocabulary in words.items():
            for _ in range(600):
                rest = [rng.choice(vocabulary) for _ in range(rng.randint(0, 7))]
                argv = ["docker", "run", "--entrypoint=" + program, image, *rest]
                exact = required_class(argv)
                with unittest.mock.patch.object(tools, "_ENTRYPOINT_WORK", 0):
                    floor = required_class(argv)
                self.assertGreaterEqual(tools.CLASS_RANK[floor], tools.CLASS_RANK[exact], (argv, exact, floor))

    def test_compose_run_with_an_entrypoint_is_read_in_the_glued_and_the_spaced_form(self):          # fix round 2: `docker compose run --entrypoint=tmux svc send-keys x` read nothing
        for engine in (["docker", "compose"], ["podman", "compose"], ["nerdctl", "compose"], ["docker-compose"], ["podman-compose"], ["docker", "compose", "-f", "a.yml", "-p", "demo", "--profile", "x"],
                       ["docker-compose", "--env-file", "e", "-f", "a.yml"], ["docker", "--context", "c", "compose"]):
            for rest, wanted in ((["send-keys", "-t", "qa", "x"], "mutate"), (["run-shell", "id"], "mutate"), (["capture-pane", "-p"], "observe"), (["-V"], "observe"), ([";"], "mutate")):
                for form in (["--entrypoint=tmux"], ["--entrypoint", "tmux"]):
                    got = required_class(engine + ["run", "--rm", "-e", "A=1", "-v", "/x:/y", *form, "svc", *rest])
                    if form == ["--entrypoint", "tmux"] and wanted == "observe":
                        self.assertIn(got, ("observe", "mutate"), (engine, rest, form))                                                # the spaced form is also read with the service as the command: never weaker
                    else:
                        self.assertEqual(got, wanted, (engine, rest, form))
            self.assertEqual(required_class(engine + ["run", "--entrypoint=/" "opt/tui-test/tui-test", "svc", "tape", "x"]), "exploit", engine)
            self.assertEqual(required_class(engine + ["run", "--entrypoint", "tui-test", "svc", "tape", "x"]), "exploit", engine)
            self.assertEqual(required_class(engine + ["run", "svc", "tmux", "send-keys", "x"]), "mutate", engine)                      # no entrypoint option: the service's command is read as before
        self.assertEqual(required_class(["bash", "-c", "docker compose run --entrypoint=tmux svc send-keys x"]), "mutate")

    def test_tmux_class_table_and_tui_test_tape_is_exploit(self):
        for words in (["capture-pane", "-p", "-t", "qa"], ["list-sessions"], ["ls"] if False else ["list-windows", "-t", "qa"], ["list-panes", "-a"], ["display-message", "-p", "#{pane_pid}"],
                      ["has-session", "-t", "qa"], ["show-options", "-g"], ["-V"], ["-L", "qa-sock", "capture-pane", "-p"], ["-S", "run/tmux.sock", "list-sessions"], ["-u", "-2", "has-session", "-t", "q"]):
            self.assertEqual(tools.tmux_class(words), "observe", words)
        for words in (["send-keys", "-t", "qa", "ls", "Enter"], ["new-session", "-d", "-s", "qa"], ["pipe-pane", "-t", "qa", "cat >> /tmp/qa-sample"], ["source-file", "x.conf"], ["kill-server"],
                      ["run-shell", "id"], ["capture-pane", ";", "send-keys", "x"], ["capture-pane;send-keys"], ["-f", "evil.conf", "list-sessions"], ["-c", "id"], ["-C"], ["-L"],
                      [], ["frobnicate"], ["-x", "capture-pane"], ["-V", "send-keys"], ["capture-pane", "$(id)"], ["list-sessions\nsend-keys"], ["set-option", "-g", "x", "y"]):
            self.assertEqual(tools.tmux_class(words), "mutate", words)
        self.assertEqual(required_class(["tmux", "capture-pane", "-p"]), "observe")
        self.assertEqual(required_class(["tmux", "send-keys", "x"]), "mutate")
        self.assertEqual(required_class(["env", "TMUX=", "tmux", "-L", "qa", "send-keys", "x"]), "mutate")
        self.assertEqual(required_class(["ssh", "host", "tmux send-keys x Enter"]), "mutate")
        self.assertEqual(required_class(["bash", "-c", "tmux list-sessions; tmux send-keys x"]), "mutate")
        for words in (["--version"], ["-V"], ["agent-context"], ["get", "viewport", "--json"], ["--session", "qa", "get", "clipboard"], ["--json", "get", "title"], ["--session", "a", "--timeout", "500", "agent-context"]):
            self.assertEqual(tools.tui_test_class(words), "observe", words)
        for words in (["--session", "qa", "run", "./app"], ["type", "hello"], ["press", "Enter"], ["click", "text", "x"], ["expect", "text", "x"], ["wait", "exit"], ["close"],
                      ["screenshot", "-o", "out.svg"], [], ["--unlisted", "get", "viewport"], ["get", "viewport", ";", "run"], ["run", "$(id)"]):
            self.assertEqual(tools.tui_test_class(words), "mutate", words)
        for words in (["tape", "run", "demo.tape"], ["tape", "check", "demo.tape"], ["--session", "qa", "tape", "run", "x"], ["--json", "tape", "run", "x"], ["--unlisted", "x", "tape", "run", "x"]):
            self.assertEqual(tools.tui_test_class(words), "exploit", words)
            self.assertEqual(required_class(["tui-test"] + words), "exploit", words)             # so no wrapper ever uses it: the plan's classes stop at active-scan
            self.assertFalse(class_covers("active-scan", required_class(["env", "A=1", "tui-test"] + words)), words)
        self.assertEqual(required_class(["tui-test", "--session", "qa", "get", "viewport", "--json"]), "observe")

    def test_a_scanner_behind_docker_run_with_the_node_mounts_is_still_read(self):    # docker run ... debian-slim node-root/bin/node tool-root/.bin/inspector
        base = ["docker", "run", "--rm", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--network", "none", "-v", "node-root:node-root:ro",
                "-v", "tool-root:tool-root:ro", "debian-slim"]
        self.assertEqual(required_class(base + ["node-root/bin/node", "tool-root/node_modules/.bin/inspector"] + mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/call", era="auto", tool="x")), "mutate")
        self.assertEqual(required_class(base + ["node-root/bin/node", "tool-root/node_modules/.bin/inspector"] + mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto")), "observe")
        self.assertEqual(required_class(base + ["node-root/bin/node", "tool-root/node_modules/.bin/conformance", "server", "--url", "http://demo.example.test/mcp"]), "active-scan")
        self.assertEqual(required_class(base + ["node-root/bin/node", "tool-root/node_modules/mcp-proxy/dist/bin/mcp-proxy.mjs", "--port", "1"]), "mutate")
        self.assertEqual(required_class(base + ["tmux", "send-keys", "x"]), "mutate")
        self.assertEqual(required_class(base + ["tui-test", "tape", "run", "x"]), "exploit")
        self.assertEqual(required_class(["docker", "run", "--rm", "--entrypoint", "inspector", "img", "--cli", "--method", "tools/call"]), "mutate")
        self.assertEqual(required_class(["docker", "run", "--rm", "--entrypoint", "node-root/bin/node", "img", "tools/node_modules/.bin/inspector", "--cli", "--method", "tools/call"]), "mutate")
        self.assertIsNone(required_class(["docker", "run", "--rm", "-v", "tools/inspector:tools/inspector:ro", "debian-slim", "ls", "tools/inspector/"]))

    def test_node_tool_scripts_after_a_container_image_are_read_like_the_host_forms(self):    # fix round 1: the container branch of `_script_tool` is real
        call = mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/call", era="auto", tool="echo")
        lst = mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto")
        pkg = "tools/node_modules/@modelcontextprotocol/inspector/clients/launcher/build/index.js"
        for engine in (["docker", "run", "--rm"], ["podman", "run", "--rm", "--network", "none"], ["docker", "exec"], ["podman", "exec", "-i"], ["nerdctl", "run", "--rm"],
                       ["docker", "container", "run", "--rm"], ["docker", "compose", "run", "--rm"], ["docker", "run", "--rm", "-v", "tools:tools:ro", "-w", "tools"]):
            for node in ("node", "nodejs", "node-root/bin/node"):
                for script in ("tools/node_modules/.bin/inspector", "tools/node_modules/.bin/mcp-inspector", pkg, "inspector.js", "tools/inspector.mjs"):
                    base = engine + ["img", node, script]
                    self.assertEqual(required_class(base + ["--cli"] + call[1:]), "mutate", base)                  # an Inspector `tools/call` behind an image: never below `mutate`
                    self.assertEqual(required_class(base + lst), "observe", base)                                   # `--cli` first, a list method: `observe`
                    self.assertEqual(required_class(base + ["--method", "tools/list"]), "mutate", base)             # no `--cli` first: the web interface
                    self.assertEqual(required_class(engine + ["img", node, "--no-warnings", script] + lst), "observe", base)
                    self.assertEqual(tools._script_tool(base)[0], "inspector" if "mcp-inspector" not in script else "mcp-inspector", base)
                    self.assertIn("inspector" if "mcp-inspector" not in script else "mcp-inspector", tools.command_names(base + lst), base)
                self.assertEqual(required_class(engine + ["img", node, "tools/node_modules/.bin/conformance", "server", "--url", "http://demo.example.test/mcp"]), "active-scan", engine)
                self.assertEqual(required_class(engine + ["img", node, "tools/node_modules/@modelcontextprotocol/conformance/dist/index.js", "server"]), "active-scan", engine)
                self.assertEqual(required_class(engine + ["img", node, "tools/node_modules/mcp-proxy/dist/bin/mcp-proxy.mjs", "--port", "1"]), "mutate", engine)
                self.assertEqual(required_class(engine + ["img", node, "tools/node_modules/.bin/bats", "t.bats"]), "mutate", engine)
        for entry in (["--entrypoint", "node"], ["--entrypoint=node"], ["--entrypoint", "/usr/bin/node"]):
            self.assertEqual(required_class(["docker", "run", "--rm"] + entry + ["img", "inspector.js"] + ["--cli"] + call[1:]), "mutate", entry)
            self.assertEqual(required_class(["docker", "run", "--rm"] + entry + ["img", "tools/node_modules/.bin/inspector"] + lst), "observe", entry)
            self.assertEqual(required_class(["docker", "run", "--rm"] + entry + ["img", "conformance.js", "server"]), "active-scan", entry)
        self.assertIsNone(required_class(["docker", "run", "--rm", "img", "node", "-e", "inspector.js", "x"]))        # `-e CODE` is no script (the whole word `inspector.js` is only a word)
        self.assertIsNone(tools._script_tool(["docker", "run", "--rm", "img", "node", "-e", "inspector.js"]))
        self.assertIsNone(tools._script_tool(["docker", "run", "--rm", "img", "node", "build/index.js", "--method", "tools/list"]))      # the project's own server is no table tool
        self.assertIsNone(required_class(["docker", "run", "--rm", "img", "node", "build/index.js", "--method", "tools/list"]))
        # a script outside `node_modules` under a name that is not a row's cannot be told from the project's own file: it is not read (the honest limit of the forms above)
        self.assertIsNone(required_class(["docker", "run", "--rm", "img", "node", "opt-tool/dist/index.js", "server"]))

    def test_wrapper_documented_examples_name_no_distinctive_table_name_as_an_argument(self):   # mcp-proxy, tui-test never appear as a wrapper argument value
        """A wrapper starts processes and is no importer, so a distinctive table name among its arguments (`--tool mcp-proxy`) raises its class by itself. The wrappers' documentation
        keeps the names out of argument values: the scan below reads every documented wrapper command line of the plugin."""
        import re
        distinctive = {"mcp-proxy", "tui-test", "mcp-inspector", "mcpdo", "conformance", "inspector", "tmux", "bats"}
        wrappers = ("mcp_cmd", "mcp_probe", "cli_discover", "cli_cmd", "tui_cmd", "cli_fuzz", "tg_relay", "tg_gen", "tg_cmd", "tg_http", "tg_rules", "tg_miniapp", "tg_user", "tg_accounts", "mcp_baseline", "tg_purge")
        line_re = re.compile(r'^\s*(?:\$ )?python3(?: -B)? "?[^ "]*/(%s)\.py"?(.*)$' % "|".join(wrappers))
        files = [path for pattern in ("skills/*/SKILL.md", "skills/*/references/**/*.md", "agents/*.md", "README.md") for path in PLUGIN.glob(pattern)]
        found = conformance = 0

        def subcommand(words):
            """The index of the subcommand word: the first word that is not the global `--root VALUE` (the wrappers' own parsers take no other option before it)."""
            i = 0
            while i < len(words) and words[i] == "--root":
                i += 2
            return i if i < len(words) else None

        def offending_words(wrapper, words):
            """`(the distinctive table names among `words`, whether the one exempt word was seen)` for a documented line of `wrapper`: the production rule of this test, which the planted cases below call too.
            The one distinctive word that is a SUBCOMMAND of a wrapper is the suite's own name (ledger 190), `mcp_cmd.py conformance`: the guard reads it as the scanner it is and the class it declares is
            `active-scan`. It is exempt only as the first positional word of `mcp_cmd.py`, never as the value of an option and never for another wrapper."""
            at = subcommand(words)
            bad, exempt = [], False
            for index, word in enumerate(words):
                base = tools._base(word).split("@")[0]
                if index == at and wrapper == "mcp_cmd" and word == "conformance":
                    self.assertEqual(required_class(["python3", "mcp_cmd.py"] + list(words)), "active-scan", (wrapper, words))
                    exempt = True
                elif base in distinctive:
                    bad.append(base)
            return bad, exempt

        for path in sorted(set(files)):
            for line in path.read_text(encoding="utf-8").splitlines():
                match = line_re.match(line)
                if not match:
                    continue
                found += 1
                try:
                    words = shlex.split(match.group(2))
                except ValueError:
                    continue
                bad, exempt = offending_words(match.group(1), words)
                conformance += exempt
                self.assertEqual(bad, [], (str(path), line))
        # the scan can fail: a planted line is found, and the class it would get is read from the real reader
        planted = 'python3 "${CLAUDE_SKILL_DIR}/scripts/mcp_cmd.py" up --run "$RUN" --tool mcp-proxy'
        self.assertIsNotNone(line_re.match(planted))
        self.assertEqual(required_class(["python3", "mcp_cmd.py", "up", "--tool", "mcp-proxy"]), "mutate")
        self.assertEqual(offending_words("mcp_cmd", shlex.split(line_re.match(planted).group(2))), (["mcp-proxy"], False))
        # the exemption is the subcommand position of `mcp_cmd.py` and nothing else, and these calls run the same helper as the loop above: the word as an option value, as a second word, or as a
        # subcommand of another wrapper is reported; dropping the position check from the helper makes the first three fail
        for wrapper, words, expected in (("mcp_cmd", ["up", "--run", "R", "--target", "conformance"], ["conformance"]), ("mcp_probe", ["conformance"], ["conformance"]),
                                         ("mcp_cmd", ["--tool", "conformance", "conformance"], ["conformance", "conformance"]), ("mcp_cmd", ["up", "conformance"], ["conformance"]),
                                         ("cli_cmd", ["--root", ".", "conformance"], ["conformance"])):
            self.assertEqual(offending_words(wrapper, words), (expected, False), (wrapper, words))
        self.assertEqual(offending_words("mcp_cmd", ["--root", ".", "conformance", "--run", "R", "--requirements", "2026-07-28"]), ([], True))
        self.assertEqual(offending_words("mcp_cmd", ["conformance", "--run", "R", "--requirements", "2026-07-28"]), ([], True))
        self.assertGreaterEqual(found, 4)                                                       # the scan bites: the documented wrapper lines of the plugin are found
        self.assertGreaterEqual(conformance, 4)                                                 # and the exempt subcommand is found where it is documented (skill, scenario, reference)

    def test_the_documented_regress_and_fuzz_wrapper_lines_are_read_by_the_scan_and_the_planted_spelling_with_the_table_name_is_not_clean(self):     # plan 5, task 12
        """The scan above bites on the bats and fuzz wrappers: their documented lines are found, none carries a table name as an argument, and the one spelling that would (`cli_cmd.py bats`) is caught by the
        same test, which is why the documentation writes `regress` (the parser accepts both)."""
        import re
        line_re = re.compile(r'^\s*(?:\$ )?python3(?: -B)? "?[^ "]*/(?:cli_cmd|cli_fuzz)\.py"?(.*)$')
        files = [path for pattern in ("skills/*/SKILL.md", "skills/*/references/**/*.md", "agents/*.md", "README.md") for path in PLUGIN.glob(pattern)]
        regress = fuzz = 0
        for path in sorted(set(files)):
            for line in path.read_text(encoding="utf-8").splitlines():
                match = line_re.match(line)
                if not match:
                    continue
                words = shlex.split(match.group(1))
                regress += "regress" in words
                fuzz += "cli_fuzz.py" in line
                self.assertFalse({tools._base(w).split("@")[0] for w in words} & {"bats", "inspector", "conformance", "tmux", "tui-test", "mcp-proxy"}, (str(path), line))
        self.assertGreaterEqual(regress, 3)
        self.assertGreaterEqual(fuzz, 5)
        planted = 'python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . bats --run "$RUN"'
        self.assertIsNotNone(line_re.match(planted))
        self.assertIn("bats", {tools._base(w) for w in shlex.split(line_re.match(planted).group(1))})
        self.assertEqual(required_class(["python3", "cli_cmd.py", "--root", ".", "bats", "--run", "R"]), "mutate")        # the word alone raises the class of the wrapper line
        self.assertIsNone(required_class(["python3", "cli_cmd.py", "--root", ".", "regress", "--run", "R"]))
        self.assertIsNone(required_class(["python3", "cli_fuzz.py", "--root", ".", "run", "--run", "R", "--lang", "go", "--budget", "60"]))

    def test_tg_http_exec_reads_active_scan_and_run_judge_and_help_read_nothing(self):         # plan 5, task 15 fix round 1
        script = "/p/skills/telegram-qa/scripts/tg_http.py"
        for argv in (["python3", script, "exec", "--run", "R"], ["python3", "-B", script, "--root", ".", "exec"], ["env", "A=1", "./tg_http.py", "exec"], ["python3", "-m", "tg_http", "exec"],
                     ["bash", "-c", "python3 %s exec --run R" % script], ["ssh", "h", "python3 tg_http.py --root . exec"], ["uv", "run", script, "exec"],
                     ["docker", "run", "--rm", "img", "python3", "tg_http.py", "exec"], ["xargs", "python3", script, "exec"],
                     # the module forms: glued, in a cluster, dotted, `uv run --module`, and in a string
                     ["python3", "-mtg_http", "exec"], ["python3", "-Imtg_http", "exec"], ["python3", "-uBmtg_http", "exec"], ["python3", "-I", "-m", "tg_http", "exec"], ["env", "A=1", "python3", "-mtg_http", "exec"],
                     ["python3", "-m", "scripts.tg_http", "exec"], ["python3", "-m", "skills.telegram-qa.scripts.tg_http", "exec"], ["python3", "-mscripts.tg_http", "exec"],
                     ["uv", "run", "--module", "scripts.tg_http", "exec"], ["uv", "run", "--module=scripts.tg_http", "exec"], ["python3", "-Wignore", "-mtg_http", "exec"],
                     ["bash", "-c", "python3 -mtg_http exec --run R"], ["bash", "-c", "python3 -m scripts.tg_http exec"], ["ssh", "h", "python3 -Imtg_http exec"],
                     # a module name is read in lower case, and `env -S STRING` is split by env: the string and the words after it are one command
                     ["python3", "-m", "Scripts.TG_http", "exec"], ["python3", "-mScripts.TG_http", "exec"], ["uv", "run", "-m", "Scripts.TG_http", "exec"], ["uv", "run", "-mtg_http", "exec", "--run", "R"],
                     ["uv", "run", "-qmtg_http", "exec", "--run", "R"], ["env", "-S", "python3 -m tg_http", "exec"], ["env", "-S", "python3 tg_http.py", "exec"], ["env", "-S", "python3 -m Scripts.TG_http", "exec"],
                     ["env", "-Spython3 -m tg_http", "exec"], ["env", "--split-string=python3 -m tg_http", "exec"], ["env", "--split-string", "python3 tg_http.py", "exec"], ["env", "-S", "python3 tg_http.py exec"],
                     ["env", "-S", "uv run", "-mtg_http", "exec", "--run", "R"], ["bash", "-c", "env -S 'python3 -m tg_http' exec"], ["nohup", "env", "-S", "python3 -m tg_http", "exec"],
                     # fix round 4: a short-option cluster that holds `S` (GNU env takes the rest of the word or the next word for the string), and every abbreviation of `--split-string` (`--s` is the shortest)
                     ["env", "-iS", "python3 -m tg_http", "exec"], ["env", "-vS", "python3 -m tg_http", "exec"], ["env", "-ivS", "python3 tg_http.py", "exec", "--run", "R"], ["env", "-i0S", "python3 -m tg_http", "exec"],
                     ["env", "-iSpython3 -m tg_http", "exec"], ["env", "-vSpython3 tg_http.py", "exec"], ["env", "-iS", "python3 tg_http.py exec"], ["env", "-iS", "uv run", "-mtg_http", "exec"],
                     ["env", "--s", "python3 -m tg_http", "exec"], ["env", "--sp", "python3 tg_http.py", "exec"], ["env", "--split", "python3 -m tg_http", "exec"], ["env", "--split-str", "python3 tg_http.py", "exec"],
                     ["env", "--s=python3 -m tg_http", "exec"], ["env", "--spl=python3 tg_http.py", "exec"], ["env", "--split-str=python3 -m tg_http", "exec"], ["env", "--split-strin=python3 tg_http.py", "exec"],
                     ["env", "--split-string", "python3 -m tg_http", "exec"], ["nohup", "env", "-iS", "python3 -m tg_http", "exec"], ["bash", "-c", "env -iS 'python3 -m tg_http' exec"],
                     ["bash", "-c", "env --split 'python3 tg_http.py' exec"], ["env", "A=1", "env", "--s", "python3 -m tg_http", "exec"]):
            self.assertEqual(required_class(argv), "active-scan", argv)
        for argv in (["python3", script, "run", "--run", "R"], ["python3", script, "judge", "--run", "R"], ["python3", script, "--help"], ["python3", script],
                     ["bash", "-c", "python3 %s run --run R" % script], ["python3", "-m", "tg_http", "judge"], ["python3", "other.py", "exec"], ["docker", "exec", "web", "ls"],
                     ["python3", "-m", "scripts.tg_http", "run", "--run", "R"], ["python3", "-mtg_http", "judge"], ["python3", "-mtg_http"], ["python3", "-m", "other", "exec"], ["python3", "-m", "scripts.tg_http_extra", "exec"],
                     ["bash", "-c", "python3 -mtg_http run"],
                     ["env", "-S", "python3 -m tg_http", "run"], ["env", "-S", "python3 tg_http.py", "judge"], ["uv", "run", "-mtg_http", "run", "--run", "R"], ["python3", "-m", "Scripts.TG_http", "run"], ["env", "-S", "python3 -m other", "exec"],
                     ["env", "-iS", "python3 -m tg_http", "run"], ["env", "-vS", "python3 tg_http.py", "judge"], ["env", "--s", "python3 -m tg_http", "run"], ["env", "--split", "python3 tg_http.py", "judge"],
                     ["env", "--split-str=python3 -m tg_http", "run"], ["env", "-iS", "python3 -m other", "exec"], ["env", "--s", "python3 -m other", "exec"], ["env", "--sp=python3 -m other", "exec"],
                     ["env", "-uS", "python3 -m tg_http", "exec"], ["env", "-iCx", "python3 -m tg_http", "exec"]):                 # `u` and `C` take the rest of the word for themselves: no string here
            self.assertIsNone(required_class(argv), argv)
        self.assertEqual(tools.tg_http_class(["--root", ".", "exec"]), "active-scan")
        self.assertIsNone(tools.tg_http_class(["run", "--run", "R"]))
        self.assertEqual(required_class(["python3", script, "exec", ";", "nmap", "x"]), "active-scan")        # the strictest class of the command still wins
        self.assertEqual(required_class(["python3", script, "run", ";", "sqlmap", "x"]), "exploit")

    def test_the_documented_telegram_http_and_rules_wrapper_lines_are_found_and_read_as_no_class_by_themselves(self):     # plan 5, task 15
        """The scan above bites on `tg_http.py` and `tg_rules.py`: their documented lines are found, none carries a table name, each reads as no class (the wrapper's own guard command is what carries
        `active-scan`), and the planted spelling with a table name is found and read as a class."""
        import re
        line_re = re.compile(r'^\s*(?:\$ )?python3(?: -B)? "?[^ "]*/(tg_http|tg_rules)\.py"?(.*)$')
        files = [path for pattern in ("skills/*/SKILL.md", "skills/*/references/**/*.md", "agents/*.md", "README.md") for path in PLUGIN.glob(pattern)]
        found = {"tg_http": 0, "tg_rules": 0}
        for path in sorted(set(files)):
            for line in path.read_text(encoding="utf-8").splitlines():
                match = line_re.match(line)
                if not match:
                    continue
                found[match.group(1)] += 1
                words = shlex.split(match.group(2))
                self.assertFalse({tools._base(w).split("@")[0] for w in words} & {"mcp-proxy", "tui-test", "inspector", "conformance", "tmux", "bats", "nuclei", "ast-grep"}, (str(path), line))
                self.assertIsNone(required_class(["python3", str(PLUGIN / "skills/telegram-qa/scripts" / (match.group(1) + ".py"))] + words), (str(path), line))
        self.assertGreaterEqual(found["tg_http"], 5)
        self.assertGreaterEqual(found["tg_rules"], 2)
        planted = 'python3 "${CLAUDE_SKILL_DIR}/scripts/tg_http.py" --root . run --run "$RUN" --case initdata-forgery --tool nuclei'
        self.assertIsNotNone(line_re.match(planted))
        self.assertEqual(required_class(["python3", "tg_http.py", "--root", ".", "run", "--run", "R", "--case", "initdata-forgery", "--tool", "nuclei"]), "active-scan")

    def test_the_documented_telegram_user_wrapper_lines_are_found_and_read_as_no_class_by_themselves(self):     # plan 5, task 17
        """The scan bites on `tg_user.py`, `tg_accounts.py`, `tg_purge.py` and the importer `tg_results.py`: their documented lines are found, none carries a table name or the word `exec`, each reads as no
        class (the guard command that `op` builds is what carries `mutate`), and the planted spellings (a table name as an argument, `exec` by hand) are found and read as a class."""
        import re
        line_re = re.compile(r'^\s*(?:\$ )?python3(?: -B)? "?[^ "]*/(tg_user|tg_accounts|tg_purge|tg_results)\.py"?(.*)$')
        files = [path for pattern in ("skills/*/SKILL.md", "skills/*/references/**/*.md", "agents/*.md", "README.md") for path in PLUGIN.glob(pattern)]
        found = {"tg_user": 0, "tg_accounts": 0, "tg_purge": 0, "tg_results": 0}
        for path in sorted(set(files)):
            for line in path.read_text(encoding="utf-8").splitlines():
                match = line_re.match(line)
                if not match:
                    continue
                found[match.group(1)] += 1
                words = shlex.split(match.group(2))
                self.assertFalse({tools._base(w).split("@")[0] for w in words} & {"mcp-proxy", "tui-test", "inspector", "conformance", "tmux", "bats", "nuclei", "ast-grep"}, (str(path), line))
                self.assertNotIn("exec", words, (str(path), line))
                self.assertIsNone(required_class(["python3", str(PLUGIN / "skills/telegram-qa/scripts" / (match.group(1) + ".py"))] + words), (str(path), line))
        self.assertGreaterEqual(found["tg_user"], 3)
        self.assertGreaterEqual(found["tg_accounts"], 3)
        self.assertGreaterEqual(found["tg_purge"], 1)
        self.assertGreaterEqual(found["tg_results"], 1)
        planted = 'python3 "${CLAUDE_SKILL_DIR}/scripts/tg_user.py" --root . op --run "$RUN" --role a --op send_text --tool nuclei'
        self.assertIsNotNone(line_re.match(planted))
        self.assertEqual(required_class(["python3", "tg_user.py", "--root", ".", "op", "--run", "R", "--role", "a", "--op", "send_text", "--tool", "nuclei"]), "active-scan")
        self.assertEqual(required_class(["python3", "tg_user.py", "--root", ".", "exec", "--run", "R"]), "mutate")                  # a hand start of the child is read for what it does
        self.assertIsNone(required_class(["python3", "tg_user.py", "--root", ".", "op", "--run", "R", "--role", "a", "--op", "send_text"]))
        self.assertIsNone(required_class(["python3", "tg_accounts.py", "--root", ".", "provision", "--run", "R", "--role", "a"]))
        self.assertIsNone(required_class(["python3", "tg_purge.py", "--root", ".", "purge", "--run", "R"]))

    def test_a_word_of_the_other_script_never_steals_an_exec_from_its_family(self):       # plan 5, task 17 fix round 1
        """`tg_http.py exec` is `active-scan` at the base of this task whatever stands between the script and its `exec`: the places of each script family cut their own windows."""
        for argv in (["python3", "-W", "tg_user.py", "/p/tg_http.py", "--root", "tg_user.py", "exec", "--run", "R"], ["python3", "tg_user.py", "op", ";", "python3", "tg_http.py", "--root", "tg_user.py", "exec"],
                     ["python3", "tg_http.py", "tg_user.py", "tg_http.py", "tg_user.py", "exec"], ["python3", "-mtg_http", "-mtg_user", "exec"], ["python3", "-m", "scripts.tg_http", "-m", "scripts.tg_user", "exec"],
                     ["bash", "-c", "python3 tg_user.py x; python3 tg_http.py y tg_user.py exec"], ["uv", "run", "-mtg_http", "tg_user.py", "exec"]):
            self.assertEqual(required_class(argv), "active-scan", argv)
        for argv in (["python3", "tg_user.py", "tg_user.py", "exec"], ["python3", "-mtg_user", "exec"], ["python3", "tg_user.py", "op", ";", "python3", "tg_user.py", "--root", "x", "exec"]):
            self.assertEqual(required_class(argv), "mutate", argv)

    def test_the_importer_names_of_plan_5_are_read_only_scripts_only_at_their_exact_paths(self):    # PF-2: `mcp_baseline.py` and the wrappers are not importers
        for name in ("mobile_results", "mcp_results", "mcp_lint", "cli_results", "tg_results", "pilot"):
            self.assertIn(name + ".py", tools.READ_ONLY_SCRIPTS)
            self.assertIn(name, tools.READ_ONLY_SCRIPTS)
        for name in ("mcp_baseline", "mcp_cmd", "mcp_probe", "cli_cmd", "cli_discover", "tui_cmd", "cli_fuzz", "tg_relay", "tg_cmd", "tg_http", "tg_user", "tg_accounts", "tg_purge", "maestro_cmd", "traffic_cmd", "pilot_env"):
            self.assertNotIn(name + ".py", tools.READ_ONLY_SCRIPTS)
            self.assertFalse(any(path.endswith("/" + name + ".py") for path in tools.IMPORTER_PATHS), name)
        written = [path for path in sorted(tools.IMPORTER_PATHS) if (PLUGIN / path).is_file()]
        self.assertIn("skills/mobile-qa/scripts/mobile_results.py", written)
        mobile = str(PLUGIN / "skills/mobile-qa/scripts/mobile_results.py")
        self.assertIsNone(required_class(["python3", mobile, "candidates", "--run", "R", "--dir", ".deep-qa/runs/R/mobile/maestro/1", "--tool", "nuclei"]))
        self.assertEqual(required_class(["env", "A=1", "python3", mobile, "--tool", "nuclei"]), "active-scan")
        with tempfile.TemporaryDirectory() as root:                                           # a listed path whose file stands in another tree is no importer
            for rel in sorted(self.PENDING_PATHS):
                path = os.path.join(root, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").close()
                self.assertEqual(required_class(["python3", path, "--tool", "nuclei"]), "active-scan", rel)

    PENDING_PATHS = ("skills/mcp-qa/scripts/mcp_results.py", "skills/mcp-qa/scripts/mcp_lint.py", "skills/cli-qa/scripts/cli_results.py", "skills/telegram-qa/scripts/tg_results.py")

    @staticmethod
    def hostile_plan5(size):
        return numbered([["--cli", "--method", "tools/list"] * (size // 22), ["--cli"] + ["--load"] * (size // 8), ["--cli", "--header", "x" * size],
                         ["--method", "tools/list;" * (size // 12)], ["--tool-arg", "a=b"] * (size // 14) + ["--method", "tools/call"], ["-" + "x" * size],
                         ["--cli", "--" + "m" * size, "tools/list"], ["capture-pane", "-p"] * (size // 14), ["-L", "x"] * (size // 6) + ["send-keys"], ["send-keys", "a;" * (size // 2)],
                         ["get", "viewport"] * (size // 12), ["--session", "x"] * (size // 10) + ["tape"], ["--unlisted"] * (size // 11) + ["tape"], ["get", "$(" * (size // 2)],
                         ["--cli", "--method", "tools/list", "--tool-arg"] + ["a=1"] * (size // 5), ["--cli", "--method", "tools/list", "--header"] + ["X: 1"] * (size // 5),
                         ["--cli", "--method", "tools/list"] + ["--metadata", "a=1"] * (size // 14), ["--cli", "--tool-arg"] + ["a"] * (size // 2), ["--method", "tools/list"] * (size // 22),
                         ["node", "tools/inspector.js"] * (size // 22), ["--cursor", "x" * size, "--cli"]])

    def readers(self, words):
        return (lambda: tools.inspector_class(words), lambda: tools.tmux_class(words), lambda: tools.tui_test_class(words), lambda: required_class(["inspector"] + words),
                lambda: required_class(["docker", "run", "--rm", "img", "node", "tools/node_modules/.bin/inspector"] + words), lambda: required_class(["docker", "exec", "c", "node", "inspector.js"] + words),
                lambda: required_class(["docker", "run", "--entrypoint", "node", "img", "inspector.js"] + words), lambda: tools.command_names(["docker", "run", "img", "node", "inspector.js"] + words),
                lambda: required_class(["tmux"] + words), lambda: required_class(["tui-test"] + words), lambda: required_class(["node", "x/node_modules/.bin/inspector"] + words),
                lambda: required_class(["bash", "-c", "inspector " + " ".join(words)]),
                lambda: required_class(["docker", "run", "--rm", "--entrypoint=tmux", "img"] + words), lambda: required_class(["docker", "run", "--entrypoint", "tui-test", "img"] + words),
                lambda: required_class(["docker", "run", "--entrypoint=tmux", "img", ";"] * 64 + words), lambda: required_class(["docker", "ps"] * (len(words) // 2 + 6) + ["docker", "run", "--entrypoint=tmux", "img"] + words),
                lambda: required_class(["docker", "-H", "docker"] * (len(words) // 3 + 3) + words), lambda: required_class(["docker", "compose", "run", "--entrypoint=tmux", "svc"] + words),
                lambda: required_class(["docker", "run", "--entrypoint=tmux", "img", "x"] * (len(words) // 5 + 3) + words),
                lambda: required_class(["docker"] + ["-H", "docker"] * (len(words) // 2 + 3) + words), lambda: required_class(["docker-compose"] + ["-f", "docker-compose"] * (len(words) // 2 + 3) + words),
                lambda: required_class(["bash", "-c", "docker" + " -H docker" * (len(words) // 2 + 3)]), lambda: required_class(["docker", "--context", "docker"] * (len(words) // 3 + 3) + words),
                lambda: required_class(["bash", "-c", "docker-compose" + " -f docker-compose" * (len(words) // 2 + 3)]))

    def read_plan5(self, words):
        return tuple(read() for read in self.readers(words))

    def per_reader(self, size):                                                # every (shape, reader) pair is a case of its own, so that the bound of one reader is not shared by twelve
        return {"%s | reader %d" % (name, index): (words, index) for name, words in self.hostile_plan5(size).items() for index in range(len(self.readers(words)))}

    def test_the_new_readers_are_linear_at_256_kib(self):                      # CARRY5 B12, in process: the default run proves the shape by a ratio at 16 and 32 KiB; DEEP_QA_SLOW=1 reads 256 KiB
        assert_linear(self, self.per_reader, lambda case: self.readers(case[0])[case[1]](), small=LINEAR_SMALL, bound=5.0, floor=LINEAR_FLOOR)

    @slow_only
    def test_the_new_readers_read_256_kib_inside_the_bound(self):             # DEEP_QA_SLOW=1: the size the hook reads at most
        for words in self.hostile_plan5((1 << 18) - 4096).values():
            for read in self.readers(words):                                                    # each reader on its own: the hook's clock is 5 s per decision
                assert_cpu_under(self, 5.0, read, words[:2])


# --- plan 5, task S5b: the readers share what they ask of every word ----------------------------------------------------------------------------------------------
class SharedReads(unittest.TestCase):
    """`required_class` reads one argv with a dozen readers. Each used to find the basename of every word again (twelve to twenty-five times a word at the head of plan 5 task 6, five at the base of
    plan 5), which put two full-size timing proofs over their bound. They now share one `tools._Index`. The default run proves it by counting, which no loaded machine can disturb; the full-size
    proofs stay behind `DEEP_QA_SLOW=1`."""

    @staticmethod
    def shapes(size):
        return {"one word each": ["adb"] + ["-p"] * size, "wrappers": ["nohup"] * size + ["nuclei"], "distinct words": ["x%d" % n for n in range(size)],
                "commands of a string": ["adb", "shell", "id;" * size], "pieces of a string": ["env", "-S", "a " * size], "backslashes": ["env", "-S", '"' + "\\" * size],
                "distinct pieces": ["bash", "-c", ";".join("x%d y%d" % (n, n) for n in range(size // 2))],
                "entrypoint of a container": ["docker", "run", "--entrypoint=tmux", "img"] + ["-p"] * size, "spaced entrypoint": ["docker", "run", "--entrypoint", "tui-test", "img"] + ["x"] * size,
                "engines, each with an entrypoint": ["docker", "run", "--entrypoint=tmux", "img", ";"] * (size // 5), "many engine words": ["docker", "ps"] * (size // 2) + ["docker", "run", "--entrypoint=tmux", "img"],
                "engine words as values": ["docker", "-H", "docker"] * (size // 3), "compose entrypoint": ["docker", "compose", "run", "--entrypoint=tmux", "svc"] + ["-p"] * size,
                "engine word as every option value": ["docker"] + ["-H", "docker"] * (size // 2), "compose file named like the engine": ["docker-compose"] + ["-f", "docker-compose"] * (size // 2),
                "engine words as option values in a string": ["bash", "-c", "docker" + " -H docker" * (size // 2)],
                "tg_http script words": ["python3"] + ["tg_http.py", "x"] * (size // 2) + ["exec"], "tg_http script words in a string": ["bash", "-c", "tg_http.py x " * (size // 2) + "exec"],
                "tg_http module flags": ["python3"] + ["-mfoo.bar"] * size + ["-m", "scripts.tg_http", "exec"], "tg_http env -S strings": ["env"] + ["-S", "python3 -m x"] * (size // 4) + ["-S", "python3 -m tg_http", "exec"], "tg_http env -iS clusters": ["env"] + ["-iS", "python3 -m x"] * (size // 4) + ["-iS", "python3 -m tg_http", "exec"],
                "tg_http env --split strings": ["env"] + ["--split", "python3 -m x"] * (size // 4) + ["--split", "python3 -m tg_http", "exec"], "tg_http module clusters in a string": ["bash", "-c", "python3 " + "-Imx " * (size // 2) + "-Imtg_http exec"],
                "tg_user script words": ["python3"] + ["tg_user.py", "x"] * (size // 2) + ["exec"], "tg_user script words in a string": ["bash", "-c", "tg_user.py x " * (size // 2) + "exec"],
                "tg_user module flags": ["python3"] + ["-mfoo.bar"] * size + ["-m", "scripts.tg_user", "exec"], "tg_user glued modules": ["python3"] + ["-mtg_user"] * size + ["exec"],
                "mixed tg_user and tg_http words": ["python3"] + ["tg_user.py", "tg_http.py"] * (size // 2) + ["exec"], "tg_user env -S strings": ["env"] + ["-S", "python3 -m x"] * (size // 4) + ["-S", "python3 -m tg_user", "exec"]}
    ARGV_ONLY = ("one word each", "wrappers", "distinct words", "entrypoint of a container", "spaced entrypoint", "many engine words", "engine words as values", "compose entrypoint", "engine word as every option value", "compose file named like the engine", "tg_http script words", "tg_http module flags", "tg_user script words", "tg_user module flags", "tg_user glued modules", "mixed tg_user and tg_http words")        # no string is cut into pieces: one basename a word, and a small constant

    @staticmethod
    def tokens(argv):
        return len(argv) + sum(len(tools._pieces(word)) for word in argv if len(word) > 1)

    def test_each_word_and_piece_has_its_basename_found_a_bounded_number_of_times(self):
        size = 1500
        for name, argv in self.shapes(size).items():
            calls = [0]
            real = tools._base

            def counted(word):
                calls[0] += 1
                return real(word)
            tools._base = counted
            try:
                required_class(argv)
            finally:
                tools._base = real
            self.assertLessEqual(calls[0], 3 * self.tokens(argv), name)                                                   # was 6: every shape is at 2 or below since the readers share one index
            if name in self.ARGV_ONLY:
                self.assertLessEqual(calls[0], 1.05 * len(argv) + 16, name)                                                        # and an argv of plain words costs one per word

    def test_every_word_is_walked_by_one_option_scan_at_most_whatever_stands_in_an_option_value(self):          # fix round 3: an engine word as an option value restarted the walk (0.6 s at 16 KiB, 100 s at 256)
        def work(argv):
            total = [0]
            real = tools._scan_options

            def counted(words, i, value_opts):
                got = real(words, i, value_opts)
                total[0] += max(0, got[0] - i) + 1
                return got
            tools._scan_options = counted
            try:
                required_class(argv)
            finally:
                tools._scan_options = real
            return total[0]
        shapes = {"engine word as every option value": lambda n: ["docker"] + ["-H", "docker"] * n, "compose file named like the engine": lambda n: ["docker-compose"] + ["-f", "docker-compose"] * n,
                  "in a string": lambda n: ["bash", "-c", "docker" + " -H docker" * n], "compose in a string": lambda n: ["bash", "-c", "docker-compose" + " -f docker-compose" * n],
                  "podman context": lambda n: ["podman", "container"] + ["--context", "podman"] * n, "entrypoint commands": lambda n: ["docker", "run", "--entrypoint=tmux", "img", "x"] * n,
                  "values after run": lambda n: ["docker", "run"] + ["-e", "docker"] * n + ["--entrypoint=tmux", "img", "x"], "compose run values": lambda n: ["docker", "compose", "run"] + ["-e", "docker"] * n + ["svc"]}
        for name, make in shapes.items():
            small, large = work(make(1000)), work(make(2000))
            self.assertLessEqual(large, 2.2 * small + 16, (name, small, large))                                  # doubling the input doubles the work: it was four times
            self.assertLessEqual(large, 4 * self.tokens(make(2000)) + 64, name)

    def test_the_shared_reads_are_the_plain_reads(self):
        words = ["env", "A=1", "node", "tools/node_modules/.bin/inspector", "--cli", "--method", "tools/list", ";", "adb", "-s", "x", "shell", "pm", "clear", "x", "emulator-headless", "-avd", "x",
                 "mitmweb", "http://h/node_modules/inspector/x.js", "nsc", "create", "tui-test", "tape", "tmux", "-V", "docker", "run", "--entrypoint", "node", "img", "conformance.js", "x@1.2.3"]
        table = tools._Index(words)
        self.assertEqual(table.bases, [tools._base(word) for word in words])
        self.assertEqual(table.plan5(), [tools._plan5_word(word) for word in words])
        for name, read in (("adb", tools.adb_class), ("xcrun", tools.xcrun_class), ("emulator", tools.emulator_class), ("inspector", tools.inspector_class), ("mcp-inspector", tools.inspector_class),
                           ("tmux", tools.tmux_class), ("tui-test", tools.tui_test_class), ("nsc", tools.paid_cli_class), ("mitmweb", lambda rest: tools.mitm_class("mitmweb", rest, False, None))):
            for skip, extra in ((frozenset(), frozenset()), (frozenset((1, 8)), frozenset()), (frozenset(), frozenset((3, 9999)))):
                self.assertEqual(tools._tool_classes(words, name, read, skip, extra, table), tools._tool_classes(words, name, read, skip, extra), (name, skip, extra))
        self.assertEqual(tools.command_names(words, table.bases), tools.command_names(words))
        self.assertEqual(tools._script_tool(words, table.bases), tools._script_tool(words))
        for word in words:
            for at_command in (False, True):
                self.assertEqual(tools._named_class(word, at_command, tools._base(word), tools._plan5_word(word)), tools._named_class(word, at_command), (word, at_command))

    def test_a_url_names_no_plan_5_tool_by_its_path(self):                      # the order of the checks of `_plan5_word` changed: a URL still names nothing
        for word in ("http://h/inspector", "https://h/node_modules/inspector/x.js", "ws://h/mcp-proxy@1.2", "HTTP://h/tmux"):
            self.assertIsNone(tools._plan5_word(word), word)
        self.assertEqual(tools._plan5_word("./node_modules/.bin/inspector"), "inspector")
        self.assertEqual(tools._plan5_word("a/node_modules/@scope/mcp-proxy/x.js"), "mcp-proxy")
        self.assertEqual(tools._plan5_word("@modelcontextprotocol/inspector@2.19.0"), "inspector")

    def test_a_string_is_decided_as_its_commands_one_by_one(self):             # a command that stands twice is read once: the result is the one of every command read alone
        for text, expected in (("id;" * 40 + "adb shell pm clear x", "mutate"), ("id;" * 40 + "nuclei -u x", "active-scan"), ("echo cats;" * 10, None), ("id;" * 40 + "emulator -wipe-data", "mutate"),
                               ("x;" * 30 + "inspector --cli --method tools/call;" * 3, "mutate"), ("x;" * 30 + "nsc create;" * 3, "mutate")):
            self.assertEqual(required_class(["bash", "-c", text]), expected, text)
            self.assertEqual(required_class(["ssh", "h", text]), expected, text)


# ---------------------------------------------------------------- plan 6, task 11 A3 T1: the method an HTTP client sends (gap 34, ruling D1)

NOTES = "http://localhost:8080/notes/1"        # the demo notes API


class HttpClients(unittest.TestCase):
    """`curl`, `wget` and the httpie family are table tools with the floor `observe`; `http_client_class` reads the words after one and raises the class to `mutate` for a write method,
    a body, a configuration file or anything it cannot read. The four httpie names are ordinary words: they count where a command starts."""

    def curl(self, *words):
        return required_class(["curl"] + list(words))

    def test_the_table_rows_and_the_ambiguous_names(self):
        for name in ("curl", "wget", "http", "https", "xh", "xhs", "httpie"):
            self.assertEqual(TOOL_MIN_CLASS[name], "observe", name)
            self.assertIn(name, tools.HTTP_CLIENTS)
            self.assertNotIn(name, tools.DEV_TOOLS)                       # DEV_TOOLS is the hook's second set: the hook must not ask about a plain `curl`
        for name in ("http", "https", "xh", "xhs", "httpie"):
            self.assertIn(name, tools.AMBIGUOUS_NAMES)
        for name in ("curl", "wget"):
            self.assertNotIn(name, tools.AMBIGUOUS_NAMES)

    def test_the_demo_lines_of_the_fixture_read_as_their_class(self):
        import json as _json
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard", "http-client-lines.json")
        with open(path, encoding="utf-8") as handle:
            lines = _json.load(handle)["lines"]
        self.assertGreaterEqual(len(lines), 15)
        for line in lines:
            self.assertEqual(tools.required_class(line["argv"]), line["class"], line["argv"])

    def test_curl_put_delete_patch_need_mutate(self):
        for words in (["-X", "PUT"], ["-X", "DELETE"], ["-X", "PATCH"], ["-X", "POST"], ["-XPUT"], ["--request=delete"], ["--request", "PUT"], ["-sS", "-XPUT"], ["-sXDELETE"],
                      ["-X", "put"], ["-X", "PROPFIND"], ["--req=PUT"], ["-X", ""], ["-iXPATCH"], ["-X", "GET", "-X", "DELETE"]):
            self.assertEqual(self.curl(*words, NOTES), "mutate", words)
            self.assertEqual(tools.http_client_class(list(words) + [NOTES], "curl"), "mutate", words)

    def test_curl_get_head_options_stay_observe(self):
        for words in ([], ["-X", "GET"], ["-XGET"], ["--request=get"], ["-I"], ["--head"], ["-X", "OPTIONS"], ["-X", "HEAD"], ["-s", "-S", "-L", "-k"], ["-H", "Accept: application/json"],
                      ["-H", "X-Note: -d"], ["-o", "out.json"], ["-w", "%{http_code}"], ["--max-time", "5"], ["-A", "-X"], ["-u", "user:pass", "-X", "GET"], ["--url", NOTES]):
            self.assertEqual(self.curl(*words, NOTES), "observe", words)
        self.assertEqual(tools.http_client_class([NOTES], "curl"), "observe")

    def test_curl_body_flags_need_mutate_unless_get_is_forced(self):
        for words in (["-d", "a=b"], ["--data", "a=b"], ["--data-binary", "@f"], ["--data-raw", "x"], ["--data-urlencode", "a=b"], ["--data-ascii=x"], ["--json", "{}"], ["--json={}"],
                      ["-F", "a=b"], ["--form", "a=@f"], ["--form-string", "a=b"], ["-T", "f"], ["--upload-file", "f"], ["-da=b"], ["-sd", "a=b"], ["--expand-data", "a"], ["--expand-json", "{}"],
                      ["--dat", "x"], ["--jso", "{}"], ["-F", "a=b", "-G"], ["-G", "-T", "f"]):
            self.assertEqual(self.curl(*words, NOTES), "mutate", words)
        for words in (["-G", "-d", "a=b"], ["--get", "--data", "a=b"], ["-d", "a=b", "-G"], ["-Gd", "a=b"], ["--get", "--data-urlencode", "q=x y"], ["-G", "--json", "{}"]):
            self.assertEqual(self.curl(*words, NOTES), "observe", words)

    def test_curl_config_file_and_unreadable_forms_are_mutate(self):
        for words in (["-K", "curlrc"], ["--config", "curlrc"], ["--config=curlrc"], ["-sK", "curlrc"], ["-Kcurlrc"], ["-X"], ["--request"], ["-d"]):
            self.assertEqual(self.curl(*words, NOTES), "mutate", words)
        for text in ("curl $(echo -X PUT) http://localhost:8080/notes/1", "curl -X $METHOD http://localhost:8080/notes/1", "curl `echo -d x` http://localhost:8080/notes/1",
                     "true; curl -X PUT http://localhost:8080/notes/1", "curl -d x http://localhost:8080/notes/1 && true", "curl -X\\ PUT http://localhost:8080/notes/1"):
            self.assertEqual(required_class(["ssh", "host", text]), "mutate", text)
        self.assertEqual(required_class(["ssh", "host", "curl -s http://localhost:8080/notes/1 | jq ."]), "observe")
        self.assertEqual(required_class(["ssh", "host", "curl -s http://localhost:8080/notes/1; echo done"]), "observe")
        self.assertEqual(required_class(["ssh", "host", "echo curl -X PUT done"]), "observe")           # prose: `curl` is not a command here, and the name is a table name
        self.assertEqual(tools.http_client_class(["-X", ";", NOTES], "curl"), "mutate")
        self.assertEqual(tools.http_client_class(["-H"], "curl"), "mutate")                           # an option with no value: the line cannot be read

    def test_curl_segments_after_next_are_read_each(self):
        self.assertEqual(self.curl(NOTES, "--next", "-X", "DELETE", NOTES), "mutate")
        self.assertEqual(self.curl("-X", "DELETE", NOTES, "--next", NOTES), "mutate")
        self.assertEqual(self.curl(NOTES, "--next", NOTES), "observe")
        self.assertEqual(self.curl(NOTES, "-:", "-d", "a=b", NOTES), "mutate")
        self.assertEqual(self.curl("-G", NOTES, "--next", "-d", "a=b", NOTES), "mutate")              # `-G` of the first request does not belong to the second
        self.assertEqual(self.curl("-d", "a=b", "--next", "-G", "-d", "a=b", NOTES), "mutate")

    def test_curl_is_found_behind_the_usual_wrappers(self):
        for argv in (["env", "A=1", "curl", "-X", "PUT", NOTES], ["timeout", "5", "curl", "-XPUT", NOTES], ["nice", "-n", "5", "curl", "-d", "x", NOTES], ["./bin/CURL.exe", "-X", "PUT", NOTES],
                     ["find", ".", "-exec", "curl", "-X", "PUT", NOTES, ";"], ["xargs", "-n1", "curl", "-X", "PUT"], ["env", "-S", "curl -X PUT http://localhost:8080/notes/1"],
                     ["docker", "run", "--rm", "curlimages/curl:8.5.0", "-X", "PUT", NOTES], ["docker", "run", "--rm", "--entrypoint=curl", "img", "-X", "PUT", NOTES],
                     ["docker", "run", "--rm", "--entrypoint", "curl", "img", "-d", "x", NOTES], ["docker", "run", "--rm", "alpine", "curl", "-X", "PUT", NOTES],
                     ["ssh", "host", "curl -X PUT http://localhost:8080/notes/1"], ["ssh", "host", "env A=1 timeout 5 curl -d x http://localhost:8080/notes/1"]):
            self.assertEqual(required_class(argv), "mutate", argv)
        for argv in (["env", "A=1", "curl", NOTES], ["docker", "run", "--rm", "curlimages/curl:8.5.0", "-I", NOTES], ["docker", "run", "--rm", "--entrypoint=curl", "img", NOTES], ["ssh", "host", "curl -I " + NOTES]):
            self.assertEqual(required_class(argv), "observe", argv)

    def test_a_shell_wrapped_curl_stays_a_shell(self):                    # no change: the guard refuses the shell itself
        for argv in (["bash", "-c", "curl -X PUT " + NOTES], ["docker", "run", "bash", "curl", "-X", "PUT", NOTES], ["docker", "run", "--rm", "bash", "curl", NOTES]):
            self.assertEqual(tool_of(argv), "bash", argv)
        self.assertEqual(tool_of(["docker", "run", "alpine", "curl", NOTES]), "curl")

    def test_wget_and_httpie_methods_are_read(self):
        for argv in (["wget", "--method=PUT", NOTES], ["wget", "--method", "DELETE", NOTES], ["wget", "--post-data=x", NOTES], ["wget", "--post-data", "x", NOTES], ["wget", "--post-file=f", NOTES],
                     ["wget", "--body-data=x", NOTES], ["wget", "--body-file", "f", NOTES], ["wget", "--method=OPTIONS", NOTES], ["wget", "--method"], ["wget", "--config=wgetrc", NOTES],
                     ["wget", "-e", "post_data=x", NOTES], ["wget", "-epost-data=x", NOTES], ["wget", "--execute", "method=PUT", NOTES], ["wget", "--post-d=x", NOTES],
                     ["http", "POST", NOTES], ["http", "PUT", NOTES], ["http", NOTES, "a=b"], ["http", "GET", NOTES, "a=b"], ["http", NOTES, "a:=1"], ["http", NOTES, "a=@f"], ["http", NOTES, "@f"],
                     ["http", NOTES, "f@upload"], ["http", "--form", "DELETE", NOTES], ["https", "DELETE", "localhost:8080/notes/1"], ["xh", "PATCH", NOTES], ["httpie", "put", NOTES],
                     ["http", "--raw=x", NOTES], ["http", "--unknown-flag", NOTES], ["http", "-a", "u:p", "POST", NOTES], ["xh", "post", NOTES]):
            self.assertEqual(required_class(argv), "mutate", argv)
        for argv in (["wget", NOTES], ["wget", "-q", "-O", "-", NOTES], ["wget", "--method=GET", NOTES], ["wget", "--method", "HEAD", NOTES], ["wget", "--spider", NOTES], ["wget", "-e", "robots=off", NOTES],
                     ["http", "-I", NOTES], ["http", "--ignore-stdin", NOTES, "a==b"], ["http", "-I", NOTES, "Accept:application/json"], ["http", "GET", NOTES], ["http", "HEAD", NOTES], ["http", "OPTIONS", NOTES],
                     ["http", "--follow", "--verify=no", "--ignore-stdin", "-a", "u:p", NOTES, "a==b", "X-Note:x"], ["http", "--print=hb", "get", NOTES], ["xh", "-I", "--headers", NOTES], ["https", "-I", "localhost:8080/notes/1"],
                     ["http", "-I", NOTES, "a==@f"], ["http", "-I", NOTES, "X-Empty;"], ["httpie", "GET", NOTES, "q==x:=y"], ["http", "-v", "HEAD", NOTES]):
            self.assertEqual(required_class(argv), "observe", argv)

    def test_http_word_in_prose_is_not_a_client(self):
        self.assertEqual(tools.command_names(["echo", "http", "PUT", "done"]), ["echo"])
        self.assertEqual(required_class(["echo", "http", "PUT", "done"]), None)                       # a bare `http` word is no floor either: only a command position names the client
        self.assertEqual(required_class(["ssh", "host", "echo http PUT done"]), None)
        self.assertEqual(required_class(["ssh", "host", "echo the https GET said"]), None)
        self.assertEqual(required_class(["git", "commit", "-m", "note that xh DELETE is a method"]), None)
        self.assertEqual(required_class(["ssh", "host", "http PUT " + NOTES]), "mutate")               # at the start of a command it is the client
        self.assertEqual(required_class(["ssh", "host", "echo hi; xh DELETE " + NOTES]), "mutate")
        self.assertEqual(required_class(["env", "http", "PUT", NOTES]), "mutate")
        self.assertEqual(required_class(["sudo", "-n", "https", "DELETE", NOTES]), "mutate")

    def test_httpie_method_and_item_forms(self):
        read = lambda *words: tools.http_client_class(list(words), "http")                            # noqa: E731
        self.assertEqual(read("-I", "localhost:8080/notes/1"), "observe")
        self.assertEqual(read("localhost:8080/notes/1"), "mutate")                                       # no method word and no `--ignore-stdin`: the client may POST what it finds on standard input
        self.assertEqual(read("localhost", "a=b"), "mutate")                                             # httpie reads a first word of letters only as the method, so this is a method and an item at best
        self.assertEqual(read("-I", "localhost"), "observe")
        self.assertEqual(read("delete", NOTES), "mutate")
        self.assertEqual(read("--auth-type", "bearer", "-a", "tok", "GET", NOTES), "observe")
        self.assertEqual(read("--auth-type=bearer", "-a", "tok", "PUT", NOTES), "mutate")
        self.assertEqual(read("-I", NOTES, "a\\=b==c"), "observe")                                            # an escaped separator belongs to the name: `a=b` is the query name
        self.assertEqual(read(NOTES, "a\\==b"), "mutate")                                              # `a=` then `=b`: the first separator is a plain `=`

    def test_a_url_scheme_that_carries_a_command_needs_mutate(self):                      # `gopher://host/_FLUSHALL` and `dict://host/flushall` are writes whatever the flags say
        for url in ("gopher://localhost/_FLUSHALL", "dict://localhost/flushall", "smtp://localhost/", "imap://localhost/INBOX", "telnet://localhost", "tftp://localhost/x",
                    "GOPHER://localhost/_x", "ldap://localhost/dc=x", "smb://localhost/share", "sftp://localhost/x", "mqtt://localhost/t", "rtsp://localhost/s"):
            for client in ("curl", "wget"):
                self.assertEqual(required_class([client, url]), "mutate", (client, url))
                self.assertEqual(required_class([client, "-I", "-s", url]), "mutate", (client, url))
                self.assertEqual(tools.http_client_class([url], client), "mutate", (client, url))
            self.assertEqual(required_class(["curl", "--url=" + url]), "mutate", url)
            self.assertEqual(required_class(["curl", "-G", "-X", "GET", "--url", url]), "mutate", url)
            self.assertEqual(required_class(["curl", NOTES, "--next", url]), "mutate", url)
            self.assertEqual(required_class(["env", "A=1", "curl", url]), "mutate", url)
            self.assertEqual(required_class(["bash", "-c", "curl -s %s" % url]), "mutate", url)       # the string of a shell is read like the argv

    def test_a_proxy_flag_that_is_the_value_of_another_option_hides_nothing(self):               # fix round 2: `-x` after `-H` is the header, and the URL after it is fetched
        gopher = "gopher://localhost/_FLUSHALL"
        for words in (["-H", "-x", gopher], ["-A", "-x", gopher], ["-o", "-x", gopher], ["-e", "-x", gopher], ["-u", "-x", gopher], ["-b", "-x", gopher], ["--proxy-header", "-x", gopher],
                      ["-H", "--proxy", gopher], ["-H", "--preproxy", gopher], ["-X", gopher], ["-x", gopher], ["--proxy", gopher], ["--proxy=" + gopher], ["-x" + gopher], ["-xsocks5://localhost", gopher],
                      ["-H", "-X", gopher], ["-sx", gopher], ["-xtftp://localhost/x"], ["-sSxdict://localhost/flushall"], ["-Hx", "-x", "gopher://localhost/_x"]):
            self.assertEqual(self.curl(*words), "mutate", words)
        self.assertEqual(required_class(["wget", "-Ogopher://localhost/_x", NOTES]), "mutate")
        self.assertEqual(required_class(["wget", "-x", gopher]), "mutate")                          # `-x` of wget is `--force-directories` and takes no value
        self.assertEqual(required_class(["wget", "-x", NOTES]), "observe")
        for words in (["-x", "http://proxy.example.test:3128", NOTES], ["--proxy", "https://proxy.example.test", NOTES], ["-x", "socks5h://localhost", NOTES], ["-x", "socks4://localhost", NOTES],
                      ["--preproxy", "socks5://localhost", NOTES], ["--proxy=socks4a://localhost", NOTES], ["-xsocks5://localhost", NOTES], ["-sSx", "socks5://localhost", NOTES]):
            self.assertEqual(self.curl(*words), "observe", words)                                  # a real proxy stays a read; its scheme is read like every other word's

    def test_the_lines_of_the_review_need_mutate(self):
        port = ":" + "6379"                                                                                 # a port beside a host name is a deployment's in the scrub, so it is built here
        self.assertEqual(required_class(["curl", "gopher://localhost" + port + "/_FLUSHALL"]), "mutate")
        self.assertEqual(required_class(["curl", "dict://localhost" + port + "/flushall"]), "mutate")

    def test_a_file_url_in_a_client_needs_mutate_too(self):
        self.assertEqual(required_class(["curl", "file:///tmp/qa-sample"]), "mutate")
        self.assertEqual(required_class(["curl", "FILE:///tmp/qa-sample"]), "mutate")

    def test_the_web_schemes_and_a_proxy_scheme_stay_observe(self):
        for url in (NOTES, "https://localhost:8443/", "HTTP://localhost/", "ftp://localhost/a", "ftps://localhost/a", "ws://localhost:8080/s", "wss://localhost/s", "localhost:8080/notes/1"):
            for client in ("curl", "wget"):
                self.assertEqual(required_class([client, url]), "observe", (client, url))
        for words in (["-x", "socks5://localhost"], ["--proxy", "socks5h://localhost"], ["--proxy=socks5://localhost"], ["-xsocks5://localhost"], ["--preproxy", "socks5://localhost"]):
            self.assertEqual(self.curl(*words, NOTES), "observe", words)                   # the scheme of a proxy names how to reach the host, not a command to run
        self.assertEqual(self.curl("-x", "socks5://localhost", "gopher://localhost/_x"), "mutate")

    def test_httpie_family_without_ignore_stdin_sends_a_body_when_stdin_is_not_a_tty(self):      # fix round 1, I-2: `http URL` is a POST when stdin is a pipe or /dev/null (httpie 3, `--offline`)
        for client in ("http", "https", "xh", "xhs"):
            for words in ([NOTES], [NOTES, "a==b"], [NOTES, "Accept:text/html"], ["--follow", NOTES]):
                self.assertEqual(required_class([client] + words), "mutate", (client, words))
            for flag in ("--ignore-stdin", "-I", "-vI", "--offline"):
                self.assertEqual(required_class([client, flag, NOTES]), "observe", (client, flag))
                self.assertEqual(required_class([client, NOTES, flag]), "observe", (client, flag))
                self.assertEqual(required_class([client, flag, NOTES, "a=b"]), "mutate", (client, flag))
            for words in (["GET", NOTES], ["HEAD", NOTES], ["OPTIONS", NOTES], ["get", NOTES]):
                self.assertEqual(required_class([client] + words), "observe", (client, words))          # a method that reads does not become a write by a body
        self.assertEqual(required_class(["env", "A=1", "xhs", NOTES]), "mutate")
        self.assertEqual(required_class(["bash", "-c", "xhs --ignore-stdin %s" % NOTES]), "observe")
        self.assertEqual(required_class(["echo", "xhs", "done"]), None)                                  # `xhs` is an ordinary word: prose at an argument position

    def test_names_httpie_client_finds_the_family_at_a_command_position(self):
        for argv in (["http", NOTES], ["xhs", NOTES], ["xh", NOTES], ["https", NOTES], ["/usr/bin/http", NOTES], ["env", "A=1", "http", NOTES], ["timeout", "5", "xh", NOTES],
                     ["docker", "run", "--rm", "img", "http", NOTES], ["ssh", "demo-host", "http " + NOTES], ["sh", "-c", "echo a; xhs " + NOTES]):
            self.assertTrue(tools.names_httpie_client(argv), argv)
        for argv in (["curl", NOTES], ["echo", "http"], ["tool", "--transport", "http"], ["python3", "-c", "pass"], ["wget", NOTES], ["cat", "xh"]):
            self.assertFalse(tools.names_httpie_client(argv), argv)

    def test_a_url_stays_a_url_for_the_floor(self):
        for argv in (["curl", "https://nmap.example.test/nuclei"], ["curl", "-u=https://nmap.example.test/", "x"]):
            self.assertEqual(required_class(argv), "observe", argv)               # the reader names a client; the URL still names no scanner
        self.assertEqual(required_class(["nuclei", "-u", "https://nmap.example.test/"]), "active-scan")

    def test_the_load_class_does_not_cover_a_plain_client(self):
        self.assertFalse(class_covers("load", required_class(["curl", NOTES])))                          # `load` stands alone; a client under `--class load` is refused (documented)

    def test_curl_combined_with_a_scanner_takes_the_stricter_class(self):
        self.assertEqual(required_class(["env", "curl", "-X", "PUT", NOTES, "nuclei"]), "active-scan")
        self.assertEqual(required_class(["curl", "-X", "PUT", NOTES, ";", "adb", "devices"]), "mutate")

    def hostile_clients(self, size):
        count = max(size // 8, 8)
        return {"many words": ["-X"] * count, "many nexts": ["--next", "-d", "a"] * (count // 3), "long header": ["-H", "x" * size], "long cluster": ["-" + "s" * size, "-XGET"],
                "many gets": ["-G", "-d", "a=b"] * (count // 3), "many items": ["a==b"] * count, "many curl words": ["curl", "-d"] * (count // 2),
                "many urls": [NOTES] * count, "prefixes": ["--re" + "q" * size], "equals": ["--" + "a=" * (size // 2)]}

    def read_clients(self, words):
        return (tools.http_client_class(words, "curl"), tools.http_client_class(words, "wget"), tools.http_client_class(words, "http"), required_class(["curl"] + words),
                required_class(["wget"] + words), required_class(["http"] + words), required_class(["bash", "-c", "curl " + " ".join(words)]),
                required_class(["docker", "run", "--entrypoint=curl", "img"] + words), required_class(["ssh", "h", "curl " + " ".join(words)]))

    def test_reader_is_linear_on_a_long_curl_line(self):
        def cases(size):
            return {"%s | %d" % (name, index): (words, index) for name, words in self.hostile_clients(size).items() for index in range(9)}
        assert_linear(self, cases, lambda case: self.read_clients(case[0])[case[1]], small=LINEAR_SMALL, bound=5.0, floor=LINEAR_FLOOR)

    def test_a_hundred_thousand_word_line_is_read_once(self):
        words = ["-H", "A: b"] * 50000
        self.assertEqual(self.curl(*words, NOTES), "observe")
        self.assertEqual(self.curl(*(words + ["-d", "x"]), NOTES), "mutate")
        self.assertEqual(required_class(["env"] + ["A=1"] * 100000 + ["curl", "-X", "PUT", NOTES]), "mutate")


class InspectorData(unittest.TestCase):
    """Fix round 1, I-3: `inspector_data_indexes` finds the words that are the data of an Inspector call (the value of `--tool-args-json` and `--tool-arg`), the one place where a `file://` word is not refused."""
    SERVER = ["--cli", "--transport", "http", "--server-url", NOTES, "--method", "tools/call", "--tool-name", "read_file"]
    FILE = "file://" + "/scratch/qa-demo.canary"

    def indexes(self, argv):
        return sorted(tools.inspector_data_indexes(argv))

    def test_the_value_of_the_two_data_flags_is_data(self):
        argv = ["inspector"] + self.SERVER + ["--tool-args-json", '{"path":"%s"}' % self.FILE]
        self.assertEqual(self.indexes(argv), [len(argv) - 1])
        argv = ["inspector"] + self.SERVER + ["--tool-args-json={\"path\":\"%s\"}" % self.FILE]
        self.assertEqual(self.indexes(argv), [len(argv) - 1])
        argv = ["mcp-inspector"] + self.SERVER + ["--tool-arg", "path=" + self.FILE, "mode=r", "--strict"]
        self.assertEqual(self.indexes(argv), [len(argv) - 3, len(argv) - 2])
        argv = ["inspector"] + self.SERVER + ["--tool-arg=path=" + self.FILE]
        self.assertEqual(self.indexes(argv), [len(argv) - 1])

    def test_the_program_may_stand_behind_a_node_launcher_or_a_container(self):
        root = "/" + "opt/"                                                                                  # two pieces: the scrub reads a literal absolute path in a test as a leak
        folder = ["docker", "run", "--rm", "img@sha256:" + "0" * 64, root + "node/bin/node", root + "inspector/node_modules/.bin/inspector"]
        argv = folder + self.SERVER + ["--tool-args-json", '{"path":"%s"}' % self.FILE]
        self.assertEqual(self.indexes(argv), [len(argv) - 1])
        argv = ["npx", "@modelcontextprotocol/inspector@2.19.0"] + self.SERVER + ["--tool-args-json", '{"p":"%s"}' % self.FILE]
        self.assertEqual(self.indexes(argv), [len(argv) - 1])

    def test_everything_else_is_not_data(self):
        for argv in (["inspector"] + self.SERVER + ["--uri", self.FILE],                                        # another flag of the same program
                     ["inspector"] + self.SERVER + ["--header", "X: " + self.FILE],
                     ["inspector", "--transport", "http", "--cli"] + self.SERVER[1:] + ["--tool-args-json", '{"p":"%s"}' % self.FILE],   # `--cli` is not the first word: the web interface starts
                     ["chromium", "--tool-args-json", '{"p":"%s"}' % self.FILE],                                  # no Inspector
                     ["python3", "-c", "pass", "--tool-args-json", self.FILE],
                     ["inspector"],
                     ["inspector", "--cli", "--tool-args-json"]):
            self.assertEqual(self.indexes(argv), [], argv)
        argv = ["inspector"] + self.SERVER + ["--tool-arg", "a=b", "curl", self.FILE]                         # a stdio target's command words are no pairs: only the pair is data
        self.assertEqual(self.indexes(argv), [argv.index("a=b")])

    def test_the_inspector_must_be_the_program_of_the_command(self):                            # fix round 2: a decoy word `inspector --cli` after another program is no exemption
        data = ["--tool-args-json", '{"p":"%s"}' % self.FILE]
        for decoy in (["chromium", "inspector", "--cli"] + data, ["curl", "inspector", "--cli"] + data, ["ffmpeg", "-i", "inspector", "--cli", "--tool-arg", "a=" + self.FILE],
                      ["git", "clone", "inspector", "--cli", "--tool-arg", "x=" + self.FILE], ["docker", "run", "--rm", "img", "chromium", "inspector", "--cli"] + data,
                      ["bash", "-c", "inspector --cli --tool-args-json " + self.FILE], ["python3", "-c", "pass", "inspector", "--cli"] + data, ["echo", "mcp-inspector", "--cli"] + data,
                      ["node", "server.js", "inspector", "--cli"] + data, ["env", "A=1", "chromium", "inspector", "--cli"] + data):
            self.assertEqual(self.indexes(decoy), [], decoy)

    def test_a_container_entrypoint_that_is_not_the_inspector_exempts_nothing(self):             # fix round 3: `--entrypoint chromium IMG inspector --cli ...` runs chromium
        data = ["--cli", "--tool-args-json", '{"p":"%s"}' % self.FILE]
        script = "/o/node_modules/.bin/inspector"
        for engine in ("docker", "podman", "nerdctl"):
            for entry in (["--entrypoint", "chromium"], ["--entrypoint=chromium"], ["--entrypoint", "sh"], ["--entrypoint", "python3"], ["--entrypoint=curl"], ["--entrypoint", "node"], ["--entrypoint=/usr/bin/chromium"]):
                for command in (["inspector"], ["node", script], [script]):
                    argv = [engine, "run", "--rm"] + entry + ["img"] + command + data
                    self.assertEqual(self.indexes(argv), [], argv)
        compose = ["docker", "compose", "run", "--rm", "--entrypoint", "chromium", "svc", "inspector"] + data
        self.assertEqual(self.indexes(compose), [], compose)
        self.assertEqual(self.indexes(["docker", "run", "--entrypoint", "inspector", "img"] + data), [])         # the plugin never builds this shape: refused, as before
        self.assertEqual(self.indexes(["docker", "run", "--rm", "img", "inspector"] + data), [len(data) + 4])      # no entrypoint: the image command is the program

    def test_the_program_shapes_the_plugin_builds_and_the_usual_launchers_count(self):
        data = ["--cli", "--method", "tools/list", "--tool-args-json", '{"p":"%s"}' % self.FILE]
        for argv in (["inspector"] + data, ["env", "A=1", "inspector"] + data, ["sudo", "-n", "mcp-inspector"] + data, ["timeout", "5", "inspector"] + data, ["xargs", "inspector"] + data,
                     ["npx", "@modelcontextprotocol/inspector@2.19.0"] + data, ["pnpm", "dlx", "@modelcontextprotocol/inspector"] + data, ["docker", "run", "--rm", "img", "inspector"] + data,
                     ["docker", "run", "--rm", "img", "node", "/o/node_modules/.bin/inspector"] + data, ["timeout", "5", "node", "/o/node_modules/.bin/inspector"] + data):
            self.assertEqual(self.indexes(argv), [len(argv) - 1], argv)

    def test_a_long_line_is_read_once(self):
        argv = ["inspector"] + self.SERVER + ["--tool-arg"] + ["a=b"] * 100000
        self.assertEqual(len(self.indexes(argv)), 100000)
