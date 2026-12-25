from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from helpers import *  # noqa: F401,F403
import origins

VIEW = {"targets": [
            {"id": "local", "kind": "host", "match": "localhost", "env": "local", "classes": ["observe", "mutate"]},
            {"id": "prod", "kind": "url", "match": "https://shop.example.test/", "env": "production", "classes": ["observe"]},
            {"id": "wide", "kind": "host", "match": "*.example.test", "env": "staging", "classes": ["observe"]},
            {"id": "lab", "kind": "cidr", "match": "10.0.0.0/24", "env": "local", "classes": ["observe"]},
            {"id": "app", "kind": "app", "match": "com.example.shop", "env": "local", "classes": ["observe"]}],
        "third_party": ["https://cdn.example.test"]}
POLICY = origins.build(VIEW)
ASSETS = WEBQA.parent / "assets"
WEB_FIXTURES = PLUGIN / "tests/fixtures/web"


def node_can_strip_types():
    node = shutil.which("node")
    if not node:
        return None, "node is not installed"
    major, minor = (int(x) for x in subprocess.run([node, "-p", "process.versions.node"], capture_output=True,
                                                 text=True).stdout.split(".")[:2])
    if (major, minor) < (22, 6):
        return None, "node cannot strip types"
    return node, ""


class Policy(unittest.TestCase):
    def test_policy_lists_scope_origins_and_third_parties(self):
        self.assertIn({"scheme": "*", "host": "localhost", "port": "*"}, POLICY["targets"])
        self.assertNotIn({"scheme": "https", "host": "shop.example.test", "port": 443}, POLICY["targets"])      # W3: production without mutate reads only
        self.assertEqual(POLICY["third_party"], [{"scheme": "https", "host": "shop.example.test", "port": 443},
                                                 {"scheme": "https", "host": "cdn.example.test", "port": 443}])
        self.assertEqual(POLICY["service_workers"], "block")

    def test_a_production_target_without_mutate_is_read_only(self):                                          # W3
        def policy(env, classes, kind="url", match="https://shop.example.test/"):
            return origins.build({"targets": [{"id": "t", "kind": kind, "match": match, "env": env, "classes": classes}], "third_party": []})
        prod = policy("production", ["observe"])
        url = "https://shop.example.test/api/orders"
        self.assertTrue(origins.allowed(prod, url, "GET"))
        self.assertTrue(origins.allowed(prod, url, "HEAD"))
        self.assertTrue(origins.allowed(prod, url, "OPTIONS"))
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertFalse(origins.allowed(prod, url, method), method)
        self.assertEqual((prod["targets"], len(prod["third_party"])), ([], 1))
        self.assertIn("EXCLUDE shop.example.test", prod["host_resolver_rules"])                           # the resolver rule still lists the host
        self.assertEqual(prod["skipped"], [])
        self.assertEqual(prod["read_only_targets"], [{"scheme": "https", "host": "shop.example.test", "port": 443}])    # the fixture still records its 5xx
        self.assertEqual(policy("production", ["observe", "mutate"])["read_only_targets"], [])
        self.assertTrue(origins.allowed(policy("production", ["observe", "mutate"]), url, "POST"))        # with mutate it stays a full origin
        self.assertTrue(origins.allowed(policy("staging", ["observe"]), url, "POST"))                     # any other env stays as it was
        self.assertTrue(origins.allowed(policy("local", ["observe"]), url, "DELETE"))
        host = policy("production", ["observe"], kind="host", match="shop.example.test")                  # a host target too
        self.assertFalse(origins.allowed(host, "http://shop.example.test:8080/x", "POST"))
        self.assertTrue(origins.allowed(host, "http://shop.example.test:8080/x", "GET"))

    def test_wildcard_hosts_and_cidrs_are_not_expanded(self):
        self.assertEqual(sorted(s["target"] for s in POLICY["skipped"]), ["lab", "wide"])
        self.assertFalse(origins.allowed(POLICY, "https://a.example.test/"))
        self.assertFalse(origins.allowed(POLICY, "http://10.0.0.5/"))

    def test_allowed_matches_scheme_host_and_port(self):
        rows = [("https://shop.example.test/cart", True), ("https://SHOP.example.test./cart", True),
                ("http://shop.example.test/", False), ("https://shop.example.test:8443/", False),
                ("wss://shop.example.test/live", True), ("ws://shop.example.test/live", False),
                ("http://localhost:%d/" % 3000, True), ("https://localhost/", True),
                ("https://shop.example.test.evil.example.com/", False), ("https://evil.example.com/?u=shop.example.test", False),
                ("data:text/plain,hi", True), ("blob:https://shop.example.test/x", True), ("about:blank", True),
                ("file:///tmp/outside.txt", False), ("javascript:void(0)", False), ("not a url", False)]
        for url, want in rows:
            self.assertIs(origins.allowed(POLICY, url), want, url)

    def test_urls_a_browser_could_read_differently_are_refused(self):
        rows = ["https://evil.example.com\\@shop.example.test/", "https://shop.example.test\t.evil.example.com/",
                "https://shop.example.test%2eevil.example.com/", "https://shop.example.test:80:81/",
                "https://shop.example.test:0/", "https://Kop.example.test/", "https://[::1/",
                "https:shop.example.test", "https://user@evil.example.com:443@evil.example.org/"]
        for url in rows:
            self.assertFalse(origins.allowed(POLICY, url), url)
        self.assertTrue(origins.allowed(POLICY, "https://user:pw@shop.example.test/"))

    def test_third_party_origins_allow_only_reads(self):
        self.assertTrue(origins.allowed(POLICY, "https://cdn.example.test/lib.js", "GET"))
        self.assertFalse(origins.allowed(POLICY, "https://cdn.example.test/collect", "POST"))

    def test_resolver_rule_maps_every_other_host_to_nothing(self):          # Review Focus 1
        self.assertEqual(POLICY["host_resolver_rules"],
                         "MAP * ~NOTFOUND, EXCLUDE cdn.example.test, EXCLUDE localhost, EXCLUDE shop.example.test")

    def test_ip_hosts_are_excluded_from_the_resolver_rule_too(self):         # Ruling T8-r1
        view = {"targets": [{"id": "ip", "kind": "host", "match": "192.0.2.7", "env": "local", "classes": ["observe"]},
                            {"id": "v6", "kind": "url", "match": "http://[2001:db8::1]:8080/", "env": "local",
                             "classes": ["observe"]},
                            {"id": "loop", "kind": "host", "match": "::1", "env": "local", "classes": ["observe"]},
                            {"id": "name", "kind": "host", "match": "localhost", "env": "local", "classes": ["observe"]}],
                "third_party": ["http://198.51.100.9:8000"]}
        policy = origins.build(view)
        # Chromium's `MAP * ~NOTFOUND` maps a literal address as well; an IPv6 literal is listed bare, because the
        # bracketed form did not match in a headless Chromium check (and the bare form did)
        self.assertEqual(policy["host_resolver_rules"],
                         "MAP * ~NOTFOUND, EXCLUDE 192.0.2.7, EXCLUDE 198.51.100.9, EXCLUDE 2001:db8::1, "
                         "EXCLUDE ::1, EXCLUDE localhost")
        self.assertNotIn("[", policy["host_resolver_rules"])
        self.assertTrue(origins.allowed(policy, "http://192.0.2.7:9000/"))
        self.assertTrue(origins.allowed(policy, "http://[2001:db8::1]:8080/x"))
        self.assertFalse(origins.allowed(policy, "http://[2001:db8::1]:8081/x"))
        self.assertTrue(origins.allowed(policy, "http://198.51.100.9:8000/lib.js"))
        self.assertFalse(origins.allowed(policy, "http://198.51.100.10:8000/lib.js"))
        cfg = origins.cli_config(policy)
        self.assertIn("--host-resolver-rules=" + policy["host_resolver_rules"], cfg["browser"]["launchOptions"]["args"])

    def test_non_ascii_hosts_are_skipped(self):
        view = {"targets": [{"id": "idn", "kind": "host", "match": "bücher.example.test", "env": "local",
                             "classes": ["observe"]}], "third_party": []}
        policy = origins.build(view)
        self.assertEqual(policy["targets"], [])
        self.assertEqual([s["target"] for s in policy["skipped"]], ["idn"])

    def test_cli_config_carries_the_resolver_rule_and_allowed_origins(self):
        cfg = origins.cli_config(POLICY)
        self.assertIn("--host-resolver-rules=" + POLICY["host_resolver_rules"], cfg["browser"]["launchOptions"]["args"])
        self.assertEqual(cfg["browser"]["contextOptions"]["serviceWorkers"], "block")
        self.assertTrue(cfg["browser"]["isolated"])
        self.assertNotIn("executablePath", cfg["browser"]["launchOptions"])
        self.assertEqual(sorted(cfg["network"]["allowedOrigins"]),
                         ["http://localhost:*", "https://cdn.example.test", "https://localhost:*", "https://shop.example.test"])

    def test_cli_config_points_at_the_provisioned_chromium(self):               # Ruling T8-d1
        cfg = origins.cli_config(POLICY, executable_path="/tmp/chromium/chrome")
        self.assertEqual(cfg["browser"]["launchOptions"]["executablePath"], "/tmp/chromium/chrome")

    def test_find_chromium_needs_exactly_one_build(self):
        tools = make_project(self, {"playwright-chromium/1.65.2/chromium-1200/chrome-linux64/chrome": ""})
        env = {"DEEP_QA_TOOLS_DIR": str(tools)}
        found = origins.find_chromium(env)
        self.assertEqual(found, tools / "playwright-chromium/1.65.2/chromium-1200/chrome-linux64/chrome")
        other = tools / "playwright-chromium/1.65.2/chromium-1300/chrome-linux64"
        other.mkdir(parents=True)
        (other / "chrome").write_text("")
        self.assertIsNone(origins.find_chromium(env))
        self.assertIsNone(origins.find_chromium({"DEEP_QA_TOOLS_DIR": str(tools / "nowhere")}))

    def test_write_policy_says_on_screen_which_targets_the_browser_cannot_use(self):                          # W10
        import contextlib
        import io
        scope = (PLUGIN / "tests/fixtures/web/scope.yml").read_text()
        wide = scope.replace("third_party:", "  - id: wide\n    kind: host\n    match: \"*.example.test\"\n    env: staging\n"
                                              "    classes: [observe]\nthird_party:")
        for text, expected in ((wide, ["wide"]), (scope, [])):
            root = make_project(self, {".deep-qa/scope.yml": text})
            (root / ".deep-qa/runs/20261204-101500-abcd").mkdir(parents=True)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                _file, _config, policy = origins.write_policy(root, "20261204-101500-abcd", {"DEEP_QA_TOOLS_DIR": str(root / "nowhere")})
            lines = [ln for ln in err.getvalue().splitlines() if ln.startswith("target ")]
            self.assertEqual([s["target"] for s in policy["skipped"]], expected)
            self.assertEqual(len(lines), len(expected), err.getvalue())                                        # one line per skipped target, none without
            for line in lines:
                self.assertIn("wide", line)
                self.assertIn("concrete", line)
                self.assertIn("a wildcard or a network range is skipped", line)

    def test_the_web_docs_state_the_sign_in_budget(self):                                          # W16
        refs = " ".join((PLUGIN / "skills/web-qa/references/flows-and-specs.md").read_text().split())
        skill = " ".join((PLUGIN / "skills/web-qa/SKILL.md").read_text().split())
        for needle in ("sign-in", "`--attempts N` signs in N times", "Handing an id from one flow to the next"):
            self.assertTrue(needle in refs, needle)
        self.assertTrue("a sign-in limit is met by one `test` per flow and few attempts" in skill)
        self.assertTrue("raise nothing without the human" in skill)

    def test_the_web_skill_forbids_run_code_and_filename(self):                 # security review M3
        text = (PLUGIN / "skills/web-qa/SKILL.md").read_text()
        never = text[text.index("When unsure, use `mutate`."):text.index("**No credential on a command line.**")]
        self.assertIn("`run-code`", never)
        self.assertIn("`--filename`", never)
        self.assertIn("driver-code", never)
        table = text[text.index("| Class | Commands |"):text.index("When unsure, use `mutate`.")]
        self.assertNotIn("run-code", table)


    def test_the_spec_project_config_pins_the_policy_and_keeps_no_trace(self):  # ledger T8, security review H4
        config = (ASSETS / "playwright.config.ts").read_text()
        for needle in ("'--host-resolver-rules=' + policy.host_resolver_rules", "process.env.DEEP_QA_POLICY",
                       "serviceWorkers: 'block'", "trace: 'off'", "video: 'off'", "screenshot: 'only-on-failure'",
                       "DEEP_QA_POLICY is not set", "retries: 0", "workers: 1"):
            self.assertIn(needle, config)
        for forbidden in ("retain-on-failure", "trace: 'on'", "on-first-retry", "video: 'on'", "retain-on-first-failure",
                          "storageState"):
            self.assertNotIn(forbidden, config)

    def test_the_config_gives_every_action_a_timeout_of_its_own(self):                                       # W9
        import re
        config = (ASSETS / "playwright.config.ts").read_text()
        self.assertIn("actionTimeout", config)
        self.assertIn("process.env.DEEP_QA_ACTION_TIMEOUT_MS", config)
        self.assertIn("10000", config)
        self.assertRegex(config, r"/\^\[1-9\]\\d\*\$/")                                                          # only a positive integer counts
        node, why = node_can_strip_types()
        if not node:
            self.skipTest(why)
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(str(folder), ignore_errors=True))
        package = folder / "node_modules/@playwright/test"
        package.mkdir(parents=True)
        (package / "package.json").write_text('{"name": "@playwright/test", "type": "module", "main": "index.js"}')
        (package / "index.js").write_text("export const defineConfig = (c) => c;\n")
        (folder / "package.json").write_text('{"type": "module"}')
        shutil.copyfile(str(ASSETS / "playwright.config.ts"), str(folder / "playwright.config.ts"))
        (folder / "policy.json").write_text(json.dumps(POLICY))
        script = "import c from './playwright.config.ts'; process.stdout.write(JSON.stringify(c.use.actionTimeout));"
        for value, want in ((None, 10000), ("45000", 45000), ("0", 10000), ("-5", 10000), ("abc", 10000), ("1.5", 10000), ("", 10000)):
            env = {k: v for k, v in os.environ.items() if k != "DEEP_QA_ACTION_TIMEOUT_MS"}
            env["DEEP_QA_POLICY"] = str(folder / "policy.json")
            if value is not None:
                env["DEEP_QA_ACTION_TIMEOUT_MS"] = value
            done = subprocess.run([node, "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script],
                                  cwd=str(folder), env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout), want, value)

    def test_policy_blocks_websockets_and_service_workers(self):              # Review Focus 1
        fixture = (ASSETS / "deep-qa-fixture.ts").read_text()
        for needle in ("routeWebSocket", "serviceWorkers: 'block'", "abort('blockedbyclient')",
                       "export const REQUIRE_POLICY = true", "content: 'omit'"):
            self.assertIn(needle, fixture)
        self.assertFalse(origins.allowed(POLICY, "wss://evil.example.com/socket"))

    def test_policy_parity_with_node(self):
        node, why = node_can_strip_types()
        if not node:
            self.skipTest(why)
        urls = ["https://shop.example.test/a", "http://shop.example.test/", "about:blank",
                "https://cdn.example.test/x", "wss://shop.example.test/s"]
        out = subprocess.run([node, "--experimental-strip-types", str(PLUGIN / "tests/fixtures/web/policy-parity.mjs")],
                             input=json.dumps({"policy": POLICY, "urls": urls}), capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(out.stdout), [origins.allowed(POLICY, u) for u in urls], out.stderr)

    def test_policy_parity_with_node_on_hostile_urls(self):
        node, why = node_can_strip_types()
        if not node:
            self.skipTest(why)
        urls = ["https://evil.example.com\\@shop.example.test/", "https://SHOP.example.test./x", "https://shop.example.test:0/",
                "https://shop.example.test:443/x", "http://localhost:%d/" % 3000, "https://Kop.example.test/",
                "https://user:pw@shop.example.test/", "javascript:void(0)", "file:///tmp/qa-sample", "data:text/plain,a b",
                "ws://localhost:%d/s" % 3000, "https://[::1]/", "https://shop.example.test:80:81/", "https:shop.example.test"]
        out = subprocess.run([node, "--experimental-strip-types", str(WEB_FIXTURES / "policy-parity.mjs")],
                             input=json.dumps({"policy": POLICY, "urls": urls}), capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(out.stdout), [origins.allowed(POLICY, u) for u in urls], out.stderr)


STUB_PLAYWRIGHT = """const test = {
  extend(fixtures) { return Object.assign(Object.create(test), { fixtures }); },
  info() { return globalThis.__deepQaInfo; },
};
export { test };
export const expect = () => ({});
"""
STUB_AXE = """export class AxeBuilder {
  constructor(options) { this.options = options; }
  withTags(tags) { globalThis.__axeTags = tags; return this; }
  async analyze() { return globalThis.__axe(); }
}
"""


class FixtureBehaviour(unittest.TestCase):
    """The fixture's handlers, run by Node against stub Playwright objects (Review Focus 1)."""

    def setUp(self):
        self.node, why = node_can_strip_types()
        if not self.node:
            self.skipTest(why)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for name in ("deep-qa-fixture.ts", "policy.ts"):
            shutil.copyfile(str(ASSETS / name), str(self.dir / name))
        (self.dir / "package.json").write_text('{"type": "module"}')
        for package, source in (("@playwright/test", STUB_PLAYWRIGHT), ("@axe-core/playwright", STUB_AXE)):
            folder = self.dir / "node_modules" / package
            folder.mkdir(parents=True)
            (folder / "package.json").write_text(json.dumps({"name": package, "type": "module", "main": "index.js"}))
            (folder / "index.js").write_text(source)
        (self.dir / "policy.json").write_text(json.dumps(POLICY))

    def drive(self, policy_file=True, **extra):
        env = {k: v for k, v in os.environ.items() if k != "DEEP_QA_POLICY"}
        if policy_file:
            env["DEEP_QA_POLICY"] = str(self.dir / "policy.json")
        payload = {"requests": [["https://shop.example.test/cart", "GET"], ["https://evil.example.com/x", "GET"],
                                ["https://cdn.example.test/lib.js", "GET"], ["https://cdn.example.test/collect", "POST"]],
                   "sockets": ["wss://shop.example.test/live", "wss://evil.example.com/s"]}
        payload.update(extra)
        done = subprocess.run([self.node, "--experimental-strip-types", "--no-warnings",
                               str(WEB_FIXTURES / "fixture-behaviour.mjs"), str(self.dir)],
                              input=json.dumps(payload), capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_route_handler_continues_scope_requests_and_aborts_the_rest(self):
        out = self.drive()
        self.assertNotIn("error", out)
        calls = {(r["url"], r["method"]): r["calls"] for r in out["requests"]}
        self.assertEqual(calls[("https://shop.example.test/cart", "GET")], ["continue"])
        self.assertEqual(calls[("https://evil.example.com/x", "GET")], ["abort:blockedbyclient"])
        self.assertEqual(calls[("https://cdn.example.test/lib.js", "GET")], ["continue"])
        self.assertEqual(calls[("https://cdn.example.test/collect", "POST")], ["abort:blockedbyclient"])

    def test_websocket_handler_closes_sockets_outside_the_scope(self):
        out = self.drive()
        calls = {s["url"]: s["calls"] for s in out["sockets"]}
        self.assertEqual(calls["wss://shop.example.test/live"], ["connect"])
        self.assertEqual(calls["wss://evil.example.com/s"], ["close:1008:deep-qa policy"])

    def test_every_request_is_routed_and_service_workers_are_blocked(self):
        out = self.drive()
        self.assertEqual(out["patterns"], {"route": ["/.*/"], "websocket": ["/.*/"]})
        self.assertEqual(out["contextOptions"]["serviceWorkers"], "block")
        self.assertEqual(out["contextOptions"]["recordHar"], {"path": "out/network.har", "content": "omit"})
        self.assertIsNone(out["contextOptions"]["viewport"])            # the configured options are kept

    def test_oracles_and_blocked_requests_are_attached(self):
        out = self.drive()
        attached = [a for a in out["attachments"] if a["name"] == "deep-qa-oracles"]
        self.assertEqual(len(attached), 1)
        body = json.loads(attached[0]["body"])
        self.assertEqual(attached[0]["contentType"], "application/json")
        self.assertEqual(body["blocked"], [{"origin": "https://evil.example.com", "method": "GET"},
                                           {"origin": "https://cdn.example.test", "method": "POST"},
                                           {"origin": "wss://evil.example.com", "method": "WEBSOCKET"}])
        self.assertEqual(body["oracles"], [
            {"oracle": "pageerror", "message": "boom"},
            {"oracle": "http-5xx", "method": "POST", "path": "/api/cart", "status": 503},
            {"oracle": "request-failed", "method": "GET", "origin": "https://redirect.example.net", "path": "/y",
             "error": "net::ERR_NAME_NOT_RESOLVED", "navigation": False}])           # gap 43: the oracle says whether the request was a navigation
        self.assertEqual(out["hookedContextPages"], "function")

    def test_api_requests_are_refused_at_run_time(self):                        # Ruling T8-c1
        out = self.drive()
        denied = "deep-qa: API requests (the request fixture, page.request, context.request, route.fetch) are not allowed"
        for outcome in (out["contextRequest"]["get"], out["contextRequest"]["fetch"], out["pageRequest"]["get"],
                        out["popupRequest"], out["requestFixture"]):
            self.assertTrue(outcome["error"].startswith(denied), outcome)
        # what Playwright itself reads from them still works
        self.assertEqual(out["contextRequest"]["tracing"], 1)
        self.assertEqual(out["contextRequest"]["dispose"], {"ok": "disposed"})
        self.assertEqual(out["pageRequest"]["tracing"], 1)

    def test_without_a_policy_nothing_is_enforced_and_request_is_the_base_fixture(self):
        text = (ASSETS / "deep-qa-fixture.ts").read_text()
        self.assertIn("export const REQUIRE_POLICY = true", text)
        (self.dir / "deep-qa-fixture.ts").write_text(text.replace("REQUIRE_POLICY = true", "REQUIRE_POLICY = false"))
        out = self.drive(policy_file=False, requests=[], sockets=[])
        self.assertNotIn("error", out)
        self.assertEqual(out["patterns"], {"route": [], "websocket": []})
        self.assertEqual(out["requestFixture"], {"ok": "base"})
        self.assertEqual(out["contextRequest"]["get"], {"ok": "real-get"})
        self.assertEqual(out["pageRequest"]["get"], {"ok": "real-get"})

    def test_a_missing_policy_fails_the_test(self):
        out = self.drive(policy_file=False)
        self.assertEqual(out["error"], "DEEP_QA_POLICY is not set: run specs through pw_project.py test")

    def test_the_axe_canary_and_the_attachment(self):
        out = self.drive(axe=["ok", "throws", "no-passes", "empty"])
        by_mode = {a["mode"]: a for a in out["axe"]}
        self.assertEqual(by_mode["ok"]["attached"], ["deep-qa-axe"])
        for mode in ("throws", "no-passes", "empty"):
            self.assertTrue(by_mode[mode]["error"].startswith("axe canary failed"), by_mode[mode])
        self.assertEqual(out["axeTags"], ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
        axe = [a for a in out["attachments"] if a["name"] == "deep-qa-axe"]
        self.assertEqual(len(axe), 1)
        self.assertNotIn("SECRET-HTML", axe[0]["body"])
        document = json.loads(axe[0]["body"])
        self.assertEqual(document["url"], "/admin/users")                  # W2: the page's path only, no query: the importer reads the route from it
        violation = document["violations"][0]
        self.assertEqual(violation["nodes"], [{"target": ["#a"], "failureSummary": "Fix it"}])
        self.assertEqual((violation["id"], violation["impact"], violation["helpUrl"]),
                         ("color-contrast", "serious", "https://axe.example.test/c"))
