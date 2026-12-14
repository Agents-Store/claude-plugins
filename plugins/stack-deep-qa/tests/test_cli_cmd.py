"""Plan 5, task 11: `cli_cmd.py`, the runs of the CLI under test.

No test starts Docker or a target: the `RUNNER` seam answers what the guard command would have run (the recorded argument lists are read), with the bytes the fixtures hold. The command of every run is
built by the real `target_run.argv`, read by the real guard reader (`tools.required_class`) and judged by the real gate (`qa_guard._gate`), never by a fake judge."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import unittest
from unittest import mock

from helpers import *  # noqa: F401,F403
import cli_cmd
import cli_discover
import cli_results
import cmdkit
import provision
import qa_guard
import secrets_scrub
import target_run
import tools
from test_cli_discover import Fake, scope_text
from test_target_run import fixture_lock

RUN = "20261204-101500-abcd"
FIX = FIXTURES / "cli"
ESC = chr(27)
BEL = chr(7)


class Seam(Fake):
    """The runner seam: `answer(words, call_number)` says what the target did; the real guard gate sits in front when `judge` is set. The bytes of an answer are what the target wrote."""

    def __init__(self, judge=None):
        super().__init__()
        self.judge = judge
        self.answer = lambda words, n: (0, b"", b"")
        self.rm_code = 0
        self.runs = []
        self.events = []
        self.ps = ""

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        if argv[:3] == ["docker", "rm", "-f"]:
            self.rm.append(argv[3])
            self.events.append("rm")
            return (self.rm_code, "", "" if self.rm_code == 0 else "error")
        if "--" in argv and "qa_guard.py" in " ".join(argv[:3]):
            inner = argv[argv.index("--") + 1:]
            if self.judge is not None:
                refusal = qa_guard._gate(self.judge, inner, "cli:shopctl", argv[argv.index("--class") + 1])[0]
                if refusal is not None:
                    self.calls.append({"argv": argv, "kw": kw, "words": None, "inner": inner})
                    return 125, b"", json.dumps(refusal).encode() + b"\n"
            index = next(i for i, a in enumerate(inner) if a.startswith("--entrypoint="))
            words = tuple(inner[index + 2:])
            self.calls.append({"argv": argv, "kw": kw, "words": words, "inner": inner, "cls": argv[argv.index("--class") + 1]})
            self.runs.append(words)
            self.events.append("run")
            return self.answer(words, len(self.runs))
        if argv[:2] == ["docker", "ps"]:
            self.calls.append({"argv": argv, "kw": kw, "words": None})
            return 0, self.ps, ""
        return super().__call__(argv, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.lock = fixture_lock()
        self.root = make_project(self, {".deep-qa/scope.yml": scope_text(), "dist/shopctl": "#!/bin/sh\n", "src/app.py": "print(1)\n", "in.txt": "line one\n"})
        os.chmod(self.root / "dist/shopctl", 0o755)
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "cli").mkdir(parents=True)
        confirm_scope(self.root, RUN)
        self.seam = Seam()
        self.notes = []
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(cli_discover, "RUNNER", self.seam).start()
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: self.notes.append((surface, dict(detail)))).start()
        mock.patch.object(provision.os, "fchown", lambda fd, uid, gid: None).start()
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        self.out, self.err = io.StringIO(), io.StringIO()

    def main(self, *args):
        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return cli_cmd.main(["--root", str(self.root), *args])

    def records(self):
        folder = self.run_dir / "cli/runs"
        return [json.loads(p.read_text()) for p in sorted(folder.iterdir(), key=lambda p: int(p.stem))] if folder.is_dir() else []

    def candidates(self):
        return cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)


class Streams(Base):
    def test_streams_are_sanitized_and_bounded_before_they_are_stored(self):
        raw = (FIX / "run-osc52.bin").read_bytes()
        self.assertIn(bytes([0x1b]), raw)                                                                                   # the fixture really holds the escape
        self.seam.answer = lambda words, n: (0, raw, b"warn: \x9b31m red \x9d52;c;QUJD\x07 end\n")
        self.assertEqual(self.main("run", "--run", RUN, "--target", "cli:shopctl", "--input", "benign", "--repeat", "1", "--", "status"), 0, self.err.getvalue())
        record = self.records()[0]
        shown = json.dumps(record, ensure_ascii=False)
        for forbidden in (ESC, BEL, "\x9b", "\x9d"):
            self.assertNotIn(forbidden, shown)
        self.assertIn("<OSC52 len=", record["stdout"])
        self.assertIn("ready", record["stdout"])
        self.assertEqual(record["counts"]["osc52_write"], 2)                                                                 # one in each stream: ESC ] 52 on stdout, the C1 form on stderr
        self.assertGreaterEqual(record["counts"].get("c1", 0), 2)                                                           # the raw C1 bytes of stderr are read as the controls they are, not as U+FFFD
        self.assertEqual(record["raw_sha256"]["stdout"], hashlib.sha256(raw).hexdigest())
        raw_file = self.run_dir / "cli/quarantine/run-1.raw"
        self.assertEqual(stat.S_IMODE(raw_file.stat().st_mode), 0o600)                                                      # the raw bytes are only here, never printed
        self.assertIn(raw, raw_file.read_bytes())
        self.assertNotIn(raw_file.name, self.out.getvalue())

    def test_two_invocations_keep_two_quarantine_files_named_by_the_record_number(self):        # fix round 1: `ctx.calls` restarts at 1 in every process and the second run overwrote the first
        for word in ("first", "second", "third"):
            self.seam.answer = lambda words, n, word=word: (0, ("output of the %s run\n" % word).encode(), b"")
            self.assertEqual(self.main("run", "--run", RUN, "--repeat", "1", "--", word), 0, self.err.getvalue())
        folder = self.run_dir / "cli/quarantine"
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["run-1.raw", "run-2.raw", "run-3.raw"])
        for number, word in ((1, "first"), (2, "second"), (3, "third")):
            self.assertIn(("output of the %s run" % word).encode(), (folder / ("run-%d.raw" % number)).read_bytes())
            self.assertEqual(self.records()[number - 1]["n"], number)
            self.assertEqual(stat.S_IMODE((folder / ("run-%d.raw" % number)).stat().st_mode), 0o600)

    def test_a_stream_longer_than_64_kib_is_cut_and_the_run_is_incomplete_not_clean(self):
        big = b"x" * (cli_cmd.OUT_LIMIT + 1)                                                                                 # the runner reads limit + 1 bytes and stops there
        self.seam.answer = lambda words, n: (143, big, b"")
        self.assertEqual(self.main("run", "--run", RUN, "--input", "benign", "--", "dump"), 0, self.err.getvalue())
        record = self.records()[0]
        self.assertEqual(record["status"], "too_large")
        self.assertLessEqual(len(record["stdout"]), cli_cmd.OUT_LIMIT)
        self.assertEqual(record["truncated"], {"stdout": True, "stderr": False})
        self.assertIsNone(record["exit"])                                                                                    # the exit of a run we stopped is not the program's
        done = self.candidates()
        self.assertEqual(len(done["failed_runs"]), 1)
        self.assertFalse(done["complete"])

    def test_the_default_runner_returns_the_raw_bytes_and_feeds_stdin_and_stops_a_talker(self):
        code, out, err = cli_discover.bounded_runner(["cat"], stdin=b"hello\x9b", limit=64, binary=True, timeout=10)
        self.assertEqual((code, out, err), (0, b"hello\x9b", b""))                                                           # a raw 0x9B survives to `termtext`
        code, out, err = cli_discover.bounded_runner(["cat"], stdin=b"y" * 100000, limit=64, binary=True, timeout=10)
        self.assertEqual(len(out), 65)                                                                                       # limit + 1: the caller reads that as too large
        code, out, err = cli_discover.bounded_runner(["true"], timeout=10)
        self.assertEqual((code, out, err), (0, "", ""))                                                                      # the old text form is unchanged


class Pipeline(Base):
    def run_osc52(self, *args, **answer):
        raw = (FIX / "run-osc52.bin").read_bytes()
        self.seam.answer = lambda words, n: (0, raw, b"")
        return self.main("run", "--run", RUN, *args)

    def test_benign_input_that_makes_the_target_emit_osc52_is_a_candidate_after_a_clean_state_repeat(self):
        self.assertEqual(self.run_osc52("--input", "benign", "--", "status"), 0, self.err.getvalue())
        self.assertEqual(len(self.records()), 2)                                                                             # suspicious: run again, in a fresh container, as the plan-4 rule says
        between = "".join("r" if e == "run" else "x" for e in self.seam.events)
        self.assertNotIn("rr", between)                                                                                      # each run's container was removed (and confirmed) before the next run started
        self.assertEqual(set(self.seam.rm), {"qa-%s-cli" % RUN})
        done = self.candidates()
        self.assertEqual([(c["oracle"], c["reproductions"]) for c in done["candidates"]], [("hostile-output", {"passed": 2, "attempts": 2})])
        evidence = json.loads((self.run_dir / done["candidates"][0]["evidence"][0]).read_text())
        self.assertEqual(evidence["source"]["counts"], {"osc52_write": 1})

    def test_a_clean_run_runs_once_and_a_repeat_count_of_one_is_honoured(self):
        self.seam.answer = lambda words, n: (0, b"ok\n", b"")
        self.assertEqual(self.main("run", "--run", RUN, "--", "status"), 0)
        self.assertEqual(len(self.records()), 1)
        raw = (FIX / "run-osc52.bin").read_bytes()
        self.seam.answer = lambda words, n: (0, raw, b"")
        self.assertEqual(self.main("run", "--run", RUN, "--repeat", "1", "--", "report"), 0)
        self.assertEqual(len(self.records()), 2)
        done = self.candidates()
        self.assertEqual(done["candidates"], [])                                                                             # seen once: a note, not a candidate
        self.assertTrue(any(o.get("seen_once") for o in done["other"]))

    def test_a_flaky_crash_is_not_reproduced(self):
        self.seam.answer = lambda words, n: (139, b"", b"Segmentation fault\n") if n == 1 else (0, b"ok\n", b"")
        self.assertEqual(self.main("run", "--run", RUN, "--", "serve"), 0)
        done = self.candidates()
        self.assertEqual(done["candidates"], [])
        self.assertTrue(any(o.get("not_reproduced") for o in done["other"]))

    def test_a_hostile_input_echo_is_informational_end_to_end(self):
        hostile = ESC + "]52;c;ZGVtbw==" + BEL                                                                                # joined here: the echo is the argument itself, made at run time
        self.seam.answer = lambda words, n: (0, ("you said " + words[-1] + "\n").encode(), b"")
        self.assertEqual(self.main("run", "--run", RUN, "--repeat", "1", "--", "echo", hostile), 0, self.err.getvalue())
        record = self.records()[0]
        self.assertEqual((record["counts"].get("osc52_write"), record["input_counts"].get("osc52_write")), (1, 1))
        done = self.candidates()
        self.assertEqual(done["candidates"], [])
        self.assertTrue(any(o.get("echo") for o in done["other"]))

    def test_a_crash_a_hang_and_a_failing_example_are_all_found_with_the_right_exit_and_signal(self):
        self.seam.answer = lambda words, n: {("serve",): (139, b"", b"Segmentation fault\n"), ("watch",): (124, b"", b""), ("get",): (2, b"", b"error: no key\n")}[words]
        self.main("run", "--run", RUN, "--", "serve")
        self.main("run", "--run", RUN, "--timeout", "5", "--", "watch")
        self.main("run", "--run", RUN, "--expect-exit", "0", "--", "get")
        found = sorted(c["oracle"] for c in self.candidates()["candidates"])
        self.assertEqual(found, ["crash", "hang", "happy-path-nonzero"])
        crash = next(r for r in self.records() if r["argv"] == ["serve"])
        self.assertEqual((crash["exit"], crash["signal"]), (139, 11))
        hang = next(r for r in self.records() if r["argv"] == ["watch"])
        self.assertEqual((hang["status"], hang["exit"], hang["timed_out"]), ("timeout", 124, True))


class Gate(Base):
    def judge(self):
        return qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)

    def test_run_argv_passes_the_real_gate_at_the_right_class(self):                                                          # mutate for a run, observe for --help
        self.seam.judge = self.judge()
        self.seam.answer = lambda words, n: (0, b"ok\n", b"")
        for words, wanted in ((["serve", "--port", "80"], "mutate"), (["--help"], "observe"), (["config", "get", "--help"], "observe"), (["--version"], "observe"),
                              (["serve", "-h"], "mutate"), (["--help", "x"], "mutate"), ([], "mutate")):
            self.assertEqual(cli_cmd.run_class(words), wanted, words)
            self.seam.calls.clear()
            self.assertEqual(self.main("run", "--run", RUN, "--repeat", "1", "--", *words), 0, (words, self.err.getvalue()))
            call = self.seam.calls[-1]
            self.assertEqual(call["cls"], wanted, words)
            self.assertIn(tools.required_class(call["inner"]), (None, "observe", "mutate"), words)                              # the real reader is satisfied by the declared class
            self.assertEqual(self.records()[-1]["status"], "ok", words)                                                      # and the real gate let it through
        self.assertEqual(self.records()[-1]["class"], "mutate")

    def test_a_program_named_after_a_scanner_is_refused_by_the_gate_and_is_an_incomplete_result(self):
        self.seam.judge = self.judge()
        self.assertEqual(self.main("run", "--run", RUN, "--", "nmap", "x"), 4, self.err.getvalue())
        record = self.records()[0]
        self.assertEqual(record["status"], "refused")
        self.assertIn("class-too-low", record["why"])
        self.assertIsNone(record["exit"])
        self.assertEqual(self.candidates()["failed_runs"][0]["source"], "runs/1.json")

    def test_the_command_is_the_hardened_runner_command(self):
        self.seam.answer = lambda words, n: (0, b"ok\n", b"")
        self.main("run", "--run", RUN, "--", "serve")
        inner = self.seam.calls[0]["inner"]
        for flag in ("--rm", "--read-only", "ALL", "no-new-privileges", "none"):
            self.assertIn(flag, inner)
        self.assertEqual(inner[inner.index("--network") + 1], "none")
        self.assertNotIn("-i", inner)                                                                                        # no standard input: no -i
        self.assertEqual(sum(1 for i, a in enumerate(inner) if a == "-v" and inner[i + 1].endswith(":rw")), 1)               # the scratch folder is the one writable mount
        self.assertIn("%s:/scratch:rw" % (self.run_dir / "cli/scratch"), inner)
        self.assertIn("--user", inner)
        self.assertNotEqual(inner[inner.index("--user") + 1].split(":")[0], "0")

    def test_dry_run_changes_nothing_on_disk_and_prints_the_guard_commands(self):
        self.assertEqual(self.main("run", "--run", RUN, "--dry-run", "--", "serve", "--port", "80"), 0, self.err.getvalue())
        printed = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertEqual(len(printed), 1)
        self.assertEqual(printed[0][printed[0].index("--class") + 1], "mutate")
        self.assertEqual(self.seam.calls, [])
        self.assertFalse((self.run_dir / "cli/runs").exists())
        self.assertFalse((self.run_dir / "cli/scratch").exists())
        self.assertFalse((self.run_dir / "targets").exists())                                                                # no copy of the binary either
        self.assertEqual(self.notes, [])


class Stdin(Base):
    def test_stdin_is_a_project_file_handed_to_the_program_with_dash_i_and_counted_as_input(self):
        self.seam.answer = lambda words, n: (0, b"ok\n", b"")
        self.assertEqual(self.main("run", "--run", RUN, "--stdin", "in.txt", "--", "import"), 0, self.err.getvalue())
        self.assertEqual(self.seam.calls[0]["kw"]["stdin"], b"line one\n")
        self.assertIn("-i", self.seam.calls[0]["inner"])
        self.assertEqual(self.records()[0]["stdin_sha256"], cli_results.importkit.sha16(b"line one\n".hex()))

    def test_a_stdin_outside_the_project_or_too_large_is_a_usage_error(self):
        (self.root / "big.txt").write_bytes(b"x" * (cli_cmd.MAX_STDIN + 1))
        self.assertEqual(self.main("run", "--run", RUN, "--stdin", "big.txt", "--", "x"), 2)
        self.assertEqual(self.main("run", "--run", RUN, "--stdin", "../outside", "--", "x"), 2)

    def test_stdin_is_opened_once_without_following_a_link_and_never_comes_from_the_state_folder(self):                 # fix round 1
        (self.root / "ok.txt").write_bytes(b"x" * cli_cmd.MAX_STDIN)
        self.assertEqual(len(cli_cmd.read_stdin(self.root, "ok.txt")), cli_cmd.MAX_STDIN)                                   # exactly the limit is allowed
        self.assertEqual(cli_cmd.read_stdin(self.root, "./sub/../in.txt"), b"line one\n")
        (self.root / "outside").write_text("host")
        (self.root / "sub").mkdir()
        os.symlink(self.root / "in.txt", self.root / "sub/link.txt")                                                         # a link to a file of the project: still a link
        os.symlink("/", self.root / "sub/rootlink")
        os.mkfifo(self.root / "pipe")
        (self.root / "dir").mkdir()
        for value in ("sub/link.txt", "sub/rootlink/" + "et" + "c/hostname", "pipe", "dir", ".deep-qa/scope.yml", "sub/../.deep-qa/scope.yml", ".deep-qa/runs/%s/ledger.jsonl" % RUN, "./.deep-qa/x",
                      "../outside-of-the-project", os.sep + "et" + "c/hostname", "missing.txt", ".deep-qa"):
            with self.assertRaises(cmdkit.Stop, msg=value) as raised:
                cli_cmd.read_stdin(self.root, value)
            self.assertEqual(raised.exception.code, 2, value)
        self.assertEqual(self.main("run", "--run", RUN, "--stdin", ".deep-qa/scope.yml", "--", "x"), 2)
        self.assertEqual(self.seam.runs, [])
        # a file that is longer than it was when it was looked at is read for one byte over the limit and no more
        (self.root / "grown.txt").write_bytes(b"y" * (3 * cli_cmd.MAX_STDIN))
        asked = []
        real = os.read
        with mock.patch.object(os, "read", lambda fd, n: (asked.append(n), real(fd, n))[1]):
            with self.assertRaises(cmdkit.Stop):
                cli_cmd.read_stdin(self.root, "grown.txt")
        self.assertLessEqual(max(asked), cli_cmd.MAX_STDIN + 1)
        self.assertLessEqual(sum(asked), cli_cmd.MAX_STDIN + 1)


class Incomplete(Base):
    def test_the_guard_and_the_engine_codes_are_incomplete_results_and_exit_123_is_not_the_programs_answer(self):
        for code, status in ((125, "refused"), (126, "failed"), (127, "failed"), (123, "failed")):
            self.seam.answer = lambda words, n, code=code: (code, b"", b'{"reason": "out-of-scope"}\n' if code == 125 else b"")
            self.assertEqual(self.main("run", "--run", RUN, "--", "serve"), 4, code)
            self.assertEqual(self.records()[-1]["status"], status, code)
            self.assertIsNone(self.records()[-1]["exit"])
        self.assertEqual(self.records()[0]["why"], "the guard refused it (out-of-scope)")

    def test_a_container_that_is_not_confirmed_gone_makes_the_run_not_cleaned_and_blocks_the_next(self):
        self.seam.answer = lambda words, n: (0, b"secret-looking output\n", b"")
        self.seam.rm_code = 1
        self.assertEqual(self.main("run", "--run", RUN, "--", "serve"), 4)
        first = self.records()[0]
        self.assertEqual(first["status"], "not_cleaned")
        self.assertEqual((first["stdout"], first["counts"]), ("", {}))                                                       # nothing it said is trusted
        before = len(self.seam.runs)
        self.assertEqual(self.main("run", "--run", RUN, "--", "serve"), 4)
        self.assertEqual(len(self.seam.runs), before)                                                                        # the next call did not start: the earlier container is not gone
        self.assertEqual(self.records()[-1]["status"], "not_cleaned")
        self.seam.rm_code = 0
        self.assertEqual(self.main("run", "--run", RUN, "--", "serve"), 0)

    def test_the_scratch_folder_is_empty_before_and_after_a_run_and_a_planted_link_is_not_followed(self):
        scratch = self.run_dir / "cli/scratch"
        scratch.mkdir(parents=True)
        (scratch / "left").write_text("from an earlier call")
        victim = self.root / "victim.txt"
        victim.write_text("host")

        def answer(words, n):
            self.assertEqual(list(scratch.iterdir()), [])                                                                    # emptied before the program ran
            (scratch / "junk").write_text("x")
            os.symlink(victim, scratch / "link")
            return 0, b"ok\n", b""
        self.seam.answer = answer
        self.assertEqual(self.main("run", "--run", RUN, "--", "serve"), 0)
        self.assertEqual(list(scratch.iterdir()), [])
        self.assertEqual(victim.read_text(), "host")


class Usage(Base):
    def test_the_arguments_are_checked(self):
        for args in (["--expect-exit", "123"], ["--expect-exit", "-1"], ["--expect-exit", "0", "--input", "malformed"], ["--repeat", "0"], ["--repeat", "6"], ["--timeout", "0"], ["--timeout", "500"]):
            self.assertEqual(self.main("run", "--run", RUN, *args, "--", "x"), 2, args)
        self.assertEqual(self.seam.runs, [])
        self.assertEqual(self.main("run", "--run", "no-such-run", "--", "x"), 2)

    def test_input_defaults_follow_what_is_known(self):
        self.seam.answer = lambda words, n: (0, b"ok\n", b"")
        self.main("run", "--run", RUN, "--", "--help")
        self.main("run", "--run", RUN, "--expect-exit", "0", "--", "version")
        self.main("run", "--run", RUN, "--", "serve")
        self.main("run", "--run", RUN, "--input", "malformed", "--", "serve", "--bogus")
        self.assertEqual([(r["kind"], r["input"]) for r in self.records()], [("help", "benign"), ("example", "benign"), ("run", "unknown"), ("run", "malformed")])


class Batch(Base):
    def write_tree(self):
        nodes = [{"path": [], "how": "help"}, {"path": ["config"], "how": "help"}, {"path": ["config", "get"], "how": "static"}, {"path": ["bad;name"], "how": "help"}]
        (self.run_dir / "cli/tree.json").write_text(json.dumps({"schema": "deep-qa/cli-tree@1", "target": "cli:shopctl", "complete": True, "nodes": nodes}))

    def plan(self, examples):
        (self.root / "plan.json").write_text(json.dumps({"schema": "deep-qa/cli-plan@1", "examples": examples}))

    def test_the_happy_path_set_is_every_help_of_the_tree_and_the_examples_of_the_plan(self):
        self.write_tree()
        self.plan([{"argv": ["config", "get", "name"], "expect": 0}, {"argv": ["status"]}])
        self.seam.answer = lambda words, n: (2, b"", b"error: no such key\n") if words == ("config", "get", "name") else (0, b"ok\n", b"")
        self.assertEqual(self.main("batch", "--run", RUN, "--plan", "plan.json", "--repeat", "2"), 0, self.err.getvalue())
        asked = [call["words"] for call in self.seam.calls if call["words"] is not None]
        self.assertEqual(asked[:3], [("--help",), ("config", "--help"), ("config", "get", "--help")])                      # the name that is not a plain word is never an argv word
        self.assertNotIn(("bad;name", "--help"), asked)
        self.assertEqual(sorted(set(asked[3:])), [("config", "get", "name"), ("status",)])
        classes = {call["words"]: call["cls"] for call in self.seam.calls if call["words"] is not None}
        self.assertEqual((classes[("config", "--help")], classes[("status",)]), ("observe", "mutate"))
        found = self.candidates()["candidates"]
        self.assertEqual([(c["oracle"], c["route"]) for c in found], [("happy-path-nonzero", "/config/get")])
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["incomplete"], 0)

    def test_a_bad_plan_is_a_usage_error_and_runs_nothing(self):
        for text in ("{nope", json.dumps({"schema": "x", "examples": []}), json.dumps({"schema": "deep-qa/cli-plan@1", "examples": [{"argv": "serve"}]}),
                     json.dumps({"schema": "deep-qa/cli-plan@1", "examples": [{"argv": ["x"], "expect": 200}]}), json.dumps({"schema": "deep-qa/cli-plan@1", "examples": ["x"]})):
            (self.root / "plan.json").write_text(text)
            self.assertEqual(self.main("batch", "--run", RUN, "--plan", "plan.json"), 2, text)
        self.assertEqual(self.seam.runs, [])

    def test_a_batch_that_the_target_cannot_be_run_for_stops_after_three_and_says_so(self):
        nodes = [{"path": [], "how": "help"}] + [{"path": ["c%d" % i], "how": "help"} for i in range(5)]
        (self.run_dir / "cli/tree.json").write_text(json.dumps({"schema": "deep-qa/cli-tree@1", "target": "cli:shopctl", "complete": True, "nodes": nodes}))
        self.plan([])
        self.seam.answer = lambda words, n: (127, b"", b"")
        self.assertEqual(self.main("batch", "--run", RUN, "--plan", "plan.json"), 4)
        self.assertEqual(len(self.seam.runs), cli_discover.GIVE_UP_AFTER)
        self.assertFalse(json.loads(self.out.getvalue().splitlines()[-1])["complete"])
        self.assertTrue(all(r["status"] == "failed" for r in self.records()))


class Down(Base):
    def test_down_removes_the_runs_target_containers_by_label(self):
        labels = "%s=%s,%s=%s" % (target_run.LABEL, RUN, target_run.TOOL_LABEL, target_run.TARGET_TOOL)
        self.seam.ps = json.dumps({"ID": "abcdef123456", "Names": "qa-%s-cli" % RUN, "Labels": labels}) + "\n"
        self.assertEqual(self.main("down", "--run", RUN), 0)
        self.assertEqual(json.loads(self.out.getvalue())["removed"], 1)
        self.assertTrue(any(call["argv"][:2] == ["docker", "ps"] for call in self.seam.calls))


class Registration(unittest.TestCase):
    def test_the_wrapper_is_not_an_importer_and_the_importer_is(self):                                                         # a wrapper starts processes; an importer never does
        self.assertNotIn("skills/cli-qa/scripts/cli_cmd.py", tools.IMPORTER_PATHS)
        self.assertNotIn("cli_cmd.py", tools.READ_ONLY_SCRIPTS)
        self.assertIn("skills/cli-qa/scripts/cli_results.py", tools.IMPORTER_PATHS)


if __name__ == "__main__":
    unittest.main()
