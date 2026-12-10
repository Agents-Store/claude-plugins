"""Plan 3 final fix wave, hook side: A1 (the hook's own time), A3 (docker option tables), A4 (launchers), A5 (links), A6 (run folders).

Every test goes through the real hook (`guard.decide`, or the hook as a subprocess where timing matters).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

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
