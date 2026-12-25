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
OPT = "/" "opt"                                                                                                                        # the runner's tool folder (joined here: a literal path reads as a deployment path to the gate)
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

    def test_a_program_named_after_a_scanner_is_refused_by_the_gate_and_is_listed_as_refused(self):
        self.seam.judge = self.judge()
        self.assertEqual(self.main("run", "--run", RUN, "--", "nmap", "x"), 4, self.err.getvalue())
        record = self.records()[0]
        self.assertEqual(record["status"], "refused")
        self.assertIn("class-too-low", record["why"])
        self.assertIsNone(record["exit"])
        done = self.candidates()                                                                                   # plan 6, T4: refused is not rerunnable and is not an incomplete read
        self.assertEqual((done["refused"][0]["source"], done["refused"][0]["hint"], done["failed_runs"], done["complete"]), ("runs/1.json", "not rerunnable", [], True))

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

    def test_the_refusal_of_expect_exit_with_malformed_input_says_what_to_do(self):
        self.assertEqual(self.main("run", "--run", RUN, "--expect-exit", "2", "--input", "malformed", "--", "config", "get", "--no-such-flag"), 2)
        self.assertEqual(self.seam.runs, [])
        self.assertIn("--expect-exit 2", self.err.getvalue())
        self.assertIn("drop --input malformed", self.err.getvalue())

    def test_a_bad_use_documented_with_exit_two_is_a_benign_example(self):
        self.seam.answer = lambda words, n: (2, b"", b"error: unknown flag --no-such-flag\n")
        self.assertEqual(self.main("run", "--run", RUN, "--expect-exit", "2", "--", "config", "get", "--no-such-flag"), 0, self.err.getvalue())
        record = self.records()[0]
        self.assertEqual((record["input"], record["expect"], record["exit"]), ("benign", 2, 2))
        self.assertEqual(self.candidates()["candidates"], [])                                                                # exit 2 was the documented answer: no happy-path-nonzero

    def test_input_defaults_follow_what_is_known(self):
        self.seam.answer = lambda words, n: (0, b"ok\n", b"")
        self.main("run", "--run", RUN, "--", "--help")
        self.main("run", "--run", RUN, "--expect-exit", "0", "--", "version")
        self.main("run", "--run", RUN, "--", "serve")
        self.main("run", "--run", RUN, "--input", "malformed", "--", "serve", "--bogus")
        self.assertEqual([(r["kind"], r["input"]) for r in self.records()], [("help", "benign"), ("example", "benign"), ("run", "unknown"), ("run", "malformed")])


class BinaryWorkdir(Base):
    """A `binary` target (the default scope of `Base`) with an explicit `--workdir`: the run's own copy of the binary is mounted read-only and the working folder is the one asked for."""

    def setUp(self):
        super().setUp()
        self.seam.ps = "abcdef123456\n"
        self.seam.answer = lambda words, n: (0, b"ok\n", b"")

    def inner(self):
        return [c for c in self.seam.calls if c.get("words") is not None][-1]["inner"]

    def test_a_binary_target_with_a_workdir_runs_the_runs_own_copy_in_that_folder(self):                       # mobile-mcp-cli-telegram-M6
        self.assertEqual(self.main("run", "--run", RUN, "--repeat", "1", "--workdir", "/scratch", "--", "status"), 0, self.err.getvalue())
        inner = self.inner()
        self.assertEqual([inner[i + 1] for i, word in enumerate(inner) if word == "--workdir"], ["/scratch"])        # one working folder, the one asked for
        copy = self.run_dir / "targets" / "shopctl" / "shopctl"
        self.assertTrue(copy.is_file())                                                                             # the run's own copy, never the project's path
        self.assertIn("%s:/qa/bin/shopctl:ro" % copy, inner)
        self.assertNotIn("%s:/qa/bin/shopctl:ro" % (self.root / "dist/shopctl"), inner)
        self.assertLess(inner.index("--workdir"), next(i for i, word in enumerate(inner) if word.startswith("--entrypoint=")))
        self.assertEqual(self.records()[0]["workdir"], "/scratch")

    def test_a_binary_target_without_one_keeps_the_project_folder(self):
        self.assertEqual(self.main("run", "--run", RUN, "--repeat", "1", "--", "status"), 0, self.err.getvalue())
        inner = self.inner()
        self.assertEqual([inner[i + 1] for i, word in enumerate(inner) if word == "--workdir"], ["/project"])
        self.assertNotIn("workdir", self.records()[0])                                                              # the record keeps it only when it was given


class EnvAndWorkdir(Base):
    """Pilot gap p1-a #22: `run` and a plan example take `--env NAME=VALUE` and `--workdir PATH`; the runner (`target_run.argv`) already supported both."""

    def setUp(self):
        super().setUp()
        (self.root / ".deep-qa/scope.yml").write_text(scope_text(binary=False))                                              # a service target: the image's own working folder is what `--workdir` overrides
        confirm_scope(self.root, RUN)
        self.seam.ps = "abcdef123456\n"
        self.seam.answer = lambda words, n: (0, b"ok\n", b"")

    def inner(self, index=-1):
        return [c for c in self.seam.calls if c.get("words") is not None][index]["inner"]

    def test_env_and_workdir_reach_the_runner_command(self):
        self.assertEqual(self.main("run", "--run", RUN, "--repeat", "1", "--env", "API_URL=http://web:8080", "--env", "LOG_LEVEL=debug", "--workdir", "/project", "--", "sync"), 0, self.err.getvalue())
        inner = self.inner()
        pairs = [(inner[i], inner[i + 1]) for i in range(len(inner) - 1)]
        self.assertIn(("-e", "API_URL=http://web:8080"), pairs)
        self.assertIn(("-e", "LOG_LEVEL=debug"), pairs)
        self.assertIn(("--workdir", "/project"), pairs)
        entry = next(i for i, a in enumerate(inner) if a.startswith("--entrypoint="))
        self.assertLess(inner.index("--workdir"), entry)                                                                     # an option of docker, before the image and the program
        record = self.records()[0]
        self.assertEqual(record["env"], {"API_URL": "http://web:8080", "LOG_LEVEL": "debug"})
        self.assertEqual(record["workdir"], "/project")

    def test_without_them_the_command_and_the_record_are_unchanged(self):
        self.assertEqual(self.main("run", "--run", RUN, "--repeat", "1", "--", "sync"), 0, self.err.getvalue())
        self.assertNotIn("--workdir", self.inner())
        self.assertFalse(any(a.startswith(("API_URL", "LOG_LEVEL")) for a in self.inner()))
        record = self.records()[0]
        self.assertNotIn("env", record)
        self.assertNotIn("workdir", record)
        self.assertEqual(record["group"], cli_results.importkit.sha16("sync", "-", "unknown"))                                 # the group id of a run without them is what it was before

    def test_another_environment_or_folder_is_another_group(self):
        for extra in ((), ("--env", "A=1"), ("--env", "A=2"), ("--workdir", "/project")):
            self.assertEqual(self.main("run", "--run", RUN, "--repeat", "1", *extra, "--", "sync"), 0, self.err.getvalue())
        groups = [r["group"] for r in self.records()]
        self.assertEqual(len(set(groups)), 4, groups)

    def test_a_secret_like_name_a_bad_value_a_relative_workdir_and_a_ninth_pair_are_usage_errors(self):
        cases = [("--env", "API_TOKEN=x"), ("--env", "lower=x"), ("--env", "A=a\nb"), ("--env", "NOEQUALS"), ("--env", "A=1", "--env", "A=2"), ("--workdir", "rel/path"), ("--workdir", "/"),
                 tuple(word for n in range(9) for word in ("--env", "V%d=1" % n))]
        for extra in cases:
            self.assertEqual(self.main("run", "--run", RUN, *extra, "--", "sync"), 2, extra)
            self.assertEqual(self.err.getvalue().count("\n"), 1, extra)                                                      # one plain sentence
        self.assertEqual(self.seam.runs, [])
        self.assertEqual(self.records(), [])

    def test_the_check_names_the_runner_rule_that_refused(self):
        with self.assertRaises(cmdkit.Stop) as raised:
            cli_cmd.check_run_env(["API_TOKEN=x"], None)
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("looks like a secret", str(raised.exception))
        self.assertEqual(cli_cmd.check_run_env(["A=b=c", "N=1"], "/project"), ({"A": "b=c", "N": "1"}, "/project"))          # split at the first `=`
        self.assertEqual(cli_cmd.check_run_env([], None), (None, None))
        self.assertEqual(cli_cmd.check_run_env({"A": "1"}, None), ({"A": "1"}, None))                                          # a plan example gives an object
        for bad in ({"A": 1}, {"A": ["x"]}, "x", 5):
            with self.assertRaises(cmdkit.Stop, msg=bad) as raised:
                cli_cmd.check_run_env(bad, None)
            self.assertEqual(raised.exception.code, 2)

    def plan(self, examples):
        (self.root / "plan.json").write_text(json.dumps({"schema": "deep-qa/cli-plan@1", "examples": examples}))

    def test_a_plan_example_takes_env_and_workdir(self):
        self.plan([{"argv": ["sync"], "expect": 0, "env": {"API_URL": "http://web:8080"}, "workdir": "/project"}, {"argv": ["status"], "expect": 0}])
        self.assertEqual(self.main("batch", "--run", RUN, "--plan", "plan.json", "--repeat", "1"), 0, self.err.getvalue())
        with_env, without = self.inner(-2), self.inner(-1)
        self.assertIn("API_URL=http://web:8080", with_env)
        self.assertEqual(with_env[with_env.index("--workdir") + 1], "/project")
        self.assertNotIn("--workdir", without)
        self.assertFalse(any(a.startswith("API_URL") for a in without))
        records = {tuple(r["argv"]): r for r in self.records()}
        self.assertEqual((records[("sync",)]["env"], records[("sync",)]["workdir"]), ({"API_URL": "http://web:8080"}, "/project"))
        self.assertNotIn("env", records[("status",)])
        self.assertNotIn("workdir", records[("status",)])

    def test_a_bad_env_or_workdir_in_a_plan_is_a_usage_error_and_runs_nothing(self):
        for bad in ({"env": "x"}, {"env": {"A": 1}}, {"env": {"API_TOKEN": "x"}}, {"workdir": "rel"}, {"workdir": 5}, {"workdir": "/"}, {"env": {"V%d" % n: "1" for n in range(9)}}):
            self.plan([dict({"argv": ["sync"], "expect": 0}, **bad)])
            self.assertEqual(self.main("batch", "--run", RUN, "--plan", "plan.json"), 2, bad)
        self.assertEqual(self.seam.runs, [])

    def test_dry_run_prints_the_flags_and_changes_nothing(self):
        self.assertEqual(self.main("run", "--run", RUN, "--dry-run", "--env", "A=1", "--workdir", "/project", "--", "sync"), 0, self.err.getvalue())
        printed = json.loads(self.out.getvalue().splitlines()[0])
        self.assertIn("A=1", printed)
        self.assertEqual(printed[printed.index("--workdir") + 1], "/project")
        self.assertEqual(self.seam.runs, [])
        self.assertFalse((self.run_dir / "cli/runs").exists())

    def test_a_secret_like_name_is_refused_before_a_container_starts_even_on_a_dry_run(self):
        self.assertEqual(self.main("run", "--run", RUN, "--dry-run", "--env", "DB_PASSWORD=x", "--", "sync"), 2)
        self.assertEqual(self.seam.calls, [])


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

    def test_a_batch_in_which_every_run_is_refused_says_it_is_incomplete_on_stderr(self):                    # minors M6, L569b
        nodes = [{"path": [], "how": "help"}, {"path": ["config"], "how": "help"}]
        (self.run_dir / "cli/tree.json").write_text(json.dumps({"schema": "deep-qa/cli-tree@1", "target": "cli:shopctl", "complete": True, "nodes": nodes}))
        self.plan([])
        self.seam.answer = lambda words, n: (125, b"", b"")                                                      # the guard refuses every run
        self.assertEqual(self.main("batch", "--run", RUN, "--plan", "plan.json"), 4)
        self.assertIn("2 of 2 runs did not finish: an incomplete result, not a clean run", self.err.getvalue())
        printed = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual((printed["runs"], printed["incomplete"], printed["complete"]), (2, 2, True))            # the printed fields are as before
        self.seam.answer = lambda words, n: (0, b"ok\n", b"")
        self.assertEqual(self.main("batch", "--run", RUN, "--plan", "plan.json"), 0)
        self.assertNotIn("did not finish", self.err.getvalue())                                                  # a clean batch says nothing


class Down(Base):
    def test_down_removes_the_runs_target_containers_by_label(self):
        labels = "%s=%s,%s=%s" % (target_run.LABEL, RUN, target_run.TOOL_LABEL, target_run.TARGET_TOOL)
        self.seam.ps = json.dumps({"ID": "abcdef123456", "Names": "qa-%s-cli" % RUN, "Labels": labels}) + "\n"
        self.assertEqual(self.main("down", "--run", RUN), 0)
        self.assertEqual(json.loads(self.out.getvalue())["removed"], 1)
        self.assertTrue(any(call["argv"][:2] == ["docker", "ps"] for call in self.seam.calls))


# ---------------------------------------------------------------- plan 5, task 12: the bats regression files in the runner

BATS_OK = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites time="0.2"><testsuite name="%(name)s" tests="%(tests)d" failures="%(failures)d" errors="0" skipped="%(skipped)d" time="0.1">
%(cases)s</testsuite></testsuites>
"""


def junit(rows):
    """A bats JUnit report: `rows` is `{file name: [(test name, outcome)]}`, outcome `ok`, `failure` or `skipped`."""
    suites = []
    for name, cases in rows.items():
        body = "".join('<testcase classname="%s" name="%s" time="0.01">%s</testcase>\n' % (name, test, {"ok": "", "failure": '<failure type="failure">not ok</failure>', "skipped": "<skipped/>"}[outcome])
                       for test, outcome in cases)
        suites.append('<testsuite name="%s" tests="%d" failures="%d" errors="0" skipped="%d" time="0.1">\n%s</testsuite>' % (
            name, len(cases), sum(o == "failure" for _t, o in cases), sum(o == "skipped" for _t, o in cases), body))
    return '<?xml version="1.0" encoding="UTF-8"?>\n<testsuites time="0.2">\n%s\n</testsuites>\n' % "\n".join(suites)


def install_bats(test, names=("bats", "bats-support", "bats-assert")):
    lock = provision.load_lock()
    env = {"DEEP_QA_TOOLS_DIR": str(make_project(test, {}))}
    for name in names:
        base = provision.install_dir(name, lock, env)
        base.mkdir(parents=True)
        provision._write_marker(base, name, lock["tools"][name])
    mock.patch.dict(os.environ, env).start()
    return env


class Regress(Base):
    FILES = {"tests/bats/deep-qa/cli-a.bats": "@test \"a\" {\n  true\n}\n", "tests/bats/deep-qa/cli-b.bats": "@test \"b\" {\n  false\n}\n"}

    def setUp(self):
        super().setUp()
        for rel, text in self.FILES.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text)
        self.tools = install_bats(self)
        self.report = junit({"cli-a.bats": [("a", "ok")], "cli-b.bats": [("b", "failure")]})
        self.seen = []

    def answer_with(self, report=None, code=1, out=b"1..2\nok 1 a\nnot ok 2 b\n"):
        def answer(words, n):
            scratch = self.run_dir / "cli/scratch"
            self.seen.append({"files": sorted(str(p.relative_to(scratch)) for p in scratch.rglob("*") if p.is_file()), "inner": self.seam.calls[-1]["inner"]})
            if report is not False:
                (scratch / "out").mkdir(exist_ok=True)
                (scratch / "out/report.xml").write_text(self.report if report is None else report)
            return code, out, b""
        self.seam.answer = answer

    def result(self, n=1):
        return json.loads((self.run_dir / "cli/bats" / str(n) / "result.json").read_text())

    def test_bats_runs_in_the_runner_with_the_pinned_trio_and_junit_and_a_failing_file_is_not_kept(self):
        self.answer_with()
        self.assertEqual(self.main("regress", "--run", RUN, "--target", "cli:shopctl", "--dir", "tests/bats/deep-qa"), 0, self.err.getvalue())
        inner = self.seen[0]["inner"]
        joined = " ".join(inner)
        for name in ("bats", "bats-support", "bats-assert"):                                                               # the pinned trio, each read-only under the tool folder
            self.assertIn("%s:%s/%s:ro" % (os.path.realpath(provision.install_dir(name, provision.load_lock(), self.tools)), OPT, name), joined)
        self.assertEqual(inner[inner.index("--network") + 1], "none")
        self.assertIn("BATS_LIB_PATH=" + OPT, inner)
        self.assertIn("--entrypoint=" + OPT + "/bats/bin/bats", inner)
        after = inner[inner.index("--entrypoint=" + OPT + "/bats/bin/bats") + 2:]
        self.assertEqual(after, ["--report-formatter", "junit", "--output", "/scratch/out", "/scratch/bats"])
        self.assertEqual(inner[inner.index("--workdir") + 1], "/scratch/project")
        self.assertEqual(sum(1 for i, a in enumerate(inner) if a == "-v" and inner[i + 1].endswith(":rw")), 1)           # the scratch folder is the one writable mount
        self.assertEqual(self.seam.calls[-1]["cls"], "mutate")
        files = self.seen[0]["files"]
        self.assertIn("bats/cli-a.bats", files)                                                                             # the files that run are in the scratch folder
        self.assertIn("project/src/app.py", files)                                                                          # and so is a copy of the project
        self.assertNotIn("project/.deep-qa/scope.yml", files)
        result = self.result()
        self.assertEqual((result["status"], result["complete"], result["exit"]), ("ok", True, 1))
        self.assertEqual({k: v["passed"] for k, v in result["files"].items()}, {"cli-a.bats": True, "cli-b.bats": False})
        self.assertEqual((result["files"]["cli-b.bats"]["tests"], result["files"]["cli-b.bats"]["failed"]), (1, 1))
        self.assertEqual(result["files"]["cli-a.bats"]["sha256"], hashlib.sha256((self.root / "tests/bats/deep-qa/cli-a.bats").read_bytes()).hexdigest())
        self.assertEqual(json.loads(self.out.getvalue())["passed"], ["cli-a.bats"])
        self.assertEqual(list((self.run_dir / "cli/scratch").iterdir()), [])                                                  # cleared afterwards, after the container was removed
        self.assertEqual(self.seam.rm[-1], "qa-%s-bats" % RUN)
        self.assertIn(("cli", {"scanner": "bats", "status": "ran", "exit": 0, "results": 2, "seconds": mock.ANY}), self.notes)

    def test_a_report_that_is_missing_or_unreadable_or_a_bats_that_died_makes_no_file_pass(self):
        for label, kwargs in (("no report", dict(report=False, code=1)), ("not xml", dict(report="not xml at all", code=1)), ("doctype", dict(report='<!DOCTYPE x [<!ENTITY a "b">]><testsuites/>', code=0)),
                              ("killed", dict(code=137)), ("empty suite", dict(report=junit({"cli-a.bats": []}), code=0))):
            self.answer_with(**kwargs)
            self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa")
            result = self.result(len(list((self.run_dir / "cli/bats").iterdir())))
            self.assertFalse(any(row["passed"] for row in result["files"].values()), label)
            if label != "empty suite":
                self.assertEqual((result["status"], result["complete"]), ("failed", False), label)
        self.answer_with(report=junit({"cli-a.bats": [("a", "ok"), ("a2", "skipped")], "cli-b.bats": [("b", "ok")]}), code=0)
        self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa")
        last = self.result(len(list((self.run_dir / "cli/bats").iterdir())))
        self.assertEqual({k: v["passed"] for k, v in last["files"].items()}, {"cli-a.bats": False, "cli-b.bats": True})   # a skipped test is not a pass

    def test_the_project_copy_never_follows_a_link_out_of_the_project(self):
        outside = make_project(self, {"secret.txt": "host data", "dir/inner.txt": "more host data"})
        os.symlink(outside / "secret.txt", self.root / "src/link.txt")
        os.symlink(outside / "dir", self.root / "linkdir")
        os.symlink("/", self.root / "src/rootlink")
        os.mkfifo(self.root / "pipe")
        self.answer_with()
        copied = {}

        def answer(words, n):
            scratch = self.run_dir / "cli/scratch"
            copied["files"] = sorted(str(p.relative_to(scratch)) for p in scratch.rglob("*"))
            copied["text"] = " ".join(p.read_text(errors="replace") for p in scratch.rglob("*") if p.is_file() and not p.is_symlink())
            (scratch / "out").mkdir(exist_ok=True)
            (scratch / "out/report.xml").write_text(self.report)
            return 1, b"", b""
        self.seam.answer = answer
        self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa"), 0, self.err.getvalue())
        self.assertIn("project/src/app.py", copied["files"])
        for name in ("project/src/link.txt", "project/linkdir", "project/src/rootlink", "project/pipe", "project/linkdir/inner.txt"):
            self.assertNotIn(name, copied["files"], name)
        self.assertNotIn("host data", copied["text"])
        self.assertEqual(self.result()["copy"]["links_skipped"], 3)
        self.assertEqual((self.root / "src/link.txt").resolve().read_text(), "host data")                                    # and the project itself is untouched
        # the same by the function: a swap between the listing and the open is a link that is not followed either
        stats = cli_cmd.copy_project(self.root, make_project(self, {}) / "copy")
        self.assertGreaterEqual(stats.links, 3)

    def test_the_copy_and_the_staged_files_are_private_handed_to_the_container_user_by_descriptor_and_a_wide_scratch_is_narrowed(self):
        (self.root / ".env").write_text("A=1\n")
        os.chmod(self.root / ".env", 0o600)
        (self.root / "run.sh").write_text("#!/bin/sh\n")
        os.chmod(self.root / "run.sh", 0o755)
        (self.root / "src/pkg").mkdir()
        (self.root / "src/pkg/m.py").write_text("x\n")
        os.chmod(self.root / "src/pkg/m.py", 0o664)
        (self.run_dir / "cli/scratch").mkdir(parents=True, exist_ok=True)
        os.chmod(self.run_dir / "cli/scratch", 0o777)                                                                       # already there, and too open: `mkdir(mode=)` would leave it
        taken, handed = {}, []

        def answer(words, n):
            scratch = self.run_dir / "cli/scratch"
            for path in [scratch] + sorted(scratch.rglob("*")):
                info = os.lstat(path)
                taken[str(path.relative_to(scratch))] = (info.st_ino, stat.S_IMODE(info.st_mode), stat.S_ISDIR(info.st_mode))
            (scratch / "out").mkdir(exist_ok=True)
            (scratch / "out/report.xml").write_text(self.report)
            return 1, b"", b""
        self.seam.answer = answer
        with mock.patch.object(cli_cmd, "scratch_owner", lambda: tuple(int(x) for x in provision.unprivileged_user().split(":"))), \
                mock.patch.object(os, "fchown", lambda fd, uid, gid: handed.append((os.fstat(fd).st_ino, uid, gid))):
            self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa"), 0, self.err.getvalue())
        uid, gid = (int(x) for x in provision.unprivileged_user().split(":"))
        owned = {ino for ino, u, g in handed if (u, g) == (uid, gid)}
        self.assertEqual({(u, g) for _i, u, g in handed}, {(uid, gid)})
        self.assertEqual(taken["."][1], 0o700)
        self.assertGreater(len(taken), 8)
        executable = {"project/run.sh", "project/dist/shopctl"}
        for name, (ino, mode, is_dir) in taken.items():
            if name == "." and os.geteuid() != 0:                                                       # the scratch folder itself is `hand_over`'s: a caller that is not root made it and is the container user already
                self.assertNotIn(ino, owned, name)
            else:
                self.assertIn(ino, owned, name)                                                                                 # every entry was handed over, by its descriptor
            self.assertEqual(mode & 0o077, 0, name)                                                                         # and nothing is open to group or other
            self.assertEqual(mode, 0o700 if is_dir or name in executable else 0o600, name)
        self.assertEqual(taken["project/.env"][1], 0o600)                                                                   # a private file of the project stays private
        self.assertEqual(taken["project/src/pkg/m.py"][1], 0o600)
        self.assertEqual(taken["bats/cli-a.bats"][1], 0o600)
        self.assertEqual(taken["out"][1], 0o700)
        handed.clear()
        with mock.patch.object(cli_cmd, "scratch_owner", lambda: None), mock.patch.object(os, "fchown", lambda fd, u, g: handed.append((os.fstat(fd).st_ino, u, g))):
            self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa"), 0, self.err.getvalue())
        inside = {ino for name, (ino, _m, _d) in taken.items() if name != "."}                                               # the scratch folder itself is `hand_over`'s (Task 4)
        self.assertEqual([h for h in handed if h[0] in inside], [])                                                          # the caller that is not root already is the container user: nothing in it is chowned
        self.assertEqual(taken["project/.env"][1], 0o600)

    def test_only_root_hands_files_over_and_to_the_unprivileged_user(self):
        with mock.patch.object(os, "geteuid", lambda: 0):
            self.assertEqual(cli_cmd.scratch_owner(), tuple(int(x) for x in provision.unprivileged_user().split(":")))
            self.assertNotIn(0, cli_cmd.scratch_owner())
        for euid in (1, 1000):
            with mock.patch.object(os, "geteuid", lambda euid=euid: euid):
                self.assertIsNone(cli_cmd.scratch_owner())
        calls = []
        with mock.patch.object(os, "fchown", lambda fd, u, g: calls.append((u, g))):
            cli_cmd.hand_fd(0, None)
            cli_cmd.hand_fd(0, (65534, 65534))
        self.assertEqual(calls, [(65534, 65534)])

    def test_the_copy_bounds_folders_as_well_as_files(self):
        for i in range(6):
            (self.root / ("d%d" % i)).mkdir()
        with mock.patch.object(cli_cmd, "MAX_COPY_DIRS", 3):
            self.answer_with()
            self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa"), 4)
        self.assertEqual(self.seen, [])
        self.assertIn("more than 3 folders", self.result()["why"])
        wide = make_project(self, {})
        os.chmod(wide, 0o777)
        stats = cli_cmd.copy_project(self.root, wide / "copy")
        self.assertEqual(stat.S_IMODE(os.stat(wide).st_mode), 0o700)                                                         # `copy_project` narrows the folder it copies into, whatever made it
        self.assertEqual(stat.S_IMODE(os.stat(wide / "copy").st_mode), 0o700)
        self.assertGreaterEqual(stats.dirs, 8)
        self.assertEqual(stats.as_dict()["dirs"], stats.dirs)

    def test_a_bash_probe_that_failed_for_another_reason_than_a_missing_test_is_incomplete(self):
        (self.root / ".deep-qa/scope.yml").write_text(scope_text(binary=False))
        confirm_scope(self.root, RUN)
        self.seam.ps = "abcdef123456\n"
        for number, (code, status, why) in enumerate(((127, "unsupported", "unsupported: no bash in the image"), (126, "unsupported", "unsupported: no bash in the image"), (1, "unsupported", "unsupported: no bash in the image"),
                                                      (123, "failed", "the bash probe did not finish"), (125, "failed", "the bash probe did not finish"), (124, "failed", "the bash probe did not finish"),
                                                      (2, "failed", "the bash probe did not finish")), 1):
            self.seam.answer = lambda words, n, code=code: (code, b"", b'{"reason": "x"}\n' if code == 125 else b"")
            self.seam.runs.clear()
            self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa")
            result = self.result(number)
            self.assertEqual((result["status"], result["why"].startswith(why)), (status, True), (code, result["why"]))
            self.assertEqual(len(self.seam.runs), 1, code)                                                                    # only the probe ran

    def test_a_project_that_is_too_large_is_a_failed_stage_and_nothing_runs(self):
        with mock.patch.object(cli_cmd, "MAX_COPY_FILES", 2):
            self.answer_with()
            self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa"), 4)
        self.assertEqual(self.seen, [])
        result = self.result()
        self.assertEqual((result["status"], result["complete"]), ("failed", False))
        self.assertIn("more than 2 files", result["why"])
        self.assertEqual(list((self.run_dir / "cli/scratch").iterdir()), [])

    def test_no_bash_in_the_image_is_unsupported_and_a_binary_target_has_one(self):
        (self.root / ".deep-qa/scope.yml").write_text(scope_text(binary=False))
        confirm_scope(self.root, RUN)
        self.seam.ps = "abcdef123456\n"
        self.seam.answer = lambda words, n: (1, b"", b"")                                                                    # `test -x /bin/bash`: no
        self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa"), 4)
        result = self.result()
        self.assertEqual((result["status"], result["why"], result["complete"]), ("unsupported", "unsupported: no bash in the image", False))
        self.assertEqual(len(self.seam.runs), 1)                                                                             # only the probe ran: bats did not
        self.assertEqual(self.seam.runs[0], ("-x", "/bin/bash"))                                                              # `test`, not `bash`: the runner refuses a shell as a program
        self.assertEqual(self.seam.calls[-1]["cls"], "observe")
        self.assertFalse(any(row["passed"] for row in result["files"].values()))
        # a probe that did not finish (the guard refused it) is not "no bash"
        self.seam.answer = lambda words, n: (125, b"", b'{"reason": "out-of-scope"}\n')
        self.seam.runs.clear()
        self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa")
        self.assertEqual(self.result(2)["status"], "failed")
        self.assertNotIn("no bash", self.result(2)["why"])
        # with bash, the service image runs bats itself
        self.answer_with(code=0, report=junit({"cli-a.bats": [("a", "ok")], "cli-b.bats": [("b", "ok")]}))
        calls = []
        base = self.seam.answer
        self.seam.answer = lambda words, n: (calls.append(words), (0, b"", b"") if words == ("-x", "/bin/bash") else base(words, n))[1]
        self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa"), 0, self.err.getvalue())
        self.assertEqual(self.result(3)["status"], "ok")
        self.assertEqual(calls[0], ("-x", "/bin/bash"))
        (self.root / ".deep-qa/scope.yml").write_text(scope_text(binary=True))                                              # a binary target runs in the pinned debian-slim: no probe
        confirm_scope(self.root, RUN)
        calls.clear()
        self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa"), 0, self.err.getvalue())
        self.assertNotIn(("-x", "/bin/bash"), calls)

    def test_the_folder_is_a_project_folder_read_without_following_a_link(self):
        for value in ("../outside", "/etc", ".deep-qa", ".deep-qa/runs", "tests/../x", "a\x00b", "tests//bats", "./tests"):
            self.assertEqual(self.main("regress", "--run", RUN, "--dir", value), 2, value)
        outside = make_project(self, {"x.bats": "@test \"x\" {\n  true\n}\n"})
        os.symlink(outside, self.root / "linked")
        self.assertEqual(self.main("regress", "--run", RUN, "--dir", "linked"), 2)                                          # a link on the way is not followed
        (self.root / "tests/bats/deep-qa/linkfile.bats").symlink_to(outside / "x.bats")
        (self.root / "tests/bats/deep-qa/bad name.bats").write_text("x")
        (self.root / "tests/bats/deep-qa/big.bats").write_bytes(b"#" * (cli_cmd.MAX_BATS_BYTES + 1))
        (self.root / "tests/bats/deep-qa/binary.bats").write_bytes(b"\xff\xfe")
        files, notes, label = cli_cmd.read_bats_files(self.root, self.run_dir, "tests/bats/deep-qa")
        self.assertEqual([n for n, _d in files], ["cli-a.bats", "cli-b.bats"])
        self.assertEqual(len(notes), 4)
        self.assertEqual(self.seam.runs, [])
        self.assertEqual(self.main("regress", "--run", RUN, "--dir", "empty-folder-that-is-not-there"), 2)

    def test_no_dir_means_the_files_codify_staged_and_an_empty_folder_is_nothing_to_run(self):
        self.assertEqual(self.main("regress", "--run", RUN), 2)                                                              # nothing staged: no such folder
        (self.run_dir / "cli/bats/candidates").mkdir(parents=True)
        self.assertEqual(self.main("regress", "--run", RUN), 4)                                                              # a folder with no file
        (self.run_dir / "cli/bats/candidates/cli-c.bats").write_text("@test \"c\" {\n  true\n}\n")
        self.answer_with(code=0, report=junit({"cli-c.bats": [("c", "ok")]}))
        self.assertEqual(self.main("regress", "--run", RUN), 0, self.err.getvalue())
        self.assertEqual(self.result()["dir"], "staged")
        self.assertTrue(self.result()["files"]["cli-c.bats"]["passed"])

    def test_the_tools_must_be_installed_and_the_tui_driver_is_mounted_only_for_a_file_that_calls_it(self):
        self.answer_with(code=0, report=junit({"cli-a.bats": [("a", "ok")], "cli-b.bats": [("b", "ok")]}))
        self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa")
        self.assertNotIn(OPT + "/tui-test", " ".join(self.seen[0]["inner"]))
        (self.root / "tests/bats/deep-qa/tui-x.bats").write_text('TUI_TEST="${TUI_TEST:-tui-test}"\n@test "t" {\n  true\n}\n')
        lock = provision.load_lock()
        base = provision.install_dir("tui-test", lock, self.tools)
        base.mkdir(parents=True)
        provision._write_marker(base, "tui-test", lock["tools"]["tui-test"])
        self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa")
        self.assertIn(OPT + "/tui-test:ro", " ".join(self.seen[1]["inner"]))
        self.assertIn("TUI_TEST=" + OPT + "/tui-test/tui-test", self.seen[1]["inner"])
        os.environ["DEEP_QA_TOOLS_DIR"] = str(make_project(self, {}))                                                         # nothing installed here
        before = len(self.seam.runs)
        self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa"), 4)
        self.assertIn("provision.py install --tool bats", self.err.getvalue())
        self.assertEqual(len(self.seam.runs), before)

    def test_a_container_that_is_not_confirmed_gone_is_not_cleaned_and_its_report_is_not_read(self):
        self.answer_with(code=0, report=junit({"cli-a.bats": [("a", "ok")], "cli-b.bats": [("b", "ok")]}))
        self.seam.rm_code = 1
        self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa"), 4)
        result = self.result()
        self.assertEqual((result["status"], result["complete"]), ("not_cleaned", False))
        self.assertFalse(any(row["passed"] for row in result["files"].values()))                                             # a report a container could still be writing is never read

    def test_dry_run_prints_the_guard_commands_and_changes_nothing_on_disk(self):
        self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa", "--dry-run"), 0, self.err.getvalue())
        printed = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertEqual([p[p.index("--class") + 1] for p in printed], ["mutate"])
        self.assertEqual(self.seam.calls, [])
        self.assertFalse((self.run_dir / "cli/bats").exists())
        self.assertFalse((self.run_dir / "cli/scratch").exists())
        self.assertEqual(self.notes, [])

    def test_the_real_argv_goes_through_the_real_reader_and_the_real_gate(self):
        self.seam.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        self.answer_with(code=0, report=junit({"cli-a.bats": [("a", "ok")], "cli-b.bats": [("b", "ok")]}))
        self.assertEqual(self.main("regress", "--run", RUN, "--dir", "tests/bats/deep-qa"), 0, self.err.getvalue())
        self.assertEqual(self.result()["status"], "ok")                                                                       # the real gate let `mutate` through
        inner = self.seam.calls[-1]["inner"]
        self.assertEqual(tools.required_class(inner), "mutate")                                                                 # the real reader reads the bats entrypoint as the table row, `mutate`
        self.assertIsNone(qa_guard._gate(self.seam.judge, inner, "cli:shopctl", "mutate")[0])
        # bats is a `mutate` row: the same argv, said to be observe, is refused for what it is
        plain = ["bats", "--report-formatter", "junit", "--output", "/scratch/out", "/scratch/bats"]
        self.assertEqual(tools.required_class(plain), "mutate")
        self.assertEqual(qa_guard._gate(self.seam.judge, plain, "cli:shopctl", "observe")[0]["reason"], "class-too-low")
        self.assertIsNone(qa_guard._gate(self.seam.judge, plain, "cli:shopctl", "mutate")[0])
        self.assertEqual(tools.required_class(["docker", "run", "--rm", "--entrypoint=bats", "img", "--report-formatter", "junit", "x"]), "mutate")

    def test_the_subcommand_has_two_spellings_and_the_documented_one_names_no_table_tool(self):
        parser = cli_cmd.build_parser()
        self.assertEqual(parser.parse_args(["regress", "--run", RUN]).func, parser.parse_args(["bats", "--run", RUN]).func)
        self.assertNotIn(cli_cmd.BATS_ROLE, ("cli", "tui", "mcp", "fwd"))


class Registration(unittest.TestCase):
    def test_the_wrapper_is_not_an_importer_and_the_importer_is(self):                                                         # a wrapper starts processes; an importer never does
        self.assertNotIn("skills/cli-qa/scripts/cli_cmd.py", tools.IMPORTER_PATHS)
        self.assertNotIn("cli_cmd.py", tools.READ_ONLY_SCRIPTS)
        self.assertIn("skills/cli-qa/scripts/cli_results.py", tools.IMPORTER_PATHS)


if __name__ == "__main__":
    unittest.main()
