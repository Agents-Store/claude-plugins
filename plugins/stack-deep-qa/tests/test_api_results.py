from __future__ import annotations

import contextlib
import io
import json
import tempfile
from unittest import mock

from helpers import *  # noqa: F401,F403
import api_cmd
import api_results
import app_model
import findings

setUpModule, tearDownModule = module_scrub_scope()                 # the writers scrub for a named project

FIX = PLUGIN / "tests/fixtures"
RUN = "20261204-101500-abcd"


class Base(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)

    def folder(self, files, tool="tool"):
        d = self.run_dir / "api" / tool / "1"
        d.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            (d / name).write_bytes(data if isinstance(data, bytes) else data.encode())
        return d


class LiveOutput(Base):
    """The importers on what the pinned tools wrote on the live demo app (Schemathesis 4.34.4, CATS 15.6.0, Hurl 8.1.0):
    recorded by tests/live, rewritten to demo hosts."""

    def test_schemathesis_ndjson_with_sanitised_headers(self):
        text = (FIX / "schemathesis/live/events.ndjson").read_text()
        self.assertIn('"Initialize"', text)
        self.assertNotIn("Bearer ", text)                                           # Schemathesis filters the header itself
        d = self.folder({"events.ndjson": text}, tool="schemathesis")
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual((out["skipped"], out["files"]), (0, 1))
        got = {(c["oracle"], c["route"]) for c in out["candidates"]}
        self.assertIn(("http-5xx", "POST /rest/user/login"), got)
        for c in out["candidates"]:
            self.assertEqual(c["seed"], 7)                                          # from the Initialize line
            self.assertTrue(c["location"]["uri"].startswith("http://shop.example.test:8080/"), c["location"])
            self.assertEqual(c["reproductions"], {"passed": 1, "attempts": 1})
            self.assertNotIn("Bearer", json.dumps(c))

    def test_cats_files_of_every_result_kind(self):
        d = self.folder({"Test%s.json" % n: (FIX / ("cats/live/Test%s.json" % n)).read_text()
                         for n in ("Error", "Success", "Warn")}, tool="cats")
        out = api_results.candidates("cats", d, run_dir=self.run_dir)
        self.assertEqual((out["skipped"], out["files"]), (0, 3))
        by_route = {c["route"]: c for c in out["candidates"]}
        self.assertEqual(by_route["GET /api/Products"]["kind"], "security")         # BypassAuthentication
        self.assertEqual(by_route["GET /api/Products"]["cwe"], "CWE-287")
        self.assertEqual(by_route["POST /api/Products"]["kind"], "observation")     # a warning is an observation
        self.assertEqual(len(out["candidates"]), 2)                                 # the success gives none
        for c in out["candidates"]:
            self.assertNotIn("Bearer", json.dumps(c))

    def test_hurl_assert_failure_gives_a_candidate_and_a_runtime_error_gives_none(self):
        d = self.folder({"report.json": (FIX / "hurl/live/report.json").read_text()}, tool="hurl")
        out = api_results.candidates("hurl", d, run_dir=self.run_dir)
        self.assertEqual([(c["oracle"], c["signature"]) for c in out["candidates"]], [("hurl-assert", "catalogue.hurl:15")])
        report = json.loads((FIX / "hurl/live/report.json").read_text())
        self.assertEqual(len(report), 2)                                            # runtime-error.hurl is in the report ...
        self.assertTrue(any(not any(e.get("asserts") for e in f["entries"]) for f in report))   # ... without an assertion


class Results(Base):
    def test_schemathesis_ndjson_is_read_tolerantly(self):                     # Review Focus 2
        text = (FIX / "schemathesis/events.ndjson").read_text()
        d = self.folder({"events.ndjson": text + '{"Unknown": {"x": 1}}\n{"truncated": '})
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual(out["skipped"], 1)
        self.assertTrue(out["candidates"])

    def test_check_names_map_to_oracles(self):
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events.ndjson").read_text()})
        got = {c["oracle"]: c for c in api_results.candidates("schemathesis", d, run_dir=self.run_dir)["candidates"]}
        self.assertEqual(set(got), {"http-5xx", "bola", "ignored-auth"})
        self.assertEqual((got["bola"]["kind"], got["bola"]["cwe"]), ("security", "CWE-639"))
        self.assertEqual(got["http-5xx"]["route"], "GET /orders/{id}")

    def test_cats_tests_map_to_candidates(self):
        d = self.folder({"Test12.json": (FIX / "cats/Test12.json").read_text(),
                         "Test13.json": (FIX / "cats/Test13.json").read_text()})
        out = api_results.candidates("cats", d, run_dir=self.run_dir)
        self.assertEqual([c["oracle"] for c in out["candidates"]], ["cats"])          # Test13 is a success

    def test_hurl_report_maps_assert_failures(self):
        d = self.folder({"report.json": (FIX / "hurl/report.json").read_text()})
        out = api_results.candidates("hurl", d, run_dir=self.run_dir)
        self.assertEqual([(c["oracle"], c["signature"]) for c in out["candidates"]], [("hurl-assert", "orders.hurl:7")])

    def test_hostile_tool_output_is_bounded(self):                             # Review Focus 2
        d = self.folder({"events.ndjson": b"\xff\xfe\n" + b"[" * 100000 + b"\n" + b'{"a": 1}\n' * 10})
        self.assertEqual(api_results.candidates("schemathesis", d, run_dir=self.run_dir)["candidates"], [])
        many = "".join(json.dumps({"name": "not_a_server_error", "status": "failure", "label": "GET /p%d" % i,
                                   "message": "500"}) + "\n" for i in range(2000))
        d = self.folder({"events.ndjson": many})
        self.assertEqual(len(api_results.candidates("schemathesis", d, run_dir=self.run_dir)["candidates"]),
                         api_results.MAX_CANDIDATES)

    def test_no_secret_value_reaches_a_candidate(self):
        text = (FIX / "schemathesis/events.ndjson").read_text().replace("Bearer x", "Bearer tok-alice-example")
        d = self.folder({"events.ndjson": text})
        self.assertNotIn("tok-alice-example", json.dumps(api_results.candidates("schemathesis", d, run_dir=self.run_dir)))

    def test_security_candidates_carry_evidence(self):
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events.ndjson").read_text()})
        for c in api_results.candidates("schemathesis", d, run_dir=self.run_dir)["candidates"]:
            if c["kind"] == "security":
                self.assertTrue(c["evidence"] and (self.run_dir / c["evidence"][0]).is_file())

    def test_replay_hurl_for_a_5xx_asserts_below_500(self):
        cand = {"id": "API-1a2b3c4d", "oracle": "http-5xx", "route": "GET /orders/{id}",
                "location": {"method": "GET", "uri": "http://127.0.0.1:%d/orders/7" % 49153}}
        out = api_results.replay(cand, run_dir=self.run_dir)
        text = Path(out["hurl"]).read_text()
        self.assertIn("GET {{base_url}}/orders/7", text)
        self.assertIn("status < 500", text)

    def test_replay_never_writes_a_token(self):
        cand = {"id": "API-5e6f7a8b", "oracle": "bola", "route": "GET /orders/{id}", "actor": "bob",
                "location": {"method": "GET", "uri": "http://127.0.0.1:%d/orders/7" % 49153}}
        text = Path(api_results.replay(cand, run_dir=self.run_dir)["hurl"]).read_text()
        self.assertIn("Authorization: Bearer {{token}}", text)
        self.assertNotIn("tok-", text)
        other = dict(cand, oracle="schema-violation", seed=42,
                     invocation={"service": "web", "port": "3000", "spec": "openapi.json", "role": "bob"})
        argv = api_results.replay(other, run_dir=self.run_dir)["argv"]
        self.assertTrue(argv[2].endswith("api_cmd.py") and argv[3] == "schemathesis")
        self.assertEqual(argv[argv.index("--operation") + 1], "GET /orders/{id}")
        self.assertEqual(argv[argv.index("--seed") + 1], "42")
        self.assertNotIn("tok-", " ".join(argv))


def by_oracle(out):
    return {c["oracle"]: c for c in out["candidates"]}


class RealShapes(Base):
    """The fixtures follow each tool's own serializer, so the context sits outside the check."""

    def read(self, name="events.ndjson", text=None):
        d = self.folder({name: text if text is not None else (FIX / "schemathesis/events.ndjson").read_text()})
        return api_results.candidates("schemathesis", d, run_dir=self.run_dir), d

    def test_status_seed_uri_and_rule_come_from_the_enclosing_recorder(self):
        out, _ = self.read()
        got = by_oracle(out)
        self.assertEqual(got["http-5xx"]["signature"], "http-5xx|GET /orders/{id}|5xx")
        self.assertEqual(got["ignored-auth"]["signature"], "ignored-auth|GET /orders|2xx")
        self.assertEqual(got["http-5xx"]["seed"], 42)                      # from the Initialize line
        self.assertEqual(got["http-5xx"]["location"], {"method": "GET", "uri": "http://shop.example.test/orders/7"})
        self.assertEqual(got["ignored-auth"]["location"]["uri"], "http://shop.example.test/orders?limit=10")
        self.assertEqual(got["ignored-auth"]["cwe"], "CWE-287")
        self.assertEqual(got["bola"]["rule_id"], "object_level_authorization")
        self.assertEqual([c["severity"] for c in out["candidates"]], ["high", "high", "high"])
        self.assertNotIn("role", got["bola"])                              # M29: roles come from invocation.peers
        self.assertEqual(got["bola"]["actor"], "bob")                      # the failing case's own identity, never the owner's

    def test_seed_comes_from_the_initialize_event_only(self):          # LEDGER:310
        lines = (FIX / "schemathesis/events.ndjson").read_text().splitlines()
        later = json.dumps({"ScenarioStarted": {"seed": 99, "phase": "fuzzing", "label": "GET /orders"}})
        flat = json.dumps({"seed": 98, "note": "a flat object with a seed"})
        text = "\n".join([lines[0], later, flat] + lines[1:] + [later, flat]) + "\n"
        out, _ = self.read(text=text)
        self.assertEqual({c["seed"] for c in out["candidates"]}, {42})
        without = "\n".join([later, flat] + lines[1:]) + "\n"
        out, _ = self.read(text=without)
        self.assertTrue(out["candidates"])
        for c in out["candidates"]:
            self.assertNotIn("seed", c)                                # no Initialize event: no seed is invented
        for bad in (True, -1, 2 ** 63, "42"):
            odd = json.dumps({"Initialize": {"seed": bad}})
            out, _ = self.read(text="\n".join([odd] + lines[1:]) + "\n")
            self.assertTrue(all("seed" not in c for c in out["candidates"]), bad)

    def test_ids_are_the_sha16_of_the_signature_and_candidates_are_valid_findings(self):
        out, _ = self.read()
        for c in out["candidates"]:
            self.assertEqual(c["id"], "API-" + findings._sha16(c["signature"])[:8])
            self.assertEqual(c["reproductions"], {"passed": 1, "attempts": 1})
            f = findings.normalize(findings.from_candidate(c, confidence="medium", oracle_level=1, reproductions=2))
            self.assertEqual(f["surface"], "api")
        self.assertEqual(out["files"], 1)
        self.assertEqual(out["over_limit"], 0)

    def test_a_role_run_candidate_carries_the_role_and_two_roles_do_not_share_an_id(self):
        text = (FIX / "schemathesis/events.ndjson").read_text()
        got = {}
        for role in ("alice", "bob"):
            d = self.folder({"events.ndjson": text, "invocation.json": json.dumps({"tool": "schemathesis", "service": "web", "port": 3000, "spec": "openapi.json", "role": role})},
                            tool="schemathesis-" + role)
            got[role] = by_oracle(api_results.candidates("schemathesis", d, run_dir=self.run_dir))
        for oracle, mine in got["alice"].items():
            theirs = got["bob"][oracle]
            self.assertEqual((mine["role"], theirs["role"]), ("alice", "bob"))
            self.assertNotEqual(mine["id"], theirs["id"])
            self.assertEqual(mine["signature"], theirs["signature"])
            self.assertEqual(mine["id"], "API-" + findings._sha16(mine["signature"] + "|role=alice")[:8])
            if "evidence" in mine:
                self.assertNotEqual(mine["evidence"], theirs["evidence"])               # one evidence file per role, not one shared
            self.assertNotIn("role", findings.from_candidate(mine, confidence="low", oracle_level=1, reproductions=1))      # a finding keeps its own id
        plain, _ = self.read()
        for c in plain["candidates"]:
            self.assertNotIn("role", c)                                                # a run with no role keeps the ids it always had
            self.assertEqual(c["id"], "API-" + findings._sha16(c["signature"])[:8])

    def test_a_bola_candidate_reads_the_peer_request_and_a_successful_check_is_ignored(self):
        out, _ = self.read()
        evidence = json.loads((self.run_dir / by_oracle(out)["bola"]["evidence"][0]).read_text())
        self.assertEqual(evidence["response"]["status_code"], 200)
        self.assertIn("alice", evidence["response"]["content"])              # the base64 body is decoded
        self.assertEqual(evidence["request"]["header_names"], ["Authorization"])
        self.assertEqual(evidence["case"]["auth_identity"], "bob")
        self.assertEqual({c["route"] for c in out["candidates"]}, {"GET /orders/{id}", "GET /orders"})

    def test_evidence_holds_header_names_never_values(self):
        text = (FIX / "schemathesis/events.ndjson").read_text().replace("Bearer x", "Bearer tok-bob-example")
        out, _ = self.read(text=text)
        for c in out["candidates"]:
            for rel in c.get("evidence", []):
                body = (self.run_dir / rel).read_text()
                self.assertNotIn("tok-bob-example", body)
                self.assertNotIn("Bearer", body)

    def test_a_secret_in_a_message_or_uri_is_masked(self):
        line = json.dumps({"name": "not_a_server_error", "status": "failure", "label": "GET /p",
                           "message": "boom password: hunter2-example token=abcdef123456",
                           "request": {"method": "GET", "uri": "http://shop.example.test/p?api_key=sekret-example-1"},
                           "response": {"status_code": 500}})
        out, _ = self.read(text=line + "\n")
        blob = json.dumps(out)
        for secret in ("hunter2-example", "abcdef123456", "sekret-example-1"):
            self.assertNotIn(secret, blob)

    def test_the_flat_shape_reads_too_and_a_check_without_a_route_is_skipped(self):
        flat = json.dumps({"name": "ignored_auth", "status": "failed", "label": "GET /x/12", "message": "m",
                           "response": {"status_code": 200}})
        nolabel = json.dumps({"name": "not_a_server_error", "status": "failure", "message": "m"})
        out, _ = self.read(text=flat + "\n" + nolabel + "\n")
        self.assertEqual([c["route"] for c in out["candidates"]], ["GET /x/{id}"])
        self.assertEqual(out["skipped"], 1)

    def test_candidates_of_the_same_signature_merge(self):
        text = (FIX / "schemathesis/events.ndjson").read_text()
        out, _ = self.read(text=text * 3)
        self.assertEqual(len(out["candidates"]), 3)

    def test_invocation_json_is_carried_as_names_and_validated(self):
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events.ndjson").read_text(),
                         "invocation.json": json.dumps({"schema": "x", "tool": "schemathesis", "service": "web",
                                                        "port": 3000, "spec": "openapi.json", "role": None,
                                                        "peers": ["alice", "bob"], "extra": "dropped"})})
        got = api_results.candidates("schemathesis", d, run_dir=self.run_dir)["candidates"][0]["invocation"]
        self.assertEqual(got, {"tool": "schemathesis", "service": "web", "port": 3000, "spec": "openapi.json",
                               "peers": ["alice", "bob"]})
        d = self.folder({"invocation.json": json.dumps({"service": ["x"], "port": "no", "peers": [1]})}, tool="other")
        self.assertEqual(api_results._invocation(d), {})


def method_events(method, paths, status, operation_method="GET", identity=None):
    """The NDJSON of a Schemathesis run that tested `operation_method` on every path and had `method` answered `status` on each: one failed
    `not_a_server_error` check per path, in the real shape (a recorder with the case, the check and the interaction)."""
    lines = [json.dumps({"Initialize": {"seed": 42}})]
    for number, path in enumerate(paths):
        case = "u%02d" % number
        label = "%s %s" % (operation_method, path)
        lines.append(json.dumps({"ScenarioFinished": {"phase": "fuzzing", "label": label, "status": "failure", "is_final": True, "recorder": {
            "label": label, "cases": {case: {"value": {"method": method, "path": path, "id": case, **({"auth_identity": identity} if identity else {})}}},
            "checks": {case: [{"name": "not_a_server_error", "status": "failure", "failure_info": {"failure": {
                "type": "ServerError", "operation": label, "case_id": case, "message": ""}}}]},
            "interactions": {case: {"request": {"method": method, "uri": "http://shop.example.test" + path, "headers": {}},
                                    "response": {"status_code": status, "headers": {}, "content": {"$base64": "e30="}}}}}}}))
    return "\n".join(lines) + "\n"


class GroupedMethods(Base):
    """R5: one framework-level cause is one candidate, not one per path."""

    def read(self, text, tool="schemathesis"):
        d = self.folder({"events.ndjson": text}, tool=tool)
        return api_results.candidates("schemathesis", d, run_dir=self.run_dir)

    def test_one_undocumented_method_on_many_paths_is_one_candidate(self):
        out = self.read(method_events("TRACE", ["/a", "/b", "/c"], 501))
        self.assertEqual(len(out["candidates"]), 1)
        trace = out["candidates"][0]
        self.assertEqual((trace["route"], trace["severity"]), ("TRACE /a", "low"))
        self.assertEqual(trace["signature"], "http-5xx|TRACE *|5xx")
        self.assertEqual(trace["grouped_paths"], 3)
        self.assertTrue(trace["actual"].endswith("; same answer for 2 other paths"), trace["actual"])
        self.assertEqual(trace["operation"], "GET /a")
        findings.normalize(findings.from_candidate(trace, confidence="low", oracle_level=1, reproductions=1))

    def test_an_undocumented_method_answered_500_stays_high(self):
        out = self.read(method_events("TRACE", ["/a", "/b"], 500))
        self.assertEqual([(c["severity"], c["grouped_paths"]) for c in out["candidates"]], [("high", 2)])
        mixed = method_events("TRACE", ["/a"], 501) + method_events("TRACE", ["/b"], 500).split("\n", 1)[1]
        self.assertEqual(self.read(mixed, tool="schemathesis-mixed")["candidates"][0]["severity"], "high")      # one 500 among the 501s

    def test_two_methods_are_two_candidates(self):
        out = self.read(method_events("TRACE", ["/a", "/b"], 501) + method_events("OPTIONS", ["/a", "/b"], 500).split("\n", 1)[1])
        self.assertEqual(sorted((c["signature"], c["route"]) for c in out["candidates"]),
                         [("http-5xx|OPTIONS *|5xx", "OPTIONS /a"), ("http-5xx|TRACE *|5xx", "TRACE /a")])

    def test_a_single_path_has_no_other_paths_to_name(self):
        trace = self.read(method_events("TRACE", ["/a"], 501))["candidates"][0]
        self.assertEqual(trace["grouped_paths"], 1)
        self.assertNotIn("other path", trace["actual"])

    def test_two_identities_hitting_the_same_undocumented_method_are_two_candidates(self):       # web-api-security-M5
        both = method_events("TRACE", ["/a", "/b"], 501, identity="alice") + method_events("TRACE", ["/a", "/c"], 501, identity="bob").split("\n", 1)[1]
        out = self.read(both)
        found = sorted((c["signature"], c["route"], c["grouped_paths"]) for c in out["candidates"])
        self.assertEqual(found, [("http-5xx|TRACE *|5xx|as=alice", "TRACE /a", 2), ("http-5xx|TRACE *|5xx|as=bob", "TRACE /a", 2)])
        self.assertEqual(len({c["id"] for c in out["candidates"]}), 2)                                    # two ids and two evidence files, not one folded candidate
        self.assertIn("identity", out["folding"]["key"])                                                  # the merge key says it

    def test_one_identity_on_many_paths_is_still_one_candidate_and_the_run_role_adds_nothing(self):
        d = self.folder({"events.ndjson": method_events("TRACE", ["/a", "/b", "/c"], 501, identity="alice"),
                         "invocation.json": json.dumps({"schema": "x", "tool": "schemathesis", "role": "alice"})})
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual([(c["signature"], c["grouped_paths"]) for c in out["candidates"]], [("http-5xx|TRACE *|5xx", 3)])      # the run's own role is in the id already

    def test_a_documented_method_is_still_one_candidate_per_path(self):
        out = self.read(method_events("GET", ["/a", "/b", "/c"], 500))
        self.assertEqual(sorted(c["route"] for c in out["candidates"]), ["GET /a", "GET /b", "GET /c"])
        for candidate in out["candidates"]:
            self.assertEqual(candidate["signature"], "http-5xx|%s|5xx" % candidate["route"])
            self.assertNotIn("grouped_paths", candidate)
            self.assertNotIn("operation", candidate)

    def test_the_grouped_candidate_replays_with_the_first_path(self):
        trace = self.read(method_events("TRACE", ["/a", "/b", "/c"], 501))["candidates"][0]
        text = Path(api_results.replay(trace, run_dir=self.run_dir)["hurl"]).read_text()
        self.assertTrue(text.startswith("TRACE {{base_url}}/a\n"), text)
        self.assertEqual(api_cmd.check_hurl(text), "mutate")

    def test_the_count_of_paths_is_bounded(self):
        paths = ["/p%d" % n for n in range(api_results.MAX_CANDIDATES + 40)]
        trace = self.read(method_events("TRACE", paths, 501))["candidates"][0]
        self.assertEqual(trace["grouped_paths"], api_results.MAX_CANDIDATES)


class Folding(Base):
    """A7: a run that read many failures and kept few candidates says how many were folded and by which key."""

    def summary(self, tool, folder):
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            rc = api_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--tool", tool, "--dir", str(folder)])
        self.assertEqual(rc, 0, err.getvalue())
        return json.loads(out.getvalue()), json.loads((self.run_dir / ("candidates/api-%s.json" % tool)).read_text())

    def test_the_candidate_file_and_the_summary_state_how_many_failures_were_folded(self):
        events = method_events("GET", ["/p%d" % (n % 15) for n in range(120)], 500)         # 120 failing requests on 15 routes
        d = self.folder({"events.ndjson": events}, tool="schemathesis")
        printed, written = self.summary("schemathesis", d)
        for folding in (printed["folding"], written["folding"]):
            self.assertEqual((folding["failures"], folding["candidates"], folding["folded"]), (120, 15, 105))
            self.assertIn("route", folding["key"])
            self.assertIn("status class", folding["key"])
        self.assertEqual(printed["candidates"], 15)

    def test_the_paths_of_a_grouped_method_count_as_folded(self):
        d = self.folder({"events.ndjson": method_events("TRACE", ["/a", "/b", "/c", "/d"], 501)}, tool="schemathesis")
        printed, _written = self.summary("schemathesis", d)
        self.assertEqual((printed["folding"]["failures"], printed["folding"]["candidates"], printed["folding"]["folded"]), (4, 1, 3))

    def test_a_run_that_folded_nothing_says_so(self):
        d = self.folder({"events.ndjson": method_events("GET", ["/a", "/b"], 500)}, tool="schemathesis")
        printed, _written = self.summary("schemathesis", d)
        self.assertEqual((printed["folding"]["failures"], printed["folding"]["folded"]), (2, 0))

    def test_hurl_and_cats_state_their_keys_too(self):
        d = self.run_dir / "api/hurl/1"
        d.mkdir(parents=True)
        (d / "report.json").write_text((FIX / "hurl/report.json").read_text())
        printed, _written = self.summary("hurl", d)
        self.assertEqual((printed["folding"]["failures"], printed["folding"]["candidates"]), (1, 1))
        self.assertIn("line", printed["folding"]["key"])
        c = self.folder({"Test12.json": (FIX / "cats/Test12.json").read_text(), "Test13.json": (FIX / "cats/Test13.json").read_text()}, tool="cats")
        printed, _written = self.summary("cats", c)
        self.assertEqual((printed["folding"]["failures"], printed["folding"]["candidates"]), (1, 1))


class HurlCounts(Base):
    """R2 and A6: what a Hurl run folder says about how far the run got."""

    def test_counts_of_files_requests_and_asserts(self):
        d = self.folder({"report.json": (FIX / "hurl/report.json").read_text()}, tool="hurl")
        self.assertEqual(api_results.hurl_counts(d), {"files": 1, "requests": 2, "asserts": 3, "asserts_failed": 1})

    def test_no_report_is_null_everywhere(self):
        d = self.folder({"run.log": "error: Parsing error\n"}, tool="hurl")
        self.assertEqual(api_results.hurl_counts(d), {"files": None, "requests": None, "asserts": None, "asserts_failed": None})
        for bad in ("not json", "{}", "[1, 2]"):
            d = self.folder({"report.json": bad}, tool="hurl-" + str(len(bad)))
            self.assertEqual(api_results.hurl_counts(d)["requests"], None if bad != "[1, 2]" else 0, bad)

    def test_a_link_in_the_place_of_the_report_is_not_read(self):
        d = self.folder({"elsewhere.json": (FIX / "hurl/report.json").read_text()}, tool="hurl")
        (d / "report.json").symlink_to(d / "elsewhere.json")
        self.assertIsNone(api_results.hurl_counts(d)["files"])

    def test_a_parse_failure_is_recorded_as_a_result_the_readers_understand(self):
        d = self.folder({"run.log": "x"}, tool="hurl")
        api_results.record_hurl_failure(d, ["flow.hurl"], "error: Parsing error --> /in/flow.hurl:3:1")
        document = json.loads((d / "report.json").read_text())
        self.assertEqual([(r["filename"], r["success"], r["status"]) for r in document], [("/in/flow.hurl", False, "error")])
        self.assertIn("flow.hurl:3", document[0]["message"])
        self.assertEqual(api_results.hurl_counts(d), {"files": 1, "requests": 0, "asserts": 0, "asserts_failed": 0})
        self.assertEqual(api_results.candidates("hurl", d, run_dir=self.run_dir)["candidates"], [])        # an error is no assert: no candidate
        self.assertIsNone(api_results.hurl_response(d)["status"])
        api_results.record_hurl_failure(d, ["other.hurl"], "again")                                         # an existing report is never replaced
        self.assertEqual(json.loads((d / "report.json").read_text())[0]["filename"], "/in/flow.hurl")


class HostileInputs(Base):
    def test_a_folder_outside_the_runs_api_is_refused(self):
        outside = self.root / "elsewhere"
        outside.mkdir()
        with self.assertRaises(ValueError):
            api_results.candidates("schemathesis", outside, run_dir=self.run_dir)
        d = self.folder({}, tool="schemathesis")
        link = self.run_dir / "api" / "linked"
        link.symlink_to(outside)
        with self.assertRaises(ValueError):
            api_results.candidates("schemathesis", link, run_dir=self.run_dir)
        with self.assertRaises(ValueError):
            api_results.candidates("nmap", d, run_dir=self.run_dir)

    def test_symlinks_and_special_files_are_skipped_and_counted(self):
        secret = self.root / "outside.json"
        secret.write_text(json.dumps({"result": "error", "fuzzer": "XFuzzer", "request": {"httpMethod": "GET"},
                                      "contractPath": "/x", "response": {"responseCode": 500}}))
        d = self.folder({"Test1.json": (FIX / "cats/Test12.json").read_text()}, tool="cats")
        (d / "Test2.json").symlink_to(secret)
        os.mkfifo(str(d / "Test3.json"))
        (d / "Test4.json").mkdir()
        out = api_results.candidates("cats", d, run_dir=self.run_dir)
        self.assertEqual([c["rule_id"] for c in out["candidates"]], ["CheckSecurityHeadersFuzzer"])
        self.assertEqual(out["skipped"], 3)
        nd = self.folder({}, tool="schemathesis")
        (nd / "e.ndjson").symlink_to(secret)
        out = api_results.candidates("schemathesis", nd, run_dir=self.run_dir)
        self.assertEqual((out["candidates"], out["skipped"], out["files"]), ([], 1, 0))

    def test_cats_files_that_are_too_big_deep_or_not_json_are_skipped(self):
        d = self.folder({"Test1.json": b"\xff", "Test2.json": "[" * 200, "Test3.json": "[1]",
                         "Test4.json": " " * (api_results.LIMITS["cats_bytes"] + 1), "Test5.json": "{}"}, tool="cats")
        out = api_results.candidates("cats", d, run_dir=self.run_dir)
        self.assertEqual((out["candidates"], out["skipped"]), ([], 4))

    def test_a_line_over_the_limit_is_skipped_and_the_next_line_is_read(self):
        good = (FIX / "schemathesis/events.ndjson").read_text()
        big = b'{"x": "' + b"a" * (api_results.LIMITS["line_bytes"] + 10) + b'"}\n'
        d = self.folder({"events.ndjson": big + good.encode()})
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual(out["skipped"], 1)
        self.assertEqual(len(out["candidates"]), 3)

    def test_a_failing_scenario_with_many_cases_is_read(self):               # live: Schemathesis 4.34.4 wrote a line of 1.07 MB
        # The ScenarioFinished line of a scenario that failed carries every case it generated, and a run with the default
        # 100 examples makes that line larger than a megabyte: the line that holds the failures must not be the one skipped
        padding = {"c%d" % i: {"value": {"method": "GET", "path": "/orders", "id": "c%d" % i,
                                         "headers": {"Authorization": "[Filtered]"}, "query": {"q": "x" * 8000}}}
                   for i in range(300)}
        line = {"ScenarioFinished": {"status": "failure", "phase": "fuzzing", "recorder": {
            "label": "GET /orders", "cases": padding,
            "checks": {"c1": [{"name": "not_a_server_error", "status": "failure", "message": "500",
                               "failure_info": {"failure": {"message": "", "operation": "GET /orders"}}}]}}}}
        text = json.dumps(line) + "\n"
        self.assertGreater(len(text), 1024 * 1024)
        d = self.folder({"events.ndjson": text})
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual((out["skipped"], [c["oracle"] for c in out["candidates"]]), (0, ["http-5xx"]))

    def test_hurl_and_cats_shapes_that_are_wrong_are_skipped(self):
        d = self.folder({"report.json": "{}"}, tool="hurl")
        self.assertEqual(api_results.candidates("hurl", d, run_dir=self.run_dir)["skipped"], 1)
        d = self.folder({"report.json": json.dumps([{"filename": "../../etc/x.hurl", "entries": [
            {"line": 1, "calls": [], "asserts": [{"success": False, "line": "7"}, {"success": False, "line": 0}]}]}])},
            tool="hurl")
        self.assertEqual(api_results.candidates("hurl", d, run_dir=self.run_dir)["candidates"], [])

    def test_a_deeply_nested_value_inside_a_valid_line_cannot_exhaust_the_walk(self):
        wide = json.dumps({"a": [[{"b": [1] * 50}] * 50] * 50})
        d = self.folder({"events.ndjson": wide + "\n"})
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual(out["candidates"], [])


class CatsAndHurl(Base):
    def test_candidates_for_cats_writes_no_file_when_nothing_could_be_read(self):
        """A CATS folder with no report (the tool failed before it wrote one) is exit 5 and leaves no `candidates/api-cats.json`: an empty file would read as a clean run."""
        folder = self.folder({"run.log": "ERROR: no such file\n", "invocation.json": "{}"}, tool="cats")
        out_file = self.run_dir / "candidates/api-cats.json"
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            rc = api_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--tool", "cats", "--dir", str(folder)])
        self.assertEqual(rc, 5)
        self.assertFalse(out_file.exists())
        self.assertFalse((self.run_dir / "candidates").exists())
        self.assertIn("no cats output could be read", err.getvalue())
        summary = json.loads(out.getvalue())
        self.assertEqual((summary["files"], summary["candidates"], summary["out"]), (0, 0, None))
        (folder / "Test12.json").write_text((FIX / "cats/Test12.json").read_text())                      # a folder with a report still writes its file
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            rc = api_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--tool", "cats", "--dir", str(folder)])
        self.assertEqual(rc, 0)
        self.assertTrue(out_file.is_file())

    def test_a_cats_pass_that_reads_nothing_removes_the_file_of_an_earlier_pass(self):               # T7 minor: the stale file would read as this run's answer
        good = self.folder({"Test12.json": (FIX / "cats/Test12.json").read_text(), "invocation.json": "{}"}, tool="cats")
        failed = self.run_dir / "api" / "cats" / "2"
        failed.mkdir(parents=True)
        (failed / "run.log").write_text("ERROR: no such file\n")
        out_file = self.run_dir / "candidates/api-cats.json"
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(api_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--tool", "cats", "--dir", str(good)]), 0)
        self.assertTrue(out_file.is_file())
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = api_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--tool", "cats", "--dir", str(failed)])
        self.assertEqual(rc, 5)
        self.assertFalse(out_file.exists())                                                              # the earlier pass's candidates are gone
        self.assertIn("earlier pass", err.getvalue())

    def test_a_cats_pass_that_reads_nothing_removes_the_earlier_file_under_a_linked_run_folder(self):
        real = self.root / "elsewhere" / RUN                                                              # the run folder is reached through a link
        real.mkdir(parents=True)
        self.run_dir.rmdir()
        self.run_dir.symlink_to(real, target_is_directory=True)
        old = self.run_dir / "candidates/api-cats.json"
        old.parent.mkdir()
        old.write_text(json.dumps({"candidates": []}))
        empty = self.run_dir / "api" / "cats" / "1"
        empty.mkdir(parents=True)
        (empty / "run.log").write_text("ERROR: no such file\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = api_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--tool", "cats", "--dir", str(empty)])
        self.assertEqual(rc, 5)
        self.assertFalse(old.exists())                                                                   # the stale file goes although the run folder is a link
        self.assertIn("earlier pass", err.getvalue())
        self.assertIn("api-cats.json", err.getvalue())

    def test_a_cats_security_error_carries_evidence_and_a_warn_is_an_observation(self):
        doc = json.loads((FIX / "cats/Test12.json").read_text())
        bypass = dict(doc, fuzzer="BypassAuthenticationFuzzer", testId="Test 20")
        warn = dict(doc, result="warn", fuzzer="NullValuesInFieldsFuzzer", testId="Test 21")
        anonymous = dict(doc, fuzzer="AccessPolicyFuzzer", testId="Test 22", resultReason="Protected endpoint accessible anonymously")
        d = self.folder({"Test12.json": json.dumps(doc), "Test20.json": json.dumps(bypass),
                         "Test21.json": json.dumps(warn), "Test22.json": json.dumps(anonymous)}, tool="cats")
        got = {c["rule_id"]: c for c in api_results.candidates("cats", d, run_dir=self.run_dir)["candidates"]}
        self.assertEqual((got["CheckSecurityHeadersFuzzer"]["kind"], got["CheckSecurityHeadersFuzzer"]["cwe"]),
                         ("security", "CWE-693"))
        self.assertEqual((got["BypassAuthenticationFuzzer"]["cwe"], got["BypassAuthenticationFuzzer"]["severity"]),
                         ("CWE-287", "high"))
        self.assertEqual((got["AccessPolicyFuzzer"]["kind"], got["AccessPolicyFuzzer"]["cwe"], got["AccessPolicyFuzzer"]["severity"]),
                         ("security", "CWE-287", "high"))
        self.assertEqual((got["NullValuesInFieldsFuzzer"]["kind"], got["NullValuesInFieldsFuzzer"]["severity"]),
                         ("observation", "info"))
        self.assertNotIn("evidence", got["NullValuesInFieldsFuzzer"])
        for c in got.values():
            self.assertEqual(c["route"], "GET /orders")
            self.assertEqual(c["signature"].split("|")[2], "2xx")
            findings.normalize(findings.from_candidate(c, confidence="low", oracle_level=1, reproductions=1))
        proof = (self.run_dir / got["BypassAuthenticationFuzzer"]["evidence"][0]).read_text()
        self.assertNotIn("DQ_AUTH", proof)                                  # header names only, no values

    def test_hurl_candidate_names_its_source_and_location(self):
        d = self.run_dir / "api/hurl/1"
        (d / "in").mkdir(parents=True)
        (d / "report.json").write_text((FIX / "hurl/report.json").read_text())
        (d / "in/orders.hurl").write_text("GET {{base_url}}/orders/8\nHTTP *\n")
        c = api_results.candidates("hurl", d, run_dir=self.run_dir)["candidates"][0]
        self.assertEqual(c["source"], "api/hurl/1/in/orders.hurl")
        self.assertEqual(c["location"], {"method": "GET", "uri": "http://shop.example.test/orders/8",
                                         "file": "orders.hurl", "line": 7})
        self.assertEqual(c["route"], "GET /orders/{id}")
        findings.normalize(findings.from_candidate(c, confidence="low", oracle_level=1, reproductions=1))


    def hurl_folder(self, body=None, report=None):
        """A Hurl folder of the fixture report; `body` is what the app answered on the failing request (stored where the report says)."""
        d = self.run_dir / "api/hurl/1"
        (d / "in").mkdir(parents=True)
        (d / "report.json").write_text(report if report is not None else (FIX / "hurl/report.json").read_text())
        (d / "in/orders.hurl").write_text("GET {{base_url}}/orders/8\nHTTP *\n")
        if body is not None:
            (d / "report/store").mkdir(parents=True)
            (d / "report/store/0002_response.json").write_text(body)
        return d

    def test_a_failed_assert_candidate_carries_masked_evidence(self):
        d = self.hurl_folder(body='{"id": 8, "total": 12.5}')
        c = api_results.candidates("hurl", d, run_dir=self.run_dir)["candidates"][0]
        self.assertEqual(c["kind"], "bug")                                       # the kind is the importer's; `findings.py add --kind security` replaces it
        self.assertEqual(len(c["evidence"]), 1)
        self.assertEqual(c["evidence"][0].split("/")[:3], ["evidence", "api", "hurl"])
        path = self.run_dir / c["evidence"][0]
        self.assertTrue(path.is_file())
        text = path.read_text()
        document = json.loads(text)
        self.assertEqual((document["request"]["method"], document["request"]["path"]), ("GET", "/orders/8"))
        self.assertEqual(document["response"]["status_code"], 200)
        self.assertEqual(document["response"]["header_names"], ["Content-Type"])
        self.assertIn("12.5", document["response"]["content"])                   # the stored body excerpt
        self.assertIn("Assert failure", document["assert"]["message"])
        self.assertEqual(document["assert"]["line"], 7)
        self.assertNotIn("Authorization", text)                                  # not even the header's name, as the fixture's request carries it; no value
        self.assertNotIn("Bearer", text)
        self.assertNotIn("shop.example.test", text)                              # no host
        findings.normalize(findings.from_candidate(c, confidence="low", oracle_level=1, reproductions=1))

    def test_the_title_names_the_request(self):
        c = api_results.candidates("hurl", self.hurl_folder(), run_dir=self.run_dir)["candidates"][0]
        self.assertEqual(c["title"], "hurl-assert: GET /orders/{id} (orders.hurl:7)")
        bare = json.loads((FIX / "hurl/report.json").read_text())
        bare[0]["entries"][1]["calls"] = []
        d = self.run_dir / "api/hurl/2"
        d.mkdir(parents=True)
        (d / "report.json").write_text(json.dumps(bare))
        c = api_results.candidates("hurl", d, run_dir=self.run_dir)["candidates"][0]
        self.assertEqual((c["route"], c["title"]), ("UNKNOWN /", "hurl-assert: UNKNOWN / (orders.hurl:7)"))
        self.assertTrue((self.run_dir / c["evidence"][0]).is_file())            # an entry with no request still has its assert message as evidence

    def test_the_id_is_the_same_as_before(self):
        c = api_results.candidates("hurl", self.hurl_folder(), run_dir=self.run_dir)["candidates"][0]
        self.assertEqual((c["id"], c["signature"]), ("API-16b6724b", "orders.hurl:7"))      # the title and the evidence do not enter the id
        self.assertEqual(c["id"], "API-" + findings._sha16(c["signature"])[:8])

    def test_evidence_over_a_secret_in_the_stored_body_is_masked(self):
        d = self.hurl_folder(body='{"note": "password: hunter2-example token=abcdef123456", "api_key": "sekret-example-1"}')
        c = api_results.candidates("hurl", d, run_dir=self.run_dir)["candidates"][0]
        blob = (self.run_dir / c["evidence"][0]).read_text() + json.dumps(c)
        for secret in ("hunter2-example", "abcdef123456", "sekret-example-1"):
            self.assertNotIn(secret, blob)

    def test_a_credential_in_the_query_is_a_reference_in_the_evidence(self):
        report = json.loads((FIX / "hurl/report.json").read_text())
        report[0]["entries"][1]["calls"][0]["request"]["url"] = "http://shop.example.test/orders/8?access_token=live-value-abc123&page=2"
        c = api_results.candidates("hurl", self.hurl_folder(report=json.dumps(report)), run_dir=self.run_dir)["candidates"][0]
        text = (self.run_dir / c["evidence"][0]).read_text()
        self.assertNotIn("live-value-abc123", text)
        self.assertIn("page=2", text)

    def test_hurl_candidate_ids_do_not_collide_across_folders(self):   # LEDGER:312
        def run_in(number, project_path):
            d = self.run_dir / "api/hurl" / str(number)
            (d / "in").mkdir(parents=True)
            (d / "report.json").write_text((FIX / "hurl/report.json").read_text())
            (d / "in/orders.hurl").write_text("GET {{base_url}}/orders/8\nHTTP *\n")
            if project_path is not None:
                (d / "invocation.json").write_text(json.dumps({"tool": "hurl", "spec": ["orders.hurl"],
                                                               "paths": [project_path], "port": None}))
            return api_results.candidates("hurl", d, run_dir=self.run_dir)["candidates"][0]
        a, b = run_in(1, "flows/a/orders.hurl"), run_in(2, "flows/b/orders.hurl")
        again = run_in(3, "flows/a/orders.hurl")
        self.assertNotEqual((a["id"], a["signature"]), (b["id"], b["signature"]))
        self.assertEqual(a["signature"], "flows/a/orders.hurl:7")
        self.assertEqual(a["id"], "API-" + findings._sha16(a["signature"])[:8])
        self.assertEqual((again["id"], again["signature"]), (a["id"], a["signature"]))    # the same file, the same finding
        old = run_in(4, None)                                                              # an older folder with no paths
        self.assertEqual(old["signature"], "orders.hurl:7")
        for hostile in ("../x.hurl", "a\nb.hurl", "x" * 400, "/abs/orders.hurl", "flows/c/other.hurl"):
            odd = run_in(5 + len(hostile), hostile)
            self.assertEqual(odd["signature"], "orders.hurl:7", hostile)                  # a path that is not plain is not used


class Replays(Base):
    def cand(self, **kw):
        base = {"id": "API-1a2b3c4d", "oracle": "http-5xx", "route": "GET /orders/{id}",
                "location": {"method": "GET", "uri": "http://127.0.0.1:%d/orders/7?a=1" % 49153}}
        base.update(kw)
        return base

    def test_every_replay_file_passes_the_hurl_gate_and_holds_no_host(self):
        for oracle, asserts in (("http-5xx", "status < 500"), ("ignored-auth", "status >= 400"), ("bola", "status >= 400")):
            out = api_results.replay(self.cand(oracle=oracle, actor="bob"), run_dir=self.run_dir)
            text = Path(out["hurl"]).read_text()
            self.assertIn(asserts, text)
            self.assertIn("GET {{base_url}}/orders/7?a=1\n", text)
            self.assertNotIn("127.0.0.1", text)
            self.assertEqual(api_cmd.check_hurl(text), "observe")
            self.assertEqual(Path(out["hurl"]), self.run_dir / "api/replay/API-1a2b3c4d.hurl")
            self.assertEqual(api_results.mask_text_keep_refs(text), text)
        text = Path(api_results.replay(self.cand(oracle="ignored-auth"), run_dir=self.run_dir)["hurl"]).read_text()
        self.assertNotIn("Authorization", text)

    def test_a_bola_replay_uses_the_scheme_word_of_the_actors_login_recipe(self):                      # plan 6, B5
        import common
        both = {"peers": ["alice", "bob"]}
        text = Path(api_results.replay(self.cand(oracle="bola", invocation=both, actor="bob"), run_dir=self.run_dir)["hurl"]).read_text()
        self.assertIn("Authorization: Bearer {{token}}\n", text)                                   # no recipe: as before
        common.write_login(self.run_dir, "bob", {"path": "/api/login", "fields": ["email"], "token_field": "token", "scheme": "JWT"})
        out = api_results.replay(self.cand(oracle="bola", invocation=both, actor="bob"), run_dir=self.run_dir)
        text = Path(out["hurl"]).read_text()
        self.assertIn("Authorization: JWT {{token}}\n", text)
        self.assertNotIn("Bearer", text)
        self.assertEqual(api_cmd.check_hurl(text), "observe")                                       # the gate takes the other word
        self.assertEqual(api_results.mask_text_keep_refs(text), text)                               # and the masker leaves the reference alone
        other = Path(api_results.replay(self.cand(oracle="bola", invocation=both, actor="alice"), run_dir=self.run_dir)["hurl"]).read_text()
        self.assertIn("Authorization: Bearer {{token}}\n", other)                                  # alice has no recipe

    def test_a_post_replay_is_a_mutate_file_for_the_gate(self):
        out = api_results.replay(self.cand(route="POST /orders", location={"method": "POST", "uri": "http://h.example.test/orders"}),
                                 run_dir=self.run_dir)
        self.assertEqual(api_cmd.check_hurl(Path(out["hurl"]).read_text()), "mutate")

    def test_bola_replay_never_runs_as_the_owner(self):               # Task 10: the owner always gets 2xx, so it always "reproduces"
        self.assertEqual(set(api_results.replay(self.cand(), run_dir=self.run_dir)), {"hurl"})
        both = {"peers": ["alice", "bob"]}
        out = api_results.replay(self.cand(oracle="bola", invocation=both, actor="bob"), run_dir=self.run_dir)
        self.assertEqual(out["roles"], ["bob"])                        # the peer that got in, not alice who owns the object
        out = api_results.replay(self.cand(oracle="bola", invocation=both, actor="alice"), run_dir=self.run_dir)
        self.assertEqual(out["roles"], ["alice"])
        for kind in ({"role": "alice"}, {"role": "bob"}):              # the old fallback: the run's role may be the owner
            with self.assertRaises(ValueError):
                api_results.replay(self.cand(oracle="bola", **kind), run_dir=self.run_dir)
        with self.assertRaises(ValueError):                            # an actor that is no peer of the run is not believed
            api_results.replay(self.cand(oracle="bola", invocation=both, actor="mallory"), run_dir=self.run_dir)
        for bad in ("-x", "a b", ["bob"], 7, ""):
            with self.assertRaises(ValueError, msg=repr(bad)):
                api_results.replay(self.cand(oracle="bola", invocation=both, actor=bad), run_dir=self.run_dir)

    def test_a_bola_candidate_without_an_actor_replays_as_the_seeded_peer_command(self):
        cand = self.cand(oracle="bola", seed=9, invocation=dict(self.ST, peers=["alice", "bob"]))
        out = api_results.replay(cand, run_dir=self.run_dir)
        self.assertEqual(set(out), {"argv"})                           # both peers are compared by Schemathesis itself
        args = self.parsed(out)
        self.assertEqual((args.command, args.peers, args.checks, args.seed),
                         ("schemathesis", "alice,bob", "object_level_authorization", 9))
        with self.assertRaises(ValueError):
            api_results.replay(self.cand(oracle="bola", invocation=self.ST), run_dir=self.run_dir)       # no peers, no actor

    def test_replay_carries_brackets_in_a_query(self):                 # LEDGER:309
        for uri, tail in (("http://h.example.test/items?ids[]=1&ids[]=2", "/items?ids[]=1&ids[]=2"),
                          ("http://h.example.test/a[0]/b?f[x][y]=3", "/a[0]/b?f[x][y]=3")):
            out = api_results.replay(self.cand(location={"method": "GET", "uri": uri}), run_dir=self.run_dir)
            text = Path(out["hurl"]).read_text()
            self.assertIn("GET {{base_url}}%s\n" % tail, text)
            self.assertEqual(api_cmd.check_hurl(text), "observe")
            self.assertEqual(api_results.mask_text_keep_refs(text), text)
        for uri in ("http://h.example.test/a?x={y}", "http://h.example.test/{id}", "http://h.example.test/a?x=\"1\""):
            with self.assertRaises(ValueError, msg=uri):               # braces and quotes stay refused
                api_results.replay(self.cand(location={"method": "GET", "uri": uri}), run_dir=self.run_dir)

    def test_untrusted_candidates_are_refused_and_nothing_is_written(self):
        bad = [self.cand(id="API-ABCDEF12"), self.cand(id="../x"), self.cand(id="API-1a2b3c4"),
               self.cand(location={"method": "TRACK", "uri": "http://h.example.test/x"}),
               self.cand(location={"method": "CONNECT", "uri": "http://h.example.test/x"}),
               self.cand(location={"method": "GET", "uri": "http://h.example.test/a b"}),
               self.cand(location={"method": "GET", "uri": "http://h.example.test/a\r\nHost: x"}),
               self.cand(location={"method": "GET", "uri": "http://h.example.test/a/{{base_url}}"}),
               self.cand(location={"method": "GET", "uri": "http://h.example.test/a?x=a{{token}}"}),     # only a whole query value may be the reference
               self.cand(location={"method": "GET", "uri": "http://h.example.test/a\x00b"}),
               self.cand(location={"method": "GET", "uri": "http://h.example.test/a\tb"}),
               self.cand(location={"method": "GET", "uri": "http://h.example.test/%s" % ("a" * 2100)}),
               self.cand(location={"method": "GET"}), self.cand(location={"method": ["GET"], "uri": "http://h.example.test/x"}),
               self.cand(route="-x /orders"), self.cand(route="GET /a\nb"), self.cand(route=["GET /a"]),
               self.cand(route="FETCH /a"), self.cand(oracle=7), {"id": "API-1a2b3c4d"}, "not a mapping"]
        for candidate in bad:
            with self.assertRaises(ValueError, msg=repr(candidate)[:100]):
                api_results.replay(candidate, run_dir=self.run_dir)
        self.assertFalse((self.run_dir / "api/replay").exists())

    def test_the_schemathesis_command_is_refused_for_bad_invocation_values(self):
        ok = {"service": "web", "port": 3000, "spec": "openapi.json", "role": "bob"}
        base = self.cand(oracle="schema-violation")
        for patch in ({"service": "-x"}, {"service": ["web"]}, {"port": 0}, {"port": "x"}, {"port": True},
                      {"spec": "-x"}, {"spec": ["a.json"]}, {"spec": "a\nb"}, {"role": "-x"}, {"role": ["a"]},
                      {"spec_path": "/openapi.json"}, {"spec": None}):
            with self.assertRaises(ValueError, msg=str(patch)):
                api_results.replay(dict(base, invocation=dict(ok, **patch)), run_dir=self.run_dir)
        with self.assertRaises(ValueError):
            api_results.replay(dict(base, invocation=ok, seed="42"), run_dir=self.run_dir)
        with self.assertRaises(ValueError):
            api_results.replay(dict(base), run_dir=self.run_dir)
        spec_path = {k: v for k, v in ok.items() if k != "spec"}
        argv = api_results.replay(dict(base, invocation=dict(spec_path, spec_path="/openapi.json", role=None)),
                                  run_dir=self.run_dir)["argv"]
        self.assertEqual(argv[argv.index("--spec-path") + 1], "/openapi.json")
        self.assertNotIn("--role", argv)
        self.assertNotIn("--seed", argv)

    def test_the_command_line_parses_with_the_real_parser(self):
        cand = self.cand(oracle="schema-violation", seed=7,
                         invocation={"service": "web", "port": 3000, "spec": "docs/openapi.json", "role": "bob"})
        argv = api_results.replay(cand, run_dir=self.run_dir)["argv"]
        self.assertEqual(argv[:2], [sys.executable, "-B"])
        args = api_cmd.build_parser().parse_args(argv[3:])
        self.assertEqual((args.command, args.run, args.service, args.port, args.spec, args.role, args.seed, args.operation,
                          args.checks),
                         ("schemathesis", RUN, "web", 3000, "docs/openapi.json", "bob", 7, ["GET /orders/{id}"],
                          "response_schema_conformance"))

    # ---- T11-c1: replays that can reproduce

    ST = {"tool": "schemathesis", "service": "web", "port": 3000, "spec": "docs/openapi.json", "role": "bob"}
    CATS = {"tool": "cats", "service": "web", "port": 3000, "spec": "docs/openapi.json", "role": "bob"}

    def parsed(self, out):
        return api_cmd.build_parser().parse_args(out["argv"][3:])

    def test_a_cats_candidate_replays_as_the_cats_command_for_its_own_path(self):
        cand = self.cand(oracle="cats", route="GET /orders/{id}", rule_id="CheckSecurityHeadersFuzzer", seed=7,
                         invocation=self.CATS)
        out = api_results.replay(cand, run_dir=self.run_dir)
        self.assertEqual(set(out), {"argv"})
        self.assertTrue(out["argv"][2].endswith("api_cmd.py") and out["argv"][3] == "cats")
        args = self.parsed(out)
        self.assertEqual((args.command, args.run, args.service, args.port, args.spec, args.role, args.paths),
                         ("cats", RUN, "web", 3000, "docs/openapi.json", "bob", "/orders/{id}"))
        for flag in ("--operation", "--seed", "--checks", "--peers", "--spec-path"):
            self.assertNotIn(flag, out["argv"])
        no_role = dict(self.CATS)
        del no_role["role"]
        self.assertNotIn("--role", api_results.replay(dict(cand, invocation=no_role), run_dir=self.run_dir)["argv"])

    # ---- Task 11: a staging target replays to the same origin, through the same route

    TARGET = "https://shop.example.test"
    ST_TARGET = {"tool": "schemathesis", "service": None, "port": None, "target": TARGET, "spec": "docs/openapi.json", "role": "bob"}
    CATS_TARGET = {"tool": "cats", "service": None, "port": None, "target": TARGET, "spec": "docs/openapi.json", "role": "bob"}

    def test_replay_of_a_staging_candidate_targets_the_same_origin(self):
        cand = self.cand(oracle="schema-violation", seed=7, invocation=self.ST_TARGET)
        out = api_results.replay(cand, run_dir=self.run_dir)
        self.assertEqual(set(out), {"argv"})
        args = self.parsed(out)
        self.assertEqual((args.command, args.target, args.service, args.port, args.spec, args.role, args.seed),
                         ("schemathesis", self.TARGET, None, None, "docs/openapi.json", "bob", 7))
        for flag in ("--service", "--port"):
            self.assertNotIn(flag, out["argv"])                          # the same route again: choose_route decides it from the target
        # a path on the origin, a served schema, a CATS contract and a seeded body-carrying candidate all keep the target as recorded
        for invocation in (dict(self.ST_TARGET, target=self.TARGET + "/api/v2"), dict(self.ST_TARGET, target="http://shop.example.test:8080/")):
            args = self.parsed(api_results.replay(dict(cand, invocation=invocation), run_dir=self.run_dir))
            self.assertEqual(args.target, invocation["target"])
        no_spec = {k: v for k, v in self.ST_TARGET.items() if k != "spec"}
        args = self.parsed(api_results.replay(dict(cand, invocation=dict(no_spec, spec_path="/openapi.json")), run_dir=self.run_dir))
        self.assertEqual((args.target, args.spec_path, args.spec), (self.TARGET, "/openapi.json", None))
        cats = api_results.replay(self.cand(oracle="cats", route="GET /orders/{id}", rule_id="CheckSecurityHeadersFuzzer", seed=7,
                                            invocation=self.CATS_TARGET), run_dir=self.run_dir)
        args = self.parsed(cats)
        self.assertEqual((args.command, args.target, args.service, args.spec, args.paths), ("cats", self.TARGET, None, "docs/openapi.json", "/orders/{id}"))
        post = self.cand(oracle="http-5xx", route="POST /orders", seed=3, invocation=self.ST_TARGET,
                         location={"method": "POST", "uri": "https://shop.example.test/orders"})
        args = self.parsed(api_results.replay(post, run_dir=self.run_dir))
        self.assertEqual((args.command, args.target, args.checks), ("schemathesis", self.TARGET, "not_a_server_error"))
        both = self.cand(oracle="bola", seed=9, invocation=dict(self.ST_TARGET, peers=["alice", "bob"]))
        args = self.parsed(api_results.replay(both, run_dir=self.run_dir))
        self.assertEqual((args.target, args.peers), (self.TARGET, "alice,bob"))

    def test_a_seeded_replay_of_another_method_keeps_the_operation_name(self):
        post = self.cand(oracle="http-5xx", route="POST /notes/{id}", operation="PUT /notes/{id}", seed=3,
                         invocation=self.ST_TARGET, location={"method": "POST", "uri": "https://shop.example.test/notes/7"})
        args = self.parsed(api_results.replay(post, run_dir=self.run_dir))
        self.assertEqual(args.operation, ["PUT /notes/{id}"])                          # `--include-name` matches the operation's own name
        for bad in ("-x /notes", "PUT /a\nb", ["PUT /a"], "FETCH /a"):
            with self.assertRaises(ValueError, msg=bad):
                api_results.replay(dict(post, operation=bad), run_dir=self.run_dir)

    def test_a_candidate_read_from_a_staging_run_replays_to_that_origin(self):
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events.ndjson").read_text(),
                         "invocation.json": json.dumps({"schema": "deep-qa/api-invocation@1", "tool": "schemathesis", "service": None,
                                                        "port": None, "target": self.TARGET, "spec": "openapi.json", "role": "alice",
                                                        "peers": []})}, tool="schemathesis")
        found = api_results.candidates("schemathesis", d, run_dir=self.run_dir)["candidates"]
        self.assertTrue(found)
        for c in found:
            self.assertEqual(c["invocation"]["target"], self.TARGET)
            self.assertNotIn("service", c["invocation"])
            if c["oracle"] in ("schema-violation", "status-code", "use-after-free", "negative-data-accepted"):
                self.assertEqual(self.parsed(api_results.replay(c, run_dir=self.run_dir)).target, self.TARGET)
            elif c["oracle"] in ("http-5xx", "ignored-auth") and c["location"]["method"] in ("GET", "HEAD", "DELETE", "OPTIONS"):
                out = api_results.replay(c, run_dir=self.run_dir)
                self.assertEqual(out["target"], self.TARGET)                       # the Hurl file runs with `hurl --target` of the same origin
                self.assertNotIn("shop.example", Path(out["hurl"]).read_text())

    def test_a_hurl_replay_names_the_origin_the_run_used_and_an_old_invocation_names_none(self):
        d = self.run_dir / "api/hurl/1"
        (d / "in").mkdir(parents=True)
        (d / "report.json").write_text((FIX / "hurl/report.json").read_text())
        (d / "in/orders.hurl").write_text((FIX / "hurl/ok.hurl").read_text())
        (d / "invocation.json").write_text(json.dumps({"schema": "deep-qa/api-invocation@1", "tool": "hurl", "service": None, "port": None,
                                                       "spec": ["orders.hurl"], "paths": ["orders.hurl"], "role": None, "peers": [],
                                                       "target": self.TARGET, "cls": "observe"}))
        cand = api_results.candidates("hurl", d, run_dir=self.run_dir)["candidates"][0]
        self.assertEqual(api_results.replay(cand, run_dir=self.run_dir)["target"], self.TARGET)
        old = self.cand(invocation={"tool": "schemathesis", "service": "web", "port": 3000, "spec": "openapi.json"})
        self.assertEqual(set(api_results.replay(old, run_dir=self.run_dir)), {"hurl"})        # a sandbox run: the caller names the base

    def test_a_replay_refuses_a_target_that_is_not_a_plain_origin_or_that_has_a_sandbox_service_too(self):
        base = self.cand(oracle="schema-violation", seed=7)
        for patch in ({"target": "-x"}, {"target": "ftp://shop.example.test"}, {"target": "http://u:p@shop.example.test"},
                      {"target": "https://shop.example.test/?a=1"}, {"target": "https://shop.example.test/#x"}, {"target": "shop.example.test"},
                      {"target": ["https://shop.example.test"]}, {"target": "https://shop.example.test/a b"}, {"target": "https://"},
                      {"target": "https://shop.example.test\nx"}, {"service": "web", "port": 3000}, {"service": "web"}, {"port": 3000}):
            with self.assertRaises(ValueError, msg=str(patch)):
                api_results.replay(dict(base, invocation=dict(self.ST_TARGET, **patch)), run_dir=self.run_dir)
        with self.assertRaises(ValueError):
            api_results.replay(self.cand(invocation=dict(self.ST_TARGET, target="-x")), run_dir=self.run_dir)        # nor in a Hurl replay
        for bad in ({"target": "https://shop.example.test", "spec": ["a.hurl"]},):
            with self.assertRaises(ValueError):                                                                  # a Hurl run cannot replay as Schemathesis
                api_results.replay(dict(base, invocation=dict(self.ST_TARGET, **bad)), run_dir=self.run_dir)
        self.assertFalse((self.run_dir / "api/replay").exists())

    def test_a_cats_candidate_is_recognised_by_its_invocation_tool_too(self):
        cand = self.cand(oracle="http-5xx", invocation=self.CATS)
        self.assertEqual(self.parsed(api_results.replay(cand, run_dir=self.run_dir)).command, "cats")

    def test_a_cats_replay_refuses_what_the_cats_command_cannot_take(self):
        base = self.cand(oracle="cats", invocation=self.CATS)
        for patch in ({"service": "-x"}, {"port": 0}, {"spec": "-x"}, {"spec": ["a.json"]}, {"spec": None},
                      {"role": "-x"}, {"role": ["a"]}, {"spec_path": "/openapi.json"}):
            with self.assertRaises(ValueError, msg=str(patch)):
                api_results.replay(dict(base, invocation=dict(self.CATS, **patch)), run_dir=self.run_dir)
        no_spec = {k: v for k, v in self.CATS.items() if k != "spec"}
        for invocation in (dict(no_spec, spec_path="/openapi.json"), {}, None):       # cats takes a file, never a served path
            with self.assertRaises(ValueError, msg=str(invocation)):
                api_results.replay(dict(base, invocation=invocation), run_dir=self.run_dir)
        for route in ("GET /orders,items", "GET /a b", "GET /a\nb", "GET orders", "-x /a", ["GET /a"]):
            with self.assertRaises(ValueError, msg=str(route)):
                api_results.replay(dict(base, route=route), run_dir=self.run_dir)
        with self.assertRaises(ValueError):
            api_results.replay(dict(base, route="GET /a%s" % ("b" * 400)), run_dir=self.run_dir)

    def test_a_body_carrying_candidate_with_a_seed_replays_as_the_seeded_schemathesis_command(self):
        checks = {"http-5xx": "not_a_server_error", "ignored-auth": "ignored_auth", "bola": "object_level_authorization"}
        for method in ("POST", "PUT", "PATCH"):
            for oracle, check in checks.items():
                invocation = dict(self.ST, peers=["alice", "bob"]) if oracle == "bola" else self.ST
                cand = self.cand(oracle=oracle, route="%s /orders/{id}" % method, seed=42, invocation=invocation,
                                 location={"method": method, "uri": "http://h.example.test/orders/7"})
                out = api_results.replay(cand, run_dir=self.run_dir)
                self.assertEqual(set(out), {"argv"}, msg=(method, oracle))
                args = self.parsed(out)
                self.assertEqual((args.command, args.operation, args.seed, args.checks),
                                 ("schemathesis", ["%s /orders/{id}" % method], 42, check), msg=(method, oracle))
                self.assertEqual(args.peers, "alice,bob" if oracle == "bola" else None)
        self.assertFalse((self.run_dir / "api/replay").exists())

    def test_without_a_seed_or_an_invocation_or_a_body_the_hurl_file_stays(self):
        post = dict(route="POST /orders", location={"method": "POST", "uri": "http://h.example.test/orders"})
        out = api_results.replay(self.cand(invocation=self.ST, **post), run_dir=self.run_dir)             # no seed
        self.assertEqual(set(out), {"hurl"})
        out = api_results.replay(self.cand(seed=3, **post), run_dir=self.run_dir)                          # no invocation
        self.assertEqual(set(out), {"hurl"})
        out = api_results.replay(self.cand(oracle="bola", invocation=dict(self.ST, peers=["a", "b"]), actor="b", **post),
                                 run_dir=self.run_dir)
        self.assertEqual((set(out), out["roles"]), ({"hurl", "roles"}, ["b"]))
        for method in ("GET", "HEAD", "DELETE", "OPTIONS"):                                                # no body: Hurl keeps it
            cand = self.cand(route="%s /orders/{id}" % method, seed=3, invocation=self.ST,
                             location={"method": method, "uri": "http://h.example.test/orders/7"})
            self.assertEqual(set(api_results.replay(cand, run_dir=self.run_dir)), {"hurl"}, msg=method)

    def test_a_body_carrying_bola_replay_needs_peers_and_refuses_bad_values(self):
        base = self.cand(oracle="bola", route="POST /orders", seed=1, invocation=dict(self.ST, peers=["alice", "bob"]),
                         location={"method": "POST", "uri": "http://h.example.test/orders"})
        for peers in ([], ["-x", "bob"], ["a,b", "c"], [["a"], "b"], "alice,bob", ["a" * 70, "b"], ["a b", "c"]):
            with self.assertRaises(ValueError, msg=str(peers)):
                api_results.replay(dict(base, invocation=dict(self.ST, peers=peers)), run_dir=self.run_dir)
        with self.assertRaises(ValueError):
            api_results.replay(dict(base, invocation=self.ST), run_dir=self.run_dir)
        for bad in (dict(self.ST, service="-x"), dict(self.ST, port=0), dict(self.ST, spec="-x")):
            with self.assertRaises(ValueError, msg=str(bad)):       # an invalid invocation never falls back to a body-less file
                api_results.replay(dict(base, invocation=dict(bad, peers=["a", "b"])), run_dir=self.run_dir)
        with self.assertRaises(ValueError):
            api_results.replay(dict(base, seed="1"), run_dir=self.run_dir)
        self.assertFalse((self.run_dir / "api/replay").exists())

    def test_every_schemathesis_argv_replay_passes_its_own_check(self):
        for oracle, check in (("status-code", "status_code_conformance"), ("schema-violation", "response_schema_conformance"),
                              ("negative-data-accepted", "negative_data_rejection"), ("use-after-free", "use_after_free"),
                              ("http-5xx", "not_a_server_error")):
            route = "POST /orders" if oracle == "http-5xx" else "GET /orders/{id}"
            cand = self.cand(oracle=oracle, route=route, seed=5, invocation=self.ST,
                             location={"method": route.split()[0], "uri": "http://h.example.test/orders/7"})
            argv = api_results.replay(cand, run_dir=self.run_dir)["argv"]
            self.assertEqual(argv[argv.index("--checks") + 1], check, msg=oracle)
            self.assertEqual(self.parsed({"argv": argv}).checks, check)
        for oracle in ("unknown-oracle", "cats-thing", "hurl-x"):       # no Schemathesis check can repeat these
            with self.assertRaises(ValueError, msg=oracle):
                api_results.replay(self.cand(oracle=oracle, invocation=self.ST), run_dir=self.run_dir)

    def test_a_failed_hurl_assert_is_repeated_from_its_checked_input(self):
        d = self.run_dir / "api/hurl/1"
        (d / "in").mkdir(parents=True)
        (d / "report.json").write_text((FIX / "hurl/report.json").read_text())
        (d / "in/orders.hurl").write_text((FIX / "hurl/ok.hurl").read_text())
        cand = api_results.candidates("hurl", d, run_dir=self.run_dir)["candidates"][0]
        out = api_results.replay(cand, run_dir=self.run_dir)
        self.assertEqual(Path(out["hurl"]).read_text(), (FIX / "hurl/ok.hurl").read_text())
        for source in (None, "../../outside.hurl", "api/hurl/1/in/missing.hurl", "-x"):
            with self.assertRaises(ValueError):
                api_results.replay(dict(cand, source=source), run_dir=self.run_dir)
        (d / "in/orders.hurl").write_text("GET https://evil.example.test/x\nHTTP *\n")      # never runs, the gate refuses it
        with self.assertRaises(ValueError):
            api_results.replay(cand, run_dir=self.run_dir)
        (d / "in/link.hurl").symlink_to(FIX / "hurl/ok.hurl")
        with self.assertRaises(ValueError):
            api_results.replay(dict(cand, source="api/hurl/1/in/link.hurl"), run_dir=self.run_dir)

    def test_a_replay_overwrites_its_own_file(self):
        api_results.replay(self.cand(), run_dir=self.run_dir)
        out = api_results.replay(self.cand(location={"method": "GET", "uri": "http://h.example.test/other"}), run_dir=self.run_dir)
        self.assertIn("/other", Path(out["hurl"]).read_text())
        self.assertEqual(os.listdir(str(self.run_dir / "api/replay")), ["API-1a2b3c4d.hurl"])


class FromCandidate(unittest.TestCase):
    def test_keeps_the_finding_fields_and_drops_the_bookkeeping(self):
        cand = {"id": "API-1a2b3c4d", "invocation": {"service": "web"}, "seed": 4, "role": "bob", "source": "x",
                "title": "t", "surface": "api", "kind": "bug", "severity": "high", "oracle": "http-5xx",
                "route": "GET /a", "signature": "s", "oracle_level": 2, "reproductions": {"passed": 1, "attempts": 3},
                "location": {"method": "GET", "uri": "http://h.example.test/a?token=abc123", "junk": 1}}
        raw = findings.from_candidate(cand, confidence="high", oracle_level="1", reproductions=2)
        for dropped in ("id", "invocation", "seed", "role", "source"):
            self.assertNotIn(dropped, raw)
        self.assertEqual(raw["oracle_level"], 1)
        self.assertEqual(raw["reproductions"], {"passed": 2, "attempts": 3})
        self.assertEqual(raw["location"]["uri"], "http://h.example.test/a?token=***")
        self.assertNotIn("junk", raw["location"])
        self.assertEqual(findings.from_candidate(cand, confidence="low", oracle_level=1, reproductions=0)["reproductions"],
                         {"passed": 0, "attempts": 3})
        self.assertEqual(findings.normalize(raw)["surface"], "api")

    def test_refuses_what_is_not_a_candidate_or_a_count(self):
        with self.assertRaises(findings.FindingError):
            findings.from_candidate([], confidence="low", oracle_level=1, reproductions=1)
        for bad in (True, -1, "2", 1.5):
            with self.assertRaises(findings.FindingError):
                findings.from_candidate({}, confidence="low", oracle_level=1, reproductions=bad)

    def test_masks_free_text(self):
        raw = findings.from_candidate({"title": "t", "actual": "got password: hunter2-example"}, confidence="low",
                                      oracle_level=1, reproductions=1)
        self.assertNotIn("hunter2-example", raw["actual"])


class AnswerTally(Base):
    """What the run's answers say about how real a pass is: a target that rate-limits one key answers 429 to many requests, and a
    check that "passed" on a 429 never reached the code under test. The fixture is a demo notes API run with a third of its
    answers 429."""

    def read(self, name="events-rate-limited.ndjson", text=None, tool="schemathesis"):
        d = self.folder({"events.ndjson": text if text is not None else (FIX / "schemathesis" / name).read_text()}, tool=tool)
        return api_results.candidates("schemathesis", d, run_dir=self.run_dir)

    def run_cli(self, *args):
        return run_py(APIQA / "api_results.py", "--root", str(self.root), *args, cwd=self.root)

    def test_the_tally_counts_429_and_reports_the_share(self):
        out = self.read()
        answers = out["answers"]
        self.assertEqual((answers["total"], answers["rate_limited"]), (25, 8))
        self.assertEqual(answers["by_class"], {"2xx": 11, "4xx": 12, "5xx": 2})
        self.assertAlmostEqual(answers["rate_limited_share"], 1 / 3, delta=0.03)
        self.assertEqual(out["coverage"], "reduced")
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events-rate-limited.ndjson").read_text()}, tool="schemathesis")
        r = self.run_cli("candidates", "--run", RUN, "--tool", "schemathesis", "--dir", str(d))
        self.assertEqual(r.returncode, 0, r.stderr)
        printed = json.loads(r.stdout)
        self.assertEqual((printed["answers"]["rate_limited"], printed["coverage"]), (8, "reduced"))
        self.assertIn("429", r.stderr)                                       # a reduced result says so on standard error
        self.assertIn("reduced", r.stderr)
        written = json.loads((self.run_dir / "candidates/api-schemathesis.json").read_text())
        self.assertEqual((written["coverage"], written["answers"]["total"]), ("reduced", 25))

    def test_a_clean_run_reports_full_coverage_and_no_warning(self):
        out = self.read("events.ndjson")
        self.assertEqual(out["coverage"], "full")
        self.assertEqual((out["answers"]["total"], out["answers"]["rate_limited"], out["answers"]["rate_limited_share"]), (5, 0, 0.0))
        self.assertEqual(out["answers"]["by_class"], {"2xx": 4, "5xx": 1})
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events.ndjson").read_text()}, tool="schemathesis")
        r = self.run_cli("candidates", "--run", RUN, "--tool", "schemathesis", "--dir", str(d))
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(json.loads(r.stdout)["coverage"], "full")

    def test_a_run_with_no_recorded_answer_is_not_called_full(self):
        out = self.read(text=json.dumps({"name": "not_a_server_error", "status": "failure", "label": "GET /p", "message": "500"}) + "\n")
        self.assertEqual(out["answers"]["total"], 0)
        self.assertIsNone(out["answers"]["rate_limited_share"])               # no share is not a share of 0
        self.assertEqual(out["coverage"], "reduced")

    def test_the_other_tools_carry_no_answer_tally(self):
        d = self.folder({"report.json": (FIX / "hurl/report.json").read_text()}, tool="hurl")
        out = api_results.candidates("hurl", d, run_dir=self.run_dir)
        self.assertNotIn("answers", out)
        self.assertNotIn("coverage", out)

    def test_peers_count_is_reported_or_marked_not_recorded(self):
        peers = self.read()["answers"]["peers"]
        self.assertEqual(peers, {"sent": 4, "served": 0, "rate_limited": 2})      # bob and carol, twice each: two answered 429
        self.assertEqual(self.read("events.ndjson")["answers"]["peers"], {"sent": 1, "served": 1, "rate_limited": 0})
        for text in ((FIX / "schemathesis/live/events.ndjson").read_text(),            # the recorded live run holds no peer identity
                     (FIX / "schemathesis/events-rate-limited.ndjson").read_text().replace("auth_identity", "identity_of")):
            answers = self.read(text=text)["answers"]
            self.assertIsNone(answers["peers"])
            self.assertIn("not recorded", answers["peers_note"])                  # null with a reason, never a silent 0

    def test_a_replay_with_many_429_is_inconclusive_and_not_an_attempt(self):
        def share(limited, total):
            return {"total": total, "rate_limited": limited, "rate_limited_share": round(limited / total, 4) if total else None}
        got = api_results.replay_verdict(share(4, 10), failed=False)
        self.assertEqual(got, {"verdict": "inconclusive: rate limited", "counts_as_attempt": False, "failure_recorded": False})
        got = api_results.replay_verdict(share(0, 10), failed=False)
        self.assertEqual(got, {"verdict": "not reproduced", "counts_as_attempt": True, "failure_recorded": False})
        got = api_results.replay_verdict(share(0, 10), failed=True)
        self.assertEqual((got["verdict"], got["counts_as_attempt"]), ("reproduced", True))
        self.assertEqual(api_results.replay_verdict(share(1, 4), False)["verdict"], "inconclusive: rate limited")   # 25 % is the line
        self.assertEqual(api_results.replay_verdict(share(24, 100), False)["verdict"], "not reproduced")
        again = api_results.replay_verdict(share(5, 10), failed=True)                # a failure under rate limiting is still reported
        self.assertEqual((again["verdict"], again["counts_as_attempt"], again["failure_recorded"]),
                         ("inconclusive: rate limited", False, True))
        for failed in (False, True):                       # no answer recorded (refused connection, run cut short): nothing was tested
            got = api_results.replay_verdict(share(0, 0), failed)
            self.assertEqual(got, {"verdict": "inconclusive: no answer recorded", "counts_as_attempt": False, "failure_recorded": failed})

    def test_coverage_is_reduced_from_exactly_ten_percent_of_429_and_when_nothing_was_answered(self):
        def share(limited, total):
            return {"total": total, "rate_limited": limited, "rate_limited_share": round(limited / total, 4) if total else None}
        self.assertEqual(api_results.coverage_of(share(1, 10)), "reduced")              # exactly 10 % is the line
        self.assertEqual(api_results.coverage_of(share(999, 10000)), "full")            # 9.99 % is not
        self.assertEqual(api_results.coverage_of(share(1, 4)), "reduced")               # exactly 25 % (the replay's line) is far past it
        self.assertEqual(api_results.coverage_of(share(0, 10)), "full")
        self.assertEqual(api_results.coverage_of(share(0, 0)), "reduced")               # no answer recorded: nothing says the passes were real
        self.assertEqual(api_results.replay_verdict(share(999, 10000), False)["verdict"], "not reproduced")   # between the two lines a replay still counts
        self.assertEqual(api_results.replay_verdict(share(1, 10), False)["verdict"], "not reproduced")

    def http_5xx(self, out):
        return {c["route"]: c for c in out["candidates"] if c["oracle"] == "http-5xx"}

    def test_http_5xx_candidate_takes_the_method_of_the_failing_request(self):
        out = self.read()
        found = self.http_5xx(out)
        self.assertIn("TRACE /notes/{id}", found)                                    # the operation is GET, the failing request TRACE
        trace = found["TRACE /notes/{id}"]
        self.assertEqual(trace["location"]["method"], "TRACE")
        self.assertEqual(trace["signature"], "http-5xx|TRACE *|5xx")                  # R5: keyed by the method, not by the path
        self.assertTrue(trace["actual"].startswith("HTTP 500 from TRACE /notes/{id}"), trace["actual"])
        self.assertEqual(trace["operation"], "GET /notes/{id}")                      # the operation the run was testing, kept apart
        self.assertNotIn("GET /notes/{id}", found)                                   # that route did not fail
        replayed = api_results.replay(trace, run_dir=self.run_dir)
        text = Path(replayed["hurl"]).read_text()
        self.assertTrue(text.startswith("TRACE {{base_url}}/notes/7\n"), text)       # a Hurl replay sends the failing method
        self.assertEqual(api_cmd.check_hurl(text), "mutate")                         # TRACE is no read: the guard class follows

    def test_a_candidate_whose_method_is_the_operations_has_no_operation_key(self):
        found = self.http_5xx(self.read("events.ndjson"))
        self.assertTrue(found)
        for candidate in found.values():
            self.assertNotIn("operation", candidate)

    def test_failed_checks_without_an_oracle_are_counted_not_dropped(self):
        out = self.read()
        self.assertEqual(out["unmapped_checks"], {"content_type_conformance": 1})
        self.assertFalse([c for c in out["candidates"] if c.get("rule_id") == "content_type_conformance"])
        clean = self.read("events.ndjson")
        self.assertEqual(clean["unmapped_checks"], {})
        self.assertEqual(out["skipped"] - clean["skipped"], 1)                       # a check nobody read is a scan that did not report
        printed = json.loads(self.run_cli_summary("events-rate-limited.ndjson").stdout)
        self.assertEqual(printed["unmapped_checks"], {"content_type_conformance": 1})

    def run_cli_summary(self, name, *files):
        d = self.folder(dict({"events.ndjson": (FIX / "schemathesis" / name).read_text()}, **dict(files)), tool="schemathesis")
        return run_py(APIQA / "api_results.py", "--root", str(self.root), "candidates", "--run", RUN, "--tool", "schemathesis",
                      "--dir", str(d), cwd=self.root)

    def test_a_declared_501_is_not_a_candidate_and_is_counted(self):
        document = (FIX / "schemathesis/openapi-notes.json").read_text()
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events-rate-limited.ndjson").read_text(), "openapi.json": document},
                        tool="schemathesis")
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual(out["declared_5xx"], 1)
        found = self.http_5xx(out)
        self.assertNotIn("GET /notes/{id}/export", found)                            # the document lists 501 for it
        self.assertIn("TRACE /notes/{id}", found)                                    # the document says nothing of TRACE
        self.assertEqual(out["openapi_document"], "read")
        bare = self.read(tool="schemathesis-bare")                                    # no document: nothing can be declared
        self.assertEqual((bare["declared_5xx"], bare["openapi_document"]), (0, "not recorded"))
        self.assertIn("GET /notes/{id}/export", self.http_5xx(bare))
        printed = json.loads(self.run_cli_summary("events-rate-limited.ndjson", ("openapi.json", document)).stdout)
        self.assertEqual(printed["declared_5xx"], 1)

    def test_a_501_declared_in_a_recorded_yaml_document_is_no_candidate(self):                  # R7: the document api_cmd records for an openapi.yaml
        yaml_text = "openapi: 3.0.3\npaths:\n  /notes/{id}/export:\n    get:\n      responses:\n        200: {description: ok}\n        501: {description: export is disabled}\n"
        with mock.patch.object(api_cmd.app_model, "yaml_to_json", return_value=json.loads(json.dumps(
                {"openapi": "3.0.3", "paths": {"/notes/{id}/export": {"get": {"responses": {200: {"description": "ok"}, 501: {"description": "disabled"}}}}}}))):
            recorded = Path(tempfile.mkdtemp(prefix="deep-qa-yaml-", dir=str(self.root)))
            (self.root / "openapi.yaml").write_text(yaml_text)
            api_cmd._record_document(self.root / "openapi.yaml", recorded, self.run_dir.name)
        document = (recorded / "openapi.json").read_text()
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events-rate-limited.ndjson").read_text(), "openapi.json": document}, tool="schemathesis")
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual((out["declared_5xx"], out["openapi_document"]), (1, "read"))
        self.assertNotIn("GET /notes/{id}/export", self.http_5xx(out))

    def test_an_undeclared_500_is_still_a_high_candidate(self):
        document = (FIX / "schemathesis/openapi-notes.json").read_text()
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events.ndjson").read_text(), "openapi.json": document}, tool="schemathesis")
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        found = self.http_5xx(out)
        self.assertEqual(out["declared_5xx"], 0)
        self.assertTrue(found)
        self.assertTrue(all(c["severity"] == "high" for c in found.values()), found)
        spec = json.loads(document)
        export = spec["paths"]["/notes/{id}/export"]["get"]["responses"]
        self.assertIn("501", export)                                                 # the fixture declares it: without it this half tests nothing
        export["404"] = export.pop("501")
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events-rate-limited.ndjson").read_text(),
                         "openapi.json": json.dumps(spec)}, tool="schemathesis2")
        again = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual(again["declared_5xx"], 0)                                   # 501 no longer listed: a high candidate again
        export = self.http_5xx(again)["GET /notes/{id}/export"]
        self.assertEqual(export["severity"], "high")

    def drafted_folder(self, kind="drafted"):
        """A Schemathesis folder of a run on a skeleton drafted from the app model: the draft as its `openapi.json`, an `invocation.json`
        that says so (`kind` None: a run on a real spec), and the events of a run whose 5xx answers include the one the real fixture declares."""
        nodes = dict(app_model.make_node("operation", "api", path, method=method, source="static") for method, path in
                     (("GET", "/notes/{id}"), ("GET", "/notes/{id}/export"), ("POST", "/notes"), ("GET", "/notes")))
        document, _counts = app_model.draft_openapi({"schema": "deep-qa/app-model@1", "nodes": nodes, "edges": []})
        invocation = {"schema": api_cmd.INVOCATION_SCHEMA, "tool": "schemathesis", "service": "web", "port": 3000, "spec": "draft.json"}
        if kind:
            invocation["spec_kind"] = kind
        return self.folder({"events.ndjson": (FIX / "schemathesis/events-rate-limited.ndjson").read_text(),
                            "openapi.json": json.dumps(document), "invocation.json": json.dumps(invocation)}, tool="schemathesis")

    def test_a_drafted_skeleton_declares_no_5xx_so_every_5xx_stays_a_high_candidate_and_every_candidate_says_drafted(self):
        d = self.drafted_folder()
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual((out["declared_5xx"], out["openapi_document"], out["spec"]), (0, "read", "drafted"))
        found = self.http_5xx(out)
        self.assertIn("GET /notes/{id}/export", found)                                # the real fixture declares 501 for it; the draft declares `default` only
        self.assertTrue(all(c["severity"] == "high" for c in found.values()), found)
        self.assertTrue(out["candidates"])
        for candidate in out["candidates"]:                                           # a bug as well as a security candidate
            self.assertEqual(candidate["invocation"]["spec_kind"], "drafted")
            evidence = json.loads((self.run_dir / candidate["evidence"][0]).read_text())
            self.assertEqual((evidence["spec"], evidence["note"]), ("drafted", "responses are not checked: no schemas"))
        self.assertIn("bug", {c["kind"] for c in out["candidates"]})
        replayed = api_results.replay(found["GET /notes/{id}/export"], run_dir=self.run_dir)
        self.assertEqual(replayed["spec"], "drafted")

    def test_a_run_on_a_real_spec_carries_no_label_and_no_evidence_for_a_bug(self):
        d = self.drafted_folder(kind=None)
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertNotIn("spec", out)
        self.assertTrue(out["candidates"])
        for candidate in out["candidates"]:
            self.assertNotIn("spec_kind", candidate["invocation"])
            self.assertEqual("evidence" in candidate, candidate["kind"] == "security", candidate)
        self.assertNotIn("spec", api_results.replay(self.http_5xx(out)["GET /notes/{id}/export"], run_dir=self.run_dir))
        d = self.drafted_folder(kind="real")                                            # any other value is not a label
        self.assertNotIn("spec", api_results.candidates("schemathesis", d, run_dir=self.run_dir))

    def test_the_candidates_summary_prints_spec_drafted(self):
        d = self.drafted_folder()
        r = run_py(APIQA / "api_results.py", "--root", str(self.root), "candidates", "--run", RUN, "--tool", "schemathesis", "--dir", str(d),
                   cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        printed = json.loads(r.stdout)
        self.assertEqual((printed["spec"], printed["declared_5xx"], printed["openapi_document"]), ("drafted", 0, "read"))
        saved = json.loads(Path(printed["out"]).read_text())
        self.assertEqual(saved["spec"], "drafted")

    def test_a_5xx_range_in_the_document_declares_every_code_of_it_and_default_declares_nothing(self):
        spec = json.loads((FIX / "schemathesis/openapi-notes.json").read_text())
        export = spec["paths"]["/notes/{id}/export"]["get"]["responses"]
        del export["501"]
        export["5XX"] = {"description": "server trouble"}
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events-rate-limited.ndjson").read_text(),
                         "openapi.json": json.dumps(spec)}, tool="schemathesis")
        self.assertEqual(api_results.candidates("schemathesis", d, run_dir=self.run_dir)["declared_5xx"], 1)
        del export["5XX"]
        export["default"] = {"description": "anything"}
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events-rate-limited.ndjson").read_text(),
                         "openapi.json": json.dumps(spec)}, tool="schemathesis3")
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual(out["declared_5xx"], 0)
        self.assertIn("GET /notes/{id}/export", self.http_5xx(out))

    def test_a_document_that_cannot_be_read_declares_nothing_and_says_so(self):
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events-rate-limited.ndjson").read_text(), "openapi.json": "{not json"},
                        tool="schemathesis")
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual((out["declared_5xx"], out["openapi_document"]), (0, "unreadable"))
        self.assertIn("GET /notes/{id}/export", self.http_5xx(out))

    def test_a_document_that_is_a_link_is_not_followed(self):
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events-rate-limited.ndjson").read_text()}, tool="schemathesis")
        (d / "openapi.json").symlink_to(FIX / "schemathesis/openapi-notes.json")
        out = api_results.candidates("schemathesis", d, run_dir=self.run_dir)
        self.assertEqual((out["declared_5xx"], out["openapi_document"]), (0, "unreadable"))

    def test_a_peer_that_was_never_answered_is_not_counted_as_sent(self):
        lines = (FIX / "schemathesis/events-rate-limited.ndjson").read_text().splitlines()
        last = json.loads(lines[-1])
        del last["ScenarioFinished"]["recorder"]["interactions"]["p1"]
        answers = self.read(text="\n".join(lines[:-1] + [json.dumps(last)]) + "\n")["answers"]
        self.assertEqual(answers["peers"], {"sent": 3, "served": 0, "rate_limited": 1})


class CommandLine(Base):
    def run_cli(self, *args):
        return run_py(APIQA / "api_results.py", "--root", str(self.root), *args, cwd=self.root)

    def test_candidates_writes_the_default_file_and_replay_finds_the_candidate(self):
        d = self.folder({"events.ndjson": (FIX / "schemathesis/events.ndjson").read_text()}, tool="schemathesis")
        r = self.run_cli("candidates", "--run", RUN, "--tool", "schemathesis", "--dir", str(d))
        self.assertEqual(r.returncode, 0, r.stderr)
        summary = json.loads(r.stdout)
        out = self.run_dir / "candidates/api-schemathesis.json"
        self.assertEqual((Path(summary["out"]), summary["candidates"]), (out, 3))
        cid = next(c["id"] for c in json.loads(out.read_text())["candidates"] if c["oracle"] == "http-5xx")
        r = self.run_cli("replay", "--run", RUN, "--candidate", cid)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(Path(json.loads(r.stdout)["hurl"]).is_file())
        self.assertEqual(self.run_cli("replay", "--run", RUN, "--candidate", "API-00000000").returncode, 2)
        self.assertEqual(self.run_cli("replay", "--run", RUN, "--candidate", "../x").returncode, 2)

    def test_exit_codes(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.assertEqual(self.run_cli("candidates", "--run", RUN, "--tool", "cats", "--dir", str(elsewhere)).returncode, 2)
        self.assertEqual(self.run_cli("candidates", "--run", RUN, "--tool", "nmap", "--dir", ".").returncode, 2)
        self.assertEqual(self.run_cli("candidates", "--run", "20261204-000000-ffff", "--tool", "cats", "--dir", ".").returncode, 2)
        d = self.folder({}, tool="cats")
        r = self.run_cli("candidates", "--run", RUN, "--tool", "cats", "--dir", "%s" % os.path.relpath(str(d), str(self.root)))
        self.assertEqual((r.returncode, "no cats output" in r.stderr), (5, True))
        self.assertEqual(self.run_cli("replay", "--run", RUN, "--candidate", "API-1a2b3c4d").returncode, 2)


if __name__ == "__main__":
    unittest.main()
