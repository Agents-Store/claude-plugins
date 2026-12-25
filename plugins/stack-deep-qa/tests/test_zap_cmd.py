"""`zap_cmd.py`: OWASP ZAP through its Automation Framework, behind the guard and the scanner network.

No test here touches a real Docker engine or a real ZAP: a scripted runner answers every command, and the egress proxy's
`start` and `stop` are replaced by recorders."""
from __future__ import annotations

import io
import json
import os
import stat
from unittest import mock

from helpers import *  # noqa: F401,F403
import common
import egress
import provision
import scanrun
import scope_yaml
import tools
import zap_cmd

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "zap"
RUN = "20261209-101500-abcd"
PORT = 49153
BASE = "http://127.0.0.1:%d" % PORT
TOKENS = {"DEEP_QA_ALICE_TOKEN": "tok-alice-example", "DEEP_QA_BOB_TOKEN": "tok-bob-example"}
LOCK = provision.load_lock()
ZAP_REF = provision.image_ref("zap", LOCK)
SCOPE = """version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: local-ip
    kind: host
    match: 127.0.0.1
    env: local
    classes: [observe, mutate, active-scan]
    rate: {rps: 5, burst: 10}
  - id: local-host
    kind: host
    match: localhost
    env: local
    classes: [observe, mutate, active-scan]
    rate: {rps: 5, burst: 10}
  - id: slow
    kind: host
    match: slow.example.test
    env: staging
    classes: [observe, mutate, active-scan]
    rate: {rps: 0.5, burst: 2}
  - id: staging
    kind: host
    match: shop.example.test
    env: staging
    classes: [observe, mutate, active-scan]
    rate: {rps: 5, burst: 10}
roles:
  - name: alice
    token: ${DEEP_QA_ALICE_TOKEN}
  - name: bob
    token: ${DEEP_QA_BOB_TOKEN}
"""
OPENAPI = json.dumps({"openapi": "3.0.0", "info": {"title": "t", "version": "1"},
                      "servers": [{"url": "https://prod.example.test/api"}], "paths": {}})
R5 = common.Pace(5)


def plan(text):
    """The plan as Python values: the plugin's own strict YAML subset parser reads it, so a plan that needs more is refused."""
    return scope_yaml.loads(text)


def jobs(text, kind=None):
    found = plan(text)["jobs"]
    return [j for j in found if kind is None or j["type"] == kind]


class Plan(unittest.TestCase):
    def y(self, **kw):
        args = dict(targets=["http://shop.example.test/"], mode="full", openapi=None, graphql=None, rate=R5, auth=False,
                    proxy=None)
        args.update(kw)
        return zap_cmd.plan_yaml(**args)

    def test_plan_targets_only_the_guarded_url_and_reports_twice(self):
        y = self.y()
        doc = plan(y)
        self.assertIn("type: activeScan", y)
        self.assertIn("template: traditional-json-plus", y)
        self.assertIn("template: sarif-json", y)
        self.assertEqual(y.count("reportFile:"), 2)                    # distinct names: they would overwrite each other
        names = [j["parameters"]["reportFile"] for j in jobs(y, "report")]
        self.assertEqual(len(set(names)), 2)
        self.assertEqual(doc["env"]["contexts"][0]["urls"], ["http://shop.example.test/"])
        self.assertEqual(doc["env"]["contexts"][0]["includePaths"], ["http://shop\\.example\\.test/.*"])
        for job in jobs(y, "report"):
            self.assertEqual(job["parameters"]["reportDir"], "/zap/work")
        # no other URL appears anywhere in the plan
        import re
        urls = {u.replace("\\\\", "\\") for u in re.findall(r"https?://[^\s\"',)]+", y)}      # the plan escapes a backslash
        self.assertEqual(urls, {"http://shop.example.test/", "http://shop\\.example\\.test/.*"})

    def test_the_default_port_is_left_out_of_the_context_and_another_one_stays(self):
        self.assertEqual(plan(self.y(targets=["http://shop.example.test:80/"]))["env"]["contexts"][0]["urls"],
                         ["http://shop.example.test/"])
        self.assertEqual(plan(self.y(targets=["https://shop.example.test:443/app/"]))["env"]["contexts"][0]["urls"],
                         ["https://shop.example.test/app/"])
        ctx = plan(self.y(targets=[BASE + "/"]))["env"]["contexts"][0]
        self.assertEqual(ctx["urls"], [BASE + "/"])

    def test_baseline_has_no_active_scan(self):
        y = self.y(mode="baseline")
        kinds = [j["type"] for j in plan(y)["jobs"]]
        self.assertNotIn("activeScan", kinds)
        self.assertEqual(kinds, ["spider", "passiveScan-wait", "report", "report"])
        self.assertEqual(self.y(mode="full") and [j["type"] for j in plan(self.y(mode="full"))["jobs"]],
                         ["spider", "passiveScan-wait", "activeScan", "report", "report"])
        with self.assertRaises(ValueError):
            self.y(mode="exploit")

    def test_the_ajax_spider_is_opt_in(self):
        self.assertNotIn("spiderAjax", [j["type"] for j in plan(self.y())["jobs"]])
        kinds = [j["type"] for j in plan(self.y(ajax=True))["jobs"]]
        self.assertEqual(kinds[:3], ["spider", "spiderAjax", "passiveScan-wait"])
        ajax = jobs(self.y(ajax=True), "spiderAjax")[0]["parameters"]
        self.assertEqual((ajax["numberOfBrowsers"], ajax["inScopeOnly"], ajax["browserId"]), (1, True, "firefox-headless"))

    def test_rate_comes_from_the_scope(self):
        # 5 rps: two threads, each waits 400 ms (2 x 2.5 requests a second = 5)
        active = jobs(self.y(rate=common.Pace(5)), "activeScan")[0]["parameters"]
        self.assertEqual((active["threadPerHost"], active["delayInMs"]), (2, 400))
        # 1 rps: one thread, 1000 ms
        active = jobs(self.y(rate=common.Pace(1)), "activeScan")[0]["parameters"]
        self.assertEqual((active["threadPerHost"], active["delayInMs"]), (1, 1000))
        # 0.5 rps (30 a minute): one thread, 2000 ms; never faster than the scope
        active = jobs(self.y(rate=common.Pace(1, 30)), "activeScan")[0]["parameters"]
        self.assertEqual((active["threadPerHost"], active["delayInMs"]), (1, 2000))
        for per_minute in (30, 42, 60, 120, 300, 600, 6000):
            rate = common.Pace(max(1, per_minute // 60), per_minute)
            p = jobs(self.y(rate=rate), "activeScan")[0]["parameters"]
            self.assertLessEqual(p["threadPerHost"], 2)
            self.assertLessEqual(p["threadPerHost"] * 60000.0 / p["delayInMs"], per_minute + 1e-9, per_minute)
        spider = jobs(self.y(rate=common.Pace(1)), "spider")[0]["parameters"]
        self.assertEqual(spider["threadCount"], 1)
        self.assertLessEqual(jobs(self.y(), "spider")[0]["parameters"]["threadCount"], 2)

    def test_the_budget_caps_every_job_and_the_plan(self):
        doc = plan(self.y(max_minutes=20))
        caps = {j["type"]: j["parameters"] for j in doc["jobs"] if j["type"] != "report"}
        self.assertGreaterEqual(caps["spider"]["maxDuration"], 1)
        self.assertGreaterEqual(caps["activeScan"]["maxScanDurationInMins"], 1)
        total = caps["spider"]["maxDuration"] + caps["passiveScan-wait"]["maxDuration"] + caps["activeScan"]["maxScanDurationInMins"]
        self.assertLessEqual(total, 20)
        self.assertGreater(doc["env"]["parameters"]["maxDuration"], total * 60)       # a hard stop that never fires first
        self.assertEqual(doc["env"]["parameters"]["maxDuration"], (total + zap_cmd.PLAN_MARGIN_MINUTES) * 60)   # seconds; the jobs' own caps are minutes
        self.assertTrue(doc["env"]["parameters"]["continueOnFailure"])
        self.assertFalse(doc["env"]["parameters"]["failOnError"])
        with self.assertRaises(ValueError):
            self.y(max_minutes=0)

    def test_the_spec_cannot_move_the_target(self):
        y = self.y(openapi="/spec/openapi.json")
        job = jobs(y, "openapi")[0]["parameters"]
        self.assertEqual(job["apiFile"], "/spec/openapi.json")
        self.assertEqual(job["targetUrl"], "http://shop.example.test/")      # whatever the spec's `servers` say
        self.assertEqual(job["context"], "target")
        self.assertNotIn("prod.example.test", y)
        job = jobs(self.y(openapi="http://shop.example.test/openapi.json"), "openapi")[0]["parameters"]
        self.assertEqual((job["apiUrl"], job["targetUrl"]), ("http://shop.example.test/openapi.json", "http://shop.example.test/"))
        for elsewhere in ("http://prod.example.test/openapi.json", "https://shop.example.test/openapi.json",
                          "http://shop.example.test:8080/openapi.json", "http://u:p@shop.example.test/o.json",
                          "http://shop.example.test/o.json?key=abc", "relative.json", "ftp://shop.example.test/o"):
            with self.assertRaises(ValueError, msg=elsewhere):
                self.y(openapi=elsewhere)

    def test_graphql_is_the_targets_own_endpoint(self):
        job = jobs(self.y(graphql="http://shop.example.test/graphql"), "graphql")[0]["parameters"]
        self.assertEqual(job["endpoint"], "http://shop.example.test/graphql")
        self.assertNotIn("schemaUrl", job)
        for elsewhere in ("http://prod.example.test/graphql", "http://shop.example.test/graphql?x=1", "/graphql"):
            with self.assertRaises(ValueError, msg=elsewhere):
                self.y(graphql=elsewhere)

    def test_the_imports_run_before_the_spider(self):
        kinds = [j["type"] for j in plan(self.y(openapi="/spec/o.json", graphql="http://shop.example.test/graphql"))["jobs"]]
        self.assertEqual(kinds[:3], ["openapi", "graphql", "spider"])
        self.assertLess(kinds.index("spider"), kinds.index("passiveScan-wait"))
        self.assertLess(kinds.index("passiveScan-wait"), kinds.index("activeScan"))

    def test_one_origin_per_plan(self):
        with self.assertRaises(ValueError):
            self.y(targets=["http://shop.example.test/", "http://slow.example.test/"])
        with self.assertRaises(ValueError):
            self.y(targets=["http://shop.example.test/", "https://shop.example.test/"])
        with self.assertRaises(ValueError):
            self.y(targets=[])
        # two paths of one origin are two URLs of one context
        doc = plan(self.y(targets=["http://shop.example.test/a/", "http://shop.example.test/b/"]))
        self.assertEqual(doc["env"]["contexts"][0]["urls"], ["http://shop.example.test/a/", "http://shop.example.test/b/"])

    def test_a_target_is_a_plain_http_origin(self):
        for bad in ("shop.example.test", "ftp://shop.example.test/", "http://u:p@shop.example.test/", "http://shop.example.test/?a=1",
                    "http://shop.example.test/#x", "http://", "http://shop.example.test/\n  - type: exitStatus", 'http://shop.example.test/"'):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.y(targets=[bad])

    def test_the_proxy_and_the_authentication_are_in_the_plan_when_asked(self):
        doc = plan(self.y(proxy="http://qa-%s-egress:3128" % RUN, auth=True))
        self.assertEqual(doc["env"]["proxy"], {"hostname": "qa-%s-egress" % RUN, "port": 3128})
        self.assertEqual(doc["env"]["contexts"][0]["authentication"], {"method": "manual"})
        bare = plan(self.y())
        self.assertNotIn("proxy", bare["env"])
        self.assertNotIn("authentication", bare["env"]["contexts"][0])
        for bad in ("qa-x-egress:3128", "http://qa-x-egress", "http://u:p@qa-x-egress:3128", "http://a b:3128"):
            with self.assertRaises(ValueError, msg=bad):
                self.y(proxy=bad)

    def test_no_secret_and_no_payload_is_written_in_the_plan(self):
        y = self.y(auth=True, openapi="/spec/o.json")
        self.assertNotIn("Bearer", y)
        self.assertNotIn("password", y.lower())
        self.assertNotIn("addOns", y)
        self.assertNotIn("exitStatus", y)                     # ZAP's exit code is plan health, never findings



class SpiderStatistic(unittest.TestCase):
    """plan 6 pilot fix D3: a job test on the documented statistic of each URL-finding job, `onFail: warn`, so a scan that found no page says so."""

    def y(self, **kw):
        args = dict(targets=["http://shop.example.test/"], mode="full", openapi=None, graphql=None, rate=R5, auth=False, proxy=None)
        args.update(kw)
        return zap_cmd.plan_yaml(**args)

    def test_the_spider_has_the_documented_statistic_test(self):
        (job,) = jobs(self.y(), "spider")
        self.assertEqual(job["tests"], [{"name": "deep-qa spider added a url", "type": "stats", "statistic": "automation.spider.urls.added",
                                         "operator": ">=", "value": 1, "onFail": "warn"}])

    def test_an_openapi_import_and_the_ajax_spider_have_theirs_and_nothing_else_has(self):
        y = self.y(openapi="/spec/openapi.json", ajax=True)
        self.assertEqual([t["statistic"] for t in jobs(y, "openapi")[0]["tests"]], ["openapi.urls.added"])
        self.assertEqual([t["statistic"] for t in jobs(y, "spiderAjax")[0]["tests"]], ["spiderAjax.urls.added"])
        for kind in ("passiveScan-wait", "activeScan", "report"):
            for job in jobs(y, kind):
                self.assertNotIn("tests", job, kind)
        self.assertNotIn("tests", jobs(self.y(graphql="http://shop.example.test/graphql"), "graphql")[0])

    def test_the_replay_plan_has_no_statistic_test(self):
        text = zap_cmd.replay_plan_yaml("http://shop.example.test/a?x=1", "40012", rate=R5, auth=False, proxy=None, minutes=3)
        self.assertNotIn("tests:", text)


class SpecAuth(unittest.TestCase):
    """plan 6 pilot fix D2 (a): the spec's security schemes against the header a role sends."""

    def spec(self, schemes):
        return json.dumps({"openapi": "3.0.0", "info": {"title": "t", "version": "1"}, "paths": {},
                           "components": {"securitySchemes": schemes}})

    def say(self, text, scheme="Bearer"):
        return zap_cmd.spec_auth_mismatch(text, scheme)

    def test_a_spec_with_only_schemes_that_cannot_carry_the_header_is_named(self):
        for schemes, said in (
                ({"key": {"type": "apiKey", "in": "query", "name": "api_key"}}, "apiKey in query api_key"),
                ({"key": {"type": "apiKey", "in": "cookie", "name": "sid"}}, "apiKey in cookie sid"),
                ({"key": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}, "apiKey in header X-API-Key"),
                ({"b": {"type": "http", "scheme": "basic"}}, "http basic"),
                ({"a": {"type": "apiKey", "in": "query", "name": "k"}, "b": {"type": "http", "scheme": "basic"}}, "apiKey in query k, http basic")):
            self.assertEqual(self.say(self.spec(schemes)), said, schemes)

    def test_a_scheme_that_can_carry_it_says_nothing(self):
        for schemes in ({"b": {"type": "http", "scheme": "bearer"}}, {"b": {"type": "http", "scheme": "Bearer", "bearerFormat": "JWT"}},
                        {"k": {"type": "apiKey", "in": "header", "name": "Authorization"}},
                        {"k": {"type": "apiKey", "in": "header", "name": "authorization"}},
                        {"o": {"type": "oauth2", "flows": {}}}, {"o": {"type": "openIdConnect", "openIdConnectUrl": "https://auth.example.test/.well-known"}},
                        {"a": {"type": "apiKey", "in": "query", "name": "k"}, "b": {"type": "http", "scheme": "bearer"}}):
            self.assertIsNone(self.say(self.spec(schemes)), schemes)

    def test_the_role_scheme_word_decides_for_a_plain_http_scheme(self):
        self.assertIsNone(self.say(self.spec({"b": {"type": "http", "scheme": "basic"}}), "Basic"))        # a word the role does send
        self.assertEqual(self.say(self.spec({"b": {"type": "http", "scheme": "basic"}}), "Token"), "http basic")
        self.assertIsNone(self.say(self.spec({"b": {"type": "http", "scheme": "bearer"}}), "Token"))      # bearer-like words share the header

    def test_what_cannot_be_told_says_nothing(self):
        for text in ("", "not a spec", "[]", "{}", json.dumps({"openapi": "3.0.0"}), self.spec({}), self.spec([]), self.spec({"k": "apiKey"}),
                     self.spec({"k": {"$ref": "#/components/securitySchemes/other"}}), self.spec({"k": {"type": "mutualTLS"}, "q": {"type": "apiKey", "in": "query", "name": "k"}}),
                     self.spec({"k": {"type": "apiKey"}}), self.spec({"k": {"type": "http"}}), self.spec({"k": {"type": 7}})):
            self.assertIsNone(self.say(text), text)

    YAML = """openapi: 3.0.3
info:
  title: Demo
  version: "1"
paths:
  /a:
    get:
      security:
        - key: []
components:
  securitySchemes:
%s
  schemas:
    Thing:
      type: object
"""

    def test_a_yaml_spec_is_read_by_a_line_scan_of_the_security_schemes_block(self):
        cases = (("    key:\n      type: apiKey\n      in: query\n      name: api_key", "apiKey in query api_key"),
                 ("    key:\n      type: apiKey   # a note\n      name: 'X-Key'\n      in: \"header\"", "apiKey in header X-Key"),
                 ("    b:\n      type: http\n      scheme: basic", "http basic"),
                 ("    a:\n      type: apiKey\n      in: cookie\n      name: sid\n    b:\n      type: http\n      scheme: basic", "apiKey in cookie sid, http basic"),
                 ("    b:\n      type: http\n      scheme: bearer", None),
                 ("    k:\n      type: apiKey\n      in: header\n      name: Authorization", None),
                 ("    o:\n      type: oauth2\n      flows: {}", None),
                 ("    k: {type: apiKey, in: query, name: k}", None),                     # flow style: it cannot tell
                 ("    k:\n      $ref: '#/components/securitySchemes/x'", None),
                 ("    k:\n      type: apiKey\n      in: query", None))                      # a name is missing: it cannot tell
        for block, said in cases:
            self.assertEqual(self.say(self.YAML % block), said, block)

    def test_a_yaml_spec_without_the_block_says_nothing(self):
        self.assertIsNone(self.say("openapi: 3.0.3\ninfo:\n  title: a\n  version: '1'\npaths: {}\n"))
        self.assertIsNone(self.say("openapi: 3.0.3\nsecuritySchemes:\n  key:\n    type: apiKey\n    in: query\n    name: k\n"))       # not under components


class ReplayPlan(unittest.TestCase):
    """The plan of a replay: one URL, one rule (the plugin of the candidate), nothing else."""
    URL = "http://shop.example.test/rest/products/search?q=apple&lang=en"

    def y(self, **kw):
        args = dict(url=self.URL, plugin="40018", rate=R5, auth=False, proxy=None, minutes=5)
        args.update(kw)
        return zap_cmd.replay_plan_yaml(**args)

    def test_the_plan_has_one_url_one_request_and_no_crawl_import_or_ajax_job(self):
        y = self.y()
        doc = plan(y)
        self.assertEqual(doc["env"]["contexts"][0]["urls"], ["http://shop.example.test/rest/products/search"])    # the path, never the query (see the docstring)
        kinds = [j["type"] for j in doc["jobs"]]
        self.assertEqual(kinds, ["requestor", "passiveScan-wait", "activeScan", "report", "report"])
        for never in ("spider", "spiderAjax", "openapi", "graphql"):
            self.assertNotIn(never, kinds)
        request = jobs(y, "requestor")[0]["requests"]
        self.assertEqual(request, [{"url": self.URL, "method": "GET"}])                    # the one request that puts the URL into the site tree
        import re
        urls = set(re.findall(r"https?://[^\s\"',)]+", y))
        self.assertEqual({u for u in urls if not u.endswith(".*")}, {self.URL, "http://shop.example.test/rest/products/search"})   # no other URL anywhere
        self.assertEqual(len([u for u in urls if u.endswith(".*")]), 1)                         # the context's one regex ends in .*
        self.assertEqual(doc["env"]["contexts"][0]["includePaths"], ["http://shop\\.example\\.test/rest/products/search.*"])

    def test_the_active_scan_policy_has_every_rule_off_but_the_candidates(self):
        active = jobs(self.y(plugin="90021"), "activeScan")[0]
        policy = active["policyDefinition"]
        self.assertEqual((policy["defaultThreshold"], policy["defaultStrength"]), ("Off", "Medium"))
        self.assertEqual(policy["rules"], [{"id": 90021, "threshold": "Medium", "strength": "Medium"}])
        self.assertEqual(active["parameters"]["context"], "target")

    def test_a_plugin_id_is_digits_and_nothing_else(self):
        for bad in ("", "x", "40018,40012", "40018 ", "-1", "4001800000", None, 40018, "40018\n  - id: 1"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.y(plugin=bad)

    def test_the_url_is_one_plain_http_url_with_its_query_and_nothing_hidden(self):
        for bad in ("ftp://shop.example.test/", "http://u:p@shop.example.test/", "http://shop.example.test/a#frag",
                    "http://shop.example.test/a b", 'http://shop.example.test/a"', "http://shop.example.test/a\\b", "", None, 7):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.y(url=bad)
        shown = plan(self.y(url="http://shop.example.test:80/a?x=1"))
        self.assertEqual(shown["env"]["contexts"][0]["urls"], ["http://shop.example.test/a"])
        self.assertEqual(shown["jobs"][0]["requests"][0]["url"], "http://shop.example.test/a?x=1")

    def test_the_pace_the_proxy_and_the_header_follow_the_scan_plan(self):
        active = jobs(self.y(rate=common.Pace(5)), "activeScan")[0]["parameters"]
        self.assertEqual((active["threadPerHost"], active["delayInMs"]), (2, 400))
        self.assertEqual(plan(self.y(proxy="http://qa-%s-egress:3128" % RUN))["env"]["proxy"],
                         {"hostname": "qa-%s-egress" % RUN, "port": 3128})
        self.assertNotIn("proxy", plan(self.y())["env"])
        self.assertEqual(plan(self.y(auth=True))["env"]["contexts"][0]["authentication"], {"method": "manual"})
        self.assertNotIn("authentication", plan(self.y())["env"]["contexts"][0])
        with self.assertRaises(ValueError):
            self.y(proxy="http://u:p@x:3128")

    def test_the_budget_caps_every_job_and_the_plan(self):
        doc = plan(self.y(minutes=7))
        self.assertEqual(doc["env"]["parameters"]["maxDuration"], (7 + zap_cmd.PLAN_MARGIN_MINUTES) * 60)
        active = jobs(self.y(minutes=7), "activeScan")[0]["parameters"]
        self.assertEqual((active["maxScanDurationInMins"], active["maxRuleDurationInMins"]), (6, 5))
        self.assertEqual(jobs(self.y(minutes=7), "passiveScan-wait")[0]["parameters"]["maxDuration"], 1)
        for bad in (0, -1, 241, True, "5", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.y(minutes=bad)

    def test_a_passive_rule_gets_a_plan_with_no_active_scan_job_and_no_policy(self):          # plan 6, T4: gap 83
        y = self.y(plugin="10096", passive=True)
        doc = plan(y)
        self.assertEqual([j["type"] for j in doc["jobs"]], ["requestor", "passiveScan-wait", "report", "report"])
        self.assertNotIn("activeScan", y)
        self.assertNotIn("policyDefinition", y)
        self.assertEqual(jobs(y, "requestor")[0]["requests"], [{"url": self.URL, "method": "GET"}])         # the request is the same
        self.assertEqual(doc["env"]["contexts"][0]["urls"], ["http://shop.example.test/rest/products/search"])
        self.assertEqual(doc["env"]["parameters"]["maxDuration"], (5 + zap_cmd.PLAN_MARGIN_MINUTES) * 60)
        self.assertEqual([j["type"] for j in plan(self.y())["jobs"]], ["requestor", "passiveScan-wait", "activeScan", "report", "report"])   # the default is unchanged

    def test_the_list_of_passive_rules_is_the_pinned_zap_docs_and_holds_no_active_rule(self):
        for passive in ("2", "3", "10020", "10038", "10096", "90004"):
            self.assertTrue(zap_cmd.is_passive_rule(passive), passive)
        for active in ("0", "6", "7", "40012", "40014", "40018", "40026", "90019", "90020", "90021", "90023", "99999", "", None, "x"):
            self.assertFalse(zap_cmd.is_passive_rule(active), active)
        self.assertEqual(list(zap_cmd.PASSIVE_RULES), sorted(set(zap_cmd.PASSIVE_RULES)))
        self.assertTrue(all(isinstance(n, int) and 0 < n < 10 ** 9 for n in zap_cmd.PASSIVE_RULES))

    def test_it_reports_twice_in_the_two_formats_the_importer_reads(self):
        reports = jobs(self.y(), "report")
        self.assertEqual(sorted(r["parameters"]["template"] for r in reports), ["sarif-json", "traditional-json-plus"])
        self.assertEqual(sorted(r["parameters"]["reportFile"] for r in reports), ["report", "report.sarif"])

    def test_auth_environment_text_is_the_header_and_the_host_only(self):
        text = zap_cmd.auth_env("tok-alice-example", "shop.example.test").decode()
        self.assertEqual(text, "ZAP_AUTH_HEADER_VALUE=Bearer tok-alice-example\nZAP_AUTH_HEADER_SITE=shop.example.test\n")

class Zap(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE, "openapi.json": OPENAPI})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        self.write_env(stopped=False)
        self.seen = []
        self.notes = []
        self.private = {}
        self.egress_calls = []
        self.order = []
        self.engine_rows = []
        self.guard_status = 0
        self.report = None
        for stream in ("sys.stderr", "sys.stdout"):
            quiet = mock.patch(stream, io.StringIO())
            quiet.start()
            self.addCleanup(quiet.stop)

    def write_env(self, stopped):
        doc = {"schema": "deep-qa/env@1", "project": "qa-" + RUN, "compose_files": ["compose.yaml"], "seeds": [],
               "services": {"web": {"3000": PORT}}}
        if stopped:
            doc["stopped_at"] = "2026-12-09T10:00:00Z"
        (self.run_dir / "env.json").write_text(json.dumps(doc))

    def runner(self, argv, **kw):
        argv = list(argv)
        self.seen.append(argv)
        self.kw = kw
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0 if self.image else 1), "", ""
        if argv[:3] == ["docker", "ps", "-a"]:
            return 0, "\n".join(json.dumps(r) for r in self.engine_rows) + "\n", ""
        if argv[:2] == ["docker", "rm"]:
            self.order.append("rm")
            return 0, "", ""
        if any(w.endswith("qa_guard.py") for w in argv[:3]):
            for index, word in enumerate(argv):
                if word == "--env-file":
                    path = Path(argv[index + 1])
                    self.private["env"] = (stat.S_IMODE(path.stat().st_mode), path.read_text(), path)
            folder = next((Path(w.split(":")[0]) for w in argv if w.endswith(":/zap/work:rw")), None)
            self.folder = folder
            if self.explode:
                raise OSError("the runner broke")
            if folder is not None:
                self.plan_text = (folder / "plan.yaml").read_text() if (folder / "plan.yaml").exists() else None
                if self.report is not None and self.guard_status in (0, 1, 2):
                    (folder / "report.json").write_text(self.report)
            return self.guard_status, self.out_text, "err"
        return 0, "", ""

    image = True
    explode = False
    out_text = "out"

    def main(self, *args, env=None, dry=False):
        out = io.StringIO()
        fake_start = lambda root, run_id, allowed, **kw: (self.egress_calls.append(("start", run_id, list(allowed))) or
                                                          egress.Egress(egress.network_in(run_id), "http://%s:3128" % egress.proxy_name(run_id),
                                                                        egress.proxy_name(run_id)))
        fake_stop = lambda root, run_id, runner=None: (self.egress_calls.append(("stop", run_id)), self.order.append("stop")) and 0
        with mock.patch.object(zap_cmd, "RUNNER", self.runner), mock.patch.object(scanrun.egress, "start", fake_start), \
                mock.patch.object(scanrun.egress, "stop", fake_stop), mock.patch.dict(os.environ, {**TOKENS, **(env or {})}), \
                mock.patch.object(scanrun.common, "note", lambda root, run, detail, *, surface: self.notes.append(dict(detail))), \
                mock.patch("sys.stdout", out):
            rc = zap_cmd.main(["--root", str(self.root), *args, *(["--dry-run"] if dry else [])])
        return rc, out.getvalue()

    def zap(self, *extra, target=BASE + "/"):
        return ("zap", "--run", RUN, "--target", target, *extra)

    def dry(self, *extra, target=BASE + "/"):
        rc, out = self.main(*self.zap(*extra, target=target), dry=True)
        self.assertEqual(rc, 0, out)
        return json.loads(out)

    @staticmethod
    def tail(argv):
        return argv[argv.index("--") + 1:]

    def zap_args(self, argv):
        tail = self.tail(argv)
        return tail[tail.index(ZAP_REF) + 1:]

    # ---- the command

    def test_command_is_silent_and_guarded(self):
        argv = self.dry()
        sep = argv.index("--")
        self.assertTrue(argv[2].endswith("qa_guard.py"))
        self.assertEqual(argv[3:6], ["--root", str(self.root), "run"])
        self.assertEqual(argv[argv.index("--class") + 1], "active-scan")
        self.assertEqual(argv[argv.index("--surface") + 1], "security")
        self.assertEqual(argv[argv.index("--target") + 1], BASE + "/")
        args = self.zap_args(argv)
        self.assertEqual(args[0], "zap.sh")
        for flag in ("-silent", "-notel", "-cmd"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("-autorun") + 1], "/zap/work/plan.yaml")
        self.assertEqual(args[args.index("-dir") + 1], "/zap-home/.ZAP")
        self.assertTrue(any(a.startswith("-Xmx") for a in args))
        for never in ("-addonupdate", "-addoninstall", "-addoninstallall", "-daemon", "-host", "-port"):
            self.assertNotIn(never, args)
        # the guard reads ZAP as the active-scan tool it is
        self.assertEqual(tools.tool_of(self.tail(argv)), "zap.sh")
        self.assertEqual(tools.required_class(self.tail(argv)), "active-scan")

    def test_the_container_is_hardened_and_labelled(self):
        tail = " ".join(self.tail(self.dry()))
        for part in ("--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "--cpus 4", "--memory 6g",
                     "--memory-swap 6g", "--label deep-qa.run=" + RUN, "--label deep-qa.tool=zap", "--pull never",
                     "-e DO_NOT_TRACK=1", "-e HOME=/zap-home", ":/zap/work:rw", "/zap-home:rw,noexec,nosuid"):
            self.assertIn(part, tail)
        self.assertNotIn("--privileged", tail)
        self.assertNotIn("--network bridge", tail)
        self.assertNotIn("--network host", tail)

    def test_the_home_folder_may_execute_only_for_the_ajax_spider(self):
        self.assertIn("/zap-home:rw,noexec,nosuid", " ".join(self.tail(self.dry())))
        shown = " ".join(self.tail(self.dry("--ajax")))
        self.assertIn("/zap-home:rw,exec,nosuid", shown)
        self.assertEqual(shown.count("--tmpfs"), 2)                                  # /tmp stays noexec

    def test_local_goes_through_the_forwarder(self):
        tail = self.tail(self.dry())
        self.assertEqual(tail[tail.index("--network") + 1], "container:qa-%s-fwd" % RUN)
        doc = plan(self.run_plan_text())
        self.assertNotIn("proxy", doc["env"])
        self.assertEqual(self.egress_calls, [])
        # a loopback name of the sandbox works too; a port that is not the sandbox's does not
        self.assertEqual(self.main(*self.zap(target="http://localhost:%d/" % PORT), dry=True)[0], 0)
        self.assertEqual(self.main(*self.zap(target="http://127.0.0.1:1/"), dry=True)[0], 4)

    def run_plan_text(self, *extra, target=BASE + "/"):
        rc, _ = self.main(*self.zap(*extra, target=target))
        self.assertEqual(rc, 0)
        return self.plan_text

    def test_staging_goes_through_the_egress_proxy(self):
        judge = mock.Mock()
        judge.decide.return_value = mock.Mock(verdict="allow", target_id="staging")
        with mock.patch.object(zap_cmd, "_judge", lambda root, run, flow=None: judge):
            argv = self.dry(target="http://shop.example.test/")
            tail = self.tail(argv)
            self.assertEqual(tail[tail.index("--network") + 1], "qa-%s_egress_in" % RUN)
            self.assertEqual(self.egress_calls, [])                                   # a dry run starts nothing
            rc, _ = self.main(*self.zap(target="http://shop.example.test/"))
            self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in self.egress_calls], ["start", "stop"])
        self.assertEqual(self.egress_calls[0][2], [egress.Allowed("shop.example.test", 80)])
        doc = plan(self.plan_text)
        self.assertEqual(doc["env"]["proxy"], {"hostname": "qa-%s-egress" % RUN, "port": 3128})
        guard = self.seen[-1]
        self.assertEqual(guard[guard.index("--target") + 1], "http://shop.example.test/")
        self.assertEqual(guard[guard.index("--network") + 1], "qa-%s_egress_in" % RUN)
        self.assertNotIn("container:", " ".join(guard))

    def test_the_proxy_goes_even_when_the_run_fails(self):
        judge = mock.Mock()
        judge.decide.return_value = mock.Mock(verdict="allow", target_id="staging")
        self.guard_status = 125
        with mock.patch.object(zap_cmd, "_judge", lambda root, run, flow=None: judge):
            rc, _ = self.main(*self.zap(target="http://shop.example.test/"))
        self.assertEqual(rc, 125)
        self.assertEqual([c[0] for c in self.egress_calls], ["start", "stop"])

    def test_a_staging_target_the_guard_does_not_allow_is_refused_before_anything_starts(self):
        judge = mock.Mock()
        judge.decide.return_value = mock.Mock(verdict="deny", target_id=None)
        with mock.patch.object(zap_cmd, "_judge", lambda root, run, flow=None: judge):
            rc, _ = self.main(*self.zap(target="http://shop.example.test/"))
        self.assertEqual(rc, 4)
        self.assertEqual(self.egress_calls, [])
        self.assertFalse([a for a in self.seen if "qa_guard.py" in " ".join(a[:3])])
        self.assertFalse((self.run_dir / "dast").exists())

    def test_an_ip_literal_or_an_unknown_host_has_no_route(self):
        judge = mock.Mock()
        judge.decide.return_value = mock.Mock(verdict="allow", target_id="staging")
        with mock.patch.object(zap_cmd, "_judge", lambda root, run, flow=None: judge):
            self.assertEqual(self.main(*self.zap(target="http://192.0.2.10/"), dry=True)[0], 4)
        self.assertEqual(self.egress_calls, [])

    def test_a_loopback_target_that_is_not_the_sandbox_is_never_scanned(self):
        (self.run_dir / "env.json").unlink()
        self.assertEqual(self.main(*self.zap(), dry=True)[0], 4)
        self.write_env(stopped=True)
        self.assertEqual(self.main(*self.zap(), dry=True)[0], 4)
        (self.run_dir / "env.json").write_text("{}")
        self.assertEqual(self.main(*self.zap(), dry=True)[0], 5)
        self.assertEqual([a for a in self.seen if a[:2] == ["docker", "run"]], [])

    # ---- the token

    def test_token_reaches_zap_through_a_private_env_file(self):
        rc, _ = self.main(*self.zap("--role", "alice"))
        self.assertEqual(rc, 0)
        mode, text, path = self.private["env"]
        self.assertEqual(mode, 0o600)
        self.assertEqual(text, "ZAP_AUTH_HEADER_VALUE=Bearer tok-alice-example\nZAP_AUTH_HEADER_SITE=127.0.0.1\n")
        self.assertFalse(path.exists())                                 # removed when the run ends
        self.assertFalse(Path(path).parent.exists())
        self.assertNotIn("tok-alice-example", json.dumps(self.seen))     # on no command line
        self.assertNotIn("tok-alice-example", self.plan_text)
        for found in self.folder.rglob("*"):
            if found.is_file():
                self.assertNotIn("tok-alice-example", found.read_text(errors="replace"), found.name)
        self.assertEqual(plan(self.plan_text)["env"]["contexts"][0]["authentication"], {"method": "manual"})

    def test_the_auth_header_is_bound_to_the_target_host_and_a_missing_role_is_refused(self):
        judge = mock.Mock()
        judge.decide.return_value = mock.Mock(verdict="allow", target_id="staging")
        with mock.patch.object(zap_cmd, "_judge", lambda root, run, flow=None: judge):
            self.assertEqual(self.main(*self.zap("--role", "bob", target="http://shop.example.test/"))[0], 0)
        self.assertIn("ZAP_AUTH_HEADER_SITE=shop.example.test\n", self.private["env"][1])
        self.assertIn("ZAP_AUTH_HEADER_VALUE=Bearer tok-bob-example\n", self.private["env"][1])
        self.private.clear()
        self.assertEqual(self.main(*self.zap("--role", "nobody"))[0], 2)
        self.assertEqual(self.main(*self.zap("--role", "alice"), env={"DEEP_QA_ALICE_TOKEN": ""})[0], 2)
        self.assertEqual(self.private, {})

    def test_the_scheme_word_of_the_login_recipe_is_the_word_zap_sends_and_without_one_it_is_bearer(self):          # plan 6, B5
        self.assertEqual(zap_cmd.auth_env("tok", "h.example.test", "JWT").decode(), "ZAP_AUTH_HEADER_VALUE=JWT tok\nZAP_AUTH_HEADER_SITE=h.example.test\n")
        self.assertEqual(zap_cmd.auth_env("tok", "h.example.test").decode(), "ZAP_AUTH_HEADER_VALUE=Bearer tok\nZAP_AUTH_HEADER_SITE=h.example.test\n")
        common.write_login(self.run_dir, "alice", {"path": "/api/login", "fields": ["email"], "token_field": "token", "scheme": "JWT"})
        self.assertEqual(self.main(*self.zap("--role", "alice"))[0], 0)
        self.assertIn("ZAP_AUTH_HEADER_VALUE=JWT tok-alice-example\n", self.private["env"][1])
        self.private.clear()
        self.assertEqual(self.main(*self.zap("--role", "bob"))[0], 0)                                           # bob has no recipe
        self.assertIn("ZAP_AUTH_HEADER_VALUE=Bearer tok-bob-example\n", self.private["env"][1])

    def test_a_token_a_login_stored_reaches_zap_when_the_environment_has_none(self):
        common.write_role_token(self.run_dir, "DEEP_QA_ALICE_TOKEN", "stored-alice-token-0001")
        self.assertEqual(self.main(*self.zap("--role", "alice"), env={"DEEP_QA_ALICE_TOKEN": ""})[0], 0)
        self.assertIn("ZAP_AUTH_HEADER_VALUE=Bearer stored-alice-token-0001\n", self.private["env"][1])

    def test_without_a_role_no_credential_file_exists(self):
        self.main(*self.zap())
        self.assertNotIn("env", self.private)
        self.assertNotIn("--env-file", " ".join(self.seen[-1]))

    def test_a_dry_run_shows_the_private_file_as_a_stand_in(self):
        argv = self.dry("--role", "alice")
        shown = json.dumps(argv)
        self.assertIn("<private>", shown)
        self.assertNotIn("tok-alice-example", shown)
        self.assertEqual(self.private, {})

    # ---- files, spec and folders

    def test_a_spec_file_is_mounted_read_only_and_the_url_of_the_target_wins(self):
        text = self.run_plan_text("--openapi", "openapi.json")
        job = jobs(text, "openapi")[0]["parameters"]
        self.assertEqual((job["apiFile"], job["targetUrl"]), ("/spec/openapi.json", BASE + "/"))
        self.assertIn(str(self.root / "openapi.json") + ":/spec/openapi.json:ro", self.seen[-1])
        self.assertNotIn("prod.example.test", text)

    def test_a_spec_that_is_not_a_file_is_refused_and_a_spec_url_must_be_the_targets_own(self):
        self.assertEqual(self.main(*self.zap("--openapi", "missing.json"), dry=True)[0], 2)
        self.assertEqual(self.main(*self.zap("--openapi", "http://prod.example.test/openapi.json"), dry=True)[0], 2)
        self.assertEqual(self.main(*self.zap("--openapi", BASE + "/openapi.json"), dry=True)[0], 0)
        self.assertEqual(self.main(*self.zap("--graphql", "http://prod.example.test/graphql"), dry=True)[0], 2)
        self.assertEqual(self.main(*self.zap("--graphql", BASE + "/graphql"), dry=True)[0], 0)

    def test_a_spec_outside_the_project_is_refused_and_nothing_starts(self):         # fix round 1, item 6
        outside = make_project(self, {"openapi.json": OPENAPI})
        (self.root / "link.json").symlink_to(outside / "openapi.json")
        for given in (str(outside / "openapi.json"), "link.json", "../" + outside.name + "/openapi.json"):
            rc, _ = self.main(*self.zap("--openapi", given))
            self.assertEqual(rc, 2, given)
        self.assertEqual([a for a in self.seen if a[:2] == ["docker", "run"] or "qa_guard.py" in " ".join(a[:3])], [])
        self.assertFalse((self.run_dir / "dast").exists())

    def test_the_run_folder_holds_the_plan_the_invocation_and_nothing_secret(self):
        rc, out = self.main(*self.zap("--role", "alice", "--mode", "baseline"))
        self.assertEqual(rc, 0)
        folder = self.run_dir / "dast" / "zap" / "1"
        self.assertEqual(self.folder, folder)
        invocation = json.loads((folder / "invocation.json").read_text())
        self.assertEqual((invocation["tool"], invocation["mode"], invocation["target"], invocation["role"], invocation["route"]),
                         ("zap", "baseline", BASE + "/", "alice", "sandbox"))
        self.assertNotIn("activeScan", (folder / "plan.yaml").read_text())
        self.main(*self.zap())
        self.assertTrue((self.run_dir / "dast" / "zap" / "2" / "plan.yaml").is_file())
        self.assertEqual(json.loads(out.strip().splitlines()[-1])["out"], str(folder))

    def test_a_dry_run_creates_nothing(self):
        self.dry()
        self.assertFalse((self.run_dir / "dast").exists())
        self.assertEqual([a for a in self.seen if a[:3] == ["docker", "image", "inspect"]], [])
        self.assertEqual(self.notes, [])

    def test_a_missing_image_is_a_clear_exit_4(self):
        self.image = False
        rc, _ = self.main(*self.zap())
        self.assertEqual(rc, 4)
        self.assertEqual([a for a in self.seen if "qa_guard.py" in " ".join(a[:3])], [])
        self.assertFalse((self.run_dir / "dast").exists())

    def test_ajax_and_minutes_reach_the_plan(self):
        text = self.run_plan_text("--ajax", "--max-minutes", "15")
        self.assertIn("spiderAjax", [j["type"] for j in plan(text)["jobs"]])
        self.assertEqual(self.main(*self.zap("--max-minutes", "0"), dry=True)[0], 2)
        self.assertEqual(self.main(*self.zap("--max-minutes", "9999"), dry=True)[0], 2)
        self.assertEqual(self.main(*self.zap("--mode", "exploit"), dry=True)[0], 2)

    def test_the_default_budgets_are_the_ones_five_pilots_calibrated(self):
        """Calibrated on five pilots (task 16): `full` 30 -> 60 minutes (full scans were cut at the old cap); `baseline` 10 stays (it finished every time); `MAX_MINUTES` 240 stays."""
        self.assertEqual(zap_cmd.DEFAULT_MINUTES, {"baseline": 10, "full": 60})
        self.assertEqual(zap_cmd.MAX_MINUTES, 240)
        self.assertEqual(zap_cmd.budget("full", False, None)["total"], 60)
        self.assertEqual(zap_cmd.budget("baseline", False, None)["spider"], 2)                 # a baseline spends spider and passive caps of its 10 minutes, no active scan
        self.assertEqual(zap_cmd.budget("baseline", False, None)["active"], 0)
        self.assertEqual(zap_cmd.budget("full", False, None)["plan_seconds"], (60 + zap_cmd.PLAN_MARGIN_MINUTES) * 60)

    def test_a_budget_below_the_floor_of_the_jobs_is_refused_naming_the_floor(self):
        # every job is capped at one minute at least, so a smaller budget would spend more than it says
        floors = {("baseline", False): 2, ("baseline", True): 3, ("full", False): 3, ("full", True): 4}
        for (mode, ajax), floor in floors.items():
            self.assertEqual(zap_cmd.min_minutes(mode, ajax), floor, (mode, ajax))
            self.assertEqual(zap_cmd.budget(mode, ajax, floor)["total"], floor)              # at the floor, the plan spends exactly it
            with self.assertRaises(ValueError) as caught:
                zap_cmd.budget(mode, ajax, floor - 1)
            self.assertIn("at least %d minutes" % floor, str(caught.exception))
            self.assertIn(mode, str(caught.exception))
        for minutes in range(zap_cmd.min_minutes("full", True), 60):                           # never more than asked, from the floor up
            for mode in zap_cmd.MODES:
                for ajax in (False, True):
                    if minutes >= zap_cmd.min_minutes(mode, ajax):
                        self.assertLessEqual(zap_cmd.budget(mode, ajax, minutes)["total"], minutes, (mode, ajax, minutes))

    def test_the_command_refuses_a_budget_below_the_floor_with_exit_2_and_creates_nothing(self):
        for extra, floor in ((("--max-minutes", "1"), 3), (("--max-minutes", "2"), 3), (("--ajax", "--max-minutes", "3"), 4),
                             (("--mode", "baseline", "--max-minutes", "1"), 2)):
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                rc, _out = self.main(*self.zap(*extra))
            self.assertEqual(rc, 2, extra)
            self.assertIn("at least %d minutes" % floor, err.getvalue(), extra)
        self.assertFalse((self.run_dir / "dast").exists())
        self.assertEqual([a for a in self.seen if "qa_guard.py" in " ".join(a[:3])], [])
        self.assertEqual(self.main(*self.zap("--max-minutes", "3"), dry=True)[0], 0)             # the floor itself is allowed

    def test_the_runner_waits_longer_than_the_plan_and_the_guard_a_little_less(self):
        self.main(*self.zap("--max-minutes", "10"))
        guard = self.seen[-1]
        plan_seconds = plan(self.plan_text)["env"]["parameters"]["maxDuration"]
        guard_timeout = int(guard[guard.index("--timeout") + 1])
        self.assertGreater(guard_timeout, plan_seconds)
        self.assertGreater(self.kw["timeout"], guard_timeout)
        self.assertEqual(self.kw["timeout"] - guard_timeout, int(common.GUARD_SLACK))

    # ---- what happens after

    def test_a_zap_timeout_removes_its_container(self):                          # Review Focus 5
        self.guard_status = 124
        self.engine_rows = [{"ID": "0123456789ab", "Names": "quirky_zap", "Labels": "deep-qa.run=%s,deep-qa.tool=zap" % RUN}]
        rc, _ = self.main(*self.zap())
        self.assertEqual(rc, 124)
        listing = [a for a in self.seen if a[:3] == ["docker", "ps", "-a"]]
        self.assertEqual(len(listing), 1)
        self.assertIn("label=deep-qa.run=%s" % RUN, listing[0])
        self.assertIn("label=deep-qa.tool=zap", listing[0])
        removals = [a for a in self.seen if a[:2] == ["docker", "rm"]]
        self.assertEqual(removals, [["docker", "rm", "-f", "0123456789ab"]])      # by id, from the label listing, never unfiltered
        self.assertTrue(all(len(a) == 4 for a in removals))

    def test_staging_and_a_timeout_removes_the_container_before_the_proxy_goes(self):      # fix round 1, item 1
        judge = mock.Mock()
        judge.decide.return_value = mock.Mock(verdict="allow", target_id="staging")
        self.guard_status = 124
        self.engine_rows = [{"ID": "0123456789ab", "Names": "x", "Labels": "deep-qa.run=%s,deep-qa.tool=zap" % RUN}]
        with mock.patch.object(zap_cmd, "_judge", lambda root, run, flow=None: judge):
            rc, _ = self.main(*self.zap(target="http://shop.example.test/"))
        self.assertEqual(rc, 124)
        self.assertEqual(self.order, ["rm", "stop"])                  # a network a container still uses cannot be removed

    def test_a_runner_that_raises_still_removes_the_container_and_then_the_proxy(self):
        judge = mock.Mock()
        judge.decide.return_value = mock.Mock(verdict="allow", target_id="staging")
        self.explode = True
        self.engine_rows = [{"ID": "0123456789ab", "Names": "x", "Labels": "deep-qa.run=%s,deep-qa.tool=zap" % RUN}]
        with mock.patch.object(zap_cmd, "_judge", lambda root, run, flow=None: judge):
            rc, _ = self.main(*self.zap(target="http://shop.example.test/"))
        self.assertEqual(rc, 5)                                       # an OSError of the runner is a state error
        self.assertEqual(self.order, ["rm", "stop"])

    def hold_scanner(self, tool="nuclei"):
        """Another heavy scanner of this run, in this process: a second open file description of the same lock file is refused like another process.
        Returns the function that lets go (once)."""
        fd = scanrun._hold_scanner(self.root, RUN, tool)
        state = [fd]

        def let_go():
            if state:
                scanrun.locking.release(state.pop())
        self.addCleanup(let_go)
        return let_go

    def test_a_second_heavy_scanner_on_the_sandbox_route_is_refused_with_the_holder_named(self):          # plan 6, T8 (62)
        with mock.patch.object(scanrun, "_clock_hhmm", lambda: "17:05"):
            let_go = self.hold_scanner("nuclei")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, _ = self.main(*self.zap())                                                # the sandbox route: a loopback port of the run
        self.assertEqual(rc, 4)
        self.assertIn("another scanner (nuclei, started 17:05) holds this run; wait or stop it", err.getvalue())
        self.assertEqual([a for a in self.seen if a[:3] != ["docker", "image", "inspect"]], [])      # nothing was started and nothing removed
        self.assertEqual(self.notes, [])                                                  # a refused start is not an attempt of ZAP
        self.assertEqual(self.main(*self.zap(), dry=True)[0], 0)                          # a dry run takes no lock and starts nothing
        let_go()
        self.assertEqual(self.main(*self.zap())[0], 0)                                    # the holder let go: the run goes ahead

    def test_the_lock_is_released_when_the_wrapper_ends_even_after_a_failure(self):                      # plan 6, T8 (62)
        for how in ("a guard refusal", "a runner that raises", "a timeout"):
            self.explode = how == "a runner that raises"
            self.guard_status = {"a guard refusal": 125, "a timeout": 124}.get(how, 0)
            rc, _ = self.main(*self.zap())
            self.assertNotEqual(rc, 0, how)
            fd = scanrun._hold_scanner(self.root, RUN, "nuclei")                         # free again: a second scanner can take it
            scanrun.locking.release(fd)
        self.explode = False
        self.guard_status = 0
        self.assertEqual(self.main(*self.zap())[0], 0)

    # ---- a scan that was cut short by its cap is not a clean one (plan 6, T4: 63, 86)

    def last_summary(self, out):
        return json.loads(out.strip().splitlines()[-1])

    def test_zap_active_phase_that_hit_its_cap_is_marked_cut(self):
        self.report = json.dumps({"site": []})
        self.out_text = (FIXTURES / "log-active-cap.txt").read_text()
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, out = self.main(*self.zap("--max-minutes", "30"))
        self.assertEqual(rc, 0)                                                   # the scan ran: the exit code stays 0
        summary = self.last_summary(out)
        self.assertEqual((summary["status"], summary["complete"], summary["cut_by"]), ("ran", False, "max-minutes"))
        self.assertEqual(summary["cut"], [{"phase": "active", "used_minutes": 21.0, "cap_minutes": 21}])
        self.assertIn("active scan used 21.0 of its 21 minutes", err.getvalue())
        self.assertIn("not complete", err.getvalue())
        self.assertEqual(set(self.notes[-1]), {"scanner", "status", "exit", "results", "seconds"})       # the ledger note keeps its fields
        state = json.loads((self.run_dir / "dast/zap/1/scan-status.json").read_text())
        self.assertEqual((state["complete"], state["cut_by"]), (False, "max-minutes"))

    def test_zap_run_that_finished_early_is_complete(self):
        self.report = json.dumps({"site": []})                                                 # a run with a report: the log alone decides
        self.out_text = (FIXTURES / "log-finished-early.txt").read_text()
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, out = self.main(*self.zap("--max-minutes", "30"))
        summary = self.last_summary(out)
        self.assertEqual((rc, summary["complete"], summary["cut_by"], summary["cut"]), (0, True, None, []))
        self.assertNotIn("not complete", err.getvalue())

    # ---- a role whose credential the spec cannot take (plan 6 pilot fix D2 a)

    def warn_text(self, spec, *extra, dry=False):
        (self.root / "api-spec.json").write_text(spec)
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, out = self.main(*self.zap("--openapi", "api-spec.json", *extra), dry=dry)
        self.assertEqual(rc, 0, out)
        return err.getvalue()

    KEYED = json.dumps({"openapi": "3.0.0", "info": {"title": "t", "version": "1"}, "paths": {},
                        "components": {"securitySchemes": {"key": {"type": "apiKey", "in": "query", "name": "api_key"}}}})
    BEARER = json.dumps({"openapi": "3.0.0", "info": {"title": "t", "version": "1"}, "paths": {},
                         "components": {"securitySchemes": {"b": {"type": "http", "scheme": "bearer"}}}})

    def test_a_role_scan_warns_before_the_scan_when_the_spec_has_no_scheme_for_the_header(self):
        text = self.warn_text(self.KEYED, "--role", "alice")
        self.assertIn("zap: role alice sends an Authorization Bearer header, but the spec declares apiKey in query api_key: "
                      "the scan may stop at the authentication layer", text)
        self.assertEqual(text.count("may stop at the authentication layer"), 1)

    def test_the_warning_comes_in_a_dry_run_too_and_names_no_token(self):
        text = self.warn_text(self.KEYED, "--role", "alice", dry=True)
        self.assertIn("may stop at the authentication layer", text)
        self.assertNotIn("tok-alice-example", text)

    def test_no_warning_without_a_role_or_with_a_scheme_that_fits_or_a_spec_url(self):
        self.assertNotIn("authentication layer", self.warn_text(self.KEYED))
        self.assertNotIn("authentication layer", self.warn_text(self.BEARER, "--role", "alice"))
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.main(*self.zap("--openapi", BASE + "/openapi.json", "--role", "alice"))
        self.assertNotIn("authentication layer", err.getvalue())

    def test_the_scheme_word_of_the_roles_login_recipe_is_the_one_named(self):
        common.write_login(self.run_dir, "alice", {"path": "/login", "fields": ["email"], "token_field": "token", "scheme": "Token", "service": "web",
                                                   "port": 3000, "target": None, "flow": None})
        self.assertIn("sends an Authorization Token header", self.warn_text(self.KEYED, "--role", "alice"))

    # ---- a scan that found no page is not a clean one (plan 6 pilot fix D3)

    NO_PAGES = "zap: the spider found no page and no import added a URL: only the start URL was scanned; a run with no finding is not a pass"

    def warnings_of(self, log, *extra):
        self.report = json.dumps({"site": []})
        self.out_text = (FIXTURES / log).read_text()
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, out = self.main(*self.zap(*extra))
        self.assertEqual(rc, 0)
        return err.getvalue()

    def test_a_scan_whose_spider_added_no_url_says_so(self):
        text = self.warnings_of("log-no-pages.txt")
        self.assertIn(self.NO_PAGES, text)
        self.assertEqual(text.count("only the start URL was scanned"), 1)

    def test_a_scan_with_an_import_that_added_nothing_either_says_so(self):
        self.assertIn(self.NO_PAGES, self.warnings_of("log-no-pages-openapi.txt", "--openapi", "openapi.json"))

    def test_a_scan_whose_spider_found_pages_does_not(self):
        self.assertNotIn("only the start URL", self.warnings_of("log-pages-found.txt"))

    def test_an_import_that_added_a_url_is_a_page_found(self):
        self.assertNotIn("only the start URL", self.warnings_of("log-spider-empty-import-found.txt", "--openapi", "openapi.json"))

    def test_a_graphql_import_has_no_statistic_so_the_spider_alone_does_not_decide(self):
        self.assertNotIn("only the start URL", self.warnings_of("log-no-pages.txt", "--graphql", BASE + "/graphql"))

    def test_statistics_that_were_not_initialised_say_nothing(self):                 # a stat of 0 then is not a count
        self.assertNotIn("only the start URL", self.warnings_of("log-no-pages-stats-off.txt"))

    def test_a_run_whose_log_has_no_statistic_line_says_nothing(self):
        self.assertNotIn("only the start URL", self.warnings_of("log-finished-early.txt"))

    def test_a_phase_whose_log_says_it_was_stopped_is_cut_whatever_its_time(self):
        self.out_text = (FIXTURES / "log-active-stopped.txt").read_text()               # 20 of 21 minutes is under 95 percent: the log says stopped
        summary = self.last_summary(self.main(*self.zap("--max-minutes", "30"))[1])
        self.assertEqual((summary["complete"], summary["cut_by"]), (False, "max-minutes"))
        self.assertEqual([c["phase"] for c in summary["cut"]], ["active"])

    def test_the_summary_says_how_many_active_minutes_zap_was_given_and_whether_it_stopped_on_time(self):      # gap 86
        self.out_text = (FIXTURES / "log-active-cap.txt").read_text()
        active = self.last_summary(self.main(*self.zap("--max-minutes", "30"))[1])["active_scan"]
        self.assertEqual((active["given_minutes"], active["used_minutes"], active["stopped_on_time"]), (21, 21.0, True))
        self.out_text = (FIXTURES / "log-active-cap.txt").read_text().replace("00:21:02.4", "00:27:30.0")
        summary = self.last_summary(self.main(*self.zap("--max-minutes", "30"))[1])
        self.assertEqual((summary["active_scan"]["stopped_on_time"], summary["complete"]), (False, False))     # it ran past its cap
        self.out_text = "nothing the plan printed"
        summary = self.last_summary(self.main(*self.zap("--max-minutes", "30"))[1])
        self.assertEqual((summary["active_scan"]["given_minutes"], summary["active_scan"]["used_minutes"],
                          summary["active_scan"]["stopped_on_time"]), (21, None, None))                         # unknown is said as unknown
        baseline = self.last_summary(self.main(*self.zap("--mode", "baseline"))[1])
        self.assertNotIn("active_scan", baseline)                                                               # no active scan was asked for

    def test_a_log_with_no_job_times_cannot_prove_a_cut_and_says_so(self):
        self.report = json.dumps({"site": []})                                                 # a run with a report: the log alone decides
        self.out_text = "out"
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            summary = self.last_summary(self.main(*self.zap())[1])
        self.assertEqual((summary["complete"], summary["cut_by"], summary["cut"]), (None, None, []))       # not proven either way: never True
        self.assertEqual(summary["phases_timed"], 0)
        self.assertIn("no job time", summary["unverified"])
        self.assertIn("not verified", err.getvalue())                                                      # and a line on standard error says so
        state = json.loads((self.run_dir / "dast/zap/1/scan-status.json").read_text())
        self.assertEqual((state["complete"], state["unverified"]), (None, summary["unverified"]))

    def test_complete_is_true_only_when_the_active_phase_was_timed_and_the_scan_ended_normally(self):
        self.report = json.dumps({"site": []})                                                 # a run with a report: the log alone decides
        self.out_text = (FIXTURES / "log-finished-early.txt").read_text()
        self.assertEqual(self.last_summary(self.main(*self.zap())[1])["complete"], True)
        self.out_text = "\n".join(l for l in (FIXTURES / "log-finished-early.txt").read_text().splitlines() if "activeScan" not in l)     # the spider and the wait are timed, the active scan is not
        summary = self.last_summary(self.main(*self.zap())[1])
        self.assertEqual((summary["complete"], summary["phases_timed"]), (None, 2))
        self.assertIn("activeScan", summary["unverified"])
        baseline = self.last_summary(self.main(*self.zap("--mode", "baseline"))[1])                         # a baseline has no active phase: a timed phase is enough
        self.assertEqual(baseline["complete"], True)
        self.out_text = "nothing the plan printed"
        self.assertEqual(self.last_summary(self.main(*self.zap("--mode", "baseline"))[1])["complete"], None)

    def test_a_guard_exit_is_not_a_complete_scan_whatever_the_log_says(self):
        self.out_text = (FIXTURES / "log-finished-early.txt").read_text()                                   # a log that would read as complete
        for code in (125, 126, 127):
            self.guard_status = code
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                rc, out = self.main(*self.zap())
            summary = self.last_summary(out)
            self.assertEqual((rc, summary["complete"], summary["cut_by"]), (code, False, None), code)
            self.assertIn("exit %d" % code, summary["unverified"])
            state = json.loads((self.run_dir / "dast/zap/1/scan-status.json").read_text()) if (self.run_dir / "dast/zap/1/scan-status.json").exists() else None
            self.assertTrue(state is None or state["complete"] is False, code)
            self.assertIn("not complete", err.getvalue())

    def test_a_plan_error_exit_is_not_a_complete_scan(self):
        self.out_text = (FIXTURES / "log-finished-early.txt").read_text()
        self.report = json.dumps({"site": [], "afPlanErrors": ["Job openapi failed: no spec"], "afPlanWarns": []})
        self.guard_status = 1
        summary = self.last_summary(self.main(*self.zap())[1])
        self.assertEqual((summary["status"], summary["complete"]), ("ran", False))
        self.assertIn("exit 1", summary["unverified"])
        self.guard_status = 2                                                                               # warnings only: the plan ran to its end
        self.assertEqual(self.last_summary(self.main(*self.zap())[1])["complete"], True)
        self.guard_status = 137                                                                             # not a code ZAP uses for a finished plan
        summary = self.last_summary(self.main(*self.zap())[1])
        self.assertEqual((summary["status"], summary["complete"]), ("failed", False))

    def test_a_finished_plan_with_no_report_is_not_a_complete_scan(self):                                    # T4 minor: scan-status.json said complete for a run that failed
        self.out_text = (FIXTURES / "log-finished-early.txt").read_text()                                   # a log that would read as complete
        self.report = None
        for code in (0, 2):
            self.guard_status = code
            summary = self.last_summary(self.main(*self.zap())[1])
            self.assertEqual((summary["status"], summary["complete"]), ("failed", False), code)
            self.assertIn("no report file", summary["unverified"])
            state = json.loads((self.run_dir / ("dast/zap/%d/scan-status.json" % (1 if code == 0 else 2))).read_text())
            self.assertEqual((state["complete"], summary["complete"]), (False, False))                      # the file and the printed JSON agree
        self.report = json.dumps({"site": []})
        self.guard_status = 0
        self.assertEqual(self.last_summary(self.main(*self.zap())[1])["complete"], True)                    # with the report it is complete again

    def test_a_guard_timeout_is_not_a_complete_scan(self):
        self.guard_status = 124
        summary = self.last_summary(self.main(*self.zap())[1])
        self.assertEqual((summary["status"], summary["complete"], summary["cut_by"]), ("timeout", False, "timeout"))

    def test_the_wrapper_reads_the_job_times_of_the_log(self):
        times = zap_cmd.job_seconds((FIXTURES / "log-active-cap.txt").read_text())
        self.assertEqual(times["spider"], 41.3)
        self.assertEqual(times["activeScan"], 1262.4)
        self.assertEqual(zap_cmd.job_seconds("Job spider finished, time taken: 1:02:03"), {"spider": 3723.0})
        self.assertEqual(zap_cmd.job_seconds("Job spider finished, time taken: soon"), {})

    # ---- a refused second scanner leaves no numbered folder behind (plan 6, T4, carried from T8)

    def test_a_refused_second_scanner_leaves_no_new_numbered_folder(self):
        self.assertEqual(self.main(*self.zap())[0], 0)
        self.assertEqual(sorted(p.name for p in (self.run_dir / "dast/zap").iterdir()), ["1"])
        fd = scanrun._hold_scanner(self.root, RUN, "nuclei")
        try:
            self.assertEqual(self.main(*self.zap())[0], 4)
        finally:
            scanrun.locking.release(fd)
        self.assertEqual(sorted(p.name for p in (self.run_dir / "dast/zap").iterdir()), ["1"])      # no empty 2/ and no half-written one
        self.assertEqual(self.main(*self.zap())[0], 0)
        self.assertEqual(sorted(p.name for p in (self.run_dir / "dast/zap").iterdir()), ["1", "2"])

    def test_a_normal_staging_run_removes_no_container_but_stops_the_proxy(self):
        judge = mock.Mock()
        judge.decide.return_value = mock.Mock(verdict="allow", target_id="staging")
        with mock.patch.object(zap_cmd, "_judge", lambda root, run, flow=None: judge):
            self.main(*self.zap(target="http://shop.example.test/"))
        self.assertEqual(self.order, ["stop"])

    def test_another_runs_container_is_never_removed(self):
        self.guard_status = 124
        self.engine_rows = [{"ID": "aaaaaaaaaaaa", "Names": "x", "Labels": "deep-qa.run=20261209-101501-beef,deep-qa.tool=zap"}]
        self.main(*self.zap())
        self.assertEqual([a for a in self.seen if a[:2] == ["docker", "rm"]], [])

    def test_a_normal_run_does_not_touch_other_containers(self):
        self.main(*self.zap())
        self.assertEqual([a for a in self.seen if a[:2] == ["docker", "rm"] or a[:3] == ["docker", "ps", "-a"]], [])

    def test_the_ledger_note_of_a_run(self):
        self.report = json.dumps({"@programName": "ZAP", "site": [{"@name": BASE, "alerts": [
            {"pluginid": "10038", "alert": "CSP", "riskcode": "2", "instances": [{"uri": BASE + "/", "method": "GET"}] * 3}]}]})
        self.guard_status = 2                       # ZAP: no errors, warnings
        rc, out = self.main(*self.zap())
        self.assertEqual(rc, 0)
        note = self.notes[-1]
        self.assertEqual(set(note), {"scanner", "status", "exit", "results", "seconds"})
        self.assertEqual((note["scanner"], note["status"], note["exit"], note["results"]), ("zap", "ran", 2, 3))
        self.assertIsInstance(note["seconds"], float)
        summary = json.loads(out.strip().splitlines()[-1])
        self.assertEqual((summary["tool"], summary["status"], summary["exit"]), ("zap", "ran", 2))

    def set_local_rate(self, rps):
        text = SCOPE.replace("match: 127.0.0.1\n    env: local\n    classes: [observe, mutate, active-scan]\n    rate: {rps: 5, burst: 10}",
                             "match: 127.0.0.1\n    env: local\n    classes: [observe, mutate, active-scan]\n    rate: {rps: %s, burst: 10}" % rps)
        self.assertNotEqual(text, SCOPE)
        (self.root / ".deep-qa/scope.yml").write_text(text)

    def test_a_scope_rate_under_one_request_a_second_is_refused_before_anything_starts(self):      # ruling E1
        self.set_local_rate("0.5")
        rc, _ = self.main(*self.zap())
        self.assertEqual(rc, 4)
        self.assertEqual([a for a in self.seen if a[:2] == ["docker", "run"] or "qa_guard.py" in " ".join(a[:3])], [])
        self.assertFalse((self.run_dir / "dast").exists())                          # no plan, no folder
        self.assertEqual(self.egress_calls, [])
        note = self.notes[-1]
        self.assertEqual((note["scanner"], note["status"]), ("zap", "refused"))
        self.assertIn("whole requests per second", note["skipped"])
        self.assertIn("Nuclei", note["skipped"])
        self.assertIn("raise the rate", note["skipped"])
        self.assertEqual(self.main(*self.zap(), dry=True)[0], 4)                    # a dry run says the same and writes no note
        self.assertEqual(len(self.notes), 1)

    def test_the_refusal_names_why_and_what_to_do_on_stderr(self):
        self.set_local_rate("0.5")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.main(*self.zap())
        text = err.getvalue()
        self.assertIn("whole requests per second", text)
        self.assertIn("spider", text)
        self.assertIn("raise the rate", text)

    def test_a_scope_rate_of_exactly_one_request_a_second_runs(self):
        self.set_local_rate("1")
        rc, _ = self.main(*self.zap())
        self.assertEqual(rc, 0)
        active = jobs(self.plan_text, "activeScan")[0]["parameters"]
        self.assertEqual((active["threadPerHost"], active["delayInMs"]), (1, 1000))
        self.assertTrue(any("reqsPerSec=1" in w for w in self.zap_args(self.seen[-1])))
        self.set_local_rate("1.5")
        self.assertEqual(self.main(*self.zap())[0], 0)

    def test_the_default_rate_of_a_target_without_one_is_not_refused(self):
        # the guard's default is 2 requests a second
        text = SCOPE.replace("    rate: {rps: 5, burst: 10}\n  - id: local-host", "  - id: local-host", 1)
        self.assertNotEqual(text, SCOPE)
        (self.root / ".deep-qa/scope.yml").write_text(text)
        self.assertEqual(self.main(*self.zap(), dry=True)[0], 0)

    def test_the_plans_own_errors_are_shown_with_the_result(self):
        self.report = json.dumps({"site": [], "afPlanErrors": ["Job openapi failed: no spec"], "afPlanWarns": []})
        self.guard_status = 1
        rc, out = self.main(*self.zap())
        self.assertEqual(rc, 0)
        summary = json.loads(out.strip().splitlines()[-1])
        self.assertEqual((summary["status"], summary["exit"]), ("ran", 1))
        self.assertEqual(summary["plan_notes"], ["error: Job openapi failed: no spec"])
        self.assertNotIn("plan_notes", self.notes[-1])                       # the ledger note keeps its five fields

    def test_a_run_with_no_report_or_a_crash_is_failed_and_says_why(self):
        self.report = None
        rc, out = self.main(*self.zap())
        self.assertEqual(rc, 0)
        self.assertEqual((self.notes[-1]["status"], self.notes[-1]["results"]), ("failed", 0))
        self.assertIn("no report", self.notes[-1]["error"])
        self.report = json.dumps({"site": []})
        self.guard_status = 137                     # not a code ZAP uses for a finished plan
        self.main(*self.zap())
        self.assertEqual(self.notes[-1]["status"], "failed")
        self.assertEqual(self.notes[-1]["exit"], 137)

    def test_a_secret_value_in_a_report_is_scrubbed_in_place(self):
        self.report = json.dumps({"site": [{"alerts": [{"pluginid": "1", "instances": [
            {"responsebody": "Invalid token: tok-alice-example"}]}]}]})
        rc, _ = self.main(*self.zap("--role", "alice"))
        self.assertEqual(rc, 0)
        text = (self.run_dir / "dast/zap/1/report.json").read_text()
        self.assertNotIn("tok-alice-example", text)
        self.assertIn("***", text)

    def test_every_attempt_leaves_a_ledger_note_and_its_own_status(self):          # fix round 1, item 2
        want = {124: ("failed", "timeout", "timed out"), 125: ("refused", "refused", "refused"),
                126: ("failed", "failed", "could not be executed"), 127: ("failed", "failed", "not found")}
        for code, (note_status, shown_status, words) in want.items():
            self.notes.clear()
            self.guard_status = code
            rc, out = self.main(*self.zap())
            self.assertEqual(rc, code)
            note = self.notes[-1]
            self.assertEqual((note["scanner"], note["status"], note["exit"], note["results"]), ("zap", note_status, code, 0), code)
            self.assertIsInstance(note["seconds"], float)
            self.assertIn(words, note["error"], code)
            self.assertEqual(set(note) - {"error"}, {"scanner", "status", "exit", "results", "seconds"})
            summary = json.loads(out.strip().splitlines()[-1])
            self.assertEqual((summary["status"], summary["exit"]), (shown_status, code), code)

    def test_zap_is_a_scan_network_tool_and_only_at_the_active_scan_class(self):
        self.assertIn("zap", provision.SCAN_NET_TOOLS)
        self.assertEqual(LOCK["tools"]["zap"]["class"], "active-scan")
        for argv in (self.dry(), self.dry("--mode", "baseline")):
            self.assertEqual(argv[argv.index("--class") + 1], "active-scan")      # a passive plan still crawls

    def test_every_run_goes_through_the_guard(self):
        for extra in ((), ("--mode", "baseline"), ("--ajax",), ("--openapi", "openapi.json"), ("--role", "alice")):
            argv = self.dry(*extra)
            self.assertTrue(argv[2].endswith("qa_guard.py"), extra)
            self.assertEqual(argv[3:6], ["--root", str(self.root), "run"], extra)
            self.assertEqual(argv[argv.index("--target") + 1], BASE + "/")

    def test_the_rate_of_the_target_reaches_the_plan(self):
        text = self.run_plan_text()
        active = jobs(text, "activeScan")[0]["parameters"]
        self.assertEqual((active["threadPerHost"], active["delayInMs"]), (2, 400))     # 5 rps in the scope
        self.assertTrue(any("ratelimit" in w for w in self.zap_args(self.seen[-1])), "a global per-host cap backs the pace")


if __name__ == "__main__":
    unittest.main()
