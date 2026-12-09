"""`common.note`: the one public way to write a scanner's ledger note, with the surface the caller names."""
from __future__ import annotations

import json
import subprocess
from unittest import mock

from helpers import *  # noqa: F401,F403
import common
import ledger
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

    def test_an_unknown_surface_is_a_value_error_and_writes_nothing(self):
        for bad in ("", "nonsense", None, "Security"):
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


if __name__ == "__main__":
    unittest.main()
