from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
from unittest import mock

from helpers import *  # noqa: F401,F403
import codify

RUN = "20261204-101500-abcd"
GIT_ENV = {"GIT_AUTHOR_NAME": "qa", "GIT_AUTHOR_EMAIL": "qa@example.test",
           "GIT_COMMITTER_NAME": "qa", "GIT_COMMITTER_EMAIL": "qa@example.test",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
SPEC = "import { test } from '../deep-qa-fixture';\ntest('checkout', async ({ page }) => {\n  await page.goto('/');\n});\n"
ASSETS = WEBQA.parent / "assets"


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True,
                          env={**os.environ, **GIT_ENV}).stdout


class Codify(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {"package.json": "{}\n", ".deep-qa/.gitignore": "*\n!.gitignore\n!scope.yml\n",
                                        "playwright.config.ts": "export default defineConfig({ testDir: './tests/e2e' });\n"})
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "init")
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        proj = self.run_dir / "web/project"
        (proj / "specs").mkdir(parents=True)
        (proj / "specs/checkout.spec.ts").write_text(SPEC)
        for name in ("deep-qa-fixture.ts", "policy.ts"):
            (proj / name).write_text((ASSETS / name).read_text())
        flow = {"surface": "web", "role": "guest", "risk": [], "title": "t", "steps": []}
        (self.run_dir / "flows.json").write_text(json.dumps({"schema": "deep-qa/flows@1", "flows": [
            dict(flow, id="checkout", status="passed", result="ok", spec="specs/checkout.spec.ts", **{"class": "observe"}),
            dict(flow, id="refund", status="failed", result="500", spec="specs/refund.spec.ts", **{"class": "mutate"})]}))
        (self.run_dir / "api/flows").mkdir(parents=True)
        (self.run_dir / "api/flows/orders.hurl").write_text("GET {{base_url}}/orders\nHTTP 200\n")
        self.report(1, {"/in/orders.hurl": True})
        self.calls = []
        self.err = ""
        self.out = ""

    def report(self, number, results, raw=None):
        folder = self.run_dir / "api/hurl" / str(number)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "report.json").write_text(raw if raw is not None else json.dumps(
            [{"filename": name, "success": ok} for name, ok in results.items()]))

    def main(self, *args, guard_code=0):
        real = codify.RUNNER

        def spy(argv, **kw):
            self.calls.append(list(argv))
            return (guard_code, "", "") if any(str(a).endswith("qa_guard.py") for a in argv) else real(argv, **kw)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(codify, "RUNNER", spy), mock.patch.dict(os.environ, GIT_ENV), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = codify.main(["--root", str(self.root), *args])
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def branch_exists(self):
        return bool(git(self.root, "branch", "--list", "deep-qa/" + RUN).strip())

    def committed(self):
        return sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split())

    def test_write_needs_yes(self):
        self.assertEqual(self.main("write", "--run", RUN), 3)
        self.assertFalse(self.branch_exists())
        self.assertFalse((self.root / ".deep-qa/codify").exists())
        self.assertIn("deep-qa/" + RUN, self.err)
        self.assertIn("tests/hurl/deep-qa/orders.hurl", self.err)
        self.assertFalse(any(c[:2] == ["git", "worktree"] for c in self.calls))
        self.assertEqual(set(codify.plan(self.root, RUN)["dev_dependencies"]), {"@playwright/test", "@axe-core/playwright"})

    def test_an_abbreviated_yes_is_a_usage_error(self):        # the hook reads only the whole `--yes`
        for flag in ("--y", "--ye"):
            self.assertEqual(self.main("write", "--run", RUN, flag), 2, flag)
        self.assertFalse(self.branch_exists())
        self.assertFalse((self.root / ".deep-qa/codify").exists())

    def test_an_abbreviated_root_is_a_usage_error(self):       # `--ro . write --yes` would hide the consent from the hook
        parser = codify.build_parser()
        self.assertEqual(parser.parse_args(["--root", ".", "write", "--run", RUN, "--yes"]).yes, True)
        for flag in ("--r", "--ro", "--roo"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                parser.parse_args([flag, ".", "write", "--run", RUN, "--yes"])
            self.assertEqual(raised.exception.code, 2, flag)

    def helper_spec(self):
        proj = self.run_dir / "web/project/specs"
        (proj / "helpers").mkdir()
        (proj / "checkout.spec.ts").write_text(
            "import { test } from '../deep-qa-fixture';\nimport { login } from './helpers/login';\n"
            "import type { Page } from '@playwright/test';\ntest('checkout', async ({ page }) => { await login(page); });\n")
        (proj / "helpers/login.ts").write_text(
            "import { expect } from '../../deep-qa-fixture';\nimport { email } from './data.js';\nimport { more } from './nested';\n"
            "export const login = async (page: any) => { await page.goto('/login'); expect(email).toBeTruthy(); };\n")
        (proj / "helpers/data.ts").write_text("export const email = process.env.QA_BUYER_EMAIL!;\n")
        (proj / "helpers/nested").mkdir()
        (proj / "helpers/nested/index.ts").write_text("export const more = 1;\n")
        (proj / "helpers/unused.ts").write_text("export const unused = 1;\n")

    def test_a_codified_spec_takes_the_helpers_it_imports_with_it(self):            # final review I2
        self.helper_spec()
        plan = codify.plan(self.root, RUN)
        dst = sorted(f["dst"] for f in plan["files"] if "/specs/" in f["dst"])
        self.assertEqual(dst, ["tests/e2e/deep-qa/specs/checkout.spec.ts", "tests/e2e/deep-qa/specs/helpers/data.ts",
                               "tests/e2e/deep-qa/specs/helpers/login.ts", "tests/e2e/deep-qa/specs/helpers/nested/index.ts"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(self.committed(), sorted([
            "tests/e2e/deep-qa/deep-qa-fixture.ts", "tests/e2e/deep-qa/policy.ts", "tests/e2e/deep-qa/specs/checkout.spec.ts",
            "tests/e2e/deep-qa/specs/helpers/data.ts", "tests/e2e/deep-qa/specs/helpers/login.ts",
            "tests/e2e/deep-qa/specs/helpers/nested/index.ts", "tests/hurl/deep-qa/orders.hurl"]))
        generated = [c for c in self.calls if "test.generated" in c]
        self.assertEqual(len(generated), 2)                       # the spec and the Hurl file; a helper is no test

    def test_a_helper_with_a_secret_or_outside_specs_is_not_codified_silently(self):      # final review I2
        self.helper_spec()
        (self.run_dir / "web/project/specs/helpers/data.ts").write_text("export const email = 'a'; const h = { Authorization: 'Bearer example-not-a-token' };\n")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("helpers/data.ts", self.err)
        self.assertNotIn("example-not-a-token", self.err + self.out)
        self.assertFalse(self.branch_exists())
        (self.run_dir / "web/project/specs/helpers/data.ts").write_text("export const email = 'a';\n")
        outside = self.run_dir / "web/project/elsewhere.ts"
        outside.write_text("export const x = 1;\n")
        (self.run_dir / "web/project/specs/helpers/login.ts").write_text(
            "import { x } from '../../elsewhere';\nimport { l } from '../../../../../../../etc/x';\nexport const login = x;\n")
        files = [f["src"] for f in codify.plan(self.root, RUN)["files"]]
        self.assertFalse(any("elsewhere" in f or "etc" in f for f in files))
        link = self.run_dir / "web/project/specs/helpers/data.ts"
        link.unlink()
        link.symlink_to(self.root / "package.json")
        (self.run_dir / "web/project/specs/helpers/login.ts").write_text("import { email } from './data';\nexport const e = email;\n")
        self.assertFalse(any(f["src"].endswith("helpers/data.ts") for f in codify.plan(self.root, RUN)["files"]))

    def test_codify_uses_a_worktree_and_branch_and_never_pushes(self):
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0)
        self.assertEqual(git(self.root, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")
        self.assertEqual(git(self.root, "diff", "--stat"), "")
        files = git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split()
        self.assertEqual(sorted(files), ["tests/e2e/deep-qa/deep-qa-fixture.ts", "tests/e2e/deep-qa/policy.ts",
                                         "tests/e2e/deep-qa/specs/checkout.spec.ts", "tests/hurl/deep-qa/orders.hurl"])
        self.assertTrue((self.root / ".deep-qa/codify" / RUN).is_dir())
        for banned in ("push", "fetch", "remote", "reset", "checkout", "--force"):
            self.assertFalse(any(banned in c for c in self.calls), banned)
        self.assertTrue(any("test.generated" in c for c in self.calls))
        result = json.loads(self.out)
        self.assertEqual(result["branch"], "deep-qa/" + RUN)
        self.assertEqual(len(result["commands"]), 2)
        self.assertIn("log -1 --stat", result["commands"][0])
        self.assertIn("worktree remove", result["commands"][1])

    def test_the_ledger_gets_one_entry_per_test_file_with_its_path(self):
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0)
        notes = [c for c in self.calls if "test.generated" in c]
        entries = sorted((c[c.index("--surface") + 1], json.loads(c[c.index("--detail") + 1])) for c in notes)
        self.assertEqual(entries, [("api", {"path": "tests/hurl/deep-qa/orders.hurl", "branch": "deep-qa/" + RUN}),
                                   ("web", {"path": "tests/e2e/deep-qa/specs/checkout.spec.ts",
                                            "branch": "deep-qa/" + RUN})])      # not the fixture, not the policy
        for c in notes:
            self.assertNotIn("--count", c)

    def test_the_shipped_assets_hold_no_secret_shaped_text(self):
        import masking
        for name in ("deep-qa-fixture.ts", "policy.ts"):
            text = (ASSETS / name).read_text()
            self.assertEqual(masking.mask_text_keep_refs(text), text, name)

    def test_a_failed_ledger_note_is_exit_1_and_leaves_the_branch(self):
        self.assertEqual(self.main("write", "--run", RUN, "--yes", guard_code=1), 1)
        self.assertTrue(self.branch_exists())
        self.assertEqual(json.loads(self.out)["branch"], "deep-qa/" + RUN)
        self.assertIn("deep-qa/" + RUN, self.err)

    def test_a_failing_commit_hook_leaves_the_worktree_and_branch(self):
        hook = self.root / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\necho blocked by a hook >&2\nexit 1\n")
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 1)
        self.assertTrue(self.branch_exists())
        self.assertTrue((self.root / ".deep-qa/codify" / RUN).is_dir())
        self.assertFalse(any("test.generated" in c for c in self.calls))
        self.assertIn("blocked by a hook", self.err)

    def test_existing_files_are_never_overwritten(self):
        (self.root / "tests/hurl/deep-qa").mkdir(parents=True)
        (self.root / "tests/hurl/deep-qa/orders.hurl").write_text("GET {{base_url}}/\nHTTP 200\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "hurl")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse(self.branch_exists())
        self.assertFalse((self.root / ".deep-qa/codify" / RUN).exists())

    def test_a_tracked_file_in_the_way_of_a_folder_is_refused(self):
        (self.root / "tests").write_text("not a folder\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "tests is a file")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse(self.branch_exists())

    def test_an_existing_branch_or_folder_is_refused(self):
        git(self.root, "branch", "deep-qa/" + RUN)
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse((self.root / ".deep-qa/codify" / RUN).exists())
        git(self.root, "branch", "-q", "-D", "deep-qa/" + RUN)
        (self.root / ".deep-qa/codify" / RUN).mkdir(parents=True)
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse(self.branch_exists())

    def test_a_project_without_a_commit_is_refused(self):
        other = make_project(self, {"package.json": "{}\n"})
        git(other, "init", "-q", "-b", "main")
        run_dir = other / ".deep-qa/runs" / RUN
        (run_dir / "api/flows").mkdir(parents=True)
        (run_dir / "api/flows/orders.hurl").write_text("GET {{base_url}}/orders\nHTTP 200\n")
        (run_dir / "api/hurl/1").mkdir(parents=True)
        (run_dir / "api/hurl/1/report.json").write_text(json.dumps([{"filename": "/in/orders.hurl", "success": True}]))
        with mock.patch.dict(os.environ, GIT_ENV), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(codify.main(["--root", str(other), "write", "--run", RUN, "--yes"]), 4)

    def test_a_file_with_a_secret_is_refused(self):
        spec = self.run_dir / "web/project/specs/checkout.spec.ts"
        spec.write_text(SPEC + "await page.setExtraHTTPHeaders({ Authorization: 'Bearer example-not-a-token' });\n")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse(self.branch_exists())
        self.assertIn("specs/checkout.spec.ts", self.err)
        self.assertNotIn("example-not-a-token", self.err + self.out)

    def test_codify_cli_runs_inside_secrets_scrub_active(self):                      # plan 4 task 1 (A4)
        import secrets_scrub
        seen = []

        def fake(args):
            secrets_scrub.require_project()                  # NoProject (a ValueError, so exit 5) outside an `active` block
            seen.append(True)
            return 0
        with mock.patch.object(codify, "cmd_plan", fake):
            self.assertEqual(self.main("plan", "--run", RUN), 0)
        self.assertEqual(seen, [True])

    def test_codify_refuses_a_non_standard_run_folder_with_a_message(self):          # plan 4 task 1 (A4): no NoProject traceback
        import shutil
        loose = self.root / "elsewhere" / "run"
        shutil.copytree(str(self.run_dir), str(loose))
        with mock.patch.object(codify.app_model, "need_run", lambda root, value: loose):
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("not <project>/.deep-qa/runs/<run id>", self.err)
        self.assertNotIn("Traceback", self.err)
        self.assertFalse(self.branch_exists())
        self.assertFalse((self.root / ".deep-qa/codify").exists())
        with self.assertRaises(codify.Exit) as raised:                                  # and straight from the reader
            codify._read_sources(loose, [{"src": "web/project/specs/checkout.spec.ts", "dst": "e2e/deep-qa/x.spec.ts"}])
        self.assertEqual(raised.exception.code, 4)

    def test_a_policy_with_a_secret_is_refused(self):
        policy = self.run_dir / "web/project/policy.ts"
        policy.write_text(policy.read_text() + "const headers = { Authorization: 'Bearer example-not-a-token' };\n")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("policy.ts", self.err)
        self.assertFalse(self.branch_exists())

    def test_a_hurl_flow_with_a_reference_is_codified_and_a_literal_next_to_one_is_not(self):
        flow = self.run_dir / "api/flows/orders.hurl"
        flow.write_text("GET {{base_url}}/orders\nAuthorization: Bearer {{token}}\nHTTP 200\n")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0)
        self.assertIn("tests/hurl/deep-qa/orders.hurl", self.committed())
        git(self.root, "worktree", "remove", "--force", str(self.root / ".deep-qa/codify" / RUN))
        git(self.root, "branch", "-q", "-D", "deep-qa/" + RUN)
        flow.write_text("GET {{base_url}}/orders\nAuthorization: Bearer {{token}}-literal-part\nHTTP 200\n")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse(self.branch_exists())
        self.assertNotIn("literal-part", self.err)

    def set_spec(self, spec):
        document = json.loads((self.run_dir / "flows.json").read_text())
        document["flows"][0]["spec"] = spec
        (self.run_dir / "flows.json").write_text(json.dumps(document))

    def assert_refused_before_git(self):
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse(self.branch_exists())
        self.assertFalse((self.root / ".deep-qa/codify").exists())
        self.assertFalse(any(c[:2] == ["git", "worktree"] for c in self.calls))
        self.assertFalse((self.root / ".deep-qa/leak.ts").exists())

    def test_a_spec_that_climbs_out_of_the_run_is_refused(self):
        (self.run_dir / "web/x.ts").write_text(SPEC)
        (self.root / "leak.ts").write_text(SPEC)
        for spec in ("specs/../../x.ts", "specs/../../../../../leak.ts", "specs/./checkout.spec.ts",
                     "specs//checkout.spec.ts", "specs\\..\\x.ts", "specs/a:b.ts"):
            self.set_spec(spec)
            self.assert_refused_before_git()
            self.assertEqual(self.main("plan", "--run", RUN), 4, spec)

    def test_an_absolute_spec_is_refused(self):
        outside = self.root / "outside.ts"
        outside.write_text(SPEC)
        self.set_spec(str(outside))
        self.assert_refused_before_git()
        self.set_spec("/specs/checkout.spec.ts")
        self.assert_refused_before_git()

    def test_a_hurl_file_name_with_dots_that_climb_is_refused(self):
        for name in ("a..b.hurl", "..hurl"):
            path = self.run_dir / "api/flows" / name
            path.write_text("GET {{base_url}}/\nHTTP 200\n")
            self.assert_refused_before_git()
            path.unlink()

    def test_a_linked_spec_is_refused(self):
        spec = self.run_dir / "web/project/specs/checkout.spec.ts"
        elsewhere = self.root / "elsewhere.ts"
        elsewhere.write_text(SPEC)
        spec.unlink()
        spec.symlink_to(elsewhere)
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse(self.branch_exists())

    def test_a_missing_spec_or_an_oversized_one_is_refused(self):
        spec = self.run_dir / "web/project/specs/checkout.spec.ts"
        spec.write_text(SPEC + "// " + "x" * codify.MAX_FILE_BYTES + "\n")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        spec.unlink()
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse(self.branch_exists())

    def test_the_fixture_must_hold_the_requirement_exactly_once(self):
        fixture = self.run_dir / "web/project/deep-qa-fixture.ts"
        fixture.write_text(fixture.read_text() + "\nexport const REQUIRE_POLICY = true;\n")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse(self.branch_exists())

    def test_only_passed_flows_are_listed(self):
        files = [f["dst"] for f in codify.plan(self.root, RUN)["files"]]
        self.assertNotIn("tests/e2e/deep-qa/specs/refund.spec.ts", files)
        self.assertIn("tests/e2e/deep-qa/specs/checkout.spec.ts", files)

    def test_the_newest_hurl_report_decides(self):
        self.report(2, {"/in/orders.hurl": False})
        plan = codify.plan(self.root, RUN)
        self.assertNotIn("tests/hurl/deep-qa/orders.hurl", [f["dst"] for f in plan["files"]])
        self.report(3, {"/in/orders.hurl": True})
        self.assertIn("tests/hurl/deep-qa/orders.hurl", [f["dst"] for f in codify.plan(self.root, RUN)["files"]])

    def test_numbers_are_compared_as_numbers_and_a_flow_no_report_names_is_not_codified(self):
        self.report(9, {"/in/orders.hurl": False})
        self.report(10, {"/in/other.hurl": True})
        plan = codify.plan(self.root, RUN)
        self.assertNotIn("tests/hurl/deep-qa/orders.hurl", [f["dst"] for f in plan["files"]])
        (self.run_dir / "api/flows/lonely.hurl").write_text("GET {{base_url}}/\nHTTP 200\n")
        self.assertNotIn("tests/hurl/deep-qa/lonely.hurl", [f["dst"] for f in codify.plan(self.root, RUN)["files"]])

    def test_an_unreadable_newest_report_is_skipped_and_an_older_pass_does_not_decide(self):
        self.report(2, None, raw="{ not json")
        plan = codify.plan(self.root, RUN)
        self.assertNotIn("tests/hurl/deep-qa/orders.hurl", [f["dst"] for f in plan["files"]])
        self.assertGreaterEqual(plan["skipped"], 1)

    def test_a_linked_report_folder_or_report_is_not_read(self):
        outside = self.root / "outside.json"
        outside.write_text(json.dumps([{"filename": "/in/orders.hurl", "success": True}]))
        (self.run_dir / "api/hurl/1/report.json").unlink()
        (self.run_dir / "api/hurl/1/report.json").symlink_to(outside)
        plan = codify.plan(self.root, RUN)
        self.assertNotIn("tests/hurl/deep-qa/orders.hurl", [f["dst"] for f in plan["files"]])
        self.assertGreaterEqual(plan["skipped"], 1)

    def test_a_folder_that_is_not_a_number_is_counted_and_ignored(self):
        (self.run_dir / "api/hurl/latest").mkdir()
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["skipped"], 1)
        self.assertIn("tests/hurl/deep-qa/orders.hurl", [f["dst"] for f in plan["files"]])

    def test_nothing_to_codify_is_refused(self):
        self.report(1, {"/in/orders.hurl": False})
        (self.run_dir / "flows.json").unlink()
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertEqual(self.main("plan", "--run", RUN), 0)
        self.assertEqual(json.loads(self.out)["files"], [])
        self.assertEqual(json.loads(self.out)["dev_dependencies"], {})

    def test_an_unknown_run_is_a_usage_error(self):
        self.assertEqual(self.main("plan", "--run", "20261204-101500-ffff"), 2)
        self.assertEqual(self.main("plan", "--run", "../x"), 2)

    def test_test_dir_is_read_from_playwright_config(self):
        self.assertEqual(codify.test_dir(self.root), "tests/e2e")
        (self.root / "playwright.config.ts").unlink()
        self.assertEqual(codify.test_dir(self.root), "e2e")
        (self.root / "playwright.config.mjs").write_text('export default { testDir: "../outside" };\n')
        self.assertEqual(codify.test_dir(self.root), "e2e")                 # never outside the project
        for odd in ("/abs/tests", "a/../b", "a//b", ".", "./", ".git/x", "a\\\\b", "c:/x"):
            (self.root / "playwright.config.mjs").write_text('export default { testDir: "%s" };\n' % odd)
            self.assertEqual(codify.test_dir(self.root), "e2e", odd)
        (self.root / "playwright.config.mjs").write_text("export default { testDir: 'specs/ui/' };\n")
        self.assertEqual(codify.test_dir(self.root), "specs/ui")

    def test_fixture_copy_does_not_require_a_policy(self):
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0)
        text = git(self.root, "show", "deep-qa/%s:tests/e2e/deep-qa/deep-qa-fixture.ts" % RUN)
        self.assertIn("export const REQUIRE_POLICY = false", text)
        self.assertNotIn("export const REQUIRE_POLICY = true", text)
        self.assertIn("export const REQUIRE_POLICY = true", (self.run_dir / "web/project/deep-qa-fixture.ts").read_text())

    def test_package_json_is_not_touched(self):
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0)
        self.assertEqual(git(self.root, "show", "deep-qa/%s:package.json" % RUN), "{}\n")
        self.assertNotIn("package.json", self.committed())


if __name__ == "__main__":
    unittest.main()
