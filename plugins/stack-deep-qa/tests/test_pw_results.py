from __future__ import annotations

import base64
import json
import os

from helpers import *  # noqa: F401,F403
import pw_results

setUpModule, tearDownModule = module_scrub_scope()                 # the writers scrub for a named project

FIX = PLUGIN / "tests/fixtures/playwright"
RUN = "20261204-101500-abcd"


def body(obj):
    return base64.b64encode(json.dumps(obj).encode()).decode()


class LiveReports(unittest.TestCase):
    """The importer on the JSON reporter's own output (Playwright 1.65.2 on the live demo app), rewritten for commit."""

    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "web/project/results").mkdir(parents=True)

    def candidates(self, name, flow="broken"):
        path = self.run_dir / "web/project/results" / name
        path.write_text((FIX / "live" / name).read_text())
        return pw_results.candidates([path], run_dir=self.run_dir, flow=flow)

    def test_a_failed_expect_gives_one_assertion_candidate_from_the_real_shape(self):
        document = json.loads((FIX / "live/report-fail.json").read_text())
        self.assertEqual(sorted(document), ["config", "errors", "stats", "suites"])
        failed = document["suites"][0]["specs"][0]["tests"][0]["results"][0]
        self.assertIn("\x1b[", failed["error"]["message"])                    # the real message carries colour codes
        self.assertTrue(any(a["name"] == "screenshot" for a in failed["attachments"]))
        out = self.candidates("report-fail.json")
        self.assertEqual((out["skipped"], out["other"], out["heal"], out["attempts"]), (0, [], [], 1))
        (candidate,) = out["candidates"]
        self.assertEqual((candidate["oracle"], candidate["severity"], candidate["expected"], candidate["flow"]),
                         ("assertion", "high", "visible", "broken"))
        self.assertNotIn("\x1b", json.dumps(candidate))                         # colour codes never reach a finding
        self.assertEqual(candidate["signature"], "Error: expect(locator).toBeVisible() failed | Expected: visible")
        self.assertRegex(candidate["id"], r"^WEB-[0-9a-f]{8}$")

    def test_a_passing_report_gives_nothing(self):
        out = self.candidates("report-pass.json", "shop")
        self.assertEqual((out["candidates"], out["blocked"], out["other"], out["skipped"]), ([], [], [], 0))
        document = json.loads((FIX / "live/report-pass.json").read_text())
        self.assertEqual((document["stats"]["expected"], document["stats"]["unexpected"]), (1, 0))


class Results(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "web/project/test-results").mkdir(parents=True)
        (self.run_dir / "web/project/test-results/trace.zip").write_bytes(b"PK")
        (self.run_dir / "web/project/test-results/shot.png").write_bytes(b"png")

    def report(self, name, text=None):
        path = self.run_dir / "web/project/results" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text if text is not None else (FIX / "report-fail.json").read_text())
        return path

    def fail_doc(self):
        return json.loads((FIX / "report-fail.json").read_text())

    def test_oracles_become_candidates_with_reproductions(self):
        out = pw_results.candidates([self.report("a.json"), self.report("b.json"), self.report("c.json",
                                     (FIX / "report-pass.json").read_text())], run_dir=self.run_dir, flow="checkout")
        oracles = sorted(c["oracle"] for c in out["candidates"])
        self.assertEqual(oracles, ["assertion", "axe", "http-5xx", "pageerror"])
        self.assertTrue(all(c["reproductions"] == {"passed": 2, "attempts": 3} for c in out["candidates"]))
        self.assertEqual(out["heal"][0]["file"], "specs/checkout.spec.ts")
        self.assertEqual(out["blocked"], [{"origin": "https://tracker.example.com", "method": "POST"}])

    def test_every_web_candidate_has_a_web_id_from_its_identity(self):          # security review M6
        import re
        a = pw_results.candidates([self.report("a.json"), self.report("b.json")], run_dir=self.run_dir, flow="checkout")
        b = pw_results.candidates([self.report("c.json")], run_dir=self.run_dir, flow="checkout")
        other = pw_results.candidates([self.report("d.json")], run_dir=self.run_dir, flow="cart")
        ids = [c["id"] for c in a["candidates"]]
        self.assertTrue(ids and all(re.fullmatch(r"WEB-[0-9a-f]{8}", i) for i in ids), ids)
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual(ids, [c["id"] for c in b["candidates"]])                # the same bug keeps its id between runs
        self.assertTrue(set(ids).isdisjoint(c["id"] for c in other["candidates"]))   # another flow, another id

    def test_candidates_carry_the_finding_fields_and_the_severity_map(self):
        out = pw_results.candidates([self.report("a.json")], run_dir=self.run_dir, flow="checkout")
        by = {c["oracle"]: c for c in out["candidates"]}
        self.assertEqual({o: c["severity"] for o, c in by.items()},
                         {"assertion": "high", "pageerror": "medium", "http-5xx": "high", "axe": "medium"})
        for c in out["candidates"]:
            self.assertEqual((c["surface"], c["kind"], c["oracle_level"], c["flow"]), ("web", "bug", 1, "checkout"))
            for key in pw_results.findings.REQUIRED_TEXT:
                self.assertTrue(c[key], key)
            self.assertIn("browser", c["env"])
            self.assertTrue(c["title"].startswith(c["oracle"] + ": "))
            self.assertLessEqual(len(c["title"]), 120)
        self.assertEqual((by["assertion"]["expected"], by["assertion"]["actual"]), ('"Paid"', '"Pending"'))
        self.assertEqual(by["axe"]["rule_id"], "color-contrast")
        self.assertIn("/api/orders/{id}", by["http-5xx"]["signature"])

    def test_the_locator_timeout_goes_to_heal_not_to_candidates(self):
        out = pw_results.candidates([self.report("a.json")], run_dir=self.run_dir, flow="checkout")
        self.assertEqual(len(out["heal"]), 1)
        heal = out["heal"][0]
        self.assertEqual((heal["file"], heal["line"], heal["reason"]), ("specs/checkout.spec.ts", 21, "locator-timeout"))
        self.assertIn("Receipt", heal["message"])
        self.assertFalse(any("timeout" in c["signature"].lower() for c in out["candidates"]))

    def test_an_action_timeout_of_the_config_is_a_heal_item(self):                       # W9: the 10 s action timeout the config sets
        doc = self.fail_doc()
        result = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]
        message = ("Error: locator.click: Timeout 10000ms exceeded.\nCall log:\n  - waiting for getByRole('button', { name: 'Archive' })\n")
        result["errors"] = [dict(result["errors"][0], message=message)]
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        heal = [h for h in out["heal"] if "Archive" in h["message"]]
        self.assertEqual([h["reason"] for h in heal], ["locator-timeout"])
        self.assertNotIn("assertion", [c["oracle"] for c in out["candidates"] if "Archive" in c["signature"]])

    def test_a_strict_mode_violation_goes_to_heal_anywhere(self):
        doc = self.fail_doc()
        for index, message in ((0, "Error: locator.click: Error: strict mode violation: getByRole('button') resolved to 2 elements"),
                               (1, "Error: expect(locator).toBeVisible() failed\n\nLocator: getByRole('button')\n"
                                   "Error: strict mode violation: getByRole('button') resolved to 2 elements\n")):
            result = doc["suites"][0]["specs"][index]["tests"][0]["results"][0]
            result["errors"] = [dict(result["errors"][0], message=message)]
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        self.assertEqual([h["reason"] for h in out["heal"]], ["strict-mode", "strict-mode"])
        self.assertNotIn("assertion", [c["oracle"] for c in out["candidates"]])

    def test_an_expect_that_found_no_element_is_an_assertion_never_a_heal(self):
        doc = self.fail_doc()
        message = ("Error: expect(locator).toBeVisible() failed\n\nLocator: locator('#x')\nExpected: visible\n"
                   "Timeout: 5000ms\nError: element(s) not found\n")
        for index in (0, 1):
            result = doc["suites"][0]["specs"][index]["tests"][0]["results"][0]
            result["errors"] = [dict(result["errors"][0], message=message)]
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        self.assertEqual(out["heal"], [])
        assertions = [c for c in out["candidates"] if c["oracle"] == "assertion"]
        self.assertEqual(len(assertions), 2)
        self.assertIn("Expected: visible", assertions[0]["signature"])

    def test_expect_with_a_message_is_an_assertion_with_a_specific_signature(self):          # gap 41
        doc = self.fail_doc()
        messages = ("Error: Order status shown to the buyer\n\nexpect(locator).toHaveText(expected) failed\n\nLocator: getByTestId('order-status')\n"
                    "Expected: \"Paid\"\nReceived: \"Pending\"\nTimeout: 5000ms\n\nCall log:\n  - waiting for getByTestId('order-status')\n",
                    "Error: Cart badge counts items\n\nexpect(locator).toHaveText(expected) failed\n\nLocator: getByTestId('cart')\n"
                    "Expected: \"3\"\nReceived: \"2\"\nTimeout: 5000ms\n")
        for index, message in enumerate(messages):
            result = doc["suites"][0]["specs"][index]["tests"][0]["results"][0]
            result["status"] = "failed"
            result["errors"] = [dict(result["errors"][0], message=message)]
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        self.assertEqual((out["heal"], out["other"]), ([], []))
        found = sorted((c["signature"], c["title"]) for c in out["candidates"] if c["oracle"] == "assertion")
        self.assertEqual(len(found), 2)                                                      # two messages: two candidates, not one "Error: expect(...)" bucket
        for signature, title in found:
            self.assertIn("expect(locator).toHaveText(expected) failed", signature)          # the matcher
            self.assertIn("Expected:", signature)
            self.assertTrue(title.startswith("assertion: Error: "), title)
        self.assertTrue(any("Cart badge counts items" in s for s, _ in found))               # the first line of the message
        self.assertTrue(any("Order status shown to the buyer" in s for s, _ in found))

    def test_a_navigation_abort_made_by_the_spec_is_not_a_candidate(self):                    # gap 43, widened by W4
        doc = self.fail_doc()
        attachments = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"]
        attachments[0]["body"] = body({"oracles": [
            {"oracle": "request-failed", "method": "GET", "origin": "https://shop.example.test", "path": "/checkout",
             "error": "net::ERR_ABORTED", "navigation": True},                                  # the spec went on to another page: its own doing
            {"oracle": "request-failed", "method": "GET", "origin": "https://shop.example.test", "path": "/api/cart",
             "error": "net::ERR_ABORTED", "navigation": False},                                 # a script's request that was cut: the browser's own cancel too (W4)
            {"oracle": "request-failed", "method": "GET", "origin": "https://shop.example.test", "path": "/checkout",
             "error": "net::ERR_CONNECTION_RESET", "navigation": True}], "blocked": []})       # a navigation that really failed: still a candidate
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        failed = sorted(c["signature"] for c in out["candidates"] if c["oracle"] == "request-failed")
        self.assertEqual(failed, ["GET /checkout net::ERR_CONNECTION_RESET"])
        fixture = (PLUGIN / "skills/web-qa/assets/deep-qa-fixture.ts").read_text()
        self.assertIn("isNavigationRequest()", fixture)                                          # the fixture still says which requests were navigations

    def test_an_aborted_request_is_noise_not_a_candidate(self):                                  # W4
        doc = self.fail_doc()
        attachments = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"]
        base = {"oracle": "request-failed", "method": "GET", "origin": "https://shop.example.test"}
        attachments[0]["body"] = body({"oracles": [
            dict(base, path="/api/items", error="net::ERR_ABORTED", navigation=False),
            dict(base, path="/checkout", error="net::ERR_ABORTED", navigation=True),
            dict(base, path="/api/cart", error="net::ERR_CONNECTION_REFUSED", navigation=False)], "blocked": []})
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        failed = [c["signature"] for c in out["candidates"] if c["oracle"] == "request-failed"]
        self.assertEqual(failed, ["GET /api/cart net::ERR_CONNECTION_REFUSED"])
        self.assertEqual(out["noise"], {"request-aborted": 2})
        clean = pw_results.candidates([self.report("b.json")], run_dir=self.run_dir, flow="checkout")
        self.assertNotIn("noise", clean)                                                          # the key is there only when something was counted
        self.report("c.json", json.dumps(doc))
        r = run_py(WEBQA / "pw_results.py", "--root", str(self.root), "candidates", "--run", RUN, "--flow", "noisy",
                   "--report", str(self.run_dir / "web/project/results/c.json"), cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["noise"], {"request-aborted": 2})                   # the stdout summary shows it too
        r = run_py(WEBQA / "pw_results.py", "--root", str(self.root), "candidates", "--run", RUN, "--flow", "quiet",
                   "--report", str(self.run_dir / "web/project/results/b.json"), cwd=self.root)
        self.assertNotIn("noise", json.loads(r.stdout))

    def pass_result(self, attachments):
        doc = json.loads((FIX / "report-pass.json").read_text())
        doc["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"] = attachments
        return json.dumps(doc)

    def read(self, attachments, name="a.json"):
        return pw_results.candidates([self.report(name, self.pass_result(attachments))], run_dir=self.run_dir, flow="checkout")

    def test_every_attachment_of_a_test_is_read(self):                                  # W1: the importer kept only the last one
        def rule(name):
            return {"id": name, "impact": "serious", "help": "h", "nodes": []}
        attachments = [
            {"name": "deep-qa-axe", "contentType": "application/json", "body": body({"violations": [rule("label")]})},
            {"name": "deep-qa-oracles", "contentType": "application/json",
             "body": body({"oracles": [{"oracle": "pageerror", "message": "first page broke"}], "blocked": []})},
            {"name": "deep-qa-axe", "contentType": "application/json", "body": body({"violations": [rule("color-contrast")]})},
            {"name": "deep-qa-oracles", "contentType": "application/json",
             "body": body({"oracles": [{"oracle": "pageerror", "message": "second page broke"}], "blocked": [{"origin": "https://t.example.test", "method": "GET"}]})}]
        out = self.read(attachments)
        self.assertEqual(sorted(c["rule_id"] for c in out["candidates"] if c["oracle"] == "axe"), ["color-contrast", "label"])
        self.assertEqual(sorted(c["actual"] for c in out["candidates"] if c["oracle"] == "pageerror"),
                         ["first page broke", "second page broke"])
        self.assertEqual(out["blocked"], [{"origin": "https://t.example.test", "method": "GET"}])
        junk = {"name": "deep-qa-axe", "contentType": "application/json", "body": base64.b64encode(b"not json").decode()}
        again = self.read(attachments + [junk, dict(junk, name="deep-qa-oracles")], name="b.json")
        self.assertEqual([c["id"] for c in again["candidates"]], [c["id"] for c in out["candidates"]])     # an unreadable one changes nothing
        self.assertEqual(again["refused_paths"], 0)
        outside = {"name": "deep-qa-axe", "contentType": "application/json", "path": "/outside-the-project/x.json"}      # a refused path still counts as before
        refused = self.read(attachments + [outside], name="c.json")
        self.assertEqual((refused["refused_paths"], len(refused["candidates"])), (1, len(out["candidates"])))

    def test_the_entries_of_all_attachments_together_are_capped(self):                  # W1
        many = [{"id": "r%d" % n, "impact": "minor", "help": "h", "nodes": []} for n in range(2000)]
        attachments = [{"name": "deep-qa-axe", "contentType": "application/json", "body": body({"violations": many[:1000]})},
                       {"name": "deep-qa-axe", "contentType": "application/json", "body": body({"violations": many[1000:]})}]
        out = self.read(attachments)
        self.assertEqual(len([c for c in out["candidates"] if c["oracle"] == "axe"]), 1000)
        saved = pw_results.MAX_ENTRIES, pw_results.MAX_CANDIDATES
        self.addCleanup(lambda: (setattr(pw_results, "MAX_ENTRIES", saved[0]), setattr(pw_results, "MAX_CANDIDATES", saved[1])))
        pw_results.MAX_ENTRIES = 5                                                      # the cap is on the total, whatever the candidate cap says
        small = [{"name": "deep-qa-axe", "contentType": "application/json", "body": body({"violations": many[n * 4:n * 4 + 4]})}
                 for n in range(3)]
        self.assertEqual(len([c for c in self.read(small, name="s.json")["candidates"] if c["oracle"] == "axe"]), 5)
        noisy = [{"name": "deep-qa-oracles", "contentType": "application/json",
                  "body": body({"oracles": [{"oracle": "pageerror", "message": "boom %s%s" % ("abc"[n], "wxyz"[k])} for k in range(4)],
                                "blocked": [{"origin": "https://b%d-%d.example.test" % (n, k), "method": "GET"} for k in range(4)]})}
                 for n in range(3)]
        out = self.read(noisy, name="n.json")
        self.assertEqual(len([c for c in out["candidates"] if c["oracle"] == "pageerror"]), 5)
        self.assertEqual(len(out["blocked"]), 5)

    def test_an_axe_candidate_names_its_page(self):                                     # W2
        rule = {"id": "label", "impact": "serious", "help": "Form elements must have labels", "nodes": [{"target": ["#email"]}]}
        axe = lambda **doc: {"name": "deep-qa-axe", "contentType": "application/json", "body": body(dict(doc, violations=[rule]))}
        out = self.read([axe(url="/admin/users?x=1"), axe(url="/admin/stats"), axe(url="/admin/users/48213#top")])
        found = sorted((c["route"], c["actual"]) for c in out["candidates"])
        self.assertEqual([route for route, _ in found], ["/admin/stats", "/admin/users", "/admin/users/{id}"])   # one candidate per page, no query, ids as {id}
        self.assertTrue(all(actual.startswith("on %s: " % route) for route, actual in found), found)
        self.assertEqual(len({c["id"] for c in out["candidates"]}), 3)                  # the page is part of the identity
        old = self.read([axe()], name="old.json")                                       # a report of an older fixture: the test title, as before
        self.assertEqual(len(old["candidates"]), 1)
        self.assertNotIn("on /", old["candidates"][0]["actual"])
        self.assertFalse(old["candidates"][0]["route"].startswith("/"))
        for odd in ("https://elsewhere.example.test/x", 7, None, ""):                  # not a path: no page, the title again
            self.assertFalse(self.read([axe(url=odd)], name="odd.json")["candidates"][0]["route"].startswith("/"))

    def test_an_assertion_title_keeps_its_numbers(self):                                 # W5
        def doc_with(message):
            doc = self.fail_doc()
            result = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]
            result["errors"] = [dict(result["errors"][0], message=message)]
            return json.dumps(doc)
        text = ("Error: DOMPurify 3.0.0 predates the 3.1.0 nesting fix\n\nexpect(received).toBeGreaterThanOrEqual(expected)\n\n"
                "Expected: >= 3.1.0\nReceived: 3.0.0\n")
        out = pw_results.candidates([self.report("a.json", doc_with(text))], run_dir=self.run_dir, flow="checkout")
        (one,) = [c for c in out["candidates"] if c["oracle"] == "assertion"]
        self.assertIn("3.0.0", one["title"])
        self.assertIn("3.1.0", one["title"])
        self.assertIn("N.N", one["signature"])                                                   # the identity is the same as before
        self.assertLessEqual(len(one["title"]), 120)
        other = pw_results.candidates([self.report("b.json", doc_with(text.replace("3.0.0", "2.9.1").replace("3.1.0", "3.2.0")))],
                                      run_dir=self.run_dir, flow="checkout")
        (two,) = [c for c in other["candidates"] if c["oracle"] == "assertion"]
        self.assertEqual(one["id"], two["id"])                                                   # other numbers, same candidate
        self.assertIn("2.9.1", two["title"])
        secret = pw_results.candidates([self.report("c.json", doc_with("Error: token=abc123secret leaked at https://shop.example.test/orders/48213?x=1\nexpect(a).toBe(b)"))],
                                       run_dir=self.run_dir, flow="checkout")
        title = [c for c in secret["candidates"] if c["oracle"] == "assertion"][0]["title"]
        self.assertNotIn("abc123secret", title)
        self.assertIn("/orders/{id}", title)                                                     # a URL is cut to its path

    def test_an_expected_status_is_not_a_candidate(self):                                        # W6
        doc = self.fail_doc()
        attachments = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"]
        attachments[0]["body"] = body({"oracles": [
            {"oracle": "http-5xx", "method": "POST", "path": "/api/checkout", "status": 503},
            {"oracle": "http-5xx", "method": "GET", "path": "/api/items/7", "status": 500}], "blocked": []})
        report = self.report("a.json", json.dumps(doc))
        both = pw_results.candidates([report], run_dir=self.run_dir, flow="checkout")
        self.assertEqual(len([c for c in both["candidates"] if c["oracle"] == "http-5xx"]), 2)
        self.assertNotIn("expected", both)
        some = pw_results.candidates([report], run_dir=self.run_dir, flow="checkout", expect_status=["POST /api/checkout 503"])
        self.assertEqual([c["signature"] for c in some["candidates"] if c["oracle"] == "http-5xx"], ["GET /api/items/{id} N"])
        self.assertEqual(some["expected"], 1)
        ids = pw_results.candidates([report], run_dir=self.run_dir, flow="checkout", expect_status=["get /api/items/{id} 500"])
        self.assertEqual(ids["expected"], 1)                                                     # the same id normalisation as the signature, the method any case
        self.assertEqual([c["signature"] for c in ids["candidates"] if c["oracle"] == "http-5xx"], ["POST /api/checkout N"])
        wrong = pw_results.candidates([report], run_dir=self.run_dir, flow="checkout", expect_status=["POST /api/checkout 502"])
        self.assertNotIn("expected", wrong)                                                      # another status is not the designed refusal
        self.assertEqual(len([c for c in wrong["candidates"] if c["oracle"] == "http-5xx"]), 2)

    def test_expect_status_on_the_command_line(self):                                            # W6
        self.report("a.json", self.fail_doc_with_5xx())
        args = ["--root", str(self.root), "candidates", "--run", RUN, "--flow", "checkout",
                "--report", str(self.run_dir / "web/project/results/a.json")]
        r = run_py(WEBQA / "pw_results.py", *args, "--expect-status", "POST /api/checkout 503", "--expect-status", "GET /nothing 500", cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        summary = json.loads(r.stdout)
        self.assertEqual(summary["expected"], 1)
        written = json.loads((self.run_dir / "candidates/web-checkout.json").read_text())
        self.assertEqual(written["expected"], 1)
        self.assertEqual([c["signature"] for c in written["candidates"] if c["oracle"] == "http-5xx"], ["GET /api/items/{id} N"])
        for bad in ("POST 503", "POST /api/checkout", "/api/checkout 503", "POST api/checkout 503", "POST /api/checkout 404",
                    "POST /api/checkout x", "PO ST /api/checkout 503", ""):
            r = run_py(WEBQA / "pw_results.py", *args, "--expect-status", bad, cwd=self.root)
            self.assertEqual(r.returncode, 2, bad)
            self.assertIn("--expect-status", r.stderr)

    def fail_doc_with_5xx(self):
        doc = self.fail_doc()
        attachments = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"]
        attachments[0]["body"] = body({"oracles": [
            {"oracle": "http-5xx", "method": "POST", "path": "/api/checkout", "status": 503},
            {"oracle": "http-5xx", "method": "GET", "path": "/api/items/7", "status": 500}], "blocked": []})
        return json.dumps(doc)

    def test_other_failures_are_listed_not_dropped(self):
        doc = self.fail_doc()
        result = doc["suites"][0]["specs"][1]["tests"][0]["results"][0]
        result["errors"] = [dict(result["errors"][0], message="Error: axe canary failed: the scan evaluated no rule")]
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        self.assertEqual(out["heal"], [])
        self.assertEqual(len(out["other"]), 1)
        self.assertIn("axe canary failed", out["other"][0]["message"])

    def test_request_failed_and_axe_impacts_map_to_severities(self):
        doc = self.fail_doc()
        attachments = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"]
        attachments[0]["body"] = body({"oracles": [{"oracle": "request-failed", "method": "GET", "origin": "https://cdn.example.com",
                                                     "path": "/main.js", "error": "net::ERR_CONNECTION_RESET"}], "blocked": []})
        attachments[1]["body"] = body({"violations": [{"id": "r%d" % n, "impact": impact, "help": "h", "nodes": []}
                                                      for n, impact in enumerate(("critical", "serious", "moderate", "minor"))]})
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        sev = {c["signature"]: c["severity"] for c in out["candidates"] if c["oracle"] in ("axe", "request-failed")}
        self.assertEqual(sorted(sev.values()), ["high", "info", "low", "low", "medium"])
        self.assertEqual([c["severity"] for c in out["candidates"] if c["oracle"] == "request-failed"], ["low"])

    def test_oracles_of_a_passing_test_are_still_candidates(self):
        doc = json.loads((FIX / "report-pass.json").read_text())
        result = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]
        result["attachments"] = [{"name": "deep-qa-oracles", "contentType": "application/json",
                                  "body": body({"oracles": [{"oracle": "pageerror", "message": "boom"}], "blocked": []})}]
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        self.assertEqual([c["oracle"] for c in out["candidates"]], ["pageerror"])

    def test_signatures_are_stable_across_runs(self):
        a = pw_results.signature("assertion", "Expected: \"Paid\"\nReceived: \"Pending\" at 12:01:33 id=8f3a2c")
        b = pw_results.signature("assertion", "Expected: \"Paid\"\nReceived: \"Pending\" at 09:44:10 id=11aa22")
        self.assertEqual(a, b)

    def test_signature_rules(self):
        sig = pw_results.signature
        self.assertEqual(sig("http-5xx", "POST https://shop.example.test/api/orders/48213?token=abc 500"),
                         "POST /api/orders/{id} N")
        self.assertEqual(sig("assertion", "Error: expect(x).toBe(y)\n\x1b[2mExpected: \"Total 42\"\x1b[22m\nReceived: 7"),
                         'Error: expect(x).toBe(y) | Expected: "Total 42" | Received: N')
        self.assertNotEqual(sig("assertion", 'Expected: "a1"'), sig("assertion", 'Expected: "a2"'))
        self.assertLessEqual(len(sig("pageerror", "x" * 1000)), 200)
        self.assertEqual(sig("pageerror", "Boom\nat file.js:12:5\nmore"), "Boom")

    def test_hostile_playwright_report_is_bounded(self):                      # Review Focus 2
        for text in ("[" * 10000, "{\"suites\": " + "[" * 100 + "]" * 100 + "}", b"\xff\xfe{}", "{\"suites\": [}",
                     "[]", "{}", "{\"suites\": 3}"):
            out = pw_results.candidates([self.report("h.json", text)], run_dir=self.run_dir, flow="checkout")
            self.assertEqual(out["candidates"], [])
            self.assertEqual(out["skipped"], 1)
        big = self.report("big.json", " " * (pw_results.LIMITS["bytes"] + 1))
        self.assertEqual(pw_results.candidates([big], run_dir=self.run_dir, flow="checkout")["skipped"], 1)

    def test_a_report_with_too_many_tests_is_skipped(self):
        doc = self.fail_doc()
        spec = doc["suites"][0]["specs"][0]
        doc["suites"][0]["specs"] = [spec] * (pw_results.LIMITS["tests"] + 1)
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        self.assertEqual((out["candidates"], out["skipped"]), ([], 1))

    def test_attachment_paths_outside_the_project_are_refused(self):          # Review Focus 2
        doc = self.fail_doc()
        res = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]
        res["attachments"] = [{"name": "shot", "contentType": "image/png", "path": "/tmp/outside.png"},
                              {"name": "shot", "contentType": "image/png",
                               "path": str(self.run_dir / "web/project/../../../../escape.png")},
                              {"name": "shot", "contentType": "image/png",
                               "path": str(self.run_dir / "web/project/test-results/shot.png")}]
        out = pw_results.candidates([self.report("a.json", json.dumps(doc)), self.report("b.json", json.dumps(doc))],
                                    run_dir=self.run_dir, flow="checkout")
        self.assertEqual(out["refused_paths"], 2)
        evidence = [e for c in out["candidates"] for e in c.get("evidence", [])]
        self.assertTrue(evidence and all(e.startswith("evidence/web/checkout/") for e in evidence))

    def test_evidence_is_copied_inside_the_run_and_a_symlink_is_refused(self):
        project = self.run_dir / "web/project"
        secret = self.root / "secret.txt"
        secret.write_text("not for evidence")
        os.symlink(str(secret), str(project / "test-results/link.png"))
        (project / "test-results/shot.png").write_bytes(b"png")
        doc = self.fail_doc()
        res = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]
        res["attachments"] = [{"name": n, "contentType": "image/png", "path": str(project / "test-results" / n)}
                              for n in ("link.png", "shot.png", "missing.png")]
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        self.assertEqual(out["refused_paths"], 1)
        evidence = [e for c in out["candidates"] for e in c["evidence"]]
        self.assertEqual({e.rsplit("/", 1)[1] for e in evidence}, {"shot.png"})
        for e in evidence:
            self.assertEqual((self.run_dir / e).read_bytes(), b"png")
        self.assertFalse(list((self.run_dir / "evidence").rglob("link.png")))

    def test_only_images_are_copied_as_evidence(self):                          # security review H4
        project = self.run_dir / "web/project"
        names = {"trace.zip": "application/zip", "video.webm": "video/webm", "net.har": "application/json",
                 "notes.txt": "text/plain", "page.html": "text/html", "noext": "application/octet-stream",
                 "a.zip.png.zip": "image/png", "shot.PNG": "image/png", "photo.jpg": "image/jpeg",
                 "photo2.jpeg": "image/jpeg", "anim.gif": "image/gif"}
        for name in names:
            (project / "test-results" / name).write_bytes(b"data")
        doc = self.fail_doc()
        doc["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"] = [
            {"name": name, "contentType": kind, "path": str(project / "test-results" / name)} for name, kind in names.items()]
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        copied = {e.rsplit("/", 1)[1] for c in out["candidates"] for e in c.get("evidence", [])}
        self.assertEqual(copied, {"shot.PNG", "photo.jpg", "photo2.jpeg"})
        self.assertEqual({p.name for p in (self.run_dir / "evidence").rglob("*") if p.is_file()}, copied)
        self.assertEqual(out["refused_paths"], 0)

    def test_an_oversize_attachment_is_refused(self):
        project = self.run_dir / "web/project"
        (project / "test-results/big.png").write_bytes(b"x" * 20)
        doc = self.fail_doc()
        doc["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"] = [
            {"name": "shot", "contentType": "image/png", "path": str(project / "test-results/big.png")}]
        saved = dict(pw_results.LIMITS)
        self.addCleanup(lambda: pw_results.LIMITS.update(saved))
        pw_results.LIMITS["copy_bytes"] = 10
        out = pw_results.candidates([self.report("a.json", json.dumps(doc))], run_dir=self.run_dir, flow="checkout")
        self.assertEqual(out["refused_paths"], 1)
        self.assertFalse((self.run_dir / "evidence").exists())

    def test_no_secret_reaches_a_candidate(self):
        doc = (FIX / "report-fail.json").read_text().replace("Pending", "Pending token=abc123secret")
        out = pw_results.candidates([self.report("a.json", doc)], run_dir=self.run_dir, flow="checkout")
        self.assertNotIn("abc123secret", json.dumps(out))
        self.assertTrue(out["candidates"])

    def test_a_secret_in_an_oracle_or_a_heal_message_is_masked(self):
        text = (FIX / "report-fail.json").read_text().replace("Receipt", "Receipt password=hunter2xyz")
        out = pw_results.candidates([self.report("a.json", text)], run_dir=self.run_dir, flow="checkout")
        self.assertNotIn("hunter2xyz", json.dumps(out))

    def test_cli_writes_the_default_file(self):
        self.report("a.json")
        r = run_py(WEBQA / "pw_results.py", "--root", str(self.root), "candidates", "--run", RUN, "--flow", "checkout",
                   "--report", str(self.run_dir / "web/project/results/a.json"), cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        written = json.loads((self.run_dir / "candidates/web-checkout.json").read_text())
        self.assertEqual(sorted(c["oracle"] for c in written["candidates"]), ["assertion", "axe", "http-5xx", "pageerror"])
        self.assertEqual(json.loads(r.stdout)["candidates"], 4)

    def write_log(self, flow, n, text):
        path = self.run_dir / "web/project/results" / ("%s-%d.log" % (flow, n))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def console(self, *extra):
        return run_py(WEBQA / "pw_results.py", "--root", str(self.root), "console", "--run", RUN, *extra, cwd=self.root)

    def test_console_prints_the_log_of_the_newest_attempt_masked_and_bounded(self):          # A6
        self.write_log("checkout", 1, "attempt one\n")
        self.write_log("checkout", 2, "attempt two\n")
        self.write_log("checkout", 10, "attempt ten \x1b[31mred\x1b[0m password=hunter2xyz\n")
        self.write_log("other", 11, "another flow\n")
        r = self.console("--flow", "checkout")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("attempt ten red", r.stdout)                                             # the newest by number (10 after 2), colour codes gone
        self.assertNotIn("hunter2xyz", r.stdout)
        self.assertNotIn("\x1b", r.stdout)
        r = self.console("--flow", "checkout", "--attempt", "2")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "attempt two"))
        big = self.write_log("checkout", 12, "x" * 200000 + "THE-END\n")
        r = self.console("--flow", "checkout")
        self.assertLessEqual(len(r.stdout), 70000)                                             # bounded: the tail, where the summary is
        self.assertIn("THE-END", r.stdout)
        self.assertIn("last", r.stderr)
        big.unlink()

    def test_console_refuses_what_it_cannot_read(self):                                          # A6
        self.write_log("checkout", 1, "one\n")
        for args in (["--flow", "nothing"], ["--flow", "checkout", "--attempt", "3"], ["--flow", "Bad Flow"],
                     ["--flow", "checkout", "--attempt", "0"], ["--flow", "checkout", "--attempt", "x"]):
            r = self.console(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertEqual(r.stdout, "", args)
        r = run_py(WEBQA / "pw_results.py", "--root", str(self.root), "console", "--run", "nope", "--flow", "checkout", cwd=self.root)
        self.assertEqual(r.returncode, 2)
        link = self.run_dir / "web/project/results/linked-1.log"                                   # a link is never followed
        secret = self.root / "secret.txt"
        secret.write_text("not for the console")
        os.symlink(str(secret), str(link))
        r = self.console("--flow", "linked")
        self.assertEqual((r.returncode, "not for the console" in r.stdout), (2, False))

    def test_cli_exit_codes(self):
        bad = self.report("bad.json", "{")
        r = run_py(WEBQA / "pw_results.py", "--root", str(self.root), "candidates", "--run", RUN, "--flow", "checkout",
                   "--report", str(bad), cwd=self.root)
        self.assertEqual(r.returncode, 5)
        r = run_py(WEBQA / "pw_results.py", "--root", str(self.root), "candidates", "--run", "nope", "--flow", "checkout",
                   "--report", str(bad), cwd=self.root)
        self.assertEqual(r.returncode, 2)
        r = run_py(WEBQA / "pw_results.py", "--root", str(self.root), "candidates", "--run", RUN, "--flow", "Bad Flow",
                   "--report", str(bad), cwd=self.root)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
