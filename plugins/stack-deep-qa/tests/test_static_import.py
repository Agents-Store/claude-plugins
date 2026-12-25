from __future__ import annotations

import json
from unittest import mock

from helpers import *  # noqa: F401,F403
import findings
import secrets_scrub
import static_import

setUpModule, tearDownModule = module_scrub_scope()                 # the writers scrub for a named project

RUN = "20261204-101500-abcd"
FIX = PLUGIN / "tests/fixtures/sarif"
FAKE = "fake-example-secret-value"


LIVE = FIX / "live"                      # what the tools wrote on the live demo project (plan 3 task 3), rewritten for commit


class LiveOutput(unittest.TestCase):
    """The importer on real output of the pinned scanners: Opengrep 2.1.0, OSV-Scanner 2.7.1, Trivy 0.69.3, zizmor 1.33.1,
    Betterleaks 1.10.1 and TruffleHog 3.100.1, as `static_scan.py` scrubbed it."""

    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        for tool, folder, name in (("opengrep", LIVE, "opengrep.sarif"), ("osv-scanner", LIVE, "osv.sarif"),
                                   ("trivy", LIVE, "trivy.sarif"), ("zizmor", LIVE, "zizmor.sarif"),
                                   ("betterleaks", LIVE, "betterleaks.sarif"),
                                   ("trufflehog", FIX.parent / "trufflehog" / "live", "out.ndjson")):
            d = self.run_dir / "evidence/security" / tool
            d.mkdir(parents=True)
            target = "trufflehog.ndjson" if tool == "trufflehog" else name
            (d / target).write_text((folder / name).read_text())
        out = static_import.candidates(self.run_dir)
        self.assertEqual(out["skipped"], 0)
        self.found = out["candidates"]

    def of(self, tool):
        return [c for c in self.found if c["tool"] == tool]

    def test_every_tool_gives_candidates(self):
        self.assertEqual(sorted({c["tool"] for c in self.found}),
                         ["betterleaks", "opengrep", "osv-scanner", "trivy", "trufflehog", "zizmor"])
        for c in self.found:
            self.assertRegex(c["id"], r"^SEC-[0-9a-f]{8}$")
            self.assertTrue(c["route"] and not c["route"].startswith("/"), c["route"])         # a project path, never `/src/...`

    def test_opengrep_rule_ids_are_ours_without_the_folder_prefix(self):      # Opengrep names a rule after its config path
        self.assertEqual({c["rule_id"] for c in self.of("opengrep")},
                         {"dq-python-subprocess-shell-true", "dq-python-yaml-unsafe-load"})
        self.assertTrue(all(c["signature"].startswith("dq-") for c in self.of("opengrep")))
        self.assertEqual({c["cwe"] for c in self.of("opengrep")}, {"CWE-78", "CWE-502"})

    def test_a_dockerfile_misconfiguration_is_iac_not_a_package(self):        # Trivy writes `DS-0002`, with a hyphen
        by_rule = {c["rule_id"]: c["oracle"] for c in self.of("trivy")}
        self.assertEqual(by_rule["DS-0002"], "iac")
        self.assertEqual({o for r, o in by_rule.items() if r.startswith("CVE-")}, {"sca"})

    def test_zizmor_candidates_name_the_workflow_file_with_its_folder(self):
        self.assertEqual({c["route"] for c in self.of("zizmor")}, {".github/workflows/ci.yml"})

    def test_secret_candidates_carry_no_value(self):
        for tool in ("betterleaks", "trufflehog"):
            self.assertTrue(self.of(tool), tool)
            for c in self.of(tool):
                self.assertEqual(c["oracle"], "secrets")
                self.assertNotRegex(json.dumps(c), r"gh" + r"p_[A-Za-z0-9]{20}")


class Import(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        for tool, name in (("opengrep", "opengrep.sarif"), ("trivy", "trivy.sarif"), ("betterleaks", "betterleaks.sarif"),
                           ("zizmor", "zizmor.sarif"), ("osv-scanner", "osv.sarif")):
            d = self.run_dir / "evidence/security" / tool
            d.mkdir(parents=True)
            (d / name).write_text((FIX / name).read_text())

    def by_tool(self, out):
        grouped = {}
        for c in out["candidates"]:
            grouped.setdefault(c["tool"], []).append(c)
        return grouped

    def test_severity_and_cwe_mapping(self):
        rows = [({"properties": {"security-severity": "9.8"}}, {}, "critical"), ({"level": "error"}, {}, "high"),
                ({"level": "warning"}, {}, "medium"), ({"level": "note"}, {}, "low"),
                ({}, {"properties": {"security-severity": "7.5"}}, "high"),
                ({"level": "none"}, {}, "info"), ({}, {}, "medium"),
                ({"properties": {"security-severity": "0.0"}, "level": "error"}, {}, "high"),
                ({"properties": {"security-severity": "4.0"}}, {}, "medium"),
                ({"properties": {"security-severity": "0.1"}}, {}, "low"),
                ({}, {"defaultConfiguration": {"level": "error"}}, "high"),               # Opengrep writes no result level
                ({"level": "note"}, {"defaultConfiguration": {"level": "error"}}, "low")]
        for result, rule, want in rows:
            self.assertEqual(static_import.severity_of(result, rule), want, (result, rule))
        self.assertEqual(static_import.cwe_of({"properties": {"tags": ["security", "external/cwe/cwe-79"]}}), "CWE-79")
        self.assertEqual(static_import.cwe_of({"properties": {"tags": ["CWE-89: SQL Injection"]}}), "CWE-89")
        self.assertEqual(static_import.cwe_of({"properties": {"tags": ["OWASP-A03:2021", "CWE-0078"]}}), "CWE-78")
        self.assertIsNone(static_import.cwe_of({"properties": {"tags": ["security"]}}))
        self.assertIsNone(static_import.cwe_of({}))
        self.assertIsNone(static_import.cwe_of({"properties": {"tags": "CWE-79"}}))

    def test_oracle_follows_the_tool_and_trivy_the_rule(self):
        self.assertEqual({t: static_import.oracle_of(t, "x") for t in ("opengrep", "osv-scanner", "zizmor", "betterleaks",
                                                                        "trufflehog")},
                         {"opengrep": "sast", "osv-scanner": "sca", "zizmor": "iac", "betterleaks": "secrets",
                          "trufflehog": "secrets"})
        for rule_id, want in (("AVD-DS-0002", "iac"), ("DS002", "iac"), ("KSV001", "iac"), ("AVD-AWS-0086", "iac"),
                              ("CVE-2099-0001", "sca"), ("GHSA-aaaa-bbbb-cccc", "sca"), ("DSA-5000-1", "sca"),
                              ("DLA-3000-1", "sca"), ("LIC-GPL", "sca")):
            self.assertEqual(static_import.oracle_of("trivy", rule_id), want, rule_id)
        for oracle in static_import.ORACLE_OF.values():
            self.assertIn(oracle, findings.STATIC_ORACLES)

    def test_every_tool_gives_candidates_a_finding_accepts(self):
        out = static_import.candidates(self.run_dir)
        grouped = self.by_tool(out)
        self.assertEqual(sorted(grouped), ["betterleaks", "opengrep", "osv-scanner", "trivy", "zizmor"])
        self.assertEqual({c["oracle"] for c in grouped["trivy"]}, {"sca", "iac"})
        self.assertEqual({c["oracle"] for c in grouped["zizmor"]}, {"iac"})
        self.assertEqual({c["oracle"] for c in grouped["osv-scanner"]}, {"sca"})
        for c in out["candidates"]:
            self.assertRegex(c["id"], r"^SEC-[0-9a-f]{8}$")
            self.assertEqual((c["surface"], c["kind"]), ("security", "security"))
            findings.normalize(findings.from_candidate(c, confidence="medium", oracle_level=1, reproductions=1))
        self.assertEqual(len({c["id"] for c in out["candidates"]}), len(out["candidates"]))
        self.assertEqual((out["skipped"], out["over_limit"]), (0, 0))
        zizmor = grouped["zizmor"][0]
        self.assertEqual(zizmor["location"], {"file": ".github/workflows/ci.yml", "line": zizmor["location"]["line"]})
        osv = grouped["osv-scanner"][0]
        self.assertEqual(osv["location"], {"file": "package-lock.json"})              # file:///src/ is not part of the path
        self.assertEqual(osv["signature"].split("|")[1], "package-lock.json")

    def test_candidates_are_ordered_by_severity(self):
        ranks = [findings.SEVERITIES.index(c["severity"]) for c in static_import.candidates(self.run_dir)["candidates"]]
        self.assertEqual(ranks, sorted(ranks))

    def test_secret_signature_has_no_value(self):
        out = static_import.candidates(self.run_dir)
        secrets = [c for c in out["candidates"] if c["oracle"] == "secrets"]
        self.assertTrue(secrets)
        for c in secrets:
            self.assertRegex(c["signature"], r"^[^|]+\|[^|]+\|\d+$")
        self.assertNotIn(FAKE, json.dumps(out))
        self.assertEqual({c["severity"] for c in secrets}, {"high"})                  # a found secret is at least high

    def test_a_secret_candidate_never_quotes_the_scanner_message(self):
        d = self.run_dir / "evidence/security/betterleaks"
        doc = json.loads((d / "betterleaks.sarif").read_text())
        doc["runs"][0]["results"][0]["message"]["text"] = "found %s in the file" % FAKE
        (d / "betterleaks.sarif").write_text(json.dumps(doc))
        out = static_import.candidates(self.run_dir)
        self.assertNotIn(FAKE, json.dumps(out))
        self.assertTrue(all(c["title"].startswith("Secret") for c in out["candidates"] if c["oracle"] == "secrets"))

    def test_trufflehog_ndjson_is_read_by_allowlist(self):
        d = self.run_dir / "evidence/security/trufflehog"
        d.mkdir(parents=True)
        (d / "trufflehog.ndjson").write_text((PLUGIN / "tests/fixtures/trufflehog/out.ndjson").read_text() + "not json\n")
        out = static_import.candidates(self.run_dir)
        truffle = self.by_tool(out)["trufflehog"]
        self.assertEqual([c["signature"] for c in sorted(truffle, key=lambda c: c["signature"])],
                         ["AWS|app/config.py|3", "Github|scripts/deploy.sh|12", "PrivateKey|deploy/demo.pem|1"])
        self.assertEqual({c["oracle"] for c in truffle}, {"secrets"})
        self.assertEqual(out["skipped"], 1)                                          # the line that is not JSON
        self.assertNotIn(FAKE, json.dumps(out))

    def test_the_real_flood_caps_are_pinned(self):                  # the default flood test lowers them; a change of the real values fails here without DEEP_QA_SLOW
        self.assertEqual(static_import.LIMITS["results_per_file"], 50000)
        self.assertEqual(static_import.MAX_CANDIDATES, 2000)

    def hostile_sarif_is_bounded(self, count):
        d = self.run_dir / "evidence/security/opengrep"
        (d / "deep.sarif").write_text('{"runs": ' + "[" * 5000 + "]" * 5000 + "}")
        (d / "bad.sarif").write_bytes(b"\xff\xfe{}")
        results = [{"ruleId": "r%d" % n, "message": {"text": "m"}} for n in range(count)]       # ruling M26: distinct ids
        (d / "many.sarif").write_text(json.dumps({"runs": [{"tool": {"driver": {"name": "opengrep"}},
                                                            "results": results}]}))
        out = static_import.candidates(self.run_dir)
        self.assertGreaterEqual(out["skipped"], 2)
        self.assertLessEqual(len(out["candidates"]), static_import.MAX_CANDIDATES)
        self.assertGreater(out["over_limit"], 0)

    def test_hostile_sarif_is_bounded(self):                                  # Review Focus 2; the default run lowers the caps, so the flood is just over them
        with mock.patch.dict(static_import.LIMITS, {"results_per_file": 1200}), mock.patch.object(static_import, "MAX_CANDIDATES", 500):
            self.hostile_sarif_is_bounded(1500)

    @slow_only
    def test_hostile_sarif_is_bounded_at_the_real_caps(self):                 # DEEP_QA_SLOW=1: 60000 results against the real caps
        self.hostile_sarif_is_bounded(60000)

    def test_a_symlink_or_a_folder_of_another_name_is_not_read(self):
        (self.run_dir / "evidence/security/unknown-tool").mkdir()
        (self.run_dir / "evidence/security/unknown-tool/x.sarif").write_text((FIX / "opengrep.sarif").read_text())
        outside = self.root / "outside.sarif"
        outside.write_text((FIX / "opengrep.sarif").read_text())
        (self.run_dir / "evidence/security/opengrep/link.sarif").symlink_to(outside)
        out = static_import.candidates(self.run_dir)
        self.assertEqual(sorted(self.by_tool(out)), ["betterleaks", "opengrep", "osv-scanner", "trivy", "zizmor"])
        self.assertGreaterEqual(out["skipped"], 2)

    def test_an_empty_run_has_no_candidates(self):
        empty = make_project(self, {})
        run_dir = empty / ".deep-qa/runs" / RUN
        run_dir.mkdir(parents=True)
        self.assertEqual(static_import.candidates(run_dir),
                         {"candidates": [], "skipped": 0, "files": 0, "over_limit": 0})

    def test_candidates_command_writes_the_default_file(self):
        r = run_py(SECQA / "static_import.py", "--root", str(self.root), "candidates", "--run", RUN, cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        stored = json.loads((self.run_dir / "candidates/security-static.json").read_text())
        self.assertEqual(json.loads(r.stdout)["candidates"], len(stored["candidates"]))
        self.assertTrue(stored["candidates"])
        other = self.run_dir / "verify/elsewhere.json"
        r = run_py(SECQA / "static_import.py", "--root", str(self.root), "candidates", "--run", RUN, "--out", str(other),
                   cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(other.read_text()), stored)

    def test_triage_decisions_add_accepted_findings_only(self):
        cands = static_import.candidates(self.run_dir)["candidates"]
        decisions = {cands[0]["id"]: {"decision": "accept", "reason": "real"},
                     cands[1]["id"]: {"decision": "reject", "reason": "test fixture"},
                     cands[2]["id"]: {"decision": "known", "reason": "ticket exists"}}
        path = self.root / "d.json"
        path.write_text(json.dumps(decisions))
        r = run_py(SECQA / "static_import.py", "--root", str(self.root), "add", "--run", RUN, "--decisions", str(path),
                   cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        stored = [json.loads(line) for line in (self.run_dir / "findings.jsonl").read_text().splitlines()]
        self.assertEqual(sorted(f["status"] for f in stored), ["known", "new"])
        self.assertEqual(len(json.loads((self.run_dir / "triage.json").read_text())["decisions"]), 3)
        for f in stored:
            self.assertEqual((f["surface"], f["kind"], f["oracle_level"], f["reproductions"]["passed"]),
                             ("security", "security", 1, 1))
            self.assertTrue(f["id"].startswith("DQ-"))
            for dropped in ("tool", "invocation", "source"):
                self.assertNotIn(dropped, f)
            self.assertTrue(findings.is_confirmed(f))

    def test_a_static_decision_may_set_severity(self):
        cands = static_import.candidates(self.run_dir)["candidates"]
        first, second = cands[0], cands[1]
        other = "info" if first["severity"] != "info" else "low"
        decisions = {first["id"]: {"decision": "accept", "reason": "a policy finding, not a hole", "severity": other},
                     second["id"]: {"decision": "known", "reason": "ticket exists"}}
        r = run_py(SECQA / "static_import.py", "--root", str(self.root), "add", "--run", RUN, "--decisions", "-", cwd=self.root, stdin=json.dumps(decisions))
        self.assertEqual(r.returncode, 0, r.stderr)
        stored = {f["signature"]: f for f in (json.loads(line) for line in (self.run_dir / "findings.jsonl").read_text().splitlines())}
        rated = stored[first["signature"]]
        self.assertEqual(rated["severity"], other)
        self.assertEqual(rated["steps"], ["Rated by the triage decision: severity %s, was %s." % (other, first["severity"]), "Triage reason: a policy finding, not a hole"])
        self.assertEqual(stored[second["signature"]]["severity"], second["severity"])           # no severity: the scanner's own
        self.assertEqual(stored[second["signature"]]["steps"], ["Triage reason: ticket exists"])                        # no rating step, only the reason
        triage = json.loads((self.run_dir / "triage.json").read_text())["decisions"]
        self.assertEqual((triage[first["id"]]["severity"], "severity" in triage[second["id"]]), (other, False))

    def test_a_bad_static_severity_changes_nothing(self):
        cands = static_import.candidates(self.run_dir)["candidates"]
        for entry in ({"decision": "accept", "reason": "x", "severity": "urgent"}, {"decision": "accept", "reason": "x", "severity": None},
                      {"decision": "reject", "reason": "x", "severity": "low"}, {"decision": "accept", "reason": "x", "colour": "red"}):
            r = run_py(SECQA / "static_import.py", "--root", str(self.root), "add", "--run", RUN, "--decisions", "-", cwd=self.root,
                       stdin=json.dumps({cands[0]["id"]: entry}))
            self.assertEqual(r.returncode, 2, (entry, r.stderr))
        self.assertFalse((self.run_dir / "findings.jsonl").exists())
        self.assertFalse((self.run_dir / "triage.json").exists())

    def test_decisions_read_from_stdin_and_are_idempotent(self):
        cands = static_import.candidates(self.run_dir)["candidates"]
        text = json.dumps({cands[0]["id"]: {"decision": "accept", "reason": "api_key=abcdef0123456789abcdef is live"}})
        for _ in range(2):
            r = run_py(SECQA / "static_import.py", "--root", str(self.root), "add", "--run", RUN, "--decisions", "-",
                       cwd=self.root, stdin=text)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len((self.run_dir / "findings.jsonl").read_text().splitlines()), 1)
        triage = (self.run_dir / "triage.json").read_text()
        self.assertNotIn("abcdef0123456789abcdef", triage)
        self.assertEqual(len(json.loads(triage)["decisions"]), 1)

    def test_a_later_add_keeps_the_earlier_decisions(self):
        cands = static_import.candidates(self.run_dir)["candidates"]
        for one in cands[:2]:
            r = run_py(SECQA / "static_import.py", "--root", str(self.root), "add", "--run", RUN, "--decisions", "-",
                       cwd=self.root, stdin=json.dumps({one["id"]: {"decision": "reject", "reason": "noise"}}))
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(json.loads((self.run_dir / "triage.json").read_text())["decisions"]), 2)
        self.assertFalse((self.run_dir / "findings.jsonl").exists())

    def test_bad_decisions_change_nothing(self):
        cands = static_import.candidates(self.run_dir)["candidates"]
        good = {"decision": "accept", "reason": "real"}
        for bad in ({"SEC-00000000": good}, {cands[0]["id"]: {"decision": "maybe", "reason": "x"}},
                    {cands[0]["id"]: {"decision": "accept"}}, {cands[0]["id"]: {"decision": "accept", "reason": ""}},
                    {cands[0]["id"]: "accept"}, {"not an id": good}, [], "x"):
            stdin = json.dumps({cands[1]["id"]: good, **bad} if isinstance(bad, dict) else bad)
            r = run_py(SECQA / "static_import.py", "--root", str(self.root), "add", "--run", RUN, "--decisions", "-",
                       cwd=self.root, stdin=stdin)
            self.assertEqual(r.returncode, 2, (bad, r.stderr))
            self.assertFalse((self.run_dir / "findings.jsonl").exists(), bad)
            self.assertFalse((self.run_dir / "triage.json").exists(), bad)
        r = run_py(SECQA / "static_import.py", "--root", str(self.root), "add", "--run", RUN, "--decisions", "-",
                   cwd=self.root, stdin="{not json")
        self.assertEqual(r.returncode, 2)

    def test_no_run_is_a_usage_error(self):
        r = run_py(SECQA / "static_import.py", "--root", str(self.root), "candidates", "--run", "20261204-101500-ffff",
                   cwd=self.root)
        self.assertEqual(r.returncode, 2)


def sarif(results, rules=None, tool="demo"):
    """A minimal SARIF document of `results` (dicts of rule id, level and message text, optional uri, line and result properties) and `rules` (a list of rule objects)."""
    rows = []
    for r in results:
        row = {"ruleId": r["rule"], "level": r.get("level", "warning"), "message": {"text": r.get("message", "m")},
               "locations": [{"physicalLocation": {"artifactLocation": {"uri": r.get("uri", "app/main.py")},
                                                   **({"region": {"startLine": r["line"]}} if r.get("line") else {})}}]}
        if r.get("properties"):
            row["properties"] = r["properties"]
        rows.append(row)
    driver = {"name": tool, **({"rules": rules} if rules else {})}
    return json.dumps({"version": "2.1.0", "runs": [{"tool": {"driver": driver}, "results": rows}]})


class PilotGaps(unittest.TestCase):
    """Plan 6, lane security-import: the importer's gaps that five pilot runs found."""

    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)

    def put(self, tool, text, name=None):
        folder = self.run_dir / "evidence/security" / tool
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (name or tool + ".sarif")).write_text(text)

    def cli(self, *args, stdin=None):
        return run_main(static_import, "--root", str(self.root), *args, cwd=self.root, stdin=stdin)

    def decide(self, decisions):
        return run_py(SECQA / "static_import.py", "--root", str(self.root), "add", "--run", RUN, "--decisions", "-", cwd=self.root, stdin=json.dumps(decisions))

    def stored(self):
        path = self.run_dir / "findings.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def triage(self):
        return json.loads((self.run_dir / "triage.json").read_text())["decisions"]

    def test_over_limit_names_the_severity_of_what_was_dropped(self):
        self.put("opengrep", sarif([{"rule": "h%d" % n, "level": "error"} for n in range(2)] + [{"rule": "l%d" % n, "level": "note"} for n in range(4)]))
        with mock.patch.object(static_import, "MAX_CANDIDATES", 3):
            out = static_import.candidates(self.run_dir)
        self.assertEqual((len(out["candidates"]), out["over_limit"], out["over_limit_by_severity"]), (3, 3, {"low": 3}))
        self.assertEqual([c["severity"] for c in out["candidates"]], ["high", "high", "low"])          # the most severe are kept
        self.assertNotIn("over_limit_by_severity", static_import.candidates(self.run_dir))              # nothing dropped: no field

    def test_the_command_says_what_was_dropped_and_warns_about_high_ones(self):
        self.put("opengrep", sarif([{"rule": "l%d" % n, "level": "note"} for n in range(5)]))
        with mock.patch.object(static_import, "MAX_CANDIDATES", 3):
            low = run_main(static_import, "--root", str(self.root), "candidates", "--run", RUN, cwd=self.root)
        self.assertEqual(low.returncode, 0, low.stderr)
        self.assertEqual(json.loads(low.stdout)["over_limit_by_severity"], {"low": 2})
        self.assertIn("2 candidate(s) beyond the cap of 3 were dropped, the most severe dropped is low; the rest of the list is kept most severe first", low.stderr)
        self.assertNotIn("split the scan", low.stderr)
        self.put("opengrep", sarif([{"rule": "h%d" % n, "level": "error"} for n in range(5)]))
        with mock.patch.object(static_import, "MAX_CANDIDATES", 3):
            high = run_main(static_import, "--root", str(self.root), "candidates", "--run", RUN, "--replace", cwd=self.root)
        self.assertEqual(json.loads(high.stdout)["over_limit_by_severity"], {"high": 2})
        self.assertIn("the most severe dropped is high", high.stderr)
        self.assertIn("dropped candidates include high or critical ones: split the scan or raise the question with the human", high.stderr)
        clean = self.cli("candidates", "--run", RUN, "--replace")
        self.assertNotIn("over_limit_by_severity", json.loads(clean.stdout))
        self.assertNotIn("beyond the cap", clean.stderr)

    def test_a_rerun_says_nothing_was_lost(self):
        self.put("opengrep", sarif([{"rule": "a"}, {"rule": "b"}]))
        first = self.cli("candidates", "--run", RUN)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertNotIn("nothing was lost", first.stderr)
        again = self.cli("candidates", "--run", RUN)
        self.assertEqual(json.loads(again.stdout)["replaced"], 2)
        self.assertIn("2 candidate(s) were already in security-static.json with the same ids and were refreshed in place; nothing was lost, and decisions live in triage.json", again.stderr)
        replaced = self.cli("candidates", "--run", RUN, "--replace")
        self.assertNotIn("nothing was lost", replaced.stderr)

    TRIVY_MESSAGE = ("Package: demo-lib\nInstalled Version: 1.0.0\nVulnerability CVE-2099-0001\nSeverity: HIGH\nFixed Version: 1.0.1\n"
                     "Link: [CVE-2099-0001](https://docs.example.test/nvd/cve-2099-0001)")
    OSV_MESSAGE = "Package 'demo-lib@1.0.0' is vulnerable to 'GHSA-xxxx-xxxx-xxxx' (also known as 'CVE-2099-0001')."

    def test_a_dependency_candidate_names_the_package_and_the_fix(self):
        rules = [{"id": "CVE-2099-0001", "shortDescription": {"text": "A demo advisory. It has a second sentence."}}]
        self.put("trivy", sarif([{"rule": "CVE-2099-0001", "level": "error", "message": self.TRIVY_MESSAGE, "uri": "package-lock.json", "line": 14}], rules))
        (c,) = static_import.candidates(self.run_dir)["candidates"]
        self.assertEqual(c["title"], "demo-lib@1.0.0: CVE-2099-0001")
        self.assertEqual((c["package"], c["version"], c["fixed_version"]), ("demo-lib", "1.0.0", "1.0.1"))
        self.assertIn("1.0.1", c["expected"])
        self.assertEqual(c["expected"], "Upgrade demo-lib to 1.0.1 or later")
        self.assertEqual(c["actual"], "A demo advisory.")                                     # the first sentence of the rule's own text
        self.assertEqual(c["id"], "SEC-d7e61481")                                              # the id of this input before the change
        findings.normalize(findings.from_candidate(c, confidence="medium", oracle_level=1, reproductions=1))
        kept = findings.from_candidate(c, confidence="medium", oracle_level=1, reproductions=1)
        self.assertEqual(kept["expected"], c["expected"])
        for bookkeeping in ("package", "version", "fixed_version"):
            self.assertNotIn(bookkeeping, kept)

    def test_an_osv_message_gives_the_same_package_and_version(self):
        self.put("osv-scanner", sarif([{"rule": "GHSA-xxxx-xxxx-xxxx", "message": self.OSV_MESSAGE, "uri": "file:///src/package-lock.json"}]))
        (c,) = static_import.candidates(self.run_dir)["candidates"]
        self.assertEqual(c["title"], "demo-lib@1.0.0: GHSA-xxxx-xxxx-xxxx")
        self.assertEqual((c["package"], c["version"]), ("demo-lib", "1.0.0"))
        self.assertNotIn("fixed_version", c)
        self.assertNotIn("expected", c)                                                         # no fixed version given: nothing to promise
        self.assertEqual(c["id"], "SEC-c8d7cc93")
        self.put("osv-scanner", sarif([{"rule": "GHSA-yyyy-yyyy-yyyy", "message": "Package '@demo/scoped-lib@2.0.0-rc.1' is vulnerable to 'GHSA-yyyy-yyyy-yyyy'."}]))
        (scoped,) = static_import.candidates(self.run_dir)["candidates"]
        self.assertEqual((scoped["package"], scoped["version"]), ("@demo/scoped-lib", "2.0.0-rc.1"))

    def test_a_message_of_another_shape_keeps_the_old_title(self):
        self.put("osv-scanner", sarif([{"rule": "CVE-2099-0009", "message": "something the scanner says in its own words"}]))
        (c,) = static_import.candidates(self.run_dir)["candidates"]
        self.assertEqual((c["title"], c["actual"]), ("something the scanner says in its own words",) * 2)
        for key in ("package", "version", "fixed_version", "expected"):
            self.assertNotIn(key, c)

    def test_a_dockerfile_candidate_is_titled_by_its_rule(self):
        message = ("Artifact: Dockerfile\nType: dockerfile\nVulnerability DS-0002\nSeverity: HIGH\n"
                   "Message: Specify at least 1 USER command in Dockerfile with non-root user as argument\nLink: https://docs.example.test/ds-0002")
        rules = [{"id": "DS-0002", "shortDescription": {"text": "Image user should not be root"}}]
        self.put("trivy", sarif([{"rule": "DS-0002", "level": "error", "message": message, "uri": "Dockerfile", "line": 1}], rules))
        (c,) = static_import.candidates(self.run_dir)["candidates"]
        self.assertEqual((c["oracle"], c["title"]), ("iac", "DS-0002: Image user should not be root"))
        self.assertIn("Specify at least 1 USER command", c["actual"])                           # the message stays in `actual`
        self.assertEqual(c["location"], {"file": "Dockerfile", "line": 1})
        self.assertEqual(c["id"], "SEC-d466d1dc")
        self.put("trivy", sarif([{"rule": "DS-0002", "level": "error", "message": message, "uri": "Dockerfile", "line": 1}]))      # no short description: the Message line
        (second,) = static_import.candidates(self.run_dir)["candidates"]
        self.assertEqual(second["title"], "DS-0002: Specify at least 1 USER command in Dockerfile with non-root user as argument")
        self.put("trivy", sarif([{"rule": "DS-0002", "level": "error", "message": "no fields at all", "uri": "Dockerfile", "line": 1}]))
        (third,) = static_import.candidates(self.run_dir)["candidates"]
        self.assertEqual(third["title"], "DS-0002")                                              # nothing better than the id: it is not said twice
        self.put("trivy", sarif([{"rule": "DS-0002", "level": "error", "message": "m", "uri": "Dockerfile", "line": 1}],
                                [{"id": "DS-0002", "shortDescription": {"text": "x" * 300}}]))
        (long_one,) = static_import.candidates(self.run_dir)["candidates"]
        self.assertEqual(long_one["title"], "DS-0002: " + "x" * 100)

    def two_scanners(self, osv_rule="GHSA-xxxx-xxxx-xxxx", osv_message=None, trivy_message=None, trivy_version="1.0.0", package="demo-lib"):
        self.put("osv-scanner", sarif([{"rule": osv_rule, "level": "warning", "message": osv_message or self.OSV_MESSAGE, "uri": "file:///src/package-lock.json"}]))
        trivy = (trivy_message or self.TRIVY_MESSAGE).replace("demo-lib", package).replace("Installed Version: 1.0.0", "Installed Version: " + trivy_version)
        self.put("trivy", sarif([{"rule": "CVE-2099-0001", "level": "error", "message": trivy, "uri": "package-lock.json", "line": 14}]))
        return static_import.candidates(self.run_dir)

    def test_one_advisory_from_two_scanners_is_one_candidate(self):
        out = self.two_scanners()
        (c,) = out["candidates"]
        self.assertEqual(out["merged"], 1)
        self.assertEqual((c["tool"], c["severity"]), ("trivy", "high"))                        # the first by severity, the higher one
        self.assertEqual(c["also_reported_by"], ["osv-scanner"])
        self.assertEqual(c["advisory_ids"], ["CVE-2099-0001", "GHSA-xxxx-xxxx-xxxx"])
        self.assertEqual((out["skipped"], out["over_limit"]), (0, 0))
        self.assertEqual(c["id"], "SEC-d7e61481")                                              # the kept candidate keeps its id
        plain = self.two_scanners(osv_rule="CVE-2099-0001", osv_message="Package 'demo-lib@1.0.0' is vulnerable to 'cve-2099-0001'.")      # one id, spelled alike in any case
        self.assertEqual((len(plain["candidates"]), plain["merged"]), (1, 1))
        self.assertEqual(plain["candidates"][0]["advisory_ids"], ["CVE-2099-0001"])

    def stored_candidates(self):
        return json.loads((self.run_dir / "candidates/security-static.json").read_text())["candidates"]

    def test_the_scanners_evidence_in_two_imports_is_still_one_candidate(self):
        trivy = sarif([{"rule": "CVE-2099-0001", "level": "error", "message": self.TRIVY_MESSAGE, "uri": "package-lock.json", "line": 14}])
        self.put("osv-scanner", sarif([{"rule": "GHSA-xxxx-xxxx-xxxx", "level": "warning", "message": self.OSV_MESSAGE, "uri": "file:///src/package-lock.json"}]))
        first = self.cli("candidates", "--run", RUN)
        self.assertEqual((first.returncode, json.loads(first.stdout)["candidates"]), (0, 1), first.stderr)
        self.assertEqual([c["tool"] for c in self.stored_candidates()], ["osv-scanner"])
        self.put("trivy", trivy)                                                                  # the killed scanner is run again: its evidence arrives later and wins the merge
        second = self.cli("candidates", "--run", RUN)
        summary = json.loads(second.stdout)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((summary["candidates"], summary["merged"], summary["kept_from_earlier"]), (1, 1, 0))
        (kept,) = self.stored_candidates()
        self.assertEqual((kept["tool"], kept["id"], kept["also_reported_by"]), ("trivy", "SEC-d7e61481", ["osv-scanner"]))
        self.assertNotIn("merged_ids", json.loads((self.run_dir / "candidates/security-static.json").read_text()))     # bookkeeping of the command, not of the file
        third = json.loads(self.cli("candidates", "--run", RUN).stdout)                            # a third run changes nothing
        self.assertEqual((third["candidates"], third["kept_from_earlier"]), (1, 0))

    def test_a_file_written_before_the_merge_is_cleaned_of_the_folded_candidate(self):
        self.two_scanners()
        (kept,) = static_import.candidates(self.run_dir)["candidates"]
        osv = {"id": "SEC-c8d7cc93", "tool": "osv-scanner", "title": "demo-lib@1.0.0: GHSA-xxxx-xxxx-xxxx", "surface": "security", "kind": "security", "severity": "medium"}
        out = self.run_dir / "candidates/security-static.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"candidates": [kept, osv], "skipped": 0, "files": 2, "over_limit": 0}))      # two candidates for one advisory, as an earlier version wrote them
        summary = json.loads(self.cli("candidates", "--run", RUN).stdout)
        self.assertEqual((summary["candidates"], summary["merged"], summary["replaced"], summary["kept_from_earlier"]), (1, 1, 1, 0))
        self.assertEqual([c["id"] for c in self.stored_candidates()], ["SEC-d7e61481"])

    def test_advisories_of_other_packages_or_versions_or_ids_are_not_merged(self):
        for kwargs in ({"package": "other-lib", "osv_message": self.OSV_MESSAGE}, {"trivy_version": "2.0.0"},
                       {"osv_rule": "GHSA-zzzz-zzzz-zzzz", "osv_message": "Package 'demo-lib@1.0.0' is vulnerable to 'GHSA-zzzz-zzzz-zzzz'."}):
            with self.subTest(kwargs=kwargs):
                out = self.two_scanners(**kwargs)
                self.assertEqual((len(out["candidates"]), "merged" in out), (2, False), kwargs)
                for c in out["candidates"]:
                    self.assertNotIn("also_reported_by", c)

    def test_the_cap_counts_the_merged_list(self):
        self.two_scanners()
        self.put("opengrep", sarif([{"rule": "r%d" % n, "level": "note"} for n in range(2)]))
        with mock.patch.object(static_import, "MAX_CANDIDATES", 2):
            out = static_import.candidates(self.run_dir)
        self.assertEqual((len(out["candidates"]), out["over_limit"], out["merged"]), (2, 1, 1))        # 4 results, 3 candidates after merging, 1 over the cap of 2
        self.assertEqual(out["over_limit_by_severity"], {"low": 1})

    SUFFIX = " (path looks like a test, example or doc)"

    def test_a_secret_in_a_fixture_path_is_low_not_high(self):
        self.put("betterleaks", sarif([{"rule": "generic-api-key", "level": "error", "uri": "/src/src/app/config.py", "line": 7},
                                       {"rule": "generic-api-key", "level": "error", "uri": "/src/tests/fixtures/key.txt", "line": 3},
                                       {"rule": "generic-api-key", "level": "error", "uri": "/src/.env.example", "line": 1}]))
        self.put("opengrep", sarif([{"rule": "dq-python-pickle-load", "level": "error", "uri": "tests/x.py", "line": 4}]))
        found = {c["route"]: c for c in static_import.candidates(self.run_dir)["candidates"]}
        self.assertEqual([found[r]["severity"] for r in ("src/app/config.py", "tests/fixtures/key.txt", ".env.example")], ["high", "low", "low"])
        self.assertEqual(found["src/app/config.py"]["title"], "Secret detected: generic-api-key")
        for lowered in ("tests/fixtures/key.txt", ".env.example"):
            self.assertEqual(found[lowered]["title"], "Secret detected: generic-api-key" + self.SUFFIX)
        self.assertEqual(found["tests/x.py"]["severity"], "high")                                          # a non-secret oracle keeps its own rating
        self.assertEqual(found["tests/fixtures/key.txt"]["id"], "SEC-8679eb48")                           # the id does not hold the severity

    def test_only_generic_unverified_rules_are_lowered(self):
        rules = [("generic-api-key", "tests/a.txt", True), ("private-key", "docs/key.pem.md", True), ("aws-access-token", "tests/a.txt", False),
                 ("telegram-bot-api-token", "examples/bot.py", False), ("gcp-api-key", "fixtures/k.json", False), ("github-pat", "README.md", False)]
        self.put("betterleaks", sarif([{"rule": r, "level": "error", "uri": "/src/" + f, "line": 1} for r, f, _ in rules]))
        found = {(c["rule_id"], c["route"]): c for c in static_import.candidates(self.run_dir)["candidates"]}
        for rule, path, lowered in rules:
            with self.subTest(rule=rule):
                c = found[(rule, path)]
                self.assertEqual((c["severity"], c["title"].endswith(self.SUFFIX)), ("low", True) if lowered else ("high", False))
        self.put("betterleaks", sarif([{"rule": "generic-api-key", "level": "error", "uri": "/src/tests/a.txt", "line": 1, "properties": {"verified": True}}]))
        (verified,) = [c for c in static_import.candidates(self.run_dir)["candidates"]]
        self.assertEqual((verified["severity"], verified["title"]), ("high", "Secret detected: generic-api-key"))     # a verified result keeps its rating

    def test_trufflehog_keeps_a_verified_result_high_in_a_fixture_path(self):
        row = {"SourceMetadata": {"Data": {"Filesystem": {"file": "/src/tests/fixtures/a.pem", "line": 1}}}, "DetectorName": "PrivateKey", "Verified": False}
        specific = dict(row, DetectorName="Github", SourceMetadata={"Data": {"Filesystem": {"file": "/src/tests/fixtures/b.sh", "line": 2}}})
        proven = dict(row, Verified=True, SourceMetadata={"Data": {"Filesystem": {"file": "/src/tests/fixtures/c.pem", "line": 3}}})
        self.put("trufflehog", "\n".join(json.dumps(r) for r in (row, specific, proven)) + "\n", name="trufflehog.ndjson")
        found = {c["route"]: c["severity"] for c in static_import.candidates(self.run_dir)["candidates"]}
        self.assertEqual(found, {"tests/fixtures/a.pem": "low", "tests/fixtures/b.sh": "high", "tests/fixtures/c.pem": "high"})

    def test_a_fixture_path_is_a_segment_or_a_name_ending(self):
        for path, low in (("test/a.txt", True), ("src/__tests__/a.txt", True), ("spec/a", True), ("a/fixture/b", True), ("testdata/x", True), ("mocks/x", True),
                          ("example/x", True), ("a/docs/x.txt", True), ("samples/x", True), ("config.sample", True), ("notes.md", True), ("guide.rst", True),
                          ("src/latest/a.txt", False), ("src/contest.txt", False), ("src/app.py", False), ("docs", False), ("testing/a", False)):
            self.assertEqual(static_import._fixture_path(path), low, path)

    def test_a_decision_can_rate_a_lowered_secret_back(self):
        self.put("betterleaks", sarif([{"rule": "generic-api-key", "level": "error", "uri": "/src/tests/fixtures/key.txt", "line": 3}]))
        r = self.decide({"SEC-8679eb48": {"decision": "accept", "reason": "it is issued", "severity": "high"}})
        self.assertEqual(r.returncode, 0, r.stderr)
        (finding,) = self.stored()
        self.assertEqual(finding["severity"], "high")

    def three(self):
        """Three static candidates (two secrets and a dependency) of one run; returns their ids in order."""
        self.put("opengrep", sarif([{"rule": "dq-python-pickle-load", "level": "error", "message": "pickle.loads on input", "uri": "app/jobs.py", "line": 4},
                                    {"rule": "dq-python-yaml-unsafe-load", "level": "error", "message": "yaml.load on input", "uri": "app/jobs.py", "line": 9}]))
        self.put("betterleaks", sarif([{"rule": "generic-api-key", "level": "error", "uri": "/src/src/app/config.py", "line": 7}]))
        found = static_import.candidates(self.run_dir)["candidates"]
        return [c["id"] for c in sorted(found, key=lambda c: (c["oracle"] == "secrets", c["signature"]))]         # the two code candidates, then the secret

    def test_an_accepted_candidate_can_set_a_title_and_keeps_its_reason(self):
        first, second, _third = self.three()
        r = self.decide({first: {"decision": "accept", "reason": "input reaches the call", "title": "Demo title", "expected": "Use a constant"},
                         second: {"decision": "known", "reason": "tracked in the backlog"}})
        self.assertEqual(r.returncode, 0, r.stderr)
        by_sig = {f["signature"]: f for f in self.stored()}
        accepted = next(f for f in by_sig.values() if f["title"] == "Demo title")
        self.assertEqual(accepted["expected"], "Use a constant")
        self.assertEqual(accepted["steps"], ["Triage reason: input reaches the call"])
        known = next(f for f in by_sig.values() if f["title"] != "Demo title")
        self.assertEqual((known["status"], known["steps"]), ("known", ["Triage reason: tracked in the backlog"]))
        self.assertNotIn("expected", known)                                                         # nobody gave one: the scanner's finding has none
        self.assertEqual(json.loads(r.stdout), {"triage": str(self.run_dir / "triage.json"), "findings_created": 2, "accept": 1, "reject": 0, "known": 1, "duplicate": 0})

    def test_a_rated_and_titled_acceptance_keeps_the_rating_step_before_the_reason(self):
        first = self.three()[0]
        self.assertEqual(self.decide({first: {"decision": "accept", "reason": "it is real", "severity": "low"}}).returncode, 0)
        (finding,) = self.stored()
        self.assertEqual(finding["steps"], ["Rated by the triage decision: severity low, was high.", "Triage reason: it is real"])

    def test_a_title_and_an_expected_text_are_masked_and_bounded(self):
        first = self.three()[0]
        masked = self.decide({first: {"decision": "accept", "reason": "real", "title": "key api_key=abcdef0123456789abcdef leaked", "expected": "rotate it"}})
        self.assertEqual(masked.returncode, 0, masked.stderr)
        self.assertNotIn("abcdef0123456789abcdef", (self.run_dir / "findings.jsonl").read_text())
        for bad in ({"title": ""}, {"title": "x" * 161}, {"title": 5}, {"expected": ""}, {"expected": "x" * 301}, {"title": "a\nb"}):
            r = self.decide({first: {"decision": "accept", "reason": "real", **bad}})
            self.assertEqual(r.returncode, 2, (bad, r.stderr))

    def test_a_duplicate_decision_stores_nothing_and_names_the_original(self):
        first, second, _third = self.three()
        r = self.decide({first: {"decision": "accept", "reason": "real"}, second: {"decision": "duplicate", "reason": "the same call, another line", "of": first}})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.stored()), 1)
        self.assertEqual(json.loads(r.stdout)["duplicate"], 1)
        self.assertEqual({k: self.triage()[second][k] for k in ("decision", "of", "reason")}, {"decision": "duplicate", "of": first, "reason": "the same call, another line"})
        self.assertNotIn("of", self.triage()[first])

    def test_a_duplicate_without_of_is_a_usage_error(self):
        first, second, _third = self.three()
        ghost = "SEC-00000000"
        for entry in ({"decision": "duplicate", "reason": "same"}, {"decision": "duplicate", "reason": "same", "of": ghost},
                      {"decision": "duplicate", "reason": "same", "of": second}, {"decision": "duplicate", "reason": "same", "of": "x"},
                      {"decision": "duplicate", "reason": "same", "of": first, "title": "t"}, {"decision": "duplicate", "reason": "same", "of": first, "expected": "e"},
                      {"decision": "duplicate", "reason": "same", "of": first, "severity": "low"}, {"decision": "accept", "reason": "same", "of": first},
                      {"decision": "reject", "reason": "same", "of": first}, {"decision": "reject", "reason": "same", "title": "t"},
                      {"decision": "reject", "reason": "same", "expected": "e"}, {"decision": "accept", "reason": "same", "colour": "red"}):
            r = self.decide({second: entry})
            self.assertEqual(r.returncode, 2, (entry, r.stderr))
            self.assertFalse((self.run_dir / "findings.jsonl").exists() or (self.run_dir / "triage.json").exists(), entry)
        self.assertEqual(self.decide({first: {"decision": "duplicate", "reason": "same", "of": first}}).returncode, 2)          # not a duplicate of itself

    def put_dast(self, ids, name="dast-zap.json"):
        folder = self.run_dir / "candidates"
        folder.mkdir(exist_ok=True)
        (folder / name).write_text(json.dumps({"candidates": [{"id": i, "tool": "zap", "signature": "zap|zap-10038|GET|/a|-", "title": "demo", "surface": "security"} for i in ids]}))

    def test_a_dynamic_candidate_can_be_rejected_with_a_record(self):
        self.put_dast(["DAST-0a1b2c3d", "DAST-1a1b2c3d"])
        r = self.decide({"DAST-0a1b2c3d": {"decision": "reject", "reason": "a missing header on a static page"},
                         "DAST-1a1b2c3d": {"decision": "duplicate", "reason": "same header, another route", "of": "DAST-0a1b2c3d"}})
        self.assertEqual(r.returncode, 0, r.stderr)
        table = self.triage()
        self.assertEqual((table["DAST-0a1b2c3d"]["decision"], table["DAST-0a1b2c3d"]["tool"], table["DAST-0a1b2c3d"]["signature"]), ("reject", "zap", "zap|zap-10038|GET|/a|-"))
        self.assertEqual((table["DAST-1a1b2c3d"]["decision"], table["DAST-1a1b2c3d"]["of"]), ("duplicate", "DAST-0a1b2c3d"))
        self.assertFalse((self.run_dir / "findings.jsonl").exists())
        self.assertEqual(json.loads(r.stdout)["reject"], 1)

    def test_a_dynamic_candidate_is_not_accepted_without_two_reproductions(self):
        self.put_dast(["DAST-0a1b2c3d"])
        for decision in ("accept", "known"):
            r = self.decide({"DAST-0a1b2c3d": {"decision": decision, "reason": "real"}})
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("confirm it first: dast_cmd.py replay twice, then findings.py add --candidate", r.stderr)
            self.assertIn("replay", r.stderr)
        self.assertFalse((self.run_dir / "triage.json").exists())
        r = self.decide({"DAST-ffffffff": {"decision": "reject", "reason": "noise"}})
        self.assertEqual(r.returncode, 2)
        self.assertIn("no candidate DAST-ffffffff", r.stderr)
        self.put_dast(["DAST-0a1b2c3d"], name="dast-copy.json")                                       # two files carry the id: the lookup refuses it
        self.assertEqual(self.decide({"DAST-0a1b2c3d": {"decision": "reject", "reason": "noise"}}).returncode, 2)
        self.assertFalse((self.run_dir / "triage.json").exists())

    def test_a_static_duplicate_of_a_dynamic_candidate_is_refused(self):
        first = self.three()[0]
        self.put_dast(["DAST-0a1b2c3d"])
        self.assertEqual(self.decide({first: {"decision": "duplicate", "reason": "same", "of": "DAST-0a1b2c3d"}}).returncode, 2)
        self.assertEqual(self.decide({"DAST-0a1b2c3d": {"decision": "duplicate", "reason": "same", "of": first}}).returncode, 2)

    def test_a_reason_may_not_state_a_secrets_length_or_prefix(self):
        _first, _second, secret = self.three()
        for reason in ("the value is 40 chars long", "it is 32 characters", "key starts with AKIA", "begins with ghp_", "a 20-char token", "prefix is sk-", "length 24", "40 bytes of base64"):
            r = self.decide({secret: {"decision": "reject", "reason": reason}})
            self.assertEqual(r.returncode, 2, (reason, r.stderr))
            self.assertIn("length or prefix", r.stderr)
            self.assertIn("leaks", r.stderr)
        self.assertFalse((self.run_dir / "triage.json").exists())
        for reason in ("a demo value in the sample config", "the file is under tests/ and never deployed"):
            self.assertEqual(self.decide({secret: {"decision": "reject", "reason": reason}}).returncode, 0, reason)
        first = self.three()[0]                                                                      # another oracle: a reason may say what it likes
        self.assertEqual(self.decide({first: {"decision": "reject", "reason": "the call takes 40 chars of input and starts with a quote"}}).returncode, 0)


class Mobile(unittest.TestCase):
    """Plan 4 task 12: mobsfscan's SARIF and MobSF's reduced report as `SEC-` candidates."""

    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN

    def put(self, tool, name, text):
        folder = self.run_dir / "evidence/security" / tool
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)

    def test_the_mastg_id_of_a_rule_goes_into_the_signature_only_when_the_tool_gives_one(self):
        self.put("mobsfscan", "mobsfscan.sarif", (PLUGIN / "tests/fixtures/mobsfscan/out.sarif.json").read_text())
        found = {c["rule_id"]: c for c in static_import.candidates(self.run_dir)["candidates"]}
        self.assertTrue(found["android_logging"]["signature"].endswith("|42|MASTG-TEST-0231"))
        self.assertTrue(found["android_hardcoded"]["signature"].endswith("|17"))
        self.assertEqual(static_import.mastg_of({"tags": ["a", ["x MASTG-TEST-0235 y"]]}), "MASTG-TEST-0235")
        self.assertEqual(static_import.mastg_of("none", {"a": 1}, ["MASTG-TEST-12"]), None)         # four digits, as the MASTG numbers them
        self.assertEqual(static_import.mastg_of({"a": {"b": {"c": {"d": {"e": "MASTG-TEST-0001"}}}}}), None)   # four levels down at most
        # a signature that differs by the MASTG id is another candidate id, one that does not stays the same
        again = static_import.candidates(self.run_dir)["candidates"]
        self.assertEqual({c["id"] for c in again}, {c["id"] for c in found.values()})

    def test_a_mobsf_document_of_another_schema_or_a_bad_row_is_skipped_and_counted(self):
        rows = [{"section": "code_analysis", "rule": "a", "severity": "high", "files": [{"file": "A.java", "lines": [3]}]},
                {"section": "code_analysis", "rule": "", "severity": "high", "files": []},
                {"section": "code_analysis", "rule": "b", "severity": "catastrophic", "files": []}, "x",
                {"section": "manifest_analysis", "rule": "c", "severity": "low", "description": "d", "files": [], "cwe": "not a cwe", "mastg": "nope"}]
        self.put("mobsf", "mobsf.json", json.dumps({"schema": static_import.MOBSF_SCHEMA, "findings": rows}))
        out = static_import.candidates(self.run_dir)
        self.assertEqual(sorted(c["rule_id"] for c in out["candidates"]), ["code_analysis.a", "manifest_analysis.c"])
        self.assertEqual((out["files"], out["skipped"]), (1, 3))
        by_rule = {c["rule_id"]: c for c in out["candidates"]}
        self.assertNotIn("cwe", by_rule["manifest_analysis.c"])
        self.assertEqual(by_rule["manifest_analysis.c"]["signature"], "manifest_analysis.c|-|0")
        self.assertEqual(by_rule["manifest_analysis.c"]["route"], "(project)")
        self.put("mobsf", "mobsf.json", json.dumps({"schema": "something/else@1", "findings": rows}))
        out = static_import.candidates(self.run_dir)
        self.assertEqual((out["candidates"], out["files"], out["skipped"]), ([], 0, 1))

    def test_only_mobsf_json_is_read_as_a_mobsf_document(self):
        document = json.dumps({"schema": static_import.MOBSF_SCHEMA, "findings": [{"section": "code_analysis", "rule": "a", "severity": "high", "files": []}]})
        self.put("syft", "mobsf.json", document)                         # the name of a MobSF file in another tool's folder
        self.put("mobsf", "other.json", document)                        # another name in MobSF's own
        self.put("trivy", "sbom.cdx.json", document)
        out = static_import.candidates(self.run_dir)
        self.assertEqual((out["candidates"], out["files"]), ([], 0))


class Clip(unittest.TestCase):
    def test_clip_scrubs_once(self):                                        # plan 4 task 1 (A4)
        with mock.patch.object(secrets_scrub, "scrub", wraps=secrets_scrub.scrub) as scrub, \
                mock.patch.object(secrets_scrub, "scrub_values", wraps=secrets_scrub.scrub_values) as values:
            shown = static_import._clip("a  token\n  b: Bearer abcdefghijklmnopqrstuvwxyz0123456789", 200)
        self.assertEqual((scrub.call_count, values.call_count), (1, 0))
        self.assertEqual(shown.split(" ")[:3], ["a", "token", "b:"])
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz0123456789", shown)
        self.assertEqual(len(static_import._clip("x" * 500, 40)), 40)


class LoopbackHostsAgree(unittest.TestCase):
    """`static_import._loopback` (which demotes a MobSF row of the cleartext patch) and `manifest_patch.is_loopback_host` (which decides what the patch allows) are two copies, because security-qa must not
    import a mobile-qa module. They are tied here so that they cannot drift apart: a host that the patch allows is a host whose row is demoted, and no other."""

    HOSTS = ("localhost", "127.0.0.1", "127.5.5.5", "::1", "::ffff:127.0.0.1", "0.0.0.0", "10.0.0.1", "example.com", "localhost.example")

    def test_both_read_every_host_alike(self):
        import manifest_patch
        for host in self.HOSTS:
            with self.subTest(host=host):
                self.assertEqual(static_import._loopback(host), manifest_patch.is_loopback_host(host))
        self.assertEqual([h for h in self.HOSTS if static_import._loopback(h)], ["localhost", "127.0.0.1", "127.5.5.5", "::1"])      # and the answer is the narrow one


if __name__ == "__main__":
    unittest.main()
