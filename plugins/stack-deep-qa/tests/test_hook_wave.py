"""Plan 3 final fix wave, hook side: A1 (the hook's own time), A3 (docker option tables), A4 (launchers), A5 (links), A6 (run folders).

Every test goes through the real hook (`guard.decide`, or the hook as a subprocess where timing matters).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from helpers import *  # noqa: F401,F403  (puts the guard scripts and the hook on sys.path)
import guard

LIMIT = guard.MAX_COMMAND_CHARS
SCANNER_TAIL = "; nuclei -u http://t.example.test"
SECONDS_ALLOWED = 3.0                       # the hook's own timeout is 10 s; a decision needs real headroom on a slow machine


def hook_event(command: str, cwd=None) -> dict:
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    if cwd is not None:
        event["cwd"] = str(cwd)
    return event


def run_hook_process(event: dict, timeout: float = 12.0):
    """The hook as Claude Code starts it: (decision, reason, seconds). A hook that outlasts the timeout is a failure of the test, not a decision."""
    start = time.monotonic()
    try:
        done = subprocess.run([sys.executable, "-B", str(HOOKS / "guard.py")], input=json.dumps(event), text=True,
                              capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "TIMEOUT", "", time.monotonic() - start
    seconds = time.monotonic() - start
    out = json.loads(done.stdout) if done.stdout.strip() else None
    if out is None:
        return None, "", seconds
    body = out["hookSpecificOutput"]
    return body["permissionDecision"], body["permissionDecisionReason"], seconds


def padded(unit: str, tail: str = "", head: str = "") -> str:
    """`head` + `unit` repeated up to the hook's limit, ending with `tail` (the whole text is exactly at most LIMIT characters)."""
    room = LIMIT - len(head) - len(tail)
    return head + unit * (room // len(unit)) + tail


def hostile_shapes(tail: str):
    """The shapes of the final reviews (here-string loop, option padding, pipes, escapes), each at the real 256 KiB limit."""
    return {
        "sh -x padding and here-strings": ("sh " + "-x " * 70000 + "<<< a " * 7000)[:LIMIT - len(tail)] + tail,
        "sh -x padding, a thousand here-strings": ("sh " + "-x " * 70000 + "<<< a " * 1000)[:LIMIT - len(tail)] + tail,
        "sh <<< a repeated": padded("sh <<< a ", tail),
        "sh -s <<< a repeated": padded("sh -s <<< a ", tail),
        "sh <<< 'a  repeated": padded("sh <<< 'a ", tail),
        "bash <<< x repeated": padded("bash <<< x ", tail),
        "here-strings after word padding": padded("<<< a ", tail, "sh " + "a " * 40000),
        "pipes": padded("a | ", tail),
        "semicolons": padded("a;", tail),
        "substitution openers and newlines": padded("$(\n", tail),
        "escape-dense heredoc": padded("a\\n b\n", "\nEOF\n" + tail, "cat <<EOF | sh\n"),
        "assignments": padded("A=1 ", tail),
        "many heredocs": padded("cat <<E1 <<E2 | sh\nx\nE1\ny\nE2\n", tail),
    }


class HookTime(unittest.TestCase):                                             # A1: final I1 / ledger L399, L401
    def test_hostile_shapes_at_the_real_limit_are_decided_in_time_through_the_real_hook(self):
        self.assertEqual(LIMIT, 1 << 18)                                       # the real limit, not a lifted one
        slowest = (0.0, "")
        for tail in ("", SCANNER_TAIL):
            for name, command in hostile_shapes(tail).items():
                self.assertLessEqual(len(command), LIMIT, name)
                got, reason, seconds = run_hook_process(hook_event(command))
                slowest = max(slowest, (seconds, name))
                self.assertNotEqual(got, "TIMEOUT", (name, tail))
                self.assertLess(seconds, SECONDS_ALLOWED, (name, bool(tail)))
                if tail:                                                       # a scanner behind the padding is denied, or asked about; never waved through
                    self.assertIn(got, ("deny", "ask"), (name, tail, reason))

    def test_a_here_string_loop_is_charged_to_the_work_budget_and_computed_once_per_segment(self):
        calls = []
        original = guard._reads_stdin

        def counting(words):
            calls.append(len(words))
            return original(words)
        command = "sh " + "-x " * 20000 + "<<< a " * 2000 + SCANNER_TAIL
        import unittest.mock
        with unittest.mock.patch.object(guard, "_reads_stdin", counting):
            out = guard.decide(hook_event(command))
        self.assertIn(out["hookSpecificOutput"]["permissionDecision"], ("deny", "ask"))
        self.assertLessEqual(len(calls), 4, calls)                             # once for the segment, not once per `<<<`

    def test_the_hook_answers_ask_when_its_own_deadline_passes(self):
        import unittest.mock
        command = "sh -x <<< a " * 50 + SCANNER_TAIL
        with unittest.mock.patch.object(guard, "DEADLINE_SECONDS", -1.0):
            out = guard.decide(hook_event(command))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], guard.TOO_COMPLEX_MESSAGE)
        self.assertIn("too complex", guard.TOO_COMPLEX_MESSAGE)
        with unittest.mock.patch.object(guard, "DEADLINE_SECONDS", -1.0):     # an innocent command asks too: the hook cannot tell
            out = guard.decide(hook_event("echo hello " * 50))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_the_deadline_is_well_inside_the_hook_timeout(self):
        timeout = json.loads((HOOKS / "hooks.json").read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"]
        self.assertLessEqual(guard.DEADLINE_SECONDS, timeout / 2)
        self.assertGreater(guard.DEADLINE_SECONDS, 0)

    def test_a_deadline_hit_in_the_tokenizer_asks_too(self):
        import unittest.mock
        with unittest.mock.patch.object(guard, "DEADLINE_SECONDS", 0.0):
            out = guard.decide(hook_event("python3 x.py " + "a " * 20000 + SCANNER_TAIL))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_an_internal_error_in_a_bash_decision_asks_instead_of_letting_the_command_through(self):
        import unittest.mock
        event = hook_event("nuclei -u http://t.example.test")
        with unittest.mock.patch.object(guard, "_scan", side_effect=RuntimeError("boom")):
            done = subprocess_main(event)
        self.assertEqual(done, "ask")


def verdict(command: str, cwd=None):
    out = guard.decide(hook_event(command, cwd))
    return out["hookSpecificOutput"]["permissionDecision"] if out else None


# every value-taking option of `docker run` / `docker create` (engine 29.8.2, `docker run --help`), plus the hidden aliases and the podman and nerdctl extras
DOCKER_RUN_VALUE_OPTIONS = (
    "--add-host", "--annotation", "--attach", "--blkio-weight", "--blkio-weight-device", "--cap-add", "--cap-drop", "--cgroup-parent", "--cgroupns",
    "--cidfile", "--cpu-period", "--cpu-quota", "--cpu-rt-period", "--cpu-rt-runtime", "--cpu-shares", "--cpus", "--cpuset-cpus", "--cpuset-mems",
    "--detach-keys", "--device", "--device-cgroup-rule", "--device-read-bps", "--device-read-iops", "--device-write-bps", "--device-write-iops",
    "--dns", "--dns-option", "--dns-search", "--domainname", "--entrypoint", "--env", "--env-file", "--expose", "--gpus", "--group-add", "--health-cmd",
    "--health-interval", "--health-retries", "--health-start-interval", "--health-start-period", "--health-timeout", "--hostname", "--ip", "--ip6",
    "--ipc", "--isolation", "--label", "--label-file", "--link", "--link-local-ip", "--log-driver", "--log-opt", "--mac-address", "--memory",
    "--memory-reservation", "--memory-swap", "--memory-swappiness", "--mount", "--name", "--network", "--network-alias", "--oom-score-adj", "--pid",
    "--pids-limit", "--platform", "--publish", "--pull", "--restart", "--runtime", "--security-opt", "--shm-size", "--stop-signal", "--stop-timeout",
    "--storage-opt", "--sysctl", "--tmpfs", "--ulimit", "--umask", "--user", "--userns", "--uts", "--volume", "--volume-driver", "--volumes-from",
    "--workdir", "-a", "-c", "-e", "-h", "-l", "-m", "-p", "-u", "-v", "-w",
    "--net", "--net-alias", "--kernel-memory", "--secret", "--pod", "--cgroup-conf", "--hooks-dir", "--image-volume", "--passwd-entry",
    "--seccomp-policy", "--subuidname", "--subgidname", "--timeout", "--tz", "--unsetenv", "--chrootdirs", "--gidmap", "--uidmap", "--sdnotify",
    "--systemd", "--personality", "--requires", "--retry", "--retry-delay", "--authfile", "--cert-dir", "--creds", "--arch", "--os", "--variant",
    "--pidfile", "--conmon-pidfile", "--init-path", "--env-merge", "--decryption-key", "--cpu-rt-runtime", "--cgroup-manager", "--ipfs-address")


class DockerOptions(unittest.TestCase):                                        # A3: security H1
    URL = "http://203.0.113.9"

    def test_the_reports_exploits_are_denied(self):
        for command in (
                "docker run --rm --net host ghcr.io/zaproxy/zaproxy:stable zap-baseline.py -t " + self.URL,
                "docker run --rm --net host projectdiscovery/nuclei:latest -u " + self.URL,
                "docker run --net host alpine sqlmap -u %s --batch" % self.URL,
                "sudo docker run --rm --net host alpine nuclei -u " + self.URL,
                "docker run --rm --userns host softwaresecurityproject/zap-stable zap-full-scan.py -t http://x.example.test",
                "docker run --net host alpine nuclei -u " + self.URL,
                "docker run --ip 10.0.0.2 alpine nuclei -u " + self.URL):
            self.assertEqual(verdict(command), "deny", command)

    def test_no_value_option_of_docker_run_or_create_hides_the_image_or_the_command(self):
        for verb in ("run", "create"):
            for option in DOCKER_RUN_VALUE_OPTIONS:
                for form in ("%s VALUE", "%s=VALUE"):
                    given = form % option
                    for tail, label in (("alpine nuclei -u " + self.URL, "command"), ("projectdiscovery/nuclei:latest -u " + self.URL, "image"),
                                        ("ghcr.io/zaproxy/zaproxy:stable zap-baseline.py -t " + self.URL, "zap")):
                        command = "docker %s --rm %s %s" % (verb, given.replace("VALUE", "x1"), tail)
                        self.assertEqual(verdict(command), "deny", command)

    def test_an_option_the_hook_has_never_heard_of_fails_closed(self):
        for command in ("docker run --brand-new-option x alpine nuclei -u " + self.URL,
                        "docker run --brand-new-option x projectdiscovery/nuclei -u " + self.URL,
                        "docker run --brand-new-option=x projectdiscovery/nuclei -u " + self.URL,
                        "docker run -itZ alpine nuclei -u " + self.URL, "podman run --brand-new alpine sqlmap -u " + self.URL,
                        "nerdctl run --brand-new x --rm ghcr.io/zaproxy/zaproxy:stable zap-baseline.py -t " + self.URL,
                        "docker run --brand-new x alpine zap-baseline.py -t " + self.URL):
            self.assertEqual(verdict(command), "deny", command)
        for command in ("docker run --brand-new x alpine sh -c 'nuclei -u %s'" % self.URL, "docker run --brand-new x alpine echo cats",
                        "docker run --brand-new x alpine python3 -c 'import os; os.system(\"nuclei -u x\")'"):
            self.assertIn(verdict(command), ("deny", "ask"), command)

    # booleans of `run`/`create` in docker, podman and nerdctl (from their help texts): none may stand in the value table, or the reader swallows
    # the next word and takes the real command for the image (extra round, item 1)
    BOOLEANS = ("--rootfs", "--rm", "--replace", "--privileged", "--read-only", "--read-only-tmpfs", "--sig-proxy", "--tty", "--interactive", "--detach",
                "--init", "--oom-kill-disable", "--no-healthcheck", "--no-hosts", "--publish-all", "--env-host", "--http-proxy", "--disable-content-trust",
                "--quiet", "--use-api-socket", "-d", "-i", "-t", "-q", "-P")

    def test_a_boolean_flag_is_not_a_value_option_in_either_table(self):
        import tools
        for flag in self.BOOLEANS:
            self.assertNotIn(flag, guard._DOCKER_VALUE, flag)
            self.assertNotIn(flag, tools._DOCKER_VALUE, flag)
            self.assertIn(flag, guard._DOCKER_FLAGS)

    def test_rootfs_does_not_hide_the_command(self):
        for engine in ("podman run", "nerdctl run", "docker run", "docker create", "podman create", "sudo podman run", "podman container run"):
            for command in ("sh -c 'nuclei -u %s'" % self.URL, "timeout 5 nuclei -u " + self.URL, "env A=1 nuclei -u " + self.URL,
                            "/usr/bin/nuclei -u " + self.URL, "nuclei -u " + self.URL, "bash -c 'sqlmap -u %s'" % self.URL):
                for given in ("--rootfs /r", "--rm --rootfs /r", "--rootfs=/r"):
                    text = "%s %s %s" % (engine, given, command)
                    if "=" in given:                     # a value given to a flag: malformed, so the reader looks at every word (deny, or ask for text)
                        self.assertIn(verdict(text), ("deny", "ask"), text)
                    else:
                        self.assertEqual(verdict(text), "deny", text)
        self.assertIsNone(verdict("podman run --rootfs /r echo hi"))

    def test_ordinary_docker_runs_stay_silent(self):
        for command in ("docker run --rm --net host alpine echo hi", "docker run -d -p 80:80 nginx", "docker run --rm -it -v /a:/b ubuntu bash",
                        "docker run --brand-new x alpine echo hello", "docker run --userns host --rm alpine ls -l", "docker create --name web nginx",
                        "docker run --rm --net host alpine curl http://t.example.test/nuclei", "docker run --rm -e A=nuclei alpine env",
                        "docker run --rm alpine grep nuclei /etc/hosts", "docker pull projectdiscovery/nuclei", "docker images", "docker ps -a"):
            self.assertIsNone(verdict(command), command)


# launchers the hook did not read (security review M1)
LAUNCHED = (
    "docker compose run --rm zap zap-baseline.py -t URL", "docker compose run --rm nuclei -u URL", "docker-compose run --rm nuclei -u URL",
    "docker compose -f ci.yml -p demo run --rm -e A=1 zap zap-baseline.py -t URL", "docker compose --profile x run -T --no-deps nuclei -u URL",
    "docker compose run --rm app nuclei -u URL", "docker compose exec app nuclei -u URL", "docker compose exec -T -u root app sqlmap -u URL",
    "docker exec c nuclei -u URL", "docker exec -it -e A=1 -w /tmp c nuclei -u URL", "docker container exec c nuclei -u URL",
    "docker --context other exec c nuclei -u URL", "docker -H tcp://203.0.113.5:2375 exec c nuclei -u URL", "sudo docker exec c nuclei -u URL",
    "podman exec c sqlmap -u URL", "podman container exec c nuclei -u URL", "podman run --rm projectdiscovery/nuclei -u URL",
    "podman --remote exec c nuclei -u URL", "nerdctl run --rm projectdiscovery/nuclei -u URL", "nerdctl exec c nuclei -u URL",
    "nerdctl compose run --rm nuclei -u URL", "kubectl exec pod -- nuclei -u URL", "kubectl --namespace n exec -it pod -c c -- nuclei -u URL",
    "kubectl exec pod -c c -- sh -c 'nuclei -u URL'", "oc exec pod -- sqlmap -u URL", "kubectl run x --image=projectdiscovery/nuclei -- -u URL",
    "kubectl run x --rm -it --image projectdiscovery/nuclei -- -u URL", "kubectl debug pod --image=alpine -- nuclei -u URL",
    "proxychains nuclei -u URL", "proxychains4 nuclei -u URL", "proxychains4 -q -f /tmp/pc.conf nuclei -u URL", "torsocks nuclei -u URL",
    "torsocks -a 127.0.0.2 -P 9050 nuclei -u URL", "parallel nuclei -u ::: URL", "parallel -j4 --colsep ' ' nuclei -u ::: URL",
    "systemd-run --user --wait nuclei -u URL", "systemd-run --unit=x --collect -p MemoryMax=1G nuclei -u URL", "systemd-run --pty -E A=1 nuclei -u URL",
    "builtin exec nuclei -u URL", "builtin command nuclei -u URL", "exec nuclei -u URL", "exec -a x nuclei -u URL", "runuser -u nobody -- nuclei -u URL",
    "runuser -u nobody nuclei -u URL", "gdb --args nuclei -u URL", "gdb -batch -ex run --args nuclei -u URL", "valgrind nuclei -u URL",
    "ltrace -f nuclei -u URL", "perf stat nuclei -u URL", "sshpass -p x ssh h nuclei -u URL", "fakeroot nuclei -u URL", "eatmydata nuclei -u URL",
    "faketime '2020-01-01' nuclei -u URL", "cgexec -g cpu:x nuclei -u URL", "screen -dmS s nuclei -u URL", "firejail nuclei -u URL",
    "xvfb-run -a nuclei -u URL", "trickle -d 10 nuclei -u URL", "dumb-init nuclei -u URL", "tini -- nuclei -u URL", "catchsegv nuclei -u URL",
    "sg wheel -c 'nuclei -u URL'", "runuser -l nobody -c 'nuclei -u URL'", "toybox nuclei -u URL", "chronic nuclei -u URL",
    "ssh-agent nuclei -u URL", "sudo proxychains4 nuclei -u URL", "env A=1 torsocks nuclei -u URL", "nohup parallel nuclei ::: URL",
    "timeout 60 systemd-run nuclei -u URL")

SILENT = ("docker exec c ls", "docker exec -it c bash", "docker compose run --rm app pytest", "docker compose up -d", "docker compose exec app ls",
          "docker-compose logs nuclei", "kubectl get pods", "kubectl exec pod -- ls", "kubectl exec -it pod -- bash", "kubectl logs nuclei-pod",
          "parallel echo ::: a b", "proxychains4 curl http://t.example.test", "torsocks curl http://t.example.test", "systemd-run --user echo hi",
          "gdb --args ls", "runuser -u nobody -- ls", "valgrind ls", "perf stat ls", "podman ps", "nerdctl ps", "builtin cd /tmp", "exec ls",
          "screen -ls", "firejail ls", "sshpass -p x ssh h ls", "fakeroot ls")


class Launchers(unittest.TestCase):                                            # A4: security M1
    def test_a_scanner_behind_a_launcher_or_an_exec_form_is_denied(self):
        for template in LAUNCHED:
            command = template.replace("URL", "http://203.0.113.9")
            self.assertIn(verdict(command), ("deny", "ask"), command)

    def test_the_certain_ones_are_denied_not_just_asked(self):
        for template in LAUNCHED:
            if any(mark in template for mark in ("sh -c", "-c 'nuclei", "sg wheel")):
                continue
            command = template.replace("URL", "http://203.0.113.9")
            self.assertEqual(verdict(command), "deny", command)

    def test_the_same_forms_through_the_guard_are_not_denied(self):
        for template in ("docker exec c nuclei -u URL", "proxychains4 nuclei -u URL", "kubectl exec pod -- nuclei -u URL"):
            command = "python3 skills/qa-guard/scripts/qa_guard.py run --class active-scan --target URL -- " + template.replace("URL", "http://203.0.113.9")
            self.assertIsNone(verdict(command), command)

    def test_the_guards_class_rule_names_a_class_for_every_launched_form(self):          # the guard and the hook agree
        import shlex
        import tools
        for template in LAUNCHED:
            argv = shlex.split(template.replace("URL", "http://203.0.113.9"))
            self.assertIn(tools.required_class(argv), ("active-scan", "exploit"), argv)

    def test_the_wrapper_and_docker_tables_stay_equal_to_the_guards(self):
        import tools
        self.assertEqual(guard._WRAPPERS, tools._WRAPPERS)
        self.assertEqual(guard._DOCKER_VALUE, tools._DOCKER_VALUE)
        self.assertEqual(guard._DOCKER_GLOBAL_VALUE, tools._DOCKER_GLOBAL_VALUE)
        for name in ("proxychains", "proxychains4", "torsocks", "parallel", "systemd-run", "builtin", "exec", "runuser", "gdb"):
            self.assertIn(name, guard._WRAPPERS)

    def test_ordinary_commands_stay_silent(self):
        for command in SILENT:
            self.assertIsNone(verdict(command), command)


def event_for(tool: str, cwd=None, **tool_input) -> dict:
    event = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input}
    if cwd is not None:
        event["cwd"] = str(cwd)
    return event


def permission(event: dict):
    out = guard.decide(event)
    return out["hookSpecificOutput"]["permissionDecision"] if out else None


class Links(unittest.TestCase):                                                # A5: security M2
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proj = Path(os.path.realpath(tmp.name)) / "proj"
        for rel in (".deep-qa/approvals", ".deep-qa/cache", ".deep-qa/runs/R", "docs"):
            (self.proj / rel).mkdir(parents=True)
        (self.proj / ".deep-qa/scope.yml").write_text("targets: []\n")
        (self.proj / ".deep-qa/cache/ownership.json").write_text("{}\n")
        (self.proj / ".deep-qa/runs/R/ledger.jsonl").write_text("")
        docs = self.proj / "docs"
        os.symlink("../.deep-qa/scope.yml", docs / "notes.md")
        os.symlink("../.deep-qa/cache/ownership.json", docs / "own.md")
        os.symlink("../.deep-qa/approvals/a.json", docs / "a.json")                  # dangling: the approval does not exist yet
        os.symlink("../.deep-qa/runs/R/ledger.jsonl", docs / "led.md")
        os.symlink("../.deep-qa/approvals", docs / "appr")
        os.symlink("../.deep-qa/runs/R", docs / "run")
        os.symlink("../README.md", docs / "fine.md")
        (self.proj / "README.md").write_text("hi\n")
        self.empty = self.proj.parent / "plain"
        self.empty.mkdir()

    def test_a_write_or_edit_through_a_link_asks(self):
        for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")):
            for name in ("notes.md", "own.md", "a.json", "led.md", "appr/x.json", "run/ledger.jsonl"):
                for given in (str(self.proj / "docs" / name), "docs/" + name):
                    event = event_for(tool, self.proj, **{key: given})
                    self.assertEqual(permission(event), "ask", (tool, given))
        self.assertIsNone(permission(event_for("Write", self.proj, file_path="docs/fine.md")))
        self.assertIsNone(permission(event_for("Write", self.proj, file_path="docs/new.md")))

    def test_a_missing_cwd_or_a_relative_path_without_one_keeps_the_text_rule(self):
        self.assertIsNone(permission(event_for("Write", None, file_path="docs/notes.md")))
        self.assertEqual(permission(event_for("Write", None, file_path=str(self.proj / "docs/notes.md"))), "ask")          # an absolute path resolves without a cwd
        self.assertEqual(permission(event_for("Write", None, file_path=".deep-qa/scope.yml")), "ask")

    def test_a_command_that_writes_through_a_link_asks(self):
        for command in ("echo 'targets: [evil]' >> docs/notes.md", "echo x > docs/own.md", "printf x | tee docs/a.json", "mv /tmp/x docs/notes.md",
                        "cp /tmp/x docs/own.md", "rm docs/appr/x.json", "sed -i s/a/b/ docs/notes.md", "sed -i.bak s/a/b/ docs/notes.md",
                        "truncate -s 0 docs/led.md", "ln -sf /tmp/x docs/a.json", "rm -rf docs/run/", "cat /tmp/x > docs/run/ledger.jsonl",
                        "sudo tee docs/notes.md", "install -m 600 /tmp/x docs/own.md", "dd if=/tmp/x of=docs/notes.md", "perl -pi -e s/a/b/ docs/notes.md",
                        "echo x &> docs/notes.md", "echo x >| docs/notes.md", "cp -t docs/appr /tmp/x", "cp --target-directory=docs/appr /tmp/x"):
            self.assertEqual(permission(event_for("Bash", self.proj, command=command)), "ask", command)

    def test_reads_and_ordinary_writes_stay_silent(self):
        for command in ("cat docs/notes.md", "grep x docs/own.md", "ls docs/appr", "echo hi > docs/other.md", "cp /tmp/x docs/fine.md", "rm docs/missing.md",
                        "sed s/a/b/ docs/notes.md", "tee docs/new.md", "mv docs/new.md docs/newer.md", "touch docs/x", "dd if=docs/notes.md of=/tmp/y"):
            self.assertIsNone(permission(event_for("Bash", self.proj, command=command)), command)

    def test_without_a_project_nothing_is_resolved_and_nothing_extra_asks(self):
        self.assertIsNone(permission(event_for("Bash", self.empty, command="echo x > " + "a" * 5000)))
        self.assertIsNone(permission(event_for("Bash", self.empty, command="touch " + " ".join("f%d" % n for n in range(100)))))
        self.assertIsNone(permission(event_for("Write", self.empty, file_path="a" * 5000)))

    def test_a_very_long_word_or_too_many_path_words_ask_without_resolving(self):
        import unittest.mock
        with unittest.mock.patch.object(os.path, "realpath", side_effect=AssertionError("realpath on an oversized command")):
            self.assertEqual(permission(event_for("Bash", self.proj, command="echo x > " + "a" * 5000)), "ask")
            self.assertEqual(permission(event_for("Bash", self.proj, command="touch " + " ".join("f%d" % n for n in range(65)))), "ask")
            self.assertEqual(permission(event_for("Write", self.proj, file_path="a" * 5000)), "ask")
        self.assertIsNone(permission(event_for("Bash", self.proj, command="touch " + " ".join("f%d" % n for n in range(64)))))
        self.assertIsNone(permission(event_for("Bash", self.proj, command="echo x > " + "a" * 4096)))

    def test_the_largest_resolvable_command_is_decided_in_time_by_the_real_hook(self):
        command = "touch " + " ".join(("a" * 4090) + str(n) for n in range(64))
        got, _reason, seconds = run_hook_process(event_for("Bash", self.proj, command=command))
        self.assertIsNone(got)
        self.assertLess(seconds, SECONDS_ALLOWED)
        command = "touch " + " ".join("d%d/../docs/notes.md" % n for n in range(60))
        got, _reason, seconds = run_hook_process(event_for("Bash", self.proj, command=command))
        self.assertEqual(got, "ask")
        self.assertLess(seconds, SECONDS_ALLOWED)


class RunFolders(unittest.TestCase):                                           # A6: security M3
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proj = Path(os.path.realpath(tmp.name)) / "proj"
        (self.proj / ".deep-qa/runs/R").mkdir(parents=True)
        (self.proj / ".deep-qa/approvals").mkdir()
        (self.proj / ".deep-qa/cache").mkdir()
        (self.proj / "build").mkdir()

    ASKED = (
        "rm -rf .deep-qa/runs/20261209-120000-ab12", "rm -rf .deep-qa/runs/R/*", "rm -rf .deep-qa/runs/R", "rm -r .deep-qa/runs/R/", "rm -rf .deep-qa/runs/*",
        "mv .deep-qa/runs/R /tmp/y", "mv /tmp/y .deep-qa/runs/R", "mv /tmp/y .deep-qa/runs/R/", "mv -t .deep-qa/runs /tmp/y", "mv .deep-qa .deep-qa.bak",
        "rsync --delete /tmp/e/ .deep-qa/runs/R/", "rsync -a --delete /tmp/e/ .deep-qa/", "find .deep-qa -delete", "find .deep-qa/runs/R -delete",
        "find .deep-qa/runs -exec rm -rf {} +", "cp -a /tmp/y .deep-qa/runs/R", "cp -r /tmp/y .deep-qa/runs", "ln -sfn /tmp/y .deep-qa/runs/R",
        "rm -rf .deep-qa/approvals", "rm -rf .deep-qa/cache", "rm -rf .deep-qa/runs", "rmdir .deep-qa/runs/R", "unlink .deep-qa/runs/R",
        "sudo rm -rf .deep-qa/runs/R", "env A=1 mv .deep-qa/runs/R /tmp/y", "install -d .deep-qa/runs/R", "rsync -a /tmp/e/ .deep-qa/runs/R",
        "tar -xf /tmp/y.tar -C .deep-qa/runs/R", "cd /tmp && rm -rf /x/.deep-qa/runs/R", "rm -rf ./.deep-qa/runs/R", "rm -rf .deep-qa/runs/../runs/R",
        "rm -rf .Deep-QA/Runs/R", "rm -rf .deep-qa/r*", "rm -rf .deep-qa/runs/2026*")
    SILENT = ("ls .deep-qa/runs/R", "cat .deep-qa/runs/R/findings.json", "cp -a .deep-qa/runs/R /tmp/y", "rm -rf build", "rm -rf build/*", "mv build build.old",
              "find build -delete", "find . -name '*.pyc'", "rsync -a build/ /tmp/b/", "rm -rf .deep-qa/runs/R/verify/x.json", "ln -s /tmp/y link",
              "cp /tmp/y build/y", "rm .deep-qa.example", "git status")

    def test_a_command_that_removes_moves_or_overwrites_a_run_folder_asks(self):
        for command in self.ASKED:
            for cwd in (None, self.proj):
                self.assertEqual(permission(event_for("Bash", cwd, command=command)), "ask", (command, cwd))

    def test_commands_that_leave_the_state_alone_stay_silent(self):
        for command in self.SILENT:
            for cwd in (None, self.proj):
                self.assertIsNone(permission(event_for("Bash", cwd, command=command)), (command, cwd))

    def test_removing_or_moving_the_project_itself_asks(self):
        for command in ("rm -rf .", "rm -rf ..", "rm -rf " + str(self.proj), "mv . /tmp/gone", "mv " + str(self.proj) + " /tmp/gone", "rm -rf ./",
                        "rm -rf " + str(self.proj.parent), "rm -rf " + os.sep):
            self.assertEqual(permission(event_for("Bash", self.proj, command=command)), "ask", command)
        self.assertIsNone(permission(event_for("Bash", self.proj, command="cp -a . /tmp/backup")))
        self.assertIsNone(permission(event_for("Bash", self.proj, command="rm -rf /tmp/other-project")))


def subprocess_main(event: dict):
    """Run `guard.main()` in-process on `event` with its patched internals; the decision it printed."""
    import io
    import unittest.mock
    out = io.StringIO()
    stdin = type("S", (), {"buffer": io.BytesIO(json.dumps(event).encode())})()
    with unittest.mock.patch.object(sys, "stdin", stdin), unittest.mock.patch.object(sys, "stdout", out), \
            unittest.mock.patch.object(sys, "stderr", io.StringIO()):
        guard.main()
    text = out.getvalue().strip()
    return json.loads(text)["hookSpecificOutput"]["permissionDecision"] if text else None


if __name__ == "__main__":
    unittest.main()
