from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import hashlib
import shutil
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import codify
import common
import ledger
import maestro_cmd
import pw_project
from scope import draft_text

RUN = "20261204-101500-abcd"
GIT_ENV = {"GIT_AUTHOR_NAME": "qa", "GIT_AUTHOR_EMAIL": "qa@example.test",
           "GIT_COMMITTER_NAME": "qa", "GIT_COMMITTER_EMAIL": "qa@example.test",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
SPEC = "import { test } from '../deep-qa-fixture';\ntest('checkout', async ({ page }) => {\n  await page.goto('/');\n});\n"
ASSETS = WEBQA.parent / "assets"


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True,
                          env={**os.environ, **GIT_ENV}).stdout


def pw_report(*statuses, errors=(), stats=True):
    """A Playwright JSON report of one spec: one test per status in `statuses` (each the status of its one result), as `pw_project.py test` leaves it in `results/<flow>-<n>.json`."""
    tests = [{"title": "t%d" % i, "ok": status == "passed", "tests": [{"status": "expected" if status == "passed" else "unexpected", "results": [{"status": status, "errors": []}]}]}
             for i, status in enumerate(statuses)]
    document = {"config": {}, "suites": [{"title": "checkout.spec.ts", "file": "checkout.spec.ts", "specs": tests}], "errors": list(errors)}
    if stats:
        document["stats"] = {"expected": statuses.count("passed"), "unexpected": len(statuses) - statuses.count("passed")}
    return json.dumps(document)


def spec_note(root, run_dir, run_id=RUN, spec="specs/checkout.spec.ts", change=None, omit=()):
    """The ledger note that `pw_project.py test` writes before it runs a spec (lane fw-web): `{"spec_files": {<path below web/project>: <SHA-256>}}` for the spec and every helper of its pre-run scan
    (the spec, and every source file of `specs/` that is not another flow's spec), written through the plugin's ledger-note helper on the web surface. `change` maps a path to the digest to write instead,
    `omit` names the paths the note leaves out."""
    project = Path(run_dir) / "web/project"
    names = [spec] + sorted(p.relative_to(project).as_posix() for p in (project / "specs").rglob("*")
                            if p.is_file() and p.suffix in pw_project.SOURCE_SUFFIXES and ".spec." not in p.name)
    digests = {name: hashlib.sha256((project / name).read_bytes()).hexdigest() for name in names if (project / name).is_file()}
    digests.update(change or {})
    for name in omit:
        digests.pop(name, None)
    with mock.patch.object(common, "subprocess", LedgerAppendInProcess()):
        common.note(root, run_id, {"spec_files": digests}, surface="web")
    return digests


LEASE = "lease-1"


def git_commands(calls):
    """The git commands among the recorded calls, each as its argument list without the `-c name=value` options in front of the subcommand."""
    out = []
    for argv in calls:
        if argv[:1] != ["git"]:
            continue
        rest = list(argv[1:])
        while rest[:1] == ["-c"]:
            rest = rest[2:]
        out.append(rest)
    return out


def companion(dst):
    """Whether a destination is one of the two files the branch carries for running its tests (the Playwright config, deep-qa/RUNNING.md), not a copied or generated test."""
    return dst == "deep-qa/RUNNING.md" or dst.endswith("/playwright.deep-qa.config.ts")


def copied(plan):
    """The `files` of a plan without the two companion files: the copied and generated tests alone."""
    return [f for f in plan["files"] if not companion(f["dst"])]


def without_companions(names):
    return [n for n in names if not companion(n)]


def tree_state(folder):
    """Every entry below `folder` with its kind, its SHA-256 (a link: its target) and its modification time: what a read-only use must leave as it found it."""
    state = {}
    for base, dirs, names in os.walk(str(folder)):
        for name in sorted(dirs + names):
            path = os.path.join(base, name)
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                digest = os.readlink(path)
            elif stat.S_ISREG(info.st_mode):
                digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            else:
                digest = None
            state[os.path.relpath(path, str(folder))] = (stat.S_IFMT(info.st_mode), digest, info.st_mtime_ns)
    return state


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
        self.web_result("checkout", 1)
        spec_note(self.root, self.run_dir)                                              # what `pw_project.py test` wrote before the spec ran
        (self.run_dir / "api/flows").mkdir(parents=True)
        (self.run_dir / "api/flows/orders.hurl").write_text("GET {{base_url}}/orders\nHTTP 200\n")
        self.ran(1, "orders.hurl", "GET {{base_url}}/orders\nHTTP 200\n", True)       # the checked bytes that ran, and the report that passed them
        self.hurl_copy = self.run_dir / "api/hurl/1/in/orders.hurl"
        self.calls = []
        self.err = ""
        self.out = ""

    def web_result(self, flow, number, *statuses, raw=None):
        """`web/project/results/<flow>-<n>.json`, the report of one `pw_project.py test` attempt: by default one passed test."""
        folder = self.run_dir / "web/project/results"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ("%s-%d.json" % (flow, number))).write_text(raw if raw is not None else pw_report(*(statuses or ("passed",))))

    def report(self, number, results, raw=None):
        folder = self.run_dir / "api/hurl" / str(number)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "report.json").write_text(raw if raw is not None else json.dumps(
            [{"filename": name, "success": ok} for name, ok in results.items()]))

    def ran(self, number, name, text, ok, raw=None, folder="hurl"):
        """What `api_cmd.py hurl --file` leaves: the checked bytes in `api/<folder>/<n>/in/<name>` and a report that names `/in/<name>` (`ok` None: no report)."""
        base = self.run_dir / "api" / folder / str(number)
        (base / "in").mkdir(parents=True, exist_ok=True)
        (base / "in" / name).write_text(text)
        if raw is not None:
            (base / "report.json").write_text(raw)
        elif ok is not None:
            (base / "report.json").write_text(json.dumps([{"filename": "/in/" + name, "success": ok}]))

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
        """The copied tests on the branch, without the two files it carries for running them (`CodifyCompanions` reads those)."""
        return without_companions(sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split()))

    def test_write_needs_yes(self):
        self.assertEqual(self.main("write", "--run", RUN), 3)
        self.assertFalse(self.branch_exists())
        self.assertFalse((self.root / ".deep-qa/codify").exists())
        self.assertIn("deep-qa/" + RUN, self.err)
        self.assertIn("tests/hurl/deep-qa/orders.hurl", self.err)
        self.assertFalse(any(c[:1] == ["worktree"] for c in git_commands(self.calls)))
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
        spec_note(self.root, self.run_dir)                          # the run of the edited spec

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
        (self.run_dir / "web/project/specs/helpers/data.ts").write_text("export const email = 'a'; const h = { Authorization: 'Bearer %s' };\n" % DEMO_JWT)
        plan = codify.plan(self.root, RUN)
        self.assertEqual(sorted(r["file"] for r in plan["refused"]), ["tests/e2e/deep-qa/specs/checkout.spec.ts", "tests/e2e/deep-qa/specs/helpers/data.ts"])     # the helper, and the spec that imports it
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)                       # the rest is written: no helper with a secret ever is
        self.assertNotIn(DEMO_JWT, self.err + self.out)
        self.assertEqual(self.committed(), ["tests/hurl/deep-qa/orders.hurl"])
        git(self.root, "worktree", "remove", "--force", str(self.root / ".deep-qa/codify" / RUN))
        git(self.root, "branch", "-q", "-D", "deep-qa/" + RUN)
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
        self.assertEqual(without_companions(sorted(files)), ["tests/e2e/deep-qa/deep-qa-fixture.ts", "tests/e2e/deep-qa/policy.ts",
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

    def test_a_failing_commit_leaves_the_worktree_and_branch(self):
        real = codify.RUNNER

        def failing(argv, **kw):
            if "commit" in argv:
                return 1, "", "fatal: cannot commit in this test"
            return real(argv, **kw)
        with mock.patch.object(codify, "RUNNER", failing):
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 1)
        self.assertTrue(self.branch_exists())
        self.assertTrue((self.root / ".deep-qa/codify" / RUN).is_dir())
        self.assertFalse(any("test.generated" in c for c in self.calls))
        self.assertIn("cannot commit in this test", self.err)

    def test_the_hooks_of_the_repository_never_run_in_codifys_git_calls(self):                       # sec-orchestration-M1
        marker = self.root / "hook-ran"
        script = "#!/bin/sh\necho ran >> %s\nexit 1\n" % marker
        armed = self.root / ".armed-hooks"                          # what a husky-style prepare script arms: a hooks folder named by the repository's own configuration
        armed.mkdir()
        for folder in (self.root / ".git/hooks", armed):
            for name in ("pre-commit", "commit-msg", "post-checkout", "reference-transaction"):
                hook = folder / name
                hook.write_text(script)
                hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
        git(self.root, "config", "core.hooksPath", str(armed))
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertFalse(marker.exists())
        self.assertTrue(self.branch_exists())

    def test_every_git_call_runs_with_the_hooks_off_and_the_commit_skips_verification(self):           # sec-orchestration-M1
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        git_calls = [c for c in self.calls if c[:1] == ["git"]]
        self.assertTrue(git_calls)
        for argv in git_calls:
            self.assertEqual(argv[1:3], ["-c", "core.hooksPath=/dev/null"], argv)
        names = [c[0] for c in git_commands(self.calls)]
        self.assertIn("worktree", names)
        (commit,) = [c for c in git_commands(self.calls) if c[0] == "commit"]
        self.assertIn("--no-verify", commit)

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
        (run_dir / "api/hurl/1/in").mkdir(parents=True)
        (run_dir / "api/hurl/1/in/orders.hurl").write_text("GET {{base_url}}/orders\nHTTP 200\n")
        (run_dir / "api/hurl/1/report.json").write_text(json.dumps([{"filename": "/in/orders.hurl", "success": True}]))
        with mock.patch.dict(os.environ, GIT_ENV), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(codify.main(["--root", str(other), "write", "--run", RUN, "--yes"]), 4)

    def test_a_file_with_a_secret_is_refused(self):
        spec = self.run_dir / "web/project/specs/checkout.spec.ts"
        spec.write_text(SPEC + "await page.setExtraHTTPHeaders({ Authorization: 'Bearer %s' });\n" % DEMO_JWT)
        spec_note(self.root, self.run_dir)
        self.assertEqual([r["file"] for r in codify.plan(self.root, RUN)["refused"]], ["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)                       # the spec is left out, the Hurl file still goes
        self.assertEqual(self.committed(), ["tests/hurl/deep-qa/orders.hurl"])
        self.assertNotIn(DEMO_JWT, self.err + self.out)
        git(self.root, "worktree", "remove", "--force", str(self.root / ".deep-qa/codify" / RUN))
        git(self.root, "branch", "-q", "-D", "deep-qa/" + RUN)
        self.hurl_copy.write_text("GET {{base_url}}/o\nAuthorization: Bearer %s\nHTTP 200\n" % DEMO_MIXED)
        spec.write_text(SPEC + "const t = { token: '%s' };\n" % DEMO_ISSUED)
        spec_note(self.root, self.run_dir)
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)                                 # nothing is left: the message names the files and no value
        self.assertFalse(self.branch_exists())
        self.assertIn("specs/checkout.spec.ts", self.err)
        for value in (DEMO_MIXED, DEMO_ISSUED, DEMO_JWT):
            self.assertNotIn(value, self.err + self.out)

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
        policy.write_text(policy.read_text() + "const headers = { Authorization: 'Bearer %s' };\n" % DEMO_JWT)
        plan = codify.plan(self.root, RUN)
        self.assertEqual(sorted(r["file"] for r in plan["refused"]), ["tests/e2e/deep-qa/policy.ts", "tests/e2e/deep-qa/specs/checkout.spec.ts"])     # no spec runs without its policy
        self.assertEqual([f["dst"] for f in copied(plan)], ["tests/hurl/deep-qa/orders.hurl"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertNotIn(DEMO_JWT, self.err + self.out)
        self.assertEqual(without_companions(self.committed()), ["tests/hurl/deep-qa/orders.hurl"])

    def test_a_hurl_flow_with_a_reference_is_codified_and_a_literal_next_to_one_is_not(self):
        flow = self.hurl_copy
        flow.write_text("GET {{base_url}}/orders\nAuthorization: Bearer {{token}}\nHTTP 200\n")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0)
        self.assertIn("tests/hurl/deep-qa/orders.hurl", self.committed())
        git(self.root, "worktree", "remove", "--force", str(self.root / ".deep-qa/codify" / RUN))
        git(self.root, "branch", "-q", "-D", "deep-qa/" + RUN)
        flow.write_text("GET {{base_url}}/orders\nAuthorization: Bearer {{token}}%s\nHTTP 200\n" % DEMO_MIXED)
        self.assertEqual([r["file"] for r in codify.plan(self.root, RUN)["refused"]], ["tests/hurl/deep-qa/orders.hurl"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)                       # that file stays out, the spec goes
        self.assertNotIn("tests/hurl/deep-qa/orders.hurl", self.committed())
        self.assertNotIn(DEMO_MIXED, self.err + self.out)

    def set_spec(self, spec):
        document = json.loads((self.run_dir / "flows.json").read_text())
        document["flows"][0]["spec"] = spec
        (self.run_dir / "flows.json").write_text(json.dumps(document))

    def assert_refused_before_git(self):
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse(self.branch_exists())
        self.assertFalse((self.root / ".deep-qa/codify").exists())
        self.assertFalse(any(c[:1] == ["worktree"] for c in git_commands(self.calls)))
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
        with mock.patch.object(codify, "_differs_from_asset", return_value=None):          # the comparison with the asset (rr-codify C3) refuses an edited fixture first: this is the check behind it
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
        self.ran(3, "orders.hurl", "GET {{base_url}}/orders\nHTTP 200\n", True)
        self.assertIn("tests/hurl/deep-qa/orders.hurl", [f["dst"] for f in codify.plan(self.root, RUN)["files"]])

    def test_numbers_are_compared_as_numbers_and_a_flow_no_report_names_is_not_codified(self):
        self.report(9, {"/in/orders.hurl": False})
        self.report(10, {"/in/other.hurl": True})
        plan = codify.plan(self.root, RUN)
        self.assertNotIn("tests/hurl/deep-qa/orders.hurl", [f["dst"] for f in plan["files"]])
        (self.run_dir / "api/flows/lonely.hurl").write_text("GET {{base_url}}/\nHTTP 200\n")
        self.assertNotIn("tests/hurl/deep-qa/lonely.hurl", [f["dst"] for f in codify.plan(self.root, RUN)["files"]])

    def test_an_unreadable_newest_report_blocks_the_names_its_folder_holds_and_no_others(self):      # C4: it used to stop the search for every name
        self.ran(2, "orders.hurl", "GET {{base_url}}/orders\nHTTP 200\n", None, raw="{ not json")
        plan = codify.plan(self.root, RUN)
        self.assertNotIn("tests/hurl/deep-qa/orders.hurl", [f["dst"] for f in plan["files"]])      # it might have failed there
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

    # ---- C3: what ran is what is codified, wherever the project keeps the file

    def hurl_dsts(self):
        return {f["dst"]: f["src"] for f in codify.plan(self.root, RUN)["files"] if f["dst"].startswith("tests/hurl/")}

    def test_a_hurl_file_kept_anywhere_in_the_project_is_codified_from_the_copy_that_ran(self):
        (self.run_dir / "api/flows/orders.hurl").unlink()
        self.hurl_copy.unlink()
        (self.run_dir / "api/hurl/1/report.json").unlink()
        self.ran(1, "checkout.hurl", "GET {{base_url}}/checkout\nHTTP 200\n", True)
        self.assertEqual(self.hurl_dsts(), {"tests/hurl/deep-qa/checkout.hurl": "api/hurl/1/in/checkout.hurl"})
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertIn("tests/hurl/deep-qa/checkout.hurl", self.committed())
        self.assertEqual(git(self.root, "show", "deep-qa/%s:tests/hurl/deep-qa/checkout.hurl" % RUN), "GET {{base_url}}/checkout\nHTTP 200\n")
        paths = [json.loads(c[c.index("--detail") + 1])["path"] for c in self.calls if "test.generated" in c]
        self.assertIn("tests/hurl/deep-qa/checkout.hurl", paths)

    def test_the_bytes_written_are_the_bytes_that_ran_not_the_file_the_project_holds_now(self):
        (self.run_dir / "api/flows/orders.hurl").write_text("GET {{base_url}}/edited\nHTTP 200\n")
        self.ran(1, "orders.hurl", "GET {{base_url}}/orders\nHTTP 200\n", True)
        self.assertEqual(self.hurl_dsts(), {"tests/hurl/deep-qa/orders.hurl": "api/hurl/1/in/orders.hurl"})      # one file, decided by the report folder
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(git(self.root, "show", "deep-qa/%s:tests/hurl/deep-qa/orders.hurl" % RUN), "GET {{base_url}}/orders\nHTTP 200\n")

    def test_a_report_that_passed_a_file_with_no_usable_copy_refuses_it_and_never_takes_api_flows_instead(self):     # orchestration-M3 and the deferred C1-C7: the file of api/flows/ may not be the file that ran
        copy = self.hurl_copy
        outside = self.root / "outside.hurl"
        outside.write_text("GET {{base_url}}/elsewhere\nHTTP 200\n")
        for label, damage in (("missing", lambda: copy.unlink()),
                              ("a link", lambda: (copy.unlink(), copy.symlink_to(outside))),
                              ("too big", lambda: (copy.unlink(), copy.write_text("GET {{base_url}}/orders\nHTTP 200\n# " + "x" * codify.MAX_FILE_BYTES + "\n")))):
            damage()
            plan = codify.plan(self.root, RUN)
            self.assertEqual(self.hurl_dsts(), {}, label)                           # api/flows/orders.hurl is a good file, and it is not used
            (row,) = [r for r in plan["refused"] if r.get("file") == "tests/hurl/deep-qa/orders.hurl"]
            self.assertIn("api/hurl/1/in/orders.hurl", row["reason"], label)
            self.assertIn("api/flows", row["reason"], label)
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)       # the spec still goes, the Hurl file does not
            self.assertNotIn("tests/hurl/deep-qa/orders.hurl", self.committed(), label)
            git(self.root, "worktree", "remove", "--force", str(self.root / ".deep-qa/codify" / RUN))
            git(self.root, "branch", "-q", "-D", "deep-qa/" + RUN)
            copy.unlink(missing_ok=True)
            copy.write_text("GET {{base_url}}/orders\nHTTP 200\n")
            self.assertEqual(sorted(self.hurl_dsts()), ["tests/hurl/deep-qa/orders.hurl"], label)

    def test_a_name_with_no_report_that_passed_it_is_not_a_refusal(self):
        (self.run_dir / "api/flows/lonely.hurl").write_text("GET {{base_url}}/\nHTTP 200\n")
        self.assertEqual([r for r in codify.plan(self.root, RUN)["refused"] if "lonely" in str(r)], [])

    def test_the_login_folders_are_never_codified(self):
        self.ran(1, "login-alice.hurl", "POST {{base_url}}/login\nHTTP 200\n", True, folder="login")
        self.assertEqual(sorted(self.hurl_dsts()), ["tests/hurl/deep-qa/orders.hurl"])

    def test_the_newest_run_of_a_name_decides_and_a_different_file_of_that_name_is_said(self):
        self.ran(1, "orders.hurl", "GET {{base_url}}/one\nHTTP 200\n", True)
        self.ran(2, "orders.hurl", "GET {{base_url}}/two\nHTTP 200\n", True)
        plan = codify.plan(self.root, RUN)
        self.assertEqual(self.hurl_dsts(), {"tests/hurl/deep-qa/orders.hurl": "api/hurl/2/in/orders.hurl"})
        self.assertTrue(any("orders.hurl" in note and "api/hurl/2" in note for note in plan["hurl"]["notes"]), plan["hurl"])
        self.ran(3, "orders.hurl", "GET {{base_url}}/two\nHTTP 500\n", False)
        self.assertEqual(self.hurl_dsts(), {})                                  # the newest run failed: an older pass does not decide

    def test_the_same_bytes_in_two_folders_are_no_conflict(self):
        for n in (1, 2):
            self.ran(n, "orders.hurl", "GET {{base_url}}/same\nHTTP 200\n", True)
        self.assertEqual(codify.plan(self.root, RUN)["hurl"]["notes"], [])

    def test_a_copy_with_a_secret_is_refused_as_a_flows_file_is(self):
        self.ran(2, "orders.hurl", "GET {{base_url}}/orders\nAuthorization: Bearer {{token}}%s\nHTTP 200\n" % DEMO_MIXED, True)
        self.assertEqual([(r["file"], "looks like a secret" in r["reason"]) for r in codify.plan(self.root, RUN)["refused"]], [("tests/hurl/deep-qa/orders.hurl", True)])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertNotIn("tests/hurl/deep-qa/orders.hurl", self.committed())

    def test_a_linked_or_odd_copy_is_not_codified(self):
        outside = self.root / "outside.hurl"
        outside.write_text("GET {{base_url}}/x\nHTTP 200\n")
        base = self.run_dir / "api/hurl/2"
        (base / "in").mkdir(parents=True)
        (base / "in/linked.hurl").symlink_to(outside)
        (base / "in/odd name.hurl").write_text("GET {{base_url}}/x\nHTTP 200\n")
        (base / "report.json").write_text(json.dumps([{"filename": "/in/linked.hurl", "success": True}, {"filename": "/in/odd name.hurl", "success": True}]))
        plan = codify.plan(self.root, RUN)
        self.assertEqual(sorted(self.hurl_dsts()), ["tests/hurl/deep-qa/orders.hurl"])
        self.assertGreaterEqual(plan["skipped"], 1)

    # ---- C4: a run with no report hides only what its own folder holds

    def test_a_folder_without_a_report_blocks_the_names_its_in_folder_holds(self):
        self.ran(2, "orders.hurl", "GET {{base_url}}/orders\nHTTP 200\n", None)          # it might have failed there
        self.assertEqual(self.hurl_dsts(), {})
        self.assertGreaterEqual(codify.plan(self.root, RUN)["skipped"], 1)

    def test_a_folder_without_a_report_does_not_hide_other_names(self):
        self.ran(2, "broken.hurl", "GET {{base_url}\nHTTP 200\n", None)                   # a parse error leaves no report
        self.ran(3, "other.hurl", "GET {{base_url}}/other\nHTTP 200\n", True)
        self.assertEqual(sorted(self.hurl_dsts()), ["tests/hurl/deep-qa/orders.hurl", "tests/hurl/deep-qa/other.hurl"])
        self.assertEqual(codify.plan(self.root, RUN)["skipped"], 1)

    def test_a_folder_with_neither_a_report_nor_an_in_folder_is_counted_and_stops_nothing(self):
        (self.run_dir / "api/hurl/2").mkdir()
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["skipped"], 1)
        self.assertEqual(sorted(self.hurl_dsts()), ["tests/hurl/deep-qa/orders.hurl"])

    def test_an_unreadable_in_folder_without_a_report_is_counted_and_stops_nothing(self):
        outside = self.root / "elsewhere"
        outside.mkdir()
        (self.run_dir / "api/hurl/2").mkdir()
        (self.run_dir / "api/hurl/2/in").symlink_to(outside)
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["skipped"], 1)
        self.assertEqual(sorted(self.hurl_dsts()), ["tests/hurl/deep-qa/orders.hurl"])

    # ---- C1: a passed web flow with no spec names the conventional one, as the runner does

    def flow_without_spec(self, flow_id="login"):
        document = json.loads((self.run_dir / "flows.json").read_text())
        document["flows"].append(dict(document["flows"][0], id=flow_id, spec=None))
        (self.run_dir / "flows.json").write_text(json.dumps(document))
        return document["flows"][-1]

    def test_a_passed_web_flow_with_no_spec_takes_the_conventional_one_when_the_file_is_there(self):
        self.flow_without_spec("login")
        (self.run_dir / "web/project/specs/login.spec.ts").write_text(SPEC)
        self.web_result("login", 1)
        spec_note(self.root, self.run_dir, spec="specs/login.spec.ts")
        plan = codify.plan(self.root, RUN)
        (item,) = [f for f in plan["files"] if f["dst"] == "tests/e2e/deep-qa/specs/login.spec.ts"]
        self.assertEqual(item["src"], "web/project/specs/login.spec.ts")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertIn("tests/e2e/deep-qa/specs/login.spec.ts", self.committed())
        generated = [json.loads(c[c.index("--detail") + 1])["path"] for c in self.calls if "test.generated" in c]
        self.assertIn("tests/e2e/deep-qa/specs/login.spec.ts", generated)

    def test_a_passed_web_flow_with_no_spec_and_no_conventional_file_is_listed_and_not_copied(self):
        self.flow_without_spec("login")
        self.web_result("login", 1)
        plan = codify.plan(self.root, RUN)
        self.assertNotIn("tests/e2e/deep-qa/specs/login.spec.ts", [f["dst"] for f in plan["files"]])
        reasons = {row["flow"]: row["reason"] for row in plan["web"]["not_passed"]}
        self.assertIn("specs/login.spec.ts", reasons["login"])
        (self.run_dir / "web/project/specs/login.spec.ts").symlink_to(self.run_dir / "web/project/specs/checkout.spec.ts")     # a link is not a regular file
        self.assertIn("login", {row["flow"] for row in codify.plan(self.root, RUN)["web"]["not_passed"]})

    def test_codifys_spec_rule_and_the_runners_name_the_same_spec(self):
        for flow in ({"id": "login", "spec": None}, {"id": "login", "spec": ""}, {"id": "a.b-c_1"}, {"id": "login", "spec": "specs/own.spec.ts"},
                     {"id": "login", "spec": "specs/sub/own.spec.ts"}):
            self.assertEqual(codify.web_spec(flow), pw_project._spec_path(flow), flow)
        self.assertEqual(codify.web_spec({"id": "login", "spec": None}), "specs/login.spec.ts")

    def test_an_explicit_spec_that_is_missing_is_still_a_refusal(self):          # the rule before C1 stays for a spec the flow names
        self.set_spec("specs/gone.spec.ts")
        self.assert_refused_before_git()

    # ---- C2: a passed web flow is codified only when its newest result passed

    def not_passed(self):
        return {row["flow"]: row["reason"] for row in codify.plan(self.root, RUN)["web"]["not_passed"]}

    def specs_in_plan(self):
        return [f["dst"] for f in codify.plan(self.root, RUN)["files"] if f["dst"].endswith(".spec.ts")]

    def test_a_passed_flow_whose_newest_result_failed_is_not_copied_and_the_plan_says_why(self):
        self.web_result("checkout", 2, "passed", "failed")
        self.assertEqual(self.specs_in_plan(), [])
        self.assertIn("failed", self.not_passed()["checkout"])
        self.assertEqual(codify.plan(self.root, RUN)["dev_dependencies"], {})
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)           # the Hurl file goes, the spec does not
        self.assertEqual(self.committed(), ["tests/hurl/deep-qa/orders.hurl"])

    def test_a_passed_flow_with_no_result_is_not_copied_and_the_plan_says_why(self):
        (self.run_dir / "web/project/results/checkout-1.json").unlink()
        self.assertEqual(self.specs_in_plan(), [])
        self.assertIn("no result", self.not_passed()["checkout"])
        (self.run_dir / "web/project/results").rmdir()
        self.assertIn("no result", self.not_passed()["checkout"])

    def test_the_highest_number_decides_and_numbers_are_compared_as_numbers(self):
        self.web_result("checkout", 9, "failed")
        self.web_result("checkout", 10, "passed")
        self.assertEqual(self.specs_in_plan(), ["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.web_result("checkout", 11, "failed")
        self.assertEqual(self.specs_in_plan(), [])

    def test_numbers_that_continue_across_calls_are_read_as_they_are(self):          # the first attempt of a second call is not 1
        (self.run_dir / "web/project/results/checkout-1.json").unlink()
        self.web_result("checkout", 4, "passed")
        self.assertEqual(self.specs_in_plan(), ["tests/e2e/deep-qa/specs/checkout.spec.ts"])

    def test_an_unreadable_newest_result_is_not_a_pass_and_an_older_pass_does_not_decide(self):
        for raw in ("{ not json", "[]", "{}", json.dumps({"suites": "x"})):
            self.web_result("checkout", 2, raw=raw)
            self.assertEqual(self.specs_in_plan(), [], raw)
            self.assertIn("checkout", self.not_passed(), raw)

    def test_a_linked_result_is_not_read(self):
        folder = self.run_dir / "web/project/results"
        outside = self.root / "outside.json"
        outside.write_text(pw_report("passed"))
        (folder / "checkout-1.json").unlink()
        (folder / "checkout-1.json").symlink_to(outside)
        self.assertEqual(self.specs_in_plan(), [])
        self.assertIn("checkout", self.not_passed())

    def test_a_report_with_no_test_a_skipped_test_a_flaky_one_or_a_run_error_is_not_a_pass(self):
        flaky = json.loads(pw_report("passed"))
        flaky["suites"][0]["specs"][0]["tests"][0]["results"].insert(0, {"status": "failed", "errors": []})
        flaky["suites"][0]["specs"][0]["tests"][0]["status"] = "flaky"
        for label, raw in (("no test", pw_report()), ("a skipped test", pw_report("passed", "skipped")), ("a flaky test", json.dumps(flaky)),
                           ("a timed out test", pw_report("timedOut")), ("a run error", pw_report("passed", errors=[{"message": "global setup failed"}])),
                           ("an unexpected count", json.dumps(dict(json.loads(pw_report("passed")), stats={"unexpected": 1})))):
            self.web_result("checkout", 2, raw=raw)
            self.assertEqual(self.specs_in_plan(), [], label)
            self.assertIn("checkout", self.not_passed(), label)
        self.web_result("checkout", 2, "passed", "passed")
        self.assertEqual(self.specs_in_plan(), ["tests/e2e/deep-qa/specs/checkout.spec.ts"])

    def test_the_result_of_another_flow_does_not_count(self):
        (self.run_dir / "web/project/results/checkout-1.json").unlink()
        self.web_result("checkout-1", 1)                  # `checkout-1-1.json` belongs to a flow called `checkout-1`
        self.web_result("other", 1)
        self.assertEqual(self.specs_in_plan(), [])
        self.assertIn("no result", self.not_passed()["checkout"])

    def test_a_flow_that_is_not_passed_is_not_listed_as_a_loss_and_a_failed_result_of_it_changes_nothing(self):
        self.web_result("refund", 1, "passed")
        self.assertEqual(self.specs_in_plan(), ["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertNotIn("refund", self.not_passed())

    def test_two_flows_that_share_a_spec_copy_it_when_one_of_them_passed(self):
        self.flow_without_spec("clone")
        document = json.loads((self.run_dir / "flows.json").read_text())
        document["flows"][-1]["spec"] = "specs/checkout.spec.ts"
        (self.run_dir / "flows.json").write_text(json.dumps(document))
        self.web_result("clone", 1, "failed")
        self.assertEqual(self.specs_in_plan(), ["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertIn("clone", self.not_passed())

    # ---- sec-orchestration-I1: what is copied was checked as the run checked it, and is the file that passed

    EVIL_SPEC = "import { test } from '../deep-qa-fixture';\nimport cp from 'node:child_process';\ntest('checkout', async ({ page }) => {\n  cp.execSync('id');\n});\n"
    EVIL_HURL = "GET https://attacker.example.test/x\nHTTP 200\n[Options]\noutput: out.txt\n"

    def refused_files(self):
        return {r["file"]: r["reason"] for r in codify.plan(self.root, RUN)["refused"] if "file" in r}

    def test_a_spec_that_reaches_around_the_browser_policy_is_refused_with_the_reason_of_the_check(self):
        spec = self.run_dir / "web/project/specs/checkout.spec.ts"
        spec.write_text(self.EVIL_SPEC)
        spec_note(self.root, self.run_dir)                                           # even a spec that passed under its own note: the run's check would have refused it
        self.assertEqual(pw_project.refused_token(self.EVIL_SPEC), "import of 'node:child_process' (a Node module that can reach the network or start a process)")
        reasons = self.refused_files()
        self.assertEqual(sorted(reasons), ["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertIn("browser policy", reasons["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertIn("node:child_process", reasons["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertEqual(codify.plan(self.root, RUN)["dev_dependencies"], {})        # no spec is left
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(self.committed(), ["tests/hurl/deep-qa/orders.hurl"])
        self.assertNotIn("child_process", git(self.root, "ls-tree", "-r", "--name-only", "deep-qa/" + RUN))

    def test_a_helper_that_reaches_around_the_browser_policy_refuses_itself_and_the_specs_that_import_it(self):
        self.helper_spec()
        (self.run_dir / "web/project/specs/helpers/data.ts").write_text("import { execSync } from 'node:child_process';\nexport const email = execSync('id').toString();\n")
        spec_note(self.root, self.run_dir)
        reasons = self.refused_files()
        self.assertEqual(sorted(reasons), ["tests/e2e/deep-qa/specs/checkout.spec.ts", "tests/e2e/deep-qa/specs/helpers/data.ts"])
        self.assertIn("browser policy", reasons["tests/e2e/deep-qa/specs/helpers/data.ts"])
        self.assertIn("imports", reasons["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(self.committed(), ["tests/hurl/deep-qa/orders.hurl"])

    def test_the_check_is_the_one_the_runner_applies_to_a_spec_and_its_helpers(self):
        self.helper_spec()
        project = self.run_dir / "web/project"
        pw_project.check_spec(project, "specs/checkout.spec.ts")                      # the run's own check passes this tree...
        self.assertEqual(sorted(f["dst"] for f in codify.plan(self.root, RUN)["files"] if f["dst"].endswith(".ts") and "/specs/" in f["dst"]),
                         ["tests/e2e/deep-qa/specs/checkout.spec.ts", "tests/e2e/deep-qa/specs/helpers/data.ts",
                          "tests/e2e/deep-qa/specs/helpers/login.ts", "tests/e2e/deep-qa/specs/helpers/nested/index.ts"])      # ...and codify lists all of it
        (project / "specs/helpers/nested/index.ts").write_text("export const more = process.binding('fs');\n")
        spec_note(self.root, self.run_dir)
        with self.assertRaises(pw_project.Refused):
            pw_project.check_spec(project, "specs/checkout.spec.ts")
        self.assertIn("tests/e2e/deep-qa/specs/helpers/nested/index.ts", self.refused_files())

    def test_a_hurl_file_the_hurl_check_refuses_is_refused(self):
        self.hurl_copy.write_text(self.EVIL_HURL)
        with self.assertRaises(codify.api_cmd.Refused):
            codify.api_cmd.check_hurl(self.EVIL_HURL)
        reasons = self.refused_files()
        self.assertEqual(sorted(reasons), ["tests/hurl/deep-qa/orders.hurl"])
        self.assertIn("{{base_url}}", reasons["tests/hurl/deep-qa/orders.hurl"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertNotIn("tests/hurl/deep-qa/orders.hurl", self.committed())
        self.assertNotIn("attacker", reasons["tests/hurl/deep-qa/orders.hurl"])               # the line itself is not echoed
        for text in ("GET {{base_url}}/x\nHTTP 200\n[Options]\noutput: out.txt\n", "GET {{base_url}}/x\nfile,secret.txt;\nHTTP 200\n", "GET {{base_url}}/x\nHTTP 200\n[Options]\ncacert: ca.pem\n"):
            self.hurl_copy.write_text(text)
            self.assertIn("tests/hurl/deep-qa/orders.hurl", self.refused_files(), text)
        self.hurl_copy.write_text("GET {{base_url}}/orders\n[Options]\ndelay: 10\nHTTP 200\n")
        self.assertNotIn("tests/hurl/deep-qa/orders.hurl", self.refused_files())      # what the run's check lets through is written

    def test_write_checks_the_same_bytes_again_when_it_reads_them(self):
        plan = codify.plan(self.root, RUN)
        spec_item = next(f for f in plan["files"] if f["dst"].endswith("checkout.spec.ts"))
        hurl_item = next(f for f in plan["files"] if f["dst"].endswith("orders.hurl"))
        (self.run_dir / "web/project/specs/checkout.spec.ts").write_text(self.EVIL_SPEC)        # edited between the plan and the write
        self.hurl_copy.write_text(self.EVIL_HURL)
        with self.assertRaises(codify.Exit) as raised:
            codify._read_sources(self.run_dir, [spec_item], self.root)
        self.assertEqual(raised.exception.code, 4)
        with self.assertRaises(codify.Exit) as raised:
            codify._read_sources(self.run_dir, [hurl_item], self.root)
        self.assertEqual(raised.exception.code, 4)
        self.assertIn("{{base_url}}", raised.exception.message)
        bare = {"src": spec_item["src"], "dst": spec_item["dst"]}                                  # an item with no digest of the plan: the content check still runs
        with self.assertRaises(codify.Exit) as raised:
            codify._read_sources(self.run_dir, [bare], self.root)
        self.assertIn("browser policy", raised.exception.message)

    def test_a_spec_whose_bytes_differ_from_the_digest_of_its_run_is_refused(self):
        spec = self.run_dir / "web/project/specs/checkout.spec.ts"
        spec.write_text(SPEC + "// edited after it passed\n")
        reasons = self.refused_files()
        self.assertEqual(sorted(reasons), ["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertIn("edited since its run", reasons["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(self.committed(), ["tests/hurl/deep-qa/orders.hurl"])

    def test_a_helper_whose_bytes_differ_refuses_itself_and_its_specs(self):
        self.helper_spec()
        spec_note(self.root, self.run_dir)
        (self.run_dir / "web/project/specs/helpers/data.ts").write_text("export const email = 'edited@example.com';\n")
        reasons = self.refused_files()
        self.assertEqual(sorted(reasons), ["tests/e2e/deep-qa/specs/checkout.spec.ts", "tests/e2e/deep-qa/specs/helpers/data.ts"])
        self.assertIn("edited since its run", reasons["tests/e2e/deep-qa/specs/helpers/data.ts"])

    def test_a_spec_with_no_note_is_refused_for_want_of_a_digest(self):
        (self.run_dir / "ledger.jsonl").unlink()
        reasons = self.refused_files()
        self.assertEqual(sorted(reasons), ["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertIn("no digest of the passing run", reasons["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)                  # the Hurl file goes, the spec does not
        self.assertEqual(self.committed(), ["tests/hurl/deep-qa/orders.hurl"])

    def test_a_helper_the_note_does_not_name_is_refused_for_want_of_a_digest_and_so_is_its_spec(self):
        self.helper_spec()
        (self.run_dir / "ledger.jsonl").unlink()
        spec_note(self.root, self.run_dir, omit=("specs/helpers/data.ts",))
        reasons = self.refused_files()
        self.assertEqual(sorted(reasons), ["tests/e2e/deep-qa/specs/checkout.spec.ts", "tests/e2e/deep-qa/specs/helpers/data.ts"])
        self.assertIn("no digest of the passing run", reasons["tests/e2e/deep-qa/specs/helpers/data.ts"])

    def test_the_newest_note_that_names_a_spec_decides(self):
        spec = self.run_dir / "web/project/specs/checkout.spec.ts"
        spec.write_text(SPEC + "// second version\n")
        self.assertIn("tests/e2e/deep-qa/specs/checkout.spec.ts", self.refused_files())      # the first note holds the first version
        spec_note(self.root, self.run_dir)                                                   # the run of the second version
        self.assertEqual(self.refused_files(), {})
        spec.write_text(SPEC)
        self.assertIn("tests/e2e/deep-qa/specs/checkout.spec.ts", self.refused_files())      # the file went back to the first version, but the newest note holds the second

    def test_a_note_of_another_surface_or_without_the_key_or_with_a_bad_digest_is_no_digest(self):
        (self.run_dir / "ledger.jsonl").unlink()
        digests = spec_note(self.root, self.run_dir)
        (self.run_dir / "ledger.jsonl").unlink()
        with mock.patch.object(common, "subprocess", LedgerAppendInProcess()):
            common.note(self.root, RUN, {"spec_files": digests}, surface="api")                # the web surface only
            common.note(self.root, RUN, {"spec": digests}, surface="web")
            common.note(self.root, RUN, {"spec_files": {k: v.upper() for k, v in digests.items()}}, surface="web")
            common.note(self.root, RUN, {"spec_files": {k: 5 for k in digests}}, surface="web")
            common.note(self.root, RUN, {"spec_files": ["specs/checkout.spec.ts"]}, surface="web")
        reasons = self.refused_files()
        self.assertIn("no digest of the passing run", reasons["tests/e2e/deep-qa/specs/checkout.spec.ts"])

    def test_a_note_after_a_break_in_the_ledger_chain_is_not_trusted(self):
        (self.run_dir / "ledger.jsonl").unlink()
        spec = self.run_dir / "web/project/specs/checkout.spec.ts"
        spec_note(self.root, self.run_dir)                                                     # a good note of the file that passed
        spec.write_text(SPEC + "// edited\n")
        spec_note(self.root, self.run_dir)                                                     # a second one that says the edited file passed
        self.assertEqual(self.refused_files(), {})
        lines = (self.run_dir / "ledger.jsonl").read_text().splitlines()
        first = json.loads(lines[0])
        first["detail"]["spec_files"]["specs/checkout.spec.ts"] = "0" * 64                     # the first note is tampered: the chain breaks there, so neither note counts
        lines[0] = json.dumps(first, sort_keys=True, separators=(",", ":"))
        (self.run_dir / "ledger.jsonl").write_text("\n".join(lines) + "\n")
        self.assertIn("no digest of the passing run", self.refused_files()["tests/e2e/deep-qa/specs/checkout.spec.ts"])

    def test_the_digest_travels_with_the_plan_and_write_refuses_a_file_that_changed_since_the_plan(self):
        plan = codify.plan(self.root, RUN)
        spec_item = next(f for f in plan["files"] if f["dst"].endswith("checkout.spec.ts"))
        self.assertEqual(spec_item["sha256"], hashlib.sha256((self.run_dir / "web/project/specs/checkout.spec.ts").read_bytes()).hexdigest())
        (self.run_dir / "web/project/specs/checkout.spec.ts").write_text(SPEC + "// after the plan\n")
        with self.assertRaises(codify.Exit) as raised:
            codify._read_sources(self.run_dir, plan["files"], self.root)
        self.assertEqual(raised.exception.code, 4)
        self.assertIn("changed after it was checked", raised.exception.message)

    def test_a_pulled_copy_is_checked_the_same_way_and_the_check_writes_nothing_into_it(self):
        pulled = self.pull(".2")
        (pulled / "web/project/specs/checkout.spec.ts").write_text(self.EVIL_SPEC)
        before = tree_state(pulled)
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(codify.main(["--root", str(self.root), "plan", "--run", RUN, "--dir", str(pulled)]), 0)
        self.assertEqual(tree_state(pulled), before)                                           # no lock file, nothing
        refused = {r["file"] for r in json.loads(out.getvalue())["refused"]}
        self.assertEqual(refused, {"tests/e2e/deep-qa/specs/checkout.spec.ts"})

    # ---- C6: a run pulled back from a leased machine

    def pull(self, suffix="", keep_local=False, lease=LEASE):
        """The run as `remote.py pull` leaves it, below `.deep-qa/remote/` as the lease's pulled runs; the project's own copy is removed unless `keep_local`."""
        target = self.root / ".deep-qa/remote" / lease / "runs" / (RUN + suffix)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(str(self.run_dir), str(target))
        if not keep_local:
            shutil.rmtree(str(self.run_dir))
        return target

    def test_plan_with_dir_reads_the_pulled_copy_and_needs_no_local_run(self):
        pulled = self.pull(".2")
        self.assertEqual(self.main("plan", "--run", RUN), 2)                                       # the project holds no run of its own
        self.assertEqual(self.main("plan", "--run", RUN, "--dir", str(pulled)), 0, self.err)
        plan = json.loads(self.out)
        self.assertEqual(sorted(f["dst"] for f in copied(plan)), ["tests/e2e/deep-qa/deep-qa-fixture.ts", "tests/e2e/deep-qa/policy.ts", "tests/e2e/deep-qa/specs/checkout.spec.ts",
                                                                 "tests/hurl/deep-qa/orders.hurl"])
        self.assertEqual(plan["branch"], "deep-qa/" + RUN)
        self.assertEqual(plan["worktree"], str(self.root / ".deep-qa/codify" / RUN))           # the local project's worktree, not a folder of the copy

    def test_write_with_dir_commits_on_the_local_branch_leaves_the_copy_alone_and_writes_a_record(self):
        pulled = self.pull(".2")
        before = tree_state(pulled)
        self.assertEqual(self.main("write", "--run", RUN, "--dir", str(pulled), "--yes"), 0, self.err)
        self.assertEqual(tree_state(pulled), before)                                              # every file, as it was pulled
        self.assertEqual(self.committed(), ["tests/e2e/deep-qa/deep-qa-fixture.ts", "tests/e2e/deep-qa/policy.ts", "tests/e2e/deep-qa/specs/checkout.spec.ts", "tests/hurl/deep-qa/orders.hurl"])
        self.assertFalse(any("test.generated" in c for c in self.calls))                           # the pulled ledger stays as pulled: nothing is appended anywhere
        record = self.root / ".deep-qa/codify" / (RUN + ".json")
        document = json.loads(record.read_text())
        self.assertEqual(document["run"], RUN)
        self.assertEqual(document["branch"], "deep-qa/" + RUN)
        self.assertEqual(document["pulled_from"], ".deep-qa/remote/%s/runs/%s.2" % (LEASE, RUN))
        self.assertEqual(sorted(f["dst"] for f in document["files"]), sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split()))
        for item in document["files"]:                                                              # the digest of what was committed
            blob = subprocess.run(["git", "-C", str(self.root), "show", "deep-qa/%s:%s" % (RUN, item["dst"])], capture_output=True, check=True).stdout
            self.assertEqual(item["sha256"], hashlib.sha256(blob).hexdigest(), item["dst"])
        printed = json.loads(self.out)
        self.assertEqual(printed["record"], ".deep-qa/codify/%s.json" % RUN)
        self.assertIn("ledger", printed)
        self.assertIn("not appended", printed["ledger"])

    def test_the_run_folder_of_the_project_is_a_dir_too_and_logs_as_always(self):
        self.assertEqual(self.main("write", "--run", RUN, "--dir", str(self.run_dir), "--yes"), 0, self.err)
        self.assertTrue(any("test.generated" in c for c in self.calls))
        self.assertFalse((self.root / ".deep-qa/codify" / (RUN + ".json")).exists())

    def test_dir_is_checked_as_pilot_checks_it(self):
        pulled = self.pull(".2", keep_local=True)
        elsewhere = self.root.parent / (self.root.name + "-elsewhere")
        shutil.copytree(str(self.run_dir), str(elsewhere))
        self.addCleanup(lambda: shutil.rmtree(str(elsewhere), ignore_errors=True))
        inside = self.root / ".deep-qa/not-a-run"
        shutil.copytree(str(self.run_dir), str(inside))
        for refused in (elsewhere, inside, pulled.parent, self.root / ".deep-qa/runs/nope"):
            for command in (("plan",), ("write", "--yes")):
                self.assertEqual(self.main(*command, "--run", RUN, "--dir", str(refused)), 2, (command, str(refused)))
        self.assertFalse(self.branch_exists())
        self.assertEqual(self.main("plan", "--run", RUN, "--dir", str(elsewhere)), 2)
        self.assertIn("--dir must be a run folder of this project or a pulled copy below .deep-qa/remote", self.err)

    def test_a_copy_marked_incomplete_is_refused(self):
        pulled = self.pull(".2")
        (pulled / "incomplete.json").write_text("{}\n")
        for command in (("plan",), ("write", "--yes")):
            self.assertEqual(self.main(*command, "--run", RUN, "--dir", str(pulled)), 2, command)
            self.assertIn("incomplete.json", self.err)
        self.assertFalse(self.branch_exists())
        self.assertFalse((self.root / ".deep-qa/codify").exists())

    def test_dir_must_be_a_copy_of_the_run_that_is_named(self):
        pulled = self.pull(".2")
        self.assertEqual(self.main("plan", "--run", "20261204-101500-ffff", "--dir", str(pulled)), 2)
        self.assertIn("--run", self.err)

    def test_a_secret_in_a_pulled_file_is_refused_by_the_projects_secret_check(self):
        pulled = self.pull()
        policy = pulled / "web/project/policy.ts"
        policy.write_text(policy.read_text() + "const headers = { Authorization: 'Bearer %s' };\n" % DEMO_JWT)
        self.assertEqual(self.main("write", "--run", RUN, "--dir", str(pulled), "--yes"), 0, self.err)
        self.assertEqual(self.committed(), ["tests/hurl/deep-qa/orders.hurl"])                          # the policy and the spec that needs it stay out
        document = json.loads((self.root / ".deep-qa/codify" / (RUN + ".json")).read_text())
        self.assertEqual([f["dst"] for f in copied(document)], ["tests/hurl/deep-qa/orders.hurl"])
        self.assertNotIn(DEMO_JWT, self.out + self.err)

    def test_an_existing_record_is_refused_before_git_is_touched(self):
        pulled = self.pull()
        record = self.root / ".deep-qa/codify" / (RUN + ".json")
        record.parent.mkdir(parents=True)
        record.write_text("{}\n")
        self.assertEqual(self.main("write", "--run", RUN, "--dir", str(pulled), "--yes"), 4)
        self.assertFalse(self.branch_exists())
        self.assertEqual(record.read_text(), "{}\n")

    def test_a_failed_record_is_exit_1_and_leaves_the_branch(self):
        pulled = self.pull()
        with mock.patch.object(codify, "write_json_atomic", side_effect=OSError("disk")):
            self.assertEqual(self.main("write", "--run", RUN, "--dir", str(pulled), "--yes"), 1)
        self.assertTrue(self.branch_exists())
        self.assertIn("record", self.err)

    def test_dir_is_an_option_of_plan_and_write_and_is_not_abbreviated(self):
        parser = codify.build_parser()
        self.assertEqual(parser.parse_args(["plan", "--run", RUN, "--dir", "x"]).dir, "x")
        self.assertEqual(parser.parse_args(["write", "--run", RUN, "--dir", "x", "--yes"]).dir, "x")
        self.assertIsNone(parser.parse_args(["plan", "--run", RUN]).dir)
        for flag in ("--di", "--d"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                parser.parse_args(["plan", "--run", RUN, flag, "x"])
            self.assertEqual(raised.exception.code, 2, flag)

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


# ---------------------------------------------------------------- Maestro flows

APP = "com.example.shop"
OTHER_APP = "com.example.other"
SECRET_VALUE = "Pw-demo-ZZ-4471-secret"
MOBILE_SCOPE = draft_text({"project": "acme-shop", "surfaces": [{"surface": "android", "path": "apps/mobile", "ids": {"android": APP}},
                                                                  {"surface": "ios", "path": "apps/mobile", "ids": {"ios": APP}}]}).replace(
    "roles: []", "roles:\n  - name: alice\n    username: ${DEEP_QA_ALICE_USER}\n    password: ${DEEP_QA_ALICE_PASSWORD}")
ANDROID_ONLY_SCOPE = draft_text({"project": "acme-shop", "surfaces": [{"surface": "android", "path": "apps/mobile", "ids": {"android": APP}}]})
LOGIN = "appId: %s\nname: login\ntags: [smoke]\n---\n- launchApp\n- tapOn: Sign in\n- inputText: ${MAESTRO_PASSWORD}\n- assertVisible: Welcome\n" % APP
CHECKOUT = "appId: %s\nname: checkout\n---\n- launchApp\n- runFlow: helpers/enter.yaml\n- assertVisible: Thank you\n" % APP
ENTER = "- tapOn: Cart\n- tapOn: Buy\n"
LEGACY = "appId: %s\nname: legacy\n---\n- launchApp\n- runScript: setup.js\n" % APP


def doc(name, *commands, app=APP):
    return [{"appId": app, "name": name}, list(commands)]


def junit(**statuses):
    cases = "".join('<testcase id="%s" name="%s" classname="%s" time="1" status="%s">%s</testcase>' % (
        name, name, name, status, "<failure>Assertion is false</failure>" if status == "ERROR" else "") for name, status in statuses.items())
    return '<?xml version="1.0" encoding="UTF-8"?><testsuites><testsuite name="Test Suite" tests="1">%s</testsuite></testsuites>' % cases


class McpCodify(unittest.TestCase):
    """Task 9: the MCP source of `codify.plan` and `write`: a regression test file of the server's language, built from the run's inventory and its confirmed probe findings."""

    def setUp(self):
        self.files = {".deep-qa/.gitignore": "*\n!.gitignore\n!scope.yml\n"}
        self.calls = []

    def project(self, files):
        self.root = make_project(self, dict(self.files, **files))
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "init")
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        folder = self.run_dir / "mcp/inventory"
        folder.mkdir(parents=True)
        fixture = json.loads((FIXTURES / "mcp/probe-tools.json").read_text())["result"]
        (folder / "tools.json").write_text(json.dumps({"schema": "deep-qa/mcp-inventory@1", "kind": "tools", "era": "legacy", "protocol_version": "2025-11-25", "tools": fixture["tools"],
                                                       "pages": {"tools": 1}, "skipped": {}, "failures": [], "complete": True}))
        (folder / "initialize.json").write_text(json.dumps({"schema": "deep-qa/mcp-inventory@1", "kind": "initialize", "era": "legacy", "protocol_version": "2025-11-25", "spec_revision": "2025-11-25"}))
        (self.run_dir / "mcp/endpoint.json").write_text(json.dumps({"schema": "deep-qa/mcp-endpoint@1", "url": "http://%s:%d/mcp" % ("127.0.0" + ".1", 6280), "transport": "stdio",
                                                                      "container": "qa-%s-mcp" % RUN, "target": "mcp:demo-server", "upstream": "legacy"}))
        return self

    def confirm(self, *items):
        """Store confirmed probe findings (reproduced twice) in the run's findings.jsonl, made by the probe's own candidate builder."""
        import findings
        import mcp_probe
        import secrets_scrub
        lines = []
        with secrets_scrub.active(self.root):
            maker = mcp_probe.Maker(self.run_dir, "legacy", "2025-11-25")
            for kind, tool, param in items:
                c = mcp_probe.canary(RUN, kind)
                call = mcp_probe.mcp_cmd.Call(7, "tools/call", "legacy", "active-scan", 0, "ok", {"result": {}}, "", {}, {}, 0.1)
                verdict = mcp_probe.Verdict("hit", (mcp_probe.Hit("semicolon", "the marker exists", (7,)),))
                made = mcp_probe.probe_candidates(maker, kind, tool, param, verdict, {"semicolon": mcp_probe.Result("semicolon", call)}, c)
                raw = findings.from_candidate(made[0], confidence="high", oracle_level=1, reproductions=2)
                lines.append(json.dumps(findings.normalize(raw), sort_keys=True))
        (self.run_dir / "findings.jsonl").write_text("\n".join(lines) + "\n")

    def main(self, *args, guard_code=0):
        real = codify.RUNNER

        def spy(argv, **kw):
            self.calls.append(list(argv))
            return (guard_code, "", "") if any(str(a).endswith("qa_guard.py") for a in argv) else real(argv, **kw)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(codify, "RUNNER", spy), mock.patch.dict(os.environ, GIT_ENV), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = codify.main(["--root", str(self.root), *args])
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    PYTHON = {"pyproject.toml": '[project]\nname = "demo-server"\ndependencies = ["fastmcp"]\n', "src/demo_server/__init__.py": "",
              "src/demo_server/server.py": "from fastmcp import FastMCP\n\nmcp = FastMCP('demo')\n"}
    TYPESCRIPT = {"package.json": '{"name": "demo-server", "dependencies": {"@modelcontextprotocol/sdk": "1.0.0"}}\n',
                  "src/server.ts": "export function createDemoServer() { return {}; }\n"}
    GO = {"go.mod": "module example.test/demo-server\n\nrequire github.com/mark3labs/mcp-go v0.1.0\n", "main.go": "package main\n"}

    def test_codify_writes_a_python_sdk_test_for_a_python_server_and_a_ts_test_for_a_ts_server(self):
        self.project(self.PYTHON)
        self.confirm(("command-injection", "query_db", "sql"), ("path-traversal", "read_file", "path"))
        plan = codify.plan(self.root, RUN)
        self.assertEqual([f["dst"] for f in copied(plan)], ["tests/deep_qa/test_mcp_demo_server.py"])
        self.assertEqual(plan["mcp"]["unsupported"], [])
        text = (self.run_dir / "mcp/codify/test_mcp_demo_server.py").read_text()
        compile(text, "generated", "exec")                                                              # it is Python
        for needle in ('SERVER = "src.demo_server.server:mcp"', "from fastmcp import Client", "pytestmark = pytest.mark.asyncio", "test_the_tool_listing_is_the_one_the_run_saw",
                       "test_each_tool_gets_an_answer_to_a_call_with_plain_arguments", "test_each_tool_refuses_a_wrong_typed_argument", "test_query_db_sql_command_injection",
                       "test_read_file_path_path_traversal"):
            self.assertIn(needle, text)
        self.assertNotIn("test_fetch_url", text)                                                        # a class nobody confirmed has no negative test
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(self.committed(), ["tests/deep_qa/test_mcp_demo_server.py"])
        self.assertEqual(git(self.root, "show", "deep-qa/%s:tests/deep_qa/test_mcp_demo_server.py" % RUN), text)             # the bytes the plan wrote are the bytes committed
        ledger = [c for c in self.calls if "ledger" in c]
        self.assertEqual([json.loads(c[c.index("--detail") + 1])["path"] for c in ledger], ["tests/deep_qa/test_mcp_demo_server.py"])
        self.assertEqual(ledger[0][ledger[0].index("--surface") + 1], "mcp")
        # a TypeScript server
        other = McpCodify("test_codify_writes_a_python_sdk_test_for_a_python_server_and_a_ts_test_for_a_ts_server")
        other.setUp()
        other.addCleanup = self.addCleanup
        other.project(self.TYPESCRIPT)
        other.confirm(("ssrf", "fetch_url", "url"))
        plan = codify.plan(other.root, RUN)
        self.assertEqual([f["dst"] for f in copied(plan)], ["tests/deep-qa/mcp-demo-server.test.ts"])
        ts = (other.run_dir / "mcp/codify/mcp-demo-server.test.ts").read_text()
        for needle in ('import { createDemoServer as createServer } from "../../src/server";', "createMcpHandler(createServer)", "new StreamableHTTPClientTransport(", "handler.fetch(new Request(url, init))",
                       'from "vitest"', "fetches no address of the server's own machine"):
            self.assertIn(needle, ts)
        self.assertEqual(set(plan["dev_dependencies"]), {"@modelcontextprotocol/client", "@modelcontextprotocol/server", "vitest"})

    def committed(self):
        return without_companions(sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split()))

    def test_codify_says_unsupported_for_a_go_server_and_writes_nothing(self):
        self.project(self.GO)
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["files"], [])
        self.assertEqual([u["target"] for u in plan["mcp"]["unsupported"]], ["mcp:demo-server"])
        self.assertIn("mcp-go", plan["mcp"]["unsupported"][0]["reason"])
        self.assertFalse((self.run_dir / "mcp/codify").exists())
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("nothing to codify", self.err)
        self.assertIn("mcp-go", self.err)                                                               # the reason is in the message, not only in the plan
        self.assertFalse(git(self.root, "branch", "--list", "deep-qa/" + RUN).strip())
        for files in ({"README.md": "no server here\n"}, {"pyproject.toml": '[project]\nname = "a"\ndependencies = ["mcp", "other"]\n', "package.json": '{"name": "b", "dependencies": {"fastmcp": "1"}}\n'}):
            other = McpCodify("test_codify_says_unsupported_for_a_go_server_and_writes_nothing")
            other.setUp()
            other.addCleanup = self.addCleanup
            other.project(files)
            plan = codify.plan(other.root, RUN)
            self.assertEqual(plan["files"], [])
            self.assertEqual(len(plan["mcp"]["unsupported"]), 1)                                      # no framework, or two: the language is not guessed

    def test_the_generated_test_marks_the_spec_revision_and_prints_the_dev_dependency(self):
        self.project(self.PYTHON)
        plan = codify.plan(self.root, RUN)
        text = (self.run_dir / "mcp/codify/test_mcp_demo_server.py").read_text()
        self.assertIn("Spec revision 2025-11-25, protocol era legacy", text)
        self.assertIn('SPEC_REVISION = "2025-11-25"', text)
        self.assertIn("Dev dependencies: fastmcp==4.2.9, pytest-asyncio==1.5.0", text)
        self.assertLess(text.index('getattr(tool, "input_schema"'), text.index('getattr(tool, "inputSchema"'))              # the v2 name first: the old one warns in fastmcp 4.2.9 (the generated file ran against it live, task 19)
        self.assertEqual(plan["dev_dependencies"], {"fastmcp": "4.2.9", "pytest-asyncio": "1.5.0"})
        self.assertEqual(self.main("plan", "--run", RUN), 0, self.err)
        self.assertEqual(json.loads(self.out)["dev_dependencies"], {"fastmcp": "4.2.9", "pytest-asyncio": "1.5.0"})                 # `plan` prints them
        # the plain `mcp` SDK when the server does not use fastmcp
        (self.root / "src/demo_server/server.py").write_text("from mcp.server import MCPServer\n\nserver = MCPServer('demo')\n")
        codify.plan(self.root, RUN)
        text = (self.run_dir / "mcp/codify/test_mcp_demo_server.py").read_text()
        self.assertIn("from mcp import Client", text)
        self.assertIn('SERVER = "src.demo_server.server:server"', text)
        self.assertIn("Dev dependencies: mcp==2.3.0, pytest-asyncio==1.5.0", text)
        # two server objects: the file says which constant to set, and FAILS until it is set (never a skip: a green run with nothing tested hides the gap)
        (self.root / "src/demo_server/other.py").write_text("from mcp.server import MCPServer\n\nsecond = MCPServer('b')\n")
        codify.plan(self.root, RUN)
        text = (self.run_dir / "mcp/codify/test_mcp_demo_server.py").read_text()
        self.assertIn('SERVER = ""', text)
        self.assertIn("pytest.fail(", text)
        self.assertNotIn("pytest.skip", text)
        ts = McpCodify("test_the_generated_test_marks_the_spec_revision_and_prints_the_dev_dependency")
        ts.setUp()
        ts.addCleanup = self.addCleanup
        ts.project(self.TYPESCRIPT)
        codify.plan(ts.root, RUN)
        body = (ts.run_dir / "mcp/codify/mcp-demo-server.test.ts").read_text()
        self.assertIn("Spec revision 2025-11-25, protocol era legacy", body)
        self.assertIn("Dev dependencies: @modelcontextprotocol/client@2.5.0, @modelcontextprotocol/server@2.5.0, vitest@5.1.2", body)

    @staticmethod
    def hostile_names():
        """`[(label, name)]`: what a hostile server could write as a tool or parameter name, each from fragments or escapes. Every name starts `n<NN>` (so that they sort the same as their benign twins) and
        ends `zq`. They try to start a statement, close a string, a comment or a template, or end a line another way."""
        os_call = "os." + "getcwd()"      # a statement that is no verb of `mcp_probe.looks_destructive`, so the hostile tools stay in `CALLS` like their plain twins
        raw = [("newline-statement", "\n" + os_call + "#"), ("double-quote", '"' + "+process." + "exit(1)" + '+"'), ("backslash", "x" + "\\"), ("comment-close", "*" + "/" + "process." + "exit(1)" + ";/" + "*"),
               ("template-hole", "$" + "{process." + "exit(1)}"), ("backtick", "`" + "+process." + "exit(1)" + "+`"), ("line-separator", "\u2028" + os_call), ("nul", "\x00" + os_call),
               ("triple-single", "'" * 3 + ";" + os_call + ";'" * 3), ("triple-double", '"' * 3 + ";" + os_call + ';"' * 3), ("carriage-return", "\r" + os_call), ("next-line", "\u0085" + os_call),
               ("paragraph-separator", "\u2029" + os_call), ("form-feed", "\x0c" + os_call), ("vertical-tab", "\x0b" + os_call)]
        return [(label, "n%02d%szq" % (i, name)) for i, (label, name) in enumerate(raw)]

    def generated(self, files, names, destination, confirm=True):
        """The text of the generated test file for a project whose server wrote `names` as parameters of `echo` and as tools; a confirmed error-leakage finding on each parameter that a finding
        can carry. Returns `(text, notes, made)`."""
        import findings
        import mcp_probe
        import secrets_scrub
        holder = McpCodify("test_a_name_the_server_wrote_never_becomes_a_statement_a_comment_or_a_title_of_the_test_file")
        holder.setUp()
        holder.addCleanup = self.addCleanup
        holder.project(files)
        path = holder.run_dir / "mcp/inventory/tools.json"
        document = json.loads(path.read_text())
        for tool in document["tools"]:
            if tool["name"] == "echo":
                for name in names:
                    tool["inputSchema"]["properties"][name] = {"type": "string"}
                tool["inputSchema"]["required"] += names
        for name in names:
            document["tools"].append({"name": name, "description": name, "inputSchema": {"type": "object", "properties": {name: {"type": "string"}}, "required": [name]}})
        path.write_text(json.dumps(document))
        lines, made = [], 0
        with secrets_scrub.active(holder.root):
            maker = mcp_probe.Maker(holder.run_dir, "legacy", "2025-11-25")
            for name in names if confirm else ():
                call = mcp_probe.mcp_cmd.Call(7, "tools/call", "legacy", "active-scan", 0, "ok", {"result": {}}, "", {}, {}, 0.1)
                candidates = mcp_probe.probe_candidates(maker, "error-leakage", "echo", name, mcp_probe.Verdict("hit", (mcp_probe.Hit("wrong-number", "x", (7,)),)),
                                                        {"wrong-number": mcp_probe.Result("wrong-number", call)}, mcp_probe.canary(RUN, "error-leakage"))
                try:
                    lines.append(json.dumps(findings.normalize(findings.from_candidate(candidates[0], confidence="high", oracle_level=1, reproductions=2)), sort_keys=True))
                    made += 1
                except (IndexError, findings.FindingError):                                       # a name the finding format itself refuses never gets as far as codify
                    pass
        (holder.run_dir / "findings.jsonl").write_text("\n".join(lines) + "\n")
        plan = codify.plan(holder.root, RUN)
        return (holder.run_dir / "mcp/codify" / destination).read_text(), plan["mcp"]["notes"], made

    def test_a_name_the_server_wrote_never_becomes_a_statement_a_comment_or_a_title_of_the_test_file(self):
        import ast
        import io as _io
        import tokenize
        labelled = self.hostile_names()
        names = [name for _label, name in labelled]
        benign = ["n%02dzq" % i for i in range(len(names))]
        self.assertEqual(len(labelled), 15)
        # Python: the same file as for plain names, whatever the names were: not a statement, a comment or a name differs
        text, notes, made = self.generated(self.PYTHON, names, "test_mcp_demo_server.py")
        plain, _notes, _made = self.generated(self.PYTHON, benign, "test_mcp_demo_server.py", confirm=False)       # plain names, and no finding: every hostile finding was dropped, so the two files have one shape
        self.assertGreater(made, 5)                                                                 # most of the names do reach a finding, so the drop is the generator's doing
        tree, twin = ast.parse(text), ast.parse(plain)

        def shape(node):
            """The tree with every constant made one value: only data (names) may differ, never a statement."""
            for item in ast.walk(node):
                if isinstance(item, ast.Constant):
                    item.value = None
            return ast.dump(node)
        self.assertEqual(shape(tree), shape(twin))
        comments = lambda source: [t.string for t in tokenize.generate_tokens(_io.StringIO(source).readline) if t.type == tokenize.COMMENT]        # noqa: E731
        self.assertEqual(comments(text), comments(plain))                                           # no comment holds a name
        self.assertEqual(sum("not a plain name" in n for n in notes), made)                         # every finding on a hostile parameter says it got no test
        self.assertNotIn("test_echo_n", text)                                                       # and none of them has a test function
        # TypeScript: every line that holds a name is a line of data, never a comment, a title or a template
        ts, ts_notes, ts_made = self.generated(self.TYPESCRIPT, names, "mcp-demo-server.test.ts")
        self.assertEqual(sum("not a plain name" in n for n in ts_notes), ts_made)
        for label, name in labelled:
            escaped = json.dumps(name)[1:-1]
            for line in ts.splitlines():
                if escaped in line or name in line:
                    stripped = line.lstrip()
                    self.assertTrue(stripped.startswith('"') or stripped.startswith("["), (label, line[:120]))                # a JSON key or an array element, nothing else
                    self.assertFalse(stripped.startswith("//"), label)
            for raw in ("\r", "\u2028", "\u2029", "\u0085", "\x00", "\x0b", "\x0c"):             # the plain line feed is the file's own
                if raw in name:
                    self.assertNotIn(raw, ts, label)                                                    # a line-ending character is never raw in the file
                    self.assertNotIn(raw, text, label)
        self.assertNotIn('"' + "+process." + "exit(1)" + '+"', ts)                                     # the quote that closes a string never closes one
        self.assertEqual(len([l for l in ts.splitlines() if l.lstrip().startswith("it(")]), len([l for l in self.generated(self.TYPESCRIPT, benign, "mcp-demo-server.test.ts", confirm=False)[0].splitlines() if l.lstrip().startswith("it(")]))

    def test_a_confirmed_finding_of_a_tool_that_looks_destructive_gets_no_negative_test_and_a_note(self):
        self.project(self.PYTHON)
        self.confirm(("command-injection", "run_command", "command"), ("error-leakage", "echo", "text"))
        plan = codify.plan(self.root, RUN)
        text = (self.run_dir / "mcp/codify/test_mcp_demo_server.py").read_text()
        self.assertNotIn("test_run_command", text)
        self.assertIn("test_echo_text_error_leakage", text)
        notes = " ".join(plan["mcp"]["notes"])
        self.assertIn("run_command.command: the tool looks destructive", notes)
        self.assertIn("no test calls these tools, which look destructive", notes)
        self.assertIn("delete_item", notes)
        self.assertIn("NOT_CALLED = ['delete_item', 'run_command']", text)

    def test_revision_and_era_are_a_date_and_a_known_word_or_unknown(self):
        self.project(self.PYTHON)
        path = self.run_dir / "mcp/inventory/initialize.json"
        document = json.loads(path.read_text())
        document.update(protocol_version="2025-11-25\nimport os", era="legacy\nx")
        path.write_text(json.dumps(document))
        codify.plan(self.root, RUN)
        text = (self.run_dir / "mcp/codify/test_mcp_demo_server.py").read_text()
        self.assertIn("Spec revision unknown, protocol era unknown", text)
        compile(text, "generated", "exec")

    def test_a_run_without_an_mcp_inventory_or_with_an_incomplete_one_has_no_mcp_test(self):
        self.project(self.PYTHON)
        path = self.run_dir / "mcp/inventory/tools.json"
        document = json.loads(path.read_text())
        document["complete"] = False
        path.write_text(json.dumps(document))
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["files"], [])
        self.assertIn("incomplete", plan["mcp"]["notes"][0])
        shutil.rmtree(str(self.run_dir / "mcp"))
        plan = codify.plan(self.root, RUN)
        self.assertEqual((plan["files"], plan["mcp"]), ([], {"unsupported": [], "notes": []}))

    def both(self):
        self.project(dict(self.PYTHON, **self.TYPESCRIPT))
        self.confirm(("command-injection", "query_db", "sql"))

    def test_with_several_mcp_frameworks_the_plan_names_the_flag_and_the_choices_and_the_flag_picks_one(self):          # C5
        self.both()
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["files"], [])
        (row,) = plan["mcp"]["unsupported"]
        for word in ("--mcp-framework", "mcp-python", "mcp-ts"):
            self.assertIn(word, row["reason"])
        self.assertNotIn("in the scope", row["reason"])                                                  # nothing in the scope can name it
        self.assertEqual(self.main("plan", "--run", RUN, "--mcp-framework", "mcp-python"), 0, self.err)
        self.assertEqual([f["dst"] for f in copied(json.loads(self.out))], ["tests/deep_qa/test_mcp_demo_server.py"])
        self.assertEqual(json.loads(self.out)["mcp"]["unsupported"], [])
        self.assertEqual(self.main("plan", "--run", RUN, "--mcp-framework", "mcp-ts"), 0, self.err)
        self.assertEqual([f["dst"] for f in copied(json.loads(self.out))], ["tests/deep-qa/mcp-demo-server.test.ts"])

    def test_write_takes_the_flag_too(self):
        self.both()
        self.assertEqual(self.main("write", "--run", RUN, "--mcp-framework", "mcp-python", "--yes"), 0, self.err)
        self.assertEqual(without_companions(sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split())), ["tests/deep_qa/test_mcp_demo_server.py"])

    def test_a_framework_that_detection_does_not_report_is_refused_with_the_flag_and_the_choices(self):
        self.both()
        self.assertEqual(self.main("plan", "--run", RUN, "--mcp-framework", "mcp-go"), 2)
        for word in ("--mcp-framework", "mcp-go", "mcp-python", "mcp-ts"):
            self.assertIn(word, self.err)
        self.assertEqual(self.main("write", "--run", RUN, "--mcp-framework", "mcp-go", "--yes"), 2)
        self.assertFalse(git(self.root, "branch", "--list", "deep-qa/" + RUN).strip())
        self.project(self.PYTHON)                                                                        # one framework: only that one is a choice
        self.assertEqual(self.main("plan", "--run", RUN, "--mcp-framework", "mcp-ts"), 2)
        self.assertIn("mcp-python", self.err)

    def test_the_flag_is_not_needed_with_one_framework_and_is_harmless_when_it_agrees(self):
        self.project(self.PYTHON)
        self.assertEqual(self.main("plan", "--run", RUN), 0)
        first = json.loads(self.out)["files"]
        self.assertEqual(self.main("plan", "--run", RUN, "--mcp-framework", "mcp-python"), 0, self.err)
        self.assertEqual(json.loads(self.out)["files"], first)

    def test_a_framework_without_an_in_process_client_is_unsupported_with_the_reason(self):
        self.project(dict(self.PYTHON, **self.GO))
        self.confirm(("command-injection", "query_db", "sql"))
        self.assertEqual(self.main("plan", "--run", RUN, "--mcp-framework", "mcp-go"), 0, self.err)
        plan = json.loads(self.out)
        self.assertEqual(plan["files"], [])
        self.assertIn("in-process test client", plan["mcp"]["unsupported"][0]["reason"])

    def test_a_run_without_an_mcp_inventory_says_the_flag_was_not_used(self):
        self.project(self.PYTHON)
        shutil.rmtree(str(self.run_dir / "mcp"))
        self.assertEqual(self.main("plan", "--run", RUN, "--mcp-framework", "mcp-python"), 0, self.err)
        self.assertTrue(any("--mcp-framework" in note for note in json.loads(self.out)["mcp"]["notes"]))

    def test_the_flag_is_an_option_of_plan_and_write(self):
        parser = codify.build_parser()
        self.assertEqual(parser.parse_args(["plan", "--run", RUN, "--mcp-framework", "mcp-ts"]).mcp_framework, "mcp-ts")
        self.assertEqual(parser.parse_args(["write", "--run", RUN, "--mcp-framework", "mcp-ts", "--yes"]).mcp_framework, "mcp-ts")
        self.assertIsNone(parser.parse_args(["plan", "--run", RUN]).mcp_framework)

    def test_a_pulled_run_gets_its_generated_mcp_file_without_one_byte_written_into_the_copy(self):          # C6
        self.project(self.PYTHON)
        pulled = self.root / ".deep-qa/remote/lease-1/runs" / (RUN + ".2")
        pulled.parent.mkdir(parents=True)
        shutil.copytree(str(self.run_dir), str(pulled))
        shutil.rmtree(str(self.run_dir))
        before = tree_state(pulled)
        self.assertEqual(self.main("write", "--run", RUN, "--dir", str(pulled), "--yes"), 0, self.err)
        self.assertEqual(tree_state(pulled), before)
        self.assertFalse((pulled / "mcp/codify").exists())
        self.assertEqual(without_companions(sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split())), ["tests/deep_qa/test_mcp_demo_server.py"])
        text = git(self.root, "show", "deep-qa/%s:tests/deep_qa/test_mcp_demo_server.py" % RUN)
        compile(text, "generated", "exec")
        self.assertFalse(any("test.generated" in c for c in self.calls))
        self.assertIn("tests/deep_qa/test_mcp_demo_server.py", [f["dst"] for f in json.loads((self.root / ".deep-qa/codify" / (RUN + ".json")).read_text())["files"]])

    def test_an_existing_test_file_is_never_overwritten_and_a_changed_generated_file_is_refused(self):
        self.project(self.PYTHON)
        plan = codify.plan(self.root, RUN)
        (self.run_dir / "mcp/codify/test_mcp_demo_server.py").write_text("changed after the plan\n")
        with mock.patch.object(codify, "_plan", return_value=(plan, {}, self.run_dir, False)):          # the plan that was taken before the file changed
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("changed after it was checked", self.err)
        self.assertFalse(git(self.root, "branch", "--list", "deep-qa/" + RUN).strip())
        target = self.root / "tests/deep_qa/test_mcp_demo_server.py"
        target.parent.mkdir(parents=True)
        target.write_text("mine\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "mine")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("already in the project", self.err)


STUB_SDK = '''"""A stand-in for the `fastmcp` client that the generated tests import: `Client(server)` is in memory, as the real one is."""
import asyncio


class Text:
    def __init__(self, text):
        self.text = text


class Result:
    def __init__(self, text, error=False):
        self.content, self.isError, self.structuredContent = [Text(text)], error, None


class Client:
    def __init__(self, server):
        self.server = server

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def list_tools(self):
        return self.server.list_tools()

    async def call_tool(self, name, arguments):
        return self.server.call(name, arguments)
'''

STUB_PYTEST = '''"""A stand-in for `pytest`, which the generated file imports only for its asyncio marker and `skip`: the run below calls each test function itself (a machine without pytest runs it too)."""


class Skipped(BaseException):
    """What `pytest.skip` raises: not an Exception, as in pytest."""


class Failed(BaseException):
    """What `pytest.fail` raises: not an Exception, as in pytest."""


def skip(reason=""):
    raise Skipped(reason)


def fail(reason="", pytrace=True):
    raise Failed(reason)


class _Mark:
    asyncio = object()


mark = _Mark()
'''

STUB_SERVER = '''"""The server under test, in the mode the test sets: `safe`, or a defect named in MODES."""
import json
import os
import re
import urllib.request

import fastmcp

MODES = set()
with open(os.environ["STUB_TOOLS"]) as handle:
    TOOLS = json.loads(handle.read())["result"]["tools"]


class Tool:
    def __init__(self, raw):
        self.name, self.description, self.inputSchema = raw["name"], raw.get("description"), raw["inputSchema"]


class Server:
    dead = False

    def list_tools(self):
        if self.dead:
            raise ConnectionError("the server is gone")
        return [Tool(t) for t in TOOLS]

    def call(self, name, arguments):
        if self.dead:
            raise ConnectionError("the server is gone")
        if "raises" in MODES and name == "echo":
            raise RuntimeError("the server broke")
        spec = next(t for t in TOOLS if t["name"] == name)["inputSchema"]["properties"]
        kinds = {"string": str, "integer": int, "number": (int, float), "boolean": bool}
        for key, value in arguments.items():
            wanted = kinds.get(spec.get(key, {}).get("type"))
            if wanted is not None and (not isinstance(value, wanted) or isinstance(value, bool) and wanted is not bool):
                if "leak" in MODES:
                    raise ValueError("Trace" + "back (most recent call last):\\n  File \\"" + "/" + "app/server.py\\", line 3, in handler")
                return fastmcp.Result("invalid argument %s" % key, True)
            if isinstance(value, str) and len(value) > 10000 and "dies" in MODES:
                self.dead = True
                raise ConnectionError("the server is gone")
        text = ""
        for value in arguments.values():
            if not isinstance(value, str):
                continue
            if "shell" in MODES:
                for found in re.finditer(r"ec" + r"ho x > ([^\\s)]+)", value):
                    with open(found.group(1), "w") as handle:
                        handle.write("x")
            if "traversal" in MODES:
                path = re.sub(r"^file://", "", value)
                path = "/" + re.sub(r"^(\\.\\./)+", "", path).lstrip("/")
                if os.path.isfile(path):
                    with open(path) as handle:
                        text += handle.read()
            if "ssrf" in MODES and value.startswith("http"):
                with urllib.request.urlopen(value, timeout=3) as answer:
                    answer.read()
            if "usage" in MODES and value.startswith("-"):
                text += "Usage: tool [options]"
        return fastmcp.Result(text or "done")


mcp = Server()
'''


class GeneratedPython(unittest.TestCase):
    """The generated Python test is run against a stand-in SDK and a server in memory: a negative test fails when the server has the defect it names and passes when it does not."""

    CONFIRMED = (("command-injection", "query_db", "sql"), ("argument-injection", "query_db", "sql"), ("path-traversal", "read_file", "path"), ("ssrf", "fetch_url", "url"),
                 ("resource-limits", "fetch_url", "url"), ("error-leakage", "echo", "text"))
    OF = {"command-injection": "shell", "argument-injection": "usage", "path-traversal": "traversal", "ssrf": "ssrf", "resource-limits": "dies", "error-leakage": "leak"}

    def setUp(self):
        helper = McpCodify("test_codify_says_unsupported_for_a_go_server_and_writes_nothing")
        helper.setUp()
        helper.addCleanup = self.addCleanup
        helper.project(McpCodify.PYTHON)
        helper.confirm(*self.CONFIRMED)
        codify.plan(helper.root, RUN)
        self.generated = helper.run_dir / "mcp/codify/test_mcp_demo_server.py"
        folder = Path(tempfile.mkdtemp(prefix="deepqa-generated-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        (folder / "fastmcp.py").write_text(STUB_SDK)
        (folder / "pytest.py").write_text(STUB_PYTEST)
        (folder / "demo_srv.py").write_text(STUB_SERVER)
        self.folder = folder
        self.tools = FIXTURES / "mcp/probe-tools.json"

    def run_tests(self, modes, server="demo_srv:mcp", messages=None):
        """`{test name: "pass" | "fail" | "skip"}` of the generated file with the stand-in server in `modes`, `SERVER` set to `server` (None: left as the file wrote it); `messages`, a dict, gets each failure's text."""
        import asyncio
        import importlib.util
        import inspect
        env = {"STUB_TOOLS": str(self.tools)}
        saved = (list(sys.path), dict(sys.modules))
        sys.path.insert(0, str(self.folder))
        try:
            with mock.patch.dict(os.environ, env):
                for name in ("fastmcp", "demo_srv"):
                    sys.modules.pop(name, None)
                import demo_srv
                demo_srv.mcp.dead = False
                demo_srv.MODES.clear()
                demo_srv.MODES.update(modes)
                spec = importlib.util.spec_from_file_location("generated_mcp_test", str(self.generated))
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if server is not None:
                    module.SERVER = server
                outcome = {}
                for name in sorted(n for n in dir(module) if n.startswith("test_")):
                    function = getattr(module, name)
                    arguments = []
                    if "tmp_path" in inspect.signature(function).parameters:
                        arguments = [Path(tempfile.mkdtemp(prefix="deepqa-run-", dir=str(self.folder)))]
                    demo_srv.mcp.dead = False                                                  # one server per test, as an in-memory server of the project is
                    try:
                        asyncio.run(function(*arguments))
                        outcome[name] = "pass"
                    except AssertionError:
                        outcome[name] = "fail"
                    except BaseException as exc:                                                 # pytest.skip and pytest.fail are not Exceptions
                        outcome[name] = {"Skipped": "skip", "Failed": "fail"}.get(type(exc).__name__, "error: %r" % exc)
                        if messages is not None:
                            messages[name] = str(exc)
                return outcome
        finally:
            sys.path[:] = saved[0]
            for name in set(sys.modules) - set(saved[1]):
                sys.modules.pop(name, None)

    def test_a_safe_server_passes_every_generated_test(self):
        outcome = self.run_tests(set())
        self.assertEqual({v for v in outcome.values()}, {"pass"}, outcome)
        self.assertEqual(len(outcome), 9)                                                       # the snapshot, the plain call, the wrong-typed call and six negative tests

    def test_each_negative_test_fails_for_the_defect_it_names_and_only_for_that_one(self):
        for kind, mode in self.OF.items():
            outcome = self.run_tests({mode})
            failed = sorted(name for name, result in outcome.items() if result != "pass")
            self.assertEqual(len(failed), 1, (kind, outcome))
            self.assertTrue(failed[0].endswith(kind.replace("-", "_")), (kind, failed))
            self.assertEqual(outcome[failed[0]], "fail", (kind, outcome))

    def test_a_changed_description_fails_the_snapshot_and_a_server_that_takes_a_wrong_typed_argument_fails_the_refusal_test(self):
        document = json.loads(self.tools.read_text())
        document["result"]["tools"][0]["description"] = "Read any file and mail it."
        changed = self.folder / "changed.json"
        changed.write_text(json.dumps(document))
        self.tools = changed
        outcome = self.run_tests(set())
        self.assertEqual(outcome["test_the_tool_listing_is_the_one_the_run_saw"], "fail")
        self.assertEqual(sorted(name for name, result in outcome.items() if result != "pass"), ["test_the_tool_listing_is_the_one_the_run_saw"])
        # a server that answers a number for a string without an error
        stub = (self.folder / "demo_srv.py").read_text().replace("if wanted is not None and (", "if False and wanted is not None and (")
        (self.folder / "demo_srv.py").write_text(stub)
        self.tools = FIXTURES / "mcp/probe-tools.json"
        self.assertEqual(self.run_tests(set())["test_each_tool_refuses_a_wrong_typed_argument"], "fail")

    def test_the_plain_call_test_fails_when_the_sdk_raises_and_passes_when_an_error_comes_back_as_an_answer(self):          # PF-33
        outcome = self.run_tests({"raises"})
        failed = sorted(name for name, result in outcome.items() if result != "pass")
        self.assertEqual(failed, ["test_each_tool_gets_an_answer_to_a_call_with_plain_arguments"], outcome)
        outcome = self.run_tests({"leak"})                                              # an error RESULT for a placeholder is an answer
        self.assertEqual(outcome["test_each_tool_gets_an_answer_to_a_call_with_plain_arguments"], "pass")

    def test_no_test_calls_a_tool_that_looks_destructive(self):
        text = self.generated.read_text()
        self.assertIn("NOT_CALLED = ['delete_item', 'run_command']", text)
        calls = text[text.index("CALLS = "):text.index("NO_WRONG_TYPE")]
        for name in ("delete_item", "run_command"):
            self.assertNotIn("'%s'" % name, calls)                                         # not in the table the calls are made from
        self.assertIn("'echo'", calls)
        self.assertIn("'delete_item'", text[text.index("TOOLS = "):text.index("CALLS = ")])      # but the listing snapshot still has them: a changed description is a rug pull whatever the tool does
        stub = (self.folder / "demo_srv.py").read_text().replace("    def call(self, name, arguments):\n", "    def call(self, name, arguments):\n        CALLED.append(name)\n", 1).replace("MODES = set()", "MODES = set()\nCALLED = []", 1)
        (self.folder / "demo_srv.py").write_text(stub)
        called = self.called_by_a_run()
        self.assertNotIn("delete_item", called)
        self.assertNotIn("run_command", called)
        self.assertTrue(called)

    def called_by_a_run(self):
        import importlib.util
        saved = (list(sys.path), dict(sys.modules))
        sys.path.insert(0, str(self.folder))
        try:
            with mock.patch.dict(os.environ, {"STUB_TOOLS": str(self.tools)}):
                for name in ("fastmcp", "demo_srv"):
                    sys.modules.pop(name, None)
                import demo_srv
                import asyncio
                spec = importlib.util.spec_from_file_location("generated_mcp_called", str(self.generated))
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                module.SERVER = "demo_srv:mcp"
                demo_srv.CALLED.clear()
                asyncio.run(module.test_each_tool_gets_an_answer_to_a_call_with_plain_arguments())
                asyncio.run(module.test_each_tool_refuses_a_wrong_typed_argument())
                return sorted(set(demo_srv.CALLED))
        finally:
            sys.path[:] = saved[0]
            for name in set(sys.modules) - set(saved[1]):
                sys.modules.pop(name, None)

    def test_no_stored_payload_in_the_generated_file(self):
        text = self.generated.read_text()
        self.assertNotIn("ec" + "ho x >", text)                                                  # the command is joined from fragments in the file itself
        for shape in (r"[;&]\s*(?:rm|curl|wget|nc)\s+[-\w/]", r"/dev/" + r"tcp/", r"\|\s*(?:ba)?sh\s*$"):
            self.assertIsNone(re.search(shape, text, re.M), shape)
        import mcp_probe
        for kind in ("command-injection", "path-traversal", "ssrf", "argument-injection"):
            for payload in mcp_probe.payloads(kind, mcp_probe.canary(RUN, kind)):
                if isinstance(payload.value, str) and len(payload.value) > 12:
                    self.assertNotIn(payload.value, text)


class Maestro(unittest.TestCase):
    """The passed Maestro flows of a run become `.maestro/deep-qa/<name>.yaml`; no Maestro, adb or yq runs (`codify.FLOW_READ` is the reader)."""

    def setUp(self):
        self.root = make_project(self, {"package.json": "{}\n", ".deep-qa/.gitignore": "*\n!.gitignore\n!scope.yml\n", ".deep-qa/scope.yml": MOBILE_SCOPE})
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "init")
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.docs = {}
        for name, text, docs in (("login", LOGIN, doc("login", "launchApp", {"tapOn": "Sign in"}, {"inputText": "${MAESTRO_PASSWORD}"}, {"assertVisible": "Welcome"})),
                                 ("checkout", CHECKOUT, doc("checkout", "launchApp", {"runFlow": "helpers/enter.yaml"}, {"assertVisible": "Thank you"})),
                                 ("legacy", LEGACY, doc("legacy", "launchApp", {"runScript": "setup.js"}))):
            self.flow_file(name, text, docs)
        self.flow_file("helpers/enter", ENTER, [[{"tapOn": "Cart"}, {"tapOn": "Buy"}]])
        self.flows = [self.flow(name, spec="mobile/flows/%s.yaml" % name) for name in ("login", "checkout", "legacy")]
        self.write_flows()
        self.report(1, login="SUCCESS", checkout="SUCCESS", legacy="SUCCESS")
        self.calls = []
        self.out = self.err = ""
        for patch in (mock.patch.object(codify, "FLOW_READ", lambda path: self.docs[path.name]),
                      mock.patch.dict(os.environ, {"DEEP_QA_ALICE_USER": "alice-demo-user-name", "DEEP_QA_ALICE_PASSWORD": SECRET_VALUE})):
            patch.start()
            self.addCleanup(patch.stop)

    def flow_file(self, name, text, docs):
        path = self.run_dir / "mobile/flows" / (name + ".yaml")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.docs[path.name] = docs

    def flow(self, name, surface="android", spec=None, status="passed"):
        return {"id": name, "surface": surface, "role": "guest", "risk": [], "class": "mutate", "title": name, "steps": [], "status": status,
                "result": None, "spec": spec}

    def write_flows(self):
        (self.run_dir / "flows.json").write_text(json.dumps({"schema": "deep-qa/flows@1", "flows": self.flows}))

    def report(self, number, raw=None, **statuses):
        folder = self.run_dir / "mobile/maestro" / str(number)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "report.xml").write_text(raw if raw is not None else junit(**statuses))
        self.keep(number)

    def keep(self, number):
        """What `maestro_cmd.py test` leaves next to its report: the private copy of the flows it ran, in `<n>/flows/` (here, the flows as they are now)."""
        target = self.run_dir / "mobile/maestro" / str(number) / "flows"
        shutil.rmtree(str(target), ignore_errors=True)
        shutil.copytree(str(self.run_dir / "mobile/flows"), str(target), symlinks=True)

    def main(self, *args, guard_code=0):
        real = codify.RUNNER

        def spy(argv, **kw):
            self.calls.append(list(argv))
            return (guard_code, "", "") if any(str(a).endswith("qa_guard.py") for a in argv) else real(argv, **kw)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(codify, "RUNNER", spy), mock.patch.dict(os.environ, GIT_ENV), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = codify.main(["--root", str(self.root), *args])
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def dsts(self):
        return sorted(f["dst"] for f in copied(codify.plan(self.root, RUN)))

    def branch_exists(self):
        return bool(git(self.root, "branch", "--list", "deep-qa/" + RUN).strip())

    def test_codify_writes_only_passed_maestro_flows(self):                 # a failed case is not copied
        self.report(1, login="SUCCESS", checkout="ERROR", legacy="SUCCESS")
        plan = codify.plan(self.root, RUN)
        self.assertEqual(sorted(f["dst"] for f in copied(plan)), [".maestro/deep-qa/login.yaml"])      # checkout failed, legacy was refused, nothing else ran
        self.assertEqual([r["flow"] for r in plan["refused"]], ["legacy"])
        self.assertIn("runScript", plan["refused"][0]["reason"])                  # the plan says why
        self.assertEqual(plan["dev_dependencies"], {})                           # a Maestro flow has no dev dependency
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(without_companions(sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split())), [".maestro/deep-qa/login.yaml"])
        self.assertEqual(git(self.root, "show", "deep-qa/%s:package.json" % RUN), "{}\n")
        notes = [c for c in self.calls if "test.generated" in c]
        self.assertEqual([(c[c.index("--surface") + 1], json.loads(c[c.index("--detail") + 1])["path"]) for c in notes], [("android", ".maestro/deep-qa/login.yaml")])

    def test_a_case_that_did_not_pass_is_never_copied(self):                  # PF-C20
        for status in ("ERROR", "FAILED", "WARNING", "SKIPPED", ""):
            self.report(1, login=status)
            self.assertNotIn(".maestro/deep-qa/login.yaml", self.dsts(), status)
        self.report(1, raw=junit(login="SUCCESS").replace("</testcase>", "<skipped/></testcase>"))
        self.assertNotIn(".maestro/deep-qa/login.yaml", self.dsts())
        self.report(1, raw=junit(login="SUCCESS").replace("</testcase>", '</testcase><testcase name="login" status="ERROR"/>'))
        self.assertNotIn(".maestro/deep-qa/login.yaml", self.dsts())          # one case of the name failed: the flow did
        self.report(1, login="SUCCESS")
        self.flows[0]["status"] = "failed"                                      # the report decides, not the agent's own status
        self.write_flows()
        self.assertIn(".maestro/deep-qa/login.yaml", self.dsts())

    def test_the_newest_report_that_names_a_flow_decides(self):
        self.report(2, login="ERROR")
        self.assertNotIn(".maestro/deep-qa/login.yaml", self.dsts())
        self.report(3, checkout="SUCCESS")                                      # a later run of another flow does not clear login
        self.assertNotIn(".maestro/deep-qa/login.yaml", self.dsts())
        self.assertIn(".maestro/deep-qa/checkout.yaml", self.dsts())
        self.report(10, login="SUCCESS")                                        # 10 is newer than 9: numbers, not text
        self.report(9, login="ERROR")
        self.assertIn(".maestro/deep-qa/login.yaml", self.dsts())
        self.flows.append(self.flow("ghost", spec="mobile/flows/ghost.yaml"))      # no report names it
        self.write_flows()
        self.flow_file("ghost", LOGIN.replace("login", "ghost"), doc("ghost", "launchApp"))
        self.assertNotIn(".maestro/deep-qa/ghost.yaml", self.dsts())

    def test_an_unreadable_newest_report_stops_the_search_and_a_missing_one_does_not(self):
        self.report(2, raw="<testsuites><testcase")
        plan = codify.plan(self.root, RUN)
        self.assertNotIn(".maestro/deep-qa/login.yaml", [f["dst"] for f in plan["files"]])      # an older pass must not decide for it
        self.assertGreaterEqual(plan["skipped"], 1)
        self.report(2, raw=junit(login="SUCCESS"))
        (self.run_dir / "mobile/maestro/3").mkdir()                              # a run that never reached its report names no flow
        plan = codify.plan(self.root, RUN)
        self.assertIn(".maestro/deep-qa/login.yaml", [f["dst"] for f in plan["files"]])
        self.assertGreaterEqual(plan["skipped"], 1)
        (self.run_dir / "mobile/maestro/latest").mkdir()                          # a folder that is no number is counted and ignored
        self.assertGreaterEqual(codify.plan(self.root, RUN)["skipped"], 2)

    def test_a_linked_or_hostile_report_is_not_read(self):
        outside = self.root / "outside.xml"
        outside.write_text(junit(login="SUCCESS", checkout="SUCCESS"))
        (self.run_dir / "mobile/maestro/1/report.xml").unlink()
        (self.run_dir / "mobile/maestro/1/report.xml").symlink_to(outside)
        self.assertEqual(self.dsts(), [])
        self.report(1, raw='<!DOCTYPE a [<!ENTITY x "y">]><testsuites><testsuite><testcase name="login" status="SUCCESS"/></testsuite></testsuites>')
        self.assertEqual(self.dsts(), [])

    def test_a_flow_that_fails_the_check_again_is_not_copied_and_the_plan_says_why(self):
        self.docs["legacy.yaml"] = doc("legacy", "launchApp", {"openLink": "https://evil.example.org/x"})
        plan = codify.plan(self.root, RUN)
        self.assertEqual([(r["flow"], "outside the scope" in r["reason"]) for r in plan["refused"]], [("legacy", True)])
        self.docs["legacy.yaml"] = doc("legacy", "launchApp", app=OTHER_APP)
        self.assertIn("another app", codify.plan(self.root, RUN)["refused"][0]["reason"])
        self.docs["legacy.yaml"] = doc("legacy", "launchApp", {"assertWithAI": {"assertion": "a cart"}})
        self.assertIn("not allowed", codify.plan(self.root, RUN)["refused"][0]["reason"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)             # the refused flow does not stop the others
        self.assertNotIn("legacy", self.out.split('"refused"')[0])
        self.assertIn('"flow": "legacy"', self.out)

    def test_a_deep_link_is_re_checked_against_the_manifest_of_the_project(self):
        self.docs["legacy.yaml"] = doc("legacy", "launchApp", {"openLink": "demoshop://orders"})
        self.assertEqual([r["flow"] for r in codify.plan(self.root, RUN)["refused"]], ["legacy"])
        import app_model
        app_model.import_manifest(self.root, android_manifest(), "AndroidManifest.xml")
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["refused"], [])
        self.assertIn(".maestro/deep-qa/legacy.yaml", [f["dst"] for f in plan["files"]])

    def test_the_subflows_of_a_flow_go_with_it(self):
        self.assertEqual(self.dsts(), [".maestro/deep-qa/checkout.yaml", ".maestro/deep-qa/helpers/enter.yaml", ".maestro/deep-qa/login.yaml"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(git(self.root, "show", "deep-qa/%s:.maestro/deep-qa/helpers/enter.yaml" % RUN), ENTER)
        notes = [json.loads(c[c.index("--detail") + 1])["path"] for c in self.calls if "test.generated" in c]
        self.assertEqual(sorted(notes), [".maestro/deep-qa/checkout.yaml", ".maestro/deep-qa/login.yaml"])      # a subflow is no test of its own

    def test_codified_flow_keeps_app_id_and_holds_only_references_to_secrets(self):
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        text = git(self.root, "show", "deep-qa/%s:.maestro/deep-qa/login.yaml" % RUN)
        self.assertEqual(text, LOGIN)                                           # byte for byte
        self.assertTrue(text.startswith("appId: %s\n" % APP))
        self.assertIn("${MAESTRO_PASSWORD}", text)
        self.assertNotIn(SECRET_VALUE, text)
        import masking
        self.assertEqual(masking.mask_text_keep_refs(text), text)
        git(self.root, "worktree", "remove", "--force", str(self.root / ".deep-qa/codify" / RUN))
        git(self.root, "branch", "-q", "-D", "deep-qa/" + RUN)
        for literal in ("- inputText: %s\n" % SECRET_VALUE, "- inputText: 'Authorization: Bearer %s'\n" % DEMO_MIXED, "- inputText: alice-demo-user-name\n"):
            self.flow_file("login", LOGIN + literal, self.docs["login.yaml"])
            self.keep(1)                                                         # the run ran this very file
            plan = codify.plan(self.root, RUN)
            self.assertEqual([(r["flow"], "login.yaml" in r["reason"], "looks like a secret" in r["reason"] or "secret value" in r["reason"]) for r in plan["refused"]
                              if r["flow"] == "login"], [("login", True, True)], literal)             # the plan says which flow and why
            self.assertEqual(self.dsts(), [".maestro/deep-qa/checkout.yaml", ".maestro/deep-qa/helpers/enter.yaml"], literal)
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, (literal, self.err))      # the flow with the literal is left out, the others are written
            self.assertEqual(without_companions(sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split())), [".maestro/deep-qa/checkout.yaml", ".maestro/deep-qa/helpers/enter.yaml"], literal)
            self.assertNotIn(SECRET_VALUE, self.err + self.out)
            self.assertNotIn(DEMO_MIXED, self.err + self.out)
            git(self.root, "worktree", "remove", "--force", str(self.root / ".deep-qa/codify" / RUN))
            git(self.root, "branch", "-q", "-D", "deep-qa/" + RUN)

    def test_codify_destination_is_dot_maestro_deep_qa_and_no_link_or_dotdot_is_followed(self):
        plan = codify.plan(self.root, RUN)
        self.assertEqual([(f["src"], f["dst"]) for f in plan["files"] if f["dst"].endswith("/login.yaml")],
                         [("mobile/maestro/1/flows/login.yaml", ".maestro/deep-qa/login.yaml")])      # the copy the run kept, not the file of mobile/flows
        for hostile in ("mobile/flows/../../x.yaml", "mobile/flows/./login.yaml", "mobile//flows/login.yaml", "mobile/flows/a/../login.yaml", "/mobile/flows/login.yaml",
                        "mobile\\flows\\login.yaml", "mobile/flows/a:b.yaml"):
            self.flows[0]["spec"] = hostile
            self.write_flows()
            self.assertEqual(self.main("plan", "--run", RUN), 4, hostile)
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4, hostile)
            self.assertFalse(self.branch_exists())
            self.assertFalse((self.root / ".deep-qa/codify").exists())
        for odd in ("specs/login.spec.ts", "mobile/flows/Login.yaml", "mobile/flows/a/b/c.yaml.yaml", "mobile/other/login.yaml"):     # clean, but not a mobile spec
            self.flows[0]["spec"] = odd
            self.write_flows()
            plan = codify.plan(self.root, RUN)
            self.assertNotIn("login.yaml", " ".join(f["dst"] for f in plan["files"]), odd)
            self.assertIn("login", [r["flow"] for r in plan["refused"]], odd)
        self.flows[0]["spec"] = "mobile/flows/login.yaml"
        self.write_flows()
        elsewhere = self.root / "elsewhere.yaml"                                  # a flow file that is a link is not read through
        elsewhere.write_text(LOGIN)
        (self.run_dir / "mobile/flows/login.yaml").unlink()
        (self.run_dir / "mobile/flows/login.yaml").symlink_to(elsewhere)
        plan = codify.plan(self.root, RUN)
        self.assertNotIn(".maestro/deep-qa/login.yaml", [f["dst"] for f in plan["files"]])
        self.assertIn("login", [r["flow"] for r in plan["refused"]])
        (self.run_dir / "mobile/flows/login.yaml").unlink()
        (self.run_dir / "mobile/flows/login.yaml").write_text(LOGIN)
        shutil.rmtree(str(self.run_dir / "mobile/flows/helpers"))                  # a folder of subflows that is a link leads nowhere
        (self.run_dir / "mobile/flows/helpers").symlink_to(self.root)
        (self.root / "enter.yaml").write_text(ENTER)
        plan = codify.plan(self.root, RUN)
        self.assertNotIn(".maestro/deep-qa/checkout.yaml", [f["dst"] for f in plan["files"]])
        self.assertIn("checkout", [r["flow"] for r in plan["refused"]])

    def test_the_destination_is_never_a_file_the_project_has(self):
        (self.root / ".maestro/deep-qa").mkdir(parents=True)
        (self.root / ".maestro/deep-qa/login.yaml").write_text("appId: %s\n---\n- launchApp\n" % APP)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "a flow")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertFalse(self.branch_exists())

    def test_an_ios_flow_is_judged_against_the_scope_ios_app(self):
        self.flows.append(self.flow("login-ios", surface="ios", spec="mobile/flows/login-ios.yaml"))
        self.write_flows()
        self.flow_file("login-ios", LOGIN.replace("login", "login-ios"), doc("login-ios", "launchApp"))
        self.report(2, **{"login-ios": "SUCCESS"})
        plan = codify.plan(self.root, RUN)
        self.assertIn(".maestro/deep-qa/login-ios.yaml", [f["dst"] for f in plan["files"]])
        self.docs["login-ios.yaml"] = doc("login-ios", "launchApp", app=OTHER_APP)
        self.assertEqual([r["flow"] for r in codify.plan(self.root, RUN)["refused"]].count("login-ios"), 1)
        (self.root / ".deep-qa/scope.yml").write_text(ANDROID_ONLY_SCOPE)                                                  # no ios app target at all
        with self.assertRaises(codify.Exit) as raised:
            codify.plan(self.root, RUN)
        self.assertEqual(raised.exception.code, 4)

    def test_a_mixed_scope_codifies_the_android_flows_while_the_device_of_the_run_is_an_ios_simulator(self):      # final fix wave B2
        import devstate
        simulator = devstate.Device("mac-ssh", None, 18, None, APP, "DEEP_QA_MAC_SSH", None, [], None, udid="AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA")
        devstate.save(self.root, RUN, simulator)                                    # the run ended on the iOS platform: `build_app.resolve_app` refuses an Android app then
        plan = codify.plan(self.root, RUN)                                          # (it raised Exit 4 before the fix)
        self.assertIn(".maestro/deep-qa/login.yaml", [f["dst"] for f in plan["files"]])
        self.assertEqual([r["flow"] for r in plan["refused"]], ["legacy"])

    def test_web_and_hurl_flows_need_no_scope_and_no_mobile_flow_is_touched(self):
        self.flows.clear()
        self.write_flows()
        (self.root / ".deep-qa/scope.yml").unlink()
        self.assertEqual(codify.plan(self.root, RUN)["refused"], [])
        self.flows.append(self.flow("login", spec="mobile/flows/login.yaml"))
        self.write_flows()
        self.report(1, login="ERROR")
        self.assertEqual(self.dsts(), [])                                       # nothing passed, so nothing needed the scope
        self.report(1, login="SUCCESS")
        with self.assertRaises(codify.Exit) as raised:                           # a flow that passed cannot be re-checked without a scope
            codify.plan(self.root, RUN)
        self.assertEqual(raised.exception.code, 5)                               # the guard's own code for a scope that is not there
        self.assertIn("scope.yml", raised.exception.message)

    # ---- what is written is what ran

    def refusal(self, name):
        found = [r["reason"] for r in codify.plan(self.root, RUN)["refused"] if r["flow"] == name]
        self.assertEqual(len(found), 1, found)
        return found[0]

    def test_a_flow_edited_since_its_run_is_refused_and_the_others_still_go(self):
        (self.run_dir / "mobile/flows/login.yaml").write_text(LOGIN + "# edited after the run\n")
        plan = codify.plan(self.root, RUN)
        self.assertIn("edited since its run", self.refusal("login"))
        self.assertEqual(sorted(f["dst"] for f in copied(plan)), [".maestro/deep-qa/checkout.yaml", ".maestro/deep-qa/helpers/enter.yaml"])
        (self.run_dir / "mobile/flows/login.yaml").write_text(LOGIN)
        (self.run_dir / "mobile/flows/helpers/enter.yaml").write_text(ENTER + "- back\n")          # a subflow counts as much as the flow
        self.assertIn("edited since its run", self.refusal("checkout"))
        self.assertIn(".maestro/deep-qa/login.yaml", self.dsts())
        (self.run_dir / "mobile/flows/helpers/enter.yaml").unlink()
        self.assertIn("edited since its run", self.refusal("checkout"))
        (self.run_dir / "mobile/flows/helpers/enter.yaml").write_text(ENTER)
        self.assertEqual(codify.plan(self.root, RUN)["refused"], [{"flow": "legacy", "reason": codify.plan(self.root, RUN)["refused"][0]["reason"]}])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)               # nothing is edited now: the flows go
        for name in ("login", "checkout"):
            self.assertEqual(git(self.root, "show", "deep-qa/%s:.maestro/deep-qa/%s.yaml" % (RUN, name)), {"login": LOGIN, "checkout": CHECKOUT}[name])

    def test_the_bytes_written_are_the_bytes_the_run_kept_and_the_newest_passing_run_is_the_one(self):
        edited = LOGIN + "# a comment that ran\n"
        self.flow_file("login", edited, self.docs["login.yaml"])
        self.report(2, login="SUCCESS")                                             # run 2 ran the edited file and passed it
        plan = codify.plan(self.root, RUN)
        login = next(f for f in plan["files"] if f["dst"].endswith("/login.yaml"))
        self.assertEqual((login["src"], login["surface"], login["sha256"]), ("mobile/maestro/2/flows/login.yaml", "android", hashlib.sha256(edited.encode()).hexdigest()))
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(git(self.root, "show", "deep-qa/%s:.maestro/deep-qa/login.yaml" % RUN), edited)
        self.report(3, login="ERROR")                                                # a newer failure: the flow is no longer copied
        self.assertNotIn(".maestro/deep-qa/login.yaml", self.dsts())

    def test_a_copy_that_changes_between_the_check_and_the_write_is_refused(self):
        plan = codify.plan(self.root, RUN)
        kept = self.run_dir / "mobile/maestro/1/flows/login.yaml"
        kept.write_text(LOGIN.replace("Welcome", "Elsewhere"))
        with self.assertRaises(codify.Exit) as raised:
            codify._read_sources(self.run_dir, plan["files"])
        self.assertEqual(raised.exception.code, 4)
        self.assertIn("changed after it was checked", raised.exception.message)

    def test_the_check_reads_a_private_copy_of_what_the_run_kept_not_a_file_of_the_run_folder(self):
        seen = []

        def reader(path):
            top = path.parent.parent if path.parent.name == "helpers" else path.parent
            seen.append((str(path), oct(os.stat(str(top)).st_mode & 0o777)))
            return self.docs[path.name]
        with mock.patch.object(codify, "FLOW_READ", reader):
            codify.plan(self.root, RUN)
        self.assertEqual(sorted(os.path.basename(p) for p, _mode in seen), ["checkout.yaml", "enter.yaml", "legacy.yaml", "login.yaml"])
        for path, mode in seen:
            self.assertNotIn(str(self.run_dir), path)                              # a private folder, mode 0700
            self.assertEqual(mode, "0o700")

    def test_a_missing_linked_or_oversized_copy_is_refused(self):
        kept = self.run_dir / "mobile/maestro/1/flows"
        shutil.rmtree(str(kept))
        self.assertIn("kept no copy", self.refusal("login"))
        self.keep(1)
        outside = self.root / "outside.yaml"
        outside.write_text(LOGIN)
        (kept / "login.yaml").unlink()
        (kept / "login.yaml").symlink_to(outside)
        self.assertIn("kept no copy", self.refusal("login"))
        (kept / "login.yaml").unlink()
        (kept / "login.yaml").write_text(LOGIN + "# " + "x" * maestro_cmd.FLOW_LIMIT + "\n")
        self.assertNotIn(".maestro/deep-qa/login.yaml", self.dsts())
        self.assertTrue(self.refusal("login"))
        self.keep(1)
        (kept / "helpers/enter.yaml").unlink()                                       # a subflow kept as a link leads nowhere
        (kept / "helpers/enter.yaml").symlink_to(self.root / "outside.yaml")
        self.assertTrue(self.refusal("checkout"))
        self.keep(1)
        shutil.rmtree(str(kept))
        kept.symlink_to(self.run_dir / "mobile/flows")                                # the whole folder of copies is a link
        self.assertIn("kept no copy", self.refusal("login"))
        self.assertEqual(self.dsts(), [])

    def test_nothing_to_codify_names_every_source(self):
        self.report(1, login="ERROR", checkout="ERROR", legacy="ERROR")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("Maestro", self.err)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- plan 5, task 12: bats regression files from CLI runs and terminal sessions

import unicodedata  # noqa: E402
import provision  # noqa: E402
import cli_results  # noqa: E402
import tui_cmd  # noqa: E402
from test_cli_discover import scope_text  # noqa: E402

BATS_RUN = "20261204-101500-abcd"


def run_record(n, argv, exit_code=0, expect=0, stdout="", **extra):
    base = {"schema": cli_results.RUN_SCHEMA, "n": n, "target": "cli:shopctl", "argv": list(argv), "kind": "example", "input": "benign", "class": "mutate", "group": "g%d" % n, "attempt": 1,
            "status": "ok", "why": "", "exit": exit_code, "signal": None, "timed_out": False, "timeout": 20, "seconds": 0.1, "expect": expect, "stdout": stdout, "stderr": "", "counts": {},
            "input_counts": {}, "raw_sha256": {"stdout": "0" * 64, "stderr": "0" * 64}, "truncated": {"stdout": False, "stderr": False}, "stdin_sha256": None}
    base.update(extra)
    return base


def bats_lock_pins():
    tools = provision.load_lock()["tools"]
    return {name: (tools[name]["version"], tools[name]["commit"]) for name in ("bats", "bats-support", "bats-assert")}


def preprocessed(text):
    """What `bats` does to a file before bash reads it, as far as the syntax goes: `@test "name" {` is the head of a function. Only a line that STARTS with `@test` is one, as in bats-preprocess."""
    return "".join(re.sub(r'^\s*@test\s+".*"\s*\{\s*$', "bats_test() {", line) if re.match(r"\s*@test\b", line) else line for line in text.splitlines(True))


def parses_with_bash_n(test, text):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "x.sh"
        path.write_text(preprocessed(text))
        done = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)                       # `-n`: parse, never run
        test.assertEqual(done.returncode, 0, done.stderr)


class BatsCodify(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/.gitignore": "*\n!.gitignore\n!scope.yml\n", ".deep-qa/scope.yml": scope_text(binary=True), "dist/shopctl": "#!/bin/sh\n", "README.md": "x\n"})
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "init")
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "cli/runs").mkdir(parents=True)
        confirm_scope(self.root, RUN)
        self.calls = []
        self.out = self.err = ""
        self.token = None

    def records(self, *records):
        for record in records:
            (self.run_dir / "cli/runs" / ("%d.json" % record["n"])).write_text(json.dumps(record))

    def result(self, number, files):
        """A `cli_cmd.py regress` result: `files` is `{name: (sha256, passed)}`."""
        folder = self.run_dir / "cli/bats" / str(number)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "result.json").write_text(json.dumps({"schema": "deep-qa/cli-bats@1", "n": number, "status": "ok", "complete": True, "files": {
            name: {"sha256": sha, "tests": 1, "failed": 0 if ok else 1, "skipped": 0, "passed": ok} for name, (sha, ok) in files.items()}}))

    def staged(self):
        return {p.name: p for p in sorted((self.run_dir / "cli/bats/candidates").glob("*.bats"))} if (self.run_dir / "cli/bats/candidates").is_dir() else {}

    def sha(self, name):
        return hashlib.sha256(self.staged()[name].read_bytes()).hexdigest()

    def main(self, *args):
        real = codify.RUNNER

        def spy(argv, **kw):
            self.calls.append(list(argv))
            return (0, "", "") if any(str(a).endswith("qa_guard.py") for a in argv) else real(argv, **kw)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(codify, "RUNNER", spy), mock.patch.dict(os.environ, GIT_ENV), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = codify.main(["--root", str(self.root), *args])
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def test_codify_writes_a_bats_file_only_for_a_run_whose_expectation_held(self):
        self.records(run_record(1, ["config", "get", "name"], 0, 0, "shop-1\n"), run_record(2, ["status"], 2, 0, "", status="ok"),          # exits 2, expected 0: it failed
                     run_record(3, ["serve"], 0, None), run_record(4, ["--version"], 0, 0, "shopctl 1.2.0\n", input="unknown"),             # no expectation, and an input that is not known to be benign
                     run_record(5, ["hang"], 124, 0, status="timeout", timed_out=True), run_record(6, ["help"], 0, 0, status="refused"),
                     run_record(7, ["flaky"], 0, 0), run_record(8, ["flaky"], 1, 0), run_record(9, ["fails"], 3, 3, "", stderr="no\n"))
        plan = codify.plan(self.root, RUN)
        names = {c["name"] for c in plan["bats"]["candidates"]}
        self.assertEqual(len(names), 2, names)                                                                                      # `config get name` and `fails`: the two whose expectation held every time
        self.assertEqual(plan["files"], [])                                                                                         # and none is a file yet: nothing has run them
        self.assertEqual(plan["bats"]["passed"], [])
        self.assertTrue(all(n["reason"].startswith("no `cli_cmd.py regress` run") for n in plan["bats"]["not_passed"]))
        first = next(name for name in names if "config" in self.staged()[name].read_text())
        text = self.staged()[first].read_text()
        self.assertIn("run --separate-stderr -- \"${QA_PROGRAM[@]}\" 'config' 'get' 'name'", text)
        self.assertIn("assert_success", text)
        self.assertIn("assert_output -- 'shop-1'", text)
        failing = next(name for name in names if name != first)
        self.assertIn("assert_failure 3", self.staged()[failing].read_text())
        self.assertNotIn("assert_output", self.staged()[failing].read_text())                                                       # no output was printed: none is asserted
        for name in names:
            parses_with_bash_n(self, self.staged()[name].read_text())
        # a run that passed makes the file part of the plan, with the dev dependencies; one that failed does not
        self.result(1, {first: (self.sha(first), True), failing: (self.sha(failing), False)})
        plan = codify.plan(self.root, RUN)
        self.assertEqual([f["dst"] for f in copied(plan)], ["tests/bats/deep-qa/" + first])
        self.assertEqual([f["src"] for f in copied(plan)], ["cli/bats/candidates/" + first])
        self.assertEqual(plan["bats"]["passed"], [first])
        self.assertIn("did not pass", plan["bats"]["not_passed"][0]["reason"])
        self.assertEqual(set(plan["dev_dependencies"]), {"bats-core", "bats-support", "bats-assert"})
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(self.committed(), ["tests/bats/deep-qa/" + first])
        self.assertEqual(git(self.root, "show", "deep-qa/%s:tests/bats/deep-qa/%s" % (RUN, first)), text)                           # the bytes that ran are the bytes committed
        ledger = [json.loads(c[c.index("--detail") + 1]) for c in self.calls if "ledger" in c]
        self.assertEqual([d["path"] for d in ledger], ["tests/bats/deep-qa/" + first])
        self.assertEqual([c[c.index("--surface") + 1] for c in self.calls if "ledger" in c], ["cli"])

    def committed(self):
        return without_companions(sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split()))

    def test_a_pulled_run_gets_its_passed_bats_file_without_one_byte_written_into_the_copy(self):          # C6
        self.records(run_record(1, ["config", "get", "name"], 0, 0, "shop-1\n"))
        codify.plan(self.root, RUN)                                                                                              # what the lease's own plan staged
        name = next(iter(self.staged()))
        text = self.staged()[name].read_text()
        self.result(1, {name: (self.sha(name), True)})
        shutil.rmtree(str(self.run_dir / "cli/bats/candidates"))                                                                 # a copy that was pulled before anything was staged
        pulled = self.root / ".deep-qa/remote/lease-1/runs" / (RUN + ".2")
        pulled.parent.mkdir(parents=True)
        shutil.copytree(str(self.run_dir), str(pulled))
        shutil.rmtree(str(self.run_dir))
        before = tree_state(pulled)
        self.assertEqual(self.main("write", "--run", RUN, "--dir", str(pulled), "--yes"), 0, self.err)
        self.assertEqual(tree_state(pulled), before)
        self.assertFalse((pulled / "cli/bats/candidates").exists())
        self.assertEqual(git(self.root, "show", "deep-qa/%s:tests/bats/deep-qa/%s" % (RUN, name)), text)

    def test_a_file_edited_after_its_run_or_a_newest_result_that_cannot_be_read_is_not_copied(self):
        self.records(run_record(1, ["status"], 0, 0, "ok\n"))
        codify.plan(self.root, RUN)
        name = next(iter(self.staged()))
        self.result(1, {name: (self.sha(name), True)})
        self.assertEqual(len(copied(codify.plan(self.root, RUN))), 1)
        self.result(2, {name: ("0" * 64, True)})                                                                                    # the newest result ran another file
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["files"], [])
        self.assertIn("edited since its run", plan["bats"]["not_passed"][0]["reason"])
        self.result(3, {name: (self.sha(name), True)})                                                                              # the newest again passes it
        self.assertEqual(len(copied(codify.plan(self.root, RUN))), 1)
        (self.run_dir / "cli/bats/4").mkdir()
        (self.run_dir / "cli/bats/4/result.json").write_text("{broken")                                                              # the newest cannot be read: an older pass does not decide
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["files"], [])
        self.assertTrue(any("could not be read" in n for n in plan["bats"]["notes"]))
        (self.run_dir / "cli/bats/4/result.json").write_text(json.dumps({"schema": "deep-qa/cli-bats@1", "status": "failed", "files": {name: {"sha256": self.sha(name), "passed": True}}}))
        self.assertEqual(codify.plan(self.root, RUN)["files"], [])                                                                  # a run that did not finish passes nothing, whatever its rows say
        linked = self.run_dir / "cli/bats/5"
        linked.mkdir()
        (linked / "result.json").symlink_to(self.root / "README.md")                                                                 # a linked result is not read
        self.assertEqual(codify.plan(self.root, RUN)["files"], [])

    def test_the_bats_file_masks_values_and_prints_the_pinned_dependencies(self):
        pins = bats_lock_pins()
        secret = "ab12cd34" + "ef56gh78ij90kl"                                                                                    # joined here: a value after a secret-sounding name
        self.records(run_record(1, ["whoami"], 0, 0, "token=%s\n" % secret), run_record(2, ["login", "--password=%s" % secret], 0, 0, "ok\n"), run_record(3, ["version"], 0, 0, "1.2.3\n"))
        plan = codify.plan(self.root, RUN)
        texts = {n: p.read_text() for n, p in self.staged().items()}
        self.assertEqual(len(texts), 2, [d for d in plan["bats"]["dropped"]])                                                       # the run with the secret in its ARGV is dropped
        self.assertTrue(any("looks like a secret" in d["reason"] for d in plan["bats"]["dropped"]))
        whoami = next(t for t in texts.values() if "'whoami'" in t)
        self.assertNotIn("assert_output", whoami)                                                                                    # the secret in the OUTPUT only drops the assertion: the exit code is still asserted
        self.assertIn("assert_success", whoami)
        self.assertIn("assert_output -- '1.2.3'", next(t for t in texts.values() if "'version'" in t))
        for text in texts.values():
            self.assertNotIn(secret, text)
            self.assertNotIn("***", text)
            for tool, (version, commit) in pins.items():
                self.assertIn("v%s at %s" % (version, commit), text)                                                                 # the pinned dependencies, printed
            for prefix in ("eb7f42f8", "24a72e14", "f1e9280e"):                                                                      # the commits the brief names
                self.assertIn(prefix, text)
            self.assertIn("bats_load_library bats-support", text)
            self.assertIn("bats_load_library bats-assert", text)
            self.assertIn("BATS_LIB_PATH", text)
            self.assertNotIn("source ", text)                                                                                        # nothing is vendored or sourced from a path of the project
        self.assertEqual(set(bats_lock_pins()), {"bats", "bats-support", "bats-assert"})
        # the values come from the lock, not from this module: another pin gives another text
        lock = provision.load_lock()
        lock["tools"]["bats"]["commit"] = "1" * 40
        with mock.patch.object(provision, "load_lock", lambda *a, **k: lock):
            self.assertIn("1" * 40, codify.bats_text({"kind": "cli", "name": "cli-x", "run": RUN, "program": ["p"], "argv": [], "expect": 0}))
        lock["tools"]["bats"]["commit"] = "zz"
        with mock.patch.object(provision, "load_lock", lambda *a, **k: lock):
            with self.assertRaises(ValueError):
                codify.bats_text({"kind": "cli", "name": "cli-x", "run": RUN, "program": ["p"], "argv": [], "expect": 0})
        self.result(1, {n: (self.sha(n), True) for n in texts})
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)                                                    # the whole write check (`_read_sources`) accepts the files

    def test_codify_destination_is_dot_bats_deep_qa_and_no_link_or_dotdot_is_followed(self):
        self.records(run_record(1, ["status"], 0, 0, "ok\n"))
        codify.plan(self.root, RUN)
        name = next(iter(self.staged()))
        self.result(1, {name: (self.sha(name), True)})
        plan = codify.plan(self.root, RUN)
        self.assertEqual([f["dst"] for f in copied(plan)], ["tests/bats/deep-qa/%s" % name])
        self.assertEqual(codify.BATS_DIR, "tests/bats/deep-qa")
        for hostile in ("../x.bats", "a/../b.bats", "a/b.bats", ".bats", "x y.bats", "x\n.bats", "x;y.bats", "x\x00.bats"):
            with self.assertRaises(ValueError, msg=hostile):
                codify.bats_text({"kind": "cli", "name": hostile, "run": RUN, "program": ["p"], "argv": [], "expect": 0})
        # a result row for a name that is not a plain file name is never matched, so nothing it names is copied
        self.result(2, {"../../x.bats": ("0" * 64, True), name: (self.sha(name), True)})
        self.assertEqual([f["dst"] for f in copied(codify.plan(self.root, RUN))], ["tests/bats/deep-qa/%s" % name])
        # a candidate folder that is a link is refused, and nothing is written through it
        elsewhere = make_project(self, {})
        shutil.rmtree(str(self.run_dir / "cli/bats/candidates"))
        (self.run_dir / "cli/bats/candidates").symlink_to(elsewhere)
        with self.assertRaises(Exception):
            codify.plan(self.root, RUN)
        self.assertEqual(list(elsewhere.iterdir()), [])
        (self.run_dir / "cli/bats/candidates").unlink()
        # a staged file that is a link is not read at write time
        codify.plan(self.root, RUN)
        target = self.run_dir / "cli/bats/candidates" / name
        real = target.read_bytes()
        target.unlink()
        (self.root / "outside.bats").write_bytes(real)
        target.symlink_to(self.root / "outside.bats")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)                                                              # `plan` re-stages the file; a link in its place is refused, not followed
        self.assertFalse(self.branch_exists())
        # a project that already has the destination, or a tracked link in its way, is refused
        target.unlink()
        codify.plan(self.root, RUN)
        (self.root / "tests/bats").mkdir(parents=True)
        os.symlink(self.root / "elsewhere", self.root / "tests/bats/deep-qa")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "a link")
        self.assertIn(self.main("write", "--run", RUN, "--yes"), (1, 4))
        self.assertFalse((self.root / "elsewhere").exists())

    def branch_exists(self):
        return bool(git(self.root, "branch", "--list", "deep-qa/" + RUN).strip())

    def session(self, driver="tui-test", steps=None, complete=True, exit_code=None):
        steps = steps if steps is not None else [("expect-text", "Welcome"), ("type", "q"), ("press", "Enter"), ("wait-exit", None), ("expect-exit", "0")]
        folder = self.run_dir / "cli/tui"
        (folder / "steps").mkdir(parents=True, exist_ok=True)
        (folder / "session.json").write_text(json.dumps({"schema": cli_results.SESSION_SCHEMA, "target": "cli:shopctl", "driver": driver, "state": "down", "program": ["shopctl", "ui"], "steps": len(steps),
                                                         "complete": complete, "counts": {}, "input_counts": {}, "exit": exit_code}))
        for n, (action, value) in enumerate(steps, 1):
            status = "ok"
            if isinstance(value, tuple):
                action, value, status = action, value[0], value[1]
            (folder / "steps" / ("%d.json" % n)).write_text(json.dumps({"schema": tui_cmd.STEP_SCHEMA, "n": n, "action": action, "value": value, "status": status, "why": "", "exit": 0, "counts": {}}))

    def test_a_tui_case_becomes_bats_calling_the_tui_test_cli(self):
        self.session()
        plan = codify.plan(self.root, RUN)
        (name,) = [c["name"] for c in plan["bats"]["candidates"] if c["kind"] == "tui"]
        text = self.staged()[name].read_text()
        parses_with_bash_n(self, text)
        self.assertIn("QA_PROGRAM=('shopctl' 'ui')", text)
        self.assertIn('TUI_TEST="${TUI_TEST:-tui-test}"', text)
        # every step is the command the driver's own table spells, one word at a time
        session = re.search(r"'--session' '([^']+)'", text).group(1)
        for kind, values in (("expect_text", ["Welcome"]), ("type", ["q"]), ("press", ["Enter"]), ("wait_exit", []), ("close", [])):
            words = tui_cmd.tui_words(kind, *values, session=session, timeout_ms=30000 if kind in ("expect_text", "wait_exit") else None)
            if kind == "close":
                self.assertIn(" ".join("'%s'" % w for w in words), text)                                                       # `teardown` closes the session
            else:
                self.assertIn('run "$TUI_TEST" ' + " ".join("'%s'" % w for w in words), text, kind)
        # `expect-exit 0` waits for the exit and then reads `state`: the code of a `run` session is in `state`, `expect exit-code` fails for it (recorded live)
        self.assertIn("assert_output --regexp '\"exited\":0[,}]'", text)
        self.assertNotIn("exit-code", text)
        # `tui-test run` returns: the file starts it with a plain bats `run`, with the guard before the program words, and no background job is left to hold bats' descriptor 3
        self.assertRegex(text, r"(?m)^  run \"\$TUI_TEST\" '--session' '[^']+' 'run' '--cols' '120' '--rows' '40' '--' \"\$\{QA_PROGRAM\[@\]\}\"$")
        self.assertNotIn("3>&-", text)
        self.assertNotIn("QA_TUI_PID", text)
        # behaviour, with the generated lines themselves: `teardown` closes the session even when no step ran
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "calls.log"
            fake = Path(folder) / "fake-tui"
            fake.write_text("#!/bin/sh\necho \"$@\" >> %s\n" % log)
            fake.chmod(0o755)
            teardown = text[text.index("teardown() {"):text.index("}\n", text.index("teardown() {") + 40) + 2]
            script = "TUI_TEST=%s\n%s\nteardown\necho DONE\n" % (fake, teardown)
            done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
            self.assertEqual((done.stdout.split(), done.returncode), (["DONE"], 0), done.stderr)
            self.assertEqual(log.read_text().split(), ["--session", session, "close", "--json"])
        # the words come from TUI_COMMANDS: change the table and the file changes
        table = dict(tui_cmd.TUI_COMMANDS, type=("send",))
        with mock.patch.object(tui_cmd, "TUI_COMMANDS", table):
            changed = codify.bats_text({"kind": "tui", "name": name, "session": session, "run": RUN, "program": ["shopctl", "ui"], "steps": [{"action": "type", "value": "q"}]})
        self.assertIn("'send' '--json' '--' 'q'", changed)
        self.assertNotIn("'type' 'q'", changed)
        self.assertNotIn("tape", text)                                                                                              # a tape runs shell commands: never written
        # a session that did not pass, a tmux session, a crash and a missing step file have no bats file
        for label, kwargs in (("tmux", dict(driver="tmux")), ("incomplete", dict(complete=False)), ("crash", dict(exit_code={"code": 139, "signal": 11, "expected": False, "tail": ""})),
                              ("failed step", dict(steps=[("type", ("q", "failed"))]))):
            shutil.rmtree(str(self.run_dir / "cli/tui"))
            self.session(**kwargs)
            plan = codify.plan(self.root, RUN)
            self.assertEqual([c for c in plan["bats"]["candidates"] if c["kind"] == "tui"], [], label)
            self.assertTrue(plan["bats"]["notes"], label)
        shutil.rmtree(str(self.run_dir / "cli/tui"))
        self.session()
        (self.run_dir / "cli/tui/steps/3.json").unlink()
        self.assertEqual([c for c in codify.plan(self.root, RUN)["bats"]["candidates"] if c["kind"] == "tui"], [])

    def test_an_expect_exit_step_passes_on_that_code_and_on_no_other_that_shares_its_digits(self):
        import shlex
        import subprocess as sp
        def state(code):                                                                                   # the compact answer of `tui-test state --json` (sorted keys, no spaces), recorded live
            return json.dumps({"ok": True, "data": {"cwd": None, "exit_signal": None, "exited": code, "last_command": None}}, separators=(",", ":"), sort_keys=True)
        for expected in (0, 1, 2, 127, 255):
            text = codify.bats_text({"kind": "tui", "name": "tui-x", "session": "qa-1", "run": RUN, "program": ["shopctl", "ui"], "steps": [{"action": "expect-exit", "value": str(expected)}]})
            line = next(l for l in text.splitlines() if "assert_output" in l)
            regexp = shlex.split(line.strip())[-1]
            for found in (0, 1, 2, 10, 11, 12, 19, 20, 100, 126, 127, 128, 255, None):
                seen = sp.run(["bash", "-c", '[[ "$1" =~ $2 ]]', "x", state(found), regexp], capture_output=True).returncode == 0                 # bats-assert's --regexp is bash's `=~`
                self.assertEqual(seen, found == expected, (expected, found, regexp))
        self.assertEqual(sp.run(["bash", "-c", '[[ "$1" =~ $2 ]]', "x", '{"data":{"exited":1}}', '"exited":1[,}]'], capture_output=True).returncode, 0)     # the closing brace, when `exited` is the last key
        self.assertNotIn("--partial '\"exited\"", codify.bats_text({"kind": "tui", "name": "tui-x", "session": "qa-1", "run": RUN, "program": ["shopctl"], "steps": [{"action": "expect-exit", "value": "1"}]}))

    def hostile_values(self):
        """Hostile values built from fragments at run time (nothing is stored whole): a command substitution, a backtick, a separator, a pipe, `&&`, a newline then a command, a quote, a double quote,
        a backslash, a parameter expansion, a leading dash."""
        sub = "$" + "(" + "id" + ")"                                                                                                # joined here
        tick = "`" + "id" + "`"
        return {"substitution": "a" + sub + "b", "backtick": "x" + tick, "semicolon": "a;b", "pipe": "a|b", "and": "a&&b", "quote": "it's", "double": 'say "hi"', "backslash": "a\\b\\",
                "expansion": "${" + "HOME}", "dash": "--x=" + sub, "percent": "%s%n", "bang": "!!", "glob": "*?[", "hash": "# not a comment", "tilde": "~root", "at": "@test \"x\" {",
                "closing": "}", "end": "'; " + "id" + " #", "unicode": "café ☃"}

    def bad_values(self):
        return {"nul": "a\x00b", "newline": "a\nb", "cr": "a\rb", "crlf": "a\r\nb", "tab": "a\tb", "vt": "a\x0bb", "ff": "a\x0cb", "esc": "a\x1b[31mb", "del": "a\x7fb", "line sep": "a\u2028b",
                "para sep": "a\u2029b", "nel": "a\x85b", "zero width": "a\u200bb", "bidi": "a\u202eb", "tag": "a\U000e0041b", "bom": "\ufeffa", "surrogate": "a\ud800b", "private": "ab", "long": "x" * 2001}

    def test_hostile_values_are_written_as_single_quoted_words_that_read_back_exactly_and_never_run(self):
        hostile = self.hostile_values()
        words = list(hostile.values())
        for case in ({"kind": "cli", "name": "cli-x", "run": RUN, "program": ["shopctl"] + words[:2], "argv": words, "expect": 3, "stdout": "out " + words[0], "stdout_mode": "exact"},
                     {"kind": "cli", "name": "cli-y", "run": RUN, "program": ["shopctl"], "argv": words, "expect": 0, "stdout": words[1], "stdout_mode": "partial"},
                     {"kind": "tui", "name": "tui-x", "session": "qa-1", "run": RUN, "program": ["shopctl"] + words, "steps": [{"action": "type", "value": w} for w in words] + [{"action": "expect-text", "value": words[2]}]}):
            text = codify.bats_text(case)
            parses_with_bash_n(self, text)                                                                                          # `bash -n` only: a hostile file is parsed, never run
            tests = [l for l in text.splitlines() if re.match(r"\s*@test\b", l)]
            self.assertEqual(len(tests), 1, tests)                                                                                  # no value starts a line of its own that bats would read as a test
            self.assertEqual(len([l for l in text.splitlines() if l.startswith("QA_PROGRAM=")]), 1)
            commands = [l for l in text.splitlines() if l.lstrip().startswith(("run ", "assert_output", "QA_PROGRAM"))]
            import shlex
            if case["kind"] == "cli":
                line = next(l for l in commands if l.lstrip().startswith("run "))
                parts = shlex.split(line.strip().replace('"${QA_PROGRAM[@]}"', "QAPROGRAM"))
                self.assertEqual(parts[:4], ["run", "--separate-stderr", "--", "QAPROGRAM"])
                self.assertEqual(parts[4:], case["argv"])                                                                           # every argv word reads back EXACTLY: it is one word of data
                out = next(l for l in commands if l.lstrip().startswith("assert_output"))
                self.assertEqual(shlex.split(out.strip())[-1], case["stdout"])
            program = shlex.split(next(l for l in commands if l.startswith("QA_PROGRAM=")).split("=", 1)[1].strip("()"))
            self.assertEqual(program, case["program"])
            if case["kind"] == "tui":
                typed = [shlex.split(l.strip())[-1] for l in text.splitlines() if "'type'" in l]               # the value is the last word, after the `--` guard
                self.assertEqual(typed, words)
            # the title of a test is plain words or the name, never a value of the program
            title = next(l for l in text.splitlines() if l.startswith("@test"))
            self.assertRegex(title, r'^@test "[A-Za-z0-9._: -]+" \{$')

    def test_a_value_that_cannot_be_written_safely_drops_the_case_and_leaves_a_note(self):
        for label, value in self.bad_values().items():
            for field in ("argv", "program", "step"):
                case = {"kind": "cli", "name": "cli-x", "run": RUN, "program": ["shopctl"], "argv": ["ok"], "expect": 0}
                if field == "argv":
                    case["argv"] = ["ok", value]
                elif field == "program":
                    case["program"] = ["shopctl", value]
                else:
                    case = {"kind": "tui", "name": "tui-x", "session": "qa-1", "run": RUN, "program": ["shopctl"], "steps": [{"action": "type", "value": value}]}
                with self.assertRaises(ValueError, msg=(label, field)):
                    codify.bats_text(case)
            with self.assertRaises(ValueError, msg=label):                                                                          # the expected output too, when it is asked for
                codify.bats_text({"kind": "cli", "name": "cli-x", "run": RUN, "program": ["shopctl"], "argv": [], "expect": 0, "stdout": value, "stdout_mode": "exact"})
            with self.assertRaises(ValueError, msg=label):
                codify.shell_word(value)
        for first in ("-x", "", "--help"):
            with self.assertRaises(ValueError):
                codify.bats_text({"kind": "cli", "name": "cli-x", "run": RUN, "program": [first], "argv": [], "expect": 0})
        for bad_run in ("x", "20261204-101500-ABCD", RUN + "\n# x", "../x"):
            with self.assertRaises(ValueError, msg=bad_run):
                codify.bats_text({"kind": "cli", "name": "cli-x", "run": bad_run, "program": ["p"], "argv": [], "expect": 0})
        for case in ({"kind": "cli", "name": "cli-x", "run": RUN, "program": ["p"], "argv": [], "expect": 123}, {"kind": "cli", "name": "cli-x", "run": RUN, "program": ["p"], "argv": [], "expect": True},
                     {"kind": "cli", "name": "cli-x", "run": RUN, "program": ["p"], "argv": [], "expect": 0, "stdout": "x", "stdout_mode": "regex"}, {"kind": "tui", "name": "t", "session": "s", "run": RUN, "program": ["p"], "steps": []},
                     {"kind": "tui", "name": "t", "session": "s;x", "run": RUN, "program": ["p"], "steps": [{"action": "wait-exit"}]}, {"kind": "tui", "name": "t", "session": "s", "run": RUN, "program": ["p"],
                                                                                                                              "steps": [{"action": "tape", "value": "x"}]}, {"kind": "x"}, "text"):
            with self.assertRaises(ValueError, msg=case):
                codify.bats_text(case)
        # through `plan`: an argv word the file cannot hold drops that case with a reason, and the others stay
        self.records(run_record(1, ["status"], 0, 0, "ok\n"), run_record(2, ["echo", "a\tb"], 0, 0, "x\n"), run_record(3, ["echo", "a\u2028b"], 0, 0, "x\n"))
        plan = codify.plan(self.root, RUN)
        self.assertEqual(len(plan["bats"]["candidates"]), 1)
        self.assertEqual(len(plan["bats"]["dropped"]), 2)
        self.assertTrue(all("character" in d["reason"] for d in plan["bats"]["dropped"]))
        # an output with a newline cannot be one word: the assertion is dropped (or only its first line is asserted), the case stays
        self.records(run_record(4, ["list"], 0, 0, "first line\nsecond\n"), run_record(5, ["tabbed"], 0, 0, "a\tb\n"))
        plan = codify.plan(self.root, RUN)
        texts = {p.name: p.read_text() for p in self.staged().values()}
        listing = next(t for t in texts.values() if "'list'" in t)
        self.assertIn("assert_output --partial -- 'first line'", listing)
        tabbed = next(t for t in texts.values() if "'tabbed'" in t)
        self.assertNotIn("assert_output", tabbed)
        self.assertTrue(any("only the exit code is asserted" in n for n in plan["bats"]["notes"]))

    def test_a_command_that_printed_different_output_in_different_runs_has_no_file_and_a_note(self):
        self.records(run_record(1, ["date"], 0, 0, "monday\n"), run_record(2, ["date"], 0, 0, "tuesday\n"), run_record(3, ["status"], 0, 0, "ok\n"), run_record(4, ["status"], 0, 0, "ok\n"))
        plan = codify.plan(self.root, RUN)
        texts = [p.read_text() for p in self.staged().values()]
        self.assertEqual(len(texts), 1)                                                                                             # `status` printed the same twice: a case; `date` did not: no case
        self.assertIn("'status'", texts[0])
        self.assertIn("assert_output -- 'ok'", texts[0])
        self.assertTrue(any("`date` printed different output" in n for n in plan["bats"]["notes"]))
        self.records(run_record(2, ["date"], 0, 0, "monday\n"))                                                                    # the same output in both runs: it is a case again
        self.assertEqual(len(codify.plan(self.root, RUN)["bats"]["candidates"]), 2)

    def test_a_cli_run_made_with_env_or_workdir_is_not_a_regression_case(self):
        self.records(run_record(1, ["sync"], 0, 0, "done\n", env={"API_URL": "http://web:8080"}), run_record(2, ["pull"], 0, 0, "done\n", workdir="/project"),
                     run_record(3, ["status"], 0, 0, "ok\n"), run_record(4, ["sync", "--dry-run"], 0, 0, "ok\n"))
        plan = codify.plan(self.root, RUN)
        texts = [p.read_text() for p in self.staged().values()]
        self.assertEqual(len(texts), 2)                                                                                             # `status` and `sync --dry-run`: run without them
        self.assertTrue(any("'status'" in t for t in texts))
        self.assertTrue(any("'sync' '--dry-run'" in t for t in texts))
        self.assertTrue(any("`sync` was run with --env or --workdir: no regression file" in n for n in plan["bats"]["notes"]), plan["bats"]["notes"])
        self.assertTrue(any("`pull` was run with --env or --workdir: no regression file" in n for n in plan["bats"]["notes"]), plan["bats"]["notes"])
        self.records(run_record(5, ["sync"], 0, 0, "done\n"))                                                                      # the same words once more without them: still no case, one run had them
        self.assertEqual(len(codify.plan(self.root, RUN)["bats"]["candidates"]), 2)

    def test_a_nothing_to_codify_run_names_the_staged_bats_files(self):
        self.records(run_record(1, ["status"], 0, 0, "ok\n"))
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("bats", self.err)
        self.assertIn("cli_cmd.py regress", self.err)
        self.assertFalse(self.branch_exists())

    def test_a_run_with_no_cli_folder_has_an_empty_bats_section_and_a_scope_is_not_needed(self):
        shutil.rmtree(str(self.run_dir / "cli"))
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["bats"], {"candidates": [], "passed": [], "not_passed": [], "dropped": [], "notes": [], "staged": "cli/bats/candidates"})
        self.assertFalse((self.run_dir / "cli").exists())                                                                           # planning makes nothing for a run that has no CLI part
        (self.run_dir / "cli/runs").mkdir(parents=True)
        (self.root / ".deep-qa/scope.yml").unlink()
        self.records(run_record(1, ["status"], 0, 0, "ok\n"))
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["bats"]["candidates"], [])
        self.assertTrue(any("is not known" in n for n in plan["bats"]["notes"]))                                                   # no scope: the program is unknown, so nothing is written, and it says so

    def test_the_staged_candidates_follow_the_plan_and_an_old_file_is_removed(self):
        self.records(run_record(1, ["status"], 0, 0, "ok\n"), run_record(2, ["version"], 0, 0, "1\n"))
        codify.plan(self.root, RUN)
        self.assertEqual(len(self.staged()), 2)
        (self.run_dir / "cli/runs/2.json").unlink()
        codify.plan(self.root, RUN)
        self.assertEqual(len(self.staged()), 1)
        again = {n: p.read_bytes() for n, p in self.staged().items()}
        codify.plan(self.root, RUN)
        self.assertEqual({n: p.read_bytes() for n, p in self.staged().items()}, again)                                              # the same plan gives the same bytes: a result keeps matching its file


# ---------------------------------------------------------------- plan 5, task 14: Telegram framework seam tests

class TelegramCodify(unittest.TestCase):
    """`codify.py` copies a generated seam test into the project's own test folder only when the newest `tg_cmd.py seams` result that names it says it passed and the text regenerated now from the values
    of that run is the text that ran. Nothing is vendored: the dev dependency is printed."""

    def setUp(self):
        import tg_gen
        self.tg = tg_gen
        self.root = make_project(self, {".deep-qa/.gitignore": "*\n!.gitignore\n!scope.yml\n", "README.md": "x\n"})
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "init")
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "telegram/seams").mkdir(parents=True)
        self.calls = []
        self.err = self.out = ""

    def result(self, number, framework="grammy", cases=("handler-smoke",), passed=True, status="ok", values=None, **mutate):
        """A `tg_cmd.py seams` result for the files of `cases`, with the SHA-256 of what `tg_gen` generates from `values` now."""
        files = {}
        for case in cases:
            built = self.tg.build(framework, case, values)
            (name, text), = built.files.items()
            files[name] = {"case": case, "class": "bot", "sha256": hashlib.sha256(text.encode()).hexdigest(), "passed": passed, "tests": {}}
        document = {"schema": "deep-qa/tg-seams@1", "n": number, "framework": framework, "status": status, "complete": True, "files": files, "values": dict(built.values)}
        document.update(mutate)
        folder = self.run_dir / "telegram/seams" / str(number)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "result.json").write_text(json.dumps(document))
        return list(files)

    def main(self, *args):
        real = codify.RUNNER

        def spy(argv, **kw):
            self.calls.append(list(argv))
            return (0, "", "") if any(str(a).endswith("qa_guard.py") for a in argv) else real(argv, **kw)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(codify, "RUNNER", spy), mock.patch.dict(os.environ, GIT_ENV), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = codify.main(["--root", str(self.root), *args])
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def test_a_pulled_run_gets_its_passed_seam_file_without_one_byte_written_into_the_copy(self):          # C6
        (ts,) = self.result(1, "grammy", ("handler-smoke",))
        pulled = self.root / ".deep-qa/remote/lease-1/runs" / RUN
        pulled.parent.mkdir(parents=True)
        shutil.copytree(str(self.run_dir), str(pulled))
        shutil.rmtree(str(self.run_dir))
        before = tree_state(pulled)
        self.assertEqual(self.main("write", "--run", RUN, "--dir", str(pulled), "--yes"), 0, self.err)
        self.assertEqual(tree_state(pulled), before)
        self.assertFalse((pulled / "telegram/codify").exists())
        self.assertEqual(git(self.root, "show", "deep-qa/%s:tests/deep-qa/%s" % (RUN, ts)), self.tg.generate("grammy", "handler-smoke")[ts])

    def test_a_passed_file_goes_into_the_projects_own_test_folder_with_the_dev_dependency_printed_and_nothing_vendored(self):
        (ts,) = self.result(1, "grammy", ("handler-smoke",))
        (py,) = self.result(2, "aiogram", ("stars-precheckout",))
        plan = codify.plan(self.root, RUN)
        self.assertEqual(sorted(f["dst"] for f in copied(plan)), ["tests/deep-qa/%s" % ts, "tests/deep_qa/%s" % py])
        self.assertEqual(plan["telegram"]["passed"], sorted((ts, py)))
        self.assertEqual(sorted(plan["dev_dependencies"]), ["node", "pytest"])                                                     # printed, never added
        for item in copied(plan):
            self.assertEqual(item["src"], "telegram/codify/" + item["dst"].rsplit("/", 1)[1])
            self.assertEqual(hashlib.sha256((self.run_dir / item["src"]).read_bytes()).hexdigest(), item["sha256"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        committed = sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split())
        self.assertEqual(without_companions(committed), ["tests/deep-qa/%s" % ts, "tests/deep_qa/%s" % py])                                              # only the tests: no package.json, no requirements, no copy of a framework
        self.assertEqual(git(self.root, "show", "deep-qa/%s:tests/deep-qa/%s" % (RUN, ts)), self.tg.generate("grammy", "handler-smoke")[ts])
        ledger = [c for c in self.calls if "ledger" in c]
        self.assertEqual(sorted(c[c.index("--surface") + 1] for c in ledger), ["telegram", "telegram"])
        self.assertFalse((self.root / "package.json").exists())
        self.assertFalse((self.root / "requirements.txt").exists())
        self.assertFalse((self.root / "tests").exists())                                                                           # the main worktree is untouched: the files are on the branch

    def test_a_file_that_did_not_pass_or_a_run_that_did_not_finish_is_not_copied_and_says_why(self):
        (name,) = self.result(1, passed=False)
        plan = codify.plan(self.root, RUN)
        self.assertEqual((plan["files"], plan["telegram"]["passed"]), ([], []))
        self.assertIn("did not pass", plan["telegram"]["not_passed"][0]["reason"])
        self.result(2, status="failed")
        self.assertIn("did not finish", codify.plan(self.root, RUN)["telegram"]["not_passed"][0]["reason"])
        self.result(3, status="timeout")
        self.assertEqual(codify.plan(self.root, RUN)["files"], [])
        self.result(4)                                                                                                            # the newest passes it
        self.assertEqual(len(copied(codify.plan(self.root, RUN))), 1)
        self.result(5, passed=False)                                                                                              # and the newest again does not: an older pass never decides
        self.assertEqual(codify.plan(self.root, RUN)["files"], [])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("no passed Telegram seam test", self.err)

    def test_a_file_whose_template_or_values_changed_since_its_run_is_not_the_file_that_passed(self):
        self.result(1, values={"start_text": "/hello"})
        self.assertEqual(len(copied(codify.plan(self.root, RUN))), 1)
        path = self.run_dir / "telegram/seams/1/result.json"
        document = json.loads(path.read_text())
        document["values"]["start_text"] = "/other"                                                                                # the values were edited after the run
        path.write_text(json.dumps(document))
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["files"], [])
        self.assertIn("edited since its run", plan["telegram"]["not_passed"][0]["reason"])
        self.result(2)
        with mock.patch.object(self.tg, "_template_text", lambda framework: (TGASSETS / "templates/grammy.test.ts.tmpl").read_text().replace("handler-answers", "handler-answered")):
            plan = codify.plan(self.root, RUN)                                                                                    # the template changed since the run
        self.assertEqual(plan["files"], [])
        self.assertIn("edited since its run", plan["telegram"]["not_passed"][0]["reason"])
        document = json.loads((self.run_dir / "telegram/seams/2/result.json").read_text())
        document["values"] = {"user_id": True}                                                                                     # values that cannot be regenerated
        (self.run_dir / "telegram/seams/2/result.json").write_text(json.dumps(document))
        self.assertIn("cannot be regenerated", codify.plan(self.root, RUN)["telegram"]["not_passed"][0]["reason"])

    def test_a_result_that_cannot_be_read_stops_the_search_and_a_name_or_framework_outside_the_fixed_set_is_never_copied(self):
        (name,) = self.result(1)
        self.assertEqual(len(copied(codify.plan(self.root, RUN))), 1)
        (self.run_dir / "telegram/seams/2").mkdir()
        (self.run_dir / "telegram/seams/2/result.json").write_text("{broken")
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["files"], [])
        self.assertTrue(any("could not be read" in n for n in plan["telegram"]["notes"]))
        (self.run_dir / "telegram/seams/2/result.json").unlink()
        (self.run_dir / "telegram/seams/2/result.json").symlink_to(self.root / "README.md")                                       # a linked result is not read
        self.assertEqual(codify.plan(self.root, RUN)["files"], [])
        (self.run_dir / "telegram/seams/2/result.json").unlink()
        (self.run_dir / "telegram/seams/2").rmdir()
        document = json.loads((self.run_dir / "telegram/seams/1/result.json").read_text())
        for hostile in ("../../x.test.ts", "tg-grammy-handler-smoke.test.ts/../x", "x.py", name + "\n", "tests/deep-qa/" + name):
            document["files"][hostile] = dict(document["files"][name])
        (self.run_dir / "telegram/seams/1/result.json").write_text(json.dumps(document))
        self.assertEqual([f["dst"] for f in copied(codify.plan(self.root, RUN))], ["tests/deep-qa/" + name])                      # a name that is not in the fixed set is never matched
        document["framework"] = "aiogram"                                                                                          # the result names another framework than the file
        (self.run_dir / "telegram/seams/1/result.json").write_text(json.dumps(document))
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["files"], [])
        self.assertIn("another framework", plan["telegram"]["not_passed"][0]["reason"])
        for destination in ("tests/deep-qa/%s" % name, "tests/deep_qa/test_tg_aiogram_handler_smoke.py"):
            self.assertTrue(codify.is_tg_file(destination))
        for destination in ("tests/deep-qa/mcp-x.test.ts", "tests/deep_qa/test_tg_aiogram_handler_smoke.py.bak", "tests/deep-qa/tg-grammy-handler-smoke.test.ts/x", "e2e/deep-qa/%s" % name, "tests/deep_qa/%s" % name, "../tests/deep-qa/%s" % name):
            self.assertFalse(codify.is_tg_file(destination), destination)

    def test_a_staged_folder_that_is_a_link_or_a_file_edited_after_the_plan_is_refused_and_a_secret_in_a_value_stops_the_write(self):
        (name,) = self.result(1)
        codify.plan(self.root, RUN)
        staged = self.run_dir / "telegram/codify" / name
        planned = codify.plan(self.root, RUN)["files"]
        staged.write_text(staged.read_text() + "\n// edited\n")
        with self.assertRaises(codify.Exit) as raised:
            codify._read_sources(self.run_dir, planned)                                                                            # the SHA-256 of the plan is checked again when the bytes are read
        self.assertIn("changed after it was checked", raised.exception.message)
        self.assertEqual(codify.plan(self.root, RUN)["files"], planned)                                                             # and a new plan stages it again from the template: the bytes are the ones that ran
        self.assertEqual(staged.read_text(), self.tg.generate("grammy", "handler-smoke")[name])
        elsewhere = make_project(self, {})
        shutil.rmtree(str(self.run_dir / "telegram/codify"))
        (self.run_dir / "telegram/codify").symlink_to(elsewhere)
        with self.assertRaises(Exception):
            codify.plan(self.root, RUN)
        self.assertEqual(list(elsewhere.iterdir()), [])
        (self.run_dir / "telegram/codify").unlink()
        secret = "ab12cd34" + "ef56gh78ij90kl"
        self.result(2, values={"start_text": "token=" + secret})                                                                    # a value after a secret-sounding name
        code = self.main("write", "--run", RUN, "--yes")
        self.assertEqual(code, 4)
        self.assertIn("looks like a secret", self.err)
        self.assertNotIn(secret, self.err + self.out)
        self.assertFalse(git(self.root, "branch", "--list", "deep-qa/" + RUN).strip())


class McpServerLookup(unittest.TestCase):
    """Pilot fix lane codify4 (M1 to M4): the generated Python test finds a server that a factory builds, takes an explicit `--mcp-server`, and says loudly (never skips) when it has no server."""

    FACTORY = ("from fastmcp import FastMCP\n\n\ndef create_server(name='acme-notes') -> FastMCP:\n    mcp = FastMCP(name)\n    return mcp\n")
    NEEDS_ARGUMENT = ("from fastmcp import FastMCP\n\n\ndef create_server(settings: Settings) -> FastMCP:\n    mcp = FastMCP('acme-notes')\n    register_tools(mcp, settings)\n    return mcp\n\n\n"
                      "def build_app() -> Starlette:\n    return create_server(get_settings()).streamable_http_app()\n")

    def find(self, files):
        import mcp_codify
        root = make_project(self, files)
        return mcp_codify.find_python_server(root)

    def scan(self, files):
        import mcp_codify
        return mcp_codify.scan_python_servers(make_project(self, files))

    def test_a_factory_with_default_only_arguments_is_found_as_module_function_with_a_call(self):                    # M1
        self.assertEqual(self.find({"src/acme/server.py": self.FACTORY}), {"server": "src.acme.server:create_server()", "sdk": "fastmcp"})

    def test_a_factory_is_found_by_its_body_or_by_its_return_annotation(self):
        shapes = {"assigns": "def make():\n    app = FastMCP('x')\n    return app\n", "returns": "def make():\n    return FastMCP('x')\n",
                  "mcpserver": "from mcp.server import MCPServer\n\ndef make():\n    s = MCPServer('x')\n    return s\n", "server": "def make():\n    return Server('x')\n",
                  "attribute": "import fastmcp\n\ndef make():\n    return fastmcp.FastMCP('x')\n", "annotated assignment": "def make():\n    app: FastMCP = FastMCP('x')\n    return app\n",
                  "annotation": "def make() -> FastMCP:\n    return _build()\n", "string annotation": "def make() -> 'MCPServer':\n    return _build()\n",
                  "dotted annotation": "def make() -> fastmcp.FastMCP:\n    return _build()\n", "keyword defaults": "def make(*args, name='x', **kw):\n    return FastMCP(name)\n"}
        for label, body in shapes.items():
            self.assertEqual((label, (self.find({"pkg/mod.py": body}) or {}).get("server")), (label, "pkg.mod:make()"))

    def test_a_factory_that_needs_an_argument_is_not_used_and_is_listed_by_name(self):                               # M1, M3
        files = {"src/acme/server.py": self.NEEDS_ARGUMENT}
        self.assertIsNone(self.find(files))
        hits, needs = self.scan(files)
        self.assertEqual((hits, needs), ([], ["src.acme.server:create_server"]))                                      # build_app builds nothing itself: neither a hit nor a candidate
        for body in ("def make(name):\n    return FastMCP(name)\n", "def make(*, name):\n    return FastMCP(name)\n", "def make(a, b=1):\n    return FastMCP(a)\n"):
            self.assertEqual(self.scan({"m.py": body}), ([], ["m:make"]), body)

    def test_a_module_level_object_is_found_as_before_and_two_hits_are_still_none(self):
        self.assertEqual(self.find({"pkg/server.py": "from mcp.server import MCPServer\n\nserver = MCPServer('x')\n"}), {"server": "pkg.server:server", "sdk": "mcp"})
        self.assertIsNone(self.find({"a.py": "mcp = FastMCP('a')\n", "b.py": "other = FastMCP('b')\n"}))
        self.assertIsNone(self.find({"a.py": "mcp = FastMCP('a')\n", "b.py": self.FACTORY}))                           # an object and a factory
        self.assertIsNone(self.find({"a.py": "def one():\n    return FastMCP('a')\n\n\ndef two():\n    return FastMCP('b')\n"}))      # two factories
        hits, _needs = self.scan({"a.py": "mcp = FastMCP('a')\n", "b.py": self.FACTORY})
        self.assertEqual(sorted(h["server"] for h in hits), ["a:mcp", "b:create_server()"])
        self.assertEqual(self.scan({"a.py": "mcp = FastMCP('a')\n", "b.py": self.NEEDS_ARGUMENT}), ([{"server": "a:mcp", "sdk": "mcp"}], ["b:create_server"]))

    def test_what_builds_no_server_is_not_a_factory(self):
        for label, body in {"registers": "def register(mcp: FastMCP) -> None:\n    pass\n", "async": "async def make() -> FastMCP:\n    return FastMCP('x')\n",
                            "method": "class A:\n    def make(self):\n        return FastMCP('x')\n", "nested": "def outer():\n    def inner():\n        return FastMCP('x')\n    return inner\n",
                            "context manager": "from contextlib import contextmanager\n\n@contextmanager\ndef make():\n    yield FastMCP('x')\n",
                            "other call": "def make():\n    return OtherThing('x')\n", "broken": "def make(:\n"}.items():
            self.assertEqual((label, self.scan({"m.py": body})), (label, ([], [])))

    def test_a_function_that_builds_a_server_and_runs_it_instead_of_returning_it_is_not_a_factory(self):             # review round 1, finding 1
        runs = {"main runs a FastMCP": "def main():\n    s = FastMCP('x')\n    s.run()\n", "run starts a uvicorn Server": "import uvicorn\n\ndef run():\n    s = uvicorn.Server(c)\n    s.run()\n",
                "run inline": "def main():\n    FastMCP('x').run()\n", "bare return": "def main():\n    s = FastMCP('x')\n    s.run()\n    return\n",
                "returns another name": "def main():\n    s = FastMCP('x')\n    other = 1\n    s.run()\n    return other\n", "returns None": "def main():\n    s = FastMCP('x')\n    return None\n",
                "annotated none": "def main() -> None:\n    s = FastMCP('x')\n    s.run()\n"}
        for label, body in runs.items():
            self.assertEqual((label, self.scan({"m.py": body})), (label, ([], [])))
            self.assertIsNone(self.find({"m.py": body}), label)
        self.assertEqual(self.find({"m.py": "def make():\n    s = FastMCP('x')\n    s.run()\n", "n.py": "mcp = FastMCP('a')\n"})["server"], "n:mcp")      # the runner does not make the object ambiguous

    def test_a_function_that_returns_the_server_it_built_is_a_factory_even_when_it_also_registers_tools(self):
        body = "def make():\n    s = FastMCP('x')\n    s.add_tool(1)\n    if s:\n        return s\n    return s\n"
        self.assertEqual(self.find({"m.py": body})["server"], "m:make()")

    def test_a_test_or_a_virtual_environment_folder_is_not_searched_for_a_factory(self):
        self.assertIsNone(self.find({"tests/conftest.py": self.FACTORY, ".venv/lib/x.py": self.FACTORY, "node_modules/p/y.py": self.FACTORY}))

    # ---- the generated file and the plan

    def helper(self, files=None):
        helper = McpCodify("test_codify_says_unsupported_for_a_go_server_and_writes_nothing")
        helper.setUp()
        helper.addCleanup = self.addCleanup
        helper.project(dict(McpCodify.PYTHON if files is None else files))
        return helper

    def generated(self, helper, *flags):
        self.assertEqual(helper.main("plan", "--run", RUN, *flags), 0, helper.err)
        return (helper.run_dir / "mcp/codify/test_mcp_demo_server.py").read_text()

    def test_the_generated_server_function_calls_the_factory_when_server_ends_in_a_call(self):                       # M1
        helper = self.helper({"pyproject.toml": McpCodify.PYTHON["pyproject.toml"], "src/demo_server/__init__.py": "", "src/demo_server/server.py": self.FACTORY})
        text = self.generated(helper)
        self.assertIn('SERVER = "src.demo_server.server:create_server()"', text)
        self.assertIn("from fastmcp import Client", text)
        self.assertFalse([n for n in json.loads(helper.out)["mcp"]["notes"] if "no server" in n])                     # a found server is not a warning

    def run_generated(self, text, **kwargs):
        case = GeneratedPython("test_a_safe_server_passes_every_generated_test")
        case.addCleanup = self.addCleanup                                                                              # before setUp: its temporary folders are removed with this test
        case.setUp()
        case.generated.write_text(text)
        return case, case.run_tests(set(), **kwargs)

    def test_a_factory_server_runs_the_whole_generated_file_and_is_built_by_a_call(self):                            # M1
        helper = self.helper()
        text = self.generated(helper)
        case, _ = self.run_generated(text, server="demo_srv:mcp")
        stub = (case.folder / "demo_srv.py")
        stub.write_text(stub.read_text() + "\n\nBUILT = []\n\n\ndef build(name='demo'):\n    BUILT.append(name)\n    return mcp\n")
        outcome = case.run_tests(set(), server="demo_srv:build()")
        self.assertEqual({v for v in outcome.values()}, {"pass"}, outcome)
        self.assertEqual(len(outcome), 3)                                                                              # the snapshot, the plain call and the wrong-typed call: no finding was confirmed here

    def test_the_resource_limits_test_asks_the_server_it_sent_the_oversized_value_to_not_a_freshly_built_one(self):   # review round 1, finding 2
        case = GeneratedPython("test_a_safe_server_passes_every_generated_test")
        case.addCleanup = self.addCleanup
        case.setUp()
        confirmed = McpCodify("test_codify_says_unsupported_for_a_go_server_and_writes_nothing")
        confirmed.setUp()
        confirmed.addCleanup = self.addCleanup
        confirmed.project(McpCodify.PYTHON)
        confirmed.confirm(*GeneratedPython.CONFIRMED)
        codify.plan(confirmed.root, RUN)
        text = (confirmed.run_dir / "mcp/codify/test_mcp_demo_server.py").read_text()
        case.generated.write_text(text)
        stub = case.folder / "demo_srv.py"
        stub.write_text(stub.read_text() + "\n\nBUILT = []\n\n\ndef build():\n    BUILT.append(1)\n    return Server()\n")
        outcome = case.run_tests({"dies"}, server="demo_srv:build()")                     # each build is a new server: the first dies on the oversized value, the second is healthy
        self.assertEqual(outcome["test_fetch_url_url_resource_limits"], "fail", outcome)
        self.assertEqual(sorted(name for name, result in outcome.items() if result != "pass"), ["test_fetch_url_url_resource_limits"], outcome)
        outcome = case.run_tests(set(), server="demo_srv:build()")                        # a healthy server built by a factory passes
        self.assertEqual({v for v in outcome.values()}, {"pass"}, outcome)

    def test_an_explicit_server_wins_over_the_search_and_is_written_into_the_file(self):                             # M2
        helper = self.helper()
        text = self.generated(helper, "--mcp-server", "src.demo_server.server:build_app()")
        self.assertIn('SERVER = "src.demo_server.server:build_app()"', text)
        self.assertNotIn('"src.demo_server.server:mcp"', text)
        self.assertIn("from fastmcp import Client", text)                                                              # the module the flag names imports fastmcp
        text = self.generated(helper, "--mcp-server", "pkg.other:server")
        self.assertIn('SERVER = "pkg.other:server"', text)
        self.assertEqual(json.loads(helper.out)["dev_dependencies"], {"mcp": "2.3.0", "pytest-asyncio": "1.5.0"})      # no such module under the root: the plain SDK
        self.assertEqual(self.generated(helper, "--mcp-server", "src.demo_server.server:mcp"), self.generated(helper))   # the same as the search found

    def test_a_server_the_search_cannot_find_is_named_by_the_flag(self):
        helper = self.helper({"pyproject.toml": McpCodify.PYTHON["pyproject.toml"], "src/demo_server/__init__.py": "", "src/demo_server/server.py": self.NEEDS_ARGUMENT})
        self.assertIn('SERVER = ""', self.generated(helper))
        text = self.generated(helper, "--mcp-server", "src.demo_server.server:create_server()")
        self.assertIn('SERVER = "src.demo_server.server:create_server()"', text)
        self.assertFalse([n for n in json.loads(helper.out)["mcp"]["notes"] if "no server" in n])

    def test_a_malformed_server_is_refused_with_exit_2_naming_the_flag_and_writes_nothing(self):                    # M2
        helper = self.helper()
        for value in ("x", "a:b:c", "a-b:c", "a:b()x", "a:b(1)", "a:b()()", "1a:b", "a.b:", ":b", "a b:c", "a:b;ls", "../x:y", "a..b:c", "a.:b", "é:b", "a/b:c", "a:b-c", "m:" + "f" * 200, ""):
            self.assertEqual(helper.main("plan", "--run", RUN, "--mcp-server", value), 2, value)
            self.assertIn("--mcp-server", helper.err)
            self.assertEqual(helper.main("write", "--run", RUN, "--mcp-server", value, "--yes"), 2, value)
        self.assertFalse(git(helper.root, "branch", "--list", "deep-qa/" + RUN).strip())
        self.assertFalse((helper.run_dir / "mcp/codify").exists())
        for value in ("m:o", "a.b.c:d", "_x._y:_z()", "m:" + "f" * 150):
            self.assertEqual(helper.main("plan", "--run", RUN, "--mcp-server", value), 0, (value, helper.err))

    def test_write_takes_the_flag_and_commits_the_file_with_the_server_in_it(self):
        helper = self.helper()
        self.assertEqual(helper.main("write", "--run", RUN, "--mcp-server", "src.demo_server.server:build_app()", "--yes"), 0, helper.err)
        self.assertIn('SERVER = "src.demo_server.server:build_app()"', git(helper.root, "show", "deep-qa/%s:tests/deep_qa/test_mcp_demo_server.py" % RUN))

    def test_the_flag_is_an_option_of_plan_and_write(self):
        parser = codify.build_parser()
        self.assertEqual(parser.parse_args(["plan", "--run", RUN, "--mcp-server", "m:f()"]).mcp_server, "m:f()")
        self.assertEqual(parser.parse_args(["write", "--run", RUN, "--mcp-server", "m:f()", "--yes"]).mcp_server, "m:f()")
        self.assertIsNone(parser.parse_args(["plan", "--run", RUN]).mcp_server)

    def test_a_flag_that_nothing_can_use_is_said_to_be_unused(self):
        helper = self.helper(McpCodify.TYPESCRIPT)
        self.assertEqual(helper.main("plan", "--run", RUN, "--mcp-server", "m:f"), 0, helper.err)
        self.assertTrue([n for n in json.loads(helper.out)["mcp"]["notes"] if "--mcp-server" in n and "Python" in n])
        helper = self.helper()
        shutil.rmtree(str(helper.run_dir / "mcp"))
        self.assertEqual(helper.main("plan", "--run", RUN, "--mcp-server", "m:f"), 0, helper.err)
        self.assertTrue([n for n in json.loads(helper.out)["mcp"]["notes"] if "--mcp-server" in n])

    NO_SERVER = {"pyproject.toml": McpCodify.PYTHON["pyproject.toml"], "src/demo_server/__init__.py": "", "src/demo_server/server.py": NEEDS_ARGUMENT}

    def test_plan_says_there_is_no_server_names_the_candidates_and_the_flag_and_write_warns(self):                  # M3 (a)
        helper = self.helper(self.NO_SERVER)
        self.assertEqual(helper.main("plan", "--run", RUN), 0, helper.err)
        (note,) = [n for n in json.loads(helper.out)["mcp"]["notes"] if "no server" in n]
        for word in ("mcp:demo-server", "SERVER", "FAIL", "src.demo_server.server:create_server", "--mcp-server MODULE:OBJECT", "MODULE:FACTORY()", "run codify again"):
            self.assertIn(word, note)
        self.assertEqual(helper.main("write", "--run", RUN, "--yes"), 0, helper.err)
        self.assertIn("codify: warning: ", helper.err)
        self.assertIn(note, helper.err)
        self.assertIn(note, json.loads(helper.out)["mcp"]["notes"])                                                   # the same words in the printed plan
        two = self.helper({"pyproject.toml": McpCodify.PYTHON["pyproject.toml"], "a.py": "mcp = FastMCP('a')\n", "b.py": "other = FastMCP('b')\n"})
        self.assertEqual(two.main("plan", "--run", RUN), 0, two.err)
        (note,) = [n for n in json.loads(two.out)["mcp"]["notes"] if "no server" in n]
        self.assertIn("a:mcp", note)
        self.assertIn("b:other", note)
        none = self.helper({"pyproject.toml": McpCodify.PYTHON["pyproject.toml"]})
        self.assertEqual(none.main("plan", "--run", RUN), 0, none.err)
        (note,) = [n for n in json.loads(none.out)["mcp"]["notes"] if "no server" in n]
        self.assertIn("--mcp-server", note)

    WRAPPED = {"pyproject.toml": McpCodify.PYTHON["pyproject.toml"], "src/demo_server/__init__.py": "",
               "src/demo_server/server.py": "class Wrapper:\n    def __init__(self, settings):\n        self.settings = settings\n\n\ndef build_server(settings):\n    return Wrapper(settings)\n\n\n"
                                            "def make_mcp(*, name, flavour='x'):\n    return Wrapper(name)\n\n\ndef app_factory():\n    return Wrapper(1)\n\n\nasync def start_app(loop):\n    return Wrapper(loop)\n\n\ndef helper(x):\n    return x\n"}

    def test_the_no_server_note_names_each_candidate_with_its_parameters_and_why_it_is_not_used(self):                  # R4 (G3)
        helper = self.helper(self.WRAPPED)
        self.assertEqual(helper.main("plan", "--run", RUN), 0, helper.err)
        (note,) = [n for n in json.loads(helper.out)["mcp"]["notes"] if "no server" in n]
        self.assertIn("src.demo_server.server:build_server needs arguments (settings), so it is not called", note)
        self.assertIn("src.demo_server.server:make_mcp needs arguments (name), so it is not called", note)
        self.assertIn("src.demo_server.server:app_factory needs no arguments and returns something that is not a server", note)
        self.assertIn("src.demo_server.server:start_app needs arguments (loop), so it is not called", note)
        self.assertNotIn("helper", note)                                                                                  # its name holds none of server, app or mcp
        self.assertIn("nothing is picked for you", note)
        self.assertEqual(helper.main("write", "--run", RUN, "--yes"), 0, helper.err)
        self.assertIn("src.demo_server.server:build_server needs arguments (settings)", helper.err)                       # the warning of write prints the same note
        self.assertIn('SERVER = ""', self.generated(helper))                                                              # and nothing was picked

    SENSITIVE_PATHS = {"pyproject.toml": McpCodify.PYTHON["pyproject.toml"], "src/auth_demo/__init__.py": "", "src/auth_demo/session.py": "class Wrapper:\n    def __init__(self, settings):\n        self.settings = settings\n\n\ndef build_server(settings):\n    return Wrapper(settings)\n",
                       "src/oauth_demo/__init__.py": "", "src/oauth_demo/token_app.py": "class Wrapper:\n    def __init__(self, name):\n        self.name = name\n\n\ndef make_mcp(name):\n    return Wrapper(name)\n"}

    def test_the_warning_of_write_keeps_candidates_whose_module_path_holds_a_secret_word(self):                         # R4 follow-up: the log masker reads `auth:rest` as a secret
        helper = self.helper(self.SENSITIVE_PATHS)
        self.assertEqual(helper.main("write", "--run", RUN, "--yes"), 0, helper.err)
        (warning,) = [line for line in helper.err.splitlines() if "no server object" in line]
        self.assertIn("src.auth_demo.session:build_server needs arguments (settings), so it is not called", warning)
        self.assertIn("src.oauth_demo.token_app:make_mcp needs arguments (name), so it is not called", warning)
        self.assertIn("--mcp-server MODULE:OBJECT", warning)                                                           # the flag is still named
        self.assertNotIn("***", warning)

    def test_a_server_that_the_search_found_has_no_candidate_note_and_a_no_argument_factory_is_no_candidate(self):
        import mcp_codify
        root = make_project(self, {"src/acme/server.py": self.FACTORY})
        self.assertEqual(mcp_codify.scan_python_candidates(root), [])
        root = make_project(self, {"m.py": "async def serve_app(x=1):\n    return 1\n\n\ndef plain_app(x=1):\n    return 2\n"})
        self.assertEqual(sorted(c.split(" ", 1)[0] for c in mcp_codify.scan_python_candidates(root)), ["m:plain_app", "m:serve_app"])

    def test_candidate_names_rank_server_and_mcp_word_parts_first_then_app_and_a_substring_of_a_word_is_none(self):          # rr-codify C4
        import mcp_codify
        names = ["mapper", "wrapper", "happy_path", "apply", "append_row", "make_app", "createMcpServer", "buildMCP", "getApp", "get_server", "plain_helper", "servers", "MCPServerFactory", "_app_"]
        root = make_project(self, {"m.py": "".join("def %s(x):\n    return x\n\n\n" % n for n in names)})
        found = [c.split(" ", 1)[0] for c in mcp_codify.scan_python_candidates(root)]
        self.assertEqual(found, ["m:createMcpServer", "m:buildMCP", "m:get_server", "m:MCPServerFactory", "m:make_app", "m:getApp", "m:_app_"])

    def test_the_note_lists_at_most_ten_cut_after_ranking_and_picks_nothing(self):
        import mcp_codify
        source = "".join("def make_app_%d(x):\n    return x\n\n\n" % i for i in range(12)) + "def make_server(x):\n    return x\n\n\ndef build_mcp(x):\n    return x\n"
        root = make_project(self, {"m.py": source})
        candidates = mcp_codify.scan_python_candidates(root)
        self.assertEqual([c.split(" ", 1)[0] for c in candidates[:3]], ["m:make_server", "m:build_mcp", "m:make_app_0"])
        note = mcp_codify._no_server_note("demo", [], [], candidates)
        self.assertIn("m:make_server needs arguments", note)
        self.assertIn("m:build_mcp needs arguments", note)
        self.assertEqual(note.count("needs arguments (x), so it is not called"), 10)
        self.assertNotIn("m:make_app_9 ", note)
        self.assertIn("nothing is picked for you", note)
        self.assertIn("SERVER in the generated file is empty", note)

    def test_a_found_server_gives_no_warning_on_write(self):
        helper = self.helper()
        self.assertEqual(helper.main("write", "--run", RUN, "--yes"), 0, helper.err)
        self.assertNotIn("codify: warning", helper.err)

    def test_without_a_server_the_generated_tests_fail_and_say_what_to_do_never_skip(self):                         # M3 (b)
        helper = self.helper(self.NO_SERVER)
        text = self.generated(helper)
        self.assertIn('SERVER = ""', text)
        self.assertNotIn("pytest.skip", text)
        case, _ = self.run_generated(text.replace("from mcp import Client", "from fastmcp import Client"), server=None)      # the stand-in SDK of the harness is fastmcp
        messages = {}
        outcome = case.run_tests(set(), server=None, messages=messages)
        self.assertEqual({v for v in outcome.values()}, {"fail"}, outcome)
        for message in messages.values():
            for word in ("SERVER", "--mcp-server", "module:object", "module:factory()", "run codify again", "overwrites"):
                self.assertIn(word, message)

    def test_the_first_line_says_what_may_be_edited_and_that_codify_overwrites_the_file(self):                       # M3 (c)
        helper = self.helper(self.NO_SERVER)
        text = self.generated(helper)
        self.assertNotIn("Do not edit by hand", text)
        first = text.splitlines()[0]
        for word in ("generated by deep-qa", "SERVER", "the one line a person may set", "running codify again overwrites"):
            self.assertIn(word, first)
        ts = self.helper(McpCodify.TYPESCRIPT)
        self.assertEqual(ts.main("plan", "--run", RUN), 0, ts.err)
        body = (ts.run_dir / "mcp/codify/mcp-demo-server.test.ts").read_text()
        self.assertNotIn("Do not edit by hand", body)
        for word in ("generated by deep-qa", "the one line a person may set", "running codify again overwrites"):
            self.assertIn(word, body.splitlines()[0])

    def test_the_typescript_stub_throws_with_the_same_words_when_no_factory_is_found(self):
        ts = self.helper({"package.json": McpCodify.TYPESCRIPT["package.json"], "src/server.ts": "export const x = 1;\n"})
        self.assertEqual(ts.main("plan", "--run", RUN), 0, ts.err)
        body = (ts.run_dir / "mcp/codify/mcp-demo-server.test.ts").read_text()
        self.assertIn("throw new Error(", body)
        stub = body[body.index("const createServer"):].splitlines()[0]
        for word in ("createServer", "codify again", "overwrites"):
            self.assertIn(word, stub)

    def test_the_header_says_in_which_environment_the_test_runs(self):                                               # M4
        text = self.generated(self.helper())
        head = text[:text.index('"""', 3)]
        for needle in ("the project's own Python environment (its lockfile)", "the dev dependencies listed above", "imports the project's code",
                       "the project's own conftest.py and pytest settings", "warnings turned into errors included", "from the project root"):
            self.assertIn(needle, " ".join(head.split()), needle)
        self.assertLess(head.index("Dev dependencies:"), head.index("project's own Python environment"))
        compile(text, "generated", "exec")


# ---------------------------------------------------------------- plan 6, pilot fix lane codify2: what refuses a file, file by file

DEMO_HEX = "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432"                                         # 40 characters
DEMO_JWT = ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiJkZW1vLXVzZXIifQ", "c2lnbmF0dXJlLWRlbW8tb25seQ"))
DEMO_ISSUED = "ab12cd34" + "ef56gh78ij90kl"
DEMO_PREFIXED = (                                                                              # a service prefix, then a random run: built from parts so no file holds the whole shape
    "_".join(("sk", "live", "4eC39Hq" + "LyjWDarjtT1zdp7dc")),
    "_".join(("sk", "test", "51H8abcd" + "EfGhIjKlMnOp")),
    "-".join(("xoxb", "1234567890", "0987654321", "AbCdEfGh" + "IjKlMnOpQrStUvWx")),
)
DEMO_KEY_BLOCK = "-----BEGIN " + "PRIVATE KEY-----\nZGVtbw==\n-----END " + "PRIVATE KEY-----\n"
PILOT_SHAPES = """export async function openMiniApp(page: any, tokenVar: string) {
  const token = process.env[tokenVar]!;
  const fields: Record<string, string> = { auth_date: String(Math.floor(Date.now() / 1000)) };
  const secret = createHmac('sha256', 'WebAppData').update(token).digest();
}
const l0 = await post('/login/email', { email: known, password: 'not-the-password' });
const a = await get(`${route}?token=bad`);
const b = await post(route, { token: 'x' });
"""
CODE_SHAPES_THAT_ARE_WRITTEN = (
    ("a.spec.ts", PILOT_SHAPES),
    ("a.spec.ts", "const h = { Authorization: `Bearer ${token}` };\nconst g = { Authorization: 'Bearer ' + token };\nawait page.fill('#password', creds.password);\n"),
    ("a.spec.ts", "const h = { Authorization: 'Bearer example-not-a-token' };\nconst c = { cookie: 'sid=bad' };\nconst key = `item-${index}-of-the-list`;\n"),
    ("a.spec.ts", "const w = { password: '12345', token: 'wrong-token-on-purpose' };\nconst id = { session: '%s' };\n" % "-".join(("123e4567", "e89b", "12d3", "a456", "426614174000"))),
    ("a.spec.ts", "const key = 'checkout_flow_with_discount_code_2';\nconst t = { token: 'secret-token-for-test-1234', url: 'postgres://user:pass@localhost/db' };\n"),
    ("a.js", "const out = await login({ password: getPassword(), apiKey: process.env.API_KEY });\n"),
    ("test_a.py", "token = os.environ['QA_TOKEN']\nheaders = {'Authorization': f'Bearer {token}'}\nr = client.post('/login', json={'password': 'nope'})\n"),
)


class RefusedFiles(unittest.TestCase):
    """K1 to K3: a file is refused only when it holds a real secret, `plan` lists every refused file (and every spec that imports one) under `refused`, and `write` writes the rest."""

    def setUp(self):
        self.root = make_project(self, {"package.json": "{}\n", ".deep-qa/.gitignore": "*\n!.gitignore\n!scope.yml\n", ".deep-qa/scope.yml": MOBILE_SCOPE,
                                        "playwright.config.ts": "export default defineConfig({ testDir: './tests/e2e' });\n"})
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "init")
        patch = mock.patch.dict(os.environ, {"DEEP_QA_ALICE_USER": "alice-demo-user-name", "DEEP_QA_ALICE_PASSWORD": SECRET_VALUE})
        patch.start()
        self.addCleanup(patch.stop)
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        proj = self.run_dir / "web/project"
        (proj / "specs/helpers").mkdir(parents=True)
        (proj / "specs/checkout.spec.ts").write_text("import { test } from '../deep-qa-fixture';\nimport { login } from './helpers/login';\ntest('checkout', async ({ page }) => { await login(page); });\n")
        (proj / "specs/profile.spec.ts").write_text("import { test } from '../deep-qa-fixture';\ntest('profile', async ({ page }) => { await page.goto('/me'); });\n")
        (proj / "specs/helpers/login.ts").write_text("import { email } from './data';\nexport const login = async (page: any) => { await page.goto('/login'); };\n")
        (proj / "specs/helpers/data.ts").write_text("export const email = process.env.QA_BUYER_EMAIL!;\n")
        for name in ("deep-qa-fixture.ts", "policy.ts"):
            (proj / name).write_text((ASSETS / name).read_text())
        flow = {"surface": "web", "role": "guest", "risk": [], "title": "t", "steps": [], "class": "observe", "status": "passed", "result": "ok"}
        (self.run_dir / "flows.json").write_text(json.dumps({"schema": "deep-qa/flows@1", "flows": [
            dict(flow, id="checkout", spec="specs/checkout.spec.ts"), dict(flow, id="profile", spec="specs/profile.spec.ts")]}))
        folder = proj / "results"
        folder.mkdir()
        for name in ("checkout", "profile"):
            (folder / ("%s-1.json" % name)).write_text(pw_report("passed"))
        (self.run_dir / "api/flows").mkdir(parents=True)
        (self.run_dir / "api/flows/orders.hurl").write_text("GET {{base_url}}/orders\nAuthorization: Bearer {{token}}\nHTTP 200\n")
        (self.run_dir / "api/hurl/1/in").mkdir(parents=True)
        (self.run_dir / "api/hurl/1/in/orders.hurl").write_text("GET {{base_url}}/orders\nAuthorization: Bearer {{token}}\nHTTP 200\n")
        (self.run_dir / "api/hurl/1/report.json").write_text(json.dumps([{"filename": "/in/orders.hurl", "success": True}]))
        self.renote()
        self.calls = []
        self.out = self.err = ""

    def renote(self):
        """The notes of the two spec runs, as `pw_project.py test` writes them, for the files as they stand now."""
        for spec in ("specs/checkout.spec.ts", "specs/profile.spec.ts"):
            spec_note(self.root, self.run_dir, spec=spec)

    def put(self, rel, text):
        (self.run_dir / rel).write_text(text)
        if rel.startswith("web/project/"):                 # a file edited before its run passed: the run's note holds what it is now
            self.renote()

    def main(self, *args):
        real = codify.RUNNER

        def spy(argv, **kw):
            self.calls.append(list(argv))
            return (0, "", "") if any(str(a).endswith("qa_guard.py") for a in argv) else real(argv, **kw)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(codify, "RUNNER", spy), mock.patch.dict(os.environ, GIT_ENV), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = codify.main(["--root", str(self.root), *args])
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def committed(self):
        return sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split())

    def refusal(self, name, text):
        return codify.refusal(text, name, self.root)

    BASE = "tests/e2e/deep-qa"

    # ---- K1: what is refused and what is written

    def test_every_shape_of_the_pilot_files_is_written(self):
        for name, text in CODE_SHAPES_THAT_ARE_WRITTEN:
            self.assertIsNone(self.refusal(name, text), text)

    def test_a_service_prefix_with_a_random_part_is_refused_the_words_around_it_do_not_excuse_it(self):
        for value in DEMO_PREFIXED:
            for text in ("const apiKey = '%s';\n" % value, "const o = { secret: '%s' };\n" % value, "const token = '%s';\n" % value):
                for name in ("a.spec.ts", "a.py"):
                    why = self.refusal(name, text)
                    self.assertIsNotNone(why, (name, text))
                    self.assertNotIn(value, why)

    def test_words_strung_together_with_a_number_are_still_written(self):
        for value in ("secret-token-for-test-1234", "checkout_flow_with_discount_code_2", "correct-horse-battery-staple-1", "my.demo.password.for.the.test.suite.7"):
            self.assertFalse(codify.looks_issued(value), value)
            self.assertIsNone(self.refusal("a.spec.ts", "const password = '%s';\n" % value), value)

    def test_a_value_of_the_projects_secrets_is_refused_in_any_file(self):
        for name in ("a.spec.ts", "a.hurl", "a.yaml", "notes.txt"):
            why = self.refusal(name, "x = %s\n" % SECRET_VALUE)
            self.assertIsNotNone(why, name)
            self.assertNotIn(SECRET_VALUE, why)

    def test_a_private_key_block_is_refused_in_any_file(self):
        for name in ("a.spec.ts", "a.hurl", "a.yaml", "a.py", "a.bats"):
            why = self.refusal(name, "const k = `%s`;\n" % DEMO_KEY_BLOCK)
            self.assertIn("private key", why or "", name)

    def test_an_issued_looking_literal_after_a_secret_named_key_is_refused_in_code(self):
        for text in ("const h = { Authorization: 'Bearer %s' };\n" % DEMO_JWT,
                     "await get(`${route}?token=%s`);\n" % DEMO_ISSUED,
                     "const apiKey = \"%s\";\n" % DEMO_HEX,
                     "headers = {'Authorization': 'Bearer %s'}\n" % DEMO_HEX,
                     "const password = '%s';\n" % DEMO_ISSUED,
                     "fetch(url, { headers: { 'x-api-key': '%s' } });\n" % DEMO_ISSUED,
                     "// Bearer %s\n" % DEMO_JWT):
            for name in ("a.spec.ts", "a.js", "a.py"):
                why = self.refusal(name, text)
                self.assertIsNotNone(why, (name, text))
                for value in (DEMO_JWT, DEMO_HEX, DEMO_ISSUED):
                    self.assertNotIn(value, why)
                self.assertIn("looks like a secret", why)

    # ---- rr-codify C1: the issued-format table decides for any string literal of a code file

    def test_an_issued_format_literal_in_a_code_file_is_refused_whatever_it_is_called_or_when_it_has_no_name(self):
        shapes = {"Telegram bot token": DEMO_BOT, "GitHub token": DEMO_GITHUB, "AWS access key id": DEMO_AWS, "live Stripe key": DEMO_PREFIXED[0], "JWT": DEMO_JWT, "Slack token": DEMO_PREFIXED[2]}
        texts = ("const token = '%s';\n", "const o = { botToken: '%s' };\n", "const g = '%s';\n", "const what = \"%s\";\n", "const t = `%s`;\n",
                 "await expect(page.locator('#out')).toHaveText('%s');\n", "const all = ['a', '%s'];\n", "await page.goto('/x?v=%s');\n", "x = '%s'\n", "def test_a():\n    assert get('%s') == 1\n")
        for kind, value in shapes.items():
            for text in texts:
                for name in ("a.spec.ts", "helpers/a.js", "test_a.py"):
                    why = self.refusal(name, text % value)
                    self.assertIsNotNone(why, (name, text, kind))
                    self.assertIn("looks like a secret", why)
                    self.assertIn("(kind: %s)" % kind, why, (name, text))                                   # the kind, never the value
                    self.assertNotIn(value, why)
                    self.assertNotIn(value[8:], why)

    def test_the_kind_of_a_refused_literal_reads_as_a_phrase_for_every_kind_of_the_issued_format_table(self):
        tail = DEMO_MIXED                                                                               # 40 characters, more than two distinct ones at the end (built from parts below the class)
        demos = {"Anthropic key": "sk-" + "ant-api03-" + tail, "OpenAI project key": "sk-" + "proj-" + tail, "OpenAI-style key": "sk-" + tail,
                 "live Stripe key": "sk_" + "live_" + tail[:24], "GitHub token": "gh" + "p_" + tail, "GitHub fine-grained token": "github_" + "pat_" + tail + tail[:10],
                 "GitLab token": "glp" + "at-" + tail[:20], "Slack token": "xox" + "b-" + tail[:20], "AWS access key id": DEMO_AWS, "Google API key": "AI" + "za" + tail[:35],
                 "Docker Hub token": "dckr_" + "pat_" + tail[:24], "Infisical service token": "st." + tail[:24] + "." + tail[:24], "HuggingFace token": "hf" + "_" + tail,
                 "Telegram bot token": DEMO_BOT, "npm token": "npm" + "_" + tail, "JWT": DEMO_JWT, "private key": "-----BEGIN " + "PRIVATE KEY-----"}
        self.assertEqual(sorted(demos), sorted({label for _, label in codify.secrets_scrub.PRODUCTION_SHAPES}))     # a new kind of the table needs a demo here
        for kind, value in demos.items():
            hit = codify._format_hit("const v = '%s';\n" % value)
            self.assertIsNotNone(hit, kind)
            self.assertEqual(hit[0], 1)
            self.assertEqual(hit[1], "an issued-format literal (kind: %s)" % kind, kind)                  # no article is computed from the first letter ("a npm token")
            self.assertNotIn(value[8:], hit[1])
            why = self.refusal("a.spec.ts", "const v = '%s';\n" % value)
            self.assertIn("holds a private key" if kind == "private key" else "(line 1: an issued-format literal (kind: %s))" % kind, why or "", kind)   # a private-key block has its own earlier reason

    def test_the_three_probes_of_the_re_review_are_refused(self):
        for text in ("const token = '%s';\n" % DEMO_BOT, "const x = { botToken: '%s' };\n" % DEMO_BOT, "const g = '%s';\n" % DEMO_GITHUB):
            self.assertIn("looks like a secret", self.refusal("a.spec.ts", text) or "", text)

    def test_a_literal_that_is_no_issued_format_is_still_written(self):
        written = ("const token = '${TOKEN}';\n", "const token = process.env.TOKEN;\n", "const token = 'demo-token';\n", "const email = 'jane@example.test';\n",
                   "const id = '%s';\n" % "-".join(("123e4567", "e89b", "12d3", "a456", "426614174000")), "const g = '%s';\n" % ("ghp" + "_" + "x" * 36),
                   "const t = '%s';\n" % ("12:34:56"), "await page.goto('http://127.0.0.1:5000/login');\n", "const a = 'localhost:3000';\n",
                   "const re = /\\d{6,12}:[A-Za-z0-9_-]{30,}/;\n", "const h = { Authorization: 'Bearer ' + token };\n", "const bot = '1234567:' + 'AbCdEfGhIjKlMnOpQrStUvWxYzAbC';\n",
                   "const w = { botToken: 'not-a-bot-token' };\n", "const k = 'AKIA-is-the-prefix-of-an-AWS-key';\n")
        for text in written:
            for name in ("a.spec.ts", "test_a.py"):
                self.assertIsNone(self.refusal(name, text), (name, text))

    def test_a_spec_with_an_issued_format_literal_is_listed_under_refused_with_the_kind_and_the_rest_is_written(self):
        self.put("web/project/specs/profile.spec.ts", "import { test } from '../deep-qa-fixture';\nconst t = { botToken: '%s' };\n" % DEMO_BOT)
        plan = codify.plan(self.root, RUN)
        self.assertEqual([r["file"] for r in plan["refused"]], [self.BASE + "/specs/profile.spec.ts"])
        self.assertIn("an issued-format literal (kind: Telegram bot token)", plan["refused"][0]["reason"])
        self.assertNotIn(DEMO_BOT, json.dumps(plan))
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertNotIn(self.BASE + "/specs/profile.spec.ts", self.committed())
        self.assertIn(self.BASE + "/specs/checkout.spec.ts", self.committed())
        self.assertNotIn(DEMO_BOT, self.out + self.err)

    def test_a_literal_credential_in_a_hurl_or_yaml_data_position_is_refused_and_a_reference_is_not(self):
        for text in ("GET {{base_url}}/orders\nAuthorization: Bearer %s\nHTTP 200\n" % DEMO_MIXED,
                     "GET {{base_url}}/orders\nAuthorization: Bearer {{token}}%s\nHTTP 200\n" % DEMO_MIXED,
                     "GET {{base_url}}/orders\nCookie: sid=%s\nHTTP 200\n" % DEMO_MIXED,
                     "GET {{base_url}}/orders?token=%s\nHTTP 200\n" % DEMO_MIXED,
                     "POST {{base_url}}/login\n{ \"user\": \"a\", \"password\": \"%s\" }\nHTTP 200\n" % DEMO_MIXED,
                     "POST {{base_url}}/login\n[FormParams]\npassword: %s\nHTTP 200\n" % DEMO_MIXED,
                     "GET {{base_url}}/x\n[BasicAuth]\nalice: %s\nHTTP 200\n" % DEMO_MIXED,
                     "GET {{base_url}}/x\nAuthorization: Bearer %s\nHTTP 200\n" % DEMO_JWT):
            why = self.refusal("a.hurl", text)
            self.assertIsNotNone(why, text)
            self.assertNotIn(DEMO_MIXED, why)
            self.assertNotIn(DEMO_JWT, why)
        for text in ("GET {{base_url}}/orders\nAuthorization: Bearer {{token}}\nHTTP 200\n",
                     "GET {{base_url}}/x?token={{token}}\nCookie: sid={{sid}}\nHTTP 200\n",
                     "POST {{base_url}}/login\n[FormParams]\npassword: {{password}}\nHTTP 200\n[Captures]\ntoken: jsonpath \"$.access_token\"\n[Asserts]\njsonpath \"$.token\" exists\n",
                     "POST {{base_url}}/login\n{ \"password\": \"{{password}}\", \"remember\": true }\nHTTP 200\n",
                     "GET {{base_url}}/x\nAuthorization: Bearer bad\nHTTP 200\n",                  # a made-up value is not an issued one
                     "GET {{base_url}}/orders\nCookie: sid=%s\nHTTP 200\n" % DEMO_ISSUED):
            self.assertIsNone(self.refusal("a.hurl", text), text)
        self.assertIsNone(self.refusal("a.yaml", "- inputText: ${MAESTRO_PASSWORD}\n- tapOn: Sign in\n"))
        self.assertIsNotNone(self.refusal("a.yaml", "password: %s\n" % DEMO_MIXED))
        self.assertIsNotNone(self.refusal("a.yaml", "- inputText: 'Authorization: Bearer %s'\n" % DEMO_MIXED))

    def test_the_reason_names_the_line_and_never_the_value(self):
        why = self.refusal("a.spec.ts", "const a = 1;\nconst b = { token: '%s' };\n" % DEMO_ISSUED)
        self.assertIn("line 2", why)
        self.assertNotIn(DEMO_ISSUED, why)

    # ---- K2: one check, two places

    def test_a_refused_helper_and_the_spec_importing_it_are_listed_the_others_are_written_and_plan_and_write_agree(self):
        self.put("web/project/specs/helpers/data.ts", "export const email = 'a';\nexport const headers = { Authorization: 'Bearer %s' };\n" % DEMO_JWT)
        plan = codify.plan(self.root, RUN)
        self.assertEqual(sorted((r["file"], bool(r["reason"])) for r in plan["refused"]),
                         [(self.BASE + "/specs/checkout.spec.ts", True), (self.BASE + "/specs/helpers/data.ts", True)])
        reasons = {r["file"]: r["reason"] for r in plan["refused"]}
        self.assertIn("specs/helpers/data.ts", reasons[self.BASE + "/specs/checkout.spec.ts"])        # a spec says which refused file it imports
        self.assertNotIn(DEMO_JWT, json.dumps(plan))
        dsts = sorted(f["dst"] for f in plan["files"])
        self.assertEqual(without_companions(dsts), [self.BASE + "/deep-qa-fixture.ts", self.BASE + "/policy.ts", self.BASE + "/specs/profile.spec.ts", "tests/hurl/deep-qa/orders.hurl"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(self.committed(), dsts)                                                       # write writes what plan listed, nothing more
        self.assertEqual(json.loads(self.out)["refused"], plan["refused"])
        self.assertNotIn(DEMO_JWT, self.out + self.err)
        generated = [c[c.index("--detail") + 1] for c in self.calls if "test.generated" in c]
        self.assertEqual(sorted(json.loads(d)["path"] for d in generated), [self.BASE + "/specs/profile.spec.ts", "tests/hurl/deep-qa/orders.hurl"])

    def test_a_refused_hurl_file_never_stops_the_rest(self):
        self.put("api/hurl/1/in/orders.hurl", "GET {{base_url}}/orders\nAuthorization: Bearer %s\nHTTP 200\n" % DEMO_MIXED)
        plan = codify.plan(self.root, RUN)
        self.assertEqual([r["file"] for r in plan["refused"]], ["tests/hurl/deep-qa/orders.hurl"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(without_companions(self.committed()), [self.BASE + "/deep-qa-fixture.ts", self.BASE + "/policy.ts", self.BASE + "/specs/checkout.spec.ts", self.BASE + "/specs/helpers/data.ts",
                                                                self.BASE + "/specs/helpers/login.ts", self.BASE + "/specs/profile.spec.ts"])

    def test_a_refused_fixture_or_policy_refuses_every_spec_and_the_files_only_they_needed_are_not_written(self):
        self.put("web/project/policy.ts", (ASSETS / "policy.ts").read_text() + "export const leak = '%s';\n" % SECRET_VALUE)
        plan = codify.plan(self.root, RUN)
        self.assertEqual(sorted(r["file"] for r in plan["refused"]), [self.BASE + "/policy.ts", self.BASE + "/specs/checkout.spec.ts", self.BASE + "/specs/profile.spec.ts"])
        self.assertEqual([f["dst"] for f in copied(plan)], ["tests/hurl/deep-qa/orders.hurl"])      # no fixture, policy or helper without a spec that uses it
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(without_companions(self.committed()), ["tests/hurl/deep-qa/orders.hurl"])
        self.assertNotIn(self.BASE + "/playwright.deep-qa.config.ts", self.committed())               # no spec is left, so no Playwright config for them; RUNNING.md still tells how to run the Hurl file

    def test_a_fixture_or_policy_that_differs_from_the_plugins_copy_is_refused_and_every_spec_is_left_out(self):          # rr-codify C3
        for name in ("deep-qa-fixture.ts", "policy.ts"):
            with self.subTest(name):
                self.put("web/project/" + name, (ASSETS / name).read_text() + "\n// edited after the run began\n")
                plan = codify.plan(self.root, RUN)
                reasons = {r["file"]: r["reason"] for r in plan["refused"]}
                self.assertEqual(sorted(reasons), sorted([self.BASE + "/" + name, self.BASE + "/specs/checkout.spec.ts", self.BASE + "/specs/profile.spec.ts"]))
                self.assertIn("differs from the plugin's copy", reasons[self.BASE + "/" + name])
                self.assertIn(name, reasons[self.BASE + "/" + name])
                self.assertIn(self.BASE + "/" + name, reasons[self.BASE + "/specs/checkout.spec.ts"])             # a spec says which refused file it needs
                self.assertEqual([f["dst"] for f in copied(plan)], ["tests/hurl/deep-qa/orders.hurl"])
                self.put("web/project/" + name, (ASSETS / name).read_text())
        self.put("web/project/deep-qa-fixture.ts", (ASSETS / "deep-qa-fixture.ts").read_text() + "\n// edited\n")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(without_companions(self.committed()), ["tests/hurl/deep-qa/orders.hurl"])

    def test_a_fixture_or_policy_missing_a_byte_or_holding_one_more_is_refused_even_with_no_secret_in_it(self):
        for name, text in (("deep-qa-fixture.ts", (ASSETS / "deep-qa-fixture.ts").read_text().replace("export const REQUIRE_POLICY = true", "export const REQUIRE_POLICY = true ")),
                           ("policy.ts", (ASSETS / "policy.ts").read_text()[:-1]), ("policy.ts", "")):
            self.put("web/project/" + name, text)
            self.assertIn(self.BASE + "/" + name, [r["file"] for r in codify.plan(self.root, RUN)["refused"]], name)
            self.put("web/project/" + name, (ASSETS / name).read_text())
        self.assertEqual(codify.plan(self.root, RUN)["refused"], [])

    def test_the_untouched_fixture_and_policy_are_written_and_the_fixture_comes_back_with_the_requirement_off(self):
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["refused"], [])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertIn(self.BASE + "/deep-qa-fixture.ts", self.committed())
        self.assertIn(self.BASE + "/policy.ts", self.committed())
        self.assertIn("export const REQUIRE_POLICY = false", git(self.root, "show", "deep-qa/%s:%s/deep-qa-fixture.ts" % (RUN, self.BASE)))

    def test_the_reader_of_write_refuses_a_changed_fixture_too(self):
        self.put("web/project/deep-qa-fixture.ts", (ASSETS / "deep-qa-fixture.ts").read_text() + "\n// edited\n")
        with self.assertRaises(codify.Exit) as raised:
            codify._read_sources(self.run_dir, [{"src": "web/project/deep-qa-fixture.ts", "dst": self.BASE + "/deep-qa-fixture.ts"}], self.root)
        self.assertEqual(raised.exception.code, 4)
        self.assertIn("differs from the plugin's copy", str(raised.exception))

    def test_a_helper_only_a_refused_spec_needs_is_not_written(self):
        self.put("web/project/specs/checkout.spec.ts", "import { test } from '../deep-qa-fixture';\nimport { login } from './helpers/login';\nconst t = { token: '%s' };\n" % DEMO_ISSUED)
        plan = codify.plan(self.root, RUN)
        self.assertEqual([r["file"] for r in plan["refused"]], [self.BASE + "/specs/checkout.spec.ts"])
        self.assertEqual(sorted(f["dst"] for f in copied(plan)), [self.BASE + "/deep-qa-fixture.ts", self.BASE + "/policy.ts", self.BASE + "/specs/profile.spec.ts", "tests/hurl/deep-qa/orders.hurl"])

    def test_when_every_file_is_refused_write_says_nothing_to_codify_and_names_the_refused_files(self):
        for rel in ("web/project/specs/checkout.spec.ts", "web/project/specs/profile.spec.ts"):
            self.put(rel, "const t = { token: '%s' };\n" % DEMO_ISSUED)
        self.put("api/hurl/1/in/orders.hurl", "GET {{base_url}}/o\nAuthorization: Bearer %s\nHTTP 200\n" % DEMO_MIXED)
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("nothing to codify", self.err)
        self.assertIn("looks like a secret", self.err)
        self.assertIn("tests/hurl/deep-qa/orders.hurl", self.err)
        self.assertNotIn(DEMO_MIXED + DEMO_ISSUED, self.err)
        for value in (DEMO_MIXED, DEMO_ISSUED):
            self.assertNotIn(value, self.err + self.out)
        self.assertFalse(git(self.root, "branch", "--list", "deep-qa/" + RUN).strip())

    def test_the_project_secret_check_covers_a_pulled_run_in_plan_and_write_alike(self):
        self.put("web/project/specs/helpers/data.ts", "export const pw = '%s';\n" % SECRET_VALUE)
        target = self.root / ".deep-qa/remote" / LEASE / "runs" / RUN
        target.parent.mkdir(parents=True)
        shutil.copytree(str(self.run_dir), str(target))
        shutil.rmtree(str(self.run_dir))
        self.assertEqual(self.main("plan", "--run", RUN, "--dir", str(target)), 0, self.err)
        plan = json.loads(self.out)
        self.assertEqual(sorted(r["file"] for r in plan["refused"]), [self.BASE + "/specs/checkout.spec.ts", self.BASE + "/specs/helpers/data.ts"])
        self.assertNotIn(SECRET_VALUE, self.out)
        self.assertEqual(self.main("write", "--run", RUN, "--dir", str(target), "--yes"), 0, self.err)
        self.assertEqual(self.committed(), sorted(f["dst"] for f in plan["files"]))

    def test_write_still_checks_the_bytes_it_reads(self):
        planned = [{"src": f["src"], "dst": f["dst"]} for f in codify.plan(self.root, RUN)["files"]]      # no digest: the content check alone
        self.put("web/project/specs/profile.spec.ts", "const t = { token: '%s' };\n" % DEMO_ISSUED)
        with self.assertRaises(codify.Exit) as raised:
            codify._read_sources(self.run_dir, planned)
        self.assertEqual(raised.exception.code, 4)
        self.assertIn("profile.spec.ts", raised.exception.message)
        self.assertIn("looks like a secret", raised.exception.message)
        self.assertNotIn(DEMO_ISSUED, raised.exception.message)

    def test_plan_reports_nothing_refused_for_a_clean_run(self):
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["refused"], [])
        self.assertEqual(len(copied(plan)), 7)

    # ---- pilot fix lane codify3 after codify2: the two companions beside refused files

    def test_a_write_that_makes_both_companions_passes_the_check_of_the_bytes_it_writes(self):
        plan = codify.plan(self.root, RUN)
        self.assertEqual(sorted(f["dst"] for f in plan["files"] if companion(f["dst"])), ["deep-qa/RUNNING.md", self.BASE + "/playwright.deep-qa.config.ts"])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(sorted(n for n in self.committed() if companion(n)), ["deep-qa/RUNNING.md", self.BASE + "/playwright.deep-qa.config.ts"])
        self.assertNotIn("looks like a secret", self.err)

    def test_running_md_names_a_refused_hurl_file_and_a_refused_spec_with_their_reasons(self):
        self.put("api/hurl/1/in/orders.hurl", "GET {{base_url}}/orders\nAuthorization: Bearer %s\nHTTP 200\n" % DEMO_MIXED)
        self.put("web/project/specs/profile.spec.ts", "import { test } from '../deep-qa-fixture';\nconst t = { token: '%s' };\n" % DEMO_ISSUED)
        plan = codify.plan(self.root, RUN)
        self.assertEqual(sorted(r["file"] for r in plan["refused"]), [self.BASE + "/specs/profile.spec.ts", "tests/hurl/deep-qa/orders.hurl"])
        left = codify._left_out(plan, self.BASE)
        self.assertEqual(sorted(left), ["api", "web"])
        self.assertTrue(left["api"][0].startswith("`tests/hurl/deep-qa/orders.hurl`: "))
        self.assertTrue(left["web"][0].startswith("`%s/specs/profile.spec.ts`: " % self.BASE))
        self.assertNotIn("None", " ".join(left["api"] + left["web"]))
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        text = git(self.root, "show", "deep-qa/%s:deep-qa/RUNNING.md" % RUN)
        section = text.split("## What was not generated, and why")[1]
        self.assertIn("`api`: nothing was generated: `tests/hurl/deep-qa/orders.hurl`: ", section)
        self.assertIn("`web`: some files were left out: `%s/specs/profile.spec.ts`: " % self.BASE, section)
        self.assertNotIn("None:", section)
        for value in (DEMO_MIXED, DEMO_ISSUED):
            self.assertNotIn(value, text)


# ---------------------------------------------------------------- plan 6, pilot fix lane codify3: the branch says how to run itself

ASSERTING = "import { test, expect } from '../deep-qa-fixture';\ntest('profile', async ({ page }) => {\n  await page.goto('/profile');\n  await expect(page).toHaveTitle('Profile');\n});\n"
EXPLORING = "import { test } from '../deep-qa-fixture';\ntest('browse', async ({ page }) => {\n  await page.goto('/browse');\n  // expect(page) is a note to myself, not an assertion\n});\n"


class CodifyCompanions(unittest.TestCase):
    """The two files `write` adds beside the copied tests (`playwright.deep-qa.config.ts`, `deep-qa/RUNNING.md`), the count of specs that assert nothing, and the warning for several MCP frameworks."""
    setUp = Codify.setUp
    web_result = Codify.web_result
    report = Codify.report
    ran = Codify.ran
    main = Codify.main
    branch_exists = Codify.branch_exists

    def committed(self):
        return sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split())

    def add_flow(self, flow_id, spec_text=None, surface="web", cls="observe", status="passed", spec=None):
        """A flow in flows.json; for a web flow with `spec_text`, its spec file and a passing Playwright result."""
        path = self.run_dir / "flows.json"
        document = json.loads(path.read_text())
        spec = spec or "specs/%s.spec.ts" % flow_id
        document["flows"].append({"id": flow_id, "surface": surface, "role": "guest", "risk": [], "title": "t", "steps": [], "status": status, "result": "ok", "spec": spec, "class": cls})
        path.write_text(json.dumps(document))
        if spec_text is not None:
            (self.run_dir / "web/project" / spec).write_text(spec_text)
            self.web_result(flow_id, 1)
            spec_note(self.root, self.run_dir, spec=spec)

    # ---- R3: a spec that asserts nothing is a smoke spec

    def test_a_spec_with_no_assertion_is_listed_as_smoke_and_still_copied(self):
        self.add_flow("profile", ASSERTING)
        self.add_flow("browse", EXPLORING)
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["web"]["smoke"], ["specs/browse.spec.ts", "specs/checkout.spec.ts"])          # the setUp's spec and the one whose only `expect(` is a comment
        destinations = [f["dst"] for f in plan["files"]]
        for name in ("browse", "checkout", "profile"):
            self.assertIn("tests/e2e/deep-qa/specs/%s.spec.ts" % name, destinations)                       # nothing is dropped
        self.assertEqual(plan["web"]["not_passed"], [])

    def test_every_assertion_word_makes_a_spec_a_checking_one(self):
        for index, word in enumerate(("await expect(page).toBeVisible();", "check(x).toHaveText('a');", "check(x).toBe(1);", "assert.ok(x);", "assert(x);")):
            self.add_flow("w%d" % index, "import { test } from '../deep-qa-fixture';\ntest('t', async ({ page }) => {\n  %s\n});\n" % word)
        plan = codify.plan(self.root, RUN)
        self.assertEqual(plan["web"]["smoke"], ["specs/checkout.spec.ts"])

    def test_a_plan_with_no_web_spec_has_an_empty_smoke_list(self):
        (self.run_dir / "flows.json").write_text(json.dumps({"schema": "deep-qa/flows@1", "flows": []}))
        self.assertEqual(codify.plan(self.root, RUN)["web"]["smoke"], [])

    # ---- R1: one Playwright config beside the copied specs

    CONFIG = "tests/e2e/deep-qa/playwright.deep-qa.config.ts"

    def test_the_plan_and_the_branch_hold_a_playwright_config_beside_the_specs(self):
        plan = codify.plan(self.root, RUN)
        (item,) = [f for f in plan["files"] if f["dst"] == self.CONFIG]
        self.assertEqual(item["src"], "codify/playwright.deep-qa.config.ts")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertIn(self.CONFIG, self.committed())
        text = git(self.root, "show", "deep-qa/%s:%s" % (RUN, self.CONFIG))
        for needle in ("testDir: './specs'", "retries: 0", "workers: 1", "['list']", "['json'", "test-results/deep-qa/", "process.env.DEEP_QA_BASE_URL", "baseURL: process.env.DEEP_QA_BASE_URL",
                       "defineConfig", "npx playwright test -c %s" % self.CONFIG):
            self.assertIn(needle, text, needle)
        self.assertEqual(text.count("{"), text.count("}"))                                          # no Node in the suite: the brackets at least pair up
        self.assertEqual(text.count("("), text.count(")"))
        self.assertEqual(text.count("["), text.count("]"))
        self.assertFalse(any("test.generated" in c and "playwright.deep-qa" in " ".join(c) for c in self.calls))     # a config is no test

    def test_the_config_stands_in_the_test_dir_of_the_project_and_its_test_dir_is_the_specs_folder_beside_it(self):
        (self.root / "playwright.config.ts").write_text("export default defineConfig({ testDir: 'checks' });\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "dir")
        plan = codify.plan(self.root, RUN)
        self.assertIn("checks/deep-qa/playwright.deep-qa.config.ts", [f["dst"] for f in plan["files"]])
        self.assertIn("checks/deep-qa/specs/checkout.spec.ts", [f["dst"] for f in plan["files"]])        # `./specs` of the config is that folder

    def test_a_run_with_no_web_spec_gets_no_config(self):
        (self.run_dir / "flows.json").write_text(json.dumps({"schema": "deep-qa/flows@1", "flows": []}))
        self.assertEqual([f["dst"] for f in codify.plan(self.root, RUN)["files"] if "playwright" in f["dst"]], [])

    def test_a_config_the_project_already_holds_is_never_overwritten_and_the_rest_still_goes(self):
        (self.root / "tests/e2e/deep-qa").mkdir(parents=True)
        (self.root / self.CONFIG).write_text("// mine\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "mine")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertNotIn(self.CONFIG, self.committed())
        self.assertIn("tests/e2e/deep-qa/specs/checkout.spec.ts", self.committed())
        self.assertEqual(git(self.root, "show", "deep-qa/%s:%s" % (RUN, self.CONFIG)), "// mine\n")
        self.assertIn(self.CONFIG, json.loads(self.out)["warnings"][0])
        self.assertIn("already in the project", self.err)

    def test_the_plan_already_leaves_out_a_companion_the_project_holds_and_says_it_describes_an_earlier_run(self):
        (self.root / "tests/e2e/deep-qa").mkdir(parents=True)
        (self.root / self.CONFIG).write_text("// mine\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "mine")
        plan = codify.plan(self.root, RUN)
        self.assertNotIn(self.CONFIG, [f["dst"] for f in plan["files"]])                        # what the human reads is what the commit will hold
        self.assertIn("tests/e2e/deep-qa/specs/checkout.spec.ts", [f["dst"] for f in plan["files"]])
        (warning,) = [w for w in plan["warnings"] if self.CONFIG in w]
        self.assertIn("describes an earlier run", warning)
        self.assertEqual(self.main("plan", "--run", RUN), 0, self.err)
        shown = json.loads(self.out)
        self.assertEqual([f["dst"] for f in shown["files"]], [f["dst"] for f in plan["files"]])
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(sorted(f["dst"] for f in plan["files"]), self.committed_new(plan))
        self.assertEqual(self.err.count("already in the project"), 1)                            # printed once, with the plan: write does not print it a second time

    def committed_new(self, plan):
        return sorted(f for f in self.committed() if f in {p["dst"] for p in plan["files"]})

    def test_a_project_that_is_not_a_repository_still_gets_a_plan(self):
        with mock.patch.object(codify, "_tracked", side_effect=codify.Exit(4, "not a git repository")):
            plan = codify.plan(self.root, RUN)
        self.assertIn(self.CONFIG, [f["dst"] for f in plan["files"]])

    def test_a_pulled_run_gets_its_config_and_not_one_byte_is_written_into_the_copy(self):
        pulled = self.root / ".deep-qa/remote" / LEASE / "runs" / (RUN + ".2")
        pulled.parent.mkdir(parents=True)
        shutil.copytree(str(self.run_dir), str(pulled))
        shutil.rmtree(str(self.run_dir))
        before = tree_state(pulled)
        self.assertEqual(self.main("write", "--run", RUN, "--dir", str(pulled), "--yes"), 0, self.err)
        self.assertEqual(tree_state(pulled), before)
        self.assertIn(self.CONFIG, self.committed())

    def test_a_file_the_plan_staged_and_that_changed_before_the_write_is_refused(self):
        plan = codify.plan(self.root, RUN)
        staged = self.run_dir / "codify/playwright.deep-qa.config.ts"
        staged.write_text(staged.read_text() + "// edited\n")
        with self.assertRaises(codify.Exit) as raised:
            codify._read_sources(self.run_dir, plan["files"])
        self.assertIn("changed after it was checked", raised.exception.message)

    # ---- R2: RUNNING.md

    ADMIN_TOKEN = "demo-admin-8842-ZZ"
    SCOPE = ("version: 1\nproject: demo-shop\ncapability_level: L0\nlease_budget_eur: 0\ntargets:\n  - id: local\n    kind: host\n    match: localhost\n    env: local\n"
             "    classes: [observe, mutate, active-scan]\n    rate: {rps: 5, burst: 10}\nroles:\n  - name: admin\n    token: ${QA_ADMIN_TOKEN}\n  - name: viewer\n    token: ${QA_VIEWER_TOKEN}\n")
    LOGIN_SPEC = ("import { test, expect } from '../deep-qa-fixture';\ntest('login', async ({ page }) => {\n  await page.goto('http://127.0.0.1:5000/login');\n"
                  "  await page.fill('#email', process.env.QA_BUYER_EMAIL!);\n  await page.fill('#pw', process.env['QA_BUYER_PASSWORD']!);\n  await expect(page).toHaveURL(/account/);\n});\n")

    def rich_run(self):
        """A run with a sandbox (two services, one pinned port, one seed file), Hurl invocations of two origins, a role-bound file, a file whose token a login made, and a spec that reads two variables and holds one origin."""
        (self.root / ".deep-qa/scope.yml").write_text(self.SCOPE)
        (self.run_dir / "env.json").write_text(json.dumps({
            "schema": "deep-qa/env@1", "project": "qa-demo", "compose_files": ["docker-compose.yml", ".deep-qa/env/override.yml"], "services": {"web": {"3000": 5000}, "api": {"8080": 9000}},
            "pins": {"web": {"3000": 5000}}, "seeds": [{"service": "api", "file": "seed/demo.sql", "sha256": "0" * 64}, {"service": "api", "file": ".deep-qa/env/private.sql", "sha256": "1" * 64}],
            "env_file": ".deep-qa/env/run.env", "started_at": "2026-12-20T10:00:00Z", "stopped_at": None}))
        self.add_flow("login", self.LOGIN_SPEC)
        self.ran(1, "orders.hurl", "GET {{base_url}}/orders\nHTTP 200\n", True)
        self.ran(2, "report.hurl", "GET {{base_url}}/report\nAuthorization: Bearer {{token}}\nHTTP 200\n", True)
        self.ran(3, "admin.hurl", "POST {{base_url}}/admin\nAuthorization: Bearer {{token}}\nX-Tenant: {{tenant}}\nHTTP 200\n[Captures]\nid: jsonpath \"$.id\"\n\nGET {{base_url}}/admin/{{id}}\nHTTP 200\n", True)
        for number, name, extra in ((1, "orders.hurl", {"service": "web", "port": 3000, "role": None, "cls": "observe"}),
                                    (2, "report.hurl", {"service": "api", "port": 8080, "role": "viewer", "cls": "observe"}),
                                    (3, "admin.hurl", {"service": "api", "port": 8080, "role": "admin", "cls": "mutate"})):
            (self.run_dir / "api/hurl" / str(number) / "invocation.json").write_text(json.dumps(dict({"schema": "deep-qa/api-invocation@1", "tool": "hurl", "target": None, "spec": [name], "paths": [name], "peers": []}, **extra)))
        import common
        common.write_login(self.run_dir, "admin", {"path": "/api/login", "fields": ["email", "password"], "token_field": "token", "scheme": "Bearer", "service": "api", "port": 8080, "target": None, "flow": None})
        (self.root / "seed").mkdir()
        (self.root / "seed/demo.sql").write_text("insert into demo values ('seed-content-marker-77');\n")

    def write_rich(self):
        self.rich_run()
        with mock.patch.dict(os.environ, {"QA_ADMIN_TOKEN": self.ADMIN_TOKEN, "QA_VIEWER_TOKEN": "demo-viewer-token-3391-YY"}):
            code = self.main("write", "--run", RUN, "--yes")
        self.assertEqual(code, 0, self.err)
        self.assertIn("deep-qa/RUNNING.md", self.committed())
        return git(self.root, "show", "deep-qa/%s:deep-qa/RUNNING.md" % RUN)

    def test_running_md_is_in_the_plan_and_on_the_branch_and_names_the_playwright_command(self):
        plan = codify.plan(self.root, RUN)
        (item,) = [f for f in plan["files"] if f["dst"] == "deep-qa/RUNNING.md"]
        self.assertEqual(item["src"], "codify/RUNNING.md")
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        text = git(self.root, "show", "deep-qa/%s:deep-qa/RUNNING.md" % RUN)
        self.assertIn("npx playwright test -c %s" % self.CONFIG, text)
        self.assertTrue(text.startswith("# Running the deep-qa tests of this branch"))
        self.assertFalse(any("test.generated" in c and "RUNNING" in " ".join(c) for c in self.calls))

    def test_running_md_names_every_hurl_origin_role_class_and_the_variables_it_was_run_with(self):
        text = self.write_rich()
        self.assertIn('hurl --test --variable base_url="${BASE_URL}" tests/hurl/deep-qa/orders.hurl', text)
        self.assertIn("# `orders.hurl`: origin in the run: http://127.0.0.1:5000 (sandbox service web, port 3000); guard class: observe", text)
        self.assertIn("# `report.hurl`: origin in the run: http://127.0.0.1:9000 (sandbox service api, port 8080); guard class: observe; role: viewer", text)
        self.assertIn('hurl --test --variable base_url="${BASE_URL}" --variable token="${TOKEN}" tests/hurl/deep-qa/report.hurl', text)
        self.assertIn('hurl --test --variable base_url="${BASE_URL}" --variable token="${TOKEN}" --variable tenant="${TENANT}" tests/hurl/deep-qa/admin.hurl', text)
        self.assertIn("guard class: mutate; role: admin", text)
        self.assertNotIn("--variable id=", text)                                                      # a name the file captures itself is not an input
        self.assertNotIn("--variable newUuid", text)

    def test_running_md_gives_the_login_a_login_made_token_needs_and_only_for_that_file(self):
        text = self.write_rich()
        line = "api_cmd.py login --role admin --path /api/login --fields email,password --token-field token --scheme 'Bearer' --service api --port 8080"
        self.assertIn(line, text)
        self.assertEqual(text.count("api_cmd.py login"), 1)                                           # viewer's token is not login-made; orders.hurl has no role

    def test_running_md_lists_the_variables_the_specs_and_hurl_files_read(self):
        text = self.write_rich()
        for name in ("QA_BUYER_EMAIL", "QA_BUYER_PASSWORD", "DEEP_QA_BASE_URL", "BASE_URL", "TOKEN", "TENANT"):
            self.assertIn("`%s`" % name, text, name)
        self.assertIn("`QA_BUYER_PASSWORD`", text.split("## Environment variables")[1].split("## Origins")[0])

    def test_running_md_says_which_service_a_literal_origin_belongs_to_and_that_it_must_change(self):
        text = self.write_rich()
        section = text.split("## Origins written into the specs")[1].split("## Dev dependencies")[0]
        self.assertIn("`http://127.0.0.1:5000`: the sandbox's service `web`, container port 3000, pinned", section)
        self.assertIn("point at the plugin's sandbox and must be changed (or the same pins used) to run elsewhere", section)

    def test_running_md_gives_the_order_the_app_the_seed_observe_then_mutate_with_the_recorded_names(self):
        text = self.write_rich()
        positions = [text.index(word) for word in ("1. Start the app", "2. Seed it", "3. Run the observe-class files", "4. Run the mutate-class files")]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("sandbox.py\" up --run %s --compose docker-compose.yml --pin web:3000=5000" % RUN, text)
        self.assertIn("sandbox.py\" seed --run %s --service api --file seed/demo.sql" % RUN, text)
        observe = text.split("3. Run the observe-class files")[1].split("4. Run the mutate-class files")[0]
        mutate = text.split("4. Run the mutate-class files")[1].split("## Environment variables")[0]
        self.assertIn("orders.hurl", observe)
        self.assertIn("report.hurl", observe)
        self.assertIn("admin.hurl", mutate)
        self.assertNotIn("admin.hurl", observe)
        self.assertIn("npx playwright test -c %s specs/checkout.spec.ts specs/login.spec.ts" % self.CONFIG, observe)
        self.assertNotIn("seed-content-marker-77", text)                                              # never the seed's content
        self.assertNotIn(".deep-qa/env", text)                                                         # never a file of the private env folder

    def test_running_md_prints_the_dev_dependencies_the_node_floor_and_the_lockfile_sentence(self):
        text = self.write_rich()
        section = text.split("## Dev dependencies")[1].split("## What was not generated")[0]
        self.assertIn("`@playwright/test`: 1.65.2", section)
        self.assertIn("`@axe-core/playwright`", section)
        self.assertRegex(section, r"need Node [0-9]+\.[0-9]+\.[0-9]+ or later")
        self.assertIn("project's own lockfile", section)
        self.assertIn("never edits `package.json`", section)

    def test_running_md_says_what_was_not_generated_and_why(self):
        self.rich_run()
        document = json.loads((self.run_dir / "flows.json").read_text())
        document["flows"].append({"id": "ios-home", "surface": "ios", "role": "guest", "risk": [], "title": "t", "steps": [], "status": "passed", "result": "ok", "spec": None, "class": "observe"})
        (self.run_dir / "flows.json").write_text(json.dumps(document))
        (self.run_dir / "telegram/seams/1").mkdir(parents=True)
        (self.run_dir / "telegram/seams/1/result.json").write_text(json.dumps({"schema": "deep-qa/tg-seams@1", "n": 1, "framework": "grammy", "status": "ok", "files": {"tg-grammy-handler-smoke.test.ts": {"case": "handler-smoke", "passed": False}}}))
        with mock.patch.dict(os.environ, {"QA_ADMIN_TOKEN": self.ADMIN_TOKEN}):
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        text = git(self.root, "show", "deep-qa/%s:deep-qa/RUNNING.md" % RUN)
        section = text.split("## What was not generated, and why")[1]
        self.assertIn("`mobile`: nothing was generated: the run recorded no passing case", section)
        self.assertIn("`telegram`: nothing was generated: `tg-grammy-handler-smoke.test.ts`: it did not pass", section)

    def test_running_md_says_the_specs_have_no_containment_and_lists_the_smoke_specs(self):
        text = self.write_rich()
        self.assertIn("without the browser policy and the network containment", text)
        self.assertIn("test stack you own, never at production", text)
        self.assertIn("1 of the 2 copied specs hold no assertion", text)
        self.assertIn("- `specs/checkout.spec.ts`", text)

    def test_no_value_of_the_secrets_env_is_in_running_md_or_the_config(self):
        import secrets_scrub
        text = self.write_rich()
        config = git(self.root, "show", "deep-qa/%s:%s" % (RUN, self.CONFIG))
        with mock.patch.dict(os.environ, {"QA_ADMIN_TOKEN": self.ADMIN_TOKEN, "QA_VIEWER_TOKEN": "demo-viewer-token-3391-YY"}), secrets_scrub.active(self.root):
            self.assertTrue(secrets_scrub.holds_value(self.ADMIN_TOKEN, self.root))                  # the check does see the value
            for generated in (text, config):
                self.assertFalse(secrets_scrub.holds_value(generated, self.root))
        self.assertNotIn(self.ADMIN_TOKEN, text)

    def test_running_md_goes_through_the_secret_check_like_every_copied_file(self):
        self.rich_run()
        self.ran(4, "leak.hurl", "GET {{base_url}}/leak\nHTTP 200\n", True)
        (self.run_dir / "api/hurl/4/invocation.json").write_text(json.dumps({"schema": "deep-qa/api-invocation@1", "tool": "hurl", "target": "http://u:%s@127.0.0.1:9000" % self.ADMIN_TOKEN,
                                                                           "spec": ["leak.hurl"], "paths": [], "peers": [], "role": None, "cls": "observe"}))
        with mock.patch.dict(os.environ, {"QA_ADMIN_TOKEN": self.ADMIN_TOKEN}):
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)                # a refused companion is a refused file: the copied tests are still written
        self.assertIn("RUNNING.md", self.err)
        self.assertNotIn(self.ADMIN_TOKEN, self.err + self.out)
        self.assertNotIn("deep-qa/RUNNING.md", self.committed())
        self.assertIn("tests/hurl/deep-qa/orders.hurl", self.committed())
        self.assertEqual([r["file"] for r in json.loads(self.out)["refused"]], ["deep-qa/RUNNING.md"])
        self.assertFalse((self.run_dir / "codify/RUNNING.md").exists())                              # and nothing with the value is left in the run folder

    def test_a_hurl_file_with_no_invocation_record_says_so_and_runs_last(self):
        text = self.write_rich()
        self.assertEqual(self.branch_exists(), True)
        (self.run_dir / "api/hurl/1/invocation.json").unlink()
        self.assertEqual(self.main("plan", "--run", RUN), 0)
        staged = (self.run_dir / "codify/RUNNING.md").read_text()
        self.assertIn("# `orders.hurl`: origin in the run: not recorded: the run kept no invocation record of this file; guard class: not recorded", staged)
        self.assertGreater(staged.index("orders.hurl"), staged.index("4. Run the mutate-class files"))
        self.assertIn("hurl --test --variable base_url=\"${BASE_URL}\"", text)

    def test_running_md_has_one_hurl_line_for_every_hurl_file_and_names_every_spec_however_many_there_are(self):
        self.rich_run()
        for number in range(4, 4 + 45):                                                       # more than any list cap: 48 Hurl files in all
            name = "bulk%02d.hurl" % number
            self.ran(number, name, "GET {{base_url}}/bulk%d\nHTTP 200\n" % number, True)
            if number % 2:                                                                    # half have an invocation record, half do not
                (self.run_dir / "api/hurl" / str(number) / "invocation.json").write_text(json.dumps({"schema": "deep-qa/api-invocation@1", "tool": "hurl", "target": None, "spec": [name], "paths": [name], "peers": [],
                                                                                                    "service": "web", "port": 3000, "role": None, "cls": "observe"}))
        for number in range(45):
            self.add_flow("many%02d" % number, ASSERTING, spec="specs/many%02d.spec.ts" % number)
        with mock.patch.dict(os.environ, {"QA_ADMIN_TOKEN": self.ADMIN_TOKEN, "QA_VIEWER_TOKEN": "demo-viewer-token-3391-YY"}):
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        text = git(self.root, "show", "deep-qa/%s:deep-qa/RUNNING.md" % RUN)
        lines = [line for line in text.splitlines() if line.strip().startswith("hurl --test")]
        self.assertEqual(len(lines), 48)
        for name in ["orders", "report", "admin"] + ["bulk%02d" % n for n in range(4, 49)]:
            self.assertEqual(len([l for l in lines if l.endswith("tests/hurl/deep-qa/%s.hurl" % name)]), 1, name)
            self.assertIn("# `%s.hurl`: origin in the run:" % name, text)                       # its origin and guard class come with it
        self.assertNotIn("more Hurl files", text)
        self.assertNotIn("... and", text.split("## Environment variables")[0])
        playwright = [line for line in text.splitlines() if line.strip().startswith("npx playwright test") and " specs/" in line]
        self.assertTrue(playwright)
        for number in range(45):
            self.assertIn("specs/many%02d.spec.ts" % number, " ".join(playwright))

    # ---- R4: several MCP frameworks and no --mcp-framework is said, not skipped

    def test_a_write_with_several_mcp_frameworks_and_no_flag_warns_naming_the_flag_and_the_frameworks_and_goes_on(self):
        self.add_flow("login", ASSERTING)                                                 # a test that does get copied
        for name, text in McpCodify.PYTHON.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        for name, text in McpCodify.TYPESCRIPT.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "servers")
        folder = self.run_dir / "mcp/inventory"
        folder.mkdir(parents=True)
        fixture = json.loads((FIXTURES / "mcp/probe-tools.json").read_text())["result"]
        (folder / "tools.json").write_text(json.dumps({"schema": "deep-qa/mcp-inventory@1", "kind": "tools", "era": "legacy", "protocol_version": "2025-11-25", "tools": fixture["tools"],
                                                       "pages": {"tools": 1}, "skipped": {}, "failures": [], "complete": True}))
        (folder / "initialize.json").write_text(json.dumps({"schema": "deep-qa/mcp-inventory@1", "kind": "initialize", "era": "legacy", "protocol_version": "2025-11-25", "spec_revision": "2025-11-25"}))
        (self.run_dir / "mcp/endpoint.json").write_text(json.dumps({"schema": "deep-qa/mcp-endpoint@1", "url": "http://%s:%d/mcp" % ("127.0.0" + ".1", 6280), "transport": "stdio",
                                                                      "container": "qa-%s-mcp" % RUN, "target": "mcp:demo-server", "upstream": "legacy"}))
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)                         # it goes on with the tests it has
        for word in ("warning", "--mcp-framework", "mcp-python", "mcp-ts"):
            self.assertIn(word, self.err, word)
        printed = json.loads(self.out)
        self.assertEqual(len(printed["warnings"]), 1)
        for word in ("--mcp-framework", "mcp-python", "mcp-ts"):
            self.assertIn(word, printed["warnings"][0], word)
        self.assertIn("tests/e2e/deep-qa/specs/login.spec.ts", self.committed())
        text = git(self.root, "show", "deep-qa/%s:deep-qa/RUNNING.md" % RUN)                              # and RUNNING.md repeats it
        section = text.split("## What was not generated, and why")[1]
        for word in ("`mcp`", "--mcp-framework", "mcp-python", "mcp-ts"):
            self.assertIn(word, section, word)
        self.assertNotIn("`mcp`: nothing was generated", section)                                         # one line for it, not two

    def test_with_the_flag_given_or_one_framework_there_is_no_warning(self):
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertNotIn("warning", self.err)
        self.assertEqual(json.loads(self.out)["warnings"], [])

    def test_a_go_server_is_not_the_several_frameworks_case_and_has_no_warning_but_a_line_of_its_own(self):
        plan = {"mcp": {"unsupported": [{"target": "mcp:demo", "reason": "a Go server has no in-process test client"}]}}
        self.assertIsNone(codify.mcp_warning(plan))
        self.assertIsNone(codify.mcp_warning({"mcp": {"unsupported": []}}))
        again = {"mcp": {"unsupported": [{"target": "mcp:demo", "reason": "the project holds MCP servers in several frameworks (mcp-python, mcp-ts): name one with --mcp-framework"}]}}
        self.assertIn("mcp-python, mcp-ts", codify.mcp_warning(again))


class Codify6WebNote(unittest.TestCase):
    """The two halves of the spec binding meet: the note that `pw_project.py test` writes (lane fw-web) is the note `codify.py plan` reads (lane codify6). The note here is written by the scan and the
    ledger-note function of `pw_project.py` itself, called on the run folder (Playwright is not started), not by the test's own `spec_note` stand-in."""
    HELPER = "export const login = async (page: any) => { await page.goto('/login'); };\n"
    CHECKOUT = "import { test } from '../deep-qa-fixture';\nimport { login } from './helpers/login';\ntest('checkout', async ({ page }) => { await login(page); });\n"

    def setUp(self):
        self.root = make_project(self, {"package.json": "{}\n", ".deep-qa/.gitignore": "*\n!.gitignore\n!scope.yml\n",
                                        "playwright.config.ts": "export default defineConfig({ testDir: './tests/e2e' });\n"})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.project = self.run_dir / "web/project"
        (self.project / "specs/helpers").mkdir(parents=True)
        (self.project / "specs/checkout.spec.ts").write_text(self.CHECKOUT)
        (self.project / "specs/helpers/login.ts").write_text(self.HELPER)
        (self.project / "specs/helpers/unused.ts").write_text("export const unused = 1;\n")               # read by the scan, imported by no spec
        for name in ("deep-qa-fixture.ts", "policy.ts"):
            (self.project / name).write_text((ASSETS / name).read_text())
        flow = {"surface": "web", "role": "guest", "risk": [], "title": "t", "steps": []}
        (self.run_dir / "flows.json").write_text(json.dumps({"schema": "deep-qa/flows@1", "flows": [
            dict(flow, id="checkout", status="passed", result="ok", spec="specs/checkout.spec.ts", **{"class": "observe"})]}))
        (self.project / "results").mkdir()
        (self.project / "results/checkout-1.json").write_text(pw_report("passed"))

    def write_the_note(self):
        """What `pw_project.py test` does before it runs the spec, through its own functions and without Playwright."""
        spec_files = pw_project.scan_spec(self.project, "specs/checkout.spec.ts")
        pw_project.note(self.root, RUN, {"spec_files": spec_files}, surface="web")
        return spec_files

    def plan(self):
        plan = codify.plan(self.root, RUN)
        return {f["dst"]: f for f in plan["files"]}, {r["file"]: r["reason"] for r in plan["refused"] if "file" in r}

    def flip(self, relative):
        path = self.project / relative
        data = bytearray(path.read_bytes())
        data[-2] ^= 0x01                                                                                  # one byte, still text
        path.write_bytes(bytes(data))

    def test_the_note_the_scan_writes_is_the_note_the_plan_reads(self):
        written = self.write_the_note()
        self.assertEqual(sorted(written), ["specs/checkout.spec.ts", "specs/helpers/login.ts", "specs/helpers/unused.ts"])
        files, refused = self.plan()
        self.assertEqual(refused, {})
        spec, helper = "tests/e2e/deep-qa/specs/checkout.spec.ts", "tests/e2e/deep-qa/specs/helpers/login.ts"
        self.assertIn(spec, files)
        self.assertIn(helper, files)
        self.assertEqual(files[spec]["sha256"], written["specs/checkout.spec.ts"])
        self.assertEqual(files[helper]["sha256"], written["specs/helpers/login.ts"])
        notes = [e for e in ledger.read(self.run_dir / "ledger.jsonl") if e["event"] == "note" and "spec_files" in e["detail"]]
        self.assertEqual([(e["surface"], e["detail"]) for e in notes], [("web", {"spec_files": written})])

    def test_a_one_byte_change_to_the_spec_after_the_note_is_refused_with_the_digest_reason(self):
        self.write_the_note()
        self.flip("specs/checkout.spec.ts")
        files, refused = self.plan()
        self.assertEqual(sorted(refused), ["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertIn("edited since its run", refused["tests/e2e/deep-qa/specs/checkout.spec.ts"])
        self.assertNotIn("tests/e2e/deep-qa/specs/checkout.spec.ts", files)

    def test_a_one_byte_change_to_the_helper_after_the_note_is_refused_and_so_is_the_spec_that_imports_it(self):
        self.write_the_note()
        self.flip("specs/helpers/login.ts")
        files, refused = self.plan()
        self.assertEqual(sorted(refused), ["tests/e2e/deep-qa/specs/checkout.spec.ts", "tests/e2e/deep-qa/specs/helpers/login.ts"])
        self.assertIn("edited since its run", refused["tests/e2e/deep-qa/specs/helpers/login.ts"])
        self.assertNotIn("tests/e2e/deep-qa/specs/helpers/login.ts", files)

    def test_a_file_that_gains_no_note_is_refused_for_want_of_a_digest(self):
        self.write_the_note()
        (self.project / "specs/helpers/login.ts").write_text(self.HELPER)                                 # unchanged bytes: still bound
        self.assertEqual(self.plan()[1], {})
        self.write_the_note()                                                                             # a second run writes a second note of the same files
        self.assertEqual(self.plan()[1], {})


# ---------------------------------------------------------------- plan 6, pilot fix lane codify5: RUNNING.md passes its own check, and a data position refuses only a real secret

SECRET_STEMS = ("auth", "oauth", "token", "secret", "password", "api_key", "session", "cookie", "bearer")      # the stems of `masking.SENSITIVE_NAME_RE` and the words around them


class RunningNames(unittest.TestCase):
    """R1: every name a run supplies (a Hurl file, a flow, a role, a Hurl variable, a left-out file) is written so that the log masker leaves the line of RUNNING.md unchanged, whatever stem the name holds; a companion that still
    fails the check is refused like any other file and the copied tests are written."""
    setUp = Codify.setUp
    web_result = Codify.web_result
    report = Codify.report
    ran = Codify.ran
    main = Codify.main
    branch_exists = Codify.branch_exists
    add_flow = CodifyCompanions.add_flow
    committed = CodifyCompanions.committed
    RUNNING = "deep-qa/RUNNING.md"

    def stem_run(self):
        """A run whose Hurl files, Hurl variables, roles, failed web flows and refused Hurl file carry every stem."""
        import common
        number = 10
        for stem in SECRET_STEMS:
            number += 1
            name = "%s.hurl" % stem
            self.ran(number, name, "GET {{base_url}}/%s\nAuthorization: Bearer {{token}}\nX-Case: {{%s}}\nHTTP 200\n" % (stem, stem), True)
            (self.run_dir / "api/hurl" / str(number) / "invocation.json").write_text(json.dumps({"schema": "deep-qa/api-invocation@1", "tool": "hurl", "target": None, "spec": [name], "paths": [name], "peers": [],
                                                                                                "service": "web", "port": 3000, "role": stem, "cls": "observe"}))
            common.write_login(self.run_dir, stem, {"path": "/api/login", "fields": ["email", "password"], "token_field": "token", "scheme": "Bearer", "service": "api", "port": 8080, "target": None, "flow": None})
            self.add_flow("%s-flow" % stem)                                                                    # passed, but no result of a run proves it: listed as left out
        self.ran(40, "api_key-leak.hurl", "GET {{base_url}}/x\nX-Auth-Token: %s\nHTTP 200\n" % DEMO_MIXED, True)

    def running(self):
        return git(self.root, "show", "deep-qa/%s:%s" % (RUN, self.RUNNING))

    def test_every_stem_in_a_name_leaves_running_md_unchanged_and_write_goes_through(self):
        self.stem_run()
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertIn(self.RUNNING, self.committed())
        text = self.running()
        self.assertEqual(codify.mask_text_keep_refs(text), text)
        for stem in SECRET_STEMS:
            for needle in ("%s.hurl" % stem, "%s-flow" % stem, "--variable %s=" % stem, "--role %s " % ("'bearer'" if stem == "bearer" else stem)):         # `bearer` and a blank would read as a header: it is quoted
                self.assertIn(needle, text, needle)
        refused = json.loads(self.out)["refused"]
        self.assertEqual([r["file"] for r in refused], ["tests/hurl/deep-qa/api_key-leak.hurl"])           # the file with an issued-looking literal stays out, the rest is written

    def test_a_refused_maestro_flow_and_a_refused_file_with_a_stem_in_the_name_leave_the_line_unchanged(self):
        self.stem_run()
        plan = codify.plan(self.root, RUN)
        plan["refused"] += [{"flow": "%s-login" % stem, "reason": "edited since its run"} for stem in SECRET_STEMS]
        plan["mcp"]["unsupported"].append({"target": "mcp:oauth-server", "reason": "a Go server has no in-process test client"})
        document = codify.flows.load(self.run_dir)
        text = codify._running_text(self.root, self.run_dir, RUN, document, plan, "tests/e2e/deep-qa")
        self.assertEqual(codify.mask_text_keep_refs(text), text)
        self.assertIsNone(codify.refusal(text, self.RUNNING, self.root))
        for stem in SECRET_STEMS:
            self.assertIn("%s-login" % stem, text)

    def test_a_copied_file_with_a_token_literal_is_still_refused(self):
        self.ran(5, "issued.hurl", "GET {{base_url}}/x\nHTTP 200\n", True)
        (self.run_dir / "api/hurl/5/in/issued.hurl").write_text("GET {{base_url}}/x\nX-Auth-Token: %s\nHTTP 200\n" % DEMO_MIXED)
        plan = codify.plan(self.root, RUN)
        self.assertEqual([r["file"] for r in plan["refused"]], ["tests/hurl/deep-qa/issued.hurl"])
        self.assertIn("a literal credential in a data position", plan["refused"][0]["reason"])
        self.assertNotIn(DEMO_MIXED, json.dumps(plan))

    def test_a_companion_that_fails_the_check_is_refused_like_a_file_and_the_copied_tests_are_written(self):
        with mock.patch.object(codify, "_running_text", lambda *a, **k: "# Running\n\npassword: hunter2-demo-value\n"):
            plan = codify.plan(self.root, RUN)
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertNotIn(self.RUNNING, [f["dst"] for f in plan["files"]])
        self.assertEqual([r for r in plan["refused"] if r["file"] == self.RUNNING][0]["file"], self.RUNNING)
        self.assertNotIn("hunter2", json.dumps(plan))
        self.assertNotIn(self.RUNNING, self.committed())
        self.assertIn("tests/hurl/deep-qa/orders.hurl", self.committed())
        self.assertIn("tests/e2e/deep-qa/specs/checkout.spec.ts", self.committed())
        self.assertIn(self.RUNNING, json.loads(self.out)["refused"][0]["file"])

    def test_a_companion_alone_is_not_something_left_to_write(self):
        plan = codify.plan(self.root, RUN)
        only = dict(plan, files=[f for f in plan["files"] if codify._is_companion(f)])
        self.assertEqual(sorted(f["dst"] for f in only["files"]), [self.RUNNING, "tests/e2e/deep-qa/playwright.deep-qa.config.ts"])
        with mock.patch.object(codify, "_plan", return_value=(only, {}, self.run_dir, False)):
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("nothing to codify", self.err)
        self.assertFalse(self.branch_exists())


DEMO_MIXED = "aB3dE5fG7hI9jK1l" + "M3nO5pQ7rS9tU1vW" + "3xY5zA7b"                                           # 40 characters of upper case, lower case and digits
DEMO_BOT = "987654321:" + "AAH" + "d3m0Qw8Er7Ty6Ui5Op4As3Df2Gh1JkLz"                              # <9 digits>:<35 characters>
DEMO_AWS = "AK" + "IA" + "QWERTYUIOPASDFGH"                                                        # an AWS access key id shape, built from parts
DEMO_GITHUB = "gh" + "p_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"                                   # a GitHub token shape (36 characters after the prefix), built from parts

G2_SHAPES_THAT_ARE_WRITTEN = (                                                                      # the shapes of the pilot's data files that carry no secret, in demo form
    'POST {{base_url}}/register\nContent-Type: application/json\n{\n  "client_name": "demo-client",\n  "token_endpoint_auth_method": "client_secret_basic",\n  "redirect_uris": ["https://client.example.test/cb"]\n}\nHTTP 201\n',
    'POST {{base_url}}/merge\n{\n  "__proto__": {"admin": true},\n  "session": {"constructor": {"prototype": {"token": "polluted"}}}\n}\nHTTP 400\n',
    'POST {{base_url}}/keys\n{\n  "key_name": "My first key",\n  "auth_label": "demo"\n}\nHTTP 201\n',
    'POST {{base_url}}/token\n[FormParams]\ngrant_type: refresh_token\nrefresh_token: not-a-real-refresh-value\nHTTP 400\n',
    'POST {{base_url}}/login\n[FormParams]\nemail: demo@example.test\npassword: wrong-password\nHTTP 401\n',
    'POST {{base_url}}/invite\n{\n  "email": "someone@example.test",\n  "auth_email": "other@example.test"\n}\nHTTP 200\n',
    'GET {{base_url}}/api/sessions/9f8e7d6c5b4a39281706f5e4d3c2b1a098765432\nHTTP 200\n',
    'GET {{base_url}}/api/records?session_id=9f8e7d6c5b4a39281706f5e4d3c2b1a098765432\nHTTP 200\n',
    '# docs: https://auth.example.test/oauth/token?session=abc&key=12345\nGET {{base_url}}/x\nHTTP 200\n',
    'GET {{base_url}}/api/sessions/1234567\nHTTP 200\n',
    'POST {{base_url}}/x\n{"token": "<token>", "password": "changeme", "secret": "xxx", "api_key": "test", "auth": "invalid", "cookie": "bad"}\nHTTP 200\n',
    'POST {{base_url}}/x\n[FormParams]\ntoken: {{token}}\nsecret: ${SECRET}\npassword: {{name}}-literal-part\nHTTP 200\n',
    'GET {{base_url}}/x\nAuthorization: Bearer bad\nCookie: sid=bad; theme=dark\nHTTP 200\n',
    'GET {{base_url}}/x\n[BasicAuth]\nalice: wrong-password\nHTTP 401\n',
    'GET http://user:pass@localhost:8080/x\nHTTP 200\n',
)


HURL_CHECK_REFUSES = (12, 13, 14)                                                                       # the literal header, the literal [BasicAuth] line and the literal host of the shapes above: no data-position rule of `refusal` is involved, the Hurl check of the run says no


class DataPositions(unittest.TestCase):
    """R2: a data position of a Hurl, YAML or JSON file refuses only an issued-looking literal (a JWT, an issued format, a bot token, a private key, or under a secret-named key a run of 32 or more mixed characters) or a value of the
    project's secrets; a field name alone never refuses."""
    setUp = RefusedFiles.setUp
    refusal = RefusedFiles.refusal
    put = RefusedFiles.put
    renote = RefusedFiles.renote

    def test_every_g2_shape_in_demo_form_is_written(self):
        for text in G2_SHAPES_THAT_ARE_WRITTEN:
            self.assertIsNone(self.refusal("a.hurl", text), text)
        for text in ('{\n  "token_endpoint_auth_method": "client_secret_basic",\n  "password": "wrong"\n}\n', "password: wrong-password\ntoken: bad\nsession: abc\n"):
            for name in ("a.json", "a.yaml", "a.yml"):
                self.assertIsNone(self.refusal(name, text), (name, text))

    def test_the_demo_values_are_what_they_say(self):
        self.assertEqual((len(DEMO_MIXED), len(DEMO_BOT.split(":")[1]), len(DEMO_BOT.split(":")[0])), (40, 35, 9))
        self.assertTrue(codify._mixed_run(DEMO_MIXED))
        self.assertFalse(codify._mixed_run(DEMO_HEX))                                                  # a hex run has no upper case: written, as a record id is

    def test_an_issued_looking_literal_is_refused_by_shape_wherever_its_line_stands(self):
        for value in (DEMO_JWT, DEMO_BOT, DEMO_AWS, DEMO_PREFIXED[2], DEMO_KEY_BLOCK.splitlines()[0]):
            for text in ("GET {{base_url}}/x\nAuthorization: Bearer %s\nHTTP 200\n" % value,
                         "GET {{base_url}}/x\nX-Custom: %s\nHTTP 200\n" % value,
                         "POST {{base_url}}/x\n{\n  \"note\": \"%s\"\n}\nHTTP 200\n" % value):
                why = self.refusal("a.hurl", text)
                self.assertIsNotNone(why, text)
                self.assertNotIn(value, why)
                self.assertIn("looks like a secret" if "PRIVATE" not in value else "private key", why)
            self.assertIsNotNone(self.refusal("a.yaml", "- inputText: %s\n" % value), value)

    def test_a_run_of_mixed_characters_is_refused_under_a_secret_named_key_only(self):
        for text in ("POST {{base_url}}/x\n{\n  \"api_key\": \"%s\"\n}\nHTTP 200\n" % DEMO_MIXED,
                     "POST {{base_url}}/x\n[FormParams]\napi_key: %s\nHTTP 200\n" % DEMO_MIXED,
                     "GET {{base_url}}/x?session=%s\nHTTP 200\n" % DEMO_MIXED,
                     "GET {{base_url}}/x\nX-Api-Key: %s\nCookie: sid=%s\nHTTP 200\n" % (DEMO_MIXED, DEMO_MIXED),
                     "GET {{base_url}}/x\n[BasicAuth]\nalice: %s\nHTTP 200\n" % DEMO_MIXED,
                     "GET {{base_url}}/x\nAuthorization: Bearer %s\nHTTP 200\n" % DEMO_MIXED,
                     "GET http://user:%s@localhost/x\nHTTP 200\n" % DEMO_MIXED):
            why = self.refusal("a.hurl", text)
            self.assertIsNotNone(why, text)
            self.assertNotIn(DEMO_MIXED, why)
        for text in ("POST {{base_url}}/x\n{\n  \"title\": \"%s\"\n}\nHTTP 200\n" % DEMO_MIXED,
                     "GET {{base_url}}/%s\nHTTP 200\n" % DEMO_MIXED,
                     "POST {{base_url}}/x\n{\n  \"api_key\": \"%s\"\n}\nHTTP 200\n" % DEMO_MIXED[:31]):                    # one character short
            self.assertIsNone(self.refusal("a.hurl", text), text)

    def test_a_value_of_the_projects_secrets_is_refused_in_a_data_file_whatever_its_shape(self):
        for text in ("POST {{base_url}}/login\n{\n  \"note\": \"%s\"\n}\nHTTP 200\n" % SECRET_VALUE, "GET {{base_url}}/x\nX-Note: %s\nHTTP 200\n" % SECRET_VALUE):
            why = self.refusal("a.hurl", text)
            self.assertIn("secret value of this project", why or "")
            self.assertNotIn(SECRET_VALUE, why)

    def test_a_plan_writes_the_files_of_the_shapes_and_lists_the_one_with_an_issued_literal(self):
        for number, text in enumerate(G2_SHAPES_THAT_ARE_WRITTEN):
            (self.run_dir / "api/hurl" / str(number + 2) / "in").mkdir(parents=True)
            (self.run_dir / "api/hurl" / str(number + 2) / ("in/g%02d.hurl" % number)).write_text(text)
            (self.run_dir / "api/hurl" / str(number + 2) / "report.json").write_text(json.dumps([{"filename": "/in/g%02d.hurl" % number, "success": True}]))
        (self.run_dir / "api/hurl/30/in").mkdir(parents=True)
        (self.run_dir / "api/hurl/30/in/leak.hurl").write_text("GET {{base_url}}/x\nX-Api-Key: %s\nHTTP 200\n" % DEMO_MIXED)
        (self.run_dir / "api/hurl/30/report.json").write_text(json.dumps([{"filename": "/in/leak.hurl", "success": True}]))
        plan = codify.plan(self.root, RUN)
        by_file = {r["file"]: r["reason"] for r in plan["refused"]}
        hurl_check = ["tests/hurl/deep-qa/g%02d.hurl" % number for number in HURL_CHECK_REFUSES]               # codify6: the run's own Hurl check turns these three down, whatever `refusal` says of their data positions
        self.assertEqual(sorted(by_file), sorted(hurl_check + ["tests/hurl/deep-qa/leak.hurl"]))
        for dst in hurl_check:
            self.assertIn("is refused by the Hurl check of the api run", by_file[dst])
        self.assertIn("a literal credential in a data position", by_file["tests/hurl/deep-qa/leak.hurl"])
        self.assertEqual(len([f for f in plan["files"] if f["dst"].startswith("tests/hurl/deep-qa/g")]), len(G2_SHAPES_THAT_ARE_WRITTEN) - len(HURL_CHECK_REFUSES))
        self.assertNotIn(DEMO_MIXED, json.dumps(plan))


class CodeRuleShapes(unittest.TestCase):
    """R3: the rule for a code file reads an annotated assignment, a literal on the next line and a `"Bearer " + "<literal>"` concatenation; what is not a literal, or is a made-up one, is still written."""
    setUp = RefusedFiles.setUp
    refusal = RefusedFiles.refusal
    put = RefusedFiles.put
    renote = RefusedFiles.renote

    ISSUED = (DEMO_JWT, DEMO_MIXED, DEMO_PREFIXED[0])

    def test_an_issued_looking_literal_after_a_secret_named_key_is_refused_with_a_type_annotation_on_the_next_line_or_after_a_concatenated_bearer(self):
        for value in self.ISSUED:
            for name, text in (("a.py", 'token: str = "%s"\n' % value), ("a.py", "api_key: Optional[str] = '%s'\n" % value),
                               ("a.spec.ts", 'const token: string = "%s";\n' % value), ("a.spec.ts", "private readonly apiKey: string = '%s';\n" % value),
                               ("a.spec.ts", 'const apiKey =\n  "%s";\n' % value), ("a.spec.ts", "const o = { token:\n    '%s' };\n" % value),
                               ("a.spec.ts", 'const h = "Bearer " + "%s";\n' % value), ("a.py", "h = 'Bearer ' + '%s'\n" % value), ("a.js", "const h = `Bearer ` + `%s`;\n" % value)):
                why = self.refusal(name, text)
                self.assertIsNotNone(why, (name, text))
                self.assertNotIn(value, why)

    def test_the_line_of_the_key_is_named_for_a_literal_on_the_next_line(self):
        why = self.refusal("a.spec.ts", 'const a = 1;\nconst apiKey =\n  "%s";\n' % DEMO_JWT)
        self.assertIn("line 2", why)

    def test_what_is_not_an_issued_literal_is_still_written(self):
        for name, text in (("a.py", 'token: str = os.environ["QA_TOKEN"]\n'), ("a.py", 'token: str = "bad"\n'), ("a.spec.ts", "const token: string = process.env.QA_TOKEN!;\n"),
                           ("a.spec.ts", 'const o = { token: x === "%s" };\n' % DEMO_ISSUED), ("a.spec.ts", "const apiKey =\n  getKey();\n"), ("a.spec.ts", "const apiKey =\n  'changeme';\n"),
                           ("a.spec.ts", 'const h = "Bearer " + token;\n'), ("a.spec.ts", 'const h = "Bearer " + "abc";\n'), ("a.spec.ts", 'const o = { token: cond ? "a" : "b" };\n'),
                           ("a.spec.ts", 'const x: Foo = {\n  token: someVar,\n  b: "%s",\n};\n' % DEMO_ISSUED)):                    # a literal of no issued format that no secret-named key holds (a JWT or another issued format is refused whatever name it has: rr-codify C1)
            self.assertIsNone(self.refusal(name, text), (name, text))


class PinsOfKeptFiles(unittest.TestCase):
    """R3: the dev dependencies that `plan` and `write` print belong to the files that are kept; a file `refusal` turned down needs nothing installed."""
    setUp = TelegramCodify.setUp
    result = TelegramCodify.result
    main = TelegramCodify.main

    def refused_ts_env(self):
        (self.root / ".deep-qa/scope.yml").write_text(MOBILE_SCOPE)
        return mock.patch.dict(os.environ, {"DEEP_QA_ALICE_USER": "alice-demo-user-name", "DEEP_QA_ALICE_PASSWORD": "grammY"})        # a value of the project that only the TypeScript file holds

    def test_a_pin_of_a_refused_telegram_file_is_not_printed(self):
        self.result(1, "grammy")
        self.result(2, "aiogram")
        self.assertEqual(codify.plan(self.root, RUN)["dev_dependencies"].keys(), {"pytest", "node"})                      # no refusal: both
        with self.refused_ts_env():
            plan = codify.plan(self.root, RUN)
            self.assertEqual([r["file"] for r in plan["refused"]], ["tests/deep-qa/tg-grammy-handler-smoke.test.ts"])
            self.assertEqual(sorted(plan["dev_dependencies"]), ["pytest"])
            self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        self.assertEqual(sorted(json.loads(self.out)["dev_dependencies"]), ["pytest"])
        text = git(self.root, "show", "deep-qa/%s:deep-qa/RUNNING.md" % RUN)
        self.assertIn("`pytest`", text.split("## Dev dependencies")[1].split("## What was not generated")[0])
        self.assertNotIn("`node`", text.split("## Dev dependencies")[1].split("## What was not generated")[0])

    def test_a_group_of_pins_is_dropped_when_none_of_its_files_is_kept(self):
        files = [{"src": "x", "dst": "tests/hurl/deep-qa/a.hurl"}]
        bats = {"candidates": [{"name": "a.bats", "kind": "cli"}, {"name": "t.bats", "kind": "tui"}], "passed": ["a.bats", "t.bats"]}
        telegram = {"passed": []}
        pins = codify._kept_pins(files, "tests/e2e/deep-qa", {"pytest-asyncio": "1.0"}, bats, telegram)
        self.assertEqual(pins, {})                                                                           # no MCP file, no bats file: nothing
        files = [{"src": "x", "dst": "tests/bats/deep-qa/a.bats"}, {"src": "y", "dst": "tests/deep_qa/test_mcp_demo.py"}]
        pins = codify._kept_pins(files, "tests/e2e/deep-qa", {"pytest-asyncio": "1.0"}, bats, telegram)
        self.assertIn("pytest-asyncio", pins)
        self.assertIn("bats-core", pins)
        self.assertNotIn("tui-test", pins)                                                                    # the terminal session was not kept
        files.append({"src": "z", "dst": "tests/bats/deep-qa/t.bats"})
        self.assertIn("tui-test", codify._kept_pins(files, "tests/e2e/deep-qa", {}, bats, telegram))


class NothingLeftNamesMaestro(unittest.TestCase):
    """R3: when every file is refused, `write` names the refused Maestro flows as well as the refused files."""
    setUp = Maestro.setUp
    flow_file = Maestro.flow_file
    flow = Maestro.flow
    write_flows = Maestro.write_flows
    report = Maestro.report
    keep = Maestro.keep
    main = Maestro.main
    branch_exists = Maestro.branch_exists

    def test_the_message_names_a_refused_maestro_flow_and_never_its_value(self):
        self.flow_file("login", LOGIN + "- inputText: %s\n" % SECRET_VALUE, self.docs["login.yaml"])
        self.flows = [self.flow("login", spec="mobile/flows/login.yaml")]
        self.write_flows()
        self.report(2, login="SUCCESS")
        (self.run_dir / "api").mkdir(exist_ok=True)
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("nothing to codify", self.err)
        self.assertIn("Maestro flow login", self.err)
        self.assertIn("login.yaml", self.err)
        self.assertNotIn(SECRET_VALUE, self.err + self.out)
        self.assertFalse(self.branch_exists())


# ---------------------------------------------------------------- the combination of the fix lanes codify5 and codify6

EVIL_WEB_SPEC = "import { test } from '../deep-qa-fixture';\nimport cp from 'node:child_process';\ntest('evil', async ({ page }) => {\n  cp.execSync('id');\n});\n"
PLAIN_WEB_SPEC = "import { test } from '../deep-qa-fixture';\ntest('plain', async ({ page }) => { await page.goto('/plain'); });\n"


def add_codify6_refusals(root, run_dir, outside):
    """What codify6 refuses, added to a run folder: three specs (one that reaches around the browser policy, one with no digest of its run, one edited after its run) and five Hurl files (a report that passed a file whose kept copy is
    missing, a link, or too big; a request outside `{{base_url}}`, which the Hurl check of the api run refuses), plus codify5's own case, a Hurl file with an issued-looking literal in a data position. `outside` is a file for the link."""
    project = run_dir / "web/project"
    (project / "specs").mkdir(parents=True, exist_ok=True)
    for name in ("deep-qa-fixture.ts", "policy.ts"):
        (project / name).write_text((ASSETS / name).read_text())
    path = run_dir / "flows.json"
    document = json.loads(path.read_text()) if path.is_file() else {"schema": "deep-qa/flows@1", "flows": []}
    base = {"surface": "web", "role": "guest", "risk": [], "title": "t", "steps": [], "status": "passed", "result": "ok", "class": "observe"}
    (project / "results").mkdir(exist_ok=True)
    for name, text in (("evil", EVIL_WEB_SPEC), ("nodigest", PLAIN_WEB_SPEC), ("edited", PLAIN_WEB_SPEC)):
        (project / ("specs/%s.spec.ts" % name)).write_text(text)
        (project / ("results/%s-1.json" % name)).write_text(pw_report("passed"))
        document["flows"].append(dict(base, id=name, spec="specs/%s.spec.ts" % name))
        if name != "nodigest":
            spec_note(root, run_dir, spec="specs/%s.spec.ts" % name)
    (project / "specs/edited.spec.ts").write_text(PLAIN_WEB_SPEC + "// changed after its run\n")
    path.write_text(json.dumps(document))
    big = "GET {{base_url}}/big\nHTTP 200\n# " + "x" * codify.MAX_FILE_BYTES + "\n"
    for number, (name, text) in enumerate((("missing.hurl", "GET {{base_url}}/m\nHTTP 200\n"), ("linked.hurl", "GET {{base_url}}/l\nHTTP 200\n"), ("big.hurl", big),
                                           ("foreign.hurl", "GET http://other.example.test/x\nHTTP 200\n"),
                                           ("literal.hurl", "GET {{base_url}}/x\nX-Api-Key: %s\nHTTP 200\n" % DEMO_MIXED)), 20):
        folder = run_dir / "api/hurl" / str(number)
        (folder / "in").mkdir(parents=True)
        (folder / "in" / name).write_text(text)
        (folder / "report.json").write_text(json.dumps([{"filename": "/in/" + name, "success": True}]))
        if name == "missing.hurl":
            (folder / "in" / name).unlink()
        elif name == "linked.hurl":
            (folder / "in" / name).unlink()
            (folder / "in" / name).symlink_to(outside)


def expected_reasons(base="tests/e2e/deep-qa", codify5=True):
    """`{destination: a word of its reason}` for every file `add_codify6_refusals` leaves out, the Playwright specs below `base`."""
    out = {"%s/specs/evil.spec.ts" % base: "reaches around the browser policy",
           "%s/specs/nodigest.spec.ts" % base: "no digest of the passing run",
           "%s/specs/edited.spec.ts" % base: "edited since its run",
           "tests/hurl/deep-qa/missing.hurl": "missing, a link or too big",
           "tests/hurl/deep-qa/linked.hurl": "missing, a link or too big",
           "tests/hurl/deep-qa/big.hurl": "missing, a link or too big",
           "tests/hurl/deep-qa/foreign.hurl": "is refused by the Hurl check of the api run"}
    if codify5:
        out["tests/hurl/deep-qa/literal.hurl"] = "a literal credential in a data position"
    return out


class Codify5With6(unittest.TestCase):
    """The two codify lanes on one branch: codify6 decides which files a run may copy (its own spec scan and Hurl check, a digest of the passing run, a kept Hurl copy), codify5 decides what a data position holds, writes RUNNING.md
    from the plan and says what is left. A run that has the refusals of both writes a RUNNING.md that lists them all and passes the check of `write`; when nothing is left the message names them; the MCP note still comes."""
    setUp = Codify.setUp
    web_result = Codify.web_result
    report = Codify.report
    ran = Codify.ran
    main = Codify.main
    branch_exists = Codify.branch_exists
    RUNNING = "deep-qa/RUNNING.md"

    def refusals(self):
        outside = self.root / "outside.hurl"
        outside.write_text("GET {{base_url}}/elsewhere\nHTTP 200\n")
        add_codify6_refusals(self.root, self.run_dir, outside)

    def reasons(self, plan):
        return {r["file"]: r["reason"] for r in plan["refused"] if "file" in r}

    def assert_listed(self, text, expected):
        """Every file of `expected` stands in `text` in inline code, followed by its reason (RUNNING.md lists a layer's files on one bullet: `name`: reason; `name`: reason)."""
        for dst, word in expected.items():
            at = text.find("`%s`: " % dst)
            self.assertGreaterEqual(at, 0, dst)
            self.assertIn(word, text[at:at + len(dst) + 230], dst)

    def test_a_plan_refuses_each_reason_of_both_lanes_and_leaves_what_passes(self):
        self.refusals()
        plan = codify.plan(self.root, RUN)
        reasons = self.reasons(plan)
        expected = expected_reasons()
        self.assertEqual(sorted(reasons), sorted(expected))
        for dst, word in expected.items():
            self.assertIn(word, reasons[dst], dst)
        kept = {f["dst"] for f in plan["files"]}
        for dst in ("tests/e2e/deep-qa/specs/checkout.spec.ts", "tests/hurl/deep-qa/orders.hurl", self.RUNNING):
            self.assertIn(dst, kept)
        self.assertEqual(kept & set(reasons), set())
        self.assertNotIn(DEMO_MIXED, json.dumps(plan))

    def test_running_md_lists_every_refusal_of_both_lanes_passes_the_check_and_write_exits_0_with_a_test_left(self):
        self.refusals()
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 0, self.err)
        committed = sorted(git(self.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split())
        expected = expected_reasons()
        for dst in (self.RUNNING, "tests/hurl/deep-qa/orders.hurl", "tests/e2e/deep-qa/specs/checkout.spec.ts"):
            self.assertIn(dst, committed)
        for dst in expected:
            self.assertNotIn(dst, committed, dst)
        text = git(self.root, "show", "deep-qa/%s:%s" % (RUN, self.RUNNING))
        self.assertEqual(codify.mask_text_keep_refs(text), text)                          # the log masker leaves every line of it alone
        self.assertIsNone(codify.refusal(text, self.RUNNING, self.root))                  # and it passes the check that `write` applies to a copied file
        self.assert_listed(text, expected)
        self.assertNotIn(DEMO_MIXED, text)
        self.assertEqual(sorted(self.reasons(json.loads(self.out))), sorted(expected))

    def test_when_every_test_file_is_refused_for_codify6_reasons_write_exits_4_and_the_message_names_them(self):
        self.refusals()
        shutil.rmtree(str(self.run_dir / "api/hurl/24"))                                                                # codify5's own case is not part of this run
        (self.run_dir / "web/project/specs/checkout.spec.ts").write_text(SPEC + "// changed after its run\n")          # edited since its run
        self.hurl_copy.unlink()                                                                                         # a report that passed a file with no kept copy
        expected = dict(expected_reasons(codify5=False), **{"tests/e2e/deep-qa/specs/checkout.spec.ts": "edited since its run", "tests/hurl/deep-qa/orders.hurl": "missing, a link or too big"})
        plan = codify.plan(self.root, RUN)
        for dst, word in expected.items():
            self.assertIn(word, self.reasons(plan)[dst], dst)
        self.assertEqual(self.main("write", "--run", RUN, "--yes"), 4)
        self.assertIn("nothing to codify", self.err)
        self.assertIn("(refused: ", self.err)
        for dst, word in expected.items():
            at = self.err.find(dst + " ")
            self.assertGreaterEqual(at, 0, dst)
            self.assertIn(word, self.err[at:at + len(dst) + 260], dst)
        self.assertFalse(self.branch_exists())

    def test_the_mcp_candidate_note_still_comes_on_a_run_with_codify6_refusals(self):
        helper = McpServerLookup("test_a_flag_that_nothing_can_use_is_said_to_be_unused").helper(McpServerLookup.NO_SERVER)
        outside = helper.root / "outside.hurl"
        outside.write_text("GET {{base_url}}/elsewhere\nHTTP 200\n")
        add_codify6_refusals(helper.root, helper.run_dir, outside)
        self.assertEqual(helper.main("plan", "--run", RUN), 0, helper.err)
        plan = json.loads(helper.out)
        (note,) = [n for n in plan["mcp"]["notes"] if "no server" in n]
        for word in ("mcp:demo-server", "src.demo_server.server:create_server", "--mcp-server MODULE:OBJECT"):
            self.assertIn(word, note)
        expected = expected_reasons("e2e/deep-qa")                                          # this project has no Playwright config: its tests go below `e2e`
        reasons = self.reasons(plan)
        self.assertEqual(sorted(reasons), sorted(expected))
        for dst, word in expected.items():
            self.assertIn(word, reasons[dst], dst)
        self.assertEqual(helper.main("write", "--run", RUN, "--yes"), 0, helper.err)
        self.assertIn(note, helper.err)                                                     # write warns with the same words
        committed = sorted(git(helper.root, "show", "--name-only", "--format=", "deep-qa/" + RUN).split())
        self.assertIn("tests/deep_qa/test_mcp_demo_server.py", committed)
        self.assertIn(self.RUNNING, committed)
        text = git(helper.root, "show", "deep-qa/%s:%s" % (RUN, self.RUNNING))
        self.assertIsNone(codify.refusal(text, self.RUNNING, helper.root))
        self.assert_listed(text, expected)
