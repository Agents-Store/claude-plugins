from __future__ import annotations

import copy
import json

from helpers import *  # noqa: F401,F403  (puts the guard and deep-qa scripts on sys.path)
from findings import normalize
from sarif import LEVEL, SECURITY_SEVERITY, findings_to_sarif, merge, result_key
from test_findings import BUG, SEC

setUpModule, tearDownModule = module_scrub_scope()                 # the writers scrub for a named project

FIX = PLUGIN / "tests" / "fixtures" / "sarif"


def fixtures():
    return [json.loads((FIX / name).read_text(encoding="utf-8")) for name in ("opengrep.sarif", "trivy.sarif")]


class Export(unittest.TestCase):
    def test_findings_become_sarif_2_1_0(self):
        doc = findings_to_sarif([normalize(SEC), normalize(BUG),
                                 normalize({**SEC, "signature": "other", "reproductions": {"passed": 1, "attempts": 3}})],
                                tool_version="0.1.0")
        self.assertEqual(doc["version"], "2.1.0")
        self.assertEqual(doc["$schema"], "https://json.schemastore.org/sarif-2.1.0.json")
        self.assertEqual(len(doc["runs"]), 1)
        driver = doc["runs"][0]["tool"]["driver"]
        self.assertEqual((driver["name"], driver["version"], driver["informationUri"]),
                         ("stack-deep-qa", "0.1.0", "https://github.com/Agents-Store/claude-plugins"))
        results = doc["runs"][0]["results"]
        self.assertEqual(len(results), 1)                                 # only confirmed security findings
        self.assertEqual((results[0]["level"], results[0]["ruleId"]), ("error", "CWE-79"))
        self.assertEqual(results[0]["message"], {"text": SEC["title"]})
        self.assertEqual(results[0]["partialFingerprints"], {"deepQa/v1": normalize(SEC)["dedup_key"]})
        rule = driver["rules"][0]
        self.assertEqual(rule["properties"]["security-severity"], "8.0")
        self.assertEqual(rule["properties"]["tags"], ["security", "CWE-79"])
        self.assertEqual((rule["id"], rule["shortDescription"]["text"]), ("CWE-79", SEC["title"]))

    def test_tables(self):
        self.assertEqual(LEVEL["critical"], "error")
        self.assertEqual(LEVEL["medium"], "warning")
        self.assertEqual(LEVEL["info"], "note")
        self.assertEqual(SECURITY_SEVERITY["critical"], "9.5")
        self.assertEqual(SECURITY_SEVERITY["info"], "0.0")

    def test_rule_id_comes_from_rule_id_then_cwe_then_oracle(self):
        base = {**SEC, "evidence": ["evidence/a.txt"]}
        no_cwe = {k: v for k, v in base.items() if k != "cwe"}
        docs = [findings_to_sarif([normalize(x)], tool_version="0.1.0")["runs"][0]["results"][0]["ruleId"]
                for x in ({**base, "rule_id": "demo.rule"}, base, no_cwe)]
        self.assertEqual(docs, ["demo.rule", "CWE-79", "dast"])

    def test_rules_are_deduplicated_by_id(self):
        a = normalize(SEC)
        b = normalize({**SEC, "signature": "xss-reflected-p", "title": "Second title",
                       "location": {"uri": "https://staging.example.test/search", "parameter": "p"}})
        run = findings_to_sarif([a, b], tool_version="0.1.0")["runs"][0]
        self.assertEqual(len(run["results"]), 2)
        self.assertEqual(len(run["tool"]["driver"]["rules"]), 1)
        self.assertEqual(run["tool"]["driver"]["rules"][0]["shortDescription"]["text"], SEC["title"])

    def test_locations(self):
        static = {**SEC, "oracle": "sast", "evidence": [], "reproductions": {"passed": 1, "attempts": 1}}
        with_file = findings_to_sarif([normalize({**static, "location": {"file": "src/a.py", "line": 7}})],
                                      tool_version="0.1.0")["runs"][0]["results"][0]
        self.assertEqual(with_file["locations"], [{"physicalLocation": {"artifactLocation": {"uri": "src/a.py"},
                                                                        "region": {"startLine": 7}}}])
        with_uri = findings_to_sarif([normalize(SEC)], tool_version="0.1.0")["runs"][0]["results"][0]
        self.assertEqual(with_uri["locations"][0]["physicalLocation"]["artifactLocation"]["uri"],
                         "https://staging.example.test/search")
        bare = findings_to_sarif([normalize({k: v for k, v in static.items() if k != "location"})],
                                 tool_version="0.1.0")["runs"][0]["results"][0]      # R55
        self.assertNotIn("locations", bare)

    def test_no_confirmed_security_finding_is_an_empty_run(self):
        run = findings_to_sarif([normalize(BUG)], tool_version="0.1.0")["runs"][0]
        self.assertEqual((run["results"], run["tool"]["driver"]["rules"]), ([], []))

    def test_one_result_per_dedup_key(self):                                    # triage 225
        f = normalize(SEC)
        doc = findings_to_sarif([f, dict(f, title="same issue, other title")], tool_version="0.2.0")
        self.assertEqual(len(doc["runs"][0]["results"]), 1)
        self.assertEqual(doc["runs"][0]["results"][0]["message"], {"text": SEC["title"]})

    def test_the_document_is_json_serialisable(self):
        json.dumps(findings_to_sarif([normalize(SEC)], tool_version="0.1.0"))


class Merge(unittest.TestCase):
    def test_merge_keeps_what_two_tools_report(self):                           # ruling F07: the key starts with tool and rule
        docs = fixtures()
        merged = merge(docs)
        total = sum(len(r["results"]) for d in docs for r in d["runs"])
        self.assertEqual(len(merged["runs"]), 2)
        self.assertEqual(sum(len(r["results"]) for r in merged["runs"]), total)
        self.assertEqual([r["tool"]["driver"]["name"] for r in merged["runs"]], ["opengrep", "trivy"])
        self.assertEqual([x["ruleId"] for x in merged["runs"][1]["results"]], ["CWE-798", "AVD-DEMO-0001"])
        self.assertEqual((merged["version"], merged["$schema"]),
                         ("2.1.0", "https://json.schemastore.org/sarif-2.1.0.json"))

    def test_merge_drops_a_repeat_of_the_same_tool_and_rule(self):
        a = fixtures()[0]
        merged = merge([a, copy.deepcopy(a)])
        self.assertEqual([len(r["results"]) for r in merged["runs"]], [2, 0])

    def test_merge_does_not_change_its_inputs(self):
        docs = fixtures()
        snapshot = copy.deepcopy(docs)
        merge(docs)
        self.assertEqual(docs, snapshot)

    def test_a_fingerprint_decides_before_the_location(self):
        a, b = fixtures()
        b["runs"][0]["tool"]["driver"]["name"] = "opengrep"                  # one tool, so the fingerprint decides
        for doc, value in ((a, "same"), (b, "same")):
            doc["runs"][0]["results"][0]["partialFingerprints"] = {"k": value}
        b["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["region"]["startLine"] = 99
        merged = merge([a, b])
        self.assertEqual(sum(len(r["results"]) for r in merged["runs"]), 3)
        run = a["runs"][0]
        self.assertEqual(result_key(run["results"][0], run), ("opengrep", "CWE-798", "same"))
        self.assertEqual(result_key(run["results"][1], run), ("opengrep", "CWE-89", ("src/db.py", 40)))

    def test_an_empty_fingerprint_does_not_decide(self):                        # Betterleaks leaves commitSha empty
        run = {"tool": {"driver": {"name": "betterleaks"}}}
        a = {"ruleId": "R", "partialFingerprints": {"commitSha": "", "email": ""},
             "locations": [{"physicalLocation": {"artifactLocation": {"uri": "a.py"}, "region": {"startLine": 1}}}]}
        b = dict(a, locations=[{"physicalLocation": {"artifactLocation": {"uri": "b.py"}, "region": {"startLine": 1}}}])
        self.assertNotEqual(result_key(a, run), result_key(b, run))
        self.assertEqual(result_key(a, run), ("betterleaks", "R", ("a.py", 1)))

    def test_the_key_resolves_an_artifact_index(self):
        run = {"artifacts": [{"location": {"uri": "src/x.py"}}],
               "results": [{"ruleId": "R1", "locations": [{"physicalLocation": {
                   "artifactLocation": {"index": 0}, "region": {"startLine": 5}}}]}]}
        self.assertEqual(result_key(run["results"][0], run), (None, "R1", ("src/x.py", 5)))

    def test_result_key_includes_tool_and_rule(self):                           # triage 224
        run_a = {"tool": {"driver": {"name": "opengrep"}}}
        run_b = {"tool": {"driver": {"name": "trivy"}}}
        r = {"ruleId": "R1", "partialFingerprints": {"x": "same"}}
        self.assertNotEqual(result_key(r, run_a), result_key(r, run_b))
        self.assertNotEqual(result_key(r, run_a), result_key(dict(r, ruleId="R2"), run_a))

    def test_a_result_that_is_not_an_object_is_kept(self):
        doc = {"version": "2.1.0", "runs": [{"results": ["odd", "odd", {"ruleId": "R"}]}]}
        self.assertEqual(len(merge([doc])["runs"][0]["results"]), 3)

    def test_bad_inputs_name_their_index(self):                                   # R55
        good = fixtures()[0]
        for bad in ("x", [], {"runs": "x"}, {"version": "2.1.0"}, {"runs": ["x"]}):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "input 1"):
                    merge([good, bad])

    def test_merging_nothing_is_an_empty_document(self):
        self.assertEqual(merge([])["runs"], [])


if __name__ == "__main__":
    unittest.main()
