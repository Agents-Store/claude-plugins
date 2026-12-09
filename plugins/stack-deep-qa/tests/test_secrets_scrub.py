"""Secrets of roles and targets hidden by value wherever text that a tool produced is written (plan 3 task 5).

Demo values only: nothing here is a real credential, and nothing reads the process environment of this machine."""
from __future__ import annotations

import base64
import json
import os
import urllib.parse
from unittest import mock

from helpers import *  # noqa: F401,F403
import api_cmd
import api_results
import findings
import masking
import pw_project
import pw_results
import qa_guard
import report
import secrets_scrub
import state
import static_import
import static_scan

FIX = PLUGIN / "tests/fixtures"
RUN = "20261204-101500-abcd"
DEMO_PASS = "Sh0p-demo-pass"                         # a role's password
DEMO_TOKEN = "demo-bearer-value-4711"                # a role's token
DEMO_OWNER = "demo-ownership-0001"                   # a target's ownership token
ENV = {"DQ_DEMO_PASSWORD": DEMO_PASS, "DQ_DEMO_TOKEN": DEMO_TOKEN}
SCOPE = """version: 1
project: demo-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: local
    kind: host
    match: localhost
    env: local
    classes: [observe, mutate, active-scan]
    rate: {rps: 5, burst: 10}
  - id: staging
    kind: host
    match: shop.example.test
    env: staging
    classes: [observe]
    ownership:
      method: well-known
      token: %s
roles:
  - name: shopper
    password: ${DQ_DEMO_PASSWORD}
    token: ${DQ_DEMO_TOKEN}
""" % DEMO_OWNER


def forms_of(value):
    """The spellings a target may echo, built here from the standard library (not from masking.value_forms)."""
    raw = value.encode()
    return {value, urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value),
            base64.b64encode(raw).decode(), base64.b64encode(raw).decode().rstrip("="),
            base64.urlsafe_b64encode(raw).decode()}


def project(test, extra=None):
    root = make_project(test, {".deep-qa/scope.yml": SCOPE, **(extra or {})})
    patcher = mock.patch.dict(os.environ, ENV)
    patcher.start()
    test.addCleanup(patcher.stop)
    secrets_scrub.clear_cache()
    test.addCleanup(secrets_scrub.clear_cache)
    return root


def everything_under(root):
    """Every byte of text the plugin kept under `.deep-qa`, as one string per file."""
    out = {}
    for path in sorted((root / ".deep-qa").rglob("*")):
        if path.is_file() and path.name != "scope.yml":
            out[path.relative_to(root).as_posix()] = path.read_bytes().decode("utf-8", "replace")
    return out


class Values(unittest.TestCase):
    def scope(self):
        import scope as scope_module
        return scope_module.parse_scope(SCOPE, ENV)

    def test_the_guard_collects_role_and_ownership_values_in_every_form(self):
        values = masking.secret_values(self.scope(), ENV)
        for original in (DEMO_PASS, DEMO_TOKEN, DEMO_OWNER):
            for form in forms_of(original):
                self.assertIn(form, values, form)
        self.assertEqual(secrets_scrub.values_of(self.scope(), ENV), values)       # delegates, adds nothing

    def test_the_json_escaped_form_of_a_value_is_collected_where_it_differs(self):
        odd = 'pa"ss\\word/x'
        scope = self.scope()
        values = masking.secret_values(scope, {**ENV, "DQ_DEMO_PASSWORD": odd})
        self.assertIn(odd, values)
        self.assertIn(json.dumps(odd)[1:-1], values)
        self.assertNotEqual(json.dumps(odd)[1:-1], odd)
        text = json.dumps({"detail": "you sent " + odd})
        self.assertNotIn("word", masking.mask_values(text, values).replace("***", ""))

    def test_a_variable_that_is_not_set_gives_no_value(self):
        self.assertEqual(masking.secret_values(self.scope(), {}), masking.value_forms(DEMO_OWNER))   # the ownership token is literal
        self.assertFalse(masking.secret_values(self.scope(), {"DQ_DEMO_PASSWORD": ""}) & forms_of(DEMO_PASS))

    def test_short_values_are_not_scrubbed(self):
        short = "abc12"                                                              # one character under MIN_SECRET_LEN
        self.assertEqual(masking.MIN_SECRET_LEN, 6)
        self.assertEqual(masking.mask_values("login abc12 abc12", {short}), "login abc12 abc12")
        self.assertEqual(masking.mask_values("login abcd12 x", {"abcd12"}), "login *** x")
        self.assertEqual(masking.secret_values(self.scope(), {"DQ_DEMO_PASSWORD": short, "DQ_DEMO_TOKEN": short}) & {short}, frozenset())
        self.assertEqual(masking.value_forms(short), frozenset())

    def test_mask_values_hides_the_longest_value_first_and_is_a_fixed_point(self):
        values = {"demo-bearer", "demo-bearer-value-4711"}
        once = masking.mask_values("a demo-bearer-value-4711 b demo-bearer c", values)
        self.assertEqual(once, "a *** b *** c")
        self.assertEqual(masking.mask_values(once, values), once)

    def test_scrub_without_a_project_is_the_shape_masker(self):
        self.assertNotIn("abc123xyz", secrets_scrub.scrub("Authorization: Bearer abc123xyz"))
        self.assertEqual(secrets_scrub.scrub("plain words"), "plain words")


class Everywhere(unittest.TestCase):
    """Review Focus 2: a value the target echoes back reaches no candidate, evidence file, ledger line or report."""

    def setUp(self):
        self.root = project(self)
        self.rid = state.new_run(self.root, "standard")
        self.run_dir = self.root / ".deep-qa/runs" / self.rid
        self.spelled = {form for value in (DEMO_PASS, DEMO_TOKEN, DEMO_OWNER) for form in forms_of(value)}

    def assert_clean(self):
        for name, text in everything_under(self.root).items():
            for form in self.spelled:
                self.assertNotIn(form, text, "%s holds a secret value" % name)

    def echoed(self):
        """The three spellings a target echoes, in one sentence."""
        return "Invalid token: %s (sent %s, %s)" % (
            DEMO_TOKEN, urllib.parse.quote(DEMO_PASS, safe=""), base64.b64encode(DEMO_PASS.encode()).decode())

    def test_role_secret_values_are_scrubbed_everywhere(self):
        echoed = self.echoed()
        # Playwright: an error text holding the value, an oracle message, a failed expect
        doc = json.loads((FIX / "playwright/report-fail.json").read_text())
        result = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]
        result["errors"][0]["message"] = result["errors"][0]["message"].replace("Pending", echoed)
        project_dir = self.run_dir / "web/project/results"
        project_dir.mkdir(parents=True)
        (project_dir / "checkout-1.json").write_text(json.dumps(doc))
        pw_project.scrub_attempt(project_dir.parent, "checkout", 1, self.root, self.rid)     # what pw_project.py test does
        web = pw_results.candidates([project_dir / "checkout-1.json"], run_dir=self.run_dir, flow="checkout")
        self.assertTrue(web["candidates"])
        (self.run_dir / "candidates").mkdir(exist_ok=True)
        (self.run_dir / "candidates/web-checkout.json").write_text(json.dumps(web))
        # API: a CATS case whose response body repeats the token
        cats = json.loads((FIX / "cats/live/TestError.json").read_text())
        cats["response"]["jsonBody"] = {"error": echoed}
        cats["resultDetails"] = "the body said: " + echoed
        folder = self.run_dir / "api/cats/1"
        folder.mkdir(parents=True)
        (folder / "TestError.json").write_text(json.dumps(cats))
        secrets_scrub.scrub_tree(self.run_dir / "api", self.root)                   # what api_cmd does after every run
        api = api_results.candidates("cats", folder, run_dir=self.run_dir)
        self.assertTrue(api["candidates"])
        (self.run_dir / "candidates/api-cats.json").write_text(json.dumps(api))
        # a finding stored from a candidate, and one written by the agent
        findings.add(self.run_dir, {**findings.from_candidate(api["candidates"][0], confidence="low", oracle_level=1,
                                                              reproductions=2),
                                    "actual": echoed})
        # the ledger: a note the agent wrote
        qa_guard.main(["--root", str(self.root), "ledger", "append", "--run", self.rid, "--event", "note",
                       "--detail", json.dumps({"saw": echoed})])
        # a static scanner result
        sarif = {"runs": [{"tool": {"driver": {"name": "demo"}}, "results": [{
            "ruleId": "demo-rule", "message": {"text": "found " + echoed},
            "locations": [{"physicalLocation": {"artifactLocation": {"uri": "src/a.py"}, "region": {"startLine": 3}}}]}]}]}
        raw = self.root / "raw-scanner-output"                                      # the scanner's private folder
        raw.mkdir()
        (raw / "opengrep.sarif").write_text(json.dumps(sarif))
        with secrets_scrub.active(self.root):
            kept, _skipped = static_scan.scrub_dir("opengrep", raw, self.run_dir / "evidence/security/opengrep")
        self.assertEqual(kept, 1)
        imported = static_import.candidates(self.run_dir)
        self.assertTrue(imported["candidates"])
        for form in self.spelled:
            self.assertNotIn(form, json.dumps(imported))
        # the report
        report.build(self.root, self.rid)
        self.assert_clean()
        self.assertIn("***", (self.run_dir / "candidates/api-cats.json").read_text())

    def test_the_importers_hide_a_value_even_in_a_raw_folder_nobody_cleaned(self):
        echoed = self.echoed()
        doc = json.loads((FIX / "playwright/report-fail.json").read_text())
        result = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]
        result["errors"][0]["message"] = result["errors"][0]["message"].replace("Pending", echoed)
        report_file = self.run_dir / "web/project/results/raw-1.json"
        report_file.parent.mkdir(parents=True)
        report_file.write_text(json.dumps(doc))
        web = pw_results.candidates([report_file], run_dir=self.run_dir, flow="raw")
        cats = json.loads((FIX / "cats/live/TestError.json").read_text())
        cats["response"]["jsonBody"] = {"error": echoed}
        folder = self.run_dir / "api/cats/1"
        folder.mkdir(parents=True)
        (folder / "TestError.json").write_text(json.dumps(cats))
        api = api_results.candidates("cats", folder, run_dir=self.run_dir)
        self.assertTrue(web["candidates"] and api["candidates"])
        for form in self.spelled:
            self.assertNotIn(form, json.dumps(web))
            self.assertNotIn(form, json.dumps(api))
        evidence = [p.read_text() for p in (self.run_dir / "evidence").rglob("*.json")]
        self.assertTrue(evidence)
        for form in self.spelled:
            self.assertFalse(any(form in text for text in evidence))

    def test_the_report_hides_a_value_that_an_older_findings_file_kept(self):
        raw = {**findings.normalize({"title": "t", "surface": "api", "kind": "bug", "severity": "high",
                                     "confidence": "high", "oracle": "http-5xx", "oracle_level": 1, "route": "GET /a",
                                     "signature": "s", "reproductions": {"passed": 2, "attempts": 2}})}
        raw["actual"] = "stored before the scrub: " + DEMO_TOKEN
        (self.run_dir / "findings.jsonl").write_text(json.dumps(raw) + "\n")
        report.build(self.root, self.rid)
        for name in ("report.md", "findings.sarif", "junit/deep-qa.xml"):
            self.assertNotIn(DEMO_TOKEN, (self.run_dir / name).read_text(), name)

    def test_the_ledger_hides_a_value_in_every_field_the_guard_writes(self):
        qa_guard.main(["--root", str(self.root), "ledger", "append", "--run", self.rid, "--event", "note",
                       "--detail", json.dumps({"deep": {"list": ["x " + DEMO_PASS]}})])
        text = (self.run_dir / "ledger.jsonl").read_text()
        self.assertNotIn(DEMO_PASS, text)
        self.assertIn("***", text)
        self.assertEqual(qa_guard.main(["--root", str(self.root), "ledger", "verify", "--run", self.rid]), 0)

    def test_the_tools_own_copy_of_a_static_result_is_scrubbed_by_value(self):
        raw, dest = self.run_dir / "raw", self.run_dir / "dest"
        raw.mkdir(parents=True)
        document = {"runs": [{"results": [{"message": {"text": "x " + DEMO_TOKEN}}]}]}
        (raw / "opengrep.sarif").write_text(json.dumps(document))
        (raw / "sbom.cdx.json").write_text(json.dumps({"components": [{"name": DEMO_PASS}]}))
        with secrets_scrub.active(self.root):
            static_scan.scrub_dir("opengrep", raw, dest)
        for path in dest.iterdir():
            self.assertNotIn(DEMO_TOKEN, path.read_text())
            self.assertNotIn(DEMO_PASS, path.read_text())


class RawFolders(unittest.TestCase):
    """A target that echoes the token leaves it in the raw folder of the tool (plan 3 task 3, live run): CATS `Test*.json`,
    Hurl's `report.json` and `store/`. The raw folder is scrubbed in place after the run."""

    def setUp(self):
        self.root = project(self)
        self.rid = state.new_run(self.root, "standard")
        self.run_dir = self.root / ".deep-qa/runs" / self.rid

    def test_a_recorded_cats_file_and_a_hurl_report_that_hold_the_value_end_up_holding_stars(self):
        cats = self.run_dir / "api/cats/1"
        hurl = self.run_dir / "api/hurl/1"
        (hurl / "store").mkdir(parents=True)
        cats.mkdir(parents=True)
        for name in ("TestError", "TestWarn"):
            data = json.loads((FIX / ("cats/live/%s.json" % name)).read_text())
            data["response"]["jsonBody"] = {"message": "Invalid token: no header in signature '%s'" % DEMO_TOKEN}
            (cats / (name + ".json")).write_text(json.dumps(data, indent=1))
        report_json = json.loads((FIX / "hurl/live/report.json").read_text())
        report_json[0]["entries"][0]["calls"][0]["request"]["headers"].append(
            {"name": "Authorization", "value": "Bearer " + DEMO_TOKEN})
        (hurl / "report.json").write_text(json.dumps(report_json, indent=2))
        (hurl / "store/1_response.json").write_text(json.dumps({"error": "bad password " + DEMO_PASS}))
        done = secrets_scrub.scrub_tree(self.run_dir / "api", self.root)
        self.assertTrue(done.ok)
        self.assertEqual(len(done.scrubbed), 4)
        for path in (self.run_dir / "api").rglob("*.json"):
            text = path.read_text()
            self.assertNotIn(DEMO_TOKEN, text)
            self.assertNotIn(DEMO_PASS, text)
            json.loads(text)                                                    # still a JSON document
        self.assertIn("***", (cats / "TestError.json").read_text())
        self.assertIn("***", (hurl / "report.json").read_text())
        self.assertEqual(len(json.loads((hurl / "report.json").read_text())[0]["entries"]),
                         len(report_json[0]["entries"]))                                    # nothing else changed

    def test_a_file_too_large_to_scrub_is_removed_and_a_binary_that_holds_a_value_too(self):
        folder = self.run_dir / "api/hurl/1"
        folder.mkdir(parents=True)
        (folder / "big.log").write_text("x" * 50 + DEMO_TOKEN)
        (folder / "shot.bin").write_bytes(b"\xff\xfe\x00" + DEMO_TOKEN.encode() + b"\x00")
        (folder / "clean.txt").write_text("nothing here")
        done = secrets_scrub.scrub_tree(folder, self.root, limit=40)
        self.assertEqual(sorted(name for name, _why in done.removed), ["big.log", "shot.bin"])
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["clean.txt"])
        self.assertTrue(done.ok)
        self.assertEqual({"file": "big.log", "reason": done.removed[0][1]}, done.to_json()["removed"][0])

    def test_a_project_without_a_secret_value_leaves_its_files_alone(self):
        other = make_project(self, {})
        folder = other / "raw"
        folder.mkdir()
        (folder / "a.bin").write_bytes(b"\xff" * 100)
        done = secrets_scrub.scrub_tree(folder, other, limit=10)
        self.assertEqual((done.scrubbed, done.removed, done.failed), ([], [], []))
        self.assertTrue((folder / "a.bin").exists())

    def test_links_are_not_followed(self):
        folder = self.run_dir / "api/x"
        folder.mkdir(parents=True)
        outside = self.root / "outside.txt"
        outside.write_text("keep " + DEMO_TOKEN)
        (folder / "link.txt").symlink_to(outside)
        secrets_scrub.scrub_tree(folder, self.root)
        self.assertIn(DEMO_TOKEN, outside.read_text())

    def test_an_api_run_scrubs_its_folder_and_names_the_removals(self):
        scope_path = self.root / ".deep-qa/scope.yml"
        self.assertTrue(scope_path.is_file())
        run = api_cmd._Run(self.root, mock.Mock(run=self.rid, dry_run=False), "cats", self.run_dir / "api/cats/1",
                           {}, 10.0)
        run.folder.mkdir(parents=True)

        def runner(argv, **_kw):
            (run.folder / "TestError.json").write_text('{"body": "Invalid token: %s"}' % DEMO_TOKEN)
            return 0, "out " + DEMO_TOKEN, "err " + DEMO_PASS
        out = mock.Mock()
        with mock.patch.object(api_cmd, "RUNNER", runner), mock.patch("sys.stdout", out):
            api_cmd._launch(run, [], [], lambda mounts: ["guard"])
        self.assertNotIn(DEMO_TOKEN, (run.folder / "TestError.json").read_text())
        log = (run.folder / "run.log").read_text()
        self.assertNotIn(DEMO_TOKEN, log)
        self.assertNotIn(DEMO_PASS, log)
        printed = "".join(call.args[0] for call in out.write.call_args_list)
        self.assertEqual(json.loads(printed)["scrubbed"], 1)

    def test_a_playwright_attempt_scrubs_its_results_and_the_bodies_inside_them(self):
        project_dir = self.run_dir / "web/project"
        (project_dir / "results").mkdir(parents=True)
        (project_dir / "test-results/checkout-1").mkdir(parents=True)
        inner = base64.b64encode(json.dumps({"oracles": [{"oracle": "pageerror", "message": DEMO_PASS}]}).encode()).decode()
        doc = {"suites": [{"specs": [{"tests": [{"results": [{"attachments": [
            {"name": "deep-qa-oracles", "contentType": "application/json", "body": inner}],
            "errors": [{"message": "typed " + DEMO_PASS}]}]}]}]}]}
        (project_dir / "results/checkout-1.json").write_text(json.dumps(doc))
        (project_dir / "test-results/checkout-1/network.har").write_text('{"h": "Bearer %s"}' % DEMO_TOKEN)
        pw_project.scrub_attempt(project_dir, "checkout", 1, self.root, self.rid)
        text = (project_dir / "results/checkout-1.json").read_text()
        self.assertNotIn(DEMO_PASS, text)
        body = json.loads(base64.b64decode(json.loads(text)["suites"][0]["specs"][0]["tests"][0]["results"][0]
                                           ["attachments"][0]["body"]))
        self.assertEqual(body["oracles"][0]["message"], "***")
        self.assertNotIn(DEMO_TOKEN, (project_dir / "test-results/checkout-1/network.har").read_text())


class Replay(unittest.TestCase):
    def setUp(self):
        self.root = project(self)
        self.rid = state.new_run(self.root, "standard")
        self.run_dir = self.root / ".deep-qa/runs" / self.rid

    def candidate(self, query):
        folder = self.run_dir / "api/hurl/1"
        folder.mkdir(parents=True, exist_ok=True)
        doc = json.loads((FIX / "hurl/live/report.json").read_text())
        entry = doc[0]["entries"][0]
        entry["calls"][-1]["request"]["url"] = "http://shop.example.test:8080/api/Products" + query
        entry["calls"][-1]["response"]["status"] = 500
        # the candidate comes from a failed assert of the Hurl report
        entry["asserts"][0]["success"] = False
        entry["asserts"][0]["message"] = "boom"
        (folder / "report.json").write_text(json.dumps(doc))
        out = api_results.candidates("hurl", folder, run_dir=self.run_dir)
        return next(c for c in out["candidates"] if c["signature"].endswith(":3"))

    def test_secret_named_query_replays_a_reference(self):                         # LEDGER:302
        cand = self.candidate("?access_token=%s&page=2" % DEMO_TOKEN)
        self.assertNotIn(DEMO_TOKEN, json.dumps(cand))
        self.assertEqual(cand["location"]["uri"], "http://shop.example.test:8080/api/Products?access_token={{token}}&page=2")
        replay = dict(cand, oracle="ignored-auth")                                  # a candidate the replay builds a request for
        out = api_results.replay(replay, run_dir=self.run_dir)
        text = pathlib_text(out["hurl"])
        self.assertIn("GET {{base_url}}/api/Products?access_token={{token}}&page=2", text)
        self.assertNotIn("***", text)
        self.assertEqual(out["variables"], ["token"])

    def test_a_query_value_that_was_masked_to_stars_is_not_replayed(self):
        cand = self.candidate("?page=2")
        cand = dict(cand, oracle="ignored-auth",
                    location=dict(cand["location"], uri="http://shop.example.test:8080/api/Products?session=***"))
        with self.assertRaises(ValueError):
            api_results.replay(cand, run_dir=self.run_dir)

    def test_only_a_whole_query_value_may_be_a_reference(self):
        cand = self.candidate("?page=2")
        for bad in ("?a=x{{token}}", "?a={{base_url}}", "/{{token}}", "?a={{token}}{{token}}", "?{{token}}=1"):
            with self.subTest(bad):
                with self.assertRaises(ValueError):
                    api_results.replay(dict(cand, oracle="ignored-auth", location=dict(
                        cand["location"], uri="http://shop.example.test:8080/api/Products" + bad)), run_dir=self.run_dir)


def pathlib_text(path):
    from pathlib import Path
    return Path(path).read_text()


class EvidenceCap(unittest.TestCase):
    def setUp(self):
        self.root = project(self)
        self.rid = state.new_run(self.root, "standard")
        self.run_dir = self.root / ".deep-qa/runs" / self.rid
        self.shots = self.run_dir / "web/project/test-results"
        self.shots.mkdir(parents=True)

    def candidates(self, names):
        doc = json.loads((FIX / "playwright/live/report-fail.json").read_text())      # one failed expect: one candidate
        doc["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"] = [
            {"name": n, "contentType": "image/png", "path": str(self.shots / n)} for n in names]
        report_file = self.run_dir / "web/project/results/a-1.json"
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text(json.dumps(doc))
        return pw_results.candidates([report_file], run_dir=self.run_dir, flow="checkout")

    def copied(self):
        return sorted(p.name for p in (self.run_dir / "evidence").rglob("*") if p.is_file())

    def test_evidence_total_is_capped(self):                                        # final review L104
        self.assertEqual(pw_results.MAX_EVIDENCE_BYTES, 200 * 1024 ** 2)
        for name in ("a.png", "b.png", "c.png"):
            (self.shots / name).write_bytes(b"x" * 60)
        with mock.patch.object(pw_results, "MAX_EVIDENCE_BYTES", 130):
            out = self.candidates(["a.png", "b.png", "c.png"])
        self.assertEqual(self.copied(), ["a.png", "b.png"])                         # 120 bytes fit, the third would make 180
        self.assertEqual(out["skipped"], 1)
        self.assertEqual(sum(1 for c in out["candidates"] for e in c.get("evidence", [])), 2)

    def test_evidence_of_other_flows_counts_towards_the_cap(self):
        other = self.run_dir / "evidence/web/cart/abc"
        other.mkdir(parents=True)
        (other / "old.png").write_bytes(b"y" * 100)
        (self.shots / "a.png").write_bytes(b"x" * 60)
        with mock.patch.object(pw_results, "MAX_EVIDENCE_BYTES", 130):
            out = self.candidates(["a.png"])
        self.assertEqual(out["skipped"], 1)
        self.assertEqual(self.copied(), ["old.png"])

    def test_an_image_that_holds_a_value_is_not_copied(self):
        (self.shots / "clean.png").write_bytes(b"\x89PNG demo")
        (self.shots / "leak.png").write_bytes(b"\x89PNG tEXt " + DEMO_TOKEN.encode() + b" end")
        out = self.candidates(["clean.png", "leak.png"])
        self.assertEqual(self.copied(), ["clean.png"])
        self.assertEqual(out["skipped"], 1)


class Writers(unittest.TestCase):
    def test_no_writer_masks_tool_text_by_shape_alone(self):
        """A writer that calls `mask_text` itself skips the value scrub: the files below route through `secrets_scrub`."""
        import re
        for name, folder in (("api_results.py", APIQA), ("pw_results.py", WEBQA), ("static_import.py", SECQA),
                             ("report.py", DEEPQA)):
            text = (folder / name).read_text()
            calls = [line for line in text.splitlines() if re.search(r"(?<![\w.])mask_text\(", line)
                     and not line.lstrip().startswith(("#", "def ", "from "))]
            self.assertEqual(calls, [], "%s calls mask_text directly" % name)


if __name__ == "__main__":
    unittest.main()
