"""`dast_import.py`: ZAP reports and Nuclei results as `DAST-` candidates with masked evidence."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from unittest import mock

from helpers import *  # noqa: F401,F403
import dast_import
import findings
import secrets_scrub


def lowered_caps(test):
    """The flood tests send a little more than the importer's caps. The default run lowers the caps (20000 alerts, 2000 candidates; here 300 and 250, above the 200 instances of one alert) so the
    flood is small; with DEEP_QA_SLOW=1 the real caps and the full flood stay."""
    if not SLOW:
        patch = mock.patch.dict(dast_import.LIMITS, {"alerts": 300})
        patch.start()
        test.addCleanup(patch.stop)
        patch = mock.patch.object(dast_import, "MAX_CANDIDATES", 250)
        patch.start()
        test.addCleanup(patch.stop)


class RealCaps(unittest.TestCase):
    def test_the_real_flood_caps_are_pinned(self):                  # the default run lowers them in the flood tests (`lowered_caps`); a change of the real values fails here without DEEP_QA_SLOW
        self.assertEqual(dast_import.LIMITS["alerts"], 20000)
        self.assertEqual(dast_import.MAX_CANDIDATES, 2000)


RUN = "20261209-101500-abcd"
SCOPE = """version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: staging
    kind: host
    match: shop.example.test
    env: staging
    classes: [observe, mutate, active-scan]
    rate: {rps: 5, burst: 10}
roles:
  - name: alice
    token: ${DEEP_QA_ALICE_TOKEN}
"""
TOKEN = "tok-alice-example"
ZAP = PLUGIN / "tests/fixtures/zap"
NUCLEI = PLUGIN / "tests/fixtures/nuclei"
DALFOX = PLUGIN / "tests/fixtures/dalfox"
LIVE = ZAP / "live"
DESTINATION = SECQA / "dast_import.py"


def sha16(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class Project(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.folder = self.run_dir / "dast/zap/1"
        self.folder.mkdir(parents=True)
        env = mock.patch.dict(os.environ, {"DEEP_QA_ALICE_TOKEN": TOKEN})
        env.start()
        self.addCleanup(env.stop)
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    def put(self, name="report.json", source=None, text=None):
        path = self.folder / name
        if text is not None:
            path.write_text(text, encoding="utf-8")
        else:
            shutil.copyfile(str(source or ZAP / name), str(path))
        return path

    def run_import(self, folder=None):
        return dast_import.candidates("zap", folder or self.folder, run_dir=self.run_dir)

    def by_oracle(self, result):
        found = {}
        for c in result["candidates"]:
            found.setdefault(c["oracle"], []).append(c)
        return found


class Candidates(Project):
    def test_one_candidate_per_rule_method_route_and_parameter(self):
        self.put()
        result = self.run_import()
        self.assertEqual((result["files"], result["over_limit"]), (1, 0))
        got = self.by_oracle(result)
        self.assertEqual(sorted(got), ["zap-10038", "zap-10049", "zap-10096", "zap-40012", "zap-90022"])
        self.assertEqual(sorted(c["route"] for c in got["zap-10038"]), ["GET /", "GET /about"])
        self.assertEqual([c["route"] for c in got["zap-10096"]], ["GET /rest/products/{id}"])      # three ids, one route
        self.assertEqual([c["route"] for c in got["zap-90022"]], ["POST /api/orders"])
        self.assertEqual(len(result["candidates"]), 6)
        # a broken rule id, a scheme that is no http, a method that is no HTTP method: skipped and counted
        self.assertEqual(result["skipped"], 3)

    def test_zap_spider_routes_lose_trailing_punctuation(self):                # gap 64: the spider lifts a URL out of prose, the sentence's punctuation with it
        self.put(source=ZAP / "spider-punctuation.json", name="report.json")
        result = self.run_import()
        routes = sorted(c["route"] for c in result["candidates"])
        self.assertEqual(routes, ["GET /docs", "GET /help", "GET /notes/{id}", "GET /plain", "GET /wiki/Note_(draft)"])      # notes/7, 8 and 9 are one route once trimmed
        uris = sorted(c["location"]["uri"] for c in result["candidates"])
        self.assertIn("http://shop.example.test/notes/7", uris)                                  # the stored address is the trimmed one too
        self.assertIn("http://shop.example.test/help?topic=a", uris)
        self.assertIn("http://shop.example.test/wiki/Note_(draft)", uris)                        # a balanced pair is part of the address
        for c in result["candidates"]:
            self.assertNotRegex(c["route"], r"[,.:;]$")
            self.assertNotRegex(c["signature"], r"[,.:;](\||$)")

    def test_ids_come_from_tool_oracle_method_route_and_parameter(self):
        self.put()
        xss = self.by_oracle(self.run_import())["zap-40012"][0]
        self.assertEqual(xss["id"], "DAST-" + sha16("zap|zap-40012|GET|/search|q")[:8])
        self.assertRegex(xss["id"], r"^DAST-[0-9a-f]{8}$")
        self.assertEqual(dast_import.ID_RE.fullmatch(xss["id"]).group(0), xss["id"])
        self.assertEqual(xss["signature"], "zap|zap-40012|GET|/search|q")
        again = self.run_import()
        self.assertEqual([c["id"] for c in again["candidates"]], [c["id"] for c in self.run_import()["candidates"]])
        self.assertEqual(len({c["id"] for c in again["candidates"]}), len(again["candidates"]))

    def test_severity_cwe_and_oracle_come_from_the_alert(self):
        self.put()
        got = self.by_oracle(self.run_import())
        self.assertEqual([(c["severity"], c.get("cwe"), c["oracle"], c["rule_id"]) for c in got["zap-40012"]],
                         [("high", "CWE-79", "zap-40012", "zap-40012")])
        self.assertEqual(got["zap-10038"][0]["severity"], "medium")
        self.assertEqual(got["zap-10038"][0]["cwe"], "CWE-693")
        self.assertEqual(got["zap-10096"][0]["severity"], "low")
        self.assertEqual(got["zap-10049"][0]["severity"], "info")
        self.assertNotIn("cwe", got["zap-10049"][0])                   # cweid -1 is ZAP's "none"
        order = [c["severity"] for c in self.run_import()["candidates"]]
        self.assertEqual(order, sorted(order, key=findings.SEVERITIES.index))     # the most severe first

    def test_every_candidate_is_a_finding_that_findings_accepts_once_confirmed(self):
        self.put()
        for c in self.run_import()["candidates"]:
            self.assertEqual((c["surface"], c["kind"], c["oracle_level"], c["tool"]), ("security", "security", 1, "zap"))
            self.assertEqual(c["reproductions"], {"passed": 1, "attempts": 1})
            with secrets_scrub.active(self.root):
                finding = findings.normalize(findings.from_candidate(c, confidence="high", oracle_level=1, reproductions=2, attempts=2))
            self.assertTrue(findings.is_confirmed(finding), c["id"])
            self.assertEqual(c["location"]["method"], c["route"].split(" ")[0])
            self.assertTrue(c["location"]["uri"].startswith("http://shop.example.test/"))

    def test_an_instance_without_a_parameter_or_a_note_has_none_not_the_word_none(self):
        document = {"site": [{"alerts": [{"pluginid": "10038", "alert": "A", "riskcode": "1", "instances": [
            {"uri": "http://shop.example.test/a", "method": "GET"}]}]}]}
        self.put(text=json.dumps(document))
        c = self.run_import()["candidates"][0]
        self.assertEqual(c["signature"], "zap|zap-10038|GET|/a|-")
        self.assertNotIn("parameter", c["location"])
        self.assertNotIn("None", json.dumps(c))

    def test_the_invocation_holds_names_only(self):
        self.put()
        (self.folder / "invocation.json").write_text(json.dumps({
            "schema": "x", "tool": "zap", "mode": "full", "target": "http://shop.example.test/", "route": "staging",
            "role": "alice", "openapi": None, "ajax": False, "minutes": 10, "token": TOKEN, "note": "x" * 5}))
        c = self.run_import()["candidates"][0]
        self.assertEqual(c["invocation"], {"tool": "zap", "mode": "full", "target": "http://shop.example.test/",
                                           "route": "staging", "role": "alice", "openapi": None, "ajax": False, "minutes": 10})
        self.assertNotIn(TOKEN, json.dumps(c))
        (self.folder / "invocation.json").write_text("[1,2")
        self.assertEqual(self.run_import()["candidates"][0]["invocation"], {})

    def test_the_tool_is_the_argument_and_nothing_else(self):
        self.put()
        with self.assertRaises(ValueError):
            dast_import.candidates("nikto", self.folder, run_dir=self.run_dir)
        with self.assertRaises(ValueError):
            dast_import.count_results("nikto", self.folder)

    def test_a_folder_outside_the_runs_dast_folder_is_refused(self):
        self.put()
        other = self.run_dir / "api" / "zap"
        other.mkdir(parents=True)
        shutil.copyfile(str(ZAP / "report.json"), str(other / "report.json"))
        with self.assertRaises(ValueError):
            self.run_import(other)
        outside = make_project(self, {"report.json": (ZAP / "report.json").read_text()})
        with self.assertRaises(ValueError):
            self.run_import(outside)
        link = self.run_dir / "dast" / "zap" / "2"
        link.symlink_to(outside)
        with self.assertRaises(ValueError):
            self.run_import(link)

    def test_count_results_counts_alert_instances(self):
        self.put()
        self.assertEqual(dast_import.count_results("zap", self.folder), 11)
        with self.assertRaises(ValueError):
            dast_import.count_results("zap", self.run_dir)
        self.put(text="[1]")
        with self.assertRaises(ValueError):
            dast_import.count_results("zap", self.folder)


class Sarif(Project):
    def test_the_sarif_report_is_read_when_the_json_report_is_not(self):
        self.put("report.sarif.json")
        result = self.run_import()
        self.assertEqual((result["files"], result["skipped"]), (1, 1))                    # the rule `abc` is not a ZAP rule id
        got = self.by_oracle(result)
        self.assertEqual(sorted(got), ["zap-10038", "zap-10049", "zap-40012"])
        xss = got["zap-40012"][0]
        self.assertEqual((xss["severity"], xss["cwe"], xss["route"]), ("high", "CWE-79", "GET /search"))
        self.assertEqual(got["zap-10038"][0]["severity"], "medium")
        self.assertEqual(got["zap-10049"][0]["severity"], "low")
        self.assertNotIn("cwe", got["zap-10049"][0])
        self.assertEqual(xss["id"], "DAST-" + sha16("zap|zap-40012|GET|/search|")[:8])

    def test_the_sarif_evidence_keeps_names_and_status_but_no_value(self):
        self.put("report.sarif.json")
        result = self.run_import()
        xss = self.by_oracle(result)["zap-40012"][0]
        path = self.run_dir / xss["evidence"][0]
        text = path.read_text()
        for secret in (TOKEN, "demo-session-value", "Bearer"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, json.dumps(result))
        document = json.loads(text)
        self.assertEqual(document["request"]["line"], "GET /search?q=zapprobe&access_token=*** HTTP/1.1")
        self.assertIn("authorization", document["request"]["header_names"])
        self.assertIn("Set-Cookie", document["response"]["header_names"])
        self.assertEqual(document["response"]["status"], 200)
        self.assertIn("zapprobe", document["response"]["excerpt"])
        self.assertNotIn(TOKEN, document["response"]["excerpt"])

    def test_the_json_report_wins_when_both_are_there(self):
        self.put()
        self.put("report.sarif.json")
        result = self.run_import()
        self.assertEqual(result["files"], 1)
        self.assertEqual(len(result["candidates"]), 6)
        self.put(text="not json")
        result = self.run_import()                                            # the broken JSON is skipped, the SARIF report is read
        self.assertEqual((result["files"], len(result["candidates"])), (1, 3))
        self.assertGreaterEqual(result["skipped"], 2)

    def test_a_sarif_report_that_is_not_one_is_skipped(self):
        self.put("report.sarif.json", text=json.dumps({"runs": "x"}))
        self.assertEqual(self.run_import()["files"], 0)
        self.put("report.sarif.json", text=json.dumps({"runs": [{"results": [{"ruleId": "10038", "webRequest": {"method": "TRACE"}}]}]}))
        result = self.run_import()
        self.assertEqual((result["candidates"], result["skipped"]), ([], 1))
        self.put("report.sarif.json", text=json.dumps({"runs": [{"results": [{"ruleId": "10038", "level": "note", "locations": [
            {"physicalLocation": {"artifactLocation": {"uri": "http://shop.example.test/x"}}}]}]}]}))
        result = self.run_import()
        self.assertEqual(len(result["candidates"]), 1)                        # the location alone is enough for a candidate
        self.assertIn("no request or response", json.loads((self.run_dir / result["candidates"][0]["evidence"][0]).read_text())["note"])


class RecordedReports(Project):
    """The reports a real ZAP 2.17.1 wrote for a baseline plan against a demo app, as `record.py` rewrote them."""

    def test_the_recorded_json_report_gives_masked_candidates(self):
        self.put("report.json", source=LIVE / "report.json")
        result = self.run_import()
        self.assertEqual(result["files"], 1)
        self.assertGreaterEqual(len(result["candidates"]), 3)
        for c in result["candidates"]:
            self.assertRegex(c["oracle"], r"^zap-[0-9]+$")
            self.assertIn(c["severity"], findings.SEVERITIES)
            with secrets_scrub.active(self.root):
                findings.normalize(findings.from_candidate(c, confidence="high", oracle_level=1, reproductions=2, attempts=2))
            document = json.loads((self.run_dir / c["evidence"][0]).read_text())
            self.assertEqual(document["request"]["line"].split(" ")[0], c["location"]["method"])
            self.assertIn("header_names", document["response"])
            self.assertLessEqual(len(document["response"]["excerpt"]), dast_import.EXCERPT_CHARS)
        self.assertEqual(dast_import.count_results("zap", self.folder), sum(
            len(a["instances"]) for s in json.loads((LIVE / "report.json").read_text())["site"] for a in s["alerts"]))

    def test_the_recorded_full_scan_report_gives_masked_candidates(self):                   # task 16, live: a 7.5 minute active scan
        self.put("report.json", source=LIVE / "report-full.json")
        result = self.run_import()
        self.assertGreaterEqual(len(result["candidates"]), 3)
        for c in result["candidates"]:
            self.assertRegex(c["oracle"], r"^zap-[0-9]+$")
            document = json.loads((self.run_dir / c["evidence"][0]).read_text())
            self.assertIn("header_names", document["response"])

    def test_the_recorded_sarif_report_gives_the_same_rules(self):
        self.put("report.json", source=LIVE / "report.json")
        from_json = {c["oracle"] for c in self.run_import()["candidates"]}
        (self.folder / "report.json").unlink()
        self.put("report.sarif.json", source=LIVE / "report.sarif.json")
        result = self.run_import()
        self.assertEqual(result["files"], 1)
        from_sarif = {c["oracle"] for c in result["candidates"]}
        self.assertTrue(from_sarif and from_sarif <= from_json | from_sarif)
        self.assertTrue(from_sarif & from_json)
        for c in result["candidates"]:
            document = json.loads((self.run_dir / c["evidence"][0]).read_text())
            self.assertIn("request", document)
            self.assertIsInstance(document["response"]["status"], int)


class PlanNotes(Project):
    def notes(self):
        with secrets_scrub.active(self.root):
            return dast_import.plan_notes("zap", self.folder)

    def test_the_errors_and_warnings_of_the_plan_are_read_masked_and_bounded(self):
        document = json.loads((ZAP / "report.json").read_text())
        document["afPlanErrors"] = ["Job openapi failed: cannot read the spec", "x" * 5000, TOKEN, 7]
        document["afPlanWarns"] = ["Job spider reached its time limit"] + ["w%d" % n for n in range(40)]
        self.put(text=json.dumps(document))
        notes = self.notes()
        self.assertEqual(notes[0], "error: Job openapi failed: cannot read the spec")
        self.assertEqual(notes[1], "error: " + "x" * 193)
        self.assertEqual(notes[2], "error: ***")
        self.assertIn("warning: Job spider reached its time limit", notes)
        self.assertLessEqual(len(notes), dast_import.MAX_PLAN_NOTES)
        self.assertNotIn(TOKEN, json.dumps(notes))

    def test_the_recorded_replay_of_a_passive_rule_carries_the_unknown_rule_warning(self):         # LEDGER task 8, live in task 16
        """What a real ZAP 2.17.1 wrote for a replay plan that named a passive rule (10038) as an active one."""
        import dast_cmd
        self.put(source=LIVE / "replay-passive.json")
        self.assertEqual(self.notes(), ["warning: Unrecognised active scan rule ID for job activeScan : 10038"])
        with secrets_scrub.active(self.root):
            # plan 6, T4 (gap 83): a passive rule is replayed with a passive plan now, so this warning means the replay did not run the rule
            self.assertEqual(len(dast_cmd.zap_plan_reasons(self.folder, "10038")), 1)
            self.assertIn("does not know rule 10038 as an active scan rule", dast_cmd.zap_plan_reasons(self.folder, "10038")[0])
            self.assertIn("warned in its plan", dast_cmd.zap_plan_reasons(self.folder, "40014")[0])           # a warning about another rule says what it is

    def test_a_report_without_notes_or_without_a_report_has_none(self):
        self.put()
        self.assertEqual(self.notes(), [])
        (self.folder / "report.json").unlink()
        self.assertEqual(self.notes(), [])
        self.put(text="not json")
        self.assertEqual(self.notes(), [])
        with self.assertRaises(ValueError):
            dast_import.plan_notes("nikto", self.folder)


class Evidence(Project):
    def evidence_of(self, candidate):
        self.assertEqual(len(candidate["evidence"]), 1)
        path = self.run_dir / candidate["evidence"][0]
        self.assertTrue(path.is_file(), path)
        return path, json.loads(path.read_text())

    def test_each_candidate_has_one_evidence_file_named_by_its_signature(self):
        self.put()
        for c in self.run_import()["candidates"]:
            path, document = self.evidence_of(c)
            key = "|".join(("zap", c["oracle"], c["route"].replace(" ", "|", 1), c["location"].get("parameter", "")))
            self.assertEqual(c["evidence"], ["evidence/dast/zap/%s.json" % sha16(key)])
            self.assertEqual(c["id"], "DAST-" + sha16(key)[:8])                        # the same string names both
            self.assertRegex(c["evidence"][0], findings.EVIDENCE_RE.pattern)
            self.assertEqual((document["tool"], document["oracle"], document["route"]), ("zap", c["oracle"], c["route"]))
        self.assertEqual(len(list((self.run_dir / "evidence/dast/zap").iterdir())), 6)

    def test_zap_evidence_carries_no_secret(self):                                    # Review Focus 2
        self.put()
        result = self.run_import()
        xss = self.by_oracle(result)["zap-40012"][0]
        path, document = self.evidence_of(xss)
        text = path.read_text()
        for secret in (TOKEN, "demo-session-value", "Bearer"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(document["request"]["line"], "GET /search?q=zapprobe&access_token=*** HTTP/1.1")
        self.assertIn("authorization", document["request"]["header_names"])             # names, never values
        self.assertIn("cookie", document["request"]["header_names"])
        self.assertIn("Set-Cookie", document["response"]["header_names"])
        self.assertEqual(document["response"]["status"], 200)
        self.assertIn("***", document["response"]["excerpt"])                           # what the target echoed
        self.assertIn("zapprobe", document["response"]["excerpt"])
        self.assertEqual(document["match"], "zapprobe")
        self.assertEqual(document["param"], "q")
        for key in ("requestheader", "request-header", "requestbody", "request-body", "response-body"):
            self.assertNotIn(key, text)
        self.assertEqual(xss["location"]["uri"], "http://shop.example.test/search?q=zapprobe&access_token=***")

    def test_two_requests_that_differ_only_where_the_signature_is_cut_keep_their_own_evidence(self):     # fix round 1, item 5
        long_a = "/p/" + "a" * 210 + "X"
        long_b = "/p/" + "a" * 210 + "Y"
        document = {"site": [{"alerts": [{"pluginid": "10038", "alert": "A", "riskcode": "1", "instances": [
            {"uri": "http://shop.example.test" + path, "method": "GET", "request-header": "GET http://shop.example.test%s HTTP/1.1\r\n" % path,
             "response-header": "HTTP/1.1 200 OK\r\n", "response-body": "body of " + path[-3:]}
            for path in (long_a, long_b, "/x|y", "/x_y")]}]}]}
        self.put(text=json.dumps(document))
        result = self.run_import()
        self.assertEqual(len(result["candidates"]), 4)                         # four different requests, four candidates
        self.assertEqual(len({c["id"] for c in result["candidates"]}), 4)
        self.assertEqual(len({c["evidence"][0] for c in result["candidates"]}), 4)
        self.assertEqual(len({c["signature"] for c in result["candidates"]}), 4)   # a finding's fingerprint follows it
        for c in result["candidates"]:
            evidence = json.loads((self.run_dir / c["evidence"][0]).read_text())
            self.assertEqual(evidence["uri"], c["location"]["uri"])            # a candidate points at the evidence of its own request
            self.assertEqual(c["evidence"][0], "evidence/dast/zap/%s.json" % sha16(
                "zap|%s|GET|%s|%s" % (c["oracle"], c["route"].split(" ", 1)[1], "")))
        self.assertEqual(len(list((self.run_dir / "evidence/dast/zap").iterdir())), 4)

    def test_a_response_excerpt_is_cut_at_two_thousand_characters_after_masking(self):
        document = json.loads((ZAP / "report.json").read_text())
        instance = document["site"][0]["alerts"][0]["instances"][0]
        instance["response-body"] = "x" * 1990 + TOKEN + "y" * 5000          # the value straddles the cut
        self.put(text=json.dumps(document))
        _path, evidence = self.evidence_of(self.by_oracle(self.run_import())["zap-40012"][0])
        excerpt = evidence["response"]["excerpt"]
        self.assertLessEqual(len(excerpt), dast_import.EXCERPT_CHARS)
        self.assertNotIn("tok-alice", excerpt)
        self.assertNotIn("alice-example", excerpt)
        self.assertTrue(excerpt.startswith("x" * 1990 + "***"))

    def test_the_request_line_is_masked_even_when_the_report_writes_a_relative_one(self):
        document = json.loads((ZAP / "report.json").read_text())
        instance = document["site"][0]["alerts"][0]["instances"][0]
        instance["request-header"] = "GET /search?q=1&api_key=abcdef0123456789abcdef HTTP/1.1\r\nHost: x\r\n\r\n"
        self.put(text=json.dumps(document))
        _path, evidence = self.evidence_of(self.by_oracle(self.run_import())["zap-40012"][0])
        self.assertEqual(evidence["request"]["line"], "GET /search?q=1&api_key=*** HTTP/1.1")
        instance["request-header"] = ""
        self.put(text=json.dumps(document))
        _path, evidence = self.evidence_of(self.by_oracle(self.run_import())["zap-40012"][0])
        self.assertTrue(evidence["request"]["line"].startswith("GET /search?q=zapprobe&access_token=***"))

    def test_the_spelling_without_a_hyphen_is_read_too(self):
        document = json.loads((ZAP / "report.json").read_text())
        instance = document["site"][0]["alerts"][0]["instances"][0]
        for key in ("request-header", "request-body", "response-header", "response-body"):
            instance[key.replace("-", "")] = instance.pop(key)
        self.put(text=json.dumps(document))
        _path, evidence = self.evidence_of(self.by_oracle(self.run_import())["zap-40012"][0])
        self.assertEqual(evidence["request"]["line"], "GET /search?q=zapprobe&access_token=*** HTTP/1.1")
        self.assertIn("zapprobe", evidence["response"]["excerpt"])
        self.assertNotIn(TOKEN, json.dumps(evidence))

    def test_an_instance_without_a_message_says_so_and_has_no_request(self):
        document = json.loads((ZAP / "report.json").read_text())
        instance = document["site"][0]["alerts"][0]["instances"][0]
        for key in ("request-header", "request-body", "response-header", "response-body"):
            del instance[key]
        self.put(text=json.dumps(document))
        _path, evidence = self.evidence_of(self.by_oracle(self.run_import())["zap-40012"][0])
        self.assertNotIn("request", evidence)
        self.assertIn("no request or response", evidence["note"])

    def test_no_evidence_is_written_for_a_candidate_that_is_dropped(self):
        document = json.loads((ZAP / "report.json").read_text())
        document["site"][0]["alerts"] = document["site"][0]["alerts"][-2:]            # the two broken alerts only
        self.put(text=json.dumps(document))
        result = self.run_import()
        self.assertEqual(result["candidates"], [])
        self.assertFalse((self.run_dir / "evidence").exists())

    def test_a_secret_in_the_alert_text_is_masked_in_the_candidate(self):
        document = json.loads((ZAP / "report.json").read_text())
        alert = document["site"][0]["alerts"][0]
        alert["alert"] = "Leak of " + TOKEN
        alert["instances"][0]["otherinfo"] = "password=hunter2-example found; " + TOKEN
        self.put(text=json.dumps(document))
        result = self.run_import()
        text = json.dumps(result) + "".join(p.read_text() for p in (self.run_dir / "evidence/dast/zap").iterdir())
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("hunter2-example", text)


class Hostile(Project):
    def test_hostile_zap_report_is_bounded(self):
        # 100 MB: refused without being parsed
        big = self.folder / "report.json"
        with open(str(big), "wb") as handle:
            handle.truncate(100 * 1024 * 1024)
        result = self.run_import()
        self.assertEqual((result["candidates"], result["files"]), ([], 0))
        self.assertGreaterEqual(result["skipped"], 1)
        # deep nesting
        self.put(text="[" * 5000 + "]" * 5000)
        self.assertEqual(self.run_import()["files"], 0)
        self.put(text='{"site":' * 200 + "[]" + "}" * 200)
        self.assertEqual(self.run_import()["files"], 0)
        # invalid UTF-8, NaN, not an object, not JSON, empty
        for data in (b'{"site":[{"alerts":[{"pluginid":"1","alert":"\xff\xfe"}]}]}', b'{"site": NaN}', b"[1,2,3]", b"not json", b""):
            (self.folder / "report.json").write_bytes(data)
            result = self.run_import()
            self.assertEqual((result["candidates"], result["files"]), ([], 0), data)
        # a link or a folder under the name of the report is not read
        (self.folder / "report.json").unlink()
        (self.folder / "real.json").write_text((ZAP / "report.json").read_text())
        (self.folder / "report.json").symlink_to(self.folder / "real.json")
        self.assertEqual(self.run_import()["files"], 0)
        (self.folder / "report.json").unlink()
        (self.folder / "report.json").mkdir()
        self.assertEqual(self.run_import()["files"], 0)

    def test_a_flood_of_alerts_and_instances_is_capped(self):
        lowered_caps(self)
        alerts = [{"pluginid": "10038", "alert": "A%d" % n, "riskcode": "1", "confidence": "2", "cweid": "1",
                   "instances": [{"uri": "http://shop.example.test/p%d" % n, "method": "GET"}]} for n in range(dast_import.LIMITS["alerts"] + 50)]
        self.put(text=json.dumps({"site": [{"alerts": alerts}]}))
        result = self.run_import()
        self.assertGreaterEqual(result["over_limit"], 50)
        self.assertLessEqual(len(result["candidates"]), dast_import.MAX_CANDIDATES)
        many = [{"uri": "http://shop.example.test/q%d/%d" % (n, n), "method": "GET"} for n in range(dast_import.LIMITS["instances"] + 30)]
        self.put(text=json.dumps({"site": [{"alerts": [{"pluginid": "10038", "alert": "A", "riskcode": "1", "instances": many}]}]}))
        result = self.run_import()
        self.assertEqual(result["over_limit"], 30)
        self.assertLessEqual(len(result["candidates"]), dast_import.LIMITS["instances"])

    def test_hostile_text_never_reaches_a_name_or_a_path(self):
        document = {"site": [{"alerts": [{"pluginid": "10038", "alert": "A\n\x1b[31mred", "riskcode": "1", "instances": [
            {"uri": "http://shop.example.test/../../etc/x", "method": "GET", "param": "p\nq"},
            {"uri": "http://u:pw@shop.example.test/", "method": "GET"},
            {"uri": "http://shop.example.test/%s" % ("a" * 3000), "method": "GET"},
            {"uri": "javascript:alert(1)", "method": "GET"},
            {"uri": "http://shop.example.test/ok", "method": "get", "param": "../../../x"}]}]}]}
        self.put(text=json.dumps(document))
        result = self.run_import()
        for c in result["candidates"]:
            self.assertNotIn("\n", c["title"])
            self.assertNotIn("..", c["evidence"][0])
            self.assertNotIn("u:pw", json.dumps(c))
            self.assertRegex(c["evidence"][0], r"^evidence/dast/zap/[0-9a-f]{16}\.json$")
        written = sorted(p.name for p in (self.run_dir / "evidence/dast/zap").iterdir()) if (self.run_dir / "evidence").exists() else []
        for name in written:
            self.assertRegex(name, r"^[0-9a-f]{16}\.json$")
        self.assertEqual(len(written), len(result["candidates"]))
        self.assertGreaterEqual(result["skipped"], 3)


class CommandLine(Project):
    def cli(self, *args):
        return run_py(DESTINATION, "--root", str(self.root), *args, cwd=self.root, env={"DEEP_QA_ALICE_TOKEN": TOKEN})

    def test_the_command_writes_the_candidates_file_that_findings_reads(self):
        self.put()
        done = self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", str(self.folder))
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = json.loads(done.stdout)
        out = self.run_dir / "candidates" / "dast-zap.json"
        self.assertEqual(summary["out"], str(out))
        self.assertEqual((summary["candidates"], summary["skipped"], summary["files"]), (6, 3, 1))
        listed = json.loads(out.read_text())
        cid = listed["candidates"][0]["id"]
        self.assertEqual(findings.find_candidate(self.run_dir, cid)["id"], cid)
        self.assertNotIn(TOKEN, out.read_text())

    def zap_alerts(self, *alerts):
        """A demo ZAP report: each of `alerts` is `(plugin id, [route paths])`."""
        rows = [{"pluginid": plugin, "alertRef": plugin + "-1", "alert": "Demo alert %s" % plugin, "name": "Demo alert %s" % plugin, "riskcode": "1", "confidence": "2",
                 "instances": [{"id": str(n), "uri": "http://shop.example.test" + path, "method": "GET", "param": "", "evidence": "", "otherinfo": ""} for n, path in enumerate(paths)]}
                for plugin, paths in alerts]
        return json.dumps({"@programName": "ZAP", "site": [{"@name": "http://shop.example.test", "alerts": rows}]})

    def test_the_summary_counts_candidates_by_rule(self):
        self.put(text=self.zap_alerts(("10038", ["/a", "/b", "/c"]), ("10096", ["/d"])))
        done = self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", str(self.folder))
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = json.loads(done.stdout)
        self.assertEqual(summary["candidates"], 4)
        self.assertEqual(summary["by_rule"], {"zap-10038": 3, "zap-10096": 1})
        self.assertEqual(summary["by_rule_more"], 0)
        self.assertEqual(list(summary["by_rule"]), ["zap-10038", "zap-10096"])                  # the largest first

    def test_the_summary_keeps_the_ten_largest_rules_and_counts_the_rest(self):
        alerts = [("1%04d" % n, ["/p%d" % i for i in range(n + 1)]) for n in range(12)]       # rule n has n + 1 candidates
        self.put(text=self.zap_alerts(*alerts))
        summary = json.loads(self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", str(self.folder)).stdout)
        self.assertEqual(len(summary["by_rule"]), 10)
        self.assertEqual(summary["by_rule"]["zap-10011"], 12)
        self.assertNotIn("zap-10000", summary["by_rule"])
        self.assertEqual(summary["by_rule_more"], 2)

    def test_the_summary_repeats_a_cut_scan_and_says_nothing_of_a_folder_without_a_status(self):          # plan 6, T4 (63)
        self.put()
        done = self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", str(self.folder))
        self.assertNotIn("complete", json.loads(done.stdout))                      # an older run folder has no scan status: nothing is claimed
        state = {"schema": "deep-qa/scan-status@1", "complete": False, "cut_by": "max-minutes", "phases_timed": 4,
                 "cut": [{"phase": "active", "used_minutes": 21.0, "cap_minutes": 21}]}
        (self.folder / "scan-status.json").write_text(json.dumps(state))
        done = self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", str(self.folder))
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = json.loads(done.stdout)
        self.assertEqual((summary["complete"], summary["cut_by"]), (False, "max-minutes"))
        self.assertEqual(summary["cut"], state["cut"])
        self.assertIn("not complete", done.stderr)
        listed = json.loads((self.run_dir / "candidates" / "dast-zap.json").read_text())
        self.assertEqual(listed["scan"]["complete"], False)
        (self.folder / "scan-status.json").write_text(json.dumps({**state, "complete": True, "cut_by": None, "cut": []}))
        done = self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", str(self.folder))
        self.assertEqual((json.loads(done.stdout)["complete"], "not complete" in done.stderr), (True, False))
        (self.folder / "scan-status.json").write_text(json.dumps({**state, "complete": None, "cut_by": None, "cut": [], "unverified": "no job time in the log"}))
        done = self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", str(self.folder))
        summary = json.loads(done.stdout)                                           # not proven is repeated as it is, never as a pass
        self.assertEqual((summary["complete"], summary["unverified"]), (None, "no job time in the log"))
        self.assertIn("not verified", done.stderr)
        (self.folder / "scan-status.json").write_text("{not json")                  # a damaged status is not trusted and not fatal
        done = self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", str(self.folder))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("complete", json.loads(done.stdout))

    def test_a_relative_folder_and_a_confined_out(self):
        self.put()
        rel = os.path.relpath(str(self.folder), str(self.root))
        done = self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", rel, "--out", str(self.run_dir / "verify" / "z.json"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue((self.run_dir / "verify" / "z.json").is_file())
        for out in (str(self.root / "elsewhere.json"), str(self.run_dir / "ledger.jsonl"), str(self.run_dir / "env.json")):
            self.assertEqual(self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", rel, "--out", out).returncode, 2, out)

    def test_no_report_is_exit_5_and_a_bad_run_or_tool_is_exit_2(self):
        done = self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", str(self.folder))
        self.assertEqual(done.returncode, 5)
        self.assertIn("did not report is not a pass", done.stderr)
        self.assertEqual(self.cli("candidates", "--run", "20260101-000000-ffff", "--tool", "zap", "--dir", str(self.folder)).returncode, 2)
        self.assertEqual(self.cli("candidates", "--run", RUN, "--tool", "sqlmap", "--dir", str(self.folder)).returncode, 2)
        self.assertEqual(self.cli("candidates", "--run", RUN, "--tool", "zap", "--dir", str(self.run_dir / "api")).returncode, 2)


def record(**changes):
    """One result line of Nuclei's `-jsonl` output, with demo values; `changes` replace top-level keys."""
    base = {"template-id": "reflected-xss", "info": {"name": "Reflected XSS", "severity": "medium",
                                                     "classification": {"cwe-id": ["cwe-79"]}},
            "type": "http", "host": "http://shop.example.test", "matched-at": "http://shop.example.test/search?q=probe",
            "request": "GET /search?q=probe HTTP/1.1\r\nHost: shop.example.test\r\n\r\n",
            "response": "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\nprobe", "fuzzing_method": "GET",
            "fuzzing_parameter": "q", "fuzzing_position": "query", "matcher-status": True}
    base.update(changes)
    return base


class NucleiProject(Project):
    def setUp(self):
        super().setUp()
        self.folder = self.run_dir / "dast/nuclei/1"
        self.folder.mkdir(parents=True)

    def put_lines(self, *items):
        text = "\n".join(i if isinstance(i, str) else json.dumps(i) for i in items) + "\n"
        (self.folder / "nuclei.jsonl").write_text(text, encoding="utf-8")

    def run_import(self, folder=None):
        return dast_import.candidates("nuclei", folder or self.folder, run_dir=self.run_dir)

    def put(self, name="nuclei.jsonl", source=None):
        shutil.copyfile(str(source or NUCLEI / "out.jsonl"), str(self.folder / name))


class NucleiCandidates(NucleiProject):
    def test_one_candidate_per_template_method_route_and_parameter(self):
        self.put()
        result = self.run_import()
        self.assertEqual((result["files"], result["skipped"], result["over_limit"]), (1, 0, 0))
        self.assertEqual(sorted((c["oracle"], c["route"]) for c in result["candidates"]),
                         [("nuclei-error-based-sqli", "POST /api/login"), ("nuclei-missing-request", "GET /"),
                          ("nuclei-open-redirect", "GET /redirect"), ("nuclei-reflected-xss", "GET /search")])    # two payloads, one candidate
        order = [c["severity"] for c in result["candidates"]]
        self.assertEqual(order, sorted(order, key=findings.SEVERITIES.index))                                    # the most severe first

    def test_ids_come_from_tool_oracle_method_route_and_parameter(self):
        self.put()
        xss = next(c for c in self.run_import()["candidates"] if c["oracle"] == "nuclei-reflected-xss")
        self.assertEqual(xss["id"], "DAST-" + sha16("nuclei|nuclei-reflected-xss|GET|/search|q")[:8])
        self.assertEqual(xss["signature"], "nuclei|nuclei-reflected-xss|GET|/search|q")
        self.assertRegex(xss["id"], r"^DAST-[0-9a-f]{8}$")
        self.assertEqual([c["id"] for c in self.run_import()["candidates"]], [c["id"] for c in self.run_import()["candidates"]])
        self.assertEqual(len({c["id"] for c in self.run_import()["candidates"]}), 4)

    def test_severity_cwe_and_oracle_come_from_the_result(self):
        self.put()
        got = {c["oracle"]: c for c in self.run_import()["candidates"]}
        self.assertEqual((got["nuclei-reflected-xss"]["severity"], got["nuclei-reflected-xss"]["cwe"]), ("medium", "CWE-79"))
        self.assertEqual((got["nuclei-error-based-sqli"]["severity"], got["nuclei-error-based-sqli"]["cwe"]), ("high", "CWE-89"))
        self.assertEqual(got["nuclei-open-redirect"]["severity"], "low")
        self.assertNotIn("cwe", got["nuclei-open-redirect"])
        self.assertEqual(got["nuclei-missing-request"]["severity"], "info")
        self.assertEqual(got["nuclei-error-based-sqli"]["rule_id"], "nuclei-error-based-sqli")
        self.assertEqual(got["nuclei-error-based-sqli"]["location"]["parameter"], "email")
        self.assertEqual(got["nuclei-error-based-sqli"]["location"]["method"], "POST")

    def test_the_oracle_is_the_template_id_kept_to_the_id_alphabet_and_to_63_characters(self):
        def tag(template_id):
            return "-" + sha16(template_id)[:6]
        cases = {"CVE-2024-0001": "nuclei-cve-2024-0001",                                    # case alone is no rewrite: the readable form stays
                 "reflected-xss": "nuclei-reflected-xss",
                 "Dast_Xss.Reflected": "nuclei-dast-xss-reflected" + tag("Dast_Xss.Reflected")}
        self.put_lines(*[record(**{"template-id": tid, "matched-at": "http://shop.example.test/p%d" % n}) for n, tid in enumerate(cases)])
        found = sorted(c["oracle"] for c in self.run_import()["candidates"])
        self.assertEqual(found, sorted(cases.values()))
        long_id = "a" * 80
        self.put_lines(record(**{"template-id": long_id}))
        cut = self.run_import()["candidates"][0]["oracle"]
        self.assertEqual(cut, ("nuclei-" + "a" * 80)[:63 - 7] + tag(long_id))
        for oracle in found + [cut]:
            self.assertRegex(oracle, r"^[a-z0-9][a-z0-9-]{0,62}$")
            self.assertLessEqual(len(oracle), 63)
        self.assertEqual(len(cut), 63)
        self.assertFalse(any(o.endswith("-") for o in found + [cut]))
        self.put_lines(record(**{"template-id": "---"}), record(**{"template-id": ""}), record(**{"template-id": 7}))
        self.assertEqual(self.run_import()["candidates"], [])

    def test_two_template_ids_that_normalise_alike_are_two_candidates_with_their_own_evidence(self):      # fix round 1, item 6
        same_route = {"matched-at": "http://shop.example.test/search?q=x"}
        self.put_lines(record(**{"template-id": "sqli.error", **same_route}), record(**{"template-id": "sqli-error", **same_route}),
                       record(**{"template-id": "sqli_error", **same_route}))
        result = self.run_import()
        self.assertEqual(len(result["candidates"]), 3)
        self.assertEqual(len({c["oracle"] for c in result["candidates"]}), 3)
        self.assertEqual(len({c["id"] for c in result["candidates"]}), 3)
        self.assertEqual(len({c["evidence"][0] for c in result["candidates"]}), 3)
        self.assertEqual(len(list((self.run_dir / "evidence/dast/nuclei").iterdir())), 3)
        self.assertIn("nuclei-sqli-error", {c["oracle"] for c in result["candidates"]})                   # the one that was not rewritten

    def test_two_long_template_ids_that_share_their_first_56_characters_stay_apart(self):
        head = "x" * 60
        self.put_lines(record(**{"template-id": head + "-one", "matched-at": "http://shop.example.test/a"}),
                       record(**{"template-id": head + "-two", "matched-at": "http://shop.example.test/a"}))
        result = self.run_import()
        self.assertEqual(len(result["candidates"]), 2)
        self.assertEqual(len({c["oracle"] for c in result["candidates"]}), 2)
        self.assertEqual(len({c["evidence"][0] for c in result["candidates"]}), 2)
        self.assertTrue(all(len(c["oracle"]) <= 63 for c in result["candidates"]))

    def test_every_candidate_is_a_finding_that_findings_accepts_once_confirmed(self):
        self.put()
        for c in self.run_import()["candidates"]:
            self.assertEqual((c["surface"], c["kind"], c["oracle_level"], c["tool"]), ("security", "security", 1, "nuclei"))
            self.assertEqual(c["reproductions"], {"passed": 1, "attempts": 1})
            with secrets_scrub.active(self.root):
                finding = findings.normalize(findings.from_candidate(c, confidence="high", oracle_level=1, reproductions=2, attempts=2))
            self.assertTrue(findings.is_confirmed(finding), c["id"])
            self.assertEqual(c["location"]["method"], c["route"].split(" ")[0])
            self.assertTrue(c["location"]["uri"].startswith("http://shop.example.test/"))

    def test_the_method_is_the_one_of_the_request_that_was_sent(self):
        self.put_lines(record(request="PUT /search?q=probe HTTP/1.1\r\nHost: x\r\n\r\n", fuzzing_method="GET"),
                       record(request="", fuzzing_method="DELETE", **{"matched-at": "http://shop.example.test/d"}),
                       record(request=None, response=None, fuzzing_method=None, **{"matched-at": "http://shop.example.test/e"}),
                       record(request="BREW /p HTTP/1.1\r\n\r\n", **{"matched-at": "http://shop.example.test/f"}))
        got = sorted(c["route"] for c in self.run_import()["candidates"])
        self.assertEqual(got, ["DELETE /d", "GET /e", "PUT /search"])                    # a method that is no HTTP method is skipped

    def test_a_result_without_a_usable_url_severity_or_type_is_skipped_and_counted(self):
        self.put_lines(record(), record(**{"matched-at": "javascript:alert(1)"}), record(**{"matched-at": "http://u:p@shop.example.test/"}),
                       record(info={"name": "x", "severity": "unknown"}), record(info={"name": "x", "severity": "weird"}),
                       record(info=None), record(type="dns", **{"template-id": "dns-one"}), "not json", "[1,2]", "", record(**{"matched-at": None}))
        result = self.run_import()
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(result["skipped"], 9)

    def test_severity_is_read_in_any_case_and_critical_is_kept(self):
        self.put_lines(record(info={"name": "x", "severity": "CRITICAL"}, **{"matched-at": "http://shop.example.test/c"}))
        self.assertEqual(self.run_import()["candidates"][0]["severity"], "critical")

    def test_the_cwe_is_the_first_valid_one(self):
        for given, want in ((["cwe-79", "cwe-80"], "CWE-79"), ("CWE-89", "CWE-89"), ([89], "CWE-89"), (["nonsense", "cwe-22"], "CWE-22"),
                            ([], None), (None, None), (["cwe-0"], None), ("cwe-9999999", None)):
            self.put_lines(record(info={"name": "x", "severity": "low", "classification": {"cwe-id": given}}))
            got = self.run_import()["candidates"][0].get("cwe")
            self.assertEqual(got, want, given)

    def test_the_invocation_holds_names_only(self):
        (self.folder / "invocation.json").write_text(json.dumps({
            "tool": "nuclei", "mode": "dast", "target": "http://shop.example.test/", "route": "staging", "role": "alice", "input": "list",
            "urls": 3, "minutes": 20, "token": TOKEN, "authorization": "Bearer " + TOKEN, "rate_per_minute": 120}))
        self.put()
        invocation = self.run_import()["candidates"][0]["invocation"]
        self.assertEqual(invocation, {"tool": "nuclei", "mode": "dast", "target": "http://shop.example.test/", "route": "staging",
                                      "role": "alice", "input": "list", "urls": 3, "minutes": 20})
        self.assertNotIn(TOKEN, json.dumps(invocation))

    def test_count_results_counts_result_lines(self):
        self.put()
        self.assertEqual(dast_import.count_results("nuclei", self.folder), 5)
        self.put_lines("not json", record(), "[1]", record(**{"template-id": 3}))
        self.assertEqual(dast_import.count_results("nuclei", self.folder), 1)                    # a line that is no result is not one
        (self.folder / "nuclei.jsonl").write_text("")
        self.assertEqual(dast_import.count_results("nuclei", self.folder), 0)                    # an empty file: it ran and found nothing
        self.assertEqual(self.run_import()["files"], 1)
        (self.folder / "nuclei.jsonl").unlink()
        with self.assertRaises(ValueError):
            dast_import.count_results("nuclei", self.folder)
        self.assertEqual(self.run_import(), {"candidates": [], "skipped": 0, "files": 0, "over_limit": 0})

    def test_the_recorded_live_output_gives_masked_candidates(self):
        for name in ("nuclei.jsonl", "nuclei-role.jsonl"):                 # one run without a role, one with: the same findings
            self.put(source=NUCLEI / "live" / name)
            result = self.run_import()
            self.assertEqual((result["files"], result["skipped"], result["over_limit"]), (1, 0, 0), name)
            self.assertEqual([(c["oracle"], c["severity"], c["route"], c["location"].get("parameter")) for c in result["candidates"]],
                             [("nuclei-sqli-error-based", "critical", "GET /rest/products/search", "q"),
                              ("nuclei-open-redirect", "medium", "GET /redirect", "to")], name)    # two redirect results are one candidate
            for c in result["candidates"]:
                self.assertTrue(c["location"]["uri"].startswith("http://shop.example.test:8080/"), c["location"]["uri"])
                self.assertNotIn("cwe", c)                                       # these templates carry no classification
            self.assertEqual(dast_import.count_results("nuclei", self.folder), 3, name)
            text = json.dumps(result) + "".join(p.read_text() for p in (self.run_dir / "evidence/dast/nuclei").iterdir())
            self.assertNotIn(TOKEN, text)
            sqli = result["candidates"][0]
            document = json.loads((self.run_dir / sqli["evidence"][0]).read_text())
            self.assertEqual(document["request"]["line"], "GET /rest/products/search?q=apple' HTTP/1.1")
            self.assertEqual((document["response"]["status"], document["param"], document["position"]), (500, "q", "query"))
            self.assertIn("SQLITE_ERROR", document["response"]["raw"])
            self.assertLessEqual(len(document["response"]["raw"]), 2000)
            self.assertIn("Host", document["request"]["header_names"])

    def test_the_recorded_role_run_shows_the_header_name_and_never_its_value(self):
        self.put(source=NUCLEI / "live" / "nuclei-role.jsonl")
        sqli = self.run_import()["candidates"][0]
        document = json.loads((self.run_dir / sqli["evidence"][0]).read_text())
        self.assertIn("Authorization", document["request"]["header_names"])
        self.assertIn("Authorization: ***", document["request"]["raw"])
        self.assertNotIn("Bearer", document["request"]["raw"])

    def test_a_plan_has_no_notes_for_nuclei(self):
        self.put()
        self.assertEqual(dast_import.plan_notes("nuclei", self.folder), [])


class NucleiEvidence(NucleiProject):
    def evidence_of(self, candidate):
        self.assertEqual(candidate["evidence"], ["evidence/dast/nuclei/%s.json" % sha16(
            "nuclei|%s|%s|%s|%s" % (candidate["oracle"], candidate["location"]["method"], candidate["route"].split(" ", 1)[1],
                                    candidate["location"].get("parameter", "")))])
        path = self.run_dir / candidate["evidence"][0]
        self.assertTrue(path.is_file(), path)
        return path, json.loads(path.read_text())

    def test_nuclei_raw_request_is_masked(self):                                     # Review Focus 2
        self.put()
        result = self.run_import()
        xss = next(c for c in result["candidates"] if c["oracle"] == "nuclei-reflected-xss")
        path, document = self.evidence_of(xss)
        text = path.read_text()
        for secret in (TOKEN, "demo-session-value", "Bearer tok"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(document["request"]["line"], "GET /search?q=%22%3E%3Cb%3Eprobe HTTP/1.1")
        self.assertIn("Authorization", document["request"]["header_names"])              # names, never values
        self.assertIn("Cookie", document["request"]["header_names"])
        self.assertIn("Set-Cookie", document["response"]["header_names"])
        self.assertEqual(document["response"]["status"], 200)
        self.assertIn("***", document["request"]["raw"])
        self.assertIn("***", document["response"]["raw"])                                # what the target echoed
        self.assertIn("probe", document["request"]["raw"])                               # the payload that showed the issue stays
        self.assertIn("<b>probe", document["response"]["raw"])
        self.assertEqual((document["param"], document["position"], document["match"]), ("q", "query", "<b>probe"))
        for key in ("curl-command", "curl"):
            self.assertNotIn(key, text)                                                  # the curl command line holds the header too
        self.assertEqual(xss["location"]["uri"], "http://shop.example.test/search?q=%22%3E%3Cb%3Eprobe")

    def test_a_request_and_a_response_are_cut_to_two_thousand_characters_after_masking(self):
        cut = 2000
        pad = "a" * (cut - 3)
        record_ = record(request="POST /p HTTP/1.1\r\nHost: x\r\n\r\n" + "b" * 50000,
                         response="HTTP/1.1 200 OK\r\n\r\n" + pad + "Authorization: Bearer " + TOKEN + "\n" + "c" * 9000)
        self.put_lines(record_)
        _path, document = self.evidence_of(self.run_import()["candidates"][0])
        self.assertEqual(len(document["request"]["raw"]), cut)
        self.assertLessEqual(len(document["response"]["raw"]), cut)
        self.assertNotIn(TOKEN[:8], document["response"]["raw"])                         # a value is never cut in half: masked first
        self.put_lines(record(response="HTTP/1.1 200 OK\r\n\r\n" + "x" * (cut - 40) + " token=" + TOKEN + " end"))
        _path, document = self.evidence_of(self.run_import()["candidates"][0])
        self.assertNotIn("tok-ali", document["response"]["raw"])
        self.assertNotIn(TOKEN, document["response"]["raw"])

    def test_a_result_without_raw_messages_says_so(self):
        self.put_lines(record(request=None, response=None))
        _path, document = self.evidence_of(self.run_import()["candidates"][0])
        self.assertNotIn("request", document)
        self.assertIn("no request or response", document["note"])

    def test_a_secret_in_the_result_text_is_masked_in_the_candidate(self):
        self.put_lines(record(info={"name": "Leak of " + TOKEN, "severity": "low"}, **{"matcher-name": "password=hunter2-example " + TOKEN,
                                                                                       "matched-at": "http://shop.example.test/x?access_token=" + TOKEN}))
        result = self.run_import()
        text = json.dumps(result) + "".join(p.read_text() for p in (self.run_dir / "evidence/dast/nuclei").iterdir())
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("hunter2-example", text)

    def test_each_candidate_has_its_own_evidence_file(self):
        self.put()
        files = set()
        for c in self.run_import()["candidates"]:
            path, document = self.evidence_of(c)
            self.assertEqual((document["tool"], document["oracle"], document["route"], document["signature"]),
                             ("nuclei", c["oracle"], c["route"], c["signature"]))
            files.add(path)
        self.assertEqual(len(files), 4)
        self.assertEqual(sorted(p.name for p in (self.run_dir / "evidence/dast/nuclei").iterdir()), sorted(f.name for f in files))

    def test_no_evidence_is_written_for_a_result_that_is_dropped(self):
        self.put_lines(record(info={"name": "x", "severity": "weird"}))
        self.assertEqual(self.run_import()["candidates"], [])
        self.assertFalse((self.run_dir / "evidence").exists())


class NucleiHostile(NucleiProject):
    def test_a_flood_of_results_is_capped(self):
        lowered_caps(self)
        many = [json.dumps(record(**{"matched-at": "http://shop.example.test/p%d" % n})) for n in range(dast_import.LIMITS["alerts"] + 30)]
        self.put_lines(*many)
        result = self.run_import()
        self.assertGreaterEqual(result["over_limit"], 30)
        self.assertLessEqual(len(result["candidates"]), dast_import.MAX_CANDIDATES)

    def test_a_line_that_is_too_long_deep_or_not_utf8_is_skipped(self):
        with mock.patch.dict(dast_import.LIMITS, {"line_bytes": 4000}):
            self.put_lines(record(response="HTTP/1.1 200 OK\r\n\r\n" + "x" * 5000), record(**{"matched-at": "http://shop.example.test/ok"}))
            result = self.run_import()
            self.assertEqual((len(result["candidates"]), result["skipped"]), (1, 1))
        self.put_lines("[" * 100 + "]" * 100, record())
        result = self.run_import()
        self.assertEqual((len(result["candidates"]), result["skipped"]), (1, 1))
        (self.folder / "nuclei.jsonl").write_bytes(b'{"template-id": "\xff"}\n')
        self.assertEqual(self.run_import(), {"candidates": [], "skipped": 1, "files": 0, "over_limit": 0})

    def test_a_link_or_a_folder_is_not_a_report_and_a_big_file_is_refused(self):
        (self.folder / "real.jsonl").write_text(json.dumps(record()) + "\n")
        (self.folder / "nuclei.jsonl").symlink_to(self.folder / "real.jsonl")
        self.assertEqual(self.run_import()["files"], 0)
        with self.assertRaises(ValueError):
            dast_import.count_results("nuclei", self.folder)
        (self.folder / "nuclei.jsonl").unlink()
        (self.folder / "nuclei.jsonl").mkdir()
        self.assertEqual(self.run_import()["files"], 0)
        (self.folder / "nuclei.jsonl").rmdir()
        with mock.patch.dict(dast_import.LIMITS, {"file_bytes": 100}):
            (self.folder / "nuclei.jsonl").write_text(json.dumps(record()) + "\n")
            self.assertEqual(self.run_import()["files"], 0)

    def test_hostile_text_never_reaches_a_name_or_a_path(self):
        self.put_lines(record(**{"template-id": "../../etc/passwd", "matched-at": "http://shop.example.test/../../etc/x",
                                 "fuzzing_parameter": "p\nq"}),
                       record(**{"template-id": "ok", "matched-at": "http://shop.example.test/%s" % ("a" * 3000)}),
                       record(**{"template-id": "ok2", "matched-at": "http://shop.example.test/ok", "fuzzing_parameter": "../../../x",
                                 "info": {"name": "A\n\x1b[31mred", "severity": "low"}}))
        result = self.run_import()
        for c in result["candidates"]:
            self.assertNotIn("\n", c["title"])
            self.assertNotIn("..", c["evidence"][0])
            self.assertRegex(c["evidence"][0], r"^evidence/dast/nuclei/[0-9a-f]{16}\.json$")
            self.assertRegex(c["oracle"], r"^[a-z0-9][a-z0-9-]{0,62}$")
        written = sorted(p.name for p in (self.run_dir / "evidence/dast/nuclei").iterdir())
        self.assertEqual(len(written), len(result["candidates"]))


class NucleiCommandLine(NucleiProject):
    def cli(self, *args):
        return run_py(DESTINATION, "--root", str(self.root), *args, cwd=self.root, env={"DEEP_QA_ALICE_TOKEN": TOKEN})

    def test_the_command_writes_the_candidates_file_that_findings_reads(self):
        self.put()
        done = self.cli("candidates", "--run", RUN, "--tool", "nuclei", "--dir", str(self.folder))
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = json.loads(done.stdout)
        out = self.run_dir / "candidates" / "dast-nuclei.json"
        self.assertEqual((summary["out"], summary["candidates"], summary["skipped"], summary["files"]), (str(out), 4, 0, 1))
        cid = json.loads(out.read_text())["candidates"][0]["id"]
        self.assertEqual(findings.find_candidate(self.run_dir, cid)["id"], cid)
        self.assertNotIn(TOKEN, out.read_text())

    def test_no_output_file_is_exit_5_and_a_folder_of_another_tool_is_not_a_nuclei_folder(self):
        done = self.cli("candidates", "--run", RUN, "--tool", "nuclei", "--dir", str(self.folder))
        self.assertEqual(done.returncode, 5)
        self.assertIn("did not report is not a pass", done.stderr)
        self.assertEqual(self.cli("candidates", "--run", RUN, "--tool", "nuclei", "--dir", str(self.run_dir / "api")).returncode, 2)


class DalfoxProject(Project):
    def setUp(self):
        super().setUp()
        self.folder = self.run_dir / "dast/dalfox/1"
        self.folder.mkdir(parents=True)

    def put(self, name="dalfox.json", source=None):
        shutil.copyfile(str(source or DALFOX / "out.json"), str(self.folder / name))

    def put_findings(self, *items, meta=None):
        document = {"findings": list(items), "meta": meta or {"incomplete": False, "failed_requests": 0}}
        (self.folder / "dalfox.json").write_text(json.dumps(document), encoding="utf-8")

    def run_import(self, folder=None, **kw):
        return dast_import.candidates("dalfox", folder or self.folder, run_dir=self.run_dir, **kw)


def verified(**changes):
    """One verified (`V`) finding of dalfox's JSON report, with demo values; `changes` replace keys."""
    base = {"type": "V", "method": "GET", "param": "q", "data": "http://shop.example.test/search?q=%22%3E%3Cb%3Eprobe",
            "payload": "\"><b>probe", "severity": "High", "cwe": "CWE-79", "location": "Query", "inject_type": "inHTML",
            "evidence": "DOM verification successful for param q (DOM marker)", "detection_method": "reflection"}
    base.update(changes)
    return base


class DalfoxCandidates(DalfoxProject):
    def test_a_verified_finding_is_one_candidate_per_method_route_and_parameter(self):
        self.put()
        result = self.run_import()
        self.assertEqual((result["files"], result["over_limit"]), (1, 0))
        self.assertEqual(sorted((c["oracle"], c["route"], c["location"].get("parameter")) for c in result["candidates"]),
                         [("dalfox-xss", "GET /search", "q"), ("dalfox-xss", "POST /comment", "body")])      # two payloads on q: one candidate
        for c in result["candidates"]:
            self.assertEqual((c["tool"], c["surface"], c["kind"], c["oracle_level"], c["cwe"], c["severity"]),
                             ("dalfox", "security", "security", 1, "CWE-79", "high"))
            self.assertEqual(c["reproductions"], {"passed": 1, "attempts": 1})
            self.assertRegex(c["id"], r"^DAST-[0-9a-f]{8}$")

    def test_only_verified_findings_are_candidates_and_the_rest_is_counted(self):
        # a reflected payload (R), an AST flow (A) and an informational line (I) are not an exploit: no exploit, no report
        self.put()
        result = self.run_import()
        self.assertEqual(result["skipped"], 3)
        self.assertEqual(sorted(c["location"]["parameter"] for c in result["candidates"]), ["body", "q"])
        self.assertEqual(dast_import.count_results("dalfox", self.folder), 6)               # the ledger's `results` counts every finding

    def test_ids_come_from_tool_oracle_method_route_and_parameter(self):
        self.put()
        xss = next(c for c in self.run_import()["candidates"] if c["route"] == "GET /search")
        self.assertEqual(xss["id"], "DAST-" + sha16("dalfox|dalfox-xss|GET|/search|q")[:8])

    def test_every_candidate_is_a_finding_that_findings_accepts_once_confirmed(self):
        self.put()
        for c in self.run_import()["candidates"]:
            with secrets_scrub.active(self.root):
                twice = findings.normalize(findings.from_candidate(c, confidence="high", oracle_level=1, reproductions=2, attempts=2))
                once = findings.normalize(findings.from_candidate(c, confidence="low", oracle_level=1, reproductions=1, attempts=1))
            self.assertTrue(findings.is_confirmed(twice))
            self.assertFalse(findings.is_confirmed(once))                                   # one scan is not two reproductions

    def test_a_missing_cwe_is_cwe_79_and_a_severity_in_any_case_is_read(self):
        self.put_findings(verified(cwe=None, severity="MEDIUM"), verified(param="p", cwe="CWE-80", severity="Low"))
        got = {c["location"]["parameter"]: c for c in self.run_import()["candidates"]}
        self.assertEqual((got["q"]["cwe"], got["q"]["severity"]), ("CWE-79", "medium"))
        self.assertEqual((got["p"]["cwe"], got["p"]["severity"]), ("CWE-80", "low"))

    def test_a_finding_without_a_usable_url_method_or_parameter_is_skipped_and_counted(self):
        self.put_findings(verified(data="javascript:alert"), verified(method="TRACE"), verified(param=""), verified(data=None),
                          verified(type=None), "not an object", 7)
        result = self.run_import()
        self.assertEqual((result["candidates"], result["skipped"]), ([], 7))

    def test_the_recorded_live_output_gives_a_masked_candidate(self):
        self.put(source=DALFOX / "live" / "dalfox.json")
        result = self.run_import()
        self.assertEqual((result["files"], result["skipped"], result["over_limit"]), (1, 0, 0))
        self.assertEqual([(c["oracle"], c["severity"], c["route"], c["location"].get("parameter"), c["cwe"]) for c in result["candidates"]],
                         [("dalfox-xss", "high", "GET /raw", "q", "CWE-79")])
        self.assertEqual(dast_import.count_results("dalfox", self.folder), 1)
        self.assertEqual(dast_import.run_state("dalfox", self.folder), {"incomplete": False, "failed_requests": 0})
        self.assertTrue(result["candidates"][0]["location"]["uri"].startswith("http://shop.example.test:8080/raw?q="))
        document = json.loads((self.run_dir / result["candidates"][0]["evidence"][0]).read_text())
        self.assertTrue(document["request"]["line"].startswith("GET /raw?q="))
        self.assertIn("Host", document["request"]["header_names"])
        self.assertIsNone(document["response"]["status"])                          # dalfox keeps the response body, not its status line
        self.assertIn("You searched for", document["response"]["raw"])             # the page that carried the payload
        self.assertEqual((document["param"], document["position"]), ("q", "Query"))

    def test_the_invocation_holds_names_only(self):
        self.put()
        (self.folder / "invocation.json").write_text(json.dumps({
            "schema": "deep-qa/dast-invocation@1", "tool": "dalfox", "mode": "replay", "target": "http://shop.example.test/search", "route": "staging",
            "role": "alice", "candidate": "DAST-0123abcd", "token": TOKEN, "Authorization": "Bearer " + TOKEN}))
        invocation = self.run_import()["candidates"][0]["invocation"]
        self.assertEqual((invocation["tool"], invocation["mode"], invocation["role"], invocation["candidate"]),
                         ("dalfox", "replay", "alice", "DAST-0123abcd"))
        self.assertNotIn("token", invocation)
        self.assertNotIn(TOKEN, json.dumps(invocation))

    def test_the_tool_is_the_argument_and_nothing_else(self):
        self.put_findings(verified())
        (self.folder / "invocation.json").write_text(json.dumps({"tool": "zap"}))
        result = self.run_import()
        self.assertEqual({c["tool"] for c in result["candidates"]}, {"dalfox"})
        self.assertEqual({c["invocation"]["tool"] for c in result["candidates"]}, {"zap"})   # a name the run recorded, never trusted for the tool

    def test_count_results_counts_findings_and_refuses_what_is_not_a_report(self):
        self.put_findings(verified(), verified(type="R"))
        self.assertEqual(dast_import.count_results("dalfox", self.folder), 2)
        (self.folder / "dalfox.json").write_text(json.dumps({"meta": {}}))
        with self.assertRaises(ValueError):
            dast_import.count_results("dalfox", self.folder)
        (self.folder / "dalfox.json").write_text("not json")
        with self.assertRaises(ValueError):
            dast_import.count_results("dalfox", self.folder)
        (self.folder / "dalfox.json").unlink()
        with self.assertRaises(ValueError):
            dast_import.count_results("dalfox", self.folder)

    def test_a_report_that_says_it_is_incomplete_is_listed_and_not_clean(self):
        self.put_findings(verified(), meta={"incomplete": True, "failed_requests": 40})
        result = self.run_import()
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(dast_import.run_state("dalfox", self.folder), {"incomplete": True, "failed_requests": 40})
        self.put_findings(meta={"incomplete": False, "failed_requests": 0})
        self.assertEqual(dast_import.run_state("dalfox", self.folder), {"incomplete": False, "failed_requests": 0})
        (self.folder / "dalfox.json").write_text(json.dumps({"findings": []}))
        self.assertIsNone(dast_import.run_state("dalfox", self.folder))                       # a report with no meta says nothing about its end


class DalfoxEvidence(DalfoxProject):
    def evidence_of(self, candidate):
        self.assertEqual(candidate["evidence"], ["evidence/dast/dalfox/%s.json" % sha16(
            "dalfox|%s|%s|%s|%s" % (candidate["oracle"], candidate["location"]["method"], candidate["route"].split(" ", 1)[1],
                                    candidate["location"].get("parameter", "")))])
        path = self.run_dir / candidate["evidence"][0]
        self.assertTrue(path.is_file(), path)
        return path, json.loads(path.read_text())

    def test_dalfox_evidence_is_masked_and_keeps_the_payload_that_showed_the_issue(self):      # Review Focus 2
        self.put()
        result = self.run_import()
        xss = next(c for c in result["candidates"] if c["route"] == "GET /search")
        path, document = self.evidence_of(xss)
        text = path.read_text()
        for secret in (TOKEN, "demo-session-value", "Bearer tok"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(document["request"]["line"], "GET /search?q=%22%3E%3Cb%3Eprobe HTTP/1.1")
        self.assertIn("Authorization", document["request"]["header_names"])                    # names, never values
        self.assertIn("Set-Cookie", document["response"]["header_names"])
        self.assertEqual(document["response"]["status"], 200)
        self.assertIn("<b>probe", document["response"]["raw"])
        self.assertIn("***", document["request"]["raw"])
        self.assertEqual((document["param"], document["payload"], document["position"]), ("q", '"><b>probe', "Query"))
        self.assertIn("DOM verification", document["match"])
        self.assertEqual(xss["location"]["uri"], "http://shop.example.test/search?q=%22%3E%3Cb%3Eprobe")

    def test_a_finding_without_raw_messages_still_has_a_request_line_and_says_so(self):
        self.put_findings(verified())
        _path, document = self.evidence_of(self.run_import()["candidates"][0])
        self.assertEqual(document["request"]["line"], "GET /search?q=%22%3E%3Cb%3Eprobe HTTP/1.1")
        self.assertNotIn("raw", document["request"])
        self.assertIn("no raw request or response", document["note"])

    def test_a_request_and_a_response_are_cut_after_masking(self):
        cut = dast_import.EXCERPT_CHARS
        self.put_findings(verified(request="GET /x HTTP/1.1\r\nHost: x\r\n\r\n" + "b" * 50000,
                                   response="HTTP/1.1 200 OK\r\n\r\n" + "x" * (cut - 40) + " token=" + TOKEN + " end"))
        _path, document = self.evidence_of(self.run_import()["candidates"][0])
        self.assertEqual(len(document["request"]["raw"]), cut)
        self.assertNotIn("tok-ali", document["response"]["raw"])
        self.assertNotIn(TOKEN, document["response"]["raw"])

    def test_a_secret_in_the_finding_text_is_masked_in_the_candidate_and_the_evidence(self):
        self.put_findings(verified(evidence="password=hunter2-example " + TOKEN, message_str="x " + TOKEN,
                                   data="http://shop.example.test/x?q=1&access_token=" + TOKEN, payload="p " + TOKEN))
        result = self.run_import()
        text = json.dumps(result) + "".join(p.read_text() for p in (self.run_dir / "evidence/dast/dalfox").iterdir())
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("hunter2-example", text)

    def test_replay_keeps_the_evidence_it_already_has(self):
        self.put_findings(verified())
        first = self.run_import()["candidates"][0]
        path = self.run_dir / first["evidence"][0]
        path.write_text('{"kept": true}')
        self.run_import()
        self.assertNotEqual(json.loads(path.read_text()), {"kept": True})                    # an ordinary import rewrites its own evidence
        path.write_text('{"kept": true}')
        again = self.run_import(keep_evidence=True)["candidates"][0]
        self.assertEqual(again["evidence"], first["evidence"])
        self.assertEqual(json.loads(path.read_text()), {"kept": True})                      # a replay's import never rewrites the original's

    def test_no_evidence_is_written_for_a_finding_that_is_dropped(self):
        self.put_findings(verified(severity="weird"), verified(type="R"))
        self.assertEqual(self.run_import()["candidates"], [])
        self.assertFalse((self.run_dir / "evidence").exists())


class DalfoxHostile(DalfoxProject):
    def test_a_flood_of_findings_is_capped(self):
        lowered_caps(self)
        many = [verified(data="http://shop.example.test/p%d?q=1" % n) for n in range(dast_import.LIMITS["alerts"] + 30)]
        self.put_findings(*many)
        result = self.run_import()
        self.assertGreaterEqual(result["over_limit"], 30)
        self.assertLessEqual(len(result["candidates"]), dast_import.MAX_CANDIDATES)

    def test_a_file_that_is_too_deep_not_utf8_not_a_report_a_link_or_a_folder_is_not_read(self):
        path = self.folder / "dalfox.json"
        path.write_text("[" * 200 + "]" * 200)
        self.assertEqual((self.run_import()["files"], self.run_import()["candidates"]), (0, []))
        path.write_bytes(b'{"findings": [], "x": "\xff"}')
        self.assertEqual(self.run_import()["files"], 0)
        path.write_text(json.dumps({"findings": "not a list"}))
        self.assertEqual(self.run_import()["files"], 0)
        path.unlink()
        path.symlink_to(self.run_dir / "plan.json")
        self.assertEqual(self.run_import()["files"], 0)
        path.unlink()
        path.mkdir()
        self.assertEqual(self.run_import()["files"], 0)

    def test_hostile_text_never_reaches_a_name_or_a_path(self):
        self.put_findings(verified(param="../../etc/x|y", data="http://shop.example.test/../../a|b?q=1", payload="a" * 10000))
        result = self.run_import()
        for c in result["candidates"]:
            self.assertNotIn("|", c["id"])
        for found in (self.run_dir / "evidence").rglob("*"):
            self.assertTrue(found.resolve().is_relative_to((self.run_dir / "evidence").resolve()))


class DalfoxCommandLine(DalfoxProject):
    def cli(self, *args):
        return run_py(DESTINATION, "--root", str(self.root), *args, cwd=self.root, env={"DEEP_QA_ALICE_TOKEN": TOKEN})

    def test_the_command_writes_the_candidates_file_that_findings_reads(self):
        self.put()
        done = self.cli("candidates", "--run", RUN, "--tool", "dalfox", "--dir", str(self.folder))
        self.assertEqual(done.returncode, 0, done.stderr)
        out = self.run_dir / "candidates" / "dast-dalfox.json"
        cid = json.loads(out.read_text())["candidates"][0]["id"]
        self.assertEqual(findings.find_candidate(self.run_dir, cid)["id"], cid)

    def test_no_output_file_is_exit_5(self):
        done = self.cli("candidates", "--run", RUN, "--tool", "dalfox", "--dir", str(self.folder))
        self.assertEqual(done.returncode, 5)
        self.assertIn("did not report is not a pass", done.stderr)


if __name__ == "__main__":
    unittest.main()
