"""Plan 5, task 12: `cli_fuzz.py`, the deep-mode fuzzing of the CLI under test.

No test starts Docker, Go or Hypothesis: the `RUNNER` seam answers what the guard command would have run, writes into the scratch folder what the container would have left there, and the real
`target_run.argv`, `tools.required_class` and `qa_guard._gate` judge every command. The Go harness is parsed by `gofmt -e` (a parser, nothing runs); the Python harness runs against a stub of the
`hypothesis` module that replays a fixed list of inputs, so the allowed and the forbidden exceptions are decided by the real generated file."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import cli_cmd
import cli_discover
import cli_fuzz
import cli_results
import cmdkit
import provision
import qa_guard
import secrets_scrub
import target_run
import termtext
import tools
from test_cli_cmd import Base, Seam, RUN, ESC, BEL
from test_cli_discover import scope_text
from test_cli_network import env_json

setUpModule, tearDownModule = module_scrub_scope()                 # `importkit.signature` masks by the project's values: it needs a project

PLAN = {"schema": "deep-qa/plan@1", "run_id": RUN, "mode": "deep", "created_at": "2026-12-14T00:00:00Z", "token_budget": 25000000, "tasks": []}
GO_MOD = "module example.test/shopctl\n\ngo 1.22\n"
COBRA = "package main\n\nimport \"github.com/spf13/cobra\"\n\nvar rootCmd = &cobra.Command{Use: \"shopctl\"}\n\nfunc main() { _ = rootCmd.Execute() }\n"
PY_MAIN = "def main(argv=None):\n    return 0\n"
IMAGE_PS = "abcdef123456\n"
TREE = {"schema": "deep-qa/cli-tree@1", "target": "cli:shopctl", "complete": True, "nodes": [
    {"path": [], "flags": [{"names": ["--verbose", "-v"], "value": "", "desc": "more output"}], "args": []},
    {"path": ["config"], "flags": [], "args": []},
    {"path": ["config", "get"], "flags": [
        {"names": ["--count"], "value": "int", "desc": "how many"}, {"names": ["--name"], "value": "string", "desc": "the name"},
        {"names": ["--out", "-o"], "value": "file", "desc": "the output path"}, {"names": ["--json"], "value": "", "desc": "json output; mutually exclusive with --yaml"},
        {"names": ["--yaml"], "value": "", "desc": "yaml output"}, {"names": ["--wait"], "value": "bool", "desc": "wait"}], "args": [{"name": "key", "required": True}]},
    {"path": ["bad;name"], "flags": [{"names": ["--x"], "value": "int", "desc": ""}], "args": []}]}


def write_plan(root, mode="deep"):
    folder = Path(root) / ".deep-qa/runs" / RUN
    (folder / "plan.json").write_text(json.dumps(dict(PLAN, mode=mode)))


def install_pins(test, names):
    """Fabricate the installs `check_tool_mount` accepts: the real lock's folder, a marker that names the tool and its pinned version."""
    lock = provision.load_lock()
    env = {"DEEP_QA_TOOLS_DIR": str(make_project(test, {}))}
    for name in names:
        base = provision.install_dir(name, lock, env)
        base.mkdir(parents=True)
        provision._write_marker(base, name, lock["tools"][name])
        (base / "bin").mkdir()
        (base / "bin" / name).write_text("#!/bin/sh\n")
    mock.patch.dict(os.environ, env).start()
    return env


class FuzzBase(Base):
    FILES = {}

    def setUp(self):
        super().setUp()
        for rel, text in dict({"go.mod": GO_MOD, "vendor/modules.txt": "# github.com/spf13/cobra v1.8.0\n", "main.go": COBRA, "cmd/app.py": PY_MAIN}, **self.FILES).items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        (self.root / ".deep-qa/scope.yml").write_text(scope_text(binary=False))
        confirm_scope(self.root, RUN)
        write_plan(self.root)
        self.seam.ps = IMAGE_PS
        install_pins(self, ["hypothesis"])
        self.seen = []

    def fuzz(self, *args):
        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return cli_fuzz.main(["--root", str(self.root), *args])

    def results(self):
        folder = self.run_dir / "cli/fuzz/results"
        return [json.loads((p / "result.json").read_text()) for p in sorted(folder.iterdir(), key=lambda p: int(p.name))] if folder.is_dir() else []

    def scratch(self):
        return self.run_dir / "cli/scratch"

    def entry_and_words(self, inner):
        index = next(i for i, a in enumerate(inner) if a.startswith("--entrypoint="))
        return inner[index].split("=", 1)[1], tuple(inner[index + 2:])


def go_failing_output(frame="cmd/run.go:42", panic="runtime error: index out of range [5] with length 3", name="a1b2c3d4e5f60718", minimizing=True):
    return ("fuzz: elapsed: 0s, gathering baseline coverage: 0/3 completed\nfuzz: elapsed: 3s, execs: 4821 (1607/sec), new interesting: 4 (total: 7)\n"
            + ("fuzz: minimizing 23-byte failing input file\nfuzz: elapsed: 4s, minimizing\n" if minimizing else "") +
            "--- FAIL: FuzzRun (3.21s)\n    --- FAIL: FuzzRun (0.00s)\n        testing.go:1591: panic: %s\n"
            "            goroutine 24 [running]:\n            example.test/shopctl.deepQARun(...)\n            \t%s/zz_deepqa_fuzz_test.go:31 +0x1d\n"
            "            example.test/shopctl.run(...)\n            \t%s/%s +0x4f\n\n    Failing input written to testdata/fuzz/FuzzRun/%s\n    To re-run:\n    go test -run=FuzzRun/%s\nFAIL\n"
            % (panic, cli_fuzz.PROJECT_DIR, cli_fuzz.PROJECT_DIR, frame, name, name))


def go_seed_output(name, frame="cmd/run.go:42", panic="runtime error: index out of range [5] with length 3", reading=True):
    """What `go test -fuzz` prints when a SEED of the corpus fails during the baseline: no failing-input file is written."""
    body = ("fuzz: elapsed: 0s, gathering baseline coverage: 0/3 completed\n--- FAIL: FuzzRun (0.00s)\n    --- FAIL: FuzzRun/%s (0.00s)\n" % name)
    if reading:
        body += ("        testing.go:1591: panic: %s\n            goroutine 24 [running]:\n            \t%s/%s +0x4f\n" % (panic, cli_fuzz.PROJECT_DIR, frame))
    return body + "failure while testing seed corpus entry: FuzzRun/%s\nFAIL\nexit status 1\n" % name


GO_PASS = "fuzz: elapsed: 10s, execs: 90210 (9021/sec), new interesting: 9 (total: 12)\nPASS\nok  \texample.test/shopctl\t10.4s\n"


class GoRun(FuzzBase):
    """A scripted Go container: `go version`, then the fuzz call (which may leave a failing input in the scratch folder), then the replays."""

    def script(self, fuzz_out, fuzz_code, replay_outs, blob=b"config\x00get\x00--count\x00\xff", name="a1b2c3d4e5f60718", write=True):
        replays = list(replay_outs)

        def answer(words, n):
            entry, args = self.entry_and_words(self.seam.calls[-1]["inner"])
            self.seen.append((entry, args))
            if (entry, args) == ("go", ("version",)):
                return 0, b"go version go1.22.4 linux/amd64\n", b""
            fuzzing = any(a.startswith("-fuzz=") for a in args)
            if fuzzing:
                self.snapshot = self.take_snapshot()
                if fuzz_code == 1 and write:
                    folder = self.scratch() / "project/testdata/fuzz/FuzzRun"
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / name).write_text(cli_fuzz.go_corpus_text(blob))
                return fuzz_code, fuzz_out.encode() if isinstance(fuzz_out, str) else fuzz_out, b""
            out, code = replays.pop(0)
            return code, out.encode() if isinstance(out, str) else out, b""
        self.seam.answer = answer

    def take_snapshot(self):
        """What the container sees at its start: the files of the scratch folder, and whether the project folder itself was touched."""
        scratch = self.scratch()
        return {"files": sorted(str(p.relative_to(scratch)) for p in scratch.rglob("*") if p.is_file()),
                "harness": (scratch / "project" / cli_fuzz.GO_HARNESS_FILE).read_text() if (scratch / "project" / cli_fuzz.GO_HARNESS_FILE).exists() else None}

    def go(self, *extra, budget="20"):
        return self.fuzz("run", "--run", RUN, "--target", "cli:shopctl", "--lang", "go", "--budget", budget, *extra)

    def evidence(self, candidate):
        return json.loads((self.run_dir / candidate["evidence"][0]).read_text())

    def test_a_crash_needs_two_reproductions_and_reports_whether_it_was_minimized(self):
        self.script(go_failing_output(), 1, [(go_failing_output(), 1), (go_failing_output(), 1)])
        self.assertEqual(self.go(), 0, self.err.getvalue())
        result = self.results()[0]
        crash = result["crash"]
        self.assertEqual((result["status"], result["finished"]), ("ok", True))
        self.assertEqual((crash["minimized"], crash["reproductions"]), (True, {"passed": 2, "attempts": 2}))
        self.assertEqual(crash["first_frame"], "cmd/run.go:42")                                      # the first project frame; the harness file is skipped
        self.assertEqual(crash["signal"], "panic: runtime error: index out of range [N] with length N")
        self.assertEqual(crash["input_sha256"], hashlib.sha256(b"config\x00get\x00--count\x00\xff").hexdigest())
        self.assertEqual(crash["argv"][:3], ["config", "get", "--count"])
        self.assertEqual(crash["id"], cli_fuzz.crash_id(crash["input_sha256"], crash["signal"], crash["first_frame"]))
        done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
        self.assertEqual([(c["oracle"], c["reproductions"], c["severity"]) for c in done["candidates"]], [("fuzz-crash", {"passed": 2, "attempts": 2}, "high")])
        self.assertTrue(done["complete"])
        self.assertTrue(self.evidence(done["candidates"][0])["source"]["minimized"])                          # observed shrinking is shown in the evidence
        self.assertNotIn("not seen being minimized", done["candidates"][0]["actual"])
        # two identical reproductions are the gate: the same crash with no `minimizing` line in the output is a candidate that says so
        shutil.rmtree(str(self.run_dir / "cli/fuzz"))
        self.script(go_failing_output(minimizing=False), 1, [(go_failing_output(), 1), (go_failing_output(), 1)])
        self.assertEqual(self.go(), 0, self.err.getvalue())
        self.assertFalse(self.results()[0]["crash"]["minimized"])
        done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
        self.assertEqual(len(done["candidates"]), 1)
        self.assertFalse(self.evidence(done["candidates"][0])["source"]["minimized"])
        self.assertIn("not seen being minimized", done["candidates"][0]["actual"])
        self.assertIn("not minimized", " ".join(done["candidates"][0]["steps"]))
        # one reproduction that does not crash, or that crashes elsewhere: the crash is listed and is not a candidate
        for replays, passed in (([(go_failing_output(), 1), (GO_PASS, 0)], 1), ([(go_failing_output(), 1), (go_failing_output(frame="cmd/other.go:7"), 1)], 1), ([(GO_PASS, 0), (GO_PASS, 0)], 0)):
            shutil.rmtree(str(self.run_dir / "cli/fuzz"))
            self.script(go_failing_output(), 1, replays)
            self.assertEqual(self.go(), 4, self.err.getvalue())                                         # a crash that does not reproduce twice: the run stopped at it, so it is incomplete
            result = self.results()[0]
            self.assertEqual((result["status"], result["complete"]), ("incomplete", False))
            self.assertIn("reproduced %d of 2 times" % passed, result["why"])
            self.assertEqual(result["crash"]["reproductions"], {"passed": passed, "attempts": 2})
            done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
            self.assertEqual((done["candidates"], done["complete"], len(done["failed_runs"])), ([], False, 1), replays)
            self.assertTrue(any(o.get("not_reproduced") and "reproduced %d of 2" % passed in o["message"] for o in done["other"]))     # the note stays

    def test_the_importer_gates_on_reproductions_and_only_labels_minimized(self):                  # the importer reads the result file itself, whatever wrote it
        self.script(go_failing_output(), 1, [(go_failing_output(), 1), (go_failing_output(), 1)])
        self.go()
        path = self.run_dir / "cli/fuzz/results/1/result.json"
        original = json.loads(path.read_text())
        for minimized, passed, wanted in ((False, 2, 1), (True, 2, 1), (False, 1, 0), (True, 1, 0), (True, 0, 0)):
            document = json.loads(json.dumps(original))
            document["crash"]["minimized"] = minimized
            document["crash"]["reproductions"] = {"passed": passed, "attempts": 2}
            path.write_text(json.dumps(document))
            done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
            self.assertEqual(len(done["candidates"]), wanted, (minimized, passed))
            if wanted:
                self.assertEqual(self.evidence(done["candidates"][0])["source"]["minimized"], minimized)
            else:
                self.assertTrue(any("reproduced %d of 2" % passed in o["message"] for o in done["other"]))

    def sandbox_target(self, up):
        """The target says `network: sandbox`; `up` says whether the run's sandbox is up (its `env.json` names the two networks)."""
        (self.root / ".deep-qa/scope.yml").write_text(scope_text(binary=False, network="sandbox"))
        confirm_scope(self.root, RUN)
        scan, default = "qa-%s_qa_scan" % RUN, "qa-%s_default" % RUN
        if up:
            (self.run_dir / "env.json").write_text(json.dumps(env_json()), encoding="utf-8")
        return scan, default

    def test_fuzz_and_the_image_probe_never_join_the_sandbox_networks(self):       # fix round 1: `active-scan` with mutated inputs stays on `--network none` whatever the field says
        for up in (True, False):                                                    # the sandbox is not even needed: the fuzzer does not look at it
            with self.subTest(sandbox_up=up):
                shutil.rmtree(str(self.run_dir / "cli/fuzz"), ignore_errors=True)
                (self.run_dir / "env.json").unlink(missing_ok=True)
                self.seam.calls.clear()
                self.seen.clear()
                scan, default = self.sandbox_target(up)
                self.script(GO_PASS, 0, [])
                self.assertEqual(self.go(), 0, self.err.getvalue())
                calls = [c for c in self.seam.calls if c.get("words") is not None]
                self.assertIn(("version",), [c["words"] for c in calls])        # the image probe (`go version`) ran
                self.assertTrue(any(any(a.startswith("-fuzz=") for a in c["words"]) for c in calls))      # and so did the fuzz call
                for call in calls:
                    self.assertEqual([call["inner"][i + 1] for i, word in enumerate(call["inner"]) if word == "--network"], ["none"], call["words"])
                    for name in (scan, default):
                        self.assertNotIn(name, " ".join(call["argv"]))
                self.assertFalse([c for c in self.seam.calls if c["argv"][:3] == ["docker", "network", "inspect"]])      # nothing of the sandbox was even asked about

    def test_a_clean_run_is_a_result_with_no_crash_and_still_a_finished_one(self):
        self.script(GO_PASS, 0, [])
        self.assertEqual(self.go(), 0, self.err.getvalue())
        result = self.results()[0]
        self.assertEqual((result["status"], result["crash"], result["executions"], result["complete"]), ("ok", None, 90210, True))
        self.assertEqual(len([s for s in self.seen if any(a.startswith("-fuzz=") for a in s[1])]), 1)       # no replay without a crash
        done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
        self.assertEqual((done["candidates"], done["failed_runs"], done["complete"]), ([], [], True))

    def test_go_without_a_vendor_folder_or_a_toolchain_is_unsupported_with_a_hint(self):
        (self.root / "vendor/modules.txt").unlink()
        self.script(GO_PASS, 0, [])
        self.assertEqual(self.go(), 4)
        result = self.results()[0]
        self.assertEqual(result["status"], "unsupported")
        self.assertIn("go mod vendor", result["why"])
        self.assertIn("no network", result["why"])
        self.assertEqual(self.seen, [])                                                                 # nothing was started: the check is made on the host files, before Docker
        done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
        self.assertEqual(done["candidates"], [])
        self.assertTrue(any(o.get("unsupported") for o in done["other"]))
        self.assertEqual(done["failed_runs"], [])                                                       # a note, not a clean run and not a failure of a run that was made
        (self.root / "vendor/modules.txt").write_text("x\n")
        shutil.rmtree(str(self.run_dir / "cli/fuzz"))
        self.seam.answer = lambda words, n: (127, b"", b"")                                             # `go version` is not there: the engine could not start the program
        self.assertEqual(self.go(), 4)
        self.assertEqual(self.results()[0]["status"], "unsupported")
        self.assertIn("no go in the image", self.results()[0]["why"])
        self.assertFalse(any(a.startswith("-fuzz=") for words in self.seam.runs for a in words))             # the fuzz command was never started
        (self.root / ".deep-qa/scope.yml").write_text(scope_text(binary=True))                          # a binary target runs in debian-slim: no Go there, named in the reason
        confirm_scope(self.root, RUN)
        shutil.rmtree(str(self.run_dir / "cli/fuzz"))
        self.assertEqual(self.go(), 4)
        self.assertIn("binary target", self.results()[0]["why"])

    def test_the_go_harness_is_written_into_a_copy_not_into_the_project(self):
        (self.run_dir / "cli/tree.json").write_text(json.dumps(TREE))
        self.assertEqual(self.fuzz("corpus", "--run", RUN), 0, self.err.getvalue())
        self.script(GO_PASS, 0, [])
        before = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file() and ".deep-qa/runs" not in str(p))
        self.assertEqual(self.go(), 0, self.err.getvalue())
        after = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file() and ".deep-qa/runs" not in str(p))
        self.assertEqual(before, after)                                                                 # the project has no new file
        self.assertFalse(list(self.root.rglob(cli_fuzz.GO_HARNESS_FILE)))
        self.assertIn("project/" + cli_fuzz.GO_HARNESS_FILE, self.snapshot["files"])                    # it stood in the copy, in the scratch folder, while the container ran
        self.assertIn("func FuzzRun(f *testing.F)", self.snapshot["harness"])
        self.assertIn("cmd := rootCmd", self.snapshot["harness"])                                       # found: the one cobra root of the package
        self.assertTrue(any(f.startswith("project/testdata/fuzz/FuzzRun/" + cli_fuzz.GO_SEED_PREFIX) for f in self.snapshot["files"]))
        self.assertEqual(list(self.scratch().iterdir()), [])                                            # and it is gone afterwards
        self.assertIn("project/main.go", self.snapshot["files"])
        self.assertNotIn("project/.deep-qa", " ".join(self.snapshot["files"]))

    def test_fuzz_containers_have_no_network_and_a_wall_clock_timeout(self):
        self.script(go_failing_output(), 1, [(go_failing_output(), 1), (go_failing_output(), 1)])
        self.go(budget="45")
        fuzz_call = next(c for c in self.seam.calls if c.get("inner") and any(a.startswith("-fuzz=") for a in c["inner"]))
        inner = fuzz_call["inner"]
        self.assertEqual(inner[inner.index("--network") + 1], "none")
        for flag in ("--rm", "--read-only", "ALL", "no-new-privileges", "--pids-limit"):
            self.assertIn(flag, inner)
        self.assertEqual(sum(1 for i, a in enumerate(inner) if a == "-v" and inner[i + 1].endswith(":rw")), 1)       # the scratch folder is the one writable mount
        self.assertEqual(fuzz_call["cls"], "active-scan")
        argv = fuzz_call["argv"]
        self.assertGreaterEqual(int(argv[argv.index("--timeout") + 1]), 45)                                          # the guard stops the container: a wall-clock bound beyond the budget, never none
        self.assertEqual(int(argv[argv.index("--timeout") + 1]), 45 + int(cli_fuzz.BUILD_SLACK))
        words = self.entry_and_words(inner)[1]
        self.assertIn("-fuzztime=45s", words)
        self.assertIn("-fuzzminimizetime=%ds" % cli_fuzz.DEFAULT_MINIMIZE, words)                                    # PF-27: the Go flag is -fuzzminimizetime
        self.assertNotIn("-fuzzminimize", words)
        self.assertIn("-timeout=%ds" % (45 + cli_fuzz.DEFAULT_MINIMIZE + cli_fuzz.GO_TIMEOUT_MARGIN), words)         # an explicit `go test` timeout tied to the budget: the 10 minute default cannot cut a longer budget
        self.assertLess(45 + cli_fuzz.DEFAULT_MINIMIZE + cli_fuzz.GO_TIMEOUT_MARGIN, int(argv[argv.index("--timeout") + 1]))      # and it ends before the guard stops the container
        replay = [c for c in self.seam.calls if c.get("inner") and any(a.startswith("-run=FuzzRun/crash-0") for a in c["inner"])][0]
        self.assertTrue(any(a.startswith("-timeout=") for a in replay["inner"]))
        for call in self.seam.calls:                                                                                 # every container of the run, the replays too
            if call.get("inner"):
                self.assertEqual(call["inner"][call["inner"].index("--network") + 1], "none")
        self.assertEqual(self.go(budget="9"), 2)                                                                     # the budget is bounded on both sides
        self.assertEqual(self.go(budget="3601"), 2)

    def test_real_fuzz_argv_goes_through_the_real_reader_and_the_real_gate(self):
        """A fuzz driver is not in the guard's table: `go test -fuzz` reads None, so the declaration of the wrapper is the control (the trust gap the README names). The gate still holds that declaration to the
        scope: a target that does not allow `active-scan` refuses it, and the wrapper declares nothing lower."""
        self.script(GO_PASS, 0, [])
        self.seam.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        self.assertEqual(self.go(), 0, self.err.getvalue())
        call = next(c for c in self.seam.calls if c.get("inner") and any(a.startswith("-fuzz=") for a in c["inner"]))
        self.assertEqual(call["cls"], "active-scan")
        self.assertIsNone(tools.required_class(call["inner"]))
        self.assertIsNone(qa_guard._gate(self.seam.judge, call["inner"], "cli:shopctl", "active-scan")[0])           # the real gate lets the declared class through
        self.assertEqual(self.results()[0]["status"], "ok")
        self.assertIsNone(qa_guard._gate(self.seam.judge, call["inner"], "cli:shopctl", "observe")[0])            # the trust gap, stated: nothing reads the command, so a lower declaration passes too
        # the python driver: a script of the scratch folder behind `python3`
        words = ["docker", "run", "--rm", "--entrypoint=python3", "sha256:" + "ab" * 32, "/scratch/" + cli_fuzz.PY_HARNESS_FILE]
        self.assertIsNone(tools.required_class(words))
        self.assertIsNone(qa_guard._gate(self.seam.judge, words, "cli:shopctl", "active-scan")[0])
        for argv in (["cargo", "fuzz", "run", "target"], ["go", "test", "-fuzz=FuzzRun", "./..."]):                  # the other fuzz drivers: not read either, so the wrapper's `active-scan` is all there is
            self.assertIsNone(tools.required_class(argv), argv)

    def test_the_fuzz_output_goes_through_termtext_and_importkit(self):                              # PF-28
        hostile = ESC + "]52;c;" + "QUJD" + BEL                                                     # joined here: an OSC 52 clipboard write, made at run time
        out = go_failing_output().replace("index out of range", "index " + hostile + "out of range")
        self.script(out, 1, [(out, 1), (out, 1)])
        self.assertEqual(self.go(), 0, self.err.getvalue())
        text = (self.run_dir / "cli/fuzz/results/1/result.json").read_text()
        for forbidden in (ESC, BEL, "QUJD" + BEL):
            self.assertNotIn(forbidden, text)
        result = json.loads(text)
        self.assertGreaterEqual(result["counts"].get("osc52_write", 0), 1)                         # what the sanitizer removed is counted, not shown
        self.assertIn("<OSC52", result["crash"]["excerpt"])
        raw = (self.run_dir / "cli/quarantine/fuzz-1.raw")
        self.assertIn(hostile.encode(), raw.read_bytes())                                          # the raw bytes are only here
        self.assertEqual(stat.S_IMODE(raw.stat().st_mode), 0o600)
        self.assertNotIn(raw.name, self.out.getvalue())
        # the signature is read from the cleaned text: the escape does not split it into another crash
        self.assertEqual(result["crash"]["first_frame"], "cmd/run.go:42")

    def test_a_secret_value_in_the_output_is_masked_in_the_result(self):
        token = "ab12cd34" + "ef56gh78ij90kl"                                                      # joined here: a value after a secret-sounding name
        out = go_failing_output().replace("index out of range", "token=" + token + " out of range")
        self.script(out, 1, [(out, 1), (out, 1)])
        self.go()
        self.assertNotIn(token, (self.run_dir / "cli/fuzz/results/1/result.json").read_text())

    def test_a_run_that_did_not_finish_or_whose_output_cannot_be_read_is_incomplete_never_clean(self):
        cases = {"timeout": (b"fuzz: elapsed: 5s, execs: 10 (2/sec), new interesting: 0 (total: 1)\n", 124), "empty output": (b"", 0), "no pass line": (b"fuzz: elapsed: 5s, execs: 10 (2/sec)\n", 0),
                 "no execution count": (b"PASS\nok\n", 0), "build failed": (b"# example.test/shopctl\ncmd/run.go:3:1: syntax error\nFAIL\texample.test/shopctl [build failed]\n", 1),
                 "too large": (b"x" * (cli_fuzz.OUT_LIMIT + 1), 143)}
        for label, (out, code) in cases.items():
            shutil.rmtree(str(self.run_dir / "cli/fuzz"), ignore_errors=True)
            self.script(out, code if code != 1 else 2, [])
            self.assertEqual(self.go(), 4, label)
            result = self.results()[0]
            self.assertEqual((result["status"], result["complete"], result["finished"]), ("incomplete", False, False), label)
            self.assertIsNone(result["crash"], label)
            done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
            self.assertEqual((done["candidates"], done["complete"]), ([], False), label)                  # not clean: the importer lists it as a failed run
            self.assertEqual(len(done["failed_runs"]), 1, label)

    def test_a_failing_input_file_that_cannot_be_read_makes_the_run_incomplete(self):
        self.script(go_failing_output(), 1, [], blob=b"x")
        real = cli_fuzz.go_harvest

        def broken(plan):
            return lambda ctx: {"inputs": {}}
        with mock.patch.object(cli_fuzz, "go_harvest", broken):
            self.assertEqual(self.go(), 4)
        self.assertEqual(self.results()[0]["status"], "incomplete")
        self.assertIn("failing input", self.results()[0]["why"])
        self.assertIsNone(self.results()[0]["crash"])

    def test_a_container_that_is_not_confirmed_gone_is_not_cleaned_and_is_never_read(self):
        self.script(go_failing_output(), 1, [])
        self.seam.rm_code = 1
        self.assertEqual(self.go(), 4)
        result = self.results()[0]
        self.assertIn(result["status"], ("not_cleaned", "unsupported", "incomplete"))
        self.assertIsNone(result["crash"])
        self.assertFalse(result["complete"])

    def test_minimized_is_what_the_driver_said_and_never_assumed(self):
        self.script(go_failing_output(minimizing=False), 1, [(go_failing_output(), 1), (go_failing_output(), 1)])
        self.assertEqual(self.go(), 0, self.err.getvalue())
        crash = self.results()[0]["crash"]
        self.assertEqual((crash["minimized"], crash["reproductions"]), (False, {"passed": 2, "attempts": 2}))                    # reproduced twice, and nobody saw it minimized: a label, not a gate
        done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
        self.assertEqual(len(done["candidates"]), 1)
        self.assertTrue(cli_fuzz.parse_go_output(go_failing_output(), 1).minimized)
        self.assertFalse(cli_fuzz.parse_go_output(go_failing_output(minimizing=False), 1).minimized)
        shutil.rmtree(str(self.run_dir / "cli/fuzz"))
        self.script(go_failing_output(), 1, [(go_failing_output(), 1), (go_failing_output(), 1)])
        self.go()
        self.assertTrue(self.results()[0]["crash"]["minimized"])

    def seeded(self):
        (self.run_dir / "cli/tree.json").write_text(json.dumps(TREE))
        self.assertEqual(self.fuzz("corpus", "--run", RUN), 0, self.err.getvalue())
        return [cli_fuzz.words_blob(s.argv) for s in cli_fuzz.load_seeds(self.run_dir) if s.stdin is None]

    def test_a_seed_that_fails_the_seed_corpus_is_a_crash_replayed_twice_and_not_minimized(self):
        blobs = self.seeded()
        self.assertGreater(len(blobs), 5)
        for name, index in ((cli_fuzz.GO_SEED_PREFIX + "003", 3), (cli_fuzz.GO_SEED_PREFIX + "000", 0)):                     # the files the harness wrote
            shutil.rmtree(str(self.run_dir / "cli/fuzz/results"), ignore_errors=True)
            out = go_seed_output(name)
            self.script(out, 1, [(out, 1), (out, 1)], write=False)
            self.assertEqual(self.go(), 0, (name, self.err.getvalue()))
            result = self.results()[0]
            crash = result["crash"]
            self.assertEqual((result["status"], result["complete"]), ("ok", True), name)
            self.assertEqual(crash["input_sha256"], hashlib.sha256(blobs[index]).hexdigest(), name)             # the N-th seed the harness wrote
            self.assertEqual(crash["argv"], [cli_fuzz.termtext.clean(w, limit=200).text for w in cli_fuzz.blob_words(blobs[index])], name)
            self.assertEqual((crash["minimized"], crash["reproductions"], crash["first_frame"]), (False, {"passed": 2, "attempts": 2}, "cmd/run.go:42"), name)
            done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
            self.assertEqual([c["oracle"] for c in done["candidates"]], ["fuzz-crash"], name)
            self.assertFalse(self.evidence(done["candidates"][0])["source"]["minimized"])
            replays = [c for c in self.seam.calls if c.get("inner") and any(a.startswith("-run=FuzzRun/crash-0") for a in c["inner"])]
            self.assertTrue(replays)
            self.seam.calls.clear()
        # a seed that fails once and not in its replay is incomplete and listed, never a candidate
        shutil.rmtree(str(self.run_dir / "cli/fuzz/results"), ignore_errors=True)
        out = go_seed_output(cli_fuzz.GO_SEED_PREFIX + "001")
        self.script(out, 1, [(out, 1), (GO_PASS, 0)], write=False)
        self.go()
        self.assertEqual(self.results()[0]["crash"]["reproductions"], {"passed": 1, "attempts": 2})
        self.assertEqual(self.results()[0]["status"], "incomplete")
        self.assertEqual(cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)["candidates"], [])

    def test_a_corpus_file_of_the_harness_that_is_already_there_stops_the_stage_so_that_no_seed_name_is_misread(self):
        self.seeded()
        (self.root / "testdata/fuzz/FuzzRun").mkdir(parents=True)
        (self.root / "testdata/fuzz/FuzzRun" / (cli_fuzz.GO_SEED_PREFIX + "000")).write_text("go test fuzz v1\n[]byte(\"x\")\n")
        self.script(GO_PASS, 0, [])
        self.assertEqual(self.go(), 4)
        result = self.results()[0]
        self.assertEqual((result["status"], result["complete"]), ("failed", False))
        self.assertIn("already there", result["why"])
        self.assertEqual(self.seen, [("go", ("version",))])                                              # only the probe ran: the fuzz container never started

    def forged_seed(self, index):
        """A line the target itself could print: joined here from fragments."""
        return "failure while testing seed corpus entry: " + "FuzzRun/" + cli_fuzz.GO_SEED_PREFIX + "%03d" % index + "\n"

    def test_a_seed_line_the_target_printed_cannot_hide_the_real_failure_or_make_an_incomplete_run_complete(self):
        blobs = self.seeded()
        # 1. a forged line before the real one: two distinct names, neither is picked, the run is incomplete
        real = go_seed_output(cli_fuzz.GO_SEED_PREFIX + "003")
        out = self.forged_seed(0) + real
        report = cli_fuzz.parse_go_output(out, 1)
        self.assertEqual((report.finished, report.seed_index), (False, None))
        self.script(out, 1, [(real, 1), (real, 1)], write=False)
        self.assertEqual(self.go(), 4)
        result = self.results()[0]
        self.assertEqual((result["status"], result["complete"], result["crash"]), ("incomplete", False, None))
        self.assertIn(cli_fuzz.GO_SEED_PREFIX + "000", result["why"])                                              # the note names both
        self.assertIn(cli_fuzz.GO_SEED_PREFIX + "003", result["why"])
        self.assertEqual(len([w for e, w in self.seen if any(a.startswith("-run=FuzzRun/crash-0") for a in w)]), 0)   # and nothing was replayed under a guessed name
        # 2. a forged line and the panic of a real Go test timeout (exit 1, no failing input): it used to read as a finished, complete run
        shutil.rmtree(str(self.run_dir / "cli/fuzz/results"))
        timeout = ("fuzz: elapsed: 3s, execs: 4821 (1607/sec), new interesting: 4 (total: 7)\n" + self.forged_seed(0) +
                   "panic: test timed out after 10m0s\n\trunning tests:\n\t\tFuzzRun (10m0s)\n\ngoroutine 9 [running]:\n\t%s/cmd/run.go:42 +0x1d\nFAIL\texample.test/shopctl\t600.0s\n" % cli_fuzz.PROJECT_DIR)
        self.assertTrue(cli_fuzz.parse_go_output(timeout, 1).finished)                                             # the parser reads what it is given...
        self.script(timeout, 1, [(GO_PASS, 0), (GO_PASS, 0)], write=False)
        self.assertEqual(self.go(), 4)                                                                             # ...and the run does not call it complete: seed 0 replays clean
        result = self.results()[0]
        self.assertEqual((result["status"], result["complete"]), ("incomplete", False))
        self.assertEqual(result["crash"]["reproductions"], {"passed": 0, "attempts": 2})
        self.assertIn("reproduced 0 of 2", result["why"])
        done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
        self.assertEqual((done["candidates"], done["complete"]), ([], False))
        # 3. a failing-input line the target printed over a corpus file it wrote
        shutil.rmtree(str(self.run_dir / "cli/fuzz/results"))
        forged = "fuzz: elapsed: 3s, execs: 10 (3/sec)\n" + "Failing input written to " + "testdata/fuzz/FuzzRun/" + "forged-0001\n" + "panic: test timed out after 10m0s\nFAIL\n"
        self.script(forged, 1, [(GO_PASS, 0), (GO_PASS, 0)], name="forged-0001")
        self.assertEqual(self.go(), 4)
        result = self.results()[0]
        self.assertEqual((result["status"], result["complete"], result["crash"]["reproductions"]), ("incomplete", False, {"passed": 0, "attempts": 2}))
        self.assertEqual(cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)["candidates"], [])
        # 4. two failing-input names: not read
        both = forged + "Failing input written to " + "testdata/fuzz/FuzzRun/" + "a1b2c3d4e5f60718\n"
        report = cli_fuzz.parse_go_output(both, 1)
        self.assertEqual((report.finished, report.input_name), (False, None))
        self.assertIn("more than one failing input", report.problem)
        # 5. a real crash with a forged line next to it that names the same seed is still one crash
        real_again = real + self.forged_seed(3)
        self.assertEqual(cli_fuzz.parse_go_output(real_again, 1).seed_index, 3)
        # 6. the same crash that reproduces is complete and a candidate: the rule does not punish a real crash
        shutil.rmtree(str(self.run_dir / "cli/fuzz/results"))
        self.script(real, 1, [(real, 1), (real, 1)], write=False)
        self.assertEqual(self.go(), 0, self.err.getvalue())
        self.assertEqual(len(cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)["candidates"]), 1)

    def test_a_seed_failure_that_cannot_be_mapped_or_read_is_incomplete_never_a_build_failure_and_never_clean(self):
        blobs = self.seeded()
        cases = {"index past the seeds": go_seed_output(cli_fuzz.GO_SEED_PREFIX + "%03d" % (len(blobs) + 5)), "the f.Add spelling": go_seed_output("seed#1"), "not three digits": go_seed_output(cli_fuzz.GO_SEED_PREFIX + "1"), "file past the seeds": go_seed_output(cli_fuzz.GO_SEED_PREFIX + "%03d" % (len(blobs) + 1)),
                 "a name of the project's own": go_seed_output("their-corpus-file"), "a name that is not a seed": go_seed_output("seed-001"), "no panic line": go_seed_output(cli_fuzz.GO_SEED_PREFIX + "001", reading=False)}
        for label, out in cases.items():
            shutil.rmtree(str(self.run_dir / "cli/fuzz/results"), ignore_errors=True)
            self.script(out, 1, [], write=False)
            self.assertEqual(self.go(), 4, label)
            result = self.results()[0]
            self.assertEqual((result["status"], result["complete"], result["crash"]), ("incomplete", False, None), label)
            self.assertIn("seed corpus entry", result["why"], label)
            self.assertNotIn("build", result["why"].lower(), label)                                         # it is not the build failure that would hide it
            done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
            self.assertEqual((done["candidates"], done["complete"], len(done["failed_runs"])), ([], False, 1), label)

    def test_a_seed_failure_is_read_from_the_output_and_a_build_failure_still_is_one(self):
        report = cli_fuzz.parse_go_output(go_seed_output(cli_fuzz.GO_SEED_PREFIX + "007"), 1)
        self.assertEqual((report.finished, report.seed_index, report.seed_name, report.input_name, report.minimized), (True, 7, "FuzzRun/" + cli_fuzz.GO_SEED_PREFIX + "007", None, False))
        self.assertEqual((report.signal, report.first_frame), ("panic: runtime error: index out of range [N] with length N", "cmd/run.go:42"))
        self.assertEqual(cli_fuzz.parse_go_output(go_seed_output(cli_fuzz.GO_SEED_PREFIX + "004"), 1).seed_index, 4)
        self.assertEqual(cli_fuzz.parse_go_output(go_seed_output(cli_fuzz.GO_SEED_PREFIX + "1000"), 1).seed_index, 1000)                # more than three digits is what `%03d` writes for 1000
        arabic = "".join(chr(c) for c in (0x663,))                                                                                     # joined here: an Arabic-Indic digit three, which `\d` takes for a digit
        for odd in ("odd", "seed#4", "seed#03", "seed#3", cli_fuzz.GO_SEED_PREFIX + "7", cli_fuzz.GO_SEED_PREFIX + "0007", cli_fuzz.GO_SEED_PREFIX + "03", cli_fuzz.GO_SEED_PREFIX + arabic, cli_fuzz.GO_SEED_PREFIX + "003x",
                    cli_fuzz.GO_SEED_PREFIX + "-3", "seed-003", cli_fuzz.GO_SEED_PREFIX.upper() + "003"):                             # only the exact name the stage wrote maps to a seed
            report = cli_fuzz.parse_go_output(go_seed_output(odd), 1)
            self.assertIsNone(report.seed_index, odd)
            verdict = cli_fuzz.judge_go(cli_cmd.Outcome("ok", 1, go_seed_output(odd).encode(), b""), [b"a"] * 20)
            self.assertEqual((verdict.status, verdict.finished, verdict.blob), ("incomplete", False, None), odd)
        build = "# example.test/shopctl\ncmd/run.go:3:1: syntax error\nFAIL\texample.test/shopctl [build failed]\n"
        report = cli_fuzz.parse_go_output(build, 1)
        self.assertEqual((report.finished, report.build_failed, report.seed_name), (False, True, None))
        both = go_seed_output(cli_fuzz.GO_SEED_PREFIX + "001") + "    Failing input written to testdata/fuzz/FuzzRun/a1b2c3d4e5f60718\n"
        self.assertEqual(cli_fuzz.parse_go_output(both, 1).input_name, "a1b2c3d4e5f60718")                   # a real failing input file wins
        verdict = cli_fuzz.judge_go(cli_cmd.Outcome("ok", 1, go_seed_output(cli_fuzz.GO_SEED_PREFIX + "001").encode(), b""), [b"a\x00b", b"c\x00d"])
        self.assertEqual((verdict.finished, verdict.blob, verdict.argv, verdict.minimized), (True, b"c\x00d", ["c", "d"], False))
        verdict = cli_fuzz.judge_go(cli_cmd.Outcome("ok", 1, go_seed_output(cli_fuzz.GO_SEED_PREFIX + "001").encode(), b""), [b"a"])
        self.assertEqual((verdict.finished, verdict.status), (False, "incomplete"))

    def test_the_not_minimized_label_is_in_the_title_the_reports_show_and_the_id_does_not_depend_on_it(self):
        import findings
        titles, ids, keys = {}, {}, {}
        for minimized in (True, False):
            shutil.rmtree(str(self.run_dir / "cli/fuzz"), ignore_errors=True)
            self.script(go_failing_output(minimizing=minimized), 1, [(go_failing_output(), 1), (go_failing_output(), 1)])
            self.assertEqual(self.go(), 0, self.err.getvalue())
            done = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)
            (candidate,) = done["candidates"]
            titles[minimized], ids[minimized] = candidate["title"], candidate["id"]
            finding = findings.normalize(findings.from_candidate(candidate, confidence="high", oracle_level=1, reproductions=2))        # what the report tables read
            self.assertEqual(finding["title"], candidate["title"])
            keys[minimized] = finding["dedup_key"]
        self.assertTrue(titles[False].endswith(" (not minimized)"), titles[False])
        self.assertNotIn("not minimized", titles[True])
        self.assertLessEqual(len(titles[False]), cli_results.TITLE_CHARS)
        self.assertEqual(ids[True], ids[False])                                                                  # the same crash is the same finding, minimized or not
        self.assertEqual(keys[True], keys[False])
        shutil.rmtree(str(self.run_dir / "cli/fuzz"), ignore_errors=True)
        self.script(go_failing_output(panic="x" * 400, minimizing=False), 1, [(go_failing_output(panic="x" * 400), 1), (go_failing_output(panic="x" * 400), 1)])
        self.assertEqual(self.go(), 0, self.err.getvalue())
        (candidate,) = cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)["candidates"]
        self.assertTrue(candidate["title"].endswith(" (not minimized)"), candidate["title"])                       # a long signal is cut, the label is not

    def test_a_python_process_that_died_after_a_failure_was_recorded_is_replayed_and_stays_incomplete(self):
        class Run(FuzzBase):
            def runTest(inner):
                crash = {"argv": ["boom", ""], "type": "ValueError", "message": "bad", "frame": "cmd/app.py:2:main", "failures": 1}
                for label, code, replay_crashes, wanted in (("oom kill", 137, True, 1), ("os._exit", 3, True, 1), ("wall clock", 124, True, 1), ("not reproduced", 137, False, 0)):
                    shutil.rmtree(str(inner.run_dir / "cli/fuzz"), ignore_errors=True)
                    replays = []

                    def answer(words, n, code=code, replay_crashes=replay_crashes):
                        entry, args = inner.entry_and_words(inner.seam.calls[-1]["inner"])
                        if (entry, args) == ("python3", ("--version",)):
                            return 0, b"Python 3.12.4\n", b""
                        scratch = inner.scratch()
                        if (scratch / "replay.json").exists():
                            replays.append(json.loads((scratch / "replay.json").read_text())["argv"])
                            (scratch / "result.json").write_text(json.dumps({"finished": True, "replay": True, "examples": 1, "crashed": replay_crashes}))
                            if replay_crashes:
                                (scratch / "crash.json").write_text(json.dumps(crash))
                            return 0, b"", b""
                        (scratch / "crash.json").write_text(json.dumps(crash))                                   # recorded, then the process died: there is no result.json
                        return code, b"", b""
                    inner.seam.answer = answer
                    self.assertEqual(inner.fuzz("run", "--run", RUN, "--lang", "python", "--main", "cmd/app.py", "--budget", "15"), 4, label)
                    result = inner.results()[0]
                    self.assertEqual((result["status"], result["complete"]), ("incomplete", False), label)
                    self.assertEqual(replays, [["boom", ""]] * 2, label)                                        # the recorded failure was replayed twice, exactly
                    self.assertEqual(result["crash"]["reproductions"], {"passed": 2 if replay_crashes else 0, "attempts": 2}, label)
                    done = cli_results.candidates(inner.run_dir / "cli", run_dir=inner.run_dir)
                    self.assertEqual(len(done["candidates"]), wanted, label)                                    # 2 of 2 is a candidate although the run is incomplete
                    self.assertEqual((done["complete"], len(done["failed_runs"])), (False, 1), label)
                    if wanted:
                        self.assertFalse(json.loads((inner.run_dir / done["candidates"][0]["evidence"][0]).read_text())["source"]["minimized"])        # one recorded failure: never shrunk, and the label says so
        case = Run()
        case.setUp()
        try:
            case.runTest()
        finally:
            case.doCleanups()

    def test_the_documentation_says_what_the_code_does(self):
        text = (Path(cli_fuzz.__file__).resolve().parents[1] / "references" / "fuzz.md").read_text()
        self.assertNotIn("FuzzRun/seed-NNN", text)
        self.assertIn("deepqa-seed-NNN", text)
        self.assertNotIn("seed#N", text)                                                                          # the harness writes no f.Add seeds
        self.assertRegex(text, r"(?s)runs in the process of the target.*forge `result\.json`, `crash\.json` and the failure count")      # the limit of a Python target in the harness's own process, said plainly
        self.assertNotIn("the minimized input", cli_fuzz.reproduce.__doc__)
        self.assertIn("makes the run incomplete", text)

    def test_a_probe_that_failed_for_another_reason_than_a_missing_program_is_incomplete_not_unsupported(self):
        for code, status, hint in ((127, "unsupported", "no go in the image"), (126, "unsupported", "no go in the image"), (123, "incomplete", "did not finish"), (125, "incomplete", "did not finish"), (124, "incomplete", "did not finish")):
            shutil.rmtree(str(self.run_dir / "cli/fuzz"), ignore_errors=True)
            self.seam.answer = lambda words, n, code=code: (code, b"", b'{"reason": "x"}\n' if code == 125 else b"")
            self.assertEqual(self.go(), 4, code)
            result = self.results()[0]
            self.assertEqual(result["status"], status, code)
            self.assertIn(hint, result["why"], code)
            self.assertEqual(self.seam.runs[-1], ("version",), code)                                                              # only the probe ran
            self.seam.runs.clear()

    def test_the_stage_hands_every_folder_and_file_to_the_container_user_and_keeps_them_private(self):
        (self.root / ".env").write_text("A=1\n")
        os.chmod(self.root / ".env", 0o600)
        os.chmod(self.root / "main.go", 0o644)
        (self.root / "run.sh").write_text("#!/bin/sh\n")
        os.chmod(self.root / "run.sh", 0o755)
        (self.root / "cmd").mkdir(exist_ok=True)
        os.chmod(self.root / "cmd", 0o755)
        (self.run_dir / "cli/scratch").mkdir(parents=True, exist_ok=True)
        os.chmod(self.run_dir / "cli/scratch", 0o777)                                                  # a scratch folder that is already there and too open
        (self.run_dir / "cli/tree.json").write_text(json.dumps(TREE))
        self.assertEqual(self.fuzz("corpus", "--run", RUN), 0)
        self.script(GO_PASS, 0, [])
        handed = []
        taken = {}
        real_answer = self.seam.answer

        def answer(words, n):
            scratch = self.scratch()
            if any(a.startswith("-fuzz=") for a in words):
                for path in [scratch] + sorted(scratch.rglob("*")):
                    info = os.lstat(path)
                    taken[str(path.relative_to(scratch))] = (info.st_ino, stat.S_IMODE(info.st_mode), stat.S_ISDIR(info.st_mode))
            return real_answer(words, n)
        self.seam.answer = answer
        with mock.patch.object(cli_cmd, "scratch_owner", lambda: tuple(int(x) for x in provision.unprivileged_user().split(":"))), \
                mock.patch.object(os, "fchown", lambda fd, uid, gid: handed.append((os.fstat(fd).st_ino, uid, gid))):
            self.assertEqual(self.go(), 0, self.err.getvalue())
        uid, gid = (int(x) for x in provision.unprivileged_user().split(":"))
        owned = {ino for ino, u, g in handed if (u, g) == (uid, gid)}
        self.assertEqual(len(handed), len([h for h in handed if (h[1], h[2]) == (uid, gid)]))
        self.assertEqual(taken["."][1], 0o700)                                                         # the scratch folder was narrowed, not only created with a mode
        self.assertGreater(len(taken), 10)
        for name, (ino, mode, is_dir) in taken.items():
            if name == "." and os.geteuid() != 0:                                                       # the scratch folder itself is `hand_over`'s: a caller that is not root made it and is the container user already
                self.assertNotIn(ino, owned, name)
            else:
                self.assertIn(ino, owned, name)                                                            # every folder and file went to the container user, by descriptor
            self.assertEqual(mode & 0o077, 0, name)                                                    # no bit for group or other anywhere
            self.assertEqual(mode, 0o700 if is_dir or name in ("project/run.sh", "project/dist/shopctl") else 0o600, name)       # folders 0700; files 0600, 0700 where the source had an execute bit
        self.assertEqual(taken["project/.env"][1], 0o600)                                              # a private file stays private
        self.assertEqual(taken["project/run.sh"][1], 0o700)                                            # the execute bit of the owner only
        self.assertEqual(taken["project/main.go"][1], 0o600)
        self.assertEqual(taken["project/cmd"][1], 0o700)
        self.assertEqual(taken["project/" + cli_fuzz.GO_HARNESS_FILE][1], 0o600)                       # what the plugin wrote itself is private too
        handed.clear()
        shutil.rmtree(str(self.run_dir / "cli/fuzz"))
        self.script(GO_PASS, 0, [])
        with mock.patch.object(cli_cmd, "scratch_owner", lambda: None), mock.patch.object(os, "fchown", lambda fd, u, g: handed.append((os.fstat(fd).st_ino, u, g))):
            self.assertEqual(self.go(), 0, self.err.getvalue())
        inside = {ino for name, (ino, _m, _d) in taken.items() if name != "."}
        self.assertEqual([h for h in handed if h[0] in inside], [])                                    # a caller that is not root already is the container user: nothing in the scratch folder is chowned

    def test_dry_run_prints_the_guard_commands_and_changes_nothing(self):
        self.assertEqual(self.go("--dry-run"), 0, self.err.getvalue())
        printed = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertGreaterEqual(len(printed), 2)                                                         # the toolchain probe and the fuzz command
        self.assertEqual([p[p.index("--class") + 1] for p in printed], ["observe", "active-scan"])
        self.assertEqual(self.seam.runs, [])
        self.assertFalse((self.run_dir / "cli/fuzz").exists())
        self.assertFalse((self.run_dir / "cli/scratch").exists())
        self.assertEqual(self.notes, [])


class LiveRecordings(unittest.TestCase):
    """What Go 1.27.4 printed for the live Cobra fixture (task 19, `tests/fixtures/cli/live/`)."""

    def test_the_real_output_of_a_failing_seed_names_the_seed_and_the_panic(self):
        text = (FIXTURES / "cli/live/go-fuzz-output-seed-failure.txt").read_text()                # Go 1.27.4: `greet ""` is a boundary seed and Go failed it while it gathered the baseline coverage
        self.assertIn("failure while testing seed corpus entry: FuzzRun/deepqa-seed-", text)
        report = cli_fuzz.parse_go_output(text, 1)
        self.assertEqual((report.finished, report.problem, report.input_name), (True, "", None))
        self.assertRegex(report.seed_name, r"^FuzzRun/deepqa-seed-\d{3}$")                         # the name the harness wrote, three ASCII digits
        self.assertEqual(report.seed_index, int(report.seed_name[-3:]))
        self.assertEqual(report.signal, "panic: runtime error: slice bounds out of range [:N] with length N")
        self.assertEqual(report.first_frame, "main.go:27")

    def test_the_real_output_of_a_crash_found_while_fuzzing_names_the_failing_input(self):
        text = (FIXTURES / "cli/live/go-fuzz-output-failing-input.txt").read_text()              # the same crash, found by the fuzzer in the first seconds
        report = cli_fuzz.parse_go_output(text, 1)
        self.assertEqual((report.finished, report.problem, report.seed_name), (True, "", None))
        self.assertRegex(report.input_name, r"^[0-9a-f]{16}$")
        self.assertEqual(report.signal, "panic: runtime error: slice bounds out of range [:N] with length N")
        self.assertEqual(report.first_frame, "main.go:27")
        self.assertGreater(report.executions, 1000)

    def test_the_real_fuzz_progress_lines_give_the_execution_count(self):
        text = "fuzz: elapsed: 3s, execs: 50019 (16669/sec), new interesting: 94 (total: 123)\nfuzz: elapsed: 8s, execs: 86389 (5882/sec), new interesting: 110 (total: 139)\n--- FAIL: FuzzRun (8.12s)\n    Failing input written to testdata/fuzz/FuzzRun/1d4ada0a6f90e5c0\n"   # the lines of an earlier recorded run (Go 1.27.4)
        report = cli_fuzz.parse_go_output(text, 1)
        self.assertEqual((report.finished, report.executions, report.input_name), (True, 86389, "1d4ada0a6f90e5c0"))

    def test_a_replay_that_goes_through_testing_says_recovered_and_is_the_same_crash(self):
        replay = (FIXTURES / "cli/live/go-replay-recovered-panic.txt").read_text()
        line = cli_fuzz._GO_PANIC_RE.search(replay).group(1)
        self.assertIn("[recovered, repanicked]", line)                                          # Go 1.27.4 appends it when the panic passes through `testing.tRunner`
        fuzzed = cli_fuzz._GO_PANIC_RE.search((FIXTURES / "cli/live/go-fuzz-output-seed-failure.txt").read_text()).group(1)
        self.assertNotIn("recovered", fuzzed)
        self.assertEqual(cli_fuzz.go_signal(line), cli_fuzz.go_signal(fuzzed))                   # without this the replay "crashed differently" and no crash was ever confirmed
        self.assertIn("--- FAIL: FuzzRun/crash-0", replay)                                         # the name the replay runs: the plugin's own harness on the same program, `-run=FuzzRun/crash-0`
        def first_frame(text, start):
            for frame in cli_fuzz._GO_FRAME_RE.finditer(text, start):
                rel = frame.group(1)[len(cli_fuzz.PROJECT_DIR) + 1:]
                if rel.rsplit("/", 1)[-1] != cli_fuzz.GO_HARNESS_FILE and not rel.startswith("vendor/"):
                    return "%s:%s" % (rel, frame.group(2))
            return "-"
        fuzz_text = (FIXTURES / "cli/live/go-fuzz-output-seed-failure.txt").read_text()
        replay_match, fuzz_match = cli_fuzz._GO_PANIC_RE.search(replay), cli_fuzz._GO_PANIC_RE.search(fuzz_text)
        frames = (first_frame(fuzz_text, fuzz_match.end()), first_frame(replay, replay_match.end()))
        self.assertEqual(frames, ("main.go:27", "main.go:27"))
        ids = [cli_fuzz.crash_id("same-input", cli_fuzz.go_signal(m.group(1)), frame) for m, frame in ((fuzz_match, frames[0]), (replay_match, frames[1]))]
        self.assertEqual(ids[0], ids[1])                                                          # the whole identity (signal and first frame) of the fuzz run and of its replay is one
        self.assertEqual(cli_fuzz.go_signal("panic: boom [recovered]"), "panic: boom")
        self.assertEqual(cli_fuzz.go_signal("panic: [recovered] in the middle"), "panic: [recovered] in the middle")        # only the suffix is cut


class HostileGoLines(unittest.TestCase):
    """The panic line is the target's own output: cutting its `[recovered]` tail reads it in linear time (a regex that scanned from every space took 2 s for 40,000 spaces and minutes at the 400 KiB limit)."""

    @staticmethod
    def best(call, argument, rounds=3):
        times = []
        for _ in range(rounds):
            began = time.perf_counter()
            call(argument)
            times.append(time.perf_counter() - began)
        return min(times)

    def test_a_line_of_spaces_or_of_unclosed_markers_is_cut_in_linear_time(self):
        for build in (lambda n: "panic: x" + " " * n + "y", lambda n: "panic: x" + " [recovered" * n, lambda n: "panic: x" + "[recovered" + " " * n,
                      lambda n: "panic: x [recovered" + "[" * n):
            small, large = build(5000), build(20000)                                        # four times more: 4x when linear, 16x when quadratic
            one = self.best(cli_fuzz._cut_recovered, small)
            four = self.best(cli_fuzz._cut_recovered, large)
            self.assertLessEqual(four, 9 * max(one, 0.002), (one, four))
        self.assertLess(self.best(cli_fuzz._cut_recovered, "panic: x" + " " * 200000 + "y", 1), 1.0)                 # 200,000 spaces
        self.assertLess(self.best(cli_fuzz._cut_recovered, "panic: x" + " [recovered" * 20000, 1), 1.0)               # 20,000 repeats

    def test_the_cut_keeps_what_it_always_kept_and_the_old_pattern_would_have_failed_the_timing(self):
        import re
        self.assertEqual(cli_fuzz._cut_recovered("panic: boom [recovered, repanicked]  "), "panic: boom")
        self.assertEqual(cli_fuzz._cut_recovered("panic: boom"), "panic: boom")
        self.assertEqual(cli_fuzz._cut_recovered("panic: [recovered] in the middle"), "panic: [recovered] in the middle")
        self.assertEqual(cli_fuzz._cut_recovered("panic: a [recovered] [recovered]"), "panic: a [recovered]")           # only the last tail
        self.assertEqual(cli_fuzz._cut_recovered("panic: x [recovered"), "panic: x [recovered")                          # unclosed: not a tail
        old = re.compile(r"\s*\[recovered[^\]\n]*\]\s*$")                                            # the pattern of the first version: the same timing test must fail for it
        line = lambda n: "panic: x" + " " * n + "y"
        one = self.best(lambda text: old.sub("", text), line(4000), 5)
        four = self.best(lambda text: old.sub("", text), line(16000), 5)                           # 4x the spaces: about 16x the time (2 s at 40,000 spaces on an idle machine)
        self.assertGreater(four, 6 * max(one, 0.0005), (one, four))                                   # well above the 4x of linear time, with room for the noise that made 16x read 8.4x once

    def test_the_signal_of_a_hostile_line_is_still_a_signature(self):
        text = cli_fuzz.go_signal("panic: x" + " " * 3000 + "y [recovered, repanicked]")
        self.assertTrue(text.startswith("panic: x"))
        self.assertNotIn("recovered", text)


class Seeds(unittest.TestCase):
    def test_a_positional_argument_gets_the_boundary_values_the_empty_one_included(self):          # `greet ""` of the live Go fixture was found only by luck of the fuzzer without it (task 19)
        tree = {"nodes": [{"path": [], "flags": [], "args": [{"name": "COMMAND", "required": True}]},
                          {"path": ["greet"], "flags": [], "args": [{"name": "NAME", "required": True}]},
                          {"path": ["config", "set"], "flags": [], "args": [{"name": "KEY", "required": True}, {"name": "VALUE", "required": True}]}]}
        found = {s.argv for s in cli_fuzz.seeds(tree, nonce="n0nc3") if s.kind == "boundary"}
        self.assertIn(("greet", ""), found)
        self.assertIn(("greet", "-1"), found)
        self.assertIn(("config", "set", "", "qa-n0nc3"), found)                                      # one positional at a time, the others plain
        self.assertIn(("config", "set", "qa-n0nc3", ""), found)
        self.assertFalse(any(argv[:1] == () or argv[:1] == ("COMMAND",) for argv in found))           # the root's COMMAND is the words of the tree, not an argument to fuzz
        self.assertEqual(len([a for a in found if a[:1] == ("greet",)]), 7)

    def test_seeds_cover_the_boundary_classes_and_respect_the_size_cap(self):
        found = cli_fuzz.seeds(TREE, nonce="n0nc3")
        kinds = {s.kind for s in found}
        self.assertEqual(kinds, {"bare", "missing-required", "flag", "exclusive", "stdin", "boundary"})
        by_argv = {s.argv: s for s in found}
        self.assertEqual(by_argv[("config",)].kind, "bare")                                              # the bare command
        self.assertEqual(by_argv[("config", "get")].kind, "missing-required")                            # a required argument that is not given
        self.assertIn(("config", "get", "--count", "1"), by_argv)                                       # a flag alone, with an int placeholder
        self.assertIn(("config", "get", "--out", "/scratch/qa-n0nc3"), by_argv)                         # a path flag: a path with the nonce
        self.assertIn(("config", "get", "--name", "qa-n0nc3"), by_argv)
        self.assertIn(("config", "get", "--json"), by_argv)                                             # a flag with no value, alone
        self.assertIn(("config", "get", "--json", "--yaml"), by_argv)                                   # the help says they exclude each other
        values = {s.argv[-1] for s in found if s.kind == "boundary" and s.argv[:3] == ("config", "get", "--count")}
        self.assertEqual(values, {"", "0", "-1", str(2 ** 31), str(2 ** 63), "A" * cli_fuzz.LONG_LENGTH, "../../qa-n0nc3"})
        self.assertFalse(any(s.argv[-2:-1] == ("--wait",) and s.kind == "boundary" for s in found))     # a bool has no boundary values
        self.assertFalse(any("bad;name" in s.argv for s in found))                                      # a name that is not a plain word is never an argv word
        stdin = [s for s in found if s.kind == "stdin"]
        self.assertEqual(len(stdin), 1)
        self.assertIn("qa-n0nc3", stdin[0].stdin)
        self.assertTrue(all(len(s.argv) <= cli_cmd.MAX_WORDS and all(len(w) <= cli_cmd.MAX_WORD for w in s.argv) for s in found))
        # the cap: many flags and nodes never give more than the seed or the byte limit
        big = {"nodes": [{"path": ["c%d" % i], "flags": [{"names": ["--f%d" % j], "value": "string", "desc": ""} for j in range(40)], "args": []} for i in range(60)]}
        capped = cli_fuzz.seeds(big, nonce="x")
        self.assertEqual(len(capped), cli_fuzz.MAX_SEEDS)
        self.assertLessEqual(sum(sum(len(w) for w in s.argv) + len(s.stdin or "") for s in capped), cli_fuzz.MAX_SEED_BYTES)
        self.assertEqual(capped[0].kind, "bare")                                                        # the cheap, wide seeds come first; the boundary values fill what is left
        self.assertEqual([s.id for s in found], [s.id for s in cli_fuzz.seeds(TREE, nonce="n0nc3")])  # stable
        self.assertNotEqual([s.id for s in found], [s.id for s in cli_fuzz.seeds(TREE, nonce="other")])

    def test_the_corpus_is_stored_under_the_state_folder_and_nothing_is_stored_whole_in_the_plugin(self):
        folder = Path(cli_fuzz.__file__).resolve().parents[1]
        stored = [p for p in folder.rglob("*") if p.is_file() and p.suffix in (".json", ".txt", ".corpus", ".seed") and p.relative_to(folder).parts[0] != "evals"]
        self.assertEqual(stored, [])                                                                     # no corpus file next to the script
        evals = sorted(str(p.relative_to(folder)) for p in (folder / "evals").rglob("*") if p.is_file())   # the skill's own eval prompts (task 21) are the only data files, and they are no corpus
        self.assertEqual(evals, ["evals/evals.json", "evals/triggers.json"])
        source = Path(cli_fuzz.__file__).read_text()
        self.assertIn("joined here", source)

    def test_corpus_writes_seeds_json_in_the_run_folder(self):
        class Corpus(Base):
            def runTest(self):
                (self.run_dir / "cli/tree.json").write_text(json.dumps(TREE))
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cli_fuzz.main(["--root", str(self.root), "corpus", "--run", RUN]), 0)
                document = json.loads((self.run_dir / "cli/fuzz/seeds.json").read_text())
                self.assertEqual(document["schema"], cli_fuzz.SEEDS_SCHEMA)
                self.assertEqual(document["nonce"], cli_fuzz.nonce_of(RUN))
                self.assertEqual(len(document["seeds"]), json.loads(out.getvalue())["seeds"])
                self.assertEqual(len(cli_fuzz.load_seeds(self.run_dir)), len(document["seeds"]))
                self.assertEqual(cli_fuzz.main(["--root", str(self.root), "corpus", "--run", "no-such-run"]), 2)
        case = Corpus()
        case.setUp()
        try:
            case.runTest()
        finally:
            case.doCleanups()


class Mode(FuzzBase):
    def test_fuzz_refuses_outside_deep_mode(self):
        for mode in ("quick", "standard"):
            write_plan(self.root, mode)
            self.assertEqual(self.fuzz("run", "--run", RUN, "--lang", "go", "--budget", "20"), 4, mode)
            self.assertIn(mode, self.err.getvalue())                                                     # exit 4 with the mode in the message
            self.assertIn("deep", self.err.getvalue())
        (self.run_dir / "plan.json").unlink()                                                            # no readable plan: never allowed by default
        self.assertEqual(self.fuzz("run", "--run", RUN, "--lang", "python", "--main", "cmd/app.py", "--budget", "20"), 4)
        self.assertIn("unknown", self.err.getvalue())
        (self.run_dir / "plan.json").write_text("{not json")
        self.assertEqual(self.fuzz("run", "--run", RUN, "--lang", "go", "--budget", "20"), 4)
        self.assertEqual(self.seam.runs, [])                                                             # nothing was run, and no result file is made
        self.assertFalse((self.run_dir / "cli/fuzz").exists())
        write_plan(self.root, "deep")
        self.seam.answer = lambda words, n: (0, GO_PASS.encode(), b"")
        self.assertEqual(self.fuzz("run", "--run", RUN, "--lang", "go", "--budget", "20"), 0, self.err.getvalue())

    def test_the_arguments_are_checked(self):
        for args in (["--lang", "go", "--budget", "20", "--entry", "cobra:x;y"], ["--lang", "go", "--budget", "20", "--package", "../x"], ["--lang", "go", "--budget", "20", "--minimize", "0"],
                     ["--lang", "python", "--budget", "20"], ["--lang", "python", "--budget", "20", "--main", "../x.py"], ["--lang", "python", "--budget", "20", "--main", "cmd/missing.py"],
                     ["--lang", "python", "--budget", "20", "--main", "cmd/app.py;x.py"]):
            self.assertEqual(self.fuzz("run", "--run", RUN, *args), 2, args)
        self.assertEqual(self.seam.runs, [])


class Crash(unittest.TestCase):
    def test_crash_id_is_stable_for_the_same_triple(self):
        first = cli_fuzz.crash_id("a" * 64, "panic: runtime error: index out of range [N]", "cmd/run.go:42")
        self.assertEqual(first, cli_fuzz.crash_id("a" * 64, "panic: runtime error: index out of range [N]", "cmd/run.go:42"))
        self.assertRegex(first, r"^fz-[0-9a-f]{16}$")
        for other in (("b" * 64, "panic: x", "cmd/run.go:42"), ("a" * 64, "panic: y", "cmd/run.go:42"), ("a" * 64, "panic: x", "cmd/run.go:43")):
            self.assertNotEqual(cli_fuzz.crash_id("a" * 64, "panic: x", "cmd/run.go:42"), cli_fuzz.crash_id(*other))
        self.assertNotEqual(cli_fuzz.crash_id("ab", "c", "d"), cli_fuzz.crash_id("a", "bc", "d"))        # the parts are separated, not joined
        with self.assertRaises(ValueError):
            cli_fuzz.crash_id("a", None, "c")

    def test_the_go_output_is_read_by_what_it_says_not_by_where_it_stands(self):
        report = cli_fuzz.parse_go_output(go_failing_output(), 1)
        self.assertEqual((report.finished, report.first_frame, report.input_name), (True, "cmd/run.go:42", "a1b2c3d4e5f60718"))
        self.assertEqual(report.executions, 4821)
        worker = ("fuzz: elapsed: 3s, execs: 100 (30/sec)\n--- FAIL: FuzzRun (3.2s)\n    fuzzing process hung or terminated unexpectedly: exit status 2\n    Failing input written to testdata/fuzz/FuzzRun/ff00ff00ff00ff00\nFAIL\n")
        self.assertEqual(cli_fuzz.parse_go_output(worker, 1).signal, "fuzzing process hung or terminated unexpectedly: exit status N")
        self.assertFalse(cli_fuzz.parse_go_output("FAIL\texample.test [build failed]\n", 1).finished)         # an exit 1 with no failing input is a build, not a clean run
        self.assertFalse(cli_fuzz.parse_go_output("PASS\n", 0).finished)
        self.assertTrue(cli_fuzz.parse_go_output(GO_PASS, 0).finished)
        self.assertEqual(cli_fuzz.parse_go_output(go_failing_output(), 1).first_frame, "cmd/run.go:42")
        library = go_failing_output().replace("%s/cmd/run.go:42" % cli_fuzz.PROJECT_DIR, "%s/vendor/x/y.go:9" % cli_fuzz.PROJECT_DIR)
        self.assertEqual(cli_fuzz.parse_go_output(library, 1).first_frame, "-")                          # a frame in vendor/ is not the project's

    def test_a_go_corpus_file_holds_every_byte_as_an_escape_and_reads_back(self):
        blob = bytes(range(256)) + "\u2028'\"\\`$(x)".encode() + b"\x00;|&"
        text = cli_fuzz.go_corpus_text(blob)
        self.assertRegex(text, r'^go test fuzz v1\n\[\]byte\("(\\x[0-9a-f]{2})*"\)\n$')                 # nothing but escapes inside the quotes: nothing is syntax
        self.assertEqual(cli_fuzz.go_unquote(re.search(r'\[\]byte\((".*")\)', text).group(1)), blob)
        self.assertEqual(cli_fuzz.go_unquote(r'"a\n\té\101\\\""'), b"a\n\t\xc3\xa9A\\\"")
        for bad in ('"\\q"', '"\\x4"', 'abc', '"\\777"', '"\\ud"'):
            with self.assertRaises(ValueError, msg=bad):
                cli_fuzz.go_unquote(bad)
        self.assertEqual(cli_fuzz.blob_words(b"a\x00b\x00"), ["a", "b", ""])
        self.assertEqual(cli_fuzz.blob_words(b""), [])

    def test_the_go_harness_is_a_template_only_a_go_identifier_reaches(self):
        for entry in ("cobra:rootCmd", "func:Run", "func-int:run", "func-err:Execute"):
            text = cli_fuzz.go_harness_text("main", entry)
            self.assertIn("func FuzzRun(f *testing.F)", text)
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "h.go"
                path.write_text(text)
                parsed = subprocess.run(["gofmt", "-e", str(path)], capture_output=True, text=True) if shutil.which("gofmt") else None
                if parsed is not None:
                    self.assertEqual(parsed.returncode, 0, (entry, parsed.stderr))
        for bad in ("cobra:x;y", "cobra:a b", "exec:run", "cobra:", "func:1x", "cobra:rootCmd\nimport", 'func:"x"'):
            with self.assertRaises(ValueError, msg=bad):
                cli_fuzz.go_harness_text("main", bad)
        for bad in ("main;", "a b", "1x", "", "m\nx"):
            with self.assertRaises(ValueError, msg=bad):
                cli_fuzz.go_harness_text(bad, "cobra:rootCmd")


STUB = '''
import sys
class HealthCheck:
    pass
HealthCheck = [1]
EXAMPLES = []
def example(argv):
    def deco(fn):
        def run():
            EXAMPLES.append(list(argv))
            return fn()
        run._f = fn
        return run
    return deco
class _St:
    def lists(self, *a, **k): return None
    def text(self, *a, **k): return None
strategies = _St()
def settings(**kw):
    return lambda fn: fn
def given(strategy):
    import os, json
    def deco(fn):
        def wrapper():
            error = None
            for argv in json.loads(os.environ["STUB_INPUTS"]):      # like Hypothesis, a failing example does not end the calls: it is shrunk and run again
                try:
                    fn(argv)
                except BaseException as exc:
                    error = error or exc
            end = os.environ.get("STUB_END")
            if end:                                          # Hypothesis may end with something else: `Flaky` when the final replay of a shrink passes, a deadline error, a health check
                raise type(end, (Exception,), {})("stub")
            if error is not None and not os.environ.get("STUB_SWALLOW"):
                raise error
        return wrapper
    return deco
'''


class PythonHarness(unittest.TestCase):
    """The generated harness, run against a stub of `hypothesis` that feeds it a fixed list of inputs: the generated file decides what is allowed and what is a crash."""

    def run_harness(self, main_source, inputs, replay=None, budget="30", extra=None):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(folder), True)
        (folder / "project/app").mkdir(parents=True)
        (folder / "project/app/cli.py").write_text(main_source)
        (folder / "stubs").mkdir()
        (folder / "stubs/hypothesis.py").write_text(STUB)
        (folder / "harness.py").write_text(cli_fuzz.python_harness_text("app/cli.py"))
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(folder / "stubs"), "DEEPQA_FUZZ_ROOT": str(folder), "DEEPQA_FUZZ_SECONDS": budget, "STUB_INPUTS": json.dumps(inputs), **(extra or {})}
        if replay is not None:
            (folder / "replay.json").write_text(json.dumps({"argv": replay}))
            env["DEEPQA_FUZZ_REPLAY"] = str(folder / "replay.json")
        done = subprocess.run([sys.executable, "-B", str(folder / "harness.py")], capture_output=True, text=True, env=env, timeout=60, cwd=str(folder / "project"))
        read = lambda name: json.loads((folder / name).read_text()) if (folder / name).exists() else None      # noqa: E731
        return done, read("result.json"), read("crash.json")

    MAIN = ("import argparse, sys\n\ndef main(argv=None):\n    p = argparse.ArgumentParser(prog='x')\n    p.add_argument('--n', type=int)\n    args, rest = p.parse_known_args(argv)\n"
            "    if argv and argv[0] == 'boom':\n        raise ValueError('bad ' + argv[1])\n    if argv and argv[0] == 'deep':\n        return helper(argv)\n    return 0\n\n"
            "def helper(argv):\n    return {}['missing']\n")

    def test_the_python_harness_allows_usage_errors_and_flags_other_exceptions(self):
        done, result, crash = self.run_harness(self.MAIN, [["--n", "x"], ["--help"], [], ["--n", "3"], ["--bogus"]])         # a usage error exits 2, --help exits 0: both are SystemExit
        self.assertEqual((done.returncode, result["finished"], result["crashed"], crash), (0, True, False, None), done.stderr)
        self.assertEqual(result["examples"], 5)
        done, result, crash = self.run_harness(self.MAIN, [["--n", "3"], ["boom", "x"]])
        self.assertEqual((result["finished"], result["crashed"]), (True, True))
        self.assertEqual((crash["type"], crash["argv"], crash["frame"].split(":")[0]), ("ValueError", ["boom", "x"], "app/cli.py"))
        self.assertRegex(crash["frame"], r"^app/cli\.py:\d+:main$")
        done, result, crash = self.run_harness(self.MAIN, [["deep"]])
        self.assertEqual((crash["type"], crash["frame"].split(":")[2]), ("KeyError", "helper"))            # the innermost project frame, not the entry
        parsed = ("import argparse\n\ndef main(argv=None):\n    raise argparse.ArgumentError(None, 'bad')\n")
        done, result, crash = self.run_harness(parsed, [["x"]])
        self.assertEqual((result["crashed"], crash), (False, None))                                         # an ArgumentError is the usage error too

    def test_a_main_with_no_parameter_gets_its_words_in_argv_and_a_replay_runs_one_input(self):
        source = "import sys\n\ndef main():\n    if sys.argv[1:] == ['x', 'y']:\n        raise RuntimeError('no')\n"
        done, result, crash = self.run_harness(source, [["a"], ["x", "y"]])
        self.assertEqual((result["crashed"], crash["argv"]), (True, ["x", "y"]))
        done, result, crash = self.run_harness(source, [], replay=["x", "y"])
        self.assertEqual((result["replay"], result["crashed"], crash["type"]), (True, True, "RuntimeError"))
        done, result, crash = self.run_harness(source, [], replay=["fine"])
        self.assertEqual((result["replay"], result["crashed"], crash), (True, False, None))

    def test_a_module_that_cannot_be_loaded_leaves_an_unfinished_result(self):
        done, result, crash = self.run_harness("raise ImportError('x')\n", [["a"]])
        self.assertEqual((done.returncode, result["finished"]), (3, False))
        self.assertIn("ImportError", result["error"])

    def test_the_time_budget_ends_the_work_not_the_run(self):
        done, result, crash = self.run_harness(self.MAIN, [["boom", "x"]] * 3, budget="-1")                  # past the budget every example returns at once
        self.assertEqual((result["finished"], result["examples"], result["crashed"]), (True, 0, False))

    def test_python_harness_text_takes_a_plain_path_only(self):
        for bad in ("../x.py", "/" "etc/x.py", "a b.py", 'a".py', "a.py;b.py", "a/./b.py", "x", "a\nb.py", "a/../b.py"):
            with self.assertRaises(ValueError, msg=bad):
                cli_fuzz.python_harness_text(bad)
        text = cli_fuzz.python_harness_text("src/shop/cli.py")
        compile(text, "harness", "exec")
        self.assertIn('MAIN_PATH = "src/shop/cli.py"', text)
        self.assertIn("SystemExit", text)

    def test_a_python_run_in_the_runner_mounts_the_site_and_stages_the_harness_outside_the_project(self):
        class Run(FuzzBase):
            def runTest(inner):
                crash = {"argv": ["boom", "x"], "type": "ValueError", "message": "bad", "frame": "app/cli.py:7:main"}
                states = []

                def answer(words, n):
                    entry, args = inner.entry_and_words(inner.seam.calls[-1]["inner"])
                    if (entry, args) == ("python3", ("--version",)):
                        return 0, b"Python 3.12.4\n", b""
                    scratch = inner.scratch()
                    states.append((sorted(str(p.relative_to(scratch)) for p in scratch.rglob("*") if p.is_file()), inner.seam.calls[-1]["inner"]))
                    (scratch / "result.json").write_text(json.dumps({"finished": True, "examples": 77, "crashed": True}))
                    (scratch / "crash.json").write_text(json.dumps(crash))
                    return 0, b"", b""
                inner.seam.answer = answer
                self.assertEqual(inner.fuzz("run", "--run", RUN, "--target", "cli:shopctl", "--lang", "python", "--main", "cmd/app.py", "--budget", "15"), 0, inner.err.getvalue())
                files, command = states[0]
                self.assertIn(cli_fuzz.PY_HARNESS_FILE, files)
                self.assertIn("seeds.json", files)
                self.assertFalse(list(inner.root.rglob(cli_fuzz.PY_HARNESS_FILE)))
                joined = " ".join(command)
                self.assertIn(os.path.realpath(provision.install_dir("hypothesis", inner.lock, os.environ)) + ":%s/hypothesis:ro" % ("/" "opt"), joined)
                self.assertIn("PYTHONPATH=%s" % cli_fuzz.PY_SITE, command)
                self.assertEqual(command[command.index("--network") + 1], "none")
                result = inner.results()[0]
                self.assertEqual((result["status"], result["executions"]), ("ok", 77))
                self.assertEqual(result["crash"]["reproductions"], {"passed": 2, "attempts": 2})                  # the replays crashed the same way
                self.assertEqual(len(states), 3)
        case = Run()
        case.setUp()
        try:
            case.runTest()
        finally:
            case.doCleanups()

    def test_the_replay_runs_the_exact_argv_whatever_it_holds_and_the_result_shows_it(self):
        """Hypothesis often shrinks to `[""]`, and `st.text()` yields a NUL: a NUL-joined blob turns `[""]` into `[]` and `["a\\x00b"]` into two words, so the replay would run another command line."""
        cases = {"empty word": [""], "nul in a word": ["a\x00b", ""], "empty list": [], "two empties": ["", ""], "ordinary": ["--n", "x"]}
        shas = {}

        class Run(FuzzBase):
            def runTest(inner):
                for label, argv in cases.items():
                    shutil.rmtree(str(inner.run_dir / "cli/fuzz"), ignore_errors=True)
                    replays = []

                    def answer(words, n, argv=argv):
                        entry, args = inner.entry_and_words(inner.seam.calls[-1]["inner"])
                        if (entry, args) == ("python3", ("--version",)):
                            return 0, b"Python 3.12.4\n", b""
                        scratch = inner.scratch()
                        if (scratch / "replay.json").exists():
                            replays.append(json.loads((scratch / "replay.json").read_text())["argv"])
                        (scratch / "result.json").write_text(json.dumps({"finished": True, "examples": 9, "crashed": True}))
                        (scratch / "crash.json").write_text(json.dumps({"argv": argv, "type": "ValueError", "message": "bad", "frame": "cmd/app.py:2:main", "failures": 3}))
                        return 0, b"", b""
                    inner.seam.answer = answer
                    self.assertEqual(inner.fuzz("run", "--run", RUN, "--target", "cli:shopctl", "--lang", "python", "--main", "cmd/app.py", "--budget", "15"), 0, (label, inner.err.getvalue()))
                    crash = inner.results()[0]["crash"]
                    self.assertEqual(replays, [argv, argv], label)                                           # both reproductions ran exactly the argv the harness found
                    self.assertEqual(crash["reproductions"], {"passed": 2, "attempts": 2}, label)
                    self.assertTrue(crash["minimized"], label)
                    self.assertEqual(len(crash["argv"]), len(argv), label)                                    # and the result shows that many words
                    if label in ("empty word", "empty list", "two empties", "ordinary"):
                        self.assertEqual(crash["argv"], argv, label)
                    shas[label] = crash["input_sha256"]
                    done = cli_results.candidates(inner.run_dir / "cli", run_dir=inner.run_dir)
                    self.assertEqual([c["oracle"] for c in done["candidates"]], ["fuzz-crash"], label)
        case = Run()
        case.setUp()
        try:
            case.runTest()
        finally:
            case.doCleanups()
        self.assertEqual(len(set(shas.values())), len(cases))                                               # `[]`, `[""]` and `["", ""]` are three inputs, not one
        self.assertEqual(cli_fuzz.argv_json([""]), b'[""]')
        self.assertEqual(json.loads(cli_fuzz.argv_json(["a\x00b", "\ud800"])), ["a\x00b", "\ud800"])

    def test_a_python_crash_is_labelled_minimized_only_when_hypothesis_replayed_the_shrunk_example(self):
        class Run(FuzzBase):
            def runTest(inner):
                for failures, wanted in ((1, False), (2, True), (7, True)):
                    shutil.rmtree(str(inner.run_dir / "cli/fuzz"), ignore_errors=True)

                    def answer(words, n, failures=failures):
                        entry, args = inner.entry_and_words(inner.seam.calls[-1]["inner"])
                        if (entry, args) == ("python3", ("--version",)):
                            return 0, b"Python 3.12.4\n", b""
                        scratch = inner.scratch()
                        (scratch / "result.json").write_text(json.dumps({"finished": True, "examples": 9, "crashed": True}))
                        (scratch / "crash.json").write_text(json.dumps({"argv": ["x"], "type": "ValueError", "message": "bad", "frame": "cmd/app.py:2:main", "failures": failures}))
                        return 0, b"", b""
                    inner.seam.answer = answer
                    inner.fuzz("run", "--run", RUN, "--lang", "python", "--main", "cmd/app.py", "--budget", "15")
                    self.assertEqual(inner.results()[0]["crash"]["minimized"], wanted, failures)
                    done = cli_results.candidates(inner.run_dir / "cli", run_dir=inner.run_dir)
                    self.assertEqual(len(done["candidates"]), 1, failures)                                      # a seed that failed at once is reproduced twice: a candidate, labelled
                    self.assertEqual(json.loads((inner.run_dir / done["candidates"][0]["evidence"][0]).read_text())["source"]["minimized"], wanted, failures)
        case = Run()
        case.setUp()
        try:
            case.runTest()
        finally:
            case.doCleanups()

    def test_a_failure_the_harness_saw_reaches_the_replay_whatever_hypothesis_ends_with(self):
        for label, extra in (("flaky", {"STUB_END": "Flaky"}), ("flaky failure", {"STUB_END": "FlakyFailure"}), ("deadline", {"STUB_END": "DeadlineExceeded"}), ("returned normally", {"STUB_SWALLOW": "1"}), ("original error", {})):
            done, result, crash = self.run_harness(self.MAIN, [["--n", "3"], ["boom", "x"], ["boom", "x"]], extra=extra)
            self.assertEqual((result["finished"], result["crashed"], crash["argv"]), (True, True, ["boom", "x"]), (label, done.stderr))
            self.assertEqual(result.get("ended"), extra.get("STUB_END") or (None if "STUB_SWALLOW" in extra else "ValueError"), label)
            outcome = cli_cmd.Outcome("ok", 0, b"", b"", harvested={"result": result, "crash": crash})
            verdict = cli_fuzz.judge_python(outcome)
            self.assertEqual((verdict.status, verdict.finished, verdict.argv, verdict.minimized), ("ok", True, ["boom", "x"], True), label)      # the recorded failure is a crash with its argv: it is replayed
            self.assertEqual(verdict.signal, "ValueError", label)
        # a Hypothesis error with no failure recorded is a run that did not finish, not a clean one
        for end in ("Flaky", "DeadlineExceeded", "FailedHealthCheck"):
            done, result, crash = self.run_harness(self.MAIN, [["--n", "3"], ["x"]], extra={"STUB_END": end})
            self.assertEqual((result["finished"], result["crashed"], crash), (False, False, None), end)
            self.assertIn("hypothesis stopped with " + end, result["error"])
            verdict = cli_fuzz.judge_python(cli_cmd.Outcome("ok", 0, b"", b"", harvested={"result": result, "crash": crash}))
            self.assertEqual((verdict.status, verdict.finished), ("incomplete", False), end)
        done, result, crash = self.run_harness(self.MAIN, [["--n", "3"], ["x"]])                          # and a run that simply ended is clean
        self.assertEqual((result["finished"], result["crashed"], crash), (True, False, None))

    def test_a_flaky_ending_still_gets_its_two_replays_and_becomes_a_candidate(self):
        """The whole path with the generated harness itself: the fuzz call and both replays run the real file (against the stub), and Hypothesis ends the fuzz call with `Flaky`."""
        harness = self

        class Run(FuzzBase):
            def runTest(inner):
                replays = []

                def answer(words, n):
                    entry, args = inner.entry_and_words(inner.seam.calls[-1]["inner"])
                    if (entry, args) == ("python3", ("--version",)):
                        return 0, b"Python 3.12.4\n", b""
                    scratch = inner.scratch()
                    if (scratch / "replay.json").exists():
                        argv = json.loads((scratch / "replay.json").read_text())["argv"]
                        replays.append(argv)
                        done, result, crash = harness.run_harness(PythonHarness.MAIN, [], replay=argv)
                    else:
                        done, result, crash = harness.run_harness(PythonHarness.MAIN, [["boom", "xyz"], ["boom", "x"], ["boom", "x"]], extra={"STUB_END": "Flaky"})
                    (scratch / "result.json").write_text(json.dumps(result))
                    if crash is not None:
                        (scratch / "crash.json").write_text(json.dumps(crash))
                    return 0, b"", b""
                inner.seam.answer = answer
                self.assertEqual(inner.fuzz("run", "--run", RUN, "--target", "cli:shopctl", "--lang", "python", "--main", "cmd/app.py", "--budget", "15"), 0, inner.err.getvalue())
                self.assertEqual(replays, [["boom", "x"], ["boom", "x"]])
                crash = inner.results()[0]["crash"]
                self.assertEqual((crash["reproductions"], crash["minimized"]), ({"passed": 2, "attempts": 2}, True))
                done = cli_results.candidates(inner.run_dir / "cli", run_dir=inner.run_dir)
                self.assertEqual([c["oracle"] for c in done["candidates"]], ["fuzz-crash"])
        case = Run()
        case.setUp()
        try:
            case.runTest()
        finally:
            case.doCleanups()

    def test_the_harness_counts_its_failing_calls_in_crash_json(self):
        done, result, crash = self.run_harness(self.MAIN, [["boom", "x"]])
        self.assertEqual(crash["failures"], 1)                                                                      # a failure that was never run again: not a shrunk input
        done, result, crash = self.run_harness(self.MAIN, [["boom", "xyz"], ["boom", "x"], ["boom", "x"]])
        self.assertEqual((crash["failures"], crash["argv"]), (3, ["boom", "x"]))                                    # the last record is the one that stays

    def test_python_on_an_image_that_is_not_3_12_is_unsupported(self):
        class Run(FuzzBase):
            def runTest(inner):
                inner.seam.answer = lambda words, n: (0, b"Python 3.11.9\n", b"")
                self.assertEqual(inner.fuzz("run", "--run", RUN, "--lang", "python", "--main", "cmd/app.py", "--budget", "15"), 4)
                self.assertEqual(inner.results()[0]["status"], "unsupported")
                self.assertIn("3.12", inner.results()[0]["why"])
        case = Run()
        case.setUp()
        try:
            case.runTest()
        finally:
            case.doCleanups()


if __name__ == "__main__":
    unittest.main()
