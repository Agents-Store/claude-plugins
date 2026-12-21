"""`scanrun`: what the dynamic scanner wrappers share (the route, the cleanup order, the end of a run). No Docker, no network."""
from __future__ import annotations

import io
import json
import os
from unittest import mock

from helpers import *  # noqa: F401,F403
import cmdkit
import egress
import provision
import scanrun
import secrets_scrub

RUN = "20261209-101500-abcd"
LOCK = provision.load_lock()
SCOPE = """version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: staging
    kind: host
    match: shop.example.test
    env: staging
    classes: [observe, mutate, active-scan]
    rate: {rps: 5, burst: 10}
roles:
  - name: alice
    token: ${DEEP_QA_ALICE_TOKEN}
"""
TOKEN = "tok-alice-example"
STAGING = scanrun.Route("staging", egress.network_in(RUN), "http://%s:3128" % egress.proxy_name(RUN), [egress.Allowed("shop.example.test", 80)])
SANDBOX = scanrun.Route("sandbox", "container:qa-%s-fwd" % RUN, None)


class Session(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        self.calls = []
        fake_start = lambda root, run_id, allowed, **kw: (self.calls.append("start"), egress.Egress(egress.network_in(run_id), "http://x:3128", "x"))[1]
        fake_stop = lambda root, run_id, runner=None: self.calls.append("stop") or 0
        for patch in (mock.patch.object(scanrun.egress, "start", fake_start), mock.patch.object(scanrun.egress, "stop", fake_stop),
                      mock.patch.object(scanrun.sandbox, "remove_tool_containers", lambda *a, **k: self.calls.append("rm") or 0)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_session(self, route, code):
        with scanrun.session(self.root, RUN, route, lock=LOCK, runner=None, tool="zap") as live:
            self.calls.append("run:" + live.network)
            live.code = code

    def test_a_second_staging_session_in_the_same_run_is_refused_and_leaves_the_first_alone(self):      # final fix wave C1 (security M4)
        with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="zap") as first:
            self.assertEqual(self.calls, ["start"])
            with self.assertRaises(cmdkit.Stop) as caught:
                with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="hurl"):       # a light tool: the scanner lock is not what refuses it
                    self.fail("the second session must not start")
            self.assertEqual(caught.exception.code, 4)
            message = str(caught.exception)
            self.assertIn("another tool", message)
            self.assertIn("zap", message)                                                # it names the session that holds the proxy
            self.assertIn("one at a time", message)
            self.assertEqual(self.calls, ["start"])                                      # no second proxy start, no removal, no stop under the first scanner
            first.code = 0
        self.assertEqual(self.calls, ["start", "stop"])
        with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="hurl") as later:    # the lock ends with the session
            later.code = 0
        self.assertEqual(self.calls, ["start", "stop", "start", "stop"])

    def test_the_lock_ends_with_a_session_that_raised_and_is_per_run_and_staging_only(self):
        with self.assertRaises(RuntimeError):
            with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="zap"):
                raise RuntimeError("boom")
        with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="zap") as again:
            again.code = 0
        other = "20261209-101500-beef"
        (self.root / ".deep-qa/runs" / other).mkdir(parents=True)
        with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="zap") as one:
            with scanrun.session(self.root, other, scanrun.Route("staging", egress.network_in(other), "http://x:3128",
                                                                 [egress.Allowed("shop.example.test", 80)]), lock=LOCK, runner=None, tool="nuclei") as two:
                two.code = 0
            with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="hurl") as sandbox_one:   # no proxy, no lock
                sandbox_one.code = 0
            one.code = 0

    def test_a_lock_held_by_another_process_refuses_the_session(self):
        import subprocess
        import sys
        import textwrap
        path = self.root / ".deep-qa/runs" / RUN / "egress.lock"
        code = textwrap.dedent("""
            import fcntl, os, sys, time
            fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(fd, b"hurl 4242\\n")
            print("held", flush=True)
            time.sleep(60)
        """)
        holder = subprocess.Popen([sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        with self.assertRaises(cmdkit.Stop) as caught:
            with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="zap"):
                self.fail("must not start")
        self.assertEqual(caught.exception.code, 4)
        self.assertIn("hurl", str(caught.exception))
        self.assertEqual(self.calls, [])

    def test_a_planted_lock_file_is_refused_with_exit_4_and_nothing_is_written_through_it(self):     # extra round, item 3
        run_dir = self.root / ".deep-qa/runs" / RUN
        victim = self.root / "victim.txt"
        victim.write_text("keep me\n")
        lock = run_dir / "egress.lock"
        for plant in ("link", "dangling", "folder"):
            if lock.is_symlink() or lock.is_file():
                lock.unlink()
            elif lock.is_dir():
                lock.rmdir()
            if plant == "link":
                os.symlink(str(victim), str(lock))
            elif plant == "dangling":
                os.symlink(str(self.root / "ghost.txt"), str(lock))
            else:
                lock.mkdir()
            with self.assertRaises(cmdkit.Stop) as caught:
                with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="zap"):
                    self.fail("must not start")
            self.assertEqual(caught.exception.code, 4, plant)
            self.assertIn("lock", str(caught.exception), plant)
            self.assertEqual(victim.read_text(), "keep me\n", plant)
            self.assertFalse((self.root / "ghost.txt").exists(), plant)
        self.assertEqual(self.calls, [])

    # ---- one heavy scanner at a time (plan 6, T8 (62))

    def test_a_second_heavy_scanner_on_the_sandbox_route_is_refused_with_the_holder_named(self):
        with mock.patch.object(scanrun, "_clock_hhmm", lambda: "17:05"):
            with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="zap") as first:
                with self.assertRaises(cmdkit.Stop) as caught:
                    with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="nuclei"):
                        self.fail("the second scanner must not start")
                self.assertEqual(caught.exception.code, 4)
                self.assertEqual(str(caught.exception), "another scanner (zap, started 17:05) holds this run; wait or stop it")
                self.assertEqual(self.calls, [])                                          # no container removed under the first scanner, no proxy touched
                first.code = 0
        with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="nuclei") as later:          # the lock ended with the first
            later.code = 0

    def test_every_heavy_scanner_takes_the_lock_on_both_routes_and_the_light_ones_do_not(self):
        for route in (SANDBOX, STAGING):
            for heavy in ("zap", "nuclei", "schemathesis", "cats", "dalfox"):
                with self.subTest(route=route.kind, tool=heavy):
                    with scanrun.session(self.root, RUN, route, lock=LOCK, runner=None, tool=heavy) as one:
                        with self.assertRaises(cmdkit.Stop) as caught:
                            with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="dalfox"):
                                self.fail("must not start")
                        self.assertIn("another scanner (%s, started " % heavy, str(caught.exception))
                        one.code = 0
        with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="zap") as scanner:
            for light in ("hurl", "curl", "role-matrix"):
                with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool=light) as free:         # Hurl and the matrix are free
                    free.code = 0
            scanner.code = 0

    def test_the_heavy_tools_are_the_names_the_wrappers_use(self):
        import api_cmd
        import dast_cmd
        import nuclei_cmd
        import zap_cmd
        self.assertEqual(scanrun.HEAVY_TOOLS, {zap_cmd.ZAP_TOOL, nuclei_cmd.NUCLEI_TOOL, api_cmd.SCHEMATHESIS_TOOL, api_cmd.CATS_TOOL,
                                               dast_cmd.DALFOX_TOOL})
        self.assertNotIn(api_cmd.HURL_TOOL, scanrun.HEAVY_TOOLS)

    def test_the_lock_is_per_run_so_two_runs_can_scan_in_parallel(self):
        other = "20261209-101500-beef"
        (self.root / ".deep-qa/runs" / other).mkdir(parents=True)
        with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="zap") as one:
            with scanrun.session(self.root, other, scanrun.Route("sandbox", "container:qa-%s-fwd" % other, None), lock=LOCK, runner=None,
                                 tool="zap") as two:
                two.code = 0
            one.code = 0

    def test_the_lock_is_released_when_the_session_ends_even_after_a_failure(self):
        with self.assertRaises(RuntimeError):
            with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="zap"):
                raise RuntimeError("boom")
        with self.assertRaises(KeyboardInterrupt):
            with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="nuclei"):
                raise KeyboardInterrupt()
        with mock.patch.object(scanrun.egress, "start", side_effect=egress.EgressError("no image")):
            with self.assertRaises(cmdkit.Stop):                                          # a proxy that does not start leaves the scanner lock free too
                self.run_session(STAGING, 0)
        with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="zap") as again:
            again.code = 0
        with mock.patch.object(scanrun.sandbox, "remove_tool_containers", side_effect=OSError("the listing broke")):
            with self.assertRaises(OSError):
                self.run_session(SANDBOX, 124)
        with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="zap") as again:
            again.code = 0

    def test_a_second_scanner_does_not_wait_for_a_staging_proxy_it_cannot_have(self):
        with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="zap") as first:
            with self.assertRaises(cmdkit.Stop) as caught:
                with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="nuclei"):
                    self.fail("must not start")
            self.assertIn("another scanner (zap, started ", str(caught.exception))          # the scanner lock answers first, with the scanner's name
            self.assertEqual(self.calls, ["start"])
            first.code = 0

    def _hold_in_a_process(self, content):
        import subprocess
        import sys
        import textwrap
        path = self.root / ".deep-qa/runs" / RUN / "scanner.lock"
        code = textwrap.dedent("""
            import fcntl, os, sys, time
            fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(fd, sys.argv[2].encode())
            print("held", flush=True)
            time.sleep(60)
        """)
        holder = subprocess.Popen([sys.executable, "-c", code, str(path), content], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        return holder, path

    def test_a_lock_held_by_another_process_names_its_holder_and_a_killed_holder_frees_it(self):
        holder, path = self._hold_in_a_process("cats 09:30\n")
        with self.assertRaises(cmdkit.Stop) as caught:
            with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="zap"):
                self.fail("must not start")
        self.assertEqual(str(caught.exception), "another scanner (cats, started 09:30) holds this run; wait or stop it")
        holder.kill()                                                                     # any signal: the kernel drops a flock with its process
        holder.wait()
        self.assertTrue(path.is_file())                                                   # the file is left behind, and a leftover file is not a holder
        with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="zap") as free:
            free.code = 0

    def test_a_holder_line_that_is_not_a_tool_and_a_time_is_never_echoed(self):
        self._hold_in_a_process("\x1b[31mevil tool\nsecret-value-123 99:99\n")
        with self.assertRaises(cmdkit.Stop) as caught:
            with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="zap"):
                self.fail("must not start")
        self.assertEqual(str(caught.exception), "another scanner (unknown) holds this run; wait or stop it")

    def test_a_planted_scanner_lock_file_is_refused_with_exit_4_and_nothing_is_written_through_it(self):
        victim = self.root / "victim.txt"
        victim.write_text("keep me\n")
        lock = self.root / ".deep-qa/runs" / RUN / "scanner.lock"
        for plant in ("link", "dangling", "folder"):
            if lock.is_symlink() or lock.is_file():
                lock.unlink()
            elif lock.is_dir():
                lock.rmdir()
            if plant == "link":
                os.symlink(str(victim), str(lock))
            elif plant == "dangling":
                os.symlink(str(self.root / "ghost.txt"), str(lock))
            else:
                lock.mkdir()
            with self.assertRaises(cmdkit.Stop) as caught:
                with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="zap"):
                    self.fail("must not start")
            self.assertEqual(caught.exception.code, 4, plant)
            self.assertIn("lock", str(caught.exception), plant)
            self.assertEqual(victim.read_text(), "keep me\n", plant)
            self.assertFalse((self.root / "ghost.txt").exists(), plant)

    def test_the_holder_file_records_the_tool_and_the_utc_start_time(self):
        with mock.patch.object(scanrun, "_clock_hhmm", lambda: "08:07"):
            with scanrun.session(self.root, RUN, SANDBOX, lock=LOCK, runner=None, tool="dalfox") as live:
                self.assertEqual((self.root / ".deep-qa/runs" / RUN / "scanner.lock").read_text(), "dalfox 08:07\n")
                live.code = 0
        import re
        self.assertRegex(scanrun._clock_hhmm(), r"^\d\d:\d\d$")
        self.assertEqual(scanrun._clock_hhmm(), __import__("time").strftime("%H:%M", __import__("time").gmtime()))


    def test_a_normal_staging_run_stops_the_proxy_and_removes_no_container(self):
        self.run_session(STAGING, 0)
        self.assertEqual(self.calls, ["start", "run:" + egress.network_in(RUN), "stop"])

    def test_a_timeout_removes_the_container_before_the_proxy(self):
        self.run_session(STAGING, 124)
        self.assertEqual(self.calls, ["start", "run:" + egress.network_in(RUN), "rm", "stop"])

    def test_a_sandbox_run_has_no_proxy(self):
        self.run_session(SANDBOX, 124)
        self.assertEqual(self.calls, ["run:container:qa-%s-fwd" % RUN, "rm"])

    def test_the_proxy_goes_even_when_the_container_listing_raises(self):             # fix round 1, item 3
        with mock.patch.object(scanrun.sandbox, "remove_tool_containers", side_effect=OSError("the listing broke")):
            with self.assertRaises(OSError):
                self.run_session(STAGING, None)
        self.assertEqual(self.calls, ["start", "run:" + egress.network_in(RUN), "stop"])

    def test_the_proxy_goes_when_the_block_raised_and_the_listing_raises_too(self):
        with mock.patch.object(scanrun.sandbox, "remove_tool_containers", side_effect=RuntimeError("listing")):
            with self.assertRaises(RuntimeError):
                with scanrun.session(self.root, RUN, STAGING, lock=LOCK, runner=None, tool="zap"):
                    raise KeyboardInterrupt()
        self.assertEqual(self.calls, ["start", "stop"])

    def test_a_proxy_that_does_not_start_is_exit_4_and_leaves_nothing_to_stop(self):
        with mock.patch.object(scanrun.egress, "start", side_effect=egress.EgressError("no image")):
            with self.assertRaises(cmdkit.Stop) as raised:
                self.run_session(STAGING, 0)
        self.assertEqual(raised.exception.code, 4)
        self.assertNotIn("stop", self.calls)


class Finish(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        self.folder = self.root / ".deep-qa/runs" / RUN / "dast" / "demo" / "1"
        self.folder.mkdir(parents=True)
        self.notes, self.note_surfaces = [], []
        self.out = io.StringIO()
        self.err = io.StringIO()
        for patch in (mock.patch.object(scanrun.common, "note", self.record_note),
                      mock.patch.dict(os.environ, {"DEEP_QA_ALICE_TOKEN": TOKEN}), mock.patch("sys.stdout", self.out),
                      mock.patch("sys.stderr", self.err)):
            patch.start()
            self.addCleanup(patch.stop)
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    def record_note(self, root, run, detail, *, surface):
        self.notes.append(dict(detail))
        self.note_surfaces.append(surface)

    def finish(self, code=0, *, out="out", err="err", count=lambda: 3, report=True, **kw):
        if report:
            (self.folder / "report.txt").write_text("report")
        args = dict(tool="demo", label="Demo", surface="security", folder=self.folder, code=code, out=out, err=err, seconds=1.5,
                    ok_codes=(0,), count=count, reported=lambda folder, log: (folder / "report.txt").is_file(),
                    missing_text="no report file report.txt", timeout_note="demo timed out: its container was removed")
        args.update(kw)
        with secrets_scrub.active(self.root):
            rc = scanrun.finish(self.root, RUN, **args)
        lines = [l for l in self.out.getvalue().splitlines() if l.startswith("{")]
        return rc, (json.loads(lines[-1]) if lines else {})

    def test_a_run_that_reported_is_ran_with_its_result_count(self):
        rc, summary = self.finish()
        self.assertEqual(rc, 0)
        note = self.notes[-1]
        self.assertEqual(set(note), {"scanner", "status", "exit", "results", "seconds"})
        self.assertEqual((note["scanner"], note["status"], note["exit"], note["results"], note["seconds"]), ("demo", "ran", 0, 3, 1.5))
        self.assertEqual((summary["tool"], summary["status"], summary["out"]), ("demo", "ran", str(self.folder)))
        self.assertEqual((self.folder / "run.log").read_text(), "out\nerr")

    def test_an_exit_code_that_does_not_count_or_a_missing_report_is_failed_and_says_why(self):
        rc, summary = self.finish(2, err="the tool said no")
        self.assertEqual((rc, self.notes[-1]["status"], self.notes[-1]["results"], summary["status"]), (0, "failed", 0, "failed"))
        self.assertIn("Demo exited with 2", self.notes[-1]["error"])
        self.assertIn("the tool said no", self.notes[-1]["error"])
        (self.folder / "report.txt").unlink()
        self.finish(0, report=False)
        self.assertEqual(self.notes[-1]["status"], "failed")
        self.assertIn("no report file report.txt", self.notes[-1]["error"])

    def test_a_counter_that_cannot_read_the_report_fails_the_run(self):
        def broken():
            raise ValueError("not a report")
        self.finish(count=broken)
        self.assertEqual(self.notes[-1]["status"], "failed")
        self.assertIn("could not be read: not a report", self.notes[-1]["error"])

    def test_a_reason_from_the_tools_own_log_fails_a_run_that_looked_fine(self):          # fix round 1, item 1
        seen = []
        self.finish(err="[INF] nothing", log_reasons=lambda log: seen.append(log) or ["Demo sent no request"])
        self.assertEqual((self.notes[-1]["status"], self.notes[-1]["results"]), ("failed", 0))
        self.assertIn("Demo sent no request", self.notes[-1]["error"])
        self.assertIn("[INF] nothing", seen[0])
        self.finish(err="[INF] fine", log_reasons=lambda log: [])
        self.assertEqual(self.notes[-1]["status"], "ran")

    def test_the_notes_of_an_attempt_carry_the_surface_finish_was_given(self):
        self.finish(0)
        self.finish(125)
        self.finish(0, surface="api")
        self.assertEqual(self.note_surfaces, ["security", "security", "api"])

    def test_every_guard_outcome_is_a_note_and_its_own_status(self):
        want = {124: ("failed", "timeout", "timed out"), 125: ("refused", "refused", "refused"),
                126: ("failed", "failed", "could not be executed"), 127: ("failed", "failed", "not found")}
        for code, (note_status, shown, words) in want.items():
            rc, summary = self.finish(code)
            note = self.notes[-1]
            self.assertEqual((rc, note["status"], note["exit"], note["results"], summary["status"]), (code, note_status, code, 0, shown))
            self.assertIn(words, note["error"])
        self.assertIn("demo timed out", self.err.getvalue())

    def test_a_tools_own_exit_inside_the_guards_range_is_a_failure_and_not_a_refusal(self):     # plan 3: `docker run` exits 125 on an engine error
        self.assertEqual(scanrun.TOOL_RESERVED, 123)
        self.assertNotIn(123, scanrun.GUARD_CODES)
        rc, summary = self.finish(scanrun.TOOL_RESERVED, err="docker: Error response from daemon: No such container")
        note = self.notes[-1]
        self.assertEqual((rc, note["status"], note["exit"], summary["status"]), (0, "failed", 123, "failed"))
        self.assertIn("exited with 123", note["error"])
        self.assertIn("ledger has the real code", note["error"])
        self.assertIn("No such container", note["error"])
        self.assertNotIn("refused", note["error"])
        self.finish(125)                                                                       # the guard's own 125 stays a refusal
        self.assertEqual(self.notes[-1]["status"], "refused")
        self.assertTrue(self.notes[-1]["error"].startswith("refused by the guard"))

    def test_summary_extra_and_notes_reach_the_printed_result(self):
        rc, summary = self.finish(2, ok_codes=(0, 1, 2), summary_extra={"input": "list", "urls": 3},
                                  notes=lambda code: ["warning: from the plan"] if code in (1, 2) else [])
        self.assertEqual((summary["input"], summary["urls"], summary["plan_notes"], summary["status"]), ("list", 3, ["warning: from the plan"], "ran"))
        self.assertNotIn("plan_notes", self.notes[-1])

    def test_note_fields_are_in_every_ledger_note_of_the_attempt_and_not_in_the_printed_extra(self):
        mark = {"replay": True, "candidate": "DAST-0123abcd"}
        for code in (0, 2, 124, 125, 126, 127):
            rc, summary = self.finish(code, note_fields=mark)
            note = self.notes[-1]
            self.assertEqual((note["replay"], note["candidate"], note["scanner"]), (True, "DAST-0123abcd", "demo"), code)
        self.assertNotIn("replay", summary)                                              # a note field is for the ledger; `summary_extra` is for the caller
        self.finish(0)
        self.assertNotIn("replay", self.notes[-1])                                       # an ordinary attempt has no marker
        with self.assertRaises(ValueError):                                              # a marker may not override what finish reports
            self.finish(0, note_fields={"status": "ran"})

    def test_after_runs_once_the_folder_is_scrubbed_and_its_answer_reaches_the_printed_result(self):
        seen = []

        def after(ran):
            seen.append((ran, (self.folder / "report.txt").read_text()))
            return {"reproduced": ran, "candidates_file": "x"}
        (self.folder / "leak.txt").write_text("the token is " + TOKEN)
        rc, summary = self.finish(0, after=after)
        self.assertEqual(seen, [(True, "report")])
        self.assertNotIn(TOKEN, (self.folder / "leak.txt").read_text())                   # the folder was scrubbed first
        self.assertEqual((summary["reproduced"], summary["candidates_file"], summary["status"]), (True, "x", "ran"))
        for code in (2, 124, 125):                                                       # a failed attempt and a guard outcome both say `not ran`
            seen.clear()
            rc, summary = self.finish(code, after=after)
            self.assertEqual((seen[0][0], summary["reproduced"]), (False, False), code)
        seen.clear()
        (self.folder / "report.txt").unlink()
        self.finish(0, report=False, after=lambda ran: seen.append(ran) or {})
        self.assertEqual(seen, [False])                                                   # no report: the tool did not run to its end

    def test_after_never_runs_when_a_file_could_not_be_cleaned(self):
        seen = []
        report = scanrun.secrets_scrub.ScrubReport()
        report.record("leak.txt", "failed")
        with mock.patch.object(scanrun.secrets_scrub, "scrub_tree", lambda folder, root: report):
            rc, summary = self.finish(0, after=lambda ran: seen.append(ran) or {"reproduced": True})
        self.assertEqual((rc, seen), (5, []))                                            # the files may still hold a secret: nothing reads them
        self.assertNotIn("reproduced", summary)

    def test_the_role_token_is_hidden_in_every_file_of_the_folder_and_in_the_log(self):
        (self.folder / "report.txt").write_text("echo %s" % TOKEN)
        rc, _ = self.finish(0, err="denied %s" % TOKEN, report=False)
        self.assertEqual(rc, 0)
        self.assertNotIn(TOKEN, (self.folder / "report.txt").read_text())
        self.assertNotIn(TOKEN, (self.folder / "run.log").read_text())
        self.assertNotIn(TOKEN, json.dumps(self.notes))

    def test_a_file_that_could_not_be_cleaned_is_exit_5_whatever_the_guard_code(self):       # fix round 1, item 4
        stuck = secrets_scrub.ScrubReport()
        stuck.failed.append("report.txt")
        for code in (0, 124, 125, 126, 127):
            self.err.truncate(0)
            self.err.seek(0)
            with mock.patch.object(secrets_scrub, "scrub_tree", lambda folder, root=None, **kw: stuck):
                rc, summary = self.finish(code)
            self.assertEqual(rc, 5, code)
            self.assertEqual(summary["failed"], ["report.txt"], code)
            self.assertIn("could not be cleaned", self.err.getvalue(), code)
            self.assertTrue(self.notes, code)                                              # the attempt is a note all the same

    def test_a_file_that_cannot_be_rewritten_is_removed_and_the_run_goes_on(self):
        (self.folder / "report.txt").write_text("echo %s" % TOKEN)
        removed = secrets_scrub.ScrubReport()
        removed.removed.append(("report.txt", "could not be rewritten"))
        with mock.patch.object(secrets_scrub, "scrub_tree", lambda folder, root=None, **kw: removed):
            rc, summary = self.finish(124, report=False)
        self.assertEqual((rc, summary["removed"][0]["file"]), (124, "report.txt"))
