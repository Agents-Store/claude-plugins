"""LEDGER:215, 222, 244 and mitmproxy2swagger (233): the browser policy, the spec project and playwright-cli against Juice Shop."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import provision  # noqa: E402

LIVE = harness.FIXTURES / "live"
WEBQA = harness.WEBQA
DEEPQA = harness.DEEPQA


class WebLive(unittest.TestCase):
    def setUp(self):
        for tool in ("web-node", "playwright-chromium"):
            harness.need_tool(tool)
        self.live = harness.session(self)
        live = self.live
        self.base = live.url("shop", 3000)
        self.redirect = live.url("redirect", 8080)
        live.env["DQ_LIVE_REDIRECT_URL"] = self.redirect
        self.web = live.runs_dir() / "web"

    def add_flow(self, flow_id, title):
        live = self.live
        node = json.dumps({"kind": "page", "surface": "web", "path": "/", "source": "dynamic"})
        live.script(DEEPQA / "app_model.py", "add", "--node", node)
        flow = {"id": flow_id, "surface": "web", "role": "guest", "risk": [], "class": "observe", "title": title,
                "steps": [{"node": "web:/", "action": "open", "data": None}]}
        path = live.runs_dir() / ("flow-%s.json" % flow_id)
        path.write_text(json.dumps(flow))
        done = live.script(DEEPQA / "flows.py", "add", "--run", live.run_id, "--file", str(path))
        self.assertEqual(done.returncode, 0, done.stderr)

    def run_flow(self, flow_id):
        done = self.live.script(WEBQA / "pw_project.py", "test", "--run", self.live.run_id, "--flow", flow_id,
                                "--attempts", "1", timeout=600.0)
        self.assertIn(done.returncode, (0, 1), done.stderr)              # 1: the command ran and the spec failed (a flow here fails on purpose)
        attempt = json.loads(done.stdout)["attempts"][0]
        return attempt, json.loads(Path(attempt["report"]).read_text()) if attempt["report"] else None

    def test_playwright_policy_live(self):
        live = self.live
        # ---- the policy and the spec project
        done = live.script(WEBQA / "pw_project.py", "init", "--run", live.run_id, "--base", self.base)
        self.assertEqual(done.returncode, 0, done.stderr)
        policy = json.loads((self.web / "browser-policy.json").read_text())
        cli = json.loads((self.web / "cli.config.json").read_text())
        self.assertEqual(policy["host_resolver_rules"], "MAP * ~NOTFOUND, EXCLUDE %s" % harness.LOOPBACK)
        self.assertEqual(cli["network"]["allowedOrigins"], ["http://%s:*" % harness.LOOPBACK, "https://%s:*" % harness.LOOPBACK])
        specs = self.web / "project" / "specs"
        for name in ("shop", "blocked", "broken", "deny"):
            shutil.copyfile(str(LIVE / "web" / "specs" / (name + ".spec.ts")), str(specs / (name + ".spec.ts")))
            if name != "deny":                                   # the spec that reaches for the request fixture is refused by the scan
                self.add_flow(name, "live flow " + name)
        # ---- the routes, the resolver-rule redirect block and the reporter shape, through the guard
        attempt, report = self.run_flow("shop")
        self.assertEqual(attempt["exit"], 0)
        self.assertEqual(sorted(report), ["config", "errors", "stats", "suites"])
        self.assertEqual((report["stats"]["expected"], report["stats"]["unexpected"]), (1, 0))
        test = report["suites"][0]["specs"][0]["tests"][0]
        self.assertEqual(test["status"], "expected")
        attachments = {a["name"] for a in test["results"][0]["attachments"]}
        self.assertIn("deep-qa-oracles", attachments)
        harness.record("playwright", "report-pass.json", json.dumps(report, indent=2))
        attempt, report = self.run_flow("blocked")
        self.assertEqual(attempt["exit"], 0, Path(attempt["log"]).read_text()[-1500:])
        self.assertEqual(report["stats"]["expected"], 1, Path(attempt["log"]).read_text()[-1500:])
        attempt, report = self.run_flow("broken")
        self.assertNotEqual(attempt["exit"], 0)
        self.assertEqual((report["stats"]["expected"], report["stats"]["unexpected"]), (0, 1))
        failed = report["suites"][0]["specs"][0]["tests"][0]["results"][0]
        self.assertEqual(failed["status"], "failed")
        self.assertTrue(failed["error"]["message"] and failed["errorLocation"]["line"] > 0, failed.keys())
        self.assertTrue(any(a["name"] == "screenshot" and a.get("path") for a in failed["attachments"]), failed["attachments"])
        harness.record("playwright", "report-fail.json", json.dumps(report, indent=2))
        # the same spec with the resolver rule taken out of the policy: the hop of the redirect now loads, so the rule is what blocks it
        saved = (self.web / "browser-policy.json").read_text()
        loose = dict(policy, host_resolver_rules="MAP nothing.example.test ~NOTFOUND")
        (self.web / "browser-policy.json").write_text(json.dumps(loose))
        attempt, report = self.run_flow("blocked")
        self.assertEqual((report["stats"]["expected"], report["stats"]["unexpected"]), (0, 1))
        self.assertIn("ERR_NAME_NOT_RESOLVED", json.dumps(report))                  # the assertion that failed names the error it wanted
        (self.web / "browser-policy.json").write_text(saved)
        attempt, report = self.run_flow("blocked")
        self.assertEqual(report["stats"]["expected"], 1)
        # ---- the reports into candidates: an assertion candidate with a copied screenshot, and what the policy blocked
        for flow in ("broken", "blocked"):
            done = live.script(WEBQA / "pw_results.py", "candidates", "--run", live.run_id, "--flow", flow, "--report",
                               str(self.web / "project" / "results" / ("%s-1.json" % flow)))
            self.assertEqual(done.returncode, 0, done.stderr)
            summary = json.loads(done.stdout.splitlines()[-1])
            out = json.loads(Path(summary["out"]).read_text())
            if flow == "broken":
                # the failed expect, and perhaps a request that the page itself aborted while the spec ended (a low oracle)
                self.assertEqual([c["oracle"] for c in out["candidates"] if c["oracle"] != "request-failed"], ["assertion"], out)
                self.assertEqual(out["other"], [])
                shots = list((live.runs_dir() / "evidence" / "web" / "broken").rglob("*.png"))
                self.assertTrue(shots, "the screenshot of the failed spec is copied")
            else:
                origins = {b["origin"] for b in out["blocked"]}
                self.assertIn("http://localhost:%s" % self.base.rsplit(":", 1)[1], origins)
        # ---- the request fixture is denied at run time (a spec that uses it never passes the scan)
        install = Path(subprocess.run([sys.executable, "-B", str(DEEPQA / "provision.py"), "which", "--tool", "web-node", "--bin",
                                       "playwright"], capture_output=True, text=True, env=live.env).stdout.strip())
        env = dict(live.env, DEEP_QA_POLICY=str(self.web / "browser-policy.json"), DEEP_QA_BASE_URL=self.base,
                   PLAYWRIGHT_BROWSERS_PATH=str(provision.install_dir("playwright-chromium", provision.load_lock(), os.environ)),
                   PLAYWRIGHT_JSON_OUTPUT_FILE=str(self.web / "project" / "results" / "deny.json"))
        guard = [sys.executable, "-B", str(harness.GUARD / "qa_guard.py"), "--root", str(live.root), "run", "--target", self.base,
                 "--class", "observe", "--run", live.run_id, "--surface", "web", "--", str(install), "test", "deny.spec.ts",
                 "--config", str(self.web / "project" / "playwright.config.ts")]
        done = subprocess.run(guard, cwd=str(self.web / "project"), env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout[-1500:] + done.stderr[-500:])
        # ---- the HAR that the fixture records, into an OpenAPI draft (mitmproxy2swagger 0.15.0, no examples, no headers)
        hars = sorted((self.web / "project").rglob("network.har"))
        self.assertTrue(hars)
        harness.need_tool("mitmproxy2swagger")
        done = live.script(harness.APIQA / "api_cmd.py", "har2openapi", "--run", live.run_id, "--har", str(hars[0]),
                           "--prefix", self.base)
        self.assertEqual(done.returncode, 0, done.stderr)
        drafted = json.loads(done.stdout.splitlines()[-1])
        text = Path(drafted["out"]).read_text()
        self.assertIn("openapi:", text)
        self.assertGreater(drafted["kept"], 0)

    def test_playwright_cli_session_against_juice_shop(self):                    # LEDGER:215, 244
        live = self.live
        done = live.script(WEBQA / "pw_project.py", "init", "--run", live.run_id, "--base", self.base)
        self.assertEqual(done.returncode, 0, done.stderr)
        lock = provision.load_lock()
        cli = subprocess.run([sys.executable, "-B", str(DEEPQA / "provision.py"), "which", "--tool", "web-node", "--bin",
                              "playwright-cli"], capture_output=True, text=True, env=live.env).stdout.strip()
        env = dict(live.env, PLAYWRIGHT_BROWSERS_PATH=str(provision.install_dir("playwright-chromium", lock, os.environ)))
        session = "-s=qa-live"

        def run(*words, guarded=True, timeout=180.0):
            argv = [cli, session, *words]
            if guarded:
                argv = [sys.executable, "-B", str(harness.GUARD / "qa_guard.py"), "--root", str(live.root), "run", "--target",
                        self.base, "--class", "observe", "--run", live.run_id, "--surface", "web", "--"] + argv
            return subprocess.run(argv, cwd=str(self.web), env=env, capture_output=True, text=True, timeout=timeout)

        try:
            opened = run("open", self.base, "--config=cli.config.json")
            self.assertEqual(opened.returncode, 0, opened.stdout[-800:] + opened.stderr[-800:])
            self.assertIn("OWASP Juice Shop", opened.stdout)                      # `scheme://host:*` let this random port in
            snapshot = run("snapshot", "--depth=3")
            self.assertEqual(snapshot.returncode, 0, snapshot.stderr[-500:])
            # a host the config does not list is refused by the CLI itself (no guard: the guard would refuse the argument first)
            other = "http://localhost:%s/" % self.base.rsplit(":", 1)[1]
            refused = run("goto", other, guarded=False)
            self.assertNotIn("OWASP Juice Shop", refused.stdout, refused.stdout[-500:])
            seen = (refused.stdout + refused.stderr).lower()
            print("playwright-cli goto outside the config: exit %d, %s" % (refused.returncode, seen[:200].replace("\n", " ")),
                  file=sys.stderr)
            self.assertTrue(refused.returncode != 0 or "not allowed" in seen or "blocked" in seen or "err_" in seen, seen[-500:])
        finally:
            run("close", guarded=False, timeout=60.0)


if __name__ == "__main__":
    unittest.main()
