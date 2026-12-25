"""The PreToolUse guard hook: what it denies, what it asks about, what it lets through."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

from helpers import *  # noqa: F401,F403  (puts the guard scripts and the hook on sys.path)
import guard
import tools
from test_tools import (CLUSTER_FORMS, DOCKER_FORMS, MORE_WRAPPERS, NEW_WRAPPERS, PACKAGE_RUNNER_AMBIGUOUS, PACKAGE_RUNNER_FORMS, PACKAGE_RUNNER_QUIET, REMOTE_EXEC_ARGS, REMOTE_EXEC_OPTION_WORDS,
                        REMOTE_EXEC_PREFIXES, REMOTE_EXEC_UNKNOWN_OPTION_WORDS, REMOTE_NOT_EXEC_ARGS)

FIXTURES = REPO / "tests/plugins/stack-deep-qa/hooks"
DENY_MESSAGE = "stack-deep-qa: run {} through qa_guard.py run, so scope, rate limit and ledger apply."
SCOPE_MESSAGE = "stack-deep-qa: this changes the QA scope or an approval; only the human confirms it."
UNREADABLE_MESSAGE = "stack-deep-qa: could not read this command; confirm it does not run a scanner around the guard."
CONSENT_MESSAGE = ("stack-deep-qa: --yes is the human's consent to install, download or write into the project; "
                   "the human confirms it.")
DRIVER_MESSAGE = "stack-deep-qa: drive the browser through qa_guard.py run, so scope, rate limit and ledger apply."
IMPORTERS = {"dast_import.py": SECQA, "static_import.py": SECQA, "api_results.py": APIQA, "pw_results.py": WEBQA, "heal_check.py": WEBQA}


def real(name):
    """The plugin's own read-only importer `name`, by its real path (the only file of that name the hook relaxes)."""
    return str(IMPORTERS[name] / name)


CPU_LIMIT = 20.0      # seconds of process time per hostile command; a linear pass needs a small part of it
REAL_LIMIT = guard.MAX_COMMAND_CHARS


def setUpModule():
    """The hostile-input tests read texts above the hook's own command limit (`FixRound4` restores it): they test the passes, not the limit."""
    global _UNBOUNDED
    import unittest.mock
    _UNBOUNDED = unittest.mock.patch.object(guard, "MAX_COMMAND_CHARS", 1 << 40)
    _UNBOUNDED.start()


def tearDownModule():
    _UNBOUNDED.stop()


SH = "s" + "h"        # joined here: the safety pass reads an HTTP client's text piped into a shell as a download that runs; these are texts for the hook to read, not downloads


_PYTHONS = re.compile(r"python[0-9.]*|pypy[0-9.]*")


def decision(command: str):
    out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
    return out and out["hookSpecificOutput"]["permissionDecision"]


def write_decision(tool_name: str, **tool_input):
    out = guard.decide({"tool_name": tool_name, "tool_input": tool_input})
    return out and out["hookSpecificOutput"]["permissionDecision"]


class HookGuard(unittest.TestCase):
    def test_attack_tools_match_the_guard_table(self):
        self.assertEqual(set(guard.ATTACK_TOOLS) | set(guard.DEV_TOOLS) | tools.HTTP_CLIENTS, set(tools.TOOL_MIN_CLASS))    # plan 4: the developer tools are the hook's second set; plan 6: the HTTP clients are in the guard's table only
        self.assertEqual(guard.ZAP_IMAGES, frozenset({"zaproxy", "zap-stable", "zap-weekly", "zap-bare"}))
        self.assertEqual(set(guard.ZAP_IMAGES), set(tools.ZAP_IMAGE_ALIASES))

    def test_every_duplicated_table_equals_the_guards_own(self):                  # ledger 273, M4
        self.assertEqual(guard._WRAPPERS, tools._WRAPPERS)
        self.assertEqual(guard._LAUNCH_SUBCOMMANDS, tools._LAUNCH_SUBCOMMANDS)
        self.assertEqual(guard._SHELLS, tools.SHELLS)
        self.assertEqual(guard.ATTACK_TOOLS | guard.DEV_TOOLS | tools.HTTP_CLIENTS, frozenset(tools.TOOL_MIN_CLASS))
        self.assertFalse(guard.ATTACK_TOOLS & guard.DEV_TOOLS)
        self.assertEqual(guard.ZAP_IMAGES, frozenset(tools.ZAP_IMAGE_ALIASES))
        self.assertEqual(guard.AMBIGUOUS_NAMES | tools.HTTP_AMBIGUOUS, tools.AMBIGUOUS_NAMES)
        for name in ("_NPX_VALUE", "_NPX_CALL", "_ENV_SPLIT", "_PIPX_VALUE", "_UVX_VALUE", "_PYTHON_VALUE",
                     "_DOCKER_VALUE", "_DOCKER_GLOBAL_VALUE", "_COMMAND_VALUE", "_UV_RUN_VALUE", "_POETRY_VALUE",
                     "_NPM_VALUE", "_BUN_VALUE", "_DENO_VALUE", "_PM_VALUE", "_PNPM_COMMANDS", "_YARN_COMMANDS", "_BUN_COMMANDS", "_YARN_FOREACH_VALUE", "_SOURCE_SUFFIXES"):             # plan 6, task 1: the package-runner tables
            self.assertEqual(getattr(guard, name), getattr(tools, name), name)
        self.assertEqual(guard._MAX_UNWRAP, tools._MAX_UNWRAP)
        self.assertEqual(guard._PYTHON_RE.pattern, tools._PYTHON_RE.pattern)

    def test_the_hook_denies_the_docker_commands_the_api_commands_build(self):    # T10-c1
        import provision
        from provision import Mount
        run = "20261204-101500-abcd"
        spec = make_project(self, {})                                              # a mount source is a folder that exists
        for tool, args in (("schemathesis", ["run", "/spec/o.json"]), ("debian-slim", ["/tools/cats/cats", "-c", "x"])):
            argv = provision.docker_argv(tool, args, lock=provision.load_lock(), network="container:qa-%s-fwd" % run,
                                         mounts=[Mount(spec, "/spec", "ro")], workdir="/out")
            self.assertEqual(decision(shlex.join(argv)), "deny", tool)

    def test_the_scanners_added_after_the_final_review_are_known_to_both(self):    # R81
        for name, cls in (("hydra", "exploit"), ("msfconsole", "exploit"), ("wfuzz", "active-scan"),
                          ("dirb", "active-scan"), ("slowhttptest", "load"), ("siege", "load"), ("vegeta", "load"),
                          ("locust", "load"), ("wrk", "load")):
            self.assertEqual(tools.TOOL_MIN_CLASS[name], cls, name)
            self.assertIn(name, guard.ATTACK_TOOLS, name)
            self.assertEqual(decision(name + " -u x"), "deny", name)
        for name in ("ab", "hey", "hping3"):
            self.assertNotIn(name, tools.TOOL_MIN_CLASS)
            self.assertNotIn(name, guard.ATTACK_TOOLS)
            self.assertIsNone(decision(name + " x"), name)

    def test_a_scanner_behind_a_launcher_is_denied(self):                          # security review H1
        for command in ("taskset 1 hydra -l admin -P pw.txt http-post-form", "taskset -c 0-3 k6 run x.js",
                        "numactl --cpunodebind=0 --membind 0 k6 run x.js", "chrt -r 10 st run x",
                        "unbuffer -p hydra x", "setpriv --reuid 1000 --no-new-privs hydra x",
                        "cpulimit -l 50 -- k6 run x", "nsenter -t 1 -n nuclei -u x", "unshare -n sqlmap -u x",
                        "uv run st run x", "uv run --with requests --python 3.12 st run x",
                        "uv run python sstimap.py -u x", "poetry run hydra x", "env A=1 taskset 1 uv run cats -c x"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("taskset -p 1234", "uv pip install x", "poetry install", "uv run python report.py",
                        "numactl --hardware"):
            self.assertIsNone(decision(command), command)

    def test_python_options_with_a_value_do_not_hide_the_script(self):             # security review M1
        deny = ("python3 --check-hash-based-pycs always sstimap.py -u http://x", "python3 -X dev -W ignore commix.py x",
                "python3 -I --check-hash-based-pycs never ssrfmap.py x")
        for command in deny:
            self.assertEqual(decision(command), "deny", command)
        ask = ("python3 --check-hash-based-pycs always provision.py install --tool a --yes",
               "python3 --check-hash-based-pycs default static_scan.py update-db --yes",
               "python3 --check-hash-based-pycs always codify.py write --yes",
               "uv run provision.py install --tool a --yes", "uv run python static_scan.py update-db --yes",
               "uv run --python 3.12 python codify.py write --yes", "poetry run python provision.py install --yes",
               "pipx run provision.py install --yes", "pipx run --spec x codify.py write --yes")
        for command in ask:
            self.assertEqual(decision(command), "ask", command)
        self.assertIsNone(decision("python3 --check-hash-based-pycs always provision.py status"))
        self.assertEqual(tools.tool_of(["python3", "--check-hash-based-pycs", "always", "sstimap.py"]), "sstimap.py")

    def test_a_shell_that_reads_a_here_string_or_a_pipe_is_read(self):             # security review M2
        for command in ("bash <<< 'nuclei -u http://x'", "sh <<<'sqlmap -u x'", "sudo bash <<< \"ffuf -u x\"",
                        "bash -s <<< 'nmap x'"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("echo 'nuclei -u x' | bash", "printf 'nuclei -u x' | sh", "echo 'st run x' | tee /tmp/a | bash",
                        "python3 <<< 'import os; os.system(\"nuclei\")'", "echo 'os.system(\"nuclei\")' | python3 -"):
            self.assertEqual(decision(command), "ask", command)
        for command in ("echo 'python3 provision.py install --tool a --yes' | bash",
                        "bash <<< 'python3 codify.py write --yes'"):
            self.assertEqual(decision(command), "ask", command)
        for command in ("echo hello | bash", "echo nuclei | cat", "echo nuclei | bash script.sh", "bash <<< 'echo hi'",
                        "grep k <<< 'nuclei'", "read x <<< nuclei", "echo nuclei; bash", "echo nuclei || bash",
                        "cat /tmp/list.txt | bash -s; echo done"):
            self.assertIsNone(decision(command), command)

    def test_consent_inside_a_guarded_run_asks(self):                              # LEDGER:405
        run = "python3 qa_guard.py run --target http://localhost/ --class observe --run R --surface security -- "
        for command in (run + "python3 provision.py install --tool zap --yes",
                        run + "python3 static_scan.py --root . update-db --yes",
                        run + "python3 codify.py write --run R --yes",
                        run + "env A=1 python3 provision.py install --yes",
                        run + "timeout 600 python3 provision.py --root . install --yes --tool nuclei",
                        run + "python3 -m provision install --tool zap --yes",
                        "python3 /tmp/qa/qa_guard.py --root . run --target http://localhost/ --class observe --run R "
                        "--surface security -- python3 provision.py install --yes",
                        "env A=1 python3 qa_guard.py run --target http://localhost/ --class observe --run R "
                        "--surface security --timeout 60 -- python3 codify.py write --yes",
                        "pipx run qa_guard.py run --target http://localhost/ --class observe --run R --surface web -- "
                        "python3 provision.py install --yes",
                        "./qa_guard.py run --target http://localhost/ --class observe --run R --surface web -- "
                        "python3 provision.py install --yes",
                        run + "python3 qa_guard.py run --target http://localhost/ --class observe --run R --surface web -- "
                        "python3 provision.py install --yes",
                        "bash -c '" + run + "python3 provision.py install --yes'"):
            out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
            self.assertEqual(out and out["hookSpecificOutput"]["permissionDecision"], "ask", command)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], CONSENT_MESSAGE, command)
        for command in (run + "python3 provision.py install --tool zap", run + "python3 provision.py status --yes",
                        run + "python3 static_scan.py scan --yes", run + "echo provision.py install --yes",
                        run + "python3 report.py build --yes", "python3 qa_guard.py check --target http://localhost/ --class observe --yes",
                        "python3 qa_guard.py run --yes --target http://localhost/ --class observe --run R --surface web",
                        run + "python3 -c 'pass' provision.py install --yes"):
            self.assertIsNone(decision(command), command)

    def test_python_dash_m_consent_asks(self):                                     # LEDGER:405
        for command in ("python3 -m provision install --tool zap --yes", "python3 -m codify --root . write --run R --yes",
                        "python3 -m static_scan update-db --yes", "python3 -mprovision install --yes",
                        "python3 -m skills.deep.provision install --yes", "python3 -I -m codify write --yes",
                        "env A=1 python3 -m provision install --yes", "uv run python -m codify write --yes",
                        "sudo -n python3.12 -m static_scan update-db --yes", "bash -c 'python3 -m provision install --yes'",
                        "echo x | python3 -m provision install --yes", "cd scripts && python3 -m provision install --yes"):
            out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
            self.assertEqual(out and out["hookSpecificOutput"]["permissionDecision"], "ask", command)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], CONSENT_MESSAGE, command)
        for command in ("python3 -m provision install", "python3 -m provision status --yes", "python3 -m codify plan --yes",
                        "python3 -m pytest provision install --yes", "python3 -m http.server --yes", "python3 -m json.tool --yes",
                        "python3 -m provisioning install --yes", "python3 -m other.provision.x install --yes"):
            self.assertIsNone(decision(command), command)
        # a module is not a script that reads standard input: `python3 -m json.tool` after a pipe names no scanner run
        self.assertIsNone(decision("echo nuclei | python3 -m json.tool"))

    def test_an_importers_arguments_ask_nothing_unless_a_shell_reads_them(self):      # plan 3, narrowed by fix rounds 2 and 4
        # a parsed command is never decided by its arguments: the importers' `--tool nuclei` is a label, as it was at the base
        for command in ("python3 %s --tool nuclei | tee out.txt" % real("static_import.py"), "python3 %s --flow zap | cat" % real("pw_results.py"),
                        "echo 'python3 api_results.py candidates --tool schemathesis' >> notes.txt",
                        "python3 %s candidates --run R --tool nuclei --dir .deep-qa/runs/R/dast/nuclei" % real("dast_import.py"),
                        "python3 dast_import.py --tool nuclei --dir .deep-qa/runs/R/dast/nuclei > out.json"):
            self.assertIsNone(decision(command), command)
        # a pipe into a shell never gets a relaxation, whatever stands before it (fix round 4, ruling 1), and neither does text a shell reads
        for command in ("python3 %s --tool nuclei | bash" % real("dast_import.py"),
                        "python3 %s candidates --run R --tool nuclei --dir .deep-qa/runs/R/dast/nuclei | sh" % real("dast_import.py"),
                        "cat <<EOF\npython3 dast_import.py --root . candidates --run R --tool nuclei --dir d\nEOF",
                        'python3 dast_import.py --tool nuclei --note "oops', "python3 dast_import.py --tool zap --note 'oops",
                        "cat <<'EOF' | cat\npython3 /p/skills/x/scripts/dast_import.py candidates --tool dalfox\nEOF",
                        "cat <<EOF\nuv run heal_check.py nuclei\nEOF", "echo 'python3 dast_import.py --tool nuclei' | sh"):
            self.assertEqual(decision(command), "ask", command)
        # a scanner anywhere outside the importer's own words still asks or is denied
        for command in ("python3 dast_import.py --tool nuclei; nuclei -u http://x.example.test/",
                        "python3 dast_import.py --tool nuclei && st run x", "python3 dast_import.py --tool zap | nuclei -u x"):
            self.assertEqual(decision(command), "deny", command)
        for command in ('python3 dast_import.py --tool nuclei; nuclei -u "x', 'python3 dast_import.py --tool zap --note "oops $(nuclei -u x)',
                        "cat <<EOF | bash\npython3 dast_import.py --tool nuclei\nnuclei -u http://x.example.test/\nEOF",
                        "nuclei -u 'x dast_import.py --tool zap", "echo 'x dast_import.py'\"; nuclei -u y",
                        "python3 my_dast_import.py --tool nuclei --note \"oops", "echo dast_import.py; nuclei -u 'x"):
            self.assertEqual(decision(command), "ask", command)

    def test_a_mount_path_asks_nothing_only_in_a_command_the_hook_parsed(self):    # plan 3, narrowed by fix round 2
        for command in ("docker run -v /tmp/o:/zap/wrk:rw -w /zap/wrk img true", "docker run --volume=/o:/zap/wrk img true",
                        "docker run -v/o:/work/wrk:rw img true", "sudo podman run --mount type=bind,source=/o,target=/zap/wrk img true"):
            self.assertIsNone(decision(command), command)
        for command in ('docker run -v /tmp/o:/zap/wrk:rw -w /zap/wrk --note "oops', "docker run --volume=/o:/zap/wrk img true 'x",
                        "echo 'docker run -v /o:/zap/wrk img true' | sh", "echo '-v a/wrk' | sh"):
            self.assertEqual(decision(command), "ask", command)
        for command in ('docker run -v /o:/zap/wrk img /usr/bin/wrk -t1 http://x.example.test/', "/usr/bin/wrk -t1 http://x.example.test/",
                        "docker run -v /o:/zap/wrk --entrypoint /usr/bin/wrk img -t1"):
            self.assertEqual(decision(command), "deny", command)
        for command in ('docker run -v /o:/zap/wrk img true; hydra -l a "x', 'docker run -w /zap/wrk img unknown /usr/bin/hydra "x'):
            self.assertEqual(decision(command), "ask", command)

    def test_the_fixture_count_is_pinned(self):
        self.assertEqual(len(list(FIXTURES.glob("*.json"))), 150)

    def test_every_fixture_decision_also_holds_in_process(self):
        for path in sorted(FIXTURES.glob("*.json")):
            case = json.loads(path.read_text())
            out = guard.decide(case["stdin"])
            want = case["expect"].get("json", {}).get("hookSpecificOutput.permissionDecision")
            self.assertEqual(out and out["hookSpecificOutput"]["permissionDecision"], want, path.name)

    def test_hooks_json_is_the_decided_wiring(self):
        data = json.loads((PLUGIN / "hooks/hooks.json").read_text())
        entry, = data["hooks"]["PreToolUse"]
        self.assertEqual(entry["matcher"], "Bash|Write|Edit|MultiEdit|NotebookEdit")
        hook, = entry["hooks"]
        self.assertEqual(hook["type"], "command")
        self.assertEqual(hook["command"], 'python3 "${CLAUDE_PLUGIN_ROOT}/hooks/guard.py"')
        self.assertEqual(hook["timeout"], 10)

    def test_bad_stdin_fails_open(self):
        r = subprocess.run([sys.executable, "-B", str(HOOKS / "guard.py")], input="{not json", text=True,
                           capture_output=True)
        self.assertEqual((r.returncode, r.stdout), (0, "")); self.assertIn("could not read", r.stderr)
        for odd in ("", "[]", "null", '{"tool_name": "Bash", "tool_input": "x"}', '{"tool_name": 3}'):
            r = subprocess.run([sys.executable, "-B", str(HOOKS / "guard.py")], input=odd, text=True,
                               capture_output=True)
            self.assertEqual((r.returncode, r.stdout), (0, ""), odd)

    def test_the_hook_prints_one_json_object_for_a_decision(self):
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "nuclei -u x"}}
        r = subprocess.run([sys.executable, "-B", str(HOOKS / "guard.py")], input=json.dumps(event), text=True,
                           capture_output=True)
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertEqual(out, {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                      "permissionDecisionReason": DENY_MESSAGE.format("nuclei")}})

    def test_messages(self):
        reason = lambda out: out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertEqual(reason(guard.decide({"tool_name": "Bash", "tool_input": {"command": "sqlmap -u x"}})),
                         DENY_MESSAGE.format("sqlmap"))
        self.assertEqual(reason(guard.decide({"tool_name": "Bash", "tool_input": {"command": "rm -rf .deep-qa"}})),
                         SCOPE_MESSAGE)
        self.assertEqual(reason(guard.decide({"tool_name": "Write", "tool_input": {"file_path": ".deep-qa/scope.yml"}})),
                         SCOPE_MESSAGE)
        self.assertEqual(reason(guard.decide({"tool_name": "Bash", "tool_input": {"command": "nuclei 'x"}})),
                         UNREADABLE_MESSAGE)

    def test_unparseable_command_with_a_tool_name_asks(self):
        out = guard.decide({"tool_name": "Bash", "tool_input": {"command": "nuclei -u 'https://staging.example.test"}})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertIsNone(decision("echo 'unterminated"))
        self.assertIsNone(decision("echo trailing\\"))
        self.assertEqual(decision("echo \"unterminated nuclei"), "ask")

    def test_a_tool_name_as_an_argument_is_not_a_call(self):
        for command in ("grep -n nuclei README.md", 'echo "run nuclei later"', "cat nuclei.yaml", "ls nmap-results",
                        "git log --grep=sqlmap", "man nmap", "which nuclei", "command -v nuclei",
                        "docker run --rm alpine echo nuclei", "docker build -t nuclei .", "docker pull projectdiscovery/nuclei",
                        "npm test", "python3 -c 'print(1)'", "echo a#; echo b", "# nuclei -u x"):
            self.assertIsNone(decision(command), command)

    def test_direct_calls_are_denied(self):
        for command in ("nuclei -u x", "/tmp/bin/NUCLEI.exe -u x", "FOO=1 BAR='a b' nmap x", "sudo -nu qa nmap x",
                        "sudo -uqa nmap x", "timeout -k5 60 nuclei", "nice -n 5 env A=1 ffuf", "nohup sqlmap -u x &",
                        "uvx --from schemathesis st run x", "npx -y @scope/dalfox@2", "pipx run schemathesis run x",
                        "python3 -m schemathesis.cli run x", "python3 ./bin/zap-baseline.py -t x",
                        "docker run --rm projectdiscovery/nuclei:v3 -u x", "podman create ghcr.io/zaproxy/zap-stable",
                        "docker run img sqlmap -u x", "docker run --entrypoint sqlmap img", "docker run -itv v:/w img nmap",
                        "echo hi; nuclei -u x", "echo hi && nuclei", "echo hi || nuclei", "echo hi | nuclei", "echo hi &\nnuclei",
                        "echo hi\nnuclei -u x", "(nuclei -u x)", "echo $(nuclei -u x)", "echo `nuclei -u x`",
                        'echo "$(nuclei -u x)"', 'echo "a `nuclei -u x` b"', "n\"uc\"lei -u x", "\\nuclei -u x", "$'nuclei' -u x",
                        "echo a & nuclei", "cat x |& nuclei", "echo $(echo $(nuclei))",
                        "if true; then nuclei -u x; fi", "{ nuclei -u x; }", "for i in 1 2; do nuclei $i; done",
                        "while true; do nmap x; done", "! nuclei -u x", "echo a | while read l; do sqlmap $l; done"):
            self.assertEqual(decision(command), "deny", command)
        self.assertIsNone(decision("echo '$(nuclei -u x)'"))
        self.assertIsNone(decision("echo '`nuclei -u x`'"))

    def test_command_strings_are_read_R56(self):
        for command in ('bash -c "nuclei -u x"', "sh -c 'nuclei -u x'", "zsh -c nuclei", "dash -c 'echo a; nuclei'",
                        "bash -lc 'nuclei -u x'", "bash -o pipefail -c 'nuclei -u x'", "sudo bash -c 'nuclei'",
                        'bash -c "sudo bash -c \'nuclei -u x\'"',
                        'env -S "nuclei -u x"', "env -Snuclei", "env --split-string nuclei -u x",
                        "env --split-string='nuclei -u x'", "env -iS 'A=1 nuclei'", "env -u HOME -S 'nmap x'",
                        "npx -c 'nuclei -u x'", "npx --call 'nuclei -u x'", "npx --call=nuclei", "npx -yc 'nuclei -u x'",
                        "bunx -c nuclei",
                        'docker run alpine sh -c "nuclei -u x"', "docker run --entrypoint sh img -c 'nuclei -u x'",
                        "docker run --entrypoint=bash img -c nuclei", "podman run img env A=1 sh -c 'nuclei'",
                        "ssh host nuclei -u x", "ssh -p 2222 203.0.113.10 nuclei", "ssh -vp 2222 host nuclei",
                        "ssh -o StrictHostKeyChecking=no -i key host 'nuclei -u x'", "ssh host -t nuclei", "ssh -l qa host nmap"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("ssh host", "ssh -p 2222 host ls", "ssh -p 2222 host", "env -S 'echo hi'", "npx -c 'echo hi'",
                        'bash -c "echo nuclei"', "bash script.sh -c nuclei", "bash -c", "docker run alpine sh -c 'echo hi'"):
            self.assertIsNone(decision(command), command)

    def test_a_string_it_cannot_read_asks_only_when_it_names_a_scanner(self):
        for command in ("env -S \"nuclei 'unterminated\"", "bash -c \"nuclei 'x\"", "ssh host \"nuclei 'x\"",
                        "npx -c \"nuclei 'x\"", "docker run alpine sh -c \"nuclei 'x\""):
            self.assertEqual(decision(command), "ask", command)
        for command in ("env -S \"echo 'unterminated\"", "bash -c \"echo 'x\"", "ssh host \"echo 'x\""):
            self.assertIsNone(decision(command), command)
        self.assertEqual(decision("nohup " * 40 + "nuclei -u x"), "ask")
        self.assertIsNone(decision("nohup " * 40 + "echo hi"))
        self.assertEqual(decision("nohup " * 5 + "nuclei -u x"), "deny")

    def test_the_guards_own_commands_pass(self):
        guard_py = '"$G/qa_guard.py"'
        for command in (f"python3 {guard_py} run --target https://staging.example.test --class active-scan --run r --surface api -- nuclei -u x",
                        "python3 qa_guard.py --root . run --target x --class active-scan -- docker run --rm zaproxy/zap-stable zap.sh",
                        "python3 -B /tmp/p/qa_guard.py --root=. run --target x -- sqlmap -u x",
                        "sudo python3 qa_guard.py run --target x --class exploit -- sqlmap -u x",
                        "env A=1 python3.11 qa_guard.py run --target x --class load -- k6 run t.js",
                        "python3 qa_guard.py check --target x --class observe", "python3 qa_guard.py scope show"):
            self.assertIsNone(decision(command), command)
        for command in ("python3 qa_guard.py scope show && nuclei -u x", "python3 qa_guard.py check -- nuclei -u x; nmap x",
                        "python3 qa_guard.py run --target x -- nuclei; nmap x", "python3 qa_guard.py run x\nsqlmap x",
                        "python3 qa_guard.py run --target x -- nuclei && nuclei -u y"):
            self.assertEqual(decision(command), "deny", command)

    def test_guarded_state_asks(self):
        for command in ("printf x > .deep-qa/scope.yml", "echo x >> .deep-qa/approvals/apr-1.json", "echo x>.deep-qa/scope.yml",
                        "cat a >| .deep-qa/scope.yml", "echo x &> .deep-qa/scope.yml", "cat .deep-qa/scope.yml > .deep-qa/scope.yml",
                        "echo x | tee .deep-qa/scope.yml", "mv a .deep-qa/scope.yml", "cp a ./.deep-qa/scope.yml",
                        "rm .deep-qa/scope.yml", "rm -rf .deep-qa", "rm -rf .deep-qa/", "mv .deep-qa old", "rm -rf ./.deep-qa",
                        "rm -r .deep-qa/runs", "rm .deep-qa/runs/r1/ledger.jsonl", "sed -i s/a/b/ .deep-qa/scope.yml",
                        "git checkout -- .deep-qa/scope.yml", "git rm .deep-qa/approvals/apr-1.json", "touch .deep-qa/approvals/x",
                        "echo x > .deep-qa//" + "approvals/x", "echo x > .deep-qa/./scope.yml", "echo x > a/../.deep-qa/scope.yml",
                        "echo x > .deep-qa/runs/../scope.yml", "echo x > .deep-qa/runs/r/ledger.jsonl",
                        'python3 -c "open(\'.deep-qa/scope.yml\', \'a\').write(\'x\')"', "perl -pi -e 1 .deep-qa/scope.yml",
                        "find .deep-qa -delete", "git diff --output=.deep-qa/scope.yml", "cat x > '.deep-qa/scope.yml'",
                        "cd proj && echo x > proj/.deep-qa/scope.yml", "echo x > /tmp/p/.deep-qa/approvals/a",
                        "python3 qa_guard.py approve grant --run r --target-id t --class mutate --flow f --answer yes",
                        "sudo python3 /tmp/qa-sample/qa_guard.py --root . approve grant --run r", "echo y | python3 qa_guard.py approve grant",
                        "printf 'x > .deep-qa/scope.yml", "echo x > .deep-qa/scope.yml &&",
                        "echo {} > .deep-qa/cache/ownership.json", "cp a .deep-qa/cache/ownership.json",
                        "rm -rf .deep-qa/cache/ownership.json", "sed -i s/a/b/ .deep-qa/cache/ownership.json",
                        'python3 -c "open(\'.deep-qa/cache/ownership.json\', \'w\')"',
                        "echo x > .DEEP-QA/scope.yml", "echo x > .deep-qa/Approvals/x.json",
                        "rm .Deep-QA/RUNS/r/Ledger.jsonl", "echo x > .deep-qa/CACHE/Ownership.json"):
            self.assertEqual(decision(command), "ask", command)

    def test_approve_grant_asks_wherever_the_words_appear(self):                   # C1 (a), R80
        for command in (
                "python3 qa_guard.py run --target x --class observe --run r --surface web -- python3 qa_guard.py approve grant --run r",
                "python3 tools/g.py approve grant --run r --target-id prod --class mutate --flow f --answer y",
                'python3 "$G" approve grant --run r', "G=/tmp/g.py; python3 $G approve grant",
                "sudo -u qa python3 g.py --root . approve grant", "bash -c 'python3 g.py approve grant --run r'",
                "echo y | python3 g.py approve grant", "env A=1 python3 g.py approve grant", "approve grant"):
            self.assertEqual(decision(command), "ask", command)
        for command in ("python3 qa_guard.py approve list", "python3 qa_guard.py approve --help", "echo approve; echo grant",
                        "python3 qa_guard.py run --target x --class observe --run r -- python3 -c pass",
                        "git commit -m approve", "ls grant approve"):
            self.assertIsNone(decision(command), command)

    def test_scope_confirm_asks_wherever_the_words_appear(self):
        for command in ("python3 qa_guard.py scope confirm --run R --answer yes",
                        "env python3 qa_guard.py scope confirm --run R --answer yes",
                        "env A=1 python3 qa_guard.py --root . scope confirm --run R --answer yes",
                        "python3 /tmp/g.py scope confirm --run R --answer yes",
                        "python3 qa_guard.py run --target x --class observe --run R --surface web -- python3 qa_guard.py scope confirm",
                        "sudo -u qa python3 g.py scope confirm --run R", "bash -c 'python3 g.py scope confirm --run R'",
                        "echo y | python3 g.py scope confirm"):
            self.assertEqual(decision(command), "ask", command)
        for command in ("python3 qa_guard.py scope show --format text", "python3 qa_guard.py scope validate",
                        "echo scope; echo confirm", "git commit -m scope"):
            self.assertIsNone(decision(command), command)

    def test_the_ownership_cache_is_guarded(self):                                 # I1
        for tool_name, key in (("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"),
                               ("NotebookEdit", "notebook_path")):
            for path in (".deep-qa/cache/ownership.json", "./.deep-qa/cache/ownership.json",
                         "/tmp/p/.deep-qa/cache/ownership.json", "a/../.deep-qa/cache/ownership.json",
                         ".deep-qa/cache//ownership.json"):
                self.assertEqual(write_decision(tool_name, **{key: path}), "ask", (tool_name, path))
            for path in (".deep-qa/cache/ownership.json.bak", ".deep-qa/cache/other.json", ".deep-qa/ownership.json",
                         ".deep-qa/cache/ownership.json/x"):
                self.assertIsNone(write_decision(tool_name, **{key: path}), (tool_name, path))
        self.assertIsNone(decision("cat .deep-qa/cache/ownership.json"))

    def test_writes_to_the_bucket_cache_ask(self):                                 # LEDGER:405, README: the rate limit is guarded state
        run = "20261209-101500-abcd"
        for tool_name, key in (("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"),
                               ("NotebookEdit", "notebook_path")):
            for path in (".deep-qa/cache/buckets/%s/local.json" % run, "/tmp/p/.deep-qa/cache/buckets/%s/third-party.json" % run,
                         ".deep-qa/cache/buckets", ".deep-qa/cache/buckets/", ".DEEP-QA/Cache/BUCKETS/%s/x.json" % run,
                         "a/../.deep-qa/cache/buckets/%s/x.json" % run):
                self.assertEqual(write_decision(tool_name, **{key: path}), "ask", (tool_name, path))
            for path in (".deep-qa/cache/buckets-old/x.json", ".deep-qa/cache/notes/buckets/x.json", ".deep-qa/buckets/x.json"):
                self.assertIsNone(write_decision(tool_name, **{key: path}), (tool_name, path))
        for command in ("echo '{}' > .deep-qa/cache/buckets/%s/local.json" % run, "rm -rf .deep-qa/cache/buckets",
                        "rm .deep-qa/cache/buckets/%s/local.json" % run, "touch -d '2020-01-01' .deep-qa/cache/buckets/%s/x.json" % run,
                        "cp /dev/null .deep-qa/cache/buckets/%s/local.json" % run,
                        'python3 -c "open(\'.deep-qa/cache/buckets/%s/local.json\', \'w\')"' % run):
            self.assertEqual(decision(command), "ask", command)
        self.assertIsNone(decision("cat .deep-qa/cache/buckets/%s/local.json" % run))
        self.assertIsNone(decision("ls .deep-qa/cache/buckets"))

    def test_guarded_paths_compare_lower_case_components(self):                    # M10
        for path in (".DEEP-QA/scope.yml", ".deep-qa/Approvals/x.json", ".Deep-QA/runs/r/LEDGER.JSONL",
                     "x/.DEEP-QA/Scope.YML", ".deep-qa/CACHE/OWNERSHIP.JSON", ".DEEP-QA", ".deep-qa/RUNS"):
            self.assertTrue(guard.path_is_guarded(path), path)
            self.assertEqual(write_decision("Write", file_path=path), "ask", path)
        for path in (".DEEP-QA-old/scope.yml", ".deep-qa/Scope.draft.yml", ".DEEP-QA/findings/f.json"):
            self.assertFalse(guard.path_is_guarded(path), path)
        self.assertEqual(decision("echo x > .DEEP-QA/scope.yml"), "ask")
        self.assertIsNone(decision("cat .DEEP-QA/SCOPE.YML"))

    def test_only_an_output_flag_makes_a_read_only_git_command_write(self):       # ledger 275
        for command in ("git diff --output=.deep-qa/scope.yml", "git log --output=.deep-qa/scope.yml x",
                        "git diff --output .deep-qa/scope.yml"):
            self.assertEqual(decision(command), "ask", command)
        for command in ("git diff --output-indicator-new=+ .deep-qa/scope.yml", "git log --outputs .deep-qa/scope.yml",
                        "git diff --output-indicator-old=- -- .deep-qa/scope.yml"):
            self.assertIsNone(decision(command), command)

    def test_shell_programs_of_every_family_are_read(self):                        # M4
        for shell in ("pwsh", "powershell", "cmd", "bash"):
            self.assertEqual(decision("%s -c 'nmap x'" % shell), "deny", shell)
            self.assertEqual(decision("%s -c 'echo x > .deep-qa/scope.yml'" % shell), "ask", shell)

    def test_reading_guarded_state_and_nearby_files_is_silent(self):
        for command in ("cat .deep-qa/scope.yml", "ls .deep-qa/approvals", "head -n 3 .deep-qa/runs/r/ledger.jsonl",
                        "grep -r nuclei .deep-qa", "sudo cat .deep-qa/scope.yml", "diff a .deep-qa/scope.yml",
                        "git diff .deep-qa/scope.yml", "git -C proj log -- .deep-qa/scope.yml", "git status .deep-qa",
                        "wc -l .deep-qa/scope.yml; ls .deep-qa", "cat .deep-qa/scope.yml | grep x",
                        "cat .deep-qa/scope.draft.yml > .deep-qa/scope.draft.yml.bak", "echo x > .deep-qa/findings/f-1.json",
                        "echo x > .deep-qa-old/scope.yml", "echo x > my.deep-qa/scope.yml", "mkdir -p .deep-qa/findings",
                        "echo x > .deep-qa/approvals-notes.md", "echo x > .deep-qa/scope.yml.bak", "git commit -m 'protect .deep-qa'",
                        "python3 qa_guard.py ledger append --run r --event e", "python3 qa_guard.py check --target x --class observe",
                        "echo $(cat .deep-qa/scope.yml)", "stat .deep-qa/scope.yml", "echo x 2> /dev/null", "cat a 2>&1 | head"):
            self.assertIsNone(decision(command), command)

    def test_write_tools(self):
        for tool_name, key in (("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"),
                               ("NotebookEdit", "notebook_path")):
            for path in (".deep-qa/scope.yml", "./.deep-qa/scope.yml", "a/../.deep-qa/scope.yml",
                         "/tmp/p/.deep-qa/approvals/apr-1.json", ".deep-qa/runs/r/ledger.jsonl", ".deep-qa//scope.yml",
                         ".deep-qa/approvals", ".deep-qa", ".deep-qa/", ".deep-qa/runs", "x/.deep-qa/scope.yml"):
                self.assertEqual(write_decision(tool_name, **{key: path}), "ask", (tool_name, path))
            for path in (".deep-qa/scope.draft.yml", "src/app.py", ".deep-qa/findings/f.json", ".deep-qa/runs/r/state.json",
                         ".deep-qa-old/scope.yml", "my.deep-qa/scope.yml", ".deep-qa/runs/r/ledger.jsonl.bak", "", "scope.yml"):
                self.assertIsNone(write_decision(tool_name, **{key: path}), (tool_name, path))
        self.assertIsNone(write_decision("Write"))
        self.assertIsNone(write_decision("Write", file_path=3))
        self.assertIsNone(write_decision("Read", file_path=".deep-qa/scope.yml"))
        self.assertIsNone(guard.decide({"tool_name": "Bash"}))
        self.assertIsNone(guard.decide({"tool_name": "Bash", "tool_input": {"command": 3}}))
        self.assertIsNone(guard.decide({}))

    def test_path_is_guarded(self):
        self.assertTrue(guard.path_is_guarded(".deep-qa/scope.yml"))
        self.assertTrue(guard.path_is_guarded("a/b/../../.deep-qa/runs/r/ledger.jsonl"))
        self.assertFalse(guard.path_is_guarded(".deep-qa/scope.draft.yml"))
        self.assertFalse(guard.path_is_guarded(".deep-qa/../scope.yml"))

    def test_segments(self):
        self.assertEqual(guard.segments("a b; c && d || e | f & g\nh (i)"),
                         [["a", "b"], ["c"], ["d"], ["e"], ["f"], ["g"], ["h"], ["i"]])
        self.assertEqual(guard.segments("echo 'a;b' \"c|d\" e\\;f"), [["echo", "a;b", "c|d", "e;f"]])
        self.assertEqual(guard.segments("`echo a`"), [["echo", "a"], ["\x00"]])      # plan 5, task 6: a bare backtick pair is a command word, as the `$` of `$(echo a)` is
        self.assertEqual(guard.segments("$(echo a)"), [["$"], ["echo", "a"]])
        # fix round 1: after a leading keyword the pair is a segment of its own and the words after it stay on the keyword's segment, as they did
        self.assertEqual(guard.segments("{ `date` nuclei -u x; }"), [["\x00"], ["{", "nuclei", "-u", "x"], ["date"], ["}"]])
        self.assertEqual(guard.segments("! `echo hi` k6 run x"), [["\x00"], ["!", "k6", "run", "x"], ["echo", "hi"]])
        self.assertEqual(guard.segments("time `date` k6 run x"), [["\x00"], ["time", "k6", "run", "x"], ["date"]])
        self.assertEqual(guard.segments("if `date` k6 run x; then true; fi"), [["\x00"], ["if", "k6", "run", "x"], ["date"], ["then", "true"], ["fi"]])
        self.assertEqual(guard.segments("{ $(date) nuclei -u x; }"), [["{", "$", "nuclei", "-u", "x"], ["date"], ["}"]])      # its `$(...)` twin: unchanged
        self.assertEqual(guard.segments("x > y"), [["x", ">", "y"]])
        self.assertEqual(guard.segments("bash -c 'echo a; echo b'"),
                         [["bash", "-c", "echo a; echo b"], ["echo", "a"], ["echo", "b"]])
        self.assertEqual(guard.segments("ssh -p 22 host ls -l"), [["ssh", "-p", "22", "host", "ls", "-l"], ["ls", "-l"]])
        self.assertEqual(guard.segments("echo 'x"), [])
        self.assertEqual(guard.segments(""), [])
        self.assertEqual(guard.segments("a # b ; c"), [["a"]])                       # a word that starts with # is a comment
        self.assertEqual(guard.segments("a#b; c # d\ne"), [["a#b"], ["c"], ["e"]])

    def test_direct_attack_names_the_tool(self):
        self.assertEqual(guard.direct_attack("sudo -u qa sqlmap -u x"), "sqlmap")
        self.assertEqual(guard.direct_attack("docker run --rm ghcr.io/zaproxy/zaproxy:stable zap-full-scan.py"), "zaproxy")
        self.assertEqual(guard.direct_attack("docker run --rm ghcr.io/zaproxy/zaproxy:stable"), "zaproxy")
        self.assertIsNone(guard.direct_attack("grep nuclei x"))

    def test_touches_guarded_state(self):
        self.assertTrue(guard.touches_guarded_state("rm .deep-qa/scope.yml"))
        self.assertTrue(guard.touches_guarded_state("python3 qa_guard.py approve grant --run r"))
        self.assertFalse(guard.touches_guarded_state("cat .deep-qa/scope.yml"))
        self.assertFalse(guard.touches_guarded_state("ls"))

    # --- parity with tools.tool_of (R59) -------------------------------------------------------

    def test_the_hook_and_the_guard_agree_on_every_wrapper_form(self):
        forms = {}
        for data in (MORE_WRAPPERS, DOCKER_FORMS, CLUSTER_FORMS, NEW_WRAPPERS):
            forms.update(data)
        self.assertGreater(len(forms), 70)
        for argv in forms:
            argv = list(argv)
            command = shlex.join(argv)
            tool = tools.tool_of(argv)
            found = guard.direct_attack(command)
            # the class of the tool at command position: `required_class` also counts scanner names that appear
            # only as arguments (R77), which the hook by design does not treat as a call
            if tools.TOOL_MIN_CLASS.get(tool) is not None:
                self.assertIsNotNone(found, argv)
            if tool not in tools.TOOL_MIN_CLASS and tool not in tools.SHELLS:
                self.assertIsNone(found, (argv, tool, found))
            if tool in tools.TOOL_MIN_CLASS:
                self.assertIsNotNone(found, argv)

    # --- plan 6, task 1 (H1): the package-runner forms that start a tool ------------------------

    def test_the_hook_and_the_guard_read_the_same_tool_after_every_package_runner_form(self):
        forms = {}
        for data in (PACKAGE_RUNNER_FORMS, PACKAGE_RUNNER_AMBIGUOUS, PACKAGE_RUNNER_QUIET):
            forms.update(data)
        self.assertGreater(len(forms), 50)
        for argv in forms:
            argv = list(argv)
            command = shlex.join(argv)
            tool = tools.tool_of(argv)
            found = guard.direct_attack(command)
            if tool in tools.TOOL_MIN_CLASS:
                self.assertEqual(found, tool, argv)
                self.assertEqual(decision(command), "deny", argv)
            elif tool not in tools.SHELLS:
                self.assertIsNone(found, (argv, tool, found))
                self.assertIsNone(decision(command), argv)
        for argv in PACKAGE_RUNNER_AMBIGUOUS:          # parity: the same tool name at the command position, in the hook and in `required_class`
            tool = PACKAGE_RUNNER_AMBIGUOUS[argv]
            self.assertEqual(guard.direct_attack(shlex.join(argv)), tool, argv)
            self.assertEqual(tools.required_class(list(argv)), tools.TOOL_MIN_CLASS[tool], argv)

    def test_a_program_a_package_runner_starts_is_read_as_if_typed_directly(self):        # plan 6, task 1, fix round 1 (H1 inherited from base)
        from test_tools import Tools as ToolsTests
        rank = {None: 0, "ask": 1, "deny": 2}
        for prefix in ToolsTests.RUNNER_PREFIXES:
            for direct in ToolsTests.DIRECT_PROGRAMS:
                if prefix[0] in ("pnpm", "yarn", "bun") and prefix[-1] in ("pnpm", "yarn", "bun") and direct[0] in (guard._PNPM_COMMANDS | guard._YARN_COMMANDS):
                    continue
                self.assertEqual(decision(shlex.join(prefix + direct)), decision(shlex.join(direct)), prefix + direct)
                for head, tail in (("", " <<< 'nuclei -u x'"), ("echo nuclei | ", ""), ("echo nuclei | ", " 2>&1"), ("", " <<< nuclei")):         # text fed to the program (round 2)
                    typed = decision(head + shlex.join(direct) + tail)
                    started = decision(head + shlex.join(prefix + direct) + tail)
                    self.assertGreaterEqual(rank[started], rank[typed], (head, prefix + direct, tail))
                    if not _PYTHONS.fullmatch(direct[0]):
                        self.assertEqual(started, typed, (head, prefix + direct, tail))
                    elif not any(word.startswith("-c") for word in direct[1:]):
                        self.assertGreaterEqual(rank[started], 1, (head, prefix + direct, tail))             # at least ask, the answer at 1ccacf14: a Python a runner starts, fed text
        for command in ("npm exec -- sh -c 'nuclei -u x'", "bun x sh -c 'nuclei -u x'", "pnpm sh -c 'nuclei -u x'", "yarn bash -c 'nuclei -u x'", "npm exec -- pypy3 -m schemathesis",
                        "npx sh -c 'nuclei -u x'", "pnpm dlx sh -c 'nuclei -u x'", "uvx sh -c 'nuclei -u x'", "npx python3 -m schemathesis", "pipx run sh -c 'nuclei -u x'",
                        "npx env nuclei", "npx timeout 5 nuclei", "npx docker run --rm img nuclei", "deno x sh -c 'nuclei -u x'", "bun run sh -c 'nuclei -u x'", "bun sh -c 'nuclei'",
                        "npx -y bash -c 'echo hi; nuclei'", "npx sh <<< 'nuclei -u x'"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("npm exec -- sh -c 'echo hi'", "npx python3 -c 'print(1)'", "pnpm sh -c 'echo hi'", "npx env A=1 prettier x", "yarn bash -c 'echo hi'", "bun x sh -c 'ls'"):
            self.assertIsNone(decision(command), command)

    def test_a_python_a_package_runner_starts_asks_when_text_is_fed_to_it(self):       # fix round 2: ask at 1ccacf14 and 495ecd08, silent at 82569faa
        for runner in ("npx", "npx -y", "bunx", "pnpm dlx", "pnpm exec", "pnpm", "yarn dlx", "yarn", "uvx", "uv tool run", "pipx run", "npm exec --", "bun x", "deno x"):
            for program in ("python3 script.py", "python3 -m json.tool", "python3 -m foo", "python3", "python3 -", "pypy3 script.py", "pypy3 -m json.tool", "python script.py x y"):
                command = runner + " " + program
                self.assertEqual(decision(command + " <<< 'nuclei -u x'"), "ask", command)
                self.assertEqual(decision("echo nuclei | " + command), "ask", command)
                self.assertEqual(decision("echo nuclei | " + command + " 2>&1"), "ask", command)
                self.assertIsNone(decision("cat x | " + command + " 2>&1"), command)          # no scanner name in the text
                self.assertIsNone(decision(command), command)                                # nothing is fed: silent
            self.assertIsNone(decision(runner + " python3 -c 'print(1)' <<< 'nuclei -u x'"), runner)          # code is given: nothing is read from the text
            self.assertIsNone(decision(runner + " python3 -c 'print(1)'"), runner)
        for command in ("pipx run python3 <<< 'nuclei -u x'", "pipx run python3 - <<< 'nuclei'", "uvx python3 script.py <<< 'nuclei x'", "echo nuclei | npx python3 script.py"):
            self.assertEqual(decision(command), "ask", command)
        for command in ('pnpm exec python3 -u -msh <<< "$(echo nuclei)"', 'cat x | setsid uvx pypy2 -E -s -m sh.cli run <<< "$(echo nuclei)"', 'npx python3 -m sh <<< "$(echo nuclei)"'):
            self.assertEqual(decision(command), "ask", command)                      # a module named like a shell: the text is still read as before the re-read
        self.assertEqual(decision("python3 <<< 'nuclei'"), "ask")                      # typed: the same where it asked
        self.assertIsNone(decision("python3 script.py <<< 'nuclei'"))                  # typed script: the script is not the text

    def test_a_runner_python_with_a_script_and_a_dash_c_argument_still_asks(self):               # LEDGER:L23: `-c` is read among the interpreter's own options only
        for runner in ("npx", "pnpm dlx", "uvx", "pipx run", "bun x"):
            for command in ("python3 script.py -config x", "python3 script.py -c x", "python3 script.py -cx", "python3 -u script.py -config x", "python3 -m foo -c x",
                            "python3 -- -c x", "python3 - -config x", "pypy3 script.py -config x"):
                with self.subTest(runner=runner, command=command):
                    self.assertEqual(decision(runner + " " + command + " <<< 'nuclei -u x'"), "ask")
                    self.assertEqual(decision("echo nuclei | " + runner + " " + command), "ask")
            for command in ("python3 -c 'print(1)'", "python3 -cprint", "python3 -B -c 'x'", "python3 -u -B -c 'x'"):             # the code is given: nothing is read from the text
                with self.subTest(runner=runner, command=command):
                    self.assertIsNone(decision(runner + " " + command + " <<< 'nuclei -u x'"))
                    self.assertIsNone(decision("echo nuclei | " + runner + " " + command))
        self.assertEqual(decision("npx python3 -Bc 'x' <<< 'nuclei -u x'"), "ask")        # a cluster is no `-c` to this reader, as before and as the typed `python3 -Bc` (only silences became asks)

    def test_a_runner_python_that_runs_a_module_asks_whatever_follows_the_module_option(self):          # minors M6, X14: `-m` takes the rest of the line as the module's arguments
        for runner in ("npx", "npx -y", "pnpm dlx", "uvx", "pipx run", "bun x", "npm exec --"):
            for command in ("python3 -msh -c x", "python3 -Bmsh -c x", "python3 -m sh -c x", "python3 -u -msh -c x", "pypy3 -Bm sh -c x", "python3 -m -c x", "python -B -m json.tool -c x"):
                with self.subTest(runner=runner, command=command):
                    self.assertEqual(decision(runner + " " + command + " <<< 'nuclei -u x'"), "ask")
                    self.assertEqual(decision("echo nuclei | " + runner + " " + command), "ask")
                    self.assertIsNone(decision(runner + " " + command))                                   # nothing is fed to it: silent, as before
            for command in ("python3 -c 'print(1)'", "python3 -B -c 'x'", "python3 -Xfrozen_modules=off -c 'x'", "python3 -Wmodule -c 'x'", "python3 --check-hash-based-pycs=always -c 'x'"):
                with self.subTest(runner=runner, command=command):                                        # no module option before the `-c`: the code is given, nothing is read from the text
                    self.assertIsNone(decision(runner + " " + command + " <<< 'nuclei -u x'"))
                    self.assertIsNone(decision("echo nuclei | " + runner + " " + command))
        for words, given in ((["python3", "-msh", "-c", "x"], False), (["python3", "-Bmsh", "-c", "x"], False), (["python3", "-m", "sh", "-c", "x"], False),
                             (["python3", "-c", "x"], True), (["python3", "-Bc", "x"], False), (["python3", "-cm"], True), (["python3", "-Xfrozen_modules=off", "-c", "x"], True)):
            self.assertEqual(guard._gives_code_option(words), given, words)

    def test_deno_x_bun_run_and_bun_bin_start_the_named_tool(self):
        for command in ("deno x nuclei", "deno x npm:nuclei@1 -u x", "deno -q x -A sqlmap@1", "deno x cats", "bun run nuclei", "bun run --bun sqlmap", "bun --cwd app run ffuf", "bun nuclei -u x",
                        "bun ./node_modules/.bin/nuclei", "bun run cats", "bun cats", "sudo -u qa bun run nuclei", "env A=1 deno x nuclei"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("bun run build", "bun run dev --port 3000", "bun server.ts", "bun test", "bun run", "bun --version", "deno x", "deno x prettier --check .", "bun run lint",
                        "bun install nuclei", "bun add nuclei", "bun run test"):
            self.assertIsNone(decision(command), command)

    def test_a_subpath_bin_of_a_deno_specifier_is_read(self):
        for command in ("deno run npm:@scope/pkg/nuclei", "deno run npm:@scope/pkg/nuclei.js -u x", "deno run jsr:@std/x/sqlmap", "deno run npm:pkg/cats", "deno run -A npm:nuclei/bin"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("deno run npm:@scope/pkg/lib/x.js", "deno run jsr:@std/http/file-server", "deno run npm:pkg/cats@1"):
            self.assertIsNone(decision(command), command)

    def test_yarn_run_skips_its_options_and_the_berry_workspace_forms_run_a_bin(self):
        for command in ("yarn run --silent nuclei", "yarn workspace web nuclei", "yarn workspace web run sqlmap", "yarn workspace web exec nmap", "yarn workspaces foreach -A exec nuclei",
                        "yarn workspaces foreach --include web -pt run sqlmap", "yarn workspaces foreach -A nuclei", "yarn --cwd app workspace web run nuclei",
                        "yarn workspaces foreach -A --from web exec nuclei", "yarn workspace web run --silent nuclei"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("yarn run --silent", "yarn run --silent build", "yarn workspace web add nuclei", "yarn workspace web", "yarn workspaces list", "yarn workspaces foreach -A run build",
                        "yarn workspace web test", "yarn workspaces foreach -A exec prettier --check ."):
            self.assertIsNone(decision(command), command)

    def test_npm_exec_and_npm_x_start_the_named_tool(self):
        for command in ("npm exec conformance -- server --url http://demo.example.test/mcp", "npm x nuclei", "npm exec --yes nuclei@1.2.3 -u x",
                        "npm exec -y @scope/dalfox@2", "npm exec --package foo -- sqlmap", "npm exec -- nuclei -u x", "npm --silent exec nuclei",
                        "npm --prefix app x nmap", "npm exec cats@1.2.3", "npm exec -c 'nuclei -u x'", "npm x --call='nuclei -u x'",
                        "sudo -u qa npm exec nuclei", "timeout 60 npm exec nuclei", "env CI=1 npm x nuclei", "bash -c 'npm exec nuclei'"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("npm install", "npm install nuclei", "npm run nuclei", "npm test", "npm exec", "npm x", "npm exec -- echo hi", "npm exec --yes cowsay hi",
                        "npm exec -c 'echo hi'", "npm ls nuclei", "npm exec prettier -- --check ."):
            self.assertIsNone(decision(command), command)
        self.assertEqual(decision("npm exec conformance -- server --url x"), "deny")
        self.assertEqual(guard.direct_attack("npm x nuclei"), "nuclei")
        self.assertEqual(tools.required_class(shlex.split("npm x nuclei")), "active-scan")

    def test_bun_x_and_deno_npm_specifiers_start_the_named_tool(self):
        for command in ("bun x nuclei", "bun x --bun nuclei@1.2.3", "bun --cwd app x ffuf -u x", "bun x -c 'nuclei -u x'", "bun x cats@1",
                        "deno run npm:nuclei", "deno run -A npm:@scope/dalfox@2", "deno run --allow-net=x jsr:@demo/sqlmap@1",
                        "deno run -c deno.json --allow-read npm:ffuf@1 -w list", "deno -q run npm:nmap", "deno run npm:cats@1", "deno run jsr:@demo/cats@1",
                        "sudo deno run -A npm:nuclei", "env A=1 bun x nuclei"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("bun install", "bun x", "bun x prettier --check .", "bun run build", "deno run script.ts", "deno run script.ts npm:nuclei",
                        "deno test", "deno run npm:", "deno run npm:prettier", "deno run -A jsr:@std/http/file-server", "deno fmt"):
            self.assertIsNone(decision(command), command)

    def test_pnpm_and_yarn_run_a_bare_bin_name(self):
        for command in ("pnpm nuclei", "yarn nuclei", "pnpm nuclei -u x", "pnpm --filter web sqlmap -u x", "pnpm -C app nmap x", "yarn --cwd app nmap x",
                        "pnpm -r exec nuclei", "yarn exec nuclei", "yarn run sqlmap -u x", "pnpm cats", "yarn cats", "sudo -u qa pnpm nuclei",
                        "timeout 60 yarn nuclei", "pnpm dlx nuclei", "yarn dlx ffuf", "pnpm exec nuclei", "pnpm --filter web dlx nuclei"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("pnpm install", "yarn add", "yarn add nuclei", "pnpm add nuclei", "pnpm i", "pnpm run build", "pnpm test", "yarn test", "pnpm lint", "yarn build",
                        "pnpm", "yarn", "pnpm --filter web", "yarn --version", "pnpm run nuclei", "yarn workspaces list", "pnpm exec prettier --check .",
                        "pnpm dlx prettier --check ."):
            self.assertIsNone(decision(command), command)

    def test_pypy_runs_a_module_like_python(self):
        for command in ("pypy3 -m schemathesis run x", "pypy -m cats.cli run", "pypy3.10 ./bin/zap-baseline.py -t x", "pypy3 -Im nuclei", "pypy3 -m nuclei",
                        "sudo pypy3 -m schemathesis run x", "pypy3 -X dev -m schemathesis run x"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("pypy3 -c 'print(1)'", "pypy3 script.py", "pypy3", "pypy3 -m pip install x", "pypy -m json.tool x.json"):
            self.assertIsNone(decision(command), command)
        self.assertEqual(decision("pypy3 provision.py install --yes"), "ask")             # a consent script run by the interpreter is the human's, as with python3
        self.assertEqual(decision("pypy3 -m provision install --yes"), "ask")

    # --- linear time on hostile input (R76) -------------------------------------------------------

    @staticmethod
    def hostile_commands(size):
        big = 8 * size         # a long run of one character: the per-character paths keep the full size (1 MiB against 128 KiB at the full size)
        # everything built from repeated phrases is quadratic-prone at this size already
        return {
            "name run": "a" * big,
            "name run before a tool": "x" * big + " nuclei -u y",
            "path run": "/" * big + "nuclei",
            "semicolons": ";" * big,
            "separated semicolons": "; " * (size // 2),
            "ampersands": "&" * big,
            "pipes": "| " * (size // 2),
            "newlines": "\n" * big,
            "unclosed single quote": "echo '" + "a" * big,
            "unclosed double quote with escapes": 'echo "' + "\\" * big,
            "unclosed double quote with substitutions": 'echo "' + "$(" * (size // 2),
            "dollar paren nesting": "$(" * (size // 2),
            "backtick nesting": "`" * big,
            "quoted backticks": '"`" ' * (size // 4),
            "quoted substitutions": '"$(a)" ' * (size // 7),
            "escaped substitutions": '"\\$(a)" ' * (size // 8),
            "ansi quotes": "$'a\\'b' " * (size // 8),
            "many quoted words": "'a' " * (size // 4),
            "many empty words": '"" ' * (size // 3),
            "escapes": "\\a" * (size // 2),
            "assignments": "A=1 " * (size // 4) + "nuclei",
            "one long assignment": "A=" + "b" * big + " nuclei",
            "many short wrappers": "nohup " * (size // 6) + "nuclei",
            "wrappers with options": "sudo -n " * (size // 8) + "nuclei",
            "wrapper options": "sudo " + "-n " * (size // 3) + "nuclei",
            "one long cluster": "sudo -" + "n" * big + " nuclei",
            "env split strings": "env -S 'env -S ' " * (size // 17),
            "docker chain": "docker run --entrypoint a img " * (size // 30),
            "docker options": "docker run " + "-it " * (size // 4) + "img nuclei",
            "ssh chain": "ssh h " * (size // 6),
            "ssh options": "ssh " + "-v " * (size // 3) + "h nuclei",
            "shell c chain": "bash -c " * (size // 8),
            "nested shell strings": "bash -c 'bash -c \\'bash -c " * (size // 28),
            "npx options": "npx " + "-y " * (size // 3) + "nuclei",
            "python options": "python3 " + "-B " * (size // 3) + "x.py",
            "guard runs": "python3 qa_guard.py run -- nuclei; " * (size // 35),
            "guarded mentions": ".deep-qa/scope.yml " * (size // 19),
            "guarded folder mentions": ".deep-qa" * (size // 8),
            "guarded paths": "x > .deep-qa/../" * (size // 16),
            "attack words in text": "echo 'unclosed " + "nuclei " * (size // 7),
            "redirects": "> " * (size // 2),
            "pipes into shells": "echo nuclei " + "| bash " * (size // 7),
            "here-strings": "bash <<< x " * (size // 11) + "; bash <<< nuclei",
        }

    def test_hostile_commands_are_read_in_linear_time_at_small_sizes(self):    # the default run: 16 KiB against 32 KiB of phrases; the full size is below
        assert_linear(self, self.hostile_commands, lambda command: guard.decide({"tool_name": "Bash", "tool_input": {"command": command}}),
                      small=1 << 14, bound=CPU_LIMIT)

    @slow_only
    def test_hostile_commands_are_read_in_linear_time(self):                   # DEEP_QA_SLOW=1: 128 KiB of phrases, 1 MiB of one character
        slowest = (0.0, "")
        for name, command in self.hostile_commands(1 << 17).items():
            start = time.process_time()
            guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
            elapsed = time.process_time() - start
            slowest = max(slowest, (elapsed, name))
            self.assertLess(elapsed, CPU_LIMIT, name)
        self.assertLess(slowest[0], CPU_LIMIT, slowest)

    @staticmethod
    def hostile_paths(size):
        return numbered([".deep-qa/" * (size // 9), "/" * size, "../" * (size // 3) + ".deep-qa/scope.yml", "a" * size,
                         ".deep-qa" * (size // 8), "./" * (size // 2)])

    def test_a_hostile_path_is_read_in_linear_time_at_small_sizes(self):       # the default run: 64 KiB against 128 KiB; the full size is below
        assert_linear(self, self.hostile_paths, lambda path: guard.decide({"tool_name": "Write", "tool_input": {"file_path": path}}),
                      small=1 << 16, bound=CPU_LIMIT)

    @slow_only
    def test_a_hostile_path_is_read_in_linear_time(self):                      # DEEP_QA_SLOW=1: one million characters
        for path in self.hostile_paths(1 << 20).values():
            start = time.process_time()
            guard.decide({"tool_name": "Write", "tool_input": {"file_path": path}})
            self.assertLess(time.process_time() - start, CPU_LIMIT)


class Readers(unittest.TestCase):
    def test_new_wrappers_are_denied_like_the_old(self):
        for argv in NEW_WRAPPERS:
            self.assertEqual(decision(shlex.join(argv)), "deny", argv)
        self.assertEqual(decision('su -c "nuclei -u https://shop.example.test" jane'), "deny")
        self.assertEqual(decision("su jane --command='nuclei -u x'"), "deny")
        self.assertEqual(decision("script -qc 'nuclei -u x' /tmp/log"), "deny")
        self.assertEqual(decision("flock /tmp/l -c 'nuclei -u x'"), "deny")
        self.assertEqual(decision("flock -nc 'nuclei -u x' /tmp/l"), "deny")
        self.assertEqual(decision("find . -exec echo {} \\; -exec nuclei -u {} \\;"), "deny")
        self.assertIsNone(decision("su jane"))
        self.assertIsNone(decision("flock /tmp/l echo done"))
        self.assertIsNone(decision("find . -name x -exec echo {} \\;"))

    def test_heredoc_fed_to_a_shell_is_read_as_commands(self):
        self.assertEqual(decision("bash <<'EOF'\nnuclei -u https://shop.example.test\nEOF"), "deny")
        self.assertEqual(decision("bash <<EOF\nk6 run x\nEOF"), "deny")
        self.assertEqual(decision("bash <<EOF\nst run x\nEOF"), "deny")
        self.assertEqual(decision("sudo -n sh -s -- a <<'EOF'\nst run x\nEOF"), "deny")
        self.assertEqual(decision("env A=1 bash <<-EOF\n\tk6 run x\n\tEOF"), "deny")
        self.assertIsNone(decision("bash <<EOF\necho the cats sleep\nEOF"))
        self.assertEqual(decision("bash script.sh <<EOF\nk6 run x\nEOF"), "ask")      # the script's input: text, but a scanner line asks
        self.assertEqual(decision("bash -c 'cat' <<EOF\nk6 run x\nEOF"), "ask")       # and here the input of cat
        self.assertEqual(decision("cat <<EOF | grep x\nst run x\nEOF"), "ask")
        self.assertEqual(decision("sudo -n k6 run x <<EOF\nnotes\nEOF"), "deny")
        self.assertIsNone(decision("bash script.sh <<EOF\nthe cats sleep\nEOF"))

    def test_heredoc_body_naming_a_scanner_asks(self):
        self.assertEqual(decision("cat <<-EOF > run.sh\n\tsqlmap -u x\n\tEOF\necho done"), "ask")
        self.assertEqual(decision('cat <<"EOF"\nnmap x\nEOF'), "ask")
        self.assertEqual(decision("cat <<A <<B\nfirst\nA\nsqlmap x\nB"), "ask")
        self.assertEqual(decision("cat <<EOF\nnuclei -u x"), "ask")                    # unterminated: to the end

    def test_heredoc_body_naming_a_guarded_path_asks(self):
        self.assertEqual(decision("cat <<EOF > x.sh\nrm .deep-qa/scope.yml\nEOF"), "ask")

    def test_heredoc_body_is_not_read_as_commands(self):
        self.assertIsNone(decision("cat <<EOF > notes.txt\nthe cats sleep\nEOF"))
        self.assertIsNone(decision("cat <<<'nuclei is a word here'"))
        self.assertEqual(decision("cat <<EOF\nnotes\nEOF\nnuclei -u x"), "deny")
        self.assertEqual(guard.segments("cat <<EOF | grep x\nk6 run\nEOF\nls"),
                         [["cat", "<<", "EOF"], ["grep", "x"], ["ls"]])
        self.assertEqual(guard.segments("cat <<- 'E O F'\n\tbody\n\tE O F\nls"), [["cat", "<<", "E O F"], ["ls"]])
        self.assertEqual(guard.segments("a <<E; b\nx\nE\nc"), [["a", "<<", "E"], ["b"], ["c"]])

    def test_ambiguous_words_in_text_do_not_ask(self):
        self.assertIsNone(decision('bash -c "echo $(cat notes) st"'))
        self.assertIsNone(decision("echo $(date) st"))
        self.assertIsNone(decision("echo `date` k6"))
        self.assertIsNone(decision('echo "it is zap time"'))

    def test_a_word_after_a_substitution_belongs_to_the_enclosing_command(self):
        self.assertEqual(guard.segments("echo $(cat notes) st"), [["echo", "$", "st"], ["cat", "notes"]])
        self.assertEqual(guard.segments("a $(b $(c) d) e; f"),
                         [["a", "$", "e"], ["b", "$", "d"], ["c"], ["f"]])
        self.assertEqual(guard.segments("(a; b) c"), [["a"], ["b"], ["c"]])
        self.assertEqual(guard.segments("case x in a) k6 run t;; esac"), [["case", "x", "in", "a"], ["k6", "run", "t"], ["esac"]])
        self.assertEqual(decision("case x in a) k6 run t;; esac"), "deny")

    def test_a_scanner_after_a_substitution_is_still_seen(self):
        self.assertEqual(decision("x=$(date) nuclei -u y"), "deny")
        self.assertEqual(decision("sudo $(echo -u qa) nuclei -u y"), "ask")           # the program is the substitution
        self.assertEqual(decision("echo $(nuclei -u y)"), "deny")
        self.assertEqual(decision("cat $(date)>.deep-qa/scope.yml"), "ask")

    def test_an_arithmetic_shift_is_not_a_heredoc(self):
        for scanner in ("k6 run x", "nuclei -u x"):
            self.assertEqual(decision("echo $((1<<3))\n" + scanner), "deny", scanner)
            self.assertEqual(decision("(( x = 1<<3 ))\n" + scanner), "deny", scanner)
            self.assertEqual(decision("echo $(( (1<<3) + 1 ))\n" + scanner), "deny", scanner)
        self.assertEqual(guard.segments("echo $((1<<3))\nls"), [["echo", "$"], ["1", "<<", "3"], ["ls"]])
        self.assertEqual(decision("cat <<EOF\nk6 notes\nEOF"), "ask")                 # a real heredoc still is one: its scanner line asks
        self.assertIsNone(decision("cat <<EOF\nthe cats sleep\nEOF"))

    def test_an_unquoted_heredoc_body_runs_its_substitutions(self):
        for scanner in ("k6 run x", "nuclei -u x"):
            self.assertEqual(decision("cat <<EOF\n$(" + scanner + ")\nEOF"), "deny", scanner)
            self.assertEqual(decision("cat <<EOF\nreport: `" + scanner + "`\nEOF"), "deny", scanner)
            self.assertEqual(decision('cat <<"EOF"\n$(' + scanner + ")\nEOF"), "ask", scanner)    # quoted: text, never run
            self.assertEqual(decision("cat <<'EOF'\n" + scanner + "\nEOF"), "ask", scanner)
        self.assertEqual(decision("cat <<\\EOF\n$(nuclei -u x)\nEOF"), "ask")
        self.assertEqual(decision("cat <<EOF\n$(date) done\nk6 notes\nEOF"), "deny")  # an unquoted body with a substitution is read whole
        self.assertEqual(decision("cat <<EOF\n$(date $(k6 run x))\nEOF"), "deny")
        self.assertIsNone(decision("cat <<EOF\n$(date) done\nthe cats sleep\nEOF"))

    def test_a_quote_inside_a_substitution_does_not_end_it(self):
        for scanner in ("k6 run x", "nuclei -u x", "st run x"):
            for quoted in ("\")\"", "')'", "\"(\""):
                self.assertEqual(decision("cat <<EOF\n$(echo " + quoted + " ; " + scanner + ")\nEOF"), "deny", (quoted, scanner))
                self.assertEqual(decision("cat <<EOF\n`echo " + quoted + " ; " + scanner + "`\nEOF"), "deny", (quoted, scanner))

    def test_redirects_with_an_ampersand_stay_in_their_command(self):
        self.assertEqual(guard.segments("bash 2>&1 <<EOF\nk6 run x\nEOF"),
                         [["bash", "2", ">", "1", "<<", "EOF"], ["k6", "run", "x"]])             # the shell's script, read as commands
        self.assertEqual(guard.segments("a &> b"), [["a", ">", "b"]])
        self.assertEqual(guard.segments("a &>> b"), [["a", ">>", "b"]])
        self.assertEqual(guard.segments("a >& b"), [["a", ">", "b"]])
        self.assertEqual(guard.segments("a <&3 c"), [["a", "<", "3", "c"]])
        self.assertEqual(guard.segments("a 2>&1; b & c |& d"), [["a", "2", ">", "1"], ["b"], ["c"], ["d"]])
        self.assertTrue(guard.touches_guarded_state("cat x >& .deep-qa/scope.yml"))
        self.assertTrue(guard.touches_guarded_state("cat x &>> .deep-qa/scope.yml"))
        for scanner in ("k6 run x", "nuclei -u x", "st run x"):
            for redirects in ("2>&1", ">/dev/null 2>&1", "&>/dev/null", "&> out.log", "2>&1 >/dev/null", "<&0"):
                for shell in ("bash", "sh -s", "sudo -n bash"):
                    self.assertEqual(decision(shell + " " + redirects + " <<EOF\n" + scanner + "\nEOF"), "deny",
                                     (shell, redirects, scanner))
                    self.assertEqual(decision(shell + " " + redirects + " <<'EOF'\n" + scanner + "\nEOF"), "deny")
        self.assertIsNone(decision("bash 2>&1 <<EOF\necho the cats sleep\nEOF"))
        self.assertEqual(decision("bash script.sh 2>&1 <<EOF\nk6 run x\nEOF"), "ask")

    def test_a_misread_heredoc_never_hides_a_scanner(self):
        shapes = ("echo $[1<<3]\n@", "echo ${x:1<<3}\n@", "a[1<<3]=5\n@", "echo hi # <<X\n@", "cat <<EOF | bash\n@\nEOF",
                  "echo $((1<<3))\n@", "(( x = 1<<3 ))\n@", "echo \"<<X\"\n@", "echo a <<X b\n@")
        for shape in shapes:
            for scanner in ("k6 run x", "nuclei -u x", "st run x", "sqlmap -u x"):
                self.assertIn(decision(shape.replace("@", scanner)), ("deny", "ask"), (shape, scanner))
        self.assertEqual(decision("echo hi # <<X\nk6 run x"), "deny")
        self.assertEqual(decision("echo hi # <<X\nnuclei -u x"), "deny")

    def test_a_comment_starts_at_a_word_and_ends_at_the_line(self):
        self.assertEqual(guard.segments("echo a#b # c d\nls"), [["echo", "a#b"], ["ls"]])
        self.assertEqual(guard.segments("echo '#' \"#\" \\# $#"), [["echo", "#", "#", "#", "$#"]])
        self.assertEqual(guard.segments("echo ${#x} a;#c\nls"), [["echo", "${#x}", "a"], ["ls"]])
        self.assertIsNone(decision("echo hi # nuclei\nls"))

    def test_a_hash_inside_a_word_is_not_a_comment(self):                      # ruling T4-r5
        shapes = ("echo $(date)#x; @", "echo `date`#x; @", "echo $((1))#x; @", "echo $(date)# y; @", "echo \"a\"#b; @",
                  "echo 'a'#b; @", "echo ${x}#b; @", "echo $[1]#b; @", "cat <(date)#x; @", "echo \\#x; @", "echo $#; @",
                  "echo ${#x}; @", "x=#; @", "echo a#b; @", "echo $'a'#b; @", "echo (a)#b; @")
        for shape in shapes:
            for scanner in ("k6 run x", "nuclei -u x"):
                self.assertEqual(decision(shape.replace("@", scanner)), "deny", (shape, scanner))
        self.assertEqual(decision("echo hi # <<X\nk6 run x"), "deny")
        self.assertEqual(decision("echo $(date) # <<X\nk6 run x"), "deny")
        self.assertEqual(decision("a;# c\nk6 run x"), "deny")
        self.assertEqual(guard.segments("a # b ; c"), [["a"]])
        self.assertEqual(guard.segments("echo $(date)#x; c"), [["echo", "$", "#x"], ["date"], ["c"]])
        self.assertEqual(guard.segments("a |#c\nb >#c\nd"), [["a"], ["b", ">"], ["d"]])
        self.assertEqual(guard.segments("#c\nb"), [["b"]])

    def test_a_hash_after_a_subshell_is_a_comment(self):                         # ruling T4-r6 (a)
        shapes = ("(echo a)#'\n@", "(echo a)# it's\n@", "(echo a)#\\\n@", "((1))#'\n@", "echo a | (cat)#'\n@",
                  "case a in a)#'\n@\n;; esac", "(echo a)#\"\n@", "(echo a)#`\n@", "echo a; (cat)#'\n@",
                  "if (cat)#'\n@\nthen :; fi", "((1))#\\\n@")
        for shape in shapes:
            for scanner in ("k6 run x", "st run x", "nuclei -u x"):
                self.assertEqual(decision(shape.replace("@", scanner)), "deny", (shape, scanner))
        # the closers of `$(`, `$((`, `<(`, `>(` and a backtick pair end no word: the `#` after them is literal
        for shape in ("echo $(date)#x; @", "echo $((1))#x; @", "echo <(date)#x; @", "echo >(date)#x; @", "echo `date`#x; @",
                      "echo (a)#b; @", "x=(a b)#c; @"):
            for scanner in ("k6 run x", "st run x", "nuclei -u x"):
                self.assertEqual(decision(shape.replace("@", scanner)), "deny", (shape, scanner))
        for scanner in ("k6 run x", "st run x", "nuclei -u x"):                    # after an opener the reader does not tell: ask at worst
            self.assertIn(decision("(#'\n%s\n)" % scanner), ("ask", "deny"), scanner)
            self.assertIn(decision("echo `(a)#`; " + scanner), ("ask", "deny"), scanner)     # a comment in backticks ends at the backtick
            self.assertIn(decision("echo `$(#`# ; " + scanner), ("ask", "deny"), scanner)
        self.assertEqual(guard.segments("(echo a)#'\nb"), [["echo", "a"], ["b"]])
        self.assertEqual(guard.segments("case a in a)#c\nb"), [["case", "a", "in", "a"], ["b"]])

    def test_an_extglob_group_after_a_bang_continues_the_word(self):
        # with extglob on, `!(pat)` is one word, so the `#` after its `)` is literal and the scanner on the line runs
        shapes = ("shopt -s extglob\n!(a)#b; @", "shopt -s extglob\n{ !(a)#b; @; }",
                  "shopt -s extglob\nif !(a)#b; @; then :; fi", "shopt -s extglob\n! !(a)#b; @")
        for shape in shapes:
            for scanner in ("k6 run x", "st run x", "nuclei -u x"):
                self.assertEqual(decision(shape.replace("@", scanner)), "deny", (shape, scanner))
        # a blank after `!`, or `time`, makes a real subshell: the `#` after its `)` starts a comment
        for shape in ("! (echo a)#'\n@", "time (echo a)#'\n@", "time(echo a)#'\n@", "! (echo a)#\\\n@"):
            for scanner in ("k6 run x", "st run x", "nuclei -u x"):
                self.assertEqual(decision(shape.replace("@", scanner)), "deny", (shape, scanner))
        self.assertEqual(guard.segments("!(a)#b; c"), [["!"], ["a"], ["#b"], ["c"]])
        self.assertEqual(guard.segments("! (a)#b; c"), [["!"], ["a"]])

    def test_text_the_reader_cannot_finish_asks_when_a_line_starts_with_a_scanner(self):   # ruling T4-r6 (b)
        for shape in ("echo 'x\n@", "echo \"x\n@", "echo $'x\n@", "echo x\\\n@\"",
                      "echo 'x\n  sudo @", "echo 'x\nenv A=1 timeout 5 @"):
            for scanner, wanted in (("k6 run x", ("ask",)), ("st run x", ("ask",)), ("nuclei -u x", ("ask", "deny"))):
                command = shape.replace("@", scanner)
                self.assertIn(decision(command), wanted, command)
        self.assertEqual(decision("echo 'x\nk6 run x"), "ask")
        self.assertEqual(decision("echo \"x\nst run x"), "ask")
        self.assertEqual(decision("echo x\\"), None)
        for shape in ("echo $(echo x\n@", "echo `echo x\n@", "(echo x\n@", "echo $((1\n@"):    # a group left open: bash refuses it
            for scanner in ("k6 run x", "st run x", "nuclei -u x"):
                self.assertIn(decision(shape.replace("@", scanner)), ("ask", "deny"), (shape, scanner))
        self.assertEqual(decision("k6 run x\necho 'x"), "deny")                          # T4-p2: the segment read before the stop keeps its decision
        self.assertEqual(decision("echo 'a\nrun k6 here"), "ask")                # T4-p2: the unread text asks on any name, ambiguous too
        self.assertEqual(decision("echo it\\'s fine"), None)
        self.assertEqual(decision("echo 'x\nthe cats sleep"), "ask")
        self.assertEqual(decision("echo the cats sleep; echo 'x"), None)          # read before the stop: an ambiguous word is a word

    def test_every_body_line_that_starts_with_a_scanner_asks(self):
        self.assertEqual(decision("cat <<EOF\nnotes\n  \tk6 run x\nEOF"), "ask")
        self.assertEqual(decision("cat <<'EOF'\nnotes\nsudo st run x\nEOF"), "ask")
        self.assertEqual(decision("cat <<'EOF'\nenv A=1 timeout 5 k6 run x\nEOF"), "ask")
        self.assertEqual(decision("cat <<'EOF'\nk6 run \"unclosed\nEOF"), "ask")
        self.assertEqual(decision("cat <<'EOF'\nrun nuclei here\nEOF"), "ask")          # a distinctive name anywhere asks
        self.assertIsNone(decision("cat <<'EOF'\nrun k6 here\nthe cats sleep\nEOF"))

    @staticmethod
    def hostile_heredocs(size):
        big = 8 * size                             # the runs of one character keep 1 MiB at the full size (128 KiB of phrases)
        return numbered(("cat <<E\n" * (size // 8), "cat <<E\n" + "x\n" * size, "<<E " * (size // 4) + "\n" + "x\n" * 1000,
                        "$(" * (size // 2) + ")" * (size // 2), "$(a) b " * (size // 7), "`a` b " * (size // 6),
                        ")" * big, "(" * big, "cat <<E\n" + "E\n" * (size // 2),
                        "bash <<E\n" + "$(a " * (size // 4), "bash <<E\n" + "`a` " * (size // 4),
                        "cat <<E\n" + "$(" * (size // 2), "$((" * (size // 3) + "<<E\n" * 100,
                        "bash 2>&1 <<E\n" * (size // 16), "2>&1 " * (size // 5) + "&> " * (size // 3), "&>" * big,
                        "# <<X\n" * (size // 6), "#" * big, "a #" * (size // 3), "echo hi # " + "<<X " * (size // 4) + "\nk6",
                        "cat <<E\n" + "k6 run x\n" * (size // 9), "cat <<'E'\n" + "sudo st run x\n" * (size // 14),
                        "cat <<'E'\n" + "k6 run 'x\n" * (size // 11), "cat <<E\n$(x)\n" + "k6 run x\n" * (size // 9),
                        "$(a)#" * (size // 5) + "; k6", "`a`#" * (size // 4), "$((1))#" * (size // 7), "\"a\"#" * (size // 4),
                        "<(a)#" * (size // 5), "a;#" * (size // 3), "a #" * (size // 3) + "\nk6", "${#x}#" * (size // 6),
                        "cat <<'E'\n" + "echo k6\n" * (size // 8), "cat <<'E'\n" + "echo st 'x\n" * (size // 11),
                        "(a)#'\n" * (size // 6) + "k6", "((1))#'\n" * (size // 8) + "k6", "case a in a)#'\n" * (size // 14),
                        "echo 'x\n" + "k6 run x\n" * (size // 9), "echo $(x\n" + "st run x\n" * (size // 9),
                        "(a)#`\n" * (size // 6), "((" * (size // 2) + "#'\nk6", "a)#'\n" * (size // 5),
                        "echo '" + "k6 run 'x\n" * (size // 11), "x\n" * size + "echo '",
                        "(" * size + "\n#" * size, "`" + "(" * size + "\n#" * size, "`(a)#`" * (size // 6),
                        "a)#" * (size // 3), ")" * size + "#'\nk6", "(a)#\n" * (size // 5) + "k6 run 'x",
                        "!(a)#b; " * (size // 8) + "k6", "! !(a)#'\n" * (size // 9) + "k6", "!(" * (size // 2) + "#'\nk6",
                        "! (a)#'\n" * (size // 8) + "k6", "time (a)#'\n" * (size // 11) + "k6", "!" * size + "(a)#'\nk6",
                        "k6 run x; " * (size // 10) + "echo 'x", "echo a; " * (size // 8) + "echo 'x k6 " * 100, "a;>" * (size // 3),
                        ">o " * (size // 3) + "k6", "2>&1 " * (size // 5) + "k6", "env >o " * 40 + "2>&1 x " * (size // 7) + "k6",
                        "timeout 5 2>o " * 30 + "x " * size, "npx >o " * size, "sudo 3>&1 " * (size // 10),
                        "python3 codify.py write " + "--yes " * size, "python3 codify.py --root " * (size // 25),
                        "cat <<E\n" + "python3 codify.py write --yes\n" * (size // 31), "\\" * size, "echo '" + "\\" * size,
                        "playwright-cli " * (size // 15), "npx @playwright/cli " * (size // 20)))

    def test_hostile_heredocs_and_substitutions_are_read_in_linear_time_at_small_sizes(self):   # the default run: 8 KiB against 16 KiB of phrases; the full size is below
        assert_linear(self, self.hostile_heredocs, lambda command: guard.decide({"tool_name": "Bash", "tool_input": {"command": command}}),
                      small=1 << 13, bound=CPU_LIMIT)

    @slow_only
    def test_hostile_heredocs_and_substitutions_are_read_in_linear_time(self):                  # DEEP_QA_SLOW=1: 128 KiB of phrases, 1 MiB of one character
        for command in self.hostile_heredocs(1 << 17).values():
            start = time.process_time()
            guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
            self.assertLess(time.process_time() - start, CPU_LIMIT)


class TokenizerSplit(unittest.TestCase):                                       # LEDGER:411
    """The tokenizer is `hooks/hook_tokens.py`, loaded by its file path next to `guard.py`."""

    def hook(self, files, command="nuclei -u http://x.example.test", cwd=None, env=None):
        folder = make_project(self, {})
        (folder / "hooks").mkdir()
        for name in files:
            shutil.copy(str(HOOKS / name), str(folder / "hooks" / name))
        event = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}})
        merged = dict(os.environ)
        merged.update(env or {})
        return subprocess.run([sys.executable, "-B", str(folder / "hooks/guard.py")], input=event, text=True, capture_output=True,
                              cwd=str(cwd or folder), env=merged, timeout=30), folder

    def test_the_split_files_work_together_from_any_folder(self):
        done, folder = self.hook(("guard.py", "hook_tokens.py"), cwd=make_project(self, {}))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(done.stderr, "")

    def test_a_missing_tokenizer_fails_open(self):
        done, _folder = self.hook(("guard.py",))
        self.assertEqual((done.returncode, done.stdout), (0, ""))
        self.assertIn("could not load hook_tokens.py", done.stderr)

    def test_a_damaged_tokenizer_fails_open(self):
        for damage in ("def broken(:\n", "raise RuntimeError('x')\n", ""):
            folder = make_project(self, {"hooks/hook_tokens.py": damage})
            shutil.copy(str(HOOKS / "guard.py"), str(folder / "hooks/guard.py"))
            event = json.dumps({"tool_name": "Bash", "tool_input": {"command": "nuclei -u http://x.example.test"}})
            done = subprocess.run([sys.executable, "-B", str(folder / "hooks/guard.py")], input=event, text=True,
                                  capture_output=True, timeout=30)
            self.assertEqual((done.returncode, done.stdout), (0, ""), damage)
            self.assertIn("allowing the call", done.stderr, damage)

    def test_a_tokenizer_elsewhere_on_the_path_never_takes_its_place(self):
        decoy = make_project(self, {"hook_tokens.py": "raise SystemExit(7)\n"})
        done, _folder = self.hook(("guard.py", "hook_tokens.py"), cwd=decoy,
                                  env={"PYTHONPATH": str(decoy), "PYTHONSAFEPATH": ""})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_the_hook_still_imports_nothing_from_the_plugin_and_is_in_shell_form(self):
        text = (HOOKS / "guard.py").read_text()
        for name in ("qa_guard", "tools", "masking", "cmdline", "provision", "scanrun"):
            self.assertNotRegex(text, r"(?m)^\s*(import|from)\s+%s\b" % name)
        for name in ("hook_tokens",):
            self.assertNotRegex(text, r"(?m)^\s*(import|from)\s+%s\b" % name)       # loaded by path, not through sys.path
        tokens = (HOOKS / "hook_tokens.py").read_text()
        self.assertNotRegex(tokens, r"(?m)^\s*(import|from)\s+(?!re\b|time\b|typing\b|__future__\b)")
        self.assertEqual(sorted(p.name for p in HOOKS.iterdir() if p.is_file()), ["guard.py", "hook_tokens.py", "hooks.json"])

    def test_the_split_moves_no_behaviour(self):
        words, extras, bodies, unclosed, rest = hook_tokens().split("A=1 env nuclei -u x; echo $(date) st <<EOF\nbody\nEOF\n", [10 ** 6])
        self.assertEqual(words[0], ["A=1", "env", "nuclei", "-u", "x"])
        self.assertEqual(bodies[0][0], "body\n")
        self.assertEqual((unclosed, rest), (False, None))
        self.assertEqual(hook_tokens().split_words("a 'b c' \"d e\" f\\ g"), ["a", "b c", "d e", "f g"])
        with self.assertRaises(hook_tokens().Syntax):
            hook_tokens().split_words("a 'b")
        with self.assertRaises(hook_tokens().Budget):
            hook_tokens().split("x" * 100, [10])


def hook_tokens():
    return guard._tokens


class FixRound1(unittest.TestCase):                                             # task 14 review: the hook-side relaxations
    SIZE = 1 << 17

    @staticmethod
    def relaxation_cases(size):
        return {
            "dash v dots": "/" + "-v." * (size // 3) + " ; nuclei -u http://t.example.test",
            "dash v dots, unclosed quote": "echo '" + "-v." * (size // 3),
            "dash v with slashes after a docker run": "docker run " + "-v a/b " * (size // 7) + "img 'x",
            "docker run options": "docker run " + "-v. " * (size // 4) + "img nuclei 'x",
            "dash v dots after docker": "docker run -v" + ".-v" * (size // 3) + " 'x",
            "importer words": "python3 dast_import.py " + "nuclei " * (size // 7) + "'x",
            "importer repeated": "python3 dast_import.py x; " * (size // 25) + "nuclei 'x",
            "importer names": "dast_import.py " * (size // 15) + "'x",
            "docker repeated": "docker run -v a:/b img; " * (size // 24) + "'x",
        }

    def test_the_text_scan_relaxations_are_linear_on_hostile_input_at_small_sizes(self):         # C1, the default run: 16 KiB against 32 KiB; the full size is below
        assert_linear(self, self.relaxation_cases, lambda command: guard.decide({"tool_name": "Bash", "tool_input": {"command": command}}),
                      small=LINEAR_SMALL, bound=CPU_LIMIT, floor=LINEAR_FLOOR)

    @slow_only
    def test_the_text_scan_relaxations_are_linear_on_hostile_input(self):          # C1, DEEP_QA_SLOW=1: 128 KiB
        for name, command in self.relaxation_cases(self.SIZE).items():
            start = time.process_time()
            guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
            self.assertLess(time.process_time() - start, CPU_LIMIT, name)

    def test_a_long_command_with_a_scanner_is_decided_inside_the_hooks_timeout(self):   # C1: the real hook, 10 s
        command = "echo /" + "-v." * 40000 + " ; nuclei -u http://t.example.test"
        event = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}})
        start = time.monotonic()
        done = subprocess.run([sys.executable, "-B", str(HOOKS / "guard.py")], input=event, text=True, capture_output=True, timeout=30)
        self.assertLess(time.monotonic() - start, 5.0)
        self.assertEqual(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_module_that_reads_standard_input_is_a_stdin_reader(self):           # C3
        run = "import os; os.system('nuclei -u http://t.example.test')"
        for command in ('echo "%s" | python3 -m code' % run, 'python3 -m code <<< "%s"' % run, 'echo "%s" | python3 -m pdb /dev/null' % run,
                        'echo "%s" | python3 -m code -cfoo' % run, 'python3 -m code -cx <<< "%s"' % run,
                        'echo "%s" | python3 -I -m code' % run, 'echo nuclei | python3 -m runpy x', 'printf nuclei | python3 -m provision status'):
            self.assertEqual(decision(command), "ask", command)
        for command in ("echo nuclei | python3 -m json.tool", "python3 -m json.tool <<< nuclei", "echo nuclei | python3 -m json.tool --indent 2",
                        "echo nuclei | python3 -c 'print(1)'", "echo nuclei | python3 x.py", "echo nuclei | python3 -m JSON.TOOL"):
            self.assertIsNone(decision(command), command)

    def test_the_file_run_directly_is_a_driver(self):                              # item 6
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        for cmd in ("./node_modules/@playwright/cli/playwright-cli.js open http://x", "/tmp/pw/playwright-cli.mjs snapshot",
                    "env A=1 ./playwright-cli.cjs open x", "sudo -n ./playwright-cli.js open x", "PWDEBUG=1 ./Playwright-CLI.JS open x"):
            out = decide_bash(cmd, cwd=root)
            self.assertEqual((permission(out), reason(out)), ("ask", DRIVER_MESSAGE), cmd)
        for cmd in ("cat playwright-cli.js", "ls ./node_modules/@playwright/cli/playwright-cli.js", "./my-playwright-cli.js open x",
                    "./playwright-cli.json open x"):
            self.assertIsNone(decide_bash(cmd, cwd=root), cmd)
        self.assertIsNone(decide_bash("./playwright-cli.js open x", cwd=make_project(self, {})))

    def test_the_cache_folder_cannot_be_removed_or_moved_without_asking(self):     # item 7
        for command in ("rm -rf .deep-qa/cache", "rm -rf .deep-qa/cache/", "rm -rf .deep-qa/cache/b*", "rm -rf .deep-qa/cache/bucke?s",
                        "rm -rf .deep-qa/cache/[b]uckets", "mv .deep-qa/cache /tmp/gone", "mv .deep-qa/cache/buckets /tmp/gone",
                        "cd .deep-qa/cache && rm -rf buckets", "cd .deep-qa && rm -rf cache", "rm -rf '.deep-qa/cache'",
                        "rm -rf ./.deep-qa/x/../cache", "rm -rf /tmp/p/.DEEP-QA/Cache", "find .deep-qa/cache -delete",
                        "rm -rf .deep-qa", "mv .deep-qa /tmp/gone", "rm -rf .deep-qa/c*", "rm -rf .deep-qa/cache/o*",
                        "git rm -r .deep-qa/cache", "ln -sfn /tmp/qa-sample .deep-qa/cache", "rsync -a --delete /tmp/empty/ .deep-qa/cache/"):
            self.assertEqual(decision(command), "ask", command)
        for command in ("ls .deep-qa/cache", "cat .deep-qa/cache/doctor.json", "grep x .deep-qa/cache/surfaces.json",
                        "rm -rf .deep-qa/cache-old", "rm .deep-qa/cache/surfaces.json", "rm -rf .deep-qa/other", "ls .deep-qa/cache/buckets"):
            self.assertIsNone(decision(command), command)
        self.assertEqual(write_decision("Write", file_path=".deep-qa/cache"), "ask")
        self.assertIsNone(write_decision("Write", file_path=".deep-qa/cache/doctor.json"))


class FixRound2(unittest.TestCase):                                             # task 14 re-review: root-cause rulings (a) to (e)
    SIZE = 1 << 17
    UNDER_A_PREFIX = ("/usr/bin/time -o {i} nuclei -u http://t.example.test", "env -u {i} nuclei -u http://t.example.test",
                      "exec -a {i} nuclei -u http://t.example.test", "sudo -u {i} nuclei -u http://t.example.test",
                      "sudo -g {i} nuclei -u http://t.example.test", "env -C {i} nuclei -u http://t.example.test",
                      "env -S {i} nuclei -u http://t.example.test", "time -f {i} nuclei -u http://t.example.test",
                      "uv run --with {i} nuclei -u http://t.example.test", "doas -u {i} nuclei -u http://t.example.test")

    def test_no_relaxation_inside_a_string_fed_to_a_shell(self):                     # (a) C2-a
        for inner in self.UNDER_A_PREFIX:
            inner = inner.format(i="dast_import.py")
            for command in ("echo '%s' | sh" % inner, "cat <<EOF | sh\n%s\nEOF" % inner, "echo '%s' | bash" % inner):
                self.assertEqual(decision(command), "ask", command)
            for command in ("bash <<< '%s'" % inner, "bash -c '%s | sh'" % inner):      # read as commands by the tokenizer: denied outright
                if "env -S" not in inner:                      # (`env -S dast_import.py nuclei ...` really runs the importer, with arguments)
                    self.assertEqual(decision(command), "deny", command)
        # the same words as a top-level command are read as commands, and denied
        for inner in self.UNDER_A_PREFIX:
            if "env -S" not in inner:
                self.assertEqual(decision(inner.format(i="dast_import.py") + " | sh"), "deny", inner)

    def test_no_importer_word_hides_a_scanner_from_a_pipe_into_a_shell(self):         # (a), narrowed by fix round 4, ruling 1
        d = real("dast_import.py")
        for command in ("python3 %s --tool nuclei | bash" % d, "env A=1 python3 -B %s --tool zap | sh" % d,
                        "env -u X python3 %s --tool nuclei | sh" % d, "sudo -u qa python3 %s --tool zap | sh" % d,
                        "time -f x python3 %s --tool zap | sh" % d, "uv run --with x %s --tool zap | sh" % d,
                        "env -u dast_import.py python3 x.py --tool nuclei | sh", "echo dast_import.py --tool nuclei | sh",
                        "python3 -c 'print(1)' dast_import.py nuclei | sh"):
            self.assertEqual(decision(command), "ask", command)
        for command in ("python3 %s --tool x | bash" % d, "python3 %s --run R --dir out | sh" % d):       # a pipe into a shell with no scanner word asks nothing
            self.assertIsNone(decision(command), command)

    def test_every_typed_escape_of_a_line_break_or_a_semicolon_breaks_a_scan(self):  # (d) C2-b
        for brk in ("\\n", "\\x0a", "\\x0A", "\\012", "\\u000a", "\\073", "\\x3b", "\\x3B", "\\u003b", "\\t", "\\r", "\\U0000000a",
                    "\\0", "\\v"):
            for head in ("python3 dast_import.py x", "dast_import.py x", "docker run -v a:/b img", "echo a"):
                for command in ("printf '%s%snuclei -u http://t.example.test' | sh" % (head, brk),
                                "echo -e '%s%snuclei -u http://t.example.test' | sh" % (head, brk),
                                "echo $'%s%snuclei -u http://t.example.test' | sh" % (head, brk)):
                    self.assertEqual(decision(command), "ask", command)
        self.assertEqual(decision("printf 'python3 dast_import.py x\\nnuclei -u http://t' | sh"), "ask")
        self.assertEqual(decision("printf 'docker run -v a:/b img\\x0anuclei -u http://t' | sh"), "ask")
        self.assertIsNone(decision("printf 'a\\nb' | sh"))                                  # an escape alone is no scanner

    def test_grouped_python_flags_ending_in_m_make_the_next_word_a_module(self):     # (c) C3-a
        run = "import os; os.system('nuclei -u http://t.example.test')"
        for flags in ("-Im", "-Bm", "-uBm", "-Ebm", "-sm", "-OOm", "-vm", "-qm", "-Wignore -m", "-W ignore -m", "-X dev -Im", "-m",
                      "-Imcode", "-Bmcode"):
            word = " code" if not flags.endswith("code") else ""
            for command in ('echo "%s" | python3 %s%s' % (run, flags, word), 'python3 %s%s <<< "%s"' % (flags, word, run),
                            'echo "%s" | sudo -n python3.12 %s%s' % (run, flags, word)):
                self.assertEqual(decision(command), "ask", command)
        for command in ('echo "%s" | uv run -m code' % run, 'echo "%s" | uv run --python 3.12 -m code' % run,
                        'echo "%s" | uv run --module code' % run, 'uv run -m code <<< "%s"' % run):
            self.assertEqual(decision(command), "ask", command)
        for command in ("echo nuclei | python3 -Im json.tool", "echo nuclei | python3 -Bm json.tool", "echo nuclei | uv run -m json.tool",
                        "python3 -Im json.tool <<< nuclei", "echo nuclei | python3 -OOm json.tool --indent 2"):
            self.assertIsNone(decision(command), command)
        # the cluster grammar: a cluster with `c` is code, `W` and `X` take a value, and a module is a consent script as before
        self.assertEqual(guard._python(["python3", "-Im", "code"], 0)[1:], (2, "code"))
        self.assertEqual(guard._python(["python3", "-Imcode"], 0)[1:], (1, "code"))
        self.assertEqual(guard._python(["python3", "-Wm", "x.py"], 0)[1:], (2, None))        # `m` is the value of -W
        self.assertEqual(guard._python(["python3", "-Ic", "x"], 0)[1:], (None, None))
        self.assertEqual(guard._python(["python3", "-W", "ignore", "x.py"], 0)[1:], (3, None))
        self.assertEqual(decision("python3 -Im codify write --yes"), "ask")
        self.assertEqual(decision("python3 -sm provision install --yes"), "ask")

    def test_a_glob_that_is_long_or_unclosed_counts_as_matching(self):               # (b) N1
        for command in ("rm -rf .deep-qa/[[[[", "rm -rf .deep-qa/cache/[[[[", "rm -rf .deep-qa/[a-", "rm -rf .deep-qa/cache/b[u",
                        "rm -rf .deep-qa/" + "x*" * 33, "rm -rf .deep-qa/cache/" + "?" * 65, "rm -rf .deep-qa/" + "[" * 5000):
            self.assertEqual(decision(command), "ask", command)
        for command in ("rm -rf .deep-qa/x*y", "rm -rf .deep-qa/cache/x*y", "rm -rf .deep-qa/zz[ab]", "ls .deep-qa/[[[["):
            self.assertIsNone(decision(command), command)
        self.assertEqual(decision("rm -rf .deep-qa/cache/b*"), "ask")
        self.assertEqual(decision("rm -rf .deep-qa/c*"), "ask")

    @staticmethod
    def bracket_cases(size):
        return {
                "state folder brackets": "echo .deep-qa/" + "[" * (size // 2), "cache folder brackets": "echo .deep-qa/cache/" + "[" * (size // 2),
                "brackets after a scanner": "nuclei -u http://t.example.test; echo .deep-qa/" + "[" * (size // 2),
                "brackets before a scanner": "echo .deep-qa/" + "[" * (size // 2) + " ; nuclei -u http://t.example.test",
                "closed bracket runs": "echo .deep-qa/" + "[x]" * (size // 6), "bracket pairs": "echo .deep-qa/cache/" + "[[]" * (size // 6),
                "question marks": "rm -rf .deep-qa/cache/" + "?" * (size // 2), "stars": "rm -rf .deep-qa/" + "*[" * (size // 4),
                "many bracket words": "rm .deep-qa/[[[ " * (size // 16)}

    def test_bracket_runs_in_a_guarded_path_are_read_in_linear_time_at_small_sizes(self):        # (b) N1, the default run: 16 KiB against 32 KiB; the full size is below
        def run(command):
            guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
            guard.decide({"tool_name": "Write", "tool_input": {"file_path": command.split(" ")[-1] if " " in command else command}})
        assert_linear(self, self.bracket_cases, run, small=LINEAR_SMALL, bound=CPU_LIMIT, floor=LINEAR_FLOOR)

    @slow_only
    def test_bracket_runs_in_a_guarded_path_are_read_in_linear_time(self):           # (b) N1, DEEP_QA_SLOW=1: 128 KiB, at the size of the linear-time tests
        for name, command in self.bracket_cases(self.SIZE).items():
            start = time.process_time()
            guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
            self.assertLess(time.process_time() - start, CPU_LIMIT, name)
            start = time.process_time()
            guard.decide({"tool_name": "Write", "tool_input": {"file_path": command.split(" ")[-1] if " " in command else command}})
            self.assertLess(time.process_time() - start, CPU_LIMIT, name)

    def test_the_real_hook_decides_a_bracket_run_inside_its_timeout(self):           # (b) N1, the proof that failed open at 13.7 s
        for command, want in (("echo 'nuclei -u http://t.example.test' | sh; echo .deep-qa/" + "[" * 25000, {"deny", "ask"}),
                              ("echo .deep-qa/cache/" + "[" * 25000 + "; nuclei -u http://t.example.test", {"deny"}),
                              ("echo .deep-qa/" + "[" * 25000, {"ask"})):
            event = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}})
            start = time.monotonic()
            done = subprocess.run([sys.executable, "-B", str(HOOKS / "guard.py")], input=event, text=True, capture_output=True, timeout=30)
            self.assertLess(time.monotonic() - start, 5.0, command[:40])
            self.assertIn(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"], want, command[:60])


class FixRound3(unittest.TestCase):                                             # task 14 re-review 2: decode, do not delete
    SIZE = 1 << 17
    NAMES = ("nuclei", "nmap", "nikto", "ffuf", "feroxbuster", "vegeta", "wfuzz", "wapiti", "masscan", "sqlmap", "gobuster", "dalfox", "hydra")

    def test_a_backslash_before_a_scanner_name_still_asks(self):                      # the regression: `\nuclei` lost its first letter
        for name in self.NAMES:
            for template in ("echo '\\%s -u http://t.example.test' | sh", "printf %%s '\\%s -u http://t.example.test' | bash",
                             'echo "\\%s -u http://t.example.test" | sh', "cat <<EOF | sh\n\\%s -u http://t.example.test\nEOF",
                             "cat <<'EOF' | sh\n\\%s -u http://t.example.test\nEOF", "python3 -c 'print(\"\\%s -u http://t\")' | sh",
                             "echo 'a;\\%s -u http://t.example.test' | sh", "echo '\\\\%s -u http://t.example.test' | sh",
                             "echo \\%s -u http://t.example.test | sh"):
                command = template % name
                self.assertEqual(decision(command), "ask", command)

    def test_the_decoder_follows_the_shells_escape_rules(self):
        decode = guard._decode_escapes
        for text, echo, printf in (
                ("a\\nb", "a\nb", "a\nb"), ("a\\tb\\rc", "a\tb\rc", "a\tb\rc"), ("\\a\\b\\e\\E\\f\\v", "\a\b\x1b\x1b\f\v", "\a\b\x1b\x1b\f\v"),
                ("x\\\\y", "x\\y", "x\\y"), ("\\'\\\"", "'\"", "'\""), ("\\x41\\x4a\\x4", "AJ\x04", "AJ\x04"),
                ("\\u41\\u0041", "AA", "AA"), ("\\U41\\U00000041", "AA", "AA"), ("\\ua", "\n", "\n"), ("\\U0a", "\n", "\n"),
                ("\\012", "\n", "\n"), ("\\0012", "\n", "\x012"), ("\\073", ";", ";"), ("\\0073", ";", "\x073"), ("\\101", "\\101", "A"),
                ("\\0", " ", " "), ("\\q\\z", "\\q\\z", "\\q\\z"), ("trailing\\", "trailing\\", "trailing\\"),
                ("\\nuclei", "\nuclei", "\nuclei"), ("\\U110000", " ", " "), ("\\xZ", "\\xZ", "\\xZ")):
            self.assertEqual(decode(text, "echo"), echo, ("echo", text))
            self.assertEqual(decode(text, "printf"), printf, ("printf", text))
        self.assertEqual(decode("no escapes", "echo"), "no escapes")

    def test_every_hex_and_octal_length_of_an_escaped_break_asks(self):                # C2-b: bash and dash run all of these
        run = "nuclei -u http://t.example.test"
        for command in ("echo -e 'x\\0012%s' | bash", "printf %%b 'x\\0012%s' | bash", "echo -e 'x\\u0a%s' | bash", "echo -e 'x\\ua%s' | bash",
                        "printf 'x\\u0a%s' | bash", "printf 'x\\U0a%s' | bash", "echo -e 'x\\Ua%s' | bash", "echo -e 'x\\0073%s' | bash",
                        "cat <<'EOF' | bash\nx\\0012%s\nEOF", "cat <<'EOF' | bash\nx\\U0000000a%s\nEOF", "printf 'x\\012%s' | sh",
                        "printf 'x\\73%s' | sh", "echo -e 'x\\x3b%s' | sh", "printf 'x\\u000a%s' | sh",
                        "printf 'x\\0%s' | sh", "printf 'x\\0073%s' | sh"):
            self.assertEqual(decision(command % run), "ask", command)
        self.assertIsNone(decision("printf 'x\\012y\\073z' | sh"))
        self.assertIsNone(decision("echo -e 'x\\x3y\\00073z' | sh"))                  # a control character is not a break

    @staticmethod
    def decoded_cases(size):
        return {
                "backslashes": "echo '" + "\\" * (size * 4) + "' | sh", "hex escapes": "echo '" + "\\x" * (size // 2) + "' | sh",
                "unicode escapes": "echo '" + "\\u0" * (size // 3) + "' | sh", "wide unicode": "echo '" + "\\U" * (size // 2) + "' | sh",
                "octal": "echo '" + "\\0" * (size // 2) + "' | sh", "escaped breaks": "echo '" + "\\n;" * (size // 3) + "nuclei' | sh",
                "escaped names": "echo '" + "\\nuclei " * (size // 8) + "' | sh", "long hex runs": "echo '\\x" + "0" * (size * 4) + "' | sh",
                "long octal runs": "echo '\\0" + "7" * (size * 4) + "' | sh", "heredoc escapes": "cat <<EOF | sh\n" + "\\012" * (size // 4) + "\nEOF",
                "many words": "echo " + "'\\nuclei' " * (size // 10) + "| sh"}

    def test_decoded_text_is_read_as_linear_time_text_at_small_sizes(self):            # the default run: 16 KiB against 32 KiB; the full size is below
        assert_linear(self, self.decoded_cases, lambda command: guard.decide({"tool_name": "Bash", "tool_input": {"command": command}}),
                      small=1 << 14, bound=CPU_LIMIT)

    @slow_only
    def test_decoded_text_is_read_as_linear_time_text(self):                           # DEEP_QA_SLOW=1: 128 KiB
        for name, command in self.decoded_cases(self.SIZE).items():
            start = time.process_time()
            guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
            self.assertLess(time.process_time() - start, CPU_LIMIT, name)

    def test_the_plugins_own_importer_gets_no_relaxation_in_a_pipe_into_a_shell(self):   # (2), replaced by fix round 4, ruling 1
        real_dast = real("dast_import.py")
        for command in ("python3 %s --tool nuclei | bash" % real_dast, "env A=1 python3 %s --tool nuclei | sh" % real_dast,
                        "python3 %s --tool nuclei --dir .deep-qa/runs/R/dast/nuclei | sh" % real_dast):
            self.assertEqual(decision(command), "ask", command)
        elsewhere = make_project(self, {"dast_import.py": "", "static_import.py": "", "x/dast_import.py": ""})
        scripts = IMPORTERS["dast_import.py"]
        for command, cwd in (("python3 %s 'nuclei -u http://t.example.test' | sh" % (elsewhere / "x/dast_import.py"), elsewhere),
                             ("python3 /tmp/qa-sample/dast_import.py 'nuclei -u http://t.example.test' | sh", elsewhere),
                             ("./dast_import.py 'nuclei -u http://t.example.test' | sh", elsewhere),
                             ("python3 dast_import.py 'nuclei -u http://t.example.test' | sh", elsewhere),
                             ("python3 dast_import.py 'nuclei -u http://t.example.test' | sh", scripts),
                             ("python3 ./static_import.py --tool nuclei | sh", elsewhere),
                             ("python3 -m dast_import 'nuclei -u http://t.example.test' | sh", elsewhere),
                             ("python3 %s <<< 'nuclei -u http://t.example.test' | sh" % real_dast, elsewhere),
                             ("python3 %s --tool zap <<< 'nuclei -u http://t' | sh" % real_dast, elsewhere),
                             ("python3 %s --tool nuclei > out.json | sh" % real_dast, elsewhere),
                             ("python3 dast_import.py --tool nuclei | sh", None)):
            self.assertEqual(permission(decide_bash(command, cwd=cwd)), "ask", command)
        link = elsewhere / "link" / "dast_import.py"
        link.parent.mkdir()
        os.symlink(real_dast, str(link))
        self.assertEqual(permission(decide_bash("python3 %s --tool nuclei | sh" % link, cwd=elsewhere)), "ask")


def run_hook(command: str, cwd=None, folder=None, timeout: float = 30.0, rerun_over: float = 2.0):
    """The hook as Claude Code starts it (a subprocess that reads the event on standard input): its decision and the seconds it took.
    S5d: a run of `rerun_over` seconds or more is run again, twice at most, and the least time (with its decision) is returned: the machine is shared, one run of the same command takes
    1.4 s or 2.8 s according to what the other jobs do, and a hook that is really too slow is slow every time."""
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    if cwd is not None:
        event["cwd"] = str(cwd)
    script = (folder or PLUGIN) / "hooks/guard.py"
    best = None
    decisions = []
    for _attempt in range(3):
        start = time.monotonic()
        done = subprocess.run([sys.executable, "-B", str(script)], input=json.dumps(event), text=True, capture_output=True, timeout=timeout)
        elapsed = time.monotonic() - start
        out = json.loads(done.stdout) if done.stdout.strip() else None
        got = ((out["hookSpecificOutput"]["permissionDecision"] if out else None), elapsed, out)
        decisions.append((out, elapsed))
        if best is None or elapsed < best[1]:
            best = got
        if elapsed < rerun_over:
            break
    same_decisions(decisions, 0.9 * guard.DEADLINE_SECONDS, "the hook's decision")        # fix round 1: the reruns say the same thing, whatever they took (a run at the hook's own deadline is not compared)
    return best


class FixRound4(unittest.TestCase):                                             # task 14 re-review 3: timing, decoys, %b, no relaxation in a pipe
    LIMIT = 1 << 18                                                                 # 256 KiB (fix round 5, ruling 2)
    TOO_LONG = "stack-deep-qa: this command is too long to read; confirm it does not run a scanner around the guard."
    FAKE = "/tmp/fake/dast_import.py"
    def setUp(self):
        import unittest.mock
        patcher = unittest.mock.patch.object(guard, "MAX_COMMAND_CHARS", REAL_LIMIT)
        patcher.start()
        self.addCleanup(patcher.stop)

    SUBPROCESS_SECONDS = 5.0                    # the hook's own timeout is 10 s; a test needs real headroom on a slow machine

    # --- Critical 1: the decision never takes longer than the hook's timeout ---

    TAILS = ((" ; nuclei -u http://t.example.test", "deny"), (" 'nuclei -u t' | sh", "ask"), ("; nuclei -u 'x", "ask"))

    @classmethod
    def path_pads(cls, limit):
        """The four paddings of a path word, each about `limit` characters (the real limit, or a smaller size)."""
        return {"slashes": "/tmp/" + "a/" * (110000 * limit // cls.LIMIT), "dot dot": "../" * (70000 * limit // cls.LIMIT),
                "dot": "./" * (110000 * limit // cls.LIMIT), "one word": "/tmp/" + "a" * (220000 * limit // cls.LIMIT) + "/"}

    def test_a_long_path_word_before_an_importer_is_decided_inside_the_timeout_at_small_sizes(self):    # C1, the default run: the reader's own time, in this process, at 16 KiB against 32 KiB
        for tail, want in self.TAILS:
            def run(command, want=want):
                self.assertEqual(decision(command), want, command[:40])
            assert_linear(self, lambda limit: {name: "python3 " + pad + "dast_import.py --tool x" + tail for name, pad in self.path_pads(limit).items()},
                          run, small=LINEAR_SMALL, bound=self.SUBPROCESS_SECONDS, floor=LINEAR_FLOOR)

    def test_a_long_path_word_before_an_importer_gets_a_decision_from_the_real_hook_at_a_small_size(self):    # C1, the default run: one process per shape, for the decision and its timeout
        for tail, want in self.TAILS:
            for name, pad in self.path_pads(LINEAR_SMALL).items():
                got, seconds, _out = run_hook("python3 " + pad + "dast_import.py --tool x" + tail)
                self.assertEqual(got, want, (name, tail))
                self.assertLess(seconds, self.SUBPROCESS_SECONDS, (name, tail))

    def test_a_path_word_far_over_the_limit_is_asked_about_at_once(self):         # C1: the shapes of the round-3 re-review, now over the limit
        for kb in (400, 600, 800):
            command = "python3 /tmp/" + "a/" * (kb * 500) + "dast_import.py --tool x ; nuclei -u http://t.example.test"
            got, seconds, out = run_hook(command)
            self.assertEqual(got, "ask", kb)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], self.TOO_LONG)
            self.assertLess(seconds, 2.0, kb)

    @slow_only
    def test_a_long_path_word_before_an_importer_is_decided_inside_the_timeout(self):    # C1: realpath on the importer word, quadratic; DEEP_QA_SLOW=1: the real limit
        self.assertEqual(guard.MAX_COMMAND_CHARS, 1 << 18)
        for name, pad in self.path_pads(self.LIMIT).items():
            for tail, want in self.TAILS:
                command = "python3 " + pad + "dast_import.py --tool x" + tail
                self.assertLessEqual(len(command), self.LIMIT, name)
                got, seconds, _out = run_hook(command)
                self.assertEqual(got, want, (name, tail))
                self.assertLess(seconds, self.SUBPROCESS_SECONDS, (name, tail))

    def test_the_hook_never_calls_a_path_function_on_a_word_of_the_command(self):
        import unittest.mock
        with unittest.mock.patch.object(os.path, "realpath", side_effect=AssertionError("realpath on command text")), \
                unittest.mock.patch.object(os.path, "isfile", side_effect=AssertionError("isfile on command text")):
            for command in ("python3 %s --tool nuclei | sh" % real("dast_import.py"), "python3 /tmp/a/dast_import.py nuclei | sh",
                            "python3 " + "a/" * 5000 + "dast_import.py --tool x ; nuclei -u t", "env -C /tmp python3 dast_import.py nuclei | sh"):
                self.assertIn(decision(command), ("ask", "deny"), command[:60])

    def test_a_command_longer_than_the_limit_asks_at_once_without_scanning(self):   # ruling 2: fail closed, never time out
        import unittest.mock
        with unittest.mock.patch.object(guard, "_scan", side_effect=AssertionError("scanned")):
            for command in ("echo " + "a" * self.LIMIT, "nuclei -u http://t.example.test ; " + "a" * self.LIMIT, "x" * (self.LIMIT + 1),
                            "echo '" + "\\n" * self.LIMIT + "' | sh"):
                out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
                self.assertEqual((permission(out), reason(out)), ("ask", self.TOO_LONG), command[:30])
        self.assertEqual(guard.TOO_LONG_MESSAGE, self.TOO_LONG)
        # the limit counts characters: a command of exactly 256 KiB is read as before
        command = "nuclei -u http://t.example.test ; echo " + "a" * (self.LIMIT - 39)
        self.assertEqual(len(command), self.LIMIT)
        self.assertEqual(decision(command), "deny")
        self.assertEqual(decision("nuclei -u http://t.example.test ; echo " + "a" * (self.LIMIT - 38)), "ask")

    def test_the_real_hook_asks_about_a_command_over_the_limit_quickly(self):
        for command in ("python3 " + "a/" * (self.LIMIT // 2) + "dast_import.py --tool x ; nuclei -u http://t", "a" * (4 * self.LIMIT)):
            got, seconds, out = run_hook(command)
            self.assertEqual(got, "ask")
            self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], self.TOO_LONG)
            self.assertLess(seconds, 3.0)

    @staticmethod
    def largest_shapes(n):
        shapes = {
            "escape dense": "echo '" + "\\n;" * (n // 4) + "nuclei' | sh", "escaped names": "echo '" + "\\nuclei " * (n // 9) + "' | sh",
            "hex escapes": "echo '" + "\\x41" * (n // 7) + "' | sh", "octal zeros": "echo '" + "\\0" * (n // 4) + "' | sh",
            "heredoc escapes": "cat <<EOF | sh\n" + "\\012" * (n // 5) + "\nEOF", "many words": "echo " + "'\\nuclei' " * (n // 12) + "| sh",
            "backslashes": "echo '" + "\\" * (n - 20) + "' | sh", "semicolons": "echo a; " * (n // 9) + "nuclei -u http://t.example.test",
            "pipes": "echo a | cat " * (n // 15), "substitutions": "echo " + "$(a) " * (n // 7), "nested": "bash -c '" + "echo a; " * (n // 10) + "'",
            "brackets": "echo .deep-qa/cache/" + "[" * (n - 40) + "; nuclei -u t", "one long word": "python3 /tmp/" + "a" * (n - 60) + "/dast_import.py x | sh",
            "path pad": "python3 /tmp/" + "a/" * (n // 2 - 40) + "dast_import.py x | sh"}
        return {name: command[:n] for name, command in shapes.items()}

    def test_the_largest_commands_are_decided_inside_the_timeout_at_small_sizes(self):    # ruling 2, Important 4, the default run: the reader's own time, in this process, at 16 KiB against 32 KiB
        assert_linear(self, self.largest_shapes, decision, small=LINEAR_SMALL, bound=self.SUBPROCESS_SECONDS, floor=LINEAR_FLOOR)

    def test_the_largest_commands_get_a_decision_from_the_real_hook_at_a_small_size(self):   # the default run: one process per shape
        for name, command in self.largest_shapes(LINEAR_SMALL).items():
            got, seconds, _out = run_hook(command)
            self.assertLess(seconds, self.SUBPROCESS_SECONDS, name)

    @slow_only
    def test_the_largest_commands_are_decided_inside_the_timeout(self):                # ruling 2, Important 4: the worst shapes at the limit; DEEP_QA_SLOW=1
        for name, command in self.largest_shapes(self.LIMIT).items():
            got, seconds, _out = run_hook(command)
            self.assertLess(seconds, self.SUBPROCESS_SECONDS, name)

    # --- Critical 2 and Important 3: no relaxation reads a decoy word ---

    def test_a_real_importer_path_as_an_option_value_hides_nothing(self):                # C2
        r, f = real("dast_import.py"), self.FAKE
        for template in ("python3 -W {r} {f} 'nuclei -u t' | sh", "python3 -X {r} {f} 'nuclei -u t' | sh", "env -u {r} python3 {f} 'nuclei -u t' | sh",
                         "sudo -u {r} python3 {f} 'nuclei -u t' | sh", "FOO={r} python3 {f} 'nuclei -u t' | sh", "nice -n 5 python3 {f} 'nuclei -u t' | sh",
                         "python3 -W {r} {f} 'nuclei -u t' | bash", "python3 -X {r} {f} 'nuclei -u t' | python3", "env -u {r} python3 {f} nuclei | sh",
                         "uv run --with {r} {f} 'nuclei -u t' | sh", "time -f {r} python3 {f} 'nuclei -u t' | sh", "doas -u {r} python3 {f} 'nuclei -u t' | sh"):
            command = template.format(r=r, f=f)
            self.assertEqual(decision(command), "ask", command)
            got, seconds, _out = run_hook(command)
            self.assertEqual(got, "ask", command)

    def test_a_real_importer_piped_into_a_shell_asks_whatever_wraps_it(self):           # ruling 1
        r = real("dast_import.py")
        for template in ("python3 {r} --tool nuclei | sh", "python3 {r} --tool nuclei | bash", "python3 {r} --tool nuclei | python3", "python3 {r} --tool nuclei | zsh -s",
                         "env A=1 python3 {r} --tool nuclei | sh", "sudo -n python3 {r} --tool nuclei | sh", "uv run {r} --tool nuclei | sh",
                         "nice -n 5 python3 {r} --tool nuclei | sh", "python3 {r} --tool nuclei | tee out | sh", "python3 {r} --tool nuclei | sudo sh"):
            command = template.format(r=r)
            self.assertEqual(decision(command), "ask", command)
        for name in IMPORTERS:
            self.assertEqual(decision("python3 %s --tool nuclei | sh" % real(name)), "ask", name)

    def test_cd_and_env_chdir_do_not_make_a_relative_importer_trusted(self):             # Important 3a
        scripts = IMPORTERS["dast_import.py"]
        for command in ("env -C /tmp/elsewhere python3 dast_import.py 'nuclei -u t' | sh", "cd /tmp/elsewhere; python3 dast_import.py 'nuclei -u t' | sh",
                        "cd /tmp/elsewhere && python3 ./dast_import.py 'nuclei -u t' | sh", "pushd /tmp/qa-sample; python3 dast_import.py 'nuclei -u t' | sh",
                        "env --chdir=/tmp/qa-sample python3 dast_import.py 'nuclei -u t' | sh", "python3 dast_import.py 'nuclei -u t' | sh"):
            for cwd in (scripts, None):
                self.assertEqual(permission(decide_bash(command, cwd=cwd)), "ask", (command, cwd))
        # a top-level run is never decided by its arguments: the same words without a shell at the end ask nothing
        for command in ("env -C %s python3 dast_import.py --tool nuclei" % scripts, "cd %s && python3 dast_import.py --tool nuclei" % scripts,
                        "python3 %s --tool nuclei" % real("dast_import.py")):
            self.assertIsNone(decide_bash(command, cwd=scripts), command)

    def test_a_file_named_like_an_importer_inside_a_writable_plugin_copy_is_not_trusted(self):   # Important 3b
        copy = make_project(self, {"skills/zz/dast_import.py": "", "skills/security-qa/scripts/dast_import.py": "", "skills/zz/api_results.py": ""})
        shutil.copytree(str(HOOKS), str(copy / "hooks"), ignore=shutil.ignore_patterns("__pycache__"))
        for command in ("python3 %s 'nuclei -u t' | sh" % (copy / "skills/zz/dast_import.py"),
                        "python3 skills/zz/dast_import.py 'nuclei -u t' | sh", "python3 %s 'nuclei -u t' | sh" % (copy / "skills/zz/api_results.py"),
                        "python3 %s 'nuclei -u t' | sh" % (copy / "skills/security-qa/scripts/dast_import.py")):
            got, _seconds, _out = run_hook(command, cwd=copy, folder=copy)
            self.assertEqual(got, "ask", command)

    # --- Important 1: the printf %b view ---

    def test_printf_b_reads_both_octal_spellings_in_one_text(self):                      # Important 1
        for command in ("printf %b '\\156\\0165clei -u http://t' | sh", "printf %b 'x\\12\\0156uclei' | sh", "printf %b '\\156\\0165clei' | bash",
                        "printf '%b' 'a\\n\\0156uclei -u t' | sh", "echo '\\156\\0165clei -u http://t' | sh", "printf %b 'x\\0012\\156uclei' | sh",
                        "printf %b '\\x6e\\0165clei -u t' | sh", "cat <<'EOF' | sh\n\\156\\0165clei -u http://t\nEOF", "printf %b '\\156\\0165clei' | python3"):
            self.assertEqual(decision(command), "ask", command)
        self.assertIsNone(decision("printf %b '\\156\\0165x' | sh"))                   # no scanner word in what it prints
        decode = guard._decode_escapes
        for text, want in (("\\156\\0165", "nu"), ("x\\12\\0156", "x\nn"), ("\\0156\\156", "nn"), ("\\1", "\x01"), ("\\0", " "), ("\\0000", " "),
                           ("\\08", " 8"), ("\\8", "\\8"), ("\\x6e\\0165", "nu")):
            self.assertEqual(decode(text, "b"), want, text)

    def test_every_decoded_style_is_one_view_of_the_text(self):
        self.assertEqual(guard._text_variants("plain"), ("plain",))
        self.assertEqual(guard._text_variants("a\\nb"), ("a\\nb", "a\nb"))                       # views that agree are read once
        views = guard._text_variants("\\156\\0165")
        self.assertEqual(len(views), len(set(views)))
        self.assertIn("nu", views)
        self.assertIn("n\x0e5", views)                                                        # the printf view: `\0165` is `\016` and `5`

    def test_mixed_octal_spellings_that_a_real_shell_prints_as_a_scanner_ask(self):        # Important 1: the oracle, as a test
        import random
        shells = [shutil.which("bash"), shutil.which("dash")]
        if not all(shells):
            self.skipTest("bash and dash are the oracle")
        bash, dash = shells
        rng = random.Random(1214)

        def spell(char: str) -> str:
            code = ord(char)
            pick = rng.randrange(8)
            if pick == 0:
                return "\\n" if char == "\n" else char          # a typed line break would be a break of the command itself
            if pick == 1:
                return "\\%03o" % code                          # \nnn
            if pick == 2:
                return "\\0%03o" % code                         # \0nnn
            if pick == 3:
                return "\\%o" % code                            # the shortest octal
            if pick == 4:
                return "\\x%02x" % code
            if pick == 5:
                return "\\u%04x" % code
            if pick == 6:
                return "\\U%08x" % code
            return "\\0%o" % code
        misses, cases = [], 0
        made = []
        for _ in range(600):
            name = rng.choice(("nuclei", "nmap", "nikto", "ffuf", "sqlmap", "gobuster", "feroxbuster", "wfuzz"))
            lead = rng.choice(("", "x", " ", "a;", "\n", "x\n"))
            glue = rng.choice((" -u http://t.example.test", "", " x"))
            made.append("".join(spell(c) for c in lead + name + glue))
        # S5d: the real shell is asked once for all 600 spellings, not once for each (1,200 processes): the same builtin on the same text, one answer per spelling cut at a separator (RS, which no
        # spelling prints) that a second printf writes after it
        separator = "\x1e"
        printed = {}
        for style, argv in (("printf %b", [bash, "-c", 'for s in "$@"; do printf %b "$s"; printf "\\036"; done', "_"]),
                            ("dash echo", [dash, "-c", 'for s in "$@"; do echo "$s"; printf "\\036"; done', "_"])):
            done = subprocess.run(argv + made, capture_output=True, text=True, timeout=60).stdout
            pieces = done.split(separator)
            self.assertEqual(len(pieces), len(made) + 1, style)                       # one piece per spelling, and the empty tail
            printed[style] = pieces[:-1]
        for index, spelling in enumerate(made):
            for style in ("printf %b", "dash echo"):
                real_out = printed[style][index]
                words = [w for w in re.split(r"[\s;&|()<>`'\"$=\\,:{}\[\]]+", real_out) if w]
                if not any(w in guard.ATTACK_TOOLS for w in words):
                    continue
                cases += 1
                command = ("printf %%b '%s' | sh" if style == "printf %b" else "echo '%s' | sh") % spelling
                if decision(command) != "ask":
                    misses.append((style, spelling, real_out))
        self.assertGreater(cases, 400)
        self.assertEqual(misses, [])


def decide_bash(command: str, cwd=None):
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    if cwd is not None:
        event["cwd"] = str(cwd)
    return guard.decide(event)


def permission(out):
    return out and out["hookSpecificOutput"]["permissionDecision"]


def reason(out):
    return out["hookSpecificOutput"]["permissionDecisionReason"]


class Consent(unittest.TestCase):
    def test_the_messages_and_the_table_are_the_decided_ones(self):
        self.assertEqual(guard.CONSENT_MESSAGE, CONSENT_MESSAGE)
        self.assertEqual(guard.DRIVER_MESSAGE, DRIVER_MESSAGE)
        self.assertEqual(guard.CONSENT, {"provision.py": {"install"}, "static_scan.py": {"update-db"}, "codify.py": {"write"}, "lease.py": {"create", "forget"},
                                       "mcp_baseline.py": {"accept"}, "remote.py": {"secrets"}})      # a set of subcommands per script; plan 5 task 6 (PF-24) adds the baseline writer, plan 6 task 7 `remote.py secrets`

    def test_yes_on_a_consent_command_asks(self):
        for cmd in ('python3 "$D/provision.py" install --tool opengrep --yes',
                    "python3 -B skills/security-qa/scripts/static_scan.py update-db --tool trivy --yes",
                    "cd /tmp/p && python3 codify.py --root . write --run R --yes",
                    "env X=1 python3 codify.py write --yes --run R"):
            out = decide_bash(cmd)
            self.assertEqual(permission(out), "ask", cmd)
            self.assertEqual(reason(out), guard.CONSENT_MESSAGE, cmd)
        for cmd in ("python3 provision.py install --tool opengrep", "python3 codify.py plan --run R",
                    'echo "codify.py write --yes"', "python3 provision.py status --yes"):
            self.assertIsNone(decision(cmd), cmd)

    def test_the_mcp_baseline_accept_yes_asks_and_it_is_not_an_importer(self):          # plan 5 task 6, PF-24: `mcp_lint.py` only scans; the baseline is written by a script that needs the human's yes
        for cmd in ('python3 "$D/mcp_baseline.py" accept --run R --yes', "python3 -B skills/mcp-qa/scripts/mcp_baseline.py --root . accept --run R --yes",
                    "env X=1 python3 mcp_baseline.py accept --yes --run R", "python3 -m mcp_baseline accept --run R --yes", "sudo -n timeout 60 python3 mcp_baseline.py accept --run R --yes",
                    "bash -c 'python3 mcp_baseline.py accept --run R --yes'", "python3 qa_guard.py run --target mcp:demo --class mutate --run R -- python3 mcp_baseline.py accept --run R --yes"):
            out = decide_bash(cmd)
            self.assertEqual((permission(out), cmd), ("ask", cmd), cmd)
            self.assertEqual(reason(out), guard.CONSENT_MESSAGE, cmd)
        for cmd in ("python3 mcp_baseline.py accept --run R", "python3 mcp_baseline.py show --run R --yes", "python3 mcp_baseline.py diff --run R", 'echo "mcp_baseline.py accept --yes"',
                    "python3 mcp_lint.py scan --run R --yes", "git commit -m 'mcp_baseline.py accept --yes asks'"):
            self.assertIsNone(decision(cmd), cmd)
        self.assertNotIn("mcp_baseline.py", tools.READ_ONLY_SCRIPTS)
        self.assertFalse(any(path.endswith("mcp_baseline.py") for path in tools.IMPORTER_PATHS))

    def test_a_consent_command_is_read_as_the_script_reads_it(self):                # ruling T15-d2
        for cmd in ("python3 codify.py --root=. write --run R --yes", "python3 codify.py --root . --root x write --yes",
                    'python3 codify.py write --run R "--yes"', "python3 codify.py write --run R '--yes'",
                    "python3 -u -W ignore -X dev codify.py write --yes", "python3.12 -B codify.py write --yes",
                    "python3 -m codify write --yes",                                       # LEDGER:405: a module is its script
                    "/tmp/venv/bin/python -I /tmp/qa-sample/Provision.py install --tool t --yes", "py codify.py write --yes",
                    "sudo -n timeout 60 python3 codify.py write --yes", "nohup python3 provision.py install --yes &",
                    "python3 provision.py install --tool t --yes > /tmp/o 2>&1", "python3 codify.py --root . write 2>&1 --yes",
                    "python3 provision.py >/tmp/o install --yes", ">/tmp/o python3 provision.py install --yes",
                    "2>&1 python3 codify.py write --yes", "python3 static_scan.py update-db --tool osv-scanner --yes",
                    "python3 static_scan.py --root . update-db --tool trivy --yes"):
            self.assertEqual(permission(decide_bash(cmd)), "ask", cmd)
        for cmd in ('python3 codify.py "write --yes"', "python3 codify.py 'write --yes' --run R",
                    "python3 codify.py write --run R; echo --yes", "echo --yes; python3 codify.py write --run R",
                    "python3 codify.py write --run R --yes-really", "python3 codify.py plan --yes", "python3 codify.py --yes write",
                    "python3 provision.py status --yes", "python3 provision.py which --tool t --yes",
                    "python3 static_scan.py plan --yes", "python3 static_scan.py run --yes", "python3 codify.py --root . ",
                    "python3 other.py write --yes", "python3 -c 'print(1)' codify.py write --yes",
                    "cat codify.py write --yes", "grep -n yes codify.py", "ls provision.py",
                    "python3 codify.py write --run R", "python3 provision.py install --tool t",
                    "python3 qa_guard.py scope show --yes"):
            self.assertIsNone(decision(cmd), cmd)

    def test_the_same_check_runs_on_command_strings_and_heredocs(self):
        for cmd in ("bash -c 'python3 codify.py write --run R --yes'", 'sh -c "python3 provision.py install --yes"',
                    "sudo bash -lc 'cd p && python3 codify.py write --yes'", "env -S 'python3 codify.py write --yes'",
                    "bash <<EOF\npython3 codify.py write --run R --yes\nEOF",
                    "bash <<'EOF'\npython3 provision.py install --tool t --yes\nEOF",
                    "ssh host python3 codify.py write --yes", "docker run --rm img python3 codify.py write --yes",
                    "find . -exec python3 codify.py write --yes ;",
                    # text that is not run, written to a file or printed: a line that is a consent command asks
                    "cat <<EOF > run.sh\npython3 codify.py write --run R --yes\nEOF",
                    "cat <<'EOF' >> run.sh\nnotes\n  cd p && python3 provision.py install --tool t --yes\nEOF"):
            self.assertEqual(permission(decide_bash(cmd)), "ask", cmd)
        for cmd in ("bash -c 'python3 codify.py plan --run R'", "bash -c 'echo codify.py write --yes'",
                    "cat <<EOF\nthe codify.py write --yes command asks\nEOF", "cat <<EOF > notes.md\npython3 codify.py plan\nEOF",
                    "bash -c 'python3 codify.py write --run R'"):
            self.assertIsNone(decision(cmd), cmd)

    def test_the_documented_api_replay_command_gets_no_decision(self):            # Task 14
        replay = ("python3 \"$SKILLS/api-qa/scripts/api_results.py\" --root \"$ROOT\" replay --run \"$RUN\" --candidate \"$ID\" | "
                  "python3 -c 'import json, subprocess, sys; sys.exit(subprocess.run(json.load(sys.stdin)[\"argv\"], "
                  "cwd=sys.argv[1]).returncode)' \"$ROOT\"")
        self.assertIsNone(decision(replay))
        self.assertIsNone(decide_bash(replay, cwd=make_project(self, {".deep-qa/scope.yml": "project: demo\n"})))
        for doc in (PLUGIN / "agents/verifier.md", PLUGIN / "skills/api-qa/SKILL.md"):
            line, = [text for text in doc.read_text().splitlines() if "subprocess.run" in text and "api_results.py" in text]
            self.assertIsNone(decision(line), doc.name)

    def test_the_guard_run_form_is_not_a_consent_command(self):
        self.assertIsNone(decision("python3 qa_guard.py run --target https://shop.example.test --class observe --run R -- "
                                   "python3 codify.py plan"))

    def test_deny_and_scope_rules_come_before_consent(self):
        out = decide_bash("python3 codify.py write --yes; nuclei -u https://shop.example.test")
        self.assertEqual(permission(out), "deny")
        self.assertEqual(reason(out), DENY_MESSAGE.format("nuclei"))
        out = decide_bash("python3 codify.py write --yes; rm .deep-qa/scope.yml")
        self.assertEqual(reason(out), SCOPE_MESSAGE)
        out = decide_bash("python3 codify.py write --yes; k6 run x\necho 'y")                    # a deny, however it ends
        self.assertEqual(permission(out), "deny")
        out = decide_bash("python3 codify.py write --yes; echo 'a\nst run x")                    # the unread text asks first
        self.assertEqual(reason(out), UNREADABLE_MESSAGE)
        out = decide_bash("python3 codify.py write --yes; playwright-cli open https://shop.example.test", cwd=self.project())
        self.assertEqual(reason(out), CONSENT_MESSAGE)

    def project(self):
        return make_project(self, {".deep-qa/scope.yml": "project: demo\n"})


class BrowserDriver(unittest.TestCase):
    def test_direct_playwright_cli_asks_only_in_a_project_under_test(self):
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        other = make_project(self, {})

        def event(cmd, cwd):
            return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd},
                    "cwd": str(cwd)}
        for cmd in ("playwright-cli open https://shop.example.test", "npx @playwright/cli snapshot",
                    "npx -y playwright-cli click e12"):
            out = guard.decide(event(cmd, root))
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask", cmd)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], guard.DRIVER_MESSAGE)
            self.assertIsNone(guard.decide(event(cmd, other)), cmd)
        wrapped = ("python3 qa_guard.py run --target https://shop.example.test --class observe --run R -- "
                   "playwright-cli open https://shop.example.test")
        self.assertIsNone(guard.decide(event(wrapped, root)))

    def test_every_way_to_start_the_driver_asks(self):
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        for cmd in ("playwright-cli snapshot", "./node_modules/.bin/playwright-cli snapshot", "PWDEBUG=1 playwright-cli open x",
                    "pnpm dlx @playwright/cli open x", "pnpm dlx playwright-cli open x", "pnpm exec playwright-cli open x",
                    "bunx @playwright/cli@latest open x", "bunx playwright-cli open x", "npx --yes @playwright/cli@0.1.0 open x",
                    "npx -p @playwright/cli playwright-cli open x", "timeout 60 playwright-cli open x",
                    "sudo -n playwright-cli open x", "2>&1 playwright-cli open x", "playwright-cli open x 2>&1 | head",
                    "cd app && playwright-cli open x", "bash -c 'playwright-cli open x'", "sh -c \"npx playwright-cli open x\"",
                    "docker run --rm img playwright-cli open x", "ssh host playwright-cli open x",
                    "bash <<EOF\nplaywright-cli open x\nEOF", "echo ok; playwright-cli open x",
                    "node ./node_modules/@playwright/cli/playwright-cli.js open x", "nodejs playwright-cli.mjs snapshot",
                    "env A=1 node --no-warnings x/playwright-cli.js open x", "sudo -n node /tmp/pw/PLAYWRIGHT-CLI.CJS open x"):
            out = decide_bash(cmd, cwd=root)
            self.assertEqual(permission(out), "ask", cmd)
            self.assertEqual(reason(out), DRIVER_MESSAGE, cmd)

    def test_other_commands_and_missing_working_directories_get_no_decision(self):
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        for cmd in ("echo playwright-cli", "grep -n playwright-cli README.md", "npm install --save-dev @playwright/cli",
                    "npx playwright test", "npx playwright install chromium", "npx @playwright/test --help",
                    "cat node_modules/.bin/playwright-cli", "which playwright-cli", "command -v playwright-cli",
                    "pnpm add -D @playwright/cli", "ls @playwright/cli", "playwrightcli open x", "node server.js",
                    "node playwright-cli.json open x", "cat node_modules/@playwright/cli/playwright-cli.js", "echo node playwright-cli.js",
                    "node my-playwright-cli.js open x",
                    "python3 qa_guard.py run --target https://shop.example.test --class mutate --run R -- npx @playwright/cli click e1",
                    "sudo -n python3 qa_guard.py run --target https://shop.example.test --class observe --run R -- "
                    "playwright-cli open x"):
            self.assertIsNone(decide_bash(cmd, cwd=root), cmd)
        for cwd in (None, "", 7, "relative/dir", "/tmp/no-such-folder-for-deep-qa", root / ".deep-qa/scope.yml"):
            event = {"tool_name": "Bash", "tool_input": {"command": "playwright-cli open x"}}
            if cwd is not None:
                event["cwd"] = cwd
            self.assertIsNone(guard.decide(event), cwd)
        file_not_folder = make_project(self, {".deep-qa": "not a folder"})
        self.assertIsNone(decide_bash("playwright-cli open x", cwd=file_not_folder))

    def test_the_scope_ask_and_the_deny_come_before_the_driver(self):
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        self.assertEqual(reason(decide_bash("playwright-cli open x; nuclei -u x", cwd=root)), DENY_MESSAGE.format("nuclei"))
        self.assertEqual(reason(decide_bash("playwright-cli open x; rm .deep-qa/scope.yml", cwd=root)), SCOPE_MESSAGE)
        self.assertEqual(reason(decide_bash("playwright-cli open x; python3 codify.py write --yes", cwd=root)), CONSENT_MESSAGE)


class LeadingRedirections(unittest.TestCase):                  # ruling T4-p1
    REDIRECTIONS = ("2>&1", ">/dev/null", ">> out", "< /dev/null", "<<<word", "&>/dev/null", "&>> out", "3>&1", "3<&0",
                    "2>&-", ">&2", ">| out", "{fd}>/dev/null", "<> out", "1>&2 2>&1", "> a >> b < c")

    def test_a_scanner_after_a_redirection_is_denied(self):
        for redirection in self.REDIRECTIONS:
            for scanner in ("k6 run x", "nuclei -u x", "st run x", "sqlmap -u x"):
                self.assertEqual(decision(redirection + " " + scanner), "deny", (redirection, scanner))
        self.assertEqual(decision("<<EOF k6 run x\nbody\nEOF"), "deny")
        self.assertEqual(decision("<<-EOF nuclei -u x\n\tbody\n\tEOF"), "deny")
        self.assertEqual(decision("x=1 >out k6 run x"), "deny")
        self.assertEqual(decision(">out x=1 k6 run x"), "deny")
        self.assertEqual(decision("2>&1 /tmp/bin/NUCLEI.exe -u x"), "deny")

    def test_a_redirection_in_every_place_a_command_starts(self):
        for shape in ("echo a; @", "echo a && @", "echo a | @", "if @; then :; fi", "{ @; }", "( @ )", "time @", "! @",
                      "while @; do :; done", "echo $(@)", "echo `@`", "bash -c '@'", "sh -c \"@\"", "bash <<EOF\n@\nEOF",
                      "docker run --rm img @", "find . -exec @ ;", "ssh host '@'", "xargs @"):
            for scanner in ("2>&1 k6 run x", ">/dev/null nuclei -u x", "<<<w st run x", "3>&1 sqlmap -u x"):
                self.assertEqual(decision(shape.replace("@", scanner)), "deny", (shape, scanner))

    def test_a_redirection_stuck_to_a_separator_opens_the_next_command(self):
        for separator in (";", "\n", "|", "&&", "||", ";;"):
            for redirection in (">/dev/null", "2>&1", "<</dev/null", "<<<w", "&>/dev/null", "<in"):
                for scanner in ("k6 run x", "nuclei -u x"):
                    cmd = "echo a" + separator + redirection + " " + scanner
                    self.assertEqual(decision(cmd), "deny", cmd)
        self.assertEqual(guard.segments("a;>b c"), [["a"], [">", "b", "c"]])
        self.assertEqual(guard.segments("a\n<<<b c"), [["a"], ["<<<", "b", "c"]])
        self.assertEqual(guard.segments("a|>b c"), [["a"], [">", "b", "c"]])
        self.assertTrue(guard.touches_guarded_state("echo a;>.deep-qa/scope.yml"))

    def test_a_redirection_after_a_wrapper_does_not_hide_the_scanner(self):
        for wrapper in ("sudo", "env", "env A=1", "nice", "nice -n 5", "nohup", "timeout 5", "time", "stdbuf -o0", "ionice -c 3",
                        "exec", "command", "setsid", "flock /tmp/lock", "chroot /tmp/root", "watch", "busybox",
                        "strace -o /tmp/t", "doas -u qa", "npx", "npx -y", "pnpm dlx", "bunx", "uvx", "pipx run"):
            for redirection in (">/dev/null", "2>&1", "<<<w", "3>&1", "&>/dev/null"):
                for scanner in ("k6 run x", "nuclei -u x"):
                    cmd = "%s %s %s" % (wrapper, redirection, scanner)
                    self.assertEqual(decision(cmd), "deny", cmd)
        # between a wrapper and its option or positional word: bash passes neither redirection nor target on
        for cmd in ("timeout >out 5 k6 run x", "timeout 5 >out k6 run x", "timeout 2>out 5 k6 run x", "timeout 5 2>out k6 run x",
                    "env >out -u HOME k6 run x", "env -u HOME >out k6 run x", "sudo -n >out -u qa k6 run x",
                    "flock >out /tmp/lock k6 run x", "nice >out -n 5 k6 run x", "nice -n >out 5 k6 run x",
                    "chroot >out /tmp/root k6 run x", "docker >out run >out --rm >out img >out nuclei -u x",
                    "npx >out -y >out nuclei -u x", "pnpm >out dlx >out nuclei -u x", "python3 >out -m schemathesis run x"):
            self.assertEqual(decision(cmd), "deny", cmd)

    def test_a_number_that_is_an_argument_is_not_a_descriptor(self):
        self.assertIsNone(decision("timeout 5 echo k6"))
        self.assertIsNone(decision("sleep 2 >out; echo k6"))
        self.assertIsNone(decision("echo 2 >out k6"))
        self.assertEqual(decision("timeout 5 >out k6 run x"), "deny")
        self.assertEqual(decision("timeout 5 2>out k6 run x"), "deny")
        self.assertEqual(decision("sleep 2 >out; k6 run x"), "deny")
        for cmd in ("echo >out k6", "echo 2>&1 k6", "cat <<EOF >out\nthe cats sleep\nEOF", "echo hi >/dev/null; echo k6 2>&1"):
            self.assertIsNone(decision(cmd), cmd)

    def test_the_words_a_redirection_leaves_are_the_commands(self):
        self.assertEqual(guard._drop_redirects(guard.segments("a 2>&1 b >c d <<<e")[0]), ["a", "b", "d"])
        self.assertEqual(guard._drop_redirects(guard.segments("a 2 >c")[0]), ["a", "2"])        # a blank: `2` is an argument
        self.assertEqual(guard._drop_redirects(guard.segments("a 2>c")[0]), ["a"])
        self.assertEqual(guard._drop_redirects(guard.segments('a "2">c')[0]), ["a", "2"])       # quoted: not a descriptor
        self.assertEqual(guard.segments("a >| b"), [["a", ">", "b"]])
        self.assertEqual(guard.segments("a 2>| b; c"), [["a", "2", ">", "b"], ["c"]])

    def test_guarded_state_after_a_redirection_still_asks(self):
        self.assertEqual(decision("2>&1 rm .deep-qa/scope.yml"), "ask")
        self.assertEqual(decision(">/dev/null python3 qa_guard.py approve grant --run R"), "ask")
        self.assertIsNone(decision("2>&1 cat .deep-qa/scope.yml"))


class StopsKeepDecisions(unittest.TestCase):                    # ruling T4-p2
    def test_a_scanner_read_before_the_reader_stops_is_denied(self):
        for scanner in ("k6 run x", "nuclei -u x", "st run x", "sqlmap -u x"):
            for tail in ("echo 'a", 'echo "a', "echo $'a", "echo `a", "echo $(a", "(echo a", "echo \"a $(b\"", "\\",
                         "!(a)#'", "!(a)#\"", "x=(a b", "echo ((", "echo a)#'"):
                for head in ("%s; ", "echo hi; %s; ", "%s\n", "echo hi\n%s\n", "x= ; %s; ", "%s && ", "true | %s; "):
                    command = head.replace("%s", scanner) + tail
                    self.assertEqual(decision(command), "deny", command)

    def test_a_trailing_backslash_is_a_word(self):
        self.assertEqual(guard.segments("echo a\\"), [["echo", "a\\"]])
        self.assertEqual(guard.segments("a; \\"), [["a"], ["\\"]])
        self.assertEqual(guard.segments("echo \\\\"), [["echo", "\\"]])
        self.assertEqual(guard.segments("echo a\\\nb"), [["echo", "ab"]])                 # before a newline it still joins lines
        for command in ("x= ; st run x; \\", "echo a; k6 run x; \\", "k6 run x \\", "nuclei \\", "env A=1 k6 \\", "\\"):
            self.assertEqual(decision(command), "deny" if command != "\\" else None, command)
        self.assertIsNone(decision("echo trailing\\"))
        self.assertEqual(decision("echo a\\\nk6 run x"), None)                            # one command: `echo ak6 run x`

    def test_the_unread_text_asks_on_any_scanner_name(self):
        for command in ("echo 'a\nrun k6 here", "echo 'x\nthe cats sleep", "echo \"a st", "echo $'a zap", "echo 'x siege",
                        "(echo a\nrun wrk", "echo $(echo x\nfoo locust here", "echo 'x\nsudo st", "echo 'x ffuf"):
            out = decide_bash(command)
            self.assertEqual(permission(out), "ask", command)
            self.assertEqual(reason(out), UNREADABLE_MESSAGE, command)
        for command in ("echo 'a b c", "echo \"hello world", "echo $'a", "(echo a", "echo $(echo x", "echo a; echo 'b",
                        "echo the cats sleep; echo 'x", "echo k6 st; (echo a)", "echo hi\nls 'x"):
            self.assertIsNone(decision(command), command)

    def test_a_scanner_the_reader_stops_on_is_still_asked(self):
        for command in ("k6 run 'x", "nuclei -u 'x", "st run \"x", "env A=1 k6 'x", "sudo k6 $'x"):
            self.assertIn(decision(command), ("ask", "deny"), command)

    def test_the_deferred_task_4_case(self):
        command = '" &&\n; ; )); "#; time ; k6 run x\n "'
        self.assertIn(decision(command), ("ask", "deny"), command)

    def test_segments_before_a_stop_are_listed(self):
        self.assertEqual(guard.segments("a b; c d\ne 'f"), [["a", "b"], ["c", "d"]])
        self.assertEqual(guard.segments("a b; c d \\"), [["a", "b"], ["c", "d", "\\"]])
        self.assertEqual(guard.segments("a $(b) c 'd"), [["a", "$", "c"], ["b"]])
        self.assertEqual(guard.segments("'a"), [])


@unittest.skipUnless(shutil.which("bash"), "bash is not installed")
class BashDifferential(unittest.TestCase):
    """Ruling T15-d1: a command that makes real bash run a scanner never gets no decision.

    The scanners are stubs that write a marker file; every command below touches nothing else.
    """
    CORPUS = (
        # leading redirections (T4-p1)
        "2>&1 k6 run x", ">/dev/null nuclei -u x", ">> out k6 run x", "</dev/null k6 run x", "<<<word k6 run x",
        "&>/dev/null nuclei -u x", "&>> out k6 run x", "3>&1 k6 run x", "3<&0 nuclei -u x", "2>&- k6 run x",
        ">&2 nuclei -u x", ">| out k6 run x", "{fd}>/dev/null k6 run x", "<> out k6 run x", "<<EOF k6 run x\nbody\nEOF",
        "<<-EOF nuclei -u x\n\tbody\n\tEOF", "> a >> b < /dev/null 2>&1 k6 run x", "x=1 >out k6 run x", ">out x=1 k6 run x",
        "echo a; 2>&1 k6 run x", "true | >/dev/null nuclei -u x", "{ >out k6 run x; }",
        "( 2>&1 nuclei -u x )", "env >out k6 run x", "env >out -u HOME k6 run x", "timeout 5 >out k6 run x",
        "timeout >out 5 k6 run x", "timeout 2>out 5 k6 run x", "nice >out -n 5 k6 run x", "time >out k6 run x",
        "echo a;>out k6 run x", "echo a\n<<<w nuclei -u x", "true|2>&1 k6 run x", "echo a;&>/dev/null k6 run x", "bash -c '2>&1 k6 run x'", "bash <<EOF\n>out nuclei -u x\nEOF",
        "echo $(2>&1 k6 run x)",
        # a stop after a segment that was read (T4-p2)
        "k6 run x; echo 'a", "k6 run x\necho 'a", "nuclei -u x; echo \"a", "k6 run x; echo $'a", "k6 run x; echo `a",
        "k6 run x; echo $(echo a", "k6 run x; (echo a", "k6 run x\necho 'a\nb", "echo a; k6 run x; \\", "k6 run x \\",
        "k6 run x; \\", "x= ; nuclei -u x; \\", "echo hi; k6 run x; !(a)#b'", "shopt -s extglob\nk6 run x\n!(a)#b'",
        "!(a)#b'\nk6 run x", "shopt -s extglob\n!(a)#b'\nk6 run x", '" &&\n; ; )); "#; time ; k6 run x\n "',
        "bash -c 'k6 run x; echo \"a'", "bash <<EOF\nk6 run x\necho 'a\nEOF", "echo (a)#'\nk6 run x", "(echo a)#'\nk6 run x",
        "echo a\\\nk6 run x\necho 'b", "echo x # it's\nk6 run x",
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / "work"
        self.work.mkdir()
        stubs = Path(tmp.name) / "stubs"
        stubs.mkdir()
        for name in ("k6", "nuclei", "st"):
            stub = stubs / name
            stub.write_text("#!/bin/sh\n: > \"$DEEPQA_MARKER\"\n")
            stub.chmod(0o755)
        self.marker = Path(tmp.name) / "marker"
        self.env = dict(os.environ, DEEPQA_MARKER=str(self.marker), PATH=str(stubs) + os.pathsep + os.environ.get("PATH", ""))

    def bash_runs_a_scanner(self, command: str, extglob: bool) -> bool:
        if self.marker.exists():
            self.marker.unlink()
        argv = ["bash"] + (["-O", "extglob"] if extglob else []) + ["-c", command]
        subprocess.run(argv, cwd=str(self.work), env=self.env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        return self.marker.exists()

    def test_the_corpus_is_small_and_fixed(self):
        self.assertLessEqual(len(self.CORPUS), 60)
        self.assertEqual(len(set(self.CORPUS)), len(self.CORPUS))

    def test_no_command_bash_runs_a_scanner_from_gets_no_decision(self):
        ran = 0
        for command in self.CORPUS:
            for extglob in (False, True):
                if self.bash_runs_a_scanner(command, extglob):
                    ran += 1
                    self.assertIsNotNone(decision(command), (command, extglob))
        self.assertGreater(ran, len(self.CORPUS) // 2)                # the stubs do run: the check is not vacuous


class PastTheUnwrapCap(unittest.TestCase):                                       # final fix wave C3 (Task 2 ledger): past the 32-launcher cap nothing is silent
    """A wrapper chain longer than the cap cannot be read to its program. What it feeds a shell on standard input (a here-string, a pipe, a heredoc) is unread too, so every such form asks."""

    def decide(self, command: str):
        out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/tmp"})
        return None if out is None else out["hookSpecificOutput"]["permissionDecision"]

    def test_every_form_past_the_cap_asks_and_none_is_silent(self):
        for n in (32, 33, 40, 80):
            chain = "timeout 5 " * n
            for command in (chain + "sh <<< 'nuclei -u x'", "echo 'nuclei -u x' | " + chain + "sh", "echo hi | " + chain + "sh", chain + "bash <<EOF\nnuclei -u x\nEOF",
                            chain + "sh -c 'echo hi'", "sudo -n " * n + "bash <<< 'hi'", "env A=1 " * n + "sh <<< 'hi'", chain + "python3 - <<< 'print(1)'"):
                self.assertEqual(self.decide(command), "ask", (n, command[-40:]))

    def test_a_chain_inside_the_cap_is_read_as_before(self):
        self.assertEqual(self.decide("timeout 5 " * 5 + "sh <<< 'nuclei -u x'"), "deny")
        self.assertIsNone(self.decide("echo hi | " + "timeout 5 " * 5 + "sh"))
        self.assertIsNone(self.decide("timeout 5 " * 5 + "echo hi"))

    def test_a_long_chain_that_runs_no_shell_and_no_interpreter_stays_silent(self):              # as before: only what can read standard input as code asks
        self.assertIsNone(self.decide("timeout 5 " * 40 + "echo hi"))


class PaidMachines(unittest.TestCase):                                            # security review S2
    """A paid machine is created by `lease.py create --yes` alone. Every other way to rent one asks, in every project: the `nsc` and `scw` CLIs with a `create` or `run` word, and an HTTP client
    that writes to the API of Scaleway or Namespace. Reads (`nsc list`, `nsc describe`, `nsc destroy`, a plain GET) stay silent."""
    ASK = ("nsc create --machine_type 4x7", "nsc create", "nsc run", "nsc run --image x -- echo hi", "nsc cluster create", "nsc --region eu create --machine_type 4x7", "env A=1 nsc create",
           "sudo -n nsc create", "timeout 60 nsc create", "/usr/local/bin/nsc create", "NSC=1 nsc cluster create", "bash -c 'nsc create'", "sh -c \"echo a; nsc run\"", "ssh host nsc create",
           "xargs nsc create", "scw apple-silicon server create type=M2-M", "scw elastic-metal server create type=EM-A210R-HDD zone=fr-par-2", "scw -p dev apple-silicon server create",
           "scw instance server create type=DEV1-S", "env A=1 scw elastic-metal server create", "bash -c 'scw elastic-metal server create'",
           "curl -X POST https://api.scaleway.com/baremetal/v1/zones/fr-par-2/servers", "curl -XPOST https://api.scaleway.com/x", "curl --request POST https://api.scaleway.com/x",
           "curl --request=POST https://api.scaleway.com/x", "curl -sS -d '{}' https://api.scaleway.com/x", "curl -sSd '{}' https://api.scaleway.com/x", "curl -sXPOST https://api.scaleway.com/x",
           "curl --data-binary @b.json https://api.scaleway.com/x", "curl --json '{}' https://api.scaleway.com/x", "curl -X DELETE https://api.scaleway.com/x", "curl -F a=b https://api.scaleway.com/x",
           "curl -X POST https://api.scaleway.com/x -H 'X-Auth-Token: $T'", "http POST api.scaleway.com/baremetal/v1/servers", "https POST api.scaleway.com/x a=b", "xh post api.scaleway.com/x",
           "wget --post-data=a https://api.scaleway.com/x", "wget --method=POST https://api.scaleway.com/x", "curl -X POST https://example.namespace.so/x", "curl -d x https://api." + "namespacelabs" + ".com/x",
           "ssh host \"curl -X POST https://api.scaleway.com/x\"", "bash -c 'curl -X POST https://api.scaleway.com/x'",
           "python3 qa_guard.py run --target app:x --class mutate --run R -- nsc create", "bash <<EOF\nnsc create\nEOF")
    SILENT = ("nsc list --all --label app=deep-qa -o json", "nsc describe abc123def456 -o json", "nsc destroy abc123def456 --force", "nsc ssh abc123def456 uname -a", "nsc version", "nsc login",
              "scw elastic-metal server list", "scw elastic-metal server get abc", "scw elastic-metal server delete abc", "scw apple-silicon server list",
              "curl https://api.scaleway.com/baremetal/v1/zones/fr-par-2/servers", "curl -sS -H 'X-Auth-Token: x' https://api.scaleway.com/x", "curl -X GET https://api.scaleway.com/x", "curl -XGET https://api.scaleway.com/x", "curl -sXGET https://api.scaleway.com/x",
              "curl -I https://api.scaleway.com/x", "http api.scaleway.com/x", "http GET api.scaleway.com/x", "wget -qO- https://api.scaleway.com/x",
              "curl -X POST https://example.com/x", "curl -d a=b https://example.com", "http POST example.com/x", "echo nsc create", "cat nsc.log", "git commit -m 'nsc create is paid'",
              "grep -n 'scw elastic-metal server create' README.md", "python3 lease.py list", "python3 lease.py sweep", "ls scw")

    def decide(self, command: str, cwd: str = "/tmp"):
        out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd})
        return None if out is None else out["hookSpecificOutput"]["permissionDecision"]

    def asks_paid(self, command: str) -> bool:
        out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/tmp"})
        return out is not None and out["hookSpecificOutput"]["permissionDecision"] == "ask" and out["hookSpecificOutput"]["permissionDecisionReason"] == guard.PAID_MESSAGE

    def test_nsc_create_behind_33_launchers_asks(self):                          # N2: the unwrap cap is 32; what stands after it is read as flat text
        for launcher in ("env ", "timeout 5 ", "nice ", "sudo -n ", "nohup ", "stdbuf -oL ", "env A=1 "):
            for count in (31, 32, 33, 34, 40, 200):
                for paid in ("nsc create", "nsc run --image x", "scw elastic-metal server create zone=fr-par-2", "nsc cluster create", "curl -X POST https://api.scaleway.com/x"):
                    command = launcher * count + paid
                    self.assertTrue(self.asks_paid(command), (launcher, count, paid))
        for command in ("env " * 33 + "nsc list", "env " * 33 + "nsc describe x", "env " * 33 + "scw elastic-metal server list", "env " * 33 + "curl https://api.scaleway.com/x",
                        "env " * 33 + "curl -XGET https://api.scaleway.com/x", "env " * 33 + "echo hi", "env " * 33 + "ls scw"):
            self.assertIsNone(self.decide(command), command)                         # reads stay silent past the cap too
        self.assertEqual(reason(decide_bash("env " * 33 + "python3 lease.py create --run R --yes")), UNREADABLE_MESSAGE)        # the consent command was already asked about past the cap

    def test_nsc_create_piped_into_a_shell_or_a_heredoc_asks(self):              # N2: what a shell reads is code, whatever feeds it
        for command in ("printf 'nsc create' | sh", "echo nsc create | sh", "echo nsc create | bash", "echo 'nsc run --image x' | sh -s", "printf '%s\\n' 'nsc create' | zsh",
                        "printf 'ns\\x63 create' | sh", "printf 'nsc\\ncreate' | sh", "echo 'a; nsc create' | dash", "cat <<EOF | sh\nnsc create\nEOF", "sh <<< 'nsc create'", "sh <<EOF\nnsc create\nEOF",
                        "bash <<'EOF'\necho hi\nnsc create\nEOF", "echo nsc create | env -i sh", "echo nsc create | tee x | sh", "echo nsc | cat | sh -c 'x'; echo nsc create | sh",
                        "echo scw instance server create | sh", "printf 'scw elastic-metal server create' | sh", "echo 'X=nsc; $X create' | sh", "echo '$(nsc create)' | sh", "echo 'X=nsc create' | sh",
                        "printf 'curl -X POST https://api.scaleway.com/x' | " + SH, "echo curl -d x https://api.scaleway.com/x | " + SH, "printf 'wget --post-data=a https://api.scaleway.com/x' | " + SH,
                        "cat <<'EOF' | sh\nnsc create\nEOF", "cat <<EOF | bash\nscw instance server create\nEOF", "cat <<EOF | sh\ncurl -X POST https://api.scaleway.com/x\nEOF",
                        "cat <<EOF > f.md\n`nsc create`\nEOF", "git commit -m \"$(cat <<EOF\nrun `nsc create`\nEOF\n)\"",           # an unquoted delimiter: the shell runs the substitution
                        "echo nsc create | csh", "echo nsc create | python3", "echo nsc create | sudo -n sh"):
            self.assertTrue(self.asks_paid(command), command)
        for command in ("printf 'nsc list' | sh", "echo nsc | sh", "echo create | sh", "echo nsc create | cat", "echo nsc create | tee out.txt", "printf 'nsc create' > cmd.txt",
                        "echo hi | sh", "cat <<EOF\nthe nsc tool is paid\nEOF", "cat <<EOF\nRun nsc create to rent\nEOF", "printf 'curl https://api.scaleway.com/x' | " + SH,
                        "printf 'curl -XGET https://api.scaleway.com/x' | " + SH, "echo 'curl -d x https://example.com' | " + SH, "cat <<EOF\ncurl -X POST https://example.com/x\nEOF",
                        "cat <<EOF | sh\nRun nsc create to rent\nEOF", "cat <<EOF\nnsc create\nEOF", "cat <<EOF\ncurl -X POST https://api.scaleway.com/x\nEOF"):             # a text for a file or for `cat` is not read as commands
            self.assertIsNone(self.decide(command), command)

    TEXT_BODIES = ("git commit -m \"$(cat <<'EOF'\n- the paid reader reads `nsc create` text\nEOF\n)\"", "git commit -m \"$(cat <<'EOF'\nask before `nsc create` and `nsc run`\nEOF\n)\"",
                   "git commit -m \"$(cat <<'EOF'\nnsc create is now asked about\nEOF\n)\"", "gh pr create --title t --body \"$(cat <<'EOF'\n## Summary\n- the hook asks before `nsc create` and `scw instance server create`\nEOF\n)\"",
                   "cat <<EOF > notes.md\nWe don't run nsc create unless asked.\nEOF", "cat > f.md <<'EOF'\nnsc run is paid\nEOF")

    def test_a_commit_body_or_a_note_that_names_nsc_create_is_text_and_stays_silent(self):         # the paid reader must not over-ask on ordinary prose
        for command in self.TEXT_BODIES:
            self.assertIsNone(self.decide(command), command)
            self.assertIsNone(self.decide(command, os.getcwd()), command)

    def test_the_same_bodies_fed_to_a_shell_ask(self):                                         # their shell-fed twins: the body is the shell's script
        for command in self.TEXT_BODIES:
            head, _, rest = command.partition("<<")
            body = command.split("\n", 1)[1].rsplit("\nEOF", 1)[0]
            line = [l for l in body.split("\n") if "nsc" in l][0].lstrip("- ")
            twin = "cat <<'EOF' | sh\n" + (line if line.startswith(("nsc ", "scw ")) else "nsc create") + "\nEOF"
            self.assertTrue(self.asks_paid(twin), twin)
        for twin in ("bash <<'EOF'\nnsc create\nEOF", "sh <<EOF\nnsc run is paid\nEOF", "cat <<EOF | bash\nnsc run is paid\nEOF", "sh <<< 'nsc create'", "cat <<'EOF' | sh -s\nscw instance server create\nEOF"):
            self.assertTrue(self.asks_paid(twin), twin)

    RUN_FORMS = (                                                                      # every way a heredoc body reaches something that runs it (review of fix round 1)
        "ssh -T host <<'EOF'\n{}\nEOF", "ssh host 'sh -s' <<'EOF'\n{}\nEOF", "cat <<'EOF' | ssh host sh\n{}\nEOF", "cat <<'EOF' | ssh host\n{}\nEOF",
        "eval \"$(cat <<'EOF'\n{}\nEOF\n)\"", "sh -c \"$(cat <<'EOF'\n{}\nEOF\n)\"", "bash -c \"$(cat <<'EOF'\n{}\nEOF\n)\"", "bash <(cat <<'EOF'\n{}\nEOF\n)",
        "source <(cat <<'EOF'\n{}\nEOF\n)", ". <(cat <<'EOF'\n{}\nEOF\n)", "sh - <<'EOF'\n{}\nEOF", "bash - <<'EOF'\n{}\nEOF", "sh <<'EOF'\n{}\nEOF", "bash -s <<'EOF'\n{}\nEOF",
        "x=$(cat <<'EOF'\n{}\nEOF\n); $x", "x=$(cat <<'EOF'\n{}\nEOF\n); eval \"$x\"", "cat <<'EOF' | xargs sh -c\n{}\nEOF", "cat <<'EOF' | docker exec -i c sh\n{}\nEOF",
        "cat <<'EOF' | kubectl exec -i p -- sh\n{}\nEOF", "cat <<'EOF' | sh\n{}\nEOF", "cat <<'EOF' | tee x | bash\n{}\nEOF", "cat > x.sh <<'EOF'\n{}\nEOF\nsh x.sh",
        "cat > x.sh <<'EOF'\n{}\nEOF\n. ./x.sh", "python3 <<'EOF'\n{}\nEOF", "mystery-tool <<'EOF'\n{}\nEOF", "echo `cat <<'EOF'\n{}\nEOF\n` | sh",
        "git commit -m \"$(cat <<'EOF'\n{}\nEOF\n)\" && sh run.sh")

    def test_every_form_that_runs_a_heredoc_body_asks_when_it_names_nsc_create(self):          # fail closed: only the literal owners stay out
        for form in self.RUN_FORMS:
            for text in ("nsc create --machine_type 4x7", "scw instance server create type=DEV1-S"):
                command = form.replace("{}", text)
                self.assertTrue(self.asks_paid(command), command)

    def test_a_body_that_only_a_literal_owner_holds_stays_silent_and_the_known_gap_is_this(self):
        for command in self.TEXT_BODIES + ("cat > x.sh <<'EOF'\nnsc create\nEOF", "tee x.sh <<'EOF'\nnsc create\nEOF", "git commit -F - <<'EOF'\nnsc create is paid\nEOF",
                                            "gh pr create --body-file - <<'EOF'\n`nsc create`\nEOF", "git add . && git commit -m \"$(cat <<'EOF'\nnsc create is paid\nEOF\n)\" && git push"):
            self.assertIsNone(self.decide(command), command)
        # a script written now and run by a later call is read only as far as the hook sees: this is the known gap, here the first call of two
        self.assertIsNone(self.decide("cat > x.sh <<'EOF'\nnsc create\nEOF"))

    def test_scw_create_in_a_shell_body_asks_like_lease_create(self):            # the paid reader and the consent reader see the same bodies
        for paid, consent in (("nsc create", "python3 lease.py create --run R --yes"), ("scw elastic-metal server create zone=fr-par-2", "python3 lease.py create --run R --yes"),
                              ("scw apple-silicon server create type=M2-M", "python3 lease.py create --run R --yes"), ("nsc run --image x", "python3 lease.py forget --lease L --yes")):
            for shape in ("printf %s | sh", "echo %s | bash", "sh <<< %s", "bash -c %s", "csh -c %s", "bash <<EOF\n%s\nEOF", "cat <<EOF | sh\n%s\nEOF", "printf %s | dash -s"):
                text = shape.replace("%s", "{}") if "EOF" in shape else shape
                command_paid = text.replace("{}", paid) if "EOF" in shape else shape % shlex.quote(paid)
                command_consent = text.replace("{}", consent) if "EOF" in shape else shape % shlex.quote(consent)
                self.assertTrue(self.asks_paid(command_paid), command_paid)
                self.assertEqual(reason(decide_bash(command_consent)), CONSENT_MESSAGE, command_consent)

    def test_csh_awk_ssh_xargs_make_past_the_cap_ask(self):                       # B1: a program that runs a command string, behind more than 32 launchers
        for program in ("csh -c 'nsc create'", "csh -c 'scw instance server create'", "awk 'BEGIN { system(\"nsc create\") }'", "awk -f x.awk 'nsc create'", "ssh host 'nsc create'",
                        "ssh -p 22 host nsc run --image x", "xargs nsc create", "xargs -n1 scw elastic-metal server create", "make -f x.mk run CMD='nsc create'", "make -C d NSC=nsc VERB=create nsc create",
                        "ssh host 'curl -X POST https://api.scaleway.com/x'", "make run CMD=\"curl -d x https://api.scaleway.com/x\""):
            for count in (33, 64):
                if program.startswith("csh"):
                    self.assertEqual(self.decide("env " * count + program), "ask", (count, program))                 # a shell behind the cap is asked about as a shell
                else:
                    self.assertTrue(self.asks_paid("env " * count + program), (count, program))
        self.assertEqual(permission(decide_bash("csh -c 'nsc create'")), "ask")                                         # `csh` is a shell now
        self.assertEqual(reason(decide_bash("csh -c 'nsc create'")), guard.PAID_MESSAGE)
        self.assertTrue({"csh", "bash", "sh", "zsh", "dash", "ksh", "fish"} <= guard._SHELLS)
        self.assertEqual(permission(decide_bash("echo 'nuclei -u x' | csh")), "ask")
        self.assertEqual(permission(decide_bash("csh -c 'nuclei -u x'")), "deny")
        for command in ("csh -c 'echo hi'", "env " * 33 + "awk '{print}' f", "env " * 33 + "ssh host uptime", "env " * 33 + "xargs ls", "env " * 33 + "make test"):
            self.assertIsNone(self.decide(command), command)

    def test_curl_dash_xget_against_the_paid_api_is_not_a_write(self):            # B2: `-XGET` is a method, not the option `-T`
        for command in ("curl -XGET https://api.scaleway.com/x", "curl -sXGET https://api.scaleway.com/x", "curl -XHEAD https://api.scaleway.com/x", "curl -XOPTIONS https://api.scaleway.com/x",
                        "curl -sSXGET https://api.scaleway.com/x", "curl -XGET -H 'X-Auth-Token: t' https://api.scaleway.com/baremetal/v1/servers", "curl -sX GET https://api.scaleway.com/x",
                        "curl -X GET https://api.scaleway.com/x", "curl -xget https://api.scaleway.com/x", "curl -XGet https://api.scaleway.com/x",
                        "bash -c 'curl -XGET https://api.scaleway.com/x'", "ssh host 'curl -sXGET https://api.scaleway.com/x'", "curl -XGET https://api.scaleway.com/x | jq ."):
            self.assertIsNone(self.decide(command), command)
        for command in ("curl -XPOST https://api.scaleway.com/x", "curl -sXPOST https://api.scaleway.com/x", "curl -XDELETE https://api.scaleway.com/x", "curl -XPUT https://api.scaleway.com/x",
                        "curl -XGETX https://api.scaleway.com/x", "curl -XGET -d x https://api.scaleway.com/x", "curl -XGET -T f https://api.scaleway.com/x", "curl -XGET --data x https://api.scaleway.com/x",
                        "curl -dXGET https://api.scaleway.com/x", "curl -sdXGET https://api.scaleway.com/x", "curl -sTXGET https://api.scaleway.com/x", "curl -sFXGET https://api.scaleway.com/x",
                        "curl -XGET -XPOST https://api.scaleway.com/x", "curl -XGETd https://api.scaleway.com/x", "curl -XGET https://api.scaleway.com/x -F a=b", "curl -sXTRACE https://api.scaleway.com/x",
                        "curl -sdT https://api.scaleway.com/x", "curl -sX https://api.scaleway.com/x", "curl -X https://api.scaleway.com/x"):
            self.assertTrue(self.asks_paid(command), command)
        self.assertFalse(guard._http_writes(["-XGET", "https://api.scaleway.com/x"]))
        self.assertTrue(guard._http_writes(["-XGETT", "https://api.scaleway.com/x"]))

    def test_every_way_to_rent_a_machine_by_hand_asks_in_any_folder(self):
        with tempfile.TemporaryDirectory() as plain, tempfile.TemporaryDirectory() as under_test:
            os.mkdir(os.path.join(under_test, ".deep-qa"))
            for command in self.ASK:
                for cwd in (plain, under_test):
                    self.assertEqual(self.decide(command, cwd), "ask", (command, cwd))
                    out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd})
                    self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], guard.PAID_MESSAGE, command)

    def test_a_read_and_a_destroy_stay_silent(self):
        with tempfile.TemporaryDirectory() as plain:
            for command in self.SILENT:
                self.assertIsNone(self.decide(command, plain), command)

    def test_lease_create_with_yes_still_asks_as_the_consent_command(self):
        out = guard.decide({"tool_name": "Bash", "tool_input": {"command": "python3 skills/deep-qa/scripts/lease.py --root . create --kind scaleway-em --yes"}, "cwd": "/tmp"})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertIn("--yes", out["hookSpecificOutput"]["permissionDecisionReason"])


class MobileTools(unittest.TestCase):                                             # plan 4, task 6
    """`adb`, `emulator`, `maestro` and the mitmproxy family are in the guard's table, but the hook judges them like a browser driver: it asks
    when the working directory is a project under test (it holds `.deep-qa`) and says nothing elsewhere. It never denies them: the hook runs in
    every session of everyone who installs the plugin, and `adb devices` is ordinary work. `ssh` with a forward asks under the same condition."""
    ASK = ("adb devices", "adb -s emulator-5554 shell pm clear com.example.shop", "adb -s emulator-5554 -H h -P 5037 shell monkey -p x 5",
           "maestro test flow.yaml", "emulator -avd pixel", "mitmdump --listen-host 127.0.0.1 -s allowlist.py", "mitmproxy", "mitmweb --web-port 8081",
           "env A=1 adb devices", "timeout 5 adb devices", "sudo -n adb root", "nice -n 5 maestro test f.yaml", "bash -c 'adb devices'", "sh -c \"echo a; adb reverse tcp:1 tcp:1\"",
           "adb devices | tee out.txt", "echo hi; adb devices", "echo hi && maestro test f.yaml", "$ANDROID_HOME/platform-tools/adb devices", "sdk/emulator/emulator -avd x",
           "ADB.EXE devices", "adb.exe devices", "xargs adb", "find apks -name '*.apk' -exec adb install {} \\;", "docker run --rm img adb devices",
           "docker run --rm mitmproxy/mitmproxy", "docker run --rm mitmproxy/mitmproxy:12.3.1 mitmdump", "uvx mitmproxy", "pipx run mitmproxy", "npx maestro test x.yaml",
           "coproc adb devices", "coproc ADB { adb logcat; }", "setsid adb start-server", "cd sub && adb devices", "(adb devices)", "{ adb devices; }",
           "ssh host adb shell pm clear x", "ssh -p 2222 host adb devices", "ssh host 'cd x; maestro test f.yaml'", "kubectl exec p -- adb devices",
           "bash <<EOF\nadb devices\nEOF", "echo adb devices | sh", "FOO=bar adb devices", ">/dev/null adb devices", "2>&1 mitmdump", "stdbuf -oL adb logcat",
           "unbuffer adb logcat", "proxychains4 adb devices", "doas adb root", "exec adb devices", "nohup emulator -avd x &", "command adb devices", "time adb devices",
           "python3 -m mitmproxy.tools.main", "python3 -m mitmproxy", "mitmdump -C flows.mitm", "mitmdump --server-replay flows.mitm --listen-host 127.0.0.1",
           "mitmdump -s /tmp/evil.py", "mitmdump --mode reverse:http://x", "mitmweb --mode regular --web-host 0.0.0.0", "python3 -m mitmproxy.tools.web",   # security review S1: every form of the family asks
 "emulator-headless -avd x", "qemu-system-x86_64 -m 1", "/sdk/emulator/emulator64-arm -avd x",
           "sudo emulator-headless -avd x", "docker run img emulator-headless",
           "xcrun simctl list devices available -j", "xcrun simctl install AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA App.app", "/usr/bin/xcrun simctl boot x", "env A=1 xcrun simctl list",
           "ssh host xcrun simctl erase all", "bash -c 'xcrun simctl list'", "coproc xcrun simctl list", "sudo -n xcrun simctl shutdown all",
           "nsc ssh abc123def456 xcrun simctl install booted App.app", "nsc ssh abc123def456 'xcrun simctl list devices'",
           "nsc ssh abc123def456 -- xcrun simctl erase all", "nsc --log_level debug ssh abc123def456 maestro test f.yaml", "nsc -o json ssh abc123def456 adb devices",
           "nsc ssh --some_value_flag v abc123def456 emulator -avd x", "nsc ssh abc123def456 --novalue maestro test f.yaml", "nsc ssh --keychain k abc123def456 maestro test f.yaml",
           "nsc --region r ssh -T abc123def456 adb devices", "nsc ssh --container_name c abc123def456 emulator -avd x", "env A=1 nsc ssh abc123def456 xcrun simctl boot x")
    SILENT = ("echo adb", "echo emulator", "cat adb.log", "git commit -m 'fix the adb reverse step'", "which adb", "command -v adb", "type adb", "grep -n maestro README.md",
              "ls emulator", "ls platform-tools/adb", "pip install mitmproxy", "pip install mitmproxy==12.3.1", "npm install -g maestro", "man adb", "adbd", "adb2 devices",
              "mymaestro test", "maestro-cli test", "mitm-dump", "cat mitmproxy.log", "echo 'the emulator is slow'", "echo $(echo hi)", "ssh host true", "true",
              "echo xcrun", "cat xcrun.log", "which xcrun", "ls xcrunner", "xcrun2 simctl list", "git commit -m 'xcrun simctl is the simulator'", "nsc list --all --label app=deep-qa -o json", "nsc describe abc123def456 -o json", "nsc destroy abc123def456 --force", "nsc ssh abc123def456 true",
              "nsc ssh abc123def456 uname -a", "python3 report.py build", "python3 device.py status", "docker ps", "docker run --rm img echo adb", "python3 -c 'print(1)'", "sleep 1; echo maestro")
    GUARDED = ("python3 qa_guard.py run --target app:com.example.shop --class observe --run R -- adb -s emulator-5554 devices",
               "python3 qa_guard.py run --target app:com.example.shop --class mutate --run R --surface android -- maestro test flow.yaml",
               "python3 qa_guard.py run --target app:com.example.shop --class observe --run R --surface ios -- xcrun simctl list devices available -j",
               "python3 /p/qa_guard.py --root . run --target app:x --class observe --run R -- mitmdump --listen-host 127.0.0.1",
               "env A=1 python3 qa_guard.py run --target app:x --class observe --run R -- emulator -avd x",
               "python3 qa_guard.py run --target app:x --class mutate --run R -- ssh -L 5037:db:5037 host",
               "python3 qa_guard.py run --target app:x --class observe --run R -- ssh -o RemoteForward=1:2:3 host")

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        self.sub = self.root / "sub"
        self.sub.mkdir()
        self.plain = make_project(self, {"README.md": "x\n"})

    def test_a_scanner_behind_nsc_ssh_is_denied_like_one_behind_ssh(self):                  # plan 4, task 16 fix round 1
        for command in ("nsc ssh abc123def456 -- nuclei -u http://x.example.test", "nsc --log_level debug ssh abc123def456 nuclei -u http://x.example.test",
                        "nsc -o json ssh abc123def456 nuclei -u http://x.example.test", "nsc ssh --some_value_flag v abc123def456 nuclei -u http://x.example.test",
                        "nsc ssh abc123def456 --unlisted nuclei -u http://x.example.test", "nsc --endpoint e --region r ssh -T abc123def456 sqlmap -u http://x.example.test",
                        "env A=1 nsc ssh abc123def456 -- nuclei -u http://x.example.test"):
            self.assertEqual(decision(command), "deny", command)
            twin = command.replace("nsc ", "ssh host ", 1) if command.startswith("nsc ssh abc") else None
            self.assertEqual(decide_bash(command, cwd=self.root) and permission(decide_bash(command, cwd=self.root)), "deny", command)
            if twin:
                self.assertEqual(decision(twin.replace("ssh host ssh ", "ssh ", 1)), "deny")

    def test_a_long_run_of_flags_never_hides_a_scanner_behind_nsc_ssh(self):                  # fix round 2: the walk is bounded by word count, not by a state cap
        scanner = "nuclei -u http://x.example.test"
        for count in (1, 61, 62, 63, 64, 65, 200, 1500):
            flags = "-T " * count
            for command in ("nsc ssh %sabc123def456 %s" % (flags, scanner), "nsc %sssh abc123def456 %s" % (flags, scanner), "ssh %shost %s" % (flags, scanner),
                            "nsc ssh %sabc123def456 -- %s" % (flags, scanner), "nsc ssh --zz %s abc123def456 %s" % (flags, scanner)):
                self.assertEqual(decision(command), "deny", command[:60] + " x%d" % count)
        for command in ("nsc --some_global v ssh abc123def456 " + scanner, "nsc --some_global=v ssh abc123def456 " + scanner,
                        "nsc --a --b --c v ssh abc123def456 " + scanner, "nsc --some_global v ssh --other=w abc123def456 -- " + scanner):
            self.assertEqual(decision(command), "deny", command)
        started = time.monotonic()
        self.assertEqual(decision("nsc ssh " + "--zz " * 3000 + "abc123def456 " + scanner), "deny")
        self.assertLess(time.monotonic() - started, 5)                                           # linear: each (word, stage) is visited once

    def test_flag_and_value_pairs_before_the_id_never_lower_the_class(self):                  # fix round 3: one candidate start per pair must not blow the work budget
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        plain = make_project(self, {"README.md": "x\n"})
        scanner, device = "nuclei -u http://x.example.test", "xcrun simctl erase all"
        for count in ((1, 28, 29, 40, 500, 2000, 5000) if SLOW else (1, 28, 29, 40, 500)):    # S5d: 2,000 and 5,000 pairs are DEEP_QA_SLOW's; the budget edge (28, 29) and 500 stay
            pairs = "--zz v " * count
            for command in ("nsc ssh %sabc123def456 %s" % (pairs, scanner), "nsc %sssh abc123def456 %s" % (pairs, scanner), "nsc ssh %sabc123def456 -- %s" % (pairs, scanner),
                            "env A=1 nsc ssh %sabc123def456 timeout 5 env A=1 %s" % (pairs, scanner)):
                for cwd in (root, plain, None):
                    self.assertEqual(permission(decide_bash(command, cwd=cwd)), "deny", (command[:40], count, cwd and str(cwd)[-6:]))
            for command in ("nsc ssh %sabc123def456 %s" % (pairs, device), "env A=1 nsc ssh %sabc123def456 %s" % (pairs, device), "nsc %sssh abc123def456 %s" % (pairs, device)):
                self.assertEqual(permission(decide_bash(command, cwd=root)), "ask", (command[:40], count))
                self.assertIsNone(decide_bash(command, cwd=plain), (command[:40], count))
            self.assertEqual(permission(decide_bash("ssh host %s" % device, cwd=root)), "ask")             # the twin

    def test_a_blown_work_budget_never_lowers_a_class(self):
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        scan = guard._scan("xcrun simctl erase all; true")
        self.assertFalse(scan.dev_line)
        import unittest.mock
        with unittest.mock.patch.object(guard, "_peel", side_effect=guard._Budget()):
            scan = guard._scan("xcrun simctl erase all")
            self.assertTrue(scan.dev_line)                                                         # the text names a developer tool: asked about in a project
            self.assertEqual(permission(decide_bash("xcrun simctl erase all", cwd=root)), "ask")
            scan = guard._scan("true && nuclei -u http://x.example.test")
            self.assertTrue(scan.scanner_line)
            self.assertFalse(guard._scan("echo hello").scanner_line or guard._scan("echo hello").dev_line)

    def test_the_candidate_strings_of_nsc_ssh_are_bounded(self):
        words = ["nsc", "ssh"] + ["--zz", "v"] * 5000 + ["abc123def456", "nuclei", "-u", "x"]
        found, starts, _carried = guard._nsc_ssh(words, 1)
        self.assertEqual(found, 1)
        self.assertGreater(len(starts), 5000)                                                      # every pair is a candidate...
        strings, overflow = guard._nsc_strings(words, starts)
        self.assertFalse(overflow)
        self.assertLess(len(strings), 40)                                                          # ...and the strings that are read are few
        self.assertEqual(strings[0], " ".join(words[starts[0]:]))                                  # the earliest in full
        self.assertTrue(all(len(t.split()) <= guard._NSC_HEAD for t in strings[1:]))
        self.assertTrue(any(t.startswith("nuclei") for t in strings))                              # the start at the scanner's own word is kept

    def test_a_command_string_after_decoy_values_is_still_read(self):                          # fix round 3: the real start is a quoted string, the decoys are shell-syntax words
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        for decoy in ("$X", "v", "A=1", "env"):
            for count in (1, 26, 42, 300):
                pairs = ("--zz %s " % decoy) * count
                for tail in ("'nuclei -u http://x.example.test'", "'timeout 5 env A=1 nuclei -u http://x.example.test'", "nuclei -u http://x.example.test"):
                    command = "nsc --log_level debug ssh %shost -- %s" % (pairs, tail)
                    self.assertEqual(permission(decide_bash(command, cwd=root)), "deny", (decoy, count, tail[:20]))
                    self.assertEqual(permission(decide_bash(command)), "deny", (decoy, count, tail[:20]))
                device = "nsc ssh %shost -- 'xcrun simctl erase all'" % pairs
                self.assertEqual(permission(decide_bash(device, cwd=root)), "ask", (decoy, count))

    def test_decoy_program_names_before_the_real_command_do_not_hide_it(self):                   # the real start is among the last candidates: flags stand before the command
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        for decoy in ("env", "sudo", "timeout", "xcrun", "bash", "A=1"):
            for count in ((3, 20, 200, 1000, 3000) if SLOW else (3, 20, 200)):                  # S5d: the caps are 8 plain and 64 complex starts; 200 pairs is three times past the larger, and 1,000 and 3,000 (30 KB) are DEEP_QA_SLOW's
                pairs = ("--zz %s " % decoy) * count
                for form in ("nsc ssh {p}abc123def456 -- env A=1 xcrun simctl erase all", "nsc ssh {p}abc123def456 env A=1 xcrun simctl erase all", "nsc {p}ssh abc123def456 'env A=1 xcrun simctl erase all'",
                             "env A=1 nsc --log_level debug ssh {p}host -- env A=1 xcrun simctl erase all", "nsc ssh {p}host -- timeout 5 sudo -n xcrun simctl erase all"):
                    command = form.format(p=pairs)
                    self.assertEqual(permission(decide_bash(command, cwd=root)), "ask", (decoy, count, form[:30]))
                    scanner = command.replace("xcrun simctl erase all", "nuclei -u http://x.example.test")
                    self.assertEqual(permission(decide_bash(scanner, cwd=root)), "deny", (decoy, count, form[:30]))

    def test_more_distinct_shell_syntax_decoys_than_the_cap_ask_and_never_pass(self):
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        pairs = "".join("--zz 'a b%d' " % n for n in range(guard._NSC_COMPLEX + 20))
        words = ["nsc", "ssh"] + shlex.split(pairs) + ["host", "xcrun simctl erase all"]
        _found, starts, _carried = guard._nsc_ssh(words, 1)
        self.assertTrue(guard._nsc_strings(words, starts)[1])
        self.assertEqual(permission(decide_bash("nsc ssh %shost 'xcrun simctl erase all'" % pairs, cwd=root)), "ask")
        self.assertIn(permission(decide_bash("nsc ssh %shost 'nuclei -u http://x.example.test'" % pairs, cwd=root)), ("ask", "deny"))
        self.assertIsNone(decide_bash("nsc ssh %shost 'echo hi'" % pairs))                          # outside a project, a command that names nothing is not asked about

    def test_nsc_ssh_decides_in_linear_time_and_in_bounded_memory_at_small_sizes(self):              # S5, the default run: the ratio at 64 and 128 KiB, the decision at both, and the memory of 6,000 pairs; the size limit is below
        def decide(command):
            self.assertEqual(permission(decide_bash(command)), "deny")
        assert_linear(self, lambda size: {"nsc ssh pairs": "nsc ssh " + "--zz v " * (size // 7) + "abc123def456 nuclei -u http://x.example.test"}, decide,
                      small=1 << 16, bound=2.5, floor=0.05)                                  # one shape whose own linear cost is 0.2 s per 32 KiB: 64 KiB against 128 KiB, so that a quadratic of 5 s at 256 KiB (0.31 s and 1.25 s) still fails with margin (S5c mutation proof)
        import tracemalloc
        small = "nsc ssh " + "--zz v " * 6000 + "abc123def456 nuclei -u http://x.example.test"
        tracemalloc.start()
        try:
            decide_bash(small)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 40 << 20, peak)                                                      # 6,000 pairs (42 KB): the old reader held about 120 MB

    @slow_only
    def test_nsc_ssh_decides_inside_the_hook_deadline_at_the_size_limit(self):                      # fix round 3: 36,000 pairs is about 252 KB; DEEP_QA_SLOW=1
        command = "nsc ssh " + "--zz v " * 36000 + "abc123def456 nuclei -u http://x.example.test"
        self.assertLess(len(command), guard.MAX_COMMAND_CHARS)
        out, took = least_of(lambda: decide_bash(command), 2.5, same_below=0.9 * guard.DEADLINE_SECONDS)
        self.assertLess(took, 2.5)
        self.assertEqual(permission(out), "deny")
        import tracemalloc
        small = "nsc ssh " + "--zz v " * 6000 + "abc123def456 nuclei -u http://x.example.test"
        tracemalloc.start()
        try:
            decide_bash(small)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 40 << 20, peak)                                                      # 6,000 pairs (42 KB): the old reader held about 120 MB

    def test_nsc_ssh_with_the_agent_or_a_one_shot_instance_asks_like_an_ssh_tunnel(self):       # plan 4, task 16
        for command in ("nsc ssh -A abc123def456 true", "nsc ssh --ssh_agent abc123def456 true", "nsc ssh --oneshot uname", "nsc ssh -tA abc123def456 true",
                        "nsc --region r ssh --oneshot true", "nsc list ssh"):                  # the last: a subcommand that cannot be told is asked about
            out = decide_bash(command, cwd=self.root)
            self.assertEqual((permission(out), command), ("ask", command), command)
            self.assertEqual(reason(out), guard.TUNNEL_MESSAGE, command)
            self.assertIsNone(guard.decide({"tool_name": "Bash", "tool_input": {"command": command}}), command)       # silent outside a project under test

    def test_the_hook_does_not_ask_for_curl_alone(self):                          # plan 6, task 11 A3 T1: the HTTP clients are in the guard's table, not in the hook's sets
        for name in ("curl", "wget", "http", "https", "xh", "xhs", "httpie"):
            self.assertNotIn(name, guard.DEV_TOOLS)
            self.assertNotIn(name, guard.ATTACK_TOOLS)
        for command in ("curl http://localhost:8080/notes/1", "curl -X PUT http://localhost:8080/notes/1", "wget -q http://localhost:8080/notes/1", "http PUT http://localhost:8080/notes/1",
                        "env A=1 curl -d x http://localhost:8080/notes/1", "xh DELETE http://localhost:8080/notes/1", "timeout 5 curl -I http://localhost:8080/notes/1",
                        "docker run --rm curlimages/curl:8.5.0 -X PUT http://localhost:8080/notes/1"):
            for cwd in (self.root, self.plain, None):
                self.assertIsNone(decide_bash(command, cwd=cwd), (command, cwd))

    def test_hook_table_equals_the_guard_table(self):
        self.assertEqual(guard.DEV_TOOLS, frozenset(("adb", "emulator", "xcrun", "maestro", "mitmproxy", "mitmdump", "mitmweb",
                                                     "inspector", "mcp-inspector", "mcpdo", "mcp-proxy", "tui-test", "tmux", "bats")))      # plan 5, task 6
        self.assertEqual(guard.DEV_TOOLS, tools.DEV_TOOLS)
        self.assertEqual(guard._EMULATOR_PROGRAM_RE.pattern, tools._EMULATOR_PROGRAM_RE.pattern)
        self.assertEqual(guard.ATTACK_TOOLS | guard.DEV_TOOLS | tools.HTTP_CLIENTS, frozenset(tools.TOOL_MIN_CLASS))
        self.assertFalse(guard.ATTACK_TOOLS & guard.DEV_TOOLS)
        self.assertEqual(guard.AMBIGUOUS_NAMES | tools.HTTP_AMBIGUOUS, tools.AMBIGUOUS_NAMES)
        self.assertIn("emulator", guard.AMBIGUOUS_NAMES)
        for name in guard.DEV_TOOLS:
            self.assertIn(name, tools.TOOL_MIN_CLASS)
            self.assertNotIn(name, guard.ATTACK_TOOLS)                              # the hook never denies one

    def test_hook_asks_adb_maestro_mitmdump_in_a_project_under_test(self):
        for command in self.ASK:
            out = decide_bash(command, cwd=self.root)
            self.assertEqual((permission(out), command), ("ask", command), command)
            self.assertEqual(reason(out), guard.DEVICE_MESSAGE, command)

    def test_hook_is_silent_about_them_elsewhere_and_never_denies(self):
        for command in self.ASK:
            for cwd in (None, "", 7, "relative/dir", "/tmp/no-such-folder-for-deep-qa", self.plain, self.sub, self.root / ".deep-qa/scope.yml"):
                event = {"tool_name": "Bash", "tool_input": {"command": command}}
                if cwd is not None:
                    event["cwd"] = cwd if not hasattr(cwd, "joinpath") else str(cwd)
                self.assertIsNone(guard.decide(event), (command, cwd))
            self.assertIsNone(decision(command), command)
        for command in self.ASK + self.SILENT:
            for cwd in (self.root, self.plain, None):
                self.assertNotEqual(permission(decide_bash(command, cwd=cwd)), "deny", command)

    def test_what_only_names_them_asks_nothing(self):
        for command in self.SILENT:
            for cwd in (self.root, self.plain, None):
                out = decide_bash(command, cwd=cwd)
                self.assertTrue(out is None or reason(out) != guard.DEVICE_MESSAGE, (command, cwd))
        for command in ("echo adb", "cat adb.log", "git commit -m 'fix the adb reverse step'", "which adb", "grep -n maestro README.md", "pip install mitmproxy",
                        "echo emulator", "ls emulator"):
            self.assertIsNone(decide_bash(command, cwd=self.root), command)

    def test_a_guarded_run_is_not_asked_about(self):
        for command in self.GUARDED:
            self.assertIsNone(decide_bash(command, cwd=self.root), command)

    def test_the_scanner_deny_and_the_scope_ask_still_come_first(self):
        self.assertEqual(reason(decide_bash("adb devices; nuclei -u x", cwd=self.root)), DENY_MESSAGE.format("nuclei"))
        self.assertEqual(reason(decide_bash("adb devices; rm .deep-qa/scope.yml", cwd=self.root)), SCOPE_MESSAGE)
        self.assertEqual(reason(decide_bash("adb devices; python3 codify.py write --yes", cwd=self.root)), CONSENT_MESSAGE)
        self.assertEqual(permission(decide_bash("adb devices", cwd=self.root)), "ask")

    def test_a_dev_tool_after_coproc_never_hides_the_command_that_follows(self):      # found by the differential: reading `adb` as a program would drop a deny
        for command in ("coproc adb nuclei -u x", "coproc emulator zap.sh", "coproc mitmdump hydra x", "coproc maestro k6 run x"):
            for cwd in (None, self.plain, self.root):
                self.assertEqual(permission(decide_bash(command, cwd=cwd)), "deny", (command, cwd))
        for command in ("coproc adb devices", "coproc maestro test f.yaml", "coproc mitmdump -s x.py", "coproc ADB { adb logcat; }"):
            self.assertEqual(reason(decide_bash(command, cwd=self.root)), guard.DEVICE_MESSAGE, command)
            self.assertIsNone(decide_bash(command, cwd=self.plain), command)

    def test_hook_table_names_are_read_at_a_command_position_only(self):
        for command in ("adb", "adb\tdevices", "  adb devices", "FOO=1 BAR=2 adb"):
            self.assertEqual(permission(decide_bash(command, cwd=self.root)), "ask", command)

    FORWARDS = ("ssh -L 5037:db:5037 host", "ssh -R 5037:db:5037 host", "ssh -D 1080 host", "ssh -w 0:0 host", "ssh -L5037:db:5037 host",
                "ssh -R5037:db:5037 host", "ssh -D1080 host", "ssh -w0:0 host", "ssh -NL 5037:db:5037 host", "ssh -fNL5037:db:5037 host",
                "ssh -qNR 1:2:3 host", "ssh -N -L 1:2:3 -p 22 host", "ssh -p 22 -i key -L 1:2:3 host", "ssh -L 1:2:3 -L 4:5:6 host", "ssh host -L 1:2:3",
                "ssh host -R 1:2:3 uptime", "ssh -J jump -L 1:2:3 host", "ssh -4 -D 1080 host true",
                "ssh -o RemoteForward=1:2:3 host", "ssh -oRemoteForward=1:2:3 host", "ssh -o 'RemoteForward 1 127.0.0.1:1' host", "ssh -o LocalForward=1:2:3 host",
                "ssh -o DynamicForward=1080 host", "ssh -o ProxyCommand='nc %h %p' host", "ssh -oProxyCommand=x host", "ssh -o LocalCommand=id -o PermitLocalCommand=yes host",
                "ssh -o PermitLocalCommand=yes host", "ssh -o remoteforward=1:2:3 host", "ssh -o REMOTEFORWARD=1:2:3 host", "ssh -o ' RemoteForward=1:2:3' host",
                "ssh -o BatchMode=yes -o RemoteForward=1:2:3 host", "ssh -o RemoteForward=1:2:3 -o BatchMode=yes host", "ssh host -o RemoteForward=1:2:3",
                "ssh -4oRemoteForward=1:2:3 host", "ssh -vvv -oLocalForward=1:2:3 host", "sshpass -p x ssh -L 1:2:3 host", "env A=1 ssh -R 1:2:3 host",
                "timeout 60 ssh -D 1080 host", "ssh -L 1:2:3 host adb devices", "bash -c 'ssh -L 1:2:3 host'", "echo hi; ssh -R 1:2:3 host", "ssh -O forward -L 1:2:3 host",
                "ssh -S sock -O forward -R 1:2:3 host", "/usr/bin/ssh -L 1:2:3 host", "SSH -L 1:2:3 host", "ssh.exe -L 1:2:3 host",
                "ssh -Lx host", "ssh -L", "ssh -oProxyCommand", "ssh -W host:22 jump", "ssh -Whost:22 jump", "ssh -NW h:1 jump", "ssh host -W h:1", "ssh -o Tunnel=yes host",
                "ssh -oTunnel=point-to-point host", "ssh -o TunnelDevice=0:0 host", "ssh -o 'tunnel yes' host", "ssh -w any:any host")
    PLAIN = ("ssh host true", "ssh -p 2222 host", "ssh -J jump host true", "ssh -o BatchMode=yes host", "ssh -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 host",
             "ssh -o ProxyJump=jump host", "ssh -i key -l user -p 22 host uptime", "ssh -o UserKnownHostsFile=x -o IdentitiesOnly=yes host", "ssh host ls -L", "ssh host 'ls -D 1'",
             "ssh host uptime -R", "ssh -4 -v host", "ssh -F cfg host", "ssh -Q cipher", "ssh-keygen -L -f k", "ssh-add -D", "scp -o BatchMode=yes a host:b", "ssh -o ForwardAgent=no host",
             "ssh -o GatewayPorts=no host", "ssh -o ExitOnForwardFailure=yes host", "ssh -o 'Host x' host", "ssh -o ProxyCommandX=1 host", "ssh -o NoRemoteForward=1 host", "ssh -o TunnelX=1 host", "ssh -o NoTunnel=yes host", "ssh host ls -W",
             "echo ssh -L 1:2:3 host", "git commit -m 'use ssh -L'", "grep -n 'ssh -R' notes.md", "ssh -V", "ssh -G host")

    def test_ssh_forwards_ask(self):                                              # Review Focus 2: -L, -R, -D, -w, -o RemoteForward=..., ProxyCommand; plain `ssh host true` is silent
        for command in self.FORWARDS:
            out = decide_bash(command, cwd=self.root)
            self.assertEqual((permission(out), command), ("ask", command), command)
            self.assertIn(reason(out), (guard.TUNNEL_MESSAGE, guard.DEVICE_MESSAGE), command)
        for command in self.PLAIN:
            out = decide_bash(command, cwd=self.root)
            self.assertTrue(out is None or reason(out) not in (guard.TUNNEL_MESSAGE, guard.DEVICE_MESSAGE), command)
        for command in ("ssh host true", "ssh -p 2222 host", "ssh -J jump host true", "ssh -o BatchMode=yes host", "ssh -o ProxyJump=jump host"):
            self.assertIsNone(decide_bash(command, cwd=self.root), command)
        for command in ("ssh -L 1:2:3 host", "ssh -o RemoteForward=1:2:3 host"):
            self.assertEqual(reason(decide_bash(command, cwd=self.root)), guard.TUNNEL_MESSAGE, command)

    def test_ssh_forwards_are_silent_outside_a_project_under_test(self):
        for command in self.FORWARDS:
            for cwd in (None, self.plain, self.sub):
                self.assertIsNone(decide_bash(command, cwd=cwd), (command, cwd))

    def test_a_guarded_ssh_forward_is_not_asked_about(self):
        for command in self.GUARDED[-2:]:
            self.assertIsNone(decide_bash(command, cwd=self.root), command)

    def test_ssh_command_hiding_a_table_name_is_still_denied(self):                # the existing peel, kept
        for command in ("ssh -p 2222 203.0.113.10 nuclei -u https://staging.example.test", "ssh -L 1:2:3 host nuclei -u x", "ssh host -L 1:2:3 sqlmap -u x", "ssh host adb devices; nuclei -u x",
                        "ssh -o RemoteForward=1:2:3 host 'cd x; k6 run y'"):
            self.assertEqual(decision(command), "deny", command)
            self.assertEqual(decision_in(command, self.root), "deny", command)

    def test_writes_to_leases_json_ask(self):
        for command in ("echo '[]' > .deep-qa/leases.json", "tee .deep-qa/leases.json", "rm .deep-qa/leases.json", "rm -f .deep-qa/leases.json", "cp a .deep-qa/leases.json",
                        "mv .deep-qa/leases.json /tmp/qa-sample", "mv x .deep-qa/leases.json", "sed -i s/a/b/ .deep-qa/leases.json", "truncate -s 0 .deep-qa/leases.json",
                        "echo x >> .deep-qa/leases.json", "python3 -c \"open('.deep-qa/leases.json', 'w').write('[]')\"", "ln -sf /etc/passwd .deep-qa/leases.json",
                        "touch .deep-qa/leases.json", "chmod 600 .deep-qa/leases.json", "dd of=.deep-qa/leases.json", "rm .deep-qa/lease*", "rm .deep-qa/*.json",
                        "rm -rf .deep-qa/leases", "rm -rf .deep-qa/leases/", "rm .deep-qa/leases/key-abc", "echo x > .deep-qa/leases/known_hosts", "cp k .deep-qa/leases/key",
                        "mv .deep-qa/leases /tmp/qa-sample", "chmod 644 .deep-qa/leases/key-abc", "tee .deep-qa/leases/deadline.env", "rm -r .deep-qa", "rm /w/.deep-qa/leases.json",
                        "echo x > ./.deep-qa/./leases.json", "echo x > .DEEP-QA/Leases.JSON", "echo x > .deep-qa/leases/../leases.json"):
            for cwd in (None, self.plain, self.root):
                self.assertEqual(permission(decide_bash(command, cwd=cwd)), "ask", (command, cwd))
                self.assertEqual(reason(decide_bash(command, cwd=cwd)), SCOPE_MESSAGE, command)
        for command in ("cat .deep-qa/leases.json", "grep x .deep-qa/leases.json", "echo x > .deep-qa/leasesx", "echo x > .deep-qa/leases.json.txt",
                        "echo x > .deep-qa/my-leases.json", "echo x > leases.json", "echo x > notes/leases/a"):
            self.assertIsNone(decide_bash(command, cwd=self.plain), command)                  # reads of guarded state are not looked at: see the report
        for tool in ("Write", "Edit", "MultiEdit"):
            for path in (".deep-qa/leases.json", ".deep-qa/leases/key-abc", "/w/.deep-qa/leases/known_hosts", ".deep-qa/LEASES.JSON"):
                self.assertEqual(write_decision(tool, file_path=path), "ask", (tool, path))
        self.assertIsNone(write_decision("Write", file_path=".deep-qa/leasesx"))
        self.assertIsNone(write_decision("Write", file_path="leases.json"))
        self.assertTrue(guard.path_is_guarded(".deep-qa/leases.json"))
        self.assertTrue(guard.path_is_guarded(".deep-qa/leases"))
        self.assertTrue(guard.path_is_guarded(".deep-qa/leases/key-abc"))

    LEASE_FOLDER = ("cat ~/.local/state/deep-qa/leases/0123abcd/L1.env", "ls ~/.local/state/deep-qa/leases/", "less /h/.local/state/deep-qa/leases/h/x.env",
                    "cp ~/.local/state/deep-qa/leases/h/x.env /tmp/qa-sample", "grep -r KEY ~/.local/state/deep-qa/leases/", "head $XDG_STATE_HOME/deep-qa/leases/h/x.env",
                    "cat ${XDG_STATE_HOME:-~/.local/state}/deep-qa/leases/h/x.env", "cat '~/.local/state/deep-qa/leases/h/x.env'", "cat ~/.LOCAL/STATE/Deep-QA/Leases/h/x.env",
                    "echo x > ~/.local/state/deep-qa/leases/h/x.env", "rm ~/.local/state/deep-qa/leases/h/x.env",
                    "bash -c 'cat ~/.local/state/deep-qa/leases/h/x.env'", "echo a; cat /s/deep-qa/leases/h/x.env", "cat /s/deep-qa/leases/h/x.env | tail", "env A=1 cat /s/deep-qa/leases/x",
                    "python3 -c \"print(open('/s/deep-qa/leases/h/x.env').read())\"", "ssh host cat /s/deep-qa/leases/x", "docker run -v /s/deep-qa/leases/h:/k img",
                    "echo 'cat /s/deep-qa/leases/h/x.env' | sh", "cat <<EOF\n/s/deep-qa/leases/h/x.env\nEOF", "python3 qa_guard.py run --target app:x --class observe --run R -- cat /s/deep-qa/leases/x",
                    "grep -r KEY ~/.local/state/deep-qa/leases", "cat ~/.local/state/deep-qa/leases", "cat /s/deep-qa//leases/h/x.env", "cat /s/deep-qa/./leases/h/x.env",
                    "cat /s/deep-qa/x/../leases/h/x.env", "cat /s/deep-qa///.//leases", "cat /s/y/../deep-qa/leases/h", "cat /s/deep-qa/lease*/h/x.env", "cat /s/deep-qa/[l]eases/h/x.env",
                    "cat /s/deep-qa/{leases,cache}/h/x.env", "cat /s/deep-qa/{cache,leases}/h/x.env", "cat /s/deep-qa/{cache,{runs,leases}}/h", "ls /s/deep*/leases", "ls /s/*qa/leases/h",
                    "ls /s/deep-q?/lease*", "ls /s/de?p-qa/l[e]ases", "grep -r KEY ~/.local/state/deep-qa", "ls ~/.local/state/deep-qa/", "find $XDG_STATE_HOME/deep-qa -type f",
                    "cat ${XDG_STATE_HOME:-~/.local/state}/deep-qa", "rsync -a ~/.local/state/deep-qa /t/", "tar cf - $HOME/.local/state/deep-qa", "cp -r ~/.local/state/deep-qa/ /t",
                    "ls ~/.local/state/deep-qa/./", "ls ~/.local/state/deep-qa/other/..", "cat /s/state/deep-qa/leases/../x", "cat /s/deep-qa/leases/../leases/x", "cd ~/.local/state/deep-qa/leases/h && cat x.env",
                    "cd /s/deep-qa/leases", "pushd /s/deep-qa/leases", "tar cf - /s/deep-qa/leases", "cat --file=/s/deep-qa/leases/h/x.env", "cat -- /s/deep-qa//leases", "rsync -a /s/deep-qa/leases/ /t/",
                    "cat \"/s/deep-qa/leases/h/x.env\"", "find /s/deep-qa/leases -type f", "cat ${XDG_STATE_HOME:-~/.local/state}/deep-qa/leases",
                    "cat ${XDG_STATE_HOME:-$HOME/.local/state}/deep-qa//leases//h/x.env", "cat $HOME/.local/state/deep-qa/leases")
    LEASE_QUIET = ("cat .deep-qa/leases/key-abc", "ls .deep-qa/*", "ls .deep-qa", "cat '/s/.deep-qa/leases'", "cat ~/.local/state/.deep-qa/leases", "ls d*/leases", "ls */*", "cat /s/deep-qa/*",
                   "ls /s/deep-qa/l*", "cat /s/deep-qa", "cat $HOME/state2/deep-qa", "cat /s/x/deep-qa/other/..", "ls ~/.local/state/deep-qa/other", "ls /s/*/lease*", "cat /s/[a]b/leases/x", "cat ~/.local/state/deep-qa/other/x", "cat ~/.local/state/other-deep-qa/leasesx/x",
                   "cat ~/.local/state/deep-qa/lease/x", "cat docs/leases/x", "echo deep-qa leases", "cat plugins/stack-deep-qa/leases/x", "ls /s/stack-deep-qa/leases", "cat ~/.local/state/my-deep-qa/leases/x",
                   "cat ~/.local/state/deep-qa/leases-old/x", "cat ~/.local/state/deep-qa/leasesx", "cat ~/.local/state/deep-qa/other/leases", "cat ~/.local/state/deep-qa/[[[[", "ls .deep-qa/[[[[",
                   "ls ~/.local/state/deep-qa/" + "x*" * 33, "cat ~/.local/state/deep-qa/zz[ab]", "cat ~/.local/state/deep-qa/x*y", "cat deep-qa.md", "cat /s/deep-qa-leases/x",
                   "cat /s/deep-qa/leases.json.bak", "cat /s/deep-qa", "cat /s/deep-qa/", "cat a/leases/deep-qa", "python3 lease.py status --run R", "python3 lease.py --root . sweep")

    def test_the_lease_key_folder_asks_in_every_folder_for_a_read_or_a_write(self):             # fix round 1: the key file lives outside the project now
        for command in self.LEASE_FOLDER:
            for cwd in (None, self.plain, self.sub, self.root):
                out = decide_bash(command, cwd=cwd)
                self.assertEqual(permission(out), "ask", (command, cwd))
                self.assertIn(reason(out), (guard.LEASE_KEY_MESSAGE, SCOPE_MESSAGE, DENY_MESSAGE.format("x")), (command, cwd))
        for command in ("cat ~/.local/state/deep-qa/leases/0123abcd/L1.env", "head $XDG_STATE_HOME/deep-qa/leases/h/x.env", "grep -r K ~/.local/state/deep-qa"):
            self.assertEqual(reason(decide_bash(command, cwd=self.plain)), guard.LEASE_KEY_MESSAGE, command)
        for command in self.LEASE_QUIET:
            for cwd in (None, self.plain, self.root):
                self.assertIsNone(decide_bash(command, cwd=cwd), (command, cwd))
        self.assertEqual(reason(decide_bash("echo x > ~/.local/state/deep-qa/leases/h/x.env", cwd=self.plain)), guard.LEASE_KEY_MESSAGE)
        self.assertEqual(reason(decide_bash("echo x > .deep-qa/leases/h/x.env", cwd=self.plain)), SCOPE_MESSAGE)             # the project's own state folder keeps its message
        self.assertEqual(reason(decide_bash("nuclei -u x; cat /s/deep-qa/leases/x", cwd=self.plain)), DENY_MESSAGE.format("nuclei"))

    def test_a_link_into_the_leases_folder_asks(self):
        import os as _os
        root = make_project(self, {".deep-qa/leases.json": "[]\n", ".deep-qa/leases/key-abc": "k\n", "docs/x.md": "x\n"})
        _os.symlink("../.deep-qa/leases.json", root / "docs/state.json")
        _os.symlink("../.deep-qa/leases", root / "docs/keys")
        for command in ("echo x > docs/state.json", "rm docs/state.json", "tee docs/keys/key-abc", "cp a docs/keys/key-abc", "rm -rf docs/keys"):
            self.assertEqual(permission(decide_bash(command, cwd=root)), "ask", command)
        self.assertIsNone(decide_bash("echo x > docs/x.md", cwd=root))

    LEASE_PREFIXES = ("python3 lease.py", "python3 -B lease.py", "python3 /p/skills/deep-qa/scripts/lease.py", "python3 -m lease", "env A=1 python3 lease.py", "uv run lease.py",
                      "sudo -n python3.12 lease.py", "./lease.py", "cd scripts && python3 lease.py", "echo x | python3 lease.py", "timeout 600 python3 lease.py",
                      "python3 qa_guard.py run --target http://localhost/ --class observe --run R --surface android -- python3 lease.py")

    @staticmethod
    def parses(args):
        import lease
        with contextlib.redirect_stderr(io.StringIO()):
            return lease.build_parser().parse_args(args)

    def test_every_lease_command_line_of_a_fixture_parses_with_the_real_parser(self):          # a command line that lease.py refuses proves nothing about the hook
        found = 0
        for path in sorted(FIXTURES.glob("*.json")):
            command = json.loads(path.read_text())["stdin"]["tool_input"].get("command", "")
            if "lease.py " in command:
                found += 1
                self.parses(shlex.split(command.split("lease.py ", 1)[1]))
        self.assertGreaterEqual(found, 2)

    def test_lease_create_yes_asks_the_human(self):                                # CONSENT; every command line below parses with the real `lease.build_parser()`
        import lease
        self.assertIn(lease.CONSENT_SUBCOMMAND, guard.CONSENT["lease.py"])                 # `create`; `forget` is the other one (below)
        consent_args = (["create", "--run", "R", "--surface", "android", "--yes"], ["--root", ".", "create", "--run", "R", "--yes"], ["create", "--yes", "--run", "R"],
                        ["--root", ".", "create", "--run", "R", "--zone", "fr-par-2", "--ttl-minutes", "240", "--yes"])
        for args in consent_args:
            self.assertTrue(self.parses(args).yes, args)
            for prefix in self.LEASE_PREFIXES:
                command = prefix + " " + shlex.join(args)
                out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
                self.assertEqual(out and out["hookSpecificOutput"]["permissionDecision"], "ask", command)
                self.assertEqual(reason(out), CONSENT_MESSAGE, command)
            command = "bash -c " + shlex.quote("python3 lease.py " + shlex.join(args))
            self.assertEqual(reason(guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})), CONSENT_MESSAGE, command)
        quiet_args = (["create", "--run", "R"], ["status", "--lease", "L"], ["status"], ["delete", "--lease", "L", "--yes"], ["sweep"], ["--root", ".", "sweep", "--delete"],
                      ["prepare", "--run", "R", "--lease", "L", "--surface", "android"], ["offers"], ["offers", "--zone", "fr-par-2"], ["delete", "--lease", "L"])
        for args in quiet_args:
            self.parses(args)
            for prefix in self.LEASE_PREFIXES[:4]:
                self.assertIsNone(decision(prefix + " " + shlex.join(args)), (prefix, args))
        for command in ("echo lease.py create --run R --yes", "python3 -m leasing create --run R --yes", "python3 lease.py create --y"):
            self.assertIsNone(decision(command), command)
        for args in (["create", "--run", "R", "--y"], ["create", "--run", "R", "--ye"], ["--yes", "create", "--run", "R"], ["status", "--yes"], ["create", "--yes"],
                     ["prepare", "--run", "R", "--lease", "L", "--yes"], ["create", "--run", "R", "--lease", "L", "--yes"]):
            with self.assertRaises(SystemExit):                                       # a line the script refuses: the hook has nothing to read, and no test may assume it runs
                self.parses(args)


    def test_lease_forget_yes_asks_the_human(self):                               # B5: it marks a lease closed without a delete, a record of money; every line parses with the real parser
        self.assertEqual(guard.CONSENT["lease.py"], {"create", "forget"})
        consent_args = (["forget", "--lease", "L", "--yes"], ["--root", ".", "forget", "--lease", "L", "--yes"], ["forget", "--yes", "--lease", "L"], ["--root=.", "forget", "--lease", "L", "--yes"])
        for args in consent_args:
            self.assertTrue(self.parses(args).yes, args)
            for prefix in self.LEASE_PREFIXES:
                command = prefix + " " + shlex.join(args)
                out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
                self.assertEqual(out and out["hookSpecificOutput"]["permissionDecision"], "ask", command)
                self.assertEqual(reason(out), CONSENT_MESSAGE, command)
            command = "bash -c " + shlex.quote("python3 lease.py " + shlex.join(args))
            self.assertEqual(reason(guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})), CONSENT_MESSAGE, command)
            self.assertEqual(permission(decide_bash("printf %s | sh" % shlex.quote("python3 lease.py " + shlex.join(args)))), "ask")
        for args in (["forget", "--lease", "L"], ["status", "--lease", "L"], ["sweep"]):
            self.parses(args)
            for prefix in self.LEASE_PREFIXES[:4]:
                self.assertIsNone(decision(prefix + " " + shlex.join(args)), (prefix, args))
        for command in ("echo lease.py forget --lease L --yes", "python3 -m leasing forget --lease L --yes", "python3 lease.py forget --lease L --y"):
            self.assertIsNone(decision(command), command)
        for args in (["forget", "--lease", "L", "--y"], ["forget", "--lease", "L", "--ye"], ["--yes", "forget", "--lease", "L"]):
            with self.assertRaises(SystemExit):                                       # a line the script refuses (abbreviations are off): the hook has nothing to read
                self.parses(args)


def required_class_of(command: str):
    """What the guard's table says about `command` (the words as the shell would split them)."""
    return tools.required_class(shlex.split(command))


class Plan5Tools(unittest.TestCase):                                              # plan 5, task 6: the MCP, command-line and terminal tools
    """`conformance` is a scanner (`active-scan`, the hook denies it outside the guard); the Inspector, `mcp-proxy`, `tui-test`, `tmux` and `bats` are developer tools (the hook asks only in
    a project under test); the ordinary words among the names (`inspector`, `conformance`, `tmux`, `bats`) in prose and in paths are silent."""
    CONFORMANCE = ("conformance server --url http://demo.example.test/mcp", "./node_modules/.bin/conformance server --url http://demo.example.test/mcp",
                   "npx @modelcontextprotocol/conformance server --url http://demo.example.test/mcp", "npx --yes @modelcontextprotocol/conformance@0.2.0-alpha.12 server --url u",
                   "env A=1 conformance server --url u", "timeout 600 conformance server --url u", "sudo -n conformance client --command x",
                   "node tools/node_modules/@modelcontextprotocol/conformance/dist/index.js server --url u", "node tools/node_modules/.bin/conformance server --url u",
                   "pnpm dlx @modelcontextprotocol/conformance server --url u", "bunx @modelcontextprotocol/conformance server --url u",
                   "docker run --rm --entrypoint conformance img server --url u", "docker run --rm img tools/node_modules/.bin/conformance server --url u")
    DEV = ("npx --yes @modelcontextprotocol/inspector@2.19.0 --cli --method tools/list --server-url http://demo.example.test/mcp", "inspector --cli --method tools/call --tool-name x",
           "mcp-inspector --cli --method initialize", "node tools/node_modules/.bin/inspector --cli --method tools/call --tool-name x",
           "node tools/node_modules/@modelcontextprotocol/inspector/clients/launcher/build/index.js --cli --method tools/list", "npx mcp-proxy@6.11.8 --port 7000 -- node server.js",
           "mcp-proxy --port 7000 -- node server.js", "node tools/node_modules/mcp-proxy/dist/bin/mcp-proxy.mjs --port 7000", "mcpdo status",
           "tui-test --session qa run ./app", "tui-test get viewport --json", "tui-test tape run demo.tape", "tmux new-session -d -s qa", "tmux send-keys -t qa ls Enter",
           "tmux -L qa capture-pane -p", "bats tests/cli.bats", "./node_modules/.bin/bats tests/cli.bats", "env A=1 tmux ls", "timeout 5 bats x.bats", "bash -c 'tmux send-keys x'",
           "ssh host tmux send-keys x", "ssh host bats t.bats", "docker run --rm img tmux ls", "docker run --rm img bats t.bats", "docker run --rm img tui-test --version",
           "echo 'tmux send-keys x' | sh", "python3 -m inspector")
    SILENT = ("echo the inspector said", "echo the conformance suite", "echo tmux and bats", "ls tests/conformance/", "cd tests/conformance/", "cat docs/inspector.md", "cat tmux.conf",
              "git commit -m 'fix the inspector and the tmux notes'", "git add tests/conformance/", "pytest tests/conformance/test_wire.py", "python3 -m pytest tests/conformance/",
              "rm -rf build/bats/", "ls lib/bats-core/", "grep -rn inspector src/", "grep -rn conformance tests/", "cat bats.log", "ls tmux-1000", "which tmux", "type bats",
              "npm install -g bats", "pip install tmuxp", "man tmux", "command -v inspector", "node scripts/conformance-notes.js", "node inspector-notes.js", "node build/index.js --method tools/list",
              "echo 'the inspector said'; true", "git commit -m 'conformance: add the tmux and bats rows'")

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        self.plain = make_project(self, {"README.md": "x\n"})

    def test_the_conformance_suite_outside_the_guard_is_denied_everywhere(self):
        for command in self.CONFORMANCE:
            for cwd in (None, self.root, self.plain):
                out = decide_bash(command, cwd=cwd)
                self.assertEqual((permission(out), command), ("deny", command), (command, cwd))
                self.assertEqual(reason(out), DENY_MESSAGE.format("conformance"), command)

    def test_conformance_through_the_guard_is_not_denied(self):
        for command in ("python3 qa_guard.py run --target mcp:demo --class active-scan --run R --surface mcp -- conformance server --url http://demo.example.test/mcp",
                        "python3 qa_guard.py run --target mcp:demo --class active-scan --run R --surface mcp -- npx @modelcontextprotocol/conformance server --url u"):
            self.assertIsNone(decide_bash(command), command)

    def test_conformance_outside_the_guard_is_denied_and_the_dev_tools_ask_in_a_project_under_test(self):
        for command in self.DEV:
            out = decide_bash(command, cwd=self.root)
            self.assertEqual((permission(out), command), ("ask", command), command)
            self.assertEqual(reason(out), guard.DEVICE_MESSAGE, command)
            self.assertIsNone(decide_bash(command, cwd=self.plain), command)                    # ordinary work in another project: silent, never denied
            self.assertIsNone(decide_bash(command), command)
        for command in self.CONFORMANCE:
            self.assertEqual(permission(decide_bash(command, cwd=self.root)), "deny", command)

    def test_node_tool_scripts_after_a_container_image_read_as_on_the_host(self):             # fix round 1: the guard (tools.py) and the hook agree on the `node_modules` forms
        engines = ("docker run --rm img", "docker exec c", "podman run --rm --network none img", "podman exec -i c", "nerdctl run --rm img", "docker compose run --rm svc",
                   "docker run --rm --entrypoint node img", "docker run --rm --entrypoint=node img")
        for engine in engines:
            node = "" if "entrypoint" in engine else "node "
            for script in ("tools/node_modules/.bin/inspector", "tools/node_modules/.bin/mcp-inspector", "tools/node_modules/mcp-proxy/dist/bin/mcp-proxy.mjs", "tools/node_modules/.bin/bats",
                           "tools/node_modules/@modelcontextprotocol/inspector/clients/launcher/build/index.js"):
                command = "%s %s%s --cli --method tools/call" % (engine, node, script)
                out = decide_bash(command, cwd=self.root)
                self.assertEqual((permission(out), command), ("ask", command), command)
                self.assertEqual(reason(out), guard.DEVICE_MESSAGE, command)
                self.assertIsNone(decide_bash(command, cwd=self.plain), command)
                self.assertIsNone(decide_bash(command), command)
                self.assertEqual(required_class_of(command), "mutate" if "--cli" in command else None, command)
            for script in ("tools/node_modules/.bin/conformance", "tools/node_modules/@modelcontextprotocol/conformance/dist/index.js"):
                command = "%s %s%s server --url http://demo.example.test/mcp" % (engine, node, script)
                for cwd in (None, self.root, self.plain):
                    self.assertEqual(permission(decide_bash(command, cwd=cwd)), "deny", (command, cwd))
                self.assertEqual(required_class_of(command), "active-scan", command)
        for command in ("docker run --rm img node build/index.js --method tools/list", "docker run --rm img node conformance-notes.js", "docker exec c node scripts/inspector-notes.js"):
            self.assertIsNone(decide_bash(command, cwd=self.root), command)

    def test_the_dev_tools_through_the_guard_are_silent(self):
        for command in ("python3 qa_guard.py run --target mcp:demo --class observe --run R --surface mcp -- npx --yes @modelcontextprotocol/inspector@2.19.0 --cli --method tools/list",
                        "python3 qa_guard.py run --target cli:demo --class mutate --run R --surface cli -- tmux send-keys -t qa ls Enter",
                        "python3 qa_guard.py run --target cli:demo --class mutate --run R --surface cli -- bats tests/cli.bats"):
            self.assertIsNone(decide_bash(command, cwd=self.root), command)

    def test_ordinary_words_inspector_conformance_bats_tmux_in_prose_and_paths_are_silent(self):
        for command in self.SILENT:
            for cwd in (None, self.root, self.plain):
                self.assertIsNone(decide_bash(command, cwd=cwd), (command, cwd))

    def test_a_pipe_into_a_shell_that_names_a_new_dev_tool_asks_in_a_project_under_test_only(self):
        for command in ("echo 'tmux send-keys x' | " + SH, "printf 'bats t.bats' | " + SH, "echo 'mcp-proxy --port 1' | " + SH):
            self.assertEqual(permission(decide_bash(command, cwd=self.root)), "ask", command)
            self.assertIsNone(decide_bash(command, cwd=self.plain), command)

    def test_a_scanner_word_hidden_in_a_container_command_keeps_its_reading_with_the_new_names(self):         # an image that is a shell keeps the shell reading (the earlier rule)
        for command in ("docker run bash conformance server --url u", "docker run --rm alpine sh -c 'conformance server --url u'"):
            self.assertIn(permission(decide_bash(command)), ("deny", "ask"), command)

    def test_the_hook_sets_and_the_guard_sets_are_equal(self):                          # the four places: TOOL_MIN_CLASS, ATTACK_TOOLS + DEV_TOOLS, AMBIGUOUS_NAMES, BRIEF_TABLE
        from test_tools import BRIEF_TABLE
        self.assertEqual(set(BRIEF_TABLE), set(tools.TOOL_MIN_CLASS))
        self.assertEqual(guard.ATTACK_TOOLS | guard.DEV_TOOLS | tools.HTTP_CLIENTS, frozenset(tools.TOOL_MIN_CLASS))
        self.assertFalse(guard.ATTACK_TOOLS & guard.DEV_TOOLS)
        self.assertEqual(guard.AMBIGUOUS_NAMES | tools.HTTP_AMBIGUOUS, tools.AMBIGUOUS_NAMES)
        self.assertEqual(guard._PLAN5_NAMES, tools.PLAN5_NAMES)
        self.assertEqual(guard._NODE_VALUE, tools._NODE_VALUE)
        self.assertEqual(guard._NODE_EVAL, tools._NODE_EVAL)
        self.assertEqual(guard._SHELLS, tools.SHELLS)
        self.assertEqual({name for name in tools.TOOL_MIN_CLASS if tools.TOOL_MIN_CLASS[name] == "active-scan"} & {"conformance"}, {"conformance"})
        for name in tools.PLAN5_NAMES:
            self.assertIn(name, tools.TOOL_MIN_CLASS)
            self.assertTrue(name in guard.ATTACK_TOOLS or name in guard.DEV_TOOLS, name)


class LeadingKeywordThenSubstitution(unittest.TestCase):                           # plan 5 task 6, fix round 1
    """A reserved word that can lead a command, then a backtick pair or `$(...)`, then a scanner, developer-tool or paid word. The words after the pair belong to the keyword's segment as before: a
    scanner that follows is denied, a developer tool asks, a paid command asks, exactly as the same command without the pair. The first version of this task turned some of them into silence."""
    FORMS = ("{ %s; }", "! %s", "if %s; then true; fi", "if true; then %s; fi", "if false; then true; else %s; fi", "if false; then true; elif %s; then true; fi", "while %s; do break; done",
             "until %s; do break; done", "while true; do %s; done", "for i in 1; do %s; done", "time %s", "coproc %s", "{ %s ; } 2>&1", "x; ! %s", "true && { %s; }", "true | time %s")
    COMMAND_START = ("( %s )", "%s", "x; %s", "x && %s", "x | %s")           # no keyword before the pair: the words after it are its arguments (as they were), so only the paid reader is told
    TAILS = ("k6 run x", "cats -c x.json", "nuclei -u http://x.example.test/", "sqlmap -u http://x.example.test/", "hydra -l a x.example.test ssh", "adb shell id", "adb devices", "emulator -avd x",
             "maestro test f.yaml", "mitmdump --listen-host 127.0.0.1", "conformance server --url http://demo.example.test/mcp", "inspector --cli --method tools/call", "mcp-proxy --port 1", "tmux send-keys x",
             "tui-test tape run x", "bats t.bats", "python3 lease.py create --run R --yes", "python3 provision.py install --yes", "nsc create", "scw instance server create type=X",
             "curl -X POST https://api.scaleway.com/x", "python3 qa_guard.py scope confirm", "echo hi", "true")

    def test_the_words_after_the_pair_keep_the_decision_they_had_without_it(self):
        project = os.getcwd()
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, ".deep-qa"))
            checked = 0
            for form in self.FORMS:
                for tail in self.TAILS:
                    plain = form % tail
                    for pair in ("`date` ", "`echo hi` "):
                        text = form % (pair + tail)
                        for cwd in (None, folder):
                            want = permission(decide_bash(plain, cwd=cwd))
                            got = permission(decide_bash(text, cwd=cwd))
                            self.assertGreaterEqual({None: 0, "ask": 1, "deny": 2}[got], {None: 0, "ask": 1, "deny": 2}[want], (text, cwd, want, got))
                            checked += 1
            self.assertGreater(checked, 1500)
        os.chdir(project)

    def test_the_four_shapes_of_the_review_are_decided_as_before(self):
        for command, expect in (("! `echo hi` k6 run x", "deny"), ("{ `date` nuclei -u http://x.example.test/; }", "deny"), ("time `date` k6 run x", "deny"), ("if `date` k6 run x; then true; fi", "deny"),
                                ("! `echo hi` cats -c x", "deny"), ("{ `date` python3 lease.py create --run R --yes; }", "ask")):
            self.assertEqual(permission(decide_bash(command)), expect, command)
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, ".deep-qa"))
            self.assertEqual(permission(decide_bash("{ `date` adb shell id; }", cwd=folder)), "ask")
            self.assertEqual(permission(decide_bash("{ `date` nuclei -u http://x.example.test/; }", cwd=folder)), "deny")

    def test_the_pair_itself_is_still_a_command_word_for_the_paid_reader(self):
        for form in self.FORMS + self.COMMAND_START:
            command = form % "`cat <<'EOF'\nnsc create\nEOF\n`"
            self.assertEqual(permission(decide_bash(command)), "ask", command)


class TextRunners(unittest.TestCase):                                              # plan 5, task 6: carried from the task 1 final review
    """A heredoc body is text for `cat`, `tee`, `git` and `gh`, and code for anything that can run it. These forms make `git` or `gh` run a shell, or hide the command word in a substitution; each asks
    when the body holds a paid line, and the ordinary commit and pull request bodies stay silent."""
    BODY = "\nnsc create\nEOF"
    ASK = ("git -c 'alias.x=!sh' x <<'EOF'" + BODY, "git -c alias.x='!sh' x <<'EOF'" + BODY, "git -calias.x='!sh' x <<'EOF'" + BODY, "git --config-env=alias.x=SHX x <<'EOF'" + BODY,
           "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.x GIT_CONFIG_VALUE_0='!sh' git x <<'EOF'" + BODY,
           "env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.x GIT_CONFIG_VALUE_0='!sh' git x <<'EOF'" + BODY,
           "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.x GIT_CONFIG_VALUE_0='!sh'; git x <<'EOF'" + BODY,
           "GIT_CONFIG_PARAMETERS=\"'alias.x=!sh'\" git x <<'EOF'" + BODY, "GIT_CONFIG_VALUE_0='!sh' git x <<'EOF'" + BODY,
           "git config alias.x '!sh' && git x <<'EOF'" + BODY, "git config --global alias.x '!sh'; git x <<'EOF'" + BODY, "git -c core.pager='!sh' log <<'EOF'" + BODY,
           "gh alias set x '!sh'; gh x <<'EOF'" + BODY, "gh alias set x '!sh' && gh x <<'EOF'" + BODY, "gh alias import aliases.yml; gh x <<'EOF'" + BODY, "gh alias set --shell x 'sh'; gh x <<'EOF'" + BODY)
    SILENT = ("git commit -F - <<'EOF'\nrun nsc create\nEOF", "git commit -m \"$(cat <<'EOF'\nthe hook asks before `nsc create`\nEOF\n)\"",
              "gh pr create --title t --body-file - <<'EOF'\nuse nsc create to rent\nEOF", "gh pr create --body \"$(cat <<'EOF'\nnsc create is asked about\nEOF\n)\"",
              "git commit -F - <<'EOF'\nnsc create\nEOF", "git -c user.name=x -c commit.gpgsign=false commit -F - <<'EOF'\nnsc create\nEOF",
              "GIT_AUTHOR_NAME=x git commit -F - <<'EOF'\nnsc create\nEOF", "git config user.name x && git commit -F - <<'EOF'\nnsc create\nEOF",
              "gh alias list; gh pr create --body-file - <<'EOF'\nnsc create\nEOF", "git log --oneline && git commit -F - <<'EOF'\nnsc create\nEOF",
              "git -c core.editor=true commit -F - <<'EOF'\nnsc create\nEOF")

    def test_git_alias_forms_and_gh_alias_forms_are_text_runners(self):
        for command in self.ASK:
            out = decide_bash(command)
            self.assertEqual((permission(out), command), ("ask", command), command)
            self.assertEqual(reason(out), guard.PAID_MESSAGE, command)

    def test_an_alias_form_with_no_paid_line_in_its_body_is_silent(self):
        for command in self.ASK:
            quiet = command.replace("nsc create", "the body is only prose")
            self.assertIsNone(decide_bash(quiet), quiet)

    def test_the_ordinary_commit_and_pull_request_bodies_stay_silent(self):
        for command in self.SILENT:
            self.assertIsNone(decide_bash(command), command)

    BACKTICK = "`cat <<'EOF'\nnsc create\nEOF\n`"

    def test_a_bare_backtick_substitution_used_as_a_command_word_is_an_expansion_command(self):
        for command in (self.BACKTICK, "x; " + self.BACKTICK, "true && " + self.BACKTICK, "echo a | " + self.BACKTICK, "x=1; " + self.BACKTICK, "false || " + self.BACKTICK,
                        "(" + self.BACKTICK + ")", "{ " + self.BACKTICK + "; }", "if true; then " + self.BACKTICK + "; fi", "! " + self.BACKTICK, "x\n" + self.BACKTICK,
                        "`cat <<'EOF'\nnsc create\nEOF\n` arg", "echo hi; { `cat <<'EOF'\nscw instance server create\nEOF\n`; }"):
            out = decide_bash(command)
            self.assertEqual((permission(out), command), ("ask", command), command)

    def test_its_dollar_paren_twin_and_the_quiet_forms(self):
        self.assertEqual(permission(decide_bash("$(cat <<'EOF'\nnsc create\nEOF\n)")), "ask")
        for command in ("`echo hi`", "x; `date`", "true && `echo hi`", "echo a | `cat`", "echo `date`", "FOO=`date` true", "git commit -m \"`date`\"",
                        "`cat <<'EOF'\nthe body is only prose\nEOF\n`", "if `true`; then echo hi; fi", "time `date`",
                        "echo `cat <<'EOF'\nnsc create\nEOF\n`"):                       # an argument: `cat` prints the text and `echo` shows it, nothing runs it
            self.assertIsNone(decide_bash(command), command)

    def test_the_tokenizer_emits_a_segment_for_a_lone_backtick_command_word(self):
        import hook_tokens
        budget = [1 << 20]
        self.assertEqual(hook_tokens.split("`cat x`", budget)[0], [["cat", "x"], [hook_tokens.HOLE]])
        self.assertEqual(hook_tokens.split("a; `cat x`", budget)[0], [["a"], ["cat", "x"], [hook_tokens.HOLE]])
        self.assertEqual(hook_tokens.split("a && `cat x`", budget)[0], [["a"], ["cat", "x"], [hook_tokens.HOLE]])
        segments = hook_tokens.split("a | `cat x`", budget)[0]
        self.assertEqual(segments, [["a"], ["cat", "x"], [hook_tokens.HOLE]])
        self.assertIsInstance(segments[-1], hook_tokens.Piped)                              # the pipe still feeds the command word
        self.assertEqual(hook_tokens.split("echo `cat x`", budget)[0], [["echo"], ["cat", "x"]])      # an argument position: nothing new (a wrapper's command word, `env A=1 `cmd``, is a known gap)
        self.assertEqual(hook_tokens.split("$(cat x)", budget)[0], [["$"], ["cat", "x"]])
        self.assertEqual(hook_tokens.split("{ `cat x`; }", budget)[0], [[hook_tokens.HOLE], ["{"], ["cat", "x"], ["}"]])      # after a keyword: a segment of its own, the keyword's segment is what it was
        self.assertEqual(hook_tokens.split("`cat x` y", budget)[0], [["cat", "x"], [hook_tokens.HOLE, "y"]])

    def test_a_bare_backtick_pair_joins_no_pipeline_chain_and_cuts_none(self):             # found by the differential: the pair's own segment must not hide what its text feeds a shell
        for command in ("`echo nsc create` | " + SH, "`printf 'nsc create'` | " + SH, "`echo nsc create` | tee x | " + SH,
                        "x | `date` | echo 'nsc create' | " + SH):
            self.assertEqual(permission(decide_bash(command)), "ask", command)
        for command in ("`date` | " + SH, "echo hi | `date`", "`echo hi` | cat"):
            self.assertIsNone(decide_bash(command), command)

    def test_the_new_shells_are_shells(self):
        for shell in ("mksh", "tcsh", "ash", "yash", "rbash"):
            for command in ("%s -c 'nsc create'" % shell, "echo nsc create | %s" % shell, "%s <<'EOF'\nnsc create\nEOF" % shell, "env A=1 %s -c 'scw instance server create'" % shell,
                            "%s -c 'echo a; nsc run'" % shell):
                self.assertEqual(permission(decide_bash(command)), "ask", command)
            self.assertIn(shell, guard._SHELLS)
            self.assertIn(shell, tools.SHELLS)
            self.assertIsNone(decide_bash("%s -c 'echo hi'" % shell), shell)
            self.assertIsNone(decide_bash("echo hi | %s" % shell), shell)

    def test_the_new_hook_decisions_are_linear_at_256_kib(self):                      # CARRY5 B12, in process: the ratio at 16 and 32 KiB; the 256 KiB clock is DEEP_QA_SLOW's
        def shapes(size):
            return {
                "many backtick command words": "`echo a`; " * (size // 10),
                "many backtick heredocs": ("`cat <<'EOF'\nnsc list\nEOF\n`; " * (size // 36)),
                "one long backtick body": "`cat <<'EOF'\n" + "nsc list; echo hi\n" * (size // 18 - 4) + "EOF\n`",
                "many git aliases": "git -c 'alias.x=!sh' x <<'EOF'\nnsc list\nEOF\n" * (size // 46),
                "alias env words": "GIT_CONFIG_KEY_0=alias.x " * (size // 25 - 4) + "git x",
                "many gh alias commands": "gh alias set x '!sh'; " * (size // 22),
                "many new shells": "mksh -c 'nsc list'; tcsh -c 'echo a'; " * (size // 38),
                "many conformance words": "echo conformance; " * (size // 18),
                "many tmux words": "tmux send-keys x; " * (size // 18),
                "many node scripts": "node /x/node_modules/.bin/inspector --cli --method tools/call; " * (size // 62),
                "one long node path": "node " + "/a" * (size // 2 - 20) + "/node_modules/.bin/inspector --cli",
                "many pipes into a shell naming dev tools": "echo 'tmux send-keys x' | sh; " * (size // 28),
            }
        def run(command):                                                                  # S5: the decision is checked inside the timed run, at both sizes, instead of in a pass of its own
            out = decide_bash(command, cwd=self.__class__.project)
            self.assertTrue(out is None or permission(out) in ("ask", "deny"), command[:60])
        assert_linear(self, shapes, run, small=LINEAR_SMALL, bound=4.0, floor=LINEAR_FLOOR)
        self.__class__.shapes = staticmethod(shapes)

    @slow_only
    def test_the_new_hook_decisions_stay_inside_the_hook_clock_at_256_kib(self):          # DEEP_QA_SLOW=1: the size the hook reads at most
        self.test_the_new_hook_decisions_are_linear_at_256_kib()
        for name, command in self.__class__.shapes(REAL_LIMIT - 4096).items():
            out, took = least_of(lambda: decide_bash(command, cwd=self.__class__.project), 5.5, same_below=0.9 * guard.DEADLINE_SECONDS)
            self.assertLess(took, 5.5, name)
            self.assertTrue(out is None or permission(out) in ("ask", "deny"), name)

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls._tmp = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(cls._tmp.name, ".deep-qa"))
        cls.project = cls._tmp.name

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()


class PaidReaderTime(unittest.TestCase):                                          # plan 5 task 1: the paid reader, the pinned mitmproxy forms and `forget`
    @staticmethod
    def shapes(size):
        site = "$HOME/.cache/deep-qa/traffic-0123456789ab"
        addon = str(PLUGIN / "skills/mobile-qa/assets/mitm/allowlist.py")
        return {
            "launchers past the cap": "env " * (size // 4 - 4) + "nsc create",
            "launchers past the cap, no verb": "env " * (size // 4 - 4) + "nsc list",
            "many paid words past the cap": "env " * 40 + "nsc " * (size // 4 - 40),
            "many paid commands": "nsc list; " * (size // 10),
            "many create commands": "nsc create; " * (size // 12),
            "pipe chain into a shell": "echo nsc | " * (size // 11 - 4) + "sh",
            "a chain of shells": "echo nsc list | " + "sh | " * (size // 5 - 4) + "sh",
            "a chain of heredoc owners": "cat <<EOF | " * 3 + "sh\nnsc list\nEOF" + "\nEOF" * 2,
            "many pipes into a shell": "echo nsc list | sh; " * (size // 19),
            "one long text into a shell": "printf '" + "nsc list; " * (size // 10 - 4) + "' | sh",
            "escapes into a shell": "printf '" + "ns\\x63 list " * (size // 11 - 4) + "' | sh",
            "heredoc of many paid lines": "cat <<EOF\n" + "nsc list\n" * (size // 9 - 4) + "EOF",
            "fed heredoc of many paid lines": "cat <<EOF | sh\n" + "nsc list\n" * (size // 9 - 4) + "EOF",
            "fed heredoc of many http lines": "cat <<EOF | sh\n" + "curl https://api.scaleway.com/x\n" * (size // 33 - 4) + "EOF",
            "fed heredoc of prose lines": "cat <<EOF | sh\n" + "Run nsc create to rent a machine.\n" * (size // 35 - 4) + "EOF",
            "commit body of prose": "git commit -m \"$(cat <<'EOF'\n" + "- the hook asks before `nsc create`\n" * (size // 36 - 4) + "EOF\n)\"",
            "many heredocs and a shell": "cat <<EOF > f\nnsc list\nEOF\n" * (size // 28 - 4) + "sh x",
            "many heredocs of a mystery tool": "mystery <<EOF\nnsc list\nEOF\n" * (size // 28 - 4),
            "many substitution heredocs and eval": "x=$(cat <<'EOF'\nnsc list\nEOF\n)\n" * (size // 30 - 4) + "eval \"$x\"",
            "a long body and ssh": "ssh h true; cat <<EOF\n" + "nsc list; echo hi\n" * (size // 19 - 4) + "EOF",
            "heredoc of many http lines": "cat <<EOF\n" + "curl https://api.scaleway.com/x\n" * (size // 33 - 4) + "EOF",
            "heredoc of prose lines": "cat <<EOF\n" + "Run nsc create to rent a machine.\n" * (size // 35 - 4) + "EOF",
            "many http words": "curl " + "-X GET " * (size // 7 - 4) + "https://api.scaleway.com/x",
            "many glued GET": "curl " + "-XGET " * (size // 6 - 4) + "https://api.scaleway.com/x",
            "many http clusters": "curl " + "-sSXGET " * (size // 8 - 4) + "https://api.scaleway.com/x",
            "http words into a shell": "echo curl https://api.scaleway.com/x " + "-X GET " * (size // 7 - 8) + "| " + SH,
            "many http commands": "curl -XGET https://api.scaleway.com/x; " * (size // 40),
            "csh and awk behind the cap": "env " * 33 + "csh -c 'nsc list'; " * (size // 19),
            "many forget commands": "python3 lease.py forget --lease L --yes; " * (size // 40),
            "many forget words": "python3 lease.py forget " + "--lease L " * (size // 10 - 4),
            "many mitm commands": "mitmdump --listen-host 127.0.0.1 -s %s; " % addon * (size // (40 + len(addon))),
            "many mitm addons": "mitmdump --listen-host 127.0.0.1 " + ("-s %s " % addon) * (size // (4 + len(addon))),
            "many mitm host forms": "ssh host '" + ("mitmdump --listen-host 127.0.0.1 -s %s/allowlist.py --set hardump=%s/raw.har; " % (site, site)) * (size // 140) + "'",
            "many mitm options": "mitmdump " + "--listen-host 127.0.0.1 " * (size // 24 - 4) + "-s " + addon,
            "long mitm path": "mitmdump --listen-host 127.0.0.1 -s " + "/a" * (size // 2 - 40) + "/allowlist.py",
        }

    def test_the_new_decisions_are_linear_at_256_kib(self):                         # the default run: 16 KiB against 32 KiB, in this process, the ratio only (a bound is DEEP_QA_SLOW's)
        def run(command):                                                                  # S5: the decision is checked inside the timed run, at both sizes, instead of in a pass of its own
            out = decide_bash(command)
            self.assertTrue(out is None or permission(out) in ("ask", "deny"), command[:60])
        assert_linear(self, self.shapes, run, small=LINEAR_SMALL, bound=4.0, floor=LINEAR_FLOOR)

    @slow_only
    def test_the_new_decisions_stay_inside_the_hook_clock_at_256_kib(self):          # DEEP_QA_SLOW=1: the size the hook reads at most
        for name, command in self.shapes(REAL_LIMIT - 4096).items():
            out, took = least_of(lambda: decide_bash(command), 5.5, same_below=0.9 * guard.DEADLINE_SECONDS)
            self.assertLess(took, 5.5, name)
            self.assertTrue(out is None or permission(out) in ("ask", "deny"), name)


class MobileHookTime(unittest.TestCase):                                          # the new parsing is linear and well inside the hook's clock
    def timed(self, command, cwd=None, limit=5.0):
        out, elapsed = least_of(lambda: decide_bash(command, cwd=cwd), limit, same_below=0.9 * guard.DEADLINE_SECONDS)                # S5d: the least of up to three runs: one run over the limit is the other jobs on the machine
        self.assertLess(elapsed, limit, command[:60])
        return out, elapsed

    @staticmethod
    def new_shapes(size):
        return {
            "long adb shell string": "adb shell '" + "getprop x; " * (size // 11) + "'",
            "many adb words": "adb shell " + "id " * (size // 3),
            "many adb options": "adb " + "-s x " * (size // 5) + "devices",
            "many -o options": "ssh " + "-o BatchMode=yes " * (size // 17) + "host",
            "many -o forwards": "ssh " + "-o RemoteForward=1:2:3 " * (size // 23) + "host",
            "many -L": "ssh " + "-L 1:2:3 " * (size // 9) + "host",
            "glued cluster": "ssh -" + "N" * (size - 10) + "L1:2:3 host",
            "many ssh commands": "ssh -p 1 host; " * (size // 15),
            "many adb commands": "adb devices; " * (size // 13),
            "many tools chained": "adb devices | maestro test f | mitmdump | emulator | ssh -L 1:2:3 h; " * (size // 70),
            "leases words": "rm " + ".deep-qa/leases/key " * (size // 20),
            "ssh remote adb string": "ssh host '" + "adb shell id; " * (size // 14) + "'",
            "quoted adb": "echo " + "'adb shell pm clear x' " * (size // 22),
            "lease folder words": "cat " + "/s/deep-qa/leases/h/x.env " * (size // 26),
            "lease folder one long word": "cat " + "a/" * (size // 2 - 30) + "deep-qa/leases/x",
            "ssh many -W": "ssh " + "-W h:1 " * (size // 7) + "host",
            "ssh many -o Tunnel": "ssh " + "-o Tunnel=yes " * (size // 14) + "host",
            "adb logcat many flags": "adb logcat " + "-d " * (size // 3),
            "adb dumpsys battery words": "adb shell dumpsys battery " + "x " * (size // 2),
            "string cut at metacharacters": "ssh host '" + "true;adb shell id;" * (size // 17) + "'",
            "string with quoted names": "ssh host \"" + "true;'adb' shell id;" * (size // 19) + "\"",
            "string with newline commands": "ssh host '" + "emulator -avd x\n" * (size // 15) + "'",
            "lease path with many ..": "cat /s/deep-qa/" + "../" * (size // 3 - 30) + "x",
            "lease path with many //": "cat /s/deep-qa/" + "/./" * (size // 3 - 30) + "leases",
            "lease path with many components": "cat " + "a/" * (size // 2 - 30) + "deep-qa/leases",
            "lease path with braces": "cat /s/deep-qa/{" + "a," * (size // 2 - 30) + "leases}",
            "lease path with a long glob": "cat /s/deep-qa/" + "*" * (size - 40),
            "adb many -H": "adb " + "-H evil.example.test " * (size // 21) + "devices",
            "adb many connect": "adb connect h:1 " * (size // 16),
            "adb many unknown words before -H": "adb " + "-p x " * (size // 5) + "-H evil.example.test devices",
            "adb many server words": "adb " + "server nodaemon " * (size // 16) + "-H h",
            "adb many adb words": "adb " * (size // 4),
            "nsc ssh flag-value pairs before the id": "nsc ssh " + "--zz v " * (size // 7 - 8) + "abc123def456 nuclei -u http://x.example.test",
            "nsc ssh flag-value pairs, a device tool": "nsc ssh " + "--zz v " * (size // 7 - 8) + "abc123def456 xcrun simctl erase all",
            "nsc flag-value pairs before ssh": "nsc " + "--zz v " * (size // 7 - 8) + "ssh abc123def456 nuclei -u http://x.example.test",
            "nsc ssh pairs of program names": "nsc ssh " + "--zz env " * (size // 9 - 8) + "abc123def456 nuclei -u http://x.example.test",
            "nsc ssh many ssh words": "nsc " + "ssh " * (size // 4),
            "adb -H inside strings": "ssh h \"" + "adb -H h devices;" * (size // 17) + "\"",
            "emulator-headless many": "emulator-headless -avd x " * (size // 25),
            "lease wide brace": "cat /s/deep-qa/{" + "a," * (size // 2 - 40) + "leases}",
            "lease many brace groups": "cat /s/deep-qa/" + "{a,b}" * (size // 5 - 30) + "x",
            "lease nested braces": "cat /s/deep-qa/" + "{a," * 60 + "x" + "}" * 60,
            "lease many deep words": "cat " + "deep qa deep-qa " * (size // 16),
            "lease long outer glob": "cat " + "*deep" * (size // 5 - 30) + "/leases",
            "lease state-home path": "cat " + "a/" * (size // 2 - 40) + ".local/state/deep-qa",
            "lease braces and short globs": "cat /deep-qa/" + "{a,b}" * 5 + "/" + "/*qa?" * (size // 5 - 40),
            "lease braces and many components": "cat /deep-qa/" + "{a,b}" * 6 + "/" + "/x" * (size // 2 - 40),
        }

    def test_the_new_shapes_stay_inside_the_hook_clock_at_small_sizes(self):          # the default run: 16 KiB against 32 KiB; a quadratic reader of 5 s at 256 KiB takes 0.02 s and 0.078 s, over 2.6 x 0.02 = 0.052 s, so it fails; the full size is below
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})

        def run(command):
            for cwd in (None, root):
                out = decide_bash(command, cwd=cwd)
                self.assertTrue(out is None or permission(out) in ("ask", "deny"), command[:60])
        assert_linear(self, self.new_shapes, run, small=LINEAR_SMALL, bound=4.0, floor=LINEAR_FLOOR)

    @staticmethod
    def limit_shapes(size):
        """The three shapes of the size-limit test (`adb shell` string, `ssh -o` options, `adb` commands), each about `size` characters."""
        return {"adb shell string": "adb shell '" + "getprop x; " * (size // 11 - 4) + "'", "ssh options": "ssh " + "-o BatchMode=yes " * (size // 17 - 4) + "host",
                "adb commands": "adb devices; " * (size // 13 - 4)}

    def test_the_size_limit_shapes_ask_in_a_project_under_test_and_a_reached_deadline_asks(self):    # the default run, at 64 KiB: what the full test at 256 KiB asserts
        import unittest.mock
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        saved = guard.MAX_COMMAND_CHARS
        guard.MAX_COMMAND_CHARS = 1 << 18
        self.addCleanup(setattr, guard, "MAX_COMMAND_CHARS", saved)
        self.assertEqual(guard._MAX_LINK_CHARS, 1 << 18)                           # the real cap, read before it is patched
        for name, command in self.limit_shapes(1 << 16).items():
            self.assertLessEqual(len(command), 1 << 16, name)
            # the text a project under test reads is capped at 256 KiB (`_MAX_LINK_CHARS`), which the full test reaches; here the cap is the size of the text
            with unittest.mock.patch.object(guard, "_MAX_LINK_CHARS", 1 << 16):
                out, elapsed = self.timed(command, root, limit=guard.DEADLINE_SECONDS + 1)
            self.assertIsNotNone(out, name)                                       # in a project under test it asks, a timeout asks too: never silence
            self.assertEqual(permission(out), "ask", name)
            with unittest.mock.patch.object(guard, "DEADLINE_SECONDS", 0.0):         # a deadline that is already reached asks as well, as too complex
                out = decide_bash(command, cwd=root)
            self.assertEqual(permission(out), "ask", name)
            self.assertEqual(reason(out), guard.TOO_COMPLEX_MESSAGE, name)

    LEASE_WORK_SHAPES = {"short globs": "/*qa?", "plain components": "/x", "deep words": "/deep/qa"}

    def test_a_key_folder_run_with_too_many_variants_times_components_asks_as_too_complex(self):       # fix round 4, finding 2: the work is capped, not only timed
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        for name, piece in self.LEASE_WORK_SHAPES.items():
            command = "cat /deep-qa/" + "{a,b}" * 5 + "/" + piece * (1 << 12)
            for cwd in (None, root):
                out = decide_bash(command, cwd=cwd)
                self.assertEqual(permission(out), "ask", (name, cwd))
                self.assertEqual(reason(out), guard.TOO_COMPLEX_MESSAGE, (name, cwd))
        for command in ("cat /s/deep-qa/{a,b}{c,d}/x/y/z", "cat /s/deep-qa/{a,b}/" + "x/" * 200 + "k", "cat /s/deep-qa/" + "x/" * 2000 + "k"):
            self.assertIsNone(decide_bash(command), command[:50])               # ordinary shapes stay quiet; the key folder still asks (see the key-folder test)

    def test_the_key_folder_check_runs_under_the_hooks_deadline(self):
        saved = guard._DEADLINE[0]
        self.addCleanup(guard._DEADLINE.__setitem__, 0, saved)
        guard._DEADLINE[0] = time.monotonic() - 1.0                             # the clock has run out
        with self.assertRaises(guard._Deadline):
            guard._names_lease_folder("cat /s/deep-qa/" + "x/" * 600 + "k")
        guard._DEADLINE[0] = 0.0                                                 # no clock running: the check is plain
        self.assertFalse(guard._names_lease_folder("cat /s/deep-qa/" + "x/" * 600 + "k"))

    def test_the_total_work_of_the_key_folder_check_is_capped_over_all_words(self):
        command = "cat " + " ".join("/deep-qa/{a,b}/x" + "/y" * 40 for _ in range(4000))
        out = decide_bash(command)
        self.assertEqual(permission(out), "ask")
        self.assertEqual(reason(out), guard.TOO_COMPLEX_MESSAGE)

    @slow_only
    def test_the_key_folder_check_at_the_size_limit_is_decided_inside_the_clock(self):    # DEEP_QA_SLOW=1: 256 KiB, the shape that took 10 s
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        size = 1 << 18
        for name, command in {"brace groups and short globs": "cat /deep-qa/" + "{a,b}" * 5 + "/" + "/*qa?" * (size // 5 - 40),
                              "few braces and short globs": "cat /deep-qa/{a,b}{a,b}/" + "/*qa?" * (size // 5 - 40),
                              "braces and plain components": "cat /deep-qa/" + "{a,b}" * 6 + "/" + "/x" * (size // 2 - 40)}.items():
            self.assertLessEqual(len(command), size)
            saved = guard.MAX_COMMAND_CHARS
            guard.MAX_COMMAND_CHARS = size
            self.addCleanup(setattr, guard, "MAX_COMMAND_CHARS", saved)
            for cwd in (None, root):
                out, elapsed = self.timed(command, cwd, limit=2.0)
                self.assertIsNotNone(out, (name, cwd))
                self.assertEqual(permission(out), "ask", (name, cwd))

    @slow_only
    def test_the_new_shapes_stay_inside_the_hook_clock(self):                         # DEEP_QA_SLOW=1: 128 KiB
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        for name, command in self.new_shapes(1 << 17).items():
            for cwd in (None, root):
                out, elapsed = self.timed(command, cwd)
                self.assertTrue(out is None or permission(out) in ("ask", "deny"), name)
                self.assertLess(elapsed, 4.0, (name, cwd))

    @slow_only
    def test_at_the_size_limit_every_decision_is_made_in_time(self):                 # DEEP_QA_SLOW=1: the real limit, 256 KiB
        root = make_project(self, {".deep-qa/scope.yml": "project: demo\n"})
        saved = guard.MAX_COMMAND_CHARS
        guard.MAX_COMMAND_CHARS = 1 << 18
        self.addCleanup(setattr, guard, "MAX_COMMAND_CHARS", saved)
        for command in self.limit_shapes(1 << 18).values():
            self.assertLessEqual(len(command), 1 << 18)
            out, elapsed = self.timed(command, root, limit=guard.DEADLINE_SECONDS + 1)
            self.assertIsNotNone(out)                                              # in a project under test it asks, a timeout asks too: never silence
            self.assertEqual(permission(out), "ask")


def decision_in(command: str, cwd):
    return permission(decide_bash(command, cwd=cwd))


class McpBaselineIsGuardedState(unittest.TestCase):
    """Plan 5, task 8, fix round 1: `.deep-qa/mcp-baseline/` holds the listings a human approved. A baseline written by hand would bless a poisoned listing and keep the rug-pull rule silent,
    so a hand-made change asks like `scope.yml` (PF-24); reading it, and the scripts that read it, stay silent."""
    FOLDER = ".deep-qa/mcp-baseline"

    def test_the_guarded_names_and_the_path_reader_know_the_folder(self):
        self.assertIn("mcp-baseline", guard._GUARDED_NAMES)
        for path in (".deep-qa/mcp-baseline", ".deep-qa/mcp-baseline/", ".deep-qa/mcp-baseline/demo.json", "/tmp/p/.deep-qa/mcp-baseline/demo.json", ".deep-qa/MCP-Baseline/Demo.json",
                     ".deep-qa/./mcp-baseline/x.json", "a/../.deep-qa/mcp-baseline/x.json"):
            self.assertTrue(guard.path_is_guarded(path), path)
        for path in (".deep-qa/mcp-baselines/x.json", ".deep-qa/mcp-baseline-notes.md", "src/mcp-baseline/x.json", ".deep-qa/mcp/x.json"):
            self.assertFalse(guard.path_is_guarded(path), path)
        self.assertIn("mcp-baseline", (HOOKS / "guard.py").read_text(encoding="utf-8").split("def _rest_is_guarded")[1].split("def path_is_guarded")[0])
        # the lists that the hook keeps about guarded state are one list: the guard's own scripts keep none of their own for this folder
        import paths
        self.assertEqual(paths.STATE_DIR, ".deep-qa")

    def test_the_file_tools_ask_for_a_write_into_the_folder(self):
        for tool_name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            for path in (self.FOLDER + "/demo.json", "/tmp/p/" + self.FOLDER + "/demo.json", self.FOLDER + "/../mcp-baseline/demo.json"):
                self.assertEqual(write_decision(tool_name, file_path=path, content="{}", old_string="a", new_string="b", notebook_path=path), "ask", (tool_name, path))
        self.assertEqual(write_decision("Write", file_path=".deep-qa/scope.yml", content="x"), "ask")             # the reference: the same call on scope.yml
        self.assertIsNone(write_decision("Write", file_path=".deep-qa/mcp/notes.json", content="x"))
        self.assertIsNone(write_decision("Write", file_path="notes/mcp-baseline.md", content="x"))
        self.assertIsNone(write_decision("Read", file_path=self.FOLDER + "/demo.json"))

    def test_a_shell_write_into_the_folder_asks(self):
        for command in ("echo '{}' > " + self.FOLDER + "/x.json", "echo '{}' >> " + self.FOLDER + "/x.json", "cp x.json " + self.FOLDER + "/x.json", "mv x.json " + self.FOLDER + "/demo.json",
                        "tee " + self.FOLDER + "/x.json < x.json", "rm " + self.FOLDER + "/x.json", "rm -r " + self.FOLDER, "touch " + self.FOLDER + "/x.json",
                        "sed -i s/a/b/ " + self.FOLDER + "/x.json", "install -m 644 x.json " + self.FOLDER + "/x.json", "git checkout -- " + self.FOLDER + "/x.json",
                        "python3 -c \"open('" + self.FOLDER + "/x.json', 'w').write('{}')\"", "python3 -c 'import pathlib; pathlib.Path(\"" + self.FOLDER + "/x.json\").write_text(\"{}\")'",
                        "echo x > .deep-qa/m*/x.json", "echo x > .deep-qa/mcp-b*/x.json", "echo x > /tmp/p/" + self.FOLDER + "/x.json", "printf x>" + self.FOLDER + "/x.json",
                        "bash -c 'echo {} > " + self.FOLDER + "/x.json'"):
            self.assertEqual(decision(command), "ask", command)

    def test_reading_the_folder_and_the_scripts_that_read_it_stay_silent(self):
        for command in ("cat " + self.FOLDER + "/x.json", "ls " + self.FOLDER, "head -n 3 " + self.FOLDER + "/x.json", "grep tools " + self.FOLDER + "/x.json", "git status",
                        "git diff -- " + self.FOLDER, "python3 mcp_baseline.py diff --run 20261204-101500-abcd", "python3 mcp_baseline.py show --name demo-server",
                        "python3 mcp_lint.py scan --run 20261204-101500-abcd", "echo x > notes/mcp-baseline.md", "echo x > .deep-qa/mcp/notes.json"):
            self.assertIsNone(decision(command), command)
        self.assertEqual(decision("python3 mcp_baseline.py accept --run 20261204-101500-abcd --yes"), "ask")         # the human's own command keeps asking


class SnapshotBaselinesAreGuardedState(unittest.TestCase):
    """Plan 5, task 11, fix round 1: `.deep-qa/snapshots/` holds the terminal screens a human accepted as the baseline of `tui-snapshot-diff`. One written by hand would make a broken screen the
    expected one, so a hand-made change asks like `mcp-baseline` (the whole subtree); reading it, and the importer that reads it, stay silent."""
    FOLDER = ".deep-qa/snapshots"

    def test_the_guarded_names_and_the_path_reader_know_the_folder(self):
        self.assertIn("snapshots", guard._GUARDED_NAMES)
        for path in (".deep-qa/snapshots", ".deep-qa/snapshots/", ".deep-qa/snapshots/shopctl/home.json", "/tmp/p/.deep-qa/snapshots/shopctl/home.json", ".deep-qa/Snapshots/Shopctl/Home.json",
                     ".deep-qa/./snapshots/x.json", "a/../.deep-qa/snapshots/x.json"):
            self.assertTrue(guard.path_is_guarded(path), path)
        for path in (".deep-qa/snapshots-old/x.json", ".deep-qa/snapshot/x.json", "src/snapshots/x.json", "tests/__snapshots__/x.snap", ".deep-qa/runs/R/cli/tui/snapshots/home.json"):
            self.assertFalse(guard.path_is_guarded(path), path)
        self.assertIn("snapshots", (HOOKS / "guard.py").read_text(encoding="utf-8").split("def _rest_is_guarded")[1].split("def path_is_guarded")[0])

    def test_the_file_tools_ask_for_a_write_into_the_folder(self):
        for tool_name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            for path in (self.FOLDER + "/shopctl/home.json", "/tmp/p/" + self.FOLDER + "/shopctl/home.json", self.FOLDER + "/../snapshots/home.json"):
                self.assertEqual(write_decision(tool_name, file_path=path, content="{}", old_string="a", new_string="b", notebook_path=path), "ask", (tool_name, path))
        self.assertIsNone(write_decision("Write", file_path="tests/__snapshots__/home.snap", content="x"))
        self.assertIsNone(write_decision("Write", file_path=".deep-qa/runs/R/cli/tui/snapshots/home.json", content="x"))        # the run's own snapshots are the plugin's output, not a baseline
        self.assertIsNone(write_decision("Read", file_path=self.FOLDER + "/shopctl/home.json"))

    def test_a_shell_write_into_the_folder_asks(self):
        for command in ("echo '{}' > " + self.FOLDER + "/shopctl/home.json", "echo '{}' >> " + self.FOLDER + "/shopctl/home.json", "cp x.json " + self.FOLDER + "/shopctl/home.json",
                        "mv x.json " + self.FOLDER + "/shopctl/home.json", "tee " + self.FOLDER + "/shopctl/home.json < x.json", "rm " + self.FOLDER + "/shopctl/home.json", "rm -r " + self.FOLDER,
                        "touch " + self.FOLDER + "/shopctl/home.json", "sed -i s/a/b/ " + self.FOLDER + "/shopctl/home.json", "install -m 644 x.json " + self.FOLDER + "/shopctl/home.json",
                        "python3 -c \"open('" + self.FOLDER + "/shopctl/home.json', 'w').write('{}')\"", "echo x > .deep-qa/snap*/shopctl/home.json", "echo x > /tmp/p/" + self.FOLDER + "/x.json",
                        "bash -c 'echo {} > " + self.FOLDER + "/x.json'", "cp .deep-qa/runs/R/cli/tui/snapshots/home.json " + self.FOLDER + "/shopctl/home.json"):
            self.assertEqual(decision(command), "ask", command)

    def test_reading_the_folder_and_the_importer_that_reads_it_stay_silent(self):
        for command in ("cat " + self.FOLDER + "/shopctl/home.json", "ls " + self.FOLDER, "grep Orders " + self.FOLDER + "/shopctl/home.json", "git diff -- " + self.FOLDER,
                        "python3 cli_results.py candidates --run 20261204-101500-abcd --dir .deep-qa/runs/20261204-101500-abcd/cli", "echo x > tests/__snapshots__/home.snap"):
            self.assertIsNone(decision(command), command)


class TgHttpExec(unittest.TestCase):
    """Plan 5, task 15 fix round 1: `tg_http.py exec` sends active traffic, and nothing but the guard may start it. The hook reads it as it reads a scanner (a hand start is denied, the text-level mentions ask),
    `run`, `judge` and `--help` stay silent, and a guarded run (`qa_guard.py run ... -- python3 tg_http.py exec`) is the guard's own business. `tools.tg_http_class` is the reader of the gate; the cases below
    are read by both and must agree."""

    SCRIPT = "/p/skills/telegram-qa/scripts/tg_http.py"
    EXEC = ["python3 %s exec --run R", "python3 -B %s --root . exec --run R", "python3 %s --root exec exec", "env A=1 python3 %s exec", "nohup python3 %s exec", "bash -c 'python3 %s exec --run R'",
            "sh -c \"python3 %s exec\"", "uv run %s exec --run R", "python3 -m tg_http exec --run R", "%s exec --run R", "cd /p && python3 %s exec", "timeout 5 python3 %s exec",
            "python3 -mtg_http exec --run R", "python3 -Imtg_http exec", "python3 -uBmtg_http exec", "python3 -I -m tg_http exec", "env A=1 python3 -mtg_http exec", "nohup python3 -Imtg_http exec",
            "python3 -m scripts.tg_http exec --run R", "python3 -m skills.telegram-qa.scripts.tg_http exec", "python3 -mscripts.tg_http exec", "uv run --module scripts.tg_http exec",
            "uv run --module=scripts.tg_http exec", "python3 -Wignore -mtg_http exec", "bash -c 'python3 -mtg_http exec'", "bash -c 'python3 -m scripts.tg_http exec --run R'",
            # the peel reads `exec` as the shell builtin and loses the words: the glued `uv run -m...` forms with arguments after `exec`
            "uv run -mtg_http exec --run R", "uv run -Imtg_http exec --run R", "uv run -qmtg_http exec --run R x", "uv run -mscripts.tg_http exec --run R", "uv run -mtg_http exec x",
            "env -S 'uv run' -mtg_http exec --run R", "uv run --module=scripts.tg_http exec --run R", "nohup uv run -mtg_http exec --run R",
            # `env -S STRING` is split by env itself; a module name is read in lower case
            "env -S 'python3 -m tg_http' exec --run R", "env -S 'python3 tg_http.py' exec --run R", "env -S'python3 -m tg_http' exec", "env --split-string='python3 -m tg_http' exec", "env -S 'python3 tg_http.py exec'",
            "python3 -m Scripts.TG_http exec --run R", "uv run -m Scripts.TG_http exec --run R", "uv run -mScripts.TG_http exec --run R",
            # a word that looks like the guard's, outside the guard's own `--`
            "python3 tg_http.py exec --note qa_guard.py run --", "echo qa_guard.py run -- ; python3 tg_http.py exec",
            # fix round 4: a short-option cluster that holds `S` (GNU env takes the rest of the word or the next word as the string) and every abbreviation of `--split-string`
            "env -iS 'python3 -m tg_http' exec --run R", "env -vS 'python3 -m tg_http' exec", "env -ivS 'python3 tg_http.py' exec", "env -i0S 'python3 -m tg_http' exec", "env -iS'python3 -m tg_http' exec",
            "env -iS 'python3 tg_http.py exec'", "env -iS 'uv run' -mtg_http exec --run R", "nohup env -iS 'python3 -m tg_http' exec", "bash -c \"env -vS 'python3 tg_http.py' exec\"",
            "env --s 'python3 -m tg_http' exec", "env --sp 'python3 tg_http.py' exec", "env --split 'python3 -m tg_http' exec --run R", "env --split-str 'python3 tg_http.py' exec",
            "env --s='python3 -m tg_http' exec", "env --spl='python3 tg_http.py' exec", "env --split-str='python3 -m tg_http' exec", "env --split-strin='python3 tg_http.py' exec",
            "env --split-string 'python3 -m tg_http' exec", "env A=1 env --split 'python3 -m tg_http' exec", "bash -c \"env --split 'python3 tg_http.py' exec\"",
            # the excuse of a guarded run is the segment's own program, read as the peel reads it: a word that only says `qa_guard.py run --` is no guard
            "bash -c 'python3 \"${@:3}\"' qa_guard.py run -- tg_http.py exec", "sh -c 'exec \"$@\"' qa_guard.py run -- python3 tg_http.py exec", "echo qa_guard.py run -- python3 tg_http.py exec",
            "python3 /g/qa_guard.py status -- python3 tg_http.py exec", "bash -c 'python3 \"${@:3}\"' /g/qa_guard.py run --class active-scan -- python3 -mtg_http exec", "python3 -c 'pass' qa_guard.py run -- python3 tg_http.py exec"]
    QUIET = ["python3 %s run --run R --case initdata-forgery", "python3 %s --root . judge --run R", "python3 %s --help", "python3 %s run --help", "python3 -m tg_http run --run R", "python3 %s", "python3 -m scripts.tg_http run --run R", "python3 -mtg_http judge", "python3 -mtg_http", "python3 -m other exec", "python3 -m scripts.other exec",
             "python3 -m scripts.tg_http_extra exec", "bash -c 'python3 -mtg_http run'",
             "uv run -mtg_http run --run R", "uv run -qmtg_http judge", "env -S 'python3 -m tg_http' run --run R", "env -S 'python3 tg_http.py' judge", "python3 -m Scripts.TG_http run --run R",
             "env -iS 'python3 -m tg_http' run --run R", "env -vS 'python3 tg_http.py' judge", "env --s 'python3 -m tg_http' run", "env --split 'python3 tg_http.py' judge", "env --split-str='python3 -m tg_http' run",
             "env -iS 'python3 -m other' exec", "env --split 'python3 -m other' exec", "env -uS 'python3 -m tg_http' exec"]            # `-uS`: `u` takes the `S` for itself, the next word is the program
    GUARDED_MODULES = ["python3 /g/qa_guard.py run --target bot:@x --class active-scan --run R --surface telegram -- python3 -mtg_http exec --run R",
                       "python3 /g/qa_guard.py run --target bot:@x --class active-scan --run R --surface telegram -- python3 -m scripts.tg_http exec --run R",
                       "python3 /g/qa_guard.py run --target bot:@x --class active-scan --run R --surface telegram -- uv run -mtg_http exec --run R",
                       "python3 /g/qa_guard.py --root . run --target bot:@x --class active-scan --run R --surface telegram -- env -S 'python3 -m tg_http' exec --run R"]
    # `{G}` is the guard's run (`GUARD`, with the guard's own words after `run`), `{S}` the script
    GUARD = "run --target bot:@x --class active-scan --run R --surface telegram"
    GUARDED_WRAPPED = ["python3 -B /g/qa_guard.py {G} -- python3 -B {S} --root . exec --run R", "timeout 900 python3 /g/qa_guard.py {G} -- python3 {S} exec", "nohup python3 /g/qa_guard.py {G} -- python3 {S} exec",
                       "sudo python3 /g/qa_guard.py {G} -- python3 {S} exec", "sudo -u x python3 /g/qa_guard.py {G} -- python3 {S} exec", "env A=1 python3 /g/qa_guard.py {G} -- python3 {S} exec",
                       "./qa_guard.py {G} -- python3 {S} exec", "/g/qa_guard.py {G} -- python3 {S} exec", "uv run /g/qa_guard.py {G} -- python3 {S} exec",
                       "python3 /g/qa_guard.py --root . {G} -- python3 {S} exec", "python3 /g/qa_guard.py --root=. {G} --flow F -- python3 {S} exec --flow F",
                       "python3 /g/qa_guard.py {G} --flow F -- python3 {S} exec --flow F", "python3 -m qa_guard {G} -- python3 {S} exec",
                       "python3 -m skills.qa-guard.scripts.qa_guard {G} -- python3 {S} exec", "uv run -m qa_guard {G} -- python3 {S} exec", "pipx run /g/qa_guard.py {G} -- python3 {S} exec",
                       "cd /p && python3 /g/qa_guard.py {G} -- python3 {S} exec", "bash -c \"python3 /g/qa_guard.py {G} -- python3 {S} exec\"",
                       "python3 /g/qa_guard.py {G} -- env --split 'python3 -m tg_http' exec", "python3 /g/qa_guard.py {G} -- env -iS 'python3 -m tg_http' exec"]
    GUARDED = ["python3 /g/qa_guard.py run --target bot:@x --class active-scan --run R --surface telegram -- python3 %s exec --run R",
               "python3 /g/qa_guard.py --root . run --target bot:@x --class active-scan --run R --surface telegram --timeout 60 -- python3 -B %s --root . exec --run R"]

    CLASS = "active-scan"                                       # what the gate reads for the script's `exec`; `TgUserExec` reads `mutate`
    NAMES = frozenset(tools.TG_HTTP_NAMES)

    def test_a_hand_start_of_exec_is_denied_like_a_scanner_in_every_form(self):
        for form in self.EXEC:
            command = form % self.SCRIPT if "%s" in form else form
            self.assertEqual(decision(command), "deny", command)
            self.assertEqual(guard.direct_attack(command), guard._SCAN_SCRIPT_MESSAGE, command)

    def test_run_judge_and_help_are_silent_and_a_guarded_run_is_the_guards_own_business(self):
        for form in self.QUIET + self.GUARDED + self.GUARDED_MODULES:
            command = form % self.SCRIPT if "%s" in form else form
            self.assertIsNone(decision(command), command)

    def test_every_guarded_start_the_plugin_documents_stays_silent_whoever_wraps_it(self):                        # fix round 4: the excuse is the segment's own program being the guard's `run`
        for form in self.GUARDED_WRAPPED:
            command = form.replace("{G}", self.GUARD).replace("{S}", self.SCRIPT)
            self.assertIsNone(decision(command), command)
            self.assertIsNone(guard.direct_attack(command), command)
            self.assertEqual(tools.required_class(shlex.split(command)), self.CLASS, command)                   # the gate judges it at the class the guard run carries

    def test_the_excuse_is_the_guard_run_itself_and_not_a_word_that_says_so_before_the_script(self):
        for command in ("bash -c 'python3 \"${@:3}\"' qa_guard.py run -- tg_http.py exec", "sh -c 'exec \"$@\"' qa_guard.py run -- python3 tg_http.py exec",
                        "echo qa_guard.py run -- python3 tg_http.py exec", "python3 /g/qa_guard.py status -- python3 tg_http.py exec", "python3 -c 'pass' qa_guard.py run -- python3 tg_http.py exec"):
            self.assertEqual(guard.direct_attack(command), guard._SCAN_SCRIPT_MESSAGE, command)
            self.assertEqual(decision(command), "deny", command)

    def test_the_hook_and_the_gate_read_the_same_cases_the_same_way(self):                          # the four places: the reader, the hook, the name tables and these cases
        self.assertEqual(guard._SCAN_SCRIPT_NAMES, frozenset(tools.TG_EXEC_NAMES))                    # the hook holds the names of both scripts, as the gate's table does
        self.assertTrue(self.NAMES <= guard._SCAN_SCRIPT_NAMES)
        for form in self.EXEC:
            command = form % self.SCRIPT if "%s" in form else form
            self.assertEqual(tools.required_class(shlex.split(command)), self.CLASS, command)
        for form in self.QUIET:
            command = form % self.SCRIPT if "%s" in form else form
            self.assertIsNone(tools.required_class(shlex.split(command)), command)

    def test_a_text_that_names_the_script_and_exec_asks_and_a_text_that_names_only_one_does_not(self):
        for command in ("echo 'python3 tg_http.py exec' | sh", "printf 'python3 tg_http.py exec --run R\\n' | bash", "cat <<EOF | sh\npython3 tg_http.py exec --run R\nEOF",
                        "echo 'python3 -mtg_http exec' | sh", "echo 'uv run --module=scripts.tg_http exec' | sh", "cat <<EOF | sh\npython3 -Imtg_http exec --run R\nEOF", "printf 'python3 -m scripts.tg_http exec\\n' | bash"):
            self.assertIn(decision(command), ("ask", "deny"), command)
        for command in ("echo tg_http.py", "echo exec", "docker exec web ls", "python3 other.py exec", "echo see tg_http.py run and judge"):
            self.assertIsNone(decision(command), command)

    def test_the_scan_is_one_pass_over_a_command_of_the_size_the_hook_reads(self):
        def shapes(size):
            return {"many exec commands": "python3 tg_http.py exec --run R; " * (size // 33), "many script words then exec": "python3 " + "tg_http.py x " * (size // 13) + "exec",
                    "many module flags then the module": "python3 " + "-mfoo.bar " * (size // 10) + "-m scripts.tg_http exec", "many clusters": "python3 " + "-Imx " * (size // 5) + "-Imtg_http exec",
                    "many glued exec commands": "python3 -mtg_http exec; " * (size // 24), "many uv glued commands": "uv run -mtg_http exec --run R; " * (size // 31),
                    "many env -S strings": "env -S 'python3 -m tg_http' exec; " * (size // 34), "segment of many words, then the module": "echo " + "x " * (size // 2 - 40) + "-mtg_http exec",
                    "many mentions in a string": "bash -c '" + "tg_http.py exec; " * (size // 17) + "'", "many mentions and no exec": "python3 " + "tg_http.py run " * (size // 15),
                    "an unreadable body": "cat <<EOF | sh\n" + "tg_http.py exec\n" * (size // 16) + "EOF"}

        def run(command):
            out = decide_bash(command)
            self.assertTrue(out is None or permission(out) in ("ask", "deny"), command[:40])
        assert_linear(self, shapes, run, small=LINEAR_SMALL, bound=4.0, floor=LINEAR_FLOOR)

    GUARD_WORDS = {"many qa_guard.py words then the script": lambda size: "python3 " + "qa_guard.py " * (size // 12) + "tg_http.py exec",
                   "many qa_guard.py run words then the script": lambda size: "python3 " + "qa_guard.py run " * (size // 16) + "tg_http.py exec",
                   "many guard runs then the script": lambda size: "python3 qa_guard.py run -- " + "qa_guard.py run -- " * (size // 19) + "python3 tg_http.py exec",
                   "many qa_guard.py words, a run and a script": lambda size: "python3 " + "qa_guard.py " * (size // 12) + "run -- tg_http.py exec"}

    def test_many_qa_guard_words_before_the_script_stay_linear(self):                              # fix round 4: each `qa_guard.py` word cut its own window of the words, so the cost was quadratic
        def shapes(size):
            return {name: build(size) for name, build in self.GUARD_WORDS.items()}

        def run(command):
            out = decide_bash(command)
            self.assertTrue(out is None or permission(out) in ("ask", "deny"), command[:40])
        assert_linear(self, shapes, run, small=2 * LINEAR_SMALL, bound=4.0, floor=LINEAR_FLOOR)

    @slow_only
    def test_the_two_largest_shapes_stay_inside_the_hook_clock_at_256_kib(self):                    # DEEP_QA_SLOW=1
        for command in ("python3 tg_http.py exec --run R; " * ((REAL_LIMIT - 4096) // 33), "python3 " + "tg_http.py x " * ((REAL_LIMIT - 4096) // 13) + "exec",
                        *(build(REAL_LIMIT - 4096) for build in self.GUARD_WORDS.values())):
            out, took = least_of(lambda: decide_bash(command), guard.DEADLINE_SECONDS, same_below=0.9 * guard.DEADLINE_SECONDS)
            self.assertLess(took, guard.DEADLINE_SECONDS)
            self.assertIn(permission(out), ("ask", "deny"))


def _swap_script(form):
    """A `tg_http` case as the same words for `tg_user` (the class of the guard run it names follows)."""
    return form.replace("tg_http", "tg_user").replace("TG_http", "TG_user").replace("active-scan", "mutate").replace("initdata-forgery", "x")


class TgUserExec(TgHttpExec):
    """Plan 5, task 17: `tg_user.py exec` sends a message as the test user, so the gate reads it `mutate` and the hook denies a hand start, in every launcher form that `tg_http.py exec` is read in (the lists
    are the same words with the other script's name). `op` and `describe` stay silent, and a guarded run (`qa_guard.py run --class mutate -- python3 tg_user.py exec`) is the guard's own business."""

    SCRIPT = "/p/skills/telegram-qa/scripts/tg_user.py"
    CLASS = "mutate"
    NAMES = frozenset(tools.TG_USER_NAMES)

    EXEC = [_swap_script(f) for f in TgHttpExec.EXEC]
    QUIET = [_swap_script(f) for f in TgHttpExec.QUIET] + ["python3 %s op --run R --role a --op send_text", "python3 %s describe", "python3 -m tg_user op --run R", "python3 -mtg_user describe",
                                                         "uv run -mtg_user op --run R", "env -S 'python3 tg_user.py' op --run R"]
    GUARD = TgHttpExec.GUARD.replace("active-scan", "mutate")
    GUARDED_MODULES = [_swap_script(f) for f in TgHttpExec.GUARDED_MODULES]
    GUARDED_WRAPPED = [_swap_script(f) for f in TgHttpExec.GUARDED_WRAPPED]
    GUARDED = [_swap_script(f) for f in TgHttpExec.GUARDED]
    GUARD_WORDS = {name: (lambda size, build=build: build(size).replace("tg_http", "tg_user")) for name, build in TgHttpExec.GUARD_WORDS.items()}
    # the shapes that the parent proves linear are the same words; the parent's run already covers the shared code, and these two are the ones that name the second script
    test_the_scan_is_one_pass_over_a_command_of_the_size_the_hook_reads = None
    test_many_qa_guard_words_before_the_script_stay_linear = None
    test_the_excuse_is_the_guard_run_itself_and_not_a_word_that_says_so_before_the_script = None
    test_a_text_that_names_the_script_and_exec_asks_and_a_text_that_names_only_one_does_not = None

    def test_the_two_scripts_are_told_apart_by_their_classes(self):
        self.assertEqual(tools.required_class(["python3", "tg_user.py", "exec"]), "mutate")
        self.assertEqual(tools.required_class(["python3", "tg_http.py", "exec"]), "active-scan")
        self.assertEqual(tools.required_class(["python3", "-m", "scripts.tg_user", "exec"]), "mutate")
        self.assertEqual(tools.required_class(["bash", "-c", "python3 tg_user.py exec; python3 tg_http.py exec"]), "active-scan")        # the strictest class of the command wins
        self.assertEqual(tools.required_class(["python3", "tg_user.py", "exec", ";", "python3", "tg_http.py", "run"]), "mutate")
        self.assertIsNone(tools.required_class(["python3", "tg_user.py", "op", "--role", "a"]))
        # fix round 1: a word of the other script between the first and its `exec` does not steal the `exec` (each family cuts its own windows)
        for argv in (["python3", "-W", "tg_user.py", "/p/tg_http.py", "--root", "tg_user.py", "exec", "--run", "R"], ["python3", "tg_user.py", "op", ";", "python3", "tg_http.py", "--root", "tg_user.py", "exec"],
                     ["python3", "tg_user.py", "tg_http.py", "tg_user.py", "tg_http.py", "exec"], ["python3", "-mtg_user", "-mtg_http", "-mtg_user", "exec"],
                     ["bash", "-c", "python3 tg_user.py x tg_http.py y tg_user.py exec"], ["env", "-S", "python3 tg_user.py", "tg_http.py", "tg_user.py", "exec"]):
            self.assertEqual(tools.required_class(argv), "active-scan", argv)
            command = " ".join(shlex.quote(a) for a in argv)
            guarded = "python3 /g/qa_guard.py run --target bot:@x --class mutate --run R --surface telegram -- " + command
            self.assertEqual(tools.required_class(shlex.split(guarded)), "active-scan", guarded)           # a guard run at `mutate` is refused by the gate: the class it needs is higher
        self.assertEqual(tools.required_class(["python3", "tg_http.py", "tg_user.py", "tg_http.py", "exec"]), "active-scan")
        self.assertEqual(tools.required_class(["python3", "tg_user.py", "tg_http.py", "run", "tg_user.py", "exec"]), "active-scan")        # the tg_user place reads to the end too, and so does the first tg_http place: the stricter class wins
        self.assertEqual(tools.tg_exec_class("tg_user.py", ["--root", ".", "exec"]), "mutate")
        self.assertIsNone(tools.tg_exec_class("tg_user.py", ["op"]))
        self.assertEqual(tools.tg_exec_class("tg_http.py", ["exec"]), "active-scan")
        self.assertIsNone(tools.tg_exec_class("other.py", ["exec"]))

    def test_a_text_that_names_the_script_and_exec_asks_and_a_text_that_names_only_one_does_not(self):
        for command in ("echo 'python3 tg_user.py exec' | sh", "printf 'python3 tg_user.py exec --run R\\n' | bash", "cat <<EOF | sh\npython3 tg_user.py exec --run R\nEOF", "echo 'python3 -mtg_user exec' | sh"):
            self.assertIn(decision(command), ("ask", "deny"), command)
        for command in ("echo tg_user.py", "python3 tg_user.py op --run R", "echo see tg_user.py op and describe"):
            self.assertIsNone(decision(command), command)

    @slow_only
    def test_the_two_largest_shapes_stay_inside_the_hook_clock_at_256_kib(self):                    # DEEP_QA_SLOW=1: the second script's shapes at the hook's real limit
        for command in ("python3 tg_user.py exec --run R; " * ((REAL_LIMIT - 4096) // 33), "python3 " + "tg_user.py x " * ((REAL_LIMIT - 4096) // 13) + "exec",
                        "python3 " + "tg_user.py tg_http.py " * ((REAL_LIMIT - 4096) // 22) + "exec", *(build(REAL_LIMIT - 4096) for build in self.GUARD_WORDS.values())):
            out, took = least_of(lambda: decide_bash(command), guard.DEADLINE_SECONDS, same_below=0.9 * guard.DEADLINE_SECONDS)
            self.assertLess(took, guard.DEADLINE_SECONDS)
            self.assertIn(permission(out), ("ask", "deny"))

    def test_the_scan_stays_one_pass_for_the_second_script(self):
        def shapes(size):
            return {"many exec commands": "python3 tg_user.py exec --run R; " * (size // 33), "many script words then exec": "python3 " + "tg_user.py x " * (size // 13) + "exec",
                    "many mentions in a string": "bash -c '" + "tg_user.py exec; " * (size // 17) + "'", "alternating script words then exec": "python3 " + "tg_user.py tg_http.py " * (size // 22) + "exec",
                    "alternating modules": "python3 " + "-mtg_user -mtg_http " * (size // 20) + "exec", "user words, one http, exec": "python3 " + "tg_user.py x " * (size // 13) + "tg_http.py exec"}

        def run(command):
            out = decide_bash(command)
            self.assertTrue(out is None or permission(out) in ("ask", "deny"), command[:40])
        assert_linear(self, shapes, run, small=LINEAR_SMALL, bound=4.0, floor=LINEAR_FLOOR)


class RemoteExec(unittest.TestCase):                                                 # plan 6, task 7: `remote.py exec ... -- CMD` is a launcher; `remote.py secrets --yes` is a consent step
    ENTRIES = ("python3 remote.py", 'python3 "${CLAUDE_PLUGIN_ROOT}/skills/deep-qa/scripts/remote.py"', "python3 -B /p/skills/deep-qa/scripts/remote.py", "python3 -m remote", "python3 -mremote",
               "env A=1 python3 remote.py", "uv run remote.py", "./remote.py", "cd scripts && python3 remote.py", "timeout 600 python3 remote.py", "sudo -n python3.12 remote.py",
               "echo x | python3 remote.py", "pypy3 remote.py", "python3 -m scripts.remote")
    GUARD = "python3 {PLUGIN}/skills/qa-guard/scripts/qa_guard.py"
    QUIET_ARGS = ("push --lease L1 --project .", "push --lease L1 --project . --state", "pull --lease L1 --run R", "status --lease L1", "--root . status --lease L1",
                  "secrets --lease L1 --names A,B", "--root . secrets --lease L1 --names A,B", "prepare-android --lease L1", "--root . prepare-android --lease L1",
                  "authorize-hop --lease L1 --run R --ports 41001,41002", "--root . authorize-hop --lease L1 --run R --ports 41001", "revoke-hop --lease L1 --run R", "--root . revoke-hop --lease L1 --run R")

    @staticmethod
    def parses(args):
        import remote
        with contextlib.redirect_stderr(io.StringIO()):
            return remote.build_parser().parse_args(args)

    def test_remote_exec_of_a_bare_scanner_is_denied(self):                          # RED at 5df24974: the segment is `remote.py`, and nothing of CMD was read
        for entry in self.ENTRIES:
            for args, tool in (("exec --lease L1 -- nuclei -u https://staging.example.test", "nuclei"), ("exec --lease L1 --with-secrets -- sqlmap -u x", "sqlmap"),
                               ("--root . exec --lease L1 -- k6 run x.js", "k6"), ("exec --lease L1 nmap -sV x", "nmap"), ("exec --lease=L1 -- cats -u x", "cats"),
                               ("exec --lease L1 -- env A=1 timeout 5 nuclei -u x", "nuclei"), ("exec --lease L1 -- npx nuclei -u x", "nuclei"),
                               ("exec --lease L1 -- docker run --rm img nuclei -u x", "nuclei"), ("exec --lease L1 -- sh -c 'echo hi; nuclei -u x'", "nuclei"),
                               ("exec --lease L1 -- python3 -m schemathesis run x", "schemathesis"), ("exec --lease L1 -- python3 -m cats.cli run", "cats")):
                command = entry + " " + args
                self.parses(shlex.split(args))
                out = decide_bash(command)
                self.assertEqual(permission(out), "deny", command)
                self.assertEqual(reason(out), DENY_MESSAGE.format(tool), command)

    def test_remote_exec_with_a_timeout_is_read_to_its_command(self):             # plan 6, task 11 (A3-T5): `--timeout N` takes a value; read as a flag it made `N` the program and left the scanner unread
        for entry in self.ENTRIES:
            for args, tool in (("exec --lease L1 --timeout 600 -- nuclei -u https://staging.example.test", "nuclei"), ("exec --timeout 5 --lease L1 --with-secrets -- sqlmap -u x", "sqlmap"),
                               ("--root . exec --lease L1 --timeout 0 k6 run x.js", "k6"), ("exec --lease=L1 --timeout=60 -- cats -u x", "cats"),
                               ("exec --lease L1 --timeout 30 -- sh -c 'echo hi; nuclei -u x'", "nuclei")):
                command = entry + " " + args
                self.parses(shlex.split(args))
                out = decide_bash(command)
                self.assertEqual(permission(out), "deny", command)
                self.assertEqual(reason(out), DENY_MESSAGE.format(tool), command)
        for entry in self.ENTRIES[:3]:
            command = entry + " exec --lease L1 --timeout 600 -- python3 {PLUGIN}/skills/qa-guard/scripts/qa_guard.py --help"
            self.assertNotEqual(permission(decide_bash(command)), "deny", command)

    def test_remote_exec_of_a_guard_run_is_allowed(self):         # a regression guard, green at 5df24974 too: the guard's own wrapper stays silent through the launcher
        for entry in self.ENTRIES:
            for inner in (self.GUARD + " --root . run --class active-scan --target t --run R -- nuclei -u https://staging.example.test",
                          "{PLUGIN}/skills/qa-guard/scripts/qa_guard.py --root . run --class load --target t --run R -- k6 run x.js",
                          "env A=1 " + self.GUARD + " run --class exploit --target t --run R --surface web -- sqlmap -u x",
                          "python3 {PLUGIN}/skills/deep-qa/scripts/state.py new-run --mode standard --lease L1", "ls -la", "python3 -m pytest -q"):
                for args in ("exec --lease L1 -- ", "exec --lease L1 --with-secrets -- ", "--root . exec --lease L1 -- "):
                    command = entry + " " + args + inner
                    self.assertIsNone(decide_bash(command), command)

    def test_remote_secrets_asks(self):                                              # the fixture form: `secrets --yes`; every line parses with the real parser
        self.assertEqual(guard.CONSENT["remote.py"], {"secrets"})
        for entry in self.ENTRIES:
            for args in ("secrets --lease L1 --names DEMO_A,DEMO_B --yes", "--root . secrets --lease L1 --names DEMO_A --yes", "--root=. secrets --yes --lease L1 --names DEMO_A",
                         "secrets --lease=L1 --yes --names DEMO_A"):
                parsed = self.parses(shlex.split(args))
                self.assertTrue(parsed.yes, args)
                command = entry + " " + args
                out = decide_bash(command)
                self.assertEqual(permission(out), "ask", command)
                self.assertEqual(reason(out), CONSENT_MESSAGE, command)
            for args in ("secrets --lease L1 --names DEMO_A,DEMO_B", "--root . secrets --lease L1 --names DEMO_A"):                      # without `--yes` it prints the names and exits 3
                self.assertFalse(self.parses(shlex.split(args)).yes, args)
                self.assertIsNone(decide_bash(entry + " " + args), entry + " " + args)
        for command in ("bash -c 'python3 remote.py secrets --lease L1 --names A --yes'", "printf %s 'python3 remote.py secrets --lease L1 --names A --yes' | sh",
                        "python3 qa_guard.py run --target http://localhost/ --class observe --run R --surface web -- python3 remote.py secrets --lease L1 --names A --yes",
                        "python3 remote.py exec --lease L1 -- python3 remote.py secrets --lease L2 --names A --yes", "python3 remote.py exec --lease L1 -- python3 lease.py create --run R --yes"):
            self.assertEqual(permission(decide_bash(command)), "ask", command)
        for command in ("echo remote.py secrets --yes", "python3 -m remoting secrets --yes", "python3 remote.py secrets --lease L1 --names A --y", "python3 remote.py status --lease L1 --yes"):
            self.assertIsNone(decide_bash(command), command)

    def test_remote_push_pull_and_status_are_infrastructure_and_silent(self):
        for entry in self.ENTRIES:
            for args in self.QUIET_ARGS:
                self.parses(shlex.split(args))
                self.assertIsNone(decide_bash(entry + " " + args), entry + " " + args)
        self.assertIsNone(decide_bash("python3 remote.py status --lease L1 -- nuclei"), "status takes no command")

    def test_the_hook_tables_list_prepare_android_as_a_plain_subcommand_and_not_a_consent_step(self):
        """The consent of the Android parts is `lease.py create --yes` (the price and the licence plan are shown there): `remote.py prepare-android` asks for nothing more, and it is not `exec`."""
        self.assertEqual(guard.CONSENT["remote.py"], frozenset(("secrets",)))
        self.assertIsNone(guard._remote_exec_start(["prepare-android", "--lease", "L1"]))
        self.assertIsNone(guard._remote_exec_start(["--root", ".", "prepare-android", "--lease", "L1"]))
        self.assertFalse(hasattr(self.parses(["prepare-android", "--lease", "L1"]), "yes"))

    def test_the_hook_tables_list_authorize_hop_and_revoke_hop_as_plain_subcommands_and_not_consent_steps(self):
        """plan 6, B7: the key goes on standard input and the line allows forwarding to named loopback ports only; neither command asks for a yes (the Mac's lease and the sandbox were consented to at `lease.py create`), and neither is `exec`."""
        self.assertEqual(guard.CONSENT["remote.py"], frozenset(("secrets",)))
        for args in (["authorize-hop", "--lease", "L1", "--run", "R", "--ports", "41001"], ["--root", ".", "authorize-hop", "--lease", "L1", "--run", "R", "--ports", "41001"],
                     ["revoke-hop", "--lease", "L1", "--run", "R"], ["--root", ".", "revoke-hop", "--lease", "L1", "--run", "R"]):
            self.assertIsNone(guard._remote_exec_start(args), args)
            self.assertFalse(hasattr(self.parses(args), "yes"), args)
        for entry in self.ENTRIES:
            self.assertIsNone(decide_bash(entry + " authorize-hop --lease L1 --run R --ports 41001 < key.pub"), entry)
            self.assertIsNone(decide_bash(entry + " revoke-hop --lease L1 --run R -- nuclei"), entry)               # nothing after `--` is a command of these two

    def test_remote_exec_is_read_as_if_its_command_were_typed_here(self):
        from test_tools import Tools as ToolsTests
        rank = {None: 0, "ask": 1, "deny": 2}
        for entry in ("python3 remote.py", "python3 -m remote", "./remote.py", "env A=1 python3 remote.py", "uv run remote.py"):
            for args in ("exec --lease L1 -- ", "exec --lease L1 ", "exec --with-secrets --lease L1 -- ", "--root . exec --lease L1 -- "):
                for direct in ToolsTests.REMOTE_DIRECT:
                    typed = shlex.join(direct)
                    command = entry + " " + args + typed
                    self.assertEqual(decision(command), decision(typed), command)
                    for head, tail in (("", " <<< 'nuclei -u x'"), ("echo nuclei | ", ""), ("", " <<< nuclei"), ("echo nuclei | ", " 2>&1")):
                        self.assertGreaterEqual(rank[decision(head + command + tail)], rank[decision(head + typed + tail)], (head, command, tail))
        for command in ("python3 remote.py exec --lease L1 -- sh -c 'nuclei -u x'", "python3 remote.py exec --lease L1 -- bash <<< 'nuclei -u x'",
                        "python3 remote.py exec --lease L1 -- ssh host nuclei", "python3 remote.py exec --lease L1 -- python3 remote.py exec --lease L2 -- nuclei -u x",
                        "python3 remote.py exec --lease L1 -- find . -exec nuclei {} ';'", "python3 remote.py exec --lease L1 -- xargs nuclei"):
            self.assertIn(decision(command), ("deny", "ask"), command)
        for command in ("python3 remote.py exec --lease L1 -- sh -c 'echo hi'", "python3 remote.py exec --lease L1 -- docker ps", "python3 remote.py exec --lease L1 -- ls",
                        "python3 remote.py exec --lease L1 -- cat nuclei.log", "python3 remote.py exec --lease L1 -- grep nuclei out.txt", "python3 remote.py exec --lease L1 -- echo nuclei"):
            self.assertIsNone(decision(command), command)

    def test_the_documented_copy_of_a_spec_and_the_one_word_glob_are_not_denied(self):    # docs R2 and R3: remote.md shows `put`, then this `cp`, then the spec run, and a glob given to `sh -c` as one word
        for command in ('python3 remote.py exec --lease L1 -- cp .deep-qa/inputs/login.spec.ts ".deep-qa/runs/R1/web/project/specs/login.spec.ts"',
                        'python3 remote.py exec --lease "$LEASE" -- cp .deep-qa/inputs/login.spec.ts ".deep-qa/runs/$REMOTE_RUN/web/project/specs/login.spec.ts"',
                        'python3 remote.py exec --lease "$LEASE" -- sh -c "ls .deep-qa/runs/$REMOTE_RUN/api/*.json"'):
            self.assertIsNone(decision(command), command)

    def test_what_the_hook_said_of_remote_py_as_a_program_is_kept(self):                # regression guards, green at 5df24974 too: re-reading CMD never weakens an answer
        for command in ("python3 -m remote exec --lease L1 -- ls <<< 'nuclei -u x'", "echo nuclei | python3 -m remote exec --lease L1 -- ls", "echo nuclei | npx python3 remote.py exec --lease L1 -- ls",
                        "python3 -mremote exec --lease L1 -- env <<< 'nuclei -u x'", "python3 remote.py exec --lease L1 -- cat .deep-qa/scope.yml", "python3 remote.py exec --lease L1 -- cat .deep-qa/runs/R/ledger.jsonl",
                        "python3 remote.py exec --lease L1 -- cat <<EOF\nnsc create\nEOF", "python3 remote.py exec --lease L1 -- python3 {PLUGIN}/skills/qa-guard/scripts/qa_guard.py scope confirm --run R"):
            self.assertEqual(decision(command), "ask", command)
        for command in ("python3 remote.py exec --lease L1 -- python3 {PLUGIN}/skills/qa-guard/scripts/qa_guard.py run --class mutate --run R -- python3 tg_http.py exec --run R",
                        "python3 remote.py exec --lease L1 -- python3 tg_http.py exec --run R", "python3 remote.py exec --lease L1 -- python3 -m tg_user exec --run R"):
            self.assertEqual(decision(command), "deny", command)
        for command in ("python3 remote.py exec --lease L1 -- cat <<EOF\nhello\nEOF", "python3 remote.py exec --lease L1 -- ls <<< 'hello'", "python3 remote.py exec --lease L1 -- git status"):
            self.assertIsNone(decision(command), command)

    def test_remote_exec_options_before_the_program_are_read_through(self):           # RED at 6bd7fa0a: `-c nuclei` named `-c`, silent; bash's `exec -c nuclei` runs the scanner
        for entry in self.ENTRIES:
            for words, program in REMOTE_EXEC_OPTION_WORDS:
                for lead in ("exec --lease L1 -- ", "--root . exec --lease L1 --with-secrets -- "):
                    self.parses(shlex.split(lead) + words)
                    command = entry + " " + lead + shlex.join(words)
                    typed = shlex.join(words[program:])
                    self.assertEqual(decision(command), decision(typed), command)
                    if guard.direct_attack(typed):
                        out = decide_bash(command)
                        self.assertEqual(permission(out), "deny", command)
                        self.assertEqual(reason(out), DENY_MESSAGE.format(guard.direct_attack(typed)), command)
        for command in ("python3 remote.py exec --lease L1 -- -- nuclei -u x", "python3 remote.py exec --lease L1 -- -c nuclei -u x", "python3 remote.py exec --lease L1 -- -a x nuclei -u x",
                        "python3 remote.py exec --lease L1 -- -l sqlmap -u x", "python3 remote.py exec --lease L1 -- -c sh -c 'nuclei -u x'"):        # the five forms of the review
            self.assertEqual(permission(decide_bash(command)), "deny", command)
        for command in ("python3 remote.py exec --lease L1 -- -c ls", "python3 remote.py exec --lease L1 -- -l echo hi", "python3 remote.py exec --lease L1 -- -- git status"):
            self.assertIsNone(decision(command), command)

    def test_an_option_of_exec_that_the_reader_does_not_know_is_denied(self):               # fail closed: the remote shell would read it as an option, and the reader cannot say which program follows
        for entry in self.ENTRIES:
            for words in REMOTE_EXEC_UNKNOWN_OPTION_WORDS:
                for lead in ("exec --lease L1 -- ", "exec --lease L1 --with-secrets -- "):
                    self.parses(shlex.split(lead) + words)
                    command = entry + " " + lead + shlex.join(words)
                    out = decide_bash(command)
                    self.assertEqual(permission(out), "deny", command)
                    self.assertEqual(reason(out), DENY_MESSAGE.format(guard._REMOTE_OPTION), command)
        self.assertIsNone(decision("python3 remote.py exec --lease L1 -- echo -x"), "an option AFTER the program is the program's own")
        self.assertIsNone(decision("python3 remote.py exec --lease L1 -- ls -l -a"))

    def test_the_hook_and_the_guard_read_past_the_options_of_exec_alike(self):
        rows = [words for words, _program in REMOTE_EXEC_OPTION_WORDS] + list(REMOTE_EXEC_UNKNOWN_OPTION_WORDS) + [["-c"], ["--"], [], ["-aa", "x"], ["-clcl", "a"], ["-cx", "a"], ["-", "a"], ["-a"], ["-ca"], ["-a", "-c", "nuclei"]]
        for words in rows:
            self.assertEqual(guard._exec_program_start(words, 0), tools._exec_program_start(words, 0), words)
            for k in range(len(words) + 1):
                self.assertEqual(guard._exec_program_start(words, k), tools._exec_program_start(words, k), (words, k))
        for words, program in REMOTE_EXEC_OPTION_WORDS:
            self.assertEqual(guard._exec_program_start(words, 0), program, words)

    def test_the_hook_cuts_the_remote_command_where_remote_py_does(self):
        import remote as remote_module
        for args, start in REMOTE_EXEC_ARGS:
            parsed = self.parses(args)
            words = list(parsed.command)
            if words[:1] == ["--"]:
                words = words[1:]
            self.assertEqual(args[start:], words, args)
            self.assertEqual(guard._remote_exec_start(args), start, args)
        for args in REMOTE_NOT_EXEC_ARGS:
            self.assertIsNone(guard._remote_exec_start(args), args)
        for args in ([], ["exec"], ["exec", "--lease", "L1"], ["exec", "--lease", "L1", "--"], ["--root", "exec"], ["status", "exec", "x"], ["execute", "nuclei"], ["EXEC", "nuclei"]):
            self.assertIsNone(guard._remote_exec_start(args), args)
        self.assertTrue(callable(remote_module.build_parser))

    def test_the_hook_and_the_guard_cut_the_remote_command_alike(self):
        for args, _start in REMOTE_EXEC_ARGS:
            self.assertEqual(guard._remote_exec_start(args), tools._remote_exec_start(args), args)
        for args in REMOTE_NOT_EXEC_ARGS + ([], ["exec"], ["exec", "--lease", "L1"], ["--root", "exec"], ["exec", "--bogus", "nuclei"], ["exec", "--lease", "--", "nuclei"], ["exec", "-x", "nuclei"]):
            self.assertEqual(guard._remote_exec_start(args), tools._remote_exec_start(args), args)

    def test_the_hook_and_the_guard_read_the_same_tool_after_remote_exec(self):
        from test_tools import Tools as ToolsTests
        for prefix in REMOTE_EXEC_PREFIXES:
            for direct in ToolsTests.REMOTE_DIRECT:
                argv = prefix + direct
                tool = tools.tool_of(argv)
                self.assertEqual(tool, tools.tool_of(direct), argv)
                found = guard.direct_attack(shlex.join(argv))
                if tool in tools.TOOL_MIN_CLASS:
                    self.assertEqual(found, tool, argv)
                    self.assertIsNotNone(tools.required_class(argv), argv)
                elif tool not in tools.SHELLS and tool != "ssh":                         # the hook alone reads the command after an ssh host
                    self.assertIsNone(found, (argv, tool, found))

    def test_a_hand_written_ssh_to_a_lease_host_is_judged_on_its_inner_command(self):         # as before this task
        self.assertEqual(decision("ssh lease-L1 nuclei -u x"), "deny")
        self.assertEqual(decision("ssh -o BatchMode=yes lease-L1 'cd deep-qa-run/L1/project && nuclei -u x'"), "deny")
        self.assertIsNone(decision("ssh lease-L1 'docker ps'"))
        self.assertIsNone(decision("ssh lease-L1 ls"))

    def test_every_remote_command_line_of_a_fixture_parses_with_the_real_parser(self):         # a line that remote.py refuses proves nothing about the hook
        found = 0
        for path in sorted(FIXTURES.glob("*.json")):
            command = json.loads(path.read_text())["stdin"]["tool_input"].get("command", "")
            if "remote.py" in command:
                found += 1
                self.parses(shlex.split(command.split("remote.py", 1)[1].strip('"')))
        self.assertGreaterEqual(found, 6)


if __name__ == "__main__":
    unittest.main()
