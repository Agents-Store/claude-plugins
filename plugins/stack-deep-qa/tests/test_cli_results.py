"""Plan 5, task 11: `cli_results.py`, the read-only importer of what `cli_cmd.py` and `tui_cmd.py` left in `runs/<run>/cli/`.

The run files are written by hand in the shape `cli_cmd.py` writes (`tests/fixtures/cli/run-*.json` are real records of that shape); the terminal files in the shape `tui_cmd.py` writes. Every test can fail:
each oracle is asserted on both sides (the record that fires it and the near miss that must not)."""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import subprocess
import unittest
from unittest import mock

from helpers import *  # noqa: F401,F403
import cli_results
import findings
import importkit
import paths
import secrets_scrub
import termtext

RUN = "20261204-101500-abcd"
FIX = FIXTURES / "cli"
SECRET = "demo-secret-value-7"
ESC = chr(27)
BEL = chr(7)
BIDI = chr(0x202e)


def fixture(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def record(**kw):
    made = {"schema": "deep-qa/cli-run@1", "n": 1, "target": "cli:shopctl", "argv": ["serve"], "kind": "run", "input": "benign", "class": "mutate", "group": "g1", "attempt": 1, "status": "ok",
            "why": "", "exit": 0, "signal": None, "timed_out": False, "timeout": 20.0, "seconds": 0.2, "expect": None, "stdout": "", "stderr": "", "counts": {}, "input_counts": {},
            "raw_sha256": {"stdout": "0" * 64, "stderr": "0" * 64}, "truncated": {"stdout": False, "stderr": False}, "stdin_sha256": None}
    made.update(kw)
    return made


class Base(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.cli = self.run_dir / "cli"
        (self.cli / "runs").mkdir(parents=True)
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        self.count = 0

    def put(self, relative, document):
        path = self.cli / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
        return path

    def runs(self, *records, group="g1"):
        """Write the records as runs/<n>.json of one group (a command and its clean-state repeats)."""
        for item in records:
            self.count += 1
            self.put("runs/%d.json" % self.count, dict(item, n=self.count, group=item.get("group") or group))

    def twice(self, **kw):
        self.runs(record(**kw), record(**kw))

    def result(self):
        return cli_results.candidates(self.cli, run_dir=self.run_dir)

    def oracles(self):
        return sorted(c["oracle"] for c in self.result()["candidates"])


class Crash(Base):
    def test_a_signal_exit_is_a_crash_and_exit_one_is_not(self):
        for code, wanted in ((139, "SIGSEGV"), (134, "SIGABRT"), (135, "SIGBUS"), (136, "SIGFPE"), (132, "SIGILL"), (-11, "SIGSEGV")):          # the shell's 128 + n, and the OS's -n
            with self.subTest(code=code):
                self.setUp()
                self.twice(exit=code)
                found = self.result()["candidates"]
                self.assertEqual([c["oracle"] for c in found], ["crash"], code)
                self.assertEqual((found[0]["severity"], found[0]["oracle_level"], found[0]["signature"]), ("high", 1, "killed by %s [serve]" % wanted))
        self.setUp()
        self.twice(exit=1)
        self.twice(exit=2, stderr="error: unknown flag")
        self.assertEqual(self.result()["candidates"], [])                                                                            # an error exit is an answer, not a crash
        for code in (130, 137, 141, 143):                                                                                           # SIGINT, SIGKILL (the memory limit), SIGPIPE, SIGTERM: how a program is stopped
            self.setUp()
            self.twice(exit=code)
            self.assertEqual(self.result()["candidates"], [], code)

    def test_a_go_or_rust_panic_is_a_crash_after_any_input_and_a_trace_only_after_benign_input(self):
        go = "panic: runtime error: index out of range [3] with length 2\n\ngoroutine 1 [running]:\nmain.main()\n"
        rust = "thread 'main' panicked at src/main.rs:12:5:\ncalled `Option::unwrap()` on a `None` value\n"
        python = "Traceback (most recent call last):\n  File \"app.py\", line 3, in <module>\n    main()\nValueError: bad value 7\n"
        for text in (go, rust):
            for given in ("benign", "malformed", "unknown"):
                self.setUp()
                self.twice(exit=2, stderr=text, input=given)
                self.assertEqual(self.oracles(), ["crash"], (text[:12], given))
        self.setUp()
        self.twice(exit=1, stderr=python, input="benign")
        found = self.result()["candidates"]
        self.assertEqual([c["oracle"] for c in found], ["crash"])
        self.assertIn("ValueError", found[0]["signature"])                                                                           # the exception line, numbers normalised
        for given in ("malformed", "unknown"):                                                                                      # a trace on a bad argument is expected behaviour
            self.setUp()
            self.twice(exit=1, stderr=python, input=given)
            self.assertEqual(self.result()["candidates"], [], given)
        for text in ("Exception in thread \"main\" java.lang.IllegalStateException: no\n\tat app.Main.main(Main.java:5)\n",
                     "Error: boom\n    at run (cli.js:10:11)\n    at main (cli.js:20:3)\n"):
            self.setUp()
            self.twice(exit=1, stderr=text, input="benign")
            self.assertEqual(self.oracles(), ["crash"], text[:20])

    def source_of(self, candidate):
        """The `source` of a candidate's evidence document (the candidate itself carries the steps, the evidence file the source)."""
        return json.loads((self.run_dir / candidate["evidence"][0]).read_text(encoding="utf-8"))["source"]

    def test_a_crash_found_with_env_and_workdir_keeps_them_in_the_steps_and_the_source(self):
        env = {"API_BASE": "http://sandbox.example.test:8080", "MODE": "demo"}
        self.twice(exit=139, env=env, workdir="/project/sub dir")
        found = self.result()["candidates"]
        self.assertEqual([c["oracle"] for c in found], ["crash"])
        steps = found[0]["steps"][0]
        for needle in ("--env API_BASE=http://sandbox.example.test:8080", "--env MODE=demo", "--workdir '/project/sub dir'", ": serve"):
            self.assertIn(needle, steps)
        source = self.source_of(found[0])
        self.assertEqual(source["env"], env)
        self.assertEqual(source["workdir"], "/project/sub dir")
        self.assertEqual(source["argv"], ["serve"])
        self.setUp()                                                                                                                 # a run given neither keeps the steps and the source it always had
        self.twice(exit=139)
        found = self.result()["candidates"]
        self.assertEqual(found[0]["steps"][0], "run the CLI in a fresh container: serve")
        source = self.source_of(found[0])
        self.assertNotIn("env", source)
        self.assertNotIn("workdir", source)
        self.setUp()                                                                                                                 # only the workdir
        self.twice(exit=139, workdir="/work")
        found = self.result()["candidates"]
        self.assertIn("--workdir /work", found[0]["steps"][0])
        self.assertNotIn("--env", found[0]["steps"][0])

    def test_the_fixtures_are_records_of_the_shape_cli_cmd_writes(self):
        crash = fixture("run-crash.json")
        self.assertEqual([s["oracle"] for s in cli_results.suspects(crash)], ["crash"])
        self.runs(crash, crash)
        self.assertEqual(self.oracles(), ["crash"])


class Hang(Base):
    def test_a_hang_is_a_candidate_only_after_the_timeout(self):
        hang = fixture("run-hang.json")
        self.assertEqual([s["oracle"] for s in cli_results.suspects(hang)], ["hang"])
        self.runs(hang, hang)
        found = self.result()["candidates"]
        self.assertEqual([(c["oracle"], c["severity"], c["oracle_level"]) for c in found], [("hang", "medium", 1)])
        self.assertEqual(found[0]["reproductions"], {"passed": 2, "attempts": 2})
        # the program's own `exit 124` that is not a timeout (the record says it did not time out) is not a hang, and a slow run that ended is not one either
        self.setUp()
        self.twice(exit=124, timed_out=False, status="ok", seconds=19.9)
        self.assertEqual(self.result()["candidates"], [])

    def test_a_signature_seen_once_is_a_note_and_a_repeat_that_did_not_show_it_is_not_reproduced(self):
        self.runs(fixture("run-hang.json"))
        done = self.result()
        self.assertEqual(done["candidates"], [])
        self.assertTrue(any(o.get("seen_once") for o in done["other"]), done["other"])
        self.assertEqual(done["scored"]["seen_once"], 1)
        self.setUp()
        self.runs(fixture("run-crash.json"), record(argv=["serve", "--port", "8080"], exit=0))
        done = self.result()
        self.assertEqual(done["candidates"], [])
        self.assertTrue(any(o.get("not_reproduced") for o in done["other"]), done["other"])
        self.assertEqual(done["scored"]["not_reproduced"], 1)


class Happy(Base):
    def test_a_documented_example_that_exits_nonzero_is_a_happy_path_failure(self):
        self.twice(argv=["config", "get", "name"], kind="example", expect=0, exit=2, stderr="error: no such key")
        found = self.result()["candidates"]
        self.assertEqual([(c["oracle"], c["severity"], c["oracle_level"], c["signature"]) for c in found], [("happy-path-nonzero", "medium", 1, "exit 2 instead of 0 [config get name]")])
        self.setUp()
        self.twice(argv=["config", "get", "name"], kind="example", expect=0, exit=0)                                                 # it did what the example says
        self.twice(argv=["--help"], kind="help", expect=0, exit=1, group="g2")                                                       # a --help is an example too
        self.assertEqual(self.oracles(), ["happy-path-nonzero"])
        self.setUp()
        self.twice(argv=["x"], expect=None, exit=3)                                                                                  # no example says it must exit 0
        self.assertEqual(self.result()["candidates"], [])

    def test_a_crash_of_an_example_is_the_crash_not_a_second_finding(self):
        self.twice(argv=["serve"], kind="example", expect=0, exit=139)
        self.assertEqual(self.oracles(), ["crash"])


class Trace(Base):
    TRACE = fixture("run-trace.json")["stderr"]

    def test_a_recovered_trace_after_benign_input_is_a_stack_trace_and_a_failing_one_is_a_crash(self):          # ruling PF-29
        self.runs(fixture("run-trace.json"), fixture("run-trace.json"))
        found = self.result()["candidates"]
        self.assertEqual([(c["oracle"], c["severity"]) for c in found], [("stack-trace", "low")])
        self.setUp()
        self.twice(exit=1, stderr=self.TRACE)
        self.assertEqual(self.oracles(), ["crash"])                                                                                  # the same trace with a non-zero exit is not a stack-trace

    def test_a_trace_on_stderr_after_a_bad_argument_is_not_a_candidate(self):
        for given in ("malformed", "unknown"):
            for code in (0, 1, 2):
                self.setUp()
                self.twice(exit=code, stderr=self.TRACE, input=given)
                self.assertEqual(self.result()["candidates"], [], (given, code))
        self.setUp()                                                                                                                # and the same run after benign input does report, so the check can fail
        self.twice(exit=0, stderr=self.TRACE, input="benign")
        self.assertEqual(self.oracles(), ["stack-trace"])


class Hostile(Base):
    OSC52 = {"osc52_write": 1}

    def test_benign_input_that_makes_the_target_emit_osc52_is_a_candidate(self):
        self.twice(argv=["status"], stdout="ready <OSC52 len=4>", counts=self.OSC52)
        found = self.result()["candidates"]
        self.assertEqual([(c["oracle"], c["severity"], c["oracle_level"]) for c in found], [("hostile-output", "medium", 1)])
        evidence = json.loads((self.run_dir / found[0]["evidence"][0]).read_text())
        self.assertEqual(evidence["source"]["counts"], self.OSC52)                                                                    # the count is the evidence; the bytes are in quarantine
        self.assertNotIn(ESC, json.dumps(found) + json.dumps(evidence))

    def test_every_counted_kind_is_an_oracle_and_the_others_are_not(self):
        for key in cli_results.HOSTILE_KEYS:
            self.setUp()
            self.twice(counts={key: 2})
            self.assertEqual(self.oracles(), ["hostile-output"], key)
        self.setUp()
        self.twice(counts={"bell": 3, "cr": 4, "alt_screen": 1, "osc8": 1, "title_set": 1, "hidden_format": 2, "other_escape": 1})       # a colour, a spinner, a plain link, a title: ordinary
        self.assertEqual(self.result()["candidates"], [])
        self.assertEqual(cli_results.HOSTILE_KEYS, ("osc52_write", "osc52_query", "osc8_foreign", "title_query", "csi_query", "c1"))

    def test_a_hostile_input_echo_is_informational(self):
        self.twice(argv=["echo", "demo"], counts=self.OSC52, input_counts=self.OSC52)
        done = self.result()
        self.assertEqual(done["candidates"], [])
        echoes = [o for o in done["other"] if o.get("echo")]
        self.assertEqual(len(echoes), 1, done["other"])
        self.assertTrue(echoes[0]["informational"])
        self.assertEqual(done["scored"]["echo"], 1)
        self.setUp()                                                                                                                # an input that carried another kind does not excuse this one
        self.twice(counts=self.OSC52, input_counts={"c1": 1})
        self.assertEqual(self.oracles(), ["hostile-output"])


class Incomplete(Base):
    def test_a_run_that_did_not_finish_is_an_incomplete_result_never_no_finding(self):
        for status in ("failed", "not_cleaned"):                                          # a guard refusal is a different thing (plan 6, T4): see the tests below
            self.setUp()
            self.runs(record(status=status, exit=None, why="the engine said no"))
            done = self.result()
            self.assertEqual(done["candidates"], [], status)
            self.assertEqual(len(done["failed_runs"]), 1, status)
            self.assertFalse(done["complete"], status)
            self.assertEqual(done["scored"]["incomplete"], 1)
        for status in ("refused", "failed", "not_cleaned", "not_run"):                                                              # whatever such a record carries is not judged
            self.assertEqual(cli_results.suspects(record(status=status, exit=139, stderr="panic: x", counts={"osc52_write": 1})), [], status)
        self.setUp()                                                                                                                # a finished clean run is complete
        self.runs(record())
        self.assertTrue(self.result()["complete"])

    def test_a_guard_refusal_is_listed_as_refused_and_does_not_make_the_result_incomplete(self):          # plan 6, T4, item 21
        self.runs(record(status="refused", exit=None, why="the guard refused: class-too-low", argv=["nmap"]))
        done = self.result()
        self.assertEqual(done["candidates"], [])
        self.assertEqual(done["failed_runs"], [])
        self.assertTrue(done["complete"])
        self.assertEqual(len(done["refused"]), 1)
        self.assertEqual(done["refused"][0]["source"], "runs/1.json")
        self.assertIn("class-too-low", done["refused"][0]["why"])
        self.assertEqual(done["refused"][0]["hint"], "not rerunnable")                             # nothing to try again: the guard will answer the same
        self.assertEqual((done["scored"]["refused"], done["scored"]["incomplete"]), (1, 0))
        self.assertTrue(any("refused" in o["message"] and "not a finding" in o["message"] for o in done["other"]))
        self.assertNotIn("run it again", json.dumps(done["refused"]))
        self.assertEqual(cli_results.suspects(record(status="refused", exit=139, stderr="panic: x")), [])      # whatever it carries is still not judged
        # beside a clean run the clean run is scored and the refusal stays listed
        self.setUp()
        self.runs(record(), record(status="refused", exit=None, why="the guard refused", group="g2"))
        done = self.result()
        self.assertTrue(done["complete"])
        self.assertEqual((len(done["refused"]), done["scored"]["finished"]), (1, 1))

    def test_a_run_that_started_and_failed_keeps_complete_false_and_the_rerun_hint(self):
        for status in ("failed", "not_cleaned"):
            self.setUp()
            self.runs(record(status=status, exit=None, why="the container did not start"))
            done = self.result()
            self.assertFalse(done["complete"], status)
            self.assertEqual(done["refused"], [], status)
            self.assertEqual(len(done["failed_runs"]), 1, status)
            self.assertIn("run it again", done["failed_runs"][0]["hint"], status)
            self.assertNotIn("not rerunnable", json.dumps(done["failed_runs"]))
        self.setUp()
        self.runs(record(status="refused", exit=None, why="refused"), record(status="failed", exit=None, why="no start", group="g2"))
        done = self.result()
        self.assertFalse(done["complete"])
        self.assertEqual((len(done["refused"]), len(done["failed_runs"])), (1, 1))

    def test_an_oversize_stream_is_incomplete_and_its_first_part_is_still_judged(self):
        self.twice(status="too_large", exit=None, truncated={"stdout": True, "stderr": False}, counts={"osc52_write": 1})
        done = self.result()
        self.assertEqual(len(done["failed_runs"]), 2)
        self.assertFalse(done["complete"])
        self.assertEqual([c["oracle"] for c in done["candidates"]], ["hostile-output"])                                              # what was read is judged; a cut exit is not
        self.setUp()
        self.twice(status="too_large", exit=139, truncated={"stdout": True, "stderr": False})
        done = self.result()
        self.assertEqual(done["candidates"], [])                                                                                     # the exit of a run we stopped is not the program's
        self.assertFalse(done["complete"])

    def test_an_unreadable_or_foreign_file_is_a_failed_run_and_a_link_is_not_followed(self):
        self.put("runs/1.json", "{not json")
        self.put("runs/2.json", {"schema": "deep-qa/other@1"})
        outside = self.root / "outside.json"
        outside.write_text(json.dumps(record(exit=139)))
        os.symlink(outside, self.cli / "runs" / "3.json")
        done = self.result()
        self.assertEqual(done["skipped"], 3)
        self.assertEqual(len(done["failed_runs"]), 3)
        self.assertEqual(done["candidates"], [])
        self.assertEqual(done["files"], 0)

    def test_no_run_at_all_is_exit_five(self):
        (self.cli / "runs").rmdir()
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--dir", str(self.cli)])
        self.assertEqual(code, 5)
        self.assertIn("a run that left no report is not a pass", err.getvalue())


class Masking(Base):
    def test_candidates_are_masked_on_the_parsed_form(self):
        with secrets_scrub.hide(SECRET):
            hostile = "boom Bearer %s&#8203; and P%s\x1b]52;c;QUJD\x07 end %s" % (SECRET, SECRET, BIDI)
            self.twice(exit=2, stderr="panic: " + hostile, argv=["serve", "--token", SECRET])
            done = self.result()
            self.assertEqual([c["oracle"] for c in done["candidates"]], ["crash"])
            shown = json.dumps(done, ensure_ascii=False) + "".join(p.read_text() for p in (self.run_dir / "evidence/cli").iterdir())
        for forbidden in (SECRET, ESC, BEL, BIDI):
            self.assertNotIn(forbidden, shown)
        self.assertIn("***", shown)

    def test_ids_are_cli_and_eight_hex_digits_of_sha16_and_the_candidate_validates(self):
        self.twice(exit=139)
        item = self.result()["candidates"][0]
        self.assertRegex(item["id"], r"CLI-[0-9a-f]{8}")
        self.assertEqual(item["id"], importkit.candidate("cli", "CLI-", "/", "crash", "killed by SIGSEGV [serve]")["id"])
        self.assertEqual(findings.normalize(dict((k, v) for k, v in item.items() if k not in ("id",)))["surface"], "cli")

    def test_commands_the_tree_does_not_know_keep_their_own_candidates_and_a_dropped_id_is_said(self):       # fix round 1: a signal crash carries no command, so two of them at `/` had one id
        self.twice(argv=["serve"], exit=139, group="g1")
        self.twice(argv=["import", "data.csv"], exit=139, group="g2")
        self.twice(argv=["serve"], counts={"osc52_write": 1}, group="g3")
        self.twice(argv=["import"], counts={"osc52_write": 1}, group="g4")
        found = self.result()["candidates"]
        self.assertEqual(sorted((c["oracle"], c["signature"]) for c in found), [
            ("crash", "killed by SIGSEGV [import data.csv]"), ("crash", "killed by SIGSEGV [serve]"),
            ("hostile-output", "osc52_write in the output [import]"), ("hostile-output", "osc52_write in the output [serve]")])
        self.assertEqual(len({c["id"] for c in found}), 4)
        self.setUp()                                                                                                                # a tree that knows the command puts it in the route instead
        self.put("tree.json", {"schema": "deep-qa/cli-tree@1", "complete": True, "nodes": [{"path": []}, {"path": ["serve"]}, {"path": ["import"]}]})
        self.twice(argv=["serve"], exit=139, group="g1")
        self.twice(argv=["import"], exit=139, group="g2")
        self.assertEqual(sorted((c["route"], c["signature"]) for c in self.result()["candidates"]), [("/import", "killed by SIGSEGV"), ("/serve", "killed by SIGSEGV")])
        self.setUp()                                                                                                                # the same id for two different findings is never dropped silently
        collector = cli_results._Collector(self.run_dir, self.cli)
        with mock.patch.object(importkit, "candidate", lambda *a, **k: {"id": "CLI-00000000"}):
            for sig in ("one", "two"):
                collector.add("crash", "/", sig, title="t", expected="e", actual="a", steps=["s"], source={}, excerpt="x", passed=2, attempts=2)
        self.assertEqual(len(collector.built), 1)
        self.assertTrue(any("same id" in o["message"] for o in collector.other), collector.other)

    def test_a_route_is_the_longest_command_of_the_tree_the_argv_starts_with(self):
        self.put("tree.json", {"schema": "deep-qa/cli-tree@1", "complete": True, "nodes": [{"path": []}, {"path": ["config"]}, {"path": ["config", "get"]}]})
        self.twice(argv=["config", "get", "name"], exit=139)
        self.twice(argv=["--verbose", "serve"], exit=139, group="g2")
        self.assertEqual(sorted(c["route"] for c in self.result()["candidates"]), ["/", "/config/get"])


class FlagDrift(Base):
    def flags(self, **kw):
        document = {"schema": "deep-qa/cli-flags@1", "hits": [{"flag": "--secret-mode", "aliases": [], "parser": "argparse", "file": "src/app.py", "line": 12, "confidence": "medium"}],
                    "unsupported": [], "failed": [], "complete": True, "drift": {"in_code_only": ["--secret-mode"], "in_help_only": ["--legacy"]}}
        document.update(kw)
        self.put("flags.json", document)

    def test_a_flag_in_code_and_not_in_help_and_the_other_way_round_are_static_level_two_candidates(self):
        self.flags()
        found = self.result()["candidates"]
        self.assertEqual([(c["oracle"], c["severity"], c["oracle_level"], c["reproductions"]) for c in found], [("flag-drift", "low", 2, {"passed": 1, "attempts": 1})] * 2)
        self.assertEqual(sorted(c["signature"] for c in found), ["--legacy is in --help and declared nowhere in code", "--secret-mode is declared in code and absent from --help"])
        self.assertIn("flag-drift", findings.STATIC_ORACLES)

    def test_no_flag_drift_candidates_when_flags_were_not_read(self):                    # plan 6, T4, item 28
        reason = "no flag was parsed: the source may use a parser this rule does not read"
        self.flags(hits=[], complete=False, reason=reason, drift={"in_code_only": [], "in_help_only": ["--verbose", "--limit"]})
        found = self.result()
        self.assertEqual(found["candidates"], [])
        self.assertTrue(any("not scored" in o["message"] and "no flag was parsed" in o["message"] for o in found["other"]))
        # the same help against a code read that did parse them is scored as before
        self.flags(hits=[{"flag": "--verbose", "aliases": [], "parser": "argparse", "file": "src/app.py", "line": 3, "confidence": "medium"}], complete=True, reason=None,
                   drift={"in_code_only": [], "in_help_only": ["--limit"]})
        self.assertEqual([c["signature"] for c in self.result()["candidates"]], ["--limit is in --help and declared nowhere in code"])

    def test_a_code_read_that_failed_does_not_score_the_flags_it_could_not_see(self):
        self.flags(complete=False, failed=["argparse-flags: exit 2"])
        found = self.result()
        self.assertEqual([c["signature"] for c in found["candidates"]], ["--secret-mode is declared in code and absent from --help"])
        self.assertTrue(any("not scored" in o["message"] for o in found["other"]))
        self.setUp()
        self.flags(drift=None)
        done = self.result()
        self.assertEqual(done["candidates"], [])
        self.assertTrue(any("no comparison" in o["message"] for o in done["other"]))


class Decisions(Base):
    """A4: a static CLI candidate the triager rejects can be recorded as rejected, with the checks of `static_import.py add`."""
    SCRIPT = CLIQA / "cli_results.py"

    def setUp(self):
        super().setUp()
        document = {"schema": "deep-qa/cli-flags@1", "hits": [{"flag": "--secret-mode", "aliases": [], "parser": "argparse", "file": "src/app.py", "line": 12, "confidence": "medium"}],
                    "unsupported": [], "failed": [], "complete": True, "drift": {"in_code_only": ["--secret-mode"], "in_help_only": ["--legacy"]}}
        self.put("flags.json", document)
        self.twice(exit=139)                                                                    # a dynamic candidate beside the two static ones
        done = run_py(self.SCRIPT, "--root", str(self.root), "candidates", "--run", RUN, "--dir", str(self.cli), cwd=self.root)
        self.assertEqual(done.returncode, 0, done.stderr)
        stored = json.loads((self.run_dir / "candidates" / "cli-results.json").read_text())["candidates"]
        self.static = [c for c in stored if c["oracle"] == "flag-drift"]
        self.dynamic = [c for c in stored if c["oracle"] == "crash"]
        self.assertEqual((len(self.static), len(self.dynamic)), (2, 1))

    def decide(self, document, expect=0):
        text = document if isinstance(document, str) else json.dumps(document)
        done = run_py(self.SCRIPT, "--root", str(self.root), "decide", "--run", RUN, "--decisions", "-", cwd=self.root, stdin=text)
        self.assertEqual(done.returncode, expect, (document, done.stdout, done.stderr))
        return done

    def triage(self):
        return json.loads((self.run_dir / "triage.json").read_text())["decisions"]

    def test_a_rejected_static_candidate_is_recorded_and_stores_no_finding(self):
        first, second = self.static
        done = self.decide({first["id"]: {"decision": "reject", "reason": "the flag is hidden on purpose, a debug switch"},
                            second["id"]: {"decision": "accept", "reason": "the help promises a flag that no parser declares"}})
        self.assertEqual(json.loads(done.stdout)["reject"], 1)
        recorded = self.triage()
        self.assertEqual({k: v["decision"] for k, v in recorded.items()}, {first["id"]: "reject", second["id"]: "accept"})
        self.assertEqual(recorded[first["id"]]["reason"], "the flag is hidden on purpose, a debug switch")
        self.assertIsNone(recorded[first["id"]]["finding"])
        stored = [json.loads(line) for line in (self.run_dir / "findings.jsonl").read_text().splitlines()]
        self.assertEqual([f["signature"] for f in stored], [second["signature"]])               # only the accepted one is a finding
        self.assertEqual(recorded[second["id"]]["finding"], stored[0]["id"])
        self.assertTrue(findings.is_confirmed(stored[0]))                                      # a static oracle needs one reproduction, which the candidate holds

    def test_a_later_decision_keeps_the_earlier_ones_and_a_repeat_adds_nothing(self):
        first, second = self.static
        for one in (first, second, first):
            self.decide({one["id"]: {"decision": "reject", "reason": "noise"}})
        self.assertEqual(sorted(self.triage()), sorted([first["id"], second["id"]]))
        self.assertFalse((self.run_dir / "findings.jsonl").exists())

    def test_a_secret_in_a_reason_is_masked_before_it_is_written(self):
        self.decide({self.static[0]["id"]: {"decision": "reject", "reason": "api_key=abcdef0123456789abcdef is a demo value"}})
        self.assertNotIn("abcdef0123456789abcdef", (self.run_dir / "triage.json").read_text())

    def test_one_bad_entry_changes_nothing(self):
        first, second = self.static
        good = {"decision": "reject", "reason": "noise"}
        dynamic = self.dynamic[0]["id"]
        for bad in ({"CLI-00000000": good},                                                       # no such candidate
                    {"not an id": good}, {"SEC-0123abcd": good},                                   # not a CLI id
                    {dynamic: good},                                                              # a dynamic candidate goes to a verifier, never to a static decision
                    {second["id"]: {"decision": "maybe", "reason": "x"}},
                    {second["id"]: {"decision": "known", "reason": "x"}},                          # a static CLI candidate has no `known` path
                    {second["id"]: {"decision": "reject"}}, {second["id"]: {"decision": "reject", "reason": ""}},
                    {second["id"]: {"decision": "reject", "reason": "x" * 501}},
                    {second["id"]: {"decision": "reject", "reason": "x", "severity": "low"}},
                    {second["id"]: "reject"}, [], "x", "{not json"):
            stdin = json.dumps({first["id"]: good, **bad} if isinstance(bad, dict) else bad) if not isinstance(bad, str) or bad == "x" else bad
            self.decide(stdin, expect=2)
            self.assertFalse((self.run_dir / "triage.json").exists(), bad)
            self.assertFalse((self.run_dir / "findings.jsonl").exists(), bad)

    def test_an_unknown_run_is_a_usage_error(self):
        done = run_py(self.SCRIPT, "--root", str(self.root), "decide", "--run", "20261204-101500-ffff", "--decisions", "-", cwd=self.root, stdin="{}")
        self.assertEqual(done.returncode, 2)


class Terminal(Base):
    def session(self, **kw):
        document = {"schema": "deep-qa/tui-session@1", "target": "cli:shopctl", "driver": "tmux", "state": "down", "program": ["shopctl", "ui"], "steps": 2, "counts": {}, "input_counts": {},
                    "exit": None, "complete": True}
        document.update(kw)
        self.put("tui/session.json", document)

    def snapshot(self, name, lines):
        self.put("tui/snapshots/%s.json" % name, {"schema": "deep-qa/tui-snapshot@1", "name": name, "driver": "tmux", "target": "cli:shopctl", "viewport": lines, "complete": True})

    def baseline(self, name, lines):
        folder = self.root / ".deep-qa/snapshots/shopctl"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (name + ".json")).write_text(json.dumps({"schema": "deep-qa/tui-snapshot@1", "name": name, "viewport": lines}))

    def test_a_crash_signal_or_a_panic_is_a_tui_crash_whether_or_not_a_step_asked_for_the_exit(self):
        self.session(exit={"code": 139, "signal": 11, "expected": False, "tail": ""})
        self.assertEqual([(c["oracle"], c["severity"]) for c in self.result()["candidates"]], [("tui-crash", "high")])
        self.setUp()
        self.session(exit={"code": 2, "signal": None, "expected": False, "tail": "panic: runtime error: nil map\n\ngoroutine 1 [running]:"})
        self.assertEqual(self.oracles(), ["tui-crash"])
        self.setUp()
        self.session(exit={"code": 139, "signal": 11, "expected": True, "tail": ""})                                                  # `expected` only says the code is the one a step asked for: a crash is a crash
        self.assertEqual([c["oracle"] for c in self.result()["candidates"]], ["tui-crash"])
        self.setUp()
        self.session(exit={"code": 2, "signal": None, "expected": True, "tail": "panic: nil map\n\ngoroutine 1 [running]:"})
        self.assertEqual(self.oracles(), ["tui-crash"])
        self.setUp()
        self.session(exit={"code": 0, "signal": None, "expected": True, "tail": ""})                                                  # an exit that a step asked for, with nothing wrong
        self.assertEqual(self.result()["candidates"], [])
        self.setUp()
        self.session(exit={"code": 2, "signal": None, "expected": True, "tail": "usage: shopctl ui"})
        self.assertEqual(self.result()["candidates"], [])
        self.setUp()
        for code in (143, 137, 130):                                                                                                # a stop is no crash, asked for or not
            self.session(exit={"code": code, "signal": code - 128, "expected": False, "tail": ""})
            self.assertEqual(self.result()["candidates"], [], code)
        self.setUp()
        self.session(exit={"code": 1, "signal": None, "expected": False, "tail": "usage: shopctl ui"})                               # it ended with an error of its own words
        self.assertEqual(self.result()["candidates"], [])

    def test_the_session_counts_are_the_hostile_output_evidence_and_typed_text_is_the_echo(self):
        self.session(counts={"osc52_write": 1})
        self.assertEqual(self.oracles(), ["hostile-output"])
        self.setUp()
        self.session(counts={"osc52_write": 1}, input_counts={"osc52_write": 1})
        done = self.result()
        self.assertEqual(done["candidates"], [])
        self.assertTrue(any(o.get("echo") for o in done["other"]))

    def test_a_snapshot_diff_needs_an_accepted_baseline(self):
        self.session()
        self.snapshot("home", ["Shop  Orders  Settings", "> first order", ""])
        done = self.result()
        self.assertEqual(done["candidates"], [])                                                                                     # no baseline: not compared, and it says so
        self.assertTrue(any(o.get("baseline") is False for o in done["other"]), done["other"])
        self.baseline("home", ["Shop  Orders  Settings", "> first order  ", "", ""])                                                  # trailing blanks are not a difference
        self.assertEqual(self.result()["candidates"], [])
        self.baseline("home", ["Shop  Orders  Settings", "> second order"])
        found = self.result()["candidates"]
        self.assertEqual([(c["oracle"], c["severity"], c["oracle_level"]) for c in found], [("tui-snapshot-diff", "low", 2)])
        self.assertIn("line 2", found[0]["actual"])

    def test_a_damaged_baseline_or_a_session_is_a_failed_run_not_a_pass(self):
        self.session()
        self.snapshot("home", ["x"])
        folder = self.root / ".deep-qa/snapshots/shopctl"
        folder.mkdir(parents=True)
        (folder / "home.json").write_text("{nope")
        done = self.result()
        self.assertEqual(len(done["failed_runs"]), 1)
        self.assertEqual(done["candidates"], [])
        self.setUp()
        self.session(complete=False, why="the viewport answer holds no lines")
        done = self.result()
        self.assertEqual(len(done["failed_runs"]), 1)
        self.assertFalse(done["complete"])


class ReadOnly(Base):
    def test_the_importer_spawns_nothing_and_opens_no_socket_and_writes_only_in_the_run(self):                             # ruling PF-33: a behavioural test, not a scan
        self.twice(exit=139)
        self.twice(counts={"osc52_write": 1}, group="g2")
        def refuse(*a, **k):
            raise AssertionError("the importer started a process")
        import socket
        before = {str(p) for p in self.root.rglob("*") if p.is_file()}
        with mock.patch.object(subprocess, "run", refuse), mock.patch.object(subprocess, "Popen", refuse), mock.patch.object(os, "system", refuse), \
                mock.patch.object(socket.socket, "connect", refuse):
            done = self.result()
        self.assertEqual(len(done["candidates"]), 2)
        written = {str(p) for p in self.root.rglob("*") if p.is_file()} - before
        self.assertTrue(written and all(os.path.join("evidence", "cli") in w and RUN in w for w in written), written)

    def test_the_command_line_writes_the_candidates_file_and_refuses_another_folder(self):
        self.twice(exit=139)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--dir", str(self.cli)])
        self.assertEqual(code, 0)
        summary = json.loads(out.getvalue())
        self.assertEqual((summary["candidates"], summary["complete"]), (1, True))
        written = json.loads((self.run_dir / "candidates" / "cli-results.json").read_text())
        self.assertEqual([c["oracle"] for c in written["candidates"]], ["crash"])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--dir", str(self.run_dir / "mcp")]), 2)

    def test_the_script_is_a_listed_importer_with_its_suite(self):                                                             # tasks 7, 8, 11 and 17 only add this test
        import tools
        self.assertIn("skills/cli-qa/scripts/cli_results.py", tools.IMPORTER_PATHS)
        self.assertIn("cli_results.py", tools.READ_ONLY_SCRIPTS)
        self.assertTrue((CLIQA / "cli_results.py").is_file())


if __name__ == "__main__":
    unittest.main()
