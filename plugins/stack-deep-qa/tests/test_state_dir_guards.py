"""Every script that reads or writes under `.deep-qa` refuses a state folder that something else could redirect (ledger T3)."""
from __future__ import annotations

import json

from helpers import *  # noqa: F401,F403
from state import new_run
import app_model, codify, detect, doctor, findings, flows, report

RUN = "20261204-101500-abcd"
SCRIPTS = {"doctor": DEEPQA / "doctor.py", "detect": DEEPQA / "detect.py", "findings": DEEPQA / "findings.py",
           "report": DEEPQA / "report.py", "flows": DEEPQA / "flows.py", "codify": DEEPQA / "codify.py",
           "app_model": DEEPQA / "app_model.py"}
MODULES = {"doctor": doctor, "detect": detect, "findings": findings, "report": report, "flows": flows, "codify": codify, "app_model": app_model}   # S5: the scripts' own `main`, in this process; the two calls that keep `run_py` are the process boundary


class StateDirGuards(unittest.TestCase):
    def linked_project(self, name):
        """A project whose `.deep-qa` (or one of its folders) is a link to a folder that holds a real-looking run."""
        elsewhere = make_project(self, {})
        run = elsewhere / "runs" / RUN
        run.mkdir(parents=True)
        (run / "flows.json").write_text(json.dumps({"schema": "deep-qa/flows@1", "flows": []}))
        (elsewhere / "leases.json").write_text(json.dumps([{"id": "elsewhere-lease", "deleted_at": None}]))
        root = make_project(self, {"package.json": "{}\n"})
        if name == ".deep-qa":
            (root / ".deep-qa").symlink_to(elsewhere, target_is_directory=True)
        else:
            (root / ".deep-qa").mkdir()
            (root / ".deep-qa" / name).symlink_to(elsewhere / name if (elsewhere / name).exists() else elsewhere,
                                                  target_is_directory=True)
        return root, elsewhere

    def snapshot(self, folder):
        return sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))

    def test_the_run_scripts_refuse_a_redirected_state_folder(self):
        commands = {"findings": ("list", "--run", RUN), "report": ("build", "--run", RUN),
                    "flows": ("list", "--run", RUN), "codify": ("plan", "--run", RUN)}
        for name in (".deep-qa", "runs", "approvals", "cache"):
            root, elsewhere = self.linked_project(name)
            before = self.snapshot(elsewhere)
            for script, args in commands.items():
                r = run_main(MODULES[script], "--root", str(root), *args, cwd=root)
                self.assertEqual(r.returncode, 5, (name, script, r.stderr, r.stdout))
                self.assertIn("symlink", r.stderr, (name, script))
            self.assertEqual(self.snapshot(elsewhere), before, name)

    def test_findings_add_writes_nothing_through_a_link(self):
        root, elsewhere = self.linked_project(".deep-qa")
        before = self.snapshot(elsewhere)
        r = run_py(SCRIPTS["findings"], "--root", str(root), "add", "--run", RUN, "--json", "{}", cwd=root)
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertEqual(self.snapshot(elsewhere), before)

    def test_the_doctor_reports_a_redirected_state_folder_and_will_not_save_into_it(self):
        root, elsewhere = self.linked_project(".deep-qa")
        before = self.snapshot(elsewhere)
        r = run_main(MODULES["doctor"], "--root", str(root), cwd=root)
        self.assertEqual(r.returncode, 0, r.stderr)
        checks = json.loads(r.stdout)["checks"]
        self.assertEqual(checks["state"]["status"], "fail")
        self.assertIn("symlink", checks["state"]["detail"])
        self.assertNotIn("elsewhere-lease", json.dumps(checks["leases"]))           # leases.json behind the link is not read
        r = run_py(SCRIPTS["doctor"], "--root", str(root), "--save", cwd=root)
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertIn("symlink", r.stderr)
        self.assertEqual(self.snapshot(elsewhere), before)

    def test_detect_will_not_write_into_a_redirected_state_folder(self):
        root, elsewhere = self.linked_project(".deep-qa")
        before = self.snapshot(elsewhere)
        for flag in ("--write", "--draft"):
            r = run_main(MODULES["detect"], "--root", str(root), flag, cwd=root)
            self.assertEqual(r.returncode, 5, (flag, r.stderr))
            self.assertIn("symlink", r.stderr)
        self.assertEqual(self.snapshot(elsewhere), before)

    def test_a_plain_project_still_works(self):
        root = make_project(self, {"package.json": "{}\n"})
        rid = new_run(root, "quick")
        for script, args in (("findings", ("list", "--run", rid)), ("flows", ("list", "--run", rid)),
                             ("codify", ("plan", "--run", rid))):
            r = run_main(MODULES[script], "--root", str(root), *args, cwd=root)
            self.assertEqual(r.returncode, 0, (script, r.stderr))
        self.assertEqual(run_main(MODULES["doctor"], "--root", str(root), cwd=root).returncode, 0)


if __name__ == "__main__":
    unittest.main()
