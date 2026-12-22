from __future__ import annotations

import base64
import contextlib
import io
import json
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
        self.assertEqual(code, 0)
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
     FIXTURE_IMPORT + "import path from 'node:path'; import fs from 'fs'; import 'fs/promises'; import t from 'node:test';",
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
            return 1, "", ""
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
                def runner(argv, **kw):
                    plant()
                    return 1, "", ""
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
            return 1, "", ""
        with mock.patch.object(secrets_scrub, "remove", return_value=("failed", "could not be deleted")):
            code, attempt, err = self.attempt(runner)
        self.assertEqual((code, attempt["failed"]), (5, ["results/checkout-1.json"]))
        self.assertIn("could not hide a secret value", err)

    def test_a_clean_report_is_left_alone_and_a_project_without_roles_touches_nothing(self):
        report = self.project / "results/checkout-1.json"

        def runner(argv, **kw):
            report.write_text("not json at all")
            return 1, "", ""
        scope = self.root / ".deep-qa/scope.yml"
        scope.write_text(scope.read_text().split("roles:")[0])
        secrets_scrub.clear_cache()
        code, attempt, _err = self.attempt(runner)
        self.assertEqual(code, 0)
        self.assertTrue(report.exists())
        self.assertNotIn("removed", attempt)


class PlaywrightCodes(unittest.TestCase):
    def test_playwright_codes_are_renamed(self):             # plan 4 task 1 (A1): `GUARD_CODES` is the guard's own range, nothing here
        self.assertEqual(pw_project.PW_EXIT_CODES, (3, 4, 125))
        self.assertFalse(hasattr(pw_project, "GUARD_CODES"))
        self.assertFalse(hasattr(pw_project, "mask_text"))            # the dead import went with it

