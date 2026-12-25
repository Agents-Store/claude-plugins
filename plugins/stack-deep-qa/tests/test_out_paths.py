"""`--out` of the three importers: only inside the run's candidates/ or verify/ folder (security review M5)."""
from __future__ import annotations

import contextlib
import io
import json
import os

from helpers import *  # noqa: F401,F403
import api_results
import pw_results
import static_import

RUN = "20261204-101500-abcd"


class OutPaths(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": "keep: me\n", ".deep-qa/runs/%s/ledger.jsonl" % RUN: "{}\n",
                                        ".deep-qa/runs/%s/env.json" % RUN: "{}\n", ".deep-qa/runs/%s/flows.json" % RUN: "{}\n"})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "candidates").mkdir()
        (self.run_dir / "api/hurl/1").mkdir(parents=True)
        (self.run_dir / "web/project/results").mkdir(parents=True)
        report = self.run_dir / "web/project/results/a.json"
        report.write_text(json.dumps({"suites": [], "errors": []}))
        self.report = report

    def commands(self, out):
        """The three importers' command lines with `--out out`."""
        return {
            "api": (api_results, ["--root", str(self.root), "candidates", "--run", RUN, "--tool", "hurl", "--dir",
                                  str(self.run_dir / "api/hurl/1"), "--out", str(out)]),
            "web": (pw_results, ["--root", str(self.root), "candidates", "--run", RUN, "--flow", "checkout", "--report",
                                 str(self.report), "--out", str(out)]),
            "static": (static_import, ["--root", str(self.root), "candidates", "--run", RUN, "--out", str(out)]),
        }

    def run_main(self, module, argv):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = module.main(argv)
        return code, err.getvalue()

    def refused(self, out, label=None):
        for name, (module, argv) in self.commands(out).items():
            code, err = self.run_main(module, argv)
            self.assertEqual(code, 2, (name, str(out), err))
            self.assertIn("--out", err, name)

    def test_an_out_path_outside_the_run_folders_is_refused(self):
        elsewhere = self.root / "elsewhere.json"
        for out in (elsewhere, self.root / ".deep-qa/scope.yml", self.root / ".deep-qa/runs" / RUN / "report.md",
                    self.run_dir / "findings.jsonl", self.run_dir / "evidence/x.json", self.run_dir / "ledger.jsonl",
                    self.run_dir / "env.json", self.run_dir / "flows.json", self.root / "package.json",
                    self.run_dir / "candidates/../ledger.jsonl", self.run_dir / "candidates/../../scope.yml",
                    self.run_dir / "candidatesx/a.json", self.run_dir / "candidates",
                    self.root / ".deep-qa/runs" / "other-run" / "candidates/a.json"):
            self.refused(out)
        self.assertFalse(elsewhere.exists())
        self.assertEqual((self.root / ".deep-qa/scope.yml").read_text(), "keep: me\n")
        for name in ("ledger.jsonl", "env.json", "flows.json"):
            self.assertEqual((self.run_dir / name).read_text(), "{}\n", name)

    def test_the_two_run_folders_are_accepted(self):
        for folder, name in (("candidates", "a.json"), ("verify", "b.json"), ("verify", "sub/c.json")):
            for label, (module, argv) in self.commands(self.run_dir / folder / name).items():
                code, err = self.run_main(module, argv)
                self.assertNotEqual(code, 2, (label, folder, name, err))
                self.assertTrue((self.run_dir / folder / name).is_file(), (label, folder, name))
                (self.run_dir / folder / name).unlink()

    def test_the_default_out_still_works(self):
        for label, (module, argv) in self.commands("x").items():
            argv = argv[:-2]
            code, err = self.run_main(module, argv)
            self.assertNotEqual(code, 2, (label, err))
        self.assertTrue(list((self.run_dir / "candidates").glob("*.json")))

    def test_an_existing_symlink_is_refused(self):
        target = self.root / "victim.json"
        target.write_text("keep")
        (self.run_dir / "candidates/link.json").symlink_to(target)
        (self.run_dir / "verify").mkdir()
        (self.run_dir / "verify/link.json").symlink_to(self.root / ".deep-qa/scope.yml")
        self.refused(self.run_dir / "candidates/link.json")
        self.refused(self.run_dir / "verify/link.json")
        self.assertEqual(target.read_text(), "keep")
        self.assertEqual((self.root / ".deep-qa/scope.yml").read_text(), "keep: me\n")

    def test_a_symlinked_folder_is_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.run_dir / "verify").symlink_to(outside)
        self.refused(self.run_dir / "verify/a.json")
        (self.run_dir / "candidates/inner").symlink_to(outside)
        self.refused(self.run_dir / "candidates/inner/a.json")
        self.assertEqual(list(outside.iterdir()), [])

    def test_the_state_files_are_never_a_target_inside_the_folders_either(self):
        for name in ("ledger.jsonl", "env.json", "flows.json"):
            self.refused(self.run_dir / "candidates" / name)
            self.refused(self.run_dir / "verify" / name)

    def test_a_relative_out_resolves_against_the_current_folder(self):
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(str(self.run_dir))
        for label, (module, argv) in self.commands("verify/rel.json").items():
            code, err = self.run_main(module, argv)
            self.assertNotEqual(code, 2, (label, err))
            self.assertTrue((self.run_dir / "verify/rel.json").is_file(), label)
            (self.run_dir / "verify/rel.json").unlink()
        self.refused("../scope.yml")
        self.refused("rel.json")


if __name__ == "__main__":
    unittest.main()
