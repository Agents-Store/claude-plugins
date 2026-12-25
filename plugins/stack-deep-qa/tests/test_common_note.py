"""`common.note`: the one public way to write a scanner's ledger note, with the surface the caller names."""
from __future__ import annotations

import io
import json
import subprocess
from unittest import mock

from helpers import *  # noqa: F401,F403
import cmdkit
import common
import ledger
import provision
import sandbox
import state
import static_scan
import scanrun


def entries_of(root, run_id):
    return ledger.read(root / ".deep-qa" / "runs" / run_id / "ledger.jsonl")


class Note(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_id = state.new_run(self.root, "standard")

    def notes(self):
        return [e for e in entries_of(self.root, self.run_id) if e.get("event") == "note"]

    def test_a_note_carries_the_detail_and_the_surface_the_caller_names(self):
        common.note(self.root, self.run_id, {"scanner": "zap", "status": "ran"}, surface="security")
        common.note(self.root, self.run_id, {"scanner": "role-matrix", "status": "ran"}, surface="api")
        found = {e["detail"]["scanner"]: e["surface"] for e in self.notes()}
        self.assertEqual(found, {"zap": "security", "role-matrix": "api"})

    def test_a_note_through_a_real_guard_child_lands_in_the_ledger(self):                                  # fix round 1: the suite writes a note in process (helpers); this is the one test that starts the guard as the script does
        with mock.patch.object(common, "subprocess", subprocess):
            common.note(self.root, self.run_id, {"scanner": "zap", "status": "ran"}, surface="security")
        (entry,) = self.notes()
        self.assertEqual((entry["detail"], entry["surface"]), ({"scanner": "zap", "status": "ran"}, "security"))
        child = subprocess.run(common.guard_argv("--root", str(self.root), "ledger", "append", "--run", self.run_id, "--event", "note", "--surface", "api", "--detail", '{"scanner": "child"}'),
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual([e["detail"]["scanner"] for e in self.notes()], ["zap", "child"])

    def test_a_note_of_the_infrastructure_names_no_surface_and_is_counted_by_none(self):                 # final fix wave C12
        common.note(self.root, self.run_id, {"sandbox": "up", "project": "qa-x", "services": 1}, surface=None)
        (entry,) = self.notes()
        self.assertNotIn("surface", entry)
        self.assertEqual(entry["detail"]["sandbox"], "up")

    def test_an_unknown_surface_is_a_value_error_and_writes_nothing(self):
        for bad in ("", "nonsense", "Security", 7):
            with self.assertRaises(ValueError, msg=repr(bad)):
                common.note(self.root, self.run_id, {"scanner": "zap"}, surface=bad)
        self.assertEqual(self.notes(), [])

    def test_a_guard_that_refuses_or_cannot_start_raises_the_ledger_note_error_with_exit_5(self):
        refused = subprocess.CompletedProcess([], 2, "", "refused: no such run")
        with mock.patch.object(common.subprocess, "run", return_value=refused):
            with self.assertRaises(common.LedgerNoteError) as caught:
                common.note(self.root, self.run_id, {"scanner": "zap"}, surface="security")
        self.assertEqual(caught.exception.code, 5)
        self.assertIn("exit 2", caught.exception.message)
        with mock.patch.object(common.subprocess, "run", side_effect=subprocess.TimeoutExpired("guard", 60)):
            with self.assertRaises(common.LedgerNoteError) as caught:
                common.note(self.root, self.run_id, {"scanner": "zap"}, surface="security")
        self.assertEqual(caught.exception.code, 5)

    def test_the_detail_goes_as_one_json_argument_never_a_shell_string(self):
        seen = []

        def fake(argv, **kw):
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(common.subprocess, "run", fake):
            common.note(self.root, self.run_id, {"scanner": "x y; rm", "error": "a'b\"c"}, surface="api")
        argv = seen[0]
        self.assertEqual(json.loads(argv[argv.index("--detail") + 1]), {"scanner": "x y; rm", "error": "a'b\"c"})
        self.assertEqual(argv[argv.index("--surface") + 1], "api")


class Callers(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_id = state.new_run(self.root, "standard")

    def surfaces(self):
        return [e["surface"] for e in entries_of(self.root, self.run_id) if e.get("event") == "note"]

    def test_static_scan_keeps_the_security_surface(self):
        static_scan._note(self.root, self.run_id, {"scanner": "trivy", "status": "ran"})
        self.assertEqual(self.surfaces(), ["security"])

    def test_scanrun_defaults_to_security_and_takes_another_surface_by_name(self):
        scanrun.note(self.root, self.run_id, {"scanner": "zap", "status": "ran"})
        scanrun.note(self.root, self.run_id, {"scanner": "role-matrix", "status": "ran"}, surface="api")
        self.assertEqual(self.surfaces(), ["security", "api"])

    def test_scanrun_no_longer_imports_the_security_skills_static_scan(self):
        self.assertFalse(hasattr(scanrun, "static_scan"))

    def test_a_guard_failure_is_the_callers_own_stop_with_the_guards_code(self):
        refused = subprocess.CompletedProcess([], 2, "", "refused")
        with mock.patch.object(common.subprocess, "run", return_value=refused):
            with self.assertRaises(scanrun.Stop) as caught:
                scanrun.note(self.root, self.run_id, {"scanner": "zap"})
            self.assertEqual(caught.exception.code, 5)
            with self.assertRaises(static_scan.Stop) as caught:
                static_scan._note(self.root, self.run_id, {"scanner": "trivy"})
            self.assertEqual(caught.exception.code, 5)


class OneCopy(unittest.TestCase):
    """Plan 4 task 1 (A1): the lock loader, the image probe, the guard's exit codes and the ledger note each have one definition."""

    def plugin_sources(self, exclude=()):
        for path in sorted(PLUGIN.rglob("*.py")):
            if path.relative_to(PLUGIN).parts[0] != "tests" and path.name not in exclude:
                yield path

    def test_one_lock_loader(self):                         # A1: no module but common (and provision, the parser itself) defines it
        seen = list(self.plugin_sources(exclude=("common.py", "provision.py")))
        self.assertGreater(len(seen), 20)
        for path in seen:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("def load_lock", text, path.name)
            self.assertNotIn("def _lock(", text, path.name)
        self.assertEqual(common.load_lock(), provision.load_lock())

    def test_a_damaged_lock_is_a_common_error_that_a_command_turns_into_exit_5(self):
        with mock.patch.object(provision, "load_lock", side_effect=provision.IntegrityError("schema is wrong")):
            with self.assertRaises(common.LockError) as caught:
                common.load_lock()
            self.assertIn("schema is wrong", str(caught.exception))
            with self.assertRaises(cmdkit.Stop) as stopped:
                cmdkit.lock_or_stop()
        self.assertEqual(stopped.exception.code, 5)
        self.assertIn("tools.lock.json", stopped.exception.message)

    def test_the_image_probe_is_one_function_that_asks_the_callers_runner(self):
        lock = common.load_lock()
        asked = []

        def runner_for(code):
            def runner(argv, **kw):
                asked.append((list(argv), kw))
                return code, "", ""
            return runner
        root = make_project(self, {})
        self.assertTrue(common.image_present(root, "zap", lock, {"PATH": "/usr/bin"}, runner_for(0)))
        self.assertFalse(common.image_present(root, "zap", lock, {"PATH": "/usr/bin"}, runner_for(1)))
        self.assertEqual(asked[0][0], ["docker", "image", "inspect", provision.image_ref("zap", lock)])
        self.assertEqual(asked[0][1]["cwd"], str(root))
        for path in self.plugin_sources(exclude=("common.py",)):
            self.assertNotIn("def image_present", path.read_text(encoding="utf-8"), path.name)
            self.assertNotIn("def _image_present", path.read_text(encoding="utf-8"), path.name)

    def test_guard_exit_codes_have_one_definition(self):
        import api_cmd
        import qa_guard
        self.assertIs(api_cmd.GUARD_CODES, common.GUARD_CODES)
        self.assertIs(scanrun.GUARD_CODES, common.GUARD_CODES)
        self.assertEqual(common.GUARD_CODES, qa_guard.GUARD_RANGE)

    def test_every_ledger_note_has_one_shape(self):         # sandbox, scanrun and static_scan notes reach common.note with the same keys
        seen = []

        def record(root, run_id, detail, *, surface):
            seen.append((root, run_id, dict(detail), surface))
        detail = {"scanner": "trivy", "status": "ran", "exit": 0, "results": 3, "seconds": 1.5}
        with mock.patch.object(common, "note", record):
            scanrun.note(self.root, "run-a", detail)
            static_scan._note(self.root, "run-a", detail)
            sandbox._note(self.root, "run-a", detail)
        self.assertEqual(len(seen), 3)
        for root, run_id, got, surface in seen:
            self.assertEqual((root, run_id, got), (self.root, "run-a", detail))
        self.assertEqual([surface for *_rest, surface in seen], ["security", "security", None])                # the sandbox's note is the run's infrastructure: no surface (final fix wave C12)

    def test_a_note_the_sandbox_cannot_write_is_a_warning_and_the_others_are_a_stop(self):
        def refused(root, run_id, detail, *, surface):
            raise common.LedgerNoteError(5, "the guard refused the ledger note (exit 2): refused")
        stderr = io.StringIO()
        with mock.patch.object(common, "note", refused), mock.patch("sys.stderr", stderr):
            sandbox._note(self.root, "run-a", {"sandbox": "up"})
            with self.assertRaises(scanrun.Stop) as caught:
                scanrun.note(self.root, "run-a", {"scanner": "zap"})
            with self.assertRaises(static_scan.Stop) as other:
                static_scan._note(self.root, "run-a", {"scanner": "trivy"})
        self.assertIn("ledger note could not be written", stderr.getvalue())
        self.assertEqual((caught.exception.code, other.exception.code), (5, 5))

    def setUp(self):
        self.root = make_project(self, {})


if __name__ == "__main__":
    unittest.main()
