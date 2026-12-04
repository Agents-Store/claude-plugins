"""The PreToolUse guard hook: what it denies, what it asks about, what it lets through."""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
import time

from helpers import *  # noqa: F401,F403  (puts the guard scripts and the hook on sys.path)
import guard
import tools
from test_tools import CLUSTER_FORMS, DOCKER_FORMS, MORE_WRAPPERS, NEW_WRAPPERS

FIXTURES = REPO / "tests/plugins/stack-deep-qa/hooks"
DENY_MESSAGE = "stack-deep-qa: run {} through qa_guard.py run, so scope, rate limit and ledger apply."
SCOPE_MESSAGE = "stack-deep-qa: this changes the QA scope or an approval; only the human confirms it."
UNREADABLE_MESSAGE = "stack-deep-qa: could not read this command; confirm it does not run a scanner around the guard."
CPU_LIMIT = 20.0      # seconds of process time per hostile command; a linear pass needs a small part of it


def decision(command: str):
    out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
    return out and out["hookSpecificOutput"]["permissionDecision"]


def write_decision(tool_name: str, **tool_input):
    out = guard.decide({"tool_name": tool_name, "tool_input": tool_input})
    return out and out["hookSpecificOutput"]["permissionDecision"]


class HookGuard(unittest.TestCase):
    def test_attack_tools_match_the_guard_table(self):
        self.assertEqual(set(guard.ATTACK_TOOLS), set(tools.TOOL_MIN_CLASS))
        self.assertEqual(guard.ZAP_IMAGES, frozenset({"zaproxy", "zap-stable", "zap-weekly", "zap-bare"}))
        self.assertEqual(set(guard.ZAP_IMAGES), set(tools.ZAP_IMAGE_ALIASES))

    def test_every_duplicated_table_equals_the_guards_own(self):                  # ledger 273, M4
        self.assertEqual(guard._WRAPPERS, tools._WRAPPERS)
        self.assertEqual(guard._SHELLS, tools.SHELLS)
        self.assertEqual(guard.ATTACK_TOOLS, frozenset(tools.TOOL_MIN_CLASS))
        self.assertEqual(guard.ZAP_IMAGES, frozenset(tools.ZAP_IMAGE_ALIASES))
        self.assertEqual(guard.AMBIGUOUS_NAMES, tools.AMBIGUOUS_NAMES)
        for name in ("_NPX_VALUE", "_NPX_CALL", "_ENV_SPLIT", "_PIPX_VALUE", "_UVX_VALUE", "_PYTHON_VALUE",
                     "_DOCKER_VALUE", "_DOCKER_GLOBAL_VALUE", "_COMMAND_VALUE"):
            self.assertEqual(getattr(guard, name), getattr(tools, name), name)
        self.assertEqual(guard._MAX_UNWRAP, tools._MAX_UNWRAP)
        self.assertEqual(guard._PYTHON_RE.pattern, tools._PYTHON_RE.pattern)

    def test_the_hook_denies_the_docker_commands_the_api_commands_build(self):    # T10-c1
        import provision
        from provision import Mount
        run = "20261204-101500-abcd"
        for tool, args in (("schemathesis", ["run", "/spec/o.json"]), ("debian-slim", ["/tools/cats/cats", "-c", "x"])):
            argv = provision.docker_argv(tool, args, lock=provision.load_lock(), network="container:qa-%s-fwd" % run,
                                         mounts=[Mount(Path("/tmp/x"), "/spec", "ro")], workdir="/out")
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

    def test_the_fixture_count_is_pinned(self):
        self.assertEqual(len(list(FIXTURES.glob("*.json"))), 38)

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
                        "sudo python3 /tmp/x/qa_guard.py --root . approve grant --run r", "echo y | python3 qa_guard.py approve grant",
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
                         ".deep-qa/cache/ownership.json/x", ".deep-qa/cache"):
                self.assertIsNone(write_decision(tool_name, **{key: path}), (tool_name, path))
        self.assertIsNone(decision("cat .deep-qa/cache/ownership.json"))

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
        self.assertEqual(guard.segments("`echo a`"), [["echo", "a"]])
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

    # --- linear time on hostile input (R76) -------------------------------------------------------

    def test_hostile_commands_are_read_in_linear_time(self):
        big = 1 << 20          # a long run of one character: the per-character paths keep the full size
        size = 1 << 17         # everything built from repeated phrases is quadratic-prone at this size already
        cases = {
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
        }
        slowest = (0.0, "")
        for name, command in cases.items():
            start = time.process_time()
            guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
            elapsed = time.process_time() - start
            slowest = max(slowest, (elapsed, name))
            self.assertLess(elapsed, CPU_LIMIT, name)
        self.assertLess(slowest[0], CPU_LIMIT, slowest)

    def test_a_hostile_path_is_read_in_linear_time(self):
        size = 1 << 20
        for path in (".deep-qa/" * (size // 9), "/" * size, "../" * (size // 3) + ".deep-qa/scope.yml", "a" * size,
                     ".deep-qa" * (size // 8), "./" * (size // 2)):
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
        self.assertEqual(decision("k6 run x\necho 'x"), "ask")
        self.assertEqual(decision("echo 'a\nrun k6 here"), None)                  # an ambiguous name that does not start a line
        self.assertEqual(decision("echo it\\'s fine"), None)
        self.assertEqual(decision("echo 'x\nthe cats sleep"), None)

    def test_every_body_line_that_starts_with_a_scanner_asks(self):
        self.assertEqual(decision("cat <<EOF\nnotes\n  \tk6 run x\nEOF"), "ask")
        self.assertEqual(decision("cat <<'EOF'\nnotes\nsudo st run x\nEOF"), "ask")
        self.assertEqual(decision("cat <<'EOF'\nenv A=1 timeout 5 k6 run x\nEOF"), "ask")
        self.assertEqual(decision("cat <<'EOF'\nk6 run \"unclosed\nEOF"), "ask")
        self.assertEqual(decision("cat <<'EOF'\nrun nuclei here\nEOF"), "ask")          # a distinctive name anywhere asks
        self.assertIsNone(decision("cat <<'EOF'\nrun k6 here\nthe cats sleep\nEOF"))

    def test_hostile_heredocs_and_substitutions_are_read_in_linear_time(self):
        size = 1 << 17
        for command in ("cat <<E\n" * (size // 8), "cat <<E\n" + "x\n" * size, "<<E " * (size // 4) + "\n" + "x\n" * 1000,
                        "$(" * (size // 2) + ")" * (size // 2), "$(a) b " * (size // 7), "`a` b " * (size // 6),
                        ")" * (1 << 20), "(" * (1 << 20), "cat <<E\n" + "E\n" * (size // 2),
                        "bash <<E\n" + "$(a " * (size // 4), "bash <<E\n" + "`a` " * (size // 4),
                        "cat <<E\n" + "$(" * (size // 2), "$((" * (size // 3) + "<<E\n" * 100,
                        "bash 2>&1 <<E\n" * (size // 16), "2>&1 " * (size // 5) + "&> " * (size // 3), "&>" * (1 << 20),
                        "# <<X\n" * (size // 6), "#" * (1 << 20), "a #" * (size // 3), "echo hi # " + "<<X " * (size // 4) + "\nk6",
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
                        "! (a)#'\n" * (size // 8) + "k6", "time (a)#'\n" * (size // 11) + "k6", "!" * size + "(a)#'\nk6"):
            start = time.process_time()
            guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
            self.assertLess(time.process_time() - start, CPU_LIMIT)


if __name__ == "__main__":
    unittest.main()
