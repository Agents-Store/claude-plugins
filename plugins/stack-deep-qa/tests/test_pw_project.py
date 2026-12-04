from __future__ import annotations

import contextlib
import io
import json
from unittest import mock

from helpers import *  # noqa: F401,F403
import pw_project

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

    def test_mutate_flows_reset_between_attempts(self):
        self.write_flow("mutate")
        (self.root / ".deep-qa/runs" / RUN / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1"}))
        self.main("test", "--run", RUN, "--flow", "checkout", "--attempts", "3")
        resets = [a for a, _ in self.calls if "sandbox.py" in " ".join(a) and "reset" in a]
        self.assertEqual(len(resets), 2)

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


class SpecScan(unittest.TestCase):
    def test_normal_spec_is_not_refused(self):
        self.assertIsNone(pw_project.refused_token(NORMAL_SPEC))

    def test_each_way_around_the_policy_is_named(self):
        for token, code in REFUSED:
            with self.subTest(code=code):
                found = pw_project.refused_token(code)
                self.assertIsNotNone(found, code)
                self.assertIn(token, found)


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
