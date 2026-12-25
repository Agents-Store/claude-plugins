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


RERUN_OVER_S = 2.0              # S5d: a run that takes this long or longer is timed again (twice at most) and the least counts; see `run_hook_process`


def run_hook_process(event: dict, timeout: float = 12.0, rerun_over: float = RERUN_OVER_S):
    """The hook as Claude Code starts it: (decision, reason, seconds). A hook that outlasts the timeout is a failure of the test, not a decision.
    S5d: the machine is shared, and one run of the same command takes 1.4 s or 2.8 s (CPU time as well as wall time) according to what the other jobs do, so a bound of 3 s on one run
    fails at load 20 for a hook that has not changed (3.03 s against 3.0 s). A run of `rerun_over` seconds or more is run again, twice at most, and the least time, with its decision,
    is returned: a hook that is really too slow is slow every time and still fails; a blip does not. A run that is under `rerun_over` costs what it did."""
    best = None
    decisions = []
    for _attempt in range(3):
        start = time.monotonic()
        try:
            done = subprocess.run([sys.executable, "-B", str(HOOKS / "guard.py")], input=json.dumps(event), text=True,
                                  capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return "TIMEOUT", "", time.monotonic() - start
        seconds = time.monotonic() - start
        out = json.loads(done.stdout) if done.stdout.strip() else None
        if out is None:
            got = (None, "", seconds)
        else:
            body = out["hookSpecificOutput"]
            got = (body["permissionDecision"], body["permissionDecisionReason"], seconds)
        decisions.append(((got[0], got[1]), seconds))
        if best is None or seconds < best[2]:
            best = got
        if seconds < rerun_over:
            break
    same_decisions(decisions, 0.9 * guard.DEADLINE_SECONDS, "the hook's decision")          # fix round 1: the reruns say the same thing, whatever they took (a run at the hook's own deadline is not compared)
    return best


def padded(unit: str, tail: str = "", head: str = "", limit: int = LIMIT) -> str:
    """`head` + `unit` repeated up to `limit` (the hook's limit unless a smaller size is asked for), ending with `tail` (the whole text is exactly at most `limit` characters)."""
    room = limit - len(head) - len(tail)
    return head + unit * (room // len(unit)) + tail


def hostile_shapes(tail: str, limit: int = LIMIT):
    """The shapes of the final reviews (here-string loop, option padding, pipes, escapes), each at the real 256 KiB limit (or at `limit`)."""
    xs, strings = 70000 * limit // LIMIT, 7000 * limit // LIMIT
    return {
        "sh -x padding and here-strings": ("sh " + "-x " * xs + "<<< a " * strings)[:limit - len(tail)] + tail,
        "sh -x padding, a thousand here-strings": ("sh " + "-x " * xs + "<<< a " * (1000 * limit // LIMIT))[:limit - len(tail)] + tail,
        "sh <<< a repeated": padded("sh <<< a ", tail, limit=limit),
        "sh -s <<< a repeated": padded("sh -s <<< a ", tail, limit=limit),
        "sh <<< 'a  repeated": padded("sh <<< 'a ", tail, limit=limit),
        "bash <<< x repeated": padded("bash <<< x ", tail, limit=limit),
        "here-strings after word padding": padded("<<< a ", tail, "sh " + "a " * (40000 * limit // LIMIT), limit=limit),
        "pipes": padded("a | ", tail, limit=limit),
        "semicolons": padded("a;", tail, limit=limit),
        "substitution openers and newlines": padded("$(\n", tail, limit=limit),
        "escape-dense heredoc": padded("a\\n b\n", "\nEOF\n" + tail, "cat <<EOF | sh\n", limit=limit),
        "assignments": padded("A=1 ", tail, limit=limit),
        "many heredocs": padded("cat <<E1 <<E2 | sh\nx\nE1\ny\nE2\n", tail, limit=limit),
    }


class RunHookProcessReruns(unittest.TestCase):                                 # S5d: a run of 2 s or more is timed again, and the least counts
    OUT = json.dumps({"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "r"}})

    def run_with(self, seconds):
        import unittest.mock
        clock = []
        for took in seconds:
            clock += [100.0, 100.0 + took]
        done = subprocess.CompletedProcess([], 0, self.OUT, "")
        with unittest.mock.patch.object(subprocess, "run", return_value=done) as started, unittest.mock.patch.object(time, "monotonic", side_effect=clock):
            got = run_hook_process({"tool_name": "Bash"})
        return got, started.call_count

    def test_a_fast_run_is_taken_once(self):
        got, runs = self.run_with([0.4])
        self.assertEqual((got[:2], runs), (("deny", "r"), 1))
        self.assertAlmostEqual(got[2], 0.4)

    def test_a_slow_run_is_repeated_and_the_least_counts(self):                   # 3.03 s once, 1.4 s the second time
        got, runs = self.run_with([3.03, 1.4])
        self.assertAlmostEqual(got[2], 1.4)
        self.assertEqual(runs, 2)

    def run_with_outputs(self, outputs):
        import unittest.mock
        clock = []
        for _decision, took in outputs:
            clock += [100.0, 100.0 + took]
        done = [subprocess.CompletedProcess([], 0, json.dumps({"hookSpecificOutput": {"permissionDecision": decision, "permissionDecisionReason": "r"}}), "") for decision, _took in outputs]
        with unittest.mock.patch.object(subprocess, "run", side_effect=done), unittest.mock.patch.object(time, "monotonic", side_effect=clock):
            return run_hook_process({"tool_name": "Bash"})

    def test_a_decision_that_changes_between_the_reruns_fails(self):                # fix round 1
        self.assertEqual(self.run_with_outputs([("deny", 3.0), ("deny", 1.0)])[0], "deny")
        with self.assertRaises(AssertionError):
            self.run_with_outputs([("deny", 3.0), ("ask", 1.0)])

    def test_a_run_at_the_hooks_deadline_is_not_compared(self):
        self.assertEqual(self.run_with_outputs([("ask", 5.2), ("deny", 1.0)])[0], "deny")

    def test_a_hook_that_is_slow_every_time_is_still_slow(self):                  # three runs, the least of them is over the bound
        got, runs = self.run_with([3.4, 3.2, 3.9])
        self.assertAlmostEqual(got[2], 3.2)
        self.assertEqual(runs, 3)
        self.assertGreater(got[2], SECONDS_ALLOWED)


class HookTime(unittest.TestCase):                                             # A1: final I1 / ledger L399, L401
    def test_hostile_shapes_are_decided_in_time_at_small_sizes(self):          # the default run: the reader's own time, in this process, at 16 KiB against 32 KiB (S5: the floor goes down with the size, see helpers.floor_sees_a_quadratic_reader)
        for tail in ("", SCANNER_TAIL):
            def run(command, tail=tail):
                out = guard.decide(hook_event(command))
                if tail:                                                       # a scanner behind the padding is denied, or asked about; never waved through
                    self.assertIn(out["hookSpecificOutput"]["permissionDecision"], ("deny", "ask"), tail)
            assert_linear(self, lambda size: hostile_shapes(tail, size), run, small=LINEAR_SMALL, bound=SECONDS_ALLOWED, floor=LINEAR_FLOOR)

    def test_hostile_shapes_get_a_decision_from_the_real_hook_in_time_at_a_small_size(self):   # the default run: one process per shape, for the decision and its timeout
        for tail in ("", SCANNER_TAIL):
            for name, command in hostile_shapes(tail, LINEAR_SMALL).items():
                got, reason, seconds = run_hook_process(hook_event(command))
                self.assertNotEqual(got, "TIMEOUT", (name, tail))
                self.assertLess(seconds, SECONDS_ALLOWED, (name, bool(tail)))
                if tail:
                    self.assertIn(got, ("deny", "ask"), (name, tail, reason))

    @slow_only
    def test_hostile_shapes_at_the_real_limit_are_decided_in_time_through_the_real_hook(self):   # DEEP_QA_SLOW=1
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
        # options after the rootfs path, and the older reading of the word as an option value, are read too (nothing the first wave denied is lost)
        for text in ("podman run --rootfs /r --net host alpine nuclei -u " + self.URL, "docker run --rootfs /r --net host grafana/k6 sh -c 'nuclei -u %s'" % self.URL,
                     "podman run --rootfs=/r grafana/k6 ls", "nerdctl run --rootfs /r --privileged alpine nmap -u " + self.URL,
                     "podman run --rootfs /a --rootfs /b grafana/k6 ls", "docker run --rootfs /r --net=host ghcr.io/zaproxy/zaproxy:stable echo cats"):
            self.assertEqual(verdict(text), "deny", text)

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
        for command in ("echo 'targets: [evil]' >> docs/notes.md", "echo x > docs/own.md", "printf x | tee docs/a.json", "mv /tmp/qa-sample docs/notes.md",
                        "cp /tmp/qa-sample docs/own.md", "rm docs/appr/x.json", "sed -i s/a/b/ docs/notes.md", "sed -i.bak s/a/b/ docs/notes.md",
                        "truncate -s 0 docs/led.md", "ln -sf /tmp/qa-sample docs/a.json", "rm -rf docs/run/", "cat /tmp/qa-sample > docs/run/ledger.jsonl",
                        "sudo tee docs/notes.md", "install -m 600 /tmp/qa-sample docs/own.md", "dd if=/tmp/qa-sample of=docs/notes.md", "perl -pi -e s/a/b/ docs/notes.md",
                        "echo x &> docs/notes.md", "echo x >| docs/notes.md", "cp -t docs/appr /tmp/qa-sample", "cp --target-directory=docs/appr /tmp/qa-sample"):
            self.assertEqual(permission(event_for("Bash", self.proj, command=command)), "ask", command)

    def test_reads_and_ordinary_writes_stay_silent(self):
        for command in ("cat docs/notes.md", "grep x docs/own.md", "ls docs/appr", "echo hi > docs/other.md", "cp /tmp/qa-sample docs/fine.md", "rm docs/missing.md",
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
            self.assertEqual(permission(event_for("Write", self.proj, file_path="a" * 5000)), "ask")
        self.assertIsNone(permission(event_for("Bash", self.proj, command="touch " + " ".join("f%d" % n for n in range(500)))))     # no word cap any more
        self.assertIsNone(permission(event_for("Bash", self.proj, command="echo x > " + ("a" * 100 + "/") * 40)))        # 4,040 characters, all short components
        self.assertEqual(permission(event_for("Bash", self.proj, command="echo x > " + "a" * 4096)), "ask")             # a component longer than any file system allows

    def test_the_largest_resolvable_command_is_decided_in_time_by_the_real_hook(self):
        command = "touch " + " ".join(("a" * 60 + "/") * 60 + str(n) for n in range(14))
        got, _reason, seconds = run_hook_process(event_for("Bash", self.proj, command=command))
        self.assertIsNone(got)
        self.assertLess(seconds, SECONDS_ALLOWED)
        command = "touch " + " ".join(("a" * 60 + "/") * 60 + str(n) for n in range(64))       # 64 words of 3,660 characters: resolved, in time, silent
        got, _reason, seconds = run_hook_process(event_for("Bash", self.proj, command=command))
        self.assertIsNone(got)
        self.assertLess(seconds, SECONDS_ALLOWED)
        command = "touch " + " ".join("d%d/../docs/notes.md" % n for n in range(60))
        got, _reason, seconds = run_hook_process(event_for("Bash", self.proj, command=command))
        self.assertEqual(got, "ask")
        self.assertLess(seconds, SECONDS_ALLOWED)


class AnyWriter(unittest.TestCase):                                            # extra round, item 4: no closed list of writers
    """Every path-shaped word of a command that is not read-only is resolved, so a link operand of any program that writes asks."""
    setUp = Links.setUp                                                         # the same temp project with its links
    WRITERS = (
        "curl -o docs/notes.md http://t.example.test/x", "curl --output docs/notes.md http://t.example.test/x", "curl --output=docs/notes.md http://t.example.test/x",
        "wget -O docs/notes.md http://t.example.test/x", "sort -o docs/notes.md /tmp/qa-sample", "yq -i .a=1 docs/notes.md", "awk -i inplace 1 docs/notes.md",
        "sponge docs/notes.md", "ed docs/notes.md", "git apply docs/notes.md", "git checkout -- docs/notes.md", "mkdir docs/notes.md", "mkfifo docs/notes.md",
        "split /tmp/qa-sample docs/notes.md", "python3 -c \"open('docs/notes.md', 'w')\"", "python3 write.py docs/own.md", "node script.js docs/own.md",
        "sudo curl -o docs/a.json http://t.example.test/x", "env A=1 wget -O docs/notes.md http://t.example.test/x", "git restore docs/notes.md",
        "tar -cf docs/notes.md /tmp/qa-sample", "gzip -c /tmp/qa-sample docs/notes.md", "xz docs/notes.md", "myeditor docs/appr/x.json", "unknowntool --out=docs/own.md",
        "pandoc -o docs/notes.md /tmp/x.md", "convert a.png docs/notes.md", "ffmpeg -i a.mp4 docs/notes.md", "jq . /tmp/qa-sample > docs/notes.md")
    QUIET = ("cat docs/notes.md", "grep x docs/own.md", "ls -l docs/appr", "git status", "git diff docs/notes.md", "git log -- docs/notes.md", "head docs/notes.md",
             "wc -l docs/notes.md", "stat docs/own.md", "diff docs/notes.md /tmp/qa-sample", "echo docs/notes.md", "cd docs", "file docs/notes.md",
             "curl -o docs/other.md http://t.example.test/x", "python3 script.py docs/other.md", "git checkout -- docs/other.md", "mkdir docs/new",
             "python3 -c \"print('docs/other.md')\"", "readlink docs/notes.md", "realpath docs/notes.md")

    def test_a_link_operand_of_any_writer_asks(self):
        for command in self.WRITERS:
            self.assertEqual(permission(event_for("Bash", self.proj, command=command)), "ask", command)

    def test_read_only_programs_and_ordinary_paths_stay_silent(self):
        for command in self.QUIET:
            self.assertIsNone(permission(event_for("Bash", self.proj, command=command)), command)

    def test_the_bounds_apply_to_the_new_words_too(self):
        many = "tool " + " ".join("d/f%d" % n for n in range(500))
        self.assertIsNone(permission(event_for("Bash", self.proj, command=many)))              # no word cap: the text budget and the deadline bound it
        self.assertIsNone(permission(event_for("Bash", self.empty, command=many)))
        import unittest.mock
        with unittest.mock.patch.object(os, "readlink", side_effect=AssertionError("a path call on a very long word")):
            self.assertEqual(permission(event_for("Bash", self.proj, command="tool > " + "a/" * 2500)), "ask")
            self.assertIsNone(permission(event_for("Bash", self.proj, command="tool " + "a/" * 2500)))        # over 4096 characters: names nothing, skipped

    def test_a_maze_among_generic_words_is_decided_in_time(self):
        # the generic words go through the same bounded resolver (see LinkMaze); here a plain program names three of them
        self.assertIsNone(permission(event_for("Bash", self.proj, command="tool docs/x docs/y docs/z")))


NESTED_SMALL = LINEAR_SMALL // 4                # S5d: these four shapes cost 0.38 s at 16 KiB for a linear reader (23 us a byte): the pair 4 and 8 KiB takes a quarter of it. A quadratic reader of 5 s at 256 KiB takes 0.001 s at 4 KiB, which
NESTED_FLOOR = 0.005                            # no floor sees under 0.1 s of linear work (it did not at 16 KiB either, S5): these ratios prove the shape of a reader with a real quadratic term, and the decisions


class NestedFind(unittest.TestCase):                                           # extra round: the slowest shapes the re-review found, at the real limit
    SLOW_SECONDS = 7.0               # these read in 2 to 4.2 s here; the hook's own clock is 5 s and Claude Code's timeout 10 s

    @staticmethod
    def shapes(tail, limit=LIMIT):
        ok = ("find . " + "-ok find . " * (limit // 11))[:limit - len(tail)] + tail
        nested = ("find . " + "-exec find . " * (limit // 14) + "-exec echo {} \\; " + "\\; " * (limit // 3))[:limit - len(tail)] + tail
        shell = ("find . -exec sh -c " * (limit // 20))[:limit - len(tail)] + tail
        execdir = ("find . -execdir bash -c " * (limit // 24))[:limit - len(tail)] + tail
        return {"find -ok nested": ok, "find -exec nested": nested, "find -exec sh -c": shell, "find -execdir bash -c": execdir}

    def test_the_nested_find_shapes_are_decided_in_time_at_small_sizes(self):    # the default run: the reader's own time, in this process, at 16 KiB against 32 KiB (a quadratic reader of 5 s at 256 KiB takes 0.02 s and 0.078 s: over 2.6 x 0.02 s = 0.052 s, so it fails; the floor 0.02 is the most that still sees it)
        for tail in ("", SCANNER_TAIL):
            def run(command, tail=tail):
                out = guard.decide(hook_event(command))
                if tail:
                    self.assertIn(out["hookSpecificOutput"]["permissionDecision"], ("deny", "ask"), tail)
            assert_linear(self, lambda size: self.shapes(tail, size), run, small=NESTED_SMALL, bound=self.SLOW_SECONDS, floor=NESTED_FLOOR)

    @staticmethod
    def cheap_shapes(size):
        """Finds whose linear cost is small, so that a quadratic term of 5 s at 256 KiB is a large share of the time at 64 and 128 KiB (0.31 s and 1.25 s against 0.01 to 0.09 s): the other shapes cost 23 us a byte
        and hide it (fix round 1). One long word of a `-ok`, one long word of an `-exec`, one command string of an `-exec sh -c`, and a find chain that is three finds deep."""
        return {"-ok, one long word": "find . -ok " + "a" * (size - 11), "-exec, one long word": "find . -exec " + "a" * (size - 13),
                "-exec sh -c, one string": "find . -exec sh -c '" + "a" * (size - 22) + "'", "three finds deep": "find . -exec find . -exec find . -exec echo " + "a" * (size - 50)}

    def test_a_find_that_is_cheap_to_read_is_decided_in_linear_time_at_64_and_128_kib(self):        # fix round 1: the default run's proof that sees a quadratic term of 5 s at 256 KiB (the two sizes cost 0.1 s in all)
        assert_linear(self, self.cheap_shapes, lambda command: guard.decide(hook_event(command)), small=1 << 16, bound=self.SLOW_SECONDS, floor=LINEAR_FLOOR)

    def test_the_nested_find_shapes_get_a_decision_from_the_real_hook_in_time_at_a_small_size(self):   # the default run: one process per shape
        for tail in ("", SCANNER_TAIL):
            for name, command in self.shapes(tail, LINEAR_SMALL // 2).items():
                got, reason, seconds = run_hook_process(event_for("Bash", None, command=command), timeout=40.0)
                self.assertNotEqual(got, "TIMEOUT", name)
                self.assertLess(seconds, self.SLOW_SECONDS, (name, bool(tail), seconds))
                if tail:
                    self.assertIn(got, ("deny", "ask"), (name, reason))

    @slow_only
    def test_the_nested_find_shapes_are_decided_inside_the_timeout_and_a_scanner_behind_them_is_denied(self):   # DEEP_QA_SLOW=1
        for tail in ("", SCANNER_TAIL):
            for name, command in self.shapes(tail).items():
                self.assertLessEqual(len(command), LIMIT, name)
                got, reason, seconds = run_hook_process(event_for("Bash", None, command=command), timeout=40.0)
                self.assertNotEqual(got, "TIMEOUT", name)
                self.assertLess(seconds, self.SLOW_SECONDS, (name, bool(tail), seconds))
                if tail:
                    self.assertIn(got, ("deny", "ask"), (name, reason))


class ClosingFix(unittest.TestCase):                                           # extra round, closing fix: one complex word must not hide the rest
    """The reviewer's regression: outside a project under test, one word with more than 40 links ended the whole loop and every later path
    went unresolved. The working directory here is a folder that holds no `.deep-qa`; the guarded link lives in another folder."""
    URL = "http://203.0.113.9"

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(os.path.realpath(tmp.name))
        self.proj = base / "proj"
        (self.proj / ".deep-qa").mkdir(parents=True)
        (self.proj / "docs").mkdir()
        (self.proj / ".deep-qa/scope.yml").write_text("targets: []\n")
        os.symlink("../.deep-qa/scope.yml", self.proj / "docs/notes.md")
        self.out = base / "outside"                                              # no `.deep-qa` here or above
        self.out.mkdir()
        (self.out / "plain.txt").write_text("x")
        for i in range(42):                                                      # LINK is 43 follows deep: past the 40 the hook follows
            os.symlink("k%d" % (i + 1) if i < 41 else "plain.txt", self.out / ("k%d" % i))
        os.symlink("k0", self.out / "LINK")
        self.guarded = str(self.proj / "docs/notes.md")
        self.root_chain = "/proc/self/root/" * 41 + "tmp"

    def ask(self, command, cwd=None, **kw):
        return permission(event_for("Bash", cwd or self.out, command=command))

    def test_a_complex_word_does_not_hide_a_later_guarded_link_outside_a_project(self):
        for command in ("echo y >> %s ; rm %s" % (self.root_chain, self.guarded), "echo y >> LINK ; rm %s" % self.guarded,
                        "echo y >> LINK ; echo z >> %s" % self.guarded, "tee LINK %s" % self.guarded, "tee %s LINK" % self.guarded,
                        "echo y >> %s >> %s" % (self.root_chain, self.guarded), "curl -o LINK -o %s http://t.example.test/x" % self.guarded,
                        "tool LINK %s" % self.guarded, "tool %s LINK" % self.guarded):
            self.assertEqual(self.ask(command), "ask", command)
            got, _reason, seconds = run_hook_process(event_for("Bash", self.out, command=command))
            self.assertEqual(got, "ask", command)
            self.assertLess(seconds, SECONDS_ALLOWED, command)

    def test_the_complex_word_alone_outside_a_project_stays_silent_and_inside_it_asks(self):
        self.assertIsNone(self.ask("echo y >> LINK"))
        self.assertIsNone(self.ask("echo y >> %s" % self.root_chain))
        (self.out / ".deep-qa").mkdir()
        self.assertEqual(self.ask("echo y >> LINK"), "ask")

    def test_a_budget_spent_by_one_word_does_not_hide_the_next_outside_a_project(self):
        import unittest.mock
        with unittest.mock.patch.object(guard, "_MAX_LINK_CHARS", 300):
            self.assertEqual(self.ask("echo y >> %s ; echo z >> %s" % ("a/" * 200, self.guarded)), "ask")

    # --- item 2: a value glued to a short option ---
    def test_a_value_glued_to_a_short_option_is_resolved(self):
        proj = self.proj
        for command in ("curl -odocs/notes.md http://t.example.test/x", "sort -odocs/notes.md f", "wget -Odocs/notes.md http://t.example.test/x",
                        "openssl enc -in a -outdocs/notes.md", "tool -o%s" % self.guarded):
            self.assertEqual(permission(event_for("Bash", proj, command=command)), "ask", command)
        for command in ("curl -odocs/other.md http://t.example.test/x", "tool -xvf", "tool -n5 -lm", "tool -o", "cat -odocs/notes.md", "grep -ndocs/notes.md x"):
            self.assertIsNone(permission(event_for("Bash", proj, command=command)), command)
        (proj / "notes.link").write_text("x")                                       # a glued bare name that exists in the working directory
        os.symlink(".deep-qa/scope.yml", proj / "mylink")
        self.assertEqual(permission(event_for("Bash", proj, command="curl -omylink http://t.example.test/x")), "ask")
        self.assertIsNone(permission(event_for("Bash", proj, command="curl -onotes.link http://t.example.test/x")))

    # --- item 3: ordinary multi-file commands are silent ---
    def test_seventy_and_five_hundred_ordinary_files_are_silent_and_a_spent_budget_asks(self):
        (self.proj / "src").mkdir()
        for count in (70, 500):
            files = " ".join("src/f%d.py" % n for n in range(count))
            for program in ("git add", "pytest", "eslint", "python3 script.py", "mytool"):
                self.assertIsNone(permission(event_for("Bash", self.proj, command="%s %s" % (program, files))), (program, count))
        import unittest.mock
        with unittest.mock.patch.object(guard, "_MAX_LINK_CHARS", 2000):
            self.assertEqual(permission(event_for("Bash", self.proj, command="mytool " + " ".join("src/f%d.py" % n for n in range(500)))), "ask")
        with unittest.mock.patch.object(guard, "DEADLINE_SECONDS", 0.0):
            self.assertEqual(permission(event_for("Bash", self.proj, command="mytool " + " ".join("src/f%d.py" % n for n in range(500)))), "ask")


class LinkMaze(unittest.TestCase):                                             # extra round, item 2: a repository full of tiny links
    URL = "http://203.0.113.9"

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls._tmp = tempfile.TemporaryDirectory()
        cls.proj = Path(os.path.realpath(cls._tmp.name)) / "proj"
        for rel in (".deep-qa/approvals", ".deep-qa/runs/R", "docs", "maze"):
            (cls.proj / rel).mkdir(parents=True)
        (cls.proj / ".deep-qa/scope.yml").write_text("targets: []\n")
        os.symlink("../.deep-qa/scope.yml", cls.proj / "docs/notes.md")
        # a chain of 800 links that each point at their own folder, and a link to that chain: 801 follows for one short word
        for i in range(800):
            os.symlink(".", cls.proj / "maze" / ("a%d" % i))
        os.symlink("maze/" + "/".join("a%d" % i for i in range(800)), cls.proj / "MAZE")
        # the reviewer's shape: 300 links that each point at the whole chain, and one word that walks through all of them (240,000 follows)
        for i in range(300):
            os.symlink("/".join("a%d" % j for j in range(800)), cls.proj / "maze" / ("c%d" % i))
        os.symlink("maze/" + "/".join("c%d" % i for i in range(300)), cls.proj / "BIG")
        # exponential: x_k points at x_{k-1}/x_{k-1}, so one word is 2^22 follows
        os.symlink(".", cls.proj / "maze" / "x0")
        for k in range(1, 23):
            os.symlink("x%d/x%d" % (k - 1, k - 1), cls.proj / "maze" / ("x%d" % k))
        os.symlink("maze/x22", cls.proj / "EXP")
        # a long target: one link whose text is 3,500 characters
        os.symlink("/".join(["."] * 1750), cls.proj / "LONG")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def timed(self, command, tool="Bash", **ti):
        event = event_for(tool, self.proj, **(ti or {"command": command}))
        got, reason, seconds = run_hook_process(event, timeout=40.0)
        self.assertNotEqual(got, "TIMEOUT", command[:80])
        self.assertLess(seconds, SECONDS_ALLOWED, (command[:80], seconds))
        return got, reason

    def test_a_few_maze_words_are_decided_in_time_and_ask(self):
        for word in ("MAZE", "EXP", "LONG", "BIG"):
            for count in (1, 5, 24):
                command = "echo x" + (" >> %s" % word) * count + " >> docs/notes.md"
                got, _reason = self.timed(command)
                self.assertEqual(got, "ask", command[:80])

    def test_a_maze_before_a_scanner_still_denies_in_time(self):
        for word in ("MAZE", "EXP", "BIG"):
            command = "echo x" + (" >> %s" % word) * 24 + " ; nuclei -u " + self.URL
            got, _reason = self.timed(command)
            self.assertEqual(got, "deny", command[:80])

    def test_a_write_tool_path_that_is_a_maze_asks_in_time(self):
        for word in ("MAZE", "EXP", "BIG"):
            got, _reason = self.timed("", "Write", file_path=word)
            self.assertEqual(got, "ask", word)

    def test_more_than_forty_follows_ask_and_forty_resolve(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "p"
            (root / ".deep-qa").mkdir(parents=True)
            (root / "plain.txt").write_text("x")
            for count, want in ((39, None), (40, None), (41, "ask")):
                for i in range(count):
                    target = "plain.txt" if i == count - 1 else "k%d" % (i + 1)
                    link = root / ("k%d" % i)
                    if link.is_symlink():
                        link.unlink()
                    os.symlink(target, link)
                for i in range(count, 45):
                    if (root / ("k%d" % i)).is_symlink():
                        (root / ("k%d" % i)).unlink()
                self.assertEqual(permission(event_for("Bash", root, command="echo x > k0")), want, count)

    def test_the_deadline_is_checked_between_link_words(self):
        import unittest.mock
        with unittest.mock.patch.object(guard, "DEADLINE_SECONDS", 0.0):
            out = guard.decide(event_for("Bash", self.proj, command="echo x" + " >> docs/n%d" * 1 % 0 + " >> docs/other.md"))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")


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


# --- plan 4, task 2: the safety-core carry-overs of plan 3 (C1 launchers, C3 glued options, C4 `--rootfs`) -------------------------------------------------
URL_X = "http://203.0.113.9"
# C1: launchers the plan 3 reviews found unread. `docker stack deploy -c f s` is not here on purpose (pre-flight ruling PF-C24): its image is in a file the hook
# does not open, so it is listed as unread in the README and the SKILL, not asserted either way.
LAUNCHERS = ("ctr run img c1 nuclei -u X", "crictl exec c1 nuclei -u X", "lxc exec c1 -- nuclei -u X", "incus exec c1 -- nuclei -u X",
             "lxc-attach -n c1 -- nuclei -u X", "machinectl shell root@c1 /usr/bin/nuclei -u X", "systemd-nspawn -D /r nuclei -u X",
             "oc rsh pod nuclei -u X", "podman machine ssh nuclei -u X", "pkexec nuclei -u X", "coproc nuclei -u X",
             "perf record -o f nuclei -u X", "kubectl create job j --image=projectdiscovery/nuclei -- nuclei -u X",
             "docker compose up nuclei", "docker run -i alpine sh <<< 'nuclei -u X'")


class CarryOverLaunchers(unittest.TestCase):                                   # C1
    def test_each_launcher_denies_a_scanner_behind_it(self):
        for command in LAUNCHERS:
            self.assertIn(verdict(command), ("deny", "ask"), command)          # never allow
            self.assertEqual(verdict(command), "deny", command)                # and a distinctive name is a deny
        for command in ("ctr run --rm -t --env A=1 img c1 nuclei -u X", "crictl exec -it c1 nuclei -u X", "lxc exec c1 --env A=1 -- sqlmap -u X",
                        "lxc --project p exec c1 -- nuclei -u X", "incus exec c1 --cwd /r -- nuclei -u X", "lxc-attach -n c1 -u 0 -- sqlmap -u X",
                        "machinectl shell -q -E A=1 root@c1 /usr/bin/nuclei -u X", "machinectl -M c1 shell root@c1 nuclei -u X",
                        "systemd-nspawn -D /r --bind /a:/b -u root --setenv A=1 nuclei -u X", "pkexec --user root nuclei -u X",
                        "sudo pkexec nuclei -u X", "perf record -F 99 -o f -- nuclei -u X", "coproc env A=1 nuclei -u X",
                        "oc rsh -c main pod nuclei -u X", "podman machine ssh podman-machine-default nuclei -u X",
                        "kubectl create job j --image=projectdiscovery/nuclei", "docker compose -f c.yml up -d --build nuclei",
                        "docker compose start nuclei", "docker compose restart zaproxy", "echo 'nuclei -u X' | docker run -i alpine sh",
                        "docker exec -i c sh <<< 'nuclei -u X'", "kubectl exec -i p -- sh <<< 'nuclei -u X'", "docker run -i alpine env sh <<< 'nuclei -u X'",
                        "docker run -i alpine sh <<EOF\nnuclei -u X\nEOF", "timeout 5 -- nuclei -u X", "taskset 1 -- k6 run x"):
            self.assertIn(verdict(command), ("deny", "ask"), command)
        for command in ("docker compose up st", "docker compose start zap"):
            self.assertEqual(verdict(command), "ask", command)                 # an ordinary word asks, as everywhere else

    def test_the_launchers_run_through_the_real_hook_too(self):
        for command in LAUNCHERS:
            got, _reason, seconds = run_hook_process(hook_event(command))
            self.assertEqual(got, "deny", command)
            self.assertLess(seconds, SECONDS_ALLOWED, command)

    def test_a_launcher_that_runs_nothing_stays_silent(self):
        for command in ("ctr images ls", "ctr images pull docker.io/library/nuclei:latest", "ctr run --help", "crictl ps", "crictl images", "lxc list",
                        "lxc launch ubuntu:24.04 nuclei", "lxc info c1", "incus list", "lxc-attach -n c1 -- ls /tmp", "lxc exec c1 -- ls /tmp",
                        "machinectl list", "machinectl shell root@c1", "machinectl status nuclei", "systemd-nspawn -D /r ls", "pkexec ls", "coproc echo hi",
                        "perf record -o f ls", "perf list", "oc rsh pod ls", "oc get pods", "podman machine list", "podman machine ssh podman-machine-default ls",
                        "kubectl create deployment web --image=nginx", "kubectl create secret generic x --from-literal=a=b", "docker compose up",
                        "docker compose up -d web", "docker compose -f c.yml up --build api", "docker compose logs nuclei", "docker compose ps",
                        "docker run -i alpine sh <<< 'echo hi'", "docker run -i alpine cat <<< 'nuclei -u X'", "echo 'echo hi' | docker run -i alpine sh",
                        "docker exec -i c sh -c 'cat' <<< 'echo hi'"):
            self.assertIsNone(verdict(command), command)

    def test_the_guard_still_runs_each_launcher_through_its_class_rule(self):
        import shlex
        import tools
        for command in LAUNCHERS[:-1]:
            if "<<<" in command:
                continue
            argv = shlex.split(command)
            self.assertEqual(tools.required_class(argv), "active-scan", argv)
            guarded = "python3 skills/qa-guard/scripts/qa_guard.py run --class active-scan --target %s -- %s" % (URL_X, command)
            self.assertIsNone(verdict(guarded), guarded)                      # through the guard the hook leaves it to the guard

    def test_launcher_tables_are_equal(self):
        import tools
        self.assertEqual(guard._WRAPPERS, tools._WRAPPERS)
        self.assertEqual(guard._LAUNCH_SUBCOMMANDS, tools._LAUNCH_SUBCOMMANDS)
        for name in ("pkexec", "coproc", "lxc-attach", "systemd-nspawn", "ctr", "crictl", "lxc", "incus", "machinectl", "perf"):
            self.assertIn(name, guard._WRAPPERS, name)
            self.assertEqual(guard._WRAPPERS[name], tools._WRAPPERS[name], name)
        self.assertEqual(sorted(guard._LAUNCH_SUBCOMMANDS), ["crictl", "ctr", "incus", "lxc", "machinectl"])
        for name, words in guard._LAUNCH_SUBCOMMANDS.items():              # a subcommand launcher skips at least its subcommand
            self.assertGreaterEqual(guard._WRAPPERS[name][1], 1, name)
            self.assertTrue(words, name)

    def test_tool_of_sees_through_each_launcher_like_the_hook(self):
        import shlex
        import tools
        for command in LAUNCHERS[:-1]:
            if command.startswith(("oc ", "podman machine", "kubectl", "docker")) or "<<<" in command:
                continue
            self.assertEqual(tools.tool_of(shlex.split(command)), "nuclei", command)
        for command in ("lxc list", "lxc launch ubuntu:24.04 nuclei", "ctr images pull nuclei", "machinectl list"):
            self.assertNotEqual(tools.tool_of(shlex.split(command)), "nuclei", command)


class CarryOverRootfs(unittest.TestCase):                                      # C4
    def test_two_rootfs_options_deny(self):
        for engine in ("podman run", "nerdctl run", "docker run", "podman create", "sudo podman run"):
            for command in ("nuclei -u " + URL_X, "sh -c 'nuclei -u %s'" % URL_X, "bash -c 'sqlmap -u %s'" % URL_X, "timeout 5 nuclei -u " + URL_X):
                for given in ("--rootfs /a --rootfs /b alpine", "--rootfs /a --rm --rootfs /b alpine", "--rootfs /a --rootfs /b --rootfs /c alpine",
                              "--rootfs /a --net host --rootfs /b alpine", "--rootfs /a --rootfs /b --privileged alpine"):
                    text = "%s %s %s" % (engine, given, command)
                    self.assertEqual(verdict(text), "deny", text)

    def test_every_occurrence_is_read_up_to_the_pass_cap(self):
        paths = ["/p%d" % n for n in range(guard._MAX_ROOTFS_PASSES)]
        text = "podman run " + " ".join("--rootfs " + path for path in paths) + " alpine sh -c 'nuclei -u %s'" % URL_X
        self.assertEqual(verdict(text), "deny", text)                           # the last occurrence of the cap is still read
        beyond = "podman run " + " ".join("--rootfs " + path for path in paths + ["/q", "/r", "/s"]) + " alpine sh -c 'nuclei -u %s'" % URL_X
        self.assertIn(verdict(beyond), ("deny", "ask"), beyond)                 # past the cap the look at every word still asks
        plain = "podman run " + " ".join("--rootfs " + path for path in paths + ["/q"]) + " alpine nuclei -u " + URL_X
        self.assertEqual(verdict(plain), "deny", plain)
        for text in ("podman run --rootfs /a --rootfs /b alpine echo hi", "podman run --rootfs /a --rootfs /b alpine ls -l"):
            self.assertIsNone(verdict(text), text)

    def test_exec_rootfs_is_an_unknown_option_and_asks(self):
        self.assertNotIn("--rootfs", guard._EXEC_FLAGS_KNOWN)
        self.assertIn("--rootfs", guard._DOCKER_FLAGS)                          # `run` and `create` still know it
        for engine in ("docker exec", "podman exec", "nerdctl exec", "docker container exec", "docker compose exec"):
            self.assertEqual(verdict("%s --rootfs /r c1 sh -c 'nuclei -u %s'" % (engine, URL_X)), "ask", engine)
            self.assertEqual(verdict("%s --rootfs /r c1 nuclei -u %s" % (engine, URL_X)), "deny", engine)
            self.assertEqual(verdict("%s --rootfs c1 nuclei -u %s" % (engine, URL_X)), "deny", engine)
            self.assertEqual(verdict("%s --rootfs /r c1 sqlmap -u %s" % (engine, URL_X)), "deny", engine)
            self.assertEqual(verdict("%s --rootfs /r c1 k6 run x.js" % engine), "ask", engine)       # an ordinary word asks
            self.assertEqual(verdict("%s --rootfs /r c1 echo st" % engine), "ask", engine)
            self.assertIsNone(verdict("%s --rootfs /r c1 echo hi" % engine), engine)
        self.assertIsNone(verdict("docker exec -it c1 echo hi"))
        self.assertEqual(verdict("docker exec -it c1 nuclei -u " + URL_X), "deny")


class CarryOverGluedOptions(unittest.TestCase):                                # C3
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proj = Path(os.path.realpath(tmp.name)) / "proj"
        (self.proj / ".deep-qa").mkdir(parents=True)
        (self.proj / "docs").mkdir()
        (self.proj / ".deep-qa/scope.yml").write_text("targets: []\n")
        os.symlink("../.deep-qa/scope.yml", self.proj / "docs/notes.md")
        os.symlink(".deep-qa/scope.yml", self.proj / "mylink")
        os.symlink("../.deep-qa", self.proj / "docs/x=y")                       # a folder whose name holds an `=`
        (self.proj / "plain.txt").write_text("x")

    def ask(self, command):
        return permission(event_for("Bash", self.proj, command=command))

    def test_glued_option_with_equals_before_the_slash(self):
        for command in ("curl -o=docs/notes.md http://t.example.test/x", "curl -ofoo=docs/notes.md http://t.example.test/x", "wget -O=docs/notes.md u",
                        "curl -odocs/x=y/scope.yml http://t.example.test/x", "curl -o=docs/x=y/scope.yml u", "tool -vo=docs/x=y/scope.yml u",
                        "curl -o=./docs/notes.md u", "curl -o=%s u" % (self.proj / "docs/notes.md")):
            self.assertEqual(self.ask(command), "ask", command)
        for command in ("curl -o=docs/other.md u", "curl -odocs/x=y/other.yml u", "cat -o=docs/notes.md", "tool -o=", "tool -x=a=b"):
            self.assertIsNone(self.ask(command), command)

    def test_slashless_multi_letter_glued_value_that_exists_in_cwd(self):
        for command in ("curl -outmylink http://t.example.test/x", "curl -outputmylink u", "curl -omylink u", "tool -verbosemylink u",
                        "tool -o=mylink u", "tool -xvfmylink u", "curl -" + "a" * 200 + "mylink u"):
            self.assertEqual(self.ask(command), "ask", command)
        for command in ("curl -outplain.txt u", "curl -outmissing u", "tool -xvf", "tool -Wall", "tool -n5 -lm", "tool -la", "cat -outmylink", "grep -nmylink x",
                        "curl -" + "a" * 300 + "mylinx u"):
            self.assertIsNone(self.ask(command), command)
        self.assertEqual(self.ask("curl -" + "a" * 300 + "mylink u"), "ask")          # any suffix counts, so a long option name does not hide the value

    def test_the_suffix_reading_is_bounded_in_work_and_time(self):
        import unittest.mock
        word = "-" + "a" * 4000
        start = time.monotonic()
        self.assertIsNone(self.ask("tool " + " ".join([word] * 40)))
        self.assertLess(time.monotonic() - start, 3.0)
        self.assertEqual(len(guard._glued_values(word, str(self.proj))), 0)
        calls = []
        with unittest.mock.patch.object(guard.os.path, "lexists", side_effect=lambda path: calls.append(path) or False):
            guard._glued_values("-" + "a" * 4000, str(self.proj))
        self.assertLessEqual(len(calls), guard._MAX_COMPONENT)
        # the clock is looked at on every glued word: `-oabcdef` names nothing that exists, so there is no target to resolve and the loop that resolves
        # targets never runs: only the check in the glued reading can raise (a deadline of 0 would make `decide` ask at its own check, before this code)
        scan = guard._scan("curl -oabcdef")
        event = {"cwd": str(self.proj)}
        self.assertFalse(guard._writes_guarded_state(scan, event))                  # no clock: nothing to ask
        guard._DEADLINE[0] = time.monotonic() - 1.0
        try:
            with self.assertRaises(guard._Deadline):
                guard._writes_guarded_state(scan, event)
            plain = guard._scan("curl -")                                            # a word with no glued reading never looks at the clock
            self.assertFalse(guard._writes_guarded_state(plain, event))
        finally:
            guard._DEADLINE[0] = 0.0
        for text in ("curl " + "-o" + "a" * 4090 + " u", "curl " + ("-o" + "a" * 250 + " ") * 500):
            got, _reason, seconds = run_hook_process(event_for("Bash", self.proj, command=text))
            self.assertLess(seconds, SECONDS_ALLOWED, text[:20])


class CarryOverNeverWeaker(unittest.TestCase):
    """What the differential against b6fd46c8 found: a launcher read since then must not take away an ask the old reading gave."""

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proj = Path(os.path.realpath(tmp.name)) / "proj"
        (self.proj / ".deep-qa").mkdir(parents=True)
        (self.proj / "docs").mkdir()
        (self.proj / ".deep-qa/scope.yml").write_text("targets: []\n")
        os.symlink("../.deep-qa/scope.yml", self.proj / "docs/notes.md")
        os.symlink(".deep-qa/scope.yml", self.proj / "mylink")

    def ask(self, command):
        return permission(event_for("Bash", self.proj, command=command))

    def test_a_guarded_link_after_a_launcher_still_asks(self):
        for command in ("pkexec docs/notes.md", "pkexec cat docs/notes.md", "coproc -o=mylink x", "coproc docs/notes.md 1", "systemd-nspawn -D /r docs/notes.md",
                        "lxc-attach -n c1 -- docs/notes.md", "ctr run img c1 docs/notes.md", "perf record -o f docs/notes.md", "timeout 5 -x docs/notes.md",
                        "pkexec cat .deep-qa/scope.yml", "coproc cat .deep-qa/scope.yml", "machinectl shell root@c1 docs/notes.md",
                        "lxc exec c1 -- sh -c 'cat x' docs/notes.md", "crictl exec c1 -outmylink"):
            self.assertEqual(self.ask(command), "ask", command)
        for command in ("pkexec ls", "coproc echo hi", "lxc list docs/other.md", "perf record -o f ls", "pkexec cat plain.txt"):
            self.assertIsNone(self.ask(command), command)

    def test_the_equals_form_of_rootfs_is_still_read_as_before(self):
        for engine in ("podman create", "podman run", "nerdctl run", "docker run"):
            self.assertEqual(verdict("%s --rootfs=/r x curl http://t.example.test/nuclei" % engine), "deny", engine)
            self.assertEqual(verdict("%s --rootfs=/r x nuclei -u %s" % (engine, URL_X)), "deny", engine)
        self.assertIsNone(verdict("podman run --rootfs=/r alpine echo hi"))


RANKS = {None: 0, "ask": 1, "deny": 2}


class CarryOverFixRound2(unittest.TestCase):
    """The review of task 2, rounds 1 and 2. Each launcher states a grammar: kind A (`timeout`, `taskset`, `chrt`, `flock`, `faketime`, `chroot`: options before
    the positional words, the first word after them is the program whatever it starts with, a bare `--` ends the options) is read exactly as b6fd46c8 read it;
    kind B (`perf`, `ctr`, `lxc`, `incus`, `crictl`, `machinectl` and the other launchers read since plan 4: options may follow the subcommand) reads a
    dash-leading word that looks like a program as one, and asks. One reading of each segment, so the stdin readers see what the program reading sees."""
    URL = "http://203.0.113.9"

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proj = Path(os.path.realpath(tmp.name)) / "proj"
        (self.proj / ".deep-qa").mkdir(parents=True)
        (self.proj / ".deep-qa/scope.yml").write_text("targets: []\n")
        os.symlink(".deep-qa/scope.yml", self.proj / "mylink")

    def real(self, command, cwd=None):
        got, _reason, seconds = run_hook_process(hook_event(command, cwd))
        self.assertNotEqual(got, "TIMEOUT", command[:60])
        self.assertLess(seconds, SECONDS_ALLOWED, command[:60])
        return got

    # decisions of b6fd46c8 for the probes of the reviews, measured with its own hook
    def test_the_reviewers_probes_are_not_weaker_than_b6fd46c8_through_the_real_hook(self):
        u = self.URL
        nest = "timeout 5 " + "-x/timeout 5 " * 9
        probes = (("echo 'nuclei -u %s' | timeout 5 -x/sh" % u, False, "ask"), ("timeout 5 -x/sh <<< 'nuclei -u %s'" % u, False, "deny"),
                  ("timeout 5 -x/bash <<EOF\nnuclei -u %s\nEOF" % u, False, "deny"), ("timeout 5 -x/sh <<< 'tee mylink'", True, "ask"),
                  ("timeout 5 -x/sh <<< 'echo y > mylink'", True, "ask"), (nest + "-y/sh -c 'nuclei -u %s'" % u, False, "deny"),
                  (nest + "-y/sh -c 'k6 run x'", False, "deny"), (nest + "-y/bash -c 'tee mylink'", True, "ask"), ("timeout 5 " + "-x/timeout 5 " * 12 + "-x/nuclei -u " + u, False, "deny"),
                  ("sudo " * 12 + "timeout 5 -x/nuclei -u " + u, False, "deny"), ("echo 'nuclei -u %s' | taskset 1 -k/bash" % u, False, "ask"),
                  ("timeout 5 -- mylink", True, "ask"), ("perf record -x/sh <<< 'nuclei -u %s'" % u, False, "deny"),
                  ("perf record -x/env nuclei -u " + u, False, "deny"), ("perf stat -x/nuclei -u " + u, False, "deny"))
        for command, in_project, base in probes:
            got = self.real(command, self.proj if in_project else None)
            self.assertGreaterEqual(RANKS[got], RANKS[base], (command[:80], got, base))

    def test_kind_a_reads_the_first_word_after_the_positional_words_as_the_program(self):
        import shlex
        import tools
        for shape in ("timeout 5 -x/nuclei -u {u}", "timeout 5 --x/nuclei -u {u}", "taskset 1 -k/nuclei -u {u}", "timeout 5 -/nuclei -u {u}", "chrt 1 -x/nuclei -u {u}",
                      "timeout 5 -x/sqlmap -u {u}", "faketime 2020-01-01 -x/nuclei -u {u}", "flock /tmp/l -x/nuclei -u {u}", "chroot /r -x/nuclei -u {u}",
                      "timeout 5 -x/env nuclei -u {u}", "timeout 5 -x/sh -c 'nuclei -u {u}'", "sudo timeout 5 -x/nuclei -u {u}", "timeout 5 -- nuclei -u {u}",
                      "taskset 1 -- nuclei -u {u}", "timeout 5 -x/timeout 5 -y/nuclei -u {u}", "timeout 5 -- -x/nuclei -u {u}"):
            command = shape.replace("{u}", self.URL)
            self.assertEqual(verdict(command), "deny", command)
            self.assertIn(tools.required_class(shlex.split(command)), ("active-scan", "exploit"), command)
        self.assertEqual(tools.tool_of(shlex.split("timeout 5 -x/nuclei -u x")), "nuclei")
        self.assertEqual(tools.tool_of(shlex.split("timeout 5 -x/sh -c x")), "sh")
        self.assertEqual(tools.tool_of(shlex.split("timeout 5 -- nuclei")), "nuclei")
        self.assertEqual(tools.tool_of(shlex.split("timeout 5 -x ls")), "-x")                     # as at b6fd46c8: the word after the positional words
        for command in ("timeout 5 -x ls", "timeout 5 -x/ls -l", "taskset 1 -k/ls", "timeout 5 -- ls", "chrt 1 -x/echo hi"):
            self.assertIsNone(verdict(command), command)

    def test_kind_b_reads_a_dash_word_that_looks_like_a_program_as_one(self):
        u = self.URL
        for command, want in (("lxc exec c1 -x/nuclei -u " + u, "deny"), ("lxc exec c1 -x/foo -- ls", "ask"), ("lxc exec c1 --cwd=/r -- ls", None),
                              ("ctr run img c1 -x/sh -c 'nuclei -u %s'" % u, "deny"), ("perf record -o f -x/nuclei -u " + u, "deny"), ("perf record -o f -x/foo ls", "ask"),
                              ("perf record -o/tmp/f ls", None), ("perf record -F 99 -o f -- ls", None), ("pkexec -x/nuclei -u " + u, "deny"),
                              ("systemd-nspawn -D /r -x/sh <<< 'nuclei -u %s'" % u, "deny"), ("crictl exec c1 -x/node -e x", "ask"), ("incus exec c1 -x/python3 -", "ask"),
                              ("machinectl shell root@c1 -x/bash -c 'nuclei -u %s'" % u, "deny"), ("perf -x/python3 a -x/nuclei nuclei -c", "deny")):
            self.assertEqual(verdict(command), want, command)

    def test_a_dash_leading_shell_fed_by_a_pipe_a_here_string_or_a_heredoc_is_read_as_at_b6fd46c8(self):
        u = self.URL
        for launcher in ("timeout 5", "taskset 1", "chrt 1", "flock /tmp/l", "faketime 2020-01-01", "chroot /r", "sudo timeout 5"):
            for shell in ("-x/sh", "-x/bash", "-/dash", "--x/zsh"):
                self.assertEqual(verdict("%s %s <<< 'nuclei -u %s'" % (launcher, shell, u)), "deny", (launcher, shell))
                self.assertEqual(verdict("%s %s <<EOF\nnuclei -u %s\nEOF" % (launcher, shell, u)), "deny", (launcher, shell))
                self.assertEqual(verdict("echo 'nuclei -u %s' | %s %s" % (u, launcher, shell)), "ask", (launcher, shell))
                self.assertEqual(verdict("%s %s -c 'nuclei -u %s'" % (launcher, shell, u)), "deny", (launcher, shell))
                self.assertIsNone(verdict("%s %s <<< 'echo hi'" % (launcher, shell)), (launcher, shell))
        for launcher in ("perf record", "lxc exec c1", "ctr run img c1", "crictl exec c1", "machinectl shell root@c1", "pkexec", "lxc-attach -n c1 --"):
            self.assertEqual(verdict("%s -x/sh <<< 'nuclei -u %s'" % (launcher, u)), "deny", launcher)
            self.assertEqual(verdict("%s -x/bash <<EOF\nnuclei -u %s\nEOF" % (launcher, u)), "deny", launcher)
            self.assertIn(verdict("echo 'nuclei -u %s' | %s -x/sh" % (u, launcher)), ("ask", "deny"), launcher)
            # a text that asked before the launcher was read still asks when a shell reads it (the old hook judged it as text that is not run)
            self.assertEqual(verdict("%s -x/sh <<EOF\nprintf 'nuclei -u x\\n'\nEOF" % launcher), "ask", launcher)
        self.assertEqual(verdict("docker run -i alpine sh <<EOF\nprintf 'nuclei -u x\\n'\nEOF"), "ask")
        self.assertEqual(verdict("coproc NAME -x/ksh <<EOF\nprintf 'nuclei -u x\\n'\nEOF"), "ask")
        self.assertIsNone(verdict("sh <<EOF\nprintf 'hello'\nEOF"))                                  # an ordinary shell heredoc is read as before

    def test_launcher_chains_of_depth_12_and_more_are_never_weaker(self):
        u = self.URL
        units = ("timeout 5", "taskset 1", "chrt 1", "flock /tmp/l", "faketime 2020-01-01", "chroot /r", "timeout 5 --")
        for depth in (12, 20, 40):
            for unit in units:
                chain = unit + " " + " ".join(["-y/" + unit.split()[0] + unit[len(unit.split()[0]):]] * depth)
                for payload in ("-x/nuclei -u " + u, "nuclei -u " + u):
                    self.assertIn(verdict(chain + " " + payload), ("deny", "ask"), (depth, unit, payload))        # past the unwrap cap the text asks, as at b6fd46c8
        for depth in (4, 8, 12):
            for unit in units:
                chain = unit + " " + " ".join(["-y/" + unit.split()[0] + unit[len(unit.split()[0]):]] * depth)
                self.assertEqual(verdict(chain + " nuclei -u " + u), "deny", (depth, unit))
        for depth in (9, 12, 20, 40):                                    # 40 levels are past the cap of 32: the text is unreadable and asks, as at b6fd46c8
            chain = "timeout 5 " + "-x/timeout 5 " * depth
            allowed = ("deny", "ask") if depth > 30 else ("deny",)
            self.assertIn(verdict(chain + "-y/sh -c 'nuclei -u %s'" % u), allowed, depth)
            if depth <= 30:
                self.assertEqual(verdict(chain + "-y/sh -c 'k6 run x'"), "deny", depth)
            else:
                self.assertEqual(verdict(chain + "-y/sh -c 'k6 run x'"), "ask", depth)            # past the cap a shell in the chain asks, whatever it is given (final fix wave C3; silent at b6fd46c8)
            self.assertIn(verdict(chain + "-x/nuclei -u " + u), allowed, depth)
            self.assertEqual(permission(event_for("Bash", self.proj, command=chain + "-y/bash -c 'tee mylink'")), "ask", depth)             # a shell behind the chain asks inside the cap (a link target) and past it (unread)

    TIMING_UNITS = ("sudo timeout 5 -x/ ", "env timeout 5 -x/ ", "nice timeout 5 -x/ ", "sudo taskset 1 -k/ ", "timeout 5 -x/timeout 5 -y/ ", "perf record -x/perf ",
                    "ctr run i c -x/ctr ", "coproc N ", "timeout 5 -- ", "lxc exec c1 -x/lxc ")

    @classmethod
    def timing_shapes(cls, limit):
        """The padded launchers of the review (each once with the project as the working directory, once without), then the three here-string shapes."""
        shapes = {}
        for unit in cls.TIMING_UNITS:
            shapes[unit] = (unit * (limit // len(unit)))[:limit - 12] + " nuclei -u x"
        shapes["timeout here-strings"] = ("timeout 5 -x/sh " + "<<< a " * (40000 * limit // 262135))[:limit]
        shapes["perf here-strings"] = ("perf record -x/sh " + "<<< a " * (40000 * limit // 262135))[:limit]
        shapes["pkexec heredoc"] = ("pkexec sh <<EOF\n" + "nuclei x\n" * (25000 * limit // 262135))[:limit]
        return shapes

    def test_the_timing_shapes_of_the_review_are_decided_in_time_at_small_sizes(self):   # the default run: the reader's own time, in this process, at 16 KiB against 32 KiB
        def run(command):
            for cwd in (None, self.proj):
                guard.decide(hook_event(command, cwd))
        assert_linear(self, self.timing_shapes, run, small=LINEAR_SMALL, bound=2 * SECONDS_ALLOWED, floor=LINEAR_FLOOR)

    def test_the_timing_shapes_get_a_decision_from_the_real_hook_in_time_at_a_small_size(self):   # the default run: one process per shape and working directory
        for name, command in self.timing_shapes(LINEAR_SMALL).items():
            for cwd in ((None, self.proj) if name in self.TIMING_UNITS else (None,)):
                got, _reason, seconds = run_hook_process(hook_event(command, cwd))
                self.assertNotEqual(got, "TIMEOUT", name)
                self.assertLess(seconds, SECONDS_ALLOWED, (name, seconds))

    @slow_only
    def test_the_timing_shapes_of_the_review_are_decided_in_time(self):                  # DEEP_QA_SLOW=1: the real limit
        limit = 262135
        for name, command in self.timing_shapes(limit).items():
            for cwd in ((None, self.proj) if name in self.TIMING_UNITS else (None,)):
                got, _reason, seconds = run_hook_process(hook_event(command, cwd))
                self.assertNotEqual(got, "TIMEOUT", name)
                self.assertLess(seconds, SECONDS_ALLOWED, (name, seconds))

    def test_no_launcher_reads_a_segment_twice(self):
        for name in ("_fork", "_with_alts", "_MAX_FORKS"):
            self.assertFalse(hasattr(guard, name), name)
        self.assertNotIn("alts", guard._Peel.__slots__)
        import tools
        self.assertFalse(hasattr(tools, "_MAX_FORKS"))

    def test_coproc_with_a_name_reads_its_command(self):
        for command in ("coproc NAME nuclei -u {u}", "coproc NAME { nuclei -u {u}; }", "coproc { nuclei -u {u}; }", "coproc MYPROC sqlmap -u {u}",
                        "coproc NAME env A=1 nuclei -u {u}", "coproc NAME sh -c 'nuclei -u {u}'", "coproc NAME coproc OTHER nuclei -u {u}", "coproc nuclei -u {u}",
                        "coproc env A=1 nuclei -u {u}"):
            self.assertEqual(verdict(command.replace("{u}", self.URL)), "deny", command)
        for command in ("coproc NAME { echo hi; }", "coproc NAME echo hi", "coproc { ls; }", "coproc"):
            self.assertIsNone(verdict(command), command)
        import tools
        self.assertEqual(tools.tool_of(["coproc", "NAME", "nuclei", "-u", "x"]), "nuclei")
        self.assertEqual(tools.tool_of(["coproc", "env", "nuclei"]), "nuclei")

    def test_no_table_lists_an_option_with_an_optional_argument_as_one_that_takes_a_value(self):
        # `systemd-nspawn --private-users nuclei` runs nuclei: the option's argument is given with `=`, so the next word is the command
        optional = {"systemd-nspawn": ("--private-users", "--volatile", "--register", "--keep-unit", "--notify-ready", "--no-new-privileges"),
                    "lxc-attach": ("-e", "--elevated-privileges", "--keep-env", "--clear-env"),
                    "pkexec": ("--keep-cwd", "--disable-internal-agent", "--version")}
        for name, options in optional.items():
            for option in options:
                self.assertNotIn(option, guard._WRAPPERS[name][0], (name, option))
        for command in ("systemd-nspawn --private-users nuclei -u {u}", "systemd-nspawn --private-users=pick nuclei -u {u}", "systemd-nspawn -D /r --volatile nuclei -u {u}",
                        "systemd-nspawn --ambient-capability CAP_X nuclei -u {u}", "systemd-nspawn -Z ctx -L ctx2 nuclei -u {u}",
                        "systemd-nspawn --selinux-context ctx --selinux-apifs-context ctx2 nuclei -u {u}", "lxc-attach -e -n c1 -- nuclei -u {u}",
                        "lxc-attach --elevated-privileges -n c1 -- nuclei -u {u}"):
            self.assertEqual(verdict(command.replace("{u}", self.URL)), "deny", command)
