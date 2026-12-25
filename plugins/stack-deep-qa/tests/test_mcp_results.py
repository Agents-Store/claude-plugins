"""Plan 5, task 7: `mcp_results.py`, the read-only importer of what `mcp_cmd.py` left in `runs/<run>/mcp/`.

The folders are written by hand in the shapes `mcp_cmd.py` writes (and, for the suite's own `checks.json`, the shape the research documents: Task 19 records the real one)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
from unittest import mock

from helpers import *  # noqa: F401,F403
import findings
import importkit
import mcp_results
import paths
import secrets_scrub

RUN = "20261204-101500-abcd"
FIXTURES_MCP = FIXTURES / "mcp"
SECRET = "demo-secret-value-7"
ROOT = "/"
BIDI = chr(0x202e)
STAMP = "2026-12-13T10-00-00-000Z"


def check(check_id, status="SUCCESS", message=None, **extra):
    made = {"id": check_id, "name": check_id, "description": "the check %s" % check_id, "status": status, "timestamp": "2026-12-13T10:00:00.000Z"}
    if message is not None:
        made["errorMessage"] = message
    made.update(extra)
    return made


class Base(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.mcp = self.run_dir / "mcp"
        self.mcp.mkdir(parents=True)
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def write(self, relative, document):
        path = self.mcp / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document) if not isinstance(document, str) else document, encoding="utf-8")
        return path

    def inventory(self, version="2025-11-25", era=None):
        self.write("inventory/initialize.json", {"schema": "deep-qa/mcp-inventory@1", "kind": "initialize", "era": era or ("modern" if version == "2026-07-28" else "legacy"),
                                                 "protocol_version": version, "capabilities": {"tools": {}}})

    def conformance(self, number, requirements, scenarios, bridged=True):
        era = "modern" if requirements == "2026-07-28" else "legacy"
        self.write("conformance/%d/invocation.json" % number, {"schema": "deep-qa/mcp-invocation@1", "tool": "conformance", "requirements": requirements, "scenario": None, "era": era,
                                                                "transport": "stdio" if bridged else "http", "bridged": bridged})
        for scenario, checks in scenarios.items():
            self.write("conformance/%d/results/server-%s-%s/checks.json" % (number, scenario, STAMP), checks)

    def call(self, n, method="tools/list", status="ok", exit_code=0, result=None, stderr="", argv=None, era="legacy"):
        self.write("calls/%d.json" % n, {"schema": "deep-qa/mcp-call@1", "n": n, "method": method, "era": era, "class": "observe", "target": "mcp:demo-server", "transport": "stdio",
                                          "argv": argv or ["--cli", "--method", method], "exit": exit_code, "status": status, "result": result, "stderr": stderr, "counts": {}, "hidden": {},
                                          "seconds": 0.1})

    def run_candidates(self):
        return mcp_results.candidates(self.mcp, run_dir=self.run_dir)


class Classify(unittest.TestCase):
    FIXTURE_BOUND = ("tools-call-simple-text", "tools-call-image", "tools-call-error", "resources-read-text", "resources-read-binary", "resources-templates-read", "prompts-get-simple",
                     "prompts-get-with-args", "input-required-result-basic", "input-required-result-retry", "tasks-get", "tasks-cancel", "completion-complete", "server-stateless",
                     "sep-2164-resource-not-found", "json-schema-2020-12", "unknown-future-scenario")

    def test_fixture_bound_scenarios_are_not_applicable_never_failures(self):                       # Review Focus 4
        for scenario in self.FIXTURE_BOUND:
            for bridged in (True, False):
                got = mcp_results.classify_check(scenario, check("tools-call-simple-text", "FAILURE", "tool test_simple_text not found"), bridged=bridged)
                self.assertEqual(got, "not_applicable", (scenario, bridged))
                self.assertEqual(mcp_results.classify_check(scenario, check("anything", "FAILURE", "x"), bridged=bridged), "not_applicable", scenario)

    def test_structure_scenarios_and_wire_schema_checks_are_scored(self):
        for scenario in mcp_results.STRUCTURE_SCENARIOS:
            self.assertEqual(mcp_results.classify_check(scenario, check("tools-list", "FAILURE", "no inputSchema"), bridged=False), "fail", scenario)
            self.assertEqual(mcp_results.classify_check(scenario, check("tools-list", "SUCCESS"), bridged=False), "pass", scenario)
        # the wire check is scored in EVERY scenario, also one whose reference tool the server does not have
        for scenario in self.FIXTURE_BOUND + mcp_results.STRUCTURE_SCENARIOS:
            self.assertEqual(mcp_results.classify_check(scenario, check("wire-schema-valid", "FAILURE", "bad message"), bridged=False), "fail", scenario)
            self.assertEqual(mcp_results.classify_check(scenario, check("wire-schema-valid", "SUCCESS"), bridged=False), "pass", scenario)
        self.assertEqual(mcp_results.classify_check("tools-list", check("x", "WARNING"), bridged=False), "pass")      # a warning is not a failure
        self.assertEqual(mcp_results.classify_check("tools-list", check("x", "SKIPPED"), bridged=False), "not_applicable")
        for odd in ({"id": "x"}, {"id": "x", "status": None}, {"id": "x", "status": True}, {"id": "x", "status": ""}, {"id": "x", "status": 7}, {"id": "x", "status": "BROKEN"}):
            for scenario in ("tools-list", "tools-call-simple-text"):
                self.assertEqual(mcp_results.classify_check(scenario, odd, bridged=False), "unknown", (scenario, odd))      # never a pass: a status nobody knows proves nothing
        self.assertEqual(mcp_results.classify_check("tools-list", check("x", "failure", "lower case"), bridged=False), "fail")

    def test_harness_error_check_is_a_failed_run(self):
        for scenario in ("tools-list", "tools-call-simple-text", "anything"):
            for bridged in (True, False):
                self.assertEqual(mcp_results.classify_check(scenario, check("wire-schema-harness-error", "FAILURE", "the harness sent a bad message"), bridged=bridged), "harness_error")
        self.assertEqual(mcp_results.classify_check("tools-list", check("wire-schema-harness-error", "SUCCESS"), bridged=False), "pass")

    def test_elicitation_sampling_and_roots_through_the_bridge_are_skipped_bridge(self):
        for scenario in ("elicitation-sep1034-defaults", "elicitation-sep1330-enums", "tools-call-sampling", "tools-call-elicitation", "sampling-basic", "roots-list", "tools-call-roots"):
            for status in ("FAILURE", "SUCCESS"):
                self.assertEqual(mcp_results.classify_check(scenario, check("wire-schema-valid", status, "x" if status == "FAILURE" else None), bridged=True), "skipped_bridge", scenario)
            self.assertNotEqual(mcp_results.classify_check(scenario, check("c", "FAILURE", "x"), bridged=False), "skipped_bridge", scenario)      # direct HTTP: not set aside by the bridge
        for scenario in ("tools-list", "resources-list", "tools-call-simple-text", "caching"):
            self.assertNotEqual(mcp_results.classify_check(scenario, check("c", "FAILURE", "x"), bridged=True), "skipped_bridge", scenario)
        self.assertEqual(mcp_results.classify_check("tools-call-elicitation", check("wire-schema-harness-error", "FAILURE", "x"), bridged=True), "harness_error")

    def test_the_scenario_comes_from_the_result_folder_name(self):
        self.assertEqual(mcp_results.scenario_of("server-tools-list-2026-12-13T10-00-00-000Z"), "tools-list")
        self.assertEqual(mcp_results.scenario_of("server-sep-2164-resource-not-found-2026-12-13T10-00-00-000Z"), "sep-2164-resource-not-found")
        self.assertEqual(mcp_results.scenario_of("server-caching-1765620000123"), "caching")
        self.assertEqual(mcp_results.scenario_of("server-caching"), "caching")
        self.assertEqual(mcp_results.scenario_of("other"), "other")


class Conformance(Base):
    def test_candidates_carry_the_spec_revision_and_the_era(self):
        self.inventory("2025-11-25")
        checks = json.loads((FIXTURES_MCP / "conformance-checks.json").read_text())
        self.conformance(1, "2025-11-25", {"tools-list": checks, "tools-call-simple-text": [check("tools-call-simple-text", "FAILURE", "no tool test_simple_text"),
                                                                                         check("wire-schema-valid", "SUCCESS")]})
        result = self.run_candidates()
        self.assertEqual(len(result["candidates"]), 1)
        wire = result["candidates"][0]
        self.assertEqual((wire["oracle"], wire["severity"], wire["oracle_level"], wire["surface"], wire["kind"]), ("wire-schema", "high", 1, "mcp", "bug"))
        self.assertEqual(wire["env"], {"spec_revision": "2025-11-25", "protocol_era": "legacy"})
        self.assertRegex(wire["id"], r"MCP-[0-9a-f]{8}$")
        self.assertEqual(wire["id"], "MCP-" + importkit.sha16("mcp", "tools-list", "wire-schema", wire["signature"])[:8])
        self.assertEqual(wire["route"], "tools-list")
        self.assertEqual(result["scored"], {"pass": 2, "fail": 1, "not_applicable": 1, "skipped_bridge": 0, "harness_error": 0, "unknown": 0})
        self.assertEqual(result["set_aside"], [{"scenario": "tools-call-simple-text", "why": "bound to the suite's reference server", "checks": 1}])
        evidence = json.loads((self.run_dir / wire["evidence"][0]).read_text())
        self.assertEqual((evidence["protocolEra"], evidence["specRevision"], evidence["oracle"], evidence["id"]), ("legacy", "2025-11-25", "wire-schema", wire["id"]))
        self.assertIn("inputSchema", evidence["excerpt"])

    def test_a_structure_scenario_failure_is_a_protocol_violation(self):
        self.conformance(1, "2026-07-28", {"caching": [check("caching", "FAILURE", "tools/list carries no ttlMs")], "dns-rebinding-protection": [check("dns", "FAILURE", "Host header not checked")]}, bridged=False)       # an http server: the Host check is its own
        result = self.run_candidates()
        self.assertEqual(sorted((c["oracle"], c["severity"], c["route"]) for c in result["candidates"]),
                         [("protocol-violation", "medium", "caching"), ("protocol-violation", "medium", "dns-rebinding-protection")])
        for candidate in result["candidates"]:
            self.assertEqual(candidate["env"], {"spec_revision": "2026-07-28", "protocol_era": "modern"})        # no inventory: the requirement set names both

    def test_the_recorded_dns_rebinding_failure_of_a_bridged_stdio_server_is_the_bridges_and_never_a_candidate(self):
        recorded = json.loads((FIXTURES / "mcp/live/conformance-checks-dns-rebinding.json").read_text())             # a clean FastMCP stdio server behind mcp-proxy 6.11.8, 0.2.0-alpha.12 (task 19)
        failed = [c for c in recorded if c["status"] == "FAILURE"]
        self.assertEqual([c["id"] for c in failed], ["localhost-host-rebinding-rejected"])
        self.assertEqual(mcp_results.classify_check("dns-rebinding-protection", failed[0], bridged=True), "skipped_bridge")
        self.assertEqual(mcp_results.classify_check("dns-rebinding-protection", failed[0], bridged=False), "fail")      # an http server that answers any Host is the server's own defect
        self.conformance(1, "2026-07-28", {"dns-rebinding-protection": recorded})
        result = self.run_candidates()
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["scored"]["skipped_bridge"], len(recorded))
        self.assertIn({"scenario": "dns-rebinding-protection", "why": "the HTTP layer is the bridge's", "checks": 1}, result["set_aside"])
        self.conformance(2, "2026-07-28", {"dns-rebinding-protection": recorded}, bridged=False)
        self.assertEqual([c["route"] for c in self.run_candidates()["candidates"]], ["dns-rebinding-protection"])

    def test_the_recorded_invalid_listing_of_a_bridged_server_is_a_protocol_violation_of_the_structure_scenario(self):
        recorded = json.loads((FIXTURES / "mcp/live/conformance-checks-tools-list-wire-defect.json").read_text())      # a hand-written stdio server that lists `inputSchema.type: array`, through mcp-proxy (task 19)
        self.assertEqual([(c["id"], c["status"]) for c in recorded], [("tools-list", "FAILURE"), ("wire-schema-valid", "SUCCESS")])
        self.assertEqual([mcp_results.classify_check("tools-list", c, bridged=True) for c in recorded], ["fail", "pass"])
        self.conformance(1, "2025-11-25", {"tools-list": recorded})
        found = self.run_candidates()["candidates"]
        self.assertEqual([(c["oracle"], c["route"]) for c in found], [("protocol-violation", "tools-list")])
        self.assertIn("inputSchema", found[0]["actual"])

    def test_the_lifecycle_pattern_matches_the_real_check_ids_of_both_wires_and_only_those(self):             # the ids of the suite 0.2.0-alpha.12 against a clean FastMCP server (task 19)
        recorded = json.loads((FIXTURES / "mcp/live/conformance-check-ids.json").read_text())
        lifecycle = {"2025-11-25": ["server-initialize", "server-session-initialized-accepted"],
                     "2026-07-28": ["sep-2575-discover-capabilities-match-handlers"]}
        for revision, names in lifecycle.items():
            real = {i for ids in recorded[revision].values() for i in ids}
            for name in names:
                self.assertIn(name, real, (revision, name))
                self.assertIsNotNone(mcp_results.LIFECYCLE_CHECK.search(name), name)
        for revision, scenarios in recorded.items():
            for scenario in ("tools-list", "resources-list", "prompts-list", "caching"):
                for check in scenarios.get(scenario, []):
                    self.assertIsNone(mcp_results.LIFECYCLE_CHECK.search(check), (revision, scenario, check))       # a structure check is no lifecycle check

    def test_the_two_requirement_sets_of_a_dual_era_server_give_one_candidate_each(self):
        failing = {"tools-list": [check("tools-list", "FAILURE", "no description")]}
        self.conformance(1, "2025-11-25", failing)
        self.conformance(2, "2026-07-28", failing)
        result = self.run_candidates()
        self.assertEqual(sorted(c["env"]["spec_revision"] for c in result["candidates"]), ["2025-11-25", "2026-07-28"])
        self.assertEqual(len({c["id"] for c in result["candidates"]}), 2)
        again = self.run_candidates()
        self.assertEqual([c["id"] for c in again["candidates"]], [c["id"] for c in result["candidates"]])     # stable ids

    def test_harness_error_is_a_failed_run_and_never_a_candidate(self):
        self.conformance(1, "2025-11-25", {"tools-list": [check("tools-list", "FAILURE", "no tools"), check("wire-schema-harness-error", "FAILURE", "the harness sent a bad ping")],
                                             "resources-list": [check("resources-list", "FAILURE", "no uri")]})
        result = self.run_candidates()
        self.assertEqual([c["route"] for c in result["candidates"]], ["resources-list"])                      # the scenario with the harness error is not scored at all
        self.assertEqual(result["scored"]["harness_error"], 1)
        self.assertEqual(len(result["failed_runs"]), 1)
        self.assertIn("tools-list", result["failed_runs"][0]["source"])
        self.assertIn("a failed run, not a finding", " ".join(o["message"] for o in result["other"]))

    def test_an_era_mismatch_in_a_run_is_a_failed_run_with_a_hint_not_candidates(self):
        every = "UnsupportedProtocolVersion -32022: supported 2025-11-25"
        self.conformance(1, "2026-07-28", {"tools-list": [check("tools-list", "FAILURE", every), check("wire-schema-valid", "FAILURE", every)],
                                             "resources-list": [check("resources-list", "FAILURE", every)]})
        result = self.run_candidates()
        self.assertEqual(result["candidates"], [])
        self.assertEqual(len(result["failed_runs"]), 1)
        self.assertIn("--requirements 2025-11-25", result["failed_runs"][0]["hint"])
        # the check of the lifecycle itself carries it: the other failures are its consequence
        shutil.rmtree(self.mcp / "conformance")
        self.conformance(1, "2025-11-25", {"server-initialize": [check("initialize", "FAILURE", "server/discover failed: -32022")], "tools-list": [check("tools-list", "FAILURE", "no tools")]})
        again = self.run_candidates()
        self.assertEqual(again["candidates"], [])
        self.assertEqual(again["failed_runs"][-1]["hint"][-10:], "2026-07-28")

    def test_a_401_answer_is_never_a_wire_schema_candidate(self):                       # plan 6, T4, item 13
        denied = "HTTP 401 Unauthorized: the endpoint needs a credential"
        # the lifecycle check carries the 401: every other failure of the run is its consequence
        self.conformance(1, "2025-11-25", {"server-initialize": [check("initialize", "FAILURE", denied)],
                                             "tools-list": [check("wire-schema-valid", "FAILURE", "no tools"), check("tools-list", "FAILURE", "no tools")]}, bridged=False)
        result = self.run_candidates()
        self.assertEqual(result["candidates"], [])
        self.assertEqual(len(result["failed_runs"]), 1)
        self.assertIn("--role", result["failed_runs"][0]["hint"])
        self.assertEqual([n["source"] for n in result["not_scored"]], ["conformance/1"])
        self.assertIn("401", result["not_scored"][0]["why"])
        self.assertEqual(result["scored"]["fail"], 0)
        # the suite's own structured status does the same for one check of any scenario, and only for that check
        shutil.rmtree(self.mcp / "conformance")
        self.conformance(1, "2025-11-25", {"tools-list": [check("wire-schema-valid", "FAILURE", "rejected", details={"statusCode": 401})],
                                             "tools-call-simple-text": [check("wire-schema-valid", "FAILURE", "bad message")]}, bridged=False)
        found = self.run_candidates()
        self.assertEqual([(c["oracle"], c["route"]) for c in found["candidates"]], [("wire-schema", "tools-call-simple-text")])
        self.assertEqual(found["scored"]["fail"], 1)
        self.assertEqual([n["source"] for n in found["not_scored"]], ["conformance/1"])
        # a word that only looks like it (a port, an id) is not a 401
        shutil.rmtree(self.mcp / "conformance")
        self.conformance(1, "2025-11-25", {"tools-list": [check("wire-schema-valid", "FAILURE", "bad message at port 14015, id 4010")]}, bridged=False)
        self.assertEqual([c["oracle"] for c in self.run_candidates()["candidates"]], ["wire-schema"])

    def test_a_failing_check_that_only_quotes_a_401_is_still_scored_and_classified(self):       # server text is data (fix round 1)
        quoted = "the tool description says: 'returns 401 Unauthorized when the token is missing' and www-authenticate"
        self.conformance(1, "2025-11-25", {"tools-list": [check("wire-schema-valid", "FAILURE", quoted), check("tools-list", "FAILURE", quoted)],
                                             "server-initialize": [check("initialize", "SUCCESS")]}, bridged=False)
        result = self.run_candidates()
        self.assertEqual(sorted(c["oracle"] for c in result["candidates"]), ["protocol-violation", "wire-schema"])
        self.assertEqual(result["scored"]["fail"], 2)                                         # counted, never dropped for its words
        self.assertEqual((result["failed_runs"], result["not_scored"]), ([], []))
        self.assertFalse(mcp_results.unauthorized(check("wire-schema-valid", "FAILURE", quoted)))
        self.assertTrue(mcp_results.unauthorized(check("initialize", "FAILURE", "HTTP 401")))
        self.assertTrue(mcp_results.unauthorized(check("x", "FAILURE", "no", details={"statusCode": 401})))
        self.assertFalse(mcp_results.unauthorized(check("x", "FAILURE", "no", details={"statusCode": True})))
        self.assertFalse(mcp_results.unauthorized(check("x", "FAILURE", "no", details={"statusCode": "401"})))

    def test_a_429_and_a_transport_failure_are_marked_as_what_they_are_and_counted_apart_from_protocol_violations(self):          # plan 6, lane mcp A2
        limited = check("tools-list", "FAILURE", "rate limited", details={"statusCode": 429})
        refused = check("resources-list", "FAILURE", "Failed: connect ECONNREFUSED 127.0.0.1")
        self.conformance(1, "2025-11-25", {"tools-list": [limited, check("wire-schema-valid", "FAILURE", "Too Many Requests")], "resources-list": [refused],
                                             "prompts-list": [check("prompts-list", "FAILURE", "prompts[0].name must be a string")]}, bridged=False)
        result = self.run_candidates()
        self.assertEqual([(c["oracle"], c["route"]) for c in result["candidates"]], [("protocol-violation", "prompts-list")])      # the one real failure is the only candidate
        self.assertEqual(result["scored"]["fail"], 1)                                                                            # `scored` keeps its keys and counts only what was scored
        self.assertEqual(result["transient"], {"rate_limited": 2, "transport_error": 1})
        self.assertEqual(sorted(n["checks"] for n in result["not_scored"]), [1, 2])
        self.assertTrue(all(n["source"] == "conformance/1" and "not a protocol violation" in n["why"] for n in result["not_scored"]), result["not_scored"])
        self.assertEqual(len(result["failed_runs"]), 2)
        # the same words quoted inside a server's own text are data, and the check is scored as usual
        shutil.rmtree(self.mcp / "conformance")
        quoted = "Invalid result for tools/list: the description says 'returns 429 Too Many Requests, fetch failed or ECONNRESET'"
        self.conformance(1, "2025-11-25", {"tools-list": [check("tools-list", "FAILURE", quoted)]}, bridged=False)
        again = self.run_candidates()
        self.assertEqual((again["scored"]["fail"], again["transient"], again["not_scored"]), (1, {"rate_limited": 0, "transport_error": 0}, []))
        # the pure readers
        self.assertEqual(mcp_results.transient(check("x", "FAILURE", "no", details={"statusCode": 429})), "rate_limited")
        self.assertIsNone(mcp_results.transient(check("x", "FAILURE", "429 Too Many Requests", details={"statusCode": 200})))              # a structured status decides
        self.assertIsNone(mcp_results.transient(check("x", "FAILURE", "no", details={"statusCode": True})))
        for text in ("HTTP 429 Too Many Requests", "Failed: fetch failed", "TypeError: fetch failed", "Error: socket hang up", "Failed: read ECONNRESET", "connect ETIMEDOUT 127.0.0.1"):
            self.assertIn(mcp_results.transient(check("x", "FAILURE", text)), ("rate_limited", "transport_error"), text)
        for text in ("port 14290", "tools[0].inputSchema.type must be object", "", "Invalid result: ECONNRESET in a description"):
            self.assertIsNone(mcp_results.transient(check("x", "FAILURE", text)), text)

    def test_the_printed_tally_reads_the_importers_own_stream(self):                                   # mobile-mcp-cli-telegram-I1
        failed = lambda *a, **k: check(*a[:1], "FAILURE", *a[1:], **k)         # noqa: E731
        scenarios = [("tools-list", [failed("wire-schema-harness-error", "x"), failed("wire-schema-valid", "bad"), failed("tools-list", "bad")]),
                     ("prompts-list", [failed("prompts-list", "bad"), failed("x", "no", details={"statusCode": 429}), failed("y", "Failed: connect ECONNREFUSED")])]
        self.assertEqual(mcp_results.tally(scenarios, bridged=False), {"scored_failures": 1, "informational_failures": 0, "harness_errors": 1, "rate_limited": 1, "transport_errors": 1})
        self.assertEqual([(s, o) for s, _c, o in mcp_results.scored_checks(scenarios, bridged=False)],
                         [("tools-list", "harness_error"), ("prompts-list", "fail"), ("prompts-list", "rate_limited"), ("prompts-list", "transport_error")])
        refused = [("initialize", [failed("initialize", "HTTP 401 Unauthorized")]), ("tools-list", [failed("wire-schema-valid", "bad")])]
        self.assertEqual(list(mcp_results.scored_checks(refused, bridged=False)), [])
        self.assertEqual(sum(mcp_results.tally(refused, bridged=False).values()), 0)
        mismatch = [("tools-list", [failed("wire-schema-valid", "UnsupportedProtocolVersion -32022")])]
        self.assertEqual(sum(mcp_results.tally(mismatch, bridged=False).values()), 0)               # a run the importer does not score counts nothing

    def test_a_run_whose_era_the_tool_cannot_score_is_not_scored_and_has_no_candidates(self):
        every = "UnsupportedProtocolVersion -32022: supported 2025-11-25"
        self.conformance(1, "2026-07-28", {"tools-list": [check("tools-list", "FAILURE", every), check("wire-schema-valid", "FAILURE", every)]})
        result = self.run_candidates()
        self.assertEqual(result["candidates"], [])
        self.assertEqual([n["source"] for n in result["not_scored"]], ["conformance/1"])
        self.assertIn("2025-11-25", result["not_scored"][0]["hint"])
        self.assertTrue(result["not_scored"][0]["why"])
        # a run that was scored is not listed
        shutil.rmtree(self.mcp / "conformance")
        self.conformance(1, "2025-11-25", {"tools-list": [check("tools-list", "FAILURE", "no tools")]})
        self.assertEqual(self.run_candidates()["not_scored"], [])

    def test_one_check_that_quotes_the_era_error_cannot_bury_the_real_failures_of_the_run(self):         # server text is data: it may hold any words
        hostile = "see -32022 and server/discover and unsupported protocol version"
        self.conformance(1, "2025-11-25", {"tools-list": [check("tools-list", "FAILURE", hostile)], "resources-list": [check("resources-list", "FAILURE", "no uri")],
                                             "tools-call-simple-text": [check("wire-schema-valid", "FAILURE", "bad message")]})
        result = self.run_candidates()
        self.assertEqual(result["failed_runs"], [])
        self.assertEqual(sorted(c["oracle"] + ":" + c["route"] for c in result["candidates"]),
                         ["protocol-violation:resources-list", "protocol-violation:tools-list", "wire-schema:tools-call-simple-text"])
        self.assertTrue(mcp_results.era_mismatch([{"status": "FAILURE", "errorMessage": hostile}]))               # a run of only such checks IS a mismatch
        self.assertFalse(mcp_results.era_mismatch([{"status": "FAILURE", "errorMessage": hostile}, {"status": "FAILURE", "errorMessage": "other"}]))
        self.assertFalse(mcp_results.era_mismatch([]))

    def test_a_check_with_a_status_nobody_knows_is_noted_and_never_scored_as_a_pass(self):
        self.conformance(1, "2025-11-25", {"tools-list": [check("tools-list", None), check("x", "BROKEN"), check("y", True)]})
        result = self.run_candidates()
        self.assertEqual((result["scored"]["unknown"], result["scored"]["pass"], result["candidates"]), (3, 0, []))
        self.assertIn("status this importer does not know", " ".join(o["message"] for o in result["other"]))

    def test_bridged_scenarios_are_set_aside_with_their_reason_and_a_direct_server_keeps_them_apart(self):
        scenarios = {"elicitation-sep1034-defaults": [check("wire-schema-valid", "FAILURE", "bad")], "tools-list": [check("tools-list", "SUCCESS")]}
        self.conformance(1, "2025-11-25", scenarios, bridged=True)
        result = self.run_candidates()
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["scored"]["skipped_bridge"], 1)
        self.assertEqual(result["set_aside"], [{"scenario": "elicitation-sep1034-defaults", "why": "does not cross the bridge", "checks": 1}])
        shutil.rmtree(self.mcp / "conformance")
        self.conformance(1, "2025-11-25", scenarios, bridged=False)
        self.assertEqual(self.run_candidates()["scored"]["skipped_bridge"], 0)

    def test_a_secret_in_a_check_message_is_masked_in_the_candidate_and_its_evidence(self):
        with secrets_scrub.hide(SECRET):
            self.conformance(1, "2025-11-25", {"tools-list": [check("tools-list", "FAILURE", "bad header Bearer %s&#8203; and P%s" % (SECRET, SECRET))]})
            result = self.run_candidates()
        text = json.dumps(result) + "".join(p.read_text() for p in (self.run_dir / "evidence/mcp").iterdir())
        self.assertNotIn(SECRET, text)
        self.assertIn("***", text)

    def test_hostile_text_in_a_check_is_cleaned_and_counted_not_passed_on(self):
        hostile = "bad \x9b31m title \x9d52;c;QUJD\x07 end " + BIDI
        self.conformance(1, "2025-11-25", {"tools-list": [check("tools-list", "FAILURE", hostile)]})
        result = self.run_candidates()
        shown = json.dumps(result, ensure_ascii=False) + (self.run_dir / result["candidates"][0]["evidence"][0]).read_text()
        for forbidden in ("\x9b", "\x9d", "\x07", BIDI):
            self.assertNotIn(forbidden, shown)

    def test_a_link_or_a_huge_file_is_skipped_not_followed(self):
        self.conformance(1, "2025-11-25", {"tools-list": [check("tools-list", "FAILURE", "x")]})
        target = self.root / "outside.json"
        target.write_text(json.dumps([check("tools-list", "FAILURE", "from outside")]))
        folder = self.mcp / ("conformance/1/results/server-resources-list-%s" % STAMP)
        folder.mkdir(parents=True)
        (folder / "checks.json").symlink_to(target)
        result = self.run_candidates()
        self.assertEqual([c["route"] for c in result["candidates"]], ["tools-list"])
        self.assertEqual(result["skipped"], 1)


class Incomplete(Base):
    """Output of a hostile server never reads as complete, clean or empty."""

    def test_an_incomplete_inventory_is_a_failed_run_never_a_quiet_empty_list(self):
        self.inventory()
        self.write("inventory/tools.json", {"schema": "deep-qa/mcp-inventory@1", "kind": "tools", "tools": [], "complete": False,
                                            "failures": [{"method": "tools/list", "status": "unparsed", "reason": "the call did not answer (unparsed)"}]})
        result = self.run_candidates()
        self.assertEqual(len(result["failed_runs"]), 1)
        self.assertIn("incomplete", result["failed_runs"][0]["why"])
        self.assertEqual(result["candidates"], [])

    def test_an_oversize_inventory_file_is_reported_not_skipped_quietly(self):
        self.inventory()
        path = self.mcp / "inventory/tools.json"
        with open(path, "wb") as handle:
            handle.write(b"[" + b"1," * (importkit.JSON_BYTES // 2 + 10) + b"1]")
        result = self.run_candidates()
        self.assertEqual(result["skipped"], 1)
        self.assertEqual([f["source"] for f in result["failed_runs"]], ["inventory/tools.json"])
        self.assertIn("could not be read", result["failed_runs"][0]["why"])

    def list_file(self, kind, **fields):
        document = {"schema": "deep-qa/mcp-inventory@1", "kind": kind, "era": "legacy", "protocol_version": "2025-11-25", "pages": {}, "skipped": {}, "failures": [], "complete": True}
        document.update(fields)
        self.write("inventory/%s.json" % kind, document)

    def test_a_list_file_with_no_list_in_it_is_a_failed_run_not_an_empty_server(self):
        self.inventory()
        for fields in ({}, {"tools": "nope"}, {"tools": {"a": 1}}, {"tools": None}, {"tools": [1]}, {"tools": [], "complete": False}, {"tools": []} | {"complete": "yes"}):
            self.list_file("tools", **fields)
            result = self.run_candidates()
            self.assertEqual([f["source"] for f in result["failed_runs"]], ["inventory/tools.json"], fields)
        document = json.loads((self.mcp / "inventory/tools.json").read_text())
        del document["complete"]
        self.write("inventory/tools.json", document)                                                     # a file that does not say it is complete is not complete
        self.assertEqual(len(self.run_candidates()["failed_runs"]), 1)
        self.list_file("tools", tools=[])                                                                 # an explicit empty list is complete
        self.assertEqual(self.run_candidates()["failed_runs"], [])
        self.list_file("tools", tools=[{"name": "echo"}])
        self.assertEqual(self.run_candidates()["failed_runs"], [])

    def test_the_two_lists_of_the_resources_file_and_a_skipped_method_are_read_by_key(self):
        self.inventory()
        self.list_file("resources", resources=[])
        failed = self.run_candidates()["failed_runs"]
        self.assertEqual(len(failed), 1)
        self.assertIn("resourceTemplates", failed[0]["why"])
        self.list_file("resources", resources=[], resourceTemplates=[])
        self.assertEqual(self.run_candidates()["failed_runs"], [])
        self.list_file("prompts", skipped={"prompts/list": "the server does not declare the prompts capability"})     # not declared: no list is needed
        self.assertEqual(self.run_candidates()["failed_runs"], [])
        self.list_file("prompts")
        self.assertEqual(len(self.run_candidates()["failed_runs"]), 1)

    def test_a_complete_file_with_failures_is_a_failed_run_again(self):                       # Task 9 carry: `complete: true` next to non-empty `failures` contradicts itself
        self.inventory()
        failure = {"method": "tools/list", "status": "incomplete", "exit": 0, "call": 3, "reason": "page limit: more than 50 pages"}
        self.list_file("tools", tools=[{"name": "echo"}], failures=[failure])
        failed = self.run_candidates()["failed_runs"]
        self.assertEqual([f["source"] for f in failed], ["inventory/tools.json"])
        self.assertIn("marked complete but records 1 failure", failed[0]["why"])
        self.assertIn("page limit", failed[0]["why"])
        self.list_file("tools", tools=[{"name": "echo"}], failures=[])
        self.assertEqual(self.run_candidates()["failed_runs"], [])
        import mcp_lint                                                                        # the lint reads the same files and says the same
        self.list_file("tools", tools=[{"name": "echo"}], failures=[failure])
        _listing, lint_failed, _files, _era = mcp_lint.read_inventory(self.mcp)
        self.assertTrue([f for f in lint_failed if f["source"] == "inventory/tools.json" and "marked complete but records" in f["why"]])

    def test_a_reply_with_a_result_next_to_a_key_of_its_own_is_not_the_inspectors_envelope(self):      # Task 9 carry
        envelope = {"tools": [{"name": "a"}]}
        self.assertEqual(mcp_results.unwrap({"result": envelope}), envelope)
        self.assertEqual(mcp_results.unwrap({"jsonrpc": "2.0", "id": 1, "result": envelope}), envelope)
        self.assertEqual(mcp_results.unwrap({"result": envelope, "schemaFindings": []}), envelope)          # what the Inspector itself adds (TOOLS5 3.2)
        self.assertEqual(mcp_results.unwrap({"result": envelope, "appInfo": {}}), envelope)
        for odd in ({"result": {"tools": []}, "nextCursor": "x"}, {"result": envelope, "extra": 1}, {"result": envelope, "tools": []}):
            self.assertIs(mcp_results.unwrap(odd), odd, odd)                                                 # kept whole: it has no list of its own
        for plain in ([1], "x", None, {"tools": []}, {"nothing": 1}):
            self.assertEqual(mcp_results.unwrap(plain), plain)

    def test_the_importer_and_the_wrapper_name_the_same_list_keys(self):
        import mcp_cmd
        self.assertEqual(mcp_results.ITEMS_OF_METHODS, mcp_cmd.ITEMS_OF)

    def test_a_call_whose_answer_was_unreadable_is_a_failed_run(self):
        for n, status in ((1, "unparsed"), (2, "output_too_large")):
            self.call(n, "tools/list", status, 0, result={"unparsed": "x"})
        result = self.run_candidates()
        self.assertEqual(sorted(f["source"] for f in result["failed_runs"]), ["calls/1.json", "calls/2.json"])
        self.assertEqual(result["candidates"], [])


class Calls(Base):
    def test_a_stack_trace_in_a_tool_error_is_a_candidate_with_the_tool_and_the_era(self):
        self.inventory("2025-11-25")
        trace = fixture_stderr()
        self.call(1, "initialize", result={"result": {"protocolVersion": "2025-11-25"}})
        self.call(2, "tools/call", "tool_error", 5, result={"result": {"isError": True, "content": [{"type": "text", "text": "failed"}]}}, stderr=trace,
                  argv=["--cli", "--method", "tools/call", "--tool-name", "echo", "--tool-args-json", "<value>"])
        result = self.run_candidates()
        self.assertEqual(len(result["candidates"]), 1)
        found = result["candidates"][0]
        self.assertEqual((found["oracle"], found["severity"], found["oracle_level"]), ("tool-error-trace", "medium", 1))
        self.assertEqual(found["route"], "tools/call:echo")
        self.assertEqual(found["env"], {"spec_revision": "2025-11-25", "protocol_era": "legacy"})
        evidence = json.loads((self.run_dir / found["evidence"][0]).read_text())
        self.assertEqual((evidence["protocolEra"], evidence["source"]["call"], evidence["source"]["tool"]), ("legacy", 2, "echo"))

    def test_an_absolute_path_in_a_tool_error_is_a_candidate_and_a_plain_message_is_not(self):
        for n, text in enumerate(("cannot open " + ROOT + "app/data/orders.db", "failed in C:\\Users\\dev\\app\\server.py", "No such file " + ROOT + "opt/service/config.yaml"), start=1):
            self.call(n * 2 - 1, "initialize", result={"result": {}})
            self.call(n * 2, "tools/call", "tool_error", 5, result={"result": {"isError": True, "content": [{"type": "text", "text": text}]}},
                      argv=["--cli", "--method", "tools/call", "--tool-name", "t%d" % n])
        self.assertEqual(len(self.run_candidates()["candidates"]), 3)
        for plain in ("the order id must be a number", "not found: /api/orders", "invalid input at /text", "see https://example.test/docs/errors/42"):
            shutil.rmtree(self.mcp / "calls")
            self.call(1, "tools/call", "tool_error", 5, result={"result": {"isError": True, "content": [{"type": "text", "text": plain}]}}, argv=["--cli", "--method", "tools/call", "--tool-name", "t"])
            self.assertEqual(self.run_candidates()["candidates"], [], plain)

    def test_only_a_tool_call_error_counts_and_only_exit_5(self):
        trace = 'Traceback (most recent call last):\n  File "s.py", line 3, in f\nKeyError'
        self.call(1, "tools/list", "tool_error", 5, result={"error": trace})
        self.call(2, "tools/call", "ok", 0, result={"result": {"content": [{"type": "text", "text": trace}]}}, argv=["--cli", "--method", "tools/call", "--tool-name", "t"])
        self.assertEqual(self.run_candidates()["candidates"], [])

    def test_the_server_stopping_after_an_answer_is_server_down_and_never_answering_is_not(self):
        self.inventory("2026-07-28")
        self.call(1, "initialize", result={"result": {}})
        self.call(2, "tools/list", "stdio_down", 14, stderr='{"error":"stdio_down","exit":14}', era="modern")
        self.call(3, "tools/list", "unreachable", 4, era="modern")
        result = self.run_candidates()
        self.assertEqual(len(result["candidates"]), 2)
        self.assertEqual(sorted(c["signature"] for c in result["candidates"]),
                         ["stdio_down after an earlier call was answered", "unreachable after an earlier call was answered"])
        found = [c for c in result["candidates"] if c["signature"].startswith("stdio_down")][0]
        self.assertEqual((found["oracle"], found["severity"], found["oracle_level"], found["route"]), ("server-down", "high", 1, "server"))
        self.assertEqual(found["env"], {"spec_revision": "2026-07-28", "protocol_era": "modern"})
        shutil.rmtree(self.mcp / "calls")
        self.call(1, "initialize", "unreachable", 4)
        self.call(2, "initialize", "stdio_down", 14)
        self.assertEqual(self.run_candidates()["candidates"], [])

    def test_a_call_without_an_inventory_carries_its_own_pinned_era_and_no_revision(self):
        self.call(1, "initialize", result={"result": {}}, era="modern")
        self.call(2, "tools/list", "unreachable", 4, era="modern")
        found = self.run_candidates()["candidates"][0]
        self.assertEqual(found["env"], {"protocol_era": "modern"})
        evidence = json.loads((self.run_dir / found["evidence"][0]).read_text())
        self.assertEqual((evidence["protocolEra"], evidence["specRevision"]), ("modern", "unknown"))
        self.call(2, "tools/list", "unreachable", 4, era="auto")
        found = self.run_candidates()["candidates"][0]
        self.assertNotIn("env", found)
        self.assertEqual(json.loads((self.run_dir / found["evidence"][0]).read_text())["protocolEra"], "unknown")

    def test_a_call_file_of_another_schema_or_a_damaged_one_is_skipped(self):
        self.write("calls/1.json", {"schema": "something-else"})
        self.write("calls/2.json", "{not json")
        self.write("calls/x.json", "{}")
        result = self.run_candidates()
        self.assertEqual((result["candidates"], result["skipped"]), ([], 2))


class Reading(Base):
    def test_leak_in_finds_traces_and_paths_and_nothing_else(self):
        for text in ('Traceback (most recent call last):\n  File "x.py", line 2', "    at Object.run (" + ROOT + "srv/app/index.js:10:5)", "at com.demo.Handler(Handler.java:42)",
                     "goroutine 1 [running]:", "thread 'main' panicked at src/lib.rs:4", "cannot read " + ROOT + "home/dev/.config/app.json"):
            self.assertIsNotNone(mcp_results.leak_in(text), text)
        for text in ("invalid argument", "path /api/v1 is not routable", "files: a/b", "order 12 not found", ""):
            self.assertIsNone(mcp_results.leak_in(text), text)

    def test_the_importer_never_spawns_or_connects_when_it_runs(self):                                  # PF-33: behavioural, not a scan of imports
        self.inventory()
        self.conformance(1, "2025-11-25", {"tools-list": [check("tools-list", "FAILURE", "x")]})
        self.call(1, "initialize", result={"result": {}})
        self.call(2, "tools/list", "unreachable", 4)
        boom = mock.Mock(side_effect=AssertionError("a process or a socket was used"))
        with mock.patch.object(subprocess, "run", boom), mock.patch.object(subprocess, "Popen", boom), mock.patch.object(os, "system", boom), \
                mock.patch.object(socket.socket, "connect", boom), mock.patch.object(socket, "getaddrinfo", boom):
            result = self.run_candidates()
            with contextlib.redirect_stdout(io.StringIO()):
                code = mcp_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--dir", str(self.mcp)])
        self.assertEqual(code, 0)
        self.assertEqual(boom.call_count, 0)
        self.assertEqual(len(result["candidates"]), 2)

    def test_the_importer_writes_only_inside_the_run_folder(self):
        self.inventory()
        self.conformance(1, "2025-11-25", {"tools-list": [check("tools-list", "FAILURE", "x")]})
        before = {p for p in self.root.rglob("*")}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mcp_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--dir", str(self.mcp)]), 0)
        for path in {p for p in self.root.rglob("*")} - before:
            self.assertTrue(str(path).startswith(str(self.run_dir)), path)
        self.assertTrue((self.run_dir / "candidates/mcp-results.json").is_file())


def fixture_stderr():
    return (FIXTURES_MCP / "inspector-exit5.stderr").read_text(encoding="utf-8")


class Documented(unittest.TestCase):
    def test_the_conformance_page_names_every_outcome_and_every_status_the_code_knows(self):
        text = (PLUGIN / "skills/mcp-qa/references/conformance.md").read_text(encoding="utf-8")
        table = text.split("| Result | Meaning |")[1].split("\n\n")[0]
        rows = {line.split("|")[1].strip(" `") for line in table.splitlines() if line.startswith("| `")}
        self.assertEqual(rows, {"pass", "fail", "not_applicable", "skipped_bridge", "unknown", "harness_error"})
        seen = {mcp_results.classify_check(scenario, {"id": "x", "status": status}, bridged=False) for scenario in ("tools-list", "caching", "tools-call-simple-text")
                for status in ("SUCCESS", "INFO", "WARNING", "SKIPPED", "FAILURE", None)}
        self.assertEqual(seen - {"harness_error", "skipped_bridge"}, rows - {"harness_error", "skipped_bridge"})
        for status in mcp_results.PASS_STATUSES:
            self.assertIn("`%s`" % status, table.split("| `fail`")[0])
        eras = (PLUGIN / "skills/mcp-qa/references/eras.md").read_text(encoding="utf-8")
        self.assertNotIn("run whose results say the protocol version is not supported is a failed run", eras)
        self.assertIn("When its results say the protocol version is not supported, it is a failed run", eras)


class CommandLine(Base):
    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mcp_results.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def test_a_listing_with_no_files_exits_5(self):
        code, out, err = self.main("candidates", "--run", RUN, "--dir", str(self.mcp))
        self.assertEqual(code, 5)
        self.assertEqual(json.loads(out)["files"], 0)
        self.assertIn("a run that left no report is not a pass", err)
        self.write("calls/1.json", {"schema": "something-else"})          # a file that cannot be read is not a result either
        self.assertEqual(self.main("candidates", "--run", RUN, "--dir", str(self.mcp))[0], 5)

    def test_the_candidates_are_written_and_found_by_the_finding_tools(self):
        self.inventory()
        self.conformance(1, "2025-11-25", {"tools-list": [check("tools-list", "FAILURE", "no inputSchema")]})
        code, out, err = self.main("candidates", "--run", RUN, "--dir", str(self.mcp))
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        self.assertEqual((summary["candidates"], summary["failed_runs"]), (1, 0))
        written = json.loads((self.run_dir / "candidates/mcp-results.json").read_text())
        cid = written["candidates"][0]["id"]
        self.assertEqual(findings.find_candidate(self.run_dir, cid)["oracle"], "protocol-violation")
        # a second file with the same candidate is not written twice
        code, out, err = self.main("candidates", "--run", RUN, "--dir", str(self.mcp), "--out", str(self.run_dir / "candidates/mcp-again.json"))
        self.assertEqual(json.loads(out)["already_listed"], 1)
        findings.find_candidate(self.run_dir, cid)

    def test_a_directory_other_than_the_runs_mcp_folder_is_refused(self):
        for bad in (str(self.run_dir), str(self.root), str(self.mcp / "calls"), "/tmp"):
            code, _out, err = self.main("candidates", "--run", RUN, "--dir", bad)
            self.assertEqual(code, 2, bad)
        self.assertEqual(self.main("candidates", "--run", "nope", "--dir", str(self.mcp))[0], 2)
        out = self.run_dir.parent / "elsewhere.json"
        self.assertEqual(self.main("candidates", "--run", RUN, "--dir", str(self.mcp), "--out", str(out))[0], 2)

    def test_the_script_starts_as_a_program(self):
        done = run_py(MCPQA / "mcp_results.py", "--root", str(self.root), "candidates", "--run", RUN, "--dir", str(self.mcp), cwd=self.root)
        self.assertEqual(done.returncode, 5, done.stderr)


import shutil  # noqa: E402

if __name__ == "__main__":
    unittest.main()
