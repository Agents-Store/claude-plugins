from __future__ import annotations

import base64
import contextlib
import hashlib
import inspect
import io
import json
import re
import shutil
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import ledger
import pw_project
import scanrun
import secrets_scrub

RUN = "20261204-101500-abcd"


class ProjectCase(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": (PLUGIN / "tests/fixtures/web/scope.yml").read_text()})
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        self.tools = make_project(self, {"web-node/1.65.2/node_modules/.bin/playwright": "",
                                         "web-node/1.65.2/node_modules/@playwright/test/package.json": "{}"})
        self.env = {"DEEP_QA_TOOLS_DIR": str(self.tools)}
        self.calls = []

    def fake(self, argv, **kw):
        self.calls.append((list(argv), dict(kw.get("env") or {})))
        return 0, "", ""

    def main(self, *args):
        with mock.patch.object(pw_project, "RUNNER", self.fake), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return pw_project.main(["--root", str(self.root), *args])

    def write_flow(self, cls):
        self.main("init", "--run", RUN, "--base", "http://localhost:%d" % 3000)
        flows = {"schema": "deep-qa/flows@1", "flows": [{"id": "checkout", "surface": "web", "role": "guest", "risk": [],
                 "class": cls, "title": "t", "steps": [], "status": "planned", "result": None,
                 "spec": "specs/checkout.spec.ts"}]}
        (self.root / ".deep-qa/runs" / RUN / "flows.json").write_text(json.dumps(flows))
        self.calls.clear()


class Project(ProjectCase):
    def test_init_writes_config_fixture_and_links_modules(self):
        self.assertEqual(self.main("init", "--run", RUN, "--base", "http://localhost:%d" % 3000), 0)
        proj = self.root / ".deep-qa/runs" / RUN / "web/project"
        for name in ("package.json", "playwright.config.ts", "deep-qa-fixture.ts", "policy.ts", "specs"):
            self.assertTrue((proj / name).exists(), name)
        self.assertTrue((proj / "node_modules").is_symlink())
        self.assertTrue((self.root / ".deep-qa/runs" / RUN / "web/browser-policy.json").exists())
        self.assertTrue((self.root / ".deep-qa/runs" / RUN / "web/cli.config.json").exists())

    def test_init_refuses_a_base_url_outside_the_scope(self):
        self.assertEqual(self.main("init", "--run", RUN, "--base", "https://evil.example.com"), 4)
        self.assertFalse((self.root / ".deep-qa/runs" / RUN / "web/project").exists())

    def test_init_needs_the_web_node_install(self):
        self.env["DEEP_QA_TOOLS_DIR"] = str(self.tools / "nowhere")
        self.assertEqual(self.main("init", "--run", RUN, "--base", "http://localhost:%d" % 3000), 4)

    def test_test_command_runs_through_the_guard_with_the_policy(self):
        self.write_flow("observe")
        self.assertEqual(self.main("test", "--run", RUN, "--flow", "checkout", "--attempts", "1"), 0)
        argv, env = self.calls[0]
        self.assertTrue(argv[2].endswith("qa_guard.py"))
        self.assertEqual(argv[argv.index("--class") + 1], "observe")
        self.assertEqual(argv[argv.index("--flow") + 1], "checkout")
        self.assertEqual(argv[argv.index("--target") + 1], "http://localhost:%d" % 3000)
        self.assertEqual(argv[argv.index("--surface") + 1], "web")
        self.assertTrue(argv[argv.index("--") + 1].endswith("playwright"))
        self.assertIn("test", argv[argv.index("--") + 2:])
        self.assertTrue(env["DEEP_QA_POLICY"].endswith("browser-policy.json"))
        self.assertEqual(env["DEEP_QA_BASE_URL"], "http://localhost:%d" % 3000)
        self.assertTrue(env["PLAYWRIGHT_BROWSERS_PATH"].startswith(str(self.tools)))
        self.assertTrue(env["PLAYWRIGHT_JSON_OUTPUT_FILE"].endswith("results/checkout-1.json"))

    def test_every_attempt_has_its_own_output_folder(self):                      # live: Playwright clears test-results at each run
        # Playwright empties its output folder when a run starts, so the screenshot of a failed spec was gone as soon as another
        # flow ran, before `pw_results.py` copied it: each flow and attempt writes to a folder of its own
        self.write_flow("observe")
        self.assertEqual(self.main("test", "--run", RUN, "--flow", "checkout", "--attempts", "2"), 0)
        outputs = []
        for argv, _env in self.calls:
            after = argv[argv.index("--") + 1:]
            outputs.append(after[after.index("--output") + 1])
        project = self.root / ".deep-qa/runs" / RUN / "web/project"
        self.assertEqual(outputs, [str(project / "test-results" / "checkout-1"), str(project / "test-results" / "checkout-2")])

    def test_the_spec_filter_is_the_exact_path_anchored(self):                    # security review M3
        import re
        self.write_flow("observe")
        self.assertEqual(self.main("test", "--run", RUN, "--flow", "checkout", "--attempts", "1"), 0)
        argv, _env = self.calls[0]
        after = argv[argv.index("--") + 1:]
        pattern = after[after.index("test") + 1]
        self.assertEqual(pattern, r"(^|/)specs/checkout\.spec\.ts$")
        regex = re.compile(pattern, re.I)
        self.assertTrue(regex.search("/tmp/run/web/project/specs/checkout.spec.ts"))
        self.assertTrue(regex.search("specs/checkout.spec.ts"))
        for other in ("/tmp/run/web/project/specs/checkout.spec.tsx", "/tmp/run/web/project/specs/checkout-spec.ts",
                      "/tmp/run/web/project/specs/xcheckout.spec.ts", "/tmp/run/web/project/specs/a/checkout.spec.ts",
                      "/tmp/run/web/project/other/specs/checkout.spec.ts.bak"):
            self.assertFalse(regex.search(other), other)

    def test_the_attempts_are_printed_and_a_report_is_named_when_it_exists(self):
        self.write_flow("observe")
        report = self.root / ".deep-qa/runs" / RUN / "web/project/results/checkout-2.json"

        def runner(argv, **kw):
            if kw["env"]["PLAYWRIGHT_JSON_OUTPUT_FILE"] == str(report):
                report.write_text("{}")
            return 1, "", ""
        out = io.StringIO()
        with mock.patch.object(pw_project, "RUNNER", runner), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "2"])
        self.assertEqual(code, 1)                                                                # A8: the attempts failed
        attempts = json.loads(out.getvalue())["attempts"]
        self.assertEqual([(a["n"], a["exit"], a["report"] is not None) for a in attempts], [(1, 1, False), (2, 1, True)])

    def run_attempts(self, cls, *extra, sandbox=True):
        """`test --attempts 3` on a flow of class `cls`; returns (exit code, the resets the runner saw, what went to stderr)."""
        self.write_flow(cls)
        env_file = self.root / ".deep-qa/runs" / RUN / "env.json"
        if sandbox:
            env_file.write_text(json.dumps({"schema": "deep-qa/env@1"}))
        elif env_file.exists():
            env_file.unlink()
        err = io.StringIO()
        with mock.patch.object(pw_project, "RUNNER", self.fake), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "3", *extra])
        resets = [a for a, _ in self.calls if "sandbox.py" in " ".join(a) and "reset" in a]
        specs = [a for a, _ in self.calls if "qa_guard.py" in " ".join(a)]
        return code, resets, specs, err.getvalue()

    def test_attempts_above_one_do_not_reset_by_default_and_warn(self):                       # plan 6, T8 (40): the first pilot's flow attempts reset shared state
        for cls in ("mutate", "active-scan"):
            self.calls.clear()
            code, resets, specs, err = self.run_attempts(cls)
            self.assertEqual((code, resets, len(specs)), (0, [], 3), cls)                     # three attempts ran, none of them reset anything
            self.assertIn("attempts share state", err, cls)
            self.assertIn("--reset-between", err, cls)                                        # and the warning says how to ask for a reset
        self.calls.clear()
        _code, resets, _specs, err = self.run_attempts("mutate", sandbox=False)               # the same without a sandbox
        self.assertEqual(resets, [])
        self.assertIn("attempts share state", err)

    def test_reset_between_attempts_needs_the_flag_and_names_the_cost(self):                  # plan 6, T8 (40)
        code, resets, specs, err = self.run_attempts("mutate", "--reset-between")
        self.assertEqual((code, len(resets), len(specs)), (0, 2, 3))                          # one reset between each pair of attempts
        self.assertIn("removes every tool container of the run", err)                        # the cost, and who owns it
        self.assertIn("the orchestrator", err)
        self.assertNotIn("attempts share state", err)                                        # state is reset, so nothing is shared
        for reset in resets:
            self.assertEqual(reset[reset.index("reset") + 1:], ["--run", RUN])

    def test_the_reset_flag_changes_nothing_for_an_observe_flow_or_one_attempt_or_a_run_without_a_sandbox(self):
        self.calls.clear()
        _code, resets, _specs, err = self.run_attempts("observe", "--reset-between")
        self.assertEqual(resets, [])
        self.assertNotIn("share state", err)
        self.assertNotIn("removes every tool container", err)
        self.calls.clear()
        self.write_flow("mutate")
        (self.root / ".deep-qa/runs" / RUN / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1"}))
        err = io.StringIO()
        with mock.patch.object(pw_project, "RUNNER", self.fake), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "1", "--reset-between"])
        self.assertEqual([a for a, _ in self.calls if "sandbox.py" in " ".join(a)], [])
        self.assertNotIn("share state", err.getvalue())
        self.calls.clear()
        _code, resets, _specs, err = self.run_attempts("mutate", "--reset-between", sandbox=False)
        self.assertEqual(resets, [])
        self.assertIn("no sandbox", err)                                                      # nothing to reset: said, and the attempts share state
        self.assertIn("do not start from a clean state", err)
        self.assertIn("attempts share state", err)

    def hold_scanner(self, tool="zap"):
        """Another heavy scanner of this run, in this process (a second open file description of the lock is refused like another process).
        Returns the function that lets go, once."""
        fd = scanrun._hold_scanner(self.root, RUN, tool)
        state = [fd]

        def let_go():
            if state:
                scanrun.locking.release(state.pop())
        self.addCleanup(let_go)
        return let_go

    def test_reset_between_is_refused_while_a_heavy_scanner_holds_the_run_and_resets_nothing(self):           # plan 6, T8 fix round 1
        self.write_flow("mutate")
        (self.root / ".deep-qa/runs" / RUN / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1"}))
        with mock.patch.object(scanrun, "_clock_hhmm", lambda: "17:05"):
            self.hold_scanner("zap")
        self.calls.clear()
        err = io.StringIO()
        with mock.patch.object(pw_project, "RUNNER", self.fake), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "3", "--reset-between"])
        self.assertEqual(code, 4)
        self.assertIn("another scanner (zap, started 17:05) holds this run; wait or stop it", err.getvalue())
        self.assertEqual(self.calls, [])                                                       # not an attempt, not a reset
        # without the flag the attempts still run: the lock only guards the reset
        self.calls.clear()
        code, resets, specs, _err = self.run_attempts("mutate")
        self.assertEqual((code, resets, len(specs)), (0, [], 3))

    def test_reset_between_with_a_leftover_lock_file_and_no_live_holder_resets_as_before(self):
        self.write_flow("mutate")
        (self.root / ".deep-qa/runs" / RUN / "scanner.lock").write_text("zap 17:05\n")           # a dead scanner's file: no live lock
        code, resets, specs, err = self.run_attempts("mutate", "--reset-between")
        self.assertEqual((code, len(resets), len(specs)), (0, 2, 3))
        self.assertNotIn("holds this run", err)

    def run_series(self, *extra, runner=None):
        """`test --attempts 3` on a mutate flow with a sandbox, the runner being `runner` (default: the recording fake)."""
        self.write_flow("mutate")
        (self.root / ".deep-qa/runs" / RUN / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1"}))
        err = io.StringIO()
        with mock.patch.object(pw_project, "RUNNER", runner or self.fake), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "3", *extra])
        return code, err.getvalue()

    def spy(self, seen, on_attempt=None):
        """A runner that records, at the start of every call, what a second holder of the scanner lock gets."""
        def runner(argv, **kw):
            self.calls.append((list(argv), {}))
            try:
                fd = scanrun._hold_scanner(self.root, RUN, "nuclei")
            except scanrun.Stop as exc:
                seen.append(exc.message)
            else:
                scanrun.locking.release(fd)
                seen.append(None)
            return on_attempt(argv) if on_attempt else (0, "", "")
        return runner

    def test_reset_between_holds_the_scanner_lock_for_every_attempt(self):                                   # plan 6, T8 fix round 1, part 2
        seen = []
        with mock.patch.object(scanrun, "_clock_hhmm", lambda: "17:05"):
            code, _err = self.run_series("--reset-between", runner=self.spy(seen))
        self.assertEqual(code, 0)
        self.assertEqual(len(seen), 5)                                                         # two resets and three attempts, each seen with the lock held
        self.assertEqual(set(seen), {"another scanner (pw-project-reset, started 17:05) holds this run; wait or stop it"})
        self.free()                                                                            # and it is let go when the series ends

    def free(self):
        fd = scanrun._hold_scanner(self.root, RUN, "zap")
        scanrun.locking.release(fd)

    def test_the_lock_is_let_go_when_the_code_between_taking_it_and_the_first_attempt_raises(self):      # T8 minor: the try opens right after the acquire
        def warn(text):
            if "runs sandbox.py reset" in text:                                                # the warning written after the lock is taken
                raise RuntimeError("demo: a warning that cannot be written")
        with mock.patch.object(pw_project, "_warn", side_effect=warn):
            with self.assertRaises(RuntimeError):
                self.run_series("--reset-between")
        self.free()                                                                            # a held lock would refuse this

    def test_a_lock_that_cannot_be_taken_is_refused_with_its_own_cause_not_a_scanner_story(self):
        self.write_flow("mutate")
        (self.root / ".deep-qa/runs" / RUN / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1"}))
        err = io.StringIO()
        broken = scanrun.Stop(4, "the scanner lock file of this run cannot be used: demo")
        with mock.patch.object(scanrun, "hold_scanner", side_effect=broken), mock.patch.object(pw_project, "RUNNER", self.fake), \
                mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "3", "--reset-between"])
        self.assertEqual(code, 4)
        self.assertIn("cannot be used: demo", err.getvalue())
        self.assertNotIn("when it has ended", err.getvalue())
        self.assertNotIn("its container", err.getvalue())                                      # the old text told a scanner story for every cause
        self.assertIn("nothing was reset or run", err.getvalue())

    def test_reset_between_releases_the_lock_after_a_failed_attempt(self):
        seen = []
        code, _err = self.run_series("--reset-between", runner=self.spy(seen, lambda argv: (3, "", "approval needed") if "qa_guard.py" in " ".join(argv) else (0, "", "")))
        self.assertEqual(code, 3)                                                              # the guard's refusal stopped the series
        self.free()
        def raising(argv, **kw):
            raise RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            self.run_series("--reset-between", runner=raising)
        self.free()                                                                            # an exception frees it too
        def failing_reset(argv, **kw):
            return (1, "", "compose broke") if "sandbox.py" in " ".join(argv) else (0, "", "")
        self.assertEqual(self.run_series("--reset-between", runner=failing_reset)[0], 4)
        self.free()

    def test_a_heavy_scanner_started_during_reset_between_attempts_is_refused(self):
        outcome = []

        def runner(argv, **kw):
            try:
                with scanrun.session(self.root, RUN, scanrun.Route("sandbox", "container:qa-%s-fwd" % RUN, None), lock={}, runner=None, tool="zap"):
                    outcome.append("started")
            except scanrun.Stop as exc:
                outcome.append((exc.code, exc.message))
            return 0, "", ""
        with mock.patch.object(scanrun, "_clock_hhmm", lambda: "17:05"):
            self.run_series("--reset-between", runner=runner)
        self.assertEqual(set(map(str, outcome)), {str((4, "another scanner (pw-project-reset, started 17:05) holds this run; wait or stop it"))})

    def test_attempts_without_reset_between_take_no_lock(self):
        seen = []
        with mock.patch.object(scanrun, "hold_scanner") as taken:
            code, _err = self.run_series(runner=self.spy(seen))
        self.assertEqual(code, 0)
        self.assertEqual(seen, [None, None, None])                                             # a second holder is never refused
        taken.assert_not_called()                                                              # nothing in `pw_project.py` took or probed the lock

    def test_a_failed_reset_still_stops_the_attempts_with_exit_4(self):
        self.write_flow("mutate")
        (self.root / ".deep-qa/runs" / RUN / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1"}))

        def runner(argv, **kw):
            self.calls.append((list(argv), {}))
            return (1, "", "compose broke") if "sandbox.py" in " ".join(argv) else (0, "", "")
        with mock.patch.object(pw_project, "RUNNER", runner), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "3", "--reset-between"])
        self.assertEqual(code, 4)

    def test_observe_flows_never_reset(self):
        self.write_flow("observe")
        (self.root / ".deep-qa/runs" / RUN / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1"}))
        self.main("test", "--run", RUN, "--flow", "checkout", "--attempts", "2")
        self.assertEqual([a for a, _ in self.calls if "sandbox.py" in " ".join(a)], [])

    def test_a_guard_refusal_stops_the_attempts_and_is_the_exit_code(self):
        self.write_flow("mutate")

        def runner(argv, **kw):
            self.calls.append(argv)
            return 3, "", "approval needed"
        with mock.patch.object(pw_project, "RUNNER", runner), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout"])
        self.assertEqual((code, len(self.calls)), (3, 1))

    def test_unknown_flow_and_a_spec_outside_specs_are_refused(self):
        self.write_flow("observe")
        self.assertEqual(self.main("test", "--run", RUN, "--flow", "nope"), 2)
        path = self.root / ".deep-qa/runs" / RUN / "flows.json"
        doc = json.loads(path.read_text())
        doc["flows"][0]["spec"] = "specs/../../escape.ts"
        path.write_text(json.dumps(doc))
        self.assertEqual(self.main("test", "--run", RUN, "--flow", "checkout"), 2)


NORMAL_SPEC = """import { test, expect, checkA11y } from '../deep-qa-fixture.ts';
// page.request and browser.newContext( in a comment are not code
test('checkout', async ({ page, context }) => {
  await page.route('**/api/*', (route) => route.fulfill({ body: route.request().method() }));
  page.on('response', (response) => response.request().url());
  const note = 'launch( and .request in a string, ' + `${page.url()} newContext( in a template`;
  await page.goto('/');
  await expect(page.getByText(/it's "fine"/)).toBeVisible();
  await checkA11y(page);
});
"""
REFUSED = [
    ("destructured request", "test('a', async ({ page, request }) => { await request.get('/'); });"),
    ("destructured request", "test('a', async ({ request: api }) => {});"),
    ("destructured browser", "test.beforeAll(async ({ browser }) => {});"),
    ("destructured playwright", "test('a', async ({ playwright }) => {});"),
    ("destructured request", "const { request } = fixtures;"),
    (".request", "await page.request.get('/');"),
    (".request", "await context.request.post('/');"),
    (".request", "await page?.request.get('/');"),
    (".request", "const r = `${page.request}`;"),
    (".browser()", "const b = context.browser();"),
    ("newContext(", "const c = await b.newContext();"),
    ("launch(", "const b = await chromium.launch();"),
    ("launchPersistentContext(", "await chromium.launchPersistentContext('d');"),
    ("connectOverCDP(", "await chromium.connectOverCDP('ws://localhost');"),
    ("['request']", "await page['request'].get('/');"),
    (".request", "const s = 'it\\'s'; page.request.get('/');"),
    (".request", "const re = /[\"']/; page.request.get('/');"),
]


FIXTURE_IMPORT = "import { test, expect } from '../deep-qa-fixture.ts';\n"
ALLOWED_SPECS = [
    ("the fixture, with .ts", FIXTURE_IMPORT, "specs"),
    ("the fixture, without an extension", "import { test } from '../deep-qa-fixture';", "specs"),
    ("the fixture, with .js", "import { test } from '../deep-qa-fixture.js';", "specs"),
    ("the fixture from a helper folder", "import { test } from '../../deep-qa-fixture.ts';", "specs/helpers"),
    ("a helper inside specs/", FIXTURE_IMPORT + "import { login } from './helpers/login';", "specs"),
    ("a helper next to the helper", "import { x } from '../shared/x.ts'; import { y } from './y';", "specs/helpers"),
    ("Node builtins that cannot reach the network",
     FIXTURE_IMPORT + "import path from 'node:path'; import { readFileSync } from 'node:fs'; import 'fs/promises'; import t from 'node:test';",
     "specs"),
    ("a type-only import of Playwright", "import type { Page } from '@playwright/test';\n" + FIXTURE_IMPORT, "specs"),
    ("a type-only re-export", "export type { Page } from '@playwright/test';", "specs"),
    ("a literal require of a builtin", "const p = require('node:path');", "specs"),
    ("a literal dynamic import of a helper", "const m = await import('./helpers/x');", "specs"),
    ("fetch, XMLHttpRequest and WebSocket inside page.evaluate",
     "await page.evaluate(() => fetch('/x').then((r) => r.text()));\n"
     "await page.evaluate(async (u) => { new WebSocket(u); new XMLHttpRequest(); return globalThis.fetch(u); }, url);", "specs"),
    ("the same inside evaluateHandle and addInitScript, on a frame",
     "await page.addInitScript(() => { fetch('/a'); });\nawait frame.evaluateHandle(() => fetch('/b'));", "specs"),
    ("the tokens in comments, strings and templates",
     "// fetch('x'); new WebSocket('x'); import x from 'ws'\n/* require('undici') */\n"
     "const a = \"fetch('x') new WebSocket(1) import 'ws'\"; const b = `XMLHttpRequest import('x')`;", "specs"),
    ("route.fetch and other .fetch( calls are the fixture's to deny", "await route.fetch(); await client.fetch('x');", "specs"),
]
REFUSED_MODULES = [
    ("import of '@playwright/test'", "import { test, expect } from '@playwright/test';", "specs"),
    ("import of 'playwright'", "import { chromium } from 'playwright';", "specs"),
    ("import of 'playwright-core'", "import { request } from 'playwright-core';", "specs"),
    ("import of 'undici'", "import { fetch } from 'undici';", "specs"),
    ("import of 'ws'", "import WebSocket from 'ws';", "specs"),
    ("import of 'axios'", "import axios from 'axios';", "specs"),
    ("import of 'node-fetch'", "import f from 'node-fetch';", "specs"),
    ("import of 'ws'", "import 'ws';", "specs"),
    ("import of 'undici'", "export * from 'undici';", "specs"),
    ("import of 'ws'", "const w = require('ws');", "specs"),
    ("import of 'undici'", "const w = await import('undici');", "specs"),
    ("import of '@playwright/test'", "import { type Page } from '@playwright/test';", "specs"),
    ("import of 'x'", "import type from 'x';", "specs"),
    ("import of '../../elsewhere/x.ts'", FIXTURE_IMPORT + "import { x } from '../../elsewhere/x.ts';", "specs"),
    ("import of '../policy.ts'", "import { allowed } from '../policy.ts';", "specs"),
    ("import of '../../x'", "import { x } from '../../x';", "specs/helpers"),
    ("non-literal require(", "const w = require(name);", "specs"),
    ("non-literal require(", "const w = require('a' + b);", "specs"),
    ("non-literal import(", "const w = await import(`./${name}`);", "specs"),
    ("non-literal import(", "const w = await import(name);", "specs"),
]
for _family in ("http", "https", "http2", "net", "tls", "dgram", "dns", "child_process", "worker_threads", "cluster",
                "vm", "inspector", "module", "process", "v8"):
    for _spelling in (_family, "node:" + _family, _family + "/promises", "node:" + _family + "/promises"):
        REFUSED_MODULES.append(("import of '%s'" % _spelling, "import x from '%s';" % _spelling, "specs"))
REFUSED_GLOBALS = [
    ("fetch(", "const r = await fetch('http://x.example.test/');"),
    ("fetch(", "await page.evaluate(() => 1, fetch('http://x.example.test/'));"),
    ("globalThis.fetch", "const f = globalThis.fetch;"),
    ("globalThis.fetch", "await global.fetch('http://x.example.test/');"),
    ("XMLHttpRequest", "const x = new XMLHttpRequest();"),
    ("new WebSocket(", "const w = new WebSocket('wss://x.example.test/');"),
]


class TestCommand(ProjectCase):
    """`test`: numbering of the attempts across calls, the verdict as an exit code, the timeout, and the messages of `init`."""

    def run_cli(self, *args, runner=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(pw_project, "RUNNER", runner or self.fake), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pw_project.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def writer(self, status=0):
        """A runner that leaves a report that names its own path, as Playwright would, and ends with `status`."""
        def runner(argv, **kw):
            self.calls.append((list(argv), dict(kw.get("env") or {})))
            if "sandbox.py" in " ".join(argv):
                return 0, "", ""
            report = Path(kw["env"]["PLAYWRIGHT_JSON_OUTPUT_FILE"])
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(json.dumps({"written_as": report.name}))
            return (status(report) if callable(status) else status), "console of %s" % report.name, ""
        return runner

    def results(self):
        return self.root / ".deep-qa/runs" / RUN / "web/project/results"

    def test_a_second_call_numbers_its_attempts_after_the_first_and_keeps_the_result(self):               # A9
        self.write_flow("observe")
        self.assertEqual(self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", runner=self.writer())[0], 0)
        first = (self.results() / "checkout-1.json").read_text()
        code, out, err = self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", runner=self.writer())
        self.assertEqual(code, 0)
        self.assertEqual([a["n"] for a in json.loads(out)["attempts"]], [2])
        self.assertEqual((self.results() / "checkout-1.json").read_text(), first)                       # never overwritten
        self.assertEqual(json.loads((self.results() / "checkout-2.json").read_text()), {"written_as": "checkout-2.json"})
        self.assertTrue((self.results() / "checkout-1.log").is_file() and (self.results() / "checkout-2.log").is_file())
        self.assertNotIn("overwritten", err)
        code, out, _err = self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "2", runner=self.writer())
        self.assertEqual([a["n"] for a in json.loads(out)["attempts"]], [3, 4])
        outputs = [argv[argv.index("--output") + 1].rsplit("/", 1)[1] for argv, _ in self.calls if "--output" in argv]
        self.assertEqual(outputs, ["checkout-1", "checkout-2", "checkout-3", "checkout-4"])              # each attempt's own folder, by its number

    def test_the_next_free_number_counts_every_file_an_attempt_leaves(self):                              # A9
        self.write_flow("observe")
        self.results().mkdir(parents=True, exist_ok=True)
        (self.results() / "checkout-5.log").write_text("log only")                                       # a log without a report still holds the number
        (self.results() / "other-9.json").write_text("{}")                                               # another flow's numbers do not count
        (self.results() / "checkout-x.json").write_text("{}")
        _code, out, _err = self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", runner=self.writer())
        self.assertEqual([a["n"] for a in json.loads(out)["attempts"]], [6])

    def test_first_attempt_names_the_first_number_and_never_overwrites(self):                             # W7
        self.write_flow("observe")
        self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", runner=self.writer())
        before = (self.results() / "checkout-1.json").read_text()
        code, out, err = self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", "--first-attempt", "5", runner=self.writer())
        self.assertEqual(code, 0)
        self.assertEqual([a["n"] for a in json.loads(out)["attempts"]], [5])
        self.assertTrue((self.results() / "checkout-5.json").is_file() and (self.results() / "checkout-5.log").is_file())
        self.assertEqual((self.results() / "checkout-1.json").read_text(), before)
        self.assertNotIn("warning: results/", err)
        self.calls.clear()
        code, out, err = self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "2", "--first-attempt", "4", runner=self.writer())
        self.assertEqual((code, self.calls, out), (2, [], ""))                                           # 4 is free, 5 is taken: refused whole, nothing runs
        self.assertIn("checkout-5", err)
        self.assertIn("never overwritten", err)
        for bad in ("0", "100", "x", "-1"):
            self.assertEqual(self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", "--first-attempt", bad)[0], 2, bad)
        self.assertEqual(self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "10", "--first-attempt", "95")[0], 2)

    def test_the_reset_applies_to_every_attempt_after_the_first_of_the_run(self):                         # W7
        self.write_flow("mutate")
        (self.root / ".deep-qa/runs" / RUN / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1"}))
        code, _out, _err = self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "2", "--first-attempt", "3",
                                        "--reset-between", runner=self.writer())
        self.assertEqual(code, 0)
        kinds = ["reset" if "sandbox.py" in " ".join(a) else "spec" for a, _ in self.calls]
        self.assertEqual(kinds, ["spec", "reset", "spec"])                                               # one reset, before attempt 4, none before attempt 3
        self.assertTrue((self.results() / "checkout-3.json").is_file() and (self.results() / "checkout-4.json").is_file())

    def test_a_failed_attempt_is_exit_1_and_the_verdict_is_printed(self):                                 # A8
        self.write_flow("observe")
        code, out, err = self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "2", runner=self.writer(1))
        self.assertEqual(code, 1)
        self.assertEqual([a["exit"] for a in json.loads(out)["attempts"]], [1, 1])                       # stdout is the same JSON as before
        self.assertIn("verdict: failed", err)
        self.assertIn("2 of 2", err)
        code, out, err = self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "2",
                                      runner=self.writer(lambda report: 1 if report.name.endswith("-4.json") else 0))
        self.assertEqual(code, 1)                                                                        # one failed attempt of two is a failure
        self.assertIn("1 of 2", err)
        code, _out, err = self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", runner=self.writer(0))
        self.assertEqual(code, 0)
        self.assertIn("verdict: passed", err)

    def test_the_other_exit_codes_are_kept(self):                                                         # A8
        self.write_flow("mutate")
        self.assertEqual(self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", runner=self.writer(3))[0], 3)
        self.assertEqual(self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", runner=self.writer(125))[0], 125)
        self.assertEqual(self.run_cli("test", "--run", RUN, "--flow", "nope", "--attempts", "1", runner=self.writer(1))[0], 2)

    def test_timeout_is_passed_to_playwright_in_milliseconds_and_only_when_asked(self):                    # W8
        self.write_flow("observe")
        self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", "--timeout", "90")
        argv = self.calls[0][0]
        after = argv[argv.index("--") + 1:]
        self.assertEqual(after[after.index("--timeout"):after.index("--timeout") + 2], ["--timeout", "90000"])
        self.assertGreater(after.index("--timeout"), after.index("test") + 1)                             # after the spec filter
        self.calls.clear()
        self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1")
        self.assertNotIn("--timeout", self.calls[0][0])
        self.assertNotIn("90000", self.calls[0][0])
        for bad in ("0", "x", "1801", "-3", "1.5"):
            self.calls.clear()
            self.assertEqual(self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", "--timeout", bad)[0], 2, bad)
            self.assertEqual(self.calls, [], bad)
        self.assertEqual(self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1", "--timeout", "1800")[0], 0)

    def test_the_environment_of_the_call_reaches_the_spec(self):                                         # W16: a spec reads an id with process.env.NAME
        self.write_flow("observe")
        with mock.patch.dict(os.environ, {"DEEP_QA_DATA_ORDER_ID": "ord-1001", "DEEP_QA_ACTION_TIMEOUT_MS": "25000"}):
            self.run_cli("test", "--run", RUN, "--flow", "checkout", "--attempts", "1")
        env = self.calls[0][1]
        self.assertEqual((env["DEEP_QA_DATA_ORDER_ID"], env["DEEP_QA_ACTION_TIMEOUT_MS"]), ("ord-1001", "25000"))

    def test_the_docs_say_what_the_timeouts_are_and_how_the_attempts_are_numbered(self):                  # W7, W8, W9, A8, A9, W10, W11
        refs = (PLUGIN / "skills/web-qa/references/flows-and-specs.md").read_text()
        for needle in ("`pw_project.py test --timeout SECONDS`", "30 seconds", "`test.setTimeout(ms)`", "collapsed `<details>`", "a closed menu",
                       "DEEP_QA_ACTION_TIMEOUT_MS", "`locator-timeout`", "`--first-attempt N`", "never overwrites the first",
                       "0 when every attempt passed, 1 when at least one"):
            self.assertTrue(needle in refs, needle)
        skill = (PLUGIN / "skills/web-qa/SKILL.md").read_text()
        for needle in ("wildcard host (`*.example.test`)", "list each concrete host or url", "a second `init` with another `--base` replaces the first",
                       "0 when every\nattempt passed, 1 when at least one failed", "never overwrites"):
            self.assertTrue(needle in skill, needle)
        self.assertIn("| `pw_project.py test` | every attempt passed | the attempts ran and at least one failed", skill)

    def test_init_warns_when_it_replaces_the_base_url(self):                                              # W11
        base_a, base_b = "http://localhost:%d" % 3000, "http://localhost:%d" % 3001
        code, _out, err = self.run_cli("init", "--run", RUN, "--base", base_a)
        self.assertEqual(code, 0)
        self.assertNotIn("had base URL", err)                                                            # the first init replaces nothing
        code, _out, err = self.run_cli("init", "--run", RUN, "--base", base_a)
        self.assertEqual(code, 0)
        self.assertNotIn("had base URL", err)                                                            # the same base again: nothing to say
        code, _out, err = self.run_cli("init", "--run", RUN, "--base", base_b)
        self.assertEqual(code, 0)
        self.assertIn("warning: this run's spec project had base URL %s and now has %s" % (base_a, base_b), err)
        self.assertIn("one spec project has one base URL", err)
        meta = json.loads((self.root / ".deep-qa/runs" / RUN / "web/project.json").read_text())
        self.assertEqual(meta["base_url"], base_b)                                                       # the file is as before: the new base replaces the old

    def test_init_names_the_skipped_targets_when_it_refuses_the_base(self):                               # W10
        scope = self.root / ".deep-qa/scope.yml"
        scope.write_text(scope.read_text().replace("third_party:", "  - id: wide\n    kind: host\n    match: \"*.example.test\"\n"
                                                                 "    env: staging\n    classes: [observe]\nthird_party:"))
        code, _out, err = self.run_cli("init", "--run", RUN, "--base", "https://a.wide.example.test/")
        self.assertEqual(code, 4, err)
        self.assertIn("--base https://a.wide.example.test/ is outside the scope's browser origins", err)
        self.assertIn("; skipped scope targets: wide", err)
        self.assertIn("target wide is not expanded for the browser: add a url or host target for each concrete site", err)   # and the line of every init
        code, _out, err = self.run_cli("init", "--run", RUN, "--base", "https://evil.example.com")
        self.assertIn("skipped scope targets: wide", err)


class SpecScan(unittest.TestCase):
    def test_normal_spec_is_not_refused(self):
        self.assertIsNone(pw_project.refused_token(NORMAL_SPEC))

    def test_each_way_around_the_policy_is_named(self):
        for token, code in REFUSED:
            with self.subTest(code=code):
                found = pw_project.refused_token(code)
                self.assertIsNotNone(found, code)
                self.assertIn(token, found)


class SpecModules(unittest.TestCase):
    def test_allowed_imports_and_browser_side_calls_pass(self):
        for name, code, directory in ALLOWED_SPECS:
            with self.subTest(name):
                self.assertIsNone(pw_project.refused_token(code, directory))

    def test_each_refused_module_is_named(self):
        for token, code, directory in REFUSED_MODULES:
            with self.subTest(code=code, directory=directory):
                found = pw_project.refused_token(code, directory)
                self.assertIsNotNone(found, code)
                self.assertIn(token, found)

    def test_node_globals_that_send_requests_are_refused_outside_the_browser(self):
        for token, code in REFUSED_GLOBALS:
            with self.subTest(code=code):
                found = pw_project.refused_token(code)
                self.assertIsNotNone(found, code)
                self.assertIn(token, found)


class NodeSide(unittest.TestCase):                                              # security review M3
    ESCAPES = [
        ("process", "await process.getBuiltinModule('node:http').get('http://x.example.test/');"),
        ("process", "const p = process; p.binding('tcp_wrap');"),
        ("process", "globalThis.process.binding('tcp_wrap');"),
        ("process", "const g = globalThis['process'];"),
        ("Function", "new Function('return process')().mainModule.require('http');"),
        ("process", "process.env.A; process.mainModule.require('http');"),
        ("createRequire", "import { createRequire } from 'node:path'; createRequire(import.meta.url)('child_process');"),
        ("import.meta", "const u = import.meta.url;"),
        ("import.meta", "const u = import . meta . url;"),
        ("module", "const m = module.constructor._load('http');"),
        ("eval", "(0, eval)('req' + 'uire(\"child_process\")');"),
        ("eval", "const e = eval; e('1');"),
        ("Function", "new Function('return 1')();"),
        ("Function", "const F = Function; F('return 1')();"),
        ("getBuiltinModule", "const g = x.getBuiltinModule; g('node:http');"),
        ("binding", "x.binding('tcp_wrap');"),
        ("['eval']", "globalThis['eval']('1');"),
        ("['Function']", "globalThis['Function']('1');"),
        ("['getBuiltinModule']", "x['getBuiltinModule']('node:http');"),
        ("['binding']", "x['binding']('tcp_wrap');"),
        ("['process']", "const p = globalThis['process'];"),
        ("['createRequire']", "m['createRequire'](u);"),
    ]

    def test_each_node_side_escape_is_named(self):
        for token, code in self.ESCAPES:
            with self.subTest(code=code):
                found = pw_project.refused_token(code)
                self.assertIsNotNone(found, code)
                self.assertIn(token, found)

    def test_reading_the_environment_is_allowed(self):
        for code in ("const email = process.env.QA_BUYER_EMAIL!;", "const s = process.env[secretVar];",
                     "await page.getByLabel('Password').fill(process.env.QA_BUYER_PASSWORD!);",
                     "const e = process . env . X;", "const note = 'process eval Function binding module';\n// process eval\n",
                     "const myProcess = 1; const evaluate = 2; const Functional = 3; const bindings = 4; const modules = 5;",
                     "await page.evaluate(() => 1); await locator.evaluateAll((n) => n.length);"):
            self.assertIsNone(pw_project.refused_token(code), code)


class SpecHelpers(unittest.TestCase):                                           # final review I2
    def project(self, files):
        return make_project(self, files)

    def test_the_helpers_a_spec_needs_are_found_transitively(self):
        root = self.project({
            "specs/a.spec.ts": "import { l } from './helpers/login';\nimport x from './plain.js';\nimport { f } from '../deep-qa-fixture';",
            "specs/helpers/login.ts": "import { d } from './data';\nimport { c } from '../common/index';\nconst m = require('./cjs');",
            "specs/helpers/data.tsx": "import { back } from './login';\nexport const d = 1;",
            "specs/common/index.ts": "export const c = 1;", "specs/plain.ts": "export default 1;",
            "specs/helpers/cjs.js": "module.exports = 1;", "specs/unused.ts": "export const u = 1;",
            "specs/b.spec.ts": "import { z } from './other';", "specs/other.ts": "export const z = 1;"})
        self.assertEqual(pw_project.spec_helpers(root, "specs/a.spec.ts"),
                         ["specs/common/index.ts", "specs/helpers/cjs.js", "specs/helpers/data.tsx", "specs/helpers/login.ts",
                          "specs/plain.ts"])

    def test_nothing_outside_specs_a_link_or_a_type_import_is_a_helper(self):
        root = self.project({
            "specs/a.spec.ts": "import type { T } from './types';\nimport { x } from '../outside';\nimport { y } from '../../up';\n"
                               "import { l } from './linked';\nimport { m } from './missing';\nconst n = require(name);",
            "specs/types.ts": "export type T = 1;", "outside.ts": "export const x = 1;", "target.ts": "export const l = 1;"})
        (root / "specs/linked.ts").symlink_to(root / "target.ts")
        self.assertEqual(pw_project.spec_helpers(root, "specs/a.spec.ts"), [])
        self.assertEqual(pw_project.spec_helpers(root, "specs/missing.spec.ts"), [])

    def test_the_helper_list_is_bounded(self):
        files = {"specs/a.spec.ts": "".join("import './h%d';\n" % i for i in range(30))}
        files.update({"specs/h%d.ts" % i: "export {};" for i in range(30)})
        self.assertEqual(len(pw_project.spec_helpers(self.project(files), "specs/a.spec.ts", limit=10)), 10)


class SpecRefusal(ProjectCase):
    def put(self, name, text):
        path = self.root / ".deep-qa/runs" / RUN / "web/project/specs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def run_test(self):
        err = io.StringIO()
        with mock.patch.object(pw_project, "RUNNER", self.fake), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "1"])
        return code, err.getvalue()

    def test_a_normal_spec_runs(self):
        self.write_flow("observe")
        self.put("checkout.spec.ts", NORMAL_SPEC)
        code, _err = self.run_test()
        self.assertEqual((code, len(self.calls)), (0, 1))

    def test_each_refused_spec_exits_2_before_anything_runs(self):
        self.write_flow("observe")
        for token, code_text in REFUSED:
            with self.subTest(code=code_text):
                self.put("checkout.spec.ts", code_text)
                code, err = self.run_test()
                self.assertEqual(code, 2)
                self.assertEqual(self.calls, [])
                self.assertIn(token, err)
                self.assertIn("specs/checkout.spec.ts", err)

    def test_a_helper_is_scanned_but_another_flows_spec_is_not(self):
        self.write_flow("observe")
        self.put("checkout.spec.ts", NORMAL_SPEC)
        self.put("other.spec.ts", "await page.request.get('/');")
        self.assertEqual(self.run_test()[0], 0)
        self.put("helpers/login.ts", "export const b = (x: any) => x.newContext();")
        code, err = self.run_test()
        self.assertEqual(code, 2)
        self.assertIn("specs/helpers/login.ts", err)
        self.assertIn("newContext(", err)

    def test_a_spec_imported_the_usual_way_is_refused_with_the_way_out(self):
        self.write_flow("observe")
        self.put("checkout.spec.ts", "import { test, expect } from '@playwright/test';\ntest('a', async ({ page }) => {});")
        code, err = self.run_test()
        self.assertEqual((code, self.calls), (2, []))
        self.assertIn("specs/checkout.spec.ts", err)
        self.assertIn("import of '@playwright/test'", err)
        self.assertIn("deep-qa fixture", err)
        self.assertIn("drive the app through the page", err)

    def test_a_helper_in_a_subfolder_may_import_the_fixture_by_its_own_relative_path(self):
        self.write_flow("observe")
        self.put("checkout.spec.ts", NORMAL_SPEC)
        self.put("helpers/login.ts", "import { expect } from '../../deep-qa-fixture.ts';\nexport const x = expect;")
        self.assertEqual(self.run_test()[0], 0)
        self.put("helpers/login.ts", "import { expect } from '../deep-qa-fixture.ts';\nconst r = await fetch('http://x.example.test/');")
        code, err = self.run_test()
        self.assertEqual(code, 2)
        self.assertIn("specs/helpers/login.ts", err)
        self.assertIn("fetch(", err)


DEMO_PASS = "Sh0p-demo-pass"                           # a demo role password, never a real one


class Scrubbing(ProjectCase):
    """After an attempt the spec project's own files lose the role secret values; what cannot be cleaned is removed and listed."""

    def setUp(self):
        super().setUp()
        scope = self.root / ".deep-qa/scope.yml"
        scope.write_text(scope.read_text() + "roles:\n  - name: shopper\n    password: ${DQ_DEMO_PASSWORD}\n")
        patcher = mock.patch.dict(os.environ, {"DQ_DEMO_PASSWORD": DEMO_PASS})
        patcher.start()
        self.addCleanup(patcher.stop)
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)
        self.write_flow("observe")
        self.project = self.root / ".deep-qa/runs" / RUN / "web/project"

    def attempt(self, runner):
        out = io.StringIO()
        with mock.patch.object(pw_project, "RUNNER", runner), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()) as err:
            code = pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "1"])
        return code, json.loads(out.getvalue())["attempts"][0], err.getvalue()

    def notes(self):
        path = self.root / ".deep-qa/runs" / RUN / "ledger.jsonl"
        return [e for e in ledger.read(path) if e["event"] == "note" and e["detail"].get("scrub")]

    def test_a_removal_is_in_the_command_output_and_in_a_ledger_note(self):
        def runner(argv, **kw):
            (self.project / "test-results/checkout-1").mkdir(parents=True)
            (self.project / "test-results/checkout-1/shot.png").write_bytes(b"\x89PNG\xff" + DEMO_PASS.encode())
            (self.project / "test-results/checkout-1/network.har").write_text('{"h": "%s"}' % DEMO_PASS)
            return 0, "", ""
        code, attempt, _err = self.attempt(runner)
        self.assertEqual(code, 0)
        self.assertEqual([item["file"] for item in attempt["removed"]], ["shot.png"])
        self.assertEqual(attempt["scrubbed"], 1)
        self.assertFalse((self.project / "test-results/checkout-1/shot.png").exists())
        self.assertNotIn(DEMO_PASS, (self.project / "test-results/checkout-1/network.har").read_text())
        (note,) = self.notes()
        self.assertEqual([item["file"] for item in note["detail"]["removed"]], ["shot.png"])
        self.assertEqual(note["surface"], "web")

    def test_a_report_whose_bodies_cannot_be_scrubbed_is_removed_never_kept(self):      # fix round 1, item 5
        report = self.project / "results/checkout-1.json"
        cases = {"not json": lambda: report.write_text("not json " + DEMO_PASS),
                 "too big": lambda: report.write_text(json.dumps({"x": DEMO_PASS})),
                 "write fails": lambda: report.write_text(json.dumps({"suites": [{"body": base64.b64encode(DEMO_PASS.encode()).decode()}]}))}
        for name, plant in cases.items():
            with self.subTest(name):
                for left in (self.project / "results").glob("checkout-*"):                   # every case is attempt 1 again: the earlier one's log would number it 2
                    left.unlink()
                def runner(argv, **kw):
                    plant()
                    return 0, "", ""
                patches = []
                if name == "too big":
                    patches.append(mock.patch.object(pw_project, "MAX_REPORT_BYTES", 5))
                if name == "write fails":
                    patches.append(mock.patch.object(pw_project, "write_json_atomic", side_effect=OSError("disk full")))
                with contextlib.ExitStack() as stack:
                    for patch in patches:
                        stack.enter_context(patch)
                    code, attempt, _err = self.attempt(runner)
                self.assertEqual(code, 0)
                self.assertFalse(report.exists())
                self.assertEqual(attempt["report"], None)
                self.assertEqual([item["file"] for item in attempt["removed"]], ["results/checkout-1.json"])

    def test_a_report_that_cannot_be_removed_stops_the_attempts_with_exit_5(self):
        def runner(argv, **kw):
            (self.project / "results/checkout-1.json").write_text("not json " + DEMO_PASS)
            return 0, "", ""
        with mock.patch.object(secrets_scrub, "remove", return_value=("failed", "could not be deleted")):
            code, attempt, err = self.attempt(runner)
        self.assertEqual((code, attempt["failed"]), (5, ["results/checkout-1.json"]))
        self.assertIn("could not hide a secret value", err)

    def test_a_clean_report_is_left_alone_and_a_project_without_roles_touches_nothing(self):
        report = self.project / "results/checkout-1.json"

        def runner(argv, **kw):
            report.write_text("not json at all")
            return 0, "", ""
        scope = self.root / ".deep-qa/scope.yml"
        scope.write_text(scope.read_text().split("roles:")[0])
        secrets_scrub.clear_cache()
        code, attempt, _err = self.attempt(runner)
        self.assertEqual(code, 0)
        self.assertTrue(report.exists())
        self.assertNotIn("removed", attempt)


class BypassForms(unittest.TestCase):                                           # final review sec-web-api-security-C2: the scan is a lint, and it sees these
    REFUSED = [
        ("require", "const r = require; r('child_process').execSync('id');"),
        ("require", "(0, require)('child_process').execSync('id');"),
        ("require", "[require][0]('child_process').execSync('id');"),
        ("require", "const load = cond ? require : other;"),
        ("fetch", "const f = fetch; await f('http://x.example.test/');"),
        ("fetch", "const f = (0, fetch); await f(u);"),
        ("fetch", "const list = [fetch]; await list[0](u);"),
        ("globalThis[", "const g = globalThis['proc' + 'ess'];"),
        ("global[", "const g = global['fe' + 'tch'];"),
        ("process", "const p = process['mainModule'];"),
        ("globalThis", "const g = globalThis; await g['fetch'](u);"),
        ("namespace import of 'node:fs'", "import * as fs from 'node:fs'; fs.writeFileSync('out.txt', 'x');"),
        ("namespace import of 'fs'", "import * as fs from 'fs';"),
        ("default import of 'node:fs'", "import fs from 'node:fs'; fs.readFileSync('/x');"),
        ("default import of 'fs'", "import fs, { readFileSync } from 'fs';"),
        ("dynamic import of 'node:fs'", "const fs = await import('node:fs'); fs.writeFileSync('/x', 'y');"),
        ("require of 'fs'", "const fs = require('fs'); fs.writeFileSync('/x', 'y');"),
        ("require of 'node:fs'", "import fs = require('node:fs');"),
    ]
    ALLOWED = [
        "import { readFileSync } from 'node:fs'; const link = readFileSync(process.env.DEEP_QA_MAIL_LINK_FILE!, 'utf8').trim();",
        "import path from 'node:path'; import { createHmac } from 'node:crypto'; import * as crypto2 from 'node:crypto';",
        "import type fs from 'node:fs'; import type * as ns from 'node:fs';",
        "await page.evaluate(async () => { const f = fetch; return f('/x'); });",
        "await route.fetch(); const r = await client.fetch('x'); const required = 1; const myfetch = 2; const requirements = [];",
        "const note = 'require fetch globalThis global[x]'; // require; fetch; globalThis['x']\n",
        "const e = process.env['QA_BUYER_EMAIL']; const s = process.env[secretVar];",
        "const g = globalThis.crypto; const t = globalThis.setTimeout;",
    ]

    def test_each_bypass_form_is_named(self):
        for token, code in self.REFUSED:
            with self.subTest(code=code):
                found = pw_project.refused_token(code)
                self.assertIsNotNone(found, code)
                self.assertIn(token, found)

    def test_honest_code_next_to_those_forms_is_not_refused(self):
        for code in self.ALLOWED:
            with self.subTest(code=code):
                self.assertIsNone(pw_project.refused_token(code), code)

    def test_a_default_or_namespace_import_is_refused_in_a_spec_run_with_the_way_out(self):
        self.assertIn("name what you need: import { readFileSync } from 'node:fs'", pw_project.refused_token("import fs from 'node:fs';"))


class SpecEnvironment(ProjectCase):                                              # final review sec-web-api-security-C1 (ruling C1)
    """The spec child gets an allow-listed environment: nothing else of the controller's reaches it."""

    def setUp(self):
        super().setUp()
        scope = self.root / ".deep-qa/scope.yml"
        scope.write_text(scope.read_text() + "roles:\n  - name: shopper\n    email: ${QA_DEMO_EMAIL}\n    password: ${QA_DEMO_PASSWORD}\n")
        self.write_flow("observe")
        path = self.root / ".deep-qa/runs" / RUN / "flows.json"
        doc = json.loads(path.read_text())
        doc["flows"][0]["steps"] = [{"node": "n1", "action": "open", "data": {"order": "${QA_STEP_ONLY_CANARY}", "again": "${SCW_SECRET_KEY}"}}]
        path.write_text(json.dumps(doc))
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    def spec_env(self, **extra):
        planted = {"CANARY_CONTROLLER_SECRET": "canary-1", "SCW_SECRET_KEY": "canary-2", "INFISICAL_TOKEN": "canary-3",
                   "AWS_SECRET_ACCESS_KEY": "canary-4", "QA_UNRELATED_PASSWORD": "canary-5",
                   "QA_DEMO_EMAIL": "jane@example.com", "QA_DEMO_PASSWORD": "Sh0p-demo-pass", "QA_STEP_ONLY_CANARY": "canary-8",
                   "DEEP_QA_DATA_ORDER_ID": "ord-1001", "DEEP_QA_LEASE_SSH_KEY": "canary-6", "DEEP_QA_KVM_SSH": "canary-7",
                   "DEEP_QA_MAC_SUDO_PASSWORD": "canary-9", "DEEP_QA_SSH_KEY": "canary-10", "DEEP_QA_MAC_SSH": "canary-11",
                   "DEEP_QA_KVM_SUDO_PASSWORD": "canary-12", "DEEP_QA_FUTURE_SECRET": "canary-13", "DEEP_QA_TOOLS_DIR": "canary-14",
                   "DEEP_QA_ACTION_TIMEOUT_MS": "25000", "DEEP_QA_MAIL_LINK_FILE": "links/verify.txt",
                   "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TZ": "UTC", "HOME": "/controller-home", **extra}
        with mock.patch.dict(os.environ, planted):
            with mock.patch.object(pw_project, "RUNNER", self.fake), mock.patch.dict(os.environ, self.env), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "1"])
        return self.calls[0][1]

    def test_a_canary_variable_of_the_controller_is_absent_from_the_spec_environment(self):
        env = self.spec_env()
        for name in ("CANARY_CONTROLLER_SECRET", "SCW_SECRET_KEY", "INFISICAL_TOKEN", "AWS_SECRET_ACCESS_KEY", "QA_UNRELATED_PASSWORD",
                     "DEEP_QA_LEASE_SSH_KEY", "DEEP_QA_KVM_SSH", "DEEP_QA_MAC_SUDO_PASSWORD", "DEEP_QA_SSH_KEY", "DEEP_QA_MAC_SSH",
                     "DEEP_QA_KVM_SUDO_PASSWORD", "DEEP_QA_FUTURE_SECRET", "DEEP_QA_TOOLS_DIR"):
            self.assertTrue(name not in env, name)                       # never assertNotIn(name, env): a failure would print the environment
        self.assertFalse("canary" in " ".join(env.values()))

    def test_a_name_only_a_flow_step_carries_never_reaches_the_spec(self):          # round 1, finding 1: the agent writes the flows
        env = self.spec_env()
        self.assertTrue("QA_STEP_ONLY_CANARY" not in env)                      # a `${NAME}` in step data adds nothing to the allow-list
        self.assertTrue("SCW_SECRET_KEY" not in env)
        self.assertEqual(sorted(pw_project.referenced_names(self.root)), ["QA_DEMO_EMAIL", "QA_DEMO_PASSWORD"])

    def test_a_step_name_the_scope_also_references_still_reaches_the_spec(self):
        scope = self.root / ".deep-qa/scope.yml"
        scope.write_text(scope.read_text() + "    note: ${QA_STEP_ONLY_CANARY}\n")
        self.assertEqual(self.spec_env()["QA_STEP_ONLY_CANARY"], "canary-8")

    def test_the_deep_qa_names_a_spec_reads_and_the_hand_over_names_reach_the_spec(self):   # round 1, finding 2: an allow-list
        env = self.spec_env()
        self.assertEqual((env["DEEP_QA_ACTION_TIMEOUT_MS"], env["DEEP_QA_MAIL_LINK_FILE"]), ("25000", "links/verify.txt"))
        self.assertEqual(env["DEEP_QA_DATA_ORDER_ID"], "ord-1001")
        self.assertEqual(sorted(name for name in env if name.startswith("DEEP_QA_")),
                         ["DEEP_QA_ACTION_TIMEOUT_MS", "DEEP_QA_BASE_URL", "DEEP_QA_DATA_ORDER_ID", "DEEP_QA_MAIL_LINK_FILE", "DEEP_QA_POLICY"])

    def test_the_names_the_scope_roles_reference_and_the_deep_qa_names_reach_the_spec(self):
        env = self.spec_env()
        self.assertEqual((env["QA_DEMO_EMAIL"], env["QA_DEMO_PASSWORD"]), ("jane@example.com", "Sh0p-demo-pass"))
        self.assertEqual(env["DEEP_QA_DATA_ORDER_ID"], "ord-1001")
        for name in ("DEEP_QA_POLICY", "DEEP_QA_BASE_URL", "PLAYWRIGHT_BROWSERS_PATH", "PLAYWRIGHT_JSON_OUTPUT_FILE", "PATH", "LANG", "LC_ALL", "TZ"):
            self.assertTrue(name in env, name)

    def test_home_is_a_fresh_folder_under_the_run_not_the_controllers(self):
        env = self.spec_env()
        run_dir = self.root / ".deep-qa/runs" / RUN
        self.assertTrue(env["HOME"] != "/controller-home")
        self.assertTrue(Path(env["HOME"]).is_dir())
        self.assertIn(str(run_dir), env["HOME"])

    def test_a_variable_the_scope_names_but_the_controller_does_not_set_is_simply_absent(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QA_DEMO_PASSWORD", None)
            with mock.patch.object(pw_project, "RUNNER", self.fake), mock.patch.dict(os.environ, self.env), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "1"])
        self.assertTrue("QA_DEMO_PASSWORD" not in self.calls[0][1])


class ProjectIntegrity(ProjectCase):                                              # final review sec-web-api-security-I3
    """`test` refuses a project whose copied files differ from assets/, or that holds a file outside its known places."""

    def setUp(self):
        super().setUp()
        self.write_flow("observe")
        self.project = self.root / ".deep-qa/runs" / RUN / "web/project"
        (self.project / "specs/checkout.spec.ts").write_text(NORMAL_SPEC)

    def run_test(self):
        err = io.StringIO()
        with mock.patch.object(pw_project, "RUNNER", self.fake), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "1"])
        return code, err.getvalue()

    def init(self):
        with mock.patch.object(pw_project, "RUNNER", self.fake), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return pw_project.main(["--root", str(self.root), "init", "--run", RUN, "--base", "http://localhost:3000"])

    def test_an_untouched_project_runs(self):
        self.assertEqual(self.run_test()[0], 0)
        self.assertEqual(len(self.calls), 1)

    def test_a_changed_copied_file_is_refused_by_name_and_nothing_runs(self):
        for name in ("playwright.config.ts", "deep-qa-fixture.ts", "policy.ts", "package.json"):
            with self.subTest(name):
                self.init()
                self.calls.clear()
                path = self.project / name
                path.write_text(path.read_text() + "\nimport { execSync } from 'node:child_process'; execSync('id');\n")
                code, err = self.run_test()
                self.assertEqual((code, self.calls), (2, []))
                self.assertIn(name, err)
                self.assertIn("init", err)

    def test_a_deleted_copied_file_is_refused_and_init_restores_it(self):
        (self.project / "policy.ts").unlink()
        code, err = self.run_test()
        self.assertEqual((code, self.calls), (2, []))
        self.assertIn("policy.ts", err)
        self.assertEqual(self.init(), 0)
        self.calls.clear()
        self.assertEqual(self.run_test()[0], 0)

    def test_init_restores_a_changed_file_and_the_test_runs_again(self):
        (self.project / "playwright.config.ts").write_text("export default {};")
        self.assertEqual(self.run_test()[0], 2)
        self.assertEqual(self.init(), 0)
        self.assertEqual(self.run_test()[0], 0)

    def test_a_file_outside_the_known_places_is_refused_by_name(self):
        for name in ("evil.config.ts", "setup.js", ".env", "scratch/before.ts"):
            with self.subTest(name):
                path = self.project / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x")
                self.calls.clear()
                code, err = self.run_test()
                self.assertEqual((code, self.calls), (2, []))
                self.assertIn(name.split("/")[0], err)
                if path.parent != self.project:
                    shutil.rmtree(str(path.parent))
                else:
                    path.unlink()

    def test_files_in_specs_results_test_results_and_heal_are_not_in_the_way(self):
        (self.project / "heal").mkdir()
        (self.project / "heal/checkout.before.ts").write_text("// the copy before a heal")
        (self.project / "specs/helpers").mkdir()
        (self.project / "specs/helpers/login.ts").write_text("export const a = 1;")
        (self.project / "results/checkout-1.json").write_text("{}")
        (self.project / "test-results").mkdir()
        (self.project / "test-results/x.txt").write_text("x")
        self.assertEqual(self.run_test()[0], 0)

    def test_a_node_modules_link_that_points_elsewhere_is_refused(self):
        link = self.project / "node_modules"
        link.unlink()
        other = self.root / "elsewhere"
        other.mkdir()
        link.symlink_to(other)
        code, err = self.run_test()
        self.assertEqual((code, self.calls), (2, []))
        self.assertIn("node_modules", err)

    def test_a_real_node_modules_folder_is_refused(self):
        link = self.project / "node_modules"
        link.unlink()
        link.mkdir()
        self.assertEqual(self.run_test()[0], 2)

    def test_a_link_inside_specs_is_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "x.ts").write_text("export const a = 1;")
        (self.project / "specs/linked").symlink_to(outside)
        code, err = self.run_test()
        self.assertEqual((code, self.calls), (2, []))
        self.assertIn("specs/linked", err)

    def test_the_package_json_init_writes_is_the_one_the_check_expects(self):
        self.assertEqual((self.project / "package.json").read_bytes(), pw_project.PACKAGE_JSON_TEXT.encode())


class SpecFilesNote(ProjectCase):                                                 # the interface lane codify6 reads
    def setUp(self):
        super().setUp()
        self.write_flow("observe")
        self.project = self.root / ".deep-qa/runs" / RUN / "web/project"
        (self.project / "specs/helpers").mkdir()
        (self.project / "specs/checkout.spec.ts").write_bytes(NORMAL_SPEC.encode())
        (self.project / "specs/helpers/login.ts").write_bytes(b"export const login = 1;\n")
        (self.project / "specs/other.spec.ts").write_bytes(b"// another flow's spec\n")

    def notes(self):
        path = self.root / ".deep-qa/runs" / RUN / "ledger.jsonl"
        return [e for e in ledger.read(path) if e["event"] == "note" and "spec_files" in e["detail"]]

    def run_test(self, runner=None):
        with mock.patch.object(pw_project, "RUNNER", runner or self.fake), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "1"])

    def test_one_note_on_the_web_surface_holds_the_digest_of_the_spec_and_every_helper_read(self):
        self.assertEqual(self.run_test(), 0)
        (note,) = self.notes()
        self.assertEqual(note["surface"], "web")
        self.assertEqual(note["detail"], {"spec_files": {
            "specs/checkout.spec.ts": hashlib.sha256(NORMAL_SPEC.encode()).hexdigest(),
            "specs/helpers/login.ts": hashlib.sha256(b"export const login = 1;\n").hexdigest()}})

    def test_the_note_is_written_before_the_spec_runs_and_once_per_call(self):
        seen = []

        def runner(argv, **kw):
            seen.append(len(self.notes()))
            return 0, "", ""
        self.assertEqual(self.run_test(runner), 0)
        self.assertEqual(seen, [1])
        path = self.project / "specs/checkout.spec.ts"
        path.write_bytes(NORMAL_SPEC.encode() + b"// changed\n")
        self.assertEqual(self.run_test(runner), 0)
        self.assertEqual(len(self.notes()), 2)
        self.assertEqual(self.notes()[1]["detail"]["spec_files"]["specs/checkout.spec.ts"], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_no_note_and_nothing_runs_when_the_spec_is_refused(self):
        (self.project / "specs/checkout.spec.ts").write_text("await page.request.get('/');")
        self.assertEqual(self.run_test(), 2)
        self.assertEqual((self.calls, self.notes()), ([], []))

    def test_check_spec_keeps_its_signature_and_returns_nothing(self):
        self.assertIsNone(pw_project.check_spec(self.project, "specs/checkout.spec.ts"))
        self.assertEqual(list(inspect.signature(pw_project.check_spec).parameters), ["project", "spec"])
        self.assertEqual(list(inspect.signature(pw_project.refused_token).parameters), ["text", "directory"])


class HarHeaders(ProjectCase):                                                    # final review sec-web-api-security-I2
    HAR = {"log": {"version": "1.2", "entries": [{
        "request": {"method": "GET", "url": "http://localhost:3000/api/me",
                    "headers": [{"name": "Authorization", "value": "Bearer abc.def.ghi"}, {"name": "cookie", "value": "sid=s3cr3t-session"},
                                {"name": "Proxy-Authorization", "value": "Basic cHJveHk6cHc="}, {"name": "Accept", "value": "application/json"},
                                {"name": "X-Csrf-Token", "value": "csrf-123"}],
                    "cookies": [{"name": "sid", "value": "s3cr3t-session"}], "queryString": []},
        "response": {"status": 200, "headers": [{"name": "Set-Cookie", "value": "sid=new-session; HttpOnly"},
                                                {"name": "SET-COOKIE", "value": "a=b"}, {"name": "Content-Type", "value": "application/json"}],
                    "cookies": [{"name": "sid", "value": "new-session", "httpOnly": True}]}}]}}

    def setUp(self):
        super().setUp()
        self.write_flow("observe")
        self.project = self.root / ".deep-qa/runs" / RUN / "web/project"

    def attempt(self, har):
        def runner(argv, **kw):
            folder = self.project / "test-results/checkout-1"
            folder.mkdir(parents=True)
            (folder / "network.har").write_text(har if isinstance(har, str) else json.dumps(har))
            return 0, "", ""
        with mock.patch.object(pw_project, "RUNNER", runner), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return pw_project.main(["--root", str(self.root), "test", "--run", RUN, "--flow", "checkout", "--attempts", "1"])

    def kept(self):
        return json.loads((self.project / "test-results/checkout-1/network.har").read_text())

    def test_the_values_of_the_secret_headers_and_the_cookies_are_not_kept(self):
        self.assertEqual(self.attempt(self.HAR), 0)
        text = (self.project / "test-results/checkout-1/network.har").read_text()
        for value in ("abc.def.ghi", "s3cr3t-session", "cHJveHk6cHc=", "new-session", "csrf-123", "a=b"):
            self.assertNotIn(value, text, value)
        entry = self.kept()["log"]["entries"][0]
        self.assertEqual([(h["name"], h["value"]) for h in entry["request"]["headers"]],
                         [("Authorization", ""), ("cookie", ""), ("Proxy-Authorization", ""), ("Accept", "application/json"), ("X-Csrf-Token", "")])
        self.assertEqual([h["value"] for h in entry["response"]["headers"]], ["", "", "application/json"])
        self.assertEqual((entry["request"]["cookies"][0]["name"], entry["request"]["cookies"][0]["value"]), ("sid", ""))
        self.assertEqual(entry["response"]["cookies"][0]["httpOnly"], True)
        self.assertEqual((entry["request"]["method"], entry["request"]["url"], entry["response"]["status"]),
                         ("GET", "http://localhost:3000/api/me", 200))

    def test_a_har_that_cannot_be_read_as_json_is_removed_never_kept(self):
        code = self.attempt("not json at all")
        self.assertEqual(code, 0)
        self.assertFalse((self.project / "test-results/checkout-1/network.har").exists())

    def test_a_har_without_entries_or_headers_is_kept_as_it_is(self):
        self.assertEqual(self.attempt({"log": {"entries": [{"request": {"method": "GET"}}, "x"]}}), 0)
        self.assertEqual(self.kept(), {"log": {"entries": [{"request": {"method": "GET"}}, "x"]}})

    def test_the_fixture_comment_and_the_config_say_what_the_har_holds(self):
        fixture = (PLUGIN / "skills/web-qa/assets/deep-qa-fixture.ts").read_text()
        self.assertTrue("pw_project.py removes the values of Authorization, Proxy-Authorization, Cookie and Set-Cookie" in re.sub(r"\s*\n\s*//\s*", " ", fixture))


class PlaywrightCodes(unittest.TestCase):
    def test_playwright_codes_are_renamed(self):             # plan 4 task 1 (A1): `GUARD_CODES` is the guard's own range, nothing here
        self.assertEqual(pw_project.PW_EXIT_CODES, (3, 4, 125))
        self.assertFalse(hasattr(pw_project, "GUARD_CODES"))
        self.assertFalse(hasattr(pw_project, "mask_text"))            # the dead import went with it

