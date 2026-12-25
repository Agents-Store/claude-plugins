from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard and deep-qa scripts on sys.path)
import common
import ledger
import locking
import state
from state import (MODES, SURFACE_LIMITS, budget, end_run, init_state, load_plan, new_run, plan_add, plan_set,
                   resume)

STATE_PY = DEEPQA / "state.py"
FIXED_CLOCK = lambda: 1_790_000_000.0  # noqa: E731


def sp(root, *args, **kw):                                                         # S5: the script's own `main` in this process; `sp_process` starts the real one
    return run_main(state, "--root", str(root), *args, cwd=root, **kw)


def sp_process(root, *args, **kw):
    return run_py(STATE_PY, "--root", str(root), *args, cwd=root, **kw)


class Layout(unittest.TestCase):
    def test_init_creates_the_layout_and_a_gitignore_that_keeps_only_scope(self):
        root = make_project(self, {})
        d = init_state(root)
        self.assertEqual(sorted(p.name for p in d.iterdir()), [".gitignore", "approvals", "cache", "runs"])
        self.assertEqual((d / ".gitignore").read_text(), "*\n!.gitignore\n!scope.yml\n")
        if shutil.which("git") is None:
            self.skipTest("git is not on PATH")
        subprocess.run(["git", "init", "-q"], cwd=str(root), check=True)
        kept = subprocess.run(["git", "check-ignore", "-q", ".deep-qa/scope.yml"], cwd=str(root))
        hidden = subprocess.run(["git", "check-ignore", "-q", ".deep-qa/runs/x"], cwd=str(root))
        self.assertEqual((kept.returncode, hidden.returncode), (1, 0))

    def test_init_twice_changes_nothing(self):
        root = make_project(self, {})
        d = init_state(root)
        (d / ".gitignore").write_text("*\n")          # an owner's edit is not overwritten
        init_state(root)
        self.assertEqual((d / ".gitignore").read_text(), "*\n")
        self.assertEqual(sorted(p.name for p in d.iterdir()), [".gitignore", "approvals", "cache", "runs"])

    def test_cli_init_prints_the_state_folder(self):
        root = make_project(self, {})
        r = sp(root, "init")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, str(root / ".deep-qa")))

    def test_init_refuses_a_state_folder_that_is_a_symlink_or_a_file(self):
        elsewhere = make_project(self, {})
        for build in (lambda p: p.symlink_to(elsewhere, target_is_directory=True), lambda p: p.write_text("x")):
            root = make_project(self, {})
            build(root / ".deep-qa")
            r = sp(root, "init")
            self.assertEqual(r.returncode, 5, r.stderr)
            self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), [])
            self.assertEqual(sp(root, "new-run", "--mode", "quick").returncode, 5)

    def test_init_refuses_a_state_subfolder_that_is_a_symlink(self):
        for name in ("approvals", "runs", "cache"):
            root = make_project(self, {})
            elsewhere = make_project(self, {})
            (root / ".deep-qa").mkdir()
            (root / ".deep-qa" / name).symlink_to(elsewhere, target_is_directory=True)
            r = sp(root, "init")
            self.assertEqual(r.returncode, 5, name)
            self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), [], name)


class Runs(unittest.TestCase):
    def test_new_run_creates_dirs_plan_and_a_ledger_start(self):
        root = make_project(self, {})
        rid = new_run(root, "standard")
        self.assertRegex(rid, r"^\d{8}-\d{6}-[0-9a-f]{4}$")
        run = root / ".deep-qa/runs" / rid
        self.assertTrue((run / "evidence").is_dir() and (run / "junit").is_dir())
        plan = load_plan(run)
        self.assertEqual((plan["schema"], plan["mode"], plan["token_budget"], plan["tasks"]),
                         ("deep-qa/plan@1", "standard", 8_000_000, []))
        self.assertEqual(plan["run_id"], rid)
        self.assertRegex(plan["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        first = ledger.read(run / "ledger.jsonl")[0]
        self.assertEqual(first["event"], "run.start")
        self.assertEqual(first["detail"], {"mode": "standard", "token_budget": 8_000_000})

    def test_new_run_takes_its_time_from_the_clock(self):
        root = make_project(self, {})
        rid = new_run(root, "quick", clock=FIXED_CLOCK)
        self.assertTrue(rid.startswith("20260921-"), rid)
        self.assertEqual(load_plan(root / ".deep-qa/runs" / rid)["created_at"], "2026-09-21T14:13:20Z")

    def test_a_failed_run_start_removes_the_run_folder(self):                       # R32
        root = make_project(self, {})
        failing = [sys.executable, "-B", "-c", "import sys; sys.stderr.write('guard says no'); sys.exit(5)"]
        with mock.patch.object(state, "guard_argv", return_value=failing):
            with self.assertRaises(RuntimeError) as ctx:
                new_run(root, "quick")
        self.assertIn("guard says no", str(ctx.exception))
        self.assertEqual(list((root / ".deep-qa/runs").iterdir()), [])

    def test_unknown_mode_is_refused(self):
        root = make_project(self, {})
        with self.assertRaises(ValueError):
            new_run(root, "thorough")
        r = sp(root, "new-run", "--mode", "thorough")
        self.assertEqual(r.returncode, 2)
        self.assertFalse((root / ".deep-qa/runs").exists())

    def test_a_run_on_a_leased_docker_host_records_its_lease_and_engine(self):
        root = make_project(self, {})
        rid = new_run(root, "quick", lease="lease-1a2b3c4d")
        run = root / ".deep-qa/runs" / rid
        plan = load_plan(run)
        self.assertEqual((plan["lease"], plan["engine"]), ("lease-1a2b3c4d", "ssh"))
        self.assertEqual(ledger.read(run / "ledger.jsonl")[0]["detail"], {"mode": "quick", "token_budget": 2_000_000, "lease": "lease-1a2b3c4d", "engine": "ssh"})
        local = load_plan(root / ".deep-qa/runs" / new_run(root, "quick"))
        self.assertNotIn("lease", local)                                              # a run on this machine's own engine names neither
        self.assertNotIn("engine", local)

    def test_a_lease_or_engine_that_is_not_valid_is_refused_before_a_run_exists(self):
        root = make_project(self, {})
        for kwargs in ({"lease": "Bad Lease"}, {"lease": "../x"}, {"lease": "lease-1", "engine": "tcp"}, {"engine": "ssh"}):
            with self.assertRaises(ValueError, msg=kwargs):
                new_run(root, "quick", **kwargs)
        self.assertFalse((root / ".deep-qa/runs").exists())

    def test_bind_records_the_lease_once_and_refuses_another(self):
        root = make_project(self, {})
        run = root / ".deep-qa/runs" / new_run(root, "quick")
        self.assertEqual(state.bind_engine(run, "lease-1a2b3c4d"), {"lease": "lease-1a2b3c4d", "engine": "ssh"})
        self.assertEqual(state.bind_engine(run, "lease-1a2b3c4d"), {"lease": "lease-1a2b3c4d", "engine": "ssh"})      # the same lease again changes nothing
        with self.assertRaises(ValueError):
            state.bind_engine(run, "lease-other")
        self.assertEqual(load_plan(run)["lease"], "lease-1a2b3c4d")
        self.assertEqual(plan_add(run, "web", "still works"), "t01")

    def test_check_engine_judges_a_binding_without_writing_it(self):
        root = make_project(self, {})
        run = root / ".deep-qa/runs" / new_run(root, "quick")
        before = (run / "plan.json").read_bytes()
        state.check_engine(run, "lease-1a2b3c4d")
        self.assertEqual((run / "plan.json").read_bytes(), before)                            # nothing was bound
        state.bind_engine(run, "lease-1a2b3c4d")
        state.check_engine(run, "lease-1a2b3c4d")
        with self.assertRaises(ValueError):
            state.check_engine(run, "lease-other")
        with self.assertRaises(ValueError):
            state.check_engine(run, "Bad Lease")
        (run / "plan.json").unlink()
        with self.assertRaises(ValueError):
            state.check_engine(run, "lease-1a2b3c4d")

    def test_cli_new_run_and_bind_take_the_lease(self):
        root = make_project(self, {})
        made = sp(root, "new-run", "--mode", "quick", "--lease", "lease-1a2b3c4d")
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(load_plan(Path(json.loads(made.stdout)["dir"]))["engine"], "ssh")
        other = new_run(root, "quick")
        self.assertEqual(sp(root, "bind", "--run", other, "--lease", "lease-1a2b3c4d").returncode, 0)
        self.assertEqual(json.loads(sp(root, "plan", "show", "--run", other).stdout)["lease"], "lease-1a2b3c4d")
        self.assertEqual(sp(root, "bind", "--run", other, "--lease", "lease-zzz").returncode, 2)
        self.assertEqual(sp(root, "new-run", "--mode", "quick", "--engine", "ssh").returncode, 2)

    def test_cli_new_run_prints_id_and_dir(self):
        root = make_project(self, {})
        r = sp(root, "new-run", "--mode", "deep")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["dir"], str(root / ".deep-qa/runs" / out["run_id"]))
        self.assertEqual(load_plan(Path(out["dir"]))["token_budget"], 25_000_000)


class Plan(unittest.TestCase):
    def run_dir(self):
        root = make_project(self, {})
        return root, root / ".deep-qa/runs" / new_run(root, "standard")

    def test_plan_add_set_show_round_trip(self):
        _, run = self.run_dir()
        tid = plan_add(run, "web", "Smoke flows as the shopper role")
        self.assertEqual(tid, "t01")
        self.assertEqual(plan_set(run, tid, "skipped", "no surface skill in this version")["status"], "skipped")
        task = load_plan(run)["tasks"][0]
        self.assertEqual((task["id"], task["surface"], task["status"], task["reason"]),
                         ("t01", "web", "skipped", "no surface skill in this version"))
        self.assertRegex(task["updated_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        with self.assertRaises(ValueError):
            plan_set(run, tid, "maybe")
        with self.assertRaises(ValueError):
            plan_add(run, "desktop", "x")
        with self.assertRaises(ValueError):
            plan_set(run, "t99", "done")

    def test_setting_a_status_without_a_reason_clears_the_old_reason(self):
        _, run = self.run_dir()
        tid = plan_add(run, "api", "Check the order endpoints")
        plan_set(run, tid, "blocked", "no credentials")
        self.assertIsNone(plan_set(run, tid, "running")["reason"])

    def test_ids_grow_past_99(self):
        _, run = self.run_dir()
        ids = [plan_add(run, "cli", "task %d" % i) for i in range(101)]
        self.assertEqual((ids[0], ids[98], ids[99], ids[100]), ("t01", "t99", "t100", "t101"))

    def test_titles_are_stripped_and_limited(self):                                  # R31
        _, run = self.run_dir()
        tid = plan_add(run, "web", "  padded title \t")
        self.assertEqual(load_plan(run)["tasks"][0]["title"], "padded title")
        for bad in ("", "   ", "x" * 201, "two\nlines", "bell\x07", "nul\x00", "esc\x1b[31m", "sep\u2028x", 5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                plan_add(run, "web", bad)
        plan_add(run, "web", "x" * 200)
        self.assertEqual(len(load_plan(run)["tasks"]), 2)
        with self.assertRaises(ValueError):
            plan_set(run, tid, "done", "line\nbreak")

    def test_cli_round_trip_and_exit_codes(self):
        root, run = self.run_dir()
        rid = run.name
        r = sp_process(root, "plan", "add", "--run", rid, "--surface", "api", "--title", "Order endpoints")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "t01"))
        r = sp_process(root, "plan", "set", "--run", rid, "--task", "t01", "--status", "done")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["status"], "done")
        r = sp_process(root, "plan", "show", "--run", rid)
        self.assertEqual(json.loads(r.stdout)["tasks"][0]["status"], "done")
        for args in (("plan", "add", "--run", rid, "--surface", "desktop", "--title", "x"),
                     ("plan", "add", "--run", rid, "--surface", "api", "--title", " "),
                     ("plan", "set", "--run", rid, "--task", "t01", "--status", "maybe"),
                     ("plan", "set", "--run", rid, "--task", "t42", "--status", "done"),
                     ("plan", "set", "--run", rid, "--task", "../x", "--status", "done")):
            with self.subTest(args=args):
                self.assertEqual(sp_process(root, *args).returncode, 2)

    def test_concurrent_plan_updates_do_not_lose_tasks(self):                       # Review Focus 3
        root, run = self.run_dir()
        procs = [subprocess.Popen(
            [sys.executable, "-B", "-c",
             "import subprocess, sys\n"
             "for i in range(10):\n"
             "    r = subprocess.run([sys.executable, '-B', sys.argv[1], '--root', sys.argv[2], 'plan', 'add',\n"
             "                        '--run', sys.argv[3], '--surface', 'api', '--title', 'n'],\n"
             "                       stdout=subprocess.DEVNULL)\n"
             "    sys.exit(r.returncode) if r.returncode else None\n",
             str(STATE_PY), str(root), run.name], cwd=str(root)) for _ in range(4)]
        self.assertEqual([p.wait(timeout=120) for p in procs], [0, 0, 0, 0])
        ids = [t["id"] for t in load_plan(run)["tasks"]]
        self.assertEqual(sorted(ids), ["t%02d" % i for i in range(1, 41)])

    def test_a_corrupt_plan_is_never_overwritten(self):                              # R30
        root, run = self.run_dir()
        plan_add(run, "web", "first")
        (run / "plan.json").write_text("{not json", encoding="utf-8")
        r = sp(root, "plan", "add", "--run", run.name, "--surface", "api", "--title", "second")
        self.assertEqual(r.returncode, 5)
        self.assertEqual((run / "plan.json").read_text(encoding="utf-8"), "{not json")
        self.assertEqual(sp(root, "plan", "show", "--run", run.name).returncode, 5)
        (run / "plan.json").write_text('{"schema": "other"}', encoding="utf-8")
        self.assertEqual(sp(root, "plan", "show", "--run", run.name).returncode, 5)
        (run / "plan.json").unlink()
        self.assertEqual(sp(root, "plan", "add", "--run", run.name, "--surface", "api", "--title", "x").returncode, 5)
        self.assertFalse((run / "plan.json").exists())


class PlanHelpAndList(unittest.TestCase):
    def test_plan_set_help_lists_every_status(self):
        root = make_project(self, {})
        text = " ".join(sp(root, "plan", "set", "--help").stdout.split())
        for name in state.STATUSES:
            self.assertIn(name, text)
        self.assertIn("one of pending, running, done, skipped, failed, blocked", text)

    def test_an_unknown_status_keeps_its_error_text(self):
        root = make_project(self, {})
        rid = new_run(root, "standard")
        sp(root, "plan", "add", "--run", rid, "--surface", "web", "--title", "one")
        r = sp(root, "plan", "set", "--run", rid, "--task", "t01", "--status", "in_progress")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("status must be one of pending, running, done, skipped, failed, blocked", r.stderr)

    def test_plan_list_prints_the_same_json_as_show(self):
        root = make_project(self, {})
        rid = new_run(root, "standard")
        for surface, title in (("web", "first"), ("api", "second")):
            self.assertRegex(sp(root, "plan", "add", "--run", rid, "--surface", surface, "--title", title).stdout, r"^t0[12]\n$")
        shown, listed = sp(root, "plan", "show", "--run", rid), sp(root, "plan", "list", "--run", rid)
        self.assertEqual((listed.returncode, listed.stdout), (0, shown.stdout))
        self.assertEqual(len(json.loads(listed.stdout)["tasks"]), 2)
        self.assertIn("same as show", " ".join(sp(root, "plan", "--help").stdout.split()))

    def test_plan_list_fails_like_show_on_a_broken_plan(self):
        root = make_project(self, {})
        rid = new_run(root, "standard")
        (root / ".deep-qa/runs" / rid / "plan.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(sp(root, "plan", "list", "--run", rid).returncode, sp(root, "plan", "show", "--run", rid).returncode)


class Resume(unittest.TestCase):
    def make_run(self, root, rid, statuses=()):
        run = root / ".deep-qa/runs" / rid
        for sub in ("evidence", "junit"):
            (run / sub).mkdir(parents=True)
        tasks = [{"id": "t%02d" % i, "surface": "api", "title": "t", "status": s, "reason": None,
                  "updated_at": "2026-01-01T00:00:00Z"} for i, s in enumerate(statuses, 1)]
        common.write_json_atomic(run / "plan.json", {"schema": "deep-qa/plan@1", "run_id": rid, "mode": "quick",
                                                     "created_at": "2026-01-01T00:00:00Z", "token_budget": 1,
                                                     "tasks": tasks})
        return run

    def test_resume_finds_the_latest_unfinished_run(self):
        root = make_project(self, {})
        init_state(root)
        self.make_run(root, "20260101-000000-aaaa", ["done", "skipped"])
        b = self.make_run(root, "20260102-000000-bbbb", ["done", "pending"])
        self.assertEqual(resume(root), "20260102-000000-bbbb")
        plan_set(b, "t02", "failed")
        self.assertIsNone(resume(root))

    def test_a_run_without_tasks_is_unfinished_until_ended(self):                    # R27
        root = make_project(self, {})
        rid = new_run(root, "quick")
        self.assertEqual(resume(root), rid)
        end_run(root, rid)
        self.assertIsNone(resume(root))

    def test_an_ended_run_with_open_tasks_is_not_resumed(self):                      # R27
        root = make_project(self, {})
        rid = new_run(root, "quick")
        plan_add(root / ".deep-qa/runs" / rid, "web", "open")
        self.assertEqual(resume(root), rid)
        end_run(root, rid)
        self.assertIsNone(resume(root))

    def test_resume_skips_a_corrupt_plan(self):                                     # triage 174
        root = make_project(self, {})
        old = new_run(root, "quick", clock=lambda: 1_800_000_000.0)
        new = new_run(root, "quick", clock=lambda: 1_800_000_100.0)
        state._plan_path(root / ".deep-qa/runs" / new).write_text("{not json")
        with mock.patch.object(sys, "stderr", io.StringIO()) as err:
            self.assertEqual(resume(root), old)
        self.assertIn(new, err.getvalue())
        r = sp(root, "resume")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, old))
        self.assertIn(new, r.stderr)

    def test_new_run_prints_an_absolute_dir(self):                                  # triage 175
        root = make_project(self, {})
        r = run_py(STATE_PY, "--root", ".", "new-run", "--mode", "quick", cwd=root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(Path(json.loads(r.stdout)["dir"]).is_absolute())

    def test_resume_ignores_folders_that_are_not_runs(self):
        root = make_project(self, {})
        init_state(root)
        (root / ".deep-qa/runs/not-a-run").mkdir()
        (root / ".deep-qa/runs/20260101-000000-cccc").mkdir()       # a folder with no plan
        self.assertIsNone(resume(root))

    def test_cli_resume_exit_codes(self):                                           # R9
        root = make_project(self, {})
        self.assertEqual(sp(root, "resume").returncode, 1)
        rid = new_run(root, "quick")
        r = sp(root, "resume")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, rid))
        self.assertEqual(sp(root, "end-run", "--run", rid).returncode, 0)
        self.assertEqual(sp(root, "resume").returncode, 1)


class EndRunWithMachines(unittest.TestCase):                                      # final fix wave B6
    def project(self, *records):
        root = make_project(self, {})
        rid = new_run(root, "quick")
        (root / ".deep-qa/leases.json").write_text(json.dumps([dict(r, run_id=r.get("run_id", rid)) for r in records]))
        return root, rid

    def test_end_run_refuses_while_a_rented_machine_of_the_run_is_open(self):
        root, rid = self.project({"id": "lease-1a2b3c4d", "deleted_at": None})
        done = sp(root, "end-run", "--run", rid)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("lease-1a2b3c4d", done.stderr)
        self.assertIn("lease.py delete --lease", done.stderr)
        self.assertIn("lease.py sweep", done.stderr)
        self.assertNotIn("ended_at", load_plan(root / ".deep-qa/runs" / rid))                   # the run stays open
        self.assertEqual([e["event"] for e in ledger.read(root / ".deep-qa/runs" / rid / "ledger.jsonl")], ["run.start"])

    def test_a_deleted_lease_another_runs_lease_and_no_file_do_not_stop_it(self):
        root, rid = self.project({"id": "lease-aaaa0001", "deleted_at": "2026-12-10T12:00:00Z"}, {"id": "lease-bbbb0002", "deleted_at": None, "run_id": "20260101-000000-abcd"})
        self.assertEqual(sp(root, "end-run", "--run", rid).returncode, 0)
        other = make_project(self, {})
        rid2 = new_run(other, "quick")
        self.assertEqual(sp(other, "end-run", "--run", rid2).returncode, 0)

    def test_a_mac_whose_deletion_is_scheduled_ends_the_run_with_a_warning(self):                # Apple's 24 hour minimum: a legitimate end of a run
        root, rid = self.project({"id": "lease-cccc0003", "deleted_at": None, "deletion_scheduled_at": "2026-12-10T12:00:00Z"})
        done = sp(root, "end-run", "--run", rid)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("warning", done.stderr)
        self.assertIn("lease-cccc0003", done.stderr)

    def test_an_unreadable_lease_list_is_exit_5_and_the_run_stays_open(self):
        root, rid = self.project()
        (root / ".deep-qa/leases.json").write_text("{not json")
        self.assertEqual(sp(root, "end-run", "--run", rid).returncode, 5)
        self.assertNotIn("ended_at", load_plan(root / ".deep-qa/runs" / rid))


class EndRun(unittest.TestCase):
    def test_end_run_sets_ended_at_and_logs_run_end_once(self):                      # R27
        root = make_project(self, {})
        rid = new_run(root, "quick")
        run = root / ".deep-qa/runs" / rid
        plan_add(run, "web", "a")
        end_run(root, rid)
        ended = load_plan(run)["ended_at"]
        self.assertRegex(ended, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        end_run(root, rid)
        self.assertEqual(load_plan(run)["ended_at"], ended)
        events = [e["event"] for e in ledger.read(run / "ledger.jsonl")]
        self.assertEqual(events, ["run.start", "run.end"])
        self.assertTrue(ledger.verify(run / "ledger.jsonl").ok)

    def test_a_failed_run_end_leaves_the_run_open(self):
        root = make_project(self, {})
        rid = new_run(root, "quick")
        failing = [sys.executable, "-B", "-c", "import sys; sys.exit(5)"]
        with mock.patch.object(state, "guard_argv", return_value=failing):
            with self.assertRaises(RuntimeError):
                end_run(root, rid)
        self.assertNotIn("ended_at", load_plan(root / ".deep-qa/runs" / rid))


    def test_end_run_logs_once_and_outside_the_plan_lock(self):                     # triage 173
        root = make_project(self, {})
        run = new_run(root, "quick")
        seen = []

        def append(root_, run_id, event, detail):
            with locking.locked(state._plan_path(root / ".deep-qa/runs" / run_id), timeout_s=0.5):
                seen.append(event)                                                  # times out if end_run holds it
        with mock.patch.object(state, "_guard_append", append):
            end_run(root, run)
            end_run(root, run)
        self.assertEqual(seen.count("run.end"), 1)

    def test_a_refused_run_end_takes_the_mark_back_and_a_retry_ends_the_run(self):  # F08
        root = make_project(self, {})
        rid = new_run(root, "quick")
        run = root / ".deep-qa/runs" / rid

        def refuse(*_a):
            raise RuntimeError("guard refused")
        with mock.patch.object(state, "_guard_append", refuse):
            with self.assertRaises(RuntimeError):
                end_run(root, rid)
        self.assertNotIn("ended_at", load_plan(run))
        end_run(root, rid)
        self.assertIn("ended_at", load_plan(run))
        self.assertEqual([e["event"] for e in ledger.read(run / "ledger.jsonl")], ["run.start", "run.end"])


class Budget(unittest.TestCase):
    def run_dir(self, mode="standard"):
        root = make_project(self, {})
        return root, root / ".deep-qa/runs" / new_run(root, mode)

    def test_budget_counts_actions_from_the_ledger(self):
        _, run = self.run_dir()
        for _ in range(199):
            ledger.append(run / "ledger.jsonl", "action.start", {"surface": "web"})
        self.assertFalse(budget(run, "web")["surfaces"]["web"]["exhausted"])
        ledger.append(run / "ledger.jsonl", "actions", {"surface": "web", "count": 1})
        b = budget(run, "web")["surfaces"]["web"]
        self.assertEqual((b["actions"], b["limit"], b["exhausted"]), (200, 200, True))

    def test_budget_sums_tokens_per_surface_and_for_the_run(self):
        _, run = self.run_dir("quick")
        log = run / "ledger.jsonl"
        ledger.append(log, "model.stage", {"surface": "web", "tokens": 1_000_000})
        ledger.append(log, "model.stage", {"surface": "api", "tokens": 600_000})
        ledger.append(log, "model.stage", {"tokens": 400_000})
        ledger.append(log, "note", {"tokens": True, "surface": "web"})       # not a number: ignored
        b = budget(run)
        self.assertEqual(sorted(b["surfaces"]), sorted(common.paths.SURFACES))
        self.assertEqual(b["run"], {"tokens": 2_000_000, "tokens_measured": True, "token_budget": 2_000_000, "exhausted": True})
        self.assertEqual((b["surfaces"]["web"]["tokens"], b["surfaces"]["web"]["token_limit"]), (1_000_000, 2_000_000))
        self.assertEqual((b["surfaces"]["api"]["tokens"], b["surfaces"]["api"]["token_limit"]), (600_000, None))
        self.assertFalse(b["surfaces"]["web"]["exhausted"])

    def test_surface_token_limit_exhausts_the_surface(self):
        _, run = self.run_dir("deep")
        ledger.append(run / "ledger.jsonl", "model.stage", {"surface": "android", "tokens": 1_500_000})
        b = budget(run, "android")
        self.assertEqual(list(b["surfaces"]), ["android"])
        self.assertTrue(b["surfaces"]["android"]["exhausted"])
        self.assertFalse(b["run"]["exhausted"])

    def test_the_action_limits_are_the_ones_five_pilots_calibrated(self):
        """Calibrated on five pilots (task 16): web 150 -> 200, api 300 -> 500, mcp 300 -> 400, security 60 -> 80; android 100, ios 100, cli 300 and telegram 80 stay (no evidence to move them)."""
        self.assertEqual({name: limits.get("actions") for name, limits in SURFACE_LIMITS.items()},
                         {"web": 200, "android": 100, "ios": 100, "api": 500, "mcp": 400, "cli": 300, "telegram": 80, "security": 80})

    def test_the_token_budgets_are_unchanged_because_no_pilot_measured_them(self):
        """The token budgets stay at 2M/8M/25M a run and web 2M, android 1.5M, ios 1.5M: no run logged tokens before the unmeasured fix."""
        self.assertEqual(MODES, {"quick": 2_000_000, "standard": 8_000_000, "deep": 25_000_000})
        self.assertEqual({n: limits.get("tokens") for n, limits in SURFACE_LIMITS.items() if "tokens" in limits},
                         {"web": 2_000_000, "android": 1_500_000, "ios": 1_500_000})

    def test_tokens_nobody_logged_are_unmeasured_and_not_zero(self):                # g125
        _, run = self.run_dir()
        ledger.append(run / "ledger.jsonl", "action.start", {"surface": "web"})
        ledger.append(run / "ledger.jsonl", "model.stage", {"surface": "web", "model": "demo"})         # no tokens in it
        b = budget(run)
        self.assertEqual((b["run"]["tokens"], b["run"]["tokens_measured"]), (None, False))
        for name, surface in b["surfaces"].items():
            self.assertEqual((surface["tokens"], surface["tokens_measured"]), (None, False), name)
            self.assertFalse(surface["exhausted"], name)
        self.assertFalse(b["run"]["exhausted"])
        self.assertEqual(b["surfaces"]["web"]["actions"], 1)                        # the actions are still counted

    def test_a_stage_with_tokens_makes_that_surface_and_the_run_measured(self):    # g125
        _, run = self.run_dir()
        ledger.append(run / "ledger.jsonl", "model.stage", {"surface": "web", "tokens": 1200})
        b = budget(run)
        self.assertEqual((b["run"]["tokens"], b["run"]["tokens_measured"]), (1200, True))
        self.assertEqual((b["surfaces"]["web"]["tokens"], b["surfaces"]["web"]["tokens_measured"]), (1200, True))
        self.assertEqual((b["surfaces"]["api"]["tokens"], b["surfaces"]["api"]["tokens_measured"]), (None, False))

    def test_the_budget_command_prints_null_and_the_flag_for_unmeasured_tokens(self):   # g125
        root, run = self.run_dir()
        out = json.loads(sp(root, "budget", "--run", run.name).stdout)
        self.assertEqual((out["run"]["tokens"], out["run"]["tokens_measured"]), (None, False))
        self.assertEqual((out["surfaces"]["web"]["tokens"], out["surfaces"]["web"]["tokens_measured"]), (None, False))

    def test_the_security_surface_has_a_dynamic_budget_of_guarded_runs(self):
        self.assertEqual(SURFACE_LIMITS["security"], {"actions": 80})          # one action per ZAP, Nuclei or dalfox run and per replay
        _, run = self.run_dir()
        for _ in range(79):
            ledger.append(run / "ledger.jsonl", "action.start", {"surface": "security"})
        s = budget(run, "security")["surfaces"]["security"]
        self.assertEqual((s["actions"], s["limit"], s["exhausted"]), (79, 80, False))
        ledger.append(run / "ledger.jsonl", "action.start", {"surface": "security"})
        s = budget(run, "security")["surfaces"]["security"]
        self.assertEqual((s["actions"], s["limit"], s["exhausted"]), (80, 80, True))
        self.assertIsNone(s["token_limit"])                                    # the static scanners are not model work

    def test_ledger_notes_do_not_spend_the_security_budget(self):
        _, run = self.run_dir()
        for _ in range(100):
            ledger.append(run / "ledger.jsonl", "note", {"surface": "security", "detail": {"scanner": "trivy", "status": "ran"}})
        self.assertFalse(budget(run, "security")["surfaces"]["security"]["exhausted"])

    def test_a_surface_without_a_token_limit_is_never_exhausted_by_tokens(self):
        _, run = self.run_dir()
        for surface in ("api", "mcp", "cli", "telegram", "security"):
            ledger.append(run / "ledger.jsonl", "model.stage", {"surface": surface, "tokens": 3_000_000})
        for surface in ("api", "mcp", "cli", "telegram", "security"):
            s = budget(run, surface)["surfaces"][surface]
            self.assertIsNone(s["token_limit"])
            self.assertFalse(s["exhausted"], surface)

    def test_unknown_surface_is_refused(self):
        _, run = self.run_dir()
        with self.assertRaises(ValueError):
            budget(run, "desktop")

    def test_a_broken_ledger_raises(self):                                          # R28
        root, run = self.run_dir()
        with open(str(run / "ledger.jsonl"), "a", encoding="utf-8") as f:
            f.write("this is not json\n")
        with self.assertRaises(ValueError):
            budget(run)
        r = sp(root, "budget", "--run", run.name)
        self.assertEqual(r.returncode, 5)
        self.assertIn("ledger line", r.stderr)

    def test_cli_exit_4_rules(self):                                                # R29
        root, run = self.run_dir("quick")
        log = run / "ledger.jsonl"
        r = sp(root, "budget", "--run", run.name)
        self.assertEqual(r.returncode, 0)
        self.assertIsNone(json.loads(r.stdout)["run"]["tokens"])                       # nobody logged tokens: unmeasured, not 0
        for _ in range(80):
            ledger.append(log, "action.start", {"surface": "telegram"})
        self.assertEqual(sp(root, "budget", "--run", run.name).returncode, 0)          # one surface alone: still 0
        self.assertEqual(sp(root, "budget", "--run", run.name, "--surface", "web").returncode, 0)
        r = sp(root, "budget", "--run", run.name, "--surface", "telegram")
        self.assertEqual(r.returncode, 4)
        self.assertTrue(json.loads(r.stdout)["surfaces"]["telegram"]["exhausted"])
        ledger.append(log, "model.stage", {"tokens": 2_000_000})
        self.assertEqual(sp(root, "budget", "--run", run.name).returncode, 4)           # the run budget
        self.assertEqual(sp(root, "budget", "--run", run.name, "--surface", "web").returncode, 4)
        self.assertEqual(sp(root, "budget", "--run", run.name, "--surface", "desktop").returncode, 2)


class Hostile(unittest.TestCase):
    def test_run_ids_are_validated_before_anything_is_touched(self):                # R4/R33
        root = make_project(self, {})
        rid = new_run(root, "quick")
        before = sorted(str(p) for p in root.rglob("*"))
        bad = ("../../x", "..", "", "20260101-000000-abcd", rid + "\n", rid[:-4] + "ABCD", "/tmp/outside.txt",
               rid + "/../" + rid)
        commands = (("plan", "show"), ("plan", "add", "--surface", "api", "--title", "t"),
                    ("plan", "set", "--task", "t01", "--status", "done"), ("budget",), ("end-run",))
        for value in bad:
            for cmd in commands:
                args = list(cmd[:cmd.index("--surface")] if "--surface" in cmd else cmd)
                full = [*args, "--run", value, *(cmd[len(args):])]
                with self.subTest(run=value, cmd=cmd):
                    self.assertEqual(sp(root, *full).returncode, 2)
        self.assertEqual(sorted(str(p) for p in root.rglob("*")), before)


class CommonHelpers(unittest.TestCase):
    def test_guard_argv_points_at_the_sibling_guard(self):
        argv = common.guard_argv("--root", "r", "ledger", "verify")
        self.assertEqual(argv[:3], [sys.executable, "-B", str(GUARD / "qa_guard.py")])
        self.assertEqual(argv[3:], ["--root", "r", "ledger", "verify"])
        self.assertEqual(common.GUARD_SCRIPTS, GUARD)
        self.assertEqual(sys.path.count(str(GUARD)), 1)

    def test_read_json_defaults_only_for_a_missing_file(self):                       # R30
        root = make_project(self, {"ok.json": '{"a": 1}', "bad.json": "{nope", "deep.json": "[" * 100000,
                                   "empty.json": ""})
        self.assertEqual(common.read_json(root / "ok.json", None), {"a": 1})
        self.assertEqual(common.read_json(root / "missing.json", {"d": 1}), {"d": 1})
        for name in ("bad.json", "deep.json", "empty.json"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                common.read_json(root / name, {})
        with mock.patch.object(common, "MAX_JSON_BYTES", 4):
            with self.assertRaises(ValueError):
                common.read_json(root / "ok.json", None)

    def test_write_json_atomic_replaces_the_file_and_leaves_no_temp_files(self):     # R30
        root = make_project(self, {})
        target = root / "out.json"
        common.write_json_atomic(target, {"a": [1, 2], "t": "caf\u00e9 \ud800"})
        common.write_json_atomic(target, {"b": 2})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"b": 2})
        self.assertEqual(sorted(p.name for p in root.iterdir()), ["out.json"])
        with self.assertRaises(TypeError):
            common.write_json_atomic(target, {"bad": object()})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"b": 2})
        self.assertEqual(sorted(p.name for p in root.iterdir()), ["out.json"])

    def test_a_missing_guard_exits_2_with_a_clear_message(self):
        root = make_project(self, {})
        scripts = root / "skills/deep-qa/scripts"
        scripts.mkdir(parents=True)
        shutil.copy(str(DEEPQA / "common.py"), str(scripts / "common.py"))
        r = run_py(scripts / "common.py", cwd=root)
        self.assertEqual(r.returncode, 2)
        self.assertIn("qa-guard skill missing next to deep-qa: install the whole plugin", r.stderr)


class ModesReference(unittest.TestCase):
    @staticmethod
    def tables():
        text = (DEEPQA.parent / "references/modes.md").read_text(encoding="utf-8")
        out, current = [], None
        for line in text.splitlines():
            if line.startswith("|"):
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if current is None:
                    current = []
                    out.append(current)
                current.append(cells)
            else:
                current = None
        return out

    @staticmethod
    def number(cell):
        return None if cell == "\u2014" else int(cell.replace(",", ""))

    def test_modes_reference_matches_the_code(self):
        modes, surfaces = self.tables()
        self.assertEqual(modes[0], ["Mode", "Run token budget", "Covers"])
        self.assertEqual({r[0]: self.number(r[1]) for r in modes[2:]}, MODES)
        self.assertEqual(surfaces[0], ["Surface", "Actions", "Tokens"])
        parsed = {}
        for name, actions, tokens in surfaces[2:]:
            parsed[name] = {k: v for k, v in (("actions", self.number(actions)), ("tokens", self.number(tokens)))
                            if v is not None}
        self.assertEqual(parsed, SURFACE_LIMITS)
        self.assertEqual(list(parsed), list(common.paths.SURFACES))


if __name__ == "__main__":
    unittest.main()
